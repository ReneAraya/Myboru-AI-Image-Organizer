"""Catalog-local face runs, tentative groups and explicit person assignments."""
import json
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path

from .database import IDENTITY_FIELDS
from .face_engine import Face, decode_embedding, similarity
from .locations import ACTIVE_IMAGES


ELIGIBLE = f"""{ACTIVE_IMAGES} AND i.location_detached=0
    AND i.image_type IN ('real_life','unclassified')"""
GROUP_MINIMUM = 0.68
GROUP_MARGIN = 0.08


@dataclass(frozen=True)
class FaceTarget:
    image_id: int
    path: Path
    digest: bytes
    signature: tuple


def eligible_targets(conn, selected_ids) -> tuple[FaceTarget, ...]:
    return tuple(
        FaceTarget(row["id"], Path(row["path"]), row["sha256"], tuple(row[k] for k in IDENTITY_FIELDS))
        for row in conn.execute(
            f"""SELECT i.* FROM images i WHERE {ELIGIBLE}
                AND i.id IN (SELECT value FROM json_each(?)) ORDER BY i.id""",
            (json.dumps(tuple(selected_ids)),),
        )
    )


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


def _proposal(conn, target, model, embedding, check_cancel):
    vector = decode_embedding(embedding)
    candidates = []
    rows = conn.execute(
        """SELECT f.group_id,f.image_id,f.person_id,f.embedding FROM current_faces f
           JOIN images i ON i.id=f.image_id
           WHERE f.group_id IS NOT NULL AND f.model=? AND f.model_version=?
             AND i.image_type IN ('real_life','unclassified')
           ORDER BY f.group_id""",
        (model.name, model.version),
    )
    for group_id, members in groupby(rows, key=lambda row: row["group_id"]):
        check_cancel()
        confirmed = set()
        scores = []
        occupied = False
        for member in members:
            check_cancel()
            if member["image_id"] == target.image_id:
                occupied = True
            if member["person_id"] is not None:
                confirmed.add(member["person_id"])
            scores.append(similarity(vector, decode_embedding(member["embedding"])))
        if not occupied:
            candidates.append((group_id, min(scores), max(scores), len(confirmed) <= 1))
    candidates.sort(key=lambda item: (-item[2], item[0]))
    evidence = tuple((group, weakest, strongest) for group, weakest, strongest, _ in candidates[:3])
    if not candidates or candidates[0][2] < GROUP_MINIMUM:
        return _new_group(conn, model.name, model.version), evidence
    group, weakest, _, consistent = candidates[0]
    rival = candidates[1][2] if len(candidates) > 1 else -1.0
    if consistent and weakest >= GROUP_MINIMUM and weakest - rival >= GROUP_MARGIN:
        return group, evidence
    return None, evidence


def save_run(conn, target: FaceTarget, model, device: str, faces: tuple[Face, ...], check_cancel) -> bool:
    with _write(conn):
        check_cancel()
        if eligible_targets(conn, (target.image_id,)) != (target,):
            raise ValueError("La imagen cambió en el catálogo antes de guardar el análisis.")
        if has_run(conn, target, model):
            return False
        run_id = conn.execute(
            "INSERT INTO face_runs(image_id,digest,model,model_version,device) VALUES (?,?,?,?,?)",
            (target.image_id, target.digest, model.name, model.version, device),
        ).lastrowid
        for ordinal, face in enumerate(faces):
            check_cancel()
            group, evidence = _proposal(conn, target, model, face.embedding, check_cancel)
            face_id = conn.execute(
                """INSERT INTO face_instances(run_id,ordinal,x0,y0,x1,y1,confidence,embedding,group_id,review)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (run_id, ordinal, *face.box, face.confidence, face.embedding, group,
                 "proposed" if group is not None else "pending"),
            ).lastrowid
            conn.executemany(
                "INSERT INTO face_group_evidence VALUES (?,?,?,?)",
                ((face_id, *score) for score in evidence),
            )
        check_cancel()
    return True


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


def create_person(conn, name: str) -> int:
    name = _person_name(name)
    with _write(conn):
        person = conn.execute("INSERT INTO face_people(name) VALUES (?)", (name,)).lastrowid
        conn.execute(
            "INSERT INTO face_history(action,person_after,name_after) VALUES ('create_person',?,?)",
            (person, name),
        )
    return person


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
        """SELECT DISTINCT image_id FROM current_faces WHERE person_id=? ORDER BY image_id""", (person_id,),
    ))


def confirmed_names(conn, image_ids) -> dict[int, tuple[str, ...]]:
    names = defaultdict(list)
    for row in conn.execute(
        """SELECT DISTINCT f.image_id,p.name FROM current_faces f
           JOIN face_people p ON p.id=f.person_id
           WHERE f.image_id IN (SELECT value FROM json_each(?))
           ORDER BY p.name COLLATE NOCASE,p.name""", (json.dumps(tuple(image_ids)),),
    ):
        names[row["image_id"]].append(row["name"])
    return {image_id: tuple(values) for image_id, values in names.items()}
