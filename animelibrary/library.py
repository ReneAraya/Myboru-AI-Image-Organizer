import sqlite3
from dataclasses import dataclass, field, replace
from pathlib import Path

from .analysis_store import VISUAL_REVIEW_NEEDED
from .content_rating import CONTENT_PREDICATES
from .face_store import people_for_images
from .image_types import UNCLASSIFIED, image_label_names, type_filter
from .locations import ACTIVE_IMAGES
from .tagging import normalized_tag
from .tag_store import DESCRIPTIVE_TAG, KIND_TERMS, REVIEW_NEEDED, display_labels_for_images


PAGE_SIZE = 72
MAX_SEARCH_TAGS = 10
SORTS = {
    "name": ("i.name COLLATE NOCASE", False),
    "date": ("COALESCE(i.modified_ns, 0)", True),
    "resolution": ("COALESCE(i.width * i.height, 0)", True),
    "size": ("COALESCE(i.size, 0)", True),
}
AVAILABLE = "i.present = 1 AND i.sha256 IS NOT NULL"


@dataclass(frozen=True, slots=True)
class Query:
    text: str = ""
    sort: str = "name"
    format: str = ""
    review_only: bool = False
    location: str | None = None
    content: str = ""
    image_types: tuple[str, ...] = ()
    person_id: int | None = None


@dataclass(frozen=True, slots=True)
class ImageEntry:
    id: int
    path: Path
    name: str
    width: int | None
    height: int | None
    format: str | None
    digest: bytes
    sort_key: str | int
    availability: str = "available"
    location_id: int | None = None
    image_type: str = UNCLASSIFIED
    labels: tuple[str, ...] = field(default=(), compare=False)
    confirmed_people: tuple[str, ...] = field(default=(), compare=False)
    anime_labels: tuple[tuple[str, int], ...] = field(default=(), compare=False)
    type_detail: str = field(default="", compare=False)
    people: tuple[tuple[int, str], ...] = field(default=(), compare=False)

    def with_labels(self, labels):
        labels = tuple(labels)
        return replace(self, labels=tuple(name for name, _ in labels),
                       anime_labels=tuple((name, tag_id) for name, tag_id in labels if tag_id is not None))

    def with_people(self, people):
        people = tuple(people)
        return replace(self, people=people, confirmed_people=tuple(name for _, name in people))

    @property
    def display_labels(self):
        return image_label_names(self.image_type, self.labels, confirmed_people=self.confirmed_people)


@dataclass(frozen=True, slots=True)
class Page:
    rows: tuple[ImageEntry, ...]
    total: int
    index: int


def _entry(row: sqlite3.Row) -> ImageEntry:
    return ImageEntry(
        row["id"], Path(row["path"]), row["name"], row["width"], row["height"],
        row["format"], row["sha256"], row["sort_key"], row["availability"], row["location_id"], row["image_type"],
    )


def _entries_with_labels(conn, rows):
    entries = tuple(map(_entry, rows))
    ids = tuple(entry.id for entry in entries)
    labels = display_labels_for_images(conn, ids)
    people = people_for_images(conn, ids)
    return tuple(entry.with_labels(labels.get(entry.id, ())).with_people(people.get(entry.id, ()))
                 for entry in entries)


def search_key(token: str) -> tuple[bool, str | None, str]:
    exclude = token.startswith("-")
    body = token[1:] if exclude else token
    scope, separator, value = body.partition(":")
    kind = KIND_TERMS.get(scope.casefold()) if separator else None
    return exclude, kind, normalized_tag(value if kind else body)


def search_tokens(text: str) -> tuple[str, ...]:
    seen = set()
    tokens = []
    for original in text.split():
        key = search_key(original)
        if key[2] and key not in seen:
            tokens.append(original)
            seen.add(key)
    return tuple(tokens)


def location_filter(category):
    if category == "unassigned":
        return "i.location_id IN (SELECT id FROM locations WHERE role='pending')", ()
    if category in ("source", "destination"):
        return "i.location_id IN (SELECT id FROM locations WHERE role=?)", (category,)
    return "1", ()


def ordered_count(conn, image_types=()):
    kind, args = type_filter(image_types)
    return conn.execute(
        f"""SELECT count(*) FROM images i WHERE {ACTIVE_IMAGES}
            AND i.location_id IN (SELECT id FROM locations WHERE role='destination') AND {kind}""", args,
    ).fetchone()[0]


def category_counts(conn):
    counts = dict.fromkeys(("source", "destination", "unassigned"), 0)
    for row in conn.execute(
        f"""SELECT l.role,count(*) AS total FROM images i JOIN locations l ON l.id=i.location_id
            WHERE {ACTIVE_IMAGES} GROUP BY i.location_id"""
    ):
        role = row["role"]
        counts[role if role in counts else "unassigned"] += row["total"]
    return counts


def _filters(query: Query) -> tuple[str, list]:
    scope, arguments = location_filter(query.location)
    kind, types = type_filter(query.image_types)
    clauses, values = [ACTIVE_IMAGES if query.location else AVAILABLE, scope, kind], [*arguments, *types]
    if query.person_id is not None:
        clauses.append("i.id IN (SELECT image_id FROM image_visible_people WHERE person_id=?)")
        values.append(query.person_id)
    if query.format:
        clauses.append("i.format = ?")
        values.append(query.format)
    if query.review_only:
        clauses.append(f"({VISUAL_REVIEW_NEEDED} OR (i.image_type!='real_life' AND {REVIEW_NEEDED}))")
    if query.content:
        clauses.append(CONTENT_PREDICATES[query.content])
    tokens = search_tokens(query.text)
    if len(tokens) > MAX_SEARCH_TAGS:
        raise ValueError(f"Cada búsqueda admite hasta {MAX_SEARCH_TAGS} etiquetas.")
    for exclude, kind, key in map(search_key, tokens):
        kind_sql = "JOIN tag_catalog t ON t.id = n.tag_id" if kind else ""
        kind_filter = " AND t.kind = ?" if kind else ""
        operator = "NOT IN" if exclude else "IN"
        clauses.append(
            f"""i.id {operator} (
                SELECT v.image_id FROM tag_names n JOIN visible_tags v ON v.tag_id = n.tag_id
                {kind_sql} WHERE n.name_key = ?{kind_filter}
            )"""
        )
        values.append(key)
        if kind:
            values.append(kind)
    return " AND ".join(clauses), values


def _select(order: str) -> str:
    return f"""SELECT i.id, i.path, i.name, i.width, i.height, i.format, i.sha256,i.location_id,i.image_type,
                      {order} AS sort_key, coalesce(l.status,'available') AS availability
                      FROM images i LEFT JOIN locations l ON l.id=i.location_id"""


def page(conn: sqlite3.Connection, query: Query, index: int, size: int = PAGE_SIZE) -> Page:
    filters, values = _filters(query)
    order, descending = SORTS[query.sort]
    direction = "DESC" if descending else "ASC"
    conn.execute("BEGIN")
    try:
        total = conn.execute(f"SELECT COUNT(*) FROM images i WHERE {filters}", values).fetchone()[0]
        index = min(max(0, index), max(0, (total - 1) // size))
        rows = conn.execute(
            f"""{_select(order)} WHERE {filters} ORDER BY {order} {direction}, i.id {direction}
                LIMIT ? OFFSET ?""",
            [*values, size, index * size],
        )
        entries = _entries_with_labels(conn, rows)
    finally:
        conn.rollback()
    return Page(entries, total, index)


def image_in_query(conn: sqlite3.Connection, query: Query, image_id: int):
    filters, values = _filters(query)
    order, _ = SORTS[query.sort]
    row = conn.execute(
        f"{_select(order)} WHERE {filters} AND i.id = ?", [*values, image_id]
    ).fetchone()
    return _entries_with_labels(conn, (row,))[0] if row is not None else None


def neighbor(conn: sqlite3.Connection, query: Query, anchor: ImageEntry, forward: bool):
    filters, values = _filters(query)
    order, descending = SORTS[query.sort]
    ascending = forward != descending
    comparison = ">" if ascending else "<"
    direction = "ASC" if ascending else "DESC"
    row = conn.execute(
        f"""{_select(order)} WHERE {filters} AND ({order}, i.id) {comparison} (?, ?)
            ORDER BY {order} {direction}, i.id {direction} LIMIT 1""",
        [*values, anchor.sort_key, anchor.id],
    ).fetchone()
    return _entries_with_labels(conn, (row,))[0] if row is not None else None


def suggestions(conn: sqlite3.Connection, word: str, limit: int = 20) -> tuple[str, ...]:
    negative = word.startswith("-")
    token = word[1:] if negative else word
    scope, separator, value = token.partition(":")
    kind = KIND_TERMS.get(scope.casefold()) if separator else None
    prefix = normalized_tag(value if kind else token)
    if not prefix:
        return ()
    matches = conn.execute(
        """SELECT DISTINCT n.name_key FROM tag_names n JOIN tag_catalog t ON t.id = n.tag_id
           WHERE n.name_key >= ? AND n.name_key < ? AND (? IS NULL OR t.kind = ?)
           ORDER BY n.name_key LIMIT ?""",
        (prefix, prefix + chr(0x10FFFF), kind, kind, limit),
    )
    start = ("-" if negative else "") + (scope.casefold() + ":" if kind else "")
    return tuple(start + row[0] for row in matches)


def popular_labels(conn: sqlite3.Connection, limit: int = 18, *, image_types=()) -> tuple[str, ...]:
    kind, args = type_filter(image_types)
    return tuple(row[0] for row in conn.execute(
        f"""SELECT t.name FROM visible_tags v JOIN tag_catalog t ON t.id = v.tag_id
            JOIN images i ON i.id = v.image_id
            WHERE {ACTIVE_IMAGES} AND i.location_id IN (SELECT id FROM locations WHERE role='destination')
              AND {kind} AND {DESCRIPTIVE_TAG}
            GROUP BY t.id ORDER BY COUNT(DISTINCT v.image_id) DESC, t.name LIMIT ?""",
        (*args, limit),
    ))
