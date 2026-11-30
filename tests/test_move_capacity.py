"""Exercise the 2,000-image move boundary on small, real files in the temporary catalog."""
from hashlib import sha256
from io import BytesIO

from PIL import Image

from animelibrary.database import Catalog, UPSERT_IMAGE
from animelibrary.file_ops import MOVEMENT_LIMIT, FileOperations
from animelibrary.files import path_key, quick_record, signature
from test_faces import FaceFixture


class MoveCapacityTests(FaceFixture):
    def test_2000_files_keep_per_item_results_and_a_partial_undo(self):
        conn = self.catalog()
        root = self.source
        scan = Catalog(conn).start((root,))
        with BytesIO() as stream, Image.new("RGB", (2, 2), "navy") as image:
            image.save(stream, "PNG")
            png = stream.getvalue()
        digest = sha256(png).digest()

        def rows():
            for index in range(2000):
                path = root / f"{index:04}.png"
                path.write_bytes(png)
                yield (path_key(path), str(path), path.name, str(root), ".png", *signature(quick_record(path)),
                       "PNG", 2, 2, digest, None, scan)

        with conn:
            conn.executemany(UPSERT_IMAGE, rows())
        ids = tuple(row[0] for row in conn.execute("SELECT id FROM images ORDER BY id"))
        self.assertEqual(len(ids), MOVEMENT_LIMIT)
        service = FileOperations(conn, self.paths.data, (root,))
        with self.assertRaisesRegex(ValueError, "2000"):
            service.plan("move", (*ids, ids[-1]+1), self.destination)
        plan = service.plan("move", ids, self.destination)
        self.assertEqual(plan.eligible, 2000)
        with self.assertRaisesRegex(ValueError, "Confirma"):
            service.run(plan, False, lambda: False)
        obstruction = self.destination / "0000.png"
        obstruction.write_bytes(b"contenido de prueba en conflicto")
        result = service.run(plan, True, lambda: False)
        self.assertEqual(sum(row["state"] == "complete" for row in result.rows), 1999)
        self.assertEqual(result.rows[0]["state"], "failed")
        self.assertEqual((root / "0000.png").read_bytes(), png)
        self.assertEqual(obstruction.read_bytes(), b"contenido de prueba en conflicto")
        self.assertEqual(len(tuple(self.destination.glob("*.png"))), 2000)
        self.assertEqual((self.destination / "1999.png").read_bytes(), png)

        undo = service.plan_undo()
        self.assertEqual(undo.eligible, 1999)
        completed = 0

        def report(index, _):
            nonlocal completed
            completed = index

        restored = service.run(undo, True, lambda: completed >= 1, report)
        self.assertEqual((restored.state, sum(row["state"] == "complete" for row in restored.rows)), ("cancelled", 1))
        self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
