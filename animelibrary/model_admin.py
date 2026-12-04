"""Audit pinned assets locally and manage the verified WD release channel."""

import hashlib
import json
import os
from dataclasses import dataclass
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from types import SimpleNamespace
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import face_models, pixai_assets, siglip_assets
from .ai_model import (
    AiOptions, MODEL_FILES, MODEL_NAME, WD_SELECTION, WD_VERSIONS, WdModel, import_bundle, load_bundle,
    load_wd_version, wd_selection,
)
from .distribution import model_payload
from .files import open_original, require_plain_directory
from .model_registry import exclusive_inference, missing_model_dependencies
from .tag_store import AI_SOURCE, PIXAI_SOURCE


WD_REVISION = "627aef95638667ddcaa3ac8ae625e88ea5b02f51"
WD_REPOSITORY = "https://huggingface.co/SmilingWolf/wd-swinv2-tagger-v3"
WD_FILES = model_payload()[MODEL_NAME]
CHUNK = 1024 * 1024
BLOCK_LIMIT = 850 * CHUNK


@dataclass(frozen=True, slots=True)
class Model:
    name: str
    job: str
    version: str
    folder: str
    backend: str
    license: str
    origin: str


MODELS = {
    PIXAI_SOURCE: Model("PixAI v1.0", "Etiquetas de Arte digital", pixai_assets.REVISION, pixai_assets.PIXAI_FOLDER,
                       "PyTorch · CPU / CUDA", "Apache 2.0", "https://huggingface.co/pixai-labs/pixai-tagger-v1.0"),
    siglip_assets.MODEL_ID: Model("SigLIP 2 Base", "Clasificación visual y etiquetas de Vida real",
                                siglip_assets.MODEL_REVISION, siglip_assets.MODEL_FOLDER, "PyTorch · CPU / CUDA",
                                "Apache 2.0", f"https://huggingface.co/{siglip_assets.MODEL_ID}"),
    AI_SOURCE: Model("WD SwinV2 v3", "Etiquetas de Arte digital", WD_REVISION, MODEL_NAME,
                    "ONNX Runtime · CPU / CUDA", "Apache 2.0 (revisión oficial)", WD_REPOSITORY),
    "yunet": Model("YuNet 2023mar", "Detección facial", "2023mar", face_models.DIRECTORY,
                   "OpenCV · CPU / CUDA según compilación", "MIT",
                   "https://github.com/opencv/opencv_zoo/tree/main/models/face_detection_yunet"),
    "sface": Model("SFace 2021dec", "Vectores para reconocimiento facial", "2021dec", face_models.DIRECTORY,
                   "OpenCV · CPU / CUDA según compilación", "Apache 2.0",
                   "https://github.com/opencv/opencv_zoo/tree/main/models/face_recognition_sface"),
}


@dataclass(frozen=True, slots=True)
class Installation:
    folder: Path
    version: str
    status: str
    integrity: str
    backend: str


def _local(paths, source):
    model = MODELS[source]
    path = paths.models / model.folder
    if source == AI_SOURCE:
        bundle = load_bundle(paths)
        return (bundle.path, bundle.revision or "v3 · revisión local sin confirmar") if bundle else (path, None)
    if source == PIXAI_SOURCE:
        return path, model.version if pixai_assets.load_pixai(paths) else None
    if source == siglip_assets.MODEL_ID:
        return path, model.version if siglip_assets.installed_siglip(paths) else None
    name = face_models.ASSETS[int(source == "sface")][0]
    return path, model.version if (path / name).is_file() else None


def _backend(source):
    if source in ("yunet", "sface"):
        missing = tuple(name for name in ("cv2", "numpy") if find_spec(name) is None)
    else:
        missing = missing_model_dependencies(source)
    return MODELS[source].backend + (" · Faltan " + ", ".join(missing) if missing else " · Dependencias presentes")


def installation(paths, source):
    try:
        folder, version = _local(paths, source)
    except (OSError, ValueError, KeyError, TypeError) as error:
        return Installation(paths.models / MODELS[source].folder, "—", "Requiere revisión", str(error), _backend(source))
    return Installation(folder, version or "—", "Instalado" if version else "Pendiente de instalar",
                        "Pendiente de verificación" if version else "—", _backend(source))


def _check_files(folder, expected, checkpoint):
    require_plain_directory(folder)
    for name, (size, reference) in expected.items():
        with open_original(folder / name, locked=True) as (stream, record):
            if size is not None and record.size != size:
                raise ValueError(f"El tamaño de {name} no coincide con el esperado.")
            digest = hashlib.sha256() if len(reference) == 64 else hashlib.sha1(usedforsecurity=False)
            if len(reference) == 40:
                digest.update(f"blob {record.size}\0".encode("ascii"))
            while block := stream.read(CHUNK):
                checkpoint()
                digest.update(block)
            if digest.hexdigest() != reference:
                raise ValueError(f"No coincide la huella de {name}.")


def _check_wd_receipt(bundle, checkpoint):
    digest = hashlib.sha256()
    for filename in MODEL_FILES:
        digest.update(filename.encode("ascii") + b"\0")
        with open_original(bundle.path / filename, locked=True) as (stream, _):
            while block := stream.read(CHUNK):
                checkpoint()
                digest.update(block)
    if digest.hexdigest() != bundle.fingerprint:
        raise ValueError("El contenido del modelo WD difiere del registro de importación.")


def _probe_runtime(paths, source):
    compatibility = _backend(source)
    if " · Faltan " in compatibility:
        return compatibility
    if source == AI_SOURCE:
        _compatible(load_bundle(paths))
        runtime = import_module("onnxruntime")
        return "ONNX Runtime · CPU verificada" + (
            " · proveedor CUDA anunciado" if "CUDAExecutionProvider" in runtime.get_available_providers() else ""
        )
    if source in ("yunet", "sface"):
        runtime = import_module("cv2")
        api = "FaceDetectorYN" if source == "yunet" else "FaceRecognizerSF"
        if not hasattr(runtime, api):
            raise ValueError(f"OpenCV carece de la API {api}.")
        return "OpenCV · API local comprobada"
    runtime = import_module("torch")
    import_module("torchvision")
    import_module("transformers")
    return "PyTorch · CPU disponible" + (" · CUDA disponible" if runtime.cuda.is_available() else "")


def verify_installation(paths, source, checkpoint=lambda: None, *, probe=_probe_runtime):
    folder, version = _local(paths, source)
    if version is None:
        return installation(paths, source)
    status = "Coincide con el origen verificado"
    if source == AI_SOURCE:
        _check_wd_receipt(load_bundle(paths), checkpoint)
        try:
            _check_files(folder, WD_FILES, checkpoint)
            version = WD_REVISION
        except ValueError:
            status = "Coincide con la importación local · origen oficial no confirmado"
    else:
        if source == PIXAI_SOURCE:
            pixai_assets.official_assets()
        checks = model_payload()[MODELS[source].folder]
        if source in ("yunet", "sface"):
            name = face_models.ASSETS[int(source == "sface")][0]
            checks = {name: checks[name]}
        _check_files(folder, checks, checkpoint)
    checkpoint()
    try:
        with exclusive_inference():
            backend = probe(paths, source)
    except (OSError, ValueError, RuntimeError, ImportError) as error:
        return Installation(folder, version, "Requiere revisión", status, f"Entorno no compatible · {error}")
    return Installation(folder, version, "Instalado" if " · Faltan " not in backend else "Requiere revisión", status, backend)


class TrustedRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        target = urlsplit(new_url)
        host = target.hostname or ""
        if target.scheme != "https" or not (host == "huggingface.co" or host.endswith((".huggingface.co", ".hf.co"))):
            raise ValueError("La fuente redirigió a una ubicación no autorizada.")
        redirected = super().redirect_request(request, fp, code, message, headers, new_url)
        if redirected is not None:
            redirected.method = request.get_method()
        return redirected


def request_file(name, method):
    url = f"{WD_REPOSITORY}/resolve/{WD_REVISION}/{name}"
    return build_opener(TrustedRedirect()).open(Request(url, method=method, headers={"User-Agent": "Myboru"}), timeout=20)


def discover_wd(paths, checkpoint=lambda: None, *, transport=request_file):
    bundle = load_bundle(paths)
    if bundle is not None:
        try:
            _check_files(bundle.path, WD_FILES, checkpoint)
        except ValueError:
            pass
        else:
            return None
    sizes = {}
    for name, (expected, _) in WD_FILES.items():
        checkpoint()
        with transport(name, "HEAD") as response:
            size = int(response.headers.get("Content-Length", 0))
        if not 0 < size <= BLOCK_LIMIT or (expected is not None and size != expected):
            raise ValueError(f"La fuente no confirmó el tamaño esperado de {name}.")
        sizes[name] = size
    return sizes


def _compatible(bundle):
    engine = WdModel(bundle, AiOptions(device="cpu"))
    engine.close()


def _publish_wd(paths, active, previous):
    with NamedTemporaryFile(dir=paths.models, delete=False, mode="w", encoding="utf-8") as stream:
        pointer = Path(stream.name)
        json.dump({"active": active, "previous": previous}, stream)
    try:
        os.replace(pointer, paths.models / WD_SELECTION)
    finally:
        pointer.unlink(missing_ok=True)


def install_wd(paths, sizes, checkpoint, progress, *, transport=request_file, validate=_compatible):
    if set(sizes) != set(WD_FILES) or any(
        not 0 < sizes[name] <= BLOCK_LIMIT or (expected is not None and sizes[name] != expected)
        for name, (expected, _) in WD_FILES.items()
    ):
        raise ValueError("El plan de descarga no coincide con la revisión aprobada.")
    with exclusive_inference():
        paths.models.mkdir(exist_ok=True)
        require_plain_directory(paths.models)
        current = wd_selection(paths)["active"]
        original = load_bundle(paths)
        versions = paths.models / WD_VERSIONS
        versions.mkdir(exist_ok=True)
        require_plain_directory(versions)
        destination = versions / WD_REVISION
        with TemporaryDirectory(dir=paths.models, prefix=".wd-update-") as directory:
            stage = Path(directory)
            received = 0
            total = sum(sizes.values())
            for name in WD_FILES:
                checkpoint()
                with transport(name, "GET") as source, (stage / name).open("xb") as out:
                    written = 0
                    while block := source.read(CHUNK):
                        checkpoint()
                        written += len(block)
                        if written > sizes[name]:
                            raise ValueError(f"La descarga de {name} excede el tamaño confirmado.")
                        out.write(block)
                        received += len(block)
                        progress(received, total)
            _check_files(stage, {name: (sizes[name], digest) for name, (_, digest) in WD_FILES.items()}, checkpoint)
            staged = import_bundle(SimpleNamespace(models=stage / "models", data=stage), stage)
            validate(staged)
            checkpoint()
            if destination.exists():
                previous_install = load_wd_version(paths, WD_REVISION)
                _check_files(previous_install.path, WD_FILES, checkpoint)
            else:
                staged.path.rename(destination)
            # The pointer is the only activation step. Both versions remain on disk.
            if original is None or original.path != destination:
                _publish_wd(paths, WD_REVISION, current)
    return installation(paths, AI_SOURCE)


def can_restore_wd(paths):
    selection = wd_selection(paths)
    return "previous" in selection and load_wd_version(paths, selection["previous"]) is not None


def restore_wd(paths, checkpoint, *, validate=_compatible):
    with exclusive_inference():
        selection = wd_selection(paths)
        if not can_restore_wd(paths):
            raise ValueError("No hay una versión anterior de WD que se pueda restaurar.")
        revision = selection["previous"]
        previous = load_wd_version(paths, revision)
        _check_wd_receipt(previous, checkpoint)
        if revision == WD_REVISION:
            _check_files(previous.path, WD_FILES, checkpoint)
        validate(previous)
        checkpoint()
        _publish_wd(paths, revision, selection["active"])
    return installation(paths, AI_SOURCE)
