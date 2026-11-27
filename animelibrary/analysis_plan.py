"""Freeze the scope for an explicit analysis, then run its visual and facial phases."""
import json
from dataclasses import dataclass, replace
from time import monotonic

from .ai_model import ModelUnavailable
from .analysis_jobs import AnalysisJob, AnalysisProgress, IN_SCOPE
from .database import Catalog, RESUMABLE
from .face_jobs import analyze_selection
from .face_models import MODEL
from .face_store import ELIGIBLE, scope_targets
from .files import path_key
from .indexer import Indexer
from .locations import configured, refresh_status
from .model_registry import exclusive_inference
from .organization import REVIEW_JOIN, VIEW_STATE


@dataclass(frozen=True)
class AnalysisPlan:
    roles: tuple[str, ...] = ("source",)
    states: tuple[str, ...] = ()
    selection: tuple[int, ...] | None = None
    scan_sources: bool = False
    run_type: bool = True
    run_labels: bool = True
    faces: bool = False
    repeat: bool = False

    @property
    def needs_confirmation(self):
        return self.repeat or self.selection is not None


@dataclass(frozen=True)
class PlanCounts:
    eligible: int
    identified: int
    review: int
    unclassified: int
    unidentified: int
    visual: int
    facial: int
    use_siglip: bool
    use_specialist: bool


def _select(conn, plan):
    conn.execute("""CREATE TEMP TABLE IF NOT EXISTS unified_selection (
        id INTEGER PRIMARY KEY, digest BLOB NOT NULL, image_type TEXT NOT NULL, organization_state INTEGER NOT NULL
    )""")
    args = {
        "roles": json.dumps(plan.roles), "states": json.dumps(plan.states),
        "selection": None if plan.selection is None else json.dumps(plan.selection),
    }
    with conn:
        conn.execute("DELETE FROM unified_selection")
        conn.execute(f"""INSERT INTO unified_selection
            SELECT id,sha256,image_type,organization_state FROM (
                SELECT i.id,i.sha256,i.image_type,{VIEW_STATE} AS organization_state
                FROM images i {REVIEW_JOIN} WHERE {IN_SCOPE}
                AND i.location_id IN (SELECT id FROM locations WHERE role IN (SELECT value FROM json_each(:roles)))
                AND (:selection IS NULL OR i.id IN (SELECT value FROM json_each(:selection)))
            )
            WHERE json_array_length(:states)=0
               OR (organization_state=0 AND 'identified' IN (SELECT value FROM json_each(:states)))
               OR (organization_state=1 AND 'review' IN (SELECT value FROM json_each(:states)))
               OR (image_type='unclassified' AND 'unclassified' IN (SELECT value FROM json_each(:states)))""", args)


def _index_sources(conn, paths, control, report, log):
    refresh_status(conn)
    sources = tuple(item.path for item in configured(conn) if item.role == "source" and item.status == "available")
    if not sources:
        log("No hay rutas de origen disponibles.")
        return
    catalog = Catalog(conn)
    latest = catalog.latest()
    resume_id = None
    if latest is not None and latest.status in RESUMABLE:
        if {path_key(root) for root in latest.roots} != {path_key(root) for root in sources}:
            log("Se usará el índice actual de las rutas de origen. Hay un escaneo pendiente de otras ubicaciones.")
            return
        resume_id = latest.id

    def progress(state):
        status = {"paused": "paused", "cancelled": "cancelled"}.get(state.status, "running")
        report(AnalysisProgress(0, phase="index", status=status, processed=state.visited,
                                phase_total=state.queued, indexed=state.indexed, errors=state.errors))

    result = Indexer(catalog, paths.data, control, progress, source_only=True).run(sources, resume_id=resume_id)
    if result.errors:
        log(f"La búsqueda en rutas de origen registró {result.errors} errores. Consulta Ubicaciones.")
    control.check_cancel()


def run_plan(conn, paths, plan, control, report, log, confirm, *, options, bundle,
             make_siglip, make_specialist, art_enabled, prefer_cuda=False, analyze_faces=analyze_selection):
    if plan.scan_sources:
        _index_sources(conn, paths, control, report, log)
    control.check_cancel()
    _select(conn, plan)
    job = AnalysisJob(
        conn, control, report, log, options=options, bundle=bundle, make_siglip=make_siglip,
        make_specialist=make_specialist, scope_table=True, art_enabled=art_enabled,
        run_type=plan.run_type, run_labels=plan.run_labels,
        force_type=plan.repeat and plan.run_type, force_labels=plan.repeat and plan.run_labels,
    )
    visual_total = job.prepare()
    facial = scope_targets(conn, MODEL)[0] if plan.faces else 0
    eligible = conn.execute(f"""SELECT count(*) FROM unified_selection u JOIN images i ON i.id=u.id
        WHERE i.id IN (SELECT id FROM analysis_scope)
           OR (? AND ({ELIGIBLE}) AND NOT EXISTS (
               SELECT 1 FROM face_runs r WHERE r.image_id=i.id AND r.digest=i.sha256
               AND r.model=? AND r.model_version=?))""", (plan.faces, MODEL.name, MODEL.version)).fetchone()[0]
    counts = conn.execute("""SELECT count(*) FILTER(WHERE organization_state=0),
        count(*) FILTER(WHERE organization_state=1),count(*) FILTER(WHERE image_type='unclassified'),
        count(*) FILTER(WHERE organization_state=2) FROM unified_selection""").fetchone()
    hints = conn.execute("""SELECT
        EXISTS(SELECT 1 FROM analysis_scope s JOIN unified_selection u ON u.id=s.id
               WHERE s.need_type OR (s.need_general AND u.image_type='real_life')),
        EXISTS(SELECT 1 FROM analysis_scope s JOIN unified_selection u ON u.id=s.id
               WHERE s.need_type OR u.image_type='digital_art')""").fetchone()
    preview = PlanCounts(eligible, *counts, visual_total, facial, bool(hints[0]),
                         bool(plan.run_labels and art_enabled and hints[1]))
    if plan.needs_confirmation and not confirm(preview):
        return AnalysisProgress(eligible, phase="done", status="cancelled" if eligible else "empty")
    if not eligible:
        return AnalysisProgress(0, phase="done", status="empty")
    progress = AnalysisProgress(eligible, phase="done", status="complete")

    if visual_total:
        def visual_progress(state):
            if state.phase != "done":
                report(replace(state, total=eligible))
        job.report = visual_progress
        try:
            with exclusive_inference():
                progress = replace(job.run(visual_total), total=eligible)
        except ModelUnavailable as error:
            log(str(error))
            progress = replace(job.progress, total=eligible, phase="done", status="partial",
                               errors=job.progress.errors + 1)
    if progress.status == "cancelled" or not plan.faces:
        return progress

    face_total, targets = scope_targets(conn, MODEL)
    if not face_total:
        return progress
    last_report = 0.0

    def facial_progress(state):
        nonlocal last_report
        now = monotonic()
        if state.status != "running" or state.processed == 0 or now - last_report >= .15:
            status = "running" if state.status == "complete" else state.status
            report(replace(progress, phase="faces", status=status, phase_total=face_total,
                           processed=state.processed, facial=state.analyzed, faces=state.faces,
                           errors=progress.errors + state.errors))
            last_report = now

    try:
        result = analyze_faces(conn, paths, targets, control, facial_progress, log, prefer_cuda=prefer_cuda,
                               total=face_total)
    except ModelUnavailable as error:
        log(str(error))
        return replace(progress, phase="done", status="partial", errors=progress.errors + 1)
    cancelled = result.status == "cancelled"
    return replace(progress, phase="done", status="cancelled" if cancelled else progress.status,
                   phase_total=face_total if cancelled else eligible,
                   processed=result.processed if cancelled else eligible,
                   facial=result.analyzed, faces=result.faces, errors=progress.errors + result.errors)
