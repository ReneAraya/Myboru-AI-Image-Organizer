import os
import time
import unittest
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from PIL import Image
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication, QMessageBox

from animelibrary.catalog_admin import backup_catalog, restore_catalog
from animelibrary.config import AppPaths
from animelibrary.database import SCHEMA_VERSION, Catalog, connect, initialize
from animelibrary.face_engine import Detection, FaceEngine, decode_embedding, encode_embedding, similarity
from animelibrary.face_jobs import analyze_selection
from animelibrary.face_models import ASSETS, DIRECTORY, MODEL, import_weights, open_engine
from animelibrary.face_store import (
    assign_person, confirmed_names, create_person, eligible_targets, faces_for_image, images_for_person,
    move_face, rename_person,
)
from animelibrary.ai_model import ModelUnavailable
from animelibrary.image_types import DIGITAL_ART, REAL_LIFE, UNCLASSIFIED
from animelibrary.indexer import Indexer, ScanControl
from animelibrary.library import Query, page
from animelibrary.locations import configure
from animelibrary.organization import proposal_by_id
from animelibrary.profiles import Preferences
from animelibrary.tag_store import edit_label
from animelibrary.ui import MainWindow


A, B, C = (1, 0, 0), (0, 1, 0), (0, 0, 1)
VECTORS = {1: (A,), 2: ((0.97, 0.16, 0),), 3: (B,), 4: ((1, 1, 0),), 5: (A, B), 6: (C,)}


def fixture_engine():
    def detect(image):
        marker = image.getpixel((0, 0))[0]
        if marker == 250:
            raise ValueError("error sintético")
        for index, vector in enumerate(VECTORS.get(marker, ())):
            yield Detection((index * 0.5, 0.1, index * 0.5 + 0.4, 0.7), 0.95, vector)

    return FaceEngine("Sintético", detect, lambda _, detection: detection.landmarks)


class FaceFixture(unittest.TestCase):
    _app = None

    @staticmethod
    def app():
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        if FaceFixture._app is None:
            FaceFixture._app = QApplication.instance() or QApplication([])
            FaceFixture._app.setQuitOnLastWindowClosed(False)
        return FaceFixture._app

    def dispose_widget(self, widget):
        widget.deleteLater()
        QCoreApplication.sendPostedEvents(widget, QEvent.Type.DeferredDelete)
        self.app().processEvents()

    def setUp(self):
        # The fixture owns its SQLite catalog, settings, image roots and model directory.
        root = AppPaths().data
        root.mkdir(exist_ok=True)
        directory = self.enterContext(TemporaryDirectory(dir=root, prefix="test-faces-"))
        self.paths = AppPaths(Path(directory))
        self.paths.prepare()
        self.source = self.paths.project_root / "origen"
        self.destination = self.paths.project_root / "destino"
        self.source.mkdir()
        self.destination.mkdir()

    def catalog(self):
        initialize(self.paths.database)
        conn = self.enterContext(closing(connect(self.paths.database)))
        configure(conn, "source", self.source, self.paths.data)
        configure(conn, "destination", self.destination, self.paths.data)
        return conn

    def images(self, conn, *specs):
        paths = []
        for index, (marker, kind, location) in enumerate(specs):
            path = location / f"{index}.png"
            self.picture(path, marker)
            paths.append((path, kind))
        self.index(conn)
        ids = []
        with conn:
            for path, kind in paths:
                identifier = conn.execute("SELECT id FROM images WHERE path=?", (str(path),)).fetchone()[0]
                if kind != UNCLASSIFIED:
                    conn.execute("UPDATE images SET image_type=?,image_type_source='manual' WHERE id=?",
                                 (kind, identifier))
                ids.append(identifier)
        return tuple(ids)

    def index(self, conn):
        Indexer(Catalog(conn), self.paths.data, ScanControl()).run((self.source, self.destination))

    @staticmethod
    def picture(path, marker):
        with Image.new("RGB", (80, 60), (marker, 0, 0)) as image:
            image.save(path)

    def run_faces(self, conn, ids, *, control=None, report=lambda _: None, factory=None):
        errors = []
        result = analyze_selection(
            conn, self.paths, eligible_targets(conn, ids), control or ScanControl(), report, errors.append,
            factory=factory or (lambda *_: fixture_engine()),
        )
        return result, errors

class FaceTests(FaceFixture):
    def test_offline_zero_one_multiple_and_cached_without_touching_originals(self):
        conn = self.catalog()
        zero, one, multi, art = self.images(conn, (0, UNCLASSIFIED, self.destination),
                                           (1, REAL_LIFE, self.source), (5, UNCLASSIFIED, self.source),
                                           (6, DIGITAL_ART, self.source))
        originals = {path: (path.read_bytes(), path.stat().st_mtime_ns)
                     for root in (self.source, self.destination) for path in root.glob("*.png")}
        with patch("socket.socket", side_effect=AssertionError("red prohibida")), patch(
            "socket.getaddrinfo", side_effect=AssertionError("DNS prohibido")
        ):
            result, errors = self.run_faces(conn, (zero, one, multi, art))
        self.assertEqual((result.total, result.analyzed, result.faces, errors), (3, 3, 3, []))
        self.assertEqual(faces_for_image(conn, zero), ())
        self.assertEqual(faces_for_image(conn, art), ())
        self.assertEqual(len(faces_for_image(conn, one)), 1)
        faces = faces_for_image(conn, multi)
        self.assertEqual(len(faces), 2)
        self.assertEqual({face["image_id"] for face in faces}, {multi})
        self.assertNotEqual(faces[0]["group_id"], faces[1]["group_id"])
        self.assertEqual(decode_embedding(faces[0]["embedding"]), A)
        self.assertAlmostEqual(faces[1]["x0"], 0.5)
        self.assertEqual(faces[0]["model_version"], MODEL.version)
        self.assertEqual(conn.execute("SELECT count(*) FROM face_runs").fetchone()[0], 3)
        factory = Mock(side_effect=AssertionError("El análisis ya está guardado"))
        repeat, errors = self.run_faces(conn, (zero, one, multi), factory=factory)
        factory.assert_not_called()
        self.assertEqual((repeat.cached, repeat.faces, errors), (3, 0, []))
        self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns) for path in originals}, originals)

    def test_similarity_ties_confirmed_groups_and_manual_corrections(self):
        conn = self.catalog()
        a, b, near, tie, multi = self.images(
            conn, *((marker, REAL_LIFE, self.destination) for marker in (1, 3, 2, 4, 5))
        )
        self.assertAlmostEqual(similarity(decode_embedding(encode_embedding((3, 0, 0))), A), 1)
        with self.assertRaises(ValueError):
            encode_embedding((float("nan"), 0))
        self.run_faces(conn, (a, b))
        face_a, = faces_for_image(conn, a)
        face_b, = faces_for_image(conn, b)
        first = create_person(conn, " Persona A ")
        second = create_person(conn, "Persona B")
        assign_person(conn, face_a["id"], first)
        assign_person(conn, face_b["id"], second)
        self.run_faces(conn, (near, tie, multi))
        neighbor, = faces_for_image(conn, near)
        pending, = faces_for_image(conn, tie)
        self.assertEqual(neighbor["group_id"], face_a["group_id"])
        self.assertIsNone(neighbor["person_id"])
        self.assertIsNone(pending["group_id"])
        self.assertEqual(pending["review"], "pending")
        self.assertEqual(conn.execute("SELECT count(*) FROM face_group_evidence WHERE face_id=?",
                                      (pending["id"],)).fetchone()[0], 2)
        self.assertNotEqual(faces_for_image(conn, a)[0]["group_id"], faces_for_image(conn, b)[0]["group_id"])
        with self.assertRaisesRegex(ValueError, "otra persona"):
            move_face(conn, face_a["id"], face_b["group_id"])
        split = move_face(conn, neighbor["id"], new_group=True)
        self.assertNotEqual(split, face_a["group_id"])
        move_face(conn, neighbor["id"], face_a["group_id"])
        multi_a, multi_b = faces_for_image(conn, multi)
        assign_person(conn, multi_a["id"], first)
        assign_person(conn, multi_b["id"], second)
        rename_person(conn, first, "Persona A revisada")
        edit_label(conn, multi, "visual", "exterior")
        entry = next(row for row in page(conn, Query(location="destination"), 0).rows if row.id == multi)
        self.assertEqual(entry.display_labels, ("Vida real", "Persona A revisada", "Persona B", "exterior"))
        assign_person(conn, multi_a["id"], second)
        self.assertEqual(images_for_person(conn, first), (a,))
        assign_person(conn, multi_a["id"], None)
        self.assertEqual(confirmed_names(conn, (near, multi)), {multi: ("Persona B",)})
        self.assertEqual(conn.execute("SELECT count(*) FROM face_history WHERE action='move_face'").fetchone()[0], 2)
        self.assertEqual(self.run_faces(conn, (a, b))[0].cached, 2)
        self.assertEqual(confirmed_names(conn, (a, b)), {a: ("Persona A revisada",), b: ("Persona B",)})
        self.assertTrue(all(path.is_file() for path in self.destination.glob("*.png")))

    def test_modify_reindex_invalidates_names_and_keeps_historical_rows(self):
        conn = self.catalog()
        identifier, = self.images(conn, (1, UNCLASSIFIED, self.source))
        self.run_faces(conn, (identifier,))
        face, = faces_for_image(conn, identifier)
        person = create_person(conn, "Persona de prueba")
        assign_person(conn, face["id"], person)
        self.assertEqual(proposal_by_id(conn, identifier, None).entry.confirmed_people, ("Persona de prueba",))
        path = self.source / "0.png"
        self.picture(path, 3)
        result, errors = self.run_faces(conn, (identifier,))
        self.assertEqual((result.errors, result.cached), (1, 0))
        self.assertIn("cambió", errors[0])
        self.index(conn)
        self.assertEqual(images_for_person(conn, person), ())
        self.assertEqual(faces_for_image(conn, identifier), ())
        with self.assertRaisesRegex(ValueError, "mismo contenido"):
            assign_person(conn, face["id"], None)
        self.assertEqual(self.run_faces(conn, (identifier,))[0].faces, 1)
        self.assertEqual(conn.execute("SELECT count(*) FROM face_runs").fetchone()[0], 2)
        self.assertEqual(conn.execute("SELECT person_id FROM face_instances WHERE id=?", (face["id"],)).fetchone()[0],
                         person)
        self.assertIsNone(faces_for_image(conn, identifier)[0]["person_id"])

    def test_cancel_rolls_back_partial_image_and_continue_after_individual_error(self):
        conn = self.catalog()
        bad, good, multiple = self.images(conn, (250, REAL_LIFE, self.source),
                                          (1, REAL_LIFE, self.source), (5, REAL_LIFE, self.source))
        result, errors = self.run_faces(conn, (bad, good))
        self.assertEqual((result.status, result.errors, result.analyzed), ("complete", 1, 1))
        self.assertIn("error sintético", errors[0])

        control = ScanControl()
        engine = fixture_engine()
        def cancelling(*args):
            control.cancel()
            return engine.embed(*args)
        result, errors = self.run_faces(
            conn, (good, multiple), control=control,
            factory=lambda *_: FaceEngine(engine.device, engine.detect, cancelling),
        )
        self.assertEqual((result.status, result.cached, result.errors, errors), ("cancelled", 1, 0, []))
        self.assertEqual(faces_for_image(conn, multiple), ())
        self.assertEqual(conn.execute("SELECT count(*) FROM face_runs").fetchone()[0], 1)
        self.assertEqual(self.run_faces(conn, (multiple,))[0].faces, 2)

    def test_migrate_v13_and_restore_faces_people_and_history_from_backup(self):
        module = Path(__file__).resolve().parent.parent / "animelibrary"
        scripts = ("schema.sql", *(f"schema_v{version}.sql" for version in range(2, 14)))
        with closing(connect(self.paths.database)) as previous, previous:
            previous.executescript("\n".join((module / name).read_text(encoding="utf-8") for name in scripts))
            previous.execute("PRAGMA user_version=13")
        conn = self.catalog()
        initialize(self.paths.database)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        image, = self.images(conn, (1, UNCLASSIFIED, self.source))
        self.assertEqual(self.run_faces(conn, (image,))[0].faces, 1)
        face, = faces_for_image(conn, image)
        person = create_person(conn, "Persona respaldada")
        assign_person(conn, face["id"], person)
        snapshot = backup_catalog(self.paths)
        assign_person(conn, face["id"], None)
        conn.close()
        restore_catalog(self.paths, snapshot)
        with closing(connect(self.paths.database)) as restored:
            self.assertEqual(images_for_person(restored, person), (image,))
            self.assertEqual(faces_for_image(restored, image)[0]["embedding"], face["embedding"])
            self.assertEqual(restored.execute("SELECT count(*) FROM face_history").fetchone()[0], 2)
            self.assertEqual(restored.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_import_hashes_atomically_and_missing_local_weights_has_no_network(self):
        missing = self.paths.models / DIRECTORY
        with patch("socket.socket", side_effect=AssertionError("red prohibida")), self.assertRaisesRegex(
            ModelUnavailable, "Importa los pesos locales"
        ):
            open_engine(self.paths)
        selected = tuple(self.paths.project_root / asset[0] for asset in ASSETS)
        samples = (b"fixture detector", b"fixture extractor")
        assets = tuple((path.name, len(data), sha256(data).hexdigest()) for path, data in zip(selected, samples))
        selected[0].write_bytes(samples[0])
        selected[1].write_bytes(b"invalid")
        with patch("animelibrary.face_models.ASSETS", assets):
            with self.assertRaises(ModelUnavailable):
                import_weights(self.paths, selected)
            self.assertFalse(missing.exists())
            selected[1].write_bytes(samples[1])
            import_weights(self.paths, selected)
            import_weights(self.paths, selected)
        self.assertEqual(tuple((missing / path.name).read_bytes() for path in selected), samples)
        self.assertEqual(tuple(self.paths.models.iterdir()), (missing,))

    def test_rostros_tab_explicit_confirmation_background_progress_and_sound(self):
        app = self.app()
        conn = self.catalog()
        eligible, rejected = self.images(conn, (1, UNCLASSIFIED, self.source), (3, DIGITAL_ART, self.source))
        with patch("animelibrary.ai_ui.AiSettingsPane.notify_completion") as notify:
            window = MainWindow(self.paths, None, preferences=Preferences(profile="art"))
        def close_window():
            window.close()
            deadline = time.monotonic() + 5
            while window._busy() and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.005)
            window.close()
            self.assertFalse(window._busy())
            self.dispose_widget(window)
        self.addCleanup(close_window)
        pane = window.faces
        self.assertEqual([window.tabs.tabText(i) for i in range(window.tabs.count())],
                         ["Biblioteca", "Organización", "Ubicaciones", "Etiquetas", "Estadísticas", "Configuración"])
        self.assertEqual(window.tags.analysis_tabs.tabText(window.tags.analysis_tabs.indexOf(pane)), "Rostros")
        self.assertEqual(conn.execute("SELECT count(*) FROM face_runs").fetchone()[0], 0)
        pane.selected_ids = lambda role: (eligible, rejected) if role == "source" else ()
        pane.scope.setCurrentIndex(2)
        with patch("animelibrary.face_ui.QMessageBox.question", return_value=QMessageBox.StandardButton.No):
            pane.start.click()
        self.assertFalse(pane.busy())
        with patch("animelibrary.face_ui.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes) as confirm:
            def synthetic(*args, **kwargs):
                return analyze_selection(*args, **kwargs, factory=lambda *_: fixture_engine())
            with patch("animelibrary.face_ui.analyze_selection", side_effect=synthetic):
                pane.start.click()
                deadline = time.monotonic() + 5
                while pane.busy() and time.monotonic() < deadline:
                    app.processEvents()
                    time.sleep(0.005)
            self.assertFalse(pane.busy(), pane.status.text())
            self.assertIn("Archivos elegibles · 1", confirm.call_args.args[2])
            self.assertIn("Omitidos · 1", confirm.call_args.args[2])
        self.assertEqual(pane.bar.value(), 1)
        self.assertIn("1 rostros", pane.status.text())
        self.assertEqual(len(faces_for_image(conn, eligible)), 1)
        self.assertEqual(faces_for_image(conn, rejected), ())
        notify.assert_called_once()
