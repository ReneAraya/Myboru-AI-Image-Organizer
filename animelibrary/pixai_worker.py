"""Local worker for the pinned PixAI code. JSON messages travel over anonymous pipes."""

import json
import math
import sys
from contextlib import ExitStack, nullcontext, redirect_stdout
from pathlib import Path
from time import perf_counter

from PIL import Image

from .ai_model import MAX_PIXELS, ModelUnavailable
from .analysis_timing import (AnalysisTiming, PIXAI, active, count, cuda_copy, cuda_interval,
                              device_used, pillow_reads, ram_peak, span, torch_peak)
from .files import open_original, quick_record, signature
from .pixai_assets import WEIGHTS, official_assets
from .raster import (ALLOWED_PIL, RasterDecodeError, RasterLimitError, guard_dimensions,
                     guard_file, reduced_image)


KIND_MAP = {
    "general": "visual", "character": "character", "copyright": "anime",
    "style": "style", "meta": "meta", "rating": "rating",
}


class BoundedAttention:
    def __init__(self, torch):
        self.torch = torch
        self.functional = torch.nn.functional
        self.full_attention = True

    def __getattr__(self, name):
        return getattr(self.functional, name)

    def scaled_dot_product_attention(self, query, key, value):
        # Exact per-query attention with the full set of keys, in bounded slices.
        attention = self.functional.scaled_dot_product_attention
        if query.shape[-2] <= 768:
            return attention(query, key, value)
        if query.is_cuda and self.full_attention:
            cuda = self.torch.backends.cuda
            params = cuda.SDPAParams(query, key, value, None, 0.0, False, False)
            if cuda.can_use_efficient_attention(params):
                kernel = self.torch.nn.attention
                try:
                    # Pin the efficient kernel. Unblocked math attention would exceed the session's VRAM budget.
                    with kernel.sdpa_kernel(kernel.SDPBackend.EFFICIENT_ATTENTION):
                        return attention(query, key, value)
                except RuntimeError:
                    self.full_attention = False
        return self.torch.cat(
            [attention(block, key, value) for block in query.split(384, dim=-2)], dim=-2
        )


def interpret(scores, tags, groups, thresholds):
    labels = []
    uncertain = False
    start = 0
    for category, count in groups:
        end = start + count
        threshold = thresholds[category]
        for name, raw in zip(tags[start:end], scores[start:end], strict=True):
            value = float(raw)
            if not math.isfinite(value) or not 0 <= value <= 1:
                raise ValueError("PixAI devolvió una puntuación inválida.")
            if value > threshold:
                labels.append((KIND_MAP[category], name, value))
            elif category in ("copyright", "character") and threshold - 0.035 <= value:
                uncertain = True
        start = end
    if start != len(scores):
        raise ValueError("El tamaño de la salida no coincide con el vocabulario oficial.")
    return labels, uncertain or not any(kind == "visual" for kind, _, _ in labels)


def prepare_pixels(stream, file_size, processor, diagnostic=None):
    if diagnostic is not None:
        diagnostic["phase"] = "decode"
    guard_file(file_size)
    try:
        with ExitStack() as images:
            with span("read", PIXAI):
                image = images.enter_context(Image.open(stream, formats=ALLOWED_PIL))
                if diagnostic is not None:
                    diagnostic.update(format=image.format, pixels=image.width * image.height)
                guard_dimensions(image.width, image.height)
                small = image.width * image.height <= MAX_PIXELS
            if small:
                if diagnostic is not None:
                    diagnostic["phase"] = "prepare"
                with span("prepare", PIXAI), pillow_reads(image, PIXAI):
                    return processor.preprocess(image, return_tensors="pt")["pixel_values"]
    except Image.DecompressionBombError as error:
        raise RasterLimitError("Las dimensiones exceden el presupuesto de decodificación segura.") from error
    except (OSError, SyntaxError):
        # The reduced decoder also supports files that Pillow cannot identify.
        pass

    # Keep extra detail for the official resize, padding and normalization at model input size.
    maximum = processor.size * 2
    if diagnostic is not None:
        diagnostic["phase"] = "decode"
    with ExitStack() as images:
        with span("read", PIXAI):
            raster = images.enter_context(reduced_image(stream, file_size, (maximum, maximum), orient=False))
        if diagnostic is not None:
            diagnostic["phase"] = "prepare"
        with span("prepare", PIXAI):
            return processor.preprocess(raster, return_tensors="pt")["pixel_values"]


class LocalPixai:
    def __init__(self, location: Path, prefer_cuda: bool, thresholds: dict[str, float]):
        configuration, preprocessing = official_assets()
        try:
            import torch
            from .pixai_official import tagger_pipeline as official
        except (ImportError, OSError) as error:
            raise ModelUnavailable("Instala las dependencias de PixAI descritas en el README.") from error
        self.torch = torch
        torch.set_num_threads(3)
        torch.set_num_interop_threads(1)
        self.cuda = prefer_cuda and torch.cuda.is_available()
        self.device = torch.device("cuda:0" if self.cuda else "cpu")
        expected_weights = location / WEIGHTS
        with open_original(expected_weights):
            pass
        if self.cuda:
            free, total = torch.cuda.mem_get_info(self.device)
            budget = min(int(total * 0.80), free - 384 * 1024 ** 2)
            if budget < 2.7 * 1024 ** 3:
                raise ModelUnavailable("VRAM libre insuficiente para PixAI. Cierra otras cargas de GPU o prueba Solo CPU.")
            torch.cuda.set_per_process_memory_fraction(budget / total, self.device)
            torch.backends.cuda.matmul.allow_tf32 = False
            torch.backends.cudnn.allow_tf32 = False

        self.attention = official.F = BoundedAttention(torch)
        configured = official.ViTDetClsConfig.from_dict(configuration)
        self.model = official.ViTDetCls.from_pretrained(
            str(location), config=configured, local_files_only=True, use_safetensors=True,
            dtype=torch.float32,
        ).eval()
        with span("transfer" if self.cuda else "load", PIXAI):
            self.model.to(self.device)
        torch_peak(torch, self.device, "VRAM PyTorch · PixAI")
        self.processor = official.RescalePadProcessor(size=preprocessing["size"])
        self.tags = configured.tags
        self.groups = configured.tags_split
        self.thresholds = thresholds

    def describe(self):
        return {
            "device": "CUDA" if self.cuda else "CPU",
            "detail": self.torch.cuda.get_device_name(self.device) if self.cuda else "FP32",
            "runtime": str(self.torch.__version__),
        }

    def predict(self, path: Path, expected: tuple, diagnostic=None) -> dict:
        start = perf_counter()
        torch = self.torch
        try:
            attention = (
                torch.nn.attention.sdpa_kernel([
                    torch.nn.attention.SDPBackend.EFFICIENT_ATTENTION,
                    torch.nn.attention.SDPBackend.MATH,
                ]) if self.cuda else nullcontext()
            )
            if diagnostic is not None:
                diagnostic["phase"] = "read"
            with ExitStack() as original:
                with span("read", PIXAI):
                    stream, info = original.enter_context(open_original(path))
                    if diagnostic is not None:
                        diagnostic["bytes"] = info.size
                    if signature(info) != expected:
                        if diagnostic is not None:
                            diagnostic["phase"] = "changed"
                        raise OSError("El archivo cambió después de seleccionarse o indexarse.")
                with torch.inference_mode():
                    pixels = prepare_pixels(stream, info.size, self.processor, diagnostic)
                if diagnostic is not None:
                    diagnostic.update(input=(pixels.shape[-1], pixels.shape[-2]), phase="read")
                with span("read", PIXAI):
                    if signature(quick_record(path)) != expected:
                        if diagnostic is not None:
                            diagnostic["phase"] = "changed"
                        raise OSError("El archivo cambió durante la preparación.")
            if diagnostic is not None:
                diagnostic["phase"] = "transfer"

            if self.cuda:
                torch.cuda.reset_peak_memory_stats(self.device)
            with torch.inference_mode(), attention:
                with span("transfer" if self.cuda else "prepare", PIXAI):
                    pixels = pixels.to(self.device, dtype=torch.float32)
                if diagnostic is not None:
                    diagnostic["phase"] = "inference"
                count(PIXAI, "calls")
                device_used(PIXAI, "CUDA" if self.cuda else "CPU")
                with cuda_interval(torch, self.device, PIXAI, "gpu_forward"):
                    raw = self.model(pixels)
                if diagnostic is not None:
                    diagnostic["phase"] = "output"
                scores = cuda_copy(raw.float().sigmoid(), PIXAI)[0].tolist()
            peak = torch.cuda.max_memory_reserved(self.device) if self.cuda else None
            if (trace := active()) is not None:
                trace.peak("VRAM PyTorch · PixAI", peak)
        except torch.OutOfMemoryError as error:
            if diagnostic is not None:
                diagnostic["phase"] = "memory"
            raise ModelUnavailable("PixAI agotó la memoria. Selecciona Solo CPU para una prueba de una imagen.") from error
        if diagnostic is not None:
            diagnostic["phase"] = "post"
            diagnostic["attention_disabled"] = not self.attention.full_attention
        with span("post", PIXAI):
            labels, uncertain = interpret(scores, self.tags, self.groups, self.thresholds)
        return {"labels": labels, "uncertain": uncertain,
                "peak": peak, "elapsed_ms": (perf_counter() - start) * 1000}


def main():
    output = sys.stdout

    def send(payload):
        print(json.dumps(payload, ensure_ascii=True, allow_nan=False), file=output, flush=True)

    measuring = False

    def reply(call, stage, fatal_on_error=False):
        trace = AnalysisTiming() if measuring else None
        diagnostic = {} if measuring else None
        try:
            with trace.activate() if trace is not None else nullcontext(), redirect_stdout(sys.stderr):
                with span(stage, PIXAI):
                    result = call(diagnostic)
        except Exception as exc:
            result = {"error": str(exc) or type(exc).__name__,
                      "fatal": fatal_on_error or isinstance(exc, ModelUnavailable)}
            if diagnostic is not None:
                category = diagnostic.get("phase", stage)
                if isinstance(exc, (RasterLimitError, RasterDecodeError, PermissionError, FileNotFoundError, MemoryError)):
                    category = next(label for kind, label in (
                        (RasterLimitError, "raster_limit"), (RasterDecodeError, "decode"),
                        (PermissionError, "permission"), (FileNotFoundError, "absent"), (MemoryError, "memory"),
                    ) if isinstance(exc, kind))
                diagnostic["error"] = category
        if trace is not None:
            diagnostic.pop("phase", None)
            result["diagnostic"] = diagnostic
            if stage == "load":
                trace.peak("RAM proceso · PixAI", ram_peak())
            result["timing"] = trace.remote_payload()
        send(result)
        return not result.get("fatal")

    def open_model(_diagnostic):
        nonlocal model
        model = LocalPixai(Path(settings["location"]), settings["prefer_cuda"], settings["thresholds"])
        return model.describe()

    model = None
    try:
        settings = json.loads(sys.stdin.readline())
        measuring = settings.get("timing", False)
    except Exception as exc:
        send({"error": str(exc) or type(exc).__name__, "fatal": True})
        return 1
    if not reply(open_model, "load", fatal_on_error=True):
        return 1

    def predict(line, diagnostic):
        request = json.loads(line)
        return model.predict(Path(request["path"]), tuple(request["signature"]), diagnostic)

    for line in sys.stdin:
        if measuring and line.strip() == '"memory"':
            send({"peak_ram": ram_peak()})
            continue
        if not reply(lambda diagnostic: predict(line, diagnostic), "inference"):
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
