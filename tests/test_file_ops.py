import json
import os
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from PIL import Image

from animelibrary.config import AppPaths
from animelibrary.database import Catalog, connect, initialize
from animelibrary.file_ops import FileOperations, FileProgress
from animelibrary.indexer import Indexer, ScanControl
from animelibrary.tag_store import AI_SOURCE, edit_label, labels_for, resolve_tag
from animelibrary.win_actions import rename_unique


@unittest.skipUnless(os.name == "nt", "Operaciones de Windows")
class FileOperationTests(unittest.TestCase):
    def setUp(self):
        base = AppPaths()
        base.prepare()
        working = self.enterContext(TemporaryDirectory(dir=base.data, prefix="test-fileops-"))
        self.paths = AppPaths(Path(working))
        self.paths.prepare()
        self.source = self.paths.project_root / "Origen synthetic"
        self.target = self.paths.project_root / "Destino synthetic"
        self.source.mkdir()
        self.target.mkdir()
        initialize(self.paths.database)
        self.conn = self.enterContext(closing(connect(self.paths.database)))
        self.files = FileOperations(self.conn, self.paths.data, (self.source,))

    def image(self, name, color="blue", folder=None):
        path = (folder or self.source) / name
        with Image.new("RGB", (24, 32), color) as frame:
            frame.save(path)
        return path

    def index(self):
        Indexer(Catalog(self.conn), self.paths.data, ScanControl()).run([self.source])
        return {row["name"]: row for row in self.conn.execute("SELECT * FROM images")}

    def rows(self, result):
        return {Path(row["origin"]).name: row for row in result.rows}

    def test_move_conflict_external_confirmation_and_undo_preserve_identity(self):
        original = self.image("a.png")
        self.image("b.png")
        blocking_path = self.image("b.png", "red", self.target)
        blocked_bytes = blocking_path.read_bytes()
        data = original.read_bytes()
        modification = original.stat().st_mtime_ns
        indexed = self.index()
        image_id = indexed["a.png"]["id"]
        digest = indexed["a.png"]["sha256"]
        edit_label(self.conn, image_id, "character", "frieren")
        with self.conn:
            tag = resolve_tag(self.conn, "visual", "blue_eyes")
            self.conn.execute("INSERT INTO image_tags VALUES (?,?,?,0.91)", (image_id, tag, AI_SOURCE))
            self.conn.execute(
                "INSERT INTO tag_provenance VALUES (?,?,?,'v3',CURRENT_TIMESTAMP)",
                (image_id, tag, AI_SOURCE),
            )

        planned = self.files.plan("move", [indexed[name]["id"] for name in ("a.png", "b.png")], self.target)
        self.assertEqual((planned.eligible, planned.outside), (2, True))
        self.assertEqual(planned.steps[1].destination, self.target / "b (1).png")
        with self.assertRaisesRegex(ValueError, "Confirma"):
            self.files.run(planned, False, lambda: False)
        self.assertTrue(original.exists())
        result = self.files.run(planned, True, lambda: False)
        self.assertEqual({name: row["state"] for name, row in self.rows(result).items()},
                         {"a.png": "complete", "b.png": "complete"})
        moved = self.target / "a.png"
        self.assertEqual((moved.read_bytes(), moved.stat().st_mtime_ns), (data, modification))
        self.assertFalse(original.exists())
        self.assertEqual(blocking_path.read_bytes(), blocked_bytes)
        present = self.conn.execute("SELECT * FROM images WHERE id=?", (image_id,)).fetchone()
        self.assertEqual((Path(present["path"]), present["sha256"]), (moved, digest))
        self.assertEqual([label.name for label in labels_for(self.conn, image_id)], ["frieren", "blue_eyes"])
        self.assertEqual(labels_for(self.conn, image_id)[1].confidence, 0.91)

        undo = self.files.plan_undo()
        self.assertEqual((undo.eligible, undo.related_id), (2, result.operation_id))
        reverted = self.files.run(undo, False, lambda: False)
        self.assertEqual(reverted.rows[0]["state"], "complete")
        self.assertEqual(original.read_bytes(), data)
        self.assertFalse(moved.exists())
        self.assertFalse((self.target / "b (1).png").exists())
        self.assertTrue((self.source / "b.png").is_file())
        self.assertEqual(self.conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        with self.assertRaisesRegex(ValueError, "No hay"):
            self.files.plan_undo()

    def test_movement_reports_committed_files_errors_and_cancellation(self):
        names = ("a.png", "b.png", "c.png", "d.png")
        for name in names:
            self.image(name)
        indexed = self.index()
        ids = [indexed[name]["id"] for name in names]
        plan = self.files.plan("move", ids, self.target)
        blocker = self.image("a.png", "gold", self.target)
        contents = blocker.read_bytes()
        reports = []
        result = self.files.run(plan, True, lambda: bool(reports and reports[-1].completed),
                                report_files=reports.append)
        self.assertEqual(reports, [FileProgress(0, 4), FileProgress(0, 4, 1), FileProgress(1, 4, 1)])
        self.assertEqual(result.state, "cancelled")
        self.assertEqual(blocker.read_bytes(), contents)
        self.assertTrue((self.target / "b.png").exists())
        self.assertTrue((self.source / "d.png").exists())
        restored = self.files.run(self.files.plan_undo(), False, lambda: False)
        self.assertEqual(restored.rows[0]["state"], "complete")
        self.assertTrue((self.source / "b.png").exists())

    def test_collision_after_preview_and_cancel_preserve_unprocessed_files(self):
        names = ("a.png", "b.png", "c.png")
        for name in names:
            self.image(name)
        indexed = self.index()
        ids = [indexed[name]["id"] for name in names]
        plan = self.files.plan("move", ids, self.target)
        appeared = self.image("a.png", "gold", self.target)
        saved = appeared.read_bytes()
        cancel = Event()
        result = self.files.run(
            plan, True, cancel.is_set,
            lambda count, _: cancel.set() if count == 2 else None,
        )
        self.assertEqual(result.state, "cancelled")
        self.assertEqual({name: row["state"] for name, row in self.rows(result).items()},
                         {"a.png": "failed", "b.png": "complete", "c.png": "skipped"})
        self.assertEqual(appeared.read_bytes(), saved)
        self.assertTrue((self.source / "a.png").exists())
        self.assertTrue((self.source / "c.png").exists())
        self.assertFalse((self.source / "b.png").exists())

    def test_undo_refuses_new_file_at_the_original_path(self):
        original = self.image("a.png")
        indexed = self.index()
        plan = self.files.plan("move", [indexed["a.png"]["id"]], self.target)
        self.files.run(plan, True, lambda: False)
        replacement = self.image("a.png", "black")
        before = replacement.read_bytes()
        undo = self.files.plan_undo()
        self.assertEqual(undo.eligible, 0)
        self.assertIn("Ya existe", undo.steps[0].problem)
        self.assertEqual(original.read_bytes(), before)
        self.assertTrue((self.target / original.name).is_file())

    def test_recycle_undo_validates_receipt_and_refuses_a_replacement(self):
        original = self.image("papelera-sintetica.png")
        other = self.image("movida.png", "purple")
        indexed = self.index()
        image_id, other_id = indexed[original.name]["id"], indexed[other.name]["id"]
        original_bytes = original.read_bytes()
        older = self.files.run(self.files.plan("move", (other_id,), self.target), True, lambda: False)
        sent = self.files.run(self.files.plan("recycle", (image_id,)), True, lambda: False)
        if sent.rows[0]["state"] != "complete":
            self.skipTest(sent.rows[0]["detail"])
        restore = self.files.plan_undo(include_recycle=True)
        if not restore.eligible:
            self.skipTest(restore.steps[0].problem)
        self.assertTrue(restore.restore)
        self.assertEqual(restore.related_id, sent.operation_id)
        self.assertFalse(original.exists())
        original.write_bytes(b"ocupada por otro archivo temporal")
        refused = self.files.run(restore, True, lambda: False)
        self.assertEqual(refused.rows[0]["state"], "failed")
        self.assertEqual(original.read_bytes(), b"ocupada por otro archivo temporal")
        self.assertFalse(self.conn.execute("SELECT present FROM images WHERE id=?", (image_id,)).fetchone()[0])
        original.unlink()
        restored = self.files.run(self.files.plan_undo(include_recycle=True), True, lambda: False)
        self.assertEqual(restored.rows[0]["state"], "complete", restored.rows[0]["detail"])
        self.assertEqual(original.read_bytes(), original_bytes)
        self.assertTrue(self.conn.execute("SELECT present FROM images WHERE id=?", (image_id,)).fetchone()[0])
        self.assertEqual(self.files.plan_undo(include_recycle=True).related_id, older.operation_id)

    def test_recycle_error_keeps_image_and_catalog_available(self):
        original = self.image("a.png")
        indexed = self.index()
        image_id = indexed["a.png"]["id"]
        plan = self.files.plan("recycle", [image_id])
        with patch("animelibrary.file_ops.recycle", side_effect=OSError("Papelera desactivada")) as sent:
            result = self.files.run(plan, False, lambda: False)
        sent.assert_called_once_with(original)
        self.assertTrue(original.exists())
        self.assertEqual(result.rows[0]["state"], "failed")
        self.assertEqual(self.conn.execute("SELECT present FROM images WHERE id=?", (image_id,)).fetchone()[0], 1)

    def test_recycle_uncertain_outcome_keeps_catalog_and_reports_attention(self):
        original = self.image("a.png")
        image_id = self.index()["a.png"]["id"]
        plan = self.files.plan("recycle", [image_id])

        def unconfirmed(path):
            path.rename(self.target / path.name)
            raise OSError("Windows no confirmó el resultado")

        with patch("animelibrary.file_ops.recycle", side_effect=unconfirmed):
            result = self.files.run(plan, False, lambda: False)
        self.assertEqual(result.rows[0]["state"], "attention")
        self.assertEqual(self.conn.execute("SELECT present FROM images WHERE id=?", (image_id,)).fetchone()[0], 1)

    def test_cross_volume_fallback_keeps_both_files_if_removing_the_source_fails(self):
        original = self.image("a.png")
        payload = original.read_bytes()
        indexed = self.index()
        plan = self.files.plan("move", [indexed["a.png"]["id"]], self.target)
        cross_volume = OSError("Otra unidad")
        cross_volume.winerror = 17
        def rename(source, destination):
            if source == original:
                raise cross_volume
            rename_unique(source, destination)

        with patch("animelibrary.file_ops.rename_unique", side_effect=rename), patch(
            "animelibrary.file_ops.delete_locked", side_effect=OSError("Origen bloqueado")
        ), patch("animelibrary.file_ops.recycle") as recycle:
            result = self.files.run(plan, True, lambda: False)
        recycle.assert_not_called()
        self.assertEqual(result.rows[0]["state"], "failed")
        self.assertIn("ambos se conservaron", result.rows[0]["detail"])
        self.assertEqual(original.read_bytes(), payload)
        self.assertEqual((self.target / "a.png").read_bytes(), payload)

    def test_restart_reconciles_a_verified_move_from_a_working_journal(self):
        original = self.image("a.png")
        indexed = self.index()
        step, = self.files.plan("move", [indexed["a.png"]["id"]], self.target).steps
        with self.conn:
            operation = self.conn.execute(
                "INSERT INTO file_operations(kind,state) VALUES ('move','running')"
            ).lastrowid
            self.conn.execute(
                "INSERT INTO file_operation_items VALUES (?,?,?,?,?,?,'working',NULL)",
                (operation, step.image_id, str(step.origin), str(step.destination),
                 step.digest, json.dumps(step.identity)),
            )
        rename_unique(original, step.destination)
        self.assertEqual(self.files.recover(), {step.image_id})
        self.assertEqual(self.files.recover(), set())
        self.assertEqual(self.conn.execute(
            "SELECT path, sha256 FROM images WHERE id=?", (step.image_id,)
        ).fetchone()["path"], str(step.destination))
        self.assertEqual(self.conn.execute(
            "SELECT state FROM file_operation_items WHERE operation_id=?", (operation,)
        ).fetchone()[0], "complete")


if __name__ == "__main__":
    unittest.main()
