"""Compare the two gallery panes with a large temporary catalog and a small BMP fixture."""
import argparse
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from threading import get_ident
from time import perf_counter, sleep
from zipfile import ZipFile

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]


def run_case(code, folder):
    sys.path.insert(0, str(code))
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PySide6.QtCore import QTimer, Qt
    from PySide6.QtWidgets import QApplication, QWidget

    from animelibrary.config import AppPaths
    from animelibrary.database import Catalog, UPSERT_IMAGE, connect, initialize
    from animelibrary.files import path_key, quick_record, signature
    from animelibrary.locations import configure
    from animelibrary.tag_store import ensure_tag
    from animelibrary.ui import MainWindow

    folder.mkdir()
    paths = AppPaths(folder)
    paths.prepare()
    initialize(paths.database)
    roots = tuple(folder / name for name in ("origen", "destino"))
    for root in roots:
        root.mkdir()
        with Image.new("RGB", (48, 36), "teal") as canvas:
            canvas.save(root / "0000.bmp")
    image = (roots[0] / "0000.bmp").read_bytes()
    digest = sha256(image).digest()

    with closing(connect(paths.database)) as conn:
        for role, root in zip(("source", "destination"), roots, strict=True):
            configure(conn, role, root, paths.data)
        scan = Catalog(conn).start(roots)
        with conn:
            conn.execute("UPDATE scans SET status='complete' WHERE id=?", (scan,))
            for root in roots:
                original = signature(quick_record(root / "0000.bmp"))
                for index in range(2200):
                    path = root / f"{index:04d}.bmp"
                    if 0 < index < 200:
                        path.write_bytes(image)
                    fields = signature(quick_record(path)) if index < 200 else original
                    conn.execute(UPSERT_IMAGE, (path_key(path), str(path), path.name, str(root), ".bmp",
                                               *fields, "BMP", 48, 36, digest, None, scan))
            exterior = ensure_tag(conn, "visual", "exterior")
            series = ensure_tag(conn, "anime", "naruto")
            tags = [exterior] + [ensure_tag(conn, "visual", f"temporal_{n:02}") for n in range(29)]
            conn.executemany("INSERT INTO image_tags VALUES (?,?,'manual',NULL)",
                             ((identifier, tag) for identifier in range(1, 4401) for tag in tags))
            conn.execute("UPDATE images SET image_type='digital_art'")
            conn.execute("INSERT OR IGNORE INTO anime_folders VALUES (?,?,?)", (series, "Naruto", "naruto"))
            candidates = json.dumps([["naruto", .7, False], ["bleach", .55, False]])
            conn.executemany(
                """INSERT INTO organization_review(image_id,digest,state,tag_id,candidates,crossover)
                   VALUES (?,?,?,?,?,0)""",
                ((i, digest, 1 if i % 2 else 0, series if i % 2 == 0 else None, candidates if i % 2 else "[]")
                 for i in range(1, 2201)),
            )

    counters = [0, 0]
    main_thread = get_ident()
    real_connect = sqlite3.connect

    def traced_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)

        def trace(statement):
            if statement.lstrip().upper().startswith(("SELECT", "WITH")):
                counters[get_ident() != main_thread] += 1

        conn.set_trace_callback(trace)
        return conn

    sqlite3.connect = traced_connect
    app = QApplication([])
    window = MainWindow(paths, None)
    window.resize(1180, 826)
    window.show()

    ticks = []
    timer = QTimer(interval=5, timerType=Qt.TimerType.PreciseTimer)
    timer.timeout.connect(lambda: ticks.append(perf_counter()))
    timer.start()

    def results(pane):
        return [pane.grid.item(row).data(Qt.ItemDataRole.UserRole) for row in range(pane.grid.count())]

    def entry(row):
        return getattr(row, "entry", row)

    def settle(condition=lambda: True, minimum=.12):
        start = perf_counter()
        while (perf_counter() - start < minimum or not condition()) and perf_counter() - start < 12:
            app.processEvents()
            sleep(.002)
        if not condition():
            raise RuntimeError("La acción no se asentó dentro del plazo del benchmark.")

    def ready(pane):
        return pane.grid.isEnabled() and len(results(pane)) >= 5

    def measure(dispatch, finished=lambda: True, visible=None):
        settle(minimum=.08)
        counters[:] = [0, 0]
        ticks.clear()
        start = perf_counter()
        dispatch()
        synchronous = perf_counter()
        end = label = None
        while perf_counter() - start < 12:
            now = perf_counter()
            if end is None and finished():
                end = now
            if label is None and visible is not None and visible():
                label = now
            if end is not None and (visible is None or label is not None):
                break
            app.processEvents()
            sleep(.002)
        if end is None or (visible is not None and label is None):
            raise RuntimeError("La acción de benchmark no produjo el resultado o las etiquetas esperadas.")
        settle(minimum=.26)
        samples = [start, *ticks, perf_counter()]
        return {
            "visible_ms": round(1000 * (end - start), 2),
            "labels_ms": round(1000 * (label - start), 2) if label is not None else None,
            "dispatch_ms": round(1000 * (synchronous - start), 2),
            "max_tick_gap_ms": round(1000 * max(b - a for a, b in zip(samples, samples[1:])), 2),
            "sql_ui": counters[0], "sql_workers": counters[1],
        }

    report = {}
    for name, pane, other in (("organizar", window.organization, roots[1]), ("biblioteca", window.library, roots[0])):
        window.tabs.setCurrentWidget(pane)
        settle(lambda: ready(pane))
        selections = []
        for row in range(10):
            settle(lambda: ready(pane))
            chosen = entry(pane.grid.item(row % 5).data(Qt.ItemDataRole.UserRole))
            selections.append(measure(lambda: pane.grid._select(pane.grid.item(row % 5), Qt.KeyboardModifier.NoModifier),
                                      lambda: chosen.id in pane.grid.selected,
                                      lambda: pane.label_bar._presentation[0] == (chosen.id, chosen.digest)))
        select = {key: median(result[key] for result in selections) for key in selections[0]}
        select["total_sql_ui"] = sum(result["sql_ui"] for result in selections)
        select["total_sql_workers"] = sum(result["sql_workers"] for result in selections)
        select["worst_dispatch_ms"] = max(result["dispatch_ms"] for result in selections)
        select["worst_tick_gap_ms"] = max(result["max_tick_gap_ms"] for result in selections)
        row = results(pane)[0]
        chosen = entry(row)
        open_item = lambda: pane._open(row) if name == "organizar" else pane._open_entry(chosen)
        opened = measure(open_item,
                         lambda: pane.viewer.entry is not None and pane.viewer.entry.id == chosen.id
                         and not pane.viewer.surface.picture.isNull(),
                         lambda: pane.viewer.label_bar._presentation[0] == (chosen.id, chosen.digest))
        pane._back()
        settle(lambda: ready(pane))
        update_filter = lambda: pane._set_content_tag("exterior") if name == "organizar" else pane.add_search_tag("exterior")
        previous = getattr(pane, "generation", getattr(pane, "_generation", 0))
        changed_filter = measure(update_filter, lambda: ready(pane)
                                 and getattr(pane, "generation", getattr(pane, "_generation", 0)) != previous)

        def update(recycled):
            identifier = entry(results(pane)[0]).id
            with closing(connect(paths.database)) as conn, conn:
                if recycled:
                    conn.execute("UPDATE images SET present=0 WHERE id=?", (identifier,))
                else:
                    path = other / f"movimiento-{identifier}.bmp"
                    path.write_bytes(image)
                    conn.execute("UPDATE images SET path=?,path_key=?,directory=?,name=? WHERE id=?",
                                 (str(path), path_key(path), str(other), path.name, identifier))
            return measure(lambda: window._files_changed({identifier}, recycled=recycled),
                           lambda: ready(pane) and all(entry(row).id != identifier for row in results(pane)))

        report[name] = dict(selection=select, viewer=opened, filter=changed_filter,
                            move=update(False), delete=update(True))
        if name == "organizar":
            toolbar = next(widget for widget in pane.findChildren(QWidget)
                           if widget.accessibleName() == "Acciones de Organizar")
            report[name]["layout"] = {"toolbar_height": toolbar.height(), "grid_height": pane.grid.height()}
    timer.stop()
    window.close()
    settle(lambda: not window._busy())
    window.close()
    print(json.dumps(report))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", default="bb74595")
    parser.add_argument("--worker", nargs=2, type=Path)
    args = parser.parse_args()
    if args.worker:
        run_case(*args.worker)
        return
    (ROOT / "temp").mkdir(exist_ok=True)
    with TemporaryDirectory(dir=ROOT / "temp", prefix="bench-organizar-") as name:
        work = Path(name)
        archive = work / "baseline.zip"
        subprocess.run(["git", "archive", "--format=zip", f"--output={archive}", args.baseline], cwd=ROOT, check=True)
        with ZipFile(archive) as zip_file:
            zip_file.extractall(work / "code")
        output = {}
        for mode, code in (("before", work / "code"), ("after", ROOT)):
            result = subprocess.check_output([sys.executable, "-B", __file__, "--worker", str(code), str(work / mode)],
                                             cwd=ROOT, text=True)
            output[mode] = json.loads(result)
        print(json.dumps(output, indent=2))


if __name__ == "__main__":
    main()
