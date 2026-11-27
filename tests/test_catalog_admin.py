import sqlite3
import unittest
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from animelibrary import catalog_admin as admin
from animelibrary import locations as storage
from animelibrary import organization as org
from animelibrary.__main__ import restore_from_cli
from animelibrary.ai_jobs import InferenceJob, SELECTION_SESSION
from animelibrary.ai_model import AiOptions
from animelibrary.config import AppPaths
from animelibrary.database import Catalog, connect, initialize
from animelibrary.indexer import Indexer, ScanControl
from animelibrary.tag_store import AI_SOURCE, PIXAI_SOURCE, edit_label, ensure_tag, labels_for, set_review
from animelibrary.tagging import TagSuggestion


class CatalogAdminTests(unittest.TestCase):
    def setUp(self):
        base = AppPaths()
        base.prepare()
        directory = self.enterContext(TemporaryDirectory(dir=base.data, prefix="test-admin-"))
        self.paths = AppPaths(Path(directory))
        self.paths.prepare()
        self.source = self.paths.project_root / "ori"
        self.source.mkdir()
        initialize(self.paths.database)
        for name, color in (("a.png", "red"), ("b.png", "blue"), ("c.png", "green")):
            with Image.new("RGB", (16, 12), color) as image:
                image.save(self.source / name)
        self.originals = {path: path.read_bytes() for path in self.source.iterdir()}
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "source", self.source, self.paths.data)
            Indexer(Catalog(conn), self.paths.data, ScanControl()).run([self.source])
            self.rows = {row["name"]: row for row in conn.execute("SELECT * FROM images")}
            with conn:
                conn.execute("UPDATE images SET image_type='digital_art',image_type_source='manual'")
                for row in self.rows.values():
                    for model, table, confidence in (
                        (AI_SOURCE, "tag_inference", .99), (PIXAI_SOURCE, "pixai_inference", .88),
                    ):
                        label = ensure_tag(conn, "anime", "bleach" if model == AI_SOURCE else "naruto")
                        conn.execute("INSERT INTO image_tags VALUES (?,?,?,?)", (row["id"], label, model, confidence))
                        conn.execute("INSERT INTO tag_provenance VALUES (?,?,?,?,CURRENT_TIMESTAMP)",
                                     (row["id"], label, model, "test"))
                        conn.execute(f"INSERT INTO {table} VALUES (?,?,?,'done',0,NULL)",
                                     (row["id"], row["sha256"], "same-key"))
                conn.execute("INSERT INTO file_operations(id,kind,state) VALUES (1,'move','complete')")
                row = self.rows["a.png"]
                conn.execute("""INSERT INTO file_operation_items(operation_id,image_id,origin,destination,digest,state)
                                VALUES (1,?,?,?,?, 'complete')""",
                             (row["id"], row["path"], str(self.source / "otro.png"), row["sha256"]))
            org.analyze(conn)
            series, = org.search_series(conn, "naruto", exact=True)
            org.assign(conn, (org.page(conn, 0, None)[0][0].entry,), series)
            edit_label(conn, self.rows["b.png"]["id"], "rating", "rating:g")
            set_review(conn, self.rows["b.png"]["id"], self.rows["b.png"]["sha256"], True)
            org.analyze(conn)

    def preview(self, mode):
        with closing(connect(self.paths.database)) as conn:
            return admin.cleanup_counts(conn, mode)

    def assert_originals(self):
        self.assertEqual({path: path.read_bytes() for path in self.source.iterdir()}, self.originals)

    def test_three_cleanup_scopes_preserve_files_and_move_history(self):
        counts = self.preview("wd")
        self.assertEqual(counts["Etiquetas de imágenes"], 3)
        self.assertEqual(counts["Resultados de inferencia"], 3)
        snapshot = admin.cleanup(self.paths, "wd", counts, make_backup=True)
        with closing(connect(snapshot)) as prior:
            self.assertEqual(prior.execute("SELECT count(*) FROM tag_inference").fetchone()[0], 3)
        with closing(connect(self.paths.database)) as conn:
            self.assertFalse(conn.execute("SELECT 1 FROM tag_inference").fetchone())
            self.assertEqual(conn.execute("SELECT count(*) FROM pixai_inference").fetchone()[0], 3)
            self.assertEqual(
                [tuple(row) for row in conn.execute("SELECT DISTINCT source,model_version FROM tag_provenance")],
                [(PIXAI_SOURCE, "test")],
            )
            self.assertIsNotNone(conn.execute("SELECT 1 FROM organization_assignments").fetchone())

        admin.cleanup(self.paths, "automatic", self.preview("automatic"), make_backup=False)
        with closing(connect(self.paths.database)) as conn:
            self.assertFalse(conn.execute("SELECT 1 FROM pixai_inference").fetchone())
            self.assertEqual({row[0] for row in conn.execute("SELECT source FROM image_tags")}, {"manual"})
            self.assertIsNotNone(conn.execute("SELECT 1 FROM tag_reviews").fetchone())
            self.assertIsNotNone(conn.execute("SELECT 1 FROM organization_assignments").fetchone())
            self.assertIsNotNone(conn.execute("SELECT 1 FROM organization_review WHERE approved=1").fetchone())

        admin.cleanup(self.paths, "all", self.preview("all"), make_backup=False)
        with closing(connect(self.paths.database)) as conn:
            for table in ("image_tags", "organization_assignments", "tag_reviews", "classification_actions",
                          "classification_action_items", "organization_review", "hidden_tags"):
                self.assertIsNone(conn.execute(f"SELECT 1 FROM {table}").fetchone(), table)
            self.assertEqual(conn.execute("SELECT count(*) FROM file_operation_items").fetchone()[0], 1)
            self.assertEqual(
                {row["name"]: (row["path"], row["sha256"]) for row in conn.execute("SELECT * FROM images")},
                {name: (row["path"], row["sha256"]) for name, row in self.rows.items()},
            )
            self.assertEqual(storage.configured(conn)[0].path, self.source)
        self.assert_originals()

    def test_manual_undo_does_not_revive_removed_model_proposals(self):
        admin.cleanup(self.paths, "automatic", self.preview("automatic"), make_backup=False)
        with closing(connect(self.paths.database)) as conn:
            assigned_id = conn.execute("SELECT image_id FROM organization_assignments").fetchone()[0]
            self.assertEqual(org.undo_classification(conn), 1)
            proposal = org.proposal_by_id(conn, assigned_id, None)
            self.assertEqual(proposal.state, org.UNKNOWN)
            self.assertFalse(proposal.approved)
            self.assertEqual(proposal.candidates, ())
            self.assertFalse(conn.execute("SELECT 1 FROM pixai_inference").fetchone())
        self.assert_originals()

    def test_failed_cleanup_rolls_back_every_scope_change(self):
        with closing(connect(self.paths.database)) as conn, conn:
            conn.execute("""CREATE TRIGGER fail_cleanup BEFORE DELETE ON pixai_inference
                            BEGIN SELECT RAISE(ABORT,'fallo de prueba'); END""")
        before = self.preview("all")
        with self.assertRaisesRegex(sqlite3.Error, "fallo de prueba"):
            admin.cleanup(self.paths, "all", before, make_backup=False)
        self.assertEqual(self.preview("all"), before)
        self.assert_originals()

    def test_verified_backup_reset_and_restore_with_real_sqlite(self):
        self.paths.save_roots([self.source])
        with closing(connect(self.paths.database)) as conn:
            counts = admin.reset_counts(conn)
            self.assertEqual(counts["Imágenes indexadas"], 3)
            with conn:
                conn.execute("UPDATE file_operation_items SET state='attention'")
            with self.assertRaisesRegex(ValueError, "pendientes"):
                admin.reset_catalog(self.paths, counts)
            with conn:
                conn.execute("UPDATE file_operation_items SET state='complete'")
        self.assertFalse(self.paths.backups.exists())
        snapshot = admin.reset_catalog(self.paths, counts)
        self.assertTrue(snapshot.is_file())
        with closing(connect(self.paths.database)) as conn:
            storage.migrate(conn, self.paths)
            self.assertFalse(storage.configured(conn))
            self.assertFalse(conn.execute("SELECT 1 FROM images").fetchone())
            self.assertFalse(conn.execute("SELECT 1 FROM file_operations").fetchone())
        with redirect_stdout(StringIO()) as report:
            self.assertEqual(restore_from_cli(self.paths, str(snapshot)), 0)
            self.assertIn("Catálogo restaurado y verificado", report.getvalue())
        with closing(connect(self.paths.database)) as conn:
            self.assertEqual(admin.reset_counts(conn), counts)
            self.assertEqual(conn.execute("SELECT id,state FROM file_operations").fetchone()["state"], "complete")
        self.assertEqual(len(list(self.paths.backups.glob("*.sqlite3"))), 2)
        self.assertFalse(self.paths.lock.exists())
        self.assert_originals()

    def test_reset_keeps_catalog_when_atomic_replacement_fails(self):
        with closing(connect(self.paths.database)) as conn:
            counts = admin.reset_counts(conn)
        with patch("animelibrary.catalog_admin.os.replace", side_effect=PermissionError("ocupado")):
            with self.assertRaisesRegex(PermissionError, "ocupado"):
                admin.reset_catalog(self.paths, counts)
        with closing(connect(self.paths.database)) as conn:
            self.assertEqual(admin.reset_counts(conn), counts)
        self.assertEqual(len(list(self.paths.backups.glob("*.sqlite3"))), 1)
        self.assert_originals()

    def test_pixai_reanalysis_limits_scope_and_retains_previous_result_on_error(self):
        attempted = []
        progress = []

        class Model:
            device = "CPU"

            def predict(self, path, _identity):
                attempted.append(path.name)
                if path.name == "b.png":
                    raise ValueError("archivo sintético no procesado")
                return [TagSuggestion("anime", "one_piece", PIXAI_SOURCE, .93)], False

        bundle = SimpleNamespace(source=PIXAI_SOURCE, key=lambda _: "same-key")
        selection = tuple((self.rows[name]["id"], self.rows[name]["sha256"]) for name in ("a.png", "b.png"))
        with closing(connect(self.paths.database)) as conn:
            InferenceJob(
                conn, AiOptions(model=PIXAI_SOURCE), bundle, ScanControl(), progress.append,
                lambda _: None, lambda *_: Model(), selection=selection,
            ).run()
            self.assertEqual(attempted, ["a.png", "b.png"])
            self.assertEqual((progress[-1].status, progress[-1].errors), ("complete", 1))
            self.assertEqual(conn.execute("SELECT model_source FROM tag_sessions").fetchone()[0], SELECTION_SESSION)
            first = labels_for(conn, selection[0][0])
            self.assertTrue(any(label.manual and label.name == "naruto" for label in first))
            self.assertTrue(any(label.name == "one_piece" for label in first))
            self.assertFalse(any(label.name == "bleach" for label in first))
            self.assertEqual(conn.execute(
                """SELECT t.name,x.confidence FROM image_tags x JOIN tag_catalog t ON t.id=x.tag_id
                   WHERE x.image_id=? AND x.source=?""", (selection[0][0], AI_SOURCE),
            ).fetchone()[:], ("bleach", .99))
            for name in ("b.png", "c.png"):
                labels = labels_for(conn, self.rows[name]["id"])
                self.assertTrue(any(label.name == "naruto" for label in labels))
                self.assertFalse(any(label.name == "one_piece" for label in labels))
        self.assert_originals()
