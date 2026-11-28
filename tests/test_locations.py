import json
import os
import shutil
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image

from animelibrary import locations as storage, organization as org
from animelibrary.config import AppPaths, PROJECT_ROOT
from animelibrary.database import SCHEMA_VERSION, Catalog, UPSERT_IMAGE, connect, initialize
from animelibrary.file_ops import FileOperations
from animelibrary.files import path_key, read_image, signature
from animelibrary.indexer import Indexer, ScanControl
from animelibrary.library import Query, category_counts, page
from animelibrary.models import ImageRecord
from animelibrary.tag_store import edit_label, labels_for


class LocationTests(unittest.TestCase):
    def setUp(self):
        base = AppPaths()
        base.prepare()
        directory = self.enterContext(TemporaryDirectory(dir=base.data, prefix="test-locations-"))
        self.paths = AppPaths(Path(directory))
        self.paths.prepare()
        self.source = self.paths.project_root / "origen"
        self.destination = self.paths.project_root / "ordenadas"
        self.source.mkdir()
        self.destination.mkdir()

    @staticmethod
    def photo(path, color):
        path.parent.mkdir(parents=True, exist_ok=True)
        with Image.new("RGB", (13, 11), color) as picture:
            picture.save(path)
        return path

    def connection(self):
        initialize(self.paths.database)
        return self.enterContext(closing(connect(self.paths.database)))

    def test_migrates_v5_without_rewriting_history_and_asks_about_unknown_root(self):
        other = self.paths.project_root / "anterior"
        paths = (
            self.photo(self.source / "a.png", "red"),
            self.photo(self.destination / "b.png", "blue"),
            self.photo(other / "c.png", "green"),
        )
        self.paths.save_roots([self.source])
        legacy_settings = self.paths.settings.read_bytes()
        schemas = ["schema.sql", *(f"schema_v{n}.sql" for n in range(2, 6))]
        with closing(connect(self.paths.database)) as conn:
            conn.executescript("\n".join((PROJECT_ROOT / "animelibrary" / name).read_text(encoding="utf-8")
                                         for name in schemas))
            with conn:
                scan_id = conn.execute(
                    "INSERT INTO scans(roots,status) VALUES (?,'complete')", (json.dumps(list(map(str, (self.source, other)))),),
                ).lastrowid
                conn.execute("PRAGMA user_version=5")
                conn.execute("UPDATE organization_settings SET destination=?", (str(self.destination),))
                for path in paths:
                    record, error = read_image(ImageRecord(path), lambda: None)
                    self.assertIsNone(error)
                    conn.execute(UPSERT_IMAGE, (
                        path_key(path), str(path), path.name, str(path.parent), path.suffix, *signature(record),
                        record.format, record.width, record.height, record.digest, record.header_error, scan_id,
                    ))
                row = conn.execute("SELECT id,sha256 FROM images WHERE name='b.png'").fetchone()
                conn.execute("INSERT INTO pixai_inference VALUES (?,?,?,'done',0,NULL)", (row["id"], row["sha256"], "cached"))
                operation = conn.execute("INSERT INTO file_operations(kind,state) VALUES ('move','complete')").lastrowid
                conn.execute(
                    "INSERT INTO file_operation_items VALUES (?,?,?,?,?,NULL,'complete',NULL)",
                    (operation, row["id"], str(self.source / 'b.png'), str(paths[1]), row["sha256"]),
                )
            edit_label(conn, row["id"], "anime", "naruto")

        conn = self.connection()
        storage.migrate(conn, self.paths)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertEqual({r.role: r.path for r in storage.configured(conn)},
                         {"source": self.source, "destination": self.destination, "pending": other})
        self.assertEqual(category_counts(conn), {"source": 1, "destination": 1, "unassigned": 1})
        self.assertEqual(page(conn, Query("anime:naruto", location="destination"), 0).rows[0].id, row["id"])
        self.assertEqual(conn.execute("SELECT digest FROM pixai_inference").fetchone()[0], row["sha256"])
        logged = conn.execute("SELECT origin,destination,digest FROM file_operation_items").fetchone()
        self.assertEqual(tuple(logged), (str(self.source / "b.png"), str(paths[1]), row["sha256"]))
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        storage.configure(conn, "source", other, self.paths.data)
        self.assertEqual(category_counts(conn)["source"], 2)
        storage.migrate(conn, self.paths)
        self.assertEqual(self.paths.settings.read_bytes(), legacy_settings)

    def test_disconnect_identity_check_relink_preserves_ids_cache_and_real_absence(self):
        file = self.photo(self.source / "a.png", "red")
        lost = self.photo(self.source / "later.png", "green")
        conn = self.connection()
        storage.configure(conn, "source", self.source, self.paths.data)
        storage.configure(conn, "destination", self.destination, self.paths.data)
        Indexer(Catalog(conn), self.paths.data, ScanControl()).run([self.source])
        image = conn.execute("SELECT id,sha256 FROM images WHERE name='a.png'").fetchone()
        edit_label(conn, image["id"], "anime", "naruto")
        with conn:
            conn.execute("INSERT INTO pixai_inference VALUES (?,?,?,'done',0,NULL)", (image["id"], image["sha256"], "cached"))
        with patch("animelibrary.indexer.quick_record", side_effect=PermissionError("Ocupado")):
            Indexer(Catalog(conn), self.paths.data, ScanControl()).run([self.source])
        self.assertEqual(conn.execute("SELECT sha256 FROM images WHERE id=?", (image["id"],)).fetchone()[0], image["sha256"])

        reconnected = self.paths.project_root / "otra letra simulada"
        self.source.rename(reconnected)
        rows, _ = storage.refresh_status(conn)
        source = next(r for r in rows if r.path == self.source)
        self.assertEqual(source.status, "disconnected")
        with self.assertRaisesRegex(ValueError, "otra ruta"):
            storage.configure(conn, "source", reconnected, self.paths.data)
        self.assertEqual(page(conn, Query(location="source"), 0).rows, ())
        self.assertEqual(storage.inventory(conn)[1], 2)
        self.assertEqual(org.page(conn, 0, self.destination)[1], 0)
        service = FileOperations(conn, self.paths.data, (self.source,))
        self.assertFalse(service.plan("recycle", [image["id"]]).eligible)

        self.photo(file, "blue")  # A different directory reuses the old path.
        rows, _ = storage.refresh_status(conn)
        source = next(r for r in rows if r.path == self.source)
        self.assertEqual(source.status, "error")
        self.assertEqual(Indexer(Catalog(conn), self.paths.data, ScanControl()).run([self.source]).status, "incomplete")
        self.assertEqual(category_counts(conn)["source"], 0)
        self.assertEqual(storage.inventory(conn)[1], 2)
        with self.assertRaisesRegex(ValueError, "contenido no coincide"):
            storage.prepare_relink(conn, source, self.source, self.paths.data)
        self.assertEqual(conn.execute("SELECT path FROM images WHERE id=?", (image["id"],)).fetchone()[0], str(file))

        plan = storage.prepare_relink(conn, source, reconnected, self.paths.data)
        self.assertTrue(plan.same_identity)
        storage.apply_relink(conn, plan, self.paths.data)
        self.assertEqual(tuple(conn.execute("SELECT path,sha256,present FROM images WHERE id=?", (image["id"],)).fetchone()),
                         (str(reconnected / file.name), image["sha256"], 1))
        self.assertEqual(labels_for(conn, image["id"])[0].name, "naruto")
        self.assertEqual(conn.execute("SELECT digest FROM pixai_inference").fetchone()[0], image["sha256"])
        self.assertEqual(conn.execute("SELECT old_path FROM location_changes").fetchone()[0], str(self.source))

        clone = self.paths.project_root / "copia verificada"
        shutil.copytree(reconnected, clone)
        source = next(r for r in storage.configured(conn) if r.role == "source")
        plan = storage.prepare_relink(conn, source, clone, self.paths.data)
        self.assertFalse(plan.same_identity)
        storage.apply_relink(conn, plan, self.paths.data)
        (clone / lost.name).unlink()
        status = Indexer(Catalog(conn), self.paths.data, ScanControl()).run([clone])
        self.assertEqual((status.status, status.missing), ("complete", 1))
        self.assertEqual(category_counts(conn)["source"], 1)
        self.assertEqual(conn.execute("SELECT count(*) FROM images").fetchone()[0], 2)

    def test_v6_retired_nested_destination_is_hidden_and_detach_keeps_history(self):
        target = self.source / "destino anterior"
        active = self.photo(self.source / "visible.png", "red")
        archived = self.photo(target / "archivada.png", "blue")
        schemas = ["schema.sql", *(f"schema_v{n}.sql" for n in range(2, 7))]
        with closing(connect(self.paths.database)) as conn:
            conn.executescript("\n".join((PROJECT_ROOT / "animelibrary" / name).read_text(encoding="utf-8")
                                         for name in schemas))
            with conn:
                conn.execute("PRAGMA user_version=6")
                scan = conn.execute("INSERT INTO scans(roots,status) VALUES ('[]','complete')").lastrowid
            from test_library import legacy_location
            legacy_location(conn, "source", self.source)
            old = legacy_location(conn, "destination", target)
            for path in (active, archived):
                record, error = read_image(ImageRecord(path), lambda: None)
                self.assertIsNone(error)
                with conn:
                    conn.execute(UPSERT_IMAGE, (
                        path_key(path), str(path), path.name, str(path.parent), path.suffix, *signature(record),
                        record.format, record.width, record.height, record.digest, record.header_error, scan,
                    ))
            row = conn.execute("SELECT id,sha256 FROM images WHERE path_key=?", (path_key(archived),)).fetchone()
            edit_label(conn, row["id"], "anime", "naruto")
            with conn:
                conn.execute("INSERT INTO pixai_inference VALUES (?,?,?,'done',0,NULL)", (row["id"], row["sha256"], "cached"))
            with conn:
                conn.execute("UPDATE locations SET role='retired' WHERE id=?", (old,))
                conn.execute("UPDATE organization_settings SET destination='' WHERE singleton=1")
                storage._record(conn, old, target, None, "removed")
                storage._reassign(conn, target)
            self.assertEqual(category_counts(conn)["source"], 2)

        conn = self.connection()
        self.assertEqual(category_counts(conn), {"source": 1, "destination": 0, "unassigned": 0})
        self.assertEqual(storage.inventory(conn)[2], 1)
        self.assertEqual([p.entry.path for p in org.page(conn, 0, None)[0]], [active])
        Indexer(Catalog(conn), self.paths.data, ScanControl()).run([self.source])
        self.assertEqual(conn.execute("SELECT present FROM images WHERE id=?", (row["id"],)).fetchone()[0], 1)
        self.assertTrue(archived.is_file())
        storage.restore_history(conn, old, "destination", self.paths.data)
        self.assertEqual(category_counts(conn)["destination"], 1)
        restored = next(item for item in storage.configured(conn) if item.role == "destination")
        storage.retire(conn, restored)
        self.assertEqual(storage.detach_history(conn, restored.id), 1)
        self.assertEqual(page(conn, Query(location="unassigned"), 0).total, 0)
        self.assertEqual(storage.inventory(conn)[3], 1)
        storage.configure(conn, "destination", target, self.paths.data)
        self.assertEqual(category_counts(conn)["destination"], 0)
        Indexer(Catalog(conn), self.paths.data, ScanControl()).run([target])
        self.assertEqual(category_counts(conn)["destination"], 1)
        self.assertEqual(conn.execute("SELECT count(*) FROM images").fetchone()[0], 2)
        self.assertEqual(labels_for(conn, row["id"])[0].name, "naruto")
        self.assertEqual(conn.execute("SELECT digest FROM pixai_inference").fetchone()[0], row["sha256"])
        self.assertTrue(archived.is_file())

    @unittest.skipUnless(os.name == "nt", "Movimiento nativo de Windows")
    def test_group_preview_existing_destination_conflict_and_undo_updates_views(self):
        origin = self.photo(self.source / "a.png", "red")
        placed = self.photo(self.destination / "Naruto" / "a.png", "green")
        conflict = self.photo(self.destination / "Naruto y Boruto" / "a.png", "blue")
        conn = self.connection()
        storage.configure(conn, "source", self.source, self.paths.data)
        storage.configure(conn, "destination", self.destination, self.paths.data)
        Indexer(Catalog(conn), self.paths.data, ScanControl()).run([self.source, self.destination])
        ids = {Path(r["path"]): r["id"] for r in conn.execute("SELECT id,path FROM images")}
        for path, name in ((origin, "boruto"), (placed, "naruto")):
            edit_label(conn, ids[path], "anime", name)
        org.analyze(conn)
        members = [org.search_series(conn, name, exact=True)[0].id for name in ("naruto", "boruto")]
        group = org.save_group(conn, "Naruto y Boruto", members)
        self.assertEqual({s.name for s in org.group_members(conn, group)}, {"Naruto", "Boruto"})
        self.assertTrue(origin.is_file() and placed.is_file())
        self.assertEqual(category_counts(conn), {"source": 1, "destination": 2, "unassigned": 0})
        review, _, _ = org.page(conn, 0, self.destination, location="destination")
        self.assertEqual(next(p for p in review if p.entry.id == ids[placed]).destination.parent, conflict.parent)
        self.assertEqual(org.bulk_approval(conn, self.destination, apply=True), 1)
        ops = FileOperations(conn, self.paths.data, (self.source,))
        plan = ops.plan_organization(org.approved_targets(conn, self.destination, 500), self.destination)
        self.assertEqual([(step.image_id, step.destination.name) for step in plan.steps],
                         [(ids[origin], "a (1).png")])
        self.assertFalse(conflict.samefile(placed))
        result = ops.run(plan, True, lambda: False)
        self.assertTrue(all(row["state"] == "complete" for row in result.rows))
        self.assertTrue(placed.exists())
        group_plan = ops.plan_organization(
            org.group_reorganization_targets(conn, self.destination, group, 500), self.destination,
        )
        self.assertEqual([(step.image_id, step.destination.name) for step in group_plan.steps],
                         [(ids[placed], "a (2).png")])
        self.assertTrue(all(row["state"] == "complete" for row in ops.run(group_plan, True, lambda: False).rows))
        self.assertEqual(category_counts(conn)["destination"], 3)
        self.assertEqual(category_counts(conn)["source"], 0)
        self.assertEqual(labels_for(conn, ids[origin])[0].name, "boruto")
        self.assertEqual(labels_for(conn, ids[placed])[0].name, "naruto")
        org.save_group(conn, "La saga", members, group)
        self.assertFalse((self.destination / "La saga").exists())
        org.remove_group(conn, group)
        self.assertEqual(org.search_series(conn, "boruto", exact=True)[0].folder, "Boruto")
        linked = self.paths.project_root / "origen reconectado"
        self.source.rename(linked)
        source = next(item for item in storage.configured(conn) if item.role == "source")
        rebind = storage.prepare_relink(conn, source, linked, self.paths.data)
        storage.apply_relink(conn, rebind, self.paths.data)
        for _ in range(2):
            undo = ops.run(ops.plan_undo(), True, lambda: False)
            self.assertTrue(all(row["state"] == "complete" for row in undo.rows))
        self.assertTrue((linked / origin.name).is_file() and placed.is_file())
        self.assertIn(str(origin), {row["origin"] for row in result.rows})
        self.assertEqual(category_counts(conn), {"source": 1, "destination": 2, "unassigned": 0})
