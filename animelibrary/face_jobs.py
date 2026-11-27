"""Run explicit face analysis on an immutable list of catalog selections."""
from dataclasses import dataclass, replace

from .duplicates import content_digest
from .face_models import MODEL, open_engine
from .face_store import eligible_targets, has_run, save_run
from .files import open_original, quick_record, signature
from .indexer import ScanCancelled
from .model_registry import exclusive_inference
from .raster import reduced_image


@dataclass(frozen=True)
class FaceProgress:
    total: int
    processed: int = 0
    analyzed: int = 0
    faces: int = 0
    cached: int = 0
    errors: int = 0
    status: str = "running"
    device: str = ""


def _analyze_image(conn, target, model, engine, check_cancel) -> tuple[bool, int]:
    with open_original(target.path, locked=True) as (stream, record):
        if signature(record) != target.signature:
            raise OSError("El original cambió; vuelve a indexar la ubicación.")
        if has_run(conn, target, model):
            return False, 0
        if content_digest(stream, check_cancel, record.size) != target.digest:
            raise OSError("La huella del original cambió; vuelve a indexar la ubicación.")
        stream.seek(0)
        with reduced_image(stream, record.size, (1600, 1600), orient=True) as source:
            with source.convert("RGB") as image:
                check_cancel()
                faces = engine().analyze(image, check_cancel)
        if signature(quick_record(target.path)) != target.signature:
            raise OSError("El original cambió durante el análisis.")
        return save_run(conn, target, model, engine().device, faces, check_cancel), len(faces)


def analyze_selection(conn, paths, targets, control, report, report_error, *, prefer_cuda=False,
                      model=MODEL, factory=open_engine) -> FaceProgress:
    from .ai_model import ModelUnavailable

    engine = None

    def get_engine():
        nonlocal engine
        if engine is None:
            engine = factory(paths, prefer_cuda)
        return engine

    state = FaceProgress(len(targets))
    report(state)
    try:
        with exclusive_inference():
            for target in targets:
                control.check_cancel()
                try:
                    if eligible_targets(conn, (target.image_id,)) != (target,):
                        raise ValueError("La imagen seleccionada cambió o ya no está disponible.")
                    saved, count = _analyze_image(conn, target, model, get_engine, control.check_cancel)
                    state = replace(state, analyzed=state.analyzed + int(saved),
                                    cached=state.cached + int(not saved),
                                    faces=state.faces + (count if saved else 0))
                except (ScanCancelled, ModelUnavailable):
                    raise
                except Exception as error:
                    report_error(f"{target.path} — {error or type(error).__name__}")
                    state = replace(state, errors=state.errors + 1)
                state = replace(state, processed=state.processed + 1, device=engine.device if engine else "")
                report(state)
    except ScanCancelled:
        state = replace(state, status="cancelled")
    else:
        state = replace(state, status="complete")
    report(state)
    return state
