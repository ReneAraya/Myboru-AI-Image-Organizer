from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image
from PySide6.QtCore import QMimeData, Qt
from PySide6.QtGui import QContextMenuEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialog, QMenu, QMessageBox

from animelibrary import database, locations
from animelibrary.face_assignment import Assignment, apply_assignment, preview_assignment
from animelibrary.face_assignment_ui import AssociationDialog
from animelibrary.face_matching import KnownPeople
from animelibrary.face_models import MODEL
from animelibrary.face_review import confirm_faces, merge_groups, split_face, undo_latest
from animelibrary.face_review_ui import FACE_MIME, FaceReviewDialog
from animelibrary.face_store import confirmed_names, faces_for_image
from animelibrary.file_ops import FileOperations
from animelibrary.image_types import DIGITAL_ART, REAL_LIFE, UNCLASSIFIED, change_type, set_image_type, undo_type_change
from animelibrary.indexer import Indexer, ScanControl
from animelibrary.library import Query, category_counts, page
from animelibrary.library_widgets import TILE_MIME, ImageLabelBar, TypeBadge
from animelibrary.people_strip import PortraitButton, cards
from animelibrary.profiles import Preferences
from animelibrary.style import apply_theme
from animelibrary.tag_store import edit_label
from animelibrary.ui import MainWindow
from test_face_product import model
from test_faces import FaceFixture
from test_library import legacy_location


def open_context(widget):
    point = widget.rect().center()
    event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, point, widget.mapToGlobal(point))
    opened = []
    with patch.object(QMenu, "popup", lambda menu, _: opened.append(menu)):
        widget.contextMenuEvent(event)
    menu, = opened
    return menu


def drop(source, kind):
    mime = QMimeData()
    mime.setData(kind, b"selection")
    event = Mock()
    event.mimeData.return_value = mime
    event.source.return_value = source
    return event


class PeopleOrganizationTests(FaceFixture):
    @staticmethod
    def picture(path, marker):
        with Image.new("RGB", (320, 240), (marker, 0, 0)) as image:
            image.save(path)

    def analyze(self, conn, ids):
        result, messages = self.run_faces(conn, ids, factory=model)
        self.assertEqual(messages, [])
        return result

    def real_destination(self, conn):
        real = self.paths.project_root / "fotos"
        real.mkdir()
        locations.configure(conn, "destination", real, self.paths.data, destination_type=REAL_LIFE)
        return real

    def test_sqlite_v15_preserves_legacy_destination_and_scopes_both_destinations(self):
        paths = (self.source / "origen.png", self.destination / "historica.png")
        for marker, path in enumerate(paths, 1):
            self.picture(path, marker)
        files = {path: path.read_bytes() for path in paths}
        scripts = ("schema.sql", *(f"schema_v{version}.sql" for version in range(2, 16)))
        with closing(database.connect(self.paths.database)) as conn:
            module = Path(database.__file__).parent
            conn.executescript("\n".join((module / name).read_text(encoding="utf-8") for name in scripts))
            conn.execute("PRAGMA user_version=15")
            origin_id = legacy_location(conn, "source", self.source)
            art_id = legacy_location(conn, "destination", self.destination)
            self.index(conn)
            prior = [tuple(row) for row in conn.execute("SELECT id,path,sha256,image_type,location_id FROM images")]

        database.initialize(self.paths.database)
        database.initialize(self.paths.database)
        conn = self.enterContext(closing(database.connect(self.paths.database)))
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], database.SCHEMA_VERSION)
        self.assertEqual(locations.destination_location(conn).id, art_id)
        self.assertEqual(next(row.id for row in locations.configured(conn) if row.role == "source"), origin_id)
        self.assertEqual(prior, [tuple(row) for row in conn.execute("SELECT id,path,sha256,image_type,location_id FROM images")])
        self.assertEqual({path: path.read_bytes() for path in paths}, files)
        with self.assertRaisesRegex(ValueError, "compartir la misma carpeta"):
            locations.configure(conn, "destination", self.destination, self.paths.data, destination_type=REAL_LIFE)
        nested = self.destination / "anidada"
        nested.mkdir()
        with self.assertRaisesRegex(ValueError, "independientes"):
            locations.configure(conn, "destination", nested, self.paths.data, destination_type=REAL_LIFE)

        real = self.real_destination(conn)
        self.picture(real / "real.png", 3)
        Indexer(database.Catalog(conn), self.paths.data, ScanControl()).run((real,))
        self.assertEqual(category_counts(conn), {"source": 1, "destination": 2, "unassigned": 0})
        self.assertEqual({entry.path.parent for entry in page(conn, Query(location="destination"), 0).rows},
                         {self.destination, real})
        moved = real.with_name("desconectada")
        real.rename(moved)
        locations.refresh_status(conn)
        self.assertEqual(locations.destination_location(conn, REAL_LIFE).status, "disconnected")
        self.assertEqual(locations.destination_location(conn).status, "available")
        self.assertEqual(category_counts(conn)["destination"], 1)
        moved.rename(real)
        locations.refresh_status(conn)
        real_slot = locations.destination_location(conn, REAL_LIFE)
        locations.retire(conn, real_slot)
        locations.restore_history(conn, real_slot.id, "destination", self.paths.data)
        self.assertEqual(locations.destination(conn, REAL_LIFE), real)
        self.assertEqual(conn.execute("SELECT destination FROM organization_settings").fetchone()[0], str(self.destination))

    def test_merge_propagates_names_without_adding_references_and_undo_restores_membership(self):
        conn = self.catalog()
        first, second, multi = self.images(conn, (1, REAL_LIFE, self.source), (2, REAL_LIFE, self.source),
                                           (5, REAL_LIFE, self.source))
        self.analyze(conn, (first, second, multi))
        f1, = faces_for_image(conn, first)
        f2, = faces_for_image(conn, second)
        fa, fb = faces_for_image(conn, multi)
        group = f1["group_id"]
        self.assertEqual(f2["group_id"], group)
        # Separate the third face to simulate a proposed group for the same person.
        split_face(conn, fa["id"])
        other = faces_for_image(conn, multi)[0]["group_id"]
        alice = confirm_faces(conn, group_id=group, name="Alicia")
        confirm_faces(conn, (fb["id"],), name="Bruno")
        self.assertEqual(confirmed_names(conn, (first, second, multi)),
                         {first: ("Alicia",), second: ("Alicia",), multi: ("Bruno",)})
        self.assertNotIn(alice, {person for person, *_ in KnownPeople.load(conn, MODEL, lambda: None).people})
        confirm_faces(conn, (f1["id"],), person_id=alice)
        refs = KnownPeople.load(conn, MODEL, lambda: None).people
        with self.assertRaisesRegex(ValueError, "personas confirmadas distintas"):
            merge_groups(conn, fb["group_id"], group)
        merge_groups(conn, other, group)
        self.assertEqual(confirmed_names(conn, (first, second, multi))[multi], ("Alicia", "Bruno"))
        self.assertEqual(KnownPeople.load(conn, MODEL, lambda: None).people, refs)
        self.assertNotIn(group, {card["card_id"] for card in cards(conn, True)})
        self.assertEqual(next(card["name"] for card in cards(conn, False, established=True)
                              if card["card_id"] == alice), "Alicia")
        self.assertEqual(undo_latest(conn), "Fusionar grupos")
        self.assertEqual(confirmed_names(conn, (multi,)), {multi: ("Bruno",)})
        self.assertEqual(faces_for_image(conn, multi)[0]["group_id"], other)

    def test_drop_review_excludes_conflicts_requires_face_choice_and_undo_restores_faces(self):
        self.app()
        conn = self.catalog()
        first, multi, empty = self.images(conn, (1, REAL_LIFE, self.source), (5, REAL_LIFE, self.source),
                                          (15, UNCLASSIFIED, self.source))
        self.analyze(conn, (first, multi))
        f1, = faces_for_image(conn, first)
        fa, fb = faces_for_image(conn, multi)
        split_face(conn, fa["id"])
        group = f1["group_id"]
        confirmed = confirm_faces(conn, group_id=group, name="Alicia")
        confirm_faces(conn, (fb["id"],), name="Bruno")
        images = (multi, empty)
        source = Mock(selected=images)
        portrait = PortraitButton(source)
        self.addCleanup(self.dispose_widget, portrait)
        triggered = Mock()
        portrait.dropped.connect(triggered)
        portrait.dropEvent(drop(source, FACE_MIME))
        triggered.assert_not_called()
        event = drop(source, TILE_MIME)
        portrait.dropEvent(event)
        event.acceptProposedAction.assert_called_once()
        triggered.assert_called_once()

        assignment = Assignment(group_id=group)
        title, person, preview = preview_assignment(conn, assignment, images)
        self.assertEqual((title, person), ("Alicia", confirmed))
        self.assertEqual((preview[0].detected, len(preview[0].faces)), (2, 1))
        self.assertIn("incompatibles", preview[0].reason)
        self.assertIn("Sin rostros detectados", preview[1].reason)
        dialog = AssociationDialog(self.paths.database, title, preview, None)
        self.addCleanup(self.dispose_widget, dialog)
        self.assertFalse(dialog.apply.isEnabled())
        dialog.choices[0].setCurrentIndex(1)
        dialog._accept()
        originals = {path: path.read_bytes() for path in self.source.glob("*.png")}
        self.assertEqual(apply_assignment(conn, assignment, dialog.selected, expected_person=person), 1)
        self.assertEqual(confirmed_names(conn, (multi,)), {multi: ("Alicia", "Bruno")})

        review = FaceReviewDialog(self.paths.database, None)
        self.addCleanup(self.dispose_widget, review)
        review.focus_group(group)
        review.faces.selectAll()
        event = drop(review.faces, FACE_MIME)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            review.remove_drop.dropEvent(event)
            self.app().processEvents()
        event.acceptProposedAction.assert_called_once()
        self.assertEqual(confirmed_names(conn, (first, multi)), {multi: ("Bruno",)})
        detached = faces_for_image(conn, multi)
        self.assertEqual((detached[0]["embedding"], detached[1]["embedding"]), (fa["embedding"], fb["embedding"]))
        self.assertEqual({path: path.read_bytes() for path in originals}, originals)
        review.undo_button.click()
        self.assertEqual(confirmed_names(conn, (first, multi)), {first: ("Alicia",), multi: ("Alicia", "Bruno")})

    def test_right_click_association_and_movement_have_independent_confirmations(self):
        self.app()
        conn = self.catalog()
        real = self.real_destination(conn)
        first, multi = self.images(conn, (1, REAL_LIFE, self.source), (5, REAL_LIFE, self.source))
        self.analyze(conn, (first, multi))
        f1, = faces_for_image(conn, first)
        _, fb = faces_for_image(conn, multi)
        alice = confirm_faces(conn, (f1["id"],), name="Alicia")
        confirm_faces(conn, (fb["id"],), name="Bruno")
        window = MainWindow(self.paths, None, preferences=Preferences(profile="both"))
        self.addCleanup(self._close_window, window)

        def accept(dialog):
            dialog.choices[0].setCurrentIndex(1)
            dialog._accept()
            return QDialog.DialogCode.Accepted

        reference = next(entry for entry in page(conn, Query(location="source"), 0).rows if entry.id == first)
        organizing = window.organization
        organizing.label_bar.set_entry(reference)
        chip = organizing.label_bar.row.itemAt(1).widget()
        organizing.grid.selected[multi] = None
        with patch.object(AssociationDialog, "exec", accept), patch.object(
            QMessageBox, "question", return_value=QMessageBox.StandardButton.No,
        ) as question, patch.object(window.file_actions, "propose_real_move") as propose:
            menu = open_context(chip)
            menu.actions()[1].trigger()
            self.dispose_widget(menu)
        question.assert_called_once()
        propose.assert_not_called()
        self.assertIsNone(organizing.person_id)
        chip.click()
        self.app().processEvents()
        self.assertEqual(organizing.person_id, alice)
        self.assertEqual(organizing.profile, "both")
        self.assertEqual(confirmed_names(conn, (multi,)), {multi: ("Alicia", "Bruno")})
        original = self.source / "1.png"
        content = original.read_bytes()
        service = FileOperations(conn, self.paths.data, (self.source,))
        plan = service.plan_real_move((multi,))
        with self.assertRaisesRegex(ValueError, "Confirma"):
            service.run(plan, False, lambda: False)
        self.assertTrue(original.exists())
        set_image_type(conn, (multi,), DIGITAL_ART)
        with self.assertRaisesRegex(ValueError, "Cambió el tipo"):
            service.run(plan, True, lambda: False)
        set_image_type(conn, (multi,), REAL_LIFE)
        result = service.run(plan, True, lambda: False)
        self.assertEqual(result.state, "complete")
        self.assertFalse(original.exists())
        self.assertEqual(list(real.glob("*.png")), [real / original.name])
        self.assertEqual((real / original.name).read_bytes(), content)
        self.assertEqual(confirmed_names(conn, (multi,)), {multi: ("Alicia", "Bruno")})
        self.assertEqual(category_counts(conn), {"source": 1, "destination": 1, "unassigned": 0})

    def _close_window(self, window):
        window.close()
        for _ in range(100):
            if not window._busy():
                break
            QTest.qWait(10)
        self.assertFalse(window._busy())
        window.close()
        self.dispose_widget(window)

    def test_type_badge_menu_changes_only_displayed_image_and_can_undo(self):
        app = self.app()
        conn = self.catalog()
        first, second, pending = self.images(conn, (1, REAL_LIFE, self.destination), (3, REAL_LIFE, self.destination),
                                              (15, UNCLASSIFIED, self.destination))
        self.analyze(conn, (first, second))
        f1, = faces_for_image(conn, first)
        confirm_faces(conn, (f1["id"],), name="Alicia")
        edit_label(conn, first, "visual", "etiqueta conservada")
        entries = {entry.id: entry for entry in page(conn, Query(), 0).rows}
        bar = ImageLabelBar()
        self.addCleanup(self.dispose_widget, bar)
        self.addCleanup(app.setStyleSheet, app.styleSheet())
        self.addCleanup(app.setProperty, "myboruTheme", app.property("myboruTheme"))
        bar.set_entry(entries[first])
        badge = bar.row.itemAt(0).widget()
        self.assertIsInstance(badge, TypeBadge)
        emitted = Mock()
        bar.type_requested.connect(emitted)
        QTest.mouseClick(badge, Qt.MouseButton.LeftButton)
        emitted.assert_not_called()
        QTest.mousePress(badge, Qt.MouseButton.LeftButton)
        QTest.qWait(650)
        QTest.mouseRelease(badge, Qt.MouseButton.LeftButton)
        emitted.assert_not_called()
        menu = open_context(badge)
        self.assertEqual([item.text() for item in menu.actions()],
                         ["Cambiar tipo de imagen", "Arte digital", "Vida real", "Sin clasificar"])
        self.assertTrue(menu.actions()[2].isChecked())
        self.assertFalse(menu.actions()[2].isEnabled())
        menu.actions()[1].trigger()
        emitted.assert_called_once_with(entries[first], DIGITAL_ART)
        self.dispose_widget(menu)
        kind, notices = change_type(conn, first, entries[first].digest, REAL_LIFE, DIGITAL_ART)
        self.assertEqual((kind, notices), (DIGITAL_ART, ("Se conservaron las personas asociadas.",)))
        result = {entry.id: entry for entry in page(conn, Query(), 0).rows}
        self.assertEqual(result[second].image_type, REAL_LIFE)
        source = conn.execute("SELECT image_type_source FROM images WHERE id=?", (first,)).fetchone()[0]
        self.assertEqual(source, "manual")
        self.assertEqual(result[first].display_labels, ("Arte digital", "Alicia", "etiqueta_conservada"))
        self.assertEqual(result[first].digest, entries[first].digest)
        self.assertEqual(undo_type_change(conn), REAL_LIFE)
        change_type(conn, first, entries[first].digest, REAL_LIFE, UNCLASSIFIED)
        set_image_type(conn, (first,), DIGITAL_ART)
        with self.assertRaisesRegex(ValueError, "No hay correcciones"):
            undo_type_change(conn)
        self.assertEqual(conn.execute("SELECT count(*) FROM manual_type_changes").fetchone()[0], 2)
        bar.set_entry(entries[pending])
        badge = bar.row.itemAt(0).widget()
        pending_menu = open_context(badge)
        self.addCleanup(self.dispose_widget, pending_menu)
        self.assertTrue(pending_menu.actions()[-1].isChecked())
        pending_menu.actions()[2].trigger()
        self.assertEqual(emitted.call_args.args, (entries[pending], REAL_LIFE))
        for theme in ("art", "real", "both"):
            apply_theme(app, theme)
            self.assertIn("QLabel#imageTypeBadge { color: #37270f; background: #f3dc9b;", app.styleSheet())
            self.assertIn("QToolButton#personPortrait { border: none; padding: 3px; background: transparent;", app.styleSheet())
