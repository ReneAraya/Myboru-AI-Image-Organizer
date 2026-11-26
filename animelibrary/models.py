from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class ImageRecord:
    path: Path
    size: int | None = None
    modified_ns: int | None = None
    created_ns: int | None = None
    changed_ns: int | None = None
    device: str | None = None
    inode: str | None = None
    format: str | None = None
    width: int | None = None
    height: int | None = None
    digest: bytes | None = None
    header_error: str | None = None


@dataclass(frozen=True, slots=True)
class ScanError:
    path: Path
    kind: str
    message: str


@dataclass(frozen=True, slots=True)
class ScanProgress:
    id: int
    roots: tuple[Path, ...]
    status: str
    found: int
    indexed: int
    duplicates: int
    errors: int
    queued: int
    visited: int
    missing: int
    current_directory: Path | None = None


@dataclass(frozen=True, slots=True)
class CollectionStats:
    available: int
    pending: int
    missing: int
    duplicates: int
    duplicate_groups: int
    total_bytes: int
    duplicate_bytes: int
    formats: tuple[tuple[str, int], ...]
