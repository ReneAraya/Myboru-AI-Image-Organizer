import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image

from animelibrary import catalog_admin, database
from animelibrary import locations as storage
from animelibrary.config import AppPaths
from animelibrary.database import SCHEMA_VERSION, Catalog, connect, initialize
from animelibrary.image_types import DIGITAL_ART, REAL_LIFE, UNCLASSIFIED, set_image_type, undo_type_change
from animelibrary.indexer import Indexer, ScanControl
from animelibrary.library import Query, ordered_count, page
from animelibrary.tag_store import AI_SOURCE, PIXAI_SOURCE, edit_label, ensure_tag
from test_library import legacy_location, record


class ImageTypeTests(unittest.TestCase):
    def setUp(self):
        base = AppPaths()
        base.prepare()
        directory = self.enterContext(TemporaryDirectory(dir=base.data, prefix="test-image-types-"))
        self.paths = AppPaths(Path(directory))
        self.paths.prepare()
        self.source = self.paths.project_root / "origen"
        self.source.mkdir()

    def photos(self, names):
        for index, name in enumerate(names):
            with Image.new("RGB", (14, 10), (index * 25, 0, 0)) as image:
                image.save(self.source / name)
        return {path.name: path.read_bytes() for path in self.source.iterdir()}

    def legacy_fixture(self):
        schemas = Path(database.__file__).parent
        names = ("asignada.png", "solo-pixai.png", "contradice.png", "solo-manual.png", "solo-wd.png")
        originals = self.photos(names)
        with closing(connect(self.paths.database)) as conn:
            scripts = ("schema.sql", *(f"schema_v{version}.sql" for version in range(2, 9)))
            conn.executescript("\n".join((schemas / script).read_text(encoding="utf-8") for script in scripts))
            conn.execute("PRAGMA user_version=8")
            legacy_location(conn, "destination", self.source)
            Indexer(Catalog(conn), self.paths.data, ScanControl()).run([self.source])
            rows = {row["name"]: row for row in conn.execute("SELECT * FROM images")}
            for name in ("asignada.png", "contradice.png", "solo-manual.png"):
                edit_label(conn, rows[name]["id"], "anime", "naruto")
            with conn:
                naruto, bleach = (ensure_tag(conn, "anime", name) for name in ("naruto", "bleach"))
                for name in ("asignada.png", "contradice.png", "solo-manual.png"):
                    row = rows[name]
                    conn.execute("INSERT INTO organization_assignments VALUES (?,?,?)",
                                 (row["id"], row["sha256"], naruto))
                for name, tag in (("asignada.png", naruto), ("solo-pixai.png", naruto), ("contradice.png", bleach)):
                    row = rows[name]
                    conn.execute("INSERT INTO pixai_inference VALUES (?,?,?,'done',0,NULL)",
                                 (row["id"], row["sha256"], "v8-sintético"))
                    conn.execute("INSERT INTO image_tags VALUES (?,?,?,?)", (row["id"], tag, PIXAI_SOURCE, .96))
                    conn.execute("INSERT INTO tag_provenance VALUES (?,?,?,?,CURRENT_TIMESTAMP)",
                                 (row["id"], tag, PIXAI_SOURCE, "test"))
                row = rows["solo-wd.png"]
                conn.execute("INSERT INTO tag_inference VALUES (?,?,?,'done',0,NULL)",
                             (row["id"], row["sha256"], "v8-sintético"))
                conn.execute("INSERT INTO image_tags VALUES (?,?,?,?)", (row["id"], naruto, AI_SOURCE, .99))
            protected = {
                name: [tuple(row) for row in conn.execute(f"SELECT * FROM {name}")]
                for name in ("image_tags", "tag_provenance", "pixai_inference", "tag_inference",
                             "organization_assignments", "locations", "file_operations")
            }
        return originals, protected

    def assert_legacy_data(self, originals, protected):
        with closing(connect(self.paths.database)) as conn:
            migrated = {row[0]: (row[1], row[2]) for row in conn.execute(
                "SELECT name,image_type,image_type_source FROM images",
            )}
            self.assertEqual(migrated, {
                name: (DIGITAL_ART, "legacy_corroborated") if name == "asignada.png" else (UNCLASSIFIED, None)
                for name in originals
            })
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            for table, rows in protected.items():
                actual = [tuple(row) for row in conn.execute(f"SELECT * FROM {table}")]
                expected = [(*row, DIGITAL_ART) for row in rows] if table == "locations" else rows
                self.assertEqual(actual, expected, table)
        self.assertEqual({path.name: path.read_bytes() for path in self.source.iterdir()}, originals)

    def test_v8_migration_requires_corroborated_explicit_assignment(self):
        originals, protected = self.legacy_fixture()
        initialize(self.paths.database)
        self.assert_legacy_data(originals, protected)

    def test_restore_v8_backup_upgrades_only_the_replacement(self):
        originals, protected = self.legacy_fixture()
        backup = catalog_admin.backup_catalog(self.paths)
        initialize(self.paths.database)
        with closing(connect(self.paths.database)) as conn:
            image_id = conn.execute("SELECT id FROM images WHERE name='asignada.png'").fetchone()[0]
            set_image_type(conn, (image_id,), REAL_LIFE)
        self.assertIsNotNone(catalog_admin.restore_catalog(self.paths, backup))
        with closing(connect(backup)) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 8)
        self.assert_legacy_data(originals, protected)

    def test_v10_recovers_confirmed_moves_and_keeps_other_history_visible(self):
        schemas = Path(database.__file__).parent
        with closing(connect(self.paths.database)) as conn:
            scripts = ("schema.sql", *(f"schema_v{version}.sql" for version in range(2, 11)))
            conn.executescript("\n".join((schemas / script).read_text(encoding="utf-8") for script in scripts))
            conn.execute("PRAGMA user_version=10")
            legacy_location(conn, "destination", self.source)
            with conn:
                conn.execute("INSERT INTO scans(roots,status) VALUES('[]','complete')")
                historical = [record(conn, self.source, f"anime-{number:03}.png", number)
                              for number in range(1, 241)]
                pending, manual_photo, manual_pending, siglip_review, stale, no_move = (
                    record(conn, self.source, name, number)
                    for number, name in enumerate(("only-path.png", "photo.png", "manual-pending.png",
                                                   "siglip-review.png", "changed.png", "not-moved.png"), 241)
                )
                conn.execute("UPDATE images SET location_id=(SELECT id FROM locations WHERE role='destination')")
                assigned = [*historical, manual_photo, manual_pending, siglip_review, stale, no_move]
                tag = ensure_tag(conn, "anime", "naruto")
                conn.executemany("INSERT INTO image_tags VALUES (?,?,'manual',NULL)",
                                 ((image, tag) for image in assigned))
                conn.executemany("INSERT INTO organization_assignments SELECT id,sha256,? FROM images WHERE id=?",
                                 ((tag, image) for image in assigned))
                operation = conn.execute("INSERT INTO file_operations(kind,state) VALUES('move','complete')").lastrowid
                conn.execute("INSERT INTO organization_jobs VALUES (?,?)", (operation, str(self.source)))
                conn.executemany(
                    """INSERT INTO file_operation_items(operation_id,image_id,origin,destination,digest,state)
                       SELECT ?,id,'old',path,sha256,'complete' FROM images WHERE id=?""",
                    ((operation, image) for image in [pending, *assigned[:-1]]),
                )
                conn.execute("UPDATE file_operation_items SET digest=? WHERE image_id=?", (b"z" * 32, stale))
                conn.execute("""INSERT INTO image_type_predictions
                    (image_id,digest,model,revision,method,image_type,device,status)
                    SELECT id,sha256,'siglip','test','test','unclassified','CPU','review' FROM images WHERE id=?""",
                    (siglip_review,))
            with conn:
                conn.executemany("UPDATE images SET image_type=?,image_type_source='manual' WHERE id=?",
                                 ((REAL_LIFE, manual_photo), (UNCLASSIFIED, manual_pending)))

        initialize(self.paths.database)
        with closing(connect(self.paths.database)) as conn:
            self.assertEqual(ordered_count(conn, (DIGITAL_ART,)), len(historical))
            self.assertEqual(ordered_count(conn, (REAL_LIFE,)), 1)
            self.assertEqual(ordered_count(conn), 246)
            art = Query(location="destination", image_types=(DIGITAL_ART,))
            self.assertEqual(page(conn, art, 3).total, len(historical))
            self.assertEqual(len(page(conn, art, 3).rows), 24)
            review = page(conn, Query(location="destination", image_types=(UNCLASSIFIED,)), 0)
            self.assertEqual({entry.id for entry in review.rows}, {pending, manual_pending, siglip_review, stale, no_move})
            self.assertEqual(conn.execute("SELECT count(*) FROM image_tags").fetchone()[0], len(assigned))
            self.assertEqual(conn.execute("SELECT count(*) FROM pixai_inference").fetchone()[0], 0)

    def test_manual_type_batch_records_every_image_and_undo_is_atomic(self):
        initialize(self.paths.database)
        originals = self.photos(("a.png", "b.png"))
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "source", self.source, self.paths.data)
            Indexer(Catalog(conn), self.paths.data, ScanControl()).run([self.source])
            ids = tuple(row[0] for row in conn.execute("SELECT id FROM images ORDER BY id"))
            set_image_type(conn, ids[:1], DIGITAL_ART)
            edit_label(conn, ids[0], "visual", "prueba")
            before_tags = list(map(tuple, conn.execute("SELECT * FROM image_tags")))
            with self.assertRaisesRegex(ValueError, "Cambió la disponibilidad"):
                set_image_type(conn, (*ids, 999), REAL_LIFE, record=True)
            self.assertIsNone(conn.execute("SELECT id FROM manual_type_batches").fetchone())
            self.assertEqual(set_image_type(conn, ids, REAL_LIFE, record=True), 2)
            changes = conn.execute("SELECT * FROM manual_type_changes ORDER BY image_id").fetchall()
            self.assertEqual([row["image_id"] for row in changes], list(ids))
            self.assertEqual([row["before_source"] for row in changes], ["manual", None])
            self.assertEqual(len({row["batch_id"] for row in changes}), 1)
            with conn:
                conn.execute("UPDATE images SET present=0 WHERE id=?", (ids[1],))
            with self.assertRaisesRegex(ValueError, "No se revirtió"):
                undo_type_change(conn)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM images WHERE image_type='real_life'").fetchone()[0], 2)
            with conn:
                conn.execute("UPDATE images SET present=1 WHERE id=?", (ids[1],))
        with closing(connect(self.paths.database)) as conn:
            self.assertEqual(undo_type_change(conn), 2)
            self.assertEqual(list(map(tuple, conn.execute(
                "SELECT image_type,image_type_source FROM images ORDER BY id"
            ))), [(DIGITAL_ART, "manual"), (UNCLASSIFIED, None)])
            self.assertEqual(list(map(tuple, conn.execute("SELECT * FROM image_tags"))), before_tags)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM manual_type_changes WHERE undone_at IS NOT NULL")
                             .fetchone()[0], 2)
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual({path.name: path.read_bytes() for path in self.source.iterdir()}, originals)

    def test_type_change_is_manual_and_atomic_for_an_unavailable_selection(self):
        initialize(self.paths.database)
        originals = self.photos(("a.png", "b.png"))
        with closing(connect(self.paths.database)) as conn:
            storage.configure(conn, "destination", self.source, self.paths.data)
            Indexer(Catalog(conn), self.paths.data, ScanControl()).run([self.source])
            ids = tuple(row[0] for row in conn.execute("SELECT id FROM images ORDER BY id"))
            self.assertEqual(
                [tuple(row) for row in conn.execute("SELECT image_type,image_type_source FROM images")],
                [(UNCLASSIFIED, None), (UNCLASSIFIED, None)],
            )
            with self.assertRaisesRegex(ValueError, "Cambió la disponibilidad"):
                set_image_type(conn, (*ids, 999), REAL_LIFE)
            self.assertEqual(conn.execute("SELECT count(*) FROM images WHERE image_type_source IS NOT NULL")
                             .fetchone()[0], 0)
            self.assertEqual(set_image_type(conn, ids, REAL_LIFE), 2)
            self.assertEqual(set_image_type(conn, ids[:1], UNCLASSIFIED), 1)
            self.assertEqual(
                [tuple(row) for row in conn.execute("SELECT image_type,image_type_source FROM images ORDER BY id")],
                [(UNCLASSIFIED, "manual"), (REAL_LIFE, "manual")],
            )
        self.assertEqual({path.name: path.read_bytes() for path in self.source.iterdir()}, originals)
