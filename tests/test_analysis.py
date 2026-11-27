import json
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image

from animelibrary import locations, organization
from animelibrary.ai_jobs import latest_session
from animelibrary.ai_model import AiOptions, Bundle
from animelibrary.analysis_jobs import AnalysisJob, count_unclassified
from animelibrary.config import AppPaths
from animelibrary.database import Catalog, connect, initialize
from animelibrary.general_labels import PROMPTS, SOURCE, accepted_labels
from animelibrary.image_types import DIGITAL_ART, REAL_LIFE, UNCLASSIFIED, image_label_names, set_image_type
from animelibrary.indexer import Indexer, ScanControl
from animelibrary.library import Query, page
from animelibrary.siglip import ImageTypeDecision, METHOD, PRIOR_METHODS
from animelibrary.siglip_assets import MODEL_ID, MODEL_REVISION
from animelibrary.tag_store import AI_SOURCE, PIXAI_SOURCE, edit_label, ensure_tag, labels_for
from animelibrary.tagging import TagSuggestion


def document_scores():
    return dict.fromkeys(PROMPTS, (-12.0, -12.0)) | {"documento": (-2.0, -2.5), "texto visible": (-3.0, -3.5)}


class AnalysisTests(unittest.TestCase):
    def setUp(self):
        base = AppPaths()
        base.prepare()
        scratch = self.enterContext(TemporaryDirectory(dir=base.data, prefix="test-analysis-"))
        self.paths = AppPaths(Path(scratch))
        self.paths.prepare()
        initialize(self.paths.database)
        self.source = self.paths.project_root / "origen"
        self.destination = self.paths.project_root / "destino"
        for directory in (self.source, self.destination):
            directory.mkdir()
        self.conn = self.enterContext(closing(connect(self.paths.database)))

    def index(self, source, destination=()):
        for folder, names in ((self.source, source), (self.destination, destination)):
            for index, name in enumerate(names):
                with Image.new("RGB", (16, 16), (20 * index, 40, 10)) as image:
                    image.save(folder / name)
        locations.configure(self.conn, "source", self.source, self.paths.data)
        locations.configure(self.conn, "destination", self.destination, self.paths.data)
        Indexer(Catalog(self.conn), self.paths.data, ScanControl()).run([self.source, self.destination])
        self.ids = {row["name"]: row["id"] for row in self.conn.execute("SELECT id,name FROM images")}
        self.originals = {path: path.read_bytes() for folder in (self.source, self.destination) for path in folder.iterdir()}

    def run_analysis(self, source=PIXAI_SOURCE, *, selection=None, force=False, cancel=False,
                     missing=False, retry_limit=None, global_retry=False):
        calls, progress, log = [], [], []
        conn = self.conn

        class Control(ScanControl):
            did_pause = False

            def checkpoint(self, before_wait):
                if cancel and not self.did_pause:
                    self.did_pause = True
                    before_wait()
                super().checkpoint(before_wait)

        control = Control()

        class Classifier:
            device = "CPU"
            fallback = ""

            def __init__(self):
                calls.append("siglip abierto")

            def close(self):
                calls.append("siglip cerrado")

            def analyze(self, path, _, *, classify, tag_real):
                calls.append(("siglip", path.name, classify, tag_real))
                if path.name == "error.png":
                    raise ValueError("Lectura sintética fallida")
                if cancel:
                    control.cancel()
                kind, category = {
                    "anime.png": (DIGITAL_ART, "anime"),
                    "foto.png": (REAL_LIFE, "photo"),
                }.get(path.name, (UNCLASSIFIED, "other"))
                return (ImageTypeDecision(kind, category, {}, 2.0, 1.0) if classify else None,
                        document_scores() if tag_real and (kind == REAL_LIFE or not classify) else None)

        class Specialist:
            device = "CPU"

            def __init__(self, bundle, _):
                calls.append(("especialista abierto", bundle.source))

            def predict(self, path, _):
                calls.append((source, path.name))
                tag = "naruto" if source == PIXAI_SOURCE else "bleach"
                return [TagSuggestion("anime", tag, source, .98)], False

        job = AnalysisJob(
            conn, control, progress.append, log.append, options=AiOptions(model=source),
            bundle=None if missing else Bundle(self.paths.models, "local", source), make_siglip=Classifier,
            make_specialist=Specialist, selection=selection, force=force, retry_limit=retry_limit,
            global_retry=global_retry,
        )
        return job.run(job.prepare()), calls, progress, log

    def test_mixed_routing_cache_history_and_manual_priority(self):
        self.index(("anime.png", "foto.png", "manual.png", "error.png"), ("dudosa.png",))
        manual = self.ids["manual.png"]
        set_image_type(self.conn, (manual,), DIGITAL_ART)
        edit_label(self.conn, manual, "visual", "favorita")
        result, calls, _, log = self.run_analysis()
        self.assertEqual((result.total, result.typed, result.general, result.specialized, result.review, result.errors),
                         (5, 3, 1, 2, 1, 1))
        self.assertLess(calls.index("siglip cerrado"), calls.index(("especialista abierto", PIXAI_SOURCE)))
        tagged = [call[1] for call in calls if isinstance(call, tuple) and call[0] == PIXAI_SOURCE]
        self.assertCountEqual(tagged, ("anime.png", "manual.png"))
        self.assertTrue(any("Lectura sintética fallida" in message for message in log))
        self.assertEqual([label.name for label in labels_for(self.conn, self.ids["foto.png"])],
                         ["documento", "texto_visible"])
        label_run = self.conn.execute("SELECT model_key,scores FROM analysis_label_runs WHERE source=?", (SOURCE,)).fetchone()
        self.assertIn("myboru-siglip2-general-v1", label_run["model_key"])
        self.assertEqual(json.loads(label_run["scores"])["documento"], [-2.0, -2.5])
        self.assertEqual(self.conn.execute(
            "SELECT image_type,image_type_source FROM images WHERE id=?", (manual,)
        ).fetchone()[:], (DIGITAL_ART, "manual"))
        proposals, _, _ = organization.page(self.conn, 0, self.destination)
        proposal = next(item for item in proposals if item.entry.id == self.ids["anime.png"])
        self.assertEqual((proposal.state, proposal.anime.name), (organization.IDENTIFIED, "Naruto"))
        self.assertEqual(proposal.entry.display_labels, ("Arte digital", "naruto"))
        history = page(self.conn, Query(location="destination"), 0).rows
        self.assertEqual([(entry.name, entry.display_labels) for entry in history], [("dudosa.png", ("Sin clasificar",))])

        anime = self.ids["anime.png"]
        wd, calls, _, _ = self.run_analysis(AI_SOURCE, selection=(anime,))
        self.assertEqual((wd.typed, wd.specialized), (0, 1))
        self.assertNotIn("siglip abierto", calls)
        self.assertEqual([label.name for label in labels_for(self.conn, anime)], ["bleach"])
        edit_label(self.conn, anime, "anime", "bleach")  # Manual confirmation survives model changes.
        again, calls, _, _ = self.run_analysis(PIXAI_SOURCE, selection=(anime,))
        self.assertEqual((again.reused, again.specialized, calls), (1, 0, []))
        self.assertEqual({label.name for label in labels_for(self.conn, anime)}, {"naruto", "bleach"})
        self.assertEqual(self.conn.execute("SELECT count(*) FROM image_tags WHERE image_id=?", (anime,)).fetchone()[0], 3)
        self.assertIsNone(latest_session(self.conn, PIXAI_SOURCE))
        empty, calls, _, _ = self.run_analysis(PIXAI_SOURCE, selection=(anime, self.ids["dudosa.png"]))
        self.assertEqual((empty.status, calls), ("empty", []))
        self.assertEqual({path: path.read_bytes() for path in self.originals}, self.originals)

    def test_global_retry_freezes_available_scope_and_keeps_one_model_for_all_batches(self):
        self.index(("anime.png", "dudosa.png", "manual.png", "ausente.png"), ("foto.png", "dudosa2.png"))
        offline = self.paths.project_root / "desconectada"
        offline.mkdir()
        with Image.new("RGB", (15, 16), "yellow") as image:
            image.save(offline / "fuera.png")
        locations.configure(self.conn, "source", offline, self.paths.data)
        Indexer(Catalog(self.conn), self.paths.data, ScanControl()).run([offline])
        with self.conn:
            self.conn.execute("UPDATE locations SET status='disconnected' WHERE path=?", (str(offline),))
        absent = self.source / "ausente.png"
        absent.unlink()  # Only a generated test fixture, to simulate a missing file.
        set_image_type(self.conn, (self.ids["manual.png"],), UNCLASSIFIED)
        result, calls, updates, _ = self.run_analysis(retry_limit=2, global_retry=True)
        self.assertEqual((result.total, result.processed, result.art, result.real, result.review, result.errors),
                         (4, 4, 1, 1, 2, 0))
        self.assertEqual((result.batch, result.batch_total, result.batch_processed), (2, 2, 2))
        self.assertEqual({update.batch for update in updates if update.batch}, {1, 2})
        self.assertEqual(calls.count("siglip abierto"), 1)
        analyzed = [call[1] for call in calls if isinstance(call, tuple) and call[0] == "siglip"]
        self.assertCountEqual(analyzed, ("anime.png", "dudosa.png", "foto.png", "dudosa2.png"))
        self.assertEqual({row[0] for row in self.conn.execute("SELECT DISTINCT method FROM image_type_predictions")},
                         {METHOD})
        self.assertEqual(self.conn.execute(
            "SELECT present FROM images WHERE name='ausente.png'"
        ).fetchone()[0], 1)
        for path, contents in self.originals.items():
            if path != absent:
                self.assertEqual(path.read_bytes(), contents)

    def test_bounded_retry_includes_cached_reviews_and_excludes_manual_decisions(self):
        self.index(("foto.png", "anime.png", "dudosa.png", "manual.png"))
        set_image_type(self.conn, (self.ids["manual.png"],), UNCLASSIFIED)
        with self.conn:
            for index, name in enumerate(("anime.png", "dudosa.png", "foto.png"), 1):
                self.conn.execute(
                    """INSERT INTO image_type_predictions(image_id,digest,model,revision,method,
                                                         image_type,device,status,analyzed_at)
                       SELECT id,sha256,?,?,?,'unclassified','CPU','review',? FROM images WHERE id=?""",
                    (MODEL_ID, MODEL_REVISION, PRIOR_METHODS[-1], f"2000-01-0{index}", self.ids[name]),
                )
            tag = ensure_tag(self.conn, "visual", "previa")
            self.conn.execute("INSERT INTO image_tags VALUES (?,?,?,.8)", (self.ids["anime.png"], tag, PIXAI_SOURCE))
        selected = (self.ids["foto.png"], self.ids["manual.png"])
        self.assertEqual(count_unclassified(self.conn, selected, 10), 1)
        photo, calls, _, _ = self.run_analysis(selection=selected, retry_limit=1)
        self.assertIn(("siglip", "foto.png", True, True), calls)
        self.assertEqual((photo.total, photo.typed, photo.general, photo.specialized), (1, 1, 1, 0))

        art, calls, _, _ = self.run_analysis(retry_limit=1)
        self.assertEqual((art.total, art.typed, art.specialized), (1, 1, 0))
        self.assertIn(("siglip", "anime.png", True, True), calls)
        self.assertNotIn(("especialista abierto", PIXAI_SOURCE), calls)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM image_tags WHERE image_id=? AND source=?", (self.ids["anime.png"], PIXAI_SOURCE)
        ).fetchone()[0], 1)

        ambiguous, _, _, log = self.run_analysis(retry_limit=1)
        self.assertEqual((ambiguous.total, ambiguous.review), (1, 1))
        self.assertTrue(any("dudosa.png" in line for line in log))
        prediction = self.conn.execute("SELECT method,status,message FROM image_type_predictions WHERE image_id=?",
                                       (self.ids["dudosa.png"],)).fetchone()
        self.assertEqual(tuple(prediction[:2]), (METHOD, "review"))
        self.assertTrue(prediction["message"])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM image_type_history WHERE method=?", (PRIOR_METHODS[-1],)
        ).fetchone()[0], 3)
        self.assertEqual(self.conn.execute(
            "SELECT image_type_source FROM images WHERE id=?", (self.ids["manual.png"],)
        ).fetchone()[0], "manual")
        self.assertEqual({path: path.read_bytes() for path in self.originals}, self.originals)

    def test_new_rule_revisits_old_abstentions_and_keeps_accepted_types(self):
        self.index(("foto.png", "dudosa.png"))
        self.run_analysis()
        previous = PRIOR_METHODS[-1]
        with self.conn:
            self.conn.execute("UPDATE image_type_predictions SET method=?", (previous,))
        result, calls, _, _ = self.run_analysis()
        self.assertEqual((result.total, result.typed, result.review), (1, 1, 1))
        self.assertIn(("siglip", "dudosa.png", True, True), calls)
        self.assertNotIn(("siglip", "foto.png", True, True), calls)
        saved_methods = dict(self.conn.execute("SELECT image_id, method FROM image_type_predictions"))
        self.assertEqual(saved_methods, {self.ids["foto.png"]: previous, self.ids["dudosa.png"]: METHOD})

    def test_cancel_keeps_work_for_next_run_and_missing_art_is_reported(self):
        self.index(("anime.png", "foto.png"))
        stopped, _, progress, _ = self.run_analysis(cancel=True)
        self.assertEqual((stopped.status, stopped.typed, stopped.processed), ("cancelled", 1, 1))
        self.assertTrue(any(update.status == "paused" for update in progress))
        pending, _, _, _ = self.run_analysis(missing=True)
        self.assertEqual((pending.status, pending.typed, pending.pending_art), ("partial", 1, 1))
        result, _, _, _ = self.run_analysis()
        self.assertEqual((result.status, result.typed, result.specialized), ("complete", 0, 1))

    def test_explicit_reanalysis_archives_prior_scores_and_preserves_manual_type(self):
        self.index(("foto.png", "anime.png"))
        self.run_analysis()
        art = self.ids["anime.png"]
        photo = self.ids["foto.png"]
        set_image_type(self.conn, (art,), REAL_LIFE)
        result, calls, _, _ = self.run_analysis(selection=(art, photo), force=True)
        self.assertEqual((result.typed, result.general, result.specialized), (1, 2, 0))
        self.assertIn(("siglip", "anime.png", False, True), calls)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM image_type_history WHERE image_id=?", (photo,)).fetchone()[0], 1)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM analysis_label_runs WHERE image_id=? AND source=?", (photo, SOURCE)
        ).fetchone()[0], 2)
        self.assertEqual(self.conn.execute("SELECT image_type FROM images WHERE id=?", (art,)).fetchone()[0], REAL_LIFE)


class GeneralVocabularyTests(unittest.TestCase):
    def test_limits_labels_and_requires_agreement_between_descriptions(self):
        scores = dict.fromkeys(PROMPTS, (-2.0, -2.0))
        scores["retrato"] = (-1.0, -12.0)
        labels = accepted_labels(scores)
        self.assertEqual(len(labels), 5)
        self.assertNotIn("retrato", labels)
        self.assertEqual(sum(name in labels for name in ("personas", "grupo de personas")), 1)
        self.assertEqual(accepted_labels(dict.fromkeys(PROMPTS, (-10.0, -10.0))), ())

    def test_type_then_multiple_confirmed_people_then_content(self):
        self.assertEqual(
            image_label_names(REAL_LIFE, ("vida_real", "parque", "exterior"), confirmed_people=("María", "Carlos")),
            ("Vida real", "María", "Carlos", "parque", "exterior"),
        )
