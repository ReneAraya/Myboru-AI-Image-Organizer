import sqlite3
import sys
from contextlib import closing

from PySide6.QtCore import QLockFile
from PySide6.QtGui import QImageReader
from PySide6.QtWidgets import QApplication, QMessageBox

from .branding import application_icon, set_taskbar_identity
from .config import AppPaths
from .database import Catalog, connect, error_text, initialize
from .ui import MainWindow
from .style import DARK


def main() -> int:
    set_taskbar_identity()
    app = QApplication(sys.argv)
    app.setApplicationName("AnimeLibrary")
    app.setWindowIcon(application_icon())
    app.setStyle("Fusion")
    QImageReader.setAllocationLimit(96)
    app.setStyleSheet(DARK)

    paths = AppPaths()
    lock = QLockFile(str(paths.lock))
    lock.setStaleLockTime(0)
    try:
        paths.prepare()
        if not lock.tryLock(0):
            message = "AnimeLibrary ya está abierto." if lock.error() == (
                QLockFile.LockError.LockFailedError
            ) else "No se pudo bloquear la carpeta local de datos."
            QMessageBox.warning(None, "AnimeLibrary", message)
            return 1
        try:
            initialize(paths.database)
            with closing(connect(paths.database)) as conn:
                catalog = Catalog(conn)
                catalog.recover_interrupted()
                with conn:
                    conn.execute(
                        "UPDATE tag_sessions SET status = 'interrupted' WHERE status IN ('running','paused')"
                    )
                latest = catalog.latest()
                recent = tuple(
                    error_text(row) for row in catalog.recent_errors(latest.id, 0)
                ) if latest is not None else ()
            window = MainWindow(paths, latest, initial_errors=recent)
            window.show()
            return app.exec()
        finally:
            lock.unlock()
    except (OSError, ValueError, sqlite3.Error) as error:
        QMessageBox.critical(None, "AnimeLibrary", f"No se pudo abrir el catálogo.\n{error}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
