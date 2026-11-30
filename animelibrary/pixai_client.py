import json
import os
import subprocess
import sys
from pathlib import Path
from queue import Empty, Queue
from tempfile import TemporaryFile
from threading import Thread

from .ai_model import AiOptions, Bundle, ModelUnavailable
from .analysis_timing import PIXAI, active, span
from .config import PROJECT_ROOT
from .tag_store import PIXAI_SOURCE
from .tagging import TagSuggestion


class PixaiModel:
    def __init__(self, bundle: Bundle, options: AiOptions):
        self.process = None
        self.reader = None
        self.messages = Queue()
        self.diagnostics = TemporaryFile(dir=bundle.path)
        self.last_peak_vram = None
        self.last_elapsed_ms = None
        self.report_memory = False
        timing = active() is not None
        executable = Path(sys.executable)
        if getattr(sys, "frozen", False):
            command = [str(executable), "--pixai-worker"]
        else:
            if os.name == "nt":
                executable = executable.with_name("python.exe")
            command = [str(executable), "-B", "-u", "-m", "animelibrary.pixai_worker"]
        environment = dict(os.environ, HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                           HF_HUB_DISABLE_TELEMETRY="1", DO_NOT_TRACK="1",
                           HF_HOME=str(bundle.path.parent / "hf-cache"))
        try:
            self.process = subprocess.Popen(
                command,
                cwd=PROJECT_ROOT, env=environment, text=True, encoding="utf-8",
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.diagnostics,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            self.reader = Thread(target=self._read, daemon=True)
            self.reader.start()
            reply = self._request({
                "location": str(bundle.path), "prefer_cuda": options.device == "auto",
                "thresholds": options.pixai_thresholds, "timing": timing,
            }, 180)
            self.device = reply["device"]
            self.detail = reply["detail"]
            self.report_memory = timing
        except BaseException:
            self.close()
            raise

    def _read(self):
        try:
            for message in self.process.stdout:
                self.messages.put(message)
        finally:
            self.messages.put(None)

    def _request(self, message, timeout):
        if self.process.poll() is not None:
            raise ModelUnavailable("El proceso de PixAI terminó inesperadamente.")
        trace = active()
        bucket = ("ipc", PIXAI)
        prior = trace.stages.get(bucket, 0) if trace is not None else 0
        try:
            with span("ipc", PIXAI):
                self.process.stdin.write(json.dumps(message, ensure_ascii=True) + "\n")
                self.process.stdin.flush()
                reply = self.messages.get(timeout=timeout)
        except (BrokenPipeError, Empty) as error:
            raise ModelUnavailable("PixAI no respondió. Puedes repetir la prueba en Solo CPU.") from error
        if reply is None:
            self.diagnostics.seek(max(0, self.diagnostics.seek(0, 2) - 1600))
            detail = self.diagnostics.read().decode("utf-8", "replace").strip()
            raise ModelUnavailable(detail or "El proceso de PixAI se cerró sin devolver un resultado.")
        budget = trace.stages[bucket] - prior if trace is not None else 0
        with span("ipc", PIXAI):
            result = json.loads(reply)
        if trace is not None and (timing := result.pop("timing", None)) is not None:
            trace.ingest_remote(timing, budget)
        if "error" in result:
            error_type = ModelUnavailable if result.get("fatal") else ValueError
            raise error_type(result["error"])
        return result

    def predict(self, path: Path, indexed_signature: tuple):
        self.last_peak_vram = self.last_elapsed_ms = None
        reply = self._request({"path": str(path), "signature": indexed_signature}, 240)
        self.last_peak_vram, self.last_elapsed_ms = reply["peak"], reply["elapsed_ms"]
        return [TagSuggestion(kind, name, PIXAI_SOURCE, score)
                for kind, name, score in reply["labels"]], reply["uncertain"]

    def close(self):
        if self.process is not None:
            if self.report_memory and (trace := active()) is not None and self.process.poll() is None:
                try:
                    trace.peak("RAM proceso · PixAI", self._request("memory", 2).get("peak_ram"))
                except (ModelUnavailable, ValueError):
                    pass
            try:
                self.process.stdin.close()
            except OSError:
                pass
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            if self.reader is not None:
                self.reader.join(timeout=1)
            self.process.stdout.close()
            self.process = None
        if not self.diagnostics.closed:
            self.diagnostics.close()
