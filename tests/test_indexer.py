import hashlib
import os
import sqlite3
import stat
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image

from animelibrary.config import AppPaths, PROJECT_ROOT
from animelibrary.database import Catalog, collection_stats, connect, initialize
from animelibrary.files import native_path, path_key, read_image
from animelibrary.indexer import Indexer, ScanControl


def make_image(path: Path, image_format: str = "PNG", color="salmon", **options) -> bytes:
    with Image.new("RGB", (32, 25), color) as image:
        image.save(path, format=image_format, **options)
    return path.read_bytes()


class IndexerTests(unittest.TestCase):
    def setUp(self):
        data = AppPaths()
        data.prepare()
        self.temp = self.enterContext(TemporaryDirectory(dir=data.data, prefix="test-"))
        self.paths = AppPaths(Path(self.temp))
        self.paths.prepare()
        self.root = self.paths.project_root / "imágenes de prueba"
        self.root.mkdir()
        self.other = self.paths.project_root / "otra carpeta"
        self.other.mkdir()
        initialize(self.paths.database)
        self.conn = self.enterContext(closing(connect(self.paths.database)))
        self.catalog = Catalog(self.conn)

    def scan(self, *roots: Path, control=None, report=None, resume_id=None):
        indexer = Indexer(self.catalog, self.paths.data, control or ScanControl(), report)
        return indexer.run(roots or (self.root,), resume_id=resume_id)

    def image_row(self, path: Path):
        return self.conn.execute(
            "SELECT * FROM images WHERE path_key = ?", (path_key(path),)
        ).fetchone()

    def test_formats_duplicates_and_originals_read_only(self):
        nested = self.root / "subcarpeta"
        nested.mkdir()
        images = [
            (self.root / "uno.jpg", "JPEG", {}),
            (self.root / "dos.jpeg", "JPEG", {"quality": 33}),
            (self.root / "tres.png", "PNG", {}),
            (nested / "cuatro.webp", "WEBP", {}),
            (nested / "cinco.webp", "WEBP", {"lossless": True}),
            (nested / "seis.gif", "GIF", {}),
            (nested / "siete.bmp", "BMP", {}),
            (nested / "ocho.tiff", "TIFF", {}),
            (nested / "nueve.avif", "AVIF", {}),
        ]
        for path, format_name, options in images:
            make_image(path, format_name, **options)

        with Image.new("RGB", (32, 25), "green") as frame:
            with Image.new("RGB", (32, 25), "blue") as second:
                animated = nested / "animado.webp"
                frame.save(animated, save_all=True, append_images=[second], duration=40)
                images.append((animated, "WEBP", {}))

        original = images[2][0]
        duplicate = nested / "copia.PNG"
        duplicate.write_bytes(original.read_bytes())
        original.chmod(stat.S_IREAD)
        (nested / "ignorado.txt").write_bytes(original.read_bytes())

        def snapshot(path):
            digest = hashlib.sha256(path.read_bytes()).digest()
            info = path.stat()
            created = getattr(info, "st_birthtime_ns", info.st_ctime_ns if os.name == "nt" else None)
            return digest, info.st_size, info.st_mtime_ns, created, info.st_mode

        originals = [path for path, *_ in images] + [duplicate]
        before = {path: snapshot(path) for path in originals}
        result = self.scan(nested, self.root, self.root)
        self.assertEqual(
            (result.status, result.found, result.indexed, result.duplicates, result.errors),
            ("complete", 11, 11, 1, 0),
        )
        self.assertEqual(result.roots, (self.root,))

        for path, format_name, _ in images:
            with self.subTest(path=path):
                row = self.image_row(path)
                self.assertEqual((row["name"], row["directory"]), (path.name, str(path.parent)))
                self.assertEqual((row["format"], row["width"], row["height"]), (format_name, 32, 25))
                self.assertEqual((row["sha256"], row["size"], row["modified_ns"]), before[path][:3])
                self.assertEqual(row["created_ns"], before[path][3])
        self.assertEqual({path: snapshot(path) for path in originals}, before)
        self.assertEqual(
            {path.relative_to(self.root) for path in self.root.rglob("*") if path.is_file()},
            {path.relative_to(self.root) for path in originals} | {Path("subcarpeta/ignorado.txt")},
        )
        totals = collection_stats(self.conn)
        self.assertEqual((totals.available, totals.duplicate_groups, totals.duplicates), (11, 1, 1))
        self.assertEqual(totals.duplicate_bytes, original.stat().st_size)

    def test_incremental_add_modify_reappear_and_disappear_only_in_scope(self):
        stable = self.root / "estable.png"
        changed = self.root / "cambiar.png"
        gone = self.root / "quitar.png"
        elsewhere = self.other / "fuera.png"
        for path in (stable, changed, gone, elsewhere):
            make_image(path)
        self.scan(self.root, self.other)
        old_digest = self.image_row(changed)["sha256"]
        gone.unlink()
        elsewhere.unlink()

        fresh = self.root / "nueva.png"
        make_image(changed, color="midnightblue")
        make_image(fresh, color="orange")
        with patch("animelibrary.indexer.read_image", wraps=read_image) as reader:
            result = self.scan()
        self.assertEqual((result.status, result.found, result.missing), ("complete", 3, 1))
        self.assertCountEqual([call.args[0].path for call in reader.call_args_list], [changed, fresh])
        self.assertNotEqual(old_digest, self.image_row(changed)["sha256"])
        self.assertEqual(self.image_row(gone)["present"], 0)
        self.assertEqual(self.image_row(elsewhere)["present"], 1)

        make_image(gone)
        result = self.scan()
        self.assertEqual((result.found, result.missing, self.image_row(gone)["present"]), (4, 0, 1))

    def test_cancel_keeps_absence_unconfirmed_and_resume_does_not_double_count(self):
        gone = self.root / "borrar solo en la prueba.png"
        make_image(gone)
        self.scan()
        gone.unlink()
        for i in range(4):
            make_image(self.root / f"copia {i}.png")

        control = ScanControl()
        reads = 0

        def cancel_during_hash(record, checkpoint, **kwargs):
            nonlocal reads
            reads += 1
            if reads == 2:
                control.cancel()
            return read_image(record, checkpoint, **kwargs)

        with patch("animelibrary.indexer.read_image", side_effect=cancel_during_hash):
            result = self.scan(control=control)
        self.assertEqual((result.status, result.found, result.missing), ("cancelled", 1, 0))
        self.assertEqual(self.image_row(gone)["present"], 1)
        resumed = self.scan(resume_id=result.id)
        self.assertEqual(
            (resumed.status, resumed.found, resumed.indexed, resumed.duplicates, resumed.missing),
            ("complete", 4, 4, 3, 1),
        )
        self.assertEqual(self.image_row(gone)["present"], 0)

    def test_process_interruption_recovers_a_committed_batch(self):
        for i in range(4):
            make_image(self.root / f"copia {i}.png")
        code = """
import os, sys
from pathlib import Path
from animelibrary.database import Catalog, connect
from animelibrary.indexer import Indexer, ScanControl

class ExitDuringScan(Indexer):
    def _queue_record(self, record, previous, **result):
        super()._queue_record(record, previous, **result)
        self._flush()
        os._exit(73)

database, data, root = map(Path, sys.argv[1:])
ExitDuringScan(Catalog(connect(database)), data, ScanControl()).run([root])
"""
        process = subprocess.run(
            [sys.executable, "-B", "-c", code, str(self.paths.database), str(self.paths.data),
             str(self.root)],
            cwd=PROJECT_ROOT, timeout=30, capture_output=True,
        )
        self.assertEqual(process.returncode, 73, process.stderr)
        self.assertEqual((self.catalog.latest().status, self.catalog.latest().found), ("running", 1))
        self.catalog.recover_interrupted()
        interrupted = self.catalog.latest()
        self.assertEqual(interrupted.status, "interrupted")
        resumed = self.scan(resume_id=interrupted.id)
        self.assertEqual((resumed.status, resumed.found, resumed.duplicates), ("complete", 4, 3))
        self.assertEqual(self.conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_inaccessible_directory_blocks_missing_and_other_folders_continue(self):
        problem = self.root / "inaccesible"
        problem.mkdir()
        gone = self.root / "borrar solo en la prueba.png"
        make_image(gone)
        self.scan()
        gone.unlink()

        added = self.other / "otra.png"
        make_image(added)
        scandir = os.scandir

        def deny_one(path):
            if os.fspath(path) == native_path(problem):
                raise PermissionError("acceso simulado")
            return scandir(path)

        with patch("animelibrary.indexer.os.scandir", side_effect=deny_one):
            result = self.scan(self.root, self.other)
        self.assertEqual((result.status, result.missing, result.errors), ("incomplete", 0, 1))
        self.assertEqual(self.image_row(added)["present"], 1)
        self.assertEqual(self.image_row(gone)["present"], 1)
        resumed = self.scan(resume_id=result.id)
        self.assertEqual((resumed.status, resumed.missing), ("complete", 1))

    def test_missing_root_does_not_stop_other_root(self):
        fresh = self.other / "nueva.png"
        make_image(fresh)
        result = self.scan(self.root / "ausente", self.other)
        self.assertEqual(
            (result.status, result.found, result.missing, result.errors), ("incomplete", 1, 0, 1)
        )
        self.assertEqual(self.image_row(fresh)["present"], 1)
        (self.root / "ausente").mkdir()
        resumed = self.scan(resume_id=result.id)
        self.assertEqual((resumed.status, resumed.found), ("complete", 1))

    def test_data_and_directory_links_are_excluded(self):
        external_image = self.other / "fuera.png"
        make_image(external_image)
        internal_image = self.paths.data / "interno.png"
        make_image(internal_image)
        link = self.root / "enlace"
        if os.name == "nt":
            result = subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(self.other)],
                capture_output=True, timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.addCleanup(os.rmdir, link)
        else:
            link.symlink_to(self.other, target_is_directory=True)

        results = self.scan()
        self.assertEqual((results.status, results.found), ("complete", 0))
        linked_only = self.scan(link)
        self.assertEqual((linked_only.status, linked_only.found), ("incomplete", 0))
        all_local = self.scan(self.paths.project_root)
        self.assertEqual((all_local.status, all_local.found), ("complete", 1))
        self.assertIsNone(self.image_row(internal_image))
        self.assertIsNone(self.image_row(link / external_image.name))

    def test_corrupt_headers_are_logged_and_cached(self):
        corrupt = self.root / "roto.png"
        corrupt.write_bytes(b"not an image")
        valid = self.root / "normal.png"
        make_image(valid)

        result = self.scan()
        self.assertEqual((result.status, result.found, result.indexed, result.errors),
                         ("complete", 2, 2, 1))
        self.assertEqual(self.catalog.recent_errors(result.id, 0)[0]["kind"], "Cabecera")
        self.assertIsNone(self.image_row(corrupt)["width"])
        self.assertEqual(self.image_row(corrupt)["sha256"], hashlib.sha256(b"not an image").digest())

        with patch("animelibrary.indexer.read_image", side_effect=AssertionError("lectura repetida")):
            repeated = self.scan()
        self.assertEqual((repeated.status, repeated.errors), ("complete", 1))

    def test_change_with_preserved_size_and_last_write_time(self):
        path = self.root / "imagen.bmp"
        original = make_image(path, "BMP", "red")
        self.scan()
        times = path.stat()
        new = make_image(path, "BMP", "blue")
        os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))
        self.assertEqual(len(original), len(new))
        self.assertEqual(path.stat().st_mtime_ns, times.st_mtime_ns)

        self.scan()
        self.assertEqual(self.image_row(path)["sha256"], hashlib.sha256(new).digest())

    def test_cancel_during_reconciliation_rolls_back_missing_updates(self):
        gone = self.root / "desaparecer.png"
        make_image(gone)
        self.scan()
        gone.unlink()

        class CancelAtCommit(ScanControl):
            def check_cancel(self):
                self.cancel()
                super().check_cancel()

        result = self.scan(control=CancelAtCommit())
        self.assertEqual((result.status, result.missing), ("cancelled", 0))
        self.assertEqual(self.image_row(gone)["present"], 1)
        resumed = self.scan(resume_id=result.id)
        self.assertEqual((resumed.status, resumed.missing), ("complete", 1))

    def test_large_files_use_bounded_header_reads_and_keep_hashes(self):
        from animelibrary.headers import HEADER_BUDGET

        padding = bytes(HEADER_BUDGET + 100)
        webp = self.root / "grande.webp"
        avif = self.root / "grande.avif"
        for path, file_format in ((webp, "WEBP"), (avif, "AVIF")):
            make_image(path, file_format)
            with path.open("ab") as stream:
                stream.write(padding)
        result = self.scan()
        self.assertEqual((result.found, result.indexed, result.errors), (2, 2, 1))
        self.assertEqual(self.image_row(webp)["width"], 32)
        self.assertIsNone(self.image_row(avif)["width"])
        self.assertIn("4 MiB", self.image_row(avif)["header_error"])
        self.assertEqual(self.image_row(avif)["sha256"], hashlib.sha256(avif.read_bytes()).digest())

    @unittest.skipUnless(os.name == "nt", "Rutas extendidas de Windows")
    def test_indexes_long_windows_paths_under_a_selected_parent(self):
        first = self.root / ("carpeta-" + "a" * 125)
        second = first / ("subcarpeta-" + "b" * 95)
        path = second / "imagen.png"
        self.assertGreater(len(str(path)), 260)
        os.mkdir(native_path(first))
        self.addCleanup(os.rmdir, native_path(first))
        os.mkdir(native_path(second))
        self.addCleanup(os.rmdir, native_path(second))
        with open(native_path(path), "wb") as stream, Image.new("RGB", (10, 12)) as source:
            source.save(stream, "PNG")
        self.addCleanup(os.unlink, native_path(path))
        result = self.scan()
        self.assertEqual((result.status, result.indexed, result.errors), ("complete", 1, 0))
        self.assertEqual(self.image_row(path)["height"], 12)

    def test_tags_schema_keeps_image_identity_after_changes(self):
        path = self.root / "imagen.png"
        make_image(path)
        self.scan()
        image_id = self.image_row(path)["id"]
        with self.conn:
            tag = self.conn.execute("INSERT INTO tags (kind,name) VALUES ('anime','Prueba')")
            self.conn.execute("INSERT INTO image_tags VALUES (?,?,'manual',NULL)",
                              (image_id, tag.lastrowid))
        make_image(path, color="yellow")
        self.scan()
        self.assertEqual(self.image_row(path)["id"], image_id)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM image_tags").fetchone()[0], 1)
        with self.assertRaises(sqlite3.IntegrityError), self.conn:
            self.conn.execute("INSERT INTO tags(kind,name) VALUES ('otro','inválido')")


if __name__ == "__main__":
    unittest.main()
