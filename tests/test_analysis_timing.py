import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from animelibrary.ai_model import AiOptions

from animelibrary.analysis_report import ProgressMeasurements, format_report
from animelibrary.analysis_timing import AnalysisTiming, PIXAI, SIGLIP, cuda_copy, cuda_interval, pillow_reads
from animelibrary.pixai_diagnostics import NvidiaTelemetry, PixaiDiagnostics


class Clock:
    def __init__(self, now=0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, value):
        self.now += value


class AnalysisTimingTests(unittest.TestCase):
    def test_wall_sections_partition_nested_work_and_remote_reply(self):
        clock = Clock(10)
        trace = AnalysisTiming(queued_ns=4, clock=clock)
        clock.advance(5)
        with trace.section("load", SIGLIP):
            clock.advance(20)
            with trace.section("transfer", SIGLIP):
                clock.advance(15)
            clock.advance(5)
        with trace.section("ipc", PIXAI):
            clock.advance(100)
        child = (
            (("read", PIXAI, 10), ("inference", PIXAI, 30), ("sync", PIXAI, 40)),
            ((PIXAI, "calls", 1),), (("gpu_forward", PIXAI, 1, 55),),
            ((PIXAI, "CUDA"),), (("VRAM PyTorch · PixAI", 8),),
        )
        trace.ingest_remote(child, 100)
        clock.advance(3)

        snapshot = trace.snapshot()
        self.assertEqual(snapshot.total_ns, 154)
        self.assertEqual(sum(value for _, _, value in snapshot.stages), snapshot.total_ns)
        buckets = {(name, model): value for name, model, value in snapshot.stages}
        self.assertEqual(buckets["load", SIGLIP], 25)
        self.assertEqual(buckets["transfer", SIGLIP], 15)
        self.assertEqual(buckets["ipc", PIXAI], 20)
        self.assertEqual(buckets["other", ""], 8)
        self.assertEqual(snapshot.details, (("gpu_forward", PIXAI, 1, 55),))
        self.assertIn((PIXAI, "calls", 1), snapshot.counts)
        self.assertIn(("VRAM PyTorch · PixAI", 8), snapshot.peaks)

    def test_remote_budget_cannot_make_local_wait_negative(self):
        clock = Clock()
        trace = AnalysisTiming(clock=clock)
        with trace.section("ipc", PIXAI):
            clock.advance(4)
        trace.ingest_remote(((("inference", PIXAI, 10),), (), (), (), ()), 5)
        snapshot = trace.snapshot()
        self.assertEqual(snapshot.stages, (("inference", PIXAI, 4),))
        self.assertEqual(snapshot.total_ns, 4)

    def test_cuda_reads_event_after_existing_copy_without_synchronizing(self):
        events = []
        copying = False

        def event(**_):
            instance = Mock()
            instance.query.side_effect = lambda: copying
            instance.elapsed_time.return_value = 2.5
            events.append(instance)
            return instance

        def cpu():
            nonlocal copying
            copying = True
            return "resultado"

        backend = SimpleNamespace(Event=event, current_stream=Mock(return_value="stream"),
                                  synchronize=Mock(side_effect=AssertionError("barrera nueva")))
        tensor = SimpleNamespace(cpu=cpu, is_cuda=True)
        trace = AnalysisTiming()
        with trace.activate():
            with cuda_interval(SimpleNamespace(cuda=backend), "cuda", SIGLIP, "gpu_image"):
                self.assertFalse(copying)
            self.assertEqual(cuda_copy(tensor, SIGLIP), "resultado")
        backend.synchronize.assert_not_called()
        self.assertEqual(trace.snapshot().details, (("gpu_image", SIGLIP, 1, 2_500_000),))
        self.assertTrue(all(item.record.called for item in events))

    def test_lazy_decoder_is_timed_without_moving_or_repeating_the_call(self):
        clock = Clock()
        trace = AnalysisTiming(clock=clock)
        calls = []

        class Image:
            def load(self):
                calls.append("decode")
                clock.advance(5)
                return "pixels"

        image = Image()
        with trace.activate(), trace.section("prepare", PIXAI), pillow_reads(image, PIXAI):
            clock.advance(3)
            self.assertEqual(calls, [])
            self.assertEqual(image.load(), "pixels")
            clock.advance(2)
        self.assertNotIn("load", vars(image))
        self.assertEqual(calls, ["decode"])
        self.assertEqual({(stage, model): time for stage, model, time in trace.snapshot().stages},
                         {("prepare", PIXAI): 5, ("read", PIXAI): 5})

    def test_pixai_diagnostic_aggregates_periods_resolution_errors_and_keeps_export_private(self):
        trace = AnalysisTiming()
        trace.pixai = measures = PixaiDiagnostics()
        measures.configure("testrevision", AiOptions(), "CUDA", "2.7.1+cu128")
        measures.configure("testrevision", AiOptions(pixai_general=.18), "CUDA", "2.7.1+cu128")
        for duration in (10, 12, 14, 16, 18, 20):
            child = ((("read", PIXAI, 2_000_000), ("prepare", PIXAI, 1_000_000)),
                     (), (("gpu_forward", PIXAI, 1, (duration - 4) * 1_000_000),), (), ())
            measures.record(duration * 1_000_000, child,
                            {"bytes": 2**20, "pixels": 160_000, "input": (1008, 1008), "format": "PNG",
                             "attention_disabled": duration >= 18})
        measures.record(21_000_000, None, {"bytes": 100, "format": "C:/privado/foto.jpeg"})
        measures.record(1_000_000, None, {}, failed=True)
        measures.error("decode")
        measures.error("C:/privado/foto.jpeg")
        report = trace.snapshot()
        stats = report.pixai
        self.assertEqual(stats["call_ms"], (7, 10, 16, 21, 21, 21, 21))
        self.assertEqual(stats["stream_ms"][0], 6)
        self.assertEqual(stats["failed_ms"], (1, 1, 1, 1, 1, 1, 1))
        self.assertEqual(stats["thirds"][0], ("Inicio", 3, 12, 8, 3))
        self.assertEqual(stats["input_shapes"], ((1008, 1008, 6),))
        self.assertEqual(stats["attention"], (6, 2, 5))
        self.assertEqual(dict(stats["errors"]), {"decode": 1, "unknown": 1})
        self.assertEqual(len({row[1] for row in stats["configurations"]}), 2)
        exported = format_report(report, "cancelled")
        for label in ("parcial · cancelado", "1008 × 1008", "Formato o decodificación", "p99 21.00", "FP32"):
            self.assertIn(label, exported)
        self.assertNotIn("privado", exported)

    def test_nvidia_sampling_counts_only_other_visible_compute_processes_and_handles_unavailable(self):
        with patch("animelibrary.pixai_diagnostics.which", return_value=None):
            sampler = NvidiaTelemetry(worker_pid=987651)
        self.assertEqual(sampler.summary(), ("sin nvidia-smi", 0, ()))
        with patch.object(sampler, "_query", side_effect=[
            ["1750, 61, N/A, 99, 3200"], [str(os.getpid()), "987651", "987652", "987652"]
        ]), patch.object(sampler.stopped, "wait", side_effect=lambda _: sampler.stop()):
            sampler._sample("nvidia-smi")
        state, samples, values = sampler.summary()
        self.assertEqual((state, samples), ("disponible", 1))
        self.assertIn(("other_compute", 1, 1, 1.0, 1), values)
        self.assertNotIn("power.draw", {value[0] for value in values})
        self.assertNotIn("987652", str(values))
        trace = AnalysisTiming()
        trace.pixai = PixaiDiagnostics()
        trace.pixai.gpu = sampler
        result = format_report(trace.snapshot(), "complete")
        self.assertIn("Otros procesos con contexto NVIDIA", result)
        self.assertIn("Un contexto puede estar inactivo", result)
        self.assertNotIn("987652", result)

    def test_report_marks_partial_and_keeps_ui_time_out_of_wall_percentages(self):
        clock = Clock()
        trace = AnalysisTiming(clock=clock)
        with trace.section("wait_pause"):
            clock.advance(2_000_000_000)
        clock.advance(3_000_000_000)
        gui = ProgressMeasurements()
        gui.observe(100, 5_000_000, 7_000_000)
        text = format_report(trace.snapshot(), "cancelled", gui)
        self.assertIn("parcial · cancelado", text)
        self.assertIn("Espera durante pausa · 2.000 s · 40.00 %", text)
        self.assertIn("Tiempo no atribuido · 3.000 s · 60.00 %", text)
        self.assertIn("Progreso en interfaz · 1 eventos · 2.0 ms", text)
