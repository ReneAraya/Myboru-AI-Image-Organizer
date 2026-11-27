import json
import sqlite3
from dataclasses import dataclass

from .tagging import normalized_tag


AI_SOURCE = "wd-swinv2-v3"
PIXAI_SOURCE = "pixai-v1.0"
MODEL_NAMES = {AI_SOURCE: "WD SwinV2 v3", PIXAI_SOURCE: "PixAI v1.0"}
MODEL_VERSIONS = {AI_SOURCE: "v3", PIXAI_SOURCE: "v1.0"}
KIND_NAMES = {
    "anime": "Anime o franquicia", "character": "Personaje", "visual": "General",
    "style": "Estilo", "meta": "Metadatos", "rating": "Clasificación",
}
KIND_TERMS = {
    "anime": "anime", "personaje": "character", "general": "visual",
    "estilo": "style", "meta": "meta", "clasificacion": "rating",
}

CATALOG_START = (
    ("anime", "naruto", ("naruto_shippuden",)),
    ("character", "uzumaki_naruto", ("naruto_uzumaki", "naruto")),
    ("character", "haruno_sakura", ("sakura_haruno",)),
    ("anime", "sousou_no_frieren", ("frieren_beyond_journeys_end", "frieren")),
    ("character", "frieren", ()),
)


@dataclass(frozen=True, slots=True)
class Label:
    id: int
    kind: str
    name: str
    manual: bool
    confidence: float | None
    origins: tuple[tuple[str, str | None, float | None, str | None], ...] = ()


def ensure_tag(conn: sqlite3.Connection, kind: str, name: str) -> int:
    key = normalized_tag(name)
    if kind not in KIND_NAMES or not key or chr(0) in key or len(key) > 240:
        raise ValueError("Introduce una etiqueta y categoría válidas (máximo 240 caracteres).")
    tag = conn.execute(
        "SELECT id FROM tag_catalog WHERE kind = ? AND normalized_tag(name) = ? AND id IN "
        "(SELECT tag_id FROM tag_names WHERE name_key = ?) ORDER BY id LIMIT 1",
        (kind, key, key),
    ).fetchone()
    if tag is not None:
        return tag["id"]
    extended = kind in ("style", "meta", "rating")
    storage = ("visual", chr(0) + kind + ":" + key) if extended else (kind, key)
    tag_id = conn.execute("INSERT INTO tags(kind,name) VALUES (?,?)", storage).lastrowid
    if extended:
        conn.execute("INSERT INTO extended_tag_kinds VALUES (?,?,?)", (tag_id, kind, key))
    conn.execute("INSERT INTO tag_names VALUES (?,?)", (key, tag_id))
    return tag_id


def resolve_tag(conn: sqlite3.Connection, kind: str, name: str) -> int:
    key = normalized_tag(name)
    row = conn.execute(
        """SELECT t.id FROM tag_names n JOIN tag_catalog t ON t.id = n.tag_id
           WHERE n.name_key = ? AND t.kind = ?
           ORDER BY (normalized_tag(t.name) = ?) DESC, t.id LIMIT 1""",
        (key, kind, key),
    ).fetchone()
    return row[0] if row else ensure_tag(conn, kind, name)


def add_aliases(conn: sqlite3.Connection, kind: str, name: str, aliases: tuple[str, ...]) -> int:
    with conn:
        tag_id = ensure_tag(conn, kind, name)
        for alias in aliases:
            key = normalized_tag(alias)
            if not key or chr(0) in key or len(key) > 240:
                raise ValueError("Introduce alias válidos de hasta 240 caracteres.")
            conn.execute("INSERT OR IGNORE INTO tag_names VALUES (?,?)", (key, tag_id))
    return tag_id


def catalog_entries(conn: sqlite3.Connection, kind: str, prefix: str) -> list[tuple]:
    key = normalized_tag(prefix)
    return conn.execute(
        """SELECT t.name, group_concat(n.name_key, ', ') AS aliases
           FROM tag_catalog t JOIN tag_names n ON n.tag_id = t.id
           WHERE t.kind = ? AND t.id IN (
               SELECT tag_id FROM tag_names WHERE name_key >= ? AND name_key < ?
           )
           GROUP BY t.id ORDER BY t.name LIMIT 80""",
        (kind, key, key + chr(0x10FFFF)),
    ).fetchall()


DESCRIPTIVE_TAG = "t.kind!='rating' AND substr(t.name,1,7)!='rating:'"


def labels_for(conn: sqlite3.Connection, image_id: int, *, descriptive=False) -> list[Label]:
    scope = f"AND {DESCRIPTIVE_TAG}" if descriptive else ""
    rows = conn.execute(
        f"""SELECT t.id, t.kind, t.name, v.source, v.confidence, p.model_version, p.generated_at
            FROM visible_tags v JOIN tag_catalog t ON t.id = v.tag_id
            LEFT JOIN tag_provenance p
              ON p.image_id = v.image_id AND p.tag_id = v.tag_id AND p.source = v.source
            WHERE v.image_id = ? {scope} ORDER BY t.kind, t.name, v.source""",
        (image_id,),
    )
    groups: dict[int, list[sqlite3.Row]] = {}
    for row in rows:
        groups.setdefault(row["id"], []).append(row)
    labels = []
    for tag_id, group in groups.items():
        ai_rows = [row for row in group if row["source"] != "manual"]
        labels.append(Label(
            tag_id, group[0]["kind"], group[0]["name"], len(ai_rows) != len(group),
            max((row["confidence"] for row in ai_rows if row["confidence"] is not None), default=None),
            tuple((row["source"], row["model_version"], row["confidence"], row["generated_at"])
                  for row in ai_rows),
        ))
    return sorted(labels, key=lambda label: (not label.manual, label.kind, label.name))


def display_labels_for_images(conn, image_ids):
    if not image_ids:
        return {}
    rows = conn.execute(
        f"""SELECT v.image_id,t.name,CASE WHEN t.kind='anime' THEN t.id END AS anime_id
            FROM visible_tags v JOIN tag_catalog t ON t.id=v.tag_id
            WHERE v.image_id IN (SELECT value FROM json_each(?)) AND {DESCRIPTIVE_TAG}
            GROUP BY v.image_id,t.id ORDER BY v.image_id,max(v.source='manual') DESC,t.kind,t.name""",
        (json.dumps(image_ids),),
    )
    names = {}
    for row in rows:
        names.setdefault(row["image_id"], []).append((row["name"], row["anime_id"]))
    return {image_id: tuple(labels) for image_id, labels in names.items()}


def _assign_manual(conn: sqlite3.Connection, image_id: int, tag_id: int) -> None:
    conn.execute("DELETE FROM hidden_tags WHERE image_id = ? AND tag_id = ?", (image_id, tag_id))
    conn.execute(
        "INSERT OR IGNORE INTO image_tags VALUES (?,?,'manual',NULL)", (image_id, tag_id)
    )


def _hide(conn: sqlite3.Connection, image_id: int, tag_id: int) -> None:
    conn.execute(
        "DELETE FROM image_tags WHERE image_id = ? AND tag_id = ? AND source = 'manual'",
        (image_id, tag_id),
    )
    conn.execute("INSERT OR IGNORE INTO hidden_tags VALUES (?,?)", (image_id, tag_id))


def edit_label(
    conn: sqlite3.Connection, image_id: int, kind: str, name: str, old_id: int | None = None
) -> None:
    with conn:
        tag_id = resolve_tag(conn, kind, name)
        if old_id is not None and old_id != tag_id:
            _hide(conn, image_id, old_id)
        _assign_manual(conn, image_id, tag_id)


def remove_label(conn: sqlite3.Connection, image_id: int, tag_id: int) -> None:
    with conn:
        _hide(conn, image_id, tag_id)


def confirm_label(conn: sqlite3.Connection, image_id: int, tag_id: int) -> None:
    with conn:
        _assign_manual(conn, image_id, tag_id)


def set_review(conn: sqlite3.Connection, image_id: int, digest: bytes, reviewed: bool) -> None:
    with conn:
        conn.execute(
            """INSERT INTO tag_reviews SELECT id, sha256, ? FROM images WHERE id = ? AND sha256 = ?
               ON CONFLICT(image_id) DO UPDATE SET digest = excluded.digest, reviewed = excluded.reviewed""",
            (int(reviewed), image_id, digest),
        )


REVIEW_NEEDED = """(
    EXISTS (SELECT 1 FROM tag_reviews r
            WHERE r.image_id = i.id AND r.digest = i.sha256 AND r.reviewed = 0)
    OR (
        EXISTS (SELECT 1 FROM tag_inference f
                WHERE f.image_id = i.id AND f.digest = i.sha256 AND f.uncertain = 1
                UNION ALL
                SELECT 1 FROM pixai_inference p
                WHERE p.image_id = i.id AND p.digest = i.sha256 AND p.uncertain = 1)
        AND NOT EXISTS (SELECT 1 FROM tag_reviews r
                        WHERE r.image_id = i.id AND r.digest = i.sha256 AND r.reviewed = 1)
    )
)"""


def needs_review(conn: sqlite3.Connection, image_id: int) -> bool:
    row = conn.execute(f"SELECT {REVIEW_NEEDED} FROM images i WHERE id = ?", (image_id,)).fetchone()
    return row is not None and bool(row[0])
