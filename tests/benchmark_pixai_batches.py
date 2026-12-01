"""Benchmark PixAI FP32 batch sizes using the installed weights and generated images."""
import argparse
import json
import os
import subprocess
import sys
from collections import defaultdict
from contextlib import redirect_stdout
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from benchmark_analysis_models import ROOT, fixtures


MIB = 1024**2
IMAGE_COUNT = 8


def evaluate(paths, batch, model):
    from animelibrary.files import open_original, quick_record, signature
    from animelibrary.pixai_worker import interpret, prepare_pixels

    torch = model.torch
    phases = defaultdict(float)
    output = []
    event_start, event_end = (torch.cuda.Event(enable_timing=True) for _ in range(2))
    stamps = tuple(signature(quick_record(path)) for path in paths)
    start = perf_counter()
    calls = 0
    options = torch.nn.attention
    with torch.inference_mode(), options.sdpa_kernel([options.SDPBackend.EFFICIENT_ATTENTION,
                                                       options.SDPBackend.MATH]):
        for offset in range(0, len(paths), batch):
            prepared = []
            began = perf_counter()
            for path, stamp in zip(paths[offset:offset + batch], stamps[offset:offset + batch], strict=True):
                with open_original(path) as (stream, info):
                    if signature(info) != stamp:
                        raise OSError("Cambió una imagen de prueba.")
                    prepared.append(prepare_pixels(stream, info.size, model.processor))
                    if signature(quick_record(path)) != stamp:
                        raise OSError("Cambió una imagen durante la preparación.")
            pixels = prepared[0] if len(prepared) == 1 else torch.cat(prepared)
            phases["prepare_ms"] += (perf_counter() - began) * 1000
            began = perf_counter()
            device_pixels = pixels.to(model.device, dtype=torch.float32)
            phases["h2d_ms"] += (perf_counter() - began) * 1000
            event_start.record()
            scores = model.model(device_pixels).float().sigmoid()
            event_end.record()
            began = perf_counter()
            flat = scores.cpu()
            phases["output_wait_ms"] += (perf_counter() - began) * 1000
            phases["cuda_stream_ms"] += event_start.elapsed_time(event_end)
            calls += 1
            del device_pixels, scores
            began = perf_counter()
            for row in flat.tolist():
                labels, uncertain = interpret(row, model.tags, model.groups, model.thresholds)
                ratings = [(confidence, "gsqe".find(name[-1]), name) for kind, name, confidence in labels
                           if kind == "rating" and name in ("rating:g", "rating:s", "rating:q", "rating:e")]
                output.append({"scores": row, "labels": [(kind, name) for kind, name, _ in labels],
                               "uncertain": uncertain, "rating": max(ratings, default=(0, -1, None))[2]})
            phases["interpret_ms"] += (perf_counter() - began) * 1000
    return {"seconds": perf_counter() - start, "calls": calls, **phases}, output


def worker(folder, batch, rounds, minimum_mib):
    from validate_faces_live import memory_mib, offline

    sys.addaudithook(offline)
    from animelibrary.ai_model import AiOptions
    from animelibrary.config import AppPaths
    from animelibrary.files import quick_record, signature
    from animelibrary.pixai_assets import load_pixai
    from animelibrary.pixai_worker import LocalPixai

    began = perf_counter()
    import torch

    if not torch.cuda.is_available():
        return {"batch": batch, "status": "sin CUDA"}
    free, total = torch.cuda.mem_get_info()
    budget = min(int(total * .80), free - 384 * MIB) / MIB
    if budget < minimum_mib:
        return {"batch": batch, "status": "omitido por VRAM", "budget_mib": budget,
                "estimated_mib": minimum_mib}
    bundle = load_pixai(AppPaths())
    if bundle is None:
        raise RuntimeError("Se requieren los pesos de PixAI verificados localmente.")
    model = LocalPixai(bundle.path, True, AiOptions().pixai_thresholds)
    load = perf_counter() - began
    paths = tuple(sorted((folder / "images").glob("*.png")))
    resident = torch.cuda.memory_allocated() / MIB
    torch.cuda.reset_peak_memory_stats()
    try:
        began = perf_counter()
        evaluate(paths[:batch], batch, model)
        warmup = perf_counter() - began
        passes = []
        reference = None
        for _ in range(rounds):
            timing, result = evaluate(paths, batch, model)
            if reference is not None and result != reference:
                raise RuntimeError("Las pasadas del mismo lote produjeron resultados distintos.")
            reference = result
            passes.append(timing)
        peak_allocated = torch.cuda.max_memory_allocated() / MIB
        peak_reserved = torch.cuda.max_memory_reserved() / MIB
        ram = memory_mib().get("peak_rss_mib")
        check = None
        if batch == 1:
            actual = model.predict(paths[0], signature(quick_record(paths[0])))
            from animelibrary.pixai_worker import interpret

            labels, uncertain = interpret(reference[0]["scores"], model.tags, model.groups, model.thresholds)
            check = actual["labels"] == labels and actual["uncertain"] == uncertain
            if not check:
                raise RuntimeError("La referencia no coincide con el adaptador de producción.")
        (folder / f"scores-{batch}.json").write_text(json.dumps(reference, allow_nan=False), encoding="utf-8")
        values = {key: median(row[key] for row in passes) for key in passes[0]}
        return {"batch": batch, "status": "completo", "images": len(paths), "load_seconds": load,
                "warmup_seconds": warmup, "budget_mib": budget, "model_mib": resident,
                "peak_ram_mib": ram, "peak_allocated_mib": peak_allocated, "peak_reserved_mib": peak_reserved,
                "production_reference": check, "round_seconds": [row["seconds"] for row in passes],
                **values, "with_load_seconds": load + values["seconds"],
                "images_per_second": len(paths) / values["seconds"]}
    except torch.OutOfMemoryError:
        return {"batch": batch, "status": "memoria CUDA agotada", "load_seconds": load,
                "budget_mib": budget, "peak_ram_mib": memory_mib().get("peak_rss_mib"),
                "peak_reserved_mib": torch.cuda.max_memory_reserved() / MIB}


def compare(expected, actual):
    peaks = []
    changes = 0
    for left, right in zip(expected, actual, strict=True):
        peaks.append(max(abs(a - b) for a, b in zip(left["scores"], right["scores"], strict=True)))
        changes += (left["labels"], left["uncertain"], left["rating"]) != (
            right["labels"], right["uncertain"], right["rating"])
    return {"max_score_delta": max(peaks), "outputs_changed": changes}


def projection(results):
    # Project active memory as weights plus the steepest observed per-image allocation.
    # Keep the largest allocator slack and another 128 MiB as a safety margin.
    if any(item["status"] != "completo" for item in results):
        return None
    model = max(item["model_mib"] for item in results)
    per_image = max((item["peak_allocated_mib"] - item["model_mib"]) / item["batch"] for item in results)
    slack = max(item["peak_reserved_mib"] - item["peak_allocated_mib"] for item in results)
    return model + 8 * per_image + slack + 128


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--worker", nargs=3, metavar=("FOLDER", "BATCH", "MINIMUM_MIB"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("Se requiere al menos una pasada medida.")
    sys.path.insert(0, str(ROOT))
    if args.worker:
        folder, batch, minimum = args.worker
        with redirect_stdout(sys.stderr):
            result = worker(Path(folder), int(batch), args.rounds, float(minimum))
        print(json.dumps(result, allow_nan=False))
        return

    environment = dict(os.environ, HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                       HF_HUB_DISABLE_TELEMETRY="1", DO_NOT_TRACK="1")
    (ROOT / "temp").mkdir(exist_ok=True)
    with TemporaryDirectory(dir=ROOT / "temp", prefix="pixai-fp32-") as work:
        folder = Path(work)
        fixtures(folder / "images", IMAGE_COUNT)
        reports = []
        reference = None
        for batch in (1, 2, 4, 8):
            reserve = 0 if batch != 8 else projection(reports)
            if reserve is None:
                result = {"batch": batch, "status": "omitido por VRAM", "reason": "falló un lote menor"}
            else:
                response = subprocess.check_output(
                    [sys.executable, "-B", __file__, "--rounds", str(args.rounds),
                     "--worker", str(folder), str(batch), str(reserve)],
                    cwd=ROOT, env=environment, text=True,
                )
                result = json.loads(response)
            if result["status"] == "completo":
                scores = json.loads((folder / f"scores-{batch}.json").read_text(encoding="utf-8"))
                if batch == 1:
                    reference = scores
                if reference is not None:
                    result.update(compare(reference, scores))
            reports.append(result)
            print(json.dumps(result, allow_nan=False), flush=True)
            if batch == 1 and reference is None:
                raise SystemExit("No se pudo medir la referencia CUDA.")


if __name__ == "__main__":
    main()
