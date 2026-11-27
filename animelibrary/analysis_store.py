"""Persistence shared by the phases of unified analysis."""

import json
from contextlib import nullcontext

from .general_labels import METHOD, SOURCE, accepted_labels
from .locations import ACTIVE_IMAGES
from .siglip_assets import MODEL_ID, MODEL_REVISION
from .tag_store import resolve_tag


GENERAL_KEY = f"{MODEL_ID}@{MODEL_REVISION}:{METHOD}"
GENERAL_LABEL_COUNT = f"""(
    SELECT json_array_length(g.labels) FROM analysis_label_runs g
    WHERE g.image_id=i.id AND g.digest=i.sha256 AND g.source='{SOURCE}' AND g.model_key='{GENERAL_KEY}'
        AND g.scores IS NOT NULL ORDER BY g.id DESC LIMIT 1
)"""
VISUAL_REVIEW_NEEDED = f"""(
    EXISTS (SELECT 1 FROM tag_reviews t WHERE t.image_id=i.id AND t.digest=i.sha256 AND t.reviewed=0)
    OR (i.image_type_source IS NOT 'manual' AND EXISTS (
        SELECT 1 FROM image_type_predictions p WHERE p.image_id=i.id AND p.digest=i.sha256
            AND p.model='{MODEL_ID}' AND p.revision='{MODEL_REVISION}' AND p.status='review'
    ) AND NOT EXISTS (
        SELECT 1 FROM tag_reviews t WHERE t.image_id=i.id AND t.digest=i.sha256 AND t.reviewed=1
    ))
)"""


def record_labels(conn, row, source, key, device, labels, scores=None):
    conn.execute(
        """INSERT INTO analysis_label_runs(image_id,digest,source,model_key,device,labels,scores)
           VALUES (?,?,?,?,?,?,?)""",
        (row["id"], row["sha256"], source, key, device, json.dumps(labels, ensure_ascii=False),
         None if scores is None else json.dumps(scores, ensure_ascii=False, allow_nan=False)),
    )


def save_general_labels(conn, row, scores, device, *, in_transaction=False):
    labels = accepted_labels(scores)
    with nullcontext() if in_transaction else conn:
        if not in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        if not conn.execute(
            f"SELECT 1 FROM images i WHERE {ACTIVE_IMAGES} AND i.id=? AND i.sha256=? AND i.image_type='real_life'",
            (row["id"], row["sha256"]),
        ).fetchone():
            return None
        record_labels(conn, row, SOURCE, GENERAL_KEY, device, labels, scores)
        conn.execute("DELETE FROM image_tags WHERE image_id=? AND source=?", (row["id"], SOURCE))
        for name in labels:
            tag_id = resolve_tag(conn, "visual", name)
            # Raw logits are stored separately from confidence values in [0,1].
            conn.execute("INSERT OR IGNORE INTO image_tags VALUES (?,?,?,NULL)", (row["id"], tag_id, SOURCE))
            conn.execute("INSERT OR IGNORE INTO tag_provenance VALUES (?,?,?,?,CURRENT_TIMESTAMP)",
                         (row["id"], tag_id, SOURCE, GENERAL_KEY))
    return len(labels)


def activate_specialist(conn, image_id, digest, source):
    conn.execute(
        """INSERT INTO active_image_specialist VALUES (?,?,?)
           ON CONFLICT(image_id) DO UPDATE SET digest=excluded.digest, source=excluded.source""",
        (image_id, digest, source),
    )


def archive_specialist(conn, row, source, key):
    if conn.execute(
        """SELECT 1 FROM analysis_label_runs
           WHERE image_id=? AND digest=? AND source=? AND model_key=? LIMIT 1""",
        (row["id"], row["sha256"], source, key),
    ).fetchone():
        return
    labels = [tuple(tag) for tag in conn.execute(
        """SELECT t.kind,t.name,stored.confidence FROM image_tags stored JOIN tag_catalog t ON t.id=stored.tag_id
           WHERE stored.image_id=? AND stored.source=? ORDER BY t.kind,t.name""", (row["id"], source),
    )]
    record_labels(conn, row, source, key, "", labels)
