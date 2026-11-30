import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from .duplicates import content_digest
from .image_types import DIGITAL_ART, REAL_LIFE, type_filter
from .files import (
    is_link, native_path, normalize_roots, open_original, path_key, quick_record, require_plain_directory,
    signature, within,
)


STATUS = {"available": "Disponible", "disconnected": "Desconectada", "error": "Error de acceso"}
ACTIVE_IMAGES = """i.present=1 AND i.sha256 IS NOT NULL AND i.location_id IN (
    SELECT id FROM locations WHERE role!='retired' AND status='available'
)"""


@dataclass(frozen=True, slots=True)
class Location:
    id: int
    role: str
    path: Path
    status: str
    detail: str
    device: str | None
    inode: str | None
    create_on_move: bool
    destination_type: str = DIGITAL_ART


@dataclass(frozen=True, slots=True)
class Relink:
    location: Location
    target: Path
    count: int
    same_identity: bool


def _location(row):
    kind = row["destination_type"] if "destination_type" in row.keys() else DIGITAL_ART
    return Location(row["id"], row["role"], Path(row["path"]), row["status"], row["detail"],
                    row["device"], row["inode"], bool(row["create_on_move"]), kind)


def configured(conn):
    return tuple(_location(row) for row in conn.execute(
        "SELECT * FROM locations WHERE role!='retired' ORDER BY role,path_key"
    ))


def destination_location(conn, kind=DIGITAL_ART):
    row = conn.execute(
        "SELECT * FROM locations WHERE role='destination' AND destination_type=?", (kind,),
    ).fetchone()
    return _location(row) if row else None


def destination(conn, kind=DIGITAL_ART):
    location = destination_location(conn, kind)
    return location.path if location else None


def _prefix(path):
    key = path_key(path).rstrip(os.sep)
    return key + os.sep, key + chr(ord(os.sep) + 1)


def _normalize(path, excluded):
    normalized, = normalize_roots((path,), excluded)
    return normalized


def _identity(path):
    require_plain_directory(path)
    info = os.lstat(native_path(path))
    if is_link(info) or not stat.S_ISDIR(info.st_mode):
        raise OSError(f"La ubicación dejó de ser una carpeta local regular: {path}")
    return str(info.st_dev), str(info.st_ino) if info.st_ino else None


def _probe(path):
    try:
        device, inode = _identity(path)
        return "available", "", device, inode
    except OSError as error:
        disconnected = isinstance(error, FileNotFoundError) or getattr(error, "winerror", None) in (2, 3, 15, 21, 55, 1117, 1167)
        return ("disconnected" if disconnected else "error"), str(error), None, None


def _expected(location):
    state, detail, device, inode = _probe(location.path)
    if state == "available" and (
        (location.device and location.device != device) or (location.inode and location.inode != inode)
    ):
        return "error", "La carpeta o unidad es distinta de la registrada. Vuelve a vincularla.", device, inode
    if state == "available" and location.detail == _NEEDS_LINK:
        return "error", _NEEDS_LINK, device, inode
    return state, detail, device, inode


_NEEDS_LINK = "Comprueba la correspondencia con «Volver a vincular…» antes de usar esta ubicación."


def refresh_status(conn):
    changed = False
    for location in configured(conn):
        status, detail, device, inode = _expected(location)
        if location.detail == _NEEDS_LINK:
            detail = _NEEDS_LINK
        capture = status == "available"
        values = (status, detail, (location.device or device) if capture else location.device,
                  (location.inode or inode) if capture else location.inode,
                  int(location.create_on_move and not capture))
        if values != (location.status, location.detail, location.device, location.inode, location.create_on_move):
            with conn:
                conn.execute(
                    """UPDATE locations SET status=?,detail=?,device=?,inode=?,create_on_move=?
                       WHERE id=? AND path_key=? AND role=?""",
                    (*values, location.id, path_key(location.path), location.role),
                )
            changed = True
    return configured(conn), changed


def _reassign(conn, *roots):
    for root in dict.fromkeys(roots):
        conn.execute(
            """UPDATE images SET location_id=(SELECT location_id FROM image_location_membership WHERE id=images.id)
               WHERE path_key>=? AND path_key<?""", _prefix(root),
        )


def _insert(conn, role, path, probe, create=False, *, destination_type=DIGITAL_ART):
    return conn.execute(
        """INSERT INTO locations(role,path,path_key,lower_key,upper_key,status,detail,device,inode,
                                 create_on_move,destination_type)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (role, str(path), path_key(path), *_prefix(path), *probe, int(create), destination_type),
    ).lastrowid


def _record(conn, location_id, previous, target, action):
    conn.execute(
        """INSERT INTO location_changes(location_id,old_path,new_path,action,operation_cutoff)
           VALUES (?,?,?,?,(SELECT coalesce(max(id),0) FROM file_operations))""",
        (location_id, str(previous), str(target) if target else None, action),
    )


def migrate(conn, paths):
    if conn.execute("SELECT imported FROM location_configuration WHERE id=1").fetchone()[0]:
        return
    sources = paths.load_roots()
    old_destination = conn.execute("SELECT destination FROM organization_settings WHERE singleton=1").fetchone()[0]
    history = conn.execute(
        """SELECT DISTINCT value AS path FROM scans,json_each(scans.roots) WHERE type='text'
           UNION SELECT root FROM organization_jobs"""
    ).fetchall()

    def normalized(value):
        try:
            return _normalize(Path(value), paths.data)
        except ValueError:
            return None

    known_paths = {row[0] for row in conn.execute("SELECT path_key FROM locations")}
    source_paths = tuple(p for value in sources if (p := normalized(value)) is not None)
    target = normalized(old_destination) if old_destination else None
    roles = {}
    for source in sorted(source_paths, key=lambda p: (len(p.parts), path_key(p))):
        if any(within(source, known) for known, role in roles.values() if role == "source"):
            roles[path_key(source)] = source, "pending"
        else:
            roles[path_key(source)] = source, "pending" if target and within(source, target) else "source"
    if target:
        roles[path_key(target)] = target, "pending" if path_key(target) in roles else "destination"
    for row in history:
        path = normalized(row["path"])
        if path and not any(within(path, known) for known, role in roles.values()):
            roles[path_key(path)] = path, "pending"

    with conn:
        for path, role in roles.values():
            if path_key(path) in known_paths:
                continue
            observation = _probe(path)
            status, _, device, _ = observation
            indexed = conn.execute(
                "SELECT device FROM images WHERE present=1 AND sha256 IS NOT NULL AND path_key>=? AND path_key<? LIMIT 1",
                _prefix(path),
            ).fetchone()
            if indexed and (status != "available" or indexed["device"] and indexed["device"] != device):
                observation = ("error" if status == "available" else status, _NEEDS_LINK, indexed["device"], None)
            _insert(conn, role, path, observation)
        for path, _ in roles.values():
            _reassign(conn, path)
        conn.execute("UPDATE location_configuration SET imported=1 WHERE id=1")


def _check_overlap(conn, role, path, *, ignore=None):
    for current in configured(conn):
        if current.id == ignore:
            continue
        if path_key(current.path) == path_key(path):
            raise ValueError("La ruta ya está configurada. Selecciona esa ubicación para modificarla.")
        if role == current.role == "destination" and (within(path, current.path) or within(current.path, path)):
            raise ValueError("Los destinos de Arte digital y Vida real deben ser carpetas independientes y no anidadas.")
        if role == "source" and current.role == "source" and (
            within(path, current.path) or within(current.path, path)
        ):
            raise ValueError("La ruta se solapa con otra carpeta de origen.")
        if (
            role == "source" and current.role == "destination" and within(path, current.path)
            or role == "destination" and current.role == "source" and within(current.path, path)
        ):
            raise ValueError("Una carpeta de origen quedaría dentro de la carpeta de destino.")


def _prospective_destination(path):
    current = path
    while True:
        try:
            return _identity(current)[0]
        except FileNotFoundError:
            if current == current.parent:
                raise
            if not current.name or current.name.endswith((" ", ".")) or ":" in current.name:
                raise ValueError("El nombre de la carpeta de destino no es válido.")
            current = current.parent


def configure(conn, role, path, excluded, *, adding_source=False, destination_type=DIGITAL_ART):
    if destination_type not in (DIGITAL_ART, REAL_LIFE):
        raise ValueError("Selecciona un tipo de destino válido.")
    path = _normalize(path, excluded)
    active = conn.execute("SELECT * FROM locations WHERE path_key=? AND role!='retired'", (path_key(path),)).fetchone()
    same_destination = role != "destination" or (active is not None and active["destination_type"] == destination_type)
    if active and active["role"] == role and same_destination:
        if adding_source:
            raise ValueError("La carpeta de origen ya está configurada.")
        return
    if active and active["role"] != "pending":
        if active["role"] == role == "destination":
            raise ValueError("Arte digital y Vida real no pueden compartir la misma carpeta de destino.")
        raise ValueError("La ruta tiene otro uso configurado. Revísala en Ubicaciones.")
    old = destination_location(conn, destination_type) if role == "destination" else None
    _check_overlap(conn, role, path, ignore=old.id if old else active["id"] if active else None)
    observation = _probe(path)
    if adding_source:
        if observation[0] != "available":
            raise OSError(observation[1])
        with os.scandir(native_path(path)):
            pass
    create = False
    if observation[0] == "available" and observation[3] and any(
        (row.device, row.inode) == observation[2:] and (not active or row.id != active["id"])
        for row in configured(conn)
    ):
        raise ValueError("La carpeta ya está registrada con otra ruta. Usa «Volver a vincular…».")
    if active is not None:
        # Classifying a historical route does not change its expected filesystem identity.
        observation = (active["status"], active["detail"], active["device"], active["inode"])
    elif observation[0] != "available":
        if role != "destination" or observation[0] != "disconnected":
            raise OSError(observation[1])
        if destination_type == REAL_LIFE:
            raise ValueError("Elige una carpeta existente como destino de Vida real.")
        device = _prospective_destination(path)
        observation = (observation[0], observation[1], device, None)
        create = True
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute("SELECT * FROM locations WHERE path_key=? AND role!='retired'", (path_key(path),)).fetchone()
        current_destination = destination_location(conn, destination_type) if role == "destination" else None
        if current != active or current_destination != old:
            raise ValueError("La configuración cambió. Vuelve a elegir la ubicación.")
        _check_overlap(conn, role, path, ignore=old.id if old else active["id"] if active else None)
        if old is not None:
            _release_plans(conn, old)
            conn.execute("UPDATE locations SET role='retired' WHERE id=?", (old.id,))
            _record(conn, old.id, old.path, path, "destination")
        if active:
            conn.execute("UPDATE locations SET role=?,destination_type=? WHERE id=?",
                         (role, destination_type, active["id"]))
        else:
            _insert(conn, role, path, observation, create, destination_type=destination_type)
        if role == "destination" and destination_type == DIGITAL_ART:
            conn.execute("UPDATE organization_settings SET destination=? WHERE singleton=1", (str(path),))
        _reassign(conn, path, *((old.path,) if old else ()))


def _retire_location(conn, location):
    _release_plans(conn, location)
    conn.execute("UPDATE locations SET role='retired' WHERE id=?", (location.id,))
    if location.role == "destination" and location.destination_type == DIGITAL_ART:
        conn.execute("UPDATE organization_settings SET destination='' WHERE singleton=1")
    _record(conn, location.id, location.path, None, "removed")
    _reassign(conn, location.path)


def retire(conn, location):
    with conn:
        _retire_location(conn, location)


def retire_sources(conn, locations):
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        for location in locations:
            if not conn.execute(
                "SELECT 1 FROM locations WHERE id=? AND role='source' AND path_key=?",
                (location.id, path_key(location.path)),
            ).fetchone():
                raise ValueError("Una de las ubicaciones seleccionadas cambió. Revisa la lista.")
        for location in locations:
            _retire_location(conn, location)


def membership(conn, path):
    key = path_key(path)
    row = conn.execute(
        """SELECT * FROM locations WHERE ?>=lower_key AND ?<upper_key
           ORDER BY (role='pending'),length(lower_key) DESC,(role='retired'),id DESC LIMIT 1""", (key, key),
    ).fetchone()
    return _location(row) if row else None


def memberships(conn, keys):
    if not keys:
        return {}
    return {row["member_key"]: _location(row) for row in conn.execute(
        """SELECT k.value AS member_key,l.* FROM json_each(?) k JOIN locations l ON l.id=(
               SELECT id FROM locations WHERE k.value>=lower_key AND k.value<upper_key
               ORDER BY (role='pending'),length(lower_key) DESC,(role='retired'),id DESC LIMIT 1
           )""", (json.dumps(tuple(keys)),),
    )}


def require_online(location, *, allow_create=False):
    if location.role == "retired":
        raise OSError(f"Ubicación retirada · {location.path}")
    state, detail, _, _ = _expected(location)
    if state == "available":
        return
    if allow_create and location.create_on_move and state == "disconnected":
        device = _prospective_destination(location.path)
        if location.device and location.device != device:
            raise OSError(f"La unidad de destino es distinta de la registrada · {location.path}")
        return
    raise OSError(f"{STATUS[state]} · {location.path} · {detail}")


def guard_scan_directory(conn, path):
    if location := membership(conn, path / "_"):
        if location.role == "retired":
            return False
        require_online(location)
    return True


def registered_descendants(conn, path):
    return tuple(Path(row[0]) for row in conn.execute(
        """SELECT path FROM locations WHERE role IN ('source','destination') AND path_key>=? AND path_key<?""",
        _prefix(path),
    ))


def retired_locations(conn):
    return tuple(_location(row) for row in conn.execute(
        "SELECT * FROM locations WHERE role='retired' ORDER BY id DESC",
    ))


def restore_history(conn, location_id, role, excluded):
    row = conn.execute("SELECT * FROM locations WHERE id=? AND role='retired'", (location_id,)).fetchone()
    if row is None:
        raise ValueError("La ubicación ya no está retirada.")
    location = _location(row)
    _check_overlap(conn, role, location.path)
    verification = prepare_relink(conn, location, location.path, excluded)
    if not verification.same_identity:
        apply_relink(conn, verification, excluded)
    configure(conn, role, location.path, excluded, destination_type=location.destination_type)


def detach_history(conn, location_id):
    with conn:
        return conn.execute(
            """UPDATE images SET location_detached=1 WHERE location_id=?
               AND EXISTS (SELECT 1 FROM locations WHERE id=? AND role='retired')""",
            (location_id, location_id),
        ).rowcount


def inventory(conn):
    by_location = {}
    offline = archived = outside = missing = 0
    for row in conn.execute(
        """SELECT i.location_id,l.role,l.status,i.present,count(*) AS total
           FROM images i LEFT JOIN locations l ON l.id=i.location_id
           WHERE i.sha256 IS NOT NULL GROUP BY i.location_id,i.present"""
    ):
        count = row["total"]
        if not row["present"]:
            missing += count
            continue
        by_location[row["location_id"]] = count
        if row["role"] == "retired":
            archived += count
        elif row["role"] is None:
            outside += count
        elif row["status"] != "available":
            offline += count
    return by_location, offline, archived, outside, missing


def visible_selection(conn, ids, role=None, *, image_types=()):
    scope = "AND i.location_id IN (SELECT id FROM locations WHERE role=?)" if role else ""
    args = (role,) if role else ()
    kind, types = type_filter(image_types)
    remaining = set()
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        placeholders = ",".join("?" for _ in chunk)
        remaining.update(row[0] for row in conn.execute(
            f"SELECT i.id FROM images i WHERE {ACTIVE_IMAGES} {scope} AND {kind} AND i.id IN ({placeholders})",
            (*args, *types, *chunk),
        ))
    return remaining


def route_for_operation(conn, operation, path):
    for row in conn.execute(
        """SELECT old_path,new_path FROM location_changes WHERE action='relinked'
           AND operation_cutoff>=? ORDER BY id""", (operation,),
    ):
        old, new = Path(row["old_path"]), Path(row["new_path"])
        if within(path, old):
            path = _relocated(path, old, new)
    return path


def _release_plans(conn, location):
    conn.execute(
        """UPDATE file_operation_items SET state='skipped',detail='Cambió la ubicación. Revisa la propuesta de nuevo.'
           WHERE state='planned' AND operation_id IN (SELECT operation_id FROM organization_jobs)
             AND (image_id IN (SELECT id FROM images WHERE location_id=?)
                  OR operation_id IN (SELECT operation_id FROM organization_jobs WHERE root=?))""",
        (location.id, str(location.path)),
    )


def _relocated(path, old, new):
    return new / Path(path).relative_to(old)


def _checked_file(row, path):
    if row["sha256"] is None:
        raise ValueError(f"No hay una huella con la que comprobar {path}.")
    with open_original(path) as (source, info):
        if info.size != row["size"] or content_digest(source, lambda: None, info.size) != row["sha256"]:
            raise ValueError(f"El contenido no coincide con el catálogo: {path}.")
    if signature(quick_record(path)) != signature(info):
        raise ValueError(f"El archivo cambió durante la comprobación: {path}.")
    return signature(info)


def prepare_relink(conn, location, path, excluded):
    new = _normalize(path, excluded)
    _check_overlap(conn, location.role, new, ignore=location.id)
    device, inode = _identity(new)
    same = bool(location.inode and (location.device, location.inode) == (device, inode))
    count = conn.execute("SELECT count(*) FROM images WHERE location_id=?", (location.id,)).fetchone()[0]
    if not same:
        for row in conn.execute(
            "SELECT path,size,sha256 FROM images WHERE location_id=? AND present=1 ORDER BY id LIMIT 5",
            (location.id,),
        ):
            _checked_file(row, _relocated(row["path"], location.path, new))
    return Relink(location, new, count, same)


def apply_relink(conn, plan, excluded):
    location, new = plan.location, plan.target
    old = location.path
    _check_overlap(conn, location.role, new, ignore=location.id)
    device, inode = _identity(new)
    if plan.same_identity and (device, inode) != (location.device, location.inode):
        raise ValueError("La carpeta cambió desde la vista previa de la vinculación.")
    conn.create_function("relocated_path", 1, lambda value: str(_relocated(value, old, new)), deterministic=True)
    conn.create_function("relocated_key", 1, lambda value: path_key(_relocated(value, old, new)), deterministic=True)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute("SELECT * FROM locations WHERE id=?", (location.id,)).fetchone()
        if not current or current["path"] != str(old) or current["role"] != location.role:
            raise ValueError("La configuración cambió desde la vista previa.")
        _check_overlap(conn, location.role, new, ignore=location.id)
        if conn.execute(
            """SELECT d.path FROM images s JOIN images d ON d.path_key=relocated_key(s.path)
               WHERE s.location_id=? AND d.id!=s.id LIMIT 1""", (location.id,),
        ).fetchone():
            raise ValueError("La nueva ruta coincide con archivos ya registrados. No se reasociaron registros.")
        if not plan.same_identity:
            for row in conn.execute(
                "SELECT id,path,size,sha256 FROM images WHERE location_id=? AND present=1 ORDER BY id", (location.id,),
            ):
                verified = _checked_file(row, _relocated(row["path"], old, new))
                conn.execute(
                    """UPDATE images SET size=?,modified_ns=?,created_ns=?,changed_ns=?,device=?,inode=? WHERE id=?""",
                    (*verified, row["id"]),
                )
        if _identity(new) != (device, inode):
            raise ValueError("La unidad cambió durante la comprobación.")
        conn.execute(
            """UPDATE locations SET path=?,path_key=?,lower_key=?,upper_key=?,status='available',
               detail='',device=?,inode=?,create_on_move=0 WHERE id=?""",
            (str(new), path_key(new), *_prefix(new), device, inode, location.id),
        )
        if old != new or str(old) != str(new):
            _release_plans(conn, location)
            conn.execute(
                """UPDATE images SET path=relocated_path(path),path_key=relocated_key(path),
                   directory=relocated_path(directory) WHERE location_id=?""", (location.id,),
            )
            _record(conn, location.id, old, new, "relinked")
        if location.role == "destination" and location.destination_type == DIGITAL_ART:
            conn.execute("UPDATE organization_settings SET destination=? WHERE singleton=1", (str(new),))
        _reassign(conn, old, new)


def verify_entries(conn, entries, *, update_catalog=True):
    """Check a bounded set of entries and optionally record availability changes."""
    offline = {}
    folders = {}
    invalid = set()
    missing = []
    for entry in entries:
        if entry.location_id not in offline:
            row = conn.execute("SELECT * FROM locations WHERE id=?", (entry.location_id,)).fetchone()
            location = _location(row) if row else None
            online = location is not None and location.role != "retired" and _expected(location)[0] == "available"
            offline[entry.location_id] = (location, not online)
        location, blocked = offline[entry.location_id]
        if blocked:
            invalid.add(entry.id)
            continue
        try:
            if entry.path.parent not in folders:
                try:
                    require_plain_directory(entry.path.parent)
                except FileNotFoundError:
                    folders[entry.path.parent] = False
                else:
                    folders[entry.path.parent] = True
            if not folders[entry.path.parent]:
                raise FileNotFoundError(entry.path)
            quick_record(entry.path)
        except FileNotFoundError:
            invalid.add(entry.id)
            missing.append(entry)
        except OSError:
            # A sharing or permissions error can be temporary. The decoder or file action reports it.
            continue

    if not update_catalog:
        return invalid, False
    settled = {}
    updates = []
    for entry in missing:
        if entry.location_id not in settled:
            location = offline[entry.location_id][0]
            settled[entry.location_id] = _expected(location)[0] == "available"
        if settled[entry.location_id]:
            updates.append((entry.id, path_key(entry.path), entry.digest, entry.location_id))
    changed = False
    if updates:
        with conn:
            changed = bool(conn.executemany(
                """UPDATE images SET present=0 WHERE id=? AND path_key=? AND sha256=? AND location_id=?
                   AND present=1 AND EXISTS (SELECT 1 FROM locations WHERE id=images.location_id
                                             AND role!='retired' AND status='available')""", updates,
            ).rowcount)
    if any(blocked for location, blocked in offline.values() if location and location.role != "retired") or (
        settled and not all(settled.values())
    ):
        _, status_changed = refresh_status(conn)
        changed |= status_changed
        # Exclude siblings when the drive disappeared during the check.
        invalid.update(entry.id for entry in entries if settled.get(entry.location_id) is False)
    return invalid, changed


def checked_page(conn, fetch, entry_of):
    changed = False
    # One refill keeps page boundaries stable without walking an arbitrarily large missing collection.
    for _ in range(2):
        rows, total, index = fetch()
        invalid, updated = verify_entries(conn, tuple(map(entry_of, rows)))
        changed |= updated
        if not updated:
            break
    if invalid:
        rows = tuple(row for row in rows if entry_of(row).id not in invalid)
        if updated:
            _, total, _ = fetch()
    return rows, total, index, changed


def checked_neighbor(conn, fetch, entry_of, *, limit=72):
    changed = False
    candidate = None
    checked = 0
    while limit is None or checked < limit:
        checked += 1
        candidate = fetch(candidate)
        if candidate is None:
            break
        invalid, updated = verify_entries(conn, (entry_of(candidate),))
        changed |= updated
        if not invalid:
            return candidate, changed
    return None, changed
