import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from PySide6.QtCore import QLockFile
from PySide6.QtGui import QImageReader
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from .branding import APP_NAME, application_icon, set_taskbar_identity
from .catalog_admin import restore_catalog
from .config import AppPaths
from .database import Catalog, connect, error_text, initialize
from .profiles import Preferences
from .profiles_ui import WelcomeDialog
from .ui import MainWindow
from .style import DARK


def startup_preferences(paths):
    preferences = paths.load_preferences(migrate=True)
    if preferences is not None:
        return preferences
    if paths.is_existing_installation():
        preferences = Preferences()
    else:
        dialog = WelcomeDialog()
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        preferences = dialog.preferences()
    paths.save_preferences(preferences)
    return preferences


def restore_from_cli(paths, snapshot) -> int:
    lock = QLockFile(str(paths.lock))
    lock.setStaleLockTime(0)
    try:
        paths.prepare()
        if not lock.tryLock(0):
            raise OSError("Cierra Myboru antes de restaurar el catálogo.")
        try:
            previous = restore_catalog(paths, Path(snapshot))
        finally:
            lock.unlock()
        print("Catálogo restaurado y verificado.")
        if previous is not None:
            print(f"Respaldo del catálogo reemplazado: {previous}")
        return 0
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"No se pudo restaurar el catálogo: {error}", file=sys.stderr)
        return 1


def main() -> int:
    if sys.argv[1:2] == ["--restore-catalog"]:
        if len(sys.argv) != 3:
            print("Indica el archivo de respaldo de data/backups.", file=sys.stderr)
            return 2
        return restore_from_cli(AppPaths(), sys.argv[2])
    set_taskbar_identity()
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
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
            message = "Myboru ya está abierto." if lock.error() == (
                QLockFile.LockError.LockFailedError
            ) else "No se pudo bloquear la carpeta local de datos."
            QMessageBox.warning(None, APP_NAME, message)
            return 1
        try:
            preferences = startup_preferences(paths)
            if preferences is None:
                return 0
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
            window = MainWindow(paths, latest, initial_errors=recent, preferences=preferences)
            window.showMaximized()
            return app.exec()
        finally:
            lock.unlock()
    except (OSError, ValueError, sqlite3.Error) as error:
        QMessageBox.critical(None, APP_NAME, f"No se pudo abrir el catálogo.\n{error}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
