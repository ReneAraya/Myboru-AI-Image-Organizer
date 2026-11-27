import os
import stat
from collections.abc import Callable, Iterable
from dataclasses import replace
from pathlib import Path
from threading import Condition
from time import monotonic

from .database import Catalog
from .files import (
    EXTENSIONS, is_link, native_path, normalize_roots, quick_record,
    read_image, require_plain_directory, within,
)
from .locations import guard_scan_directory, membership, refresh_status, registered_descendants
from .models import ImageRecord, ScanError, ScanProgress


BATCH_SIZE = 128
REPORT_INTERVAL = 0.35


class ScanCancelled(Exception):
    pass


class ScanControl:
    def __init__(self):
        self._condition = Condition()
        self._paused = False
        self._cancelled = False

    def pause(self) -> None:
        with self._condition:
            self._paused = True

    def resume(self) -> None:
        with self._condition:
            self._paused = False
            self._condition.notify_all()

    def cancel(self) -> None:
        with self._condition:
            self._cancelled = True
            self._condition.notify_all()

    def check_cancel(self) -> None:
        with self._condition:
            if self._cancelled:
                raise ScanCancelled

    def checkpoint(self, before_wait: Callable[[], None]) -> None:
        with self._condition:
            pausing = self._paused and not self._cancelled
        if pausing:
            before_wait()
        with self._condition:
            self._condition.wait_for(lambda: not self._paused or self._cancelled)
            if self._cancelled:
                raise ScanCancelled


class Indexer:
    def __init__(
        self,
        catalog: Catalog,
        excluded: Path,
        control: ScanControl,
        report: Callable[[ScanProgress], None] | None = None,
        *,
        source_only: bool = False,
    ):
        self.catalog = catalog
        self.excluded = excluded
        self.control = control
        self.report = report
        self.source_only = source_only
        self._directories: list[Path] = []
        self._images = []
        self._errors: list[ScanError] = []
        self._directory: Path | None = None
        self._last_report = 0.0

    def run(
        self, roots: Iterable[Path] = (), *, resume_id: int | None = None
    ) -> ScanProgress:
        if resume_id is None:
            selected = normalize_roots(roots, self.excluded)
            if not selected:
                raise ValueError("Selecciona al menos una carpeta.")
            self.scan_id = self.catalog.start(selected)
        else:
            self.scan_id = self.catalog.resume(resume_id).id

        try:
            self._publish()
            while (item := self.catalog.next_directory(self.scan_id)) is not None:
                self._checkpoint()
                directory_id, self._directory = item
                failed = self._visit(self._directory)
                self._flush()
                self.catalog.finish_directory(self.scan_id, directory_id, failed)
                self._directory = None
            for root in self.catalog.progress(self.scan_id).roots:
                self._validate_root(root)

            self._checkpoint()
            self._flush()
            refresh_status(self.catalog.conn)
            self.catalog.complete(self.scan_id, self.control.check_cancel, source_only=self.source_only)
        except ScanCancelled:
            self._flush()
            self.catalog.set_status(self.scan_id, "cancelled")
        except Exception:
            self.catalog.set_status(self.scan_id, "interrupted")
            raise

        self._directory = None
        return self._publish()

    def _validate_root(self, root: Path) -> None:
        try:
            guard_scan_directory(self.catalog.conn, root)
            require_plain_directory(root)
        except OSError as error:
            if self.catalog.invalidate_root(self.scan_id, root):
                self._errors.append(ScanError(root, "Carpeta raíz", str(error)))

    def _visit(self, directory: Path) -> bool:
        failed = False
        try:
            if self.source_only:
                location = membership(self.catalog.conn, directory / "_")
                if location is not None and location.role == "destination":
                    return False
            if not guard_scan_directory(self.catalog.conn, directory):
                self._directories.extend(registered_descendants(self.catalog.conn, directory))
                return False
            require_plain_directory(directory)
            with os.scandir(native_path(directory)) as entries:
                for entry in entries:
                    self._checkpoint()
                    path = directory / entry.name
                    if within(path, self.excluded):
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError as error:
                        self._errors.append(ScanError(path, "Entrada", str(error)))
                        failed = True
                        continue

                    if is_link(info):
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        self._directories.append(path)
                    elif stat.S_ISREG(info.st_mode) and path.suffix.lower() in EXTENSIONS:
                        self._process_file(path)
        except OSError as error:
            self._errors.append(ScanError(directory, "Carpeta", str(error)))
            failed = True
        return failed

    def _process_file(self, path: Path) -> None:
        previous = self.catalog.previous(path)
        record = ImageRecord(path)
        if previous is not None and previous["sha256"] is not None:
            try:
                record = quick_record(path)
            except OSError as error:
                self._errors.append(ScanError(path, "Lectura", str(error)))
                self._images.append((record, previous))
                return

        if self.catalog.unchanged(record, previous):
            record = replace(
                record, format=previous["format"], width=previous["width"],
                height=previous["height"], digest=previous["sha256"],
                header_error=previous["header_error"],
            )
            if record.header_error is not None:
                self._errors.append(ScanError(path, "Cabecera", record.header_error))
        else:
            record, error = read_image(record, self._checkpoint)
            if error is not None:
                self._errors.append(error)
        self._images.append((record, previous))

    def _checkpoint(self) -> None:
        self.control.checkpoint(self._publish_pause)
        count = len(self._directories) + len(self._images) + len(self._errors)
        if count >= BATCH_SIZE:
            self._flush()
        if monotonic() - self._last_report >= REPORT_INTERVAL:
            self._save_and_publish()

    def _flush(self) -> None:
        if self._directories or self._images or self._errors:
            self.catalog.save_batch(self.scan_id, self._directories, self._images, self._errors)
            self._directories.clear()
            self._images.clear()
            self._errors.clear()

    def _publish_pause(self) -> None:
        self._flush()
        self._publish(paused=True)

    def _save_and_publish(self) -> None:
        self._flush()
        self._publish()

    def _publish(self, *, paused=False) -> ScanProgress:
        progress = self.catalog.progress(self.scan_id, self._directory)
        if paused:
            progress = replace(progress, status="paused")
        self._last_report = monotonic()
        if self.report is not None:
            self.report(progress)
        return progress
