import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from animelibrary.analysis_report import ProgressMeasurements, format_report
from animelibrary.analysis_timing import AnalysisTiming, PIXAI, SIGLIP, cuda_copy, cuda_interval, pillow_reads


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
