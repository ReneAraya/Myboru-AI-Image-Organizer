import hashlib
import io
import json
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image

from animelibrary import locations as storage, siglip_assets
from animelibrary.ai_jobs import InferenceJob
from animelibrary.ai_model import AiOptions, Bundle
from animelibrary.config import AppPaths
from animelibrary.database import Catalog, connect, initialize
from animelibrary.image_types import DIGITAL_ART, REAL_LIFE, UNCLASSIFIED, set_image_type
from animelibrary.indexer import Indexer, ScanControl
from animelibrary.siglip import ImageTypeDecision, METHOD, PROMPTS, SiglipModel, image_type_decision, score_comparison
from animelibrary.tag_store import AI_SOURCE, PIXAI_SOURCE, edit_label
from animelibrary.type_jobs import TypeJob, count_candidates


class TypeDecisionTests(unittest.TestCase):
    def test_decision_compares_types_and_abstains_for_disagreement_or_overlap(self):
        scores = dict.fromkeys(PROMPTS, (-12.0, -12.0))
        for changes, expected in (
            ({"photo": (-7.0, -7.2)}, REAL_LIFE),
            ({"anime": (-5.0, -5.5)}, DIGITAL_ART),
            ({"photo": (-8.5, -8.5), "other": (-10.8, -10.8)}, UNCLASSIFIED),
            ({"photo": (-2.0, -9.0), "render": (-15.0, -7.0)}, UNCLASSIFIED),
            ({"anime": (-4.0, -5.1), "drawing": (-5.1, -4.0)}, DIGITAL_ART),
            ({"photo_people": (-4.0, -4.8), "photo_group": (-4.8, -4.0)}, REAL_LIFE),
            ({"photo_people": (-4.0, -4.0), "anime": (-5.1, -5.1)}, UNCLASSIFIED),
            ({"render_realistic": (-3.0, -3.0), "photo": (-5.0, -5.0)}, UNCLASSIFIED),
            ({"render": (-3.0, -3.0), "photo": (-5.0, -5.0)}, DIGITAL_ART),
            ({"document": (-3.0, -3.0), "screen": (-4.8, -4.8)}, UNCLASSIFIED),
            ({"document": (-3.0, -3.1), "screen": (-6.0, -6.0)}, REAL_LIFE),
            ({"screen": (1.0, 2.0)}, UNCLASSIFIED),
        ):
            with self.subTest(scores=changes):
                self.assertEqual(image_type_decision({**scores, **changes}).image_type, expected)


    def test_comparative_evidence_requires_both_descriptions_and_separates_margin_from_type_difference(self):
        base = dict.fromkeys(PROMPTS, (-19.0, -19.0))
        scores = base | {"anime": (-8.40, -8.90), "photo": (-15.03, -15.03), "other": (-14.69, -14.69)}
        decision = image_type_decision(scores)
        self.assertEqual(decision.image_type, DIGITAL_ART)
        self.assertAlmostEqual(decision.score, -8.65)
        self.assertAlmostEqual(decision.margin, 6.04)
        self.assertIn("Vida real menos Arte digital -6.38", score_comparison(scores))
        photo = image_type_decision(base | {"photo": (-8.80, -9.00), "anime": (-14.25, -16.00)})
        self.assertEqual(photo.image_type, REAL_LIFE)
        self.assertAlmostEqual(photo.margin, 6.225)
        self.assertIn("Vida real menos Arte digital +6.23",
                      score_comparison(base | {"photo": (-8.80, -9.00), "anime": (-14.25, -16.01)}))
        for scores_needing_review in (
            scores | {"anime": (-5.0, -12.30), "photo": (-11.50, -18.56)},
            scores | {"anime": (-11.0, -11.0)},
            scores | {"anime": (-8.65, -8.65), "drawing": (-8.70, -8.70), "photo": (-10.7, -10.7)},
            scores | {"mixed": (-12.0, -8.0)},
        ):
            self.assertEqual(image_type_decision(scores_needing_review).image_type, UNCLASSIFIED)

    def test_cosplay_descriptions_follow_the_same_visual_evidence_rules(self):
        base = dict.fromkeys(PROMPTS, (-16.0, -16.0))
        cosplay = image_type_decision(base | {
            "photo_cosplay_convention": (-1.8, -.6), "anime": (-9.7, -11.1),
        })
        self.assertEqual((cosplay.image_type, cosplay.category), (REAL_LIFE, "photo"))
        cases = (
            ({"photo_costume_wig": (-4.5, -11.5), "anime": (-10.5, -3.0)},
             UNCLASSIFIED, "type_disagreement"),
            ({"photo_cosplay_makeup": (-8.5, -8.7), "anime": (-7.2, -6.8)}, DIGITAL_ART, None),
            ({"photo_fictional_costume": (-6.1, -6.3), "render_realistic": (-4.2, -4.4)},
             UNCLASSIFIED, "render_photo"),
            ({"anime": (-10.46, -9.57)}, UNCLASSIFIED, "weak_evidence"),
        )
        for changed, kind, reason in cases:
            with self.subTest(scores=changed):
                result = image_type_decision(base | changed)
                self.assertEqual((result.image_type, result.reason), (kind, reason))

    def test_only_weak_photographs_can_be_corroborated_without_stretching(self):
        base = dict.fromkeys(PROMPTS, (-12.0, -12.0))
        weak = image_type_decision(base | {"photo": (-8.2, -8.3), "screen": (-9.2, -16.0)})
        ambiguous_render = image_type_decision(base | {"render_realistic": (-4.0, -4.0), "photo": (-5.8, -5.8)})
        model = object.__new__(SiglipModel)
        model.device = "CPU"
        model.text = None
        model._embedding = lambda image, _: image.size
        with patch.object(model, "_logits", return_value=base | {"photo": (-6.3, -6.6)}) as logits:
            with Image.new("RGB", (100, 60)) as frame:
                photo = model._check_photo_aspect(frame, weak)
                self.assertEqual(photo.image_type, REAL_LIFE)
                self.assertEqual(photo.scores["photo"], (-8.2, -8.3))
                self.assertEqual(photo.scores["aspect:photo"], (-6.3, -6.6))
                self.assertIs(model._check_photo_aspect(frame, ambiguous_render), ambiguous_render)
                logits.assert_called_once_with((100, 100), None, PROMPTS)

class TypeJobsTests(unittest.TestCase):
    def setUp(self):
        base = AppPaths()
        base.prepare()
        directory = self.enterContext(TemporaryDirectory(dir=base.data, prefix="test-types-job-"))
        self.paths = AppPaths(Path(directory))
        self.paths.prepare()
        self.source = self.paths.project_root / "destino"
        self.source.mkdir()
        initialize(self.paths.database)
        for index, name in enumerate(("a.png", "b.png", "c.png", "d.png", "manual.png")):
            with Image.new("RGB", (12, 15), (index * 40, 60, 80)) as image:
                image.save(self.source / name)
        self.originals = {path: path.read_bytes() for path in self.source.iterdir()}
        self.conn = self.enterContext(closing(connect(self.paths.database)))
        storage.configure(self.conn, "destination", self.source, self.paths.data)
        Indexer(Catalog(self.conn), self.paths.data, ScanControl()).run([self.source])
        self.ids = {row["name"]: row["id"] for row in self.conn.execute("SELECT id,name FROM images")}
        set_image_type(self.conn, (self.ids["manual.png"],), REAL_LIFE)

    def test_results_cache_selected_retry_and_manual_priority(self):
        conn, ids = self.conn, self.ids
        edit_label(conn, ids["a.png"], "anime", "naruto")
        with conn:
            for table in ("tag_inference", "pixai_inference"):
                conn.execute(f"""INSERT INTO {table}
                    SELECT id,sha256,'historical','done',0,NULL FROM images WHERE id=?""", (ids["a.png"],))
        protected = {name: [tuple(row) for row in conn.execute(f"SELECT * FROM {name}")]
                     for name in ("image_tags", "tag_inference", "pixai_inference")}
        calls, events = [], []

        class Fake:
            device = "CUDA"
            fallback = ""

            def predict(self, path, _):
                calls.append(path.name)
                if path.name == "d.png":
                    raise OSError("dañado")
                kind, category = {
                    "a.png": (DIGITAL_ART, "anime"),
                    "b.png": (REAL_LIFE, "photo"),
                    "c.png": (UNCLASSIFIED, "screen"),
                }[path.name]
                return ImageTypeDecision(kind, category, {key: (-1.0, -2.0) for key in PROMPTS}, 2.0, 1.0)

            def close(self):
                events.append("closed")

        self.assertEqual(count_candidates(conn), 4)
        first = TypeJob(conn, None, ScanControl(), Fake, lambda _: None, events.append).run()
        self.assertEqual((first.art, first.real, first.review, first.errors), (1, 1, 1, 1))
        self.assertEqual(calls, ["a.png", "b.png", "c.png", "d.png"])
        self.assertEqual(count_candidates(conn), 1)  # A failed decode can be retried.
        self.assertEqual(count_candidates(conn, (ids["a.png"], ids["manual.png"])), 1)
        again = TypeJob(conn, (ids["a.png"], ids["manual.png"]), ScanControl(), Fake,
                        lambda _: None, events.append).run()
        self.assertEqual(again.processed, 1)
        self.assertEqual(calls[-1], "a.png")
        result = conn.execute("SELECT * FROM image_type_predictions WHERE image_id=?", (ids["a.png"],)).fetchone()
        self.assertEqual((result["method"], result["category"], result["device"]), (METHOD, "anime", "CUDA"))
        self.assertEqual(set(json.loads(result["scores"])), set(PROMPTS))
        self.assertTrue(result["analyzed_at"])
        self.assertEqual([tuple(row) for row in conn.execute(
            "SELECT image_type,image_type_source FROM images WHERE name='manual.png'",
        )], [(REAL_LIFE, "manual")])
        for name, rows in protected.items():
            self.assertEqual([tuple(row) for row in conn.execute(f"SELECT * FROM {name}")], rows)
        self.assertEqual({path: path.read_bytes() for path in self.source.iterdir()}, self.originals)

    def test_pause_resume_cancel_then_finish_reuses_written_progress(self):
        control = ScanControl()
        calls, statuses = [], []

        class Fake:
            device = "CPU"
            fallback = ""

            def predict(self, path, _):
                calls.append(path.name)
                if len(calls) == 1:
                    control.pause()
                elif len(calls) == 2:
                    control.cancel()
                return ImageTypeDecision(DIGITAL_ART, "drawing", {}, 2.0, 1.0)

            def close(self):
                pass

        def report(progress):
            statuses.append(progress.status)
            if progress.status == "paused":
                control.resume()

        stopped = TypeJob(self.conn, None, control, Fake, report, lambda _: None).run()
        self.assertEqual(statuses, ["running", "paused", "running", "cancelled"])
        self.assertEqual(stopped.processed, 2)
        self.assertEqual(count_candidates(self.conn), 2)
        completed = TypeJob(self.conn, None, ScanControl(), Fake, lambda _: None, lambda _: None).run()
        self.assertEqual((completed.status, completed.processed), ("complete", 2))
        self.assertEqual(calls, ["a.png", "b.png", "c.png", "d.png"])

    def test_specialists_operate_only_on_digital_art(self):
        set_image_type(self.conn, (self.ids["a.png"],), DIGITAL_ART)
        calls = []

        class Model:
            device = "CPU"

            def __init__(self, bundle, _):
                self.source = bundle.source

            def predict(self, path, _):
                calls.append((self.source, path.name))
                return [], False

        for source in (PIXAI_SOURCE, AI_SOURCE):
            InferenceJob(
                self.conn, AiOptions(model=source), Bundle(self.paths.models, "fixture", source),
                ScanControl(), lambda _: None, lambda _: None, Model,
            ).run()
        self.assertEqual(calls, [(PIXAI_SOURCE, "a.png"), (AI_SOURCE, "a.png")])

    def test_explicit_installer_verifies_and_does_not_download_twice(self):
        sample = b"synthetic model bytes"
        files = {"model.safetensors": (len(sample), hashlib.sha256(sample).hexdigest())}
        with patch.object(siglip_assets, "FILES", files), patch.object(
            siglip_assets, "urlopen", side_effect=lambda *_args, **_kwargs: io.BytesIO(sample)
        ) as request:
            self.assertIsNone(siglip_assets.installed_siglip(self.paths))
            request.assert_not_called()
            folder = siglip_assets.install_siglip(self.paths)
            self.assertEqual(siglip_assets.installed_siglip(self.paths), folder)
            self.assertEqual(siglip_assets.install_siglip(self.paths), folder)
            request.assert_called_once()
            (folder / "model.safetensors").write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "cambiaron"):
                siglip_assets.installed_siglip(self.paths)
