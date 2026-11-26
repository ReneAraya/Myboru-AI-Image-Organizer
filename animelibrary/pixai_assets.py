import json
import os
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

from .ai_model import Bundle
from .config import AppPaths
from .files import open_original, quick_record, require_plain_directory, signature
from .tag_store import PIXAI_SOURCE


PIXAI_FOLDER = "pixai-tagger-v1.0"
WEIGHTS = "model.safetensors"
WEIGHTS_SHA256 = "f29e475205cbcbc25b52a075840c7809d6215be15f45375113ba09c49bf90292"
REVISION = "9fe10addf9326e292da8a85a98ea74cd91b41771"
OFFICIAL = Path(__file__).with_name("pixai_official")
OFFICIAL_HASHES = {
    "config.json": "f8a19b38661c37dc5fd519f2137be70f6f897972021b4ebc17b7d35a0e27b9dd",
    "preprocessor_config.json": "20451575e627950993de7b00641d5b263eceb3e7436e4ad518fea2411b60e49d",
    "tagger_pipeline.py": "3431279fdfff234f62664999fc1fe6bb20f1e8756f7435d0e165ebd4456f7fcd",
}


def official_assets() -> tuple[dict, dict]:
    """Check the pinned local revision before importing its Python module."""
    require_plain_directory(OFFICIAL)
    items = {}
    for name, expected in OFFICIAL_HASHES.items():
        with open_original(OFFICIAL / name) as (stream, record):
            if not record.size or record.size > 1024 * 1024:
                raise ValueError(f"Tamaño inesperado para el archivo oficial {name}.")
            contents = stream.read()
        if sha256(contents).hexdigest() != expected:
            raise ValueError(f"No coincide el SHA-256 del archivo oficial {name}.")
        if name.endswith(".json"):
            items[name] = json.loads(contents)
    return items["config.json"], items["preprocessor_config.json"]


def load_pixai(paths: AppPaths) -> Bundle | None:
    folder = paths.models / PIXAI_FOLDER
    weights = folder / WEIGHTS
    manifest = folder / "verified.json"
    if not weights.exists():
        return None
    require_plain_directory(folder)
    if not manifest.exists():
        raise ValueError("Los pesos de PixAI están presentes y pendientes de verificación local.")
    with open_original(manifest) as (stream, info):
        if info.size > 8192:
            raise ValueError("El registro de integridad de PixAI tiene un tamaño inesperado.")
        entry = json.load(stream)
    if (
        entry.get("sha256") != WEIGHTS_SHA256 or
        entry.get("signature") != list(signature(quick_record(weights)))
    ):
        raise ValueError("Los pesos de PixAI cambiaron. Vuelve a verificarlos en Configuración.")
    return Bundle(folder, WEIGHTS_SHA256, PIXAI_SOURCE)


def import_pixai(paths: AppPaths, source: Path) -> Bundle:
    official_assets()
    folder = paths.models / PIXAI_FOLDER
    require_plain_directory(paths.data)
    paths.models.mkdir(exist_ok=True)
    require_plain_directory(paths.models)
    folder.mkdir(exist_ok=True)
    require_plain_directory(folder)
    target = folder / WEIGHTS
    if target.exists():
        source = target

    temporary = None
    try:
        with open_original(source) as (stream, info):
            if not 1_900_000_000 <= info.size <= 2_000_000_000:
                raise ValueError("El tamaño de los pesos de PixAI no coincide con la edición oficial.")
            digest = sha256()
            if source == target:
                while block := stream.read(4 * 1024 * 1024):
                    digest.update(block)
            else:
                with NamedTemporaryFile(dir=folder, suffix=".part", delete=False) as output:
                    temporary = Path(output.name)
                    while block := stream.read(4 * 1024 * 1024):
                        digest.update(block)
                        output.write(block)
            if digest.hexdigest() != WEIGHTS_SHA256 or signature(quick_record(source)) != signature(info):
                raise ValueError("Los pesos no coinciden con el SHA-256 de PixAI v1.0.")
        if temporary is not None:
            if target.exists():
                raise FileExistsError("Ya existe un archivo de pesos. Selecciona la verificación local.")
            temporary.rename(target)
            temporary = None

        entry = {"sha256": WEIGHTS_SHA256, "signature": signature(quick_record(target))}
        with NamedTemporaryFile(dir=folder, mode="w", encoding="utf-8", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(entry, stream)
        os.replace(temporary, folder / "verified.json")
        return Bundle(folder, WEIGHTS_SHA256, PIXAI_SOURCE)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
