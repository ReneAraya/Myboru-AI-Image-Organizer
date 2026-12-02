"""Human-readable, path-free output for the terminal and optional report export."""
from collections import defaultdict
from dataclasses import dataclass

from .analysis_timing import COUNTS, DETAILS, NS, STAGES
from .pixai_diagnostics import ERRORS, GPU_FIELDS, GPU_INTERVAL_S


@dataclass
class ProgressMeasurements:
    events: int = 0
    handling_ns: int = 0
    queued_events: int = 0
    queue_ns: int = 0
    max_queue_ns: int = 0
    delivered_ns: int = 0
    log_events: int = 0
    log_ns: int = 0

    def observe(self, emitted_ns, arrived_ns, finished_ns):
        self.events += 1
        self.handling_ns += finished_ns - arrived_ns
        self.delivered_ns = finished_ns
        if emitted_ns:
            latency = max(0, arrived_ns - emitted_ns)
            self.queued_events += 1
            self.queue_ns += latency
            self.max_queue_ns = max(self.max_queue_ns, latency)


def format_report(report, status, gui=None):
    names = {
        "complete": "completo", "empty": "sin trabajo pendiente",
        "cancelled": "parcial · cancelado", "partial": "parcial · interrumpido o con incidencias",
    }
    total = report.total_ns
    seconds = total / NS
    hours, rest = divmod(int(seconds), 3600)
    minutes, remainder = divmod(rest, 60)
    lines = [f"Informe técnico · {names[status]}",
             f"Tiempo total · {hours:02}:{minutes:02}:{remainder:02} ({seconds:.3f} s)",
             "", "Tiempo real exclusivo por etapa"]
    model_times = defaultdict(int)
    for stage in STAGES:
        rows = [(model, elapsed) for name, model, elapsed in report.stages if name == stage]
        if not rows and stage != "other":
            continue
        elapsed = sum(value for _, value in rows)
        ratio = 100 * elapsed / total if total else 0
        lines.append(f"{STAGES[stage]} · {elapsed / NS:.3f} s · {ratio:.2f} %")
        for model, model_elapsed in sorted(rows):
            if model:
                lines.append(f"  {model} · {model_elapsed / NS:.3f} s")
                if stage not in ("load", "cleanup"):
                    model_times[model] += model_elapsed

    by_model = defaultdict(dict)
    devices = defaultdict(list)
    for model, name, value in report.counts:
        by_model[model][name] = value
    for model, device in report.devices:
        devices[model].append(device)
    lines.extend(("", "Imágenes, llamadas y dispositivos"))
    for model in sorted(by_model.keys() | devices.keys()):
        values = by_model[model]
        text = " · ".join(f"{COUNTS[key]} {value}" for key, value in values.items())
        hardware = ", ".join(devices[model])
        if hardware:
            text = f"{hardware} · {text}" if text else hardware
        if (images := values.get("images")) and model in model_times:
            ms = model_times[model] / images / 1_000_000
            text += f" · promedio de trabajo {ms:.1f} ms/imagen"
        lines.append(f"{model or 'Alcance'} · {text}")

    lines.extend(("", "Diagnósticos acumulados fuera del reparto porcentual"))
    for name, model, samples, elapsed in report.details:
        qualifier = f" · {samples} intervalos" if name.startswith("gpu_") else ""
        lines.append(f"{model} · {DETAILS[name]} · {elapsed / NS:.3f} s{qualifier}")
    if gui is not None:
        lines.append(f"Progreso en interfaz · {gui.events} eventos · {gui.handling_ns / 1_000_000:.1f} ms de actualización")
        if gui.log_events:
            lines.append(f"Registro en interfaz · {gui.log_events} eventos · {gui.log_ns / 1_000_000:.1f} ms de actualización")
        if gui.queued_events:
            mean = gui.queue_ns / gui.queued_events / 1_000_000
            lines.append(f"Cola de entrega a la interfaz · media {mean:.1f} ms · máximo {gui.max_queue_ns / 1_000_000:.1f} ms")
        if gui.delivered_ns:
            visible = max(0, gui.delivered_ns - report.started_ns)
            lines.append(f"Inicio hasta actualización final de la interfaz · {visible / NS:.3f} s")
    lines.extend(("", "Memoria máxima observada"))
    if report.peaks:
        lines.extend(f"{name} · {size / 2**20:.1f} MiB" for name, size in report.peaks)
    else:
        lines.append("Lecturas de memoria no disponibles.")
    if report.pixai is not None:
        lines.extend(_pixai_lines(report.pixai))
    lines.extend(("", "La sincronización y copia de salida PyTorch comparten intervalo. WD y OpenCV CUDA reportan el proveedor como bloque.",
                  "Las métricas de lectores, CUDA e interfaz pueden solaparse con el tiempo real. La RAM indica el pico de vida por proceso.",
                  "La VRAM refleja la reserva de PyTorch cuando está disponible. ONNX Runtime y OpenCV no exponen aquí su pico de VRAM."))
    return "\n".join(lines)


def _pixai_lines(report):
    lines = ["", "PixAI · diagnóstico agregado"]
    requests = {"auto": "Automático", "cpu": "Solo CPU"}
    from .ai_model import PIXAI_PRECISIONS

    for revision, stamp, requested, device, runtime, precision in report["configurations"]:
        lines.append(f"Revisión {revision} · Configuración {stamp} · {requests[requested]} → {device}"
                     f" · PyTorch {runtime} · preferencia {PIXAI_PRECISIONS[precision]} · una imagen por llamada")
    for precision, count in report["precisions"]:
        lines.append(f"Precisión efectiva {PIXAI_PRECISIONS[precision]} · {count} imágenes")
    if report["precision_fallbacks"]:
        lines.append(f"Cambios a FP32 por fallo de FP16 · {report['precision_fallbacks']}")
    for key, title in (
        ("call_ms", "Llamadas completadas (ms)"), ("failed_ms", "Llamadas fallidas (ms)"),
        ("stream_ms", "Ejecución en stream CUDA (ms)"),
        ("file_mib", "Tamaño de archivo (MiB)"), ("source_mpx", "Resolución de origen (Mpx)"),
    ):
        if value := report[key]:
            count, low, p50, p90, p95, p99, high = value
            lines.append(f"{title} · {count} muestras · mín {low:.2f} · p50 {p50:.2f} · p90 {p90:.2f}"
                         f" · p95 {p95:.2f} · p99 {p99:.2f} · máx {high:.2f}")
    if report["call_ms"]:
        lines.append(f"Llamadas por encima de 2 × p95 · {report['above_2p95']}")
    for phase, count, wall, stream, prepare in report["thirds"]:
        cuda = f" · stream {stream:.1f} ms" if stream is not None else ""
        lines.append(f"{phase} · {count} llamadas · media {wall:.1f} ms{cuda} · lectura y preparación {prepare:.1f} ms")
    for kind, count, wall, read in report["formats"]:
        lines.append(f"Formato {kind} · {count} archivos · llamada media {wall:.1f} ms · lectura media {read:.1f} ms")
    for width, height, count in report["input_shapes"]:
        lines.append(f"Entrada al modelo · {width} × {height} px · {count} preparadas")
    observed, disabled, first = report["attention"]
    if observed:
        onset = f" · primera observación en llamada completada {first}" if first is not None else ""
        lines.append(f"Atención eficiente deshabilitada tras un error del backend · {disabled}/{observed}{onset}")
    if report["errors"]:
        lines.extend(f"PixAI · {ERRORS[code]} · {count} errores" for code, count in report["errors"])
    else:
        lines.append("PixAI · sin errores registrados")
    gpu = report["gpu"]
    if gpu is not None:
        state, samples, values = gpu
        lines.append(f"Telemetría NVIDIA · {state} · {samples} sondeos (cada {GPU_INTERVAL_S} s aprox.)")
        titles = {**GPU_FIELDS, "other_compute": "Otros procesos con contexto NVIDIA"}
        lines.extend(f"  {titles[name]} · {count} muestras · mín {low:.1f} · media {mean:.1f} · máx {high:.1f}"
                     for name, count, low, mean, high in values)
        missing = titles.keys() - {row[0] for row in values}
        if missing:
            lines.append("Sin lecturas · " + ", ".join(titles[key] for key in titles if key in missing))
        lines.append("La utilización y VRAM corresponden a la GPU completa. Un contexto puede estar inactivo. "
                     "El contador no mide actividad ni VRAM por proceso.")
    return lines
