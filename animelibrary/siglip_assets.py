"""Install the pinned Google SigLIP 2 checkpoint only on explicit request."""

import hashlib
import json
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import Request, urlopen

from .files import open_original, quick_record, require_plain_directory, signature


MODEL_ID = "google/siglip2-base-patch16-224"
REAL_MODEL_NAMES = {MODEL_ID: "SigLIP 2 Base"}
MODEL_REVISION = "75de2d55ec2d0b4efc50b3e9ad70dba96a7b2fa2"
MODEL_FOLDER = "siglip2-base-patch16-224"
# Git blob IDs for small files and upstream LFS SHA-256 for binary objects.
FILES = {
    "config.json": (253, "c8cd2a20e58a738f44f267ae19f9568ff1095698"),
    "preprocessor_config.json": (394, "2e52d8e8492b5c496ae04c37bfa09760469fb18b"),
    "special_tokens_map.json": (636, "8d6368f7e735fbe4781bf6e956b7c6ad0586df80"),
    "tokenizer_config.json": (47164, "d97c5412159422c3b56fbc99076b1dcc25dd7856"),
    "tokenizer.json": (34363039, "cb9140fae3ac5122c972d37adf83e1248471a38147ad76f8215c8872c6fd8322"),
    "tokenizer.model": (4241003, "61a7b147390c64585d6c3543dd6fc636906c9af3865a5548f27f31aee1d4c8e2"),
    "model.safetensors": (1500800904, "612923381c76ec5a9bed335d1c48827e3f2e506ac31b044b63b2031fadee6a0b"),
}
TOTAL_BYTES = sum(size for size, _ in FILES.values())


def _signatures(folder):
    return {name: list(signature(quick_record(folder / name))) for name in FILES}


def installed_siglip(paths):
    folder = paths.models / MODEL_FOLDER
    if not folder.exists():
        return None
    require_plain_directory(paths.models)
    require_plain_directory(folder)
    manifest = folder / "verified.json"
    quick_record(manifest)
    receipt = json.loads(manifest.read_text(encoding="utf-8"))
    if (not isinstance(receipt, dict) or receipt.get("revision") != MODEL_REVISION
            or receipt.get("files") != _signatures(folder)):
        raise ValueError("Los archivos de SigLIP 2 cambiaron después de su instalación verificada.")
    return folder


@contextmanager
def _model_file(name, source):
    if source is not None:
        with open_original(source / name, locked=True) as (stream, _):
            yield stream
    else:
        url = f"https://huggingface.co/{MODEL_ID}/resolve/{MODEL_REVISION}/{name}?download=true"
        request = Request(url, headers={"User-Agent": "Myboru/SigLIP2"})
        with urlopen(request, timeout=45) as response:
            yield response


def install_siglip(paths, progress=lambda _received, _total: None, *, source=None):
    existing = installed_siglip(paths)
    if existing is not None:
        return existing
    paths.prepare()
    paths.models.mkdir(exist_ok=True)
    require_plain_directory(paths.models)
    destination = paths.models / MODEL_FOLDER
    received = 0
    with TemporaryDirectory(dir=paths.models, prefix=".siglip2-") as directory:
        folder = Path(directory) / MODEL_FOLDER
        folder.mkdir()
        for name, (size, expected) in FILES.items():
            digest = hashlib.sha256() if len(expected) == 64 else hashlib.sha1(usedforsecurity=False)
            if len(expected) == 40:
                digest.update(f"blob {size}\0".encode("ascii"))
            written = 0
            with _model_file(name, source) as response, (folder / name).open("xb") as output:
                while block := response.read(1024 * 1024):
                    written += len(block)
                    if written > size:
                        raise OSError(f"El tamaño de {name} supera el publicado.")
                    digest.update(block)
                    output.write(block)
                    received += len(block)
                    progress(received, TOTAL_BYTES)
            if written != size or digest.hexdigest() != expected:
                raise OSError(f"No coincide la integridad del archivo oficial {name}.")
        # Publish only after every pinned file has been verified.
        (folder / "verified.json").write_text(
            json.dumps({"revision": MODEL_REVISION, "files": _signatures(folder)}), encoding="utf-8",
        )
        folder.rename(destination)
    # NTFS may update changed_ns after moving the directory. Verify from the final paths.
    return installed_siglip(paths)
