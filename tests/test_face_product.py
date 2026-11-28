import hashlib
import json
import os
import sys
from pathlib import Path
from contextlib import closing
from unittest.mock import patch

from PIL import Image

from animelibrary import organization
from animelibrary.config import AppPaths
from animelibrary.database import connect, initialize
from animelibrary.distribution import MANIFEST, install_payload, verify_payload
from animelibrary.face_engine import Detection, FaceEngine, decode_embedding
from animelibrary.face_matching import KnownPeople
from animelibrary.face_models import MODEL
from animelibrary.face_review import (
    change_person, confirm_faces, diagnostics, erase_person, list_faces, merge_groups, remove_association,
    split_face, undo_latest,
)
from animelibrary.face_review_ui import FaceReviewDialog
from animelibrary.face_store import confirmed_names, faces_for_image, pending_targets, people_for_images
from animelibrary.indexer import ScanControl
from animelibrary.library import MAX_SEARCH_TAGS, Query, page
from animelibrary.library_widgets import ImageLabelBar
from animelibrary.siglip_assets import MODEL_FOLDER, installed_siglip
from animelibrary.tag_store import edit_label
from test_faces import A, B, C, FaceFixture


SAMPLES = {
    1: (A,), 2: ((0.99, 0.1, 0),), 3: (B,), 4: ((0.08, 0.997, 0),),
    5: (A, B), 6: ((1, 1, 0),), 7: ((0.96, 0.27, 0),), 8: (C,), 9: (A,),
    10: ((0.87, 0.49, 0),), 11: ((0.68, 0.4, 0.61),), 12: ((0.99, 0, 0.09),),
    13: ((0.95, 0.07, 0),), 14: ((0.97, 0.07, 0),), 15: (C,),
}


def model(*_):
    def detect(image):
        marker = image.getpixel((0, 0))[0]
        for index, vector in enumerate(SAMPLES[marker]):
            right = index * 0.5 + (0.12 if marker == 9 else 0.4)
            yield Detection((index * 0.5, 0.1, right, 0.65), 0.97, vector)
    return FaceEngine("CPU sintética", detect, lambda _, detection: detection.landmarks)


class FaceProductTests(FaceFixture):
    @staticmethod
    def picture(path, marker):
        with Image.new("RGB", (320, 240), (marker, 0, 0)) as image:
            image.save(path)

    def analyze(self, conn, ids, **options):
        return self.run_faces(conn, ids, factory=model, **options)

    def state(self, conn, face_id):
        row = conn.execute("SELECT state FROM face_matches WHERE face_id=?", (face_id,)).fetchone()
        return row["state"] if row else None

    def test_detect_group_confirm_recognize_review_and_search(self):
        conn = self.catalog()
        a1, a2, b1, b2, multi, tie, small, source, unknown = self.images(conn, *(
            (marker, "unclassified", self.source if marker == 7 else self.destination)
            for marker in (1, 2, 3, 4, 5, 6, 9, 7, 8)
        ))
        self.assertEqual(self.analyze(conn, (a1, a2, b1, b2))[0].faces, 4)
        fa1, = faces_for_image(conn, a1)
        fa2, = faces_for_image(conn, a2)
        fb1, = faces_for_image(conn, b1)
        fb2, = faces_for_image(conn, b2)
        self.assertEqual(fa1["group_id"], fa2["group_id"])
        self.assertEqual(fb1["group_id"], fb2["group_id"])
        self.assertNotEqual(fa1["group_id"], fb1["group_id"])
        alice = confirm_faces(conn, group_id=fa1["group_id"], name="Alicia")
        confirm_faces(conn, (fa1["id"], fa2["id"]), person_id=alice)
        bob = confirm_faces(conn, (fb1["id"], fb2["id"]), name="Bruno")
        with patch("socket.socket", side_effect=AssertionError("red bloqueada")), patch(
            "socket.getaddrinfo", side_effect=AssertionError("DNS bloqueado")
        ):
            result, messages = self.analyze(conn, (multi, tie, small, source, unknown))
        self.assertEqual((result.analyzed, result.faces, messages), (5, 6, []))
        ma, mb = faces_for_image(conn, multi)
        self.assertEqual(decode_embedding(ma["embedding"]), A)
        self.assertEqual((self.state(conn, ma["id"]), self.state(conn, mb["id"])), ("auto", "auto"))
        self.assertIsNone(ma["person_id"])
        ft, = faces_for_image(conn, tie)
        fs, = faces_for_image(conn, small)
        fu, = faces_for_image(conn, unknown)
        self.assertEqual((self.state(conn, ft["id"]), self.state(conn, fs["id"])), ("review", "review"))
        self.assertIsNotNone(fu["group_id"])
        self.assertEqual({row["id"] for row in list_faces(conn, "pending")}, {ft["id"], fs["id"]})
        self.assertEqual(people_for_images(conn, (multi, tie)), {multi: ((alice, "Alicia"), (bob, "Bruno"))})

        labels = tuple(f"detalle{index}" for index in range(MAX_SEARCH_TAGS))
        for name in labels:
            edit_label(conn, multi, "visual", name)
        query = Query(" ".join(labels), location="destination", person_id=alice)
        rows = page(conn, query, 0).rows
        self.assertEqual(tuple(row.id for row in rows), (multi,))
        self.assertEqual(rows[0].display_labels[:3], ("Sin clasificar", "Alicia", "Bruno"))
        self.assertEqual(organization.filtered_ids(conn, person_id=alice), (source,))
        self.assertEqual(organization.page(conn, 0, None, person_id=alice)[0][0].entry.confirmed_people, ("Alicia",))
        diagnostic = diagnostics(conn, ma["id"])
        self.assertEqual(diagnostic["state"], "auto")
        self.assertTrue(all(diagnostic[key] >= 0 for key in ("detection_ms", "extraction_ms", "comparison_ms", "elapsed_ms")))
        self.assertIsNotNone(diagnostic["supporting"])
        self.assertEqual(self.analyze(conn, (multi, tie))[0].cached, 2)
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_manual_reference_priority_no_self_training_and_deactivate(self):
        conn = self.catalog()
        ax, ay, test_first, auto, drift, next_photo, match_after = self.images(conn, *(
            (marker, "real_life", self.destination) for marker in (1, 2, 7, 10, 11, 12, 13)
        ))
        self.analyze(conn, (ax, ay))
        first, = faces_for_image(conn, ax)
        second, = faces_for_image(conn, ay)
        alice = confirm_faces(conn, (first["id"],), name="Alicia")
        self.analyze(conn, (test_first,))
        candidate, = faces_for_image(conn, test_first)
        self.assertEqual(self.state(conn, candidate["id"]), "review")
        confirm_faces(conn, (second["id"],), person_id=alice)
        self.analyze(conn, (auto,))
        auto_face, = faces_for_image(conn, auto)
        self.assertEqual(self.state(conn, auto_face["id"]), "auto")
        known = KnownPeople.load(conn, MODEL, lambda: None)
        self.assertEqual(len(known.people[0][2]), 2)
        self.analyze(conn, (drift,))
        self.assertEqual(self.state(conn, faces_for_image(conn, drift)[0]["id"]), "review")
        change_person(conn, alice, auto_enabled=False)
        self.analyze(conn, (next_photo,))
        self.assertEqual(self.state(conn, faces_for_image(conn, next_photo)[0]["id"]), "review")
        self.assertEqual(undo_latest(conn), "Editar persona")
        self.analyze(conn, (match_after,))
        self.assertEqual(self.state(conn, faces_for_image(conn, match_after)[0]["id"]), "auto")
        remove_association(conn, auto_face["id"])
        self.assertEqual(confirmed_names(conn, (auto,)), {})
        self.assertEqual(undo_latest(conn), "Quitar asociación")
        self.assertEqual(confirmed_names(conn, (auto,)), {auto: ("Alicia",)})

    def test_correct_split_merge_and_erase_without_retaining_person_data(self):
        conn = self.catalog()
        a1, a2, observed, b1 = self.images(conn, *(
            (marker, "real_life", self.source) for marker in (1, 2, 7, 3)
        ))
        self.analyze(conn, (a1, a2, b1))
        f1, = faces_for_image(conn, a1)
        f2, = faces_for_image(conn, a2)
        fb, = faces_for_image(conn, b1)
        main_group = f1["group_id"]
        alice = confirm_faces(conn, group_id=main_group, name="Alicia")
        confirm_faces(conn, (f1["id"], f2["id"]), person_id=alice)
        bruno = confirm_faces(conn, (fb["id"],), name="Bruno")
        with self.assertRaisesRegex(ValueError, "personas confirmadas distintas"):
            merge_groups(conn, main_group, fb["group_id"])
        split_face(conn, f2["id"])
        separate = faces_for_image(conn, a2)[0]["group_id"]
        self.assertNotEqual(separate, main_group)
        merge_groups(conn, separate, main_group)
        self.assertEqual(faces_for_image(conn, a2)[0]["group_id"], main_group)
        undo_latest(conn)
        self.assertEqual(faces_for_image(conn, a2)[0]["group_id"], separate)
        self.analyze(conn, (observed,))
        auto, = faces_for_image(conn, observed)
        self.assertEqual(self.state(conn, auto["id"]), "auto")
        self.picture_bytes = {path: path.read_bytes() for path in self.source.glob("*.png")}
        remove_association(conn, auto["id"])
        confirm_faces(conn, (f2["id"],), person_id=bruno)
        change_person(conn, alice, name="Alicia corregida")
        self.assertEqual(erase_person(conn, alice), 2)
        self.assertEqual(confirmed_names(conn, (a1, a2, observed, b1)), {a2: ("Bruno",), b1: ("Bruno",)})
        self.assertIsNone(conn.execute("SELECT 1 FROM face_buckets WHERE face_id=?", (auto["id"],)).fetchone())
        self.assertIsNone(conn.execute("SELECT 1 FROM face_matches WHERE person_id=?", (alice,)).fetchone())
        self.assertIsNone(conn.execute(
            "SELECT 1 FROM face_history WHERE person_before=? OR person_after=?", (alice, alice)
        ).fetchone())
        self.assertEqual(conn.execute("SELECT faces_removed FROM face_erasure_log").fetchone()[0], 2)
        self.assertEqual(conn.execute("SELECT count(*) FROM face_undo").fetchone()[0], 0)
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(self.analyze(conn, (a1, observed))[0].cached, 2)
        self.assertEqual({path: path.read_bytes() for path in self.picture_bytes}, self.picture_bytes)

    def test_v14_backfill_and_shortlisted_group_above_small_catalog_limit(self):
        module = Path(__file__).resolve().parent.parent / "animelibrary"
        scripts = ("schema.sql", *(f"schema_v{version}.sql" for version in range(2, 15)))
        with closing(connect(self.paths.database)) as old, old:
            old.executescript("\n".join((module / name).read_text(encoding="utf-8") for name in scripts))
            old.execute("PRAGMA user_version=14")
        from animelibrary.face_engine import encode_embedding
        from test_library import legacy_location
        with closing(connect(self.paths.database)) as old:
            legacy_location(old, "source", self.source)
            legacy_location(old, "destination", self.destination)
            existing, new, = self.images(old, (1, "real_life", self.source), (2, "unclassified", self.source))
            target = old.execute("SELECT sha256 FROM images WHERE id=?", (existing,)).fetchone()[0]
            with old:
                old.executemany("INSERT INTO face_groups(model,model_version) VALUES (?,?)",
                                [(MODEL.name, MODEL.version)] * 130)
                run_id = old.execute(
                    "INSERT INTO face_runs(image_id,digest,model,model_version,device) VALUES (?,?,?,?,?)",
                    (existing, target, MODEL.name, MODEL.version, "CPU sintética"),
                ).lastrowid
                old.execute(
                    """INSERT INTO face_instances(run_id,ordinal,x0,y0,x1,y1,confidence,embedding,group_id,review)
                       VALUES (?,0,0,0,0.5,0.5,0.97,?,1,'proposed')""", (run_id, encode_embedding(A)),
                )

        initialize(self.paths.database)
        with closing(connect(self.paths.database)) as conn:
            old_face, = faces_for_image(conn, existing)
            self.assertIsNone(old_face["pixels"])
            self.assertEqual(self.analyze(conn, (new,))[0].analyzed, 1)
            self.assertEqual(faces_for_image(conn, new)[0]["group_id"], 1)
            self.assertGreater(conn.execute("SELECT count(*) FROM face_buckets WHERE face_id=?",
                                            (old_face["id"],)).fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM face_indexed_models").fetchone()[0], 1)

    def test_pending_batch_pause_and_resume(self):
        conn = self.catalog()
        ids = self.images(conn, *(
            (marker, kind, self.destination) for marker, kind in ((1, "real_life"), (2, "unclassified"),
                                                                (3, "digital_art"), (4, "real_life"))
        ))
        self.assertEqual(tuple(target.image_id for target in pending_targets(conn, MODEL, 2)), ids[:2])
        control = ScanControl()
        statuses = []
        def report(status):
            statuses.append(status.status)
            if status.status == "running" and status.processed == 1:
                control.pause()
            elif status.status == "paused":
                control.resume()
        result, errors = self.analyze(conn, ids[:2], control=control, report=report)
        self.assertEqual((result.status, result.analyzed, errors), ("complete", 2, []))
        self.assertIn("paused", statuses)
        self.assertEqual(tuple(target.image_id for target in pending_targets(conn, MODEL, 500)), (ids[3],))

    def test_review_dialog_and_person_chip_emit_identifier(self):
        app = self.app()
        conn = self.catalog()
        identifier, = self.images(conn, (1, "unclassified", self.destination))
        self.analyze(conn, (identifier,))
        face, = faces_for_image(conn, identifier)
        person = confirm_faces(conn, (face["id"],), name="Alicia")
        dialog = FaceReviewDialog(self.paths.database, None)
        self.addCleanup(self.dispose_widget, dialog)
        dialog.mode.setCurrentIndex(dialog.mode.findData("person"))
        self.assertIn("Alicia", dialog.subjects.currentItem().text())
        self.assertFalse(dialog.preview.pixmap().isNull())
        chosen = []
        dialog.filter_requested.connect(chosen.append)
        dialog.filter_button.click()
        self.assertEqual(chosen, [person])

        bar = ImageLabelBar()
        self.addCleanup(self.dispose_widget, bar)
        entry, = page(conn, Query(person_id=person, location="destination"), 0).rows
        bar.set_entry(entry)
        sent = []
        tags = []
        bar.person_requested.connect(sent.append)
        bar.filter_requested.connect(tags.append)
        bar.row.itemAt(1).widget().click()
        app.processEvents()
        self.assertEqual((sent, tags), ([person], []))

    def test_distribution_accepts_allowlisted_local_payload_and_rejects_tampering(self):
        bundle = self.paths.project_root / "modelo empaquetado"
        bundle.mkdir()
        (bundle / MANIFEST).write_text(json.dumps({"version": 1}))
        model_dir = bundle / MODEL_FOLDER
        model_dir.mkdir()
        values = {"tiny.bin": b"fixture local de instalacion"}
        assets = {name: (len(data), hashlib.sha256(data).hexdigest()) for name, data in values.items()}
        for name, data in values.items():
            (model_dir / name).write_bytes(data)
        (bundle / "collection.sqlite3").write_bytes(b"fixture que queda fuera del manifiesto")
        with patch("animelibrary.distribution.model_payload", return_value={MODEL_FOLDER: assets}):
            self.assertEqual([item[0].name for item in verify_payload(bundle)], ["tiny.bin"])
            with patch("animelibrary.distribution.import_weights") as yu, patch(
                "animelibrary.distribution.import_bundle"
            ) as wd, patch("animelibrary.distribution.import_pixai") as pixai, patch(
                "animelibrary.siglip_assets.FILES", assets
            ), patch("animelibrary.siglip_assets.urlopen", side_effect=AssertionError("red bloqueada")):
                install_payload(self.paths, bundle)
                yu.assert_called_once()
                wd.assert_called_once()
                pixai.assert_called_once()
                self.assertEqual(installed_siglip(self.paths), self.paths.models / MODEL_FOLDER)
            (model_dir / "tiny.bin").write_bytes(b"contenido modificado")
            with self.assertRaises(ValueError):
                verify_payload(bundle)

        profile = self.paths.project_root / "usuario"
        profile.mkdir()
        with patch.object(sys, "frozen", True, create=True), patch.dict(os.environ, {"LOCALAPPDATA": str(profile)}):
            distributed = AppPaths()
            distributed.prepare()
            self.assertEqual(distributed.data, profile / "Myboru")
            self.assertFalse(distributed.database.exists())
            self.assertFalse(distributed.is_existing_installation())
