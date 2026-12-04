import json
import os
import subprocess
import sys
import time
import unittest
import winsound
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
from PySide6.QtCore import QEvent, QPoint, QPointF, QTimer, Qt
from PySide6.QtGui import QContextMenuEvent, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QLabel,
    QMainWindow, QMenu, QMessageBox, QProgressBar, QPushButton, QTableView, QWidget,
)

from animelibrary import locations as storage
from animelibrary import organization as org
from animelibrary import siglip_assets
from animelibrary.ai_jobs import InferenceProgress
from animelibrary.ai_model import AiOptions, Bundle, load_options
from animelibrary.ai_ui import AiSettingsPane
from animelibrary.__main__ import startup_preferences
from animelibrary.branding import APP_NAME
from animelibrary.config import AppPaths, PROJECT_ROOT
from animelibrary.database import Catalog, connect, initialize
from animelibrary.files import read_image
from animelibrary.file_ops import FileOperations
from animelibrary.file_ui import PreviewDialog
from animelibrary.franchise_names import PREDEFINED, search_text
from animelibrary.groups_ui import FranchiseDialog, RelationForm
from animelibrary.operation_banners import OperationBanners
from animelibrary.organization_ui import DescriptiveTagDialog, OrganizationActions
from animelibrary.selection_tags_ui import REMOVE, RESTORE, RETAG
from animelibrary.image_types import DIGITAL_ART, REAL_LIFE, UNCLASSIFIED, set_image_type
from animelibrary.siglip import ImageTypeDecision, METHOD, PRIOR_METHODS
from animelibrary.type_jobs import save_type_result
from animelibrary.indexer import Indexer, ScanControl
from animelibrary.library import ImageEntry, MAX_SEARCH_TAGS, search_tokens
from animelibrary.library_widgets import AnimeLabelButton, GridFooter, ImageLabelBar, PageNavigator, SELECTED_ROLE, ThumbnailSizes
from animelibrary.profiles import ART, REAL, Preferences
from animelibrary.profiles_ui import WelcomeDialog
from animelibrary.tag_store import AI_SOURCE, PIXAI_SOURCE, add_aliases, edit_label, ensure_tag, labels_for
from animelibrary.style import DARK, apply_theme
from animelibrary.tagging import TagSuggestion
from animelibrary.ui import MainWindow
from test_analysis import document_scores


class GuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)
        cls.app.setStyle("Fusion")
        cls.app.setStyleSheet(DARK)

    def setUp(self):
        paths = AppPaths()
        paths.prepare()
        directory = self.enterContext(TemporaryDirectory(dir=paths.data, prefix="test-ui-"))
        self.paths = AppPaths(Path(directory))
        self.paths.prepare()
        self.source = self.paths.project_root / "colección sintética"
        self.source.mkdir()
        initialize(self.paths.database)

    def _index_art(self, conn, roots):
        Indexer(Catalog(conn), self.paths.data, ScanControl()).run(roots)
        with conn:
            conn.execute("UPDATE images SET image_type='digital_art', image_type_source='manual'")

    def wait_for(self, predicate, reason):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return
            time.sleep(0.01)
        self.fail(reason() if callable(reason) else reason)

    def _close_test_window(self, window):
        window.close()
        self.wait_for(lambda: not window.isVisible() and not window._busy(), "La ventana no cerró")

    @staticmethod
    def _right_release(button):
        center = QPointF(button.rect().center())
        event = QMouseEvent(QEvent.Type.MouseButtonRelease, center, center,
                            Qt.MouseButton.RightButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
        button.mouseReleaseEvent(event)

    @staticmethod
    def _proposal_chips(bar):
        chips = (bar.row.itemAt(index).widget() for index in range(bar.row.count()))
        return {chip.property("proposalName"): chip for chip in chips
                if chip is not None and chip.property("proposalName")}

    def _proposal_action(self, bar, name, *, filter=False):
        chip = self._proposal_chips(bar)[name]
        if chip.property("proposalOnly"):
            if filter:
                self._right_release(chip)
            else:
                chip.click()
            return
        self._right_release(chip)
        menu = next(menu for menu in bar.findChildren(QMenu) if menu.isVisible())
        label = "Activar o quitar filtro de anime" if filter else "Confirmar propuesta"
        action = next(action for action in menu.actions() if action.text() == label)
        menu.hide()
        action.trigger()

    def test_model_admin_discovers_only_on_request_and_requires_confirmation(self):
        window = MainWindow(self.paths, None)
        self.addCleanup(self._close_test_window, window)
        pane = window.model_admin
        self.assertEqual(pane.choice.count(), 5)
        self.assertEqual(pane.details["Actualización"].text(), "Fuente no configurada")
        self.assertFalse(pane.search.isEnabled())
        with patch("animelibrary.model_admin.discover_wd", return_value={"modelo": 250}) as discover, patch(
            "animelibrary.model_admin.install_wd", side_effect=AssertionError("Descarga sin autorización")
        ) as install:
            pane.choice.setCurrentIndex(pane.choice.findData(AI_SOURCE))
            discover.assert_not_called()
            pane.search.click()
            self.wait_for(lambda: not pane.busy and pane.update.isEnabled(), pane.notice.text)
            discover.assert_called_once()
            with patch.object(pane, "_confirm", return_value=False):
                pane.update.click()
            install.assert_not_called()

    def test_threshold_profile_help_and_active_analysis_state(self):
        from animelibrary.ai_model import load_options
        window = MainWindow(self.paths, None)
        self.addCleanup(self._close_test_window, window)
        thresholds = window.thresholds
        self.assertEqual(thresholds.choice.currentText(), "Predeterminado")
        self.assertFalse(thresholds.save.isEnabled())
        character = thresholds.controls["pixai_character"]
        self.assertIn("Rango 0.01–0.99. Actual 0.27. Predeterminado 0.27", character.toolTip())
        self.assertEqual(character.toolTip(), character.accessibleDescription())
        with patch("animelibrary.threshold_ui.QInputDialog.getText", return_value=("Prueba Qt", True)):
            thresholds._duplicate(thresholds.identifier)
        self.assertTrue(character.isEnabled())
        character.setValue(.33)
        thresholds.save.click()
        self.assertIn("Actual 0.33", character.toolTip())
        self.assertEqual(load_options(self.paths).pixai_character, .33)
        self.assertIn("Prueba Qt", window.analysis.threshold_profile.text())
        thresholds.resets["pixai_character"].click()
        self.assertEqual(character.value(), .27)
        self.assertEqual(load_options(self.paths).pixai_character, .33)
        self.assertIsNone(window.analysis.worker)

    def test_image_label_bar_unifies_proposals_and_scrolls_without_clipping(self):
        entry = ImageEntry(1, self.source / "demo.png", "demo.png", 4, 4, "PNG", b"1", 1,
                           image_type=DIGITAL_ART).with_people(((2, "Lucía"),)).with_labels(
            (("Naruto", 3), ("Etiqueta con un nombre muy largo", None), *(
                (f"Etiqueta adicional {index}", None) for index in range(12)
            ))
        )
        duplicate = org.Candidate("naruto", "Naruto", .9, False)
        proposal = org.Candidate("bleach", "Bleach", .7, False)
        bar = ImageLabelBar(anime_assignment=True)
        self.addCleanup(bar.close)
        self.addCleanup(apply_theme, self.app, "art")
        bar.resize(260, bar.height())
        bar.set_entry(entry, (duplicate, proposal))
        bar.show()
        filters, proposals, assignments = [], [], []
        bar.filter_requested.connect(filters.append)
        bar.proposal_requested.connect(proposals.append)
        bar.assignment_requested.connect(lambda _, identifier: assignments.append(identifier))
        for theme in ("art", "real", "both"):
            with self.subTest(theme=theme):
                apply_theme(self.app, theme)
                self.wait_for(lambda: bar.horizontalScrollBar().maximum() > 0, "No hay desplazamiento horizontal")
                self.app.processEvents()
                chips = [bar.row.itemAt(index).widget() for index in range(bar.row.count() - 1)]
                self.assertEqual([chip.text() for chip in chips[:3]], ["Arte digital", "Lucía", "Naruto"])
                self.assertEqual(sum(chip.text() == "Naruto" for chip in chips), 1)
                self.assertTrue(all(chip.height() >= chip.sizeHint().height() or not isinstance(chip, QPushButton)
                                    for chip in chips))
                self.assertTrue(all(chip.mapTo(bar.viewport(), QPoint(0, chip.height())).y() <= bar.viewport().height()
                                    for chip in chips))
                self.assertTrue(all(chip.width() >= chip.sizeHint().width() for chip in chips))
                bar.horizontalScrollBar().setValue(bar.horizontalScrollBar().maximum())
                self.assertGreater(bar.horizontalScrollBar().value(), 0)
        naruto = self._proposal_chips(bar)["Naruto"]
        self.assertTrue(naruto.property("pendingProposal"))
        naruto.click()
        self.wait_for(lambda: filters == ["naruto"], "No se conservó el filtro de la etiqueta")
        self._proposal_action(bar, "Naruto")
        self._proposal_action(bar, "Bleach")
        self.assertEqual(proposals, [duplicate, proposal])
        self._right_release(naruto)
        menu = next(menu for menu in bar.findChildren(QMenu) if menu.isVisible())
        next(action for action in menu.actions() if action.text() == "Asignar anime").trigger()
        menu.hide()
        self.assertEqual(assignments, [3])

    def test_myboru_welcome_and_upgrade_preserve_local_preferences(self):
        fresh = AppPaths(self.paths.project_root / "instalación nueva")
        fresh.project_root.mkdir()
        fresh.prepare()

        def choose(dialog):
            self.assertEqual(dialog.windowTitle(), "Bienvenido a Myboru")
            self.assertIn("¿Qué tipo de imágenes quieres organizar?",
                          {label.text() for label in dialog.findChildren(QLabel)})
            self.assertEqual([dialog.choices.button(i).text() for i in range(3)], [
                "Arte digital, anime e ilustraciones", "Fotografías, personas y objetos reales",
                "Ambos tipos de imágenes",
            ])
            dialog.choices.button(1).setChecked(True)
            return QDialog.DialogCode.Accepted

        with patch.object(WelcomeDialog, "exec", new=choose):
            self.assertEqual(startup_preferences(fresh), Preferences(profile="real"))
        self.assertEqual(fresh.load_preferences(), Preferences(profile="real"))
        self.assertFalse(fresh.database.exists())

        self.paths.save_completion_sound(False)
        self.paths.save_thumbnail_size(4)
        self.paths.save_roots([self.source])
        with patch.object(WelcomeDialog, "exec") as welcome:
            self.assertEqual(startup_preferences(fresh), Preferences(profile="real"))
            self.assertEqual(startup_preferences(self.paths), Preferences())
            self.paths._save_json(self.paths.profile_settings, {"profile": "art", "theme": "real", "art_enabled": False})
            self.assertEqual(startup_preferences(self.paths), Preferences(art_enabled=False))
            welcome.assert_not_called()
        self.assertEqual(self.paths.load_roots(), [self.source])
        self.assertEqual(self.paths.load_thumbnail_size(1), 4)
        self.assertFalse(self.paths.load_completion_sound())
        self.assertNotIn("theme", self.paths.profile_settings.read_text(encoding="utf-8"))

    def test_myboru_profiles_themes_and_model_gating_do_not_change_catalog(self):
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "source", self.source, self.paths.data)
        with patch("animelibrary.ai_ui.model_bundle", return_value=object()):
            window = MainWindow(self.paths, None)
            self.addCleanup(self._close_test_window, window)
            self.assertEqual(window.windowTitle(), APP_NAME)
            self.assertEqual(window.settings_tabs.tabText(0), "Perfil")
            self.assertEqual(window.settings_tabs.tabText(2), "Datos de la biblioteca")
            pane = window.profile_settings
            self.assertEqual(pane.findChildren(QComboBox), [pane.profile])
            self.assertEqual(pane.profile.currentText(), "Arte digital")
            self.assertEqual(self.app.styleSheet(), DARK)
            self.assertTrue(window.tags.start.isEnabled())
            self.assertFalse(window.preferences.can_run(REAL))
            with closing(connect(self.paths.database)) as conn:
                prior = list(conn.iterdump())

            with patch("animelibrary.ai_ui.AiWorker") as model, patch("animelibrary.ai_ui.QFileDialog") as picker:
                pane.profile.setCurrentIndex(pane.profile.findData("real"))
                self.assertEqual(self.app.property("myboruTheme"), "real")
                self.assertIn("#151515", self.app.styleSheet())
                self.assertFalse(window.tags.start.isEnabled())
                self.assertFalse(window.tags.complete_ratings.isEnabled())
                self.assertFalse(window.ai_settings.test_button.isEnabled())
                self.assertTrue(window.catalog_data.reanalysis_button.isHidden())
                self.assertTrue(window.art_model_section.isHidden())
                self.assertFalse(window.face_model_section.isHidden())
                self.assertEqual(window.tabs.tabText(window.tabs.indexOf(window.analysis)), "Análisis")
                self.assertTrue(window.analysis.start.isEnabled())
                window.tags._launch(False)
                window.ai_settings._test()
                model.assert_not_called()
                picker.getOpenFileName.assert_not_called()

                pane.profile.setCurrentIndex(pane.profile.findData("both"))
                self.assertTrue(window.preferences.can_run(ART))
                self.assertEqual(self.app.property("myboruTheme"), "both")
                self.assertIn("#111920", self.app.styleSheet())
                self.assertTrue(window.tags.start.isEnabled())
                with patch.object(window.tags, "worker", object()):
                    pane.art.setChecked(False)
                    self.assertTrue(pane.art.isChecked())
                pane.art.setChecked(False)
                self.assertFalse(window.preferences.can_run(ART))
                self.assertEqual(self.app.property("myboruTheme"), "both")
                pane.art.setChecked(True)
                self.assertTrue(window.tags.start.isEnabled())
                pane.profile.setCurrentIndex(pane.profile.findData("art"))
                self.assertEqual(self.app.styleSheet(), DARK)
                model.assert_not_called()

            self.assertEqual(AppPaths(self.paths.project_root).load_preferences(), Preferences("art", True))
            with closing(connect(self.paths.database)) as conn:
                self.assertEqual(list(conn.iterdump()), prior)

    def test_profile_model_selection_and_local_status_do_not_run_models(self):
        self.paths._save_json(self.paths.ai_settings, {"model": "invalid", "device": "cpu", "batch": 4})
        self.paths._save_json(self.paths.real_model_settings, ["invalid"])
        self.paths.save_completion_sound(False)
        folder = self.paths.models / siglip_assets.MODEL_FOLDER
        folder.mkdir(parents=True)
        (folder / "model.safetensors").write_bytes(b"fixture weights")
        config = folder / "config.json"
        config.write_text("{}", encoding="utf-8")
        receipt = folder / "verified.json"
        files = dict.fromkeys(("model.safetensors", "config.json"), None)
        with patch.dict(siglip_assets.FILES, files, clear=True), patch.object(siglip_assets, "urlopen") as network, patch(
            "animelibrary.ai_ui.model_bundle", side_effect=lambda _paths, source: object() if source == PIXAI_SOURCE else None,
        ), patch("animelibrary.ai_ui.open_model") as art, patch("animelibrary.type_ui.SiglipModel") as real, patch(
            "animelibrary.ai_ui.winsound.PlaySound"
        ) as sound:
            receipt.write_text(json.dumps({
                "revision": siglip_assets.MODEL_REVISION, "files": siglip_assets._signatures(folder),
            }), encoding="utf-8")
            window = MainWindow(self.paths, None)
            self.addCleanup(self._close_test_window, window)
            models, profile = window.ai_settings, window.profile_settings
            siglip = window.type_classification
            self.assertEqual(window.settings_tabs.tabText(window.settings_tabs.indexOf(window.local_models)), "Modelos de IA")
            self.assertIn("criterio v5", siglip.model.text())
            self.assertIn("instalado", siglip.installed_status.text())
            self.assertEqual(models.primary.currentData(), PIXAI_SOURCE)
            self.assertIn("WD SwinV2", models.alternate.text())
            self.assertFalse(profile.completion_sound.isChecked())
            self.assertIn("PixAI v1.0 · Instalado", models.model_status.text())
            with patch("animelibrary.ai_ui.QFileDialog.getExistingDirectory", return_value="") as picker:
                models.import_actions[AI_SOURCE].trigger()
                picker.assert_called_once()

            models.primary.setCurrentIndex(models.primary.findData(AI_SOURCE))
            self.assertEqual(models.active_source, AI_SOURCE)
            self.assertIn("PixAI", models.alternate.text())
            options = load_options(self.paths)
            self.assertEqual((options.model, options.device, options.batch), (AI_SOURCE, "cpu", 4))

            profile.profile.setCurrentIndex(profile.profile.findData("real"))
            self.assertTrue(window.art_model_section.isHidden())
            self.assertFalse(window.face_model_section.isHidden())
            self.assertFalse(window.siglip_model_section.isHidden())
            config.unlink()
            siglip.refresh_model_status()
            self.assertIsNone(siglip.folder)
            self.assertTrue(siglip.installation_error)
            config.write_text("{}", encoding="utf-8")
            receipt.write_text("[]", encoding="utf-8")
            siglip.refresh_model_status()
            self.assertTrue(siglip.installation_error)

            profile.profile.setCurrentIndex(profile.profile.findData("both"))
            self.assertFalse(window.art_model_section.isHidden())
            self.assertFalse(window.face_model_section.isHidden())
            self.assertEqual(AppPaths(self.paths.project_root).load_preferences().profile, "both")
            network.assert_not_called()
            art.assert_not_called()
            real.assert_not_called()
            sound.assert_not_called()

    def test_library_profiles_compose_filters_pages_viewer_and_type_corrections(self):
        cases = (
            ("a.png", DIGITAL_ART, "g"), ("b.png", REAL_LIFE, "g"),
            ("c.png", DIGITAL_ART, "g"), ("d.png", UNCLASSIFIED, "g"),
            ("e.png", UNCLASSIFIED, "q"), ("f.png", DIGITAL_ART, "e"),
        )
        for index, (name, _, _) in enumerate(cases):
            with Image.new("RGB", (16, 16), (index * 30, 0, 0)) as image:
                image.save(self.source / name)
        originals = {path: path.read_bytes() for path in self.source.iterdir()}
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "destination", self.source, self.paths.data)
            Indexer(Catalog(conn), self.paths.data, ScanControl()).run([self.source])
            ids = {row["name"]: row["id"] for row in conn.execute("SELECT id,name FROM images")}
            for name, kind, rating in cases:
                if kind != UNCLASSIFIED:
                    set_image_type(conn, (ids[name],), kind)
                edit_label(conn, ids[name], "visual", "coincide")
                edit_label(conn, ids[name], "rating", f"rating:{rating}")

        window = MainWindow(self.paths, None)
        window.show()
        self.addCleanup(self._close_test_window, window)
        library, profile = window.library, window.profile_settings.profile
        window.tabs.setCurrentWidget(library)
        grid = library.grid

        def visible_names():
            return [grid.item(i).text() for i in range(grid.count())]

        def expect(names):
            self.wait_for(lambda: not library._loading and visible_names() == names,
                          lambda: f"{library.count.text()} · {visible_names()}")

        def choose_profile(value):
            profile.setCurrentIndex(profile.findData(value))
            self.assertEqual(library.profile_selector.currentText(), profile.currentText())

        self.assertEqual(library.profile_selector.accessibleName(), "Perfil")
        expect(["a.png", "c.png", "f.png"])
        self.wait_for(lambda: library.catalog_count.text() == "3 organizadas", library.catalog_count.text)
        library.search.setText("coincide")
        library.apply_filters()
        library.content_filter.setCurrentIndex(library.content_filter.findData("sfw"))
        expect(["a.png", "c.png"])
        library._resize_page(1)
        expect(["a.png"])
        self.assertEqual(library.page_label.text(), "Página 1 / 2")
        library._open_item(grid.item(0))
        library.viewer.next.click()
        self.wait_for(lambda: library.viewer.entry.name == "c.png", library.viewer.status.text)
        self.assertEqual(library.stack.currentIndex(), 1)
        library._back()
        library._resize_page(20)
        expect(["a.png", "c.png"])

        grid.select_page()
        choose_profile("both")
        expect(["a.png", "b.png", "c.png"])
        self.assertEqual(library.selected_ids, {ids["a.png"], ids["c.png"]})
        grid.select_page()
        library._open_item(grid.item(0))
        choose_profile("real")
        self.assertEqual(library.stack.currentIndex(), 0)
        expect(["b.png"])
        self.assertEqual(library.selected_ids, {ids["b.png"]})
        self.assertEqual(library.search.text(), "coincide")
        self.assertEqual(library.content_filter.currentData(), "sfw")
        self.assertTrue(library.type_display.isVisible())
        saved, theme = self.paths.profile_settings.read_bytes(), self.app.styleSheet()
        library.type_display.setCurrentIndex(library.type_display.findData("all"))
        expect(["a.png", "b.png", "c.png", "d.png"])
        self.assertIn("fuera del perfil", library.type_scope_note.text())
        self.assertEqual(profile.currentData(), "real")
        self.assertEqual(self.paths.profile_settings.read_bytes(), saved)
        self.assertEqual(self.app.styleSheet(), theme)
        library.type_display.setCurrentIndex(library.type_display.findData("profile"))
        expect(["b.png"])

        def classify(item, title):
            entry = item.data(Qt.ItemDataRole.UserRole)
            menu = library._build_context_menu(entry)
            type_menu = next(action.menu() for action in menu.actions() if action.menu() is not None)
            action = next(action for action in type_menu.actions() if action.text() == title)
            action.trigger()
            menu.deleteLater()

        classify(grid.item(0), "Sin clasificar")
        expect([])
        self.assertEqual(library.selected_ids, set())
        choose_profile("both")
        expect(["a.png", "c.png"])
        library.type_display.setCurrentIndex(library.type_display.findData("pending"))
        expect(["b.png", "d.png"])
        grid.select_page()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            classify(grid.item(0), "Arte digital")
        expect([])
        self.assertEqual(library.selected_ids, set())
        library.content_filter.setCurrentIndex(library.content_filter.findData("nsfw"))
        expect(["e.png"])
        choose_profile("art")
        expect(["f.png"])
        self.assertEqual(library.type_display.currentData(), "profile")

        with closing(connect(self.paths.database)) as conn:
            types = {row["name"]: (row["image_type"], row["image_type_source"]) for row in conn.execute(
                "SELECT name,image_type,image_type_source FROM images",
            )}
            self.assertEqual(types["b.png"], (DIGITAL_ART, "manual"))
            self.assertEqual(types["d.png"], (DIGITAL_ART, "manual"))
            self.assertEqual(types["e.png"], (UNCLASSIFIED, None))
            self.assertEqual(conn.execute("SELECT count(*) FROM image_tags").fetchone()[0], 12)
        self.assertEqual({path: path.read_bytes() for path in self.source.iterdir()}, originals)

    def test_bulk_type_menu_confirms_and_reverts_selections_in_both_views(self):
        destination = self.paths.project_root / "destino"
        destination.mkdir()
        for folder in (self.source, destination):
            for index in range(2):
                with Image.new("RGB", (17, 11), (90 * index, 0, 40 if folder == destination else 0)) as image:
                    image.save(folder / f"{index}.png")
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "source", self.source, self.paths.data)
            storage.configure(conn, "destination", destination, self.paths.data)
            Indexer(Catalog(conn), self.paths.data, ScanControl()).run([self.source, destination])
        window = MainWindow(self.paths, None)
        window.show()
        self.addCleanup(self._close_test_window, window)
        library, organizer = window.library, window.organization
        library.type_display.setCurrentIndex(library.type_display.findData("pending"))
        organizer.pending_types.setChecked(True)
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No

        for pane in (library, organizer):
            window.tabs.setCurrentWidget(pane)
            self.wait_for(lambda: pane.grid.count() == 2 and not window._busy(), "No se cargó la selección")
            value = pane.grid.item(0).data(Qt.ItemDataRole.UserRole)
            entry = value if pane is library else value.entry
            pane.grid.select_page()
            if pane is library:
                menu = library._build_context_menu(entry)
            else:
                ids = tuple(p.entry.id for p in organizer._proposals())
                menu = organizer.context_menu(entry, ids=ids)
            submenu = next(action.menu() for action in menu.actions() if action.text() == "Tipo de 2 imágenes")
            choice = next(action for action in submenu.actions() if action.text() == "Vida real")
            undo = next(action for action in submenu.actions() if action.text() == "Deshacer último cambio de tipo…")
            with patch.object(QMessageBox, "question", side_effect=(no, yes, yes)) as confirm:
                choice.trigger()
                self.assertEqual(pane.grid.count(), 2)
                choice.trigger()
                self.assertIn("2 imágenes", confirm.call_args.args[2])
                self.wait_for(lambda: pane.grid.count() == 0, "Las clasificadas siguieron en pendientes")
                undo.trigger()
                self.wait_for(lambda: pane.grid.count() == 2, "Deshacer no restauró la vista de pendientes")

    def test_type_badge_scopes_single_and_batch_actions_in_both_views(self):
        destination = self.paths.project_root / "destino"
        destination.mkdir()
        for folder in (self.source, destination):
            for index in range(3):
                with Image.new("RGB", (17, 11), (60 * index, 0, 40 if folder == destination else 0)) as image:
                    image.save(folder / f"{index}.png")
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "source", self.source, self.paths.data)
            storage.configure(conn, "destination", destination, self.paths.data)
            Indexer(Catalog(conn), self.paths.data, ScanControl()).run([self.source, destination])
            for row in conn.execute("SELECT id FROM images").fetchall():
                edit_label(conn, row["id"], "visual", "conservar")

        window = MainWindow(self.paths, None)
        window.show()
        self.addCleanup(self._close_test_window, window)
        library, organizer = window.library, window.organization
        library.type_display.setCurrentIndex(library.type_display.findData("pending"))
        organizer.pending_types.setChecked(True)
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No

        def menu_for(bar):
            badge = bar.row.itemAt(0).widget()
            point = badge.rect().center()
            event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, point, badge.mapToGlobal(point))
            menus = []
            with patch.object(QMenu, "popup", lambda menu, _: menus.append(menu)):
                badge.contextMenuEvent(event)
            menu, = menus
            return menu

        def state():
            with closing(connect(self.paths.database)) as conn:
                return {row[0]: (row[1], row[2]) for row in conn.execute(
                    "SELECT id,image_type,image_type_source FROM images"
                )}

        for pane in (library, organizer):
            window.tabs.setCurrentWidget(pane)
            grid = pane.grid

            def wait_grid(count):
                self.wait_for(lambda: grid.isEnabled() and grid.count() == count, "No se actualizó la cuadrícula")

            def pick_pair():
                wait_grid(3)
                grid.gesture.emit(grid.item(0), Qt.KeyboardModifier.NoModifier)
                grid.gesture.emit(grid.item(1), Qt.KeyboardModifier.ControlModifier)
                self.assertEqual(len(grid.selected), 2)
                return tuple(grid.selected)

            before = state()
            ids = pick_pair()
            menu = menu_for(pane.label_bar)
            single, batch = (action.menu() for action in menu.actions())
            self.assertEqual(single.title(), "Cambiar solo esta imagen")
            self.assertEqual(batch.title(), "Cambiar las 2 imágenes seleccionadas")
            self.assertEqual([action.text() for action in batch.actions()], ["Arte digital", "Vida real", "Sin clasificar"])
            self.assertTrue(batch.actions()[2].isEnabled())
            self.assertFalse(single.actions()[2].isEnabled())
            single.actions()[1].trigger()
            wait_grid(2)
            changed = {image_id for image_id, kind in state().items() if kind != before[image_id]}
            self.assertEqual(len(changed), 1)
            self.assertTrue(changed.issubset(ids))
            with patch.object(QMessageBox, "question", return_value=yes):
                library.undo_quick_type()
            wait_grid(3)
            self.assertEqual(state(), before)

            ids = pick_pair()
            grid.itemActivated.emit(grid.item(2))
            self.assertNotIn(pane.viewer.entry.id, ids)
            menu = menu_for(pane.viewer.label_bar)
            self.assertTrue(all(action.menu() is None for action in menu.actions()))
            pane.viewer.back.emit()

            grid.itemActivated.emit(grid.item(0))
            self.assertIn(pane.viewer.entry.id, ids)
            menu = menu_for(pane.viewer.label_bar)
            choice = menu.actions()[1].menu().actions()[0]
            with patch.object(QMessageBox, "question", side_effect=(no, yes, yes)) as confirm:
                choice.trigger()
                self.assertIn("2 imágenes", confirm.call_args.args[2])
                self.assertEqual(state(), before)
                choice.trigger()
                changed = {image_id: kind for image_id, kind in state().items() if kind != before[image_id]}
                self.assertEqual(changed, dict.fromkeys(ids, (DIGITAL_ART, "manual")))
                if pane.stack.currentIndex() == 1:
                    pane.viewer.back.emit()
                wait_grid(1)
                library.undo_quick_type()
                wait_grid(3)
            self.assertEqual(state(), before)

        with closing(connect(self.paths.database)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM image_tags WHERE source='manual'").fetchone()[0], 6)
            self.assertEqual(conn.execute("SELECT count(*) FROM file_operations").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM manual_type_changes WHERE undone_at IS NOT NULL")
                             .fetchone()[0], 6)

    def test_type_classifier_refreshes_library_and_recovers_all_types(self):
        for index, name in enumerate(("old-art.png", "old-photo.png", "manual.png")):
            with Image.new("RGB", (14, 14), (index * 30, 10, 0)) as image:
                image.save(self.source / name)
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "destination", self.source, self.paths.data)
            Indexer(Catalog(conn), self.paths.data, ScanControl()).run([self.source])
            manual = conn.execute("SELECT id FROM images WHERE name='manual.png'").fetchone()[0]
            set_image_type(conn, (manual,), REAL_LIFE)
        calls = []

        class Fake:
            device = "CPU"
            fallback = ""

            def predict(self, path, _):
                calls.append(path.name)
                return (ImageTypeDecision(DIGITAL_ART, "anime", {}, 2.0, 1.0) if "art" in path.name
                        else ImageTypeDecision(REAL_LIFE, "photo", {}, 2.0, 1.0))

            def close(self):
                pass

        with patch("animelibrary.type_ui.installed_siglip", return_value=self.paths.models), patch(
            "animelibrary.type_ui.SiglipModel", side_effect=lambda *_: Fake()
        ), patch.object(AiSettingsPane, "notify_completion") as notify:
            window = MainWindow(self.paths, None)
            window.show()
            self.addCleanup(self._close_test_window, window)
            library, pane = window.library, window.type_classification
            window.tabs.setCurrentWidget(library)
            self.wait_for(lambda: not library._loading and library.count.text() == "Sin resultados", library.count.text)
            self.assertFalse(calls)
            library.type_display.setCurrentIndex(library.type_display.findData("all"))
            self.wait_for(lambda: not library._loading and library.grid.count() == 3, library.count.text)
            self.assertEqual(library.profile_selector.currentText(), "Arte digital")
            self.assertEqual(window.preferences.profile, "art")
            self.assertEqual(library.type_display.currentData(), "all")
            self.assertFalse(calls)
            library.type_display.setCurrentIndex(library.type_display.findData("pending"))
            self.wait_for(lambda: not library._loading and library.grid.count() == 2, library.count.text)
            window.tabs.setCurrentWidget(window.settings_tabs)
            window.settings_tabs.setCurrentWidget(window.local_models)
            with patch("animelibrary.type_ui.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes):
                pane.pending.click()
                self.wait_for(lambda: pane.worker is None, pane.status.text)
            self.assertEqual(set(calls), {"old-art.png", "old-photo.png"})
            self.assertIn("1 arte · 1 vida real", pane.status.text())
            self.assertTrue(pane.bar.text().startswith("2 / 2 · "))
            notify.assert_called_once()
            window.tabs.setCurrentWidget(library)
            self.wait_for(lambda: not library._loading and library.grid.count() == 0, library.count.text)
            library.type_display.setCurrentIndex(library.type_display.findData("profile"))
            self.wait_for(lambda: not library._loading and library.grid.count() == 1, library.count.text)
            self.assertEqual(library.grid.item(0).text(), "old-art.png")

    def test_mixed_source_reports_empty_specialist_and_refreshes_organization(self):
        names = ("anime.png", "foto.png", "dudosa.png")
        for index, name in enumerate(names):
            with Image.new("RGB", (14, 14), (index * 45, 30, 0)) as image:
                image.save(self.source / name)
        originals = {path: path.read_bytes() for path in self.source.iterdir()}
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "source", self.source, self.paths.data)
            Indexer(Catalog(conn), self.paths.data, ScanControl()).run([self.source])

        class Classifier:
            device = "CPU"
            fallback = ""

            def predict(self, path, _):
                kind, category = (REAL_LIFE, "photo") if path.name == "foto.png" else (UNCLASSIFIED, "ambiguous")
                return ImageTypeDecision(kind, category, {}, 2.0, 1.0)

            def close(self):
                pass

        tagged = []

        class Specialist:
            device = "CPU"

            def predict(self, path, _):
                tagged.append(path.name)
                return [TagSuggestion("anime", "naruto", PIXAI_SOURCE, .98)], False

        bundle = Bundle(self.paths.models, "mixed", PIXAI_SOURCE)
        with patch("animelibrary.ai_ui.model_bundle", return_value=bundle), patch(
            "animelibrary.ai_ui.installed_bundle", return_value=bundle
        ) as configured, patch("animelibrary.ai_ui.open_model", return_value=Specialist()) as opened, patch(
            "animelibrary.type_ui.installed_siglip", return_value=self.paths.models
        ), patch("animelibrary.type_ui.SiglipModel", return_value=Classifier()), patch.object(
            AiSettingsPane, "notify_completion"
        ) as notify:
            window = MainWindow(self.paths, None)
            window.show()
            self.addCleanup(self._close_test_window, window)
            library, organizer, pane, tags = window.library, window.organization, window.type_classification, window.tags
            window.tabs.setCurrentWidget(window.analysis)
            tags.start.click()
            self.wait_for(lambda: tags.worker is None, tags.status.text)
            self.assertIn("0 imágenes elegibles", tags.status.text())
            self.assertIn("3 disponibles para clasificar con SigLIP 2", tags.status.text())
            opened.assert_not_called()
            notify.assert_not_called()
            with closing(connect(self.paths.database)) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM tag_sessions").fetchone()[0], 0)
                anime_id = conn.execute("SELECT id FROM images WHERE name='anime.png'").fetchone()[0]
                set_image_type(conn, (anime_id,), DIGITAL_ART)

            window.tabs.setCurrentWidget(window.settings_tabs)
            window.settings_tabs.setCurrentWidget(window.local_models)
            with patch("animelibrary.type_ui.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes):
                pane.pending.click()
                self.wait_for(lambda: pane.worker is None, pane.status.text)
            self.assertIn("1 vida real · 1 para revisión", pane.status.text())

            organizer.state_filter.setCurrentIndex(organizer.state_filter.findData(org.IDENTIFIED))
            self.wait_for(lambda: organizer.grid.isEnabled() and organizer.grid.count() == 0, organizer.summary.text)
            window.tabs.setCurrentWidget(window.analysis)
            window.analysis.specialist_toggle.setChecked(True)
            tags.start.click()
            self.wait_for(lambda: tags.worker is None, tags.status.text)
            configured.assert_called_with(self.paths, PIXAI_SOURCE)
            opened.assert_called_once()
            self.assertEqual(tagged, ["anime.png"])
            self.assertTrue(tags.bar.format().startswith("1 / 1 · "))

            window.tabs.setCurrentWidget(organizer)
            self.wait_for(lambda: organizer.grid.isEnabled() and organizer.grid.count() == 1, organizer.summary.text)
            self.assertEqual(organizer.grid.item(0).text(), "anime.png")
            window.tabs.setCurrentWidget(library)
            library.type_display.setCurrentIndex(library.type_display.findData("all"))
            self.wait_for(lambda: not library._loading and library.grid.count() == 0, library.count.text)

        with closing(connect(self.paths.database)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM pixai_inference WHERE state='done'").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM image_type_predictions").fetchone()[0], 2)
            self.assertIn("naruto", {label.name.casefold().replace(" ", "_") for label in labels_for(conn, anime_id)})
            self.assertEqual(conn.execute("SELECT image_type_source FROM images WHERE id=?", (anime_id,)).fetchone()[0],
                             "manual")
        self.assertEqual({path: path.read_bytes() for path in self.source.iterdir()}, originals)

    def test_unified_analysis_from_library_profile_updates_both_views(self):
        destination = self.paths.project_root / "destino"
        destination.mkdir()
        fixtures = {self.source / "anime.png": "red", self.source / "foto.png": "blue",
                    destination / "historica.png": "green"}
        for path, color in fixtures.items():
            with Image.new("RGB", (15, 15), color) as image:
                image.save(path)
        originals = {path: path.read_bytes() for path in fixtures}
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "source", self.source, self.paths.data)
            storage.configure(conn, "destination", destination, self.paths.data)
            Indexer(Catalog(conn), self.paths.data, ScanControl()).run([self.source, destination])

        class Classifier:
            device = "CPU"
            fallback = ""

            def analyze(self, path, _, *, classify, tag_real):
                if path.name == "foto.png":
                    return ImageTypeDecision(REAL_LIFE, "photo", {}, 1.0, 2.0), document_scores()
                return ImageTypeDecision(DIGITAL_ART, "anime", {}, 1.0, 2.0), None

            def close(self):
                pass

        class Specialist:
            device = "CPU"

            def predict(self, path, _):
                return [TagSuggestion("anime", "naruto", PIXAI_SOURCE, .98)], False

        bundle = Bundle(self.paths.models, "ui", PIXAI_SOURCE)
        with patch("animelibrary.analysis_ui.model_bundle", return_value=bundle), patch(
            "animelibrary.analysis_ui.installed_siglip", return_value=self.paths.models
        ), patch("animelibrary.analysis_ui.SiglipModel", return_value=Classifier()) as classifier, patch(
            "animelibrary.analysis_ui.open_model", return_value=Specialist()
        ) as specialist, patch.object(AiSettingsPane, "notify_completion") as notify:
            window = MainWindow(self.paths, None)
            window.show()
            self.addCleanup(self._close_test_window, window)
            library, organization, analysis = window.library, window.organization, window.analysis
            window.tabs.setCurrentWidget(library)
            chooser = library.profile_selector
            chooser.setCurrentIndex(chooser.findData("real"))
            self.assertEqual(window.profile_settings.profile.currentData(), "real")
            self.assertEqual(self.paths.load_preferences().profile, "real")
            self.assertEqual(self.app.property("myboruTheme"), "real")
            library.type_display.setCurrentIndex(library.type_display.findData("pending"))
            self.wait_for(lambda: not library._loading and library.grid.count() == 1, library.count.text)
            self.assertEqual(chooser.currentData(), "real")
            self.assertEqual(library.grid.item(0).data(Qt.ItemDataRole.AccessibleDescriptionRole), "Sin clasificar")
            classifier.assert_not_called()
            specialist.assert_not_called()

            window.tabs.setCurrentWidget(organization)
            organization.pending_types.setChecked(True)
            self.wait_for(lambda: organization.grid.isEnabled() and organization.grid.count() == 2,
                          organization.summary.text)
            self.assertFalse(organization.grid.selected)
            window.tabs.setCurrentWidget(analysis)
            analysis.start.click()
            self.wait_for(lambda: analysis.worker is None and analysis.progress is not None, analysis.status.text)
            self.assertIn("Análisis finalizado", analysis.status.text())
            self.assertTrue(analysis.bar.text().startswith("2 / 2 · "))
            self.assertEqual((analysis.progress.general, analysis.progress.specialized), (1, 1))
            notify.assert_called_once()
            specialist.assert_called_once()

            window.tabs.setCurrentWidget(organization)
            organization.pending_types.setChecked(False)
            self.wait_for(lambda: organization.grid.count() == 1, organization.summary.text)
            photo = organization.grid.item(0)
            self.assertEqual(photo.text(), "foto.png")
            self.assertEqual(photo.data(Qt.ItemDataRole.AccessibleDescriptionRole),
                             "Vida real · documento · texto_visible")
            window.tabs.setCurrentWidget(library)
            self.wait_for(lambda: not library._loading and library.grid.count() == 1, library.count.text)
            library._open_item(library.grid.item(0))
            editor = library.viewer.editor
            self.wait_for(lambda: editor.labels.count() > 0, "No se cargaron las etiquetas del visor")
            self.assertEqual(editor.labels.item(0).text(), "Sin clasificar")
            self.assertEqual(editor.labels.itemWidget(editor.labels.item(0)).objectName(), "imageTypeBadge")
            self.assertEqual(editor.labels.count(), 1)
            with closing(connect(self.paths.database)) as conn:
                set_image_type(conn, (library.viewer.entry.id,), REAL_LIFE)
            window._image_types_changed()
            library.type_display.setCurrentIndex(library.type_display.findData("profile"))
            self.wait_for(lambda: not library._loading and library.grid.count() == 1, library.count.text)
            library._open_item(library.grid.item(0))
            editor.set_entry(replace(library.viewer.entry, confirmed_people=("María", "Carlos")))
            self.wait_for(lambda: editor.labels.count() >= 3, "No se cargaron los nombres de personas")
            self.assertEqual([editor.labels.item(row).text() for row in range(3)], ["Vida real", "María", "Carlos"])
        self.assertEqual({path: path.read_bytes() for path in fixtures}, originals)

    def test_library_tag_bar_filters_and_follows_viewer_and_pages(self):
        for index, name in enumerate(("a.png", "b.png", "c.png")):
            with Image.new("RGB", (15, 15), (index * 65, 10, 0)) as image:
                image.save(self.source / name)
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "destination", self.source, self.paths.data)
            self._index_art(conn, [self.source])
            ids = {row["name"]: row["id"] for row in conn.execute("SELECT id,name FROM images")}
            for name, labels in {"a.png": ("shared", "blue_eyes"), "b.png": ("shared", "green_eyes")}.items():
                for label in labels:
                    edit_label(conn, ids[name], "visual", label)

        window = MainWindow(self.paths, None)
        window.show()
        self.addCleanup(self._close_test_window, window)
        library = window.library
        window.tabs.setCurrentWidget(library)
        self.wait_for(lambda: not library._loading and library.grid.count() == 3, library.count.text)
        bar, grid = library.label_bar, library.grid
        first = grid.item(0)
        grid.setCurrentItem(first)
        grid._select(first, Qt.KeyboardModifier.NoModifier)
        self.assertTrue(bar.isVisible())
        self.assertGreaterEqual(bar.geometry().top(), grid.geometry().bottom())
        self.assertEqual(bar.row.itemAt(0).widget().text(), "Arte digital")
        self.assertIsInstance(bar.row.itemAt(0).widget(), QLabel)
        filter_button = next(widget for widget in bar.content.findChildren(QPushButton) if widget.text() == "shared")
        filter_button.click()
        self.wait_for(lambda: not library._loading and grid.count() == 2, library.count.text)
        self.assertEqual(library.query.text, "shared")
        self.assertEqual(library.profile_selector.currentData(), "art")

        capacity = patch.object(grid, "visible_capacity", return_value=1)
        capacity.start()
        self.addCleanup(capacity.stop)
        library._resize_page(1)
        self.wait_for(lambda: not library._loading and grid.count() == 1, library.count.text)
        item = grid.item(0)
        grid.setCurrentItem(item)
        grid._select(item, Qt.KeyboardModifier.NoModifier)
        library.following.click()
        self.wait_for(lambda: not library._loading and grid.item(0).text() == "b.png", library.count.text)
        self.assertFalse(bar.isVisible())
        library.prior.click()
        self.wait_for(lambda: not library._loading and grid.item(0).text() == "a.png", library.count.text)
        library._open_item(grid.item(0))
        viewer = library.viewer
        self.assertTrue(viewer.label_bar.isVisible())
        surface_bottom = viewer.surface.mapTo(viewer, viewer.surface.rect().bottomLeft()).y()
        self.assertGreater(viewer.label_bar.geometry().top(), surface_bottom)
        viewer.editor.set_entry(replace(viewer.entry, confirmed_people=("María", "Carlos")))
        self.assertEqual([viewer.label_bar.row.itemAt(i).widget().text() for i in range(4)],
                         ["Arte digital", "María", "Carlos", "blue eyes"])
        viewer.next.click()
        self.wait_for(lambda: viewer.entry.name == "b.png" and viewer.next.isEnabled(), viewer.status.text)
        self.assertEqual([viewer.label_bar.row.itemAt(i).widget().text() for i in range(3)],
                         ["Arte digital", "green eyes", "shared"])
        content = viewer.label_bar.row.itemAt(1).widget()
        library.search.setText(" ".join(("shared", *(f"pending_{i}" for i in range(9)))))
        content.click()
        self.wait_for(lambda: "10 etiquetas" in viewer.status.text(), viewer.status.text)
        self.assertEqual(library.query.text, "shared")
        library.search.setText("shared")
        content.click()
        self.wait_for(lambda: library.query.text == "shared green_eyes", library.count.text)
        self.assertEqual(library.view_query.text, library.query.text)

    def test_viewer_discards_old_label_load_and_reuses_current_snapshot(self):
        for name in ("a", "b"):
            with Image.new("RGB", (16, 16), "blue") as image:
                image.save(self.source / f"{name}.png")
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "destination", self.source, self.paths.data)
            self._index_art(conn, [self.source])
            for row in conn.execute("SELECT id,name FROM images").fetchall():
                edit_label(conn, row["id"], "visual", f"etiqueta_{row['name'][0]}")

        window = MainWindow(self.paths, None)
        window.show()
        self.addCleanup(self._close_test_window, window)
        library = window.library
        self.wait_for(lambda: not library._loading and library.grid.count() == 2, library.count.text)
        first, second = (library.grid.item(i).data(Qt.ItemDataRole.UserRole) for i in range(2))
        editor = library.viewer.editor
        entered, release = Event(), Event()
        original = editor._read_snapshot

        def slow(entry):
            if entry.id == first.id:
                entered.set()
                release.wait(5)
            return original(entry)

        with patch.object(editor, "_read_snapshot", side_effect=slow) as read:
            try:
                library._open_entry(first)
                self.assertTrue(entered.wait(2))
                library._open_entry(second)
                self.assertTrue(all(label.name != "etiqueta_a" for label, _ in editor.buttons))
            finally:
                release.set()
            self.wait_for(lambda: bool(editor.buttons), "No se mostraron etiquetas de la segunda imagen")
            self.assertEqual([label.name for label, _ in editor.buttons], ["etiqueta_b"])
            self.assertEqual(read.call_count, 2)
            library._open_entry(second)
            self.assertEqual([label.name for label, _ in editor.buttons], ["etiqueta_b"])
            self.assertEqual(read.call_count, 2)

    def test_viewer_label_bar_preserves_hd_preview_zoom_and_gif(self):
        with Image.new("RGB", (2560, 1440), "blue") as hd:
            hd.save(self.source / "a.png")
        with Image.new("RGB", (24, 24), "red") as first, Image.new("RGB", (24, 24), "green") as second:
            first.save(self.source / "b.gif", save_all=True, append_images=[second], duration=80, loop=0)
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "destination", self.source, self.paths.data)
            self._index_art(conn, [self.source])
        window = MainWindow(self.paths, None)
        window.show()
        self.addCleanup(self._close_test_window, window)
        library = window.library
        window.tabs.setCurrentWidget(library)
        self.wait_for(lambda: not library._loading and library.grid.count() == 2, library.count.text)
        library._open_item(library.grid.item(0))
        viewer = library.viewer
        self.wait_for(lambda: not viewer.surface.picture.isNull(), viewer.status.text)
        self.assertEqual((viewer.surface.picture.width(), viewer.surface.picture.height()), (1920, 1080))
        self.assertEqual(viewer.label_bar.row.itemAt(0).widget().text(), "Arte digital")
        self.assertEqual(viewer.label_bar.row.count(), 2)  # The indicator and the stretch.
        viewer.surface.set_zoom(1.6)
        self.assertAlmostEqual(viewer.surface.zoom, 1.6)
        viewer.next.click()
        self.wait_for(lambda: viewer.entry.name == "b.gif" and viewer._movie is not None, viewer.status.text)
        self.assertEqual(viewer.surface.zoom, 1.0)
        viewer.surface.set_zoom(1.2)
        self.wait_for(lambda: viewer._movie.currentFrameNumber() == 1, viewer.status.text)
        self.assertAlmostEqual(viewer.surface.zoom, 1.2)
        self.assertTrue(viewer.label_bar.isVisible())

    def test_organization_tag_bar_filters_independently_of_candidates(self):
        for index, name in enumerate(("a.png", "b.png", "c.png")):
            with Image.new("RGB", (16, 16), (70, index * 40, 10)) as image:
                image.save(self.source / name)
        before = {path: path.read_bytes() for path in self.source.iterdir()}
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "source", self.source, self.paths.data)
            self._index_art(conn, [self.source])
            ids = {row["name"]: row["id"] for row in conn.execute("SELECT id,name FROM images")}
            for name, label in (("a.png", "cabello azul"), ("b.png", "cabello azul"), ("c.png", "rojo")):
                edit_label(conn, ids[name], "visual", label)
            edit_label(conn, ids["a.png"], "anime", "naruto")
            org.analyze(conn)

        window = MainWindow(self.paths, None)
        window.show()
        self.addCleanup(self._close_test_window, window)
        organizer = window.organization
        window.tabs.setCurrentWidget(organizer)
        grid = organizer.grid
        self.wait_for(lambda: grid.isEnabled() and grid.count() == 3, organizer.summary.text)
        item = next(grid.item(i) for i in range(3) if grid.item(i).text() == "a.png")
        grid.setCurrentItem(item)
        grid._select(item, Qt.KeyboardModifier.NoModifier)
        self.assertEqual(organizer.label_bar.row.itemAt(0).widget().text(), "Arte digital")
        self.assertIn("Naruto", self._proposal_chips(organizer.label_bar))
        button = next(widget for widget in organizer.label_bar.content.findChildren(QPushButton)
                      if widget.text() == "cabello azul")
        button.click()
        self.wait_for(lambda: grid.isEnabled() and grid.count() == 2, organizer.summary.text)
        self.assertEqual(organizer.content_tag, "cabello_azul")
        self.assertIsNone(organizer.active_tag)
        self.assertIs(window.tabs.currentWidget(), organizer)
        organizer._open(grid.item(0).data(Qt.ItemDataRole.UserRole))
        self.assertTrue(organizer.viewer.label_bar.isVisible())
        organizer.viewer.next.click()
        self.wait_for(lambda: organizer.viewer.entry.name == "b.png", organizer.summary.text)
        self.assertEqual(organizer.viewer.label_bar.row.itemAt(1).widget().text(), "cabello azul")
        organizer.content_filter_button.click()
        self.wait_for(lambda: grid.isEnabled() and grid.count() == 3, organizer.summary.text)
        self.assertIsNone(organizer.content_tag)
        with closing(connect(self.paths.database)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM file_operations").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM organization_assignments").fetchone()[0], 0)
        self.assertEqual({path: path.read_bytes() for path in self.source.iterdir()}, before)

    def test_organizer_selects_filter_across_pages_and_passes_unlimited_scope(self):
        destination = self.paths.project_root / "destino"
        destination.mkdir()
        names = ("known-a", "known-b", "known-other", "review", "unknown", "photo")
        for index, name in enumerate((*names, "organized")):
            folder = destination if name == "organized" else self.source
            with Image.new("RGB", (16, 16), (25 * index, 30, 110)) as image:
                image.save(folder / f"{name}.png")
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "source", self.source, self.paths.data)
            storage.configure(conn, "destination", destination, self.paths.data)
            self._index_art(conn, (self.source, destination))
            rows = {row["name"].split(".")[0]: row for row in conn.execute("SELECT * FROM images")}
            set_image_type(conn, (rows["photo"]["id"],), REAL_LIFE)
            for name in ("known-a", "known-b", "review", "unknown", "photo"):
                edit_label(conn, rows[name]["id"], "visual", "coincide")
            with conn:
                naruto = ensure_tag(conn, "anime", "naruto")
                for name, confidence in (("known-a", .92), ("known-b", .93), ("known-other", .94), ("review", .67)):
                    row = rows[name]
                    conn.execute("INSERT INTO pixai_inference VALUES (?,?,?,'done',0,NULL)",
                                 (row["id"], row["sha256"], "fixture"))
                    conn.execute("INSERT INTO image_tags VALUES (?,?,?,?)", (row["id"], naruto, PIXAI_SOURCE, confidence))
            org.analyze(conn)

        window = MainWindow(self.paths, None)
        window.show()
        self.addCleanup(self._close_test_window, window)
        library, pane = window.library, window.organization
        self.wait_for(lambda: library.grid.isEnabled() and library.grid.count() == 1, "No cargó Biblioteca")
        library.grid.select_page()
        library_selection = set(library.grid.selected)
        window.tabs.setCurrentWidget(pane)
        self.wait_for(lambda: pane.select_filter.isEnabled(), "No cargó Organizar")
        pane._resize_page(1)
        pane._set_content_tag("coincide")
        pane.state_filter.setCurrentIndex(pane.state_filter.findData(org.IDENTIFIED))

        def select_ready():
            return pane.select_filter.isEnabled() and not pane._querying and pane.grid.isEnabled()

        self.wait_for(lambda: select_ready() and pane.page_label.text() == "Página 1 / 2", pane.summary.text)
        expected = {rows[name]["id"] for name in ("known-a", "known-b")}
        pane.select_filter.click()
        self.wait_for(lambda: set(pane.grid.selected) == expected and select_ready(), "La selección no incluyó ambas páginas")
        self.assertEqual(pane.select_filter.checkState(), Qt.CheckState.Checked)
        self.assertEqual(pane.selection_count.text(), "2 seleccionadas")
        self.assertEqual(sum(value is None for value in pane.grid.selected.values()), 1)
        self.assertEqual({entry.id for entry in pane.selected_entries()}, expected)
        with patch.object(window.file_actions, "move") as move:
            pane._move_selected()
            self.assertEqual(set(move.call_args.args[0]), expected)
        pane.next_page.click()
        self.wait_for(lambda: select_ready() and pane.page_label.text() == "Página 2 / 2", pane.summary.text)
        self.assertEqual(set(pane.grid.selected), expected)
        pane.grid.gesture.emit(pane.grid.item(0), Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(pane.select_filter.checkState(), Qt.CheckState.PartiallyChecked)
        self.assertEqual(pane.selection_count.text(), "1 seleccionada")
        pane.select_filter.click()
        self.wait_for(lambda: select_ready() and pane.select_filter.checkState() == Qt.CheckState.Checked,
                      "No se restauró la selección")
        pane.select_filter.click()
        self.assertFalse(pane.grid.selected)

        started, release = Event(), Event()
        filtered_ids = org.filtered_ids

        def delayed(conn, **filters):
            started.set()
            release.wait(3)
            return filtered_ids(conn, **filters)

        with patch.object(org, "filtered_ids", side_effect=delayed):
            try:
                pane.select_filter.click()
                self.wait_for(started.is_set, "No empezó la selección")
                pane.state_filter.setCurrentIndex(pane.state_filter.findData(org.REVIEW))
            finally:
                release.set()
            self.wait_for(select_ready, pane.summary.text)
        self.assertFalse(pane.grid.selected)

        for state, name in ((org.REVIEW, "review"), (org.UNKNOWN, "unknown")):
            pane.state_filter.setCurrentIndex(pane.state_filter.findData(state))
            self.wait_for(select_ready, pane.summary.text)
            self.assertFalse(pane.grid.selected)
            pane.select_filter.click()
            self.wait_for(lambda: set(pane.grid.selected) == {rows[name]["id"]}, "El estado no se respetó")
            self.assertEqual(pane.select_filter.checkState(), Qt.CheckState.Checked)
        self.assertEqual(set(library.grid.selected), library_selection)

        pane.set_profile("real")
        self.wait_for(lambda: not pane._querying and pane.grid.isEnabled(), pane.summary.text)
        self.assertFalse(pane.grid.selected)
        pane.grid.select_ids(range(1, 2002))
        with patch.object(window.file_actions, "move") as move:
            pane._move_selected()
            self.assertEqual(len(move.call_args.args[0]), 2001)
        self.assertEqual(len(pane.grid.selected), 2001)
        with patch("animelibrary.file_ui.DestinationDialog") as dialog:
            window.file_actions.move(tuple(pane.grid.selected))
            dialog.assert_called_once()
        with closing(connect(self.paths.database)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM file_operations").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM classification_actions").fetchone()[0], 0)

    def test_organization_ctrl_shift_and_drag_keep_selection(self):
        for index in range(5):
            with Image.new("RGB", (16, 17), (0, index * 40, 80)) as image:
                image.save(self.source / f"{index}.png")
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "source", self.source, self.paths.data)
            self._index_art(conn, [self.source])
        window = MainWindow(self.paths, None)
        window.show()
        self.addCleanup(self._close_test_window, window)
        organizer = window.organization
        window.tabs.setCurrentWidget(organizer)
        grid = organizer.grid
        self.wait_for(lambda: grid.isEnabled() and grid.count() == 5, organizer.summary.text)

        def gesture(row, modifiers, *, jiggle=False):
            point = QPointF(grid.visualItemRect(grid.item(row)).center())
            left, none = Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton
            grid.mousePressEvent(QMouseEvent(QEvent.Type.MouseButtonPress, point, point, left, left, modifiers))
            if jiggle:
                moved = point + QPointF(QApplication.startDragDistance() + 1, 0)
                grid.mouseMoveEvent(QMouseEvent(QEvent.Type.MouseMove, moved, moved, none, left, modifiers))
            grid.mouseReleaseEvent(QMouseEvent(QEvent.Type.MouseButtonRelease, point, point, left, none, modifiers))

        ctrl, shift = Qt.KeyboardModifier.ControlModifier, Qt.KeyboardModifier.ShiftModifier
        plain = Qt.KeyboardModifier.NoModifier
        with patch("animelibrary.library_widgets.QDrag") as drag:
            gesture(0, plain)
            for row in range(1, 5):
                gesture(row, ctrl, jiggle=True)
            self.assertEqual(len(grid.selected), 5)
            gesture(2, ctrl)
            self.assertEqual(len(grid.selected), 4)
            gesture(0, plain)
            organizer.refresh()
            self.wait_for(grid.isEnabled, organizer.summary.text)
            gesture(4, shift, jiggle=True)
            self.assertEqual(len(grid.selected), 5)
            gesture(0, plain)
            gesture(2, ctrl)
            gesture(4, ctrl | shift, jiggle=True)
            self.assertEqual(len(grid.selected), 4)
            drag.assert_not_called()
        grid.gesture.emit(None, plain)
        self.assertEqual(organizer.selection_count.text(), "0 seleccionadas")

    def test_organization_anime_chip_approves_single_and_multiple(self):
        destination = self.paths.project_root / "destino"
        destination.mkdir()
        for index in range(6):
            with Image.new("RGB", (16, 17), (0, index * 40, 80)) as image:
                image.save(self.source / f"{index}.png")
        originals = {path: path.read_bytes() for path in self.source.iterdir()}
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "source", self.source, self.paths.data)
            storage.configure(conn, "destination", destination, self.paths.data)
            self._index_art(conn, [self.source])
            ids = {row["name"]: row["id"] for row in conn.execute("SELECT id,name FROM images")}
            for image_id in ids.values():
                edit_label(conn, image_id, "visual", "cabello rosa")
            edit_label(conn, ids["0.png"], "anime", "naruto")
            edit_label(conn, ids["1.png"], "visual", "naruto")
            edit_label(conn, ids["4.png"], "anime", "bleach")
            set_image_type(conn, (ids["5.png"],), REAL_LIFE)
            org.analyze(conn)

        window = MainWindow(self.paths, None)
        window.show()
        self.addCleanup(self._close_test_window, window)
        organizer = window.organization
        window.tabs.setCurrentWidget(organizer)
        grid = organizer.grid
        profile = window.profile_settings.profile
        profile.setCurrentIndex(profile.findData("both"))
        self.wait_for(lambda: grid.isEnabled() and grid.count() == 6, organizer.summary.text)

        def select(name):
            item = next(grid.item(row) for row in range(grid.count()) if grid.item(row).text() == name)
            grid.setCurrentItem(item)
            grid._select(item, Qt.KeyboardModifier.NoModifier)

        def chip(text):
            return next(organizer.label_bar.row.itemAt(i).widget()
                        for i in range(organizer.label_bar.row.count() - 1)
                        if organizer.label_bar.row.itemAt(i).widget().text() == text)

        def count():
            with closing(connect(self.paths.database)) as conn:
                return conn.execute("SELECT count(*) FROM organization_assignments").fetchone()[0]

        select("1.png")
        self.assertNotIsInstance(chip("naruto"), AnimeLabelButton)
        self.assertNotIsInstance(chip("cabello rosa"), AnimeLabelButton)
        select("0.png")
        previews = []

        def review(dialog):
            table = dialog.findChild(QTableView).model()
            text = " ".join(label.text() for label in dialog.findChildren(QLabel))
            previews.append((dialog.windowTitle(), table.rowCount(), text, set(grid.selected)))
            ok = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok)
            if len(previews) in (1, 3, 5):
                return QDialog.DialogCode.Rejected
            if len(previews) == 4:
                self.assertFalse(ok.isEnabled())
                dialog.authorize.setChecked(True)
            self.assertTrue(ok.isEnabled())
            return QDialog.DialogCode.Accepted

        def finish(n, assignments):
            self.wait_for(lambda: len(previews) == n and not window.file_actions.active
                          and count() == assignments and grid.isEnabled(), organizer.status.text)

        with patch.object(PreviewDialog, "exec", new=review), patch.object(
            window.file_actions, "_execute"
        ) as move:
            self._right_release(chip("naruto"))
            finish(1, 0)
            self.assertEqual(set(grid.selected), {ids["0.png"]})
            self._right_release(chip("naruto"))
            finish(2, 1)
            chip("cabello rosa").click()
            self.wait_for(lambda: grid.isEnabled() and organizer.content_tag == "cabello_rosa", organizer.status.text)
            self.assertEqual(set(grid.selected), {ids["0.png"]})
            grid.select_page()
            grid.setCurrentItem(next(grid.item(row) for row in range(6) if grid.item(row).text() == "0.png"))
            organizer._details()
            self._right_release(chip("naruto"))
            finish(3, 1)
            self.assertEqual(set(grid.selected), set(ids.values()))
            self._right_release(chip("naruto"))
            finish(4, 5)
            self.assertEqual(previews[3][:2], ("Aprobar propuestas", 5))
            self.assertIn("Vida real excluidas", previews[3][2])
            self.assertEqual(previews[3][3], set(ids.values()))
            self.assertEqual(organizer.content_tag, "cabello_rosa")
            organizer.approve.click()
            finish(5, 5)
            self.assertEqual(previews[4][0], "Organizar por anime")
            move.assert_not_called()
        with closing(connect(self.paths.database)) as conn:
            self.assertEqual(conn.execute("SELECT count(DISTINCT tag_id) FROM organization_assignments").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM file_operations").fetchone()[0], 0)
            assigned = {r[0] for r in conn.execute("SELECT image_id FROM organization_assignments")}
            self.assertNotIn(ids["5.png"], assigned)
            self.assertIn("bleach", {label.name for label in labels_for(conn, ids["4.png"])})
        self.assertEqual({path: path.read_bytes() for path in self.source.iterdir()}, originals)

    def test_retry_mode_counts_selected_unclassified_and_refreshes_both_views(self):
        destination = self.paths.project_root / "destino"
        destination.mkdir()
        originals = {}
        for folder, name, color in ((self.source, "origen.png", "blue"), (destination, "destino.png", "green")):
            path = folder / name
            with Image.new("RGB", (16, 17), color) as image:
                image.save(path)
            originals[path] = path.read_bytes()
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "source", self.source, self.paths.data)
            storage.configure(conn, "destination", destination, self.paths.data)
            Indexer(Catalog(conn), self.paths.data, ScanControl()).run([self.source, destination])

        class Classifier:
            device = "CPU"
            fallback = ""

            def analyze(self, path, _, *, classify, tag_real):
                return ImageTypeDecision(REAL_LIFE, "photo", {}, -5.0, 3.0), document_scores()

            def close(self):
                pass

        with patch("animelibrary.analysis_ui.installed_siglip", return_value=self.paths.models), patch(
            "animelibrary.analysis_ui.SiglipModel", return_value=Classifier()
        ), patch("animelibrary.analysis_ui.open_model") as specialist, patch.object(
            AiSettingsPane, "notify_completion"
        ), patch("animelibrary.analysis_ui.QMessageBox.question", side_effect=(
            QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes,
        )) as confirm:
            window = MainWindow(self.paths, None)
            window.show()
            self.addCleanup(self._close_test_window, window)
            library, organizer, analysis = window.library, window.organization, window.analysis
            library.profile_selector.setCurrentIndex(library.profile_selector.findData("real"))
            library.type_display.setCurrentIndex(library.type_display.findData("pending"))
            self.wait_for(lambda: not library._loading and library.grid.count() == 1, library.count.text)
            window.tabs.setCurrentWidget(analysis)
            analysis.roles["source"].setChecked(False)
            analysis.reanalyze.click()
            self.wait_for(lambda: analysis.worker is None and analysis.progress is not None, analysis.status.text)
            self.assertIn("Imágenes elegibles · 1", confirm.call_args.args[2])
            self.assertEqual((analysis.progress.total, analysis.progress.typed), (1, 1))
            with closing(connect(self.paths.database)) as conn:
                by_name = dict(conn.execute("SELECT name,image_type FROM images"))
            self.assertEqual(by_name, {"destino.png": REAL_LIFE, "origen.png": UNCLASSIFIED})
            analysis.roles["source"].setChecked(True)
            analysis.reanalyze.click()
            self.wait_for(lambda: analysis.worker is None and confirm.call_count == 2, analysis.status.text)
            self.assertIn("SigLIP 2", confirm.call_args.args[2])
            self.assertIn("Sin clasificar (tipo visual) · 1", confirm.call_args.args[2])
            self.assertEqual(analysis.progress.status, "cancelled")
            with closing(connect(self.paths.database)) as conn:
                self.assertEqual(conn.execute("SELECT image_type FROM images WHERE name='origen.png'").fetchone()[0],
                                 UNCLASSIFIED)
            analysis.reanalyze.click()
            self.wait_for(lambda: analysis.worker is None and confirm.call_count == 3, analysis.status.text)
            self.assertEqual((analysis.progress.processed, analysis.progress.real), (1, 1))
            specialist.assert_not_called()
            window.tabs.setCurrentWidget(organizer)
            self.wait_for(lambda: organizer.grid.isEnabled() and organizer.grid.count() == 1, organizer.summary.text)
            self.assertIn("Vida real", organizer.grid.item(0).data(Qt.ItemDataRole.AccessibleDescriptionRole))
            window.tabs.setCurrentWidget(library)
            self.wait_for(lambda: not library._loading and library.grid.count() == 0, library.count.text)
        self.assertEqual({path: path.read_bytes() for path in originals}, originals)

    def test_real_tag_tools_filter_analyze_remove_restore_and_retag(self):
        fixtures = {}
        for name, color in (("parque.png", "blue"), ("calle.png", "green")):
            path = self.source / name
            with Image.new("RGB", (18, 18), color) as image:
                image.save(path)
            fixtures[path] = path.read_bytes()
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "source", self.source, self.paths.data)
            Indexer(Catalog(conn), self.paths.data, ScanControl()).run([self.source])
            ids = {row["name"]: row["id"] for row in conn.execute("SELECT id,name FROM images")}
            set_image_type(conn, tuple(ids.values()), REAL_LIFE)
            edit_label(conn, ids["parque.png"], "visual", "zona verde")
            edit_label(conn, ids["calle.png"], "visual", "avenida")

        def labels(name):
            with closing(connect(self.paths.database)) as conn:
                return {item.name for item in labels_for(conn, ids[name])}

        window = MainWindow(self.paths, None, preferences=Preferences(profile="real"))
        window.show()
        self.addCleanup(self._close_test_window, window)
        org_view = window.organization
        window.tabs.setCurrentWidget(org_view)
        self.wait_for(lambda: org_view.grid.isEnabled() and org_view.grid.count() == 2, org_view.summary.text)

        def browse(dialog):
            names = [dialog.results.item(row).text() for row in range(dialog.results.count())]
            self.assertEqual(names, ["avenida", "zona verde"])
            dialog.search.setText("zona")
            self.assertEqual(dialog.results.count(), 1)
            dialog.results.setCurrentRow(0)
            dialog._accept()
            return dialog.result()

        with patch.object(DescriptiveTagDialog, "exec", new=browse):
            org_view.active_tag_button.click()
        self.wait_for(lambda: org_view.grid.isEnabled() and org_view.grid.count() == 1, org_view.summary.text)
        self.assertEqual(org_view.active_tag_button.text(), "zona verde")
        with patch.object(DescriptiveTagDialog, "exec", return_value=QDialog.DialogCode.Rejected) as dialog:
            org_view.all_tags.click()
            dialog.assert_called_once()
        self.assertEqual(org_view.content_tag, "zona_verde")
        org_view.clear_active_tag.click()
        self.wait_for(lambda: org_view.grid.isEnabled() and org_view.grid.count() == 2, org_view.summary.text)
        self.assertEqual(org_view.active_tag_button.text(), "Todas")
        self.assertEqual((labels("parque.png"), labels("calle.png")), ({"zona_verde"}, {"avenida"}))
        self.assertEqual(window.preferences.profile, "real")
        with patch.object(DescriptiveTagDialog, "exec", new=browse):
            org_view.active_tag_button.click()
        self.wait_for(lambda: org_view.grid.isEnabled() and org_view.grid.count() == 1, org_view.summary.text)

        calls = []

        class Classifier:
            device, fallback = "CPU", ""

            def close(self):
                pass

            def analyze(self, path, _, *, classify, tag_real):
                calls.append((path.name, classify, tag_real))
                scores = document_scores()
                if len(calls) > 1:
                    scores["documento"] = (-18, -18)
                return None, scores

        with patch("animelibrary.analysis_ui.installed_siglip", return_value=self.paths.models), patch(
            "animelibrary.analysis_ui.SiglipModel", return_value=Classifier()
        ), patch("animelibrary.analysis_ui.open_model") as specialist, patch.object(
            AiSettingsPane, "notify_completion"
        ), patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes) as confirm:
            org_view.analyze_button.click()
            self.wait_for(lambda: len(calls) == 1 and window.analysis.worker is None, window.analysis.status.text)
            self.assertEqual(confirm.call_args.args[1], "Analizar etiquetas")
            self.assertIn("Imágenes elegibles · 1", confirm.call_args.args[2])
            self.assertEqual(calls, [("parque.png", False, True)])
            self.assertEqual(labels("parque.png"), {"zona_verde", "documento", "texto_visible"})
            window.tabs.setCurrentWidget(org_view)
            self.wait_for(lambda: org_view.grid.isEnabled() and org_view.grid.count() == 1, org_view.summary.text)
            self.assertEqual(org_view.content_tag, "zona_verde")
            org_view.grid.select_page()
            menu = org_view.label_tools.menu()
            menu.aboutToShow.emit()
            actions = {action.text().removesuffix("…"): action for action in menu.actions()}
            actions[RETAG].trigger()
            self.wait_for(lambda: len(calls) == 2 and window.analysis.worker is None, window.analysis.status.text)
            self.assertEqual(confirm.call_args.args[1], RETAG)
            self.assertEqual(labels("parque.png"), {"zona_verde", "texto_visible"})
            self.assertEqual(labels("calle.png"), {"avenida"})
            specialist.assert_not_called()

        window.tabs.setCurrentWidget(org_view)
        self.wait_for(lambda: org_view.grid.isEnabled() and len(org_view.grid.selected) == 1, org_view.summary.text)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No) as confirm:
            actions[REMOVE].trigger()
            self.wait_for(lambda: confirm.called and not window._maintenance_active, org_view.summary.text)
            self.assertIn("Etiquetas manuales que se conservarán · 1", confirm.call_args.args[2])
            self.assertIn("SigLIP 2 · 1", confirm.call_args.args[2])
            self.assertEqual(labels("parque.png"), {"zona_verde", "texto_visible"})
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            actions[REMOVE].trigger()
            self.wait_for(lambda: not window._maintenance_active and labels("parque.png") == {"zona_verde"},
                          org_view.summary.text)
            window.tabs.setCurrentWidget(window.library)
            menu = window.library.label_tools.menu()
            menu.aboutToShow.emit()
            actions = {action.text().removesuffix("…"): action for action in menu.actions()}
            self.assertFalse(actions[REMOVE].isEnabled())
            self.assertTrue(actions[RESTORE].isEnabled())
            actions[RESTORE].trigger()
            self.wait_for(lambda: not window._maintenance_active and labels("parque.png") == {
                "zona_verde", "texto_visible"
            }, window.statusBar().currentMessage)
        self.assertEqual({path: path.read_bytes() for path in fixtures}, fixtures)

    def test_organization_profiles_keep_pending_and_scope_anime_approval(self):
        cases = (("arte.png", DIGITAL_ART), ("foto.png", REAL_LIFE), ("pendiente.png", UNCLASSIFIED))
        for index, (name, _) in enumerate(cases):
            with Image.new("RGB", (16, 16), (index * 45, 0, 0)) as image:
                image.save(self.source / name)
        target = self.paths.project_root / "destino"
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "source", self.source, self.paths.data)
            storage.configure(conn, "destination", target, self.paths.data)
            Indexer(Catalog(conn), self.paths.data, ScanControl()).run([self.source])
            ids = {row["name"]: row["id"] for row in conn.execute("SELECT id,name FROM images")}
            for name, kind in cases:
                if kind != UNCLASSIFIED:
                    set_image_type(conn, (ids[name],), kind)
            series, = org.search_series(conn, "naruto", exact=True)
            org.assign(conn, tuple(item.entry for item in org.page(conn, 0, target)[0]
                                   if item.entry.image_type != REAL_LIFE), series)
            self.assertEqual({row["image_id"] for row in org.approved_targets(conn, target, 100)},
                             {ids["arte.png"], ids["pendiente.png"]})

        window = MainWindow(self.paths, None)
        window.show()
        self.addCleanup(self._close_test_window, window)
        organizer, profile = window.organization, window.profile_settings.profile
        window.tabs.setCurrentWidget(organizer)

        def expect(names):
            grid = organizer.grid
            self.wait_for(lambda: grid.isEnabled() and {grid.item(i).text() for i in range(grid.count())} == names,
                          organizer.summary.text)

        expect({"arte.png"})
        self.assertTrue(organizer.assign_anime.isVisible() or organizer.assign_anime in organizer.toolbar.omitted)
        self.assertTrue(organizer.approve.isEnabled())
        selector = organizer.profile_selector
        self.assertTrue(selector.isVisible())
        self.assertEqual(selector.currentData(), "art")
        with patch("animelibrary.analysis_ui.AnalysisWorker") as model:
            selector.setCurrentIndex(selector.findData("real"))
            model.assert_not_called()
        self.assertEqual((profile.currentData(), window.library.profile_selector.currentData()), ("real", "real"))
        self.assertEqual(self.paths.load_preferences().profile, "real")
        self.assertEqual(self.app.property("myboruTheme"), "real")
        expect({"foto.png"})
        self.assertTrue(organizer.assign_anime.isHidden())
        self.assertTrue(organizer.approve.isHidden())
        self.assertNotIn(organizer.assign_anime, organizer.toolbar.omitted)
        self.assertNotIn(organizer.approve, organizer.toolbar.omitted)
        self.assertTrue(organizer.analyze_button.isVisible())
        self.assertTrue(organizer.active_tag_button.isVisible())
        self.assertTrue(organizer.all_tags.isVisible())
        self.assertTrue(organizer.clear_active_tag.isVisible())
        self.assertTrue(organizer.manual_move.isVisible() or organizer.manual_move in organizer.toolbar.omitted)
        self.assertFalse(window._can_organize())
        self.assertTrue(organizer.state_filter.isVisible())
        self.assertEqual(organizer.state_filter.count(), 4)
        self.assertIn("1 sin identificar", organizer.summary.text())
        preferences = self.paths.load_preferences()
        theme = self.app.property("myboruTheme")
        organizer.pending_types.setChecked(True)
        expect({"pendiente.png"})
        self.assertEqual(self.paths.load_preferences(), preferences)
        self.assertEqual(self.app.property("myboruTheme"), theme)
        organizer.pending_types.setChecked(False)
        expect({"foto.png"})
        browser_profile = window.library.profile_selector
        browser_profile.setCurrentIndex(browser_profile.findData("both"))
        self.assertEqual((selector.currentData(), profile.currentData()), ("both", "both"))
        self.assertEqual(self.paths.load_preferences().profile, "both")
        self.assertEqual(self.app.property("myboruTheme"), "both")
        expect({"arte.png", "foto.png"})
        self.assertTrue(organizer.assign_anime.isVisible() or organizer.assign_anime in organizer.toolbar.omitted)
        self.assertTrue(organizer.system_selector.isVisible())
        organizer.system_selector.setCurrentIndex(organizer.system_selector.findData("real"))
        expect({"foto.png"})
        self.assertTrue(organizer.assign_anime.isHidden())
        organizer.system_selector.setCurrentIndex(organizer.system_selector.findData("art"))
        expect({"arte.png"})
        self.assertFalse(target.exists())

    def test_catalog_data_reanalysis_uses_only_the_confirmed_view_selection(self):
        with Image.new("RGB", (16, 16), "red") as image:
            image.save(self.source / "arte.png")
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "source", self.source, self.paths.data)
            self._index_art(conn, [self.source])
            image = tuple(conn.execute("SELECT id,sha256 FROM images").fetchone())
        window = MainWindow(self.paths, None)
        self.addCleanup(self._close_test_window, window)
        data = window.catalog_data
        self.wait_for(window._can_maintain, "La ventana no terminó de cargar")
        data.selection_source.setCurrentIndex(data.selection_source.findData("source"))
        with patch.object(data, "selected_ids", return_value=(image[0], 999)) as selection, patch.object(
            data, "reanalyze", return_value=True
        ) as reanalyze:
            messages = []

            def reject(dialog):
                messages.append(dialog.text())
                return QMessageBox.StandardButton.No

            with patch.object(QMessageBox, "exec", new=reject):
                data.reanalysis_button.click()
            self.assertIn("1 imagen disponible", messages[0])
            self.assertIn("no disponibles o fuera de Arte digital: 1", messages[0])
            reanalyze.assert_not_called()
            with patch.object(QMessageBox, "exec", return_value=QMessageBox.StandardButton.Yes):
                data.reanalysis_button.click()
            selection.assert_called_with("source")
            reanalyze.assert_called_once_with((image,))

    def test_catalog_reset_confirmation_precedes_catalog_replacement(self):
        window = MainWindow(self.paths, None)
        self.addCleanup(self._close_test_window, window)
        data = window.catalog_data
        self.wait_for(window._can_maintain, "La ventana no terminó de cargar")
        with patch("animelibrary.catalog_admin_ui.QInputDialog.getText", return_value=("reiniciar", True)) as ask, patch(
            "animelibrary.catalog_admin_ui.admin.reset_catalog"
        ) as reset:
            data.reset_button.click()
            self.assertIn("Imágenes indexadas · 0", ask.call_args.args[2])
            self.assertIn("REINICIAR", ask.call_args.args[2])
            self.assertIn("La confirmación no coincide", data.status.text())
            reset.assert_not_called()
        self.assertFalse(self.paths.backups.exists())

    def test_native_picker_adds_single_and_multiple_folders_and_restores_last_visit(self):
        nested = self.source / "Subcarpeta"
        nested.mkdir()
        sibling = self.paths.project_root / "Otro origen"
        sibling.mkdir()
        last_visited = self.paths.project_root / "Última carpeta visitada"
        last_visited.mkdir()
        missing = self.paths.project_root / "Carpeta ausente"

        window = MainWindow(self.paths, None)
        window.show()

        def close():
            window.close()
            self.wait_for(lambda: not window.isVisible(), "La ventana no terminó de cerrar")

        self.addCleanup(close)
        locations = window.locations
        window.tabs.setCurrentWidget(locations)
        self.assertFalse(hasattr(locations, "root_path"))
        self.assertFalse(hasattr(locations, "add_path"))
        self.assertFalse(locations.root_list.acceptDrops())
        with patch("animelibrary.locations_ui.choose_source_folders", side_effect=[
            ((self.source,), self.paths.project_root),
            ((self.source, nested, missing, sibling), last_visited),
            ((), nested),
        ]) as picker:
            locations.add_source.click()
            self.wait_for(lambda: len(locations.sources) == 1 and locations.add_source.isEnabled(), locations.notice.text)
            picker.assert_called_once_with(int(window.winId()), None)

            with patch.object(locations, "_show_location_errors") as warned:
                locations.add_source.click()
                self.wait_for(lambda: warned.called, locations.notice.text)
            errors = dict(warned.call_args.args[1])
            self.assertIn("solapa", errors[nested])
            self.assertIn("ya está configurada", errors[self.source])
            self.assertIn(missing, errors)
            self.assertCountEqual([row.path for row in locations.sources], [self.source, sibling])
            self.assertEqual(picker.call_args.args[1], self.paths.project_root)
            self.wait_for(locations.add_source.isEnabled, locations.notice.text)

            locations.add_source.click()
            self.assertEqual(picker.call_args.args[1], last_visited)
            self.assertEqual(self.paths.load_source_picker_folder(), nested)
            self.assertIsNone(window.scan_worker)

        close()
        reopened = MainWindow(self.paths, None)
        self.assertCountEqual([row.path for row in reopened.locations.sources], [self.source, sibling])
        self.assertEqual(reopened.locations.source_picker_folder, nested)
        reopened.close()
        self.wait_for(lambda: not reopened._busy(), "La segunda ventana no terminó de cerrar")

    def test_content_filter_and_viewer_correction_without_input_automation(self):
        for name, color in zip("abcde", ("red", "blue", "yellow", "green", "orange")):
            with Image.new("RGB", (12, 12), color) as image:
                image.save(self.source / f"{name}.png")
        before = {path.name: path.read_bytes() for path in self.source.glob("*.png")}
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "destination", self.source, self.paths.data)
            self._index_art(conn, [self.source])
            ids = {row["name"]: row["id"] for row in conn.execute("SELECT id,name FROM images")}
            with conn:
                for name, code in (("a.png", "g"), ("b.png", "e"), ("c.png", "s"), ("d.png", "s")):
                    tag = ensure_tag(conn, "rating", f"rating:{code}")
                    conn.execute("INSERT INTO image_tags VALUES (?,?,?,.85)", (ids[name], tag, PIXAI_SOURCE))
            for name in ("a.png", "b.png", "c.png", "e.png"):
                edit_label(conn, ids[name], "visual", "blue_eyes")
        window = MainWindow(self.paths, None)
        window.show()

        def close():
            window.close()
            self.wait_for(lambda: not window.isVisible(), "La ventana no cerró")

        self.addCleanup(close)
        library = window.library
        library._page_size = 1
        self.enterContext(patch.object(library.grid, "visible_capacity", return_value=1))
        library.load_page(0)
        self.wait_for(lambda: not library._loading and library.count.text() == "5 resultados", library.count.text)
        self.assertEqual(library.content_filter.currentText(), "Todas")

        library.search.setText("blue_eyes")
        library.content_filter.setCurrentIndex(library.content_filter.findData("sfw"))
        self.wait_for(lambda: not library._loading and library.count.text() == "2 resultados", library.count.text)
        library._open_item(library.grid.item(0))
        viewer = library.viewer
        self.wait_for(lambda: viewer.editor.rating_label.text() == "General · PixAI v1.0", viewer.status.text)
        viewer.move.emit(True)
        self.wait_for(lambda: viewer.entry.name == "c.png", viewer.status.text)
        self.wait_for(lambda: viewer.editor.rating_label.text() == "Sensitive · PixAI v1.0", viewer.status.text)
        viewer.move.emit(False)
        self.wait_for(lambda: viewer.entry.name == "a.png", viewer.status.text)

        viewer.editor._set_rating("e")
        self.wait_for(lambda: viewer.editor.rating_label.text() == "Explicit · Manual", viewer.status.text)
        self.assertTrue(viewer.editor.reset_rating.isEnabled())
        viewer.back.emit()
        self.wait_for(lambda: not library._loading and library.count.text() == "1 resultado", library.count.text)
        self.assertEqual(library.content_filter.currentText(), "SFW")
        self.assertEqual(library.grid.item(0).text(), "c.png")
        library.content_filter.setCurrentIndex(library.content_filter.findData("nsfw"))
        self.wait_for(lambda: not library._loading and library.count.text() == "2 resultados", library.count.text)
        self.assertEqual(library.grid.item(0).text(), "a.png")
        library._open_item(library.grid.item(0))
        self.wait_for(lambda: viewer.editor.rating_label.text() == "Explicit · Manual", viewer.status.text)
        viewer.editor._set_rating(None)
        self.wait_for(lambda: viewer.editor.rating_label.text() == "General · PixAI v1.0", viewer.status.text)
        viewer.back.emit()
        self.wait_for(lambda: not library._loading and library.count.text() == "1 resultado", library.count.text)
        self.assertEqual(library.grid.item(0).text(), "b.png")
        self.assertEqual(library.search.text(), "blue_eyes")
        self.assertEqual({path.name: path.read_bytes() for path in self.source.glob("*.png")}, before)

    def test_real_viewer_separates_rating_and_type_diagnostics(self):
        path = self.source / "foto.png"
        with Image.new("RGB", (20, 20), "blue") as image:
            image.save(path)
        original = path.read_bytes()
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "destination", self.source, self.paths.data)
            Indexer(Catalog(conn), self.paths.data, ScanControl()).run([self.source])
            row = conn.execute("SELECT * FROM images").fetchone()
            prediction = ImageTypeDecision(REAL_LIFE, "photo", {"photo": (-6, -7), "anime": (-11, -12)}, -6.5, 5)
            save_type_result(conn, row, prediction, None, "CPU")
            with conn:
                rating = ensure_tag(conn, "rating", "rating:e")
                conn.execute("INSERT INTO image_tags VALUES (?,?,?,.91)", (row["id"], rating, PIXAI_SOURCE))
            edit_label(conn, row["id"], "visual", "rating:g")
            edit_label(conn, row["id"], "visual", "retrato")
        window = MainWindow(self.paths, None, preferences=Preferences(profile="real"))
        window.show()
        self.addCleanup(self._close_test_window, window)
        library = window.library
        self.wait_for(lambda: not library._loading and library.grid.count() == 1, library.count.text)
        library.grid.select_page()
        self.assertEqual(library.grid.item(0).data(Qt.ItemDataRole.AccessibleDescriptionRole), "Vida real · retrato")
        library._open_item(library.grid.item(0))
        viewer = library.viewer
        self.wait_for(lambda: bool(viewer.editor.buttons), "No se cargaron las etiquetas del retrato")
        self.assertEqual([label.name for label, _ in viewer.editor.buttons], ["retrato"])
        self.assertEqual(viewer.editor.rating_label.text(), "Sin clasificar")
        self.assertIn("Análisis general pendiente", viewer.label_bar.row.itemAt(0).widget().toolTip())
        self.assertTrue(viewer.editor.diagnostic_button.isVisible())

        def inspect(dialog):
            self.assertIn(METHOD, dialog.text())
            self.assertIn("Candidata · Fotografía", dialog.text())
            self.assertIn("UTC", dialog.text())
            self.assertIn("Vida real menos Arte digital +5.00", dialog.informativeText())
            self.assertIn("photo  -6.00 / -7.00", dialog.detailedText())
            return QMessageBox.StandardButton.Ok

        with patch.object(QMessageBox, "exec", new=inspect):
            viewer.editor.diagnostic_button.click()
        self.assertEqual(path.read_bytes(), original)

    def test_type_diagnostic_is_accessible_for_unclassified_images(self):
        destination = self.paths.project_root / "destino"
        destination.mkdir()
        files = (
            (self.source / "revision.png", "red"),
            (destination / "sin-analisis.png", "green"),
            (destination / "parcial.png", "purple"),
            (destination / "error.png", "blue"),
            (destination / "manual.png", "yellow"),
        )
        for path, color in files:
            with Image.new("RGB", (20, 20), color) as image:
                image.save(path)
        originals = {path: path.read_bytes() for path, _ in files}
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "source", self.source, self.paths.data)
            storage.configure(conn, "destination", destination, self.paths.data)
            Indexer(Catalog(conn), self.paths.data, ScanControl()).run([self.source, destination])
            rows = {row["name"]: row for row in conn.execute("SELECT * FROM images")}
            scores = {"photo": (-6.8, -7.2), "anime": (-7.6, -8.2)}
            review = ImageTypeDecision(UNCLASSIFIED, "photo", {
                **scores, "aspect:photo": (-6.9, -7.3), "aspect:anime": (-7.7, -8.3),
            }, -7.0, .9, "close_types")
            save_type_result(conn, rows["revision.png"], review, None, "CPU")
            save_type_result(conn, rows["parcial.png"], review, None, "CPU")
            with conn:
                conn.execute("UPDATE image_type_predictions SET scores=NULL,method=? WHERE image_id=?",
                             (PRIOR_METHODS[-1], rows["parcial.png"]["id"]))
            save_type_result(conn, rows["error.png"], None, "Error sintético de lectura.", "CPU")
            classified = ImageTypeDecision(REAL_LIFE, "photo", scores, -7.0, 5.0)
            save_type_result(conn, rows["manual.png"], classified, None, "CPU")
            set_image_type(conn, (rows["manual.png"]["id"],), UNCLASSIFIED)

        def snapshot():
            with closing(connect(self.paths.database)) as conn:
                return tuple(tuple(row) for row in conn.execute(
                    """SELECT i.id,i.image_type,i.image_type_source,p.status,p.scores
                       FROM images i LEFT JOIN image_type_predictions p ON p.image_id=i.id ORDER BY i.id"""
                ))

        before = snapshot()
        window = MainWindow(self.paths, None)
        window.show()
        self.addCleanup(self._close_test_window, window)

        def show_diagnostic(pane, name):
            item = next(pane.grid.item(i) for i in range(pane.grid.count()) if pane.grid.item(i).text() == name)
            pane.grid.itemActivated.emit(item)
            viewer = pane.viewer
            self.assertEqual(viewer.entry.name, name)
            self.wait_for(lambda: viewer.editor.diagnostic is not None, "No se cargó el diagnóstico")
            self.assertTrue(viewer.editor.diagnostic_button.isVisible())
            contents = []

            def inspect(dialog):
                contents.extend((dialog.text(), dialog.informativeText(), dialog.detailedText()))
                return QMessageBox.StandardButton.Ok

            with patch.object(QMessageBox, "exec", new=inspect):
                viewer.editor.diagnostic_button.click()
            viewer.back.emit()
            return contents

        organizer = window.organization
        window.tabs.setCurrentWidget(organizer)
        organizer.pending_types.setChecked(True)
        self.wait_for(lambda: organizer.grid.isEnabled() and organizer.grid.count() == 1, organizer.summary.text)
        title, summary, details = show_diagnostic(organizer, "revision.png")
        self.assertIn("Candidata · Fotografía", title)
        self.assertIn(METHOD, title)
        self.assertIn("0.90", summary)
        self.assertIn("más de un tipo visual", summary)
        self.assertIn("Encuadre sin estirar", summary)
        self.assertIn("photo  -6.80 / -7.20", details)
        self.assertIn("aspect:photo  -6.90 / -7.30", details)

        library = window.library
        window.tabs.setCurrentWidget(library)
        library.type_display.setCurrentIndex(library.type_display.findData("pending"))
        self.wait_for(lambda: not library._loading and library.grid.count() == 4, library.count.text)
        title, summary, _ = show_diagnostic(library, "sin-analisis.png")
        self.assertIn("Sin clasificar", title)
        self.assertIn("aún no tiene un resultado guardado", summary)
        title, summary, details = show_diagnostic(library, "parcial.png")
        self.assertIn(PRIOR_METHODS[-1], title)
        self.assertIn("Candidata · Fotografía", title)
        self.assertIn("0.90", summary)
        self.assertIn("no incluye puntuaciones por descripción", summary)
        self.assertEqual(details, "")
        _, summary, details = show_diagnostic(library, "error.png")
        self.assertIn("falló antes de generar puntuaciones", summary)
        self.assertIn("Error sintético de lectura.", details)
        title, summary, _ = show_diagnostic(library, "manual.png")
        self.assertIn("Sin clasificar · Manual", title)
        self.assertIn("Resultado de SigLIP 2 · Vida real", summary)
        self.assertEqual(snapshot(), before)
        self.assertEqual({path: path.read_bytes() for path in originals}, originals)

    def test_library_opens_thumbnails_and_keyboard_crosses_a_filtered_page_boundary(self):
        for name in ("a.png", "b.png", "c.png", "d.png"):
            with Image.new("RGB", (28, 16), name[0] in ("a", "c") and "blue" or "orange") as image:
                image.save(self.source / name)
        with Image.new("RGB", (28, 16), "red") as frame, Image.new("RGB", (28, 16), "blue") as other:
            frame.save(self.source / "e.gif", save_all=True, append_images=[other],
                       duration=35, loop=0)
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "destination", self.source, self.paths.data)
            self._index_art(conn, [self.source])
            for row in conn.execute("SELECT id,name FROM images").fetchall():
                edit_label(conn, row["id"], "character", "uzumaki_naruto")
                if row["name"] != "b.png":
                    edit_label(conn, row["id"], "visual", "blue_eyes")
                if row["name"] == "d.png":
                    edit_label(conn, row["id"], "character", "haruno_sakura")

        window = MainWindow(self.paths, None)
        library = window.library
        library._page_size = 2
        self.enterContext(patch.object(library.grid, "visible_capacity", return_value=2))
        window.show()

        def close():
            window.close()
            self.wait_for(lambda: not window.isVisible(), "La biblioteca no cerró")

        self.addCleanup(close)
        library.search.setText("NARUTO blue_eyes -sakura_haruno")
        library.apply_filters()
        self.wait_for(lambda: library.grid.count() == 2, library.count.text)
        self.wait_for(lambda: not library.grid.item(1).icon().isNull(),
                      lambda: library.grid.item(1).toolTip())
        self.assertEqual(library.count.text(), "3 resultados")
        self.assertEqual(library.page_label.text(), "Página 1 / 2")
        self.assertEqual(library.grid.item(1).text(), "c.png")
        self.assertGreaterEqual(library.grid.visualItemRect(library.grid.item(1)).height(), 100)
        library.grid.itemActivated.emit(library.grid.item(1))
        viewer = library.viewer
        self.wait_for(lambda: not viewer.surface.picture.isNull(), viewer.status.text())
        self.assertEqual(viewer.entry.name, "c.png")

        QTest.keyClick(viewer, Qt.Key.Key_Right)
        self.wait_for(lambda: viewer.entry is not None and viewer.entry.name == "e.gif",
                      "La navegación no avanzó al siguiente resultado filtrado")
        self.wait_for(lambda: viewer._movie is not None and viewer._movie.currentFrameNumber() >= 1,
                      "El GIF de prueba no avanzó sus fotogramas")
        QTest.keyClick(viewer, Qt.Key.Key_Escape)
        self.wait_for(lambda: library.stack.currentIndex() == 0, "Escape no regresó a la cuadrícula")
        self.assertEqual(library.page_label.text(), "Página 1 / 2")
        self.assertEqual(library.search.text(), "NARUTO blue_eyes -sakura_haruno")
        self.assertTrue(any(self.paths.thumbnails.glob("v1-*.png")))

    def test_thumbnail_levels_reflow_with_resize_and_keep_selection(self):
        for index in range(12):
            with Image.new("RGB", (24, 18), (index * 18, 100, 220)) as image:
                image.save(self.source / f"{index:02}.png")
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "destination", self.source, self.paths.data)
            self._index_art(conn, [self.source])
            for row in conn.execute("SELECT id FROM images").fetchall():
                edit_label(conn, row["id"], "visual", "blue_eyes")

        window = MainWindow(self.paths, None)
        window.resize(860, 700)
        window.show()

        def close(widget):
            widget.close()
            self.wait_for(lambda: not widget.isVisible(), "La biblioteca no cerró")

        self.addCleanup(close, window)
        library, organizer = window.library, window.organization
        library.search.setText("blue_eyes")
        library.apply_filters()
        library.content_filter.setCurrentIndex(library.content_filter.findData("unclassified"))
        grid, controls = library.grid, library.thumbnail_size
        self.wait_for(lambda: not library._loading and grid.count() > 0, library.count.text)
        grid.select_page()
        selected, query = library.selected_ids, library.query

        self.assertEqual(
            [controls.layout().itemAt(i).widget().text() for i in range(4)],
            ["Miniatura", "−", "2 / 6", "+"],
        )
        controls.smaller.click()
        self.assertFalse(controls.smaller.isEnabled())
        self.assertTrue(controls.larger.isEnabled())
        dimensions = []
        for level in range(6):
            if level:
                controls.larger.click()
            dimensions.append(grid.gridSize().width())
            self.assertEqual(controls.level.text(), f"{level + 1} / 6")
            self.assertEqual(organizer.thumbnail_size.level.text(), controls.level.text())
            self.assertEqual(organizer.grid.gridSize(), grid.gridSize())
        self.assertEqual(dimensions, sorted(set(dimensions)))
        self.assertFalse(controls.larger.isEnabled())
        self.assertTrue(controls.smaller.isEnabled())
        self.wait_for(
            lambda: not library._loading and library._page_size == grid.visible_capacity(),
            library.count.text,
        )
        before = library._page_size
        self.assertEqual(grid.count(), min(before, 12))
        self.assertEqual(library.selected_ids, selected)
        self.assertEqual(library.query, query)
        self.assertEqual(grid.item(0).data(Qt.ItemDataRole.AccessibleTextRole), grid.item(0).text())

        def center_x(widget):
            return widget.mapTo(window, QPoint()).x() + widget.width() / 2

        def assert_centered(pane):
            pager = pane.page_label.parentWidget()
            self.assertAlmostEqual(center_x(pager), center_x(pane.grid), delta=1)
            thumb = pane.thumbnail_size.geometry()
            navigation = pager.geometry()
            self.assertFalse(thumb.intersects(navigation))
            if thumb.top() <= navigation.bottom():
                self.assertLessEqual(thumb.right(), navigation.left())
            else:
                self.assertTrue(pane.thumbnail_size.isVisible() and pager.isVisible())

        assert_centered(library)
        window.resize(1330, 930)
        self.wait_for(lambda: not library._loading and library._page_size > before, "La ventana no reajustó sus páginas")
        assert_centered(library)
        self.assertEqual(grid.count(), min(library._page_size, 12))
        self.assertTrue(all(grid.viewport().rect().contains(grid.visualItemRect(grid.item(i)))
                            for i in range(grid.count())))
        self.assertEqual(library.selected_ids, selected)
        self.assertEqual(library.query, query)
        self.assertTrue(library.following.isVisible())
        self.assertTrue(controls.larger.toolTip() and controls.smaller.toolTip())

        window.resize(755, 640)
        self.app.processEvents()
        assert_centered(library)
        window.tabs.setCurrentWidget(organizer)
        self.app.processEvents()
        assert_centered(organizer)
        organizer.show_drop.click()
        self.app.processEvents()
        self.assertTrue(organizer.drop_panel.isVisible())
        assert_centered(organizer)
        window.resize(1130, 760)
        self.app.processEvents()
        assert_centered(organizer)
        close(window)
        reopened = MainWindow(self.paths, None)
        self.addCleanup(close, reopened)
        self.assertEqual(reopened.library.thumbnail_size.level.text(), "6 / 6")
        self.assertEqual(reopened.library.grid.gridSize(), grid.gridSize())

    def test_numbered_pages_preserve_gallery_selection_and_clamp_after_filter(self):
        destination = self.paths.project_root / "destino"
        destination.mkdir()
        for folder in (self.source, destination):
            for index in range(20):
                with Image.new("RGB", (12, 12), (index, 0, folder == destination)) as image:
                    image.save(folder / f"{index:02}.png")
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "source", self.source, self.paths.data)
            storage.configure(conn, "destination", destination, self.paths.data)
            self._index_art(conn, (self.source, destination))
            for row in conn.execute("SELECT id,name FROM images").fetchall():
                edit_label(conn, row["id"], "visual", "mantener")
                if row["name"] in ("00.png", "01.png"):
                    edit_label(conn, row["id"], "visual", "reducir")

        window = MainWindow(self.paths, None)
        self.addCleanup(self._close_test_window, window)
        org_pane, library = window.organization, window.library
        for pane in (org_pane, library):
            self.enterContext(patch.object(pane.grid, "visible_capacity", return_value=1))
        window.resize(1350, 810)
        window.show()
        for pane in (library, org_pane):
            is_library = pane is library
            with self.subTest(pane=window.tabs.tabText(window.tabs.indexOf(pane))):
                window.tabs.setCurrentWidget(pane)
                ready = lambda page: pane.grid.isEnabled() and pane.pager.isEnabled() and pane.pager._current == page
                self.wait_for(lambda: ready(0) and pane.grid.count() == 1, "No abrió la primera página")
                tag = pane.add_search_tag if is_library else pane._set_content_tag
                tag("mantener")
                self.wait_for(lambda: ready(0) and pane.pager._total == 20, "No se aplicó el filtro")
                item = pane.grid.item(0)
                pane.grid.gesture.emit(item, Qt.KeyboardModifier.NoModifier)
                selected = set(pane.grid.selected)
                self.assertTrue(selected)
                self.assertFalse(pane.first_page.isEnabled())
                pane.last_page.click()
                self.wait_for(lambda: ready(19), "No abrió la última página")
                self.assertFalse(pane.last_page.isEnabled())
                self.assertEqual(set(pane.grid.selected), selected)
                jump = pane.load_page if is_library else pane.refresh
                jump(11)
                self.wait_for(lambda: ready(11), "No abrió la página 12")
                buttons = [button for button in pane.pager._numbers if button.isVisible()]
                self.assertEqual([int(button.text()) for button in buttons], list(range(10, 18)))
                self.assertEqual([button.text() for button in buttons if button.isChecked()], ["12"])
                next(button for button in buttons if button.text() == "16").click()
                self.wait_for(lambda: ready(15), "No abrió la página numérica")
                self.assertEqual(set(pane.grid.selected), selected)
                tag("reducir")
                self.wait_for(lambda: pane.grid.isEnabled() and pane.pager._total == 2, "No se redujo el número de páginas")
                jump(19)
                self.wait_for(lambda: ready(1), "No se corrigió la página activa")
                self.assertFalse(pane.last_page.isEnabled())

    def test_grid_footer_wraps_without_clipping_or_disabling_controls(self):
        sizes = ThumbnailSizes(self.paths)
        size = sizes.controls()
        ends = [QPushButton(text) for text in ("«", "‹", "›", "»")]
        for button in ends:
            button.setProperty("compact", True)
        pager = PageNavigator(ends[0], ends[1], QLabel(), ends[2], ends[3])
        checkbox = QCheckBox("Todo el filtro")
        footer = GridFooter(size, pager, checkbox)
        self.addCleanup(footer.close)
        footer.show()
        pager.update_pages(10, 56)
        requested = []
        pager.requested.connect(requested.append)
        for width in (670, 250, 670):
            footer.setFixedWidth(width)
            self.app.processEvents()
            footer.setFixedHeight(footer.sizeHint().height())
            self.app.processEvents()
            rectangles = [control.geometry() for control in (size, pager, checkbox)]
            self.assertTrue(all(footer.rect().contains(rect) for rect in rectangles))
            self.assertFalse(rectangles[0].intersects(rectangles[1]))
            self.assertFalse(rectangles[1].intersects(rectangles[2]))
            self.assertTrue(all(button.isVisible() for button in ends))
            self.assertTrue(all(pager.rect().contains(button.geometry()) for button in ends))
            self.assertTrue(size.larger.isVisible() and checkbox.isVisible())
            self.assertGreaterEqual(checkbox.width(), checkbox.sizeHint().width())
            self.assertGreaterEqual(size.level.width(), size.level.sizeHint().width())
            if width == 670:
                self.assertTrue(rectangles[0].top() < rectangles[1].bottom())
                direct = next(button for button in pager._numbers if button.isVisible() and button.isEnabled())
                destination = int(direct.text()) - 1
                direct.click()
                self.assertEqual(requested[-1], destination)
            else:
                self.assertGreater(rectangles[0].top(), rectangles[1].bottom())
        checkbox.click()
        self.assertTrue(checkbox.isChecked())
        size.larger.click()
        self.assertEqual(size.level.text(), "3 / 6")

    def test_paginator_keeps_navigation_at_narrow_width(self):
        ends = [QPushButton(text) for text in ("«", "‹", "›", "»")]
        for control in ends:
            control.setProperty("compact", True)
        pager = PageNavigator(ends[0], ends[1], QLabel(), ends[2], ends[3])
        self.addCleanup(pager.close)
        pager.ensurePolished()
        pager.update_pages(11, 20)
        pager.resize(pager.minimumSizeHint().width(), pager.sizeHint().height())
        pager.show()
        self.app.processEvents()
        self.assertEqual([button.text() for button in pager._numbers if button.isVisible()], ["12"])
        self.assertTrue(all(control.isVisible() and control.isEnabled() for control in ends))

    def test_franchise_tree_filters_collapsed_groups_and_remembers_expansion(self):
        with closing(connect(self.paths.database)) as conn:
            defaults = {(r["kind"], r["franchise"], r["member"]) for r in org.franchise_relations(conn)}
            self.assertEqual(defaults, {(kind, franchise, member)
                                        for (kind, franchise), names in PREDEFINED.items() for member in names})
            org.save_franchise_relation(conn, "anime", "fate/grand_order", "fate_(series)")
            add_aliases(conn, "anime", "fate/grand_order", ("alias FGO",))
            with conn:
                target = conn.execute("SELECT id FROM tags WHERE name='fate_(series)' AND kind='anime'").fetchone()[0]
                old_character = ensure_tag(conn, "character", "personaje_antiguo")
                conn.execute("INSERT INTO organization_franchise_links VALUES (?,?,'character')", (old_character, target))

        expanded = set()
        dialog = FranchiseDialog(self.paths.database, None, expanded=expanded)
        self.addCleanup(dialog.close)
        dialog.show()
        groups = {item.toolTip(0): (key, item) for key, item in dialog.groups.items()}
        self.assertTrue(all(not group.isExpanded() for _, group in groups.values()))
        fate_id, fate = groups["fate_(series)"]
        naruto_id, naruto = groups["naruto"]
        _, dragon_ball = groups["dragon_ball"]
        self.assertEqual(fate.text(1), "2 relaciones")
        fate_children = {item.text(0): item for item in dialog.children[fate_id].values()}
        self.assertEqual(fate_children["Fate/Grand Order"].text(2), "Confirmada")
        self.assertEqual(fate_children["Personaje Antiguo"].text(2), "")
        self.assertTrue(all(dragon_ball.child(i).text(2) == "Predefinida"
                            for i in range(dragon_ball.childCount()) if dragon_ball.child(i).text(1)))
        naruto.setExpanded(True)
        dragon_ball.setExpanded(True)
        remembered = set(expanded)
        self.assertIn(naruto_id, remembered)
        self.assertEqual(len(remembered), 2)
        with patch("animelibrary.groups_ui.connect", side_effect=AssertionError("La búsqueda debe ser local")):
            for query in ("Grand Order", "ALIAS FGO", "fate/grand_order"):
                dialog.search.setText(query)
                self.wait_for(lambda: dialog.query == search_text(query) and fate.isExpanded() and naruto.isHidden(),
                              "La búsqueda no expandió el grupo cerrado")
                self.assertFalse(fate_children["Fate/Grand Order"].isHidden())
                self.assertTrue(fate_children["Personaje Antiguo"].isHidden())
                self.assertNotEqual(fate_children["Fate/Grand Order"].background(0).style(), Qt.BrushStyle.NoBrush)
            self.assertEqual(expanded, remembered)
            dialog.search.clear()
            self.wait_for(lambda: naruto.isExpanded() and dragon_ball.isExpanded() and not fate.isExpanded(),
                          "La búsqueda no restauró las expansiones anteriores")
            self.assertTrue(all(not group.isHidden() for _, group in groups.values()))
        dialog.close()
        reopened = FranchiseDialog(self.paths.database, None, expanded=expanded)
        self.addCleanup(reopened.close)
        self.assertEqual({key for key, item in reopened.groups.items() if item.isExpanded()}, remembered)

    def test_franchise_dialog_edits_removes_and_undoes_from_group_and_context(self):
        window = MainWindow(self.paths, None)
        self.addCleanup(self._close_test_window, window)
        pane = window.organization
        original_path = self.source / "temporal.png"
        Image.new("RGB", (16, 12), "blue").save(original_path)
        original = original_path.read_bytes()
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "source", self.source, self.paths.data)
            self._index_art(conn, (self.source,))
            org.analyze(conn)
            proposals = list(map(tuple, conn.execute("SELECT * FROM organization_review")))
            org.save_franchise_relation(conn, "anime", "fate/grand_order", "fate_(series)")

        def fill_form(form, expected_franchise, member):
            self.assertEqual(form.franchise.text(), expected_franchise)
            form.member.setText(member)
            form.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save).click()
            return form.result()

        def run_action(dialog, point, label):
            dialog._context_menu(point)
            menu = next(item for item in dialog.findChildren(QMenu) if item.isVisible())
            action = next(item for item in menu.actions() if item.text() == label)
            menu.hide()
            action.trigger()

        def exercise():
            dialog = QApplication.activeModalWidget()
            self.assertIsInstance(dialog, FranchiseDialog)
            try:
                fate_id, fate = next((key, group) for key, group in dialog.groups.items()
                                     if group.toolTip(0) == "fate_(series)")
                fate.setExpanded(True)
                untouched = next(group for group in dialog.groups.values() if group.toolTip(0) == "naruto")
                add = next(fate.child(i) for i in range(fate.childCount()) if fate.child(i).text(0) == "+ Añadir relación")
                self.app.processEvents()
                with patch.object(RelationForm, "exec", lambda form: fill_form(form, "fate_(series)", "obra_sintetica")):
                    QTest.mouseClick(dialog.tree.viewport(), Qt.MouseButton.LeftButton,
                                    pos=dialog.tree.visualItemRect(add).center())
                self.assertEqual(fate.text(1), "2 relaciones")
                before = next(item for item in dialog.children[fate_id].values() if item.text(0) == "Fate/Grand Order")
                addition = next(item for item in dialog.children[fate_id].values() if item.text(0) == "Obra Sintetica")
                self.app.processEvents()
                with patch.object(RelationForm, "exec", lambda form: fill_form(form, "fate_(series)", "obra_corregida")):
                    point = dialog.tree.visualItemRect(addition).center()
                    self.assertIs(dialog.tree.itemAt(point), addition)
                    run_action(dialog, point, "Editar relación…")
                edited = next(item for item in dialog.children[fate_id].values() if item.text(0) == "Obra Corregida")
                self.app.processEvents()

                def remove_answer(message, answer):
                    self.assertEqual(message.defaultButton().text(), "Cancelar")
                    self.assertIn("Obra Corregida", message.text())
                    return answer

                point = dialog.tree.visualItemRect(edited).center()
                with patch.object(QMessageBox, "exec", lambda box: remove_answer(box, QMessageBox.StandardButton.No)):
                    run_action(dialog, point, "Quitar relación…")
                self.assertEqual(fate.text(1), "2 relaciones")
                with patch.object(QMessageBox, "exec", lambda box: remove_answer(box, QMessageBox.StandardButton.Yes)):
                    run_action(dialog, point, "Quitar relación…")
                self.assertEqual(fate.text(1), "1 relación")
                next(b for b in dialog.findChildren(QPushButton) if b.text() == "Deshacer relación").click()
                self.assertEqual(fate.text(1), "2 relaciones")
                self.assertIn(before, dialog.children[fate_id].values())
                self.assertIn(untouched, dialog.groups.values())
            except BaseException as error:
                failures.append(error)
            finally:
                dialog.close()

        failures = []
        with patch.object(org, "rebuild_reviews", side_effect=AssertionError("Reanálisis automático")), patch.object(
            FileOperations, "run", side_effect=AssertionError("Movimiento automático")
        ):
            QTimer.singleShot(0, exercise)
            pane._franchises()
        if failures:
            raise failures[0]
        self.assertIn("Relaciones guardadas", pane.status.text())
        with closing(connect(self.paths.database)) as conn:
            self.assertEqual(list(map(tuple, conn.execute("SELECT * FROM organization_review"))), proposals)
            self.assertEqual({r["member"] for r in org.franchise_relations(conn, "fate")},
                             {"fate/grand_order", "obra_corregida"})
        self.assertEqual(original_path.read_bytes(), original)

    def test_franchise_form_and_tree_handle_multiple_relations(self):
        dialog = FranchiseDialog(self.paths.database, None)
        self.addCleanup(dialog.close)
        dialog.show()
        form = RelationForm(self.paths.database, dialog.suggestions, dialog, franchise="final_fantasy")
        self.addCleanup(form.close)
        form.member.setText("Final Fantasy")
        items = [form.matches.item(i) for i in range(form.matches.count())]
        keys = {"final_fantasy_vii", "final_fantasy_xiv", "final_fantasy_ix"}
        for item in items:
            item.setSelected(item.toolTip() in keys)
        form._add_selection()
        self.assertEqual(form.selected.count(), 3)
        next(form.selected.item(i) for i in range(form.selected.count())
             if form.selected.item(i).toolTip() == "final_fantasy_ix").setSelected(True)
        form._remove_selection()
        with patch.object(form, "_confirm_keys", return_value=True) as confirm:
            form._save()
        self.assertTrue(confirm.called)
        self.assertTrue(form.affected)
        dialog._refresh(form.affected)
        source_id, = form.affected
        root = dialog.groups[source_id]
        root.setExpanded(True)
        self.app.processEvents()
        items = tuple(dialog.children[source_id].values())
        for i, item in enumerate(items):
            QTest.mouseClick(dialog.tree.viewport(), Qt.MouseButton.LeftButton,
                            Qt.KeyboardModifier.ControlModifier if i else Qt.KeyboardModifier.NoModifier,
                            dialog.tree.visualItemRect(item).center())
        self.assertEqual(len(dialog.tree.selectedItems()), 2)
        dialog._context_menu(dialog.tree.visualItemRect(items[0]).center())
        menu = next(item for item in dialog.findChildren(QMenu) if item.isVisible())
        change = next(action for action in menu.actions() if action.text() == "Cambiar franquicia de 2 relaciones…")

        def move(bulk):
            self.assertEqual(bulk.selected.count(), 2)
            bulk.franchise.setText("ff_destino_sintetico")
            with patch.object(bulk, "_confirm_keys", return_value=True):
                bulk._save()
            return bulk.result()

        menu.hide()
        with patch.object(RelationForm, "exec", move):
            change.trigger()
        self.assertNotIn(source_id, dialog.groups)
        destination_id, destination = next((key, root) for key, root in dialog.groups.items()
                                           if root.toolTip(0) == "ff_destino_sintetico")
        self.assertEqual(destination.text(1), "2 relaciones")
        with patch.object(QMessageBox, "exec", return_value=QMessageBox.StandardButton.Yes) as confirm_delete:
            dialog._remove(tuple(item.data(0, Qt.ItemDataRole.UserRole) for item in dialog.children[destination_id].values()))
        confirm_delete.assert_called_once()
        self.assertNotIn(destination_id, dialog.groups)
        dialog._undo()
        self.assertIn(destination_id, dialog.groups)
        dialog._undo()
        self.assertEqual(dialog.groups[source_id].text(1), "2 relaciones")

    def test_franchise_completion_accepts_keyboard_mouse_and_previews_internal_names(self):
        manager = FranchiseDialog(self.paths.database, None)
        self.addCleanup(manager.close)
        dialog = RelationForm(self.paths.database, manager.suggestions, None)
        self.addCleanup(dialog.close)
        dialog.show()
        dialog.activateWindow()
        self.app.processEvents()
        dialog.member.setFocus()
        QTest.keyClicks(dialog.member, "FATE-GRAND ORDER")
        member_popup = dialog.member_completion.popup()
        self.wait_for(member_popup.isVisible, "No aparecieron las sugerencias de obra")
        model = member_popup.model()
        self.assertEqual(model.index(0, 0).data(Qt.ItemDataRole.UserRole), "fate/grand_order")
        QTest.keyClick(member_popup, Qt.Key.Key_Down)
        self.app.processEvents()
        QTest.keyClick(member_popup, Qt.Key.Key_Return)
        self.assertFalse(member_popup.isVisible())
        self.assertEqual(dialog.member.text(), "fate/grand_order")

        dialog.franchise.setFocus()
        QTest.keyClicks(dialog.franchise, "Fate / Series")
        franchise_popup = dialog.franchise_completion.popup()
        self.wait_for(franchise_popup.isVisible, "No aparecieron las sugerencias de franquicia")
        index = franchise_popup.model().index(0, 0)
        self.assertEqual(index.data(Qt.ItemDataRole.UserRole), "fate_(series)")
        QTest.mouseClick(franchise_popup.viewport(), Qt.MouseButton.LeftButton, pos=franchise_popup.visualRect(index).center())
        self.assertEqual(dialog.franchise.text(), "fate_(series)")

        dialog.member.setText("Fate / Grand Order")
        dialog.franchise.setText("Fate (series)")
        confirm = []
        def approve():
            box = QApplication.activeModalWidget()
            confirm.append(box.text())
            box.button(QMessageBox.StandardButton.Save).click()
        button = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save)
        QTimer.singleShot(0, approve)
        button.click()
        self.assertIn("fate/grand_order → fate_(series)", confirm[0])
        with closing(connect(self.paths.database)) as conn:
            links = org.franchise_relations(conn, "fate")
            self.assertEqual([(row["member"], row["franchise"]) for row in links], [("fate/grand_order", "fate_(series)")])

    def test_organizer_pixai_preview_requires_opt_in_for_ambiguous_images(self):
        window = MainWindow(self.paths, None)
        self.addCleanup(self._close_test_window, window)
        pane = window.organization
        launched = []
        states = []
        pane.pixai_reevaluation_requested.disconnect(window._reanalyze_organization)
        pane.pixai_reevaluation_requested.connect(launched.append)

        def approve_preview():
            dialog = QApplication.activeModalWidget()
            states.extend((checkbox.text(), checkbox.isChecked()) for checkbox in dialog.findChildren(QCheckBox))
            dialog.accept()

        result = SimpleNamespace(id=1, seconds=.1, learned=2, changed=3)
        with patch("animelibrary.organization_reanalysis.request_pixai", return_value=2) as request:
            QTimer.singleShot(0, approve_preview)
            pane._offer_reevaluation_pixai(result, (2, 1))
            self.wait_for(lambda: launched == [1], "No se envió el alcance confirmado a PixAI")
            self.assertEqual(request.call_args.args[1:], (1, True, False))
        self.assertEqual(states, [("Sin información suficiente · 2", True), ("Casos que aún requieren revisión · 1", False)])

    def test_organization_toolbar_fits_controls_and_reuses_overflow_menus(self):
        toolbar = OrganizationActions()
        self.addCleanup(toolbar.close)
        controls = [QPushButton(text) for text in (
            "Herramientas", "Etiquetas de selección", "Deshacer…", "Detalles",
            "Asignar anime…", "Mover", "Aprobar propuestas",
        )]
        for button in controls:
            toolbar.layout().addWidget(button)
        tools = QMenu(controls[2])
        tools.addAction("Último movimiento…")
        controls[2].setMenu(tools)
        details = controls[3]
        details.setCheckable(True)
        toolbar.finish(QLabel("2 seleccionadas"))
        toolbar.ensurePolished()
        toolbar.resize(sum(button.sizeHint().width() for button in controls) + toolbar.count.sizeHint().width() + 80,
                       toolbar.sizeHint().height())
        toolbar.show()
        self.app.processEvents()
        self.assertTrue(all(button.isVisible() for button in controls))
        self.assertFalse(toolbar.more.isVisible())
        self.assertLessEqual(toolbar.height(), max(button.sizeHint().height() for button in controls) + 2)
        toolbar.resize(toolbar.more.sizeHint().width() + toolbar.count.sizeHint().width() + 20,
                       toolbar.height())
        self.app.processEvents()
        self.assertTrue(toolbar.more.isVisible())
        toolbar._populate_overflow()
        actions = {action.text(): action for action in toolbar.overflow.actions()}
        self.assertIs(actions["Deshacer…"].menu(), tools)
        actions["Detalles"].trigger()
        self.assertTrue(details.isChecked())
        toolbar.set_available((controls[4], controls[6]), False)
        toolbar._populate_overflow()
        self.assertFalse({"Asignar anime…", "Aprobar propuestas"} &
                         {action.text() for action in toolbar.overflow.actions()})
        self.assertTrue(all(button.isHidden() for button in (controls[4], controls[6])))

    def test_library_selection_modifiers_and_ids_across_pages(self):
        for number in range(6):
            with Image.new("RGB", (19, 14), (number * 20, 40, 50)) as image:
                image.save(self.source / f"{number}.png")
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "destination", self.source, self.paths.data)
            self._index_art(conn, [self.source])
        window = MainWindow(self.paths, None)
        library = window.library
        library._page_size = 3
        self.enterContext(patch.object(library.grid, "visible_capacity", return_value=3))
        window.show()

        def close():
            window.close()
            self.wait_for(lambda: not window.isVisible(), "La biblioteca no cerró")

        self.addCleanup(close)
        self.wait_for(lambda: library.grid.count() == 3 and not library._loading, library.count.text)

        def click(row, modifiers=Qt.KeyboardModifier.NoModifier):
            bounds = library.grid.visualItemRect(library.grid.item(row))
            QTest.mouseClick(library.grid.viewport(), Qt.MouseButton.LeftButton, modifiers, bounds.center())

        ids = [library.grid.item(row).data(Qt.ItemDataRole.UserRole).id for row in range(3)]
        click(0, Qt.KeyboardModifier.ControlModifier)
        click(2, Qt.KeyboardModifier.ShiftModifier)
        self.assertEqual(library.selected_ids, set(ids))
        click(1, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(library.selected_ids, {ids[0], ids[2]})
        self.assertTrue(library.grid.item(0).data(SELECTED_ROLE))
        self.assertFalse(library.grid.item(1).data(SELECTED_ROLE))

        library.following.click()
        self.wait_for(lambda: library.page_index == 1 and not library._loading, library.count.text)
        self.assertEqual(library.selected_ids, {ids[0], ids[2]})
        self.assertEqual(library.selection_count.text(), "2 seleccionadas")
        later_ids = [library.grid.item(row).data(Qt.ItemDataRole.UserRole).id for row in range(3)]
        click(2, Qt.KeyboardModifier.ShiftModifier)
        click(1, Qt.KeyboardModifier.ShiftModifier)
        self.assertEqual(library.selected_ids, {ids[0], ids[2], later_ids[1], later_ids[2]})
        click(2, Qt.KeyboardModifier.ShiftModifier)
        self.assertEqual(library.selected_ids, {ids[0], ids[2], later_ids[2]})
        library.select_page_button.click()
        self.assertEqual(len(library.selected_ids), 5)

        click(0)
        self.assertEqual(library.stack.currentIndex(), 0)
        self.assertEqual(library.selected_ids, {later_ids[0]})
        self.assertEqual(library.selection_count.text(), "1 seleccionada")
        self.assertTrue(library.grid.item(0).data(SELECTED_ROLE))
        self.assertFalse(library.grid.item(1).data(SELECTED_ROLE))

        bounds = library.grid.visualItemRect(library.grid.item(0))
        QTest.mouseDClick(library.grid.viewport(), Qt.MouseButton.LeftButton, pos=bounds.center())
        self.wait_for(lambda: library.stack.currentIndex() == 1, "El doble clic debe abrir el visor")
        self.assertEqual(library.viewer.entry.id, later_ids[0])
        QTest.keyClick(library.viewer, Qt.Key.Key_Escape)
        self.wait_for(lambda: library.stack.currentIndex() == 0, "No volvió a la cuadrícula")
        library.prior.click()
        self.wait_for(lambda: library.page_index == 0 and not library._loading, library.count.text)
        self.assertEqual(library.selected_ids, {later_ids[0]})

        empty_point = library.grid.viewport().rect().bottomRight()
        self.assertIsNone(library.grid.itemAt(empty_point))
        QTest.mouseClick(library.grid.viewport(), Qt.MouseButton.LeftButton, pos=empty_point)
        self.assertEqual(library.selected_ids, set())
        self.assertEqual(library.selection_count.text(), "0 seleccionadas")
        self.assertIsNone(library.selection_anchor)

    def test_viewer_tag_buttons_search_cap_manual_exclusions_and_history(self):
        path = self.source / "etiquetas.png"
        with Image.new("RGB", (24, 16), "pink") as frame:
            frame.save(path)
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "destination", self.source, self.paths.data)
            self._index_art(conn, [self.source])
            image_id = conn.execute("SELECT id FROM images").fetchone()[0]
            for number in range(11):
                edit_label(conn, image_id, "visual", f"term_{number:02d}")
            tag = conn.execute("SELECT id FROM tags WHERE name='term_00'").fetchone()[0]
            with conn:
                conn.execute("INSERT INTO image_tags VALUES (?,?,?,0.91)", (image_id, tag, AI_SOURCE))
        window = MainWindow(self.paths, None)
        library = window.library
        window.show()

        def close():
            window.close()
            self.wait_for(lambda: not window.isVisible(), "La biblioteca no cerró")

        self.addCleanup(close)
        self.wait_for(lambda: library.grid.count() == 1 and not library._loading, library.count.text)
        library.grid.itemActivated.emit(library.grid.item(0))
        self.wait_for(lambda: len(library.viewer.editor.buttons) == 11, "No se cargaron las etiquetas del visor")
        buttons = {label.name: button for label, button in library.viewer.editor.buttons}
        self.assertEqual(len(buttons), 11)
        self.assertNotIn("%", buttons["term_00"].toolTip())
        self.assertNotIn("%", buttons["term_00"].text())
        for number in range(10):
            buttons[f"term_{number:02d}"].click()
        buttons["term_10"].click()
        self.assertEqual(len(search_tokens(library.query.text)), MAX_SEARCH_TAGS)
        self.assertNotIn("term_10", library.query.text)
        self.assertIn("10 etiquetas", library.viewer.status.text())
        self.assertTrue(buttons["term_00"].isChecked())
        self.assertFalse(buttons["term_10"].isChecked())
        self.assertEqual(library.view_query.text, library.query.text)

        QTest.keyClick(library.viewer, Qt.Key.Key_Escape)
        self.wait_for(lambda: library.stack.currentIndex() == 0, "No volvió a la búsqueda")
        library._remove_search_tag("term_00")
        self.assertEqual(len(search_tokens(library.query.text)), 9)
        library._history_move(-1)
        self.assertEqual(len(search_tokens(library.query.text)), 10)
        library._history_move(1)
        self.assertEqual(len(search_tokens(library.query.text)), 9)

        library.search.clear()
        QTest.keyClicks(library.search, "TERM_00 term_00 " + " ".join(f"-exclude_{i}" for i in range(12)))
        library.apply_filters()
        self.assertEqual(len(library.query.text.split()), 10)
        self.assertEqual(library.query.text.split()[0], "TERM_00")
        self.assertEqual(sum(token.startswith("-") for token in library.query.text.split()), 9)
        self.assertIn("10 etiquetas", library.search_notice.text())

    def test_viewer_refreshes_moved_then_missing_image_from_active_results(self):
        for name, color in (("a.png", "red"), ("b.png", "green"), ("c.png", "blue")):
            with Image.new("RGB", (20, 20), color) as frame:
                frame.save(self.source / name)
        destination = self.source / "moved"
        destination.mkdir()
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "destination", self.source, self.paths.data)
            self._index_art(conn, [self.source])
            ids = {row["name"]: row["id"] for row in conn.execute("SELECT id,name FROM images")}
            for name in ("a.png", "c.png"):
                edit_label(conn, ids[name], "visual", "tagged")
        window = MainWindow(self.paths, None)
        window.show()

        def close():
            window.close()
            self.wait_for(lambda: not window.isVisible(), "La biblioteca no cerró")

        self.addCleanup(close)
        library = window.library
        library.search.setText("tagged")
        library.apply_filters()
        self.wait_for(lambda: library.grid.count() == 2 and not library._loading, library.count.text)
        library.grid.itemActivated.emit(library.grid.item(0))
        self.assertEqual(library.viewer.entry.id, ids["a.png"])
        with closing(connect(self.paths.database)) as conn:
            service = FileOperations(conn, self.paths.data, (self.source,))
            planned = service.plan("move", [ids["a.png"]], destination)
            service.run(planned, True, lambda: False)
        library.files_changed({ids["a.png"]})
        self.wait_for(lambda: library.viewer.entry.path == destination / "a.png", "Ruta desactualizada")

        # Simulates a completed Recycle Bin operation after the native service updates the catalog.
        with closing(connect(self.paths.database)) as conn, conn:
            conn.execute("UPDATE images SET present=0 WHERE id=?", (ids["a.png"],))
        library.files_changed({ids["a.png"]})
        self.wait_for(lambda: library.viewer.entry.id == ids["c.png"], "No abrió el resultado filtrado siguiente")
        self.assertEqual(library.view_query.text, "tagged")

    def test_recycle_viewer_keeps_search_and_uses_next_previous_then_empty(self):
        for name, color in zip("abcde", ("red", "green", "blue", "yellow", "purple")):
            with Image.new("RGB", (12, 12), color) as image:
                image.save(self.source / f"{name}.png")
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "destination", self.source, self.paths.data)
            self._index_art(conn, [self.source])
            ids = {row["name"]: row["id"] for row in conn.execute("SELECT id,name FROM images")}
            for name in ("a.png", "b.png", "c.png", "e.png"):
                edit_label(conn, ids[name], "visual", "tagged")
        trash = self.paths.project_root / "papelera simulada"
        trash.mkdir()
        window = MainWindow(self.paths, None)
        window.show()

        def close():
            window.close()
            self.wait_for(lambda: not window.isVisible(), "La biblioteca no cerró")

        self.addCleanup(close)
        library = window.library
        library.search.setText("tagged")
        library.apply_filters()
        self.wait_for(lambda: library.grid.count() == 4 and not library._loading, library.count.text)
        library.grid.itemActivated.emit(library.grid.item(0))
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No

        def delete_open(expected, response=yes, failure=None, *, shortcut=False):
            entry = library.viewer.entry
            menu = library._build_context_menu(entry)
            action = next(item for item in menu.actions() if item.text() == "Eliminar (Papelera)…")

            def send(path):
                if failure:
                    raise OSError(failure)
                path.rename(trash / path.name)

            with patch("animelibrary.file_ui.QMessageBox.question", return_value=response) as question, patch(
                "animelibrary.file_ops.recycle", side_effect=send
            ) as shell, patch("animelibrary.file_ui.PreviewDialog.exec", side_effect=AssertionError("Vista previa extra")), patch(
                "animelibrary.file_ui.ResultDialog.exec", side_effect=AssertionError("Resultado modal")
            ), patch("animelibrary.file_ui.QMessageBox.warning", side_effect=AssertionError("Aviso modal")):
                if shortcut:
                    QTest.keyClick(library.viewer, Qt.Key.Key_Delete)
                else:
                    action.trigger()
                self.wait_for(lambda: not window.file_actions.active, "La Papelera no terminó")
                if shortcut:
                    question.assert_not_called()
                else:
                    question.assert_called_once()
                    self.assertIn("1 imagen", question.call_args.args[2])
                if response == yes:
                    shell.assert_called_once_with(entry.path)
                else:
                    shell.assert_not_called()
                self.wait_for(
                    lambda: (library.viewer.entry.name if library.viewer.entry else None) == expected,
                    "El visor no mostró el resultado esperado",
                )

        delete_open("a.png", no)
        delete_open("a.png", failure="Papelera no disponible")
        self.assertIn("Papelera no disponible", window.statusBar().currentMessage())
        self.assertTrue((self.source / "a.png").is_file())
        # Test an image cached by the grid that disappears before viewer navigation.
        (self.source / "b.png").rename(trash / "b.png")
        delete_open("c.png", shortcut=True)
        self.assertEqual(library.view_query.text, "tagged")
        self.wait_for(lambda: not library.viewer.surface.picture.isNull(), library.viewer.status.text)
        QTest.keyClick(library.viewer, Qt.Key.Key_Right)
        self.wait_for(lambda: library.viewer.entry.name == "e.png", "Flecha derecha")
        QTest.keyClick(library.viewer, Qt.Key.Key_Left)
        self.wait_for(lambda: library.viewer.entry.name == "c.png", "Flecha izquierda")
        QTest.keyClick(library.viewer, Qt.Key.Key_Right)
        self.wait_for(lambda: library.viewer.entry.name == "e.png", "Flecha derecha")
        delete_open("c.png", shortcut=True)
        delete_open(None, shortcut=True)
        self.wait_for(lambda: library.grid.count() == 0 and not library._loading, library.count.text)
        self.assertEqual(library.stack.currentIndex(), 0)
        self.assertEqual(library.query.text, "tagged")
        self.assertTrue((self.source / "d.png").is_file())
        with closing(connect(self.paths.database)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM images").fetchone()[0], 5)
            self.assertEqual(conn.execute("""
                SELECT COUNT(*) FROM file_operation_items WHERE state='complete'
            """).fetchone()[0], 3)

    def test_delete_shortcut_ignores_text_dialog_and_busy_then_recycles_selection(self):
        for name, color in zip("abcd", ("red", "green", "blue", "yellow")):
            with Image.new("RGB", (13, 12), color) as image:
                image.save(self.source / f"{name}.png")
        trash = self.paths.project_root / "papelera simulada"
        trash.mkdir()
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "destination", self.source, self.paths.data)
            self._index_art(conn, [self.source])
        window = MainWindow(self.paths, None)
        window.show()

        def close():
            window.close()
            self.wait_for(lambda: not window.isVisible(), "La biblioteca no cerró")

        self.addCleanup(close)
        library = window.library
        grid = library.grid
        self.wait_for(lambda: grid.isEnabled() and grid.count() == 4, library.count.text)
        library.select_page_button.click()

        def recycle(path):
            if path.name in ("b.png", "c.png"):
                raise OSError("Permiso denegado")
            path.rename(trash / path.name)

        with patch("animelibrary.file_ui.QMessageBox.question", side_effect=AssertionError("Confirmación extra")), patch(
            "animelibrary.file_ui.PreviewDialog.exec", side_effect=AssertionError("Vista previa")
        ), patch("animelibrary.file_ops.recycle", side_effect=recycle) as shell:
            library.search.setFocus()
            library.search.setText("x")
            library.search.setCursorPosition(0)
            QTest.keyClick(library.search, Qt.Key.Key_Delete)
            self.assertEqual(library.search.text(), "")
            shell.assert_not_called()
            dialog = QDialog(window)
            dialog.show()
            QTest.keyClick(grid, Qt.Key.Key_Delete)
            self.assertFalse(window.file_actions.active)
            dialog.close()
            window.activateWindow()
            library.select_page_button.setFocus()
            self.wait_for(library.select_page_button.hasFocus, "El control de selección no recuperó el foco")
            window.file_actions.active = True
            try:
                QTest.keyClick(grid, Qt.Key.Key_Delete)
                shell.assert_not_called()
            finally:
                window.file_actions.active = False

            with patch("animelibrary.file_ui.require_recycle_bin", side_effect=OSError("Papelera no disponible")):
                QTest.keyClick(library.select_page_button, Qt.Key.Key_Delete)
                self.wait_for(lambda: not window.file_actions.active, "No terminó la comprobación de Papelera")
            shell.assert_not_called()
            self.assertIn("Papelera no disponible", window.statusBar().currentMessage())

            QTest.keyClick(library.select_page_button, Qt.Key.Key_Delete)
            self.wait_for(
                lambda: not window.file_actions.active and grid.isEnabled() and grid.count() == 2,
                window.statusBar().currentMessage,
            )
            self.assertEqual(shell.call_count, 4)
            self.assertEqual({file.name for file in trash.iterdir()}, {"a.png", "d.png"})
            self.assertEqual(library.selection_count.text(), "2 seleccionadas")
            self.assertIn("b.png", window.statusBar().currentMessage())
            self.assertTrue(window.file_actions._recycle_details.isVisible())
            self.assertCountEqual(
                [Path(row["origin"]).name for row in window.file_actions._recycle_failures.rows], ["b.png", "c.png"],
            )
        with closing(connect(self.paths.database)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM images WHERE present=0").fetchone()[0], 2)
            self.assertEqual(conn.execute("""
                SELECT COUNT(*) FROM file_operation_items WHERE state='failed'
            """).fetchone()[0], 2)

    def test_recycle_organization_batch_preserves_failed_selection_and_viewer(self):
        for name, color in zip("abc", ("red", "green", "blue")):
            with Image.new("RGB", (13, 12), color) as image:
                image.save(self.source / f"{name}.png")
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "source", self.source, self.paths.data)
            self._index_art(conn, [self.source])
        trash = self.paths.project_root / "papelera simulada"
        trash.mkdir()
        window = MainWindow(self.paths, None)
        organizer = window.organization
        window.tabs.setCurrentWidget(organizer)
        window.show()

        def close():
            window.close()
            self.wait_for(lambda: not window.isVisible(), "Organización no cerró")

        self.addCleanup(close)
        organizer.state_filter.setCurrentIndex(organizer.state_filter.findData(org.UNKNOWN))
        grid = organizer.grid
        self.wait_for(lambda: grid.count() == 3 and grid.isEnabled(), organizer.summary.text)
        entries = {grid.item(i).data(Qt.ItemDataRole.UserRole).entry.name: grid.item(i) for i in range(3)}
        for name, modifier in (("a.png", Qt.KeyboardModifier.NoModifier), ("b.png", Qt.KeyboardModifier.ControlModifier)):
            QTest.mouseClick(grid.viewport(), Qt.MouseButton.LeftButton, modifier, grid.visualItemRect(entries[name]).center())
        selected = {item.entry.name: item.entry.id for item in grid.selected.values()}
        self.assertEqual(set(selected), {"a.png", "b.png"})
        fail_b = True

        def recycle(path):
            if path.name == "b.png" and fail_b:
                raise OSError("Permiso denegado")
            path.rename(trash / path.name)

        with patch("animelibrary.file_ui.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes) as question, patch(
            "animelibrary.file_ops.recycle", side_effect=recycle
        ) as shell, patch("animelibrary.file_ui.ResultDialog.exec", side_effect=AssertionError("Resultado modal")):
            window.file_actions.recycle(tuple(grid.selected))
            self.wait_for(lambda: not window.file_actions.active and grid.count() == 2 and grid.isEnabled(), organizer.summary.text)
            question.assert_called_once()
            self.assertIn("2 imágenes", question.call_args.args[2])
            self.assertEqual(shell.call_count, 2)
            self.assertIn("Permiso denegado", window.statusBar().currentMessage())
            self.assertEqual(set(grid.selected), {selected["b.png"]})
            self.assertTrue((self.source / "b.png").is_file())

            item = next(grid.item(i) for i in range(2) if grid.item(i).data(Qt.ItemDataRole.UserRole).entry.name == "b.png")
            grid.itemActivated.emit(item)
            self.assertEqual(organizer.viewer.entry.name, "b.png")
            fail_b = False
            window.file_actions.recycle((organizer.viewer.entry.id,))
            self.wait_for(lambda: organizer.viewer.entry and organizer.viewer.entry.name == "c.png", organizer.status.text)
            self.assertEqual(organizer.state_filter.currentData(), org.UNKNOWN)
            self.assertEqual(question.call_count, 2)
            QTest.keyClick(organizer.viewer, Qt.Key.Key_Escape)
            self.wait_for(lambda: organizer.stack.currentIndex() == 0 and grid.count() == 1, organizer.summary.text)
            self.assertEqual(set(grid.selected), set())

    def test_recent_destinations_persist_and_allow_replacing_disconnected_path(self):
        from animelibrary.file_ui import DestinationDialog

        folders = tuple(self.paths.project_root / f"Destino {index}" for index in range(6))
        self.paths.move_settings.write_text(json.dumps(str(folders[0])), encoding="utf-8")
        self.assertEqual(self.paths.load_manual_destinations(), folders[:1])
        for folder in folders:
            folder.mkdir()
            self.paths.save_manual_destination(folder)
        self.paths.save_manual_destination(folders[2])
        recent = (folders[2], folders[5], folders[4], folders[3], folders[1])
        paths = AppPaths(self.paths.project_root)
        self.assertEqual(paths.load_manual_destinations(), recent)
        folders[2].rmdir()
        dialog = DestinationDialog(None, folders[5], paths.load_manual_destinations(), paths.data)
        self.addCleanup(dialog.deleteLater)
        self.assertEqual(tuple(dialog.recent.itemText(i) for i in range(dialog.recent.count())),
                         tuple(map(str, recent)))
        dialog.recent.setCurrentIndex(0)
        with patch("animelibrary.file_ui.QMessageBox.warning") as warned:
            dialog.accept()
            warned.assert_called_once()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Rejected)
        with patch("animelibrary.file_ui.QFileDialog.getExistingDirectory", return_value=str(folders[0])) as browse:
            dialog._browse()
            self.assertEqual(browse.call_args.args[2], str(folders[5]))
        dialog.accept()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        self.assertEqual(dialog.destination(), folders[0])
        self.assertEqual(paths.load_manual_destinations(), recent)

    def test_file_banner_fills_the_background_and_switches_progress_states(self):
        self.addCleanup(self.app.setStyleSheet, self.app.styleSheet())
        self.app.setStyleSheet(DARK)
        window = QMainWindow()
        self.addCleanup(window.close)
        banner = OperationBanners(window)
        window.setCentralWidget(banner)
        window.resize(720, 100)
        window.show()
        banner.process("files", "Archivos", "Preparando vista previa", fill=True)
        self.app.processEvents()
        self.assertTrue(banner.background.isVisible())
        self.assertEqual(banner.background.maximum(), 0)
        self.assertFalse(banner.bar.isVisible())

        banner.process("files", "Mover imágenes", "1 error", count=2, total=4, fill=True, pause=lambda: None)
        self.app.processEvents()
        self.assertEqual((banner.background.value(), banner.background.maximum()), (2, 4))
        self.assertIn("2 / 4 completadas", banner.process_text.text())
        self.assertIn("1 error", banner.process_text.text())
        frame = banner.process_frame.grab().toImage()
        self.assertEqual(frame.pixelColor(frame.width() // 4, 4).name(), "#3c2d5f")
        self.assertEqual(frame.pixelColor(frame.width() * 3 // 4, 4).name(), "#181e2d")

        banner.process("files", "Mover imágenes", "1 error", count=2, total=4, fill=True, status="paused",
                       pause=lambda: None)
        self.assertEqual(banner.pause_button.text(), "Reanudar")
        self.assertIn("En pausa", banner.process_text.text())
        banner.process("files", "Mover imágenes", "1 error", count=2, total=4, fill=True, status="cancelling")
        self.assertIn("Cancelando", banner.process_text.text())
        self.assertEqual(banner.background.value(), 2)
        banner.finish("files")
        self.assertFalse(banner.process_frame.isVisible())

    def test_manual_move_confirms_once_and_remembers_valid_destination(self):
        for name, color in (("a.png", "red"), ("b.png", "blue")):
            with Image.new("RGB", (14, 14), color) as frame:
                frame.save(self.source / name)
        destination = self.paths.project_root / "destino de prueba"
        destination.mkdir()
        with Image.new("RGB", (15, 15), "green") as blocker:
            blocker.save(destination / "b.png")
        original_destination = (destination / "b.png").read_bytes()
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "destination", self.source, self.paths.data)
            self._index_art(conn, [self.source])
            image_id, digest = conn.execute("SELECT id,sha256 FROM images WHERE name='a.png'").fetchone()
            edit_label(conn, image_id, "anime", "naruto")
        window = MainWindow(self.paths, None)
        window.show()

        def close():
            window.close()
            self.wait_for(lambda: not window.isVisible(), "La biblioteca no cerró")

        self.addCleanup(close)
        library = window.library
        self.wait_for(lambda: library.grid.count() == 2 and not library._loading, library.count.text)
        library.select_page_button.click()
        entry = library.grid.item(0).data(Qt.ItemDataRole.UserRole)
        def destination_dialog(dialog):
            self.assertEqual(dialog.next_button.text(), "Elegir destino")
            dialog.path.setText(str(destination))
            return QDialog.DialogCode.Accepted

        menu = library._build_context_menu(entry)
        move = next(action for action in menu.actions() if action.text() == "Mover a carpeta…")
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        with patch("animelibrary.file_ui.DestinationDialog.exec", new=destination_dialog), patch(
            "animelibrary.file_ui.PreviewDialog.exec", side_effect=AssertionError("Listado previo")
        ), patch("animelibrary.file_ui.ResultDialog.exec", return_value=QDialog.DialogCode.Accepted), patch(
            "animelibrary.file_ui.QMessageBox.question", side_effect=(no, yes)
        ) as confirm, patch("animelibrary.file_ui.QMessageBox.warning") as warned:
            move.trigger()
            self.wait_for(lambda: not window.file_actions.active, "No terminó el primer intento")
            confirm.assert_called_once()
            self.assertTrue((self.source / "a.png").exists() and (self.source / "b.png").exists())
            self.assertIsNone(self.paths.load_manual_destination())
            move.trigger()
            self.wait_for(lambda: not window.file_actions.active, "No terminó el movimiento")
            self.assertEqual(confirm.call_count, 2)
            message = confirm.call_args.args[2]
            self.assertIn("2", message)
            self.assertIn(str(destination), message)
            self.assertIn("nombres alternativos", message)
            warned.assert_not_called()
        self.assertEqual({item.name for item in destination.iterdir()}, {"a.png", "b (1).png", "b.png"})
        self.assertEqual((destination / "b.png").read_bytes(), original_destination)
        self.assertEqual(library.selected_ids, set())
        self.assertEqual(self.paths.load_manual_destination(), destination)
        with closing(connect(self.paths.database)) as conn:
            self.assertEqual(conn.execute("SELECT sha256 FROM images WHERE id=?", (image_id,)).fetchone()[0], digest)
            self.assertEqual(conn.execute("""
                SELECT t.name FROM image_tags x JOIN tags t ON t.id=x.tag_id
                WHERE x.image_id=? AND x.source='manual'
            """, (image_id,)).fetchone()[0], "naruto")
            self.assertEqual(storage.destination(conn), self.source)

        close()
        reopened = MainWindow(self.paths, None)
        reopened.show()
        self.addCleanup(reopened.close)
        starts = []

        def observe_start(dialog):
            starts.append(Path(dialog.path.text()))
            return QDialog.DialogCode.Rejected

        with patch("animelibrary.file_ui.DestinationDialog.exec", new=observe_start):
            reopened.file_actions.move((image_id,))
            destination.rename(self.paths.project_root / "destino trasladado")
            reopened.file_actions.move((image_id,))
        self.assertEqual(starts, [destination, self.paths.project_root])
        self.assertIn("ya no está disponible", reopened.statusBar().currentMessage())
        self.assertEqual(self.paths.load_manual_destination(), destination)
        reopened.close()
        self.wait_for(lambda: not reopened.isVisible(), "La segunda ventana no cerró")

    def test_organization_manual_review_and_file_confirmation(self):
        for name, color in (("a.png", "orange"), ("b.png", "red"), ("c.png", "cyan"), ("d.png", "blue")):
            with Image.new("RGB", (18, 24), color) as picture:
                picture.save(self.source / name)
        self.paths.save_roots([self.source])
        destination = self.paths.project_root / "destino confirmado"
        with closing(connect(self.paths.database)) as conn:
            self._index_art(conn, [self.source])
            ids = {row["name"]: row["id"] for row in conn.execute("SELECT id,name FROM images")}
            for name in ("a.png", "b.png"):
                edit_label(conn, ids[name], "anime", "naruto")
            storage.configure(conn, "destination", destination, self.paths.data)
        window = MainWindow(self.paths, None)
        window.show()

        def close():
            window.close()
            self.wait_for(lambda: not window.isVisible(), "La biblioteca no cerró")

        self.addCleanup(close)
        organizer, library = window.organization, window.library
        self.assertNotIn("Sin identificar", [window.tabs.tabText(i) for i in range(window.tabs.count())])
        self.assertFalse(hasattr(library, "category_tabs"))
        window.tabs.setCurrentWidget(organizer)
        self.assertEqual(organizer._destination(), destination)
        self.app.processEvents()
        toolbar = organizer.findChild(QWidget, "organizationActions")
        action_row = toolbar.layout()
        actions = [widget for i in range(action_row.count())
                   if isinstance(widget := action_row.itemAt(i).widget(), QPushButton)]
        self.assertEqual([widget.text() for widget in actions],
                         ["Herramientas", "Etiquetas de selección", "Deshacer…", "Detalles",
                          "Asignar anime…", "Mover", "Aprobar propuestas"])
        self.assertTrue(all(widget.toolTip() for widget in actions if widget is not organizer.label_tools))
        self.assertTrue(all(button.text() != "Excluir" for button in organizer.findChildren(QPushButton)))
        shown = [control for control in actions if control.isVisible()]
        self.assertTrue(all(left.geometry().right() < right.geometry().left()
                            for left, right in zip(shown, shown[1:])))
        self.assertEqual(set(shown) | set(toolbar.omitted), set(actions))
        actions[3].click()
        self.assertTrue(organizer.detail.isVisible())
        actions[3].click()
        self.assertTrue(organizer.detail.isHidden())
        organizer._analyze()
        self.wait_for(lambda: organizer.grid.isEnabled() and "2 identificadas" in organizer.summary.text(), organizer.status.text)
        self.assertIn("4 pendientes de mover", organizer.summary.text())
        tools, = (item for item in organizer.findChildren(QPushButton) if item.text() == "Herramientas")
        self.assertEqual([action.text() for action in tools.menu().actions()], [
            "Reanalizar selección o resultados del filtro…", "Reanudar reevaluación…", "Reanudar PixAI de Organizar…",
            "Aprobar identificadas del filtro…", "Relaciones de franquicias…",
            "Umbrales de identificación…", "Historial de movimientos…",
        ])
        self.assertFalse(organizer.approve.isEnabled())
        self.assertEqual(
            organizer.approve.toolTip(),
            "Revisa las propuestas de organización y permite confirmar el movimiento de las imágenes seleccionadas.",
        )

        organizer.state_filter.setCurrentIndex(organizer.state_filter.findData(2))
        self.wait_for(lambda: organizer.grid.isEnabled() and organizer.grid.count() == 2, organizer.status.text)
        self.assertEqual({organizer.grid.item(i).text() for i in range(2)}, {"c.png", "d.png"})
        first = organizer.grid.item(0).data(Qt.ItemDataRole.UserRole)
        organizer.grid.itemActivated.emit(organizer.grid.item(0))
        self.wait_for(lambda: not organizer.viewer.surface.picture.isNull(), organizer.viewer.status.text)
        QTest.keyClick(organizer.viewer, Qt.Key.Key_Right)
        self.wait_for(lambda: organizer.viewer.entry.id != first.entry.id, "No abrió el siguiente sin identificar")
        QTest.keyClick(organizer.viewer, Qt.Key.Key_Left)
        self.wait_for(lambda: organizer.viewer.entry.id == first.entry.id, "No abrió el anterior sin identificar")
        with closing(connect(self.paths.database)) as conn:
            self.assertIsNone(conn.execute("SELECT * FROM organization_assignments").fetchone())
            series, = org.search_series(conn, "Naruto", exact=True)
        with patch.object(organizer, "_choose", return_value=series), patch(
            "animelibrary.organization_ui.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes
        ):
            organizer._assign()
            self.wait_for(lambda: organizer.grid.isEnabled() and organizer.grid.count() == 1, organizer.status.text)
            self.wait_for(lambda: organizer.viewer.entry is not None and organizer.viewer.entry.id != first.entry.id,
                          "No avanzó tras confirmar")
        self.assertTrue((self.source / first.entry.name).is_file())
        self.assertFalse(destination.exists())

        organizer._back()
        organizer.state_filter.setCurrentIndex(0)
        self.wait_for(lambda: organizer.grid.isEnabled() and organizer.grid.count() == 4, organizer.summary.text)
        organizer.grid.select_page()
        with patch.object(organizer.actions, "move") as move:
            organizer.manual_move.click()
            move.assert_called_once()
            self.assertEqual(set(move.call_args.args[0]), set(ids.values()))
        with patch.object(organizer, "_choose", return_value=None) as choose:
            organizer.assign_anime.click()
            choose.assert_called_once()
        with patch("animelibrary.organization_ui.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes):
            organizer._approve_filter()
            self.wait_for(lambda: "3 aprobadas" in organizer.summary.text(), organizer.summary.text)
        self.assertTrue(organizer.approve.isEnabled())
        accept = False
        previews = []

        def preview(dialog):
            previews.append(dialog.windowTitle())
            if not accept:
                return QDialog.DialogCode.Rejected
            dialog.authorize.setChecked(True)
            return QDialog.DialogCode.Accepted

        with patch("animelibrary.file_ui.PreviewDialog.exec", new=preview), patch(
            "animelibrary.file_ui.ResultDialog.exec", return_value=QDialog.DialogCode.Accepted
        ), patch("animelibrary.file_ui.QMessageBox.warning") as errors:
            organizer.approve.click()
            self.wait_for(lambda: not window.file_actions.active, organizer.status.text)
            self.assertEqual(previews, ["Organizar por anime"])
            self.assertFalse(destination.exists())
            self.assertEqual(len(list(self.source.glob("*.png"))), 4)
            accept = True
            organizer.approve.click()
            self.wait_for(lambda: not window.file_actions.active
                          and "1 pendiente de mover" in organizer.summary.text(), organizer.summary.text)
            remaining, = self.source.glob("*.png")
            window.tabs.setCurrentWidget(library)
            self.wait_for(lambda: library.grid.count() == 3 and not library._loading
                          and library.catalog_count.text() == "3 organizadas", library.catalog_count.text)
            self.assertTrue(all(library.grid.item(i).data(Qt.ItemDataRole.UserRole).path.parent == destination / "Naruto"
                                for i in range(3)))
            window.file_actions.undo()
            self.wait_for(lambda: not window.file_actions.active and library.grid.count() == 0
                          and library.catalog_count.text() == "0 organizadas", library.catalog_count.text)
            self.assertFalse(errors.called, errors.call_args)
        window.tabs.setCurrentWidget(organizer)
        self.wait_for(lambda: organizer.grid.isEnabled() and organizer.grid.count() == 4
                      and "4 pendientes de mover" in organizer.summary.text(), organizer.summary.text)
        with closing(connect(self.paths.database)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM images").fetchone()[0], 4)
            self.assertEqual(conn.execute("SELECT count(*) FROM file_operations WHERE state='complete'").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT tag_id FROM organization_assignments").fetchone()[0],
                             conn.execute("SELECT id FROM tags WHERE kind='anime' AND name='naruto'").fetchone()[0])

        organizer.state_filter.setCurrentIndex(organizer.state_filter.findData(2))
        self.wait_for(lambda: organizer.grid.isEnabled() and organizer.grid.count() == 1
                      and organizer.drop_list.count() > 0, organizer.status.text)
        grid = organizer.grid
        point = grid.visualItemRect(grid.item(0)).center()
        QTest.mouseClick(grid.viewport(), Qt.MouseButton.LeftButton, pos=point)
        self.assertEqual(len(grid.selected), 1)
        target = organizer.drop_list.item(0)
        accepted = []
        drop = SimpleNamespace(
            source=lambda: organizer.grid,
            position=lambda: QPointF(organizer.drop_list.visualItemRect(target).center()),
            setDropAction=lambda action: self.assertEqual(action, Qt.DropAction.CopyAction),
            accept=lambda: accepted.append(True), ignore=lambda: self.fail("El destino rechazó el arrastre"),
        )
        with patch("animelibrary.organization_ui.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes), patch(
            "animelibrary.library_widgets.QDrag"
        ) as drag:
            drag.return_value.exec.side_effect = lambda _: organizer.drop_list.dropEvent(drop)
            QTest.mousePress(grid.viewport(), Qt.MouseButton.LeftButton, pos=point)
            grid.mouseMoveEvent(SimpleNamespace(
                buttons=lambda: Qt.MouseButton.LeftButton, position=lambda: QPointF(point.x() + 40, point.y()),
            ))
            drag.assert_called_once_with(grid)
            self.wait_for(lambda: organizer.grid.count() == 0 and not organizer.writing, organizer.status.text)
        self.assertEqual(accepted, [True])
        self.assertTrue(remaining.is_file())

    def test_organization_active_tag_aliases_candidates_and_filtered_viewer(self):
        destination = self.paths.project_root / "destino"
        offline = self.paths.project_root / "origen desconectado"
        profiles = (
            (self.source, "0.png", "orange"), (self.source, "a.png", "red"),
            (self.source, "b.png", "green"), (self.source, "c.png", "blue"),
            (self.source, "d.png", "yellow"), (self.source, "e.png", "purple"),
            (self.source, "f.png", "pink"), (self.source, "h.png", "white"),
            (destination, "ordenada.png", "cyan"), (offline, "desconectada.png", "black"),
        )
        for folder, name, color in profiles:
            folder.mkdir(exist_ok=True)
            with Image.new("RGB", (16, 12), color) as image:
                image.save(folder / name)
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "source", self.source, self.paths.data)
            storage.configure(conn, "source", offline, self.paths.data)
            storage.configure(conn, "destination", destination, self.paths.data)
            self._index_art(conn, [self.source, destination, offline])
            rows = {row["name"]: (row["id"], row["sha256"]) for row in conn.execute("SELECT id,name,sha256 FROM images")}
            looney = org.save_series(conn, "Looney Tunes", "", ("lt clásicos", "looney_tunes_classic"))
            with conn:
                alias = ensure_tag(conn, "anime", "looney_tunes_classic")
                other = ensure_tag(conn, "anime", "Adventure Time")
                third = ensure_tag(conn, "anime", "Teen Titans")
                visual = ensure_tag(conn, "visual", "Looney Tunes")
                for name, evidence in (
                    ("0.png", ((looney.id, .99), (other, .98))),
                    ("a.png", ((alias, .99), (other, 1))),
                    ("b.png", ((other, 1), (third, 1))),
                    ("c.png", ((looney.id, 1), (other, 1))),
                    ("d.png", ((looney.id, 1),)),
                    ("f.png", ((visual, 1),)),
                    ("ordenada.png", ((looney.id, 1),)),
                    ("desconectada.png", ((looney.id, 1),)),
                ):
                    image_id, digest = rows[name]
                    conn.execute("INSERT INTO pixai_inference VALUES (?,?,?,'done',0,NULL)", (image_id, digest, "test"))
                    conn.executemany(
                        "INSERT INTO image_tags VALUES (?,?,?,?)",
                        ((image_id, tag_id, PIXAI_SOURCE, score) for tag_id, score in evidence),
                    )
                conn.execute("INSERT INTO image_tags VALUES (?,?,?,?)", (rows["e.png"][0], looney.id, AI_SOURCE, 1))
            edit_label(conn, rows["h.png"][0], "anime", "Looney Tunes")
            org.analyze(conn)
            labels = tuple(map(tuple, conn.execute("SELECT * FROM image_tags ORDER BY image_id,tag_id,source")))
            self.assertEqual(
                [series.id for series in org.search_series(conn, "LOONEY", tagged=True)],
                [looney.id],
            )

        (self.source / "0.png").rename(self.paths.project_root / "faltante.png")
        offline.rename(self.paths.project_root / "resguardo sintético")
        window = MainWindow(self.paths, None)
        organizer = window.organization
        self.enterContext(patch.object(organizer.grid, "visible_capacity", return_value=1))
        window.tabs.setCurrentWidget(organizer)
        window.show()

        def close():
            window.close()
            self.wait_for(lambda: not window.isVisible(), "Organización no cerró")

        self.addCleanup(close)
        grid = organizer.grid

        def wait_grid(name, total):
            self.wait_for(
                lambda: grid.isEnabled() and grid.count() == 1 and grid.item(0).text() == name
                and f"{total} con los filtros activos" in organizer.summary.text(),
                organizer.summary.text,
            )

        def choose_by_alias(dialog):
            self.assertEqual(dialog.windowTitle(), "Etiqueta activa")
            self.assertNotIn("Crear anime", [b.text() for b in dialog.findChildren(QPushButton)])
            dialog.input.setText("etiqueta desconocida para la prueba")
            dialog._query()
            self.assertEqual(dialog.results.count(), 0)
            self.assertFalse(dialog.take.isEnabled())
            dialog.input.setText("LT CLÁSICOS")
            dialog._query()
            self.assertEqual(dialog.results.count(), 1)
            self.assertEqual(dialog.results.item(0).text(), "Looney Tunes")
            dialog._take()
            return dialog.result()

        with patch.object(org, "analyze", side_effect=AssertionError("El filtro no debe analizar")), patch(
            "animelibrary.organization_ui.QMessageBox.question", side_effect=AssertionError("El filtro no confirma")
        ):
            organizer.state_filter.setCurrentIndex(organizer.state_filter.findData(org.REVIEW))
            wait_grid("a.png", 3)
            grid.itemActivated.emit(grid.item(0))
            self.wait_for(lambda: not organizer.viewer.surface.picture.isNull(), organizer.status.text)
            bar = organizer.viewer.label_bar
            self.assertCountEqual(self._proposal_chips(bar), ("Adventure Time", "Looney Tunes"))
            self._proposal_action(bar, "Looney Tunes", filter=True)
            self.assertIsNone(organizer.active_tag)  # The write happens outside the mouse callback.
            wait_grid("a.png", 2)
            self.assertEqual(organizer.active_tag_button.text(), "Looney Tunes")
            self._proposal_action(bar, "Looney Tunes", filter=True)
            wait_grid("a.png", 3)
            self.assertIsNone(organizer.active_tag)
            self._proposal_action(bar, "Adventure Time", filter=True)
            wait_grid("a.png", 3)
            self.assertEqual(organizer.active_tag.name, "Adventure Time")
            self._proposal_action(bar, "Looney Tunes", filter=True)
            wait_grid("a.png", 2)
            self.assertEqual(organizer.active_tag.name, "Looney Tunes")
            organizer.viewer.move.emit(True)
            self.wait_for(lambda: organizer.viewer.entry.name == "c.png", organizer.status.text)
            organizer.viewer.move.emit(False)
            self.wait_for(lambda: organizer.viewer.entry.name == "a.png", organizer.status.text)
            organizer.viewer.back.emit()
            self.wait_for(lambda: organizer.stack.currentIndex() == 0, organizer.status.text)
            organizer.next_page.click()
            wait_grid("c.png", 2)
            self.assertEqual(organizer.index, 1)
            organizer.clear_active_tag.click()
            wait_grid("b.png", 3)
            self.assertEqual(organizer.index, 1)
            with patch("animelibrary.organization_ui.SeriesDialog.exec", new=choose_by_alias):
                organizer.active_tag_button.click()
            wait_grid("c.png", 2)
            self.assertEqual(organizer.index, 1)
            organizer.state_filter.setCurrentIndex(organizer.state_filter.findData(org.UNKNOWN))
            self.wait_for(lambda: grid.isEnabled() and not grid.count(), organizer.summary.text)
            self.assertEqual(organizer.index, 0)
            organizer.state_filter.setCurrentIndex(0)
            wait_grid("a.png", 4)
            window.tabs.setCurrentWidget(window.library)
            window.tabs.setCurrentWidget(organizer)
            wait_grid("a.png", 4)
            self.assertEqual(organizer.active_tag_button.text(), "Looney Tunes")
        with closing(connect(self.paths.database)) as conn:
            self.assertEqual(tuple(map(tuple, conn.execute(
                "SELECT * FROM image_tags ORDER BY image_id,tag_id,source"
            ))), labels)
            self.assertIsNone(conn.execute("SELECT 1 FROM classification_actions").fetchone())
            self.assertIsNone(conn.execute("SELECT 1 FROM file_operations").fetchone())
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM images").fetchone()[0], 10)

    def test_organization_candidate_buttons_multi_selection_and_undo(self):
        self.paths.save_roots([self.source])
        for name, color in (("a.png", "red"), ("b.png", "blue")):
            with Image.new("RGB", (12, 16), color) as picture:
                picture.save(self.source / name)
        with closing(connect(self.paths.database)) as conn:
            self._index_art(conn, [self.source])
            rows = conn.execute("SELECT id,sha256 FROM images").fetchall()
            with conn:
                naruto = ensure_tag(conn, "anime", "naruto")
                bleach = ensure_tag(conn, "anime", "bleach")
                for row in rows:
                    conn.execute("INSERT INTO pixai_inference VALUES (?,?,?,'done',0,NULL)", (row["id"], row["sha256"], "test"))
                    conn.executemany("INSERT INTO image_tags VALUES (?,?,?,?)", (
                        (row["id"], naruto, PIXAI_SOURCE, .9923), (row["id"], bleach, PIXAI_SOURCE, .6417),
                    ))
        window = MainWindow(self.paths, None)
        organizer = window.organization
        window.tabs.setCurrentWidget(organizer)
        window.show()

        def close():
            window.close()
            self.wait_for(lambda: not window.isVisible(), "La ventana no terminó de cerrar")

        self.addCleanup(close)
        organizer._analyze()
        self.wait_for(lambda: organizer.grid.count() == 2 and organizer.grid.isEnabled()
                      and all(organizer.grid.item(i).data(Qt.ItemDataRole.UserRole).candidates for i in range(2)),
                      organizer.status.text)
        for i in range(2):
            grid = organizer.grid
            item = grid.item(i)
            modifiers = Qt.KeyboardModifier.ControlModifier if i else Qt.KeyboardModifier.NoModifier
            grid.gesture.emit(item, modifiers)
        self.assertCountEqual(self._proposal_chips(organizer.label_bar), ("Naruto", "Bleach"))
        with patch("animelibrary.organization_ui.QMessageBox.question", return_value=QMessageBox.StandardButton.No) as question:
            self._proposal_action(organizer.label_bar, "Naruto")
            self.assertIn("2 imágenes", question.call_args.args[2])
        with closing(connect(self.paths.database)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM organization_assignments").fetchone()[0], 0)
        with patch("animelibrary.organization_ui.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes):
            self._proposal_action(organizer.label_bar, "Naruto")
            self.wait_for(lambda: "2 identificadas" in organizer.summary.text(), organizer.status.text)
        with closing(connect(self.paths.database)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM image_tags WHERE source=?", (PIXAI_SOURCE,)).fetchone()[0], 4)
            self.assertEqual(conn.execute("SELECT count(*) FROM organization_assignments").fetchone()[0], 2)
            self.assertCountEqual((row[0] for row in conn.execute(
                "SELECT confidence FROM image_tags WHERE source=?", (PIXAI_SOURCE,),
            )), (.9923, .9923, .6417, .6417))

        with closing(connect(self.paths.database)) as conn:
            series, = org.search_series(conn, "Bleach", exact=True)
        with patch.object(organizer, "_choose", return_value=series), patch(
            "animelibrary.organization_ui.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes
        ):
            organizer._assign()
            self.wait_for(lambda: not organizer.writing and "confirmadas como Bleach" in organizer.status.text(), organizer.status.text)
        with closing(connect(self.paths.database)) as conn:
            self.assertEqual({row[0] for row in conn.execute("SELECT tag_id FROM organization_assignments")}, {bleach})
        with patch("animelibrary.organization_ui.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes):
            organizer._undo_classification()
            self.wait_for(lambda: "Clasificación revertida" in organizer.status.text(), organizer.status.text)
        with closing(connect(self.paths.database)) as conn:
            self.assertEqual({row[0] for row in conn.execute("SELECT tag_id FROM organization_assignments")}, {naruto})
            self.assertEqual(conn.execute("SELECT count(*) FROM image_tags WHERE source=?", (PIXAI_SOURCE,)).fetchone()[0], 4)
        self.assertEqual(len(list(self.source.glob("*.png"))), 2)

    def test_shared_grids_follow_availability_and_organization_filters(self):
        external = self.paths.project_root / "unidad temporal"
        external.mkdir()
        destination = self.source / "ordenadas"
        destination.mkdir()
        for index, name in enumerate(("a.png", "b.png", "c.png", "d.png", "e.png", "f.png")):
            folder = {"e.png": external, "f.png": destination}.get(name, self.source)
            with Image.new("RGB", (16, 24), (20 + index * 25, 80, 120)) as image:
                image.save(folder / name)
        self.paths.save_roots([self.source, external])
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "destination", destination, self.paths.data)
            self._index_art(conn, [self.source, external])
            images = {row["name"]: row for row in conn.execute("SELECT id,name,sha256 FROM images")}
            with conn:
                naruto = ensure_tag(conn, "anime", "naruto")
                bleach = ensure_tag(conn, "anime", "bleach")
                for name in ("a.png", "c.png", "d.png"):
                    row = images[name]
                    conn.execute("INSERT INTO pixai_inference VALUES (?,?,?,'done',0,NULL)", (row["id"], row["sha256"], "test"))
                    conn.executemany("INSERT INTO image_tags VALUES (?,?,?,?)", (
                        (row["id"], naruto, PIXAI_SOURCE, .97), (row["id"], bleach, PIXAI_SOURCE, .65),
                    ))
            edit_label(conn, images["b.png"]["id"], "anime", "naruto")
            for image in images.values():
                edit_label(conn, image["id"], "visual", "marked")
        ids = {name: row["id"] for name, row in images.items()}
        window = MainWindow(self.paths, None)
        window.show()

        def close():
            window.close()
            self.wait_for(lambda: not window.isVisible(), "La ventana no terminó de cerrar")

        self.addCleanup(close)
        library, organizer = window.library, window.organization
        self.enterContext(patch.object(organizer.grid, "visible_capacity", return_value=2))
        self.wait_for(lambda: library.grid.count() == 1 and not library._loading, library.count.text)
        self.assertEqual(library.grid.item(0).text(), "f.png")
        library.search.setText("marked")
        library.apply_filters()

        def click(grid, row, modifiers=Qt.KeyboardModifier.NoModifier):
            item = grid.item(row)
            grid.scrollToItem(item)
            QTest.mouseClick(grid.viewport(), Qt.MouseButton.LeftButton, modifiers, grid.visualItemRect(item).center())

        window.tabs.setCurrentWidget(organizer)
        organizer._analyze()
        self.wait_for(lambda: organizer.grid.isEnabled() and "5 pendientes de mover" in organizer.summary.text(),
                      organizer.status.text)
        self.assertIs(type(organizer.grid), type(library.grid))
        self.assertIs(type(organizer.grid.itemDelegate()), type(library.grid.itemDelegate()))
        self.assertIs(organizer.grid.cache, library.grid.cache)
        organizer.sizes.step(5)
        self.assertEqual(library.thumbnail_size.level.text(), organizer.thumbnail_size.level.text())
        self.assertEqual(organizer.grid.gridSize(), library.grid.gridSize())
        self.assertEqual(self.paths.load_thumbnail_size(0), organizer.sizes.index)

        organizer.state_filter.setCurrentIndex(organizer.state_filter.findData(1))
        grid = organizer.grid
        self.wait_for(lambda: grid.isEnabled() and [grid.item(i).text() for i in range(grid.count())] == ["a.png", "c.png"],
                      organizer.summary.text)
        QTest.mouseDClick(grid.viewport(), Qt.MouseButton.LeftButton, pos=grid.visualItemRect(grid.item(0)).center())
        self.wait_for(lambda: organizer.viewer.entry is not None, organizer.status.text)
        QTest.keyClick(organizer.viewer, Qt.Key.Key_Right)
        self.wait_for(lambda: organizer.viewer.entry.id == ids["c.png"], "El visor salió del filtro")
        QTest.keyClick(organizer.viewer, Qt.Key.Key_Escape)
        self.assertEqual(organizer.index, 0)
        self.assertEqual(organizer.state_filter.currentData(), 1)
        click(grid, 0)
        click(grid, 1, Qt.KeyboardModifier.ShiftModifier)
        self.assertEqual(set(grid.selected), {ids["a.png"], ids["c.png"]})
        click(grid, 0)
        organizer.next_page.click()
        self.wait_for(lambda: grid.isEnabled() and organizer.index == 1, organizer.status.text)
        click(grid, 0, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(set(grid.selected), {ids["a.png"], ids["d.png"]})

        self.wait_for(lambda: not grid.busy(), "La miniatura aún se está leyendo")
        (self.source / "d.png").unlink()
        window.locations.refresh(force=True)
        self.wait_for(lambda: grid.isEnabled() and organizer.index == 0 and set(grid.selected) == {ids["a.png"]}
                      and window.locations.hidden[3] == 1, window.locations.hidden_count.text)

        organizer.state_filter.setCurrentIndex(organizer.state_filter.findData(2))
        self.wait_for(lambda: grid.isEnabled() and grid.count() == 1 and grid.item(0).text() == "e.png", organizer.status.text)
        click(grid, 0)
        probe = storage._probe

        def disconnect(path):
            return ("disconnected", "Unidad temporal desconectada", None, None) if path == external else probe(path)

        with patch("animelibrary.locations._probe", side_effect=disconnect):
            window.locations.refresh(force=True)
            self.wait_for(lambda: grid.isEnabled() and not grid.count() and not grid.selected
                          and window.locations.hidden[0] == 1, window.locations.hidden_count.text)
        with closing(connect(self.paths.database)) as conn:
            states = {row["id"]: row["present"] for row in conn.execute("SELECT id,present FROM images")}
            self.assertEqual((states[ids["d.png"]], states[ids["e.png"]]), (0, 1))
        window.locations.refresh(force=True)
        self.wait_for(lambda: grid.isEnabled() and grid.count() == 1 and window.locations.hidden[0] == 0,
                      window.locations.hidden_count.text)
        self.assertEqual(grid.item(0).text(), "e.png")
        grid.itemActivated.emit(grid.item(0))
        organizer.viewer.search_tag.emit("marked")
        self.assertIs(window.tabs.currentWidget(), library)
        self.wait_for(lambda: library.catalog_count.text() == "1 organizada" and not library._loading, library.count.text)
        self.assertEqual(library.search.text(), "marked")

    def test_window_pause_resume_cancel_then_reopen_and_finish(self):
        for filename in ("original.png", "copia.png"):
            with Image.new("RGB", (15, 15), "olive") as image:
                image.save(self.source / filename)
        self.paths.save_roots([self.source])

        window = MainWindow(self.paths, None)
        window.tabs.setCurrentWidget(window.locations)
        self.assertTrue(window.locations.isAncestorOf(window.start_button))
        window.show()

        def close_window():
            window.close()
            self.wait_for(lambda: not window.isVisible(), "La ventana no terminó de cerrar")

        self.addCleanup(close_window)
        began = Event()
        release = Event()

        def delayed_read(record, checkpoint, **kwargs):
            began.set()
            while not release.is_set():
                checkpoint()
                release.wait(0.01)
            return read_image(record, checkpoint, **kwargs)

        with patch("animelibrary.indexer.read_image", side_effect=delayed_read):
            try:
                self.assertEqual(window.locations.root_list.count(), 1)
                QTest.mouseClick(window.start_button, Qt.MouseButton.LeftButton)
                self.wait_for(began.is_set, "El escaneo no arrancó en segundo plano")
                QTest.mouseClick(window.pause_button, Qt.MouseButton.LeftButton)
                self.assertEqual(window.status_text.text(), "Pausado")
                self.assertTrue(window.resume_button.isEnabled())
                QTest.mouseClick(window.resume_button, Qt.MouseButton.LeftButton)
                self.assertTrue(window.pause_button.isEnabled())
                QTest.mouseClick(window.pause_button, Qt.MouseButton.LeftButton)
                QTest.mouseClick(window.cancel_button, Qt.MouseButton.LeftButton)
                self.wait_for(lambda: window.scan_worker is None, "El escaneo pausado no se canceló")
            finally:
                release.set()

        self.assertEqual(window.latest.status, "cancelled")
        self.assertTrue(window.resume_button.isEnabled())
        close_window()

        with closing(connect(self.paths.database)) as conn:
            latest = Catalog(conn).latest()
        reopened = MainWindow(self.paths, latest)
        reopened.tabs.setCurrentWidget(reopened.locations)
        try:
            reopened.show()
            QTest.mouseClick(reopened.resume_button, Qt.MouseButton.LeftButton)
            self.wait_for(lambda: reopened.scan_worker is None, "El escaneo guardado no terminó")
            self.assertEqual(reopened.latest.status, "complete", reopened.log.toPlainText())
            self.wait_for(lambda: reopened.stats_worker is None, "Estadísticas pendientes")
            self.assertEqual(reopened.progress_bar.value(), 100)
            self.assertEqual(reopened.scan_metrics[1].value.text(), "2")
            self.assertEqual(reopened.stats_metrics[3].value.text(), "1")
            self.assertEqual(reopened.formats.item(0, 0).text(), "PNG")
        finally:
            reopened.close()
            self.wait_for(lambda: not reopened.isVisible(), "La segunda ventana no cerró")

    def test_library_undo_runs_latest_move_directly(self):
        with Image.new("RGB", (8, 8), "blue") as image:
            image.save(self.source / "a.png")
        elsewhere = self.paths.project_root / "otro destino"
        elsewhere.mkdir()
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "destination", self.source, self.paths.data)
            self._index_art(conn, [self.source])
            image_id, = conn.execute("SELECT id FROM images").fetchone()
            edit_label(conn, image_id, "visual", "blue_eyes")
            service = FileOperations(conn, self.paths.data, (self.source,))
            result = service.run(service.plan("move", (image_id,), elsewhere), True, lambda: False)
            self.assertEqual(result.rows[0]["state"], "complete")
        window = MainWindow(self.paths, None)
        window.show()
        self.addCleanup(self._close_test_window, window)

        with patch("animelibrary.file_ui.PreviewDialog.exec", side_effect=AssertionError("Vista previa de Deshacer")), patch(
            "animelibrary.file_ui.HistoryDialog.exec", side_effect=AssertionError("Deshacer abrió el historial")
        ), patch("animelibrary.file_ui.ResultDialog.exec", side_effect=AssertionError("Deshacer abrió otro diálogo")):
            window.library.undo_button.click()
            self.wait_for(lambda: not window.file_actions.active and window.library.grid.count() == 1,
                          window.statusBar().currentMessage)
        self.assertTrue((self.source / "a.png").is_file())
        self.assertFalse((elsewhere / "a.png").exists())
        self.assertIn("1 de 1", window.statusBar().currentMessage())
        with closing(connect(self.paths.database)) as conn:
            self.assertEqual(conn.execute("SELECT related_id FROM file_operations WHERE kind='undo'").fetchone()[0],
                             result.operation_id)
            self.assertEqual(labels_for(conn, image_id)[0].name, "blue_eyes")

    def test_locations_retires_multiple_sources_and_keeps_files(self):
        sibling = self.paths.project_root / "otro origen"
        target = self.paths.project_root / "destino"
        sibling.mkdir()
        target.mkdir()
        for folder in (self.source, sibling, target):
            with Image.new("RGB", (8, 8), "purple") as image:
                image.save(folder / "prueba.png")
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "source", self.source, self.paths.data)
            storage.configure(conn, "source", sibling, self.paths.data)
            storage.configure(conn, "destination", target, self.paths.data)
            self._index_art(conn, [self.source, sibling, target])
            before = [tuple(row) for row in conn.execute("SELECT id,sha256,present FROM images ORDER BY id")]
        window = MainWindow(self.paths, None)
        locations = window.locations
        window.tabs.setCurrentWidget(locations)
        window.show()
        self.addCleanup(self._close_test_window, window)
        self.assertEqual(locations.root_list.selectionMode(), QAbstractItemView.SelectionMode.ExtendedSelection)
        for row in range(locations.root_list.count()):
            locations.root_list.item(row).setSelected(True)
        self.assertEqual(len(locations.root_list.selectedItems()), 2)
        self.assertTrue(locations.remove_source.isEnabled())
        with patch("animelibrary.locations_ui.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes) as consent:
            locations.remove_source.click()
            self.wait_for(lambda: not locations.editing and locations.root_list.count() == 0, locations.notice.text)
            consent.assert_called_once()
            self.assertIn("2 ubicaciones de origen", consent.call_args.args[2])
        self.assertTrue(all((folder / "prueba.png").is_file() for folder in (self.source, sibling, target)))
        with closing(connect(self.paths.database)) as conn:
            self.assertEqual(len(storage.retired_locations(conn)), 2)
            self.assertEqual(storage.destination(conn), target)
            self.assertEqual([tuple(row) for row in conn.execute("SELECT id,sha256,present FROM images ORDER BY id")], before)

    def test_tagging_completion_sound_for_all_modes_and_terminal_states(self):
        cases = (
            ("PixAI", PIXAI_SOURCE, False, ("running", "complete", "complete"), False, 1),
            ("WD reanudado", AI_SOURCE, False, ("running", "paused", "running", "complete"), False, 1),
            ("Clasificación", AI_SOURCE, True, ("running", "complete"), False, 1),
            ("Pausado", AI_SOURCE, False, ("running", "paused"), False, 0),
            ("Cancelado", AI_SOURCE, False, ("running", "cancelled"), False, 0),
            ("Interrumpido", AI_SOURCE, False, ("running", "interrupted"), True, 0),
            ("Fallo al cerrar", AI_SOURCE, False, ("running", "complete"), True, 0),
        )

        with patch("animelibrary.ai_ui.model_bundle", return_value=object()), patch(
            "animelibrary.ai_ui.installed_bundle", return_value=object()
        ):
            window = MainWindow(self.paths, None)
            self.addCleanup(self._close_test_window, window)
            tags = window.tags
            for name, source, ratings_only, statuses, fatal, sound_count in cases:
                with self.subTest(name=name):
                    jobs = []

                    def job(_conn, options, _bundle, _control, report, log, _model, *, ratings_only):
                        def run(resume):
                            jobs.append((options.model, ratings_only, resume))
                            log("Imagen de prueba · archivo no procesado")
                            for status in statuses:
                                report(InferenceProgress(1, status, 2, 2, 1, "CPU"))
                            if fatal:
                                raise RuntimeError("Interrupción sintética")

                        return SimpleNamespace(run=run, inference_seconds=0.0)

                    with patch("animelibrary.ai_ui.load_options", return_value=AiOptions(model=source)), patch(
                        "animelibrary.ai_ui.InferenceJob", side_effect=job
                    ), patch("animelibrary.ai_ui.winsound.PlaySound") as sound:
                        if ratings_only:
                            tags.complete_ratings.click()
                        else:
                            tags.start.click()
                        self.wait_for(lambda: tags.worker is None, tags.status.text)
                        self.assertEqual(jobs, [(PIXAI_SOURCE if ratings_only else source, ratings_only, False)])
                        tags._finished()
                        self.assertEqual(sound.call_count, sound_count)
                        if sound_count:
                            sound.assert_called_once_with(
                                "SystemNotification",
                                winsound.SND_ALIAS | winsound.SND_ASYNC | winsound.SND_NODEFAULT | winsound.SND_SYSTEM,
                            )
                            self.assertIn("1 error", tags.bar.format())
                        self.assertRegex(tags.bar.format(), r"^2 / 2 · \d{2}:\d{2}:\d{2} · 1 error$")
                        self.assertFalse(tags.elapsed_timer.isActive())
                        if sound_count:
                            self.assertIn("archivo no procesado", tags.log.toPlainText())
                        if fatal:
                            self.assertIn("Interrupción sintética", tags.status.text())

    def test_completion_sound_preference_persists_and_controls_both_processes(self):
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "source", self.source, self.paths.data)
        self.paths.save_completion_sound(False)
        window = MainWindow(self.paths, None)
        self.addCleanup(self._close_test_window, window)
        tags, toggle = window.tags, window.profile_settings.completion_sound
        self.assertTrue(window.profile_settings.isAncestorOf(toggle))
        self.assertEqual(toggle.text(), "Reproducir sonido al finalizar procesos")
        self.assertEqual(toggle.toolTip(),
                         "Activa o desactiva el aviso sonoro al finalizar escaneos y procesos de etiquetado.")
        self.assertFalse(toggle.isChecked())
        toggle.setChecked(True)
        started, release = Event(), Event()

        def job(_conn, _options, _bundle, _control, report, _log, _model, *, ratings_only):
            def run(_resume):
                started.set()
                if not release.wait(5):
                    raise TimeoutError("Prueba de etiquetado agotada")
                report(InferenceProgress(1, "complete", 2, 2, 0, "CPU"))

            return SimpleNamespace(run=run, inference_seconds=0.0)

        with patch("animelibrary.ai_ui.installed_bundle", return_value=object()), patch(
            "animelibrary.ai_ui.InferenceJob", side_effect=job
        ), patch("animelibrary.ai_ui.winsound.PlaySound") as sound:
            tags.complete_ratings.click()
            try:
                self.wait_for(started.is_set, tags.status.text)
                toggle.setChecked(False)
            finally:
                release.set()
            self.wait_for(lambda: tags.worker is None, tags.status.text)
            self.assertIn("Etiquetado finalizado", tags.status.text())
            window.tabs.setCurrentWidget(window.locations)
            window.start_button.click()
            self.wait_for(lambda: window.latest is not None and window.scan_worker is None,
                          window.status_text.text)
            self.assertEqual(window.latest.status, "complete")
            sound.assert_not_called()

        reopened = MainWindow(AppPaths(self.paths.project_root), None)
        self.addCleanup(self._close_test_window, reopened)
        self.assertFalse(reopened.profile_settings.completion_sound.isChecked())
        reopened.profile_settings.completion_sound.setChecked(True)
        self.assertTrue(self.paths.load_completion_sound())

    def test_scan_completion_sound_once_with_individual_file_errors(self):
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "source", self.source, self.paths.data)
        with Image.new("RGB", (16, 16), "red") as image:
            image.save(self.source / "válida.png")
        (self.source / "dañada.png").write_bytes(b"invalid image")
        window = MainWindow(self.paths, None)
        self.addCleanup(self._close_test_window, window)
        window.tabs.setCurrentWidget(window.locations)
        with patch("animelibrary.ai_ui.winsound.PlaySound") as sound:
            window.start_button.click()
            self.wait_for(lambda: window.latest is not None and window.scan_worker is None,
                          window.status_text.text)
            self.assertEqual(window.latest.status, "complete")
            self.assertEqual(window.latest.errors, 1)
            window._scan_finished()
            sound.assert_called_once()

    def test_scan_sound_ignores_pause_cancel_interruption_and_incomplete(self):
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "source", self.source, self.paths.data)
        window = MainWindow(self.paths, None)
        self.addCleanup(self._close_test_window, window)
        window.tabs.setCurrentWidget(window.locations)
        started, release = Event(), Event()
        paused = Event()
        checkpoint = ScanControl.checkpoint

        def visit(_indexer, _directory):
            started.set()
            if not release.wait(5):
                raise TimeoutError("Prueba de escaneo agotada")
            return False

        def observe_checkpoint(control, before_wait):
            def acknowledge():
                before_wait()
                paused.set()
            checkpoint(control, acknowledge)

        with patch("animelibrary.ai_ui.winsound.PlaySound") as sound, patch.object(
            window, "_confirm_new_scan", return_value=True
        ):
            with patch.object(Indexer, "_visit", new=visit), patch.object(
                ScanControl, "checkpoint", new=observe_checkpoint,
            ):
                window.start_button.click()
                try:
                    self.wait_for(started.is_set, window.status_text.text)
                    window.pause_button.click()
                    release.set()
                    self.wait_for(paused.is_set, window.status_text.text)
                    self.assertIsNotNone(window.scan_worker)
                    sound.assert_not_called()
                finally:
                    release.set()
                    window.cancel_button.click()
                self.wait_for(lambda: window.scan_worker is None, window.status_text.text)
            self.assertEqual(window.latest.status, "cancelled")
            sound.assert_not_called()

            with patch.object(Indexer, "_visit", side_effect=RuntimeError("fallo sintético")):
                window.start_button.click()
                self.wait_for(lambda: window.scan_worker is None, window.status_text.text)
            self.assertIn("fallo sintético", window.log.toPlainText())
            sound.assert_not_called()

            with patch.object(Indexer, "_visit", return_value=True):
                window.start_button.click()
                self.wait_for(lambda: window.scan_worker is None, window.status_text.text)
            self.assertEqual(window.latest.status, "incomplete")
            sound.assert_not_called()

    def test_tagging_clock_in_progress_bar_survives_pause_resume_and_completion(self):
        window = MainWindow(self.paths, None)
        self.addCleanup(self._close_test_window, window)
        tags = window.tags
        stamp = 100.0
        pause_ready, finish = Event(), Event()

        def job(_conn, _options, _bundle, control, report, _log, _model, *, ratings_only):
            def run(_resume):
                report(InferenceProgress(1, "running", 400, 125, 0, "CPU"))
                if not pause_ready.wait(5):
                    raise TimeoutError("Prueba del cronómetro agotada")
                control.checkpoint(lambda: report(InferenceProgress(1, "paused", 400, 125, 0, "CPU")))
                report(InferenceProgress(1, "running", 400, 200, 0, "CPU"))
                if not finish.wait(5):
                    raise TimeoutError("La prueba no terminó el etiquetado")
                report(InferenceProgress(1, "complete", 400, 400, 0, "CPU"))

            return SimpleNamespace(run=run, inference_seconds=0.0)

        with patch("animelibrary.ai_ui.monotonic", side_effect=lambda: stamp), patch(
            "animelibrary.ai_ui.installed_bundle", return_value=object()
        ), patch("animelibrary.ai_ui.InferenceJob", side_effect=job), patch("animelibrary.ai_ui.winsound.PlaySound"):
            tags.complete_ratings.click()
            try:
                self.wait_for(lambda: tags.bar.text() == "125 / 400 · 00:00:00", tags.status.text)
                self.assertEqual(tags.findChildren(QProgressBar), [tags.bar])
                self.assertFalse(any("Tiempo transcurrido" in label.text() for label in tags.findChildren(QLabel)))
                stamp += 15
                tags.elapsed_timer.timeout.emit()
                self.assertEqual(tags.bar.text(), "125 / 400 · 00:00:15")
                tags.pause.click()
                pause_ready.set()
                self.wait_for(lambda: not tags.elapsed_timer.isActive(), tags.status.text)
                stamp += 70
                tags.elapsed_timer.timeout.emit()
                self.assertEqual(tags.bar.text(), "125 / 400 · 00:00:15")
                tags.resume.click()
                self.wait_for(lambda: tags.bar.text() == "200 / 400 · 00:00:15", tags.status.text)
                self.assertTrue(tags.elapsed_timer.isActive())
                stamp += 50
            finally:
                pause_ready.set()
                tags.resume.click()
                finish.set()
            self.wait_for(lambda: tags.worker is None, tags.status.text)
            self.assertFalse(tags.elapsed_timer.isActive())
            self.assertEqual(tags.bar.text(), "400 / 400 · 00:01:05")

    def test_analysis_animation_follows_actual_work_and_error(self):
        window = MainWindow(self.paths, None)
        organizer = window.organization
        window.tabs.setCurrentWidget(organizer)
        window.show()
        self.addCleanup(self._close_test_window, window)
        self.wait_for(lambda: not organizer.activity_timer.isActive(), organizer.status.text)
        started, release = Event(), Event()

        def analyze(_):
            started.set()
            if not release.wait(5):
                raise TimeoutError("Prueba de análisis agotada")
            return 0

        with patch.object(org, "analyze", side_effect=analyze):
            try:
                organizer._analyze()
                self.wait_for(started.is_set, organizer.status.text)
                self.assertTrue(organizer.activity_timer.isActive())
                initial = organizer.activity.text()
                self.wait_for(lambda: organizer.activity.text() != initial, "Los puntos no avanzaron")
            finally:
                release.set()
            self.wait_for(lambda: not organizer.writing and not organizer.activity_timer.isActive(), organizer.status.text)

        with patch.object(org, "analyze", side_effect=ValueError("fallo sintético")):
            organizer._analyze()
            self.wait_for(lambda: not organizer.writing and not organizer.activity_timer.isActive(), organizer.status.text)
            self.assertIn("fallo sintético", organizer.status.text())
        self.assertTrue(window.stats_button.toolTip())
        self.assertTrue(window.library.move_selected.toolTip())
        self.assertTrue(organizer.active_tag_button.toolTip())
        self.assertTrue(window.locations.add_source.toolTip())
        self.assertTrue(window.tags.complete_ratings.toolTip())
        self.assertTrue(window.ai_settings.test_button.toolTip())

    def test_main_starts_and_releases_the_catalog_lock(self):
        code = """
import sys
from pathlib import Path
from PySide6.QtCore import QTimer
from PySide6.QtGui import QShortcut
from PySide6.QtWidgets import QPushButton

class BlockAudioImports:
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in {"faster_whisper", "ctranslate2", "av"} or fullname in {
            "PySide6.QtMultimedia", "animelibrary.voice", "animelibrary.voice_ui"
        }:
            raise AssertionError(f"Importación de audio: {fullname}")

sys.meta_path.insert(0, BlockAudioImports())

from animelibrary import __main__ as entry
from animelibrary.config import AppPaths
from animelibrary.ui import MainWindow

class StartupWindow(MainWindow):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        assert [self.tabs.tabText(i) for i in range(self.tabs.count())] == [
            "Biblioteca", "Organizar", "Ubicaciones", "Análisis", "Estadísticas", "Configuración"
        ]
        assert self.locations.isAncestorOf(self.start_button)
        assert self.windowTitle() == "Myboru – AI Image Organizer"
        assert all(button.text() != "Revisar imágenes" for button in self.tags.findChildren(QPushButton))
        assert not hasattr(self.organization, "microphone")
        assert not hasattr(self, "voice_settings")
        assert all(shortcut.key().toString() != "F9" for shortcut in self.findChildren(QShortcut))
        assert all("voz" not in button.text().casefold() for button in self.findChildren(QPushButton))
        QTimer.singleShot(100, self.verify_window)

    def verify_window(self):
        try:
            assert self.isMaximized()
            assert not self.isFullScreen()
            self.showNormal()
            assert not self.isMaximized()
            width, height = self.width() + 40, self.height() + 30
            self.resize(width, height)
            assert (self.width(), self.height()) == (width, height)
            print("Ventana maximizada, restaurada y redimensionada", flush=True)
        finally:
            self.close()

entry.AppPaths = lambda: AppPaths(Path(sys.argv[1]))
entry.MainWindow = StartupWindow
raise SystemExit(entry.main())
"""
        result = subprocess.run(
            [sys.executable, "-B", "-c", code, str(self.paths.project_root)],
            cwd=PROJECT_ROOT, capture_output=True, timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"Ventana maximizada, restaurada y redimensionada", result.stdout)
        self.assertFalse(self.paths.lock.exists())


if __name__ == "__main__":
    unittest.main()
