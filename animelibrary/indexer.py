import os
import stat
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import asdict, replace
from pathlib import Path
from threading import Condition
from time import monotonic, perf_counter

from .analysis_timing import span, timed
from .database import Catalog
from .files import (
    EXTENSIONS, is_link, native_path, normalize_roots, path_key, quick_record,
    read_image, require_plain_directory, within,
)
from .locations import guard_scan_directory, membership, refresh_status, registered_descendants
from .models import ImageRecord, ScanError, ScanMetrics, ScanProgress


BATCH_SIZE = 128
READ_WORKERS = 4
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
            if self._paused and not self._cancelled:
                with span("wait_pause"):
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
        self._clock = perf_counter()
        self._phase = "discover"
        self._metrics = asdict(ScanMetrics())
        if resume_id is None:
            selected = normalize_roots(roots, self.excluded)
            if not selected:
                raise ValueError("Selecciona al menos una carpeta.")
            with span("sqlite_write"):
                self.scan_id = self.catalog.start(selected)
        else:
            with span("sqlite_write"):
                prior = self.catalog.resume(resume_id)
            self.scan_id = prior.id
            self._metrics = asdict(prior.metrics)
        self._prior_elapsed = self._metrics["elapsed"]
        self._reader = ThreadPoolExecutor(max_workers=READ_WORKERS, thread_name_prefix="scan-read")

        try:
            self._publish()
            while (item := self._next_directory()) is not None:
                self._checkpoint()
                directory_id, self._directory = item
                failed = self._visit(self._directory)
                self._flush()
                with span("sqlite_write"):
                    self.catalog.finish_directory(self.scan_id, directory_id, failed)
                self._directory = None
            for root in self.catalog.progress(self.scan_id).roots:
                self._validate_root(root)

            self._phase = "save"
            self._checkpoint()
            self._flush()
            with span("sqlite_write"):
                refresh_status(self.catalog.conn)
                self.catalog.complete(self.scan_id, self.control.check_cancel, source_only=self.source_only)
        except ScanCancelled:
            self._flush()
            self.catalog.set_status(self.scan_id, "cancelled")
        except Exception:
            self.control.cancel()
            self.catalog.set_status(self.scan_id, "interrupted")
            self._publish()
            raise
        finally:
            with span("wait_read"):
                self._reader.shutdown(cancel_futures=True)

        self._directory = None
        return self._publish()

    @timed("sqlite_read")
    def _next_directory(self):
        return self.catalog.next_directory(self.scan_id)

    def _validate_root(self, root: Path) -> None:
        try:
            guard_scan_directory(self.catalog.conn, root)
            require_plain_directory(root)
        except OSError as error:
            if self.catalog.invalidate_root(self.scan_id, root):
                self._errors.append(ScanError(root, "Carpeta raíz", str(error)))

    @timed("discover")
    def _visit(self, directory: Path) -> bool:
        failed = False
        started, processing = perf_counter(), 0.0
        batch = []

        def process():
            nonlocal processing
            before = perf_counter()
            try:
                self._process_batch(batch)
            finally:
                processing += perf_counter() - before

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
                        batch.append((path, info))
                        if len(batch) == BATCH_SIZE:
                            process()
                            batch.clear()
                if batch:
                    process()
        except OSError as error:
            self._errors.append(ScanError(directory, "Carpeta", str(error)))
            failed = True
        finally:
            self._metrics["discovery"] += max(0.0, perf_counter() - started - processing)
        return failed

    @timed("index")
    def _process_batch(self, paths):
        self._phase = "index"
        start = perf_counter()
        try:
            lookup = perf_counter()
            with span("sqlite_read"):
                records = self.catalog.previous_many([path for path, _ in paths])
            self._metrics["sqlite"] += perf_counter() - lookup
            entries = [(path, records.get(path_key(path)), info) for path, info in paths]
            if len(entries) < 2 * READ_WORKERS:
                for path, previous, info in entries:
                    self._checkpoint()
                    self._process_file(path, previous, info)
            else:
                for offset in range(0, len(entries), READ_WORKERS):
                    self._read_block(entries[offset:offset + READ_WORKERS])
        finally:
            self._metrics["indexing"] += perf_counter() - start
            self._phase = "discover"

    @staticmethod
    def _compare_attributes(previous, info):
        return (previous is not None and previous["sha256"] is not None and
                (info.st_size, info.st_mtime_ns) == (previous["size"], previous["modified_ns"]))

    def _read_block(self, entries):
        needs_read = [path for path, previous, info in entries if not self._compare_attributes(previous, info)]
        futures = {}
        if len(needs_read) >= 2:
            futures = {path: self._reader.submit(self._read_original, path) for path in needs_read}
        for path, previous, info in entries:
            self._checkpoint()
            future = futures.get(path)
            if future is None:
                self._process_file(path, previous, info)
                continue
            with span("wait_read"):
                while not wait((future,), timeout=REPORT_INTERVAL).done:
                    self._checkpoint()
                record, error, timings = future.result()
            self.control.check_cancel()
            self._metrics["headers"] += timings["headers"]
            self._metrics["hashing"] += timings["hashing"]
            self._queue_record(record, previous, unchanged=False, error=error)

    def _read_original(self, path):
        timings = {"headers": 0.0, "hashing": 0.0}
        record, error = read_image(ImageRecord(path), lambda: self.control.checkpoint(lambda: None), timings=timings)
        return record, error, timings

    def _process_file(self, path: Path, previous, directory_info) -> None:
        record = ImageRecord(path)
        # Directory metadata can prove a change. A match still needs the authoritative handle signature.
        if self._compare_attributes(previous, directory_info):
            try:
                with span("read", "Indexación"):
                    record = quick_record(path)
            except OSError as error:
                self._errors.append(ScanError(path, "Lectura", str(error)))
                self._images.append((record, previous))
                return

        unchanged = self.catalog.unchanged(record, previous)
        error = None
        if unchanged:
            record = replace(
                record, format=previous["format"], width=previous["width"],
                height=previous["height"], digest=previous["sha256"],
                header_error=previous["header_error"],
            )
            if record.header_error is not None:
                error = ScanError(path, "Cabecera", record.header_error)
        else:
            with span("read", "Indexación"):
                record, error = read_image(record, self._checkpoint, timings=self._metrics)
        self._queue_record(record, previous, unchanged=unchanged, error=error)

    def _queue_record(self, record, previous, *, unchanged, error):
        if error is not None:
            self._errors.append(error)
        if previous is None or previous["seen_run"] != self.scan_id:
            category = "unchanged" if unchanged else "new" if previous is None else "modified"
            self._metrics[category] += 1
        self._images.append((record, previous))

    def _checkpoint(self) -> None:
        self.control.checkpoint(self._publish_pause)
        count = len(self._directories) + len(self._images) + len(self._errors)
        if count >= BATCH_SIZE:
            self._flush()
        if monotonic() - self._last_report >= REPORT_INTERVAL:
            self._save_and_publish()

    @timed("sqlite_write")
    def _flush(self) -> None:
        if self._directories or self._images or self._errors:
            before = perf_counter()
            self.catalog.save_batch(self.scan_id, self._directories, self._images, self._errors,
                                    metrics=self._performance())
            self._metrics["sqlite"] += perf_counter() - before
            self._directories.clear()
            self._images.clear()
            self._errors.clear()

    def _publish_pause(self) -> None:
        self._flush()
        self._publish(paused=True)

    def _save_and_publish(self) -> None:
        self._flush()
        self._publish()

    def _performance(self):
        self._metrics["elapsed"] = self._prior_elapsed + perf_counter() - self._clock
        return ScanMetrics(**self._metrics)

    def _publish(self, *, paused=False) -> ScanProgress:
        metrics = self._performance()
        with span("sqlite_read"):
            progress = replace(self.catalog.progress(self.scan_id, self._directory), phase=self._phase, metrics=metrics)
        if paused or progress.status != "running":
            with span("sqlite_write"):
                self.catalog.save_performance(self.scan_id, metrics)
        if paused:
            progress = replace(progress, status="paused")
        self._last_report = monotonic()
        if self.report is not None:
            self.report(progress)
        return progress
