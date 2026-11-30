import os
import stat
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from time import perf_counter

from .duplicates import content_digest
from .headers import read_header
from .models import ImageRecord, ScanError

if os.name == "nt":
    from .winfiles import is_remote_drive, open_locked, open_readonly


EXTENSIONS = frozenset({
    ".apng", ".avif", ".bmp", ".dib", ".gif", ".ico", ".jpe", ".jpeg", ".jfif",
    ".jpg", ".png", ".tif", ".tiff", ".webp",
})


def path_key(path: Path) -> str:
    return os.path.normcase(os.path.normpath(path))


def within(path: Path, parent: Path) -> bool:
    key = path_key(path)
    prefix = path_key(parent).rstrip(os.sep) + os.sep
    return key == path_key(parent) or key.startswith(prefix)


def normalize_roots(paths: Iterable[Path], excluded: Path) -> tuple[Path, ...]:
    unique: dict[str, Path] = {}
    for path in paths:
        if not path.is_absolute():
            raise ValueError(f"Selecciona una ruta absoluta: {path}")
        if os.name == "nt" and not (len(path.drive) == 2 and path.drive[1] == ":"):
            raise ValueError(f"Selecciona una unidad local: {path}")
        normalized = Path(os.path.normpath(path))
        if within(normalized, excluded):
            raise ValueError(f"La carpeta de datos de Myboru está excluida: {path}")
        unique.setdefault(path_key(normalized), normalized)

    # Parents sort immediately before their descendants when using a trailing separator.
    roots: list[Path] = []
    for _, path in sorted(
        unique.items(), key=lambda item: item[0].rstrip(os.sep) + os.sep
    ):
        if not roots or not within(path, roots[-1]):
            roots.append(path)
    return tuple(roots)


def native_path(path: Path) -> str:
    if os.name == "nt":
        return "\\\\?\\" + str(path)
    return str(path)


def is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def require_plain_directory(path: Path) -> None:
    if os.name == "nt" and is_remote_drive(path.anchor):
        raise OSError(f"La unidad de red está excluida: {path.anchor}")
    for parent in (*reversed(path.parents), path):
        if not parent.name and os.name == "nt":
            os.stat(native_path(parent))
            continue
        info = os.lstat(native_path(parent))
        if is_link(info) or not stat.S_ISDIR(info.st_mode):
            raise OSError(f"Directorio no accesible o punto de reanálisis: {parent}")


def image_record(path: Path, info: os.stat_result) -> ImageRecord:
    birth_ns = getattr(info, "st_birthtime_ns", None)
    return ImageRecord(
        path=path,
        size=info.st_size,
        modified_ns=info.st_mtime_ns,
        created_ns=birth_ns if birth_ns is not None else (
            info.st_ctime_ns if os.name == "nt" else None
        ),
        changed_ns=info.st_ctime_ns,
        device=str(info.st_dev),
        inode=str(info.st_ino),
    )


def signature(record: ImageRecord) -> tuple:
    return (
        record.size, record.modified_ns, record.created_ns, record.changed_ns,
        record.device, record.inode,
    )


def regular_record(path: Path, info: os.stat_result) -> ImageRecord:
    if is_link(info) or not stat.S_ISREG(info.st_mode):
        raise OSError(f"El archivo dejó de ser un archivo regular: {path}")
    return image_record(path, info)


def quick_record(path: Path) -> ImageRecord:
    if os.name != "nt":
        return regular_record(path, os.lstat(native_path(path)))

    # Windows returns a consistent change time when queried by handle.
    descriptor = open_readonly(native_path(path), attributes_only=True)
    try:
        return regular_record(path, os.fstat(descriptor))
    finally:
        os.close(descriptor)


@contextmanager
def open_original(path: Path, *, locked=False, allow_delete=False):
    require_plain_directory(path.parent)
    target = native_path(path)
    if os.name == "nt":
        target = open_locked(target, allow_delete=allow_delete) if locked else open_readonly(target)
    with open(target, "rb") as stream:
        record = regular_record(path, os.fstat(stream.fileno()))
        yield stream, record


def read_image(
    record: ImageRecord, checkpoint: Callable[[], None], *, timings=None
) -> tuple[ImageRecord, ScanError | None]:
    header_error = None
    path = record.path
    try:
        target = (
            open_readonly(native_path(path)) if os.name == "nt" else native_path(path)
        )
        with open(target, "rb") as stream:
            opened = regular_record(path, os.fstat(stream.fileno()))
            if record.size is not None and signature(opened) != signature(record):
                raise OSError("El archivo cambió antes de abrirlo")
            record = opened
            header_start = perf_counter()
            try:
                image_format, width, height = read_header(stream, record.size)
                record = replace(record, format=image_format, width=width, height=height)
            except Exception as error:
                # A parser failure does not prevent hashing an otherwise readable file.
                message = str(error) or type(error).__name__
                header_error = ScanError(path, "Cabecera", message)
            finally:
                if timings is not None:
                    timings["headers"] += perf_counter() - header_start

            stream.seek(0)
            if timings is None:
                digest = content_digest(stream, checkpoint, opened.size)
            else:
                hash_start = perf_counter()
                waiting = 0.0

                def check():
                    nonlocal waiting
                    start = perf_counter()
                    try:
                        checkpoint()
                    finally:
                        waiting += perf_counter() - start

                try:
                    digest = content_digest(stream, check, opened.size)
                finally:
                    timings["hashing"] += max(0.0, perf_counter() - hash_start - waiting)
            if signature(image_record(path, os.fstat(stream.fileno()))) != signature(record):
                raise OSError("El archivo cambió durante la lectura")
            if signature(quick_record(path)) != signature(record):
                raise OSError("La ruta cambió durante la lectura")
    except OSError as error:
        if record.size is None:
            try:
                record = quick_record(path)
            except OSError:
                pass
        return record, ScanError(path, "Lectura", str(error))

    return replace(
        record, digest=digest, header_error=header_error.message if header_error else None
    ), header_error
