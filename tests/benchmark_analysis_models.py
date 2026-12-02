"""Measure installed models offline using fresh synthetic images and SQLite."""
import argparse
import inspect
import json
import os
import subprocess
import sys
from contextlib import ExitStack, closing, contextmanager, nullcontext, redirect_stdout
from dataclasses import asdict
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]


def fixtures(root, count, *, copies=False):
    root.mkdir()
    assets = []
    for index in range(count):
        file = root / f"demo-{index:02}.png"
        if copies and index >= 3:
            file.write_bytes(assets[index % 3].read_bytes())
            assets.append(file)
            continue
        width, height = (896, 672) if index % 2 else (672, 896)
        with Image.new("RGB", (width, height), (25, 60, 113)) as image:
            draw = ImageDraw.Draw(image)
            for x in range(120, width, 38):
                draw.rectangle((x, 390 + x % 40, x + 38, height), fill=(26 + x % 70, 110, 122))
            skin = (215, 159 + index % 30, 117)
            draw.ellipse((160, 134, 520, 565), fill=skin)
            draw.ellipse((125, 92, 548, 350), fill=(34, 19, 29))
            draw.ellipse((174, 204, 507, 548), fill=skin)
            for x in (258, 427):
                draw.ellipse((x - 26, 308, x + 26, 338), fill="white")
                draw.ellipse((x - 11, 310, x + 11, 337), fill=(31, 28, 40))
            draw.polygon(((343, 340), (324, 413), (356, 413)), fill=(187, 122, 94))
            draw.arc((264, 386, 427, 471), 20, 160, fill=(122, 45, 51), width=8)
            draw.text((18, 18), f"Prueba local {index}", fill=(240, 211, 179))
            image.save(file)
            assets.append(file)
    return tuple(assets)


class Timings:
    def __init__(self):
        self.times = {}

    def measure(self, key, call, *args, **kwargs):
        start = perf_counter()
        try:
            return call(*args, **kwargs)
        finally:
            self.add(key, perf_counter() - start)

    def add(self, key, seconds):
        row = self.times.setdefault(key, {"calls": 0, "seconds": 0.0})
        row["calls"] += 1
        row["seconds"] += seconds

    def patch(self, stack, owner, name, key):
        call = getattr(owner, name)
        return stack.enter_context(patch.object(owner, name, lambda *a, **kw: self.measure(key, call, *a, **kw)))


def run_model(kind, device, paths, images, clock, stack):
    from animelibrary.ai_model import AiOptions, WdModel
    from animelibrary.files import quick_record, signature
    from animelibrary.model_registry import model_bundle
    from animelibrary.tag_store import AI_SOURCE, PIXAI_SOURCE

    expected = tuple(signature(quick_record(path)) for path in images)
    result = {}
    if kind in ("siglip", "pixai"):
        import torch
        tensor_to, tensor_cpu = torch.Tensor.to, torch.Tensor.cpu

        def measure_to(tensor, *args, **kwargs):
            start = perf_counter()
            output = tensor_to(tensor, *args, **kwargs)
            if not tensor.is_cuda and output.is_cuda:
                clock.add("host_to_cuda", perf_counter() - start)
            return output

        def measure_cpu(tensor, *args, **kwargs):
            if not tensor.is_cuda:
                return tensor_cpu(tensor, *args, **kwargs)
            # The application already waits at this copy. Separate that wait from the copy itself.
            clock.measure("cuda_completion_wait", torch.cuda.synchronize, tensor.device)
            return clock.measure("cuda_to_host", tensor_cpu, tensor, *args, **kwargs)

        stack.enter_context(patch.object(torch.Tensor, "to", measure_to))
        stack.enter_context(patch.object(torch.Tensor, "cpu", measure_cpu))
        if torch.cuda.is_available() and device == "auto":
            torch.cuda.reset_peak_memory_stats()
    if kind == "siglip":
        from animelibrary import siglip
        from animelibrary.siglip_assets import installed_siglip
        decode = siglip.reduced_image

        @contextmanager
        def measured_decode(*args, **kwargs):
            with ExitStack() as decoder:
                raster = clock.measure("decode", decoder.enter_context, decode(*args, **kwargs))
                yield raster

        stack.enter_context(patch.object(siglip, "reduced_image", measured_decode))
        model = clock.measure("load", siglip.SiglipModel, installed_siglip(paths), device)
        stack.callback(model.close)
        clock.patch(stack, model, "_embedding", "image_embedding")
        clock.patch(stack, model.model, "get_image_features", "image_encoder_dispatch")
        clock.patch(stack, model, "_encode_text", "text_encoding")
        for index, (path, stamp) in enumerate(zip(images, expected, strict=True)):
            decision, scores = clock.measure("analysis", model.analyze, path, stamp, classify=True, tag_real=True)
            general = None
            if index == 0:
                _, general = clock.measure("general_only", model.analyze, path, stamp, classify=False, tag_real=True)
            result[path.name] = {"type": decision.image_type, "category": decision.category, "reason": decision.reason,
                                 "logits": decision.scores, "labels": scores, "general_only": general}
    elif kind == "pixai":
        from animelibrary import pixai_worker
        options = AiOptions(device=device, model=PIXAI_SOURCE)
        bundle = model_bundle(paths, PIXAI_SOURCE)
        model = clock.measure("load", pixai_worker.LocalPixai, bundle.path, device == "auto", options.pixai_thresholds)
        clock.patch(stack, pixai_worker, "prepare_pixels", "prepare")
        clock.patch(stack, model.model, "forward", "forward_dispatch")
        for path, stamp in zip(images, expected, strict=True):
            info = clock.measure("analysis", model.predict, path, stamp)
            result[path.name] = {"labels": info["labels"], "uncertain": info["uncertain"]}
    elif kind == "wd":
        options = AiOptions(device=device)
        model = clock.measure("load", WdModel, model_bundle(paths, AI_SOURCE), options)
        stack.callback(model.close)
        clock.patch(stack, model, "_prepare", "prepare")
        clock.patch(stack, model.session, "run", "onnx_inference_and_copies")
        for path, stamp in zip(images, expected, strict=True):
            labels, uncertain = clock.measure("analysis", model.predict, path, stamp)
            result[path.name] = {"labels": [(label.kind, label.name, label.confidence) for label in labels],
                                 "uncertain": uncertain}
    else:
        from animelibrary.face_engine import Detection, encode_embedding
        from animelibrary.face_models import open_engine
        model = clock.measure("load", open_engine, paths, device == "auto")
        for path in images:
            with Image.open(path) as image:
                timing = {}
                faces = clock.measure("analysis", model.analyze, image, timings=timing)
                for key, elapsed in timing.items():
                    clock.add(key.removesuffix("_ms"), elapsed / 1000)
                if not faces:
                    # Time the real SFace implementation even when the synthetic drawing has no YuNet match.
                    import numpy
                    sample = Detection((.22, .21, .78, .72), 1.0, numpy.array(
                        [160, 134, 360, 400, 258, 323, 427, 323, 342, 401, 295, 449, 391, 449, 1.0],
                        dtype=numpy.float32,
                    ))
                    frame = model.prepare(image)
                    output = clock.measure("sface_fixed_landmarks", model.embed, frame, sample)
                    assert len(encode_embedding(output)) == 512
                result[path.name] = {"detections": len(faces)}
    backend = model.describe()["device"] if kind == "pixai" else model.device
    vram = torch.cuda.max_memory_reserved() / 2**20 if kind in ("siglip", "pixai") and backend == "CUDA" else None
    return backend, vram, result


def run_catalog(paths, images, clock, stack, device, source, interrupt, catalog_series):
    from animelibrary import ai_jobs, analysis_jobs
    from animelibrary.ai_model import AiOptions
    from animelibrary.analysis_plan import AnalysisPlan, run_plan
    from animelibrary.database import Catalog, connect, initialize
    from animelibrary.image_types import DIGITAL_ART, REAL_LIFE, set_image_type
    from animelibrary.indexer import Indexer, ScanControl
    from animelibrary.locations import configure
    from animelibrary.model_registry import model_bundle, open_model
    from animelibrary.siglip import SiglipModel
    from animelibrary.siglip_assets import installed_siglip
    from animelibrary.tag_store import ensure_tag

    initialize(paths.database)
    conn = stack.enter_context(closing(connect(paths.database)))
    source_root = images[0].parent
    configure(conn, "source", source_root, paths.data)
    with conn:
        for number in range(catalog_series):
            ensure_tag(conn, "anime", f"serie_catalogo_{number:04}")
    clock.measure("index", Indexer(Catalog(conn), paths.data, ScanControl()).run, (source_root,))
    ids = tuple(row["id"] for row in conn.execute("SELECT id FROM images ORDER BY name"))
    set_image_type(conn, ids[::3], DIGITAL_ART)
    if ids[1::3]:
        set_image_type(conn, ids[1::3], REAL_LIFE)
    options = AiOptions(device=device, model=source)
    bundle = model_bundle(paths, options.model)
    clock.patch(stack, analysis_jobs.AnalysisJob, "prepare", "prepare_sql")
    clock.patch(stack, analysis_jobs, "save_type_result", "save_classification_sql")
    clock.patch(stack, analysis_jobs, "save_general_labels", "save_general_sql")
    clock.patch(stack, ai_jobs.InferenceJob, "_flush", "save_specialist_sql")

    def make_siglip():
        return clock.measure("load_siglip", SiglipModel, installed_siglip(paths), device)

    def make_specialist(bundle, options):
        return clock.measure("load_specialist", open_model, bundle, options)

    statements = 0
    callbacks = 0

    def traced(_):
        nonlocal statements
        statements += 1

    def report(_):
        nonlocal callbacks
        callbacks += 1

    conn.set_trace_callback(traced)
    plan = AnalysisPlan(scan_sources=True, faces=True)
    control = ScanControl()

    def first_report(state):
        clock.measure("progress_callback", report, state)
        if interrupt and state.phase == "specialist" and state.specialized:
            control.cancel()

    def run(name, control, callback):
        return clock.measure(name, run_plan, conn, paths, plan, control, callback, lambda _: None,
                             lambda _: True, options=options, bundle=bundle, make_siglip=make_siglip,
                             make_specialist=make_specialist, art_enabled=True, prefer_cuda=device == "auto")

    first = run("complete_plan", control, first_report)
    cancelled_after = None
    if interrupt:
        if first.status != "cancelled" or first.specialized < 1:
            raise RuntimeError("La prueba no canceló tras guardar el primer resultado real.")
        cancelled_after = first.specialized
        first = run("resume_plan", ScanControl(), report)
    reused = run("reuse_plan", ScanControl(), report)
    output = {}
    for row in conn.execute("SELECT id,name,image_type FROM images ORDER BY id").fetchall():
        tags = tuple(tuple(tag) for tag in conn.execute(
            """SELECT kind,name,source FROM visible_tags JOIN tag_catalog ON tag_id=tag_catalog.id
               WHERE image_id=? ORDER BY kind,name,source""", (row["id"],)
        ))
        output[row["name"]] = {"type": row["image_type"], "labels": tags}
    timing = getattr(first, "timing", None)
    reviews = [tuple(row) for row in conn.execute(
        "SELECT image_id,state,tag_id,candidates,crossover,approved,excluded FROM organization_review ORDER BY image_id"
    )]
    return {"reviews": reviews, "model_seconds": dict(first.model_times), "status": first.status, "errors": first.errors,
            "reused_status": reused.status, "sql_statements": statements, "progress_events": callbacks,
            "cancelled_after": cancelled_after, "timing": asdict(timing) if timing else None,
            "results": output}


def run_overhead(paths, images, device):
    from animelibrary.analysis_timing import AnalysisTiming
    from animelibrary.files import quick_record, signature
    from animelibrary.siglip import SiglipModel
    from animelibrary.siglip_assets import installed_siglip

    model = SiglipModel(installed_siglip(paths), device)
    stamps = tuple(signature(quick_record(image)) for image in images)

    def evaluate(measure):
        trace = AnalysisTiming() if measure else None
        started = perf_counter()
        with trace.activate() if trace is not None else nullcontext():
            decisions = [model.analyze(image, stamp, classify=True, tag_real=True)
                         for image, stamp in zip(images, stamps, strict=True)]
        snapshot = trace.snapshot() if trace is not None else None
        return perf_counter() - started, decisions, snapshot

    try:
        evaluate(False)
        timings = {False: [], True: []}
        for first in (False, True, False, True, False):
            a, b = evaluate(first), evaluate(not first)
            if a[1] != b[1]:
                raise RuntimeError("La instrumentación alteró el resultado.")
            timings[first].append(a[0])
            timings[not first].append(b[0])
            measured = (a if first else b)[2]
            if sum(value for _, _, value in measured.stages) != measured.total_ns:
                raise RuntimeError("El reparto de tiempos no coincide con el total.")
        plain, profiled = median(timings[False]), median(timings[True])
        return {"device": model.device, "images_per_pass": len(images), "pairs": len(timings[True]),
                "plain_ms_per_image": plain * 1000 / len(images),
                "measured_ms_per_image": profiled * 1000 / len(images),
                "delta_pct": 100 * (profiled - plain) / plain}
    finally:
        model.close()


def run_pixai_diagnostics(paths, images, device):
    from animelibrary.ai_model import AiOptions
    from animelibrary.analysis_report import format_report
    from animelibrary.analysis_timing import AnalysisTiming, PIXAI, loading
    from animelibrary.files import quick_record, signature
    from animelibrary.model_registry import model_bundle, open_model
    from animelibrary.tag_store import PIXAI_SOURCE

    mixed = []
    for index, path in enumerate(images):
        if index % 3 == 0:
            mixed.append(path)
            continue
        variant = path.with_suffix(".jpg" if index % 3 == 1 else ".webp")
        with Image.open(path) as image:
            resized = image.resize((1600, 1200) if index % 3 == 1 else (640, 480))
            with resized:
                resized.save(variant)
        mixed.append(variant)
    expected = [(path, signature(quick_record(path))) for path in mixed]
    corrupt = images[0].parent / "prueba-invalida.png"
    corrupt.write_bytes(b"invalid image")
    bad_stamp = signature(quick_record(corrupt))
    options = AiOptions(device=device, model=PIXAI_SOURCE)
    bundle = model_bundle(paths, PIXAI_SOURCE)
    reference = None
    reports = []
    for _ in range(2):
        trace = AnalysisTiming()
        with trace.activate(), ExitStack() as stack:
            with loading(PIXAI):
                model = open_model(bundle, options)
            stack.callback(model.close)
            began = perf_counter()
            results = [model.predict(path, stamp) for path, stamp in expected]
            elapsed = perf_counter() - began
            try:
                model.predict(corrupt, bad_stamp)
            except ValueError:
                pass
            else:
                raise RuntimeError("La muestra de decodificación inválida se aceptó.")
        report = trace.snapshot()
        if dict(report.pixai["errors"]) != {"decode": 1}:
            raise RuntimeError("El error de decodificación no quedó categorizado.")
        if reference is not None and results != reference:
            raise RuntimeError("Las pasadas equivalentes devolvieron etiquetas o puntuaciones diferentes.")
        reference = results
        reports.append({"seconds_valid_images": elapsed, "technical_report": format_report(report, "complete")})
    return {"valid_images_per_pass": len(expected), "identical_results": True, "passes": reports}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("siglip", "pixai", "wd", "faces", "catalog", "overhead", "pixai-diagnostics"))
    parser.add_argument("--device", choices=("auto", "cpu"), default="auto")
    parser.add_argument("--count", type=int, default=6)
    parser.add_argument("--copies", action="store_true")
    parser.add_argument("--catalog-series", type=int, default=0)
    parser.add_argument("--interrupt", action="store_true")
    parser.add_argument("--source", default="wd-swinv2-v3", choices=("wd-swinv2-v3", "pixai-v1.0"))
    parser.add_argument("--code", type=Path, default=ROOT)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not 1 <= args.count <= 24:
        parser.error("Se requieren de 1 a 24 imágenes temporales.")
    if not 0 <= args.catalog_series <= 5000:
        parser.error("El catálogo sintético admite de 0 a 5000 series adicionales.")
    if not args.worker:
        environment = dict(os.environ, HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                           HF_HUB_DISABLE_TELEMETRY="1", DO_NOT_TRACK="1")
        return subprocess.call([sys.executable, "-B", __file__, *sys.argv[1:], "--worker"], env=environment,
                               cwd=ROOT)
    sys.path.insert(0, str(args.code))
    from validate_faces_live import memory_mib, offline

    sys.addaudithook(offline)
    from animelibrary.config import AppPaths

    clock = Timings()
    temp = ROOT / "temp"
    temp.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=temp, prefix="bench-ia-") as directory, ExitStack() as stack:
        root = Path(directory)
        images = fixtures(root / "source", args.count, copies=args.copies)
        paths = AppPaths(root)
        paths.prepare()
        paths.models = ROOT / "data" / "models"
        with redirect_stdout(sys.stderr):
            if args.mode in ("catalog", "pixai-diagnostics"):
                # PixAI may launch a child interpreter. Give that process the same network guard.
                guard = root / "sitecustomize.py"
                guard.write_text("import sys\n" + inspect.getsource(offline) + "\nsys.addaudithook(offline)\n",
                                 encoding="utf-8")
                os.environ["PYTHONPATH"] = os.pathsep.join(
                    (str(root), os.environ["PYTHONPATH"]) if os.environ.get("PYTHONPATH") else (str(root),)
                )
                if args.mode == "catalog":
                    report = run_catalog(paths, images, clock, stack, args.device, args.source, args.interrupt,
                                         args.catalog_series)
                else:
                    report = run_pixai_diagnostics(paths, images, args.device)
            elif args.mode == "overhead":
                report = run_overhead(paths, images, args.device)
            else:
                backend, vram, results = run_model(args.mode, args.device, paths, images, clock, stack)
                report = {"device": backend, "peak_vram_mib": vram, "results": results}
        report.update(memory_mib())
        report["metrics"] = clock.times
        print(json.dumps(report, allow_nan=False))


if __name__ == "__main__":
    raise SystemExit(main())
