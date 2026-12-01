"""Compare scoped proposal rebuilds to the 3.4.7.1 backup on generated SQLite catalogs."""
import argparse
import importlib.util
import json
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from animelibrary import organization as current
from animelibrary.database import connect, initialize
from animelibrary.tag_store import AI_SOURCE, PIXAI_SOURCE, ensure_tag


def previous_module(revision, folder):
    source = subprocess.check_output(["git", "show", f"{revision}:animelibrary/organization.py"], cwd=ROOT)
    file = folder / "previous_organization.py"
    file.write_bytes(source)
    name = "animelibrary._previous_organization"
    spec = importlib.util.spec_from_file_location(name, file)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def seed(conn, size, catalog_series):
    with conn:
        conn.execute("INSERT INTO scans(roots,status) VALUES('[]','complete')")
        series = [ensure_tag(conn, "anime", name) for name in ("Naruto", "Naruto Shippuden", "Bleach", "Frieren")]
        for number in range(catalog_series):
            ensure_tag(conn, "anime", f"serie_catalogo_{number:04}")
        crossover = ensure_tag(conn, "visual", "crossover")
        visual = [ensure_tag(conn, "visual", f"etiqueta_{number}") for number in range(24)]
        conn.execute("INSERT OR REPLACE INTO anime_aliases(name_key,tag_id) VALUES ('naruto_shippuden',?)", (series[0],))
        conn.executemany(
            """INSERT INTO images(id,path_key,path,name,directory,extension,sha256,seen_run,image_type)
               VALUES (?,?,?,?,'synthetic','.png',?,1,'digital_art')""",
            ((number, f"synthetic/{number}", f"synthetic/{number}", str(number),
              number.to_bytes(32, "little")) for number in range(1, size + 1)),
        )
        conn.execute("""INSERT INTO pixai_inference(image_id,digest,model_key,state,uncertain,message)
                        SELECT id,sha256,'fixture','done',id%17=0,NULL FROM images""")
        conn.execute("""INSERT INTO tag_inference(image_id,digest,model_key,state,uncertain,message)
                        SELECT id,sha256,'fixture','done',id%19=0,NULL FROM images WHERE id%4=0""")
        conn.executemany("INSERT INTO image_tags VALUES (?,?,?,?)", (
            (number, tag, PIXAI_SOURCE, .92)
            for number in range(1, size + 1) for tag in (*visual, series[number % len(series)])
        ))
        conn.executemany("INSERT INTO image_tags VALUES (?,?,?,?)", (
            (number, crossover, PIXAI_SOURCE, .72) for number in range(3, size + 1, 3)
        ))
        conn.executemany("INSERT INTO image_tags VALUES (?,?,?,?)", (
            (number, series[0], AI_SOURCE, .91) for number in range(4, size + 1, 4)
        ))
        conn.executemany("INSERT OR IGNORE INTO image_tags VALUES (?,?,?,?)", (
            (number, series[2], "manual", None) for number in range(5, size + 1, 5)
        ))
        conn.executemany("INSERT OR IGNORE INTO image_tags VALUES (?,?,?,?)", (
            (number, series[3], PIXAI_SOURCE, .57) for number in range(7, size + 1, 7)
        ))
        conn.execute("""INSERT INTO active_image_specialist
                        SELECT id,sha256,? FROM images WHERE id%16=0""", (AI_SOURCE,))
        conn.execute("INSERT INTO hidden_tags SELECT id,? FROM images WHERE id%13=0", (crossover,))
        conn.execute("""INSERT OR IGNORE INTO image_tags
                        SELECT id,?,'manual',NULL FROM images WHERE id%11=0""", (series[3],))
        conn.execute("""INSERT INTO organization_assignments
                        SELECT id,CASE WHEN id%22=0 THEN zeroblob(32) ELSE sha256 END,?
                        FROM images WHERE id%11=0""", (series[3],))
        conn.execute("""INSERT INTO organization_review
                        SELECT id,sha256,0,?,'[]',0,id%2=0,id%5=0 FROM images""", (series[0],))
    return series[2]


def snapshot(conn):
    return {name: [tuple(row) for row in conn.execute(f"SELECT * FROM {name} ORDER BY 1,2")]
            for name in ("organization_review", "anime_folders", "organization_assignments", "image_tags")}


def instrument(conn, rebuild, samples, extra_tag, full=False):
    def measure(scope):
        statements = 0
        before = conn.total_changes

        def statement(_):
            nonlocal statements
            statements += 1

        conn.set_trace_callback(statement)
        start = perf_counter()
        try:
            rebuild(conn, scope)
        finally:
            elapsed = perf_counter() - start
            conn.set_trace_callback(None)
        return elapsed * 1000, statements, conn.total_changes - before

    with conn:
        rebuild(conn, samples)
    rows = []
    for number in samples:
        with conn:
            conn.execute("INSERT OR IGNORE INTO image_tags VALUES (?,?,?,.95)", (number, extra_tag, PIXAI_SOURCE))
            # A confidence change guarantees a changed candidate even if that tag already existed.
            conn.execute("UPDATE image_tags SET confidence=.96 WHERE image_id=? AND tag_id=? AND source=?",
                         (number, extra_tag, PIXAI_SOURCE))
            rows.append(measure((number,)))
    with conn:
        unchanged = [measure((number,)) for number in samples]
    ticks = 0

    def step():
        nonlocal ticks
        ticks += 1
        return 0

    with conn:
        conn.set_progress_handler(step, 100)
        try:
            rebuild(conn, (samples[0],))
        finally:
            conn.set_progress_handler(None, 0)
    global_measure = None
    if full:
        with conn:
            total_ms, statements, writes = measure(None)
        global_measure = {"total_ms": round(total_ms, 2), "statements": statements, "writes": writes}
    return {
        "full": global_measure,
        "median_ms": round(median(row[0] for row in rows), 4),
        "sql_per_changed": round(sum(row[1] for row in rows) / len(rows), 2),
        "writes_per_changed": round(sum(row[2] for row in rows) / len(rows), 2),
        "sql_per_unchanged": round(sum(row[1] for row in unchanged) / len(unchanged), 2),
        "writes_per_unchanged": round(sum(row[2] for row in unchanged) / len(unchanged), 2),
        "vm_steps_lower_bound": ticks * 100,
    }


def plan(conn, module):
    args = {**dict(module.settings(conn)), "pixai": PIXAI_SOURCE, "wd": AI_SOURCE, "ids": "[1]"}
    query = module.ANALYZE.format(target_filter="AND id IN (SELECT value FROM json_each(:ids))",
                                  scope_join="CROSS JOIN", scope_hint="MATERIALIZED",
                                  alias_hint="NOT MATERIALIZED")
    return [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + query, args)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", default="v3.4.7.1-myboru-backup")
    parser.add_argument("--sizes", type=int, nargs="+", default=(600, 5000, 20000))
    parser.add_argument("--samples", type=int, default=12)
    parser.add_argument("--series", type=int, nargs="+", default=(80, 350, 1200))
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--full", action="store_true", help="also compare a global rebuild")
    parser.add_argument("--baseline-only", action="store_true")
    args = parser.parse_args()
    if min(args.sizes) < args.samples or args.samples <= 0 or len(args.sizes) != len(args.series):
        parser.error("Indica un tamaño de vocabulario para cada catálogo y suficientes imágenes para las muestras.")
    (ROOT / "temp").mkdir(exist_ok=True)
    with TemporaryDirectory(dir=ROOT / "temp", prefix="benchmark-proposals-") as raw:
        folder = Path(raw)
        old = previous_module(args.baseline, folder)
        for case, (size, series) in enumerate(zip(args.sizes, args.series, strict=True)):
            original = folder / f"seed-{case}.sqlite3"
            initialize(original)
            with closing(connect(original)) as reference:
                extra_tag = seed(reference, size, series)
                samples = tuple(1 + index * size // args.samples for index in range(args.samples))
                report = {}
                expected = None
                for module in (old,) if args.baseline_only else (old, current):
                    key = "before" if module is old else "after"
                    with closing(connect(folder / f"{key}-{case}.sqlite3")) as candidate:
                        reference.backup(candidate)
                        report[key] = instrument(candidate, module.rebuild_reviews, samples, extra_tag, args.full)
                        if args.plan and case == 0:
                            report[key]["plan"] = plan(candidate, module)
                        result = snapshot(candidate)
                        if expected is None:
                            expected = result
                        elif expected != result:
                            raise AssertionError("The full proposal, label or folder rows differ.")
                print(json.dumps({"images": size, "catalog_series": series, "samples": len(samples), **report}), flush=True)


if __name__ == "__main__":
    main()
