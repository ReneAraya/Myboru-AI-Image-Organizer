"""Resolve PixAI's stored rating and manual corrections without changing the catalog schema."""

from dataclasses import dataclass

from .tag_store import PIXAI_SOURCE, ensure_tag


LEVELS = {"g": "General", "s": "Sensitive", "q": "Questionable", "e": "Explicit"}
CONTENT_FILTERS = {"": "Todas", "sfw": "SFW", "nsfw": "NSFW", "unclassified": "Sin clasificar"}
RATING_NAMES = tuple(f"rating:{code}" for code in LEVELS)
# Older/manual rows can also use the short names within the rating category.
_RATING_NAMES_SQL = ", ".join(f"'{name}'" for name in (*RATING_NAMES, *LEVELS))
_RATING_IDS = f"""SELECT tag_id FROM extended_tag_kinds
                 WHERE kind='rating' AND name IN ({_RATING_NAMES_SQL})"""

# Existing primary key (image_id, tag_id, source) finds at most two rows per rating tag.
# Manual choices come first, then highest confidence. Ties favor the more restrictive rating.
_CANDIDATES = f"""FROM image_tags x JOIN extended_tag_kinds k ON k.tag_id=x.tag_id
    JOIN images rated ON rated.id=x.image_id
    WHERE x.image_id={{image_id}} AND x.tag_id IN ({_RATING_IDS})
      AND x.source IN ('manual', '{PIXAI_SOURCE}')
      AND (x.source='manual' OR (rated.image_type!='real_life' AND x.confidence > 0 AND x.confidence <= 1))
    ORDER BY (x.source='manual') DESC, x.confidence DESC,
        CASE substr(k.name,-1) WHEN 'e' THEN 3 WHEN 'q' THEN 2 WHEN 's' THEN 1 ELSE 0 END DESC
    LIMIT 1"""
EFFECTIVE_RATING = f"(SELECT substr(k.name,-1) {_CANDIDATES.format(image_id='i.id')})"
CONTENT_PREDICATES = {
    "sfw": f"{EFFECTIVE_RATING} IN ('g','s')",
    "nsfw": f"{EFFECTIVE_RATING} IN ('q','e')",
    "unclassified": f"{EFFECTIVE_RATING} IS NULL",
}


@dataclass(frozen=True, slots=True)
class Rating:
    code: str
    source: str
    confidence: float | None


def rating_for(conn, image_id):
    row = conn.execute(
        f"SELECT substr(k.name,-1), x.source, x.confidence {_CANDIDATES.format(image_id='?')}",
        (image_id,),
    ).fetchone()
    return Rating(*row) if row is not None else None


def set_rating(conn, image_id, digest, code):
    if code is not None and code not in LEVELS:
        raise ValueError("Selecciona una clasificación válida.")
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        if not conn.execute(
            "SELECT 1 FROM images WHERE id=? AND sha256=? AND present=1", (image_id, digest)
        ).fetchone():
            raise ValueError("La imagen cambió o ya no está disponible.")
        conn.execute(
            f"DELETE FROM image_tags WHERE image_id=? AND source='manual' AND tag_id IN ({_RATING_IDS})",
            (image_id,),
        )
        if code is not None:
            tag_id = ensure_tag(conn, "rating", f"rating:{code}")
            conn.execute("INSERT INTO image_tags VALUES (?,?,'manual',NULL)", (image_id, tag_id))


def is_rating_prediction(label):
    return (label.kind == "rating" and label.name in RATING_NAMES
            and label.confidence is not None and 0 < label.confidence <= 1)

