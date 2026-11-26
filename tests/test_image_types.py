import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image

from animelibrary import catalog_admin, database
from animelibrary import locations as storage
from animelibrary.config import AppPaths
from animelibrary.database import SCHEMA_VERSION, Catalog, connect, initialize
from animelibrary.image_types import DIGITAL_ART, REAL_LIFE, UNCLASSIFIED, set_image_type
from animelibrary.indexer import Indexer, ScanControl
from animelibrary.tag_store import AI_SOURCE, PIXAI_SOURCE, edit_label, ensure_tag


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
            storage.configure(conn, "destination", self.source, self.paths.data)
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
                self.assertEqual([tuple(row) for row in conn.execute(f"SELECT * FROM {table}")], rows, table)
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
