"""User-drawn facial regions, with separate biometric and image associations."""
from dataclasses import dataclass
from math import ceil, floor, isfinite

from .ai_model import ModelUnavailable
from .duplicates import content_digest
from .face_engine import Face, overlapping_boxes
from .face_models import MODEL, open_engine
from .face_store import FaceTarget, _new_person, _person, _write, eligible_targets
from .files import open_original, quick_record, signature
from .model_registry import exclusive_inference
from .raster import reduced_image


@dataclass(frozen=True)
class RegionProbe:
    target: FaceTarget
    box: tuple[float, float, float, float]
    face: Face | None
    device: str = ""
    note: str = ""


def validate_box(box):
    box = tuple(box)
    if len(box) == 4 and all(map(isfinite, box)):
        x0, y0, x1, y1 = box
        if 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1:
            return box
    raise ValueError("Dibuja un rectángulo dentro de la fotografía.")


def probe(paths, target, box, prefer_cuda=False, *, factory=open_engine):
    box = validate_box(box)
    with open_original(target.path, locked=True) as (stream, record):
        if signature(record) != target.signature or content_digest(stream, lambda: None, record.size) != target.digest:
            raise OSError("La fotografía cambió. Vuelve a indexarla.")
        stream.seek(0)
        with reduced_image(stream, record.size, (1800, 1800), orient=True) as image:
            width, height = image.size
            x0, y0, x1, y1 = box
            bounds = floor(x0 * width), floor(y0 * height), ceil(x1 * width), ceil(y1 * height)
            left, top, right, bottom = bounds
            if min(right - left, bottom - top) < 8:
                raise ValueError("Dibuja una región más amplia alrededor del rostro.")
            with image.crop(bounds) as crop, crop.convert("RGB") as rgb:
                # A local crop can make a small or distant face visible at the unchanged detector threshold.
                scale = max(1, 320 / max(rgb.size))
                with rgb.resize(tuple(round(d * scale) for d in rgb.size)) as raster:
                    try:
                        with exclusive_inference():
                            engine = factory(paths, prefer_cuda)
                            faces = engine.analyze(raster)
                    except (ModelUnavailable, ValueError, RuntimeError) as error:
                        return RegionProbe(target, box, None, note=str(error))
                    except Exception as error:
                        # OpenCV raises cv2.error for an alignment or inference failure.
                        if type(error).__module__ != "cv2":
                            raise
                        return RegionProbe(target, box, None, note=str(error))
            if len(faces) != 1:
                return RegionProbe(target, box, None, note=(
                    "El recorte contiene varios rostros." if faces else "YuNet no detectó un rostro verificable en la región."
                ))
            face = faces[0]
            a, b, c, d = face.box
            w, h = right - left, bottom - top
            detected = ((left + a * w) / width, (top + b * h) / height,
                        (left + c * w) / width, (top + d * h) / height)
            pixels = min((c - a) * w, (d - b) * h)
            return RegionProbe(target, box, Face(detected, face.confidence, face.embedding, pixels), engine.device)


def regions(conn, image_id):
    return conn.execute(
        """SELECT r.*,p.name,f.group_id,coalesce(r.person_id,v.person_id) AS visible_person
           FROM current_face_regions r LEFT JOIN current_faces f ON f.id=r.face_id
           LEFT JOIN face_visible_people v ON v.face_id=f.id
           LEFT JOIN face_people p ON p.id=coalesce(r.person_id,v.person_id)
           WHERE r.image_id=? ORDER BY r.id DESC""", (image_id,),
    ).fetchall()


def region_state(conn, identifier):
    row = conn.execute("SELECT active,person_id FROM face_manual_regions WHERE id=?", (identifier,)).fetchone()
    return list(row) if row else None


def write_region(conn, identifier, state):
    conn.execute("UPDATE face_manual_regions SET active=?,person_id=? WHERE id=?", (*state, identifier))


def save_region(conn, result, *, person_id=None, name="", group_id=None, replaces=None):
    from .face_assignment import Assignment
    from .face_review import _change, _record

    target, box, face = result.target, validate_box(result.box), result.face
    with _write(conn):
        if eligible_targets(conn, (target.image_id,)) != (target,) or signature(quick_record(target.path)) != target.signature:
            raise ValueError("La fotografía cambió. Vuelve a abrirla antes de guardar.")
        changes = []
        existing = {row["id"]: row for row in regions(conn, target.image_id)}
        replaced = existing.get(replaces)
        if replaces is not None and replaced is None:
            raise ValueError("La región anterior cambió. Vuelve a abrir la fotografía.")
        if any(overlapping_boxes(box, tuple(row[key] for key in ("x0", "y0", "x1", "y1")))
               for identifier, row in existing.items() if identifier != replaces):
            raise ValueError("Ya hay una región manual en ese rostro. Puedes editarla en la lista.")
        detected = face.box if face is not None else box
        if any(overlapping_boxes(detected, tuple(row)) for row in conn.execute(
            "SELECT x0,y0,x1,y1 FROM current_faces WHERE image_id=? AND id IS NOT ?",
            (target.image_id, replaced["face_id"] if replaced else None),
        )):
            raise ValueError("Ya hay un rostro detectado en esa región. Usa Cambiar persona en la revisión.")
        if group_id is not None:
            if face is None or name or person_id is not None:
                raise ValueError("Un grupo requiere un rostro verificado.")
            _, person_id, model = Assignment(group_id=group_id).target(conn)
            if model != (MODEL.name, MODEL.version) or conn.execute(
                "SELECT 1 FROM current_faces WHERE image_id=? AND group_id=? AND id IS NOT ?",
                (target.image_id, group_id, replaced["face_id"] if replaced else None),
            ).fetchone():
                raise ValueError("El grupo usa otro modelo o ya tiene un rostro de esta fotografía.")
        elif person_id is not None:
            _person(conn, person_id)
        else:
            person_id = _new_person(conn, name)

        if replaced is not None:
            before = region_state(conn, replaces)
            after = [0, before[1]]
            write_region(conn, replaces, after)
            changes.append(["region", replaces, before, after])
        face_id = None
        if face is not None:
            run_model = MODEL.name + "/manual-region"
            key = (target.image_id, target.digest, run_model, MODEL.version)
            conn.execute(
                """INSERT OR IGNORE INTO face_runs(image_id,digest,model,model_version,device) VALUES (?,?,?,?,?)""",
                (*key, result.device),
            )
            run, = conn.execute(
                "SELECT id FROM face_runs WHERE image_id=? AND digest=? AND model=? AND model_version=?", key,
            ).fetchone()
            face_id = conn.execute(
                """INSERT INTO face_instances(run_id,ordinal,x0,y0,x1,y1,confidence,embedding,pixels)
                   VALUES (?,(SELECT coalesce(max(ordinal),-1)+1 FROM face_instances WHERE run_id=?),?,?,?,?,?,?,?)""",
                (run, run, *face.box, face.confidence, face.embedding, face.pixels),
            ).lastrowid
        image_person = person_id if face_id is None else None
        identifier = conn.execute(
            """INSERT INTO face_manual_regions(image_id,digest,x0,y0,x1,y1,face_id,person_id,active)
               VALUES (?,?,?,?,?,?,?,?,1)""", (target.image_id, target.digest, *box, face_id, image_person),
        ).lastrowid
        changes.append(["region", identifier, [0, image_person], [1, image_person]])
        if face_id is not None:
            _change(conn, changes, face_id, [person_id, group_id, None, [group_id] if person_id else None])
        _record(conn, "Editar región facial" if replaces else "Marcar rostro manualmente", changes)
        return identifier


def remove_region(conn, identifier):
    from .face_review import _record

    with _write(conn):
        if not conn.execute("SELECT 1 FROM current_face_regions WHERE id=?", (identifier,)).fetchone():
            raise ValueError("La región ya no está disponible.")
        before = region_state(conn, identifier)
        after = [0, before[1]]
        write_region(conn, identifier, after)
        _record(conn, "Retirar región facial", [["region", identifier, before, after]])


def change_region_person(conn, identifier, *, person_id=None, name=""):
    from .face_review import _record

    with _write(conn):
        if not conn.execute(
            "SELECT 1 FROM current_face_regions WHERE id=? AND person_id IS NOT NULL", (identifier,),
        ).fetchone():
            raise ValueError("La asociación de la fotografía ya no está disponible.")
        if person_id is None:
            person_id = _new_person(conn, name)
        else:
            _person(conn, person_id)
        before = region_state(conn, identifier)
        after = [1, person_id]
        if before != after:
            write_region(conn, identifier, after)
            _record(conn, "Cambiar persona de la fotografía", [["region", identifier, before, after]])
