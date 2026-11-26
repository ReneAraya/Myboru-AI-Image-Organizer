from contextlib import closing
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from .config import AppPaths
from .database import Catalog, collection_stats, connect, error_text
from .indexer import Indexer, ScanControl
from .models import ScanProgress


class ScanWorker(QThread):
    progress = Signal(object)
    log_entry = Signal(str)
    failed = Signal(str)

    def __init__(self, paths: AppPaths, roots: list[Path], resume_id: int | None, parent=None):
        super().__init__(parent)
        self.paths = paths
        self.roots = roots
        self.resume_id = resume_id
        self.control = ScanControl()
        self.completed = False

    def run(self) -> None:
        try:
            with closing(connect(self.paths.database)) as conn:
                catalog = Catalog(conn)
                error_cursor = 0

                def report(progress: ScanProgress) -> None:
                    nonlocal error_cursor
                    self.progress.emit(progress)
                    for entry in catalog.recent_errors(progress.id, error_cursor):
                        self.log_entry.emit(error_text(entry))
                        error_cursor = entry["id"]

                result = Indexer(catalog, self.paths.data, self.control, report).run(
                    self.roots, resume_id=self.resume_id
                )
            self.completed = result.status == "complete"
        except Exception as error:
            self.failed.emit(str(error))


class StatsWorker(QThread):
    ready = Signal(object)
    failed = Signal(str)

    def __init__(self, db_path: Path, parent=None):
        super().__init__(parent)
        self.db_path = db_path

    def run(self) -> None:
        try:
            with closing(connect(self.db_path)) as conn:
                self.ready.emit(collection_stats(conn))
        except Exception as error:
            self.failed.emit(str(error))
