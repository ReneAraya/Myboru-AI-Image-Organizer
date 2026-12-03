from contextlib import closing
from time import monotonic, sleep
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QGroupBox, QWidget

from animelibrary import organization as org
from animelibrary.analysis_jobs import AnalysisProgress
from animelibrary.analysis_plan import AnalysisPlan, initial_steps
from animelibrary.analysis_steps import AnalysisSteps
from animelibrary.database import Catalog, connect
from animelibrary.file_ops import FileResult
from animelibrary.file_ui import ResultDialog
from animelibrary.image_types import DIGITAL_ART, REAL_LIFE, UNCLASSIFIED
from animelibrary.indexer import Indexer, ScanControl
from animelibrary.profiles import Preferences
from animelibrary.tag_store import edit_label
from animelibrary.ui import MainWindow
from test_faces import FaceFixture


class Release346Tests(FaceFixture):
    def _window(self, profile="both"):
        app = self.app()
        window = MainWindow(self.paths, None, preferences=Preferences(profile=profile))

        def close():
            window.close()
            self._wait(lambda: not window._busy())
            window.close()
            self.dispose_widget(window)

        self.addCleanup(close)
        window.show()
        app.processEvents()
        return window

    def _wait(self, condition):
        deadline = monotonic() + 8
        while not condition() and monotonic() < deadline:
            self.app().processEvents()
            sleep(.01)
        self.assertTrue(condition())

    def test_scan_metrics_persist_and_incremental_scan_avoids_hashing(self):
        conn = self.catalog()
        self.picture(self.source / "a.png", 1)
        self.picture(self.source / "b.png", 2)
        self.picture(self.source / "c.png", 2)
        first = Indexer(Catalog(conn), self.paths.data, ScanControl()).run((self.source,))
        self.assertEqual((first.found, first.duplicates, first.metrics.new), (3, 1, 3))
        self.assertGreater(first.metrics.hashing, 0)
        self.assertGreater(first.metrics.headers, 0)
        with closing(connect(self.paths.database)) as reopened:
            self.assertEqual(Catalog(reopened).latest().metrics, first.metrics)
        with patch("animelibrary.indexer.read_image", side_effect=AssertionError("lectura repetida")):
            second = Indexer(Catalog(conn), self.paths.data, ScanControl()).run((self.source,))
        self.assertEqual((second.metrics.unchanged, second.metrics.hashing), (3, 0))
        self.picture(self.source / "b.png", 3)
        third = Indexer(Catalog(conn), self.paths.data, ScanControl()).run((self.source,))
        self.assertEqual((third.metrics.unchanged, third.metrics.modified, third.duplicates), (2, 1, 0))
        self.assertNotIn(str(self.source), third.metrics.summary())

    def test_bottom_banners_open_locations_and_keep_hidden_scan_log(self):
        conn = self.catalog()
        self.images(conn, (1, DIGITAL_ART, self.source))
        window = self._window("art")
        window.tabs.setCurrentWidget(window.organization)
        banners = window.banners
        self.assertTrue(banners.isHidden())
        self.assertTrue(all(not window.tabs.tabIcon(index).isNull() for index in range(6)))
        headings = {box.title(): box for box in window.locations.findChildren(QGroupBox)}
        for name in ("Carpetas de origen", "Destino Arte digital", "Destino Vida real"):
            self.assertTrue(headings[name].property("locationHeading"))
        self.assertTrue(window.log.isHidden())
        window._log("Registro interno de prueba.")

        moved = self.destination.with_name("destino-temporal")
        self.destination.rename(moved)
        window.locations.refresh(force=True)
        self._wait(lambda: banners.error_key == "art-destination")
        self.assertEqual(banners.title.text(), "Destino de Arte digital no disponible")
        self.assertIsNone(window.organization._selected_root())
        self.assertFalse(self.destination.exists())
        banners.process("prueba", "Escaneo", "Preparando", count=3)
        self.assertTrue(banners.process_frame.isVisible())
        self.assertLess(banners.process_frame.geometry().top(), banners.error_frame.geometry().top())
        banners.solve.click()
        self.assertIs(window.tabs.currentWidget(), window.locations)
        self.assertTrue(window.locations.destination_path.property("highlightedDestination"))
        self.assertTrue(window.log.isHidden())
        window.scan_log_toggle.setChecked(True)
        self.assertIn("Registro interno de prueba", window.log.toPlainText())
        window.scan_log_toggle.setChecked(False)
        banners._dismiss()
        self.assertTrue(banners.history.isVisible())
        self.assertTrue(banners.error_frame.isHidden())
        banners.finish("prueba")
        self.assertTrue(banners.isHidden())
        moved.rename(self.destination)
        window.locations.refresh(force=True)
        self._wait(lambda: "art-destination" not in banners.notices)
        self.assertTrue(banners.history.isHidden())

    def test_compact_organizer_pending_scope_and_pagination_extremes(self):
        conn = self.catalog()
        art, real, pending_a, pending_b = self.images(
            conn, (1, DIGITAL_ART, self.source), (2, REAL_LIFE, self.source),
            (3, UNCLASSIFIED, self.source), (5, UNCLASSIFIED, self.source),
        )
        for identifier in (art, real, pending_a, pending_b):
            edit_label(conn, identifier, "visual", "exterior")
        window = self._window()
        pane = window.organization
        window.tabs.setCurrentWidget(pane)
        toolbar = pane.findChild(QWidget, "organizationActions")
        self.assertIsNotNone(toolbar)
        self.assertTrue(toolbar.isAncestorOf(pane.label_tools))
        self.assertFalse(hasattr(pane, "root"))
        pane._set_content_tag("exterior")
        pane.state_filter.setCurrentIndex(pane.state_filter.findData(org.IDENTIFIED))
        pane.pending_types.setChecked(True)
        self.assertIsNone(pane.state_filter.currentData())
        self.assertEqual(pane.content_tag, "exterior")
        pane._resize_page(1)
        self._wait(lambda: pane.grid.isEnabled() and pane.page_label.text() == "Página 1 / 2")
        self.assertFalse(pane.first_page.isEnabled())
        self.assertFalse(pane.prev_page.isEnabled())
        pane.last_page.click()
        self._wait(lambda: pane.grid.isEnabled() and pane.index == 1)
        self.assertFalse(pane.last_page.isEnabled())
        self.assertFalse(pane.next_page.isEnabled())
        pane.first_page.click()
        self._wait(lambda: pane.grid.isEnabled() and pane.index == 0)
        pane.pending_types.setChecked(False)
        self.assertIsNone(pane.state_filter.currentData())
        self.assertEqual(pane.content_tag, "exterior")
        self.assertEqual(window.preferences.profile, "both")

    def test_partial_move_offers_modeless_details_and_emits_only_completed_ids(self):
        self.catalog()
        window = self._window()
        actions = window.file_actions
        notified = []
        actions.changed.connect(notified.append)
        rows = (
            {"image_id": 1, "state": "complete", "origin": "origen 1", "destination": "destino 1", "detail": None},
            {"image_id": 2, "state": "failed", "origin": "origen 2", "destination": "destino 2", "detail": "Conflicto"},
        )
        with patch.object(ResultDialog, "exec", side_effect=AssertionError("resultado modal")):
            actions._result(FileResult(1, "complete", rows))
            self.assertEqual(notified, [{1}])
            self.assertFalse(window.banners.process_frame.isVisible())
            self.assertEqual(window.banners.error_key, "files")
            with patch.object(ResultDialog, "show") as details:
                window.banners.details.click()
                details.assert_called_once()
        self.assertIn("1 error", window.banners.message.text())
        self.assertIn("0 pendientes u omitidas", window.banners.message.text())

    def test_analysis_steps_omit_unrequested_stages_and_use_real_states(self):
        self.app()
        ribbon = AnalysisSteps(reduced_motion=True)
        self.addCleanup(self.dispose_widget, ribbon)
        plan = AnalysisPlan(run_type=False, run_labels=True, faces=False)
        ribbon.update_steps(tuple(initial_steps(plan).values()))
        self.assertEqual(ribbon.current, ("skipped", "skipped", "skipped", "pending", "skipped", "pending"))
        timeline = AnalysisProgress(4, phase="specialist", steps=(
            "skipped", "skipped", "skipped", "active", "skipped", "pending",
        ))
        ribbon.update_steps(timeline.steps, "paused")
        self.assertEqual(ribbon.current[3], "paused")
        ribbon.update_steps(timeline.steps, "cancelled")
        self.assertEqual(ribbon.current[3:], ("cancelled", "skipped", "pending"))
