import os
import re
import stat
from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from time import perf_counter

from PySide6.QtCore import QFile, QIODevice, QSize, Qt
from PySide6.QtGui import QImage, QImageReader, QMovie

from .files import is_link, open_original, require_plain_directory
from .raster import reduced_image


CACHED_FILENAME = re.compile(r"v1-[0-9a-f]{64}\.png")
THUMBNAIL_SIZE = 224
CACHE_LIMIT = 256 * 1024 * 1024
VIEW_SIZE = (1920, 1080)
MAX_ANIMATED_PIXELS = 22_000_000


@contextmanager
def source_device(path: Path):
    with open_original(path) as (source, _):
        device = QFile()
        if not device.open(source.fileno(), QIODevice.OpenModeFlag.ReadOnly):
            raise OSError(f"No se pudo abrir {path.name}.")
        try:
            yield device
        finally:
            device.close()


def _cached_png(path: Path) -> QImage:
    with source_device(path) as device:
        reader = QImageReader(device, b"png")
        size = reader.size()
        if not size.isValid() or max(size.width(), size.height()) > THUMBNAIL_SIZE:
            return QImage()
        return reader.read()


def preview(path: Path, bound: tuple[int, int] = VIEW_SIZE) -> QImage:
    with open_original(path) as (stream, record), reduced_image(stream, record.size, bound) as raster:
        alpha = raster.mode == "RGBA"
        mode = QImage.Format.Format_RGBA8888 if alpha else QImage.Format.Format_RGB888
        return QImage(
            raster.tobytes(), raster.width, raster.height, raster.width * (4 if alpha else 3), mode
        ).copy()


def movie_for(path: Path, parent):
    """Return a movie and its owned read-only stream for formats Qt can animate."""
    lifetime = ExitStack()
    try:
        device = lifetime.enter_context(source_device(path))
        reader = QImageReader(device)
        file_format = reader.format()
        size = reader.size()
        if (
            file_format not in QMovie.supportedFormats() or not reader.supportsAnimation() or
            not size.isValid() or size.width() * size.height() > MAX_ANIMATED_PIXELS
        ):
            lifetime.close()
            return None
        device.seek(0)
        movie = QMovie(parent)
        movie.setDevice(device)
        movie.setFormat(file_format)
        movie.setCacheMode(QMovie.CacheMode.CacheNone)
        if size.width() > VIEW_SIZE[0] or size.height() > VIEW_SIZE[1]:
            size = size.scaled(QSize(*VIEW_SIZE), Qt.AspectRatioMode.KeepAspectRatio)
        movie.setScaledSize(size)
        if not movie.isValid():
            movie.setDevice(None)
            movie.deleteLater()
            lifetime.close()
            return None
        return movie, lifetime
    except Exception:
        lifetime.close()
        return None


class ThumbnailCache:
    def __init__(self, folder: Path, limit: int = CACHE_LIMIT):
        self.folder = folder
        self.limit = limit
        self._lock = Lock()
        self._entries: OrderedDict[str, int] | None = None
        self._bytes = 0
        self._generated = 0
        self._generation_seconds = 0.0

    def performance(self):
        with self._lock:
            return self._generated, self._generation_seconds

    def _open(self):
        require_plain_directory(self.folder.parent)
        self.folder.mkdir(exist_ok=True)
        require_plain_directory(self.folder)
        files = []
        with os.scandir(self.folder) as entries:
            for entry in entries:
                if not CACHED_FILENAME.fullmatch(entry.name):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if not is_link(info) and stat.S_ISREG(info.st_mode):
                    files.append((info.st_mtime_ns, entry.name, info.st_size))
        self._entries = OrderedDict((name, size) for _, name, size in sorted(files))
        self._bytes = sum(self._entries.values())
        self._prune()

    def _prune(self):
        while self._bytes > self.limit and self._entries:
            key, size = self._entries.popitem(last=False)
            try:
                (self.folder / key).unlink(missing_ok=True)
            except OSError:
                self._entries[key] = size
                break
            self._bytes -= size

    def get(self, path: Path, digest: bytes, *, allow_source: bool = True) -> QImage:
        key = f"v1-{digest.hex()}.png"
        target = self.folder / key
        try:
            with self._lock:
                if self._entries is None:
                    self._open()
                if key in self._entries:
                    require_plain_directory(self.folder)
                    try:
                        image = _cached_png(target)
                    except OSError:
                        image = QImage()
                    if not image.isNull():
                        self._entries.move_to_end(key)
                        return image
                    self._bytes -= self._entries.pop(key)
        except (OSError, ValueError):
            pass

        if not allow_source:
            raise OSError("La ubicación no está disponible y no hay una miniatura guardada.")
        start = perf_counter()
        image = preview(path, (THUMBNAIL_SIZE, THUMBNAIL_SIZE))
        with self._lock:
            try:
                if self._entries is not None and key not in self._entries:
                    self._save(target, image)
            except (OSError, ValueError):
                pass
            self._generated += 1
            self._generation_seconds += perf_counter() - start
        return image

    def _save(self, target: Path, image: QImage):
        require_plain_directory(self.folder)
        temp = None
        try:
            with NamedTemporaryFile(dir=self.folder, suffix=".png", delete=False) as output:
                temp = Path(output.name)
            if not image.save(str(temp), "PNG"):
                return
            size = temp.stat().st_size
            if size <= self.limit:
                os.replace(temp, target)
                self._entries[target.name] = size
                self._bytes += size
                self._prune()
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
