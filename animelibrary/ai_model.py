import csv
import json
import math
import os
import re
import stat
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from PIL import Image

from .analysis_timing import WD, count, device_used, loading, pillow_reads, span, timed
from .config import AppPaths
from .files import is_link, open_original, quick_record, require_plain_directory, signature
from .tag_store import AI_SOURCE, MODEL_NAMES, PIXAI_SOURCE
from .tagging import TagSuggestion


MODEL_NAME = "wd-swinv2-tagger-v3"
MODEL_FILES = ("model.onnx", "selected_tags.csv")
WD_SELECTION = f"{MODEL_NAME}.active.json"
WD_VERSIONS = f"{MODEL_NAME}-versions"
CATEGORIES = {0: "visual", 4: "character"}
MAX_PIXELS = 32_000_000
PIXAI_THRESHOLDS = {
    "general": 0.17, "character": 0.27, "copyright": 0.24,
    "style": 0.15, "meta": 0.17, "rating": 0.41,
}


PIXAI_PRECISIONS = {"fp32": "FP32", "fp16": "FP16 mixto"}


class ModelUnavailable(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class AiOptions:
    device: str = "auto"
    general: float = 0.35
    character: float = 0.85
    batch: int = 2
    model: str = AI_SOURCE
    pixai_general: float = PIXAI_THRESHOLDS["general"]
    pixai_character: float = PIXAI_THRESHOLDS["character"]
    pixai_copyright: float = PIXAI_THRESHOLDS["copyright"]
    pixai_style: float = PIXAI_THRESHOLDS["style"]
    pixai_meta: float = PIXAI_THRESHOLDS["meta"]
    pixai_rating: float = PIXAI_THRESHOLDS["rating"]
    pixai_precision: str = "fp32"

    @property
    def pixai_thresholds(self) -> dict[str, float]:
        return {category: getattr(self, f"pixai_{category}") for category in PIXAI_THRESHOLDS}

    def __post_init__(self):
        if (
            self.device not in ("auto", "cpu") or self.pixai_precision not in PIXAI_PRECISIONS or
            not 0.01 <= self.general <= 0.99 or not 0.01 <= self.character <= 0.99 or
            self.batch not in (1, 2, 4) or self.model not in MODEL_NAMES or
            not all(0.01 <= value <= 0.99 for value in self.pixai_thresholds.values())
        ):
            raise ValueError("La configuración de IA contiene valores fuera del rango.")


@dataclass(frozen=True, slots=True)
class Bundle:
    path: Path
    fingerprint: str
    source: str = AI_SOURCE
    revision: str | None = None

    def key(self, options: AiOptions) -> str:
        if self.source == AI_SOURCE:
            model = f"{MODEL_NAME}@{self.revision}" if self.revision else MODEL_NAME
            return f"{model}:1:{self.fingerprint}:{options.general:.3f}:{options.character:.3f}"
        thresholds = ":".join(f"{value:.3f}" for value in options.pixai_thresholds.values())
        return f"{PIXAI_SOURCE}:1:{self.fingerprint}:{thresholds}"


def read_options(paths: AppPaths) -> AiOptions:
    try:
        payload = json.loads(paths.ai_settings.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return AiOptions(model=PIXAI_SOURCE)
    model = payload.get("model")
    if not isinstance(model, str) or model not in MODEL_NAMES:
        payload["model"] = PIXAI_SOURCE
    return AiOptions(**payload)


def load_options(paths: AppPaths) -> AiOptions:
    options = read_options(paths)
    if not paths.database.is_file():
        return options
    from .database import connect
    from .threshold_profiles import AI_FIELDS, active, values_for
    with closing(connect(paths.database)) as conn:
        current = active(conn)
        if current is None:
            return options
        values = values_for(conn, current["id"])
    return replace(options, **{key: values[key] for key in AI_FIELDS})


def save_options(paths: AppPaths, options: AiOptions) -> None:
    scratch = None
    try:
        with NamedTemporaryFile(dir=paths.data, encoding="utf-8", mode="w", delete=False) as stream:
            scratch = Path(stream.name)
            json.dump(asdict(options), stream)
        os.replace(scratch, paths.ai_settings)
    finally:
        if scratch is not None:
            scratch.unlink(missing_ok=True)


def _regular(path: Path) -> os.stat_result:
    info = path.lstat()
    if is_link(info) or not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Se esperaba un archivo regular: {path.name}")
    return info


def wd_selection(paths):
    pointer = paths.models / WD_SELECTION
    if not pointer.exists():
        return {"active": None}
    _regular(pointer)
    data = json.loads(pointer.read_text(encoding="utf-8"))
    if set(data) != {"active", "previous"} or any(
        value is not None and (not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{40}", value))
        for value in data.values()
    ):
        raise ValueError("El registro de versiones de WD no es válido.")
    return data


def load_bundle(paths: AppPaths) -> Bundle | None:
    return load_wd_version(paths, wd_selection(paths)["active"])


def load_wd_version(paths, revision):
    if revision is not None:
        require_plain_directory(paths.models / WD_VERSIONS)
    folder = paths.models / MODEL_NAME if revision is None else paths.models / WD_VERSIONS / revision
    if not folder.exists():
        return None
    require_plain_directory(folder)
    _regular(folder / "manifest.json")
    data = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    for filename in MODEL_FILES:
        info = _regular(folder / filename)
        if info.st_size != data["sizes"][filename] or info.st_mtime_ns != data["times"][filename]:
            raise ValueError("Los archivos del modelo cambiaron después de importarse.")
    return Bundle(folder, data["fingerprint"], revision=revision)


def _read_labels(path: Path) -> tuple[tuple[str, int], ...]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.DictReader(stream)
        labels = tuple((row["name"], int(row["category"])) for row in rows)
    if not labels or not any(category == 0 for _, category in labels):
        raise ValueError("El CSV no contiene etiquetas generales de WD Tagger.")
    return labels


def import_bundle(paths: AppPaths, folder: Path) -> Bundle:
    existing = load_bundle(paths)
    if existing is not None:
        return existing

    require_plain_directory(folder)
    _regular(folder / MODEL_FILES[0])
    if _regular(folder / MODEL_FILES[1]).st_size > 8 * 1024 * 1024:
        raise ValueError("El CSV de etiquetas supera 8 MiB.")
    _read_labels(folder / MODEL_FILES[1])
    require_plain_directory(paths.data)
    paths.models.mkdir(exist_ok=True)
    require_plain_directory(paths.models)
    destination = paths.models / MODEL_NAME
    with TemporaryDirectory(dir=paths.models, prefix="import-") as staging:
        ready = Path(staging) / MODEL_NAME
        ready.mkdir()
        fingerprint = sha256()
        for filename in MODEL_FILES:
            fingerprint.update(filename.encode("ascii") + b"\0")
            with open_original(folder / filename) as (incoming, record), (ready / filename).open("xb") as out:
                if not record.size:
                    raise ValueError(f"El archivo está vacío: {filename}")
                while block := incoming.read(1024 * 1024):
                    fingerprint.update(block)
                    out.write(block)
        data = {
            "sizes": {name: (ready / name).stat().st_size for name in MODEL_FILES},
            "times": {name: (ready / name).stat().st_mtime_ns for name in MODEL_FILES},
            "fingerprint": fingerprint.hexdigest(),
        }
        (ready / "manifest.json").write_text(json.dumps(data), encoding="utf-8")
        ready.rename(destination)
    return Bundle(destination, data["fingerprint"])


class WdModel:
    def __init__(self, bundle: Bundle, options: AiOptions):
        try:
            import numpy
            import onnxruntime
        except (ImportError, OSError) as error:
            raise RuntimeError("Instala las dependencias de IA indicadas en el README.") from error
        onnxruntime.disable_telemetry_events()
        self.np = numpy
        self.ort = onnxruntime
        self.options = options
        self.labels = _read_labels(bundle.path / MODEL_FILES[1])
        self.path = bundle.path / MODEL_FILES[0]
        self.session_options = self.ort.SessionOptions()
        self.session_options.intra_op_num_threads = 3
        self.session_options.inter_op_num_threads = 1
        self.session_options.enable_cpu_mem_arena = False
        self.session = self._open(options.device == "auto")
        input_node, = self.session.get_inputs()
        output_node, = self.session.get_outputs()
        shape = input_node.shape
        if (
            input_node.type != "tensor(float)" or len(shape) != 4 or shape[-1] != 3 or
            not isinstance(shape[1], int) or shape[1] != shape[2] or not 16 <= shape[1] <= 1024 or
            isinstance(shape[0], int) and shape[0] != 1
        ):
            raise ValueError("El modelo debe admitir una imagen NHWC cuadrada de tres canales.")
        if len(output_node.shape) != 2 or (
            isinstance(output_node.shape[1], int) and output_node.shape[1] != len(self.labels)
        ):
            raise ValueError("El número de salidas del modelo no coincide con el CSV.")
        self.input_name, self.output_name, self.side = input_node.name, output_node.name, shape[1]

    @property
    def device(self) -> str:
        return "CUDA" if "CUDAExecutionProvider" in self.session.get_providers() else "CPU"

    def close(self) -> None:
        self.session = None

    def _open(self, try_cuda: bool):
        providers = ["CPUExecutionProvider"]
        if try_cuda and "CUDAExecutionProvider" in self.ort.get_available_providers():
            try:
                self.ort.preload_dlls()
                return self.ort.InferenceSession(
                    str(self.path), self.session_options,
                    providers=[("CUDAExecutionProvider", {
                        "gpu_mem_limit": 2 * 1024 ** 3,
                        "arena_extend_strategy": "kSameAsRequested",
                        "cudnn_conv_algo_search": "HEURISTIC",
                    }), *providers],
                )
            except Exception:
                pass
        return self.ort.InferenceSession(str(self.path), self.session_options, providers=providers)

    @timed("read", WD)
    def _prepare(self, path: Path, indexed_signature: tuple):
        with open_original(path) as (stream, record):
            if signature(record) != indexed_signature:
                raise OSError("El archivo cambió. Escanea la carpeta antes de volver a etiquetarlo.")
            with Image.open(stream) as image:
                if image.width * image.height > MAX_PIXELS:
                    raise ValueError("La imagen supera los 32 megapíxeles admitidos para IA.")
                with span("prepare", WD), pillow_reads(image, WD):
                    scale = self.side / max(image.size)
                    fit = tuple(max(1, round(dimension * scale)) for dimension in image.size)
                    with image.resize(fit, Image.Resampling.BICUBIC) as resized, \
                            resized.convert("RGBA") as foreground, \
                            Image.new("RGB", (self.side, self.side), "white") as square:
                        offset = (self.side - foreground.width) // 2, (self.side - foreground.height) // 2
                        square.paste(foreground, offset, foreground.getchannel("A"))
                        array = self.np.asarray(square, dtype=self.np.float32)
            if signature(quick_record(path)) != indexed_signature:
                raise OSError("El archivo cambió durante la preparación para IA.")
        with span("prepare", WD):
            return self.np.ascontiguousarray(array[None, :, :, ::-1])

    def _forward(self, data):
        backend = self.device
        count(WD, "calls")
        device_used(WD, backend)
        with span("runtime" if backend == "CUDA" else "inference", WD):
            return self.session.run([self.output_name], {self.input_name: data})[0][0]

    def predict(self, path: Path, indexed_signature: tuple) -> tuple[list[TagSuggestion], bool]:
        data = self._prepare(path, indexed_signature)
        try:
            scores = self._forward(data)
        except Exception:
            if self.device != "CUDA":
                raise
            with loading(WD):
                self.session = None
                self.session = self._open(False)
            scores = self._forward(data)
        if len(scores) != len(self.labels):
            raise ValueError("La salida del modelo no coincide con las etiquetas esperadas.")

        labels = []
        for (name, category), raw in zip(self.labels, scores, strict=True):
            score = float(raw)
            if not math.isfinite(score) or not 0 <= score <= 1:
                raise ValueError("El modelo devolvió una confianza inválida.")
            threshold = self.options.character if category == 4 else self.options.general
            if category in CATEGORIES and score >= threshold:
                labels.append(TagSuggestion(CATEGORIES[category], name, AI_SOURCE, score))
        strong_general = any(label.kind == "visual" and label.confidence >= 0.50 for label in labels)
        ambiguous_character = any(
            category == 4 and self.options.character - 0.15 <= float(score) < self.options.character
            for (_, category), score in zip(self.labels, scores, strict=True)
        )
        return labels, not strong_general or ambiguous_character
