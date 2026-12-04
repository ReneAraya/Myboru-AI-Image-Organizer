import json
import os
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from .face_store import people_for_images
from .files import native_path, path_key, require_plain_directory
from .franchise_names import resolve_name
from .library import ImageEntry, location_filter
from .locations import ACTIVE_IMAGES, STATUS, memberships, verify_entries
from .analysis_store import GENERAL_LABEL_COUNT, VISUAL_REVIEW_NEEDED
from .image_types import ANIME_TYPES, REAL_LIFE, UNCLASSIFIED, type_filter
from .siglip_assets import MODEL_ID, MODEL_REVISION
from .tag_store import AI_SOURCE, DESCRIPTIVE_TAG, PIXAI_SOURCE, _assign_manual, display_labels_for_images, ensure_tag
from .tagging import normalized_tag


IDENTIFIED, REVIEW, UNKNOWN = range(3)
STATE_LABELS = ("Identificada", "Requiere confirmación", "Sin identificar")
FACE_FILTERS = (
    (None, "Todas las imágenes"),
    ("without_group", "Sin grupo facial"),
    ("pending_group", "Con grupo pendiente"),
    ("confirmed_person", "Con persona confirmada"),
)
PAGE_SIZE = 48
INVALID_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
RESERVED = re.compile(r"^(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[0-9¹²³]|LPT[0-9¹²³])$", re.I)


def anime_name(key):
    return " ".join(
        word if index and word in ("de", "del", "no", "of", "the", "to") else word.capitalize()
        for index, word in enumerate(key.split("_"))
    )


def valid_component(value):
    return (value == value.strip() and value == value.rstrip(".") and value not in ("", ".", "..")
            and not INVALID_FILENAME.search(value) and not RESERVED.fullmatch(value.split(".")[0].rstrip())
            and len(value.encode("utf-16-le")) <= 510 and bool(PureWindowsPath(value).name))


def folder_name(value):
    name = INVALID_FILENAME.sub(" ", unicodedata.normalize("NFC", value))
    name = " ".join(name.split())[:100].rstrip(". ")
    if RESERVED.fullmatch(name.split(".")[0].rstrip()):
        name = f"_{name}"
    if not valid_component(name):
        raise ValueError("Introduce un nombre de carpeta válido para Windows.")
    return name


@dataclass(frozen=True, slots=True)
class Series:
    id: int
    name: str
    folder: str


@dataclass(frozen=True, slots=True)
class Candidate:
    key: str
    name: str
    score: float | None
    manual: bool


@dataclass(frozen=True, slots=True)
class Proposal:
    entry: ImageEntry
    state: int
    anime: Series | None
    candidates: tuple[Candidate, ...]
    crossover: bool
    approved: bool
    excluded: bool
    issue: str
    destination: Path | None


def settings(conn):
    return conn.execute("SELECT * FROM organization_settings WHERE singleton=1").fetchone()


def save_settings(conn, destination, confidence, candidate):
    if not 0 <= candidate <= confidence <= 1:
        raise ValueError("El umbral de candidatos debe ser menor o igual al de identificación.")
    with conn:
        conn.execute(
            "UPDATE organization_settings SET destination=?,confidence=?,candidate=? WHERE singleton=1",
            (str(destination or ""), confidence, candidate),
        )


def save_thresholds(conn, confidence, candidate):
    if not 0 <= candidate <= confidence <= 1:
        raise ValueError("El umbral de candidatos debe ser menor o igual al de identificación.")
    with conn:
        conn.execute("UPDATE organization_settings SET confidence=?,candidate=? WHERE singleton=1",
                     (confidence, candidate))


def _default_folder(tag_id, name):
    try:
        return folder_name(anime_name(name))
    except ValueError:
        return f"Anime {tag_id}"


def _available_folder(conn, tag_id, name):
    stem = _default_folder(tag_id, name)
    candidate = stem
    index = 0
    while conn.execute(
        "SELECT 1 FROM anime_folders WHERE folder_key=?1 UNION ALL "
        "SELECT 1 FROM anime_groups WHERE folder_key=?1 LIMIT 1", (path_key(Path(candidate)),),
    ).fetchone():
        index += 1
        candidate = f"{stem} ({tag_id}-{index})"
    return candidate


def _ensure_folder(conn, tag_id, name):
    if not conn.execute("SELECT 1 FROM anime_folders WHERE tag_id=?", (tag_id,)).fetchone():
        folder = _available_folder(conn, tag_id, name)
        conn.execute("INSERT INTO anime_folders VALUES (?,?,?)", (tag_id, folder, path_key(Path(folder))))


ANIME_TAG_SOURCES = f"""(v.source IN ('manual', '{PIXAI_SOURCE}') OR (
    v.source='{AI_SOURCE}' AND v.confidence>0 AND v.confidence<=1 AND EXISTS (
        SELECT 1 FROM tag_inference w JOIN images tagged ON tagged.id=w.image_id
        WHERE w.image_id=v.image_id AND w.digest=tagged.sha256 AND w.state='done'
    )
))"""


def search_series(conn, text="", *, exact=False, limit=60, tagged=False):
    key = normalized_tag(text)
    last = key + chr(0x10FFFF)
    where = "name_key = :key" if exact else "name_key >= :key AND name_key < :last"
    target = "m.franchise_id" if tagged else "coalesce(alias.tag_id,m.canonical_id)"
    exact_link = """LEFT JOIN tags exact ON exact.kind='anime' AND exact.name=n.name_key AND (
                EXISTS (SELECT 1 FROM organization_franchise_links l WHERE l.franchise_id=exact.id)
                OR EXISTS (SELECT 1 FROM organization_franchise_links l WHERE l.member_id=exact.id AND l.kind='anime')
            )""" if tagged else ""
    source = "coalesce(exact.id,alias.tag_id,n.tag_id)" if tagged else "coalesce(alias.tag_id,n.tag_id)"
    used = f"""WHERE t.id IN (
        SELECT m.franchise_id FROM organization_franchise_map m
        WHERE EXISTS (
            SELECT 1 FROM visible_tags v WHERE v.tag_id=m.source_id AND {ANIME_TAG_SOURCES}
        )
    )""" if tagged else ""
    rows = conn.execute(
        f"""WITH matches AS (
            SELECT n.tag_id, n.name_key
            FROM tag_names n JOIN tags t ON t.id=n.tag_id AND t.kind='anime' WHERE {where}
            UNION
            SELECT tag_id, name_key FROM anime_aliases WHERE {where}
        ), resolved AS (
            SELECT DISTINCT {target} AS id FROM matches n
            LEFT JOIN anime_aliases alias ON alias.name_key=n.name_key
            {exact_link}
            JOIN organization_franchise_map m ON m.source_id={source}
        )
        SELECT t.id,t.name,f.folder FROM resolved JOIN tags t USING(id)
        LEFT JOIN effective_anime_folders f ON f.tag_id=t.id {used} ORDER BY t.name LIMIT :limit""",
        {"key": key, "last": last, "limit": limit},
    )
    return tuple(Series(r["id"], anime_name(r["name"]), r["folder"] or _default_folder(r["id"], r["name"]))
                 for r in rows)


def save_series(conn, name, folder, aliases, tag_id=None):
    if not normalized_tag(name):
        raise ValueError("Escribe un nombre de anime.")
    name = name.strip()
    folder = folder_name(folder or name)
    with conn:
        if tag_id is None:
            matches = search_series(conn, name, exact=True)
            if matches:
                raise ValueError("El nombre ya corresponde al catálogo. Elígelo para editarlo.")
            tag_id = ensure_tag(conn, "anime", name)
        tag = conn.execute("SELECT name FROM tags WHERE id=? AND kind='anime'", (tag_id,)).fetchone()
        if tag is None:
            raise ValueError("El anime ya no está disponible.")
        occupied = conn.execute("SELECT tag_id FROM anime_folders WHERE folder_key=?", (path_key(Path(folder)),)).fetchone()
        if occupied is not None and occupied[0] != tag_id:
            raise ValueError("Esa carpeta ya pertenece a otro anime.")
        if conn.execute(
            """SELECT 1 FROM anime_groups g WHERE g.folder_key=?
               AND NOT EXISTS (SELECT 1 FROM anime_group_members m WHERE m.group_id=g.id AND m.tag_id=?)""",
            (path_key(Path(folder)), tag_id),
        ).fetchone():
            raise ValueError("Esa carpeta ya pertenece a un grupo de series.")
        conn.execute(
            """INSERT INTO anime_folders VALUES (?,?,?) ON CONFLICT(tag_id) DO UPDATE
               SET folder=excluded.folder, folder_key=excluded.folder_key""",
            (tag_id, folder, path_key(Path(folder))),
        )
        conn.execute("DELETE FROM anime_aliases WHERE tag_id=?", (tag_id,))
        keys = set(map(normalized_tag, aliases))
        if not all(k and "\0" not in k and len(k) <= 240 for k in keys):
            raise ValueError("Introduce alias válidos de hasta 240 caracteres.")
        try:
            conn.executemany("INSERT INTO anime_aliases VALUES (?,?)", ((k, tag_id) for k in keys if k != tag["name"]))
        except sqlite3.IntegrityError as error:
            raise ValueError("Alguno de los alias ya está asignado a otro anime.") from error
    return series_by_id(conn, tag_id)


def series_by_id(conn, tag_id):
    row = conn.execute(
        """SELECT t.id,t.name,f.folder FROM tags t LEFT JOIN effective_anime_folders f ON f.tag_id=t.id
           WHERE t.id=? AND t.kind='anime'""", (tag_id,),
    ).fetchone()
    if row:
        return Series(row["id"], anime_name(row["name"]), row["folder"] or _available_folder(conn, row["id"], row["name"]))
    return None


def candidate_series(conn, key):
    row = conn.execute("SELECT id FROM tags WHERE kind='anime' AND name=?", (key,)).fetchone()
    if row:
        canonical = conn.execute("SELECT canonical_id FROM organization_anime_map WHERE source_id=?", (row[0],)).fetchone()
        return series_by_id(conn, canonical[0] if canonical else row[0])
    matches = search_series(conn, key, exact=True)
    return matches[0] if len(matches) == 1 else None


def franchise_relations(conn, franchise="", *, franchise_ids=None):
    where, names = "instr(f.name,?) > 0", (normalized_tag(franchise),)
    if franchise_ids is not None:
        where += " AND r.franchise_id IN (SELECT value FROM json_each(?))"
        names += (json.dumps(tuple(franchise_ids)),)
    return conn.execute(
        f"""SELECT r.member_id,r.franchise_id,r.kind,m.name AS member,f.name AS franchise
            FROM organization_franchise_links r JOIN tags m ON m.id=r.member_id JOIN tags f ON f.id=r.franchise_id
            WHERE {where} ORDER BY f.name,r.kind,m.name""", names,
    ).fetchall()


def confirmed_franchise_links(conn, franchise_ids=None):
    # Undone changes do not establish provenance. The last active event for a pair wins.
    scope, values = "", ()
    if franchise_ids is not None:
        scope = "AND franchise_id IN (SELECT value FROM json_each(?))"
        values = (json.dumps(tuple(franchise_ids)),)
    return {tuple(row) for row in conn.execute(
        f"""WITH events AS (
                SELECT change.id, events.key='added' AS added,
                       json_extract(link.value,'$[1]') AS member_id,
                       json_extract(link.value,'$[2]') AS franchise_id
                FROM organization_franchise_changes change, json_each(change.changes) events, json_each(events.value) link
                WHERE change.undone_at IS NULL AND events.key IN ('added','removed')
            ), latest AS (
                SELECT member_id,franchise_id,added,
                       row_number() OVER (PARTITION BY member_id,franchise_id ORDER BY id DESC,added DESC) AS position
                FROM events WHERE 1 {scope}
            )
            SELECT member_id,franchise_id FROM latest WHERE position=1 AND added""", values,
    )}


def _link_franchise(conn, kind, member_id, franchise_id):
    if member_id == franchise_id:
        raise ValueError("Una obra no puede pertenecer a sí misma.")
    if conn.execute("""SELECT 1 FROM organization_franchise_links
                       WHERE kind='anime' AND member_id=?""", (franchise_id,)).fetchone():
        raise ValueError("El destino debe ser la franquicia principal de la obra.")
    if kind == "anime":
        if conn.execute("SELECT 1 FROM organization_franchise_links WHERE franchise_id=?", (member_id,)).fetchone():
            raise ValueError("Una franquicia principal con relaciones no puede agregarse como obra.")
        linked = conn.execute("SELECT franchise_id FROM organization_franchise_links WHERE member_id=?",
                              (member_id,)).fetchone()
        if linked is not None and linked[0] != franchise_id:
            raise ValueError("La obra ya pertenece a una franquicia. Edita su relación existente.")
    return conn.execute("INSERT OR IGNORE INTO organization_franchise_links VALUES (?,?,?)",
                        (member_id, franchise_id, kind)).rowcount


def _delete_franchise_link(conn, member_id, franchise_id):
    row = conn.execute("DELETE FROM organization_franchise_links WHERE member_id=? AND franchise_id=? RETURNING kind",
                       (member_id, franchise_id)).fetchone()
    if row is None:
        raise ValueError("La relación ya no está disponible.")
    return (row["kind"], member_id, franchise_id)


def _record_franchise_change(conn, removed, added):
    if removed or added:
        conn.execute("INSERT INTO organization_franchise_changes(changes) VALUES (?)",
                     (json.dumps({"removed": removed, "added": added}),))


def specific_work(conn, proposal):
    if proposal.state != IDENTIFIED or proposal.anime is None:
        return None
    work = conn.execute(
        """SELECT t.name FROM visible_tags v
           JOIN organization_franchise_map m ON m.source_id=v.tag_id AND m.franchise_id=?
           JOIN tags t ON t.id=v.tag_id
           JOIN pixai_inference p ON p.image_id=v.image_id AND p.digest=? AND p.state='done' AND p.uncertain=0
           WHERE v.image_id=? AND v.source=? AND m.source_id!=m.franchise_id
             AND v.confidence BETWEEN (SELECT confidence FROM organization_settings WHERE singleton=1) AND 1
           ORDER BY v.confidence DESC,t.id LIMIT 2""",
        (proposal.anime.id, proposal.entry.digest, proposal.entry.id, PIXAI_SOURCE),
    ).fetchall()
    return anime_name(work[0]["name"]) if len(work) == 1 else None


@dataclass(frozen=True, slots=True)
class FranchiseBatch:
    added: tuple
    removed: tuple

    @property
    def affected(self):
        return frozenset(franchise for _, _, franchise in self.added + self.removed)


def update_franchise_relations(conn, members=(), franchise=None, *, previous=(), preview=False):
    """Prepare or apply one confirmed batch and retain one reversible journal entry."""
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        desired = {}
        if members:
            target = ensure_tag(conn, "anime", resolve_name(conn, "anime", franchise))
            for kind, member in members:
                key = resolve_name(conn, kind, member)
                member_id = ensure_tag(conn, kind, key)
                desired[(member_id, target)] = (kind, key)

        removed = []
        for pair in dict.fromkeys(previous):
            if pair in desired:
                if not conn.execute(
                    "SELECT 1 FROM organization_franchise_links WHERE member_id=? AND franchise_id=?", pair,
                ).fetchone():
                    raise ValueError("Una de las relaciones seleccionadas ya no está disponible.")
                del desired[pair]
            else:
                removed.append(_delete_franchise_link(conn, *pair))

        added, conflicts = [], []
        for (member_id, target), (kind, key) in desired.items():
            link = (kind, member_id, target)
            try:
                if _link_franchise(conn, *link):
                    added.append(link)
            except ValueError as error:
                conflicts.append(f"{anime_name(key)} · {error}")
        if conflicts:
            summary = "\n".join(conflicts[:6])
            if len(conflicts) > 6:
                summary += f"\nY {len(conflicts) - 6} conflictos más."
            raise ValueError(summary)

        if preview:
            conn.rollback()
        else:
            _record_franchise_change(conn, removed, added)
        return FranchiseBatch(tuple(added), tuple(removed))


def save_franchise_relation(conn, kind, member, franchise, *, previous=None):
    result = update_franchise_relations(conn, ((kind, member),), franchise, previous=(previous,) if previous else ())
    return bool(result.affected)


def remove_franchise_relation(conn, member_id, franchise_id):
    update_franchise_relations(conn, previous=((member_id, franchise_id),))


def undo_franchise_change(conn):
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        row = conn.execute("""SELECT id,changes FROM organization_franchise_changes
                              WHERE undone_at IS NULL ORDER BY id DESC LIMIT 1""").fetchone()
        if row is None:
            return frozenset()
        change = json.loads(row["changes"])
        for _, member, franchise in change["added"]:
            _delete_franchise_link(conn, member, franchise)
        for link in change["removed"]:
            _link_franchise(conn, *link)
        conn.execute("UPDATE organization_franchise_changes SET undone_at=CURRENT_TIMESTAMP WHERE id=?", (row["id"],))
        return frozenset(franchise for _, _, franchise in change["added"] + change["removed"])


ANALYZE = """
WITH targets AS {scope_hint} (
    SELECT id,sha256 FROM images WHERE present=1 AND sha256 IS NOT NULL {target_filter}
), aliases AS {alias_hint} (
    SELECT source_id,canonical_id,franchise_id FROM organization_franchise_map
), current_models AS {scope_hint} (
    SELECT i.id, :pixai AS source, p.uncertain FROM targets i {scope_join} pixai_inference p
        ON p.image_id=i.id AND p.digest=i.sha256 AND p.state='done'
    UNION ALL
    SELECT i.id, :wd, w.uncertain FROM targets i {scope_join} tag_inference w
        ON w.image_id=i.id AND w.digest=i.sha256 AND w.state='done'
), raw AS {scope_hint} (
    SELECT v.image_id, CASE WHEN v.source='manual' THEN m.canonical_id ELSE m.franchise_id END AS tag_id,
           v.source, v.confidence
    FROM targets i {scope_join} visible_tags v {scope_join} aliases m
    WHERE v.image_id=i.id AND m.source_id=v.tag_id
        AND ((v.source='manual' AND NOT EXISTS (
            SELECT 1 FROM organization_assignments old
            WHERE old.image_id=i.id AND old.tag_id=v.tag_id AND old.digest != i.sha256
        )) OR (v.confidence BETWEEN :candidate AND 1 AND v.confidence>0 AND EXISTS (
            SELECT 1 FROM current_models model WHERE model.id=i.id AND model.source=v.source
        )))
), chosen AS (
    SELECT image_id, coalesce(max(CASE WHEN source=:pixai THEN source END),
                             max(CASE WHEN source=:wd THEN source END)) AS source
    FROM raw GROUP BY image_id
), works AS (
    SELECT r.image_id, r.tag_id, max(r.source='manual') AS manual,
        max(CASE WHEN r.source!='manual' THEN r.confidence END) AS score
    FROM raw r JOIN chosen c ON c.image_id=r.image_id
    WHERE r.source='manual' OR r.source=c.source
    GROUP BY r.image_id,r.tag_id
), character_evidence AS (
    SELECT v.image_id, link.franchise_id AS tag_id, max(v.confidence) AS character_score,
           count(DISTINCT CASE WHEN v.confidence>=:confidence THEN v.tag_id END) AS strong_characters
    FROM targets i {scope_join} visible_tags v ON v.image_id=i.id
    {scope_join} organization_franchise_links link ON link.member_id=v.tag_id AND link.kind='character'
    LEFT JOIN chosen c ON c.image_id=i.id
    WHERE v.confidence BETWEEN :candidate AND 1 AND v.confidence>0
      AND v.source=coalesce(c.source, (SELECT m.source FROM current_models m WHERE m.id=i.id
                                       ORDER BY (m.source=:pixai) DESC LIMIT 1))
      AND EXISTS (SELECT 1 FROM current_models m WHERE m.id=i.id AND m.source=v.source)
      AND NOT EXISTS (SELECT 1 FROM organization_franchise_links rival
                      WHERE rival.member_id=v.tag_id AND rival.franchise_id!=link.franchise_id)
    GROUP BY v.image_id,link.franchise_id
), participants AS (
    SELECT image_id,tag_id FROM works UNION SELECT image_id,tag_id FROM character_evidence
), relevant AS (
    SELECT p.image_id,p.tag_id,coalesce(w.manual,0) AS manual,w.score,
           c.character_score,coalesce(c.strong_characters,0) AS strong_characters
    FROM participants p
    LEFT JOIN works w ON w.image_id=p.image_id AND w.tag_id=p.tag_id
    LEFT JOIN character_evidence c ON c.image_id=p.image_id AND c.tag_id=p.tag_id
), predominant AS (
    SELECT primary_work.image_id,primary_work.tag_id
    FROM relevant primary_work
    WHERE primary_work.score>=:confidence AND primary_work.strong_characters>0
      AND NOT EXISTS (
          SELECT 1 FROM relevant rival WHERE rival.image_id=primary_work.image_id AND rival.tag_id!=primary_work.tag_id
          AND (rival.score IS NOT NULL OR rival.strong_characters>=primary_work.strong_characters)
      )
), evidence AS (
    SELECT r.image_id, sum(manual) AS confirmed, count(*) AS alternatives,
        max(CASE WHEN manual THEN tag_id END) AS confirmed_tag,
        max(tag_id) AS sole_tag, max(score) AS best,
        json_group_array(json_array(t.name,coalesce(score,character_score),manual) ORDER BY r.tag_id) AS candidates
    FROM relevant r JOIN tags t ON t.id=r.tag_id GROUP BY r.image_id
), crossovers AS (
    SELECT DISTINCT v.image_id FROM targets i
    {scope_join} visible_tags v ON v.image_id=i.id
    {scope_join} tags t ON t.id=v.tag_id AND t.kind='visual'
    {scope_join} tag_names n ON n.tag_id=t.id AND n.name_key='crossover'
    LEFT JOIN chosen c ON c.image_id=i.id
    WHERE (v.source='manual' OR EXISTS (
            SELECT 1 FROM current_models model WHERE model.id=i.id AND model.source=v.source
                AND model.source=coalesce(c.source,:pixai)
        ))
)
INSERT INTO organization_review(image_id,digest,state,tag_id,candidates,crossover)
SELECT i.id,i.sha256,
    CASE WHEN a.tag_id IS NOT NULL OR e.confirmed=1 THEN 0
         WHEN e.confirmed>1 THEN 1
         WHEN e.alternatives IS NULL THEN CASE WHEN x.image_id IS NOT NULL THEN 1 ELSE 2 END
         WHEN coalesce(model.uncertain,0)=0 AND (
             (e.alternatives=1 AND e.best>=:confidence AND x.image_id IS NULL)
             OR (e.alternatives>1 AND p.tag_id IS NOT NULL)
         ) THEN 0
         ELSE 1 END,
    CASE WHEN a.tag_id IS NOT NULL THEN a.tag_id
         WHEN e.confirmed=1 THEN e.confirmed_tag
         WHEN e.alternatives=1 THEN e.sole_tag
         WHEN coalesce(model.uncertain,0)=0 THEN p.tag_id END,
    coalesce(e.candidates,'[]'), (x.image_id IS NOT NULL OR coalesce(e.alternatives,0)>1)
FROM targets i
LEFT JOIN evidence e ON e.image_id=i.id
LEFT JOIN chosen c ON c.image_id=i.id
LEFT JOIN organization_assignments a ON a.image_id=i.id AND a.digest=i.sha256
    AND EXISTS (SELECT 1 FROM visible_tags v WHERE v.image_id=a.image_id
                AND v.tag_id=a.tag_id AND v.source='manual')
LEFT JOIN crossovers x ON x.image_id=i.id
LEFT JOIN predominant p ON p.image_id=i.id
LEFT JOIN current_models model ON model.id=i.id AND model.source=c.source
WHERE 1
ON CONFLICT(image_id) DO UPDATE SET
    digest=excluded.digest,
    state=excluded.state,
    tag_id=excluded.tag_id,
    candidates=excluded.candidates,
    crossover=excluded.crossover,
    approved=CASE WHEN organization_review.digest=excluded.digest AND excluded.state=0
                       AND organization_review.tag_id=excluded.tag_id
                  THEN organization_review.approved ELSE 0 END,
    excluded=CASE WHEN organization_review.digest=excluded.digest
                  THEN organization_review.excluded ELSE 0 END
WHERE organization_review.digest IS NOT excluded.digest OR (
    NOT EXISTS (
        SELECT 1 FROM images organized LEFT JOIN locations l ON l.id=organized.location_id
        WHERE organized.id=excluded.image_id AND (l.role='destination' OR EXISTS (
            SELECT 1 FROM file_operation_items item JOIN organization_jobs job ON job.operation_id=item.operation_id
            WHERE item.image_id=organized.id AND item.digest=organized.sha256
              AND item.state='complete' AND item.destination=organized.path
        ))
    )
    AND (organization_review.approved=0 OR EXISTS (
        SELECT 1 FROM visible_tags v JOIN tags t ON t.id=v.tag_id
        WHERE v.image_id=excluded.image_id AND v.source='manual' AND t.kind='anime'
    ))
    AND (organization_review.state IS NOT excluded.state
         OR organization_review.tag_id IS NOT excluded.tag_id
         OR organization_review.candidates IS NOT excluded.candidates
         OR organization_review.crossover IS NOT excluded.crossover
         OR (organization_review.approved=1 AND excluded.state!=0))
)
"""


def rebuild_reviews(conn, image_ids=None):
    """Refresh derived proposals in the caller's transaction using the affected images."""
    if image_ids is not None and not image_ids:
        return
    scope = " IN (SELECT value FROM json_each(:ids))" if image_ids is not None else ""
    target_filter = "AND id" + scope if scope else ""
    review_filter = " AND image_id" + scope if scope else ""
    arguments = {**dict(settings(conn)), "pixai": PIXAI_SOURCE, "wd": AI_SOURCE,
                 "ids": json.dumps(image_ids) if scope else None}
    # An unavailable original no longer has a proposal. For active images the UPSERT
    # carries forward the decisions tied to the same digest and skips unchanged rows.
    conn.execute(
        """DELETE FROM organization_review WHERE NOT EXISTS (
               SELECT 1 FROM images i WHERE i.id=organization_review.image_id
                   AND i.present=1 AND i.sha256 IS NOT NULL
           )""" + review_filter, arguments,
    )
    # For a small scope drive joins from the affected rows. A full rebuild can
    # still let SQLite choose the most selective index for each join.
    query = ANALYZE.format(
        target_filter=target_filter, scope_join="CROSS JOIN" if scope else "JOIN",
        scope_hint="MATERIALIZED" if scope else "",
        alias_hint="NOT MATERIALIZED" if scope else "MATERIALIZED",
    )
    conn.execute(query, arguments)
    for tag in conn.execute(
        "SELECT DISTINCT t.id,t.name FROM organization_review r JOIN tags t ON t.id=r.tag_id"
        " WHERE NOT EXISTS (SELECT 1 FROM anime_folders f WHERE f.tag_id=t.id)"
        + review_filter + " ORDER BY t.id", arguments,
    ):
        _ensure_folder(conn, tag["id"], tag["name"])


def analyze(conn):
    # SQLite can spill the working sets to disk instead of collecting the collection in Python.
    conn.execute("PRAGMA temp_store=FILE")
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        rebuild_reviews(conn)
    return totals(conn)


SOURCE_SCOPE, SOURCE_ARGS = location_filter("source")


def totals(conn, image_types=()):
    kind, types = type_filter(image_types)
    return tuple(conn.execute(
        f"""SELECT count(r.image_id), coalesce(sum(r.state=0),0),
            coalesce(sum(coalesce(r.state,2)!=0),0), coalesce(sum(r.approved=1 AND r.excluded=0),0)
            FROM images i LEFT JOIN organization_review r ON i.id=r.image_id AND i.sha256=r.digest
            WHERE {ACTIVE_IMAGES} AND {SOURCE_SCOPE} AND {kind}""", (*SOURCE_ARGS, *types),
    ).fetchone())


ANIME_STATE = "coalesce(r.state,2)"
VIEW_STATE = f"""CASE
    WHEN i.image_type='digital_art' THEN {ANIME_STATE}
    WHEN {VISUAL_REVIEW_NEEDED} THEN 1
    WHEN i.image_type='real_life' AND {GENERAL_LABEL_COUNT} IS NOT NULL AND (
        i.image_type_source='manual' OR EXISTS (
            SELECT 1 FROM image_type_predictions p WHERE p.image_id=i.id AND p.digest=i.sha256
                AND p.model='{MODEL_ID}' AND p.revision='{MODEL_REVISION}' AND p.status='classified'
                AND p.image_type='real_life' AND p.scores IS NOT NULL
        )
    ) THEN 0
    ELSE 2 END"""
REVIEW_JOIN = """LEFT JOIN organization_review r ON r.image_id=i.id AND r.digest=i.sha256
    AND i.image_type!='real_life'"""

BASE = f"""SELECT i.id,i.path,i.name,i.width,i.height,i.format,i.sha256,i.location_id,i.image_type,
          {{state_sql}} AS state,r.tag_id,coalesce(r.candidates,'[]') AS candidates,
          r.crossover,r.approved,r.excluded,t.name AS series,f.folder,
          coalesce(l.status,'available') AS availability
          FROM images i {REVIEW_JOIN}
          LEFT JOIN tags t ON t.id=r.tag_id LEFT JOIN effective_anime_folders f ON f.tag_id=t.id
          LEFT JOIN locations l ON l.id=i.location_id WHERE {ACTIVE_IMAGES}"""


FACE_PERSON_EXISTS = """(
    EXISTS (SELECT 1 FROM face_visible_people v WHERE v.image_id=i.id)
    OR EXISTS (SELECT 1 FROM current_face_regions a WHERE a.image_id=i.id AND a.person_id IS NOT NULL)
)"""
FACE_PREDICATES = {
    "without_group": f"""NOT EXISTS (
        SELECT 1 FROM current_faces f WHERE f.image_id=i.id AND f.group_id IS NOT NULL
    ) AND NOT {FACE_PERSON_EXISTS}""",
    "pending_group": """EXISTS (
        SELECT 1 FROM current_faces f WHERE f.image_id=i.id AND f.group_id IN (
            SELECT DISTINCT member.group_id FROM current_faces member
            WHERE member.group_id IS NOT NULL AND member.person_id IS NULL
            AND NOT EXISTS (SELECT 1 FROM face_matches m WHERE m.face_id=member.id AND m.state='auto')
        )
    )""",
    "confirmed_person": FACE_PERSON_EXISTS,
}


def _filters(state, location="source", *, active_tag=None, content_tag=None, navigation=False,
             image_types=(), view_states=False, person_id=None, group_id=None, face_filter=None):
    scope, args = location_filter(location)
    kind, types = type_filter(image_types)
    where = f" AND {scope} AND {kind}"
    args = (*args, *types)
    if person_id is not None:
        where += " AND i.id IN (SELECT image_id FROM image_visible_people WHERE person_id=?)"
        args = (*args, person_id)
    if group_id is not None:
        where += " AND i.id IN (SELECT image_id FROM current_faces WHERE group_id=?)"
        args = (*args, group_id)
    if face_filter is not None:
        where += f" AND i.image_type IN (?,?) AND ({FACE_PREDICATES[face_filter]})"
        args = (*args, REAL_LIFE, UNCLASSIFIED)
    if state is not None:
        where += f" AND {VIEW_STATE if view_states else ANIME_STATE}=?"
        args = (*args, state)
    if active_tag is not None:
        # Bulk queries start from the tag index. A single viewer step can probe by image.
        sightings = f"""SELECT v.image_id FROM visible_tags v
            WHERE {ANIME_TAG_SOURCES} AND v.tag_id IN (
                SELECT source_id FROM organization_franchise_map WHERE franchise_id=? OR canonical_id=?
            )
            AND (v.source != 'manual' OR NOT EXISTS (
                SELECT 1 FROM organization_assignments old JOIN images tagged ON tagged.id=old.image_id
                WHERE old.image_id=v.image_id AND old.tag_id=v.tag_id AND old.digest!=tagged.sha256
            ))"""
        if navigation:
            where += f" AND EXISTS ({sightings} AND v.image_id=i.id)"
        else:
            where += f" AND i.id IN ({sightings})"
        args = (*args, active_tag, active_tag)
    if content_tag is not None:
        labels = """SELECT v.image_id FROM tag_names n JOIN visible_tags v ON v.tag_id=n.tag_id
                    WHERE n.name_key=?"""
        where += f" AND EXISTS ({labels} AND v.image_id=i.id)" if navigation else f" AND i.id IN ({labels})"
        args = (*args, normalized_tag(content_tag))
    return where, args


def filtered_ids(conn, *, state=None, **filters):
    where, args = _filters(state, **filters)
    return tuple(row[0] for row in conn.execute(
        f"SELECT i.id FROM images i {REVIEW_JOIN} WHERE {ACTIVE_IMAGES}" + where + " ORDER BY i.id", args,
    ))


def selected_proposals(conn, ids, *, state=None, view_states=False, **filters):
    """Load off-page metadata only when a selection action needs it."""
    where, args = _filters(state, view_states=view_states, **filters)
    query = BASE.format(state_sql=VIEW_STATE if view_states else ANIME_STATE)
    rows = conn.execute(query + where + " AND i.id IN (SELECT value FROM json_each(?))",
                        (*args, json.dumps(ids))).fetchall()
    by_id = {row["id"]: row for row in rows}
    if len(by_id) != len(ids):
        raise ValueError("Cambió la disponibilidad de la selección. Vuelve a seleccionar las imágenes.")
    return tuple(_proposal(conn, by_id[image_id], None) for image_id in ids)


def descriptive_tags(conn, image_types, text, *, offset, size):
    kind, args = type_filter(image_types)
    return tuple(row[0] for row in conn.execute(
        f"""SELECT DISTINCT t.name FROM tag_catalog t JOIN visible_tags v ON v.tag_id=t.id
            JOIN images i ON i.id=v.image_id
            WHERE {ACTIVE_IMAGES} AND {SOURCE_SCOPE} AND {kind} AND {DESCRIPTIVE_TAG}
                AND instr(t.name,?)>0
            ORDER BY t.name LIMIT ? OFFSET ?""", (*SOURCE_ARGS, *args, normalized_tag(text), size, offset),
    ))


def selection_in_filter(conn, ids, *, state=None, **filters):
    if not ids:
        return set()
    where, args = _filters(state, navigation=True, **filters)
    return {row[0] for row in conn.execute(
        f"""SELECT i.id FROM json_each(?) picked JOIN images i ON i.id=picked.value
            {REVIEW_JOIN} WHERE {ACTIVE_IMAGES}""" + where, (json.dumps(ids), *args),
    )}


def visual_identification_state(conn, image_id):
    row = conn.execute(f"SELECT {VIEW_STATE} FROM images i {REVIEW_JOIN} WHERE i.id=?", (image_id,)).fetchone()
    return row[0] if row else UNKNOWN


def view_totals(conn, *, active_tag=None, content_tag=None, image_types=(), person_id=None, group_id=None,
                face_filter=None):
    where, args = _filters(None, active_tag=active_tag, content_tag=content_tag, image_types=image_types,
                           person_id=person_id, group_id=group_id, face_filter=face_filter)
    return tuple(conn.execute(
        f"""SELECT count(*),count(*) FILTER (WHERE state=0),count(*) FILTER (WHERE state=1),
            count(*) FILTER (WHERE state=2),count(*) FILTER (WHERE approved=1 AND excluded=0)
            FROM (SELECT {VIEW_STATE} AS state,r.approved,r.excluded FROM images i {REVIEW_JOIN}
                  WHERE {ACTIVE_IMAGES} {where})""", args,
    ).fetchone())


def _proposal(conn, row, root, labels=(), people=(), checks=None):
    origin = Path(row["path"])
    entry = ImageEntry(row["id"], origin, row["name"], row["width"], row["height"],
                       row["format"], row["sha256"], row["id"], row["availability"], row["location_id"],
                       row["image_type"]).with_labels(labels).with_people(people)
    anime = Series(row["tag_id"], anime_name(row["series"]), row["folder"]) if row["tag_id"] is not None else None
    targets = root / anime.folder / entry.name if root and anime and anime.folder else None
    issue = ""
    if entry.availability != "available":
        issue = STATUS[entry.availability]
    elif targets is not None:
        if path_key(targets) == path_key(origin):
            issue = "Ya ubicada"
        else:
            key = path_key(targets)
            locations, occupied, directories = checks if checks is not None else _target_checks(conn, {key})
            storage = locations.get(key)
            if storage and storage.status != "available" and not storage.create_on_move:
                issue = STATUS[storage.status]
            else:
                if targets.parent not in directories:
                    try:
                        require_plain_directory(targets.parent)
                        directories[targets.parent] = "available"
                    except FileNotFoundError:
                        directories[targets.parent] = "missing"
                    except OSError:
                        directories[targets.parent] = "error"
                status = directories[targets.parent]
                if status == "error":
                    issue = "La carpeta de destino no es accesible o requiere revisión."
                if key in occupied or (status == "available" and os.path.lexists(native_path(targets))):
                    issue = "Nombre ocupado. Se propondrá un nombre único."
    candidates = tuple(sorted(
        (Candidate(name, anime_name(name), score, bool(manual))
         for name, score, manual in json.loads(row["candidates"])),
        key=lambda candidate: (-(candidate.score if candidate.score is not None else -1), candidate.name.casefold()),
    ))
    return Proposal(entry, row["state"], anime, candidates, bool(row["crossover"]),
                    bool(row["approved"]), bool(row["excluded"]), issue, targets)


def _target_checks(conn, keys):
    locations = memberships(conn, keys)
    occupied = {row[0] for row in conn.execute(
        "SELECT path_key FROM images WHERE path_key IN (SELECT value FROM json_each(?))",
        (json.dumps(tuple(keys)),),
    )} if keys else set()
    return locations, occupied, {}


def page(conn, index, root, *, state=None, location="source", active_tag=None, content_tag=None,
         size=None, image_types=(), view_states=False, person_id=None, group_id=None, face_filter=None, known=None):
    size = PAGE_SIZE if size is None else size
    where, args = _filters(state, location, active_tag=active_tag, content_tag=content_tag,
                           image_types=image_types, view_states=view_states, person_id=person_id, group_id=group_id,
                           face_filter=face_filter)
    with conn:
        conn.execute("BEGIN")
        total = conn.execute(
            f"SELECT count(*) FROM images i {REVIEW_JOIN} WHERE {ACTIVE_IMAGES}" + where, args
        ).fetchone()[0]
        index = min(max(index, 0), max(0, (total - 1) // size))
        query = BASE.format(state_sql=VIEW_STATE if view_states else ANIME_STATE)
        rows = conn.execute(query + where + " ORDER BY i.id LIMIT ? OFFSET ?",
                            (*args, size, index * size)).fetchall()
        reused = {}
        for row in rows:
            entry = known and known.get(row["id"])
            if entry and (entry.digest, entry.image_type, str(entry.path)) == (row["sha256"], row["image_type"], row["path"]):
                reused[entry.id] = entry
        ids = tuple(row["id"] for row in rows if row["id"] not in reused)
        labels = display_labels_for_images(conn, ids)
        people = people_for_images(conn, ids)
        for identifier, entry in reused.items():
            anime = dict(entry.anime_labels)
            labels[identifier] = tuple((name, anime.get(name)) for name in entry.labels)
            people[identifier] = entry.people
        targets = {path_key(root / row["folder"] / row["name"]) for row in rows
                   if root and row["tag_id"] is not None and row["folder"] and row["availability"] == "available"}
        checks = _target_checks(conn, targets)
    proposals = tuple(_proposal(conn, row, root, labels.get(row["id"], ()), people.get(row["id"], ()), checks)
                      for row in rows)
    return proposals, total, index


def proposal_by_id(conn, image_id, root, *, state=None, active_tag=None, content_tag=None, image_types=(),
                   view_states=False, person_id=None, group_id=None, face_filter=None):
    where, args = _filters(state, active_tag=active_tag, content_tag=content_tag, navigation=True,
                           image_types=image_types, view_states=view_states, person_id=person_id, group_id=group_id,
                           face_filter=face_filter)
    query = BASE.format(state_sql=VIEW_STATE if view_states else ANIME_STATE)
    row = conn.execute(query + where + " AND i.id=?", (*args, image_id)).fetchone()
    if row is not None:
        labels = display_labels_for_images(conn, (image_id,)).get(image_id, ())
        people = people_for_images(conn, (image_id,)).get(image_id, ())
        return _proposal(conn, row, root, labels, people)
    return None


def neighbor(conn, image_id, forward, root, *, state=None, active_tag=None, content_tag=None, image_types=(),
             view_states=False, person_id=None, group_id=None, face_filter=None):
    where, args = _filters(state, active_tag=active_tag, content_tag=content_tag, navigation=True,
                           image_types=image_types, view_states=view_states, person_id=person_id, group_id=group_id,
                           face_filter=face_filter)
    query = BASE.format(state_sql=VIEW_STATE if view_states else ANIME_STATE)
    comparison, direction = (">", "ASC") if forward else ("<", "DESC")
    row = conn.execute(query + where + f" AND i.id {comparison} ? ORDER BY i.id {direction} LIMIT 1",
                       (*args, image_id)).fetchone()
    if row is not None:
        identifier = row["id"]
        labels = display_labels_for_images(conn, (identifier,)).get(identifier, ())
        people = people_for_images(conn, (identifier,)).get(identifier, ())
        return _proposal(conn, row, root, labels, people)
    return None


def characters(conn, image_id):
    return tuple(anime_name(row[0]) for row in conn.execute(
        """SELECT DISTINCT t.name FROM visible_tags v JOIN tags t ON t.id=v.tag_id
           WHERE v.image_id=? AND t.kind='character' ORDER BY t.name LIMIT 8""", (image_id,)
    ))


def _ensure_review(conn, entry):
    return conn.execute(
        f"""INSERT INTO organization_review(image_id,digest,state,candidates,crossover)
            SELECT i.id,i.sha256,2,'[]',0 FROM images i
            WHERE i.id=? AND i.sha256=? AND {ACTIVE_IMAGES} AND {SOURCE_SCOPE}
            ON CONFLICT(image_id) DO UPDATE SET digest=excluded.digest,state=2,tag_id=NULL,
                candidates='[]',crossover=0,approved=0,excluded=0
            WHERE organization_review.digest!=excluded.digest""", (entry.id, entry.digest, *SOURCE_ARGS),
    ).rowcount


def series_for_image_label(conn, entry, tag_id):
    row = conn.execute(
        f"""SELECT CASE WHEN v.source='manual' THEN m.canonical_id ELSE m.franchise_id END
            FROM organization_franchise_map m JOIN visible_tags v ON v.tag_id=m.source_id
            JOIN images i ON i.id=v.image_id AND i.sha256=?
            WHERE m.source_id=? AND v.image_id=? AND {ACTIVE_IMAGES} AND {SOURCE_SCOPE}
            ORDER BY (v.source='manual') DESC,(v.source='{PIXAI_SOURCE}') DESC LIMIT 1""",
        (entry.digest, tag_id, entry.id, *SOURCE_ARGS),
    ).fetchone()
    if row is None:
        raise ValueError("La etiqueta de anime ya no está disponible en esa imagen.")
    series = series_by_id(conn, row[0])
    if series is None:
        raise ValueError("El anime ya no está disponible.")
    return series


def split_anime_selection(conn, entries):
    picked = {entry.id: entry.digest for entry in entries}
    ids = json.dumps(tuple(picked))
    rows = conn.execute(
        f"""SELECT id,sha256,image_type FROM images i
            WHERE {ACTIVE_IMAGES} AND {SOURCE_SCOPE} AND id IN (SELECT value FROM json_each(?))""",
        (*SOURCE_ARGS, ids),
    ).fetchall()
    if not rows or {row["id"]: row["sha256"] for row in rows} != picked:
        raise ValueError("La selección cambió. Vuelve a seleccionar las imágenes.")
    photos = {row["id"] for row in rows if row["image_type"] == REAL_LIFE}
    return tuple(entry for entry in entries if entry.id not in photos), len(photos)


@dataclass(frozen=True, slots=True)
class LabelAssignment:
    origin: tuple
    entries: tuple[ImageEntry, ...]
    series: Series
    conflicts: tuple[tuple[int, int], ...]
    excluded_photos: int


def label_assignment_conflicts(conn, entries, series):
    compatible, photos = split_anime_selection(conn, entries)
    if photos:
        raise ValueError("La selección incluye imágenes de Vida real. Selecciona solo Arte digital o Sin clasificar.")
    ids = json.dumps(tuple(entry.id for entry in compatible))
    return tuple(tuple(row) for row in conn.execute(
        """WITH selected AS (SELECT value AS id FROM json_each(?)),
           previous AS (
               SELECT a.image_id, m.canonical_id FROM selected s
               JOIN images i ON i.id=s.id
               JOIN organization_assignments a ON a.image_id=i.id AND a.digest=i.sha256
               JOIN organization_anime_map m ON m.source_id=a.tag_id
               UNION
               SELECT v.image_id,m.canonical_id FROM selected s JOIN visible_tags v ON v.image_id=s.id
               JOIN organization_anime_map m ON m.source_id=v.tag_id WHERE v.source='manual'
           )
           SELECT image_id,canonical_id FROM previous WHERE canonical_id!=? ORDER BY image_id,canonical_id""",
        (ids, series.id),
    ))


def assign(conn, entries, series, *, label_origin=None, reviewed_conflicts=(), expected_folder=None):
    invalid, _ = verify_entries(conn, entries)
    if not entries or invalid:
        raise ValueError("La selección contiene imágenes que ya no están disponibles.")
    with conn:
        if label_origin is not None:
            conn.execute("BEGIN IMMEDIATE")
            latest = series_for_image_label(conn, *label_origin)
            if latest.id != series.id or (expected_folder is not None and latest.folder != expected_folder):
                raise ValueError("Cambió el anime o su carpeta. Vuelve a revisar las propuestas.")
            if label_assignment_conflicts(conn, entries, series) != reviewed_conflicts:
                raise ValueError("Las confirmaciones cambiaron. Vuelve a revisar la selección.")
        tag = conn.execute("SELECT name FROM tags WHERE id=? AND kind='anime'", (series.id,)).fetchone()
        if tag is None:
            raise ValueError("El anime ya no está disponible.")
        _ensure_folder(conn, series.id, tag["name"])
        action = conn.execute("INSERT INTO classification_actions DEFAULT VALUES").lastrowid
        for entry in entries:
            row = conn.execute(
                f"SELECT sha256,image_type FROM images i WHERE id=? AND {ACTIVE_IMAGES} AND {SOURCE_SCOPE}",
                (entry.id, *SOURCE_ARGS),
            ).fetchone()
            if not row or row["sha256"] != entry.digest:
                raise ValueError("Una imagen cambió desde la vista previa. Vuelve a analizarla.")
            if row["image_type"] == REAL_LIFE:
                raise ValueError("La selección incluye imágenes de Vida real. Selecciona solo imágenes compatibles.")
            _ensure_review(conn, entry)
            previous = conn.execute("SELECT tag_id FROM organization_assignments WHERE image_id=? AND digest=?",
                                    (entry.id, entry.digest)).fetchone()
            manual = conn.execute("SELECT 1 FROM image_tags WHERE image_id=? AND tag_id=? AND source='manual'",
                                  (entry.id, series.id)).fetchone()
            hidden = conn.execute("SELECT 1 FROM hidden_tags WHERE image_id=? AND tag_id=?",
                                  (entry.id, series.id)).fetchone()
            before = conn.execute(
                "SELECT state,tag_id,approved,excluded FROM organization_review WHERE image_id=? AND digest=?",
                (entry.id, entry.digest),
            ).fetchone()
            conn.execute("INSERT INTO classification_action_items VALUES (?,?,?,?,?,?,?,?)",
                         (action, entry.id, entry.digest, series.id, previous[0] if previous else None,
                          int(bool(manual)), int(bool(hidden)), json.dumps(tuple(before)) if before else None))
            _assign_manual(conn, entry.id, series.id)
            conn.execute(
                "INSERT OR REPLACE INTO organization_assignments VALUES (?,?,?)",
                (entry.id, entry.digest, series.id),
            )
            conn.execute(
                """UPDATE organization_review SET state=0,tag_id=?,approved=1,excluded=0
                   WHERE image_id=? AND digest=?""", (series.id, entry.id, entry.digest),
            )
        if label_origin is not None:
            rebuild_reviews(conn, [entry.id for entry in entries])


def undo_classification(conn):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        action = conn.execute("SELECT max(id) FROM classification_actions WHERE undone=0").fetchone()[0]
        if action is None:
            raise ValueError("No hay clasificaciones registradas para deshacer.")
        items = conn.execute("SELECT * FROM classification_action_items WHERE action_id=?", (action,)).fetchall()
        for item in items:
            image, digest, tag = item["image_id"], item["digest"], item["assigned"]
            current = conn.execute(
                """SELECT 1 FROM organization_assignments a JOIN images i ON i.id=a.image_id AND i.sha256=a.digest
                   JOIN visible_tags v ON v.image_id=a.image_id AND v.tag_id=a.tag_id AND v.source='manual'
                   WHERE a.image_id=? AND a.digest=? AND a.tag_id=?""", (image, digest, tag),
            ).fetchone()
            if not current:
                raise ValueError("La clasificación o una de sus imágenes cambió. Corrígela de forma individual.")
            conn.execute("DELETE FROM organization_assignments WHERE image_id=?", (image,))
            if item["previous_tag"] is not None:
                conn.execute("INSERT INTO organization_assignments VALUES (?,?,?)",
                             (image, digest, item["previous_tag"]))
            if not item["manual_existed"]:
                conn.execute("DELETE FROM image_tags WHERE image_id=? AND tag_id=? AND source='manual'", (image, tag))
            if item["was_hidden"]:
                conn.execute("INSERT OR IGNORE INTO hidden_tags VALUES (?,?)", (image, tag))
            if item["review"]:
                conn.execute(
                    """UPDATE organization_review SET state=?,tag_id=?,approved=?,excluded=?
                       WHERE image_id=? AND digest=?""", (*json.loads(item["review"]), image, digest),
                )
        # Stored marks describe the old approval, while candidates come from current evidence.
        rebuild_reviews(conn, [item["image_id"] for item in items])
        conn.execute("UPDATE classification_actions SET undone=1 WHERE id=?", (action,))
    return len(items)


def _exclude_current_location(conn, root):
    conn.create_function("proposed_path_key", 2, lambda folder, name: path_key(root / folder / name), deterministic=True)
    return " AND i.path_key != proposed_path_key(f.folder,i.name)"


NO_PENDING_JOB = """ AND NOT EXISTS (
    SELECT 1 FROM file_operation_items m JOIN organization_jobs j ON j.operation_id=m.operation_id
    WHERE m.image_id=i.id AND m.state='planned'
)"""


def bulk_approval(conn, root, *, apply=False, state=None, active_tag=None, content_tag=None,
                  image_types=ANIME_TYPES, view_states=False, person_id=None, group_id=None, face_filter=None):
    where, args = _filters(state, active_tag=active_tag, content_tag=content_tag, image_types=image_types,
                           view_states=view_states, person_id=person_id, group_id=group_id, face_filter=face_filter)
    where += " AND i.image_type!='real_life'"
    candidates = f"""SELECT r.image_id FROM organization_review r
        JOIN images i ON i.id=r.image_id AND i.sha256=r.digest
        JOIN effective_anime_folders f ON f.tag_id=r.tag_id
        WHERE r.state=0 AND r.approved=0 AND r.excluded=0 AND {ACTIVE_IMAGES}""" + _exclude_current_location(conn, root) + NO_PENDING_JOB + where
    if not apply:
        return conn.execute(f"SELECT count(*) FROM ({candidates})", args).fetchone()[0]
    with conn:
        return conn.execute(f"UPDATE organization_review SET approved=1 WHERE image_id IN ({candidates})", args).rowcount


def approved_targets(conn, root, limit=None):
    current_location = _exclude_current_location(conn, root)
    kind, types = type_filter(ANIME_TYPES)
    return conn.execute(
        f"""SELECT r.image_id,r.digest,f.folder FROM organization_review r
            JOIN images i ON i.id=r.image_id AND i.sha256=r.digest
            JOIN effective_anime_folders f ON f.tag_id=r.tag_id
            WHERE r.approved=1 AND r.excluded=0 AND {ACTIVE_IMAGES} AND {SOURCE_SCOPE} AND {kind}"""
        + current_location + NO_PENDING_JOB + " ORDER BY r.image_id" + (" LIMIT ?" if limit is not None else ""),
        (*SOURCE_ARGS, *types, *((limit,) if limit is not None else ())),
    )
