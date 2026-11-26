from contextlib import contextmanager
from pathlib import Path
from threading import Lock

from .ai_model import ModelUnavailable, WdModel, import_bundle, load_bundle
from .pixai_assets import import_pixai, load_pixai
from .pixai_client import PixaiModel
from .tag_store import AI_SOURCE, MODEL_NAMES, PIXAI_SOURCE


_MODEL_SLOT = Lock()
INFERENCE_TABLES = {AI_SOURCE: "tag_inference", PIXAI_SOURCE: "pixai_inference"}


def model_bundle(paths, source):
    return load_pixai(paths) if source == PIXAI_SOURCE else load_bundle(paths)


def import_model(paths, source, location: Path):
    return import_pixai(paths, location) if source == PIXAI_SOURCE else import_bundle(paths, location)


def open_model(bundle, options):
    return PixaiModel(bundle, options) if bundle.source == PIXAI_SOURCE else WdModel(bundle, options)


def installed_bundle(paths, source):
    bundle = model_bundle(paths, source)
    if bundle is None:
        raise ModelUnavailable(f"Importa {MODEL_NAMES[source]} en Configuración.")
    return bundle


@contextmanager
def exclusive_inference():
    if not _MODEL_SLOT.acquire(blocking=False):
        raise ModelUnavailable("Hay otra inferencia activa. Espera a que termine o cancélala.")
    try:
        yield
    finally:
        _MODEL_SLOT.release()
