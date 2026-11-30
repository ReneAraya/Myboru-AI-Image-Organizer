"""Freeze the scope for an explicit analysis, then run its visual and facial phases."""
import json
from dataclasses import dataclass, replace
from time import monotonic

from .ai_model import ModelUnavailable
from .analysis_jobs import AnalysisJob, AnalysisProgress, IN_SCOPE
from .analysis_timing import AnalysisTiming, active, count, ram_peak, span, timed
from .database import Catalog, RESUMABLE
from .face_jobs import analyze_selection
from .face_models import MODEL
from .face_store import ELIGIBLE, scope_targets
from .files import path_key
from .indexer import Indexer, ScanCancelled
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


def initial_steps(plan):
    operations = (
        ("discover", plan.scan_sources), ("index", plan.scan_sources),
        ("type", plan.run_type), ("labels", plan.run_labels), ("faces", plan.faces), ("save", True),
    )
    return {name: "pending" if enabled else "skipped" for name, enabled in operations}


@timed("sqlite_write")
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


@timed("index")
def _index_sources(conn, paths, control, report, log):
    with span("sqlite_write"):
        refresh_status(conn)
    with span("sqlite_read"):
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
        work = ("discover", "index") if state.phase == "index" or state.indexed else ("discover",)
        report(AnalysisProgress(0, phase="index", status=status, processed=state.visited,
                                indexed=state.indexed, errors=state.errors, work=work))

    result = Indexer(catalog, paths.data, control, progress, source_only=True).run(sources, resume_id=resume_id)
    log(result.metrics.summary())
    previous = latest if resume_id is not None else None
    for name in ("new", "modified", "unchanged"):
        amount = getattr(result.metrics, name) - (getattr(previous.metrics, name) if previous else 0)
        count("Indexación", name, amount)
    count("Indexación", "encountered", result.found - (previous.found if previous else 0))
    count("Indexación", "directories", result.visited - (previous.visited if previous else 0))
    count("Indexación", "indexed", result.indexed - (previous.indexed if previous else 0))
    if (trace := active()) is not None:
        for name in ("headers", "hashing"):
            seconds = getattr(result.metrics, name) - (getattr(previous.metrics, name) if previous else 0)
            trace.detail(name, "Indexación", int(seconds * 1_000_000_000))
    if result.errors:
        log(f"La búsqueda en rutas de origen registró {result.errors} errores. Consulta Ubicaciones.")
    return result


def run_plan(conn, paths, plan, control, report, log, confirm, *, options, bundle,
             make_siglip, make_specialist, art_enabled, prefer_cuda=False, analyze_faces=analyze_selection):
    trace = active()
    if trace is not None:
        return _run_plan(conn, paths, plan, control, report, log, confirm, options, bundle,
                         make_siglip, make_specialist, art_enabled, prefer_cuda, analyze_faces)
    trace = AnalysisTiming()
    with trace.activate():
        try:
            result = _run_plan(conn, paths, plan, control, report, log, confirm, options, bundle,
                               make_siglip, make_specialist, art_enabled, prefer_cuda, analyze_faces)
        except ScanCancelled:
            result = AnalysisProgress(0, phase="done", status="cancelled")
    trace.peak("RAM proceso · Myboru", ram_peak())
    return replace(result, timing=trace.snapshot())


@timed("sqlite_read")
def _plan_counts(conn, plan):
    facial = scope_targets(conn, MODEL)[0] if plan.faces else 0
    eligible = conn.execute(f"""SELECT count(*) FROM unified_selection u JOIN images i ON i.id=u.id
        WHERE i.id IN (SELECT id FROM analysis_scope)
           OR (? AND ({ELIGIBLE}) AND NOT EXISTS (
               SELECT 1 FROM face_runs r WHERE r.image_id=i.id AND r.digest=i.sha256
               AND r.model=? AND r.model_version=?))""", (plan.faces, MODEL.name, MODEL.version)).fetchone()[0]
    counts = conn.execute("""SELECT count(*) FILTER(WHERE organization_state=0),
        count(*) FILTER(WHERE organization_state=1),count(*) FILTER(WHERE image_type='unclassified'),
        count(*) FILTER(WHERE organization_state=2), count(*) FROM unified_selection""").fetchone()
    hints = conn.execute("""SELECT
        EXISTS(SELECT 1 FROM analysis_scope s JOIN unified_selection u ON u.id=s.id
               WHERE s.need_type OR (s.need_general AND u.image_type='real_life')),
        EXISTS(SELECT 1 FROM analysis_scope s JOIN unified_selection u ON u.id=s.id
               WHERE s.need_type OR u.image_type='digital_art')""").fetchone()
    count("", "scope", counts[4])
    count("", "eligible", eligible)
    count("", "omitted", counts[4] - eligible)
    return eligible, counts[:4], facial, hints


def _run_plan(conn, paths, plan, control, report, log, confirm, options, bundle,
              make_siglip, make_specialist, art_enabled, prefer_cuda, analyze_faces):
    report = timed("progress")(report)
    log = timed("log")(log)
    stages = initial_steps(plan)
    model_times = {}
    scan_errors = 0
    indexed = 0

    def mark(names, state):
        for name in names:
            stages[name] = state

    def snapshot(state):
        return replace(state, steps=tuple(stages.values()), model_times=tuple(model_times.items()), indexed=indexed or state.indexed)

    def finish(state):
        if state.status != "cancelled":
            mark((name for name, value in stages.items() if value == "pending"), "skipped")
        if model_times:
            log("Tiempo de llamadas a modelos · " + " · ".join(
                f"{name} {elapsed:.2f} s" for name, elapsed in model_times.items()
            ))
        count("", "errors", state.errors)
        return snapshot(state)

    if plan.scan_sources:
        def scan_progress(state):
            mark(state.work, "cancelled" if state.status == "cancelled" else "active")
            report(snapshot(state))

        mark(("discover",), "active")
        report(snapshot(AnalysisProgress(0, phase="index")))
        scan = _index_sources(conn, paths, control, scan_progress, log)
        if scan is None:
            mark(("discover", "index"), "skipped")
        else:
            scan_errors, indexed = scan.errors, scan.indexed
            mark(("discover", "index"), {
                "complete": "done", "cancelled": "cancelled", "incomplete": "error",
            }.get(scan.status, "error"))
            if scan.status == "cancelled":
                return finish(AnalysisProgress(0, phase="done", status="cancelled", errors=scan_errors))
    control.check_cancel()
    _select(conn, plan)
    job = AnalysisJob(
        conn, control, report, log, options=options, bundle=bundle, make_siglip=make_siglip,
        make_specialist=make_specialist, scope_table=True, art_enabled=art_enabled,
        run_type=plan.run_type, run_labels=plan.run_labels,
        force_type=plan.repeat and plan.run_type, force_labels=plan.repeat and plan.run_labels,
    )
    visual_total = job.prepare()
    eligible, counts, facial, hints = _plan_counts(conn, plan)
    preview = PlanCounts(eligible, *counts, visual_total, facial, bool(hints[0]),
                         bool(plan.run_labels and art_enabled and hints[1]))
    if plan.needs_confirmation:
        with span("confirm"):
            approved = confirm(preview)
        if not approved:
            return finish(AnalysisProgress(eligible, phase="done", status="cancelled" if eligible else "empty",
                                            errors=scan_errors))
    if not eligible:
        if indexed:
            mark(("save",), "done")
        return finish(AnalysisProgress(0, phase="done", status="empty", errors=scan_errors))
    progress = AnalysisProgress(eligible, phase="done", status="complete", errors=scan_errors)
    if visual_total:
        work = ()
        prior_errors = 0

        def visual_progress(state):
            nonlocal work, prior_errors
            if state.phase == "done":
                return
            if state.work != work:
                mark((name for name in work if name not in state.work), "error" if state.errors > prior_errors else "done")
                work, prior_errors = state.work, state.errors
            mark(work, "active")
            report(snapshot(replace(state, total=eligible, errors=state.errors + scan_errors)))

        job.report = visual_progress
        try:
            with exclusive_inference():
                progress = replace(job.run(visual_total), total=eligible)
        except ModelUnavailable as error:
            log(str(error))
            progress = replace(job.progress, total=eligible, phase="done", status="partial",
                               errors=job.progress.errors + 1)
        model_times.update(job.model_times)
        if progress.status == "cancelled":
            mark(work, "cancelled")
        else:
            mark(work, "error" if progress.errors > prior_errors else "done")
            if progress.pending_art:
                mark(("labels",), "error")
        progress = replace(progress, errors=progress.errors + scan_errors)
        if progress.status == "cancelled":
            return finish(progress)

    with span("sqlite_read"):
        face_total, targets = scope_targets(conn, MODEL) if plan.faces else (0, ())
    if face_total:
        last_report = 0.0
        mark(("faces",), "active")

        def facial_progress(state):
            nonlocal last_report
            now = monotonic()
            if state.status != "running" or state.processed == 0 or now - last_report >= .15:
                status = "running" if state.status == "complete" else state.status
                report(snapshot(replace(progress, phase="faces", status=status, phase_total=face_total,
                                        processed=state.processed, facial=state.analyzed, faces=state.faces,
                                        errors=progress.errors + state.errors)))
                last_report = now

        try:
            result = analyze_faces(conn, paths, targets, control, facial_progress, log, prefer_cuda=prefer_cuda,
                                   total=face_total)
        except ModelUnavailable as error:
            log(str(error))
            mark(("faces",), "error")
            progress = replace(progress, status="partial", errors=progress.errors + 1)
        else:
            for name, seconds in (("YuNet", result.detection_seconds), ("SFace", result.extraction_seconds)):
                if seconds:
                    model_times[name] = seconds
            cancelled = result.status == "cancelled"
            mark(("faces",), "cancelled" if cancelled else "error" if result.errors else "done")
            progress = replace(progress, status="cancelled" if cancelled else progress.status,
                               phase_total=face_total if cancelled else eligible,
                               processed=result.processed if cancelled else eligible,
                               facial=result.analyzed, faces=result.faces, errors=progress.errors + result.errors)
            if cancelled:
                return finish(progress)

    mark(("save",), "active")
    report(snapshot(replace(progress, phase="save", status="running", phase_total=0, processed=0)))
    with span("sqlite_write"):
        conn.commit()
    mark(("save",), "done")
    return finish(replace(progress, phase="done"))
