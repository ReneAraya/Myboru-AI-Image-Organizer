"""Human-readable, path-free output for the terminal and optional report export."""
from collections import defaultdict
from dataclasses import dataclass

from .analysis_timing import COUNTS, DETAILS, NS, STAGES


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
    lines.extend(("", "La sincronización y copia de salida PyTorch comparten intervalo. WD y OpenCV CUDA reportan el proveedor como bloque.",
                  "Las métricas de lectores, CUDA e interfaz pueden solaparse con el tiempo real. La RAM indica el pico de vida por proceso.",
                  "La VRAM refleja la reserva de PyTorch cuando está disponible. ONNX Runtime y OpenCV no exponen aquí su pico de VRAM."))
    return "\n".join(lines)
