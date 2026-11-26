import warnings
from typing import BinaryIO

from PIL import Image


HEADER_BUDGET = 4 * 1024 * 1024
PIL_FORMATS = ("BMP", "DIB", "GIF", "ICO", "JPEG", "PNG", "TIFF", "AVIF")


class HeaderBudgetExceeded(Exception):
    pass


class HeaderReader:
    """Keep parsers that issue an unbounded read from buffering a large original."""

    def __init__(self, stream: BinaryIO):
        self.stream = stream
        self.remaining = HEADER_BUDGET

    def read(self, count: int = -1) -> bytes:
        allowed = self.remaining + 1
        data = self.stream.read(allowed if count < 0 else min(count, allowed))
        self.remaining -= len(data)
        if self.remaining < 0:
            raise HeaderBudgetExceeded("La cabecera excede el límite de lectura de 4 MiB.")
        return data

    def seek(self, offset: int, whence: int = 0) -> int:
        return self.stream.seek(offset, whence)

    def tell(self) -> int:
        return self.stream.tell()


def read_header(stream: BinaryIO, file_size: int) -> tuple[str, int, int]:
    prefix = stream.read(30)
    if prefix[:4] == b"RIFF" and prefix[8:12] == b"WEBP":
        width, height = webp_dimensions(prefix, file_size)
        return "WEBP", width, height

    stream.seek(0)
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(HeaderReader(stream), formats=PIL_FORMATS) as header:
            return header.format, header.width, header.height


def webp_dimensions(prefix: bytes, file_size: int) -> tuple[int, int]:
    # The RIFF and VP8/VP8L specifications place these dimensions in the first chunk.
    container_size = 8 + int.from_bytes(prefix[4:8], "little")
    length = int.from_bytes(prefix[16:20], "little")
    chunk = prefix[12:16]
    payload = prefix[20:]
    if container_size > file_size or 20 + length + (length % 2) > container_size:
        raise ValueError("El contenedor WebP está truncado.")

    if chunk == b"VP8X" and length == 10 and len(payload) >= 10:
        width = 1 + int.from_bytes(payload[4:7], "little")
        height = 1 + int.from_bytes(payload[7:10], "little")
        if width * height <= (2 ** 32 - 1):
            return width, height
    if chunk == b"VP8L" and length >= 5 and payload[:1] == b"/" and len(payload) >= 5:
        packed = int.from_bytes(payload[1:5], "little")
        if packed >> 29 == 0:
            return (packed & 0x3fff) + 1, ((packed >> 14) & 0x3fff) + 1
    if (
        chunk == b"VP8 " and length >= 10 and len(payload) >= 10 and
        payload[0] & 1 == 0 and payload[3:6] == b"\x9d\x01\x2a"
    ):
        width = int.from_bytes(payload[6:8], "little") & 0x3fff
        height = int.from_bytes(payload[8:10], "little") & 0x3fff
        if width and height:
            return width, height
    raise ValueError("No se pudieron leer las dimensiones de WebP.")
