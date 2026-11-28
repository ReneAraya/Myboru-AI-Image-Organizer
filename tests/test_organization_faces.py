from time import monotonic, sleep

from PySide6.QtCore import Qt

from animelibrary import organization as org
from animelibrary.face_engine import Face, encode_embedding
from animelibrary.face_manual import RegionProbe, regions, save_region
from animelibrary.face_models import MODEL
from animelibrary.face_review import detach_group_members
from animelibrary.face_store import create_person, eligible_targets
from animelibrary.image_types import DIGITAL_ART, REAL_LIFE, UNCLASSIFIED
from animelibrary.profiles import Preferences
from animelibrary.tag_store import edit_label, set_review
from animelibrary.ui import MainWindow
from test_faces import FaceFixture


BOX = (.15, .1, .75, .8)
EMBEDDING = encode_embedding((1, 0, 0))


class OrganizationFaceFilterTests(FaceFixture):
    def _group(self, conn):
        with conn:
            return conn.execute("INSERT INTO face_groups(model,model_version) VALUES (?,?)",
                                (MODEL.name, MODEL.version)).lastrowid

    def _face(self, conn, image_id, *, group=None, person=None, match=None, digest=None):
        if digest is None:
            digest = conn.execute("SELECT sha256 FROM images WHERE id=?", (image_id,)).fetchone()[0]
        key = (image_id, digest, MODEL.name, MODEL.version)
        with conn:
            conn.execute("INSERT OR IGNORE INTO face_runs(image_id,digest,model,model_version,device) VALUES (?,?,?,?,'prueba')",
                         key)
            run, = conn.execute(
                "SELECT id FROM face_runs WHERE image_id=? AND digest=? AND model=? AND model_version=?", key,
            ).fetchone()
            ordinal = conn.execute("SELECT count(*) FROM face_instances WHERE run_id=?", (run,)).fetchone()[0]
            review = "confirmed" if person else "proposed" if group else "pending"
            face_id = conn.execute(
                """INSERT INTO face_instances(run_id,ordinal,x0,y0,x1,y1,confidence,embedding,group_id,person_id,review)
                   VALUES (?,?,?,?,?,?,0.96,?,?,?,?)""",
                (run, ordinal, *BOX, EMBEDDING, group, person, review),
            ).lastrowid
            if match:
                who, state = match
                conn.execute(
                    """INSERT INTO face_matches(face_id,person_id,state,original_state,similarity,policy)
                       VALUES (?,?,?,?,0.96,'prueba')""", (face_id, who, state, state),
                )
            return face_id

    def test_statuses_use_current_associations_and_can_overlap(self):
        conn = self.catalog()
        blank, detected, marked, pending, named_group, multi, auto, link, stale, unknown, art, library = self.images(
            conn, *((marker, REAL_LIFE, self.source) for marker in range(9)),
            (9, UNCLASSIFIED, self.source), (10, DIGITAL_ART, self.source), (11, REAL_LIFE, self.destination),
        )
        alice = create_person(conn, "Alice")
        beatriz = create_person(conn, "Beatriz")
        group = self._group(conn)
        self._face(conn, detected, match=(alice, "review"))
        self._face(conn, pending, group=group)
        self._face(conn, named_group, group=group, person=alice)
        self._face(conn, multi, person=alice)
        self._face(conn, multi, person=beatriz)
        self._face(conn, multi, group=group)
        self._face(conn, auto, group=self._group(conn), match=(alice, "auto"))
        self._face(conn, library, person=alice)
        self._face(conn, stale, group=group, person=alice, digest=b"z" * 32)
        marked_target, = eligible_targets(conn, (marked,))
        temporary_group = self._group(conn)
        save_region(conn, RegionProbe(marked_target, BOX, Face(BOX, .98, EMBEDDING), "prueba"),
                    group_id=temporary_group)
        marked_row, = regions(conn, marked)
        detach_group_members(conn, (marked_row["face_id"],), temporary_group)
        link_target, = eligible_targets(conn, (link,))
        save_region(conn, RegionProbe(link_target, BOX, None), person_id=beatriz)

        expected = {
            None: set((blank, detected, marked, pending, named_group, multi, auto, link, stale, unknown, art)),
            "without_group": {blank, detected, marked, stale, unknown},
            "pending_group": {pending, named_group, multi},
            "confirmed_person": {named_group, multi, auto, link},
        }
        for key, wanted in expected.items():
            with self.subTest(face_filter=key):
                self.assertEqual(set(org.filtered_ids(conn, face_filter=key)), wanted)
                total, *counts = org.view_totals(conn, face_filter=key)
                self.assertEqual(total, len(wanted))
                self.assertEqual(sum(counts[:3]), total)
        self.assertEqual(org.filtered_ids(conn, face_filter="without_group", image_types=(UNCLASSIFIED,)), (unknown,))
        self.assertEqual(set(org.filtered_ids(conn, face_filter="confirmed_person", person_id=beatriz)), {multi, link})
        self.assertEqual(set(org.filtered_ids(conn, face_filter="confirmed_person", group_id=group)), {named_group, multi})
        with conn:
            conn.execute("UPDATE locations SET status='disconnected' WHERE role='source'")
        self.assertEqual(org.filtered_ids(conn, face_filter="confirmed_person"), ())
        self.assertEqual(org.view_totals(conn, face_filter="without_group"), (0, 0, 0, 0, 0))

    def test_tags_state_pagination_navigation_and_batch_scope(self):
        conn = self.catalog()
        ids = self.images(conn, *((index, REAL_LIFE, self.source) for index in range(6)))
        alice = create_person(conn, "Alice")
        for identifier in ids[1:]:
            edit_label(conn, identifier, "visual", "exterior")
        for identifier in ids[2:5]:
            self._face(conn, identifier, person=alice)
        for identifier in ids[2:4]:
            digest = conn.execute("SELECT sha256 FROM images WHERE id=?", (identifier,)).fetchone()[0]
            set_review(conn, identifier, digest, False)
        filters = dict(face_filter="confirmed_person", content_tag="exterior", image_types=(REAL_LIFE,))
        self.assertEqual(org.view_totals(conn, **filters), (3, 0, 2, 1, 0))
        filters.update(state=org.REVIEW, view_states=True)
        matches = tuple(sorted(ids[2:4]))
        self.assertEqual(org.filtered_ids(conn, **filters), matches)
        self.assertEqual(org.selection_in_filter(conn, ids, **filters), set(matches))
        for index, identifier in enumerate(matches):
            rows, total, position = org.page(conn, index, None, size=1, **filters)
            self.assertEqual((tuple(row.entry.id for row in rows), total, position), ((identifier,), 2, index))
        self.assertEqual(org.neighbor(conn, matches[0], True, None, **filters).entry.id, matches[1])
        self.assertIsNone(org.neighbor(conn, matches[1], True, None, **filters))
        self.assertIsNone(org.proposal_by_id(conn, ids[4], None, **filters))
        self.assertEqual(org.bulk_approval(conn, self.destination, **filters), 0)

    def test_control_filters_selected_items_and_is_hidden_for_art(self):
        app = self.app()
        conn = self.catalog()
        first, second, third, art = self.images(
            conn, *((index, REAL_LIFE, self.source) for index in range(3)), (4, DIGITAL_ART, self.source),
        )
        alice = create_person(conn, "Alice")
        self._face(conn, second, person=alice)
        for identifier in (first, second, art):
            edit_label(conn, identifier, "visual", "exterior")
        window = MainWindow(self.paths, None, preferences=Preferences(profile="both"))
        pane = window.organization
        window.tabs.setCurrentWidget(pane)
        window.show()

        def wait_for(condition):
            end = monotonic() + 8
            while not condition() and monotonic() < end:
                app.processEvents()
                sleep(.01)
            self.assertTrue(condition(), pane.status.text())

        def close():
            window.close()
            wait_for(lambda: not window._busy())
            window.close()
            self.dispose_widget(window)

        self.addCleanup(close)

        def expect(*identifiers):
            def current():
                return {pane.grid.item(index).data(Qt.ItemDataRole.UserRole).entry.id
                        for index in range(pane.grid.count())}
            wait_for(lambda: pane.grid.isEnabled() and current() == set(identifiers))

        expect(first, second, third, art)
        selector = pane.face_filter
        self.assertTrue(selector.isVisible())
        self.assertEqual(tuple(selector.itemText(index) for index in range(selector.count())),
                         tuple(label for _, label in org.FACE_FILTERS))
        pane._set_content_tag("exterior")
        expect(first, second, art)
        pane.grid.select_page()
        self.assertEqual(set(pane.grid.selected), {first, second, art})
        selector.setCurrentIndex(selector.findData("without_group"))
        expect(first)
        self.assertEqual(set(pane.grid.selected), {first})
        self.assertTrue(pane.summary.text().startswith("1 resultado ·"))
        self.assertEqual(pane.content_tag, "exterior")
        self.assertEqual(pane.profile, "both")

        pane.system_selector.setCurrentIndex(pane.system_selector.findData("art"))
        expect(art)
        self.assertTrue(selector.isHidden())
        pane.system_selector.setCurrentIndex(pane.system_selector.findData("real"))
        expect(first)
        self.assertTrue(selector.isVisible())
        selector.setCurrentIndex(0)
        expect(first, second)
        self.assertEqual(pane.content_tag, "exterior")
        self.assertEqual(window.preferences.profile, "both")
