"""Run explicit face analysis on an immutable list of catalog selections."""
from dataclasses import dataclass, replace
from time import perf_counter

from .duplicates import content_digest
from .face_matching import KnownPeople
from .face_models import MODEL, open_engine
from .face_store import eligible_targets, has_run, prepare_groups, save_run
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
    elapsed: float = 0.0
    detection_seconds: float = 0.0
    extraction_seconds: float = 0.0


def _analyze_image(conn, target, model, engine, references, check_cancel, started, timings) -> tuple[bool, int]:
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
                faces = engine().analyze(image, check_cancel, timings=timings)
        if signature(quick_record(target.path)) != target.signature:
            raise OSError("El original cambió durante el análisis.")
        count = save_run(conn, target, model, engine().device, faces, check_cancel,
                         people=references(), timings=timings, started=started)
        return count is not None, count or 0


def analyze_selection(conn, paths, targets, control, report, report_error, *, prefer_cuda=False,
                      model=MODEL, factory=open_engine, total=None) -> FaceProgress:
    from .ai_model import ModelUnavailable

    engine = people = None
    started = perf_counter()

    def get_engine():
        nonlocal engine
        if engine is None:
            engine = factory(paths, prefer_cuda)
        return engine

    def get_people():
        nonlocal people
        if people is None:
            prepare_groups(conn, model, control.check_cancel)
            people = KnownPeople.load(conn, model, control.check_cancel)
        return people

    state = FaceProgress(len(targets) if total is None else total)
    report(state)
    try:
        with exclusive_inference():
            for target in targets:
                control.checkpoint(lambda: report(replace(state, status="paused")))
                image_started = perf_counter()
                timings = {}
                try:
                    if eligible_targets(conn, (target.image_id,)) != (target,):
                        raise ValueError("La imagen seleccionada cambió o ya no está disponible.")
                    saved, count = _analyze_image(conn, target, model, get_engine, get_people,
                                                  control.check_cancel, image_started, timings)
                    state = replace(state, analyzed=state.analyzed + int(saved),
                                    cached=state.cached + int(not saved),
                                    faces=state.faces + (count if saved else 0))
                except (ScanCancelled, ModelUnavailable):
                    raise
                except Exception as error:
                    elapsed = perf_counter() - image_started
                    report_error(f"{target.path} · {elapsed:.2f} s — {error or type(error).__name__}")
                    state = replace(state, errors=state.errors + 1)
                state = replace(state, processed=state.processed + 1, device=engine.device if engine else "",
                                elapsed=perf_counter() - started,
                                detection_seconds=state.detection_seconds + timings.get("detection_ms", 0) / 1000,
                                extraction_seconds=state.extraction_seconds + timings.get("extraction_ms", 0) / 1000)
                report(state)
    except ScanCancelled:
        state = replace(state, status="cancelled")
    else:
        state = replace(state, status="complete")
    report(state)
    return state
