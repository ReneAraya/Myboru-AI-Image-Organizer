"""Scoped proposal reevaluation and its reversible catalog history."""

import json
from dataclasses import dataclass
from time import perf_counter

from . import organization as org
from .indexer import ScanCancelled
from .locations import ACTIVE_IMAGES
from .tag_store import PIXAI_SOURCE


BLOCK_SIZE = 128
PENDING_ART = f"""{ACTIVE_IMAGES} AND i.image_type='digital_art'
    AND i.location_id IN (SELECT id FROM locations WHERE role='source')
    AND NOT EXISTS (
        SELECT 1 FROM file_operation_items item JOIN organization_jobs job ON job.operation_id=item.operation_id
        WHERE item.image_id=i.id AND item.digest=i.sha256 AND item.state='complete' AND item.destination=i.path
    )"""
PIXAI_PENDING_ART = PENDING_ART + """ AND NOT EXISTS (
        SELECT 1 FROM organization_review r WHERE r.image_id=i.id AND r.digest=i.sha256 AND r.state=0
    )"""
REVIEW_VALUES = "json_array(r.state,r.tag_id,r.candidates,r.crossover,r.approved,r.excluded)"
REVIEW_SNAPSHOT = f"CASE WHEN r.image_id IS NOT NULL THEN {REVIEW_VALUES} END"


@dataclass(frozen=True, slots=True)
class Summary:
    id: int
    status: str
    total: int
    completed: int
    skipped: int
    learned: int
    changed: int
    review: int
    unknown: int
    seconds: float


def preview(conn, ids, *, state=None, **filters):
    where, args = org._filters(state, **filters)
    selection = " AND i.id IN (SELECT value FROM json_each(?))" if ids else ""
    if ids:
        args = (*args, json.dumps(ids))
    # A snapshot of identities and catalog states only. No paths, image reads or thumbnails.
    return tuple(tuple(row) for row in conn.execute(
        f"""SELECT i.id,i.sha256,{org.ANIME_STATE} FROM images i {org.REVIEW_JOIN}
            WHERE {PENDING_ART} {where} {selection} ORDER BY i.id""", args,
    ))


def start(conn, rows):
    if not rows:
        raise ValueError("El filtro o la selección no contiene arte pendiente de mover.")
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        run_id = conn.execute("INSERT INTO organization_reanalysis DEFAULT VALUES").lastrowid
        conn.executemany("""INSERT INTO organization_reanalysis_items(run_id,image_id,digest,initial_state)
                            VALUES (?,?,?,?)""", ((run_id, *row) for row in rows))
    return run_id


def resumable(conn):
    return conn.execute("""SELECT id FROM organization_reanalysis
                           WHERE status!='complete' AND undone_at IS NULL ORDER BY id DESC LIMIT 1""").fetchone()


def summary(conn, run_id):
    row = conn.execute(
        """SELECT run.status,run.review_seconds,count(item.image_id) AS total,coalesce(sum(review_done),0) AS completed,
               coalesce(sum(skipped),0) AS skipped,
               coalesce(sum(initial_state!=0 AND json_extract(after_review,'$[0]')=0),0) AS learned,
               coalesce(sum(review_done=1 AND skipped=0 AND before_review IS NOT after_review),0) AS changed,
               coalesce(sum(review_done=1 AND skipped=0 AND json_extract(after_review,'$[0]')=1),0) AS review,
               coalesce(sum(review_done=1 AND skipped=0 AND coalesce(json_extract(after_review,'$[0]'),2)=2),0) AS unknown
           FROM organization_reanalysis run LEFT JOIN organization_reanalysis_items item ON item.run_id=run.id
           WHERE run.id=? GROUP BY run.id""", (run_id,),
    ).fetchone()
    return Summary(run_id, row["status"], row["total"], row["completed"], row["skipped"], row["learned"],
                   row["changed"], row["review"], row["unknown"], row["review_seconds"])


def _snapshots(conn, ids):
    return {row[0]: row[1] for row in conn.execute(
        f"""SELECT i.id,{REVIEW_SNAPSHOT}
            FROM images i {org.REVIEW_JOIN} WHERE i.id IN (SELECT value FROM json_each(?))""",
        (json.dumps(ids),),
    )}


def evaluate(conn, run_id, control, report):
    completed, total = conn.execute(
        """SELECT coalesce(sum(review_done),0),count(*) FROM organization_reanalysis_items WHERE run_id=?""",
        (run_id,),
    ).fetchone()
    report(completed, total)
    try:
        while True:
            control.check_cancel()
            started = perf_counter()
            conn.execute("BEGIN IMMEDIATE")
            with conn:
                rows = conn.execute(
                    f"""SELECT item.image_id, i.id IS NOT NULL AS eligible FROM organization_reanalysis_items item
                        LEFT JOIN images i ON i.id=item.image_id AND i.sha256=item.digest AND {PENDING_ART}
                        WHERE item.run_id=? AND item.review_done=0 ORDER BY item.image_id LIMIT ?""",
                    (run_id, BLOCK_SIZE),
                ).fetchall()
                if not rows:
                    conn.execute("UPDATE organization_reanalysis SET status='complete' WHERE id=?", (run_id,))
                    break
                ids = tuple(row["image_id"] for row in rows if row["eligible"])
                before = _snapshots(conn, ids)
                org.rebuild_reviews(conn, ids)
                after = _snapshots(conn, ids)
                conn.executemany(
                    """UPDATE organization_reanalysis_items SET review_done=1,skipped=?,before_review=?,after_review=?
                       WHERE run_id=? AND image_id=?""",
                    ((not eligible, before.get(image_id), after.get(image_id), run_id, image_id)
                     for image_id, eligible in rows),
                )
                conn.execute("UPDATE organization_reanalysis SET review_seconds=review_seconds+? WHERE id=?",
                             (perf_counter() - started, run_id))
            completed += len(rows)
            report(completed, total)
    except ScanCancelled:
        with conn:
            conn.execute("UPDATE organization_reanalysis SET status='cancelled' WHERE id=?", (run_id,))
    return summary(conn, run_id)


# A formerly ambiguous image requires explicit opt-in even if it lost all candidates.
OPTIONAL_PIXAI = "(initial_state=1 OR coalesce(json_extract(after_review,'$[0]'),2)=1)"
PIXAI_CANDIDATE = "review_done=1 AND skipped=0 AND coalesce(json_extract(after_review,'$[0]'),2)!=0"


def pixai_counts(conn, run_id):
    return tuple(conn.execute(
        f"""SELECT coalesce(sum(NOT {OPTIONAL_PIXAI}),0),coalesce(sum({OPTIONAL_PIXAI}),0)
            FROM organization_reanalysis_items WHERE run_id=? AND {PIXAI_CANDIDATE}""", (run_id,),
    ).fetchone())


def request_pixai(conn, run_id, unknown, review):
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        marked = conn.execute(
            f"""UPDATE organization_reanalysis_items SET send_to_pixai=1
                WHERE run_id=? AND {PIXAI_CANDIDATE}
                AND ((? AND NOT {OPTIONAL_PIXAI}) OR (? AND {OPTIONAL_PIXAI}))
                AND EXISTS (SELECT 1 FROM organization_reanalysis run WHERE run.id=run_id
                            AND run.status='complete' AND run.pixai_requested=0 AND run.undone_at IS NULL)""",
            (run_id, unknown, review),
        ).rowcount
        if marked:
            conn.execute("UPDATE organization_reanalysis SET pixai_requested=1 WHERE id=?", (run_id,))
        return marked


def pending_pixai(conn):
    return conn.execute(
        """SELECT run.id FROM organization_reanalysis run LEFT JOIN tag_sessions s ON s.id=run.pixai_session_id
           WHERE run.pixai_requested=1 AND run.undone_at IS NULL AND coalesce(s.status,'')!='complete'
           ORDER BY run.id DESC LIMIT 1""",
    ).fetchone()


def pixai_work(conn, run_id):
    run = conn.execute(
        """SELECT pixai_session_id FROM organization_reanalysis
           WHERE id=? AND pixai_requested=1 AND undone_at IS NULL""", (run_id,),
    ).fetchone()
    if run is None:
        raise ValueError("Este reanálisis ya no está disponible.")
    selection = tuple(tuple(row) for row in conn.execute(
        """SELECT image_id,digest FROM organization_reanalysis_items
           WHERE run_id=? AND send_to_pixai=1 ORDER BY image_id""", (run_id,),
    ))
    return selection, run["pixai_session_id"]


def pixai_outcome(conn, run_id):
    return tuple(conn.execute(
        """WITH outcome AS (
            SELECT after_pixai,coalesce(json_extract(json_extract(after_pixai,'$.review'),'$[0]'),
                                        json_extract(after_review,'$[0]'),2) AS state
            FROM organization_reanalysis_items WHERE run_id=? AND send_to_pixai=1
        )
        SELECT coalesce(sum(after_pixai IS NOT NULL),0),coalesce(sum(state=0),0),
               coalesce(sum(state=1),0),coalesce(sum(state=2),0) FROM outcome""", (run_id,),
    ).fetchone())


def pixai_snapshot(conn, image_id):
    labels = [tuple(row) for row in conn.execute(
        """SELECT t.tag_id,t.confidence,p.model_version,p.generated_at FROM image_tags t
           LEFT JOIN tag_provenance p USING(image_id,tag_id,source)
           WHERE t.image_id=? AND t.source=? ORDER BY t.tag_id""", (image_id, PIXAI_SOURCE),
    )]
    inference = conn.execute(
        "SELECT hex(digest),model_key,state,uncertain,message FROM pixai_inference WHERE image_id=?", (image_id,),
    ).fetchone()
    active = conn.execute(
        "SELECT hex(digest),source FROM active_image_specialist WHERE image_id=?", (image_id,),
    ).fetchone()
    return json.dumps({"labels": labels, "inference": tuple(inference) if inference else None,
                       "active": tuple(active) if active else None, "review": _snapshots(conn, (image_id,))[image_id]})


def _restore_pixai(conn, image_id, snapshot):
    data = json.loads(snapshot)
    conn.execute("DELETE FROM image_tags WHERE image_id=? AND source=?", (image_id, PIXAI_SOURCE))
    for tag, confidence, version, timestamp in data["labels"]:
        conn.execute("INSERT INTO image_tags VALUES (?,?,?,?)", (image_id, tag, PIXAI_SOURCE, confidence))
        if version is not None:
            conn.execute("INSERT INTO tag_provenance VALUES (?,?,?,?,?)", (image_id, tag, PIXAI_SOURCE, version, timestamp))
    conn.execute("DELETE FROM pixai_inference WHERE image_id=?", (image_id,))
    if data["inference"] is not None:
        digest, key, state, uncertain, message = data["inference"]
        conn.execute("INSERT INTO pixai_inference VALUES (?,?,?,?,?,?)",
                     (image_id, bytes.fromhex(digest), key, state, uncertain, message))
    conn.execute("DELETE FROM active_image_specialist WHERE image_id=?", (image_id,))
    if data["active"] is not None:
        digest, source = data["active"]
        conn.execute("INSERT INTO active_image_specialist VALUES (?,?,?)", (image_id, bytes.fromhex(digest), source))


def restore_review(conn, image_id, digest, payload):
    conn.execute("DELETE FROM organization_review WHERE image_id=? AND digest=?", (image_id, digest))
    if payload is not None:
        state, tag_id, candidates, crossover, approved, excluded = json.loads(payload)
        conn.execute("""INSERT INTO organization_review(image_id,digest,state,tag_id,candidates,crossover,approved,excluded)
                        VALUES (?,?,?,?,?,?,?,?)""",
                     (image_id, digest, state, tag_id, candidates, crossover, approved, excluded))


def undo(conn):
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        run = conn.execute("""SELECT id FROM organization_reanalysis WHERE undone_at IS NULL
                              ORDER BY id DESC LIMIT 1""").fetchone()
        if run is None:
            return 0, 0
        changed = skipped = 0
        for row in conn.execute(
            f"""SELECT item.image_id,item.digest,item.before_review,item.after_review,item.before_pixai,item.after_pixai,
                       {REVIEW_SNAPSHOT} AS current,
                       i.id IS NOT NULL AS eligible
                FROM organization_reanalysis_items item
                LEFT JOIN images i ON i.id=item.image_id AND i.sha256=item.digest AND {PENDING_ART}
                {org.REVIEW_JOIN}
                WHERE item.run_id=? AND item.review_done=1 AND item.skipped=0
                    AND (item.before_review IS NOT item.after_review OR item.after_pixai IS NOT NULL)""",
            (run["id"],),
        ):
            image_id = row["image_id"]
            target_review = row["before_review"]
            if not row["eligible"]:
                skipped += 1
                continue
            if row["after_pixai"] is not None:
                if row["after_pixai"] != pixai_snapshot(conn, image_id):
                    skipped += 1
                    continue
                phase_review = json.loads(row["before_pixai"])["review"]
                if phase_review != row["after_review"]:
                    target_review = phase_review
                _restore_pixai(conn, image_id, row["before_pixai"])
            elif row["after_review"] != row["current"]:
                skipped += 1
                continue
            restore_review(conn, image_id, row["digest"], target_review)
            changed += 1
        conn.execute("UPDATE organization_reanalysis SET undone_at=CURRENT_TIMESTAMP WHERE id=?", (run["id"],))
        return changed, skipped
