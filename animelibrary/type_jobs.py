import json
from collections import Counter
from contextlib import nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from time import monotonic, perf_counter

from .database import IDENTITY_FIELDS
from .image_types import DIGITAL_ART, REAL_LIFE, UNCLASSIFIED
from .indexer import ScanCancelled
from .locations import ACTIVE_IMAGES
from .siglip import CATEGORY_TITLES, METHOD, review_diagnostic, review_summary
from .siglip_assets import MODEL_ID, MODEL_REVISION


AVAILABLE = f"""{ACTIVE_IMAGES} AND i.location_id IN (
    SELECT id FROM locations WHERE role IN ('source','destination')
) AND i.image_type_source IS NOT 'manual'"""
PENDING = """i.image_type='unclassified' AND NOT EXISTS (
    SELECT 1 FROM image_type_predictions p
    WHERE p.image_id=i.id AND p.digest=i.sha256 AND p.model=? AND p.revision=? AND p.method=?
      AND p.status!='error'
)"""


def _scope(selection):
    if selection is None:
        return f"{AVAILABLE} AND {PENDING}", (MODEL_ID, MODEL_REVISION, METHOD)
    return f"{AVAILABLE} AND i.id IN (SELECT value FROM json_each(?))", (json.dumps(selection),)


def count_candidates(conn, selection=None):
    where, values = _scope(selection)
    return conn.execute(f"SELECT count(*) FROM images i WHERE {where}", values).fetchone()[0]


def save_type_result(conn, row, decision, error, device, *, in_transaction=False):
    status = "error" if error else "review" if decision.image_type == UNCLASSIFIED else "classified"
    kind = decision.image_type if decision is not None else UNCLASSIFIED
    with nullcontext() if in_transaction else conn:
        if not in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        current = conn.execute(
            f"SELECT 1 FROM images i WHERE {AVAILABLE} AND i.id=? AND i.sha256=?",
            (row["id"], row["sha256"]),
        ).fetchone()
        if current is None:
            return False
        # Keep an earlier valid result if explicit reanalysis fails for this file.
        prior = error and conn.execute(
            "SELECT 1 FROM image_type_predictions WHERE image_id=? AND digest=? AND status!='error'",
            (row["id"], row["sha256"]),
        ).fetchone()
        if not prior:
            conn.execute(
                """INSERT INTO image_type_predictions(
                       image_id,digest,model,revision,method,image_type,category,scores,score,margin,device,status,message
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(image_id) DO UPDATE SET
                       digest=excluded.digest, model=excluded.model, revision=excluded.revision,
                       method=excluded.method, image_type=excluded.image_type, category=excluded.category,
                       scores=excluded.scores, score=excluded.score, margin=excluded.margin,
                       device=excluded.device, status=excluded.status, message=excluded.message,
                       analyzed_at=CURRENT_TIMESTAMP""",
                (row["id"], row["sha256"], MODEL_ID, MODEL_REVISION, METHOD, kind,
                 decision.category if decision else None,
                 json.dumps(decision.scores, allow_nan=False) if decision else None,
                 decision.score if decision else None, decision.margin if decision else None,
                 device, status, error or (review_summary(decision) if status == "review" else None)),
            )
        if not error:
            conn.execute("UPDATE images SET image_type=?, image_type_source=NULL WHERE id=?", (kind, row["id"]))
    return True


@dataclass(frozen=True, slots=True)
class TypeProgress:
    total: int
    status: str = "running"
    processed: int = 0
    art: int = 0
    real: int = 0
    review: int = 0
    errors: int = 0
    device: str = ""


class TypeJob:
    def __init__(self, conn, selection, control, make_model, report, log):
        self.conn, self.selection, self.control = conn, selection, control
        self.make_model, self.report, self.log = make_model, report, log

    def run(self):
        where, values = _scope(self.selection)
        total, last = self.conn.execute(
            f"SELECT count(*),coalesce(max(id),0) FROM images i WHERE {where}", values,
        ).fetchone()
        progress = TypeProgress(total)
        self.report(progress)
        last_report = monotonic()
        cursor, model, fallback = 0, None, ""
        categories = Counter()
        inference_seconds = 0.0

        def checkpoint():
            paused = False

            def publish_pause():
                nonlocal paused
                paused = True
                self.report(replace(progress, status="paused"))

            self.control.checkpoint(publish_pause)
            if paused:
                self.report(progress)

        try:
            while rows := self.conn.execute(
                f"""SELECT i.* FROM images i WHERE {where} AND i.id>? AND i.id<=?
                    ORDER BY i.id LIMIT 64""", (*values, cursor, last),
            ).fetchall():
                for row in rows:
                    checkpoint()
                    if model is None:
                        model = self.make_model()
                    decision, error = None, None
                    started = perf_counter()
                    try:
                        decision = model.predict(Path(row["path"]), tuple(row[field] for field in IDENTITY_FIELDS))
                    except (OSError, ValueError) as exc:
                        error = str(exc) or type(exc).__name__
                    finally:
                        inference_seconds += perf_counter() - started
                    if model.fallback and model.fallback != fallback:
                        fallback = model.fallback
                        self.log(fallback)
                    if not save_type_result(self.conn, row, decision, error, model.device):
                        error = "Cambió la imagen o su clasificación manual."
                    kind = decision.image_type if not error else None
                    if error:
                        self.log(f'{row["name"]} · {error}')
                    elif kind == UNCLASSIFIED:
                        self.log(f'{row["name"]} · {review_diagnostic(decision)}')
                    else:
                        categories[decision.category] += 1
                    progress = replace(
                        progress, processed=progress.processed + 1, device=model.device,
                        art=progress.art + (kind == DIGITAL_ART), real=progress.real + (kind == REAL_LIFE),
                        review=progress.review + (kind == UNCLASSIFIED), errors=progress.errors + bool(error),
                    )
                    cursor = row["id"]
                    if monotonic() - last_report >= .15:
                        self.report(progress)
                        last_report = monotonic()
            self.control.check_cancel()
            progress = replace(progress, status="complete")
        except ScanCancelled:
            progress = replace(progress, status="cancelled")
        finally:
            if model is not None:
                model.close()
            if inference_seconds:
                self.log(f"Tiempo de llamadas a SigLIP 2 · {inference_seconds:.2f} s")
        if categories:
            self.log("Categorías asignadas · " + " · ".join(
                f"{title}: {categories[key]}" for key, title in CATEGORY_TITLES.items() if categories[key]
            ))
        self.report(progress)
        return progress
