import time
import unittest
from types import SimpleNamespace

import numpy as np

from benchmark_pixai_cuda import GpuProbe, UnsafeGPU, compare


class PixaiCudaBenchmarkTests(unittest.TestCase):
    def test_thermal_guard_rejects_a_hot_sample_even_after_temperature_drops(self):
        probe = GpuProbe()
        now = time.perf_counter()
        low = ["70", "1770", "164", "100", "3750", "Active", "Not Active", "Not Active", "Not Active",
               "0", "0", "7508", "0"]
        probe.samples.extend(((now - .5, low), (now, low)))
        self.assertEqual(probe.check()[0], "70")
        hot = ["83", *low[1:]]
        probe.samples[0] = now - .5, hot
        with self.assertRaisesRegex(UnsafeGPU, "83"):
            probe.check()
        low_with_throttle = low.copy()
        low_with_throttle[6] = "Active"
        probe.samples[0] = now - .5, low_with_throttle
        with self.assertRaisesRegex(UnsafeGPU, "térmica activa"):
            probe.check()

    def test_threshold_comparison_detects_one_label_flip_and_preserves_rating(self):
        model = SimpleNamespace(
            tags=("example", "example_2", "rating:g", "rating:s"),
            groups=(("general", 2), ("rating", 2)),
            thresholds={"general": .17, "rating": .41},
        )
        base = np.asarray([.1699, .24, .81, .54], dtype=np.float32)
        other = np.asarray([.1701, .24, .81, .54], dtype=np.float32)
        result = compare(base, other, model)
        self.assertFalse(result["same_labels"])
        self.assertFalse(result["same_order"])
        self.assertTrue(result["same_rating"])
        self.assertEqual((result["near_threshold"], result["crossed"], result["near_crossed"]), (1, 1, 1))

    def test_rating_ties_keep_the_more_restrictive_decision(self):
        model = SimpleNamespace(tags=("example", "rating:q", "rating:e"),
                                groups=(("general", 1), ("rating", 2)),
                                thresholds={"general": .17, "rating": .41})
        base = np.asarray([.8, .52, .52], dtype=np.float32)
        other = np.asarray([.8, .52, .53], dtype=np.float32)
        self.assertTrue(compare(base, other, model)["same_rating"])

    def test_driver_summary_distinguishes_active_reason_and_counter_delta(self):
        probe = GpuProbe()
        first = ["70", "1770", "164", "100", "3750", "Active", "Not Active", "Not Active", "Not Active",
                 "0", "0", "7508", "0"]
        last = first.copy()
        last[9] = "500000"
        probe.samples.extend(((1, first), (2, last)))
        result = probe.summary(1, 2)
        self.assertEqual(result["active_samples"]["sw_power_cap"], 2)
        self.assertEqual(result["counter_delta_seconds"]["sw_power_cap"], .5)
        self.assertEqual(result["counter_delta_seconds"]["hw_thermal_slowdown"], 0)
