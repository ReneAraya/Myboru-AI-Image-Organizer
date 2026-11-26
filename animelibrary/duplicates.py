from collections.abc import Callable
from hashlib import sha256
from typing import BinaryIO


BLOCK_SIZE = 1024 * 1024


def content_digest(stream: BinaryIO, checkpoint: Callable[[], None], file_size: int) -> bytes:
    checksum = sha256()
    block = bytearray(min(BLOCK_SIZE, max(8192, file_size)))
    view = memoryview(block)
    while True:
        checkpoint()
        count = stream.readinto(block)
        if not count:
            return checksum.digest()
        checksum.update(view[:count])
