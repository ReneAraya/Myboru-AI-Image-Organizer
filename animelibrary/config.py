import json
import os
import stat
import sys
from dataclasses import asdict
from pathlib import Path
from tempfile import NamedTemporaryFile

from .files import is_link, require_plain_directory
from .profiles import Preferences
from .siglip_assets import MODEL_ID, REAL_MODEL_NAMES


PROJECT_ROOT = Path(__file__).absolute().parent.parent


class AppPaths:
    def __init__(self, project_root: Path | None = None):
        self.distributed = project_root is None and bool(getattr(sys, "frozen", False))
        self.project_root = PROJECT_ROOT if project_root is None else project_root
        self.data = (Path(os.environ["LOCALAPPDATA"]) / "Myboru" if self.distributed
                     else self.project_root / "data")
        self.database = self.data / "library.sqlite3"
        self.settings = self.data / "settings.json"
        self.lock = self.data / "app.lock"
        self.thumbnails = self.data / "thumbnails"
        self.models = self.data / "models"
        self.ai_settings = self.data / "ia.json"
        self.real_model_settings = self.data / "modelo-vida-real.json"
        self.view_settings = self.data / "vista.json"
        self.notification_settings = self.data / "notificaciones.json"
        self.move_settings = self.data / "movimientos.json"
        self.source_picker_settings = self.data / "selector-origen.json"
        self.profile_settings = self.data / "perfil.json"
        self.backups = self.data / "backups"

    def prepare(self) -> None:
        require_plain_directory(self.data.parent)
        self.data.mkdir(exist_ok=True)
        require_plain_directory(self.data)
        for path in (
            self.database, self.settings, self.lock, self.ai_settings, self.real_model_settings, self.view_settings,
            self.move_settings, self.source_picker_settings, self.notification_settings, self.profile_settings,
            Path(f"{self.database}-journal"),
            Path(f"{self.database}-wal"), Path(f"{self.database}-shm"),
        ):
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if is_link(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError(f"El archivo de datos debe ser privado y regular: {path}")

    def load_preferences(self, *, migrate=False) -> Preferences | None:
        try:
            value = json.loads(self.profile_settings.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        preferences = Preferences.from_json(value)
        if migrate and isinstance(value, dict) and "theme" in value:
            self.save_preferences(preferences)
        return preferences

    def save_preferences(self, preferences: Preferences) -> None:
        self._save_json(self.profile_settings, asdict(preferences))

    def is_existing_installation(self) -> bool:
        return (not self.distributed and self.models.exists()) or any(path.exists() for path in (
            self.database, self.settings, self.ai_settings, self.view_settings, self.notification_settings,
            self.move_settings, self.source_picker_settings,
        ))

    def load_roots(self) -> list[Path]:
        try:
            roots = json.loads(self.settings.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        if not isinstance(roots, list) or any(not isinstance(root, str) for root in roots):
            raise ValueError("La configuración no contiene una lista de carpetas válida.")
        return [Path(root) for root in roots]

    def load_thumbnail_size(self, default: int) -> int:
        try:
            value = json.loads(self.view_settings.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return default
        return value if type(value) is int else default

    def save_thumbnail_size(self, size: int) -> None:
        self._save_json(self.view_settings, size)

    def load_real_model(self) -> str:
        try:
            value = json.loads(self.real_model_settings.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return MODEL_ID
        return value if isinstance(value, str) and value in REAL_MODEL_NAMES else MODEL_ID

    def save_real_model(self, source: str) -> None:
        if source not in REAL_MODEL_NAMES:
            raise ValueError("Selecciona un modelo disponible para Vida real.")
        self._save_json(self.real_model_settings, source)

    def load_completion_sound(self) -> bool:
        try:
            value = json.loads(self.notification_settings.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return True
        return value if isinstance(value, bool) else True

    def save_completion_sound(self, enabled: bool) -> None:
        self._save_json(self.notification_settings, enabled)

    def load_manual_destinations(self) -> tuple[Path, ...]:
        try:
            value = json.loads(self.move_settings.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ()
        values = [value] if isinstance(value, str) else value
        if not isinstance(values, list):
            return ()
        paths = (Path(item) for item in values if isinstance(item, str))
        return tuple(dict.fromkeys(path for path in paths if path.is_absolute()))[:5]

    def load_manual_destination(self) -> Path | None:
        return next(iter(self.load_manual_destinations()), None)

    def save_manual_destination(self, path: Path) -> None:
        recent = (path, *(item for item in self.load_manual_destinations() if item != path))
        self._save_json(self.move_settings, [str(item) for item in recent[:5]])

    def load_source_picker_folder(self) -> Path | None:
        try:
            path = Path(json.loads(self.source_picker_settings.read_text(encoding="utf-8")))
        except (OSError, TypeError, ValueError):
            return None
        return path if path.is_absolute() else None

    def save_source_picker_folder(self, path: Path) -> None:
        self._save_json(self.source_picker_settings, str(path))

    def save_roots(self, roots: list[Path]) -> None:
        self._save_json(self.settings, [str(root) for root in roots])

    def _save_json(self, target: Path, value) -> None:
        temp_path = None
        try:
            with NamedTemporaryFile(
                dir=self.data, prefix=f"{target.stem}-", suffix=".tmp", delete=False,
                mode="w", encoding="utf-8",
            ) as stream:
                temp_path = Path(stream.name)
                json.dump(value, stream, ensure_ascii=False, indent=2)
            os.replace(temp_path, target)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
