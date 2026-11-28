"""Explicit local review, correction and privacy operations."""
import json

from .face_store import _face, _new_group, _new_person, _person, _person_name, _write


PAGE_SIZE = 50


def list_people(conn, text="", offset=0):
    return conn.execute(
        """SELECT p.id,p.name,p.auto_enabled,
               (SELECT count(DISTINCT image_id) FROM image_visible_people v WHERE v.person_id=p.id) AS photos
           FROM face_people p WHERE instr(normalized_tag(p.name),normalized_tag(?))>0 OR ?=''
           ORDER BY p.name COLLATE NOCASE,p.id LIMIT ? OFFSET ?""", (text, text, PAGE_SIZE + 1, offset),
    ).fetchall()


def list_groups(conn, offset=0):
    return conn.execute(
        """SELECT group_id AS id,count(*) AS faces,count(*) FILTER(WHERE person_id IS NULL) AS pending
           FROM current_faces WHERE group_id IS NOT NULL GROUP BY group_id
           ORDER BY group_id DESC LIMIT ? OFFSET ?""", (PAGE_SIZE + 1, offset),
    ).fetchall()


def list_faces(conn, mode, subject=None, offset=0):
    where = {
        "person": "v.person_id=?",
        "group": "f.group_id=?",
        "pending": "f.person_id IS NULL AND f.group_id IS NULL AND coalesce(m.state,'')!='auto'",
        "image": "f.image_id IN (SELECT value FROM json_each(?))",
    }[mode]
    args = () if mode == "pending" else (json.dumps(subject) if mode == "image" else subject,)
    query = f"""SELECT f.id,f.image_id,f.ordinal,f.x0,f.y0,f.x1,f.y1,f.group_id,i.name,i.path,
                   p.name AS person,m.state,q.name AS candidate,v.automatic,m.person_id AS candidate_id,v.person_id AS visible_person,
                   a.id AS region_id
            FROM current_faces f JOIN images i ON i.id=f.image_id
            LEFT JOIN face_visible_people v ON v.face_id=f.id
            LEFT JOIN face_people p ON p.id=v.person_id
            LEFT JOIN face_matches m ON m.face_id=f.id
            LEFT JOIN face_people q ON q.id=m.person_id
            LEFT JOIN current_face_regions a ON a.face_id=f.id
            WHERE {where}"""
    if mode in ("person", "image"):
        condition = "a.person_id=?" if mode == "person" else "a.image_id IN (SELECT value FROM json_each(?))"
        query += f""" UNION ALL
            SELECT NULL,a.image_id,0,a.x0,a.y0,a.x1,a.y1,NULL,i.name,i.path,p.name,
                   NULL,NULL,0,NULL,a.person_id,a.id
            FROM current_face_regions a JOIN images i ON i.id=a.image_id
            JOIN face_people p ON p.id=a.person_id WHERE {condition}"""
        args *= 2
    return conn.execute(query + " ORDER BY 1 DESC, region_id DESC LIMIT ? OFFSET ?",
                        (*args, PAGE_SIZE + 1, offset)).fetchall()


def diagnostics(conn, face_id):
    return conn.execute(
        """SELECT f.confidence,f.pixels,r.model,r.model_version,r.device,
                  r.detection_ms,r.extraction_ms,r.comparison_ms,r.elapsed_ms,
                  m.state,m.similarity,m.supporting,m.rival,m.policy
           FROM current_faces f JOIN face_runs r ON r.id=f.run_id
           LEFT JOIN face_matches m ON m.face_id=f.id WHERE f.id=?""", (face_id,),
    ).fetchone()


def _snapshot(conn, face_id):
    face = _face(conn, face_id)
    match = conn.execute("SELECT state FROM face_matches WHERE face_id=?", (face_id,)).fetchone()
    association = conn.execute("SELECT origin_group FROM face_association_only WHERE face_id=?", (face_id,)).fetchone()
    return [face["person_id"], face["group_id"], match["state"] if match else None,
            [association[0]] if association else None]


def _update(conn, face_id, before, after):
    person, group, state, association = after
    old_person, old_group, old_state, old_association = before
    review = "confirmed" if person is not None else ("proposed" if group is not None else "pending")
    conn.execute("UPDATE face_instances SET person_id=?,group_id=?,review=? WHERE id=?",
                 (person, group, review, face_id))
    if association != old_association:
        if association is None:
            conn.execute("DELETE FROM face_association_only WHERE face_id=?", (face_id,))
        else:
            conn.execute(
                """INSERT INTO face_association_only VALUES (?,?)
                   ON CONFLICT(face_id) DO UPDATE SET origin_group=excluded.origin_group""",
                (face_id, association[0]),
            )
    if old_state != state and state is not None:
        conn.execute("UPDATE face_matches SET state=? WHERE face_id=?", (state, face_id))
    if old_person != person:
        old_name = _person(conn, old_person) if old_person is not None else None
        name = _person(conn, person) if person is not None else None
        conn.execute(
            """INSERT INTO face_history(action,face_id,person_before,person_after,name_before,name_after)
               VALUES ('assign_person',?,?,?,?,?)""", (face_id, old_person, person, old_name, name),
        )
    if old_group != group:
        conn.execute(
            """INSERT INTO face_history(action,face_id,group_before,group_after)
               VALUES ('move_face',?,?,?)""", (face_id, old_group, group),
        )


def _record(conn, title, changes):
    if changes:
        conn.execute("INSERT INTO face_undo(title,changes) VALUES (?,?)", (title, json.dumps(changes)))


def _change(conn, changes, face_id, after):
    before = _snapshot(conn, face_id)
    if before != after:
        _update(conn, face_id, before, after)
        changes.append(["face", face_id, before, after])


def confirm_faces(conn, face_ids=(), *, group_id=None, person_id=None, name=""):
    """Confirm a group for display or explicitly review individual reference faces."""
    with _write(conn):
        if group_id is not None:
            if face_ids:
                raise ValueError("Elige un grupo o rostros individuales.")
            members = conn.execute(
                """SELECT f.id,v.person_id FROM current_faces f
                   LEFT JOIN face_visible_people v ON v.face_id=f.id WHERE f.group_id=? ORDER BY f.id""",
                (group_id,),
            ).fetchall()
            if any(row["person_id"] not in (None, person_id) for row in members):
                raise ValueError("El grupo contiene otra persona confirmada. Corrige primero sus rostros.")
            face_ids = tuple(row["id"] for row in members)
        face_ids = tuple(dict.fromkeys(face_ids))
        if not face_ids:
            raise ValueError("Ya no hay rostros en esa selección.")
        snapshots = {identifier: _snapshot(conn, identifier) for identifier in face_ids}
        changes = []
        if person_id is None:
            person_id = _new_person(conn, name)
        else:
            _person(conn, person_id)
        for face_id, (previous, group, match, linked) in snapshots.items():
            association = None
            if group_id is not None:
                association = linked if previous == person_id else [group_id]
            _change(conn, changes, face_id, [person_id, group, "rejected" if match else None, association])
        _record(conn, "Confirmar persona", changes)
    return person_id


def reassign_face(conn, face_id, expected_person, *, person_id=None, name=""):
    with _write(conn):
        before = _snapshot(conn, face_id)
        visible = conn.execute("SELECT person_id FROM face_visible_people WHERE face_id=?", (face_id,)).fetchone()
        if (visible[0] if visible else None) != expected_person:
            raise ValueError("Cambió la identidad de ese rostro. Vuelve a revisarlo.")
        if person_id is None:
            person_id = _new_person(conn, name)
        else:
            _person(conn, person_id)
        if person_id == expected_person:
            return
        changes = []
        _change(conn, changes, face_id, [person_id, None, "rejected" if before[2] else None, [None]])
        _record(conn, "Cambiar persona del rostro", changes)


def remove_association(conn, face_id):
    with _write(conn):
        _, group, match, _ = _snapshot(conn, face_id)
        changes = []
        _change(conn, changes, face_id, [None, group, "rejected" if match else None, None])
        _record(conn, "Quitar asociación", changes)


def _without_group(before, destination=None):
    person, group, state, linked = before
    if group is not None and linked == [group]:
        person, linked = None, None
    return [person, destination, state, linked]


def detach_group_members(conn, face_ids, group_id):
    with _write(conn):
        changes = []
        for face_id in dict.fromkeys(face_ids):
            before = _snapshot(conn, face_id)
            if group_id is not None and before[1] != group_id:
                raise ValueError("Cambió el grupo de un rostro. Revisa la selección.")
            _change(conn, changes, face_id, _without_group(before))
        _record(conn, "Retirar rostros del grupo", changes)
        return len(changes)


def reject_group_member(conn, face_id):
    return detach_group_members(conn, (face_id,), None)


def split_face(conn, face_id):
    with _write(conn):
        face = _face(conn, face_id)
        group = _new_group(conn, face["model"], face["model_version"])
        changes = []
        _change(conn, changes, face_id, _without_group(_snapshot(conn, face_id), group))
        _record(conn, "Separar rostro del grupo", changes)


def merge_groups(conn, source, destination):
    if source == destination:
        raise ValueError("Elige dos grupos distintos.")
    with _write(conn):
        groups = conn.execute("SELECT model,model_version FROM face_groups WHERE id IN (?,?)",
                              (source, destination)).fetchall()
        if len(groups) != 2 or groups[0] != groups[1]:
            raise ValueError("Los grupos deben utilizar los mismos modelos faciales.")
        members = conn.execute(
            """SELECT f.id,f.image_id,f.group_id,f.person_id,v.person_id AS visible_person
               FROM current_faces f LEFT JOIN face_visible_people v ON v.face_id=f.id
               WHERE f.group_id IN (?,?)""",
            (source, destination),
        ).fetchall()
        if {row["group_id"] for row in members} != {source, destination}:
            raise ValueError("Los dos grupos deben tener rostros activos.")
        people = {row["visible_person"] for row in members if row["visible_person"] is not None}
        if len(people) > 1 or len({row["image_id"] for row in members}) != len(members):
            raise ValueError("Los grupos tienen personas confirmadas distintas o rostros de una misma foto.")
        confirmed = next((row["person_id"] for row in members if row["person_id"] is not None), None)
        changes = []
        for row in members:
            person, group, match, linked = _snapshot(conn, row["id"])
            if person is None and confirmed is not None:
                person, linked = confirmed, [destination]
                if match:
                    match = "rejected"
            elif linked == [source]:
                linked = [destination]
            _change(conn, changes, row["id"], [person, destination, match, linked])
        _record(conn, "Fusionar grupos", changes)


def change_person(conn, person_id, *, name=None, auto_enabled=None):
    with _write(conn):
        person = conn.execute("SELECT name,auto_enabled FROM face_people WHERE id=?", (person_id,)).fetchone()
        if person is None:
            raise ValueError("La persona ya no existe.")
        before = list(person)
        after = [_person_name(name) if name is not None else before[0],
                 int(auto_enabled) if auto_enabled is not None else before[1]]
        if before != after:
            _update_person(conn, person_id, before, after)
            _record(conn, "Editar persona", [["person", person_id, before, after]])


def _update_person(conn, person_id, before, after):
    conn.execute("UPDATE face_people SET name=?,auto_enabled=? WHERE id=?", (*after, person_id))
    if before[0] != after[0]:
        conn.execute(
            """INSERT INTO face_history(action,person_before,person_after,name_before,name_after)
               VALUES ('rename_person',?,?,?,?)""", (person_id, person_id, before[0], after[0]),
        )


def undo_latest(conn):
    with _write(conn):
        row = conn.execute("SELECT * FROM face_undo WHERE restored_at IS NULL ORDER BY id DESC LIMIT 1").fetchone()
        if row is None:
            raise ValueError("No hay cambios de revisión para deshacer.")
        for kind, identifier, before, after in reversed(json.loads(row["changes"])):
            if kind == "face":
                if len(before) == 3:
                    before.append(None)
                    after.append(None)
                if _snapshot(conn, identifier) != after:
                    raise ValueError("Un rostro cambió después de la operación.")
                _update(conn, identifier, after, before)
            elif kind == "region":
                from .face_manual import region_state, write_region

                if region_state(conn, identifier) != after:
                    raise ValueError("La región cambió después de la operación.")
                write_region(conn, identifier, before)
            else:
                person = conn.execute(
                    "SELECT name,auto_enabled FROM face_people WHERE id=?", (identifier,),
                ).fetchone()
                if person is None or list(person) != after:
                    raise ValueError("La persona cambió después de la operación.")
                _update_person(conn, identifier, after, before)
        conn.execute("UPDATE face_undo SET restored_at=CURRENT_TIMESTAMP WHERE id=?", (row["id"],))
    return row["title"]


def erase_person(conn, person_id):
    """Remove current and historical associated face data. Backups are separate files."""
    conn.execute("PRAGMA secure_delete=ON")
    with _write(conn):
        _person(conn, person_id)
        # Preserve a face explicitly reassigned to a different person.
        associated = """
            SELECT f.id FROM face_instances f LEFT JOIN face_matches m ON m.face_id=f.id
            WHERE f.person_id=:person OR (f.person_id IS NULL AND
                ((m.person_id=:person AND m.original_state='auto')
                OR (coalesce(m.state,'')!='auto' AND EXISTS (
                    SELECT 1 FROM face_history h WHERE h.face_id=f.id
                      AND (h.person_before=:person OR h.person_after=:person)
                ))))
        """
        args = {"person": person_id}
        conn.execute(
            f"""DELETE FROM face_group_evidence WHERE group_id IN (
                 SELECT group_id FROM face_instances WHERE id IN ({associated}))""", args,
        )
        removed = conn.execute(f"DELETE FROM face_instances WHERE id IN ({associated})", args).rowcount
        conn.execute("DELETE FROM face_history WHERE person_before=? OR person_after=?", (person_id, person_id))
        conn.execute("DELETE FROM face_undo")
        conn.execute("DELETE FROM face_people WHERE id=?", (person_id,))
        conn.execute("INSERT INTO face_erasure_log(faces_removed) VALUES (?)", (removed,))
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return removed
