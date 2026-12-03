import json
import os
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image

from animelibrary import locations as storage, organization as org, organization_reanalysis as reevaluation
from animelibrary.ai_model import AiOptions, Bundle, save_options
from animelibrary.ai_ui import AiWorker
from animelibrary.config import AppPaths
from animelibrary.database import Catalog, connect, initialize
from animelibrary.file_ops import FileOperations
from animelibrary.files import path_key
from animelibrary.franchise_names import FranchiseSuggestions, resolve_name
from animelibrary.analysis_store import GENERAL_KEY, record_labels
from animelibrary.general_labels import SOURCE as GENERAL_SOURCE
from animelibrary.image_types import DIGITAL_ART, REAL_LIFE, UNCLASSIFIED, set_image_type
from animelibrary.indexer import Indexer, ScanControl
from animelibrary.siglip import ImageTypeDecision
from animelibrary.type_jobs import save_type_result
from animelibrary.tag_store import AI_SOURCE, PIXAI_SOURCE, add_aliases, edit_label, ensure_tag, labels_for, set_review
from animelibrary.tagging import TagSuggestion
from animelibrary.win_actions import rename_unique


class OrganizationTests(unittest.TestCase):
    def setUp(self):
        base = AppPaths()
        directory = self.enterContext(TemporaryDirectory(dir=base.data, prefix="test-organization-"))
        self.paths = AppPaths(Path(directory))
        self.paths.prepare()
        self.source = self.paths.project_root / "imagenes"
        self.source.mkdir()
        self.target = self.paths.project_root / "destino nuevo"
        initialize(self.paths.database)
        self.conn = self.enterContext(closing(connect(self.paths.database)))
        storage.configure(self.conn, "source", self.source, self.paths.data)
        self.files = FileOperations(self.conn, self.paths.data, (self.source,))

    def image(self, folder, name, color):
        path = folder / name
        folder.mkdir(exist_ok=True)
        with Image.new("RGB", (16, 12), color) as image:
            image.save(path)
        return path

    def index(self):
        Indexer(Catalog(self.conn), self.paths.data, ScanControl()).run([self.source])
        return {Path(row["path"]): row for row in self.conn.execute("SELECT * FROM images")}

    def predict(self, row, labels, *, stale=False, uncertain=False, source=PIXAI_SOURCE):
        with self.conn:
            if source == PIXAI_SOURCE:
                self.conn.execute("INSERT INTO pixai_inference VALUES (?,?,?,'done',?,NULL)",
                                  (row["id"], b"stale" if stale else row["sha256"], "synthetic", uncertain))
            for name, score in labels:
                tag = ensure_tag(self.conn, "anime", name)
                self.conn.execute("INSERT INTO image_tags VALUES (?,?,?,?)", (row["id"], tag, source, score))

    def proposals(self):
        return {p.entry.name: p for p in org.page(self.conn, 0, self.target)[0]}

    def test_photo_status_uses_current_general_evidence_and_type_scope(self):
        names = ("identificada", "revision", "pendiente", "arte", "sin-tipo")
        paths = [self.image(self.source, f"{name}.png", (i * 45, 0, 0)) for i, name in enumerate(names)]
        rows = self.index()
        photo, review, unknown, art, ambiguous = (rows[path] for path in paths)
        save_type_result(self.conn, photo, ImageTypeDecision(REAL_LIFE, "photo", {"photo": (-6, -7)}, -6.5, 4),
                         None, "CPU")
        save_type_result(self.conn, ambiguous, ImageTypeDecision(UNCLASSIFIED, "photo", {}, -6, .7, "close_types"),
                         None, "CPU")
        set_image_type(self.conn, (review["id"], unknown["id"]), REAL_LIFE)
        set_review(self.conn, review["id"], review["sha256"], False)
        set_image_type(self.conn, (art["id"],), DIGITAL_ART)
        with self.conn:
            record_labels(self.conn, photo, GENERAL_SOURCE, GENERAL_KEY, "CPU", (), {"paisaje": (-13, -12)})
            record_labels(self.conn, review, GENERAL_SOURCE, GENERAL_KEY, "CPU", (), {"paisaje": (-12, -12)})
            record_labels(self.conn, unknown, GENERAL_SOURCE, "obsoleto", "CPU", ("persona",), {"persona": (-1, -1)})
        edit_label(self.conn, art["id"], "anime", "naruto")
        org.analyze(self.conn)

        photography = {"view_states": True, "image_types": (REAL_LIFE,)}
        for state, name in ((org.IDENTIFIED, "identificada"), (org.REVIEW, "revision"), (org.UNKNOWN, "pendiente")):
            entries, total, _ = org.page(self.conn, 0, self.target, state=state, **photography)
            self.assertEqual(total, 1)
            self.assertEqual(entries[0].entry.name, f"{name}.png")
            self.assertIsNone(entries[0].anime)
            self.assertFalse(entries[0].candidates)
        self.assertEqual(org.view_totals(self.conn, image_types=(REAL_LIFE,)), (3, 1, 1, 1, 0))
        known, count, _ = org.page(self.conn, 0, self.target, state=org.IDENTIFIED,
                                   image_types=(REAL_LIFE, DIGITAL_ART), view_states=True)
        self.assertEqual(count, 2)
        self.assertEqual({p.entry.name for p in known}, {"identificada.png", "arte.png"})
        self.assertEqual(org.selection_in_filter(self.conn, (photo["id"], unknown["id"]), state=org.IDENTIFIED,
                                                 **photography), {photo["id"]})
        set_review(self.conn, review["id"], review["sha256"], True)
        self.assertEqual(org.visual_identification_state(self.conn, review["id"]), org.IDENTIFIED)
        self.assertEqual(org.visual_identification_state(self.conn, ambiguous["id"]), org.REVIEW)
        set_review(self.conn, ambiguous["id"], ambiguous["sha256"], True)
        self.assertEqual(org.visual_identification_state(self.conn, ambiguous["id"]), org.UNKNOWN)
        self.assertEqual(self.conn.execute("SELECT image_type FROM images WHERE id=?", (ambiguous["id"],)).fetchone()[0],
                         UNCLASSIFIED)

    def test_guarded_label_assignment_validates_types_confirmation_and_history(self):
        files = [self.image(self.source, f"{n}.png", (n * 60, 0, 0)) for n in range(3)]
        rows = self.index()
        id0, id1, id2 = (rows[path]["id"] for path in files)
        edit_label(self.conn, id0, "anime", "naruto")
        edit_label(self.conn, id1, "anime", "bleach")
        edit_label(self.conn, id1, "visual", "cabello rosa")
        edit_label(self.conn, id2, "visual", "naruto")
        set_image_type(self.conn, (id2,), REAL_LIFE)
        proposals = self.proposals()
        origin, other, photo = (proposals[f"{n}.png"].entry for n in range(3))
        _, anime_id = origin.anime_labels[0]
        series = org.series_for_image_label(self.conn, origin, anime_id)
        with self.assertRaisesRegex(ValueError, "Vida real"):
            org.label_assignment_conflicts(self.conn, (origin, photo), series)
        with self.assertRaisesRegex(ValueError, "Vida real"):
            org.assign(self.conn, (origin, photo), series)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM organization_assignments").fetchone()[0], 0)
        self.assertEqual(photo.anime_labels, ())
        with self.assertRaisesRegex(ValueError, "ya no está disponible"):
            org.series_for_image_label(self.conn, photo, anime_id)
        entries = (origin, other)
        conflicts = org.label_assignment_conflicts(self.conn, entries, series)
        self.assertEqual({image for image, _ in conflicts}, {id1})
        org.analyze(self.conn)
        with self.conn:
            group = self.conn.execute("INSERT INTO anime_groups(folder,folder_key) VALUES (?,?)",
                                      ("Grupo de prueba", path_key(Path("Grupo de prueba")))).lastrowid
            self.conn.executemany("INSERT INTO anime_group_members VALUES (?,?)",
                                  ((identifier, group) for identifier in (series.id, conflicts[0][1])))
        with self.assertRaisesRegex(ValueError, "confirmaciones cambiaron"):
            org.assign(self.conn, entries, series, label_origin=(origin, anime_id))
        originals = {path: path.read_bytes() for path in files}
        with self.assertRaisesRegex(ValueError, "carpeta"):
            org.assign(self.conn, entries, series, label_origin=(origin, anime_id), reviewed_conflicts=conflicts,
                       expected_folder=series.folder)
        series = org.series_for_image_label(self.conn, origin, anime_id)
        org.assign(self.conn, entries, series, label_origin=(origin, anime_id), reviewed_conflicts=conflicts,
                   expected_folder=series.folder)
        self.assertEqual({label.name for label in labels_for(self.conn, id1)}, {"bleach", "naruto", "cabello_rosa"})
        assigned = self.proposals()["1.png"]
        self.assertEqual((assigned.anime.id, assigned.anime.folder), (series.id, "Grupo de prueba"))
        self.assertIn("naruto", {candidate.key for candidate in self.proposals()["1.png"].candidates})
        self.assertEqual(org.undo_classification(self.conn), 2)
        self.assertEqual({label.name for label in labels_for(self.conn, id1)}, {"bleach", "cabello_rosa"})
        self.assertEqual(self.conn.execute("SELECT count(*) FROM file_operations").fetchone()[0], 0)
        self.assertEqual({path: path.read_bytes() for path in files}, originals)

    def test_stored_predictions_aliases_crossovers_and_confirmed_assignments(self):
        created = [self.image(self.source, f"{n:02d}.png", (n, 0, 0)) for n in range(12)]
        rows = self.index()
        samples = [rows[path] for path in created]
        self.predict(samples[0], (("bleach", .97),))
        edit_label(self.conn, samples[0]["id"], "anime", "naruto")
        self.predict(samples[1], (("naruto", .91), ("naruto_shippuden", .86)))
        self.predict(samples[2], (("naruto", .93), ("bleach", .58)))
        edit_label(self.conn, samples[3]["id"], "character", "naruto_uzumaki")
        self.predict(samples[4], (("naruto", .97),), stale=True)
        self.predict(samples[5], (("naruto", .98),), uncertain=True)
        self.predict(samples[6], (("naruto", .98),))
        edit_label(self.conn, samples[6]["id"], "visual", "crossover")
        self.predict(samples[7], (("frieren", .91), ("sousou_no_frieren", .96)))
        self.predict(samples[8], (("naruto", .61),))
        edit_label(self.conn, samples[9]["id"], "visual", "blue_eyes")
        self.predict(samples[10], (("naruto", .97),), source=AI_SOURCE)
        self.predict(samples[11], (("naruto", .94),))
        original_inference = self.conn.execute("SELECT count(*) FROM pixai_inference").fetchone()[0]

        self.assertEqual(org.analyze(self.conn), (12, 4, 8, 0))
        proposals = self.proposals()
        self.assertEqual(proposals["00.png"].anime.name, "Naruto")
        self.assertEqual(proposals["01.png"].anime.folder, "Naruto")
        self.assertEqual(len(proposals["01.png"].candidates), 1)
        self.assertEqual(len(proposals["02.png"].candidates), 2)
        self.assertEqual(proposals["03.png"].state, org.UNKNOWN)
        self.assertEqual(proposals["04.png"].state, org.UNKNOWN)
        self.assertTrue(proposals["06.png"].crossover)
        self.assertEqual(proposals["07.png"].anime.name, "Sousou no Frieren")
        self.assertEqual(proposals["10.png"].state, org.UNKNOWN)
        self.assertTrue(all(path.exists() for path in created))
        self.assertFalse(self.target.exists())

        frieren, = org.search_series(self.conn, "Frieren", exact=True)
        edited = org.save_series(self.conn, frieren.name, "Frieren: Viaje", ("El viaje de Frieren",), frieren.id)
        self.assertEqual(edited.folder, "Frieren Viaje")
        self.assertEqual(org.search_series(self.conn, "El viaje de Frieren", exact=True), (edited,))
        with self.assertRaisesRegex(ValueError, "pertenece"):
            org.save_series(self.conn, "Otra serie", "frieren viaje" if os.name == "nt" else "Frieren Viaje", ())
        self.assertEqual(org.folder_name("CON."), "_CON")
        with self.assertRaisesRegex(ValueError, "umbral"):
            org.save_settings(self.conn, self.target, .6, .7)

        first, unknown = (proposals[name].entry for name in ("01.png", "09.png"))
        # Exclusion saved by an earlier version of the interface.
        with self.conn:
            self.conn.execute("UPDATE organization_review SET excluded=1 WHERE image_id=?", (first.id,))
        org.assign(self.conn, (unknown,), edited)
        self.assertEqual(org.analyze(self.conn), (12, 5, 7, 1))
        self.assertTrue(self.proposals()["01.png"].excluded)
        self.assertTrue(self.proposals()["09.png"].approved)
        self.assertEqual(self.proposals()["09.png"].destination.parent, self.target / "Frieren Viaje")
        self.assertEqual({label.name for label in labels_for(self.conn, unknown.id)}, {"sousou_no_frieren", "blue_eyes"})
        self.assertEqual(self.conn.execute("SELECT count(*) FROM pixai_inference").fetchone()[0], original_inference)

    def franchise_fixture(self):
        # Same inputs can also be evaluated against the previous proposal SQL.
        samples = {
            "shippuden": ((("naruto", .94), ("naruto_shippuuden", .89)), (), False, False),
            "boruto": ((("naruto", .93), ("boruto_(series)", .82)), (), False, False),
            "dragon-ball": ((("dragon_ball", .94), ("dragon_ball_z", .89), ("dragon_ball_super", .77)), (), False, False),
            "dominant": ((("naruto_(series)", .96),), (("uzumaki_naruto", .93), ("uchiha_sasuke", .91),
                         ("son_goku", .95), ("monkey_d._luffy", .94)), True, False),
            "tie": ((("naruto", .91), ("dragon_ball_z", .90)), (("uzumaki_naruto", .96), ("son_goku", .95)), True, False),
            "related-character": ((("naruto_(classic)", .92), ("boruto:_naruto_next_generations", .83)),
                                  (("uzumaki_boruto", .92),), False, False),
            "unknown-relation": ((("ejemplo", .91), ("ejemplo_returns", .90)), (), False, False),
            "manual": ((("naruto", .96), ("boruto", .82)), (), False, False),
            "organized": ((("dragon_ball_super", .93),), (), False, False),
            "uncertain": ((("naruto_(series)", .97), ("boruto", .86)), (), False, True),
            "isolated": ((("naruto", .99),), (("son_goku", .94), ("monkey_d._luffy", .92)), False, False),
            "approved": ((("boruto_(series)", .94),), (), False, False),
        }
        storage.configure(self.conn, "source", self.source, self.paths.data)
        self.target.mkdir(exist_ok=True)
        storage.configure(self.conn, "destination", self.target, self.paths.data)
        files = {name: self.image(self.target if name == "organized" else self.source, f"{name}.png", (index, 0, 0))
                 for index, name in enumerate(samples)}
        Indexer(Catalog(self.conn), self.paths.data, ScanControl()).run((self.source, self.target))
        rows = {row["name"].removesuffix(".png"): row for row in self.conn.execute("SELECT * FROM images")}
        set_image_type(self.conn, tuple(row["id"] for row in rows.values()), DIGITAL_ART)
        for name, (works, characters, crossover, uncertain) in samples.items():
            row = rows[name]
            self.predict(row, works, uncertain=uncertain)
            with self.conn:
                for character, confidence in characters:
                    tag = ensure_tag(self.conn, "character", character)
                    self.conn.execute("INSERT INTO image_tags VALUES (?,?,?,?)", (row["id"], tag, PIXAI_SOURCE, confidence))
                if crossover:
                    tag = ensure_tag(self.conn, "visual", "crossover")
                    self.conn.execute("INSERT INTO image_tags VALUES (?,?,?,.98)", (row["id"], tag, PIXAI_SOURCE))
        with self.conn:
            corrected = ensure_tag(self.conn, "anime", "dragon_ball")
            manual = rows["manual"]
            self.conn.execute("INSERT INTO image_tags VALUES (?,?,'manual',NULL)", (manual["id"], corrected))
            self.conn.execute("INSERT INTO organization_assignments VALUES (?,?,?)",
                              (manual["id"], manual["sha256"], corrected))
            for name, tag, approved in (("organized", "dragon_ball_z", 0), ("approved", "boruto_(series)", 1)):
                row = rows[name]
                tag_id = ensure_tag(self.conn, "anime", tag)
                self.conn.execute("INSERT INTO organization_review VALUES (?,?,0,?,'[]',0,?,0)",
                                  (row["id"], row["sha256"], tag_id, approved))
        return rows, files

    def test_root_takes_precedence_over_legacy_alias_during_scoped_reevaluation(self):
        # Reproduce an existing v22 catalog where an exact root is also a legacy alias.
        old_schema = (Path(org.__file__).with_name("schema_v19.sql")).read_text(encoding="utf-8")
        old_view = old_schema[old_schema.index("CREATE VIEW"):old_schema.index("CREATE TEMP TABLE")]
        self.conn.executescript("DROP VIEW organization_franchise_map;" + old_view + "PRAGMA user_version=22;")
        scenarios = {
            "root.png": ((("naruto", .99),), False),
            "related.png": ((("naruto", .98), ("naruto_shippuuden", .95)), False),
            "alias.png": ((("alias_franchise_a", .98), ("naruto_shippuuden", .95)), False),
            "ambiguous.png": ((("naruto", .98), ("dragon_ball_super", .96)), False),
            "weak.png": ((("naruto", .45),), False),
            "uncertain.png": ((("naruto", .98),), True),
            "manual.png": ((("naruto", .98),), False),
        }
        paths = {self.image(self.source, name, (i, 6, 0)): name for i, name in enumerate(scenarios)}
        indexed = self.index()
        set_image_type(self.conn, tuple(row["id"] for row in indexed.values()), DIGITAL_ART)
        with self.conn:
            naruto = ensure_tag(self.conn, "anime", "naruto")
            dragon_ball = ensure_tag(self.conn, "anime", "dragon_ball")
            ensure_tag(self.conn, "anime", "alias_franchise_a")
            self.conn.executemany("INSERT INTO anime_aliases VALUES (?,?)",
                                  (("naruto", dragon_ball), ("alias_franchise_a", naruto)))
        ids = {}
        for path, name in paths.items():
            row = indexed[path]
            ids[name] = row["id"]
            works, uncertain = scenarios[name]
            self.predict(row, works, uncertain=uncertain)
            if name == "manual.png":
                edit_label(self.conn, row["id"], "anime", "dragon_ball")
                with self.conn:
                    self.conn.execute("INSERT INTO organization_assignments VALUES (?,?,?)",
                                      (row["id"], row["sha256"], dragon_ball))
        org.analyze(self.conn)
        self.assertEqual(self.proposals()["related.png"].state, org.REVIEW)
        self.assertEqual(self.proposals()["root.png"].anime.id, dragon_ball)
        before = tuple(map(tuple, self.conn.execute("SELECT * FROM image_tags ORDER BY 1,2,3")))
        initialize(self.paths.database)
        run = reevaluation.start(self.conn, reevaluation.preview(self.conn, ()))
        reevaluation.evaluate(self.conn, run, ScanControl(), lambda *_: None)
        proposals = self.proposals()
        for name in ("root.png", "related.png", "alias.png"):
            self.assertEqual((proposals[name].state, proposals[name].anime.id), (org.IDENTIFIED, naruto))
        for name in ("ambiguous.png", "weak.png", "uncertain.png"):
            self.assertEqual(proposals[name].state, org.REVIEW)
        self.assertEqual((proposals["manual.png"].state, proposals["manual.png"].anime.id),
                         (org.IDENTIFIED, dragon_ball))
        self.assertEqual([series.id for series in org.search_series(self.conn, "Naruto", exact=True, tagged=True)], [naruto])
        self.assertEqual(tuple(map(tuple, self.conn.execute("SELECT * FROM image_tags ORDER BY 1,2,3"))), before)
        self.assertIsNone(self.conn.execute("SELECT 1 FROM organization_franchise_links WHERE member_id=franchise_id").fetchone())
        self.assertEqual(reevaluation.undo(self.conn)[1], 0)
        self.assertEqual(self.proposals()["related.png"].state, org.REVIEW)
        self.assertTrue(all(path.exists() for path in paths))

    def test_franchises_reduce_redundant_confirmations_and_preserve_artifacts(self):
        rows, files = self.franchise_fixture()
        original = {name: path.read_bytes() for name, path in files.items()}
        labels = tuple(map(tuple, self.conn.execute("SELECT * FROM image_tags ORDER BY 1,2,3")))
        protected = tuple(map(tuple, self.conn.execute(
            "SELECT * FROM organization_review WHERE image_id IN (?,?) ORDER BY image_id",
            (rows["organized"]["id"], rows["approved"]["id"]),
        )))
        org.analyze(self.conn)
        proposals = self.proposals()
        for name in ("shippuden", "boruto", "dominant", "related-character"):
            proposal = proposals[f"{name}.png"]
            self.assertEqual((proposal.state, proposal.anime.name), (org.IDENTIFIED, "Naruto"))
        for name in ("dragon-ball", "manual"):
            proposal = proposals[f"{name}.png"]
            self.assertEqual((proposal.state, proposal.anime.name), (org.IDENTIFIED, "Dragon Ball"))
        for name in ("tie", "unknown-relation", "uncertain", "isolated"):
            self.assertEqual(proposals[f"{name}.png"].state, org.REVIEW)
        dominant = proposals["dominant.png"]
        self.assertTrue(dominant.crossover)
        self.assertEqual({item.name for item in dominant.candidates}, {"Naruto", "Dragon Ball", "One Piece"})
        self.assertEqual([section.name for section in org.search_series(self.conn, "boruto", exact=True, tagged=True)],
                         ["Naruto"])
        self.assertIn(rows["boruto"]["id"], org.filtered_ids(self.conn, active_tag=dominant.anime.id))
        self.assertEqual(tuple(map(tuple, self.conn.execute("SELECT * FROM image_tags ORDER BY 1,2,3"))), labels)
        self.assertEqual(tuple(map(tuple, self.conn.execute(
            "SELECT * FROM organization_review WHERE image_id IN (?,?) ORDER BY image_id",
            (rows["organized"]["id"], rows["approved"]["id"]),
        ))), protected)
        self.assertEqual({name: path.read_bytes() for name, path in files.items()}, original)
        self.assertEqual(self.conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_franchise_batches_validate_preview_and_undo_atomically(self):
        members = (("anime", "Final Fantasy VII"), ("anime", "final_fantasy_vii"), ("character", "heroe_sintetico"))
        original = tuple(map(tuple, org.franchise_relations(self.conn)))
        self.assertEqual(len(org.update_franchise_relations(self.conn, members, "Final Fantasy", preview=True).added), 2)
        self.assertEqual(tuple(map(tuple, org.franchise_relations(self.conn))), original)
        self.assertFalse(self.conn.execute("SELECT 1 FROM tags WHERE name='heroe_sintetico'").fetchone())
        result = org.update_franchise_relations(self.conn, members, "Final Fantasy")
        self.assertEqual(len(result.added), 2)
        rows = org.franchise_relations(self.conn, "Final Fantasy")
        previous = tuple((r["member_id"], r["franchise_id"]) for r in rows)
        with self.assertRaisesRegex(ValueError, "ya pertenece"):
            org.update_franchise_relations(self.conn, (("anime", "obra_transitoria"), members[0]), "Otra franquicia")
        self.assertFalse(self.conn.execute("SELECT 1 FROM tags WHERE name='obra_transitoria'").fetchone())
        with self.assertRaisesRegex(ValueError, "pertenecer a sí misma|principal"):
            org.update_franchise_relations(self.conn, (("anime", "Naruto"),), "Naruto")
        move = org.update_franchise_relations(self.conn, (members[0], members[2]), "Saga alternativa", previous=previous)
        self.assertEqual((len(move.added), len(move.removed)), (2, 2))
        moved = org.franchise_relations(self.conn, "Saga alternativa")
        self.assertEqual(len(moved), 2)
        result = org.update_franchise_relations(self.conn, previous=tuple((r["member_id"], r["franchise_id"]) for r in moved))
        self.assertEqual(len(result.removed), 2)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM organization_franchise_changes").fetchone()[0], 3)
        self.assertTrue(org.undo_franchise_change(self.conn))
        self.assertEqual(len(org.franchise_relations(self.conn, "Saga alternativa")), 2)
        self.assertTrue(org.undo_franchise_change(self.conn))
        self.assertEqual(tuple(map(tuple, org.franchise_relations(self.conn, "Final Fantasy"))), tuple(map(tuple, rows)))
        self.assertTrue(org.undo_franchise_change(self.conn))
        self.assertEqual(tuple(map(tuple, org.franchise_relations(self.conn))), original)

    def test_franchise_configuration_is_explicit_and_rejects_chains(self):
        org.save_franchise_relation(self.conn, "anime", "Obra local A", "Franquicia local")
        org.save_franchise_relation(self.conn, "character", "Personaje local", "Franquicia local")
        with self.assertRaisesRegex(ValueError, "ya pertenece"):
            org.save_franchise_relation(self.conn, "anime", "Obra local A", "Otra franquicia")
        with self.assertRaisesRegex(ValueError, "principal"):
            org.save_franchise_relation(self.conn, "anime", "Otra obra", "Obra local A")
        with self.assertRaisesRegex(ValueError, "principal"):
            org.save_franchise_relation(self.conn, "anime", "Franquicia local", "Otra franquicia")
        links = org.franchise_relations(self.conn, "franquicia local")
        self.assertEqual(len(links), 2)
        work = next(row for row in links if row["kind"] == "anime")
        org.remove_franchise_relation(self.conn, work["member_id"], work["franchise_id"])
        self.assertEqual(len(org.franchise_relations(self.conn, "franquicia local")), 1)

    def test_global_franchise_persists_across_locations_and_can_be_undone(self):
        other = self.source.parent / "another-source"
        self.image(self.source, "fate-a.png", (0, 0, 1))
        self.image(other, "fate-b.png", (0, 0, 2))
        storage.configure(self.conn, "source", other, self.paths.data, adding_source=True)
        Indexer(Catalog(self.conn), self.paths.data, ScanControl()).run((self.source, other))
        rows = self.conn.execute("SELECT * FROM images ORDER BY id").fetchall()
        for row in rows:
            self.predict(row, (("fate/grand_order", .93), ("fate_(series)", .92)))
        org.analyze(self.conn)
        self.assertEqual({p.state for p in self.proposals().values()}, {org.REVIEW})
        self.assertEqual(org.franchise_relations(self.conn, "fate"), [])
        org.save_franchise_relation(self.conn, "anime", "Fate/Grand Order", "Fate (Series)")
        self.assertEqual({p.state for p in self.proposals().values()}, {org.REVIEW})
        with closing(connect(self.paths.database)) as reopened:
            links = org.franchise_relations(reopened, "fate")
            self.assertEqual({(r["member"], r["franchise"]) for r in links},
                             {("fate/grand_order", "fate_(series)")})
        org.analyze(self.conn)
        self.assertEqual({(p.state, p.anime.name) for p in self.proposals().values()},
                         {(org.IDENTIFIED, "Fate (series)")})
        old = next(link for link in links if link["member"] == "fate/grand_order")
        self.assertFalse(org.save_franchise_relation(self.conn, "anime", old["member"], "Fate (SERIES)"))
        org.save_franchise_relation(self.conn, "anime", old["member"], "Otra saga",
                                    previous=(old["member_id"], old["franchise_id"]))
        edited, = org.franchise_relations(self.conn, "otra saga")
        org.remove_franchise_relation(self.conn, edited["member_id"], edited["franchise_id"])
        self.assertTrue(org.undo_franchise_change(self.conn))
        self.assertEqual(len(org.franchise_relations(self.conn, "otra saga")), 1)
        self.assertTrue(org.undo_franchise_change(self.conn))
        self.assertEqual(len(org.franchise_relations(self.conn, "fate")), 1)

    def test_franchise_names_only_resolve_verified_spellings_and_aliases(self):
        self.assertEqual(resolve_name(self.conn, "anime", "Fate / Grand Order"), "fate/grand_order")
        self.assertEqual(resolve_name(self.conn, "anime", "Pokémon Black and White"), "pokemon_black_and_white")
        self.assertEqual(resolve_name(self.conn, "anime", "Pokémon"), "pokemon")
        self.assertEqual(resolve_name(self.conn, "character", "SON GOKU"), "son_goku")

        add_aliases(self.conn, "anime", "dragon_ball_z", ("DBZ explícito",))
        with self.conn:
            alias_target = ensure_tag(self.conn, "anime", "naruto_shippuuden")
            self.conn.execute("INSERT INTO anime_aliases VALUES (?,?)", ("shippuden_verificado", alias_target))
            # Existing accented custom identifiers take precedence and survive an upgrade.
            ensure_tag(self.conn, "anime", "Pokémon")
        self.assertEqual(resolve_name(self.conn, "anime", "DBZ Explícito"), "dragon_ball_z")
        self.assertEqual(resolve_name(self.conn, "anime", "Shippuden Verificado"), "naruto_shippuuden")
        self.assertEqual(resolve_name(self.conn, "anime", "Pokémon"), "pokémon")
        index = FranchiseSuggestions(self.conn)
        self.assertIn("fate/grand_order", index.find("anime", "FATE-GRAND O"))
        self.assertIn("pokemon_black_and_white", index.find("anime", "POKÉMON / BLACK"))
        self.assertEqual(index.find("anime", "DBZ explícito"), ("dragon_ball_z",))
        self.assertNotIn("son_goku", index.find("anime", "Son Goku"))
        self.assertIn("son_goku", index.find("character", "GOKU"))
        self.assertEqual(resolve_name(self.conn, "anime", "Fate Grand Order"), "fate_grand_order")
        self.assertFalse(org.save_franchise_relation(self.conn, "anime", "DBZ Explícito", "Dragon Ball"))
        self.assertFalse(org.save_franchise_relation(self.conn, "anime", "Shippuden Verificado", "Naruto"))
        with self.assertRaisesRegex(ValueError, "ya pertenece"):
            org.save_franchise_relation(self.conn, "anime", "DBZ Explícito", "Naruto")
        add_aliases(self.conn, "character", "personaje_a", ("alias ambiguo",))
        add_aliases(self.conn, "character", "personaje_b", ("alias ambiguo",))
        with self.assertRaisesRegex(ValueError, "varias etiquetas"):
            resolve_name(self.conn, "character", "Alias ambiguo")

    def test_reevaluation_uses_saved_evidence_and_resumes_exact_scope(self):
        samples = {
            "known": (("naruto", .92),),
            "fate": (("fate/grand_order", .95), ("fate_(series)", .74)),
            "pokemon": (("pokemon", .92), ("pokemon_black_and_white", .74)),
            "overwatch": (("overwatch", .95), ("overwatch_1", .79)),
            "multiple": (("fate/grand_order", .96), ("fate_(series)", .95), ("fate", .8)),
            "crossover": (("fate/grand_order", .94), ("overwatch_1", .93)),
            "unknown": (),
            "out-of-filter": (("overwatch", .95), ("overwatch_1", .79)),
            "organized": (("overwatch", .95), ("overwatch_1", .79)),
        }
        self.target.mkdir()
        storage.configure(self.conn, "destination", self.target, self.paths.data)
        paths = {name: self.image(self.target if name == "organized" else self.source, name + ".png", (n, 0, 0))
                 for n, name in enumerate(samples)}
        Indexer(Catalog(self.conn), self.paths.data, ScanControl()).run((self.source, self.target))
        rows = {name: self.conn.execute("SELECT * FROM images WHERE path=?", (str(path),)).fetchone()
                for name, path in paths.items()}
        set_image_type(self.conn, tuple(row["id"] for row in rows.values()), DIGITAL_ART)
        for name, works in samples.items():
            self.predict(rows[name], works)
            if name != "out-of-filter":
                edit_label(self.conn, rows[name]["id"], "visual", "prueba_franchise")
        org.analyze(self.conn)
        original = tuple(map(tuple, self.conn.execute("SELECT * FROM organization_review ORDER BY image_id")))
        for member, franchise in (("Fate/Grand Order", "Fate"), ("Fate (series)", "Fate"),
                                  ("Pokémon Black and White", "Pokémon"), ("Overwatch 1", "Overwatch")):
            org.save_franchise_relation(self.conn, "anime", member, franchise)
        requested = tuple(row["id"] for row in rows.values())
        scope = reevaluation.preview(self.conn, requested, content_tag="prueba_franchise", view_states=True)
        self.assertEqual(sorted(row[2] for row in scope), [org.IDENTIFIED, *([org.REVIEW] * 5), org.UNKNOWN])
        run = reevaluation.start(self.conn, scope)
        control = ScanControl()
        with patch.object(reevaluation, "BLOCK_SIZE", 3):
            partial = reevaluation.evaluate(self.conn, run, control, lambda done, _: control.cancel() if done == 3 else None)
        self.assertEqual((partial.status, partial.completed, partial.total), ("cancelled", 3, 7))
        self.assertEqual(reevaluation.resumable(self.conn)[0], run)
        with closing(connect(self.paths.database)) as reopened:
            result = reevaluation.evaluate(reopened, run, ScanControl(), lambda *_: None)
        self.assertEqual((result.status, result.learned, result.review, result.unknown), ("complete", 4, 1, 1))
        self.assertGreaterEqual(result.changed, 4)
        before_tail = {row[0]: row for row in original}
        for name in ("out-of-filter", "organized"):
            identifier = rows[name]["id"]
            current = self.conn.execute("SELECT * FROM organization_review WHERE image_id=?", (identifier,)).fetchone()
            self.assertEqual(tuple(current), before_tail[identifier])
        proposals = self.proposals()
        for name, expected in (("fate", "Fate"), ("pokemon", "Pokemon"), ("overwatch", "Overwatch"), ("multiple", "Fate")):
            self.assertEqual((proposals[name + ".png"].state, proposals[name + ".png"].anime.name),
                             (org.IDENTIFIED, expected))
        self.assertEqual(proposals["crossover.png"].state, org.REVIEW)
        self.assertEqual(org.specific_work(self.conn, proposals["fate.png"]), "Fate/grand Order")
        self.assertIsNone(org.specific_work(self.conn, proposals["multiple.png"]))
        self.assertEqual(reevaluation.undo(self.conn), (result.changed, 0))
        self.assertEqual(tuple(map(tuple, self.conn.execute("SELECT * FROM organization_review ORDER BY image_id"))), original)
        self.assertTrue(all(path.is_file() for path in paths.values()))
        self.assertEqual(self.conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_selective_pixai_uses_current_precision_resumes_and_undoes_only_automatic_labels(self):
        paths = [self.image(self.source, f"pixai-{i}.png", (i, 0, 3)) for i in range(3)]
        rows = self.index()
        pending, later, ambiguous = (rows[path] for path in paths)
        set_image_type(self.conn, tuple(row["id"] for row in rows.values()), DIGITAL_ART)
        for row in (pending, later):
            self.predict(row, (("prediccion_debil", .1),))
            edit_label(self.conn, row["id"], "visual", "etiqueta_confirmada")
        self.predict(ambiguous, (("naruto", .91), ("dragon_ball", .91)))
        org.analyze(self.conn)
        original = [reevaluation.pixai_snapshot(self.conn, row["id"]) for row in (pending, later, ambiguous)]
        run = reevaluation.start(self.conn, reevaluation.preview(self.conn, ()))
        reevaluation.evaluate(self.conn, run, ScanControl(), lambda *_: None)
        self.assertEqual(reevaluation.pixai_counts(self.conn, run), (2, 1))
        self.assertEqual(reevaluation.request_pixai(self.conn, run, True, False), 2)
        self.assertEqual(reevaluation.request_pixai(self.conn, run, True, True), 0)
        requested = []
        seen = []
        reports = []
        messages = []
        errors = []
        bundle = Bundle(self.paths.data, "synthetic", PIXAI_SOURCE)

        class Model:
            device = "CUDA"

            def __init__(self, _bundle, options):
                requested.append(options.pixai_precision)
                self.precision = self.last_precision = options.pixai_precision

            def predict(self, path, expected):
                seen.append(path.name)
                return [TagSuggestion("anime", "naruto_shippuuden", PIXAI_SOURCE, .96),
                        TagSuggestion("character", "uzumaki_naruto", PIXAI_SOURCE, .95)], False

        def guarded_report(worker, progress):
            reports.append(progress)
            if progress.processed == 1 and progress.status == "running":
                worker.control.cancel()

        options = AiOptions(model=AI_SOURCE)
        save_options(self.paths, replace(options, pixai_precision="fp16"))
        with patch("animelibrary.ai_ui.installed_bundle", return_value=bundle), patch("animelibrary.ai_ui.open_model", Model):
            worker = AiWorker(self.paths, False, None, organization_run=run)
            worker.progress.connect(lambda progress: guarded_report(worker, progress))
            worker.message.connect(messages.append)
            worker.failed.connect(errors.append)
            worker.run()
            self.assertEqual(reports[-1].status, "cancelled")
            self.assertEqual(reevaluation.pending_pixai(self.conn)[0], run)
            self.assertEqual(len(seen), 1)
            save_options(self.paths, replace(options, pixai_precision="fp32"))
            resumed = AiWorker(self.paths, False, None, organization_run=run)
            resumed.progress.connect(reports.append)
            resumed.message.connect(messages.append)
            resumed.failed.connect(errors.append)
            resumed.run()
        self.assertEqual(errors, [])
        self.assertEqual(requested, ["fp16", "fp32"])
        self.assertEqual(reports[-1].status, "complete")
        self.assertEqual(reports[-1].processed, 2)
        self.assertEqual(seen, ["pixai-0.png", "pixai-1.png"])
        self.assertTrue(any("FP16 mixto 1" in message for message in messages))
        self.assertEqual(reevaluation.pixai_outcome(self.conn, run), (2, 2, 0, 0))
        self.assertIsNone(reevaluation.pending_pixai(self.conn))
        for row in (pending, later):
            self.assertEqual({tag.name for tag in labels_for(self.conn, row["id"])},
                             {"etiqueta_confirmada", "naruto_shippuuden", "uzumaki_naruto"})
        self.assertEqual(reevaluation.pixai_snapshot(self.conn, ambiguous["id"]), original[2])
        self.assertEqual(reevaluation.undo(self.conn), (2, 0))
        self.assertEqual([reevaluation.pixai_snapshot(self.conn, row["id"]) for row in (pending, later, ambiguous)], original)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM analysis_label_runs").fetchone()[0], 4)
        self.assertEqual(self.conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertTrue(all(path.is_file() for path in paths))

    def test_incremental_proposals_keep_decisions_and_rollback_with_labels(self):
        paths = [self.image(self.source, f"{number}.png", (number, 20, 0)) for number in range(5)]
        indexed = self.index()
        active, changed, stale, missing, unrelated = (indexed[path]["id"] for path in paths)
        for identifier in (active, changed, stale, missing, unrelated):
            edit_label(self.conn, identifier, "anime", "naruto")
        org.analyze(self.conn)

        def reviews(conn):
            return {row["image_id"]: tuple(row) for row in conn.execute("SELECT * FROM organization_review")}

        with self.conn:
            self.conn.execute("UPDATE organization_review SET approved=1,excluded=1")
            self.conn.execute("UPDATE images SET present=0 WHERE id=?", (missing,))
        original = reviews(self.conn)
        with self.assertRaisesRegex(RuntimeError, "interrupción de prueba"):
            with self.conn:
                extra = ensure_tag(self.conn, "anime", "bleach")
                self.conn.execute("INSERT INTO image_tags VALUES (?,?,'manual',NULL)", (changed, extra))
                org.rebuild_reviews(self.conn, (changed, missing))
                self.assertNotIn(missing, reviews(self.conn))
                raise RuntimeError("interrupción de prueba")
        with closing(connect(self.paths.database)) as reopened:
            self.assertEqual(reviews(reopened), original)
            self.assertEqual(reopened.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(reopened.execute("PRAGMA foreign_key_check").fetchall(), [])

        edit_label(self.conn, changed, "anime", "bleach")
        with self.conn:
            old = original[stale]
            self.conn.execute("UPDATE images SET sha256=? WHERE id=?", (b"x" * 32, stale))
            self.conn.execute("INSERT OR REPLACE INTO organization_review VALUES (?,?,?,?,?,?,?,?)", old)
            org.rebuild_reviews(self.conn, (active, changed, stale, missing, active))
        with closing(connect(self.paths.database)) as reopened:
            after = reviews(reopened)
            self.assertEqual(after[active], original[active])
            self.assertEqual(after[changed][2], org.REVIEW)
            self.assertEqual(after[changed][-2:], (0, 1))
            self.assertEqual(after[stale][-2:], (0, 0))
            self.assertEqual(after[unrelated], original[unrelated])
            self.assertNotIn(missing, after)
            self.assertEqual(reopened.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual({label.name for label in labels_for(self.conn, changed)}, {"naruto", "bleach"})

    def test_model_precedence_and_crossover_scope(self):
        examples = ("conflicto", "wd", "foto", "manual", "stale")
        paths = [self.image(self.source, f"{name}.png", (n, 20, 0)) for n, name in enumerate(examples)]
        indexed = self.index()
        rows = {name: indexed[path] for name, path in zip(examples, paths)}
        self.predict(rows["conflicto"], (("naruto", .92), ("naruto_shippuden", .88)))
        self.predict(rows["manual"], (("one_piece", .91),))
        self.predict(rows["stale"], (("one_piece", .99),), stale=True)
        edit_label(self.conn, rows["manual"]["id"], "anime", "frieren")
        for name, row in rows.items():
            if name != "foto":
                self.predict(row, (("bleach", .98),), source=AI_SOURCE)
            with self.conn:
                self.conn.execute("INSERT INTO tag_inference VALUES (?,?,?,'done',0,NULL)",
                                  (row["id"], row["sha256"], "wd"))
                for label in ("crossover",) if name in ("conflicto", "foto") else ("people",):
                    tag = ensure_tag(self.conn, "visual", label)
                    self.conn.execute("INSERT INTO image_tags VALUES (?,?,?,?)", (row["id"], tag, AI_SOURCE, .99))
        before = [tuple(row) for row in self.conn.execute("SELECT * FROM image_tags ORDER BY 1,2,3")]
        org.analyze(self.conn)
        results = self.proposals()
        conflict = results["conflicto.png"]
        self.assertEqual(conflict.anime.name, "Naruto")
        self.assertEqual(conflict.state, org.IDENTIFIED)
        self.assertFalse(conflict.crossover)
        self.assertEqual(len(conflict.candidates), 1)
        self.assertEqual(results["wd.png"].anime.name, "Bleach")
        self.assertEqual(results["stale.png"].anime.name, "Bleach")
        self.assertEqual(results["manual.png"].anime.name, "Sousou no Frieren")
        self.assertEqual(results["foto.png"].state, org.UNKNOWN)
        self.assertEqual(results["foto.png"].candidates, ())
        self.assertEqual([tuple(row) for row in self.conn.execute("SELECT * FROM image_tags ORDER BY 1,2,3")], before)

    @unittest.skipUnless(os.name == "nt", "Movimiento nativo de Windows")
    def test_preview_unique_paths_pause_cancel_resume_history_and_undo(self):
        folders = [self.source / f"carpeta-{n}" for n in range(3)]
        paths = [self.image(folder, "repetida.png", color) for folder, color in zip(folders, ("red", "blue", "green"))]
        rows = self.index()
        naruto, = org.search_series(self.conn, "naruto", exact=True)
        for row in rows.values():
            edit_label(self.conn, row["id"], "anime", "naruto")
            edit_label(self.conn, row["id"], "visual", "blue_eyes")
        org.analyze(self.conn)
        self.assertEqual(org.bulk_approval(self.conn, self.target, apply=True), 3)
        plan = self.files.plan_organization(org.approved_targets(self.conn, self.target, 500), self.target)
        self.assertEqual({s.destination.name for s in plan.steps}, {"repetida.png", "repetida (1).png", "repetida (2).png"})
        self.assertEqual(plan.eligible, 3)
        self.assertFalse(self.target.exists())
        with self.assertRaisesRegex(ValueError, "expresamente"):
            self.files.run(plan, False, lambda: False)
        self.assertFalse(self.target.exists())

        control = ScanControl()
        control.pause()
        checkpoints = []

        def release_then_cancel(index, total):
            self.assertEqual(total, 3)
            if index == 1:
                control.cancel()

        def checkpoint():
            def resume():
                checkpoints.append("paused")
                self.assertFalse(self.target.exists())
                control.resume()
            control.checkpoint(resume)

        result = self.files.run(plan, True, lambda: False, release_then_cancel, checkpoint=checkpoint)
        self.assertEqual(checkpoints, ["paused"])
        self.assertEqual(result.state, "cancelled")
        self.assertCountEqual((r["state"] for r in result.rows), ("complete", "planned", "planned"))
        self.assertEqual(len(tuple(p for p in paths if p.exists())), 2)
        resume = self.files.plan_resume(result.operation_id)
        self.assertEqual(resume.eligible, 2)
        completed = self.files.run(resume, True, lambda: False)
        self.assertTrue(all(r["state"] == "complete" for r in completed.rows))
        for path, row in rows.items():
            indexed = self.conn.execute("SELECT * FROM images WHERE id=?", (row["id"],)).fetchone()
            self.assertEqual(indexed["sha256"], row["sha256"])
            self.assertEqual(Path(indexed["path"]).parent, self.target / naruto.folder)
            self.assertEqual({label.name for label in labels_for(self.conn, row["id"])}, {"naruto", "blue_eyes"})
        self.assertEqual(org.page(self.conn, 0, self.target)[1], 0)
        undo = self.files.run(self.files.plan_undo(), True, lambda: False)
        self.assertTrue(all(row["state"] == "complete" for row in undo.rows))
        self.assertTrue(all(path.is_file() and path.parent.is_dir() for path in paths))

    @unittest.skipUnless(os.name == "nt", "Movimiento nativo de Windows")
    def test_interruption_after_verified_cross_volume_copy_recovers_without_deleting(self):
        origin = self.image(self.source, "test.png", "green")
        record = self.index()[origin]
        digest = record["sha256"]
        payload = origin.read_bytes()
        edit_label(self.conn, record["id"], "anime", "naruto")
        org.analyze(self.conn)
        self.assertEqual(org.bulk_approval(self.conn, self.target, apply=True), 1)
        plan = self.files.plan_organization(org.approved_targets(self.conn, self.target, 500), self.target)
        step, = plan.steps
        cross_volume = OSError("Unidad distinta")
        cross_volume.winerror = 17

        def rename(source, destination):
            if source == origin:
                raise cross_volume
            rename_unique(source, destination)

        with patch("animelibrary.file_ops.rename_unique", side_effect=rename), patch.object(
            self.files, "_complete_move", side_effect=KeyboardInterrupt
        ):
            with self.assertRaises(KeyboardInterrupt):
                self.files.run(plan, True, lambda: False)

        self.assertFalse(origin.exists())
        self.assertEqual(step.destination.read_bytes(), payload)
        copy = self.conn.execute("SELECT destination_identity FROM file_move_copies").fetchone()
        self.assertEqual(len(json.loads(copy[0])), 6)
        with patch("animelibrary.file_ops.delete_locked") as delete:
            self.assertEqual(self.files.recover(), {record["id"]})
            self.assertEqual(self.files.recover(), set())
        delete.assert_not_called()
        saved = self.conn.execute("SELECT path,sha256,created_ns,modified_ns FROM images WHERE id=?",
                                  (record["id"],)).fetchone()
        self.assertEqual(tuple(saved), (str(step.destination), digest, record["created_ns"], record["modified_ns"]))
        self.assertEqual(self.conn.execute("SELECT state FROM file_operation_items").fetchone()[0], "complete")

