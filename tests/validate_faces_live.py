"""CPU validation with pinned models and an explicit manifest of authorized test images."""
import argparse
import ctypes
import hashlib
import json
import shutil
import sys
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory

from PIL import Image

from animelibrary.config import PROJECT_ROOT, AppPaths
from animelibrary.database import Catalog, connect, initialize
from animelibrary.face_engine import decode_embedding, similarity
from animelibrary.face_jobs import analyze_selection
from animelibrary.face_models import MODEL
from animelibrary.face_review import confirm_faces
from animelibrary.face_store import eligible_targets, faces_for_image, pending_targets, people_for_images
from animelibrary.files import open_original, require_plain_directory
from animelibrary.indexer import Indexer, ScanControl
from animelibrary.library import Query, page
from animelibrary.locations import configure
from animelibrary.organization import filtered_ids


SCENARIOS = {"frontal", "angulo", "iluminacion", "cosplay", "grupo", "sin_clasificar", "otra"}


def offline(event, _args):
    if event in ("socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyname_ex",
                 "socket.gethostbyaddr", "socket.getnameinfo", "socket.sendto"):
        raise RuntimeError("Acceso de red bloqueado durante la prueba facial.")


def memory_mib():
    if sys.platform != "win32":
        return {}

    class Counters(ctypes.Structure):
        _fields_ = [("size", ctypes.c_ulong), ("faults", ctypes.c_ulong)] + [
            (name, ctypes.c_size_t) for name in (
                "peak_working", "working", "peak_paged", "paged", "peak_nonpaged",
                "nonpaged", "pagefile", "peak_pagefile",
            )
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    process = ctypes.WinDLL("psapi", use_last_error=True)
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    read = process.GetProcessMemoryInfo
    read.argtypes = ctypes.c_void_p, ctypes.POINTER(Counters), ctypes.c_ulong
    read.restype = ctypes.c_int
    counters = Counters()
    counters.size = ctypes.sizeof(counters)
    if not read(kernel.GetCurrentProcess(), ctypes.byref(counters), counters.size):
        raise ctypes.WinError(ctypes.get_last_error())
    return {"rss_mib": round(counters.working / 2**20, 1),
            "peak_rss_mib": round(counters.peak_working / 2**20, 1)}


def manifest_cases(path):
    if path is None:
        return ()
    manifest = json.loads(path.read_text(encoding="utf-8"))
    references = manifest["references"]
    probes = manifest["probes"]
    cases = []
    if not isinstance(references, dict) or not isinstance(probes, list):
        raise ValueError("Usa referencias por alias y una lista de pruebas.")
    for person, files in references.items():
        if not isinstance(files, list) or len(files) != 2 or not person.strip():
            raise ValueError("Indica dos fotografías de referencia distintas por alias.")
        for file in files:
            cases.append({"file": file, "reference": person, "faces": 1, "expected": ()})
    for item in probes:
        expected = item["expected"]
        count = item["faces"]
        if (not isinstance(expected, list) or type(count) is not int
                or any(person not in references for person in expected)
                or not len(expected) == len(set(expected)) <= count <= 20
                or item.get("type", "unclassified") not in ("real_life", "unclassified")
                or item.get("scenario", "otra") not in SCENARIOS):
            raise ValueError("Cada prueba debe declarar su tipo, sus rostros y los alias esperados.")
        cases.append({**item, "expected": tuple(expected)})
    if not 1 <= len(cases) <= 24:
        raise ValueError("Limita la validación a 24 fotografías autorizadas.")
    used = set()
    for item in cases:
        file = Path(item["file"])
        if file.name != str(file) or not file.suffix or file in used:
            raise ValueError("Usa nombres simples de archivo distintos junto al manifiesto.")
        used.add(file)
        item["file"] = path.parent / file
    return tuple(cases)


def stage_images(cases, roots):
    copies = {}
    digests = set()
    for index, case in enumerate(cases):
        file = case["file"]
        target = roots[index % 2] / f"{index:03d}{file.suffix.lower()}"
        with open_original(file, locked=True) as (incoming, record), target.open("xb") as outgoing:
            if not 1 <= record.size <= 50 * 1024**2:
                raise ValueError("El tamaño de una fotografía de prueba excede el límite.")
            digest = hashlib.file_digest(incoming, "sha256").hexdigest()
            incoming.seek(0)
            shutil.copyfileobj(incoming, outgoing)
        if digest in digests:
            raise ValueError("Hay una copia exacta. Usa fotos distintas también para las pruebas posteriores.")
        digests.add(digest)
        copies[target] = (case, digest)
    return copies


def run_job(conn, paths, ids, *, interrupt=False):
    control = ScanControl()

    def report(progress):
        if interrupt and progress.analyzed:
            control.cancel()

    messages = []
    result = analyze_selection(conn, paths, eligible_targets(conn, ids), control, report, messages.append)
    if result.errors:
        # Staged paths contain anonymous fixture indices only.
        raise RuntimeError("\n".join(messages))
    return result


def summarize(conn, paths, copies):
    rows = conn.execute("SELECT id,path FROM images ORDER BY id").fetchall()
    entries = {row["id"]: copies[Path(row["path"])][0] for row in rows}
    with conn:
        for identifier, case in entries.items():
            if case.get("type") == "real_life":
                conn.execute("UPDATE images SET image_type='real_life',image_type_source='manual' WHERE id=?",
                             (identifier,))
    references = [identifier for identifier, item in entries.items() if item.get("reference")]
    probes = [identifier for identifier in entries if identifier not in references]
    stats = {"input_images": len(entries)}
    if references:
        stats["reference_batch_s"] = round(run_job(conn, paths, references).elapsed, 3)
    samples, group_labels, people = defaultdict(list), defaultdict(set), {}
    for identifier in references:
        faces = faces_for_image(conn, identifier)
        if len(faces) == 1:
            face = faces[0]
            label = entries[identifier]["reference"]
            samples[label].append(face)
            if face["group_id"] is not None:
                group_labels[face["group_id"]].add(label)
    scores = {"same": [], "different": []}
    annotated = [(label, item) for label, found in samples.items() for item in found]
    for index, (label, face) in enumerate(annotated):
        for other, different in annotated[index + 1:]:
            kind = "same" if label == other else "different"
            scores[kind].append(similarity(decode_embedding(face["embedding"]), decode_embedding(different["embedding"])))
    stats["cosine"] = {kind: {"pairs": len(values), "min": round(min(values), 3), "max": round(max(values), 3)}
                       for kind, values in scores.items() if values}
    stats["mixed_proposed_groups"] = sum(len(labels) > 1 for labels in group_labels.values())
    stats["split_reference_pairs"] = sum(
        len(items) == 2 and (items[0]["group_id"] is None or items[0]["group_id"] != items[1]["group_id"])
        for items in samples.values()
    )
    for label, items in samples.items():
        if len(items) == 2:
            people[label] = confirm_faces(conn, tuple(item["id"] for item in items), name=label)
    stats["people_with_two_references"] = len(people)

    if len(probes) > 1:
        first = run_job(conn, paths, probes, interrupt=True)
        assert first.status == "cancelled" and first.analyzed == 1
    with closing(connect(paths.database)) as reopened:
        batch = run_job(reopened, paths, probes)
        stats["probe_batch_s"] = round(batch.elapsed, 3)
        stats["resumed_cached_images"] = batch.cached
        assert batch.analyzed + batch.cached == len(probes)
        assert run_job(reopened, paths, probes).cached == len(probes)
        visible = people_for_images(reopened, probes)
        totals = Counter()
        scenarios = defaultdict(Counter)
        for identifier, case in entries.items():
            accounts = Counter()
            faces = faces_for_image(reopened, identifier)
            for face in faces:
                vector = decode_embedding(face["embedding"])
                assert len(vector) == 128 and abs(sum(value * value for value in vector) - 1) < 0.001
            expected = case["faces"]
            accounts["expected_faces"] += expected
            accounts["detected_faces"] += len(faces)
            accounts["count_shortfall"] += max(0, expected - len(faces))
            accounts["count_excess"] += max(0, len(faces) - expected)
            if not case.get("reference"):
                wanted = set(case["expected"])
                found = {name for _, name in visible.get(identifier, ())}
                accounts["correct_auto_names"] = len(wanted & found)
                accounts["wrong_auto_names"] = len(found - wanted)
                accounts["expected_names_not_automatic"] = len(wanted - found)
                scenarios[case.get("scenario", "otra")].update(accounts)
            totals.update(accounts)
        totals["review_faces"] = reopened.execute("SELECT count(*) FROM face_matches WHERE state='review'").fetchone()[0]
        stats["counts"] = dict(totals)
        stats["scenarios"] = {scenario: dict(values) for scenario, values in scenarios.items()}
        for person in people.values():
            library = {entry.id for entry in page(reopened, Query(location="destination", person_id=person), 0).rows}
            organization = set(filtered_ids(reopened, person_id=person))
            indexed = {row[0] for row in reopened.execute(
                "SELECT image_id FROM face_visible_people WHERE person_id=?", (person,),
            )}
            assert library | organization == indexed
        data = reopened.execute("SELECT detection_ms,extraction_ms,comparison_ms,elapsed_ms FROM face_runs").fetchall()
        stats["timing_ms"] = {key: {"median": round(median(row[key] for row in data), 2),
                                   "max": round(max(row[key] for row in data), 2)}
                              for key in ("detection_ms", "extraction_ms", "comparison_ms", "elapsed_ms")}
        assert not reopened.execute("PRAGMA foreign_key_check").fetchall()
    return stats


def validate(cases):
    installed = AppPaths(PROJECT_ROOT)
    before = memory_mib()
    working = PROJECT_ROOT / "temp"
    working.mkdir(exist_ok=True)
    require_plain_directory(working)
    with TemporaryDirectory(dir=working, prefix="validacion-rostros-") as directory:
        paths = AppPaths(Path(directory))
        paths.prepare()
        # The application loads weights from the installed model directory and keeps the test catalog separate.
        paths.models = installed.models
        roots = tuple(paths.project_root / name for name in ("origen", "destino"))
        for root in roots:
            root.mkdir()
        if cases:
            copies = stage_images(cases, roots)
        else:
            target = roots[0] / "000.png"
            with Image.new("RGB", (320, 320), "#b0bdc7") as image:
                image.save(target)
            copies = {target: ({"faces": 0, "expected": ()}, hashlib.sha256(target.read_bytes()).hexdigest())}
        initialize(paths.database)
        with closing(connect(paths.database)) as conn:
            for role, root in zip(("source", "destination"), roots, strict=True):
                configure(conn, role, root, paths.data)
            Indexer(Catalog(conn), paths.data, ScanControl()).run(roots)
            stats = summarize(conn, paths, copies)
            assert not pending_targets(conn, MODEL, 24)
        for file, (case, digest) in copies.items():
            assert hashlib.sha256(file.read_bytes()).hexdigest() == digest
            if "file" in case:
                with open_original(case["file"], locked=True) as (stream, _):
                    assert hashlib.file_digest(stream, "sha256").hexdigest() == digest
    stats["memory_before"] = before
    stats["memory_after"] = memory_mib()
    stats["fixture"] = "authorized_manifest" if cases else "synthetic_no_faces"
    return stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path)
    args = parser.parse_args()
    sys.addaudithook(offline)
    print(json.dumps(validate(manifest_cases(args.manifest)), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
