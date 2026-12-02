import time
from contextlib import closing
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QInputDialog, QMessageBox, QTabWidget

from animelibrary.ai_model import AiOptions, Bundle, load_options
from animelibrary.analysis_plan import AnalysisPlan, run_plan
from animelibrary.analysis_report import format_report
from animelibrary.database import Catalog, connect
from animelibrary.face_jobs import analyze_selection
from animelibrary.face_review import confirm_faces
from animelibrary.face_review_ui import FaceReviewDialog
from animelibrary.face_store import faces_for_image
from animelibrary.indexer import Indexer, ScanControl
from animelibrary.image_types import DIGITAL_ART, set_image_type
from animelibrary.locations import configure
from animelibrary.organization import filtered_ids
from animelibrary.people_strip import _portrait, cards
from animelibrary.profiles import Preferences
from animelibrary.siglip import ImageTypeDecision
from animelibrary.tag_store import PIXAI_SOURCE, add_aliases, catalog_entries, edit_label, labels_for
from animelibrary.tagging import TagSuggestion
from animelibrary.ui import MainWindow
from test_analysis import document_scores
from test_faces import FaceFixture, fixture_engine


class VisualModel:
    device = "CPU"
    fallback = ""

    def __init__(self):
        self.calls = []

    def analyze(self, path, _, *, classify, tag_real):
        self.calls.append((path.name, classify, tag_real))
        digital = "arte" in path.name
        result = ImageTypeDecision("digital_art" if digital else "real_life",
                                   "anime" if digital else "photo", {}, 2, 2)
        return (result if classify else None), (document_scores() if tag_real and not digital else None)

    def close(self):
        pass


class Specialist:
    device = "CPU"

    def predict(self, path, _):
        return [TagSuggestion("anime", "naruto", PIXAI_SOURCE, .98)], False


class AnalysisCenterTests(FaceFixture):
    def analyze_plan(self, conn, plan, *, approve=True, pause_index=False, stop_after_specialist=False):
        visual = VisualModel()
        open_visual = Mock(return_value=visual)
        open_art = Mock(return_value=Specialist())
        control = ScanControl()
        messages, progress, previews = [], [], []

        def report(state):
            if pause_index and not progress:
                control.pause()
            if pause_index and state.phase == "index" and state.status == "paused":
                control.resume()
            if stop_after_specialist and state.phase == "specialist" and state.specialized:
                control.cancel()
            progress.append(state)

        def confirm(preview):
            previews.append(preview)
            return approve

        def faces(*args, **kwargs):
            return analyze_selection(*args, **kwargs, factory=lambda *_: fixture_engine())

        result = run_plan(
            conn, self.paths, plan, control, report, messages.append, confirm,
            options=AiOptions(model=PIXAI_SOURCE), bundle=Bundle(self.paths.models, "fixture", PIXAI_SOURCE),
            make_siglip=open_visual, make_specialist=open_art, art_enabled=True, analyze_faces=faces,
        )
        return result, visual, open_art, previews, progress, messages

    def test_precision_change_applies_to_next_worker_without_saving_other_settings(self):
        app, conn = self.app(), self.catalog()
        window = MainWindow(self.paths, None)
        self.addCleanup(self._close, app, window)
        options, seen = window.ai_settings, []
        self.assertEqual(options.pixai_precision.currentData(), "fp32")
        bundle = Bundle(self.paths.models, "fixture", PIXAI_SOURCE)

        class Model(Specialist):
            device = "CUDA"

            def __init__(self, precision):
                self.precision = self.last_precision = precision

        def factory(_, config):
            seen.append(config.pixai_precision)
            return Model(config.pixai_precision)

        def run(name, value):
            self.picture(self.source / name, value)
            Indexer(Catalog(conn), self.paths.data, ScanControl()).run((self.source,))
            image_id = conn.execute("SELECT id FROM images WHERE name=?", (name,)).fetchone()[0]
            set_image_type(conn, (image_id,), DIGITAL_ART)
            window.analysis._start_worker(AnalysisPlan(run_type=False))
            self._wait(app, lambda: window.analysis.worker is None)
            self.assertEqual(window.analysis.progress.status, "complete")
            self.assertEqual(window.analysis.progress.specialized, 1)
            return image_id

        with patch("animelibrary.analysis_ui.model_bundle", return_value=bundle), patch(
            "animelibrary.analysis_ui.open_model", side_effect=factory
        ):
            first = run("arte-fp32.png", 3)
            history = tuple(conn.execute("SELECT * FROM analysis_label_runs WHERE image_id=?", (first,)).fetchone())
            options.thresholds["general"].setValue(.75)
            options.pixai_precision.setCurrentIndex(options.pixai_precision.findData("fp16"))
            persisted = load_options(self.paths)
            self.assertEqual(persisted.pixai_precision, "fp16")
            self.assertEqual(persisted.pixai_general, AiOptions().pixai_general)
            second = run("arte-fp16.png", 6)

        self.assertEqual(seen, ["fp32", "fp16"])
        self.assertEqual(window.analysis.progress.specialist_precision, "fp16")
        self.assertEqual(tuple(conn.execute("SELECT * FROM analysis_label_runs WHERE image_id=?", (first,)).fetchone()),
                         history)
        self.assertEqual(conn.execute("SELECT device FROM analysis_label_runs WHERE image_id=?", (second,)).fetchone()[0],
                         "CUDA · FP16 mixto")

    def test_source_action_discovers_registered_files_without_selection_and_reuses_results(self):
        conn = self.catalog()
        self.destination = self.source / "destino anidado"
        self.destination.mkdir()
        configure(conn, "destination", self.destination, self.paths.data)
        self.picture(self.destination / "destino.png", 5)
        Indexer(Catalog(conn), self.paths.data, ScanControl()).run((self.destination,))
        self.picture(self.destination / "destino-nuevo.png", 6)
        self.picture(self.source / "retrato.png", 1)
        self.picture(self.source / "arte.png", 3)
        plan = AnalysisPlan(scan_sources=True, faces=True)
        result, visual, art, previews, states, _ = self.analyze_plan(conn, plan, pause_index=True)
        self.assertEqual((result.status, result.typed, result.general, result.specialized, result.facial, result.faces),
                         ("complete", 2, 1, 1, 1, 1))
        self.assertEqual({name for name, _, _ in visual.calls}, {"retrato.png", "arte.png"})
        self.assertEqual(art.call_count, 1)
        self.assertEqual(previews, [])
        self.assertTrue({"index", "siglip", "specialist", "faces", "save"} <= {item.phase for item in states})
        self.assertEqual(result.steps, ("done",) * 6)
        self.assertEqual(sum(elapsed for _, _, elapsed in result.timing.stages), result.timing.total_ns)
        self.assertIn(("Indexación", "encountered", 2), result.timing.counts)
        self.assertIn(("SigLIP 2", "images", 2), result.timing.counts)
        self.assertIn(("PixAI v1.0", "stored", 1), result.timing.counts)
        self.assertIn(("YuNet", "calls", 1), result.timing.counts)
        self.assertIn(("SFace", "calls", 1), result.timing.counts)
        self.assertTrue({"SigLIP 2", "YuNet", "SFace"}.issubset(dict(result.model_times)))
        before_save = next(item for item in states if item.phase == "save")
        self.assertEqual(before_save.steps[-1], "active")
        self.assertIn(("index", "paused"), {(item.phase, item.status) for item in states})
        self.assertEqual(conn.execute("SELECT present FROM images WHERE name='destino.png'").fetchone()[0], 1)
        self.assertEqual(dict(conn.execute("SELECT name,image_type FROM images")),
                         {"destino.png": "unclassified", "arte.png": "digital_art", "retrato.png": "real_life"})
        repeat, visual, art, _, _, _ = self.analyze_plan(conn, plan)
        self.assertEqual((repeat.status, visual.calls, art.call_count), ("empty", [], 0))
        self.assertEqual(conn.execute("SELECT count(*) FROM face_runs").fetchone()[0], 1)

    def test_cancelled_report_remains_available_in_terminal_and_exports_only_metrics(self):
        conn = self.catalog()
        self.picture(self.source / "arte-privado-a.png", 3)
        self.picture(self.source / "arte-privado-b.png", 4)
        result, *_ = self.analyze_plan(conn, AnalysisPlan(scan_sources=True), stop_after_specialist=True)
        self.assertEqual(result.status, "cancelled")
        self.assertIn(("PixAI v1.0", "stored", 1), result.timing.counts)
        self.assertEqual(sum(value for _, _, value in result.timing.stages), result.timing.total_ns)
        text = format_report(result.timing, result.status)
        self.assertIn("parcial · cancelado", text)
        self.assertNotIn("arte-privado-a.png", text)
        self.assertNotIn(str(self.source), text)

        app = self.app()
        window = MainWindow(self.paths, None)
        self.addCleanup(self._close, app, window)
        pane = window.analysis
        pane._progress(result)
        self.assertIn("Informe técnico · parcial · cancelado", pane.log.toPlainText())
        self.assertTrue(pane.save_report.isEnabled())
        pane.show_log.setChecked(False)
        self.assertTrue(pane.log.isHidden())
        report = self.paths.project_root / "informe-temporal.txt"
        with patch("animelibrary.analysis_ui.QFileDialog.getSaveFileName",
                   return_value=(str(report), "Informe de texto (*.txt)")):
            pane.save_report.click()
        saved = report.read_text(encoding="utf-8")
        self.assertIn("Tiempo no atribuido", saved)
        self.assertNotIn("arte-privado", saved)
        self.assertNotIn(str(self.source), saved)

    def test_reanalysis_combines_statuses_and_roles_and_respects_chosen_operations(self):
        conn = self.catalog()
        well, review, unidentified, art = self.images(
            conn, (1, "real_life", self.source), (2, "real_life", self.destination),
            (5, "unclassified", self.destination), (6, "digital_art", self.source),
        )
        edit_label(conn, well, "visual", "personal")
        labelled, *_ = self.analyze_plan(
            conn, AnalysisPlan(selection=(well,), run_type=False),
        )
        self.assertEqual(labelled.general, 1)
        with conn:
            conn.execute("INSERT INTO tag_reviews(image_id,digest,reviewed) SELECT id,sha256,0 FROM images WHERE id=?",
                         (review,))
        plan = AnalysisPlan(("source", "destination"), ("identified", "review", "unclassified"),
                            run_type=True, run_labels=False, faces=True, repeat=True)
        result, visual, art_runtime, previews, _, _ = self.analyze_plan(conn, plan, approve=False)
        self.assertEqual(result.status, "cancelled")
        self.assertEqual((previews[0].eligible, previews[0].identified, previews[0].review,
                          previews[0].unclassified, previews[0].unidentified), (3, 1, 1, 1, 1))
        self.assertEqual(visual.calls, [])
        self.assertEqual(conn.execute("SELECT count(*) FROM face_runs").fetchone()[0], 0)
        result, visual, art_runtime, _, _, _ = self.analyze_plan(conn, plan)
        self.assertEqual((result.status, result.typed, result.general, result.facial, result.faces),
                         ("complete", 1, 0, 3, 4))
        self.assertEqual([(classify, tags) for _, classify, tags in visual.calls], [(True, False)])
        art_runtime.assert_not_called()
        self.assertEqual({name.name for name in labels_for(conn, well)}, {"documento", "texto_visible", "personal"})
        self.assertEqual(conn.execute("SELECT image_type_source FROM images WHERE id=?", (review,)).fetchone()[0],
                         "manual")
        self.assertEqual(faces_for_image(conn, art), ())

    def test_shared_model_configuration_and_people_strips_with_circular_previews(self):
        app = self.app()
        conn = self.catalog()
        pending, train, multi = self.images(conn, (2, "unclassified", self.source),
                                            (1, "real_life", self.destination),
                                            (5, "real_life", self.destination))
        self.run_faces(conn, (pending, train, multi))
        first, = faces_for_image(conn, train)
        multi_first, multi_second = faces_for_image(conn, multi)
        alice = confirm_faces(conn, (first["id"], multi_first["id"]), name="Alicia")
        bob = confirm_faces(conn, (multi_second["id"],), name="Bruno")
        group = faces_for_image(conn, pending)[0]["group_id"]
        self.assertEqual(filtered_ids(conn, group_id=group), (pending,))
        card, *other = cards(conn, False)
        self.assertEqual((card["name"], card["photos"]), ("Alicia", 2))
        self.assertEqual(other[0]["photos"], 1)
        cut = _portrait(card)
        self.assertIsNotNone(cut)
        self.assertEqual(cut.pixelColor(0, 0).alpha(), 0)
        self.assertEqual(cut.pixelColor(64, 64).alpha(), 255)
        add_aliases(conn, "anime", "Naruto", ("Shinobi",))
        before = catalog_entries(conn, "anime", "Shinobi")

        window = MainWindow(self.paths, None, preferences=Preferences(profile="art"))
        self.addCleanup(self._close, app, window)
        self.assertEqual([window.tabs.tabText(i) for i in range(window.tabs.count())],
                         ["Biblioteca", "Organizar", "Ubicaciones", "Análisis", "Estadísticas", "Configuración"])
        self.assertFalse(window.analysis.findChildren(QTabWidget))
        self.assertFalse(window.local_models.findChildren(QTabWidget))
        library, organizing = window.library, window.organization
        self.assertFalse(library.people_strip.enabled_scope)
        self.assertTrue(organizing.people_strip.isHidden())
        self.assertTrue(window.face_model_section.isHidden())
        self.assertFalse(window.art_model_section.isHidden())
        window.profile_settings.profile.setCurrentIndex(window.profile_settings.profile.findData("real"))
        self._wait(app, lambda: group in organizing.people_strip.buttons)
        self.assertEqual(organizing.people_strip.buttons[group].text(), f"Grupo {group}")
        organizing.people_strip.buttons[group].click()
        self.assertEqual(organizing.group_id, group)
        self.assertEqual(organizing._filters()["group_id"], group)
        self.assertEqual(set(organizing.image_types), {"real_life", "unclassified"})
        with patch("animelibrary.face_ui.FaceReviewDialog.exec", return_value=0) as opened:
            organizing.people_strip.review.click()
            opened.assert_called_once()
        organizing.people_strip.clear.click()
        self.assertIsNone(organizing.group_id)

        for profile in ("real", "both", "art"):
            window.profile_settings.profile.setCurrentIndex(window.profile_settings.profile.findData(profile))
            self.assertEqual((library.profile, organizing.profile, window.preferences.profile), (profile,) * 3)
            self.assertFalse(window.siglip_model_section.isHidden())
            self.assertEqual(window.art_model_section.isHidden(), profile == "real")
            self.assertEqual(window.face_model_section.isHidden(), profile == "art")
            if profile == "art":
                self.assertTrue(library.people_strip.isHidden())
                self.assertTrue(organizing.people_strip.isHidden())
            else:
                self._wait(app, lambda: alice in library.people_strip.buttons and bob in library.people_strip.buttons)
                library.people_strip.buttons[alice].click()
                self.assertEqual(library.query.person_id, alice)
                library.people_strip.clear.click()
                self.assertIsNone(library.query.person_id)
        self.assertEqual(catalog_entries(conn, "anime", "Shinobi"), before)

        dialog = FaceReviewDialog(self.paths.database, None)
        self.addCleanup(self.dispose_widget, dialog)
        dialog.focus_group(group)
        self.assertIn(f"Grupo {group}", dialog.subjects.currentItem().text())
        dialog.faces.setCurrentRow(0)
        dialog.remove_button.click()
        self.assertIsNone(faces_for_image(conn, pending)[0]["group_id"])
        dialog.undo_button.click()
        self.assertEqual(faces_for_image(conn, pending)[0]["group_id"], group)
        dialog.focus_group(group)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), patch.object(
            QInputDialog, "getItem", return_value=("Crear una persona…", True)
        ), patch.object(QInputDialog, "getText", return_value=("Persona revisada", True)):
            # The group already has a confirmed member, so assign this face explicitly to correct it.
            dialog.confirm_button.click()
        self.assertEqual(conn.execute("SELECT person_id FROM current_faces WHERE image_id=?", (pending,)).fetchone()[0],
                         conn.execute("SELECT id FROM face_people WHERE name='Persona revisada'").fetchone()[0])

    def _wait(self, app, condition):
        stop = time.monotonic() + 8
        while not condition() and time.monotonic() < stop:
            app.processEvents()
            time.sleep(.005)
        self.assertTrue(condition())

    def _close(self, app, window):
        window.close()
        self._wait(app, lambda: not window._busy())
        window.close()
        self.dispose_widget(window)
