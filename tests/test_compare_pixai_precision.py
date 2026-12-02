import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image

from compare_pixai_precision import (ProposalLab, ReviewRule, UnsafeGPU, decisions_changed,
                                     hybrid_attempt, outcome, prepare_samples, quality, selected_files)
from animelibrary.ai_model import AiOptions, Bundle
from animelibrary.config import PROJECT_ROOT
from animelibrary.database import connect, initialize
from animelibrary.organization import IDENTIFIED, REVIEW
from animelibrary.tag_store import PIXAI_SOURCE


VOCABULARY = SimpleNamespace(
    tags=("scenario", "light", "naruto", "bleach", "naruto_uzumaki", "rating:g", "rating:s"),
    groups=(("general", 2), ("copyright", 2), ("character", 1), ("rating", 2)),
    thresholds=AiOptions().pixai_thresholds,
)


class PrecisionComparisonTests(unittest.TestCase):
    def setUp(self):
        scratch = PROJECT_ROOT / "temp"
        scratch.mkdir(exist_ok=True)
        self.temp = Path(self.enterContext(TemporaryDirectory(dir=scratch, prefix="test-precision-")))
        database = self.temp / "precision.sqlite3"
        initialize(database)
        self.conn = self.enterContext(closing(connect(database)))
        bundle = Bundle(self.temp, "fixture", PIXAI_SOURCE)
        self.lab = ProposalLab(self.conn, bundle, AiOptions(model=PIXAI_SOURCE))
        self.rule = ReviewRule(VOCABULARY, self.lab)

    def prediction(self, values):
        return outcome(np.asarray(values, dtype=np.float32), VOCABULARY, self.lab)

    def test_final_anime_proposal_can_change_without_label_changes(self):
        reference = self.prediction([.75, .1, .801, .2, .7, .92, .65])
        other = self.prediction([.75, .1, .799, .2, .7, .92, .65])
        self.assertEqual(reference.proposal[0], IDENTIFIED)
        self.assertEqual(other.proposal[0], REVIEW)
        self.assertEqual(decisions_changed(reference, other), {"proposal", "proposal_state"})
        self.assertIn("proposal_boundary", self.rule.reasons(other, .003))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM image_tags").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM organization_review").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_ambiguous_proposal_candidates_use_the_catalog_threshold(self):
        reference = self.prediction([.75, .1, .9, .451, .8, .92, .65])
        other = self.prediction([.75, .1, .9, .449, .8, .92, .65])
        self.assertEqual(reference.proposal[0], REVIEW)
        self.assertEqual(other.proposal[0], IDENTIFIED)
        report = quality({0: reference}, {0: other}, self.rule)
        self.assertEqual(report["decision_differences"]["proposal_candidates"], 1)
        self.assertEqual(report["baseline_coverage"]["images_with_emitted_labels"]["anime"], 1)
        self.assertEqual(report["review_rule"]["0.003"]["false_negatives"], 0)

    def test_confidence_ranking_can_change_with_the_same_members(self):
        reference = self.prediction([.75, .1, .903, .9, .8, .96, .65])
        other = self.prediction([.75, .1, .899, .902, .8, .96, .65])
        fields = decisions_changed(reference, other)
        self.assertFalse(fields & {"labels", "label_order", "proposal_candidates"})
        self.assertTrue({"confidence_order", "proposal_candidate_order"}.issubset(fields))
        self.assertIn("confidence_gap:copyright", self.rule.reasons(other, .003))

    def test_review_rule_can_miss_a_changed_anime_or_character_decision(self):
        reference = self.prediction([.75, .1, .9, .241, .271, .92, .65])
        other = self.prediction([.75, .1, .9, .195, .225, .92, .65])
        report = quality({0: reference}, {0: other}, self.rule)
        self.assertFalse(self.rule.reasons(other, .003))
        self.assertEqual(report["changed_pairs"], 1)
        self.assertEqual(report["decision_differences"]["anime_labels"], 1)
        self.assertEqual(report["decision_differences"]["character_labels"], 1)
        self.assertEqual(report["review_rule"]["0.003"]["false_negatives"], 1)
        self.assertEqual(report["review_rule"]["0.003"]["margins_only_false_negatives"], 1)
        self.assertEqual(report["absolute_score_delta"]["count"], len(VOCABULARY.tags))

    def test_near_threshold_fallback_and_top_rating_gap(self):
        first = self.prediction([.75, .1, .89, .1, .271, .703, .7])
        second = self.prediction([.75, .1, .89, .1, .269, .7, .703])
        reasons = self.rule.reasons(second, .003)
        self.assertIn("rating_gap", reasons)
        self.assertIn("threshold:character", reasons)
        self.assertIn("uncertainty_boundary", self.rule.reasons(
            self.prediction([.75, .1, .89, .1, .2352, .92, .65]), .003
        ))
        report = quality({0: first}, {0: second}, self.rule)
        self.assertEqual(report["decision_differences"]["rating"], 1)
        self.assertEqual(report["decision_differences"]["uncertainty"], 1)
        self.assertEqual(report["review_rule"]["0.003"]["false_negatives"], 0)

    def test_fp32_recovery_after_fp16_error_or_oom_and_honors_safety_stop(self):
        first = self.prediction([.75, .1, .89, .1, .8, .92, .65])
        cache, probe = Mock(), Mock()
        model = SimpleNamespace(torch=SimpleNamespace(cuda=SimpleNamespace(empty_cache=cache)))
        for category in ("invalid_scores", "out_of_memory", "incompatible_or_runtime"):
            with self.subTest(category=category), patch(
                "compare_pixai_precision.attempt", side_effect=((None, None, category), (first, 20., None))
            ) as attempt:
                result, streams, reasons, failure = hybrid_attempt(model, object(), self.lab, self.rule, probe)
                self.assertIs(result, first)
                self.assertEqual(reasons, {category})
                self.assertEqual(streams, {"fp32": 20.})
                self.assertIsNone(failure)
                self.assertEqual([call.args[2] for call in attempt.call_args_list], ["amp_fp16", "fp32"])
        cache.assert_called_once()
        probe.check.side_effect = UnsafeGPU("térmica")
        with patch("compare_pixai_precision.attempt", return_value=(None, None, "out_of_memory")) as attempt:
            with self.assertRaises(UnsafeGPU):
                hybrid_attempt(model, object(), self.lab, self.rule, probe)
            attempt.assert_called_once()

    def test_scope_is_explicit_non_recursive_and_decoding_preserves_originals(self):
        source = self.temp / "explicit"
        source.mkdir()
        sub = source / "sub"
        sub.mkdir()
        picture = source / "valid.png"
        with Image.new("RGB", (12, 12), "green") as image:
            image.save(picture)
            image.save(sub / "no-recorrer.png")
        corrupt = source / "bad.png"
        corrupt.write_bytes(b"invalid PNG")
        text = source / "not-an-image.txt"
        text.write_text("ignored", encoding="utf-8")
        inputs = selected_files(source)
        before = {path: path.read_bytes() for path in inputs}
        self.assertEqual(inputs, [corrupt, picture])

        def preprocess(image, *, return_tensors):
            image.load()
            return {"pixel_values": object()}

        processor = SimpleNamespace(preprocess=preprocess, size=12)
        prepared, report = prepare_samples(inputs, SimpleNamespace(processor=processor))
        self.assertEqual(len(prepared), 1)
        self.assertEqual(report["unreadable_or_rejected"], 1)
        self.assertGreater(report["read_decode_ms"], 0)
        self.assertEqual({path: path.read_bytes() for path in inputs}, before)
