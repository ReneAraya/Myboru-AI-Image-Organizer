"""Path-free PixAI measurements, with optional GPU telemetry outside the inference loop."""
import os
import re
import subprocess
from array import array
from collections import Counter
from hashlib import sha256
from json import dumps
from math import ceil, isfinite
from shutil import which
from threading import Event, Lock, Thread


FORMATS = frozenset(("JPEG", "PNG", "WEBP", "GIF", "BMP", "TIFF", "ICO", "AVIF", "DIB"))
ERRORS = {
    "load": "Carga o inicialización",
    "ipc_closed": "Proceso o canal local cerrado",
    "ipc_timeout": "Tiempo de espera del proceso local",
    "ipc_protocol": "Respuesta inválida del proceso local",
    "absent": "Archivo no disponible",
    "permission": "Acceso denegado",
    "changed": "Firma del archivo cambió",
    "read": "Lectura del archivo",
    "copy_read": "Lectura o verificación de copia exacta",
    "decode": "Formato o decodificación",
    "raster_limit": "Límite de decodificación",
    "prepare": "Preprocesamiento",
    "transfer": "Transferencia al dispositivo",
    "inference": "Ejecución del modelo",
    "output": "Copia o lectura de la salida",
    "post": "Interpretación de resultados",
    "memory": "Memoria insuficiente",
    "sqlite": "Operación SQLite durante el etiquetado",
    "unknown": "Origen no determinado",
}
GPU_FIELDS = {
    "clocks.sm": "Frecuencia SM (MHz)",
    "temperature.gpu": "Temperatura (°C)",
    "power.draw": "Potencia (W)",
    "utilization.gpu": "Utilización (%)",
    "memory.used": "VRAM total usada (MiB)",
}
GPU_INTERVAL_S = 12


def _distribution(values, unit):
    values = sorted(values)
    if not values:
        return None
    quantiles = tuple(values[ceil(len(values) * percent) - 1] / unit for percent in (.5, .9, .95, .99))
    return len(values), values[0] / unit, *quantiles, values[-1] / unit


class PixaiDiagnostics:
    def __init__(self):
        self.errors = Counter()
        self.formats = Counter()
        self.by_format = Counter()
        self.read_by_format = Counter()
        self.input_shapes = Counter()
        self.attention_observed = 0
        self.attention_disabled = 0
        self.attention_first_disabled = None
        self.configurations = set()
        self.precisions = Counter()
        self.fallbacks = 0
        self.wall_ns = array("Q")
        self.failed_ns = array("Q")
        self.stream_ns = array("Q")
        self.prepare_ns = array("Q")
        self.bytes = array("Q")
        self.pixels = array("Q")
        self.gpu = None

    def configure(self, revision, options, device, runtime):
        config = dumps((revision, options.device, options.pixai_thresholds, options.pixai_precision, 1), sort_keys=True)
        stamp = sha256(config.encode()).hexdigest()[:12]
        runtime = runtime if re.fullmatch(r"[0-9A-Za-z.+_-]{1,40}", runtime) else "desconocido"
        self.configurations.add((revision[:12], stamp, options.device, device, runtime, options.pixai_precision))

    def error(self, key):
        self.errors[key if key in ERRORS else "unknown"] += 1

    def record(self, elapsed_ns, timing, metadata, *, failed=False):
        if metadata.get("precision_fallback"):
            self.fallbacks += 1
        if not failed and (precision := metadata.get("precision")) in ("fp32", "fp16"):
            self.precisions[precision] += 1
        if failed:
            self.failed_ns.append(elapsed_ns)
            return
        # The sentinel preserves positions for calls without a CUDA interval.
        stream = sum(value for name, _, _, value in timing[2] if name == "gpu_forward") if timing else 0
        read = sum(value for name, _, value in timing[0] if name == "read") if timing else 0
        prepare = sum(value for name, _, value in timing[0] if name == "prepare") if timing else 0
        self.wall_ns.append(elapsed_ns)
        self.stream_ns.append(stream)
        self.prepare_ns.append(read + prepare)
        if pixel_count := metadata.get("pixels"):
            self.pixels.append(pixel_count)
        if size := metadata.get("bytes"):
            self.bytes.append(size)
            kind = metadata.get("format")
            kind = kind if kind in FORMATS else "Desconocido"
            self.formats[kind] += 1
            self.by_format[kind] += elapsed_ns
            self.read_by_format[kind] += read
        if shape := metadata.get("input"):
            self.input_shapes[tuple(shape)] += 1
        if "attention_disabled" in metadata:
            self.attention_observed += 1
            if metadata["attention_disabled"]:
                self.attention_disabled += 1
                if self.attention_first_disabled is None:
                    self.attention_first_disabled = len(self.wall_ns)

    def summary(self):
        count = len(self.wall_ns)
        calls_ms = _distribution(self.wall_ns, 1e6)
        cutoff = 2 * calls_ms[-3] * 1e6 if calls_ms else 0
        above_2p95 = sum(value > cutoff for value in self.wall_ns)
        thirds = []
        for index, title in enumerate(("Inicio", "Mitad", "Final")):
            start, stop = (count * index + 2) // 3, (count * (index + 1) + 2) // 3
            calls = stop - start
            if calls:
                stream = [value for value in self.stream_ns[start:stop] if value]
                thirds.append((title, calls, sum(self.wall_ns[start:stop]) / calls / 1e6,
                               sum(stream) / len(stream) / 1e6 if stream else None,
                               sum(self.prepare_ns[start:stop]) / calls / 1e6))
        return {
            "call_ms": calls_ms,
            "failed_ms": _distribution(self.failed_ns, 1e6),
            "stream_ms": _distribution((value for value in self.stream_ns if value), 1e6),
            "file_mib": _distribution(self.bytes, 2**20),
            "source_mpx": _distribution(self.pixels, 1e6),
            "above_2p95": above_2p95,
            "thirds": tuple(thirds),
            "formats": tuple((key, count, self.by_format[key] / count / 1e6,
                              self.read_by_format[key] / count / 1e6)
                             for key, count in sorted(self.formats.items())),
            "input_shapes": tuple((width, height, count)
                                  for (width, height), count in sorted(self.input_shapes.items())),
            "configurations": tuple(sorted(self.configurations)),
            "precisions": tuple(sorted(self.precisions.items())),
            "precision_fallbacks": self.fallbacks,
            "errors": tuple(sorted(self.errors.items())),
            "attention": (self.attention_observed, self.attention_disabled, self.attention_first_disabled),
            "gpu": self.gpu.summary() if self.gpu is not None else None,
        }


def _number(raw):
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if isfinite(value) and value >= 0 else None


class NvidiaTelemetry:
    def __init__(self, worker_pid):
        self.worker_pid = worker_pid
        self.stopped = Event()
        self.lock = Lock()
        self.readings = {name: [0, None, 0.0, None] for name in (*GPU_FIELDS, "other_compute")}
        self.state = "sin nvidia-smi"
        self.samples = 0
        if command := which("nvidia-smi"):
            self.state = "sin lecturas"
            try:
                Thread(target=self._sample, args=(command,), daemon=True).start()
            except RuntimeError:
                self.state = "no se pudo iniciar el sondeo"

    def stop(self):
        self.stopped.set()

    @staticmethod
    def _query(command, argument):
        try:
            result = subprocess.run(
                [command, argument, "--format=csv,noheader,nounits"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=2,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode != 0:
            return None
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    def _sample(self, command):
        while not self.stopped.is_set():
            rows = self._query(command, "--query-gpu=" + ",".join(GPU_FIELDS))
            if rows is None or len(rows) != 1:
                with self.lock:
                    self.state = ("varias GPU detectadas; dispositivo no vinculado"
                                  if rows and len(rows) > 1 else "consulta de GPU no disponible")
                return
            values = rows[0].split(",")
            metrics = {name: _number(raw.strip()) for name, raw in zip(GPU_FIELDS, values)}
            processes = self._query(command, "--query-compute-apps=pid")
            if processes is not None and all(item.isdecimal() for item in processes):
                metrics["other_compute"] = len({int(pid) for pid in processes} - {self.worker_pid, os.getpid()})
            with self.lock:
                self.state = "disponible"
                self.samples += 1
                for name, value in metrics.items():
                    if value is None:
                        continue
                    count, low, total, high = self.readings[name]
                    self.readings[name] = [count + 1, min(low, value) if count else value,
                                           total + value, max(high, value) if count else value]
            self.stopped.wait(GPU_INTERVAL_S)

    def summary(self):
        with self.lock:
            return self.state, self.samples, tuple((name, count, low, total / count, high)
                                                   for name, (count, low, total, high) in self.readings.items()
                                                   if count)
