import ctypes
import os
from ctypes import wintypes
from pathlib import Path
import subprocess

from PySide6.QtCore import QFile, qVersion

from .files import native_path


# Qt 6.12.0's Windows Shell sink rejects permanent deletion in PreDeleteItem.
RECYCLE_QT = "6.12.0"


def require_recycle_bin() -> None:
    if os.name != "nt" or qVersion() != RECYCLE_QT or not QFile.supportsMoveToTrash():
        raise OSError("La Papelera de reciclaje segura no está disponible.")


def recycle(path: Path) -> str | None:
    require_recycle_bin()
    file = QFile(str(path))
    if not file.moveToTrash():
        raise OSError(f"Windows rechazó el envío a la Papelera. {file.errorString()}")
    return file.fileName() or None


def rename_unique(origin: Path, destination: Path) -> None:
    if os.name != "nt":
        raise OSError("El movimiento sin sobrescritura requiere Windows.")
    move = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
    move.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
    move.restype = wintypes.BOOL
    # MOVEFILE_WRITE_THROUGH waits for publication; overwrite and cross-volume copies stay disabled.
    if not move(native_path(origin), native_path(destination), 0x8):
        raise ctypes.WinError(ctypes.get_last_error())


def reveal_in_explorer(path: Path) -> None:
    windows = Path(os.environ["SystemRoot"])
    explorer = windows / "explorer.exe"
    subprocess.Popen(f'"{explorer}" /select,"{path}"', executable=str(explorer),
                     creationflags=subprocess.CREATE_NO_WINDOW)
