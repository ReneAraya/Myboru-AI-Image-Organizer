"""Exercise a movement above the former boundary on small, real files in the temporary catalog."""
from hashlib import sha256
from io import BytesIO

from PIL import Image

from animelibrary.database import Catalog, UPSERT_IMAGE
from animelibrary.file_ops import FileOperations
from animelibrary.files import path_key, quick_record, signature
from test_faces import FaceFixture


class MoveCapacityTests(FaceFixture):
    def test_2001_files_keep_per_item_results_and_a_partial_undo(self):
        conn = self.catalog()
        root = self.source
        scan = Catalog(conn).start((root,))
        with BytesIO() as stream, Image.new("RGB", (2, 2), "navy") as image:
            image.save(stream, "PNG")
            png = stream.getvalue()
        digest = sha256(png).digest()

        def rows():
            for index in range(2001):
                path = root / f"{index:04}.png"
                path.write_bytes(png)
                yield (path_key(path), str(path), path.name, str(root), ".png", *signature(quick_record(path)),
                       "PNG", 2, 2, digest, None, scan)

        with conn:
            conn.executemany(UPSERT_IMAGE, rows())
        ids = tuple(row[0] for row in conn.execute("SELECT id FROM images ORDER BY id"))
        self.assertEqual(len(ids), 2001)
        service = FileOperations(conn, self.paths.data, (root,))
        plan = service.plan("move", ids, self.destination)
        self.assertEqual(plan.eligible, 2001)
        with self.assertRaisesRegex(ValueError, "Confirma"):
            service.run(plan, False, lambda: False)
        obstruction = self.destination / "0000.png"
        obstruction.write_bytes(b"contenido de prueba en conflicto")
        partial = service.run(plan, True, lambda: (self.destination / "0010.png").exists())
        self.assertEqual(partial.state, "cancelled")
        self.assertEqual(sum(row["state"] == "planned" for row in partial.rows), 1990)
        resume = service.plan_resume(partial.operation_id)
        result = service.run(resume, True, lambda: False)
        self.assertEqual(result.operation_id, partial.operation_id)
        self.assertEqual(sum(row["state"] == "complete" for row in result.rows), 2000)
        self.assertEqual(result.rows[0]["state"], "failed")
        self.assertEqual((root / "0000.png").read_bytes(), png)
        self.assertEqual(obstruction.read_bytes(), b"contenido de prueba en conflicto")
        self.assertEqual(len(tuple(self.destination.glob("*.png"))), 2001)
        self.assertEqual((self.destination / "1999.png").read_bytes(), png)

        undo = service.plan_undo()
        self.assertEqual(undo.eligible, 2000)
        completed = 0

        def report(index, _):
            nonlocal completed
            completed = index

        restored = service.run(undo, True, lambda: completed >= 1, report)
        self.assertEqual((restored.state, sum(row["state"] == "complete" for row in restored.rows)), ("cancelled", 1))
        self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
