"""Compare Myboru indexers on the same synthetic, temporary BMP fixture."""
import argparse
import ctypes
import json
import os
import shutil
import subprocess
import sys
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from zipfile import ZipFile

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]


def peak_mib():
    if os.name != "nt":
        import resource

        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 ** (2 if sys.platform == "darwin" else 1))

    class Counters(ctypes.Structure):
        _fields_ = [("size", ctypes.c_ulong), ("faults", ctypes.c_ulong)] + [
            (field, ctypes.c_size_t) for field in (
                "peak", "working", "peak_paged", "paged", "peak_nonpaged", "nonpaged", "pagefile", "peak_pagefile",
            )
        ]

    counters = Counters()
    counters.size = ctypes.sizeof(counters)
    current = ctypes.windll.kernel32.GetCurrentProcess
    current.restype = ctypes.c_void_p
    get = ctypes.windll.psapi.GetProcessMemoryInfo
    get.argtypes = [ctypes.c_void_p, ctypes.POINTER(Counters), ctypes.c_ulong]
    if not get(current(), ctypes.byref(counters), counters.size):
        raise OSError("No se pudo medir la memoria máxima del proceso.")
    return round(counters.peak / 1024 ** 2, 2)


def fixture(root, count):
    for index in range(count):
        folder = root / f"{index % 32:02}"
        folder.mkdir(exist_ok=True)
        with Image.new("RGB", (146, 146), (index % 214, 50, 130)) as image:
            image.save(folder / f"{index:05}.bmp")


def worker(code, run, fixture_root):
    sys.path.insert(0, str(code))
    from animelibrary.config import AppPaths
    from animelibrary.database import Catalog, connect, initialize
    from animelibrary.indexer import Indexer, ScanControl
    from animelibrary.locations import configure

    input_dir = run / "origen"
    run.mkdir(parents=True)
    shutil.copytree(fixture_root, input_dir)
    paths = AppPaths(run)
    paths.prepare()
    initialize(paths.database)
    stop = ScanControl()

    class CancelAfterFolders(Catalog):
        def finish_directory(self, scan_id, dir_id, failed):
            super().finish_directory(scan_id, dir_id, failed)
            if self.progress(scan_id).visited == 5:
                stop.cancel()

    def scan(catalog, *, resume=None, control=None):
        start = perf_counter()
        result = Indexer(catalog, paths.data, control or ScanControl()).run((input_dir,), resume_id=resume)
        data = {key: getattr(result, key) for key in ("status", "found", "indexed", "duplicates", "errors")}
        data["seconds"] = round(perf_counter() - start, 4)
        if getattr(result, "metrics", None) is not None:
            data["metrics"] = asdict(result.metrics)
        return result.id, data

    with closing(connect(paths.database)) as conn:
        configure(conn, "source", input_dir, paths.data)
        catalog = Catalog(conn)
        _, first = scan(catalog)
        _, cached = scan(catalog)
        for index, file in enumerate(sorted(input_dir.rglob("*.bmp"))[:24]):
            with Image.new("RGB", (147, 146), (index, 80, 10)) as image:
                image.save(file)
        _, modified = scan(catalog)
        cancelled_id, cancelled = scan(CancelAfterFolders(conn), control=stop)
        _, resumed = scan(catalog, resume=cancelled_id)
        assert first["found"] == cached["found"] == modified["found"] == resumed["found"]
        assert modified["duplicates"] == resumed["duplicates"]
        assert cancelled["status"] == "cancelled" and resumed["status"] == "complete"
    print(json.dumps({"first": first, "cached": cached, "modified": modified,
                      "cancelled": cancelled, "resumed": resumed, "peak_mib": peak_mib()}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", default="75036df")
    parser.add_argument("--count", type=int, default=1200)
    parser.add_argument("--worker", nargs=3, type=Path)
    args = parser.parse_args()
    if args.worker:
        worker(*args.worker)
        return
    if args.count < 160:
        parser.error("--count debe ser al menos 160")
    temporary = ROOT / "temp"
    temporary.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=temporary, prefix="benchmark-indexer-") as folder:
        root = Path(folder)
        fixture_root = root / "muestra"
        fixture_root.mkdir()
        fixture(fixture_root, args.count)
        archive = root / "baseline.zip"
        subprocess.run(["git", "archive", "--format=zip", f"--output={archive}", args.baseline], cwd=ROOT, check=True)
        old = root / "baseline"
        with ZipFile(archive) as snapshot:
            snapshot.extractall(old)
        report = {"files": args.count, "bytes": sum(path.stat().st_size for path in fixture_root.rglob("*.bmp"))}
        for label, code in (("baseline", old), ("current", ROOT)):
            output = subprocess.check_output(
                [sys.executable, "-B", __file__, "--worker", str(code), str(root / label / "run"), str(fixture_root)],
                cwd=ROOT, text=True,
            )
            report[label] = json.loads(output)
        for scenario in ("first", "cached", "modified", "cancelled", "resumed"):
            for metric in ("status", "found", "indexed", "duplicates", "errors"):
                assert report["baseline"][scenario][metric] == report["current"][scenario][metric], (scenario, metric)
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
