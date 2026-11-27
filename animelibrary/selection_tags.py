"""Transactional removal and restoration of automatic descriptive tags."""

import json
from dataclasses import dataclass

from .general_labels import SOURCE as SIGLIP_SOURCE
from .locations import ACTIVE_IMAGES
from .organization import rebuild_reviews
from .tag_store import DESCRIPTIVE_TAG, MODEL_NAMES


AUTOMATIC_MODELS = {SIGLIP_SOURCE: "SigLIP 2", **MODEL_NAMES}
SOURCES_SQL = ",".join(f"'{source}'" for source in AUTOMATIC_MODELS)
AVAILABLE = f"""{ACTIVE_IMAGES} AND i.location_detached=0
    AND i.location_id IN (SELECT id FROM locations WHERE role IN ('source','destination'))"""


@dataclass(frozen=True, slots=True)
class Removal:
    selection: tuple
    images: int
    automatic: tuple
    manual: int


def removal_preview(conn, selection):
    scope = json.dumps({image_id: digest.hex().upper() for image_id, digest in selection})
    rows = conn.execute(
        f"""SELECT i.id,i.sha256,x.tag_id,x.source,x.confidence,p.model_version,p.generated_at
            FROM json_each(:selection) chosen JOIN images i ON i.id=CAST(chosen.key AS INTEGER)
            JOIN image_tags x ON x.image_id=i.id JOIN tag_catalog t ON t.id=x.tag_id
            LEFT JOIN tag_provenance p USING(image_id,tag_id,source)
            WHERE {AVAILABLE} AND hex(i.sha256)=chosen.value AND {DESCRIPTIVE_TAG}
              AND x.source IN ('manual',{SOURCES_SQL})
            ORDER BY i.id,x.tag_id,x.source""", {"selection": scope},
    )
    automatic, manual_images = [], []
    for row in rows:
        if row["source"] == "manual":
            manual_images.append(row["id"])
        else:
            automatic.append(tuple(row))
    affected = {row[0] for row in automatic}
    manual = sum(image_id in affected for image_id in manual_images)
    return Removal(selection, len(affected), tuple(automatic), manual)


def remove(conn, preview):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if removal_preview(conn, preview.selection) != preview or not preview.automatic:
            raise ValueError("La selección o sus etiquetas cambiaron. Vuelve a confirmar la retirada.")
        removal_id = conn.execute("INSERT INTO tag_removals DEFAULT VALUES").lastrowid
        conn.executemany("INSERT INTO tag_removal_items VALUES (?,?,?,?,?,?,?,?)",
                         ((removal_id, *row) for row in preview.automatic))
        conn.executemany("DELETE FROM image_tags WHERE image_id=? AND tag_id=? AND source=?",
                         ((row[0], row[2], row[3]) for row in preview.automatic))
        rebuild_reviews(conn, sorted({row[0] for row in preview.automatic}))
    return len(preview.automatic)


def last_removal(conn):
    return conn.execute(
        """SELECT r.id,r.removed_at,count(DISTINCT x.image_id) AS images,count(*) AS tags
           FROM tag_removals r JOIN tag_removal_items x ON x.removal_id=r.id
           WHERE r.restored_at IS NULL GROUP BY r.id ORDER BY r.id DESC LIMIT 1"""
    ).fetchone()


def restore(conn, removal_id):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        latest = last_removal(conn)
        if latest is None or latest["id"] != removal_id:
            raise ValueError("Cambió la última retirada. Vuelve a abrir la restauración.")
        rows = conn.execute(
            """SELECT x.*, (i.present=1 AND i.sha256=x.digest) AS valid
               FROM tag_removal_items x JOIN images i ON i.id=x.image_id WHERE x.removal_id=?""", (removal_id,),
        ).fetchall()
        restored, unchanged, changed = 0, 0, 0
        for row in rows:
            if not row["valid"]:
                changed += 1
                continue
            key = (row["image_id"], row["tag_id"], row["source"])
            inserted = conn.execute("INSERT OR IGNORE INTO image_tags VALUES (?,?,?,?)",
                                    (*key, row["confidence"])).rowcount
            if inserted and row["model_version"] is not None:
                conn.execute("INSERT INTO tag_provenance VALUES (?,?,?,?,?)",
                             (*key, row["model_version"], row["generated_at"]))
            restored += inserted
            unchanged += not inserted
        conn.execute("UPDATE tag_removals SET restored_at=CURRENT_TIMESTAMP WHERE id=?", (removal_id,))
        rebuild_reviews(conn, sorted({row["image_id"] for row in rows if row["valid"]}))
    return restored, unchanged, changed


def analysis_selection(conn, ids):
    return tuple(tuple(row) for row in conn.execute(
        f"""SELECT i.id,i.image_type,i.image_type_source='manual' FROM json_each(?) chosen
            JOIN images i ON i.id=chosen.value WHERE {AVAILABLE} ORDER BY i.id""",
        (json.dumps(ids),),
    ))
