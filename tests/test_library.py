import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from animelibrary.config import AppPaths
from animelibrary.content_rating import Rating, rating_for, set_rating
from animelibrary.database import SCHEMA_VERSION, connect, initialize
from animelibrary.image_types import REAL_LIFE
from animelibrary.library import Query, neighbor, page, suggestions
from animelibrary.tag_store import (
    AI_SOURCE, PIXAI_SOURCE, add_aliases, confirm_label, edit_label, labels_for, needs_review,
    remove_label, resolve_tag, set_review,
)


def legacy_location(conn, role, path):
    from animelibrary import locations as storage
    from animelibrary.files import path_key

    with conn:
        identifier = conn.execute(
            """INSERT INTO locations(role,path,path_key,lower_key,upper_key,status,detail,device,inode)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (role, str(path), path_key(path), *storage._prefix(path), *storage._probe(path)),
        ).lastrowid
        if role == "destination":
            conn.execute("UPDATE organization_settings SET destination=? WHERE singleton=1", (str(path),))
    return identifier


def record(conn, root, name, number, *, width=20, present=1):
    at = root / name
    return conn.execute(
        """INSERT INTO images(path_key,path,name,directory,extension,size,modified_ns,
                              format,width,height,sha256,present,seen_run)
           VALUES (?,?,?,?,'.png',128,?,'PNG',?,10,?,?,1)""",
        (str(at), str(at), name, str(root), number, width, number.to_bytes(32, "little"), present),
    ).lastrowid


class LibraryTests(unittest.TestCase):
    def setUp(self):
        root = AppPaths()
        root.prepare()
        location = self.enterContext(TemporaryDirectory(dir=root.data, prefix="test-library-"))
        self.paths = AppPaths(Path(location))
        self.paths.prepare()

    def catalog(self):
        initialize(self.paths.database)
        conn = self.enterContext(closing(connect(self.paths.database)))
        with conn:
            conn.execute("INSERT INTO scans(roots,status) VALUES('[]','complete')")
        return conn

    def test_migrates_existing_stage_one_without_losing_scan_or_labels(self):
        schema = self.paths.project_root.parent.parent / "animelibrary" / "schema.sql"
        with closing(sqlite3.connect(self.paths.database)) as stage_one, stage_one:
            stage_one.executescript(schema.read_text(encoding="utf-8"))
            stage_one.execute("PRAGMA user_version = 1")
            stage_one.execute("INSERT INTO scans(roots,status) VALUES('[]','complete')")
            image = record(stage_one, self.paths.project_root, "primera.png", 1)
            tag = stage_one.execute("INSERT INTO tags(kind,name) VALUES('visual','Blue_Eyes')").lastrowid
            stage_one.execute("INSERT INTO image_tags VALUES (?,?,'manual',NULL)", (image, tag))
        initialize(self.paths.database)
        initialize(self.paths.database)
        with closing(connect(self.paths.database)) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM scans").fetchone()[0], 1)
            self.assertEqual(page(conn, Query("BLUE_EYES"), 0).rows[0].id, image)
            self.assertEqual(labels_for(conn, image)[0].id, tag)
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_positive_negative_aliases_and_paged_order_use_same_predicate(self):
        conn = self.catalog()
        with conn:
            ids = [record(conn, self.paths.project_root, name, index, width=width, present=present)
                   for index, (name, width, present) in enumerate((
                       ("b.png", 16, 1), ("a.png", 30, 1), ("D.png", 25, 1), ("c.png", 30, 1),
                       ("a-no-azul.png", 60, 1), ("sakura.png", 50, 1), ("z.png", 30, 0),
                   ), 1)]
        for identifier in ids:
            edit_label(conn, identifier, "character", "Naruto_Uzumaki")
        for identifier in [*ids[:4], *ids[5:]]:
            edit_label(conn, identifier, "visual", "Blue_Eyes")
        edit_label(conn, ids[5], "character", "haruno_sakura")
        add_aliases(conn, "visual", "blue_eyes", ("ojos azules",))

        for order, expected in (
            ("name", (ids[1], ids[0], ids[3], ids[2])),
            ("resolution", (ids[3], ids[1], ids[2], ids[0])),
            ("date", (ids[3], ids[2], ids[1], ids[0])),
        ):
            with self.subTest(order=order):
                query = Query("PERSONAJE:NARUTO ojos_azules -sakura_haruno", order)
                first, second = page(conn, query, 0, 2), page(conn, query, 1, 2)
                actual = tuple(x.id for x in (*first.rows, *second.rows))
                self.assertEqual((first.total, second.total, actual), (4, 4, expected))
                self.assertEqual(neighbor(conn, query, first.rows[-1], True), second.rows[0])
                self.assertEqual(neighbor(conn, query, second.rows[0], False), first.rows[-1])
                self.assertIsNone(neighbor(conn, query, second.rows[-1], True))
        self.assertEqual(page(conn, Query(), 0).total, 6)
        self.assertIn("-personaje:naruto_uzumaki", suggestions(conn, "-personaje:NAR"))
        self.assertIn("blue_eyes", suggestions(conn, "Bl"))
        self.assertEqual(page(conn, Query(format="GIF"), 0).total, 0)

    def test_content_filter_reuses_ratings_with_search_and_manual_priority(self):
        conn = self.catalog()
        with conn:
            ids = {
                name: record(conn, self.paths.project_root, f"{name}.png", number)
                for number, name in enumerate("abcdef", 1)
            }
            for name, labels in (
                ("a", (("rating:g", .83),)),
                ("b", (("rating:s", .93), ("rating:e", .73))),
                ("c", (("rating:q", .87), ("rating:g", .87))),
                ("d", (("rating:e", .97),)),
                ("f", (("rating:s", 0),)),
            ):
                for rating_name, confidence in labels:
                    tag_id = resolve_tag(conn, "rating", rating_name)
                    conn.execute("INSERT INTO image_tags VALUES (?,?,?,?)",
                                 (ids[name], tag_id, PIXAI_SOURCE, confidence))
                    conn.execute("INSERT INTO tag_provenance VALUES (?,?,?,'v1.0',NULL)",
                                 (ids[name], tag_id, PIXAI_SOURCE))
            wd_only = resolve_tag(conn, "rating", "rating:g")
            conn.execute("INSERT INTO image_tags VALUES (?,?,?,.91)", (ids["e"], wd_only, AI_SOURCE))
        for name in "abce":
            edit_label(conn, ids[name], "visual", "blue_eyes")
        add_aliases(conn, "visual", "blue_eyes", ("ojos azules",))

        def found(content, text=""):
            return [entry.name for entry in page(conn, Query(text, content=content), 0).rows]

        self.assertEqual(found(""), [f"{name}.png" for name in "abcdef"])
        self.assertEqual(found("sfw"), ["a.png", "b.png"])
        self.assertEqual(found("nsfw"), ["c.png", "d.png"])
        self.assertEqual(found("unclassified"), ["e.png", "f.png"])
        self.assertEqual(found("nsfw", "ojos_azules"), ["c.png"])
        self.assertEqual(found("unclassified", "ojos_azules"), ["e.png"])
        self.assertEqual(rating_for(conn, ids["a"]), Rating("g", PIXAI_SOURCE, .83))
        self.assertEqual(rating_for(conn, ids["b"]).code, "s")
        self.assertEqual(rating_for(conn, ids["c"]).code, "q")
        self.assertIn("rating:g", suggestions(conn, "rating:g"))
        with self.assertRaisesRegex(ValueError, "10 etiquetas"):
            page(conn, Query(" ".join(f"tag{i}" for i in range(11)), content="sfw"), 0)

        query = Query("ojos_azules", content="sfw")
        first = page(conn, query, 0, 1)
        second = page(conn, query, 1, 1)
        self.assertEqual((first.total, second.total), (2, 2))
        self.assertEqual(neighbor(conn, query, first.rows[0], True), second.rows[0])
        self.assertEqual(neighbor(conn, query, second.rows[0], False), first.rows[0])

        digest = first.rows[0].digest
        set_rating(conn, ids["a"], digest, "e")
        self.assertEqual(found("sfw"), ["b.png"])
        self.assertEqual(found("nsfw"), ["a.png", "c.png", "d.png"])
        with closing(connect(self.paths.database)) as reopened:
            self.assertEqual(rating_for(reopened, ids["a"]), Rating("e", "manual", None))
            with self.assertRaisesRegex(ValueError, "cambió"):
                set_rating(reopened, ids["a"], b"x" * 32, "s")
            set_rating(reopened, ids["a"], digest, None)
        self.assertEqual(rating_for(conn, ids["a"]), Rating("g", PIXAI_SOURCE, .83))
        self.assertEqual(found("sfw"), ["a.png", "b.png"])
        self.assertEqual(len(labels_for(conn, ids["a"])), 2)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM tag_provenance").fetchone()[0], 7)

        with conn:
            conn.execute("UPDATE images SET image_type=? WHERE id IN (?,?)", (REAL_LIFE, ids["a"], ids["d"]))
        edit_label(conn, ids["a"], "visual", "rating:legacy")
        self.assertEqual(found("sfw"), ["b.png"])
        self.assertEqual(found("nsfw"), ["c.png"])
        self.assertEqual(found("unclassified"), ["a.png", "d.png", "e.png", "f.png"])
        self.assertIsNone(rating_for(conn, ids["a"]))
        self.assertIsNone(rating_for(conn, ids["d"]))
        self.assertEqual(page(conn, Query(image_types=(REAL_LIFE,)), 0).rows[0].display_labels,
                         ("Vida real", "blue_eyes"))
        archived = {label.name: label for label in labels_for(conn, ids["a"])}
        self.assertEqual(archived["rating:g"].origins[0][:3], (PIXAI_SOURCE, "v1.0", .83))
        self.assertIn("rating:legacy", archived)
        with conn:
            conn.execute("""INSERT INTO pixai_inference
                            SELECT id,sha256,'historial','done',1,NULL FROM images WHERE id IN (?,?)""",
                         (ids["a"], ids["b"]))
        review = Query(review_only=True)
        self.assertEqual([entry.name for entry in page(conn, review, 0).rows], ["b.png"])
        set_review(conn, ids["a"], digest, False)
        self.assertEqual([entry.name for entry in page(conn, review, 0).rows], ["a.png", "b.png"])
        set_rating(conn, ids["a"], digest, "e")
        self.assertEqual(found("nsfw"), ["a.png", "c.png"])
        self.assertEqual(rating_for(conn, ids["a"]), Rating("e", "manual", None))
        set_rating(conn, ids["a"], digest, None)
        self.assertIsNone(rating_for(conn, ids["a"]))

    def test_manual_confirmation_edit_removal_and_uncertainty(self):
        conn = self.catalog()
        with conn:
            image = record(conn, self.paths.project_root, "imagen.png", 1)
            tag = resolve_tag(conn, "visual", "blue_eyes")
            conn.execute("INSERT INTO image_tags VALUES (?,?,?,0.88)", (image, tag, AI_SOURCE))
            conn.execute("INSERT INTO tag_inference VALUES (?,?,?,'done',1,NULL)",
                         (image, (1).to_bytes(32, "little"), "test"))
        self.assertFalse(labels_for(conn, image)[0].manual)
        self.assertTrue(needs_review(conn, image))
        confirm_label(conn, image, tag)
        self.assertTrue(labels_for(conn, image)[0].manual)
        self.assertAlmostEqual(labels_for(conn, image)[0].confidence, 0.88)

        edit_label(conn, image, "visual", "green_eyes", tag)
        self.assertEqual(page(conn, Query("blue_eyes"), 0).total, 0)
        self.assertEqual(page(conn, Query("green_eyes"), 0).total, 1)
        self.assertEqual(page(conn, Query(review_only=True), 0).total, 1)
        set_review(conn, image, (1).to_bytes(32, "little"), True)
        self.assertEqual(page(conn, Query(review_only=True), 0).total, 0)
        remove_label(conn, image, labels_for(conn, image)[0].id)
        conn.close()
        with closing(connect(self.paths.database)) as reopened:
            self.assertEqual(labels_for(reopened, image), [])
            self.assertEqual(page(reopened, Query(), 0).total, 1)


if __name__ == "__main__":
    unittest.main()
