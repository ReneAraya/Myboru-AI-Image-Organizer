"""Controlled, offline PixAI experiments. No changes to the installed engine."""
import argparse
import inspect
import json
import os
import subprocess
import sys
from contextlib import ExitStack, redirect_stdout
from hashlib import sha256
from pathlib import Path
from shutil import which
from statistics import mean, median
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import perf_counter
from unittest.mock import patch

from benchmark_analysis_models import ROOT, fixtures


GPU_FIELDS = ("temperature.gpu", "clocks.sm", "power.draw", "utilization.gpu", "memory.used")
REASONS = ("sw_power_cap", "sw_thermal_slowdown", "hw_thermal_slowdown", "hw_power_brake_slowdown")
QUERY = (*GPU_FIELDS, *(f"clocks_event_reasons.{name}" for name in REASONS),
         *(f"clocks_event_reasons_counters.{name}" for name in REASONS))
MAX_TEMP = 83.0


class UnsafeGPU(RuntimeError):
    pass


def number(value):
    try:
        return float(value)
    except ValueError:
        return None


class GpuProbe:
    def __init__(self):
        self.samples = []
        self.ready = Event()

    def __enter__(self):
        executable = which("nvidia-smi")
        if executable is None:
            raise UnsafeGPU("nvidia-smi no está disponible")
        self.process = subprocess.Popen(
            [executable, "-i", "0", "--query-gpu=" + ",".join(QUERY), "--format=csv,noheader,nounits",
             "-lms", "750"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        self.reader = Thread(target=self._read, daemon=True)
        self.reader.start()
        if not self.ready.wait(5):
            self.__exit__()
            raise UnsafeGPU("No hay lecturas de temperatura del controlador")
        return self

    def _read(self):
        for line in self.process.stdout:
            fields = [item.strip() for item in line.split(",")]
            if len(fields) == len(QUERY) and number(fields[0]) is not None:
                self.samples.append((perf_counter(), fields))
                self.ready.set()

    def __exit__(self, *_):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.reader.join()
        self.process.stdout.close()

    def check(self):
        now = perf_counter()
        when, last = self.samples[-1]
        if now - when > 3:
            raise UnsafeGPU("No se actualizó la lectura de temperatura")
        for _, fields in self.samples:
            if float(fields[0]) >= MAX_TEMP:
                raise UnsafeGPU(f"Se alcanzó el límite preventivo de {MAX_TEMP:g} °C")
            if any(fields[len(GPU_FIELDS) + REASONS.index(reason)] == "Active"
                   for reason in ("sw_thermal_slowdown", "hw_thermal_slowdown")):
                raise UnsafeGPU("El controlador informó una limitación térmica activa")
        return last

    def summary(self, start, end):
        window = [fields for when, fields in self.samples if start <= when <= end]
        if not window:
            return {"samples": 0}
        offsets = range(len(GPU_FIELDS))
        readings = {}
        for offset in offsets:
            values = [parsed for row in window if (parsed := number(row[offset])) is not None]
            if values:
                readings[GPU_FIELDS[offset]] = [round(value, 2) for value in (min(values), mean(values), max(values))]
        active = {}
        deltas = {}
        for i, reason in enumerate(REASONS, len(GPU_FIELDS)):
            flags = [row[i] for row in window if row[i] in ("Active", "Not Active")]
            if flags:
                active[reason] = flags.count("Active")
            index = i + len(REASONS)
            baseline = next((fields for when, fields in reversed(self.samples) if when <= start), window[0])
            first, last = number(baseline[index]), number(window[-1][index])
            if first is not None and last is not None and last >= first:
                deltas[reason] = (last - first) / 1e6
        return {"samples": len(window), "metrics_min_mean_max": readings, "active_samples": active,
                "counter_delta_seconds": deltas}


def autocast_fp16(model):
    from animelibrary.pixai_worker import autocast_fp16 as mixed_precision

    return mixed_precision(model)


def measure(model, pixels, forward):
    torch = model.torch
    start, end = (torch.cuda.Event(enable_timing=True) for _ in range(2))
    began = perf_counter()
    pixels = pixels.to(model.device, dtype=torch.float32)
    start.record()
    raw = forward(pixels)
    end.record()
    probabilities = raw.float().sigmoid().cpu().numpy()[0]
    return probabilities, (perf_counter() - began) * 1000, start.elapsed_time(end)


def capture_fp32(model, pixels, probe):
    torch = model.torch
    probe.check()
    began = perf_counter()
    static = pixels.to(model.device, dtype=torch.float32)
    stream = torch.cuda.Stream()
    stream.wait_stream(torch.cuda.current_stream())
    with torch.cuda.stream(stream):
        model.model(static)
    torch.cuda.current_stream().wait_stream(stream)
    graph = torch.cuda.CUDAGraph()
    with torch.cuda.graph(graph):
        output = model.model(static)
    torch.cuda.synchronize()
    probe.check()

    def replay(value):
        static.copy_(value)
        graph.replay()
        return output

    return replay, perf_counter() - began


def compare(reference, candidate, model):
    import numpy as np
    from animelibrary.content_rating import RATING_NAMES
    from animelibrary.pixai_worker import interpret

    margins = np.empty(reference.shape, dtype=np.float64)
    start = 0
    for kind, count in model.groups:
        margins[start:start + count] = model.thresholds[kind]
        start += count

    original, base_uncertain = interpret(reference.tolist(), model.tags, model.groups, model.thresholds)
    compared, other_uncertain = interpret(candidate.tolist(), model.tags, model.groups, model.thresholds)
    base_names = [(kind, name) for kind, name, _ in original]
    new_names = [(kind, name) for kind, name, _ in compared]

    def rating(labels):
        return max(((score, RATING_NAMES.index(name)) for kind, name, score in labels
                    if kind == "rating" and name in RATING_NAMES), default=(0, -1))[1]

    near = np.abs(reference - margins) <= .002
    crossed = (reference > margins) != (candidate > margins)
    return {
        "same_labels": set(base_names) == set(new_names), "same_order": base_names == new_names,
        "same_rating": rating(original) == rating(compared), "same_uncertainty": base_uncertain == other_uncertain,
        "near_threshold": int(near.sum()), "crossed": int(crossed.sum()),
        "near_crossed": int((crossed & near).sum()),
        "max_abs_score_delta": float(np.max(np.abs(reference - candidate))),
    }


def stats(rows):
    if not rows:
        return {"calls": 0}
    wall = [row[1] for row in rows]
    cuda = [row[2] for row in rows]
    return {"calls": len(rows), "images_per_second": 1000 / mean(wall), "wall_median_ms": median(wall),
            "stream_median_ms": median(cuda), "stream_range_ms": [min(cuda), max(cuda)]}


def benchmark(model, pixels, probe, mode, sustained, variant):
    from validate_faces_live import memory_mib

    torch = model.torch
    kernels = torch.nn.attention
    settings = [kernels.SDPBackend.EFFICIENT_ATTENTION, kernels.SDPBackend.MATH]
    result = {"warmup_seconds": {}, "passes": [], "stopped": None, "comparison": {}}
    samples = {}
    began = perf_counter()
    with torch.inference_mode(), kernels.sdpa_kernel(settings):
        try:
            probe.check()
            first = measure(model, pixels[0], model.model)
            result["warmup_seconds"]["fp32"] = first[1] / 1000
            if mode == "sustained":
                names = ("fp32",) * 3
                size = sustained
                functions = {"fp32": model.model}
            else:
                functions = {"fp32": model.model}
                if variant == "graph_fp32":
                    functions[variant], elapsed = capture_fp32(model, pixels[0], probe)
                else:
                    probe.check()
                    with autocast_fp16(model):
                        elapsed = measure(model, pixels[0], model.model)[1] / 1000
                    functions[variant] = model.model
                result["warmup_seconds"][variant] = elapsed
                names = ("fp32", variant, variant, "fp32")
                size = len(pixels)
            for mode_name in names:
                start = perf_counter()
                rows = []
                torch.cuda.reset_peak_memory_stats()
                try:
                    with ExitStack() as stack:
                        if mode_name == "amp_fp16":
                            stack.enter_context(autocast_fp16(model))
                        for i in range(size):
                            probe.check()
                            row = measure(model, pixels[i % len(pixels)], functions[mode_name])
                            rows.append(row)
                            probe.check()
                finally:
                    result["passes"].append({"mode": mode_name, **stats(rows),
                                              "gpu": probe.summary(start, perf_counter()),
                                              "ram_working_mib": memory_mib().get("rss_mib"),
                                              "vram_peak_allocated_mib": torch.cuda.max_memory_allocated() / 2**20,
                                              "vram_peak_reserved_mib": torch.cuda.max_memory_reserved() / 2**20})
                    if len(rows) == size:
                        samples.setdefault(mode_name, []).append([row[0] for row in rows])
        except UnsafeGPU as exc:
            result["stopped"] = str(exc)
        result["gpu"] = probe.summary(began, perf_counter())

    for variant in ("graph_fp32", "amp_fp16"):
        if variant in samples and "fp32" in samples:
            reference = samples["fp32"][0]
            result["comparison"][variant] = [
                compare(original, candidate, model)
                for values in samples[variant] for original, candidate in zip(reference, values, strict=True)
            ]
    return result


def production(folder, images, bundle, options, probe, size):
    from validate_faces_live import offline
    from animelibrary.analysis_timing import AnalysisTiming, PIXAI
    from animelibrary.content_rating import RATING_NAMES
    from animelibrary.files import quick_record, signature
    from animelibrary.pixai_client import PixaiModel

    guard = folder / "sitecustomize.py"
    guard.write_text("import sys\n" + inspect.getsource(offline) + "\nsys.addaudithook(offline)\n", encoding="utf-8")
    environment = os.pathsep.join(filter(None, (str(folder), os.environ.get("PYTHONPATH"))))
    trace = AnalysisTiming()
    expected = [(path, signature(quick_record(path))) for path in images]
    started = perf_counter()
    results = {"passes": [], "warmup_seconds": {}, "stopped": None, "precisions": {}}
    decisions = sha256()
    with trace.activate(), patch.dict(os.environ, {"PYTHONPATH": environment}), ExitStack() as stack:
        probe.check()
        worker = PixaiModel(bundle, options)
        stack.callback(worker.close)
        results["load_seconds"] = perf_counter() - started
        if worker.device != "CUDA":
            raise RuntimeError("El adaptador de producción no inició CUDA")
        results["device"] = worker.detail

        def call(index):
            path, stamp = expected[index % len(expected)]
            prior = trace.details["gpu_forward", PIXAI][1]
            begin = perf_counter()
            labels, uncertain = worker.predict(path, stamp)
            elapsed = perf_counter() - begin
            rating = max(((label.confidence, RATING_NAMES.index(label.name)) for label in labels
                          if label.kind == "rating" and label.name in RATING_NAMES), default=(0, -1))[1]
            decisions.update(json.dumps(([(label.kind, label.name) for label in labels],
                                         rating, uncertain), ensure_ascii=True).encode())
            precision = worker.last_precision
            results["precisions"][precision] = results["precisions"].get(precision, 0) + 1
            cuda_ms = (trace.details["gpu_forward", PIXAI][1] - prior) / 1e6
            if cuda_ms <= 0:
                raise RuntimeError("El worker no devolvió el intervalo CUDA")
            return None, elapsed * 1000, cuda_ms

        try:
            probe.check()
            results["warmup_seconds"][options.pixai_precision] = call(0)[1] / 1000
            for _ in range(3):
                begin = perf_counter()
                rows = []
                try:
                    for index in range(size):
                        probe.check()
                        rows.append(call(index))
                        probe.check()
                finally:
                    results["passes"].append({"mode": "production", **stats(rows),
                                              "gpu": probe.summary(begin, perf_counter())})
        except UnsafeGPU as exc:
            results["stopped"] = str(exc)
    report = trace.snapshot()
    results["pixai_peaks_mib"] = {name: round(value / 2**20, 1) for name, value in report.peaks}
    results["resolution"] = report.pixai["input_shapes"]
    results["precision_notice"] = worker.precision_notice
    results["decision_digest"] = decisions.hexdigest()
    return results


def varied_fixtures(paths):
    from PIL import Image, ImageDraw, ImageOps

    for index, path in enumerate(paths):
        if index % 3 == 1:
            gradient = Image.linear_gradient("L").resize((820, 610))
            with ImageOps.colorize(gradient, "#0e0818", "#e9af83") as image:
                draw = ImageDraw.Draw(image)
                draw.rectangle((95, 335, 620, 523), fill="#202822")
                draw.ellipse((520, 99, 640, 219), fill="#fff1a9")
                draw.polygon(((0, 512), (175, 296), (318, 512), (520, 240), (819, 520)), fill="#426e67")
                image.save(path)
        elif index % 3 == 2:
            with Image.open(path) as original, ImageOps.mirror(original) as image:
                ImageDraw.Draw(image).rectangle((300, 25, 780, 140), fill=(225, 235, 124))
                with image.transpose(Image.Transpose.ROTATE_90) as turned:
                    turned.save(path.with_suffix(".jpg"), quality=82)
            paths[index] = path.with_suffix(".jpg")
    return paths


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("sustained", "alternatives", "production"))
    parser.add_argument("--variant", choices=("graph_fp32", "amp_fp16"), default="amp_fp16")
    parser.add_argument("--images", type=int, default=4, choices=range(2, 7))
    parser.add_argument("--varied", action="store_true", help="Incluye formas y formatos sintéticos variados")
    parser.add_argument("--pixai-precision", choices=("fp32", "fp16"), default="fp32",
                        help="Precisión del worker en el modo production")
    parser.add_argument("--profile-attention", action="store_true", help="Cuenta operadores SDPA en una llamada separada")
    parser.add_argument("--calls-per-window", type=int, default=5, choices=range(2, 8))
    args = parser.parse_args()
    if args.profile_attention and args.mode != "sustained":
        parser.error("--profile-attention requiere el modo sustained")
    sys.path.insert(0, str(ROOT))
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1", DO_NOT_TRACK="1")
    from validate_faces_live import offline

    sys.addaudithook(offline)
    from animelibrary.ai_model import AiOptions
    from animelibrary.config import AppPaths
    from animelibrary.pixai_assets import load_pixai

    temp = ROOT / "temp"
    temp.mkdir(exist_ok=True)
    with redirect_stdout(sys.stderr), TemporaryDirectory(dir=temp, prefix="bench-pixai-cuda-") as folder, GpuProbe() as probe:
        probe.check()
        folder = Path(folder)
        images = fixtures(folder / "samples", args.images)
        if args.varied:
            images = varied_fixtures(list(images))
        bundle = load_pixai(AppPaths())
        if bundle is None:
            raise RuntimeError("PixAI debe estar verificado localmente")
        options = AiOptions(pixai_precision=args.pixai_precision)
        if args.mode == "production":
            result = production(folder, images, bundle, options, probe, args.calls_per_window)
        else:
            result = run_local(bundle, options, images, probe, args)
    print(json.dumps(result, allow_nan=False))


def run_local(bundle, options, images, probe, args):
    from validate_faces_live import memory_mib
    from animelibrary.files import open_original
    from animelibrary.pixai_worker import LocalPixai, prepare_pixels

    started = perf_counter()
    model = LocalPixai(bundle.path, True, options.pixai_thresholds)
    if not model.cuda:
        raise RuntimeError("CUDA no está disponible")
    load = perf_counter() - started
    pixels = []
    started = perf_counter()
    for path in images:
        with open_original(path) as (stream, record):
            pixels.append(prepare_pixels(stream, record.size, model.processor))
    prep = perf_counter() - started
    result = benchmark(model, pixels, probe, args.mode, args.calls_per_window, args.variant)
    if args.profile_attention and result["stopped"] is None:
        try:
            result["attention_operators"] = profile_attention(model, pixels[0], probe)
        except UnsafeGPU as error:
            result["stopped"] = str(error)
    result.update(device=model.describe(), capability=model.torch.cuda.get_device_capability(),
                  load_seconds=load, preparation_seconds=prep, resolution=list(pixels[0].shape[-2:]),
                  **memory_mib())
    return result


def profile_attention(model, pixels, probe):
    torch = model.torch
    kernels = torch.nn.attention
    probe.check()
    with torch.inference_mode(), kernels.sdpa_kernel([kernels.SDPBackend.EFFICIENT_ATTENTION, kernels.SDPBackend.MATH]):
        with torch.profiler.profile(activities=[torch.profiler.ProfilerActivity.CPU]) as profiler:
            measure(model, pixels, model.model)
    probe.check()
    return {event.key: event.count for event in profiler.key_averages()
            if event.key.startswith("aten::_scaled_dot_product")}


if __name__ == "__main__":
    main()
