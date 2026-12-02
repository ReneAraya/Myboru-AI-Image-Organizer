import json

from .tagging import normalized_tag


DIGITAL_ART = "digital_art"
REAL_LIFE = "real_life"
UNCLASSIFIED = "unclassified"
TYPE_LABELS = {DIGITAL_ART: "Arte digital", REAL_LIFE: "Vida real", UNCLASSIFIED: "Sin clasificar"}
PROFILE_TYPES = {
    "art": (DIGITAL_ART,),
    "real": (REAL_LIFE,),
    "both": (DIGITAL_ART, REAL_LIFE),
}
ANIME_TYPES = (DIGITAL_ART, UNCLASSIFIED)
TYPE_TAG_KEYS = frozenset(TYPE_LABELS) | {normalized_tag(title) for title in TYPE_LABELS.values()}


def image_label_names(image_type, label_names, *, confirmed_people=()):
    content = tuple(name for name in label_names if normalized_tag(name) not in TYPE_TAG_KEYS)
    return (TYPE_LABELS[image_type], *confirmed_people, *content)


def type_filter(image_types):
    if not image_types:
        return "1", ()
    return f"i.image_type IN ({','.join('?' for _ in image_types)})", tuple(image_types)


def set_image_type(conn, image_ids, image_type, *, record=False):
    from .locations import ACTIVE_IMAGES

    if image_type not in TYPE_LABELS:
        raise ValueError("Selecciona un tipo de imagen válido.")
    ids = tuple(dict.fromkeys(image_ids))
    if not ids:
        return 0
    selection = json.dumps(ids)
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        if record:
            batch = None
            if len(ids) > 1:
                batch = conn.execute(
                    "INSERT INTO manual_type_batches(image_count) VALUES (?)", (len(ids),)
                ).lastrowid
            conn.execute(
                f"""INSERT INTO manual_type_changes
                         (image_id,digest,before_type,before_source,after_type,batch_id)
                    SELECT i.id,i.sha256,i.image_type,i.image_type_source,?,? FROM images i
                    WHERE {ACTIVE_IMAGES} AND i.id IN (SELECT value FROM json_each(?))""",
                (image_type, batch, selection),
            )
        count = conn.execute(
            f"""UPDATE images AS i SET image_type=?, image_type_source='manual'
                WHERE {ACTIVE_IMAGES} AND i.id IN (SELECT value FROM json_each(?))""",
            (image_type, selection),
        ).rowcount
        if count != len(ids):
            raise ValueError("Cambió la disponibilidad de la selección. Vuelve a elegir las imágenes.")
        if not record:
            conn.execute(
                """UPDATE manual_type_changes SET superseded_at=CURRENT_TIMESTAMP
                   WHERE undone_at IS NULL AND superseded_at IS NULL
                     AND (image_id IN (SELECT value FROM json_each(:ids)) OR batch_id IN (
                         SELECT batch_id FROM manual_type_changes
                         WHERE image_id IN (SELECT value FROM json_each(:ids)) AND batch_id IS NOT NULL))""",
                {"ids": selection},
            )
    return count


def change_type(conn, image_id, digest, current, target):
    from .locations import ACTIVE_IMAGES

    if target not in TYPE_LABELS or target == current:
        raise ValueError("Selecciona otro tipo de imagen válido.")
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        row = conn.execute(
            f"""SELECT i.*,l.role,l.destination_type FROM images i JOIN locations l ON l.id=i.location_id
                WHERE {ACTIVE_IMAGES} AND i.id=? AND i.sha256=? AND i.image_type=?""",
            (image_id, digest, current),
        ).fetchone()
        if row is None:
            raise ValueError("La imagen o su tipo cambió. Vuelve a abrirla antes de corregirla.")
        notices = []
        if target != UNCLASSIFIED and row["role"] == "destination" and row["destination_type"] != target:
            notices.append("La foto sigue en su destino actual.")
        if target == REAL_LIFE and conn.execute(
            """SELECT 1 FROM organization_assignments WHERE image_id=? AND digest=?
               UNION ALL SELECT 1 FROM organization_review WHERE image_id=? AND digest=? AND approved=1""",
            (image_id, digest, image_id, digest),
        ).fetchone():
            notices.append("Se conservó su asignación de anime.")
        if target == DIGITAL_ART and conn.execute(
            "SELECT 1 FROM image_visible_people WHERE image_id=?", (image_id,),
        ).fetchone():
            notices.append("Se conservaron las personas asociadas.")
        conn.execute("UPDATE images SET image_type=?,image_type_source='manual' WHERE id=?", (target, image_id))
        conn.execute(
            "INSERT INTO manual_type_changes(image_id,digest,before_type,before_source,after_type) VALUES (?,?,?,?,?)",
            (image_id, digest, current, row["image_type_source"], target),
        )
    return target, tuple(notices)


def undo_type_change(conn):
    from .locations import ACTIVE_IMAGES

    conn.execute("BEGIN IMMEDIATE")
    with conn:
        change = conn.execute(
            """SELECT * FROM manual_type_changes WHERE undone_at IS NULL AND superseded_at IS NULL
               ORDER BY id DESC LIMIT 1""",
        ).fetchone()
        if change is None:
            raise ValueError("No hay correcciones de tipo para deshacer.")
        batch = change["batch_id"]
        if batch is None:
            selection, key, expected = "id=?", change["id"], 1
        else:
            selection, key = "batch_id=?", batch
            expected = conn.execute("SELECT image_count FROM manual_type_batches WHERE id=?", (batch,)).fetchone()[0]
        restored = conn.execute(
            f"""UPDATE images AS i SET image_type=c.before_type, image_type_source=c.before_source
                FROM (SELECT * FROM manual_type_changes WHERE {selection}
                      AND undone_at IS NULL AND superseded_at IS NULL) AS c
                WHERE {ACTIVE_IMAGES} AND i.id=c.image_id AND i.sha256=c.digest
                  AND i.image_type=c.after_type AND i.image_type_source='manual'""",
            (key,),
        )
        if restored.rowcount != expected:
            raise ValueError("Cambió una imagen o su tipo desde la última corrección. No se revirtió la operación.")
        conn.execute(f"UPDATE manual_type_changes SET undone_at=CURRENT_TIMESTAMP WHERE {selection}", (key,))
    return change["before_type"] if batch is None else expected
