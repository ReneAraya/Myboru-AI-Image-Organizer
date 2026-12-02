"""Coordinate image type, general visual labels and the selected art specialist."""

import json
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from time import monotonic, perf_counter
from types import SimpleNamespace

from .ai_jobs import InferenceJob
from .ai_model import ModelUnavailable
from .analysis_store import GENERAL_KEY, activate_specialist, save_general_labels
from .analysis_timing import AnalysisReport, SIGLIP, count as note_count, device_used, loading, span, timed
from .database import IDENTITY_FIELDS
from .general_labels import SOURCE as GENERAL_SOURCE
from .image_types import DIGITAL_ART, REAL_LIFE, UNCLASSIFIED
from .indexer import ScanCancelled
from .locations import ACTIVE_IMAGES, verify_entries
from .model_registry import INFERENCE_TABLES
from .organization import rebuild_reviews
from .siglip import METHOD, PRIOR_METHODS, review_diagnostic
from .siglip_assets import MODEL_ID, MODEL_REVISION
from .tag_store import MODEL_NAMES
from .type_jobs import save_type_result


IN_SCOPE = f"""{ACTIVE_IMAGES} AND i.location_detached=0 AND i.location_id IN (
    SELECT id FROM locations WHERE role IN ('source','destination')
)"""
MAX_RETRY_BATCH = 500
SELECTED = "(:selection IS NULL OR i.id IN (SELECT value FROM json_each(:selection)))"
RETRY_SCOPE = f"""{IN_SCOPE} AND {SELECTED} AND i.image_type='unclassified'
    AND i.image_type_source IS NOT 'manual'"""
TYPE_NEEDED = """:run_type AND i.image_type_source IS NOT 'manual' AND (:force_type OR (
    i.image_type_source IS NULL AND NOT EXISTS (
        SELECT 1 FROM image_type_predictions p WHERE p.image_id=i.id AND p.digest=i.sha256
            AND p.model=:model AND p.revision=:revision
            AND ((p.method=:method AND p.status!='error') OR (
                p.method IN (SELECT value FROM json_each(:prior_methods))
                AND p.status='classified' AND p.image_type=i.image_type
            ))
    )
))"""
GENERAL_NEEDED = """:run_labels AND (:force_labels OR NOT EXISTS (
    SELECT 1 FROM analysis_label_runs g WHERE g.image_id=i.id AND g.digest=i.sha256
        AND g.source=:general_source AND g.model_key=:general_key
))"""


def count_unclassified(conn, selection, limit):
    return conn.execute(
        f"SELECT count(*) FROM (SELECT i.id FROM images i WHERE {RETRY_SCOPE} LIMIT :limit)",
        {"selection": None if selection is None else json.dumps(selection), "limit": limit},
    ).fetchone()[0]


@dataclass(frozen=True, slots=True)
class AnalysisProgress:
    total: int
    phase: str = "siglip"
    status: str = "running"
    phase_total: int = 0
    processed: int = 0
    typed: int = 0
    general: int = 0
    general_labels: int = 0
    specialized: int = 0
    reused: int = 0
    review: int = 0
    errors: int = 0
    pending_art: int = 0
    art: int = 0
    real: int = 0
    batch: int = 0
    batch_total: int = 0
    batch_processed: int = 0
    facial: int = 0
    faces: int = 0
    indexed: int = 0
    work: tuple[str, ...] = ()
    steps: tuple[str, ...] = ()
    model_times: tuple[tuple[str, float], ...] = ()
    timing: AnalysisReport | None = None
    emitted_ns: int = 0
    specialist_precision: str | None = None


class AnalysisJob:
    def __init__(self, conn, control, report, log, *, options, bundle, make_siglip, make_specialist,
                 art_enabled=True, selection=None, force=False, retry_limit=None, global_retry=False,
                 scope_table=False, run_type=True, run_labels=True, force_type=None, force_labels=None):
        if global_retry and (selection is not None or retry_limit is None):
            raise ValueError("El reanálisis global requiere un tamaño de lote y usa todas las ubicaciones activas.")
        if retry_limit is not None and (force or not 1 <= retry_limit <= MAX_RETRY_BATCH):
            raise ValueError("Elige un tamaño válido para el lote de imágenes sin clasificar.")
        if force and not selection:
            raise ValueError("El reanálisis requiere una selección de imágenes.")
        self.conn, self.control, self.report, self.log = conn, control, report, log
        self.options, self.bundle, self.art_enabled = options, bundle, art_enabled
        self.make_siglip, self.make_specialist = make_siglip, make_specialist
        self.selection, self.retry_limit = selection, retry_limit
        self.scope_table = scope_table
        self.run_type, self.run_labels = run_type, run_labels
        self.force_type = force if force_type is None else force_type
        self.force_labels = force if force_labels is None else force_labels
        self.global_retry = global_retry
        self.model_times = {}
        self.table = INFERENCE_TABLES[options.model]
        self.key = bundle.key(options) if bundle is not None else None

    @timed("sqlite_write")
    def prepare(self):
        self.conn.execute("""CREATE TEMP TABLE IF NOT EXISTS analysis_scope (
            id INTEGER PRIMARY KEY, digest BLOB NOT NULL, need_type INTEGER NOT NULL,
            need_general INTEGER NOT NULL, handled INTEGER NOT NULL DEFAULT 0, failed INTEGER NOT NULL DEFAULT 0,
            pending_art_type TEXT
        )""")
        selection = None if self.selection is None else json.dumps(self.selection)
        with self.conn:
            self.conn.execute("DELETE FROM analysis_scope")
            if self.retry_limit is not None:
                count = self._prepare_retry(selection)
                if self.global_retry:
                    count -= self._exclude_unavailable()
                return count
            scope = """AND EXISTS (SELECT 1 FROM unified_selection u
                WHERE u.id=i.id AND u.digest=i.sha256)""" if self.scope_table else ""
            self.conn.execute(f"""INSERT INTO analysis_scope(id,digest,need_type,need_general)
                SELECT i.id,i.sha256,({TYPE_NEEDED}),({GENERAL_NEEDED}) FROM images i
                WHERE {IN_SCOPE} AND {SELECTED} {scope} AND ({TYPE_NEEDED}
                    OR (i.image_type='real_life' AND ({GENERAL_NEEDED}))
                    OR (:run_labels AND i.image_type='digital_art' AND :art_enabled
                        AND (:force_labels OR NOT EXISTS (
                            SELECT 1 FROM {self.table} f JOIN active_image_specialist a ON a.image_id=f.image_id
                            WHERE f.image_id=i.id AND f.digest=i.sha256 AND f.model_key=:key AND f.state='done'
                                AND a.source=:specialist AND a.digest=i.sha256
                        )))
                )""", {
                    "run_type": self.run_type, "run_labels": self.run_labels,
                    "force_type": self.force_type, "force_labels": self.force_labels,
                    "model": MODEL_ID, "method": METHOD, "revision": MODEL_REVISION,
                    "prior_methods": json.dumps(PRIOR_METHODS),
                    "general_source": GENERAL_SOURCE, "general_key": GENERAL_KEY, "art_enabled": self.art_enabled,
                    "specialist": self.options.model, "key": self.key,
                    "selection": selection,
                })
        return self.conn.execute("SELECT count(*) FROM analysis_scope").fetchone()[0]

    def _prepare_retry(self, selection):
        return self.conn.execute(f"""INSERT INTO analysis_scope(id,digest,need_type,need_general)
            SELECT i.id,i.sha256,1,({GENERAL_NEEDED}) FROM images i
            LEFT JOIN image_type_predictions p ON p.image_id=i.id AND p.digest=i.sha256
            WHERE {RETRY_SCOPE}
            ORDER BY (p.method IS :method), coalesce(p.analyzed_at,''), i.id
            LIMIT :limit""", {
                "run_labels": True, "force_labels": False, "general_source": GENERAL_SOURCE, "general_key": GENERAL_KEY,
                "method": METHOD, "selection": selection, "limit": -1 if self.global_retry else self.retry_limit,
            }).rowcount

    def _exclude_unavailable(self):
        cursor, omitted = 0, 0
        while rows := self.conn.execute("""SELECT i.id,i.location_id,i.path,i.sha256 FROM analysis_scope s
            JOIN images i ON i.id=s.id WHERE i.id>? ORDER BY i.id LIMIT ?""", (cursor, MAX_RETRY_BATCH)).fetchall():
            self.control.check_cancel()
            entries = [SimpleNamespace(id=row["id"], location_id=row["location_id"],
                                       path=Path(row["path"]), digest=row["sha256"]) for row in rows]
            invalid, _ = verify_entries(self.conn, entries, update_catalog=False)
            self.conn.executemany("DELETE FROM analysis_scope WHERE id=?", ((image_id,) for image_id in invalid))
            omitted += len(invalid)
            cursor = rows[-1]["id"]
        self.control.check_cancel()
        return omitted

    def _update(self, **fields):
        self.progress = replace(self.progress, **fields)
        self.report(self.progress)

    def _checkpoint(self):
        def paused():
            self._update(status="paused")
        self.control.checkpoint(paused)
        if self.progress.status == "paused":
            self._update(status="running")

    def _siglip(self):
        scope = "FROM analysis_scope s JOIN images i ON i.id=s.id AND i.sha256=s.digest"
        where = f"WHERE {IN_SCOPE} AND (s.need_type OR (s.need_general AND i.image_type='real_life'))"
        with span("sqlite_read"):
            total, types, labels = self.conn.execute(
                f"SELECT count(*),max(s.need_type),max(s.need_general) {scope} {where}"
            ).fetchone()
        work = tuple(name for name, needed in (("type", types), ("labels", labels)) if needed)
        self._update(phase_total=total, work=work)
        model, cursor, last_report, last_fallback = None, 0, 0.0, ""
        try:
            while rows := self._visual_rows(scope, where, cursor):
                for row in rows:
                    if self.global_retry and self.progress.processed % self.retry_limit == 0:
                        processed = self.progress.processed
                        self._update(batch=1 + processed // self.retry_limit, batch_processed=0,
                                     batch_total=min(self.retry_limit, total - processed))
                    self._checkpoint()
                    if model is None:
                        with loading(SIGLIP):
                            model = self.make_siglip()
                        device_used(SIGLIP, model.device)
                    self._score(row, model)
                    cursor = row["id"]
                    if model.fallback and model.fallback != last_fallback:
                        last_fallback = model.fallback
                        self.log(last_fallback)
                    if monotonic() - last_report >= .15:
                        self.report(self.progress)
                        last_report = monotonic()
        finally:
            if model is not None:
                with span("cleanup", SIGLIP):
                    model.close()

    @timed("sqlite_read")
    def _visual_rows(self, scope, where, cursor):
        return self.conn.execute(
            f"SELECT i.*,s.need_type,s.need_general {scope} {where} AND i.id>? ORDER BY i.id LIMIT 64",
            (cursor,),
        ).fetchall()

    def _score(self, row, model):
        decision, label_count, error = None, None, None
        typed = False
        try:
            start = perf_counter()
            try:
                note_count(SIGLIP, "attempted")
                with span("inference", SIGLIP):
                    decision, scores = model.analyze(
                        Path(row["path"]), tuple(row[field] for field in IDENTITY_FIELDS),
                        classify=bool(row["need_type"]), tag_real=bool(row["need_general"]),
                    )
                note_count(SIGLIP, "images")
                device_used(SIGLIP, model.device)
            finally:
                self.model_times["SigLIP 2"] = self.model_times.get("SigLIP 2", 0.0) + perf_counter() - start
            if decision is not None and decision.image_type == UNCLASSIFIED:
                self.log(f'{row["name"]} · {review_diagnostic(decision)}')
                if self.force_type and row["image_type"] != UNCLASSIFIED:
                    raise ValueError("La nueva evaluación es inconclusa. Se conservan el tipo y las etiquetas anteriores.")
            needs_specialist = (self.force_type and self.force_labels and self.art_enabled and decision is not None
                                and decision.image_type == DIGITAL_ART and row["image_type"] == REAL_LIFE)
            with span("sqlite_write"), self.conn:
                self.conn.execute("BEGIN IMMEDIATE")
                if needs_specialist:
                    # A photo's prior results stay visible until the specialist has succeeded.
                    self.conn.execute("UPDATE analysis_scope SET pending_art_type=? WHERE id=?",
                                      (json.dumps((model.device, asdict(decision)), allow_nan=False), row["id"]))
                elif decision is not None:
                    typed = save_type_result(self.conn, row, decision, None, model.device, in_transaction=True)
                    if not typed:
                        raise ValueError("Cambió la imagen o su clasificación manual.")
                if scores is not None:
                    label_count = save_general_labels(self.conn, row, scores, model.device, in_transaction=True)
                    if label_count is None:
                        raise ValueError("Cambió la imagen o su clasificación.")
        except (OSError, RuntimeError, ValueError) as exc:
            if isinstance(exc, ModelUnavailable):
                raise
            error = str(exc) or type(exc).__name__
            typed, label_count = False, None
            if row["need_type"] and decision is None:
                with span("sqlite_write"):
                    save_type_result(self.conn, row, None, error, model.device)
            self.log(f'{row["name"]} · {error}')
        with span("sqlite_write"), self.conn:
            self.conn.execute("UPDATE analysis_scope SET handled=1,failed=? WHERE id=?", (bool(error), row["id"]))
        note_count(SIGLIP, "typed", int(typed))
        note_count(SIGLIP, "general", int(label_count is not None))
        self.progress = replace(
            self.progress, processed=self.progress.processed + 1,
            typed=self.progress.typed + typed, general=self.progress.general + (label_count is not None),
            art=self.progress.art + (typed and decision.image_type == DIGITAL_ART),
            real=self.progress.real + (typed and decision.image_type == REAL_LIFE),
            batch_processed=self.progress.batch_processed + int(self.global_retry),
            general_labels=self.progress.general_labels + (label_count or 0), errors=self.progress.errors + bool(error),
        )

    @timed("sqlite_write")
    def _reuse_specialist(self):
        count, cursor = 0, 0
        while rows := self.conn.execute(f"""SELECT i.id,i.sha256
            FROM analysis_scope s JOIN images i ON i.id=s.id AND i.sha256=s.digest
            JOIN {self.table} f ON f.image_id=i.id AND f.digest=i.sha256 AND f.model_key=? AND f.state='done'
            WHERE {IN_SCOPE} AND i.image_type='digital_art' AND s.failed=0 AND i.id>?
            AND NOT EXISTS (
                SELECT 1 FROM active_image_specialist a WHERE a.image_id=i.id AND a.source=? AND a.digest=i.sha256
            )
            ORDER BY i.id LIMIT 128""", (self.key, cursor, self.options.model)).fetchall():
            self._checkpoint()
            with self.conn:
                for row in rows:
                    activate_specialist(self.conn, row["id"], row["sha256"], self.options.model)
                with span("reviews", MODEL_NAMES[self.options.model]):
                    rebuild_reviews(self.conn, [row["id"] for row in rows])
                self.conn.executemany("UPDATE analysis_scope SET handled=1 WHERE id=?", ((row["id"],) for row in rows))
            count += len(rows)
            cursor = rows[-1]["id"]
            self._update(reused=count)
        return count

    def _specialist(self):
        if not self.run_labels or not self.art_enabled or self.retry_limit is not None:
            return "complete"
        if self.bundle is None:
            count = self.conn.execute(f"""SELECT count(*) FROM analysis_scope s
                JOIN images i ON i.id=s.id AND i.sha256=s.digest
                WHERE {IN_SCOPE} AND s.failed=0
                    AND (i.image_type='digital_art' OR s.pending_art_type IS NOT NULL)""").fetchone()[0]
            if count:
                self.log(f"Instala {MODEL_NAMES[self.options.model]} en Modelos locales para etiquetar {count} imágenes.")
                self._update(pending_art=count)
                note_count(MODEL_NAMES[self.options.model], "pending", count)
                return "partial"
            return "complete"

        self._update(phase="specialist", processed=0, phase_total=0, work=("labels",))
        if not self.force_labels:
            note_count(MODEL_NAMES[self.options.model], "reused", self._reuse_specialist())
        initial_errors = self.progress.errors

        def report(update):
            if update.status != "empty":
                self._update(status="running" if update.status == "complete" else update.status,
                             phase_total=update.total, processed=update.processed,
                             specialized=update.processed - update.errors, errors=initial_errors + update.errors,
                             specialist_precision=update.precision)

        inference = InferenceJob(
            self.conn, self.options, self.bundle, self.control, report, self.log, self.make_specialist,
            analysis_scope=True, force=self.force_labels,
        )
        try:
            inference.run()
        finally:
            if inference.inference_seconds:
                self.model_times[MODEL_NAMES[self.options.model]] = inference.inference_seconds
        changed = self.conn.execute("""SELECT count(*) FROM analysis_scope
            WHERE pending_art_type IS NOT NULL AND failed=0
              AND id IN (SELECT id FROM images WHERE image_type='digital_art')""").fetchone()[0]
        self._update(typed=self.progress.typed + changed, art=self.progress.art + changed)
        return "complete"

    def run(self, total):
        self.progress = AnalysisProgress(total)
        if not total:
            self._update(status="empty", phase="done")
            return self.progress
        try:
            self._siglip()
            self._checkpoint()
            status = self._specialist()
            self.control.check_cancel()
        except ScanCancelled:
            status = "cancelled"
        with span("sqlite_read"):
            processed, review = self.conn.execute("""SELECT count(*),count(*) FILTER (
                    WHERE i.image_type='unclassified' AND s.failed=0
                ) FROM analysis_scope s JOIN images i ON i.id=s.id AND i.sha256=s.digest WHERE s.handled=1""").fetchone()
        self._update(status=status, phase="done", phase_total=total, processed=processed, review=review)
        return self.progress
