"""Exclusive wall time and separate diagnostic counters for a single analysis."""
from collections import defaultdict
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from time import perf_counter_ns


SIGLIP = "SigLIP 2"
PIXAI = "PixAI v1.0"
WD = "WD SwinV2 v3"
FACES = "YuNet / SFace"
OTHER = ("other", "")
_ACTIVE = ContextVar("analysis_timing", default=None)
_NULL = nullcontext()
NS = 1_000_000_000

STAGES = {
    "queue": "Cola de inicio",
    "setup": "Configuración",
    "discover": "Descubrimiento",
    "index": "Indexación y verificación",
    "read": "Lectura y decodificación",
    "prepare": "Preprocesamiento",
    "load": "Carga e inicialización",
    "transfer": "Transferencia a dispositivo",
    "inference": "Inferencia y cálculo",
    "runtime": "Inferencia, copias y espera del proveedor",
    "sync": "Sincronización y copia de salida CUDA",
    "post": "Interpretación de resultados",
    "sqlite_read": "SQLite · consultas",
    "sqlite_write": "SQLite · persistencia",
    "reviews": "Reconstrucción de propuestas en SQLite",
    "match": "Comparación facial y búsqueda en SQLite",
    "wait_read": "Espera de lectores del indexador",
    "wait_pause": "Espera durante pausa",
    "confirm": "Espera de confirmación",
    "ipc": "Cola, intercambio y espera de PixAI",
    "progress": "Emisión de progreso",
    "log": "Emisión del registro",
    "cleanup": "Cierre de recursos",
    "other": "Tiempo no atribuido",
}

COUNTS = {
    "scope": "imágenes en el alcance",
    "eligible": "imágenes elegibles",
    "omitted": "sin trabajo pendiente u omitidas",
    "encountered": "archivos encontrados",
    "directories": "directorios visitados",
    "indexed": "imágenes indexadas",
    "new": "nuevas",
    "modified": "modificadas",
    "unchanged": "con huella reutilizada",
    "attempted": "imágenes intentadas",
    "images": "imágenes procesadas",
    "calls": "llamadas de inferencia",
    "fp16_calls": "inferencias FP16 mixto",
    "fp32_calls": "inferencias FP32",
    "text_calls": "llamadas de codificación de texto",
    "loads": "cargas",
    "typed": "tipos guardados",
    "general": "imágenes con etiquetas generales",
    "reused": "resultados reutilizados",
    "copies": "copias exactas reutilizadas",
    "pending": "pendientes de modelo",
    "errors": "errores",
    "faces": "rostros guardados",
    "stored": "resultados guardados",
    "events": "eventos",
}

DETAILS = {
    "load_total": "carga total, incluidas transferencias y espera de inicio",
    "headers": "Lectores · cabeceras acumuladas",
    "hashing": "Lectores · huellas acumuladas",
    "gpu_image": "CUDA · codificador visual en stream",
    "gpu_forward": "CUDA · ejecución del modelo en stream",
}


@dataclass(frozen=True, slots=True)
class AnalysisReport:
    started_ns: int
    ended_ns: int
    stages: tuple
    counts: tuple
    details: tuple
    devices: tuple
    peaks: tuple
    pixai: dict | None = None

    @property
    def total_ns(self):
        return self.ended_ns - self.started_ns


class AnalysisTiming:
    def __init__(self, *, queued_ns=None, clock=perf_counter_ns):
        self.clock = clock
        now = clock()
        self.started = now if queued_ns is None else min(queued_ns, now)
        self.last = now
        self.stage = OTHER
        self.stages = defaultdict(int, {("queue", ""): now - self.started})
        self.counts = defaultdict(int)
        self.details = defaultdict(lambda: [0, 0])
        self.devices = set()
        self.peaks = {}
        self.pixai = None
        self.cuda_events = {}
        self.cuda_pending = set()
        self.cuda_disabled = set()

    @contextmanager
    def activate(self):
        token = _ACTIVE.set(self)
        try:
            yield self
        finally:
            _ACTIVE.reset(token)

    def _switch(self, stage):
        now = self.clock()
        self.stages[self.stage] += now - self.last
        self.last, self.stage = now, stage

    @contextmanager
    def section(self, name, model=""):
        previous = self.stage
        self._switch((name, model))
        try:
            yield
        finally:
            self._switch(previous)

    def detail(self, name, model, elapsed_ns):
        entry = self.details[name, model]
        entry[0] += 1
        entry[1] += max(0, elapsed_ns)

    def peak(self, name, size):
        if size is not None:
            self.peaks[name] = max(self.peaks.get(name, 0), size)

    def snapshot(self):
        end = self.clock()
        buckets = dict(self.stages)
        buckets[self.stage] = buckets.get(self.stage, 0) + end - self.last
        return AnalysisReport(
            self.started, end, tuple((name, model, value) for (name, model), value in buckets.items() if value),
            tuple((model, name, value) for (model, name), value in sorted(self.counts.items()) if value or
                  name in ("scope", "eligible", "omitted", "images", "calls", "errors")),
            tuple((name, model, *value) for (name, model), value in self.details.items()),
            tuple(sorted(self.devices)), tuple(sorted(self.peaks.items())),
            self.pixai.summary() if self.pixai is not None else None,
        )

    def remote_payload(self):
        report = self.snapshot()
        return report.stages, report.counts, report.details, report.devices, report.peaks

    def ingest_remote(self, payload, budget_ns):
        stages, counts, details, devices, peaks = payload
        key = ("ipc", PIXAI)
        remaining = min(budget_ns, self.stages[key])
        for name, model, value in stages:
            if name in STAGES and model == PIXAI and name not in ("ipc", "other"):
                elapsed = min(remaining, max(0, value))
                self.stages[key] -= elapsed
                self.stages[name, model] += elapsed
                remaining -= elapsed
        for model, name, value in counts:
            self.counts[model, name] += value
        for name, model, samples, value in details:
            entry = self.details[name, model]
            entry[0] += samples
            entry[1] += value
        self.devices.update(map(tuple, devices))
        for name, value in peaks:
            self.peak(name, value)


def active():
    return _ACTIVE.get()


def span(name, model=""):
    trace = active()
    return trace.section(name, model) if trace is not None else _NULL


@contextmanager
def pillow_reads(image, model):
    """Time Pillow's lazy decoding at its original call sites for this image only."""
    trace = active()
    if trace is None:
        yield
        return
    inherited = "load" not in vars(image)
    load = image.load

    def read(*args, **kwargs):
        with trace.section("read", model):
            return load(*args, **kwargs)

    image.load = read
    try:
        yield
    finally:
        if inherited:
            del image.load
        else:
            image.load = load


def timed(name, model=""):
    def decorate(function):
        @wraps(function)
        def wrapped(*args, **kwargs):
            with span(name, model):
                return function(*args, **kwargs)
        return wrapped
    return decorate


@contextmanager
def loading(model):
    trace = active()
    if trace is None:
        yield
        return
    trace.counts[model, "loads"] += 1
    start = trace.clock()
    try:
        with trace.section("load", model):
            yield
    finally:
        trace.detail("load_total", model, trace.clock() - start)


def count(model, name, value=1):
    if (trace := active()) is not None:
        trace.counts[model, name] += value


def device_used(model, device):
    if device and (trace := active()) is not None:
        trace.devices.add((model, device))


@contextmanager
def cuda_interval(torch, target, model, detail):
    trace = active()
    key = (detail, model)
    if trace is None or not str(target).startswith("cuda") or key in trace.cuda_disabled:
        yield
        return
    events = None
    try:
        if key not in trace.cuda_events:
            trace.cuda_events[key] = tuple(torch.cuda.Event(enable_timing=True) for _ in range(2))
        events = trace.cuda_events[key]
        trace.cuda_pending.discard(key)
        events[0].record(torch.cuda.current_stream(device=target))
    except (RuntimeError, OSError):
        trace.cuda_disabled.add(key)
        events = None
    try:
        yield
    finally:
        if events is not None:
            try:
                events[1].record(torch.cuda.current_stream(device=target))
                trace.cuda_pending.add(key)
            except (RuntimeError, OSError):
                trace.cuda_disabled.add(key)


def cuda_copy(tensor, model):
    """Measure the existing blocking copy and read completed events without adding a barrier."""
    if not tensor.is_cuda or (trace := active()) is None:
        return tensor.cpu()
    with trace.section("sync", model):
        output = tensor.cpu()
    for key in tuple(trace.cuda_pending):
        if key[1] != model:
            continue
        trace.cuda_pending.discard(key)
        try:
            start, end = trace.cuda_events[key]
            if end.query():
                trace.detail(*key, int(start.elapsed_time(end) * 1_000_000))
        except (RuntimeError, OSError):
            trace.cuda_disabled.add(key)
    return output


def torch_peak(torch, device, key):
    if (trace := active()) is not None and str(device).startswith("cuda"):
        try:
            trace.peak(key, torch.cuda.max_memory_reserved(device))
        except (RuntimeError, OSError):
            pass


def ram_peak():
    """Windows lifetime working-set high-water mark, including native allocations."""
    import sys
    if sys.platform != "win32":
        return None
    import ctypes as ct
    from ctypes import wintypes as win

    class Counters(ct.Structure):
        _fields_ = [("size", win.DWORD), ("faults", win.DWORD)] + [
            (name, ct.c_size_t) for name in (
                "peak", "current", "peak_paged", "paged", "peak_nonpaged", "nonpaged", "page", "peak_page",
            )
        ]

    try:
        kernel = ct.WinDLL("kernel32")
        process_info = ct.WinDLL("psapi").GetProcessMemoryInfo
        kernel.GetCurrentProcess.restype = win.HANDLE
        process_info.argtypes = win.HANDLE, ct.POINTER(Counters), win.DWORD
        process_info.restype = win.BOOL
        handle = kernel.GetCurrentProcess()
        values = Counters()
        values.size = ct.sizeof(values)
        return values.peak if process_info(handle, ct.byref(values), values.size) else None
    except OSError:
        return None
