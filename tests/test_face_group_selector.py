from time import monotonic, sleep
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox

from animelibrary.database import SCHEMA_VERSION
from animelibrary.face_assignment_ui import AssociationDialog
from animelibrary.face_review import confirm_faces, detach_group_members, undo_latest
from animelibrary.face_review_ui import FaceReviewDialog
from animelibrary.face_store import confirmed_names, create_person, faces_for_image
from animelibrary.image_types import REAL_LIFE
from animelibrary.library_widgets import TILE_MIME
from animelibrary.locations import configure
from animelibrary.people_strip import cards
from animelibrary.profiles import Preferences
from animelibrary.tag_store import edit_label
from animelibrary.ui import MainWindow
from test_face_product import model
from test_faces import FaceFixture
from test_people_organization import drop, open_context


class FaceGroupSelectorTests(FaceFixture):
    def test_established_cards_come_from_people_and_detected_cards_stay_pending(self):
        conn = self.catalog()
        reference, ordered, pending = self.images(
            conn, (1, REAL_LIFE, self.destination), (3, REAL_LIFE, self.source), (15, REAL_LIFE, self.source),
        )
        self.run_faces(conn, (reference, ordered, pending), factory=model)
        reference_face, = faces_for_image(conn, reference)
        ordered_face, = faces_for_image(conn, ordered)
        alice = confirm_faces(conn, group_id=reference_face["group_id"], name="Alicia")
        bruno = confirm_faces(conn, group_id=ordered_face["group_id"], name="Bruno")
        named = create_person(conn, "Carla")
        proposed, = faces_for_image(conn, pending)

        pending_cards = cards(conn, True)
        self.assertEqual([(row["card_id"], row["name"]) for row in pending_cards], [(proposed["group_id"], None)])
        roster = cards(conn, False, established=True)
        self.assertEqual([(row["card_id"], row["name"], row["photos"]) for row in roster],
                         [(alice, "Alicia", 1), (bruno, "Bruno", 1), (named, "Carla", 0)])
        self.assertEqual(roster[0]["path"], str(self.destination / "0.png"))
        self.assertIsNone(roster[-1]["path"])
        self.assertEqual([row["card_id"] for row in cards(conn, False)], [alice])
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_organizer_selector_keeps_filters_and_associates_source_without_moving(self):
        app = self.app()
        conn = self.catalog()
        real = self.paths.project_root / "fotos"
        real.mkdir()
        configure(conn, "destination", real, self.paths.data, destination_type=REAL_LIFE)
        reference, multi, empty = self.images(
            conn, (1, REAL_LIFE, self.destination), (5, REAL_LIFE, self.source), (15, REAL_LIFE, self.source),
        )
        self.run_faces(conn, (reference, multi), factory=model)
        ref, = faces_for_image(conn, reference)
        alice = confirm_faces(conn, group_id=ref["group_id"], name="Alicia")
        first, second = faces_for_image(conn, multi)
        for face in (first, second):
            detach_group_members(conn, (face["id"],), face["group_id"])
        edit_label(conn, multi, "visual", "exterior")
        edit_label(conn, empty, "visual", "exterior")
        originals = {path: path.read_bytes() for path in self.source.glob("*.png")}

        window = MainWindow(self.paths, None, preferences=Preferences(profile="both"))
        pane = window.organization
        window.tabs.setCurrentWidget(pane)
        window.show()

        def wait_for(condition):
            deadline = monotonic() + 8
            while not condition() and monotonic() < deadline:
                app.processEvents()
                sleep(.01)
            self.assertTrue(condition(), pane.status.text())

        def close():
            window.close()
            wait_for(lambda: not window._busy())
            window.close()
            self.dispose_widget(window)

        self.addCleanup(close)

        def entries():
            return {pane.grid.item(row).data(Qt.ItemDataRole.UserRole).entry.id for row in range(pane.grid.count())}

        wait_for(lambda: pane.grid.isEnabled() and entries() == {multi, empty})
        strip = pane.people_strip
        selector = strip.selector
        self.assertTrue(selector.isVisible())
        self.assertEqual([selector.itemText(i) for i in range(selector.count())],
                         ["Grupos detectados", "Grupos establecidos"])
        self.assertFalse(strip.buttons)
        pane.face_filter.setCurrentIndex(pane.face_filter.findData("without_group"))
        pane._set_content_tag("exterior")
        pane._resize_page(1)
        wait_for(lambda: pane.grid.isEnabled() and pane.page_label.text() == "Página 1 / 2")
        pane.grid.select_page()
        pane.next_page.click()
        wait_for(lambda: pane.grid.isEnabled() and pane.page_label.text() == "Página 2 / 2")
        pane.grid.select_page()
        page_before = (pane.index, entries(), pane.summary.text(), tuple(pane.grid.selected), pane.generation)

        selector.setCurrentIndex(selector.findData("established"))
        wait_for(lambda: alice in strip.buttons)
        self.assertEqual((pane.index, entries(), pane.summary.text(), tuple(pane.grid.selected), pane.generation), page_before)
        self.assertEqual((pane.face_filter.currentData(), pane.content_tag), ("without_group", "exterior"))
        window.tabs.setCurrentWidget(window.library)
        window.tabs.setCurrentWidget(pane)
        self.assertEqual(selector.currentData(), "established")
        before_collapse = (pane.index, tuple(pane.grid.selected), pane.face_filter.currentData(), pane.content_tag)
        original_height = strip.sizeHint().height()
        arrow = strip.toggle_groups
        self.assertEqual(arrow.arrowType(), Qt.ArrowType.DownArrow)
        self.assertEqual(arrow.accessibleName(), "Colapsar grupos faciales")
        self.assertFalse(arrow.text())
        self.assertGreaterEqual(min(arrow.width(), arrow.height()), 32)
        arrow.setFocus()
        QTest.keyClick(arrow, Qt.Key.Key_Space)
        self.assertEqual(arrow.arrowType(), Qt.ArrowType.RightArrow)
        self.assertEqual(arrow.accessibleName(), "Expandir grupos faciales")
        self.assertTrue(strip.scroll.isHidden())
        self.assertLess(strip.sizeHint().height(), original_height)
        self.assertTrue(selector.isVisible())
        window.tabs.setCurrentWidget(window.library)
        window.tabs.setCurrentWidget(pane)
        self.assertFalse(strip.toggle_groups.isChecked())
        pane.system_selector.setCurrentIndex(pane.system_selector.findData("art"))
        self.assertTrue(strip.isHidden())
        pane.system_selector.setCurrentIndex(pane.system_selector.findData("real"))
        self.assertTrue(strip.toggle_groups.isVisible())
        self.assertTrue(strip.scroll.isHidden())
        self.assertEqual(selector.currentData(), "established")
        self.assertEqual((pane.face_filter.currentData(), pane.content_tag), before_collapse[2:])
        arrow.click()
        self.assertEqual(arrow.arrowType(), Qt.ArrowType.DownArrow)
        wait_for(lambda: strip.scroll.isVisible() and alice in strip.buttons and pane.grid.isEnabled())
        pane._resize_page(1)
        wait_for(lambda: pane.grid.isEnabled() and pane.page_label.text().endswith("/ 2"))
        pane.grid.select_page()
        pane.next_page.click()
        wait_for(lambda: pane.grid.isEnabled() and pane.page_label.text() == "Página 2 / 2")
        pane.grid.select_page()
        portrait = strip.buttons[alice]
        self.assertEqual(portrait.text(), "Alicia")
        self.assertFalse(portrait.icon().isNull())

        reviewed = []
        with patch.object(FaceReviewDialog, "exec", lambda dialog: reviewed.append(dialog.mode.currentData())):
            menu = open_context(portrait)
            self.assertEqual(menu.actions()[0].text(), "Revisar persona…")
            menu.actions()[0].trigger()
            self.dispose_widget(menu)
        self.assertEqual(reviewed, ["person"])
        self.assertIsNone(pane.person_id)

        def accept(dialog):
            self.assertTrue(dialog.windowTitle().endswith("Alicia"))
            index = next(index for index, item in enumerate(dialog.images) if item.image_id == multi)
            excluded = next(item for item in dialog.images if item.image_id == empty)
            self.assertIn("Sin rostros detectados", excluded.reason)
            self.assertEqual(dialog.images[index].detected, 2)
            self.assertFalse(dialog.apply.isEnabled())
            dialog.choices[index].setCurrentIndex(2)
            dialog._accept()
            return dialog.result()

        with patch.object(AssociationDialog, "exec", accept), patch.object(
            window.file_actions, "propose_real_move",
        ) as move, patch.object(QMessageBox, "question") as question:
            event = drop(pane.grid, TILE_MIME)
            portrait.dropEvent(event)
            event.acceptProposedAction.assert_called_once()
            wait_for(lambda: confirmed_names(conn, (multi,)) == {multi: ("Alicia",)})
            move.assert_not_called()
            question.assert_not_called()
        wait_for(lambda: pane.grid.isEnabled() and entries() == {empty})
        self.assertEqual(pane.face_filter.currentData(), "without_group")
        self.assertEqual(set(pane.grid.selected), {empty})
        assigned = {row["id"]: row["person_id"] for row in faces_for_image(conn, multi)}
        self.assertEqual(assigned, {first["id"]: None, second["id"]: alice})
        self.assertEqual({path: path.read_bytes() for path in originals}, originals)
        self.assertEqual(list(real.iterdir()), [])

        pane.face_filter.setCurrentIndex(0)
        wait_for(lambda: pane.grid.isEnabled() and alice in strip.buttons)
        strip.buttons[alice].click()
        wait_for(lambda: pane.grid.isEnabled() and entries() == {multi})
        self.assertEqual((pane.person_id, pane.group_id, pane.content_tag), (alice, None, "exterior"))
        self.assertEqual(undo_latest(conn), "Asociar rostros de la selección")
        self.assertEqual(confirmed_names(conn, (multi,)), {})
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

        pane.system_selector.setCurrentIndex(pane.system_selector.findData("art"))
        self.assertTrue(strip.isHidden())
        self.assertEqual(window.preferences.profile, "both")
        pane.system_selector.setCurrentIndex(pane.system_selector.findData("real"))
        self.assertTrue(selector.isVisible())
        self.assertEqual(selector.currentData(), "established")
