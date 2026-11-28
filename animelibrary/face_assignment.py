"""Preview and commit explicitly selected facial associations, without modifying originals."""
import json
from dataclasses import dataclass

from .face_review import _change, _record, _snapshot
from .face_store import ELIGIBLE, _person, _write


@dataclass(frozen=True, slots=True)
class Choice:
    face_id: int | None
    image_id: int
    ordinal: int
    group_id: int | None
    name: str | None
    digest: bytes
    person_id: int | None = None
    conflict: bool = False
    region_id: int | None = None


@dataclass(frozen=True, slots=True)
class ImageChoices:
    image_id: int
    name: str
    faces: tuple[Choice, ...]
    detected: int = 0
    reason: str = ""


@dataclass(frozen=True, slots=True)
class Assignment:
    person_id: int | None = None
    group_id: int | None = None

    def target(self, conn):
        if (self.person_id is None) == (self.group_id is None):
            raise ValueError("Selecciona una persona o un grupo.")
        if self.person_id is not None:
            return _person(conn, self.person_id), self.person_id, None
        group = conn.execute("SELECT model,model_version FROM face_groups WHERE id=?", (self.group_id,)).fetchone()
        if group is None:
            raise ValueError("El grupo ya no está disponible.")
        people = group_people(conn, self.group_id)
        if len(people) > 1:
            raise ValueError("El grupo tiene personas distintas. Sepáralas en la revisión antes de añadir rostros.")
        person = next(iter(people), None)
        title = _person(conn, person) if person is not None else f"Grupo {self.group_id}"
        return title, person, tuple(group)


def group_people(conn, group_id):
    return {row[0] for row in conn.execute(
        """SELECT DISTINCT v.person_id FROM face_visible_people v
           JOIN current_faces f ON f.id=v.face_id WHERE f.group_id=?""", (group_id,),
    )}


def preview_assignment(conn, assignment, image_ids, *, role="source"):
    if role not in ("source", "destination"):
        raise ValueError("La ubicación de las imágenes no es válida.")
    title, person, model = assignment.target(conn)
    ids = tuple(dict.fromkeys(image_ids))
    images = {row["id"]: row for row in conn.execute(
        f"""SELECT i.id,i.name,i.sha256 FROM images i WHERE {ELIGIBLE} AND i.id IN
            (SELECT value FROM json_each(?))
            AND i.location_id IN (SELECT id FROM locations WHERE role=?)""", (json.dumps(ids), role),
    )}
    result = []
    for identifier in ids:
        image = images.get(identifier)
        if image is None:
            result.append(ImageChoices(identifier, "Imagen omitida", (), 0, "Fuera de las ubicaciones disponibles de Vida real o Sin clasificar."))
            continue
        faces = conn.execute(
            """SELECT f.id,f.ordinal,f.group_id,f.model,f.model_version,p.name,v.person_id
               FROM current_faces f LEFT JOIN face_visible_people v ON v.face_id=f.id
               LEFT JOIN face_people p ON p.id=v.person_id WHERE f.image_id=? ORDER BY f.ordinal,f.id""",
            (identifier,),
        ).fetchall()
        choices = []
        occupied = next((row["id"] for row in faces if assignment.group_id is not None
                         and row["group_id"] == assignment.group_id), None)
        for face in faces:
            known = face["person_id"]
            conflict = person is not None and known not in (None, person)
            if conflict and (role != "destination" or assignment.group_id is not None):
                continue
            if model and (face["model"], face["model_version"]) != model:
                continue
            if occupied is not None and face["id"] != occupied:
                continue
            if assignment.group_id is not None and person is None and known is not None:
                continue
            # A named association must never implicitly confirm the remaining members of an old group.
            if assignment.group_id is not None and person is not None and face["group_id"] not in (None, assignment.group_id):
                if group_people(conn, face["group_id"]) - {person}:
                    continue
            choices.append(Choice(face["id"], identifier, face["ordinal"], face["group_id"],
                                  face["name"], image["sha256"], known, conflict))
        links = ()
        if role == "destination" and assignment.person_id is not None:
            links = conn.execute(
                """SELECT a.id,a.person_id,p.name FROM current_face_regions a
                   JOIN face_people p ON p.id=a.person_id WHERE a.image_id=? ORDER BY a.id""",
                (identifier,),
            ).fetchall()
            for link in links:
                choices.append(Choice(None, identifier, 0, None, link["name"], image["sha256"],
                                      link["person_id"], link["person_id"] != person, link["id"]))
        detected = len(faces) + len(links)
        if not detected:
            reason = "Sin rostros detectados. Usa Marcar rostro manualmente desde el visor o la revisión."
        elif not choices:
            reason = "Conflicto de persona, grupo ocupado o modelos incompatibles. Revisa la foto individualmente."
        else:
            omitted = detected - len(choices)
            reason = f"{omitted} rostros incompatibles omitidos." if omitted else ""
            if any(choice.conflict for choice in choices):
                reason += " Seleccionar un rostro con otro nombre requiere confirmar el cambio."
        result.append(ImageChoices(identifier, image["name"], tuple(choices), detected, reason))
    return title, person, tuple(result)


def apply_assignment(conn, assignment, selected, *, expected_person, role="source", confirm_conflicts=False):
    from .face_manual import region_state, write_region

    selected = tuple(selected)
    if not selected or len({item.image_id for item in selected}) != len(selected):
        raise ValueError("Selecciona un rostro por cada foto que quieras asociar.")
    if any(choice.conflict for choice in selected) and not confirm_conflicts:
        raise ValueError("Confirma expresamente la sustitución de las identidades seleccionadas.")
    with _write(conn):
        _, person, proposed = preview_assignment(conn, assignment, (item.image_id for item in selected), role=role)
        if person != expected_person or not all(
            choice in item.faces for choice, item in zip(selected, proposed, strict=True)
        ):
            raise ValueError("Cambió una foto o una asociación. Vuelve a revisar los rostros.")
        changes = []
        for choice in selected:
            if choice.region_id is not None:
                before = region_state(conn, choice.region_id)
                after = [1, person]
                if before != after:
                    write_region(conn, choice.region_id, after)
                    changes.append(["region", choice.region_id, before, after])
                continue
            before = _snapshot(conn, choice.face_id)
            old_person, old_group, match, linked = before
            group = assignment.group_id
            if group is None and old_group is not None and group_people(conn, old_group) == {person}:
                group = old_group
            if person is not None:
                if old_person != person:
                    linked = [assignment.group_id]
                elif old_group is not None and linked == [old_group]:
                    linked = [group]
                if match:
                    match = "rejected"
            _change(conn, changes, choice.face_id, [person or old_person, group, match, linked])
        _record(conn, "Asociar rostros de la selección", changes)
        return len(changes)
