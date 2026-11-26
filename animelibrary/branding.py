import ctypes
import os
from pathlib import Path

from PySide6.QtGui import QIcon


ICON_PATH = Path(__file__).with_name("assets") / "AnimeLibrary.ico"
APP_NAME = "Myboru – AI Image Organizer"
APP_USER_MODEL_ID = "Myboru.AIImageOrganizer"


def application_icon() -> QIcon:
    return QIcon(str(ICON_PATH))


def set_taskbar_identity() -> None:
    if os.name == "nt":
        shell = ctypes.WinDLL("shell32")
        set_identity = shell.SetCurrentProcessExplicitAppUserModelID
        set_identity.argtypes = (ctypes.c_wchar_p,)
        set_identity.restype = ctypes.c_long
        set_identity(APP_USER_MODEL_ID)
