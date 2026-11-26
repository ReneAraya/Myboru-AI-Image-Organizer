import os
from contextlib import nullcontext
from functools import lru_cache
from threading import BoundedSemaphore, Lock

from PIL import Image, ImageOps, UnidentifiedImageError


MAX_FILE_BYTES = 256 * 1024 ** 2
MAX_PIXELS = 150_000_000
MAX_AXIS = 65_535
MAX_RASTER_BYTES = 768 * 1024 ** 2
MAX_BUFFERED_PIXELS = 56_000_000
ALLOWED_PIL = ("JPEG", "PNG", "GIF", "WEBP", "TIFF", "BMP", "DIB", "ICO", "AVIF")
SAMPLE_BYTES = {"uchar": 1, "char": 1, "ushort": 2, "short": 2,
                "uint": 4, "int": 4, "float": 4, "double": 8}
ALLOWED_VIPS = {"vipsforeignload" + codec + "source" for codec in
                ("jpeg", "png", "gif", "nsgif", "webp", "tiff", "heif")}

# A viewer and its thumbnail threads share this budget for large decodes.
_LARGE_DECODE = BoundedSemaphore(1)
_VIPS_SETUP = Lock()


class RasterLimitError(ValueError):
    pass


class RasterDecodeError(OSError):
    pass


def guard_file(size: int) -> None:
    if size > MAX_FILE_BYTES:
        raise RasterLimitError("El archivo supera el presupuesto de lectura de 256 MiB.")


def guard_dimensions(width: int, height: int, bytes_per_pixel: int = 4) -> None:
    if not width or not height or (
        max(width, height) > MAX_AXIS or width * height > MAX_PIXELS or
        width * height * bytes_per_pixel > MAX_RASTER_BYTES
    ):
        raise RasterLimitError("Las dimensiones exceden el presupuesto de decodificación segura.")


@lru_cache(maxsize=1)
def _vips_runtime():
    # Decode/resize with bounded native workers, and do not retain operations or their inputs.
    os.environ.setdefault("VIPS_CONCURRENCY", "2")
    import pyvips

    pyvips.cache_set_max(0)
    return pyvips


def _vips_image(stream, bound, orient):
    with _VIPS_SETUP:
        vips = _vips_runtime()
    source = vips.Source.new_from_descriptor(stream.fileno())
    loader = vips.vips_lib.vips_foreign_find_load_source(source.pointer)
    if loader == vips.ffi.NULL:
        raise RasterDecodeError("No se encontró un decodificador reducido para el archivo.")
    name = vips.ffi.string(loader).decode("ascii").lower()
    if name not in ALLOWED_VIPS:
        raise RasterDecodeError("El formato requiere el decodificador alternativo.")

    try:
        header = vips.Image.new_from_source(source, "", access="sequential", fail_on="truncated")
        depth = SAMPLE_BYTES.get(header.format)
        if depth is None or not 1 <= header.bands <= 8:
            raise RasterLimitError("La profundidad de canales queda fuera del presupuesto de decodificación.")
        guard_dimensions(header.width, header.height, header.bands * depth)
        budget = _LARGE_DECODE if header.width * header.height > 22_000_000 else nullcontext()
        with budget:
            thumb = vips.Image.thumbnail_source(
                source, bound[0], height=bound[1], size="down",
                no_rotate=not orient, fail_on="truncated",
            ).colourspace("srgb")
            mode = "RGBA" if thumb.hasalpha() else "RGB"
            if thumb.bands != len(mode) or thumb.format != "uchar":
                raise RasterDecodeError("La conversión de color produjo canales no compatibles.")
            return Image.frombytes(mode, (thumb.width, thumb.height), thumb.write_to_memory())
    except vips.Error as error:
        raise RasterDecodeError("El decodificador reducido no pudo leer el archivo completo.") from error


def _pillow_image(stream, bound, orient):
    with Image.open(stream, formats=ALLOWED_PIL) as source:
        guard_dimensions(source.width, source.height)
        if source.format == "JPEG":
            # Keep the native draft large enough even when EXIF swaps the axes.
            target = max(bound)
            source.draft("RGB", (target, target))
        if source.width * source.height > MAX_BUFFERED_PIXELS:
            raise RasterLimitError("Este formato no pudo reducirse dentro del presupuesto de memoria.")
        budget = _LARGE_DECODE if source.width * source.height > 22_000_000 else nullcontext()
        with budget:
            if orient:
                ImageOps.exif_transpose(source, in_place=True)
            source.thumbnail(bound, Image.Resampling.LANCZOS)
            mode = "RGBA" if "A" in source.getbands() or "transparency" in source.info else "RGB"
            return source.convert(mode)


def reduced_image(stream, file_size: int, bound: tuple[int, int], *, orient: bool = True):
    """Return an in-memory raster fitted without cropping; the original stream stays open."""
    guard_file(file_size)
    try:
        stream.seek(0)
        try:
            return _vips_image(stream, bound, orient)
        except (ImportError, RasterDecodeError):
            stream.seek(0)
        return _pillow_image(stream, bound, orient)
    except Image.DecompressionBombError as error:
        raise RasterLimitError("Las dimensiones exceden el presupuesto de decodificación segura.") from error
    except (UnidentifiedImageError, OSError, SyntaxError) as error:
        raise RasterDecodeError("El archivo está dañado o su formato no se puede decodificar.") from error
    except MemoryError as error:
        raise RasterLimitError("No hay memoria disponible para reducir la imagen.") from error
