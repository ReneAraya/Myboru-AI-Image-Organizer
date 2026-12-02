import unittest
from contextlib import closing, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

from animelibrary import locations as storage
from animelibrary.ai_jobs import InferenceJob, RATING_SESSION, latest_session
from animelibrary.ai_model import AiOptions, Bundle
from animelibrary.config import AppPaths, PROJECT_ROOT
from animelibrary.content_rating import rating_for
from animelibrary.database import SCHEMA_VERSION, connect, initialize
from animelibrary.files import path_key
from animelibrary.indexer import ScanControl
from animelibrary.library import Query, page
from animelibrary.pixai_assets import import_pixai, official_assets
from animelibrary.pixai_worker import BoundedAttention, interpret
from animelibrary.tag_store import (
    AI_SOURCE, PIXAI_SOURCE, confirm_label, labels_for, remove_label, resolve_tag,
)
from animelibrary.tagging import TagSuggestion
from test_library import record


class PixaiTests(unittest.TestCase):
    def setUp(self):
        base = AppPaths()
        base.prepare()
        work = self.enterContext(TemporaryDirectory(dir=base.data, prefix="test-pixai-"))
        self.paths = AppPaths(Path(work))
        self.paths.prepare()

    def open_database(self):
        initialize(self.paths.database)
        return self.enterContext(closing(connect(self.paths.database)))

    def test_mixed_precision_fallback_switches_once_and_keeps_reference(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from animelibrary.pixai_worker import LocalPixai

        model = LocalPixai.__new__(LocalPixai)
        model.precision = "fp16"
        model.attention = SimpleNamespace(full_attention=True)
        cache = Mock()
        model.torch = SimpleNamespace(cuda=SimpleNamespace(empty_cache=cache), OutOfMemoryError=MemoryError)
        modes = []

        def inference(pixels, diagnostic):
            modes.append(model.precision)
            if model.precision == "fp16":
                model.attention.full_attention = False
                raise ValueError("Puntuación inválida")
            self.assertTrue(model.attention.full_attention)
            return [], True

        model._evaluate = inference
        diagnostic = {}
        self.assertEqual(model._evaluate_with_fallback(object(), diagnostic), ([], True))
        self.assertEqual(model._evaluate_with_fallback(object(), {}), ([], True))
        self.assertEqual(modes, ["fp16", "fp32", "fp32"])
        self.assertTrue(diagnostic["precision_fallback"])
        self.assertIn("FP32", model.precision_notice)
        cache.assert_called_once()
        model._evaluate = Mock(side_effect=RuntimeError("CUDA no se pudo recuperar"))
        with self.assertRaisesRegex(RuntimeError, "no se pudo recuperar"):
            model._evaluate_with_fallback(object(), {})
        model._evaluate.assert_called_once()
        cache.assert_called_once()

    def test_pixai_full_attention_requires_cuda_and_retains_bounded_fallback(self):
        queries = Mock(shape=(1, 16, 5184, 64), is_cuda=True)
        queries.split.return_value = ("first", "second")
        forward = Mock(return_value="full")
        backend = SimpleNamespace(SDPAParams=Mock(return_value="params"),
                                  can_use_efficient_attention=Mock(return_value=True))
        kernel = SimpleNamespace(sdpa_kernel=Mock(side_effect=lambda _: nullcontext()),
                                 SDPBackend=SimpleNamespace(EFFICIENT_ATTENTION="efficient"))
        torch = SimpleNamespace(
            nn=SimpleNamespace(functional=SimpleNamespace(scaled_dot_product_attention=forward), attention=kernel),
            backends=SimpleNamespace(cuda=backend), cat=Mock(return_value="slices"),
        )
        key, value = object(), object()
        bounded = BoundedAttention(torch)
        self.assertEqual(bounded.scaled_dot_product_attention(queries, key, value), "full")
        kernel.sdpa_kernel.assert_called_once_with("efficient")
        queries.split.assert_not_called()

        forward.side_effect = [RuntimeError("CUDA no disponible"), 1, 2, 3, 4]
        self.assertEqual(bounded.scaled_dot_product_attention(queries, key, value), "slices")
        self.assertEqual(bounded.scaled_dot_product_attention(queries, key, value), "slices")
        self.assertEqual(kernel.sdpa_kernel.call_count, 2)
        queries.split.assert_called_with(384, dim=-2)

        kernel.sdpa_kernel.reset_mock()
        forward.side_effect = [1, 2]
        queries.is_cuda = False
        self.assertEqual(BoundedAttention(torch).scaled_dot_product_attention(queries, key, value), "slices")
        kernel.sdpa_kernel.assert_not_called()

    def test_stage_two_migration_preserves_legacy_catalog_and_foreign_keys(self):
        module = PROJECT_ROOT / "animelibrary"
        with closing(connect(self.paths.database)) as conn, conn:
            conn.executescript("\n".join(
                (module / name).read_text(encoding="utf-8") for name in ("schema.sql", "schema_v2.sql")
            ))
            conn.execute("PRAGMA user_version = 2")
            conn.execute("INSERT INTO scans(roots,status) VALUES('[]','complete')")
            image = record(conn, self.paths.project_root, "legacy.png", 1)
            tag = conn.execute("INSERT INTO tags(kind,name) VALUES('visual','green_eyes')").lastrowid
            conn.execute("INSERT INTO tag_names VALUES ('green_eyes',?)", (tag,))
            conn.execute("INSERT INTO image_tags VALUES (?,?,'manual',NULL)", (image, tag))
            conn.execute("INSERT INTO image_tags VALUES (?,?,?,0.72)", (image, tag, AI_SOURCE))
            conn.execute("INSERT INTO tag_inference VALUES (?,?,?,'done',0,NULL)",
                         (image, b"2" * 32, "wd-key"))
            conn.execute(
                "INSERT INTO tag_sessions(status,model_key,max_id,total) VALUES ('cancelled','wd-key',?,1)",
                (image,),
            )

        upgraded = self.open_database()
        self.assertEqual(upgraded.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertEqual(upgraded.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.assertEqual(upgraded.execute("PRAGMA foreign_key_check").fetchall(), [])
        item, = labels_for(upgraded, image)
        self.assertEqual((item.id, item.manual, item.origins), (tag, True, ((AI_SOURCE, "v3", 0.72, None),)))
        self.assertEqual(latest_session(upgraded, AI_SOURCE)["status"], "cancelled")
        self.assertIsNone(latest_session(upgraded, PIXAI_SOURCE))
        self.assertEqual(upgraded.execute("SELECT model_key FROM tag_inference").fetchone()[0], "wd-key")

    def test_model_caches_and_provenance_are_independent(self):
        conn = self.open_database()
        with conn:
            conn.execute("INSERT INTO scans(roots,status) VALUES('[]','complete')")
            image = record(conn, self.paths.project_root, "sintetica.png", 1)
            conn.execute("UPDATE images SET image_type='digital_art' WHERE id=?", (image,))
            rejected = resolve_tag(conn, "style", "ignored")
        remove_label(conn, image, rejected)
        calls = []

        class Model:
            device = "CPU"

            def __init__(self, bundle, _):
                self.source = bundle.source

            def predict(self, _, __):
                calls.append(self.source)
                output = [TagSuggestion("visual", "blue_eyes", self.source, 0.82)]
                if self.source == PIXAI_SOURCE:
                    output.extend([
                        TagSuggestion("anime", "sousou_no_frieren", self.source, 0.73),
                        TagSuggestion("style", "watercolor", self.source, 0.91),
                        TagSuggestion("style", "ignored", self.source, 0.88),
                    ])
                return output, False

        for source in (AI_SOURCE, PIXAI_SOURCE, AI_SOURCE, PIXAI_SOURCE):
            bundle = Bundle(self.paths.models, "test", source)
            task = InferenceJob(
                conn, AiOptions(model=source), bundle, ScanControl(),
                lambda _: None, lambda _: None, Model,
            )
            self.assertEqual(task.batch, 1 if source == PIXAI_SOURCE else 2)
            task.run()

        self.assertEqual(calls, [AI_SOURCE, PIXAI_SOURCE])
        by_name = {label.name: label for label in labels_for(conn, image)}
        self.assertEqual(set(by_name), {"blue_eyes", "sousou_no_frieren", "watercolor"})
        blue = by_name["blue_eyes"]
        self.assertEqual({(origin[0], origin[1]) for origin in blue.origins},
                         {(AI_SOURCE, "v3"), (PIXAI_SOURCE, "v1.0")})
        self.assertTrue(all(origin[3] for origin in blue.origins))
        self.assertEqual(page(conn, Query("estilo:watercolor anime:frieren"), 0).total, 1)
        confirm_label(conn, image, blue.id)
        with conn:
            conn.execute("UPDATE images SET sha256 = ? WHERE id = ?", (b"x" * 32, image))
        surviving, = labels_for(conn, image)
        self.assertEqual((surviving.name, surviving.manual, surviving.origins), ("blue_eyes", True, ()))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM tag_provenance").fetchone()[0], 0)

    def test_rating_backfill_only_updates_missing_ordered_ratings_and_provenance(self):
        conn = self.open_database()
        destination = self.paths.project_root / "destino"
        origin = self.paths.project_root / "origen"
        destination.mkdir()
        origin.mkdir()
        storage.configure(conn, "destination", destination, self.paths.data)
        storage.configure(conn, "source", origin, self.paths.data)
        with conn:
            conn.execute("INSERT INTO scans(roots,status) VALUES('[]','complete')")
            ids = {}
            for pos, (name, folder) in enumerate((
                ("existente.png", destination), ("manual.png", destination),
                ("faltante.png", destination), ("insuficiente.png", destination),
                ("origen.png", origin),
            ), 1):
                ids[name] = record(conn, folder, name, pos)
                conn.execute("UPDATE images SET path_key=?,image_type='digital_art' WHERE id=?",
                             (path_key(folder / name), ids[name]))
            already = resolve_tag(conn, "rating", "rating:g")
            conn.execute("INSERT INTO image_tags VALUES (?,?,?,.92)", (ids["existente.png"], already, PIXAI_SOURCE))
            manual = resolve_tag(conn, "rating", "rating:s")
            conn.execute("INSERT INTO image_tags VALUES (?,?,'manual',NULL)", (ids["manual.png"], manual))
            image = ids["faltante.png"]
            anime = resolve_tag(conn, "anime", "naruto")
            person = resolve_tag(conn, "character", "uzumaki_naruto")
            conn.execute("INSERT INTO image_tags VALUES (?,?,?,.95)", (image, anime, PIXAI_SOURCE))
            conn.execute("INSERT INTO image_tags VALUES (?,?,?,.85)", (image, person, PIXAI_SOURCE))
            digest = conn.execute("SELECT sha256 FROM images WHERE id=?", (image,)).fetchone()[0]
            conn.execute("INSERT INTO pixai_inference VALUES (?,?,?,'done',1,NULL)", (image, digest, "old-key"))

        calls = []
        progress = []

        class FakePixai:
            device = "CPU"

            def __init__(self, _, options):
                self.thresholds = options.pixai_thresholds

            def predict(self, path, _):
                calls.append(path.name)
                rating_score = .91 if path.name == "faltante.png" else .12
                labels, uncertain = interpret(
                    [.85, rating_score], ["irrelevant_new_anime", "rating:e"],
                    [("copyright", 1), ("rating", 1)], self.thresholds,
                )
                return [TagSuggestion(kind, name, PIXAI_SOURCE, score) for kind, name, score in labels], uncertain

        job = InferenceJob(
            conn, AiOptions(model=PIXAI_SOURCE), Bundle(self.paths.models, "test", PIXAI_SOURCE),
            ScanControl(), progress.append, lambda _: None, FakePixai, ratings_only=True,
        )
        job.run()
        self.assertEqual(calls, ["faltante.png", "insuficiente.png"])
        self.assertEqual((progress[-1].status, progress[-1].total, progress[-1].processed), ("complete", 2, 2))
        self.assertEqual(rating_for(conn, ids["existente.png"]).code, "g")
        self.assertEqual(rating_for(conn, ids["manual.png"]).source, "manual")
        self.assertEqual(rating_for(conn, image).code, "e")
        self.assertIsNone(rating_for(conn, ids["insuficiente.png"]))
        self.assertEqual({label.name for label in labels_for(conn, image)}, {"naruto", "uzumaki_naruto", "rating:e"})
        self.assertEqual(conn.execute("SELECT model_key FROM pixai_inference").fetchone()[0], "old-key")
        self.assertIsNone(latest_session(conn, PIXAI_SOURCE))
        self.assertEqual(latest_session(conn, RATING_SESSION)["processed"], 2)
        self.assertEqual(tuple(conn.execute("SELECT source,model_version FROM tag_provenance").fetchone()),
                         (PIXAI_SOURCE, "v1.0"))
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_pinned_assets_and_explicit_copyright_predictions(self):
        config, processor = official_assets()
        self.assertEqual(config["num_classes"], 30877)
        self.assertEqual(processor["size"], 1008)
        values, uncertain = interpret(
            [0.8, 0.9, 0.22, 0.5], ["blue_eyes", "frieren", "frieren_series", "watercolor"],
            [("general", 1), ("character", 1), ("copyright", 1), ("style", 1)],
            AiOptions().pixai_thresholds,
        )
        self.assertTrue(uncertain)
        self.assertEqual([item[0] for item in values], ["visual", "character", "style"])
        corrupt = self.paths.project_root / "model.safetensors"
        corrupt.write_bytes(b"no son los pesos oficiales")
        with self.assertRaises(ValueError):
            import_pixai(self.paths, corrupt)


if __name__ == "__main__":
    unittest.main()
