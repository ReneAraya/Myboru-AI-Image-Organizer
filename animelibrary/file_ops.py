import json
import os
import sqlite3
import shutil
from collections import Counter
from dataclasses import dataclass, replace
from itertools import count
from pathlib import Path
from tempfile import NamedTemporaryFile

from .database import IDENTITY_FIELDS
from .duplicates import content_digest
from .files import (
    native_path, normalize_roots, open_original, path_key, quick_record, require_plain_directory,
    signature, within,
)
from .indexer import ScanCancelled
from .image_types import REAL_LIFE
from .locations import (
    destination as configured_destination, destination_location, membership, refresh_status,
    require_online, route_for_operation, visible_selection,
)
from .organization import valid_component
from .win_actions import recycle, rename_unique

if os.name == "nt":
    from .winfiles import copy_file_times, delete_locked, rename_locked


JOURNAL_BATCH = 256


@dataclass(frozen=True, slots=True)
class FileStep:
    image_id: int
    origin: Path
    destination: Path | None
    digest: bytes | None
    identity: tuple | None
    problem: str | None = None


@dataclass(frozen=True, slots=True)
class FilePlan:
    kind: str
    steps: tuple[FileStep, ...]
    outside: bool = False
    related_id: int | None = None
    organization_root: Path | None = None
    resume_id: int | None = None
    restore: bool = False
    real_location_id: int | None = None

    @property
    def eligible(self) -> int:
        return sum(step.problem is None for step in self.steps)


@dataclass(frozen=True, slots=True)
class FileProgress:
    completed: int
    total: int | None
    errors: int = 0
    omitted: int = 0


@dataclass(frozen=True, slots=True)
class FileResult:
    operation_id: int
    state: str
    rows: tuple[sqlite3.Row, ...]


def _exists(path: Path) -> bool:
    try:
        os.lstat(native_path(path))
    except FileNotFoundError:
        return False
    return True


def _trash_path(path):
    parts = path.parts
    return (path.is_absolute() and len(parts) == 4 and parts[1].casefold() == "$recycle.bin"
            and parts[2].casefold().startswith("s-") and parts[3].casefold().startswith("$r")
            and ":" not in parts[3])


def organization_root(path, excluded):
    root, = normalize_roots([path], excluded)
    require_plain_directory(Path(root.anchor))
    _validate_target_directory(root)
    return root


def _validate_target_directory(path):
    current = path
    while not _exists(current):
        if not valid_component(current.name):
            raise ValueError(f"Nombre de carpeta no válido en Windows. {current.name}")
        current = current.parent
    require_plain_directory(current)


def _create_target_directory(path):
    _validate_target_directory(path)
    missing = []
    while not _exists(path):
        missing.append(path)
        path = path.parent
    for folder in reversed(missing):
        require_plain_directory(folder.parent)
        try:
            os.mkdir(native_path(folder))
        except FileExistsError:
            pass
        require_plain_directory(folder)


def _item_step(row):
    return FileStep(
        row["image_id"], Path(row["origin"]),
        Path(row["destination"]) if row["destination"] else None, row["digest"],
        tuple(json.loads(row["identity"])),
    )


def move_destination(folder, excluded):
    normalized, = normalize_roots([folder], excluded)
    require_plain_directory(normalized)
    return normalized


class FileOperations:
    def __init__(self, conn: sqlite3.Connection, excluded: Path, roots=()):
        self.conn = conn
        self.excluded = excluded
        self.roots = roots

    def _image(self, image_id):
        return self.conn.execute("SELECT * FROM images WHERE id = ?", (image_id,)).fetchone()

    def plan(self, kind, image_ids, folder=None):
        if kind not in ("move", "recycle"):
            raise ValueError("Operación de archivos desconocida.")
        destination = move_destination(folder, self.excluded) if kind == "move" else None
        ids = tuple(dict.fromkeys(image_ids))
        if not ids:
            raise ValueError("Selecciona al menos una imagen.")
        steps = []
        reserved, next_suffix = set(), {}
        for image_id in ids:
            row = self._image(image_id)
            if row is None:
                raise ValueError("Una de las imágenes ya no existe en el catálogo.")
            path = Path(row["path"])
            output = destination / path.name if destination is not None else None
            if destination is not None and path_key(path.parent) != path_key(destination):
                try:
                    output = self._unique_destination(output, reserved, next_suffix)
                except (ValueError, OSError) as error:
                    steps.append(FileStep(image_id, path, output, row["sha256"], None, str(error)))
                    continue
            step = self._step(row, path, output)
            steps.append(step)
            if output is not None and not step.problem:
                reserved.add(path_key(output))
        return self._finalize_plan(kind, steps)

    def plan_real_move(self, image_ids):
        ids = tuple(dict.fromkeys(image_ids))
        target = destination_location(self.conn, REAL_LIFE)
        if target is None:
            raise ValueError("Configura el destino de Vida real en Ubicaciones.")
        require_online(target)
        if set(ids) != visible_selection(self.conn, ids, "source", image_types=(REAL_LIFE,)):
            raise ValueError("Solo se pueden proponer fotos de Vida real disponibles en origen.")
        return replace(self.plan("move", ids, target.path), real_location_id=target.id)

    def plan_organization(self, targets, root):
        root = organization_root(root, self.excluded)
        configured = destination_location(self.conn)
        if configured is not None and configured.path == root:
            require_online(configured, allow_create=True)
        steps = []
        reserved, next_suffix = set(), {}
        for target in targets:
            row = self._image(target["image_id"])
            if row is None or row["sha256"] != target["digest"]:
                raise ValueError("Una propuesta cambió desde el análisis.")
            folder = target["folder"]
            if not valid_component(folder):
                raise ValueError("Un nombre de carpeta asociado al anime no es válido.")
            origin = Path(row["path"])
            folder = root / folder
            destination = folder / origin.name
            if path_key(folder) != path_key(origin.parent):
                try:
                    _validate_target_directory(folder)
                    destination = self._unique_destination(destination, reserved, next_suffix)
                except (ValueError, OSError) as error:
                    steps.append(FileStep(row["id"], origin, destination, row["sha256"], None, str(error)))
                    continue
            step = self._step(row, origin, destination, allow_missing=True)
            if not step.problem:
                reserved.add(path_key(destination))
            steps.append(step)
        if not steps:
            raise ValueError("No hay imágenes aprobadas disponibles para mover.")
        return replace(self._finalize_plan("move", steps), organization_root=root)

    def _unique_destination(self, destination, reserved, next_suffix):
        name, suffix = destination.stem, destination.suffix
        basename = path_key(destination)
        for index in count(next_suffix.get(basename, 0)):
            current = destination if not index else destination.with_name(f"{name[:100]} ({index}){suffix}")
            key = path_key(current)
            if key not in reserved and not _exists(current) and not self.conn.execute(
                "SELECT 1 FROM images WHERE path_key=?", (key,)
            ).fetchone():
                next_suffix[basename] = index + 1
                return current

    def plan_resume(self, operation_id):
        job = self.conn.execute(
            """SELECT j.root, d.location_id FROM file_operations o
               LEFT JOIN organization_jobs j ON j.operation_id=o.id
               LEFT JOIN file_real_destinations d ON d.operation_id=o.id
               WHERE o.id=? AND o.kind='move' AND o.state IN ('interrupted','cancelled')
               AND NOT EXISTS (SELECT 1 FROM file_operation_preparations p WHERE p.operation_id=o.id)""",
            (operation_id,),
        ).fetchone()
        if not job:
            raise ValueError("La operación ya no se puede reanudar.")
        root = organization_root(Path(job["root"]), self.excluded) if job["root"] else None
        if root:
            target = configured_destination(self.conn)
            if target is not None and path_key(root) != path_key(target):
                raise ValueError("El lote corresponde al destino anterior. Revisa las rutas antes de preparar otro movimiento.")
        rows = self.conn.execute(
            """SELECT * FROM file_operation_items WHERE operation_id=? AND state='planned' ORDER BY image_id""",
            (operation_id,),
        )
        steps = []
        for row in rows:
            step = _item_step(row)
            try:
                if not step.destination or (root and path_key(step.destination.parent.parent) != path_key(root)):
                    raise ValueError("La ruta se aparta de la carpeta raíz confirmada.")
                self._check(step, self._image(step.image_id), allow_missing=bool(root))
            except (ValueError, OSError) as error:
                step = replace(step, problem=str(error))
            steps.append(step)
        if not steps:
            raise ValueError("No quedan imágenes que se puedan reanudar.")
        return replace(self._finalize_plan("move", steps), organization_root=root, resume_id=operation_id,
                       real_location_id=job["location_id"])

    def plan_undo(self, *, include_recycle=False):
        kinds = ("move", "recycle") if include_recycle else ("move", "move")
        move = self.conn.execute(
            """SELECT o.id,o.kind FROM file_operations o
               WHERE o.kind IN (?,?) AND EXISTS (
                   SELECT 1 FROM file_operation_items m WHERE m.operation_id = o.id AND m.state = 'complete'
                   AND NOT EXISTS (
                       SELECT 1 FROM file_operations u JOIN file_operation_items ui ON ui.operation_id = u.id
                       WHERE u.related_id = o.id AND u.kind = 'undo' AND ui.image_id = m.image_id
                       AND ui.state = 'complete'
                   )
               ) ORDER BY o.id DESC LIMIT 1""", kinds
        ).fetchone()
        if move is None:
            raise ValueError("No hay operaciones reversibles pendientes." if include_recycle
                             else "No hay movimientos registrados para deshacer.")
        records = self.conn.execute(
            """SELECT m.* FROM file_operation_items m WHERE operation_id = ? AND state = 'complete'
               AND NOT EXISTS (
                   SELECT 1 FROM file_operations u JOIN file_operation_items ui ON ui.operation_id = u.id
                   WHERE u.related_id = m.operation_id AND u.kind = 'undo' AND ui.image_id = m.image_id
                   AND ui.state = 'complete'
               ) ORDER BY image_id""", (move["id"],)
        ).fetchall()
        if move["kind"] == "recycle":
            steps = [self._restore_step(move["id"], past) for past in records]
            return replace(self._finalize_plan("undo", steps, move["id"]), restore=True)

        steps = []
        for past in records:
            row = self._image(past["image_id"])
            old = route_for_operation(self.conn, move["id"], Path(past["origin"]))
            current = Path(past["destination"])
            if row is not None and path_key(Path(row["path"])) != path_key(current):
                current = route_for_operation(self.conn, move["id"], current)
            if row is None or row["sha256"] != past["digest"] or path_key(Path(row["path"])) != path_key(current):
                steps.append(FileStep(past["image_id"], current, old, None, None,
                                      "La imagen cambió desde el movimiento original."))
            else:
                steps.append(self._step(row, current, old))
        return self._finalize_plan("undo", steps, move["id"])

    def _restore_step(self, operation, past):
        image_id, digest = past["image_id"], past["digest"]
        destination = route_for_operation(self.conn, operation, Path(past["origin"]))
        receipt = self.conn.execute(
            "SELECT trash_path FROM file_recycle_receipts WHERE operation_id=? AND image_id=?",
            (operation, image_id),
        ).fetchone()
        if not receipt:
            return FileStep(image_id, Path(past["origin"]), destination, digest, None,
                            "El envío no tiene una referencia verificable en la Papelera.")
        origin = Path(receipt[0])
        try:
            identity = tuple(json.loads(past["identity"]))
            step = FileStep(image_id, origin, destination, digest, identity)
            return replace(step, identity=self._check_restore(step, full_identity=False))
        except (ValueError, OSError, TypeError) as error:
            return FileStep(image_id, origin, destination, digest, None, str(error))

    def _check_restore(self, step, *, full_identity=True):
        row = self._image(step.image_id)
        if (row is None or row["present"] or row["location_detached"] or row["sha256"] != step.digest
                or path_key(Path(row["path"])) != path_key(step.destination)):
            raise ValueError("La ruta o la imagen registrada cambió desde el envío a la Papelera.")
        if not _trash_path(step.origin) or step.origin.drive.casefold() != step.destination.drive.casefold():
            raise ValueError("La Papelera no proporcionó una ruta segura en la misma unidad.")
        if (location := membership(self.conn, step.destination)) is not None:
            require_online(location)
        move_destination(step.destination.parent, self.excluded)
        if _exists(step.destination):
            raise FileExistsError("La ruta original ya está ocupada. Se conservaron ambos archivos.")
        try:
            actual = signature(quick_record(step.origin))
        except FileNotFoundError as error:
            raise FileNotFoundError("La imagen ya no está en la Papelera.") from error
        expected = step.identity
        if (not expected or expected[-1] in (None, "", "0")
                or actual[-2:] != expected[-2:] or (full_identity and actual != expected)):
            raise ValueError("La identidad del archivo en la Papelera no coincide con la registrada.")
        return actual

    def _finalize_plan(self, kind, steps, related=None):
        destinations = Counter(path_key(s.destination) for s in steps if not s.problem and s.destination)
        steps = tuple(
            replace(step, problem="Varias imágenes seleccionadas tienen el mismo nombre de destino.")
            if step.destination and not step.problem and destinations[path_key(step.destination)] > 1
            else step for step in steps
        )
        outside = any(
            step.destination and not step.problem and not any(within(step.destination, root) for root in self.roots)
            for step in steps
        )
        return FilePlan(kind, steps, outside, related)

    def _step(self, row, origin, destination, *, allow_missing=False):
        step = FileStep(row["id"], origin, destination, row["sha256"],
                        tuple(row[field] for field in IDENTITY_FIELDS))
        try:
            self._check(step, row, allow_missing=allow_missing)
        except (ValueError, OSError) as error:
            return FileStep(step.image_id, origin, destination, step.digest, step.identity, str(error))
        return step

    def _check(self, step, row, *, allow_missing=False):
        if row is None or not row["present"] or not step.digest or row["sha256"] != step.digest:
            raise ValueError("La imagen dejó de estar disponible en el catálogo.")
        if row["location_detached"]:
            raise ValueError("El archivo está desvinculado del catálogo activo.")
        if path_key(Path(row["path"])) != path_key(step.origin) or within(step.origin, self.excluded):
            raise ValueError("La ruta de origen ya no coincide con el catálogo.")
        if location := membership(self.conn, step.origin):
            require_online(location)
        require_plain_directory(step.origin.parent)
        if signature(quick_record(step.origin)) != step.identity:
            raise ValueError("El archivo cambió desde el último escaneo. Vuelve a escanearlo.")
        if step.destination is not None:
            if location := membership(self.conn, step.destination):
                require_online(location, allow_create=allow_missing)
            if allow_missing:
                _validate_target_directory(step.destination.parent)
            else:
                move_destination(step.destination.parent, self.excluded)
            target_key = path_key(step.destination)
            if target_key == path_key(step.origin):
                raise ValueError("El archivo ya se encuentra en la carpeta de destino.")
            if _exists(step.destination):
                raise FileExistsError("Ya existe un archivo o carpeta con ese nombre en el destino.")
            if self.conn.execute("SELECT 1 FROM images WHERE path_key = ?", (target_key,)).fetchone():
                raise FileExistsError("El catálogo conserva otra imagen en esa ruta de destino.")

    def run(self, plan: FilePlan, outside_confirmed: bool, cancelled, progress=lambda *_: None,
            *, checkpoint=lambda: None, report_files=None) -> FileResult:
        if plan.outside and not outside_confirmed:
            raise ValueError("Confirma expresamente el destino fuera de las raíces seleccionadas.")
        if not plan.eligible and plan.kind != "recycle":
            raise ValueError("La vista previa no contiene imágenes que se puedan procesar.")
        if plan.real_location_id is not None:
            target = destination_location(self.conn, REAL_LIFE)
            if target is None or target.id != plan.real_location_id or any(
                step.destination.parent != target.path for step in plan.steps if step.destination is not None
            ):
                raise ValueError("El destino de Vida real cambió desde la vista previa.")
            require_online(target)
            ids = tuple(step.image_id for step in plan.steps if not step.problem)
            if set(ids) != visible_selection(self.conn, ids, "source", image_types=(REAL_LIFE,)):
                raise ValueError("Cambió el tipo o la ubicación de una foto desde la vista previa.")
        if plan.organization_root:
            target = configured_destination(self.conn)
            if target is not None and path_key(plan.organization_root) != path_key(target):
                raise ValueError("La carpeta de destino cambió desde la vista previa.")
            if location := membership(self.conn, plan.organization_root / "_"):
                if location.role == "destination" and path_key(location.path) != path_key(plan.organization_root):
                    raise ValueError("La carpeta de destino cambió desde la vista previa.")
                require_online(location, allow_create=True)
            organization_root(plan.organization_root, self.excluded)
        job = self._start(plan)

        states = Counter()

        def report():
            report_files(FileProgress(states["complete"], total, states["failed"] + states["attention"],
                                      states["skipped"]))

        status = "complete"
        try:
            if report_files is not None:
                states.update(dict(self.conn.execute(
                    "SELECT state,count(*) FROM file_operation_items WHERE operation_id=? GROUP BY state", (job,),
                )))
                total = states.total()
                report()
            for index, step in enumerate(plan.steps, 1):
                if cancelled():
                    status = "cancelled"
                    break
                checkpoint()
                if not step.problem:
                    if plan.restore:
                        self._restore(job, step)
                    else:
                        self._perform(job, step, plan.organization_root)
                    if report_files is not None:
                        state = self.conn.execute(
                            "SELECT state FROM file_operation_items WHERE operation_id=? AND image_id=?",
                            (job, step.image_id),
                        ).fetchone()[0]
                        states[state] += 1
                        report()
                progress(index, len(plan.steps))
        except ScanCancelled:
            status = "cancelled"
        except Exception:
            self._finish(job, "interrupted")
            raise
        self._finish(job, status)
        rows = self.conn.execute(
            "SELECT * FROM file_operation_items WHERE operation_id = ? ORDER BY image_id", (job,)
        ).fetchall()
        return FileResult(job, status, tuple(rows))

    def _start(self, plan):
        if plan.resume_id is not None:
            with self.conn:
                changed = self.conn.execute(
                    """UPDATE file_operations SET state='running',finished_at=NULL
                       WHERE id=? AND state IN ('cancelled','interrupted')""", (plan.resume_id,),
                ).rowcount
                if changed != 1:
                    raise ValueError("La operación cambió antes de reanudar.")
            for start in range(0, len(plan.steps), JOURNAL_BATCH):
                with self.conn:
                    for step in plan.steps[start:start + JOURNAL_BATCH]:
                        if step.problem:
                            self._set_item(plan.resume_id, step.image_id, "skipped", step.problem)
            return plan.resume_id
        with self.conn:
            job = self.conn.execute(
                """INSERT INTO file_operations(kind, related_id, state, verified_copy_required)
                   VALUES (?,?,'running',1)""",
                (plan.kind, plan.related_id),
            ).lastrowid
            self.conn.execute("INSERT INTO file_operation_preparations VALUES (?)", (job,))
            if plan.organization_root:
                self.conn.execute("INSERT INTO organization_jobs VALUES (?,?)", (job, str(plan.organization_root)))
            if plan.real_location_id is not None:
                self.conn.execute("INSERT INTO file_real_destinations VALUES (?,?)", (job, plan.real_location_id))
        try:
            for start in range(0, len(plan.steps), JOURNAL_BATCH):
                with self.conn:
                    self.conn.executemany(
                        "INSERT INTO file_operation_items VALUES (?,?,?,?,?,?,?,?)",
                        ((job, step.image_id, str(step.origin), str(step.destination) if step.destination else None,
                          step.digest, json.dumps(step.identity), "skipped" if step.problem else "planned", step.problem)
                         for step in plan.steps[start:start + JOURNAL_BATCH]),
                    )
            with self.conn:
                self.conn.execute("DELETE FROM file_operation_preparations WHERE operation_id=?", (job,))
        except Exception:
            self._discard_preparation(job)
            raise
        return job

    def _discard_preparation(self, job):
        # No files can change before the full confirmed plan has been journaled.
        while True:
            with self.conn:
                removed = self.conn.execute(
                    """DELETE FROM file_operation_items WHERE operation_id=? AND image_id IN (
                       SELECT image_id FROM file_operation_items WHERE operation_id=? LIMIT ?)""",
                    (job, job, JOURNAL_BATCH),
                ).rowcount
            if not removed:
                break
        with self.conn:
            self.conn.execute("DELETE FROM organization_jobs WHERE operation_id=?", (job,))
            self.conn.execute("DELETE FROM file_operations WHERE id=?", (job,))

    def _perform(self, job, step, root=None):
        started = False
        try:
            if root and (not step.destination or path_key(step.destination.parent.parent) != path_key(root)):
                raise ValueError("El destino está fuera de la carpeta raíz confirmada.")
            self._check(step, self._image(step.image_id), allow_missing=bool(root))
            self._mark(job, step.image_id, "working")
            started = True
            if step.destination is None:
                trash = recycle(step.origin)
                if _exists(step.origin):
                    raise OSError("Windows no confirmó que la imagen saliera de su carpeta.")
                with self.conn:
                    self._mark_absent(step)
                    self._set_item(job, step.image_id, "complete")
                    if trash and _trash_path(Path(trash)) and step.identity[-1] not in (None, "", "0"):
                        self.conn.execute("INSERT INTO file_recycle_receipts VALUES (?,?,?)",
                                          (job, step.image_id, trash))
            else:
                if root:
                    _create_target_directory(step.destination.parent)
                    location = membership(self.conn, step.destination)
                    if location and location.create_on_move:
                        refresh_status(self.conn)
                record = self._move(job, step)
                self._complete_move(job, step, record)
        except (OSError, ValueError, sqlite3.Error) as error:
            if not started:
                self._mark(job, step.image_id, "failed", str(error))
                return
            self._recover_item(job, step, str(error))

    def _restore(self, job, step):
        started = False
        try:
            self._check_restore(step)
            with open_original(step.origin, locked=True, allow_delete=True) as (file, record):
                if signature(record) != step.identity or content_digest(file, lambda: None, record.size) != step.digest:
                    raise ValueError("El archivo de la Papelera cambió. Se dejó en su lugar.")
                self._mark(job, step.image_id, "working")
                started = True
                rename_locked(file.fileno(), native_path(step.destination))
            self._complete_restore(job, step)
        except (OSError, ValueError, sqlite3.Error) as error:
            if started:
                self._recover_restore(job, step, str(error))
            else:
                self._mark(job, step.image_id, "failed", str(error))

    def _complete_restore(self, job, step):
        record = self._verify(step.destination, step.digest)
        if (record.device, record.inode) != step.identity[-2:]:
            raise ValueError("La identidad del archivo restaurado no coincide.")
        with self.conn:
            changed = self.conn.execute(
                """UPDATE images SET present=1,size=?,modified_ns=?,created_ns=?,changed_ns=?,device=?,inode=?
                   WHERE id=? AND path_key=? AND sha256=? AND location_detached=0""",
                (*signature(record), step.image_id, path_key(step.destination), step.digest),
            ).rowcount
            if changed != 1:
                raise ValueError("El catálogo cambió durante la restauración.")
            self._set_item(job, step.image_id, "complete")

    def _recover_restore(self, job, step, problem):
        try:
            if _exists(step.origin):
                self._mark(job, step.image_id, "failed", problem)
                return
            self._complete_restore(job, step)
        except (OSError, ValueError, sqlite3.Error) as error:
            self._mark(job, step.image_id, "attention", f"{problem} {error}")

    def _move(self, job, step):
        verified = None
        try:
            rename_unique(step.origin, step.destination)
        except OSError as error:
            if getattr(error, "winerror", None) != 17:
                raise
            verified = self._copy_then_remove(job, step)
        if _exists(step.origin):
            raise OSError("El origen aún existe. Se conservaron los archivos disponibles.")
        return verified

    def _copy_then_remove(self, job, step):
        temporary = None
        try:
            with open_original(step.origin, locked=True, allow_delete=True) as (source, record):
                if signature(record) != step.identity:
                    raise ValueError("El origen cambió antes de copiarlo.")
                info = os.fstat(source.fileno())
                require_plain_directory(step.destination.parent)
                with NamedTemporaryFile(
                    dir=native_path(step.destination.parent), prefix=".animelibrary-", suffix=".tmp", delete=False,
                ) as stream:
                    temporary = step.destination.parent / Path(stream.name).name
                    shutil.copyfileobj(source, stream, length=1024 * 1024)
                    stream.flush()
                    os.fsync(stream.fileno())
                    copy_file_times(stream.fileno(), record.created_ns, info.st_atime_ns, record.modified_ns)
                verified = self._verify(temporary, step.digest)
                if verified.size != record.size:
                    raise ValueError("El tamaño de la copia no coincide con el original.")
                require_plain_directory(step.destination.parent)
                rename_unique(temporary, step.destination)
                temporary = None
                with open_original(step.destination, locked=True) as (destination, published):
                    if ((published.device, published.inode, published.size, published.modified_ns) !=
                            (verified.device, verified.inode, verified.size, verified.modified_ns)):
                        raise ValueError("La copia cambió antes de registrar el movimiento.")
                    if content_digest(destination, lambda: None, published.size) != step.digest:
                        raise ValueError("La huella del destino publicado no coincide con la registrada.")
                    with self.conn:
                        self.conn.execute(
                            "INSERT INTO file_move_copies VALUES (?,?,?)",
                            (job, step.image_id, json.dumps(signature(published))),
                        )
                    delete_locked(source.fileno())
                    return published
        finally:
            if temporary is not None:
                require_plain_directory(temporary.parent)
                os.unlink(native_path(temporary))

    @staticmethod
    def _verify(path, digest):
        require_plain_directory(path.parent)
        with open_original(path) as (file, record):
            if content_digest(file, lambda: None, record.size) != digest:
                raise ValueError("La huella del archivo de destino no coincide con la registrada.")
        if signature(quick_record(path)) != signature(record):
            raise ValueError("El archivo cambió durante la verificación.")
        return record

    def _complete_move(self, job, step, verified=None):
        record = self._verify(step.destination, step.digest) if verified is None else quick_record(step.destination)
        if verified is not None and signature(record) != signature(verified):
            raise ValueError("La copia cambió después del movimiento.")
        copy = self.conn.execute(
            "SELECT destination_identity FROM file_move_copies WHERE operation_id=? AND image_id=?",
            (job, step.image_id),
        ).fetchone()
        if copy:
            if signature(record) != tuple(json.loads(copy[0])):
                raise ValueError("La identidad del destino cambió después de registrar la copia.")
        elif (record.device, record.inode) != step.identity[-2:]:
            legacy = not self.conn.execute(
                "SELECT verified_copy_required FROM file_operations WHERE id=?", (job,),
            ).fetchone()[0]
            if not legacy or record.device == step.identity[-2]:
                raise ValueError("La identidad de destino no coincide con la del origen registrado.")
        with self.conn:
            changed = self.conn.execute(
                """UPDATE images SET path_key=?, path=?, directory=?, name=?,
                   size=?, modified_ns=?, created_ns=?, changed_ns=?, device=?, inode=?
                   WHERE id=? AND path_key=? AND sha256=?""",
                (path_key(step.destination), str(step.destination), str(step.destination.parent),
                 step.destination.name, *signature(record), step.image_id, path_key(step.origin), step.digest),
            ).rowcount
            if changed != 1:
                raise ValueError("El catálogo cambió durante el movimiento.")
            self._set_item(job, step.image_id, "complete")
            self.conn.execute(
                """UPDATE organization_review SET approved=0 WHERE image_id=? AND digest=?
                   AND EXISTS (SELECT 1 FROM organization_jobs WHERE operation_id=?)""",
                (step.image_id, step.digest, job),
            )

    def _mark_absent(self, step):
        self.conn.execute(
            "UPDATE images SET present=0 WHERE id=? AND path_key=? AND sha256=?",
            (step.image_id, path_key(step.origin), step.digest),
        )

    def _recover_item(self, job, step, problem, *, recovering=False):
        if step.destination is None:
            # An interrupted recycle with a missing source is not proof of Shell success.
            try:
                source_exists = _exists(step.origin)
            except OSError:
                source_exists = False
            self._mark(job, step.image_id, "failed" if source_exists else "attention", problem)
            return

        source_exists = None
        try:
            source_exists = _exists(step.origin)
            target_exists = step.destination is not None and _exists(step.destination)
            if source_exists:
                if recovering and not target_exists and step.destination and self.conn.execute(
                    "SELECT 1 FROM file_operations WHERE id=? AND kind='move'", (job,),
                ).fetchone() and signature(quick_record(step.origin)) == step.identity:
                    self._mark(job, step.image_id, "planned")
                    return
                detail = "El origen y el destino existen; ambos se conservaron. " if target_exists else ""
                self._mark(job, step.image_id, "failed", detail + problem)
            elif target_exists:
                self._complete_move(job, step)
            else:
                with self.conn:
                    self._mark_absent(step)
                    self._set_item(job, step.image_id, "attention",
                                   "El origen ya no está en su ruta. " + problem)
        except (OSError, ValueError, sqlite3.Error) as error:
            with self.conn:
                if source_exists is False:
                    self._mark_absent(step)
                self._set_item(job, step.image_id, "attention", problem + " " + str(error))

    def recover(self):
        affected = set()
        for row in self.conn.execute("SELECT operation_id FROM file_operation_preparations").fetchall():
            self._discard_preparation(row[0])
        jobs = self.conn.execute(
            """SELECT o.id, (o.kind='undo' AND p.kind='recycle') AS restore
               FROM file_operations o LEFT JOIN file_operations p ON p.id=o.related_id
               WHERE o.state IN ('running','interrupted')"""
        ).fetchall()
        for job in jobs:
            rows = self.conn.execute(
                "SELECT * FROM file_operation_items WHERE operation_id = ? AND state = 'working'",
                (job["id"],),
            ).fetchall()
            for row in rows:
                step = _item_step(row)
                if job["restore"]:
                    self._recover_restore(job["id"], step, "La restauración se interrumpió.")
                else:
                    self._recover_item(job["id"], step, "La operación se interrumpió.", recovering=True)
                if step.destination is not None:
                    affected.add(step.image_id)
            if rows or self.conn.execute(
                "SELECT 1 FROM file_operations WHERE id=? AND state='running'", (job["id"],)
            ).fetchone():
                self._finish(job["id"], "interrupted")
        return affected

    def _set_item(self, job, image_id, state, detail=None):
        self.conn.execute(
            "UPDATE file_operation_items SET state=?, detail=? WHERE operation_id=? AND image_id=?",
            (state, detail, job, image_id),
        )

    def _mark(self, job, image_id, state, detail=None):
        with self.conn:
            self._set_item(job, image_id, state, detail)

    def _finish(self, job, status):
        while True:
            with self.conn:
                skipped = self.conn.execute(
                    """UPDATE file_operation_items SET state='skipped', detail='Operación detenida antes de este archivo.'
                       WHERE operation_id=? AND image_id IN (
                           SELECT image_id FROM file_operation_items WHERE operation_id=? AND state='planned'
                           AND NOT EXISTS (SELECT 1 FROM file_operations WHERE id=? AND kind='move') LIMIT ?)""",
                    (job, job, job, JOURNAL_BATCH),
                ).rowcount
            if not skipped:
                break
        with self.conn:
            self.conn.execute(
                "UPDATE file_operations SET state=?,finished_at=CURRENT_TIMESTAMP WHERE id=?", (status, job)
            )
