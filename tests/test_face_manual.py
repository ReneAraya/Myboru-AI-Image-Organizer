from contextlib import closing
from pathlib import Path
from time import monotonic, sleep
from unittest.mock import Mock, patch

from PIL import Image
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox

from animelibrary import database, face_manual as manual, face_review as review
from animelibrary.database import SCHEMA_VERSION, connect, initialize
from animelibrary.face_assignment import Assignment, apply_assignment, preview_assignment
from animelibrary.face_assignment_ui import AssociationDialog
from animelibrary.face_manual_ui import RegionSurface
from animelibrary.face_matching import KnownPeople
from animelibrary.face_models import MODEL
from animelibrary.face_review_ui import FaceReviewDialog
from animelibrary.face_store import confirmed_names, eligible_targets, faces_for_image
from animelibrary.image_types import DIGITAL_ART, REAL_LIFE, UNCLASSIFIED
from animelibrary.library import Query, page
from animelibrary.library_widgets import TILE_MIME
from animelibrary.people_strip import cards
from animelibrary.profiles import Preferences
from animelibrary.ui import MainWindow
from test_face_product import model
from test_faces import FaceFixture
from test_library import legacy_location
from test_people_organization import drop, open_context


class ManualRegionTests(FaceFixture):
    @staticmethod
    def picture(path, marker):
        with Image.new("RGB", (320, 240), (marker, 0, 0)) as image:
            image.save(path)

    def test_verified_region_deduplicates_and_can_be_edited_removed_and_undone(self):
        conn = self.catalog()
        identifier, = self.images(conn, (1, REAL_LIFE, self.source))
        target, = eligible_targets(conn, (identifier,))
        original = target.path.read_bytes()
        # This region contains the entire synthetic first face.
        result = manual.probe(self.paths, target, (0, 0, .55, .95), factory=model)
        self.assertIsNotNone(result.face)
        # Use the full image as a second crop to exercise deduplication against normal analysis.
        full = manual.probe(self.paths, target, (0, 0, 1, 1), factory=model)
        region = manual.save_region(conn, full, name="Alicia")
        self.assertEqual(confirmed_names(conn, (identifier,)), {identifier: ("Alicia",)})
        face, = faces_for_image(conn, identifier)
        self.assertEqual(face["model"], MODEL.name)
        self.assertEqual(len(face["embedding"]), 12)
        self.assertFalse(KnownPeople.load(conn, MODEL, lambda: None).people)
        with self.assertRaisesRegex(ValueError, "Ya hay"):
            manual.save_region(conn, full, name="Otra persona")
        scan, errors = self.run_faces(conn, (identifier,), factory=model)
        self.assertEqual((scan.analyzed, scan.faces, errors), (1, 0, []))
        self.assertEqual([face["id"]], [item["id"] for item in faces_for_image(conn, identifier)])
        person = manual.regions(conn, identifier)[0]["visible_person"]
        updated = manual.save_region(conn, result, replaces=region, person_id=person)
        self.assertEqual([row["id"] for row in manual.regions(conn, identifier)], [updated])
        self.assertEqual(review.undo_latest(conn), "Editar región facial")
        self.assertEqual([row["id"] for row in manual.regions(conn, identifier)], [region])
        manual.remove_region(conn, region)
        self.assertEqual(faces_for_image(conn, identifier), ())
        self.assertEqual(review.undo_latest(conn), "Retirar región facial")
        self.assertEqual(confirmed_names(conn, (identifier,)), {identifier: ("Alicia",)})
        self.assertEqual(target.path.read_bytes(), original)

    def test_verified_region_can_join_an_existing_confirmed_group(self):
        conn = self.catalog()
        reference, missing = self.images(conn, (1, REAL_LIFE, self.source), (2, UNCLASSIFIED, self.source))
        self.run_faces(conn, (reference,), factory=model)
        face = faces_for_image(conn, reference)[0]
        review.confirm_faces(conn, group_id=face["group_id"], name="Alicia")
        target, = eligible_targets(conn, (missing,))
        result = manual.probe(self.paths, target, (.1, .05, .65, .95), factory=model)
        manual.save_region(conn, result, group_id=face["group_id"])
        recovered, = faces_for_image(conn, missing)
        self.assertEqual(recovered["group_id"], face["group_id"])
        self.assertEqual(confirmed_names(conn, (missing,)), {missing: ("Alicia",)})
        self.assertFalse(KnownPeople.load(conn, MODEL, lambda: None).people)
        self.assertEqual(conn.execute("SELECT image_type FROM images WHERE id=?", (missing,)).fetchone()[0], UNCLASSIFIED)

    def test_image_link_without_embedding_filters_and_persists_and_can_be_reassigned(self):
        conn = self.catalog()
        identifier, = self.images(conn, (0, UNCLASSIFIED, self.destination))
        target, = eligible_targets(conn, (identifier,))
        empty_factory = lambda *_: Mock(analyze=Mock(return_value=()))
        probe = manual.probe(self.paths, target, (.15, .1, .6, .65), factory=empty_factory)
        self.assertIsNone(probe.face)
        region = manual.save_region(conn, probe, name="Alicia")
        old = manual.regions(conn, identifier)[0]["person_id"]
        self.assertEqual(faces_for_image(conn, identifier), ())
        self.assertEqual(conn.execute("SELECT count(*) FROM face_runs").fetchone()[0], 0)
        with closing(connect(self.paths.database)) as reopened:
            query = Query(location="destination", person_id=old)
            self.assertEqual([record.id for record in page(reopened, query, 0).rows], [identifier])
            self.assertEqual(cards(reopened, False)[0]["photos"], 1)
            row, = review.list_faces(reopened, "image", (identifier,))
            self.assertIsNone(row["id"])
            self.assertEqual(row["region_id"], region)
            manual.change_region_person(reopened, region, name="Beatriz")
            self.assertEqual(confirmed_names(reopened, (identifier,)), {identifier: ("Beatriz",)})
            review.undo_latest(reopened)
            self.assertEqual(confirmed_names(reopened, (identifier,)), {identifier: ("Alicia",)})
            self.assertEqual(page(reopened, query, 0).rows[0].image_type, UNCLASSIFIED)
            self.assertFalse(KnownPeople.load(reopened, MODEL, lambda: None).people)

    def test_upgrade_extended_v15_preserves_quick_type_history_and_origins(self):
        module = Path(database.__file__).parent
        names = ("schema.sql", *(f"schema_v{version}.sql" for version in range(2, 16)), "schema_v15_people.sql")
        with closing(connect(self.paths.database)) as old:
            old.executescript("\n".join((module / name).read_text(encoding="utf-8") for name in names))
            old.execute("PRAGMA user_version=15")
            origin = legacy_location(old, "source", self.source)
            identifier, = self.images(old, (1, DIGITAL_ART, self.source))
            with old:
                old.execute(
                    """INSERT INTO manual_type_changes(image_id,digest,before_type,before_source,after_type)
                       SELECT id,sha256,?,'manual',image_type FROM images WHERE id=?""", (REAL_LIFE, identifier),
                )
        initialize(self.paths.database)
        with closing(connect(self.paths.database)) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            self.assertEqual(conn.execute("SELECT count(*) FROM manual_type_changes").fetchone()[0], 1)
            image = conn.execute("SELECT path,location_id FROM images WHERE id=?", (identifier,)).fetchone()
            self.assertEqual(image["location_id"], origin)
            self.assertTrue(Path(image["path"]).exists())
            self.assertFalse(conn.execute("PRAGMA foreign_key_check").fetchall())

    def test_group_and_person_menus_leave_left_click_as_filter(self):
        self.app()
        conn = self.catalog()
        source, dest = self.images(conn, (1, REAL_LIFE, self.source), (3, REAL_LIFE, self.destination))
        self.run_faces(conn, (source, dest), factory=model)
        group = faces_for_image(conn, source)[0]["group_id"]
        person = review.confirm_faces(conn, (faces_for_image(conn, dest)[0]["id"],), name="Beatriz")
        window = MainWindow(self.paths, None, preferences=Preferences(profile="both"))
        self.addCleanup(self._close, window)
        self._wait(lambda: group in window.organization.people_strip.buttons and person in window.library.people_strip.buttons)
        for pane, identifier, expected in (
            (window.organization, group, "group"), (window.library, person, "person"),
        ):
            portrait = pane.people_strip.buttons[identifier]
            opened = []
            with patch.object(FaceReviewDialog, "exec", lambda dialog: opened.append(dialog.mode.currentData())):
                menu = open_context(portrait)
                menu.actions()[0].trigger()
                self.dispose_widget(menu)
            self.assertEqual(opened, [expected])
            self.assertIsNone(pane.people_strip.selected)
            portrait.click()
            self.assertEqual(pane.people_strip.selected, identifier)

    def test_library_drop_reassignment_requires_explicit_choice_and_preserves_other_face(self):
        self.app()
        conn = self.catalog()
        first, photo = self.images(conn, (3, REAL_LIFE, self.destination), (5, REAL_LIFE, self.destination))
        self.run_faces(conn, (first, photo), factory=model)
        alice = review.confirm_faces(conn, (faces_for_image(conn, first)[0]["id"],), name="Alicia")
        wrong, independent = faces_for_image(conn, photo)
        review.confirm_faces(conn, (wrong["id"],), name="Equivocada")
        review.confirm_faces(conn, (independent["id"],), name="Beatriz")
        title, person, images = preview_assignment(conn, Assignment(person_id=alice), (photo,), role="destination")
        with self.assertRaisesRegex(ValueError, "Confirma expresamente"):
            apply_assignment(conn, Assignment(person_id=alice), (images[0].faces[0],),
                             expected_person=person, role="destination")
        window = MainWindow(self.paths, None, preferences=Preferences(profile="both"))
        self.addCleanup(self._close, window)
        window.show()
        self._wait(lambda: alice in window.library.people_strip.buttons)
        window.library.grid.selected[photo] = None
        portrait = window.library.people_strip.buttons[alice]
        file = self.destination / "1.png"
        original = file.read_bytes()

        def accept(dialog):
            self.assertEqual(dialog.windowTitle(), f"Asociar rostros · {title}")
            self.assertFalse(dialog.apply.isEnabled())
            dialog.choices[0].setCurrentIndex(1)
            dialog._accept()
            return dialog.result()

        with patch.object(AssociationDialog, "exec", accept), patch.object(
            QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes,
        ) as question, patch.object(window.file_actions, "propose_real_move") as move:
            event = drop(window.library.grid, TILE_MIME)
            portrait.dropEvent(event)
            event.acceptProposedAction.assert_called_once()
            self.app().processEvents()
            question.assert_called_once()
            move.assert_not_called()
        self.assertEqual(confirmed_names(conn, (photo,)), {photo: ("Alicia", "Beatriz")})
        self.assertEqual(file.read_bytes(), original)
        review.undo_latest(conn)
        self.assertEqual(confirmed_names(conn, (photo,)), {photo: ("Beatriz", "Equivocada")})
        dialog = FaceReviewDialog(self.paths.database, None)
        self.addCleanup(self.dispose_widget, dialog)
        dialog.focus_images((photo,))
        dialog.faces.setCurrentRow(1)
        with patch("animelibrary.face_review_ui.choose_person", return_value={"person_id": alice}), patch.object(
            QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes,
        ):
            dialog.reassign_button.click()
        self.assertEqual(confirmed_names(conn, (photo,)), {photo: ("Alicia", "Beatriz")})

    def test_region_surface_normalizes_the_rectangle_across_sizes(self):
        self.app()
        surface = RegionSurface()
        self.addCleanup(self.dispose_widget, surface)
        surface.image = QImage(320, 200, QImage.Format.Format_RGB32)
        surface.resize(640, 600)
        selected = Mock()
        surface.selected.connect(selected)
        start, stop = QPoint(160, 180), QPoint(480, 420)
        QTest.mousePress(surface, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(surface, stop)
        QTest.mouseRelease(surface, Qt.MouseButton.LeftButton, pos=stop)
        box = selected.call_args.args[0]
        for actual, expected in zip(box, (.25, .2, .75, .8), strict=True):
            self.assertAlmostEqual(actual, expected)
        surface.resize(870, 380)
        self.assertEqual(surface.box, box)

    def _wait(self, condition):
        end = monotonic() + 8
        while not condition() and monotonic() < end:
            self.app().processEvents()
            sleep(.01)
        self.assertTrue(condition())

    def _close(self, window):
        window.close()
        self._wait(lambda: not window._busy())
        window.close()
        self.dispose_widget(window)
