"""Offline verification and provisioning for the Windows onedir model payload."""
import hashlib
import json
from importlib.metadata import distributions
from pathlib import Path

from .ai_model import MODEL_NAME as WD_FOLDER, import_bundle
from .face_models import ASSETS, DIRECTORY, import_weights
from .files import open_original, require_plain_directory
from .pixai_assets import PIXAI_FOLDER, WEIGHTS, WEIGHTS_SHA256, import_pixai
from .siglip_assets import FILES as SIGLIP_FILES, MODEL_FOLDER as SIGLIP_FOLDER, install_siglip


MANIFEST = "asset-manifest.json"
WD_MODEL_SHA256 = "e6774bff34d43bd49f75a47db4ef217dce701c9847b546523eb85ff6dbba1db1"
WD_TAGS_SHA256 = "298633d94d0031d2081c0893f29c82eab7f0df00b08483ba8f29d1e979441217"


def model_payload():
    return {
        DIRECTORY: {name: (size, digest) for name, size, digest in ASSETS},
        SIGLIP_FOLDER: SIGLIP_FILES,
        WD_FOLDER: {"model.onnx": (None, WD_MODEL_SHA256), "selected_tags.csv": (308468, WD_TAGS_SHA256)},
        PIXAI_FOLDER: {WEIGHTS: (None, WEIGHTS_SHA256)},
    }


def verify_payload(root):
    """Validate only the allowlisted model assets. Settings and catalogs are never packaged."""
    require_plain_directory(root)
    files = []
    for group, assets in model_payload().items():
        for name, (size, expected) in assets.items():
            file = root / group / name
            with open_original(file, locked=True) as (stream, record):
                if size is not None and record.size != size:
                    raise ValueError(f"El tamaño de {group}/{name} no coincide con el publicado.")
                if len(expected) == 40:
                    digest = hashlib.sha1(usedforsecurity=False)
                    digest.update(f"blob {size}\0".encode("ascii"))
                    while block := stream.read(1024 * 1024):
                        digest.update(block)
                else:
                    digest = hashlib.file_digest(stream, "sha256")
                if digest.hexdigest() != expected:
                    raise ValueError(f"La huella de {group}/{name} no coincide.")
            files.append((file, group, record.size))
    return files


def dependency_inventory():
    result = []
    for package in distributions():
        meta = package.metadata
        result.append({
            "name": meta["Name"], "version": package.version,
            "license": meta.get("License-Expression") or meta.get("License") or "",
            "classifiers": [item for item in meta.get_all("Classifier", ()) if item.startswith("License ::")],
        })
    return sorted(result, key=lambda item: item["name"].casefold())


def install_payload(paths, root):
    """Called explicitly by the installer, with Myboru's data lock held."""
    with open_original(root / MANIFEST, locked=True) as (stream, record):
        if record.size > 8192:
            raise ValueError("El manifiesto del instalador excede el tamaño esperado.")
        manifest = json.load(stream)
    if not isinstance(manifest, dict) or manifest.get("version") != 1:
        raise ValueError("Versión incompatible del manifiesto de modelos.")
    verify_payload(root)
    paths.prepare()
    import_weights(paths, tuple(root / DIRECTORY / asset[0] for asset in ASSETS))
    install_siglip(paths, source=root / SIGLIP_FOLDER)
    import_bundle(paths, root / WD_FOLDER)
    import_pixai(paths, root / PIXAI_FOLDER / WEIGHTS)
