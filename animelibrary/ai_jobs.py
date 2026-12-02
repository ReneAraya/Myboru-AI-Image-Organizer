import json
import sqlite3
from collections import OrderedDict
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

from .ai_model import AiOptions, Bundle, ModelUnavailable, PIXAI_PRECISIONS, WdModel
from .analysis_store import activate_specialist, archive_specialist, record_labels
from .content_rating import EFFECTIVE_RATING, is_rating_prediction, rating_for
from .analysis_timing import active, count, device_used, loading, span, timed
from .database import IDENTITY_FIELDS
from .duplicates import content_digest
from .files import open_original, signature
from .image_types import TYPE_TAG_KEYS
from .indexer import ScanCancelled, ScanControl
from .locations import ACTIVE_IMAGES
from .model_registry import INFERENCE_TABLES
from .organization import rebuild_reviews
from .organization_reanalysis import PIXAI_PENDING_ART, pixai_snapshot
from .tag_store import AI_SOURCE, MODEL_NAMES, MODEL_VERSIONS, PIXAI_SOURCE, ensure_tag, resolve_tag
from .tagging import TagSuggestion, normalized_tag
from .siglip import ImageTypeDecision
from .type_jobs import count_candidates, save_type_result


RATING_SESSION = f"{PIXAI_SOURCE}:rating"
SELECTION_SESSION = f"{PIXAI_SOURCE}:selection"
ORGANIZER_SESSION = f"{PIXAI_SOURCE}:organizer"
MAX_DUPLICATE_RESULTS = 32

ART_LOCATION = """i.present = 1 AND i.sha256 IS NOT NULL AND i.location_detached=0
AND (i.location_id IS NOT NULL OR NOT EXISTS (SELECT 1 FROM location_configuration WHERE imported=1))
AND NOT EXISTS (SELECT 1 FROM locations l WHERE l.id=i.location_id AND (l.status!='available' OR l.role='retired'))"""
ART_ELIGIBLE = ART_LOCATION + " AND i.image_type='digital_art'"

PENDING = ART_ELIGIBLE + """
AND NOT EXISTS (
    SELECT 1 FROM {table} f WHERE f.image_id = i.id AND f.digest = i.sha256
    AND f.model_key = ? AND f.state = 'done'
)"""


@dataclass(frozen=True, slots=True)
class InferenceProgress:
    id: int
    status: str
    total: int
    processed: int
    errors: int
    device: str = ""
    pending_types: int = 0
    precision: str | None = None


@dataclass(frozen=True, slots=True)
class Result:
    row: sqlite3.Row
    labels: list[TagSuggestion]
    uncertain: bool
    error: str | None = None
    precision: str | None = None


class InferenceJob:
    def __init__(
        self, conn: sqlite3.Connection, options: AiOptions, bundle: Bundle, control: ScanControl,
        report: Callable[[InferenceProgress], None], log: Callable[[str], None],
        model_factory=WdModel, *, ratings_only=False, selection=None, analysis_scope=False, force=False,
        organization_run=None, organization_session=None,
    ):
        self.conn = conn
        self.options = options
        self.bundle = bundle
        self.control = control
        self.report = report
        self.log = log
        self.model_factory = model_factory
        self.key = bundle.key(options)
        self.source = bundle.source
        self.model_name = MODEL_NAMES[self.source]
        self.batch = 1 if self.source == PIXAI_SOURCE else self.options.batch
        self.table = INFERENCE_TABLES[self.source]
        self.ratings_only = ratings_only
        self.reanalysis = selection is not None
        self.organization_run, self.organization_session = organization_run, organization_session
        self.precision_totals = {"fp32": 0, "fp16": 0}
        self.precision_fallbacks = 0
        self.analysis_scope, self.force = analysis_scope, force
        self.session_source = RATING_SESSION if ratings_only else self.source
        if self.analysis_scope:
            self.session_source = f"{self.source}:unified"
        if self.reanalysis:
            if self.source != PIXAI_SOURCE or ratings_only or not selection:
                raise ValueError("El reanálisis requiere una selección y PixAI v1.0.")
            self.session_source = SELECTION_SESSION if organization_run is None else ORGANIZER_SESSION
            conn.execute("CREATE TEMP TABLE pixai_selection(id INTEGER PRIMARY KEY, digest BLOB NOT NULL)")
            conn.executemany("INSERT INTO pixai_selection VALUES (?,?)", selection)
            self.pending = f"""{ACTIVE_IMAGES} AND i.image_type='digital_art' AND EXISTS (
                SELECT 1 FROM pixai_selection s WHERE s.id=i.id AND s.digest=i.sha256
            )"""
            if organization_run is not None:
                self.pending += f" AND {PIXAI_PENDING_ART}"
            self.pending_args = ()
        elif ratings_only:
            if self.source != PIXAI_SOURCE:
                raise ValueError("La clasificación de contenido requiere PixAI v1.0.")
            self.pending = f"""{ACTIVE_IMAGES} AND i.location_detached=0 AND i.image_type='digital_art'
                AND i.location_id IN (SELECT id FROM locations WHERE role='destination')
                AND {EFFECTIVE_RATING} IS NULL"""
            self.pending_args = ()
        else:
            self.pending = PENDING.format(table=self.table)
            self.pending_args = (self.key,)
            if analysis_scope:
                if force:
                    self.pending, self.pending_args = ART_LOCATION + """ AND (
                        i.image_type='digital_art' OR EXISTS (SELECT 1 FROM analysis_scope staged
                            WHERE staged.id=i.id AND staged.digest=i.sha256 AND staged.pending_art_type IS NOT NULL)
                    )""", ()
                self.pending += f""" AND {ACTIVE_IMAGES} AND EXISTS (
                    SELECT 1 FROM analysis_scope s WHERE s.id=i.id AND s.digest=i.sha256 AND s.failed=0
                )"""
        self.device = ""
        self.inference_seconds = 0.0
        self.duplicate_hits = 0
        self.duplicate_results = OrderedDict()
        self.precision_notice = ""
        self.precision = None
        self.pending_types = 0

    @timed("sqlite_write")
    def _start(self, resume: bool) -> sqlite3.Row | None:
        if resume and self.reanalysis and self.organization_session is None:
            raise ValueError("Vuelve a elegir la selección para iniciar un reanálisis.")
        with self.conn:
            if resume:
                if self.organization_session is None:
                    row = latest_session(self.conn, self.session_source)
                else:
                    row = self.conn.execute("SELECT * FROM tag_sessions WHERE id=? AND model_source=?",
                                            (self.organization_session, self.session_source)).fetchone()
                if row is None or row["status"] == "complete":
                    raise ValueError("No hay una sesión de etiquetado que reanudar.")
                if row["model_key"] != self.key:
                    raise ValueError("Cambiaron el modelo o los umbrales. Inicia una sesión nueva.")
                session_id = row["id"]
                self.conn.execute("UPDATE tag_sessions SET status = 'running' WHERE id = ?", (session_id,))
            else:
                row = self.conn.execute(
                    f"SELECT COUNT(*), COALESCE(MAX(i.id), 0) FROM images i WHERE {self.pending}",
                    self.pending_args,
                ).fetchone()
                if self.reanalysis and self.organization_run is None and row[0] != self.conn.execute(
                    "SELECT count(*) FROM pixai_selection"
                ).fetchone()[0]:
                    raise ValueError("Cambió la selección. Vuelve a elegir las imágenes disponibles.")
                if row[0] == 0 and self.organization_run is None:
                    return None
                session_id = self.conn.execute(
                    """INSERT INTO tag_sessions(status, model_key, max_id, total, model_source)
                       VALUES ('running', ?, ?, ?, ?)""", (self.key, row[1], row[0], self.session_source),
                ).lastrowid
                if self.organization_run is not None:
                    self.conn.execute("UPDATE organization_reanalysis SET pixai_session_id=? WHERE id=?",
                                      (session_id, self.organization_run))
        return self.conn.execute("SELECT * FROM tag_sessions WHERE id=?", (session_id,)).fetchone()

    def _status(self, status: str, *, report=True):
        with span("sqlite_write"), self.conn:
            self.conn.execute(
                "UPDATE tag_sessions SET status = ? WHERE id = ?", (status, self.session_id)
            )
        if report:
            self._report()

    def _report_empty(self, session_id=0):
        self.report(InferenceProgress(session_id, "empty", 0, 0, 0, pending_types=self.pending_types))

    def _report(self):
        with span("sqlite_read"):
            row = self.conn.execute("SELECT * FROM tag_sessions WHERE id = ?", (self.session_id,)).fetchone()
        self.report(InferenceProgress(
            row["id"], row["status"], row["total"], row["processed"], row["errors"],
            self.device, self.pending_types, self.precision,
        ))

    @timed("sqlite_read")
    def _rows(self, last_id: int, max_id: int):
        return self.conn.execute(
            f"""SELECT i.*, EXISTS (
                    SELECT 1 FROM images copy WHERE copy.present=1
                       AND copy.sha256 IS NOT NULL AND copy.sha256=i.sha256
                       AND copy.size=i.size AND copy.id!=i.id
                ) AS exact_copy
                FROM images i WHERE i.id > ? AND i.id <= ? AND {self.pending}
                ORDER BY i.id LIMIT ?""",
            (last_id, max_id, *self.pending_args, self.batch),
        ).fetchall()

    def _predict(self, row, model):
        path = Path(row["path"])
        expected = tuple(row[field] for field in IDENTITY_FIELDS)
        if not row["exact_copy"]:
            return self._infer(model, path, expected)
        # Each physical copy must match the indexed bytes, including the first one
        # whose prediction enters the cache. Keep the Windows handle read-locked.
        with ExitStack() as original:
            try:
                with span("read", self.model_name):
                    stream, record = original.enter_context(open_original(path, locked=True))
                    if (signature(record) != expected or
                            content_digest(stream, self.control.check_cancel, record.size) != row["sha256"]):
                        raise OSError("El archivo cambió. Escanea la carpeta antes de volver a etiquetarlo.")
            except OSError:
                self._pixai_error("copy_read")
                raise
            self.control.check_cancel()
            key = (model.device, row["sha256"])
            cached = self.duplicate_results.get(key)
            if cached is not None:
                self.duplicate_results.move_to_end(key)
                self.duplicate_hits += 1
                count(self.model_name, "copies")
                return cached
            result = self._infer(model, path, expected)
            key = (model.device, row["sha256"])
            self.duplicate_results[key] = result
            self.duplicate_results.move_to_end(key)
            if len(self.duplicate_results) > MAX_DUPLICATE_RESULTS:
                self.duplicate_results.popitem(last=False)
            return result

    def _announce_precision(self, model):
        precision = getattr(model, "precision", None) or getattr(model, "last_precision", None)
        if self.precision == "fp16" and precision == "fp32":
            self.precision_fallbacks += 1
        self.precision = precision
        notice = getattr(model, "precision_notice", "")
        if notice and notice != self.precision_notice:
            self.precision_notice = notice
            self.log(notice)

    def _pixai_error(self, category):
        if self.source == PIXAI_SOURCE and (trace := active()) is not None and trace.pixai is not None:
            trace.pixai.error(category)

    def _infer(self, model, path, expected):
        count(self.model_name, "attempted")
        with span("inference", self.model_name):
            labels, uncertain = model.predict(path, expected)
        count(self.model_name, "images")
        device_used(self.model_name, model.device)
        return labels, uncertain, getattr(model, "last_precision", None)

    def _save_labels(self, image_id, labels):
        for label in labels:
            if label.kind == "visual" and normalized_tag(label.name) in TYPE_TAG_KEYS:
                continue
            lookup = ensure_tag if is_rating_prediction(label) else resolve_tag
            tag_id = lookup(self.conn, label.kind, label.name)
            self.conn.execute(
                """INSERT INTO image_tags VALUES (?,?,?,?)
                   ON CONFLICT DO UPDATE SET confidence = max(confidence, excluded.confidence)""",
                (image_id, tag_id, self.source, label.confidence),
            )
            self.conn.execute(
                """INSERT OR IGNORE INTO tag_provenance VALUES (?,?,?,?,CURRENT_TIMESTAMP)""",
                (image_id, tag_id, self.source, MODEL_VERSIONS[self.source]),
            )

    def _flush(self, results: list[Result]):
        if not results:
            return
        with span("sqlite_write", self.model_name), self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            errors = 0
            stored = 0
            updated_reviews = []
            before_pixai = {}
            stored_precisions = []
            for result in results:
                image_id, digest = result.row["id"], result.row["sha256"]
                current = self.conn.execute(
                    "SELECT 1 FROM images WHERE id = ? AND sha256 = ? AND present = 1",
                    (image_id, digest),
                ).fetchone()
                if not current or (self.organization_run is not None and not self.conn.execute(
                    f"SELECT 1 FROM images i WHERE i.id=? AND i.sha256=? AND {PIXAI_PENDING_ART}", (image_id, digest),
                ).fetchone()):
                    continue
                if self.analysis_scope:
                    self.conn.execute("UPDATE analysis_scope SET handled=1,failed=? WHERE id=?",
                                      (bool(result.error), image_id))
                device = (f"{self.device} · {PIXAI_PRECISIONS[result.precision]}"
                          if result.precision else self.device)
                if result.error:
                    errors += 1
                    self.conn.execute(
                        "INSERT OR REPLACE INTO tag_errors VALUES (?,?,?)",
                        (self.session_id, image_id, result.error),
                    )
                elif self.ratings_only:
                    if rating_for(self.conn, image_id) is None:
                        ratings = list(filter(is_rating_prediction, result.labels))
                        self._save_labels(image_id, ratings)
                        if ratings and result.precision:
                            record_labels(self.conn, result.row, self.source, f"{self.key}:rating", device,
                                          [(label.kind, label.name, label.confidence) for label in ratings])
                else:
                    if self.organization_run is not None:
                        before_pixai[image_id] = pixai_snapshot(self.conn, image_id)
                    if self.analysis_scope and self.force:
                        staged = self.conn.execute("SELECT pending_art_type FROM analysis_scope WHERE id=?",
                                                   (image_id,)).fetchone()[0]
                        if staged:
                            device, decision = json.loads(staged)
                            if not save_type_result(self.conn, result.row, ImageTypeDecision(**decision), None, device,
                                                    in_transaction=True):
                                raise ValueError("Cambió la clasificación manual antes de guardar el reetiquetado.")
                    if self.analysis_scope or self.reanalysis or result.precision:
                        prior = self.conn.execute(
                            f"SELECT model_key FROM {self.table} WHERE image_id=? AND digest=? AND state='done'",
                            (image_id, digest),
                        ).fetchone()
                        if prior is not None:
                            archive_specialist(self.conn, result.row, self.source, prior[0])
                        record_labels(self.conn, result.row, self.source, self.key, device,
                                      [(label.kind, label.name, label.confidence) for label in result.labels])
                    if self.analysis_scope or self.reanalysis:
                        activate_specialist(self.conn, image_id, digest, self.source)
                    self.conn.execute(
                        "DELETE FROM image_tags WHERE image_id = ? AND source = ?",
                        (image_id, self.source),
                    )
                    self._save_labels(image_id, result.labels)
                    updated_reviews.append(image_id)
                    if result.precision in self.precision_totals:
                        stored_precisions.append(result.precision)
                    stored += 1
                if not self.ratings_only and not ((self.reanalysis or self.analysis_scope) and result.error):
                    self.conn.execute(
                        f"""INSERT OR REPLACE INTO {self.table}
                            VALUES (?,?,?,?,?,?)""", (
                            image_id, digest, self.key, "error" if result.error else "done",
                            int(result.uncertain), result.error,
                        ),
                    )
            if updated_reviews:
                with span("reviews", self.model_name):
                    rebuild_reviews(self.conn, updated_reviews)
            if before_pixai:
                self.conn.executemany(
                    """UPDATE organization_reanalysis_items SET before_pixai=?,after_pixai=?
                       WHERE run_id=? AND image_id=?""",
                    ((before, pixai_snapshot(self.conn, image_id), self.organization_run, image_id)
                     for image_id, before in before_pixai.items()),
                )
            self.conn.execute(
                """UPDATE tag_sessions SET total = max(total, processed + ?),
                   processed = processed + ?, errors = errors + ?, last_id = ?
                   WHERE id = ?""",
                (len(results), len(results), errors, results[-1].row["id"], self.session_id),
            )
        for precision in stored_precisions:
            self.precision_totals[precision] += 1
        count(self.model_name, "stored", stored)
        for result in results:
            if result.error:
                self.log(f'{result.row["name"]} · {result.error}')
        results.clear()

    def run(self, resume: bool = False):
        if not self.reanalysis and not self.ratings_only and not self.analysis_scope:
            self.pending_types = count_candidates(self.conn)
        session = self._start(resume)
        if session is None:
            self._report_empty()
            return
        self.session_id = session["id"]
        current_id, max_id = session["last_id"], session["max_id"]
        self._report()
        results: list[Result] = []
        model = None

        def check():
            was_paused = False

            def on_pause():
                nonlocal was_paused
                was_paused = True
                self._flush(results)
                self._status("paused")

            self.control.checkpoint(on_pause)
            if was_paused:
                self._status("running")

        try:
            while rows := self._rows(current_id, max_id):
                check()
                if model is None:
                    with loading(self.model_name):
                        model = self.model_factory(self.bundle, self.options)
                    self.device = model.device
                    self._announce_precision(model)
                    device_used(self.model_name, self.device)
                    self._report()
                for row in rows:
                    check()
                    started = perf_counter()
                    try:
                        labels, uncertain, precision = self._predict(row, model)
                        results.append(Result(row, labels, uncertain, precision=precision))
                    except (ModelUnavailable, ScanCancelled):
                        raise
                    except Exception as error:
                        results.append(Result(row, [], True, str(error) or type(error).__name__))
                    finally:
                        self._announce_precision(model)
                        self.inference_seconds += perf_counter() - started
                    self.device = model.device
                    current_id = row["id"]
                self._flush(results)
                self._report()
            self.control.check_cancel()
            self._status("complete", report=model is not None or self.organization_run is not None)
            if model is None and self.organization_run is None:
                self._report_empty(self.session_id)
        except ScanCancelled:
            self._flush(results)
            self._status("cancelled")
        except ModelUnavailable:
            self._flush(results)
            self._status("interrupted")
            raise
        except Exception as error:
            if isinstance(error, sqlite3.Error):
                self._pixai_error("sqlite")
            self._status("interrupted")
            raise
        finally:
            self.duplicate_results.clear()
            if model is not None and hasattr(model, "close"):
                with span("cleanup", self.model_name):
                    model.close()
            if self.duplicate_hits:
                self.log(f"Etiquetas reutilizadas para {self.duplicate_hits} copias exactas verificadas.")


def latest_session(conn: sqlite3.Connection, source: str = AI_SOURCE):
    return conn.execute(
        "SELECT * FROM tag_sessions WHERE model_source = ? ORDER BY id DESC LIMIT 1", (source,)
    ).fetchone()
