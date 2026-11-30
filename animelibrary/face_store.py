"""Catalog-local face runs, tentative groups and explicit person assignments."""
import json
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from time import perf_counter
from pathlib import Path

from .analysis_timing import FACES, span
from .database import IDENTITY_FIELDS
from .face_engine import Face, decode_embedding, overlapping_boxes, similarity
from .face_matching import POLICY, search_buckets
from .locations import ACTIVE_IMAGES


ELIGIBLE = f"""{ACTIVE_IMAGES} AND i.location_detached=0
    AND i.image_type IN ('real_life','unclassified')"""
GROUP_MINIMUM = 0.68
GROUP_MARGIN = 0.08
BATCH_LIMIT = 500
CANDIDATE_LIMIT = 24
SMALL_GROUP_INDEX = 128


@dataclass(frozen=True)
class FaceTarget:
    image_id: int
    path: Path
    digest: bytes
    signature: tuple


def _target(row):
    return FaceTarget(row["id"], Path(row["path"]), row["sha256"], tuple(row[k] for k in IDENTITY_FIELDS))


def scope_targets(conn, model):
    """Iterate pending faces in the frozen analysis scope without loading the collection into Python."""
    args = (model.name, model.version)
    scope = f"""FROM unified_selection u JOIN images i ON i.id=u.id AND i.sha256=u.digest
                WHERE {ELIGIBLE} AND NOT EXISTS (
                    SELECT 1 FROM face_runs r WHERE r.image_id=i.id AND r.digest=i.sha256
                    AND r.model=? AND r.model_version=?
                )"""
    total = conn.execute(f"SELECT count(*) {scope}", args).fetchone()[0]
    return total, map(_target, conn.execute(f"SELECT i.* {scope} ORDER BY i.id", args))


def eligible_targets(conn, selected_ids) -> tuple[FaceTarget, ...]:
    rows = conn.execute(
        f"""SELECT i.* FROM images i WHERE {ELIGIBLE}
            AND i.id IN (SELECT value FROM json_each(?)) ORDER BY i.id""",
        (json.dumps(tuple(selected_ids)),),
    )
    return tuple(map(_target, rows))


def pending_targets(conn, model, limit):
    rows = conn.execute(
        f"""SELECT i.* FROM images i WHERE {ELIGIBLE} AND NOT EXISTS (
              SELECT 1 FROM face_runs r WHERE r.image_id=i.id AND r.digest=i.sha256
                    AND r.model=? AND r.model_version=?
            ) ORDER BY i.id LIMIT ?""",
        (model.name, model.version, max(1, min(BATCH_LIMIT, int(limit)))),
    )
    return tuple(map(_target, rows))


@contextmanager
def _write(conn):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        yield


def has_run(conn, target: FaceTarget, model) -> bool:
    return conn.execute(
        """SELECT 1 FROM face_runs WHERE image_id=? AND digest=? AND model=? AND model_version=?""",
        (target.image_id, target.digest, model.name, model.version),
    ).fetchone() is not None


def _new_group(conn, name, version) -> int:
    return conn.execute(
        "INSERT INTO face_groups(model,model_version) VALUES (?,?)", (name, version),
    ).lastrowid


def _index_face(conn, face_id, model, vector):
    conn.executemany(
        "INSERT OR IGNORE INTO face_buckets VALUES (?,?,?,?,?)",
        ((face_id, model.name, model.version, band, bucket) for band, bucket in search_buckets(vector)),
    )


def prepare_groups(conn, model, check_cancel):
    """Backfill the index for pre-v15 faces in small transactions on first use."""
    key = model.name, model.version
    if conn.execute("SELECT 1 FROM face_indexed_models WHERE model=? AND model_version=?", key).fetchone():
        return
    after = 0
    while True:
        check_cancel()
        rows = conn.execute(
            """SELECT f.id,f.embedding FROM face_instances f JOIN face_runs r ON r.id=f.run_id
               WHERE f.id>? AND r.model=? AND r.model_version=?
                 AND NOT EXISTS (SELECT 1 FROM face_buckets b WHERE b.face_id=f.id)
               ORDER BY f.id LIMIT 128""", (after, *key),
        ).fetchall()
        if not rows:
            with _write(conn):
                conn.execute("INSERT OR IGNORE INTO face_indexed_models VALUES (?,?)", key)
            return
        with _write(conn):
            for row in rows:
                check_cancel()
                _index_face(conn, row["id"], model, decode_embedding(row["embedding"]))
        after = rows[-1]["id"]


def _candidate_groups(conn, model, vector):
    namespace = model.name, model.version
    possible = conn.execute(
        """SELECT g.id FROM face_groups g WHERE g.model=? AND g.model_version=?
           ORDER BY g.id LIMIT ?""", (*namespace, SMALL_GROUP_INDEX + 1),
    ).fetchall()
    if len(possible) <= SMALL_GROUP_INDEX:
        return tuple(row["id"] for row in possible)
    votes = defaultdict(int)
    for band, bucket in search_buckets(vector):
        rows = conn.execute(
            """SELECT f.group_id FROM (
                 SELECT face_id FROM face_buckets
                 WHERE model=? AND model_version=? AND band=? AND bucket=?
                 ORDER BY face_id DESC LIMIT 192
               ) b JOIN current_faces f ON f.id=b.face_id WHERE f.group_id IS NOT NULL""",
            (*namespace, band, bucket),
        )
        for group in {row[0] for row in rows}:
            votes[group] += 1
    return tuple(sorted(votes, key=lambda group: (-votes[group], -group))[:CANDIDATE_LIMIT])


def _proposal(conn, target, model, vector, check_cancel):
    candidates = []
    for group in _candidate_groups(conn, model, vector):
        check_cancel()
        if conn.execute(
            "SELECT 1 FROM current_faces WHERE group_id=? AND image_id=? LIMIT 1", (group, target.image_id),
        ).fetchone():
            continue
        confirmed = conn.execute(
            "SELECT DISTINCT person_id FROM current_faces WHERE group_id=? AND person_id IS NOT NULL LIMIT 2",
            (group,),
        ).fetchall()
        rows = conn.execute(
            """SELECT f.embedding FROM current_faces f JOIN images i ON i.id=f.image_id
               WHERE f.group_id=? AND i.image_type IN ('real_life','unclassified')
               ORDER BY f.id DESC LIMIT 8""", (group,),
        )
        values = [similarity(vector, decode_embedding(row["embedding"])) for row in rows]
        if values:
            candidates.append((group, min(values), max(values), len(confirmed) <= 1))
    candidates.sort(key=lambda item: (-item[2], item[0]))
    evidence = tuple((group, weakest, strongest) for group, weakest, strongest, _ in candidates[:3])
    if not candidates or candidates[0][2] < GROUP_MINIMUM:
        return _new_group(conn, model.name, model.version), evidence
    group, weakest, _, consistent = candidates[0]
    rival = candidates[1][2] if len(candidates) > 1 else -1.0
    if consistent and weakest >= GROUP_MINIMUM and weakest - rival >= GROUP_MARGIN:
        return group, evidence
    return None, evidence


def save_run(conn, target: FaceTarget, model, device: str, faces: tuple[Face, ...], check_cancel, *,
             people, timings, started) -> int | None:
    with _write(conn):
        check_cancel()
        if eligible_targets(conn, (target.image_id,)) != (target,):
            raise ValueError("La imagen cambió en el catálogo antes de guardar el análisis.")
        if has_run(conn, target, model):
            return None
        run_id = conn.execute(
            "INSERT INTO face_runs(image_id,digest,model,model_version,device) VALUES (?,?,?,?,?)",
            (target.image_id, target.digest, model.name, model.version, device),
        ).lastrowid
        manual = conn.execute(
            """SELECT f.x0,f.y0,f.x1,f.y1 FROM current_face_regions a JOIN current_faces f ON f.id=a.face_id
               WHERE a.image_id=? AND f.model=? AND f.model_version=?""",
            (target.image_id, model.name, model.version),
        ).fetchall()
        used_people = {row[0] for row in conn.execute(
            """SELECT person_id FROM current_faces WHERE image_id=? AND person_id IS NOT NULL""",
            (target.image_id,),
        )}
        comparison_ms = 0.0
        saved = 0
        for ordinal, face in enumerate(faces):
            check_cancel()
            if any(overlapping_boxes(face.box, tuple(row)) for row in manual):
                continue
            comparison = perf_counter()
            with span("match", FACES):
                vector = decode_embedding(face.embedding)
                match = people.match(face, target.digest, used_people, check_cancel)
                group, evidence = (None, ()) if match else _proposal(conn, target, model, vector, check_cancel)
            comparison_ms += (perf_counter() - comparison) * 1000
            face_id = conn.execute(
                """INSERT INTO face_instances(run_id,ordinal,x0,y0,x1,y1,confidence,embedding,group_id,review,pixels)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (run_id, ordinal, *face.box, face.confidence, face.embedding, group,
                 "proposed" if group is not None else "pending", face.pixels),
            ).lastrowid
            saved += 1
            _index_face(conn, face_id, model, vector)
            conn.executemany(
                "INSERT INTO face_group_evidence VALUES (?,?,?,?)",
                ((face_id, *score) for score in evidence),
            )
            if match:
                conn.execute("INSERT INTO face_matches VALUES (?,?,?,?,?,?,?,?)",
                             (face_id, match.person_id, match.state, match.state, match.score,
                              match.support, match.rival, POLICY))
                if match.state == "auto":
                    used_people.add(match.person_id)
        conn.execute(
            """UPDATE face_runs SET detection_ms=?,extraction_ms=?,comparison_ms=?,elapsed_ms=? WHERE id=?""",
            (timings.get("detection_ms"), timings.get("extraction_ms"), comparison_ms,
             (perf_counter() - started) * 1000, run_id),
        )
        check_cancel()
    return saved


def _face(conn, face_id):
    row = conn.execute("SELECT * FROM current_faces WHERE id=?", (face_id,)).fetchone()
    if row is None:
        raise ValueError("El rostro ya no pertenece a una imagen activa con el mismo contenido.")
    return row


def _person(conn, person_id):
    row = conn.execute("SELECT name FROM face_people WHERE id=?", (person_id,)).fetchone()
    if row is None:
        raise ValueError("La persona no existe en este catálogo.")
    return row["name"]


def _person_name(name):
    name = name.strip()
    if not name:
        raise ValueError("Escribe un nombre para la persona.")
    return name


def _new_person(conn, name):
    name = _person_name(name)
    person = conn.execute("INSERT INTO face_people(name) VALUES (?)", (name,)).lastrowid
    conn.execute(
        "INSERT INTO face_history(action,person_after,name_after) VALUES ('create_person',?,?)", (person, name),
    )
    return person


def create_person(conn, name: str) -> int:
    with _write(conn):
        return _new_person(conn, name)


def rename_person(conn, person_id: int, name: str) -> None:
    name = _person_name(name)
    with _write(conn):
        previous = _person(conn, person_id)
        if name == previous:
            return
        conn.execute("UPDATE face_people SET name=? WHERE id=?", (name, person_id))
        conn.execute(
            """INSERT INTO face_history(action,person_before,person_after,name_before,name_after)
               VALUES ('rename_person',?,?,?,?)""", (person_id, person_id, previous, name),
        )


def assign_person(conn, face_id: int, person_id: int | None) -> None:
    with _write(conn):
        row = _face(conn, face_id)
        previous = row["person_id"]
        conn.execute("DELETE FROM face_association_only WHERE face_id=?", (face_id,))
        if previous == person_id:
            return
        name = _person(conn, person_id) if person_id is not None else None
        previous_name = _person(conn, previous) if previous is not None else None
        review = "confirmed" if person_id is not None else ("proposed" if row["group_id"] else "pending")
        conn.execute("UPDATE face_instances SET person_id=?,review=? WHERE id=?", (person_id, review, face_id))
        conn.execute(
            """INSERT INTO face_history(action,face_id,person_before,person_after,name_before,name_after)
               VALUES ('assign_person',?,?,?,?,?)""", (face_id, previous, person_id, previous_name, name),
        )


def move_face(conn, face_id: int, group_id: int | None = None, *, new_group=False) -> int | None:
    """Explicitly move, split off or clear a proposed grouping."""
    with _write(conn):
        row = _face(conn, face_id)
        if new_group:
            if group_id is not None:
                raise ValueError("Elige un grupo existente o crea uno distinto.")
            group_id = _new_group(conn, row["model"], row["model_version"])
        if row["group_id"] == group_id:
            return group_id
        if group_id is not None:
            group = conn.execute(
                "SELECT 1 FROM face_groups WHERE id=? AND model=? AND model_version=?",
                (group_id, row["model"], row["model_version"]),
            ).fetchone()
            if group is None:
                raise ValueError("El grupo no utiliza el mismo modelo facial.")
            for member in conn.execute("SELECT image_id,person_id FROM current_faces WHERE group_id=?", (group_id,)):
                if member["image_id"] == row["image_id"]:
                    raise ValueError("Otro rostro de esta imagen ya pertenece al grupo.")
                if row["person_id"] is not None and member["person_id"] not in (None, row["person_id"]):
                    raise ValueError("El grupo contiene un rostro confirmado como otra persona.")
        review = "confirmed" if row["person_id"] is not None else ("proposed" if group_id else "pending")
        conn.execute("UPDATE face_instances SET group_id=?,review=? WHERE id=?", (group_id, review, face_id))
        conn.execute(
            """INSERT INTO face_history(action,face_id,group_before,group_after)
               VALUES ('move_face',?,?,?)""", (face_id, row["group_id"], group_id),
        )
    return group_id


def faces_for_image(conn, image_id: int):
    return tuple(conn.execute("SELECT * FROM current_faces WHERE image_id=? ORDER BY id", (image_id,)))


def images_for_person(conn, person_id: int) -> tuple[int, ...]:
    return tuple(row[0] for row in conn.execute(
        """SELECT image_id FROM image_visible_people WHERE person_id=? ORDER BY image_id""", (person_id,),
    ))


def people_for_images(conn, image_ids) -> dict[int, tuple[tuple[int, str], ...]]:
    names = defaultdict(list)
    for row in conn.execute(
        """SELECT f.image_id,p.id,p.name FROM image_visible_people f
           JOIN face_people p ON p.id=f.person_id
           WHERE f.image_id IN (SELECT value FROM json_each(?))
           ORDER BY p.name COLLATE NOCASE,p.name,p.id""", (json.dumps(tuple(image_ids)),),
    ):
        names[row["image_id"]].append((row["id"], row["name"]))
    return {image_id: tuple(values) for image_id, values in names.items()}


def confirmed_names(conn, image_ids) -> dict[int, tuple[str, ...]]:
    return {image_id: tuple(dict.fromkeys(name for _, name in people))
            for image_id, people in people_for_images(conn, image_ids).items()}
