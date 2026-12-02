import struct
import unittest
from contextlib import closing
from dataclasses import replace
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image

from animelibrary import locations as storage
from animelibrary.ai_jobs import InferenceJob, latest_session
from animelibrary.ai_model import AiOptions, Bundle, WdModel, import_bundle, load_bundle, load_options, save_options
from animelibrary.config import AppPaths
from animelibrary.database import Catalog, connect, initialize
from animelibrary.files import quick_record, signature
from animelibrary.image_types import DIGITAL_ART, set_image_type
from animelibrary.indexer import Indexer, ScanControl
from animelibrary.tag_store import AI_SOURCE, PIXAI_SOURCE, edit_label, labels_for, needs_review
from animelibrary.tagging import TagSuggestion
from test_library import record


def _varint(value):
    result = bytearray()
    while value >= 128:
        result.append((value & 127) | 128)
        value >>= 7
    return bytes(result) + bytes([value])


def _field(number, value):
    if isinstance(value, int):
        return _varint(number * 8) + _varint(value)
    if isinstance(value, str):
        value = value.encode("ascii")
    return _varint(number * 8 + 2) + _varint(len(value)) + value


def small_model():
    """ONNX opset 13 fixture that returns the mean of each BGR channel / 255."""
    def tensor(name, dimensions):
        shape = b"".join(_field(1, _field(1, dimension)) for dimension in dimensions)
        return _field(1, name) + _field(2, _field(1, _field(1, 1) + _field(2, shape)))

    axes = _field(1, "axes") + _field(8, 1) + _field(8, 2) + _field(20, 7)
    keepdims = _field(1, "keepdims") + _field(3, 0) + _field(20, 2)
    reduce = (_field(1, "x") + _field(2, "mean") + _field(4, "ReduceMean") +
              _field(5, axes) + _field(5, keepdims))
    multiply = _field(1, "mean") + _field(1, "scale") + _field(2, "y") + _field(4, "Mul")
    scale = _field(2, 1) + _field(8, "scale") + _field(9, struct.pack("<f", 1 / 255))
    graph = (_field(1, reduce) + _field(1, multiply) + _field(2, "Synthetic") +
             _field(5, scale) + _field(11, tensor("x", (1, 16, 16, 3))) +
             _field(12, tensor("y", (1, 3))))
    return _field(1, 8) + _field(7, graph) + _field(8, _field(2, 13))


class AiTests(unittest.TestCase):
    def setUp(self):
        base = AppPaths()
        base.prepare()
        scratch = self.enterContext(TemporaryDirectory(dir=base.data, prefix="test-ai-"))
        self.paths = AppPaths(Path(scratch))
        self.paths.prepare()
        initialize(self.paths.database)
        self.conn = self.enterContext(closing(connect(self.paths.database)))

    def test_job_cancel_resume_cache_and_invalidation_preserve_manual_tags(self):
        with self.conn:
            self.conn.execute("INSERT INTO scans(roots,status) VALUES('[]','complete')")
            ids = [record(self.conn, self.paths.project_root, f"{item}.png", item)
                   for item in range(1, 5)]
            self.conn.execute("UPDATE images SET image_type='digital_art',image_type_source='manual'")
        options = AiOptions(batch=2)
        bundle = Bundle(self.paths.models, "test")
        control = ScanControl()
        calls, status, events = [], [], []

        class FakeModel:
            device = "CPU"

            def __init__(self, *_):
                pass

            def predict(self, path, _):
                calls.append(path.name)
                if len(calls) == 1:
                    control.cancel()
                if path.name == "4.png":
                    raise OSError("Fallo simulado")
                return [TagSuggestion("visual", "blue_eyes", AI_SOURCE, 0.9)], True

        InferenceJob(self.conn, options, bundle, control, status.append, events.append, FakeModel).run()
        self.assertEqual((status[-1].status, status[-1].processed), ("cancelled", 1))
        self.assertEqual(labels_for(self.conn, ids[0])[0].name, "blue_eyes")
        with closing(connect(self.paths.database)) as reopened:
            first = reopened.execute("SELECT image_id,digest,state FROM organization_review").fetchall()
            self.assertEqual([tuple(row) for row in first], [(ids[0], (1).to_bytes(32, "little"), 2)])

        InferenceJob(self.conn, options, bundle, ScanControl(), status.append, events.append, FakeModel).run(True)
        self.assertEqual((status[-1].status, status[-1].processed, status[-1].errors), ("complete", 4, 1))
        self.assertEqual(calls, ["1.png", "2.png", "3.png", "4.png"])
        with closing(connect(self.paths.database)) as reopened:
            self.assertEqual([row[0] for row in reopened.execute(
                "SELECT image_id FROM organization_review ORDER BY image_id")], ids[:3])
            self.assertEqual(reopened.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertTrue(needs_review(self.conn, ids[0]))
        self.assertIn("Fallo simulado", events[-1])

        edit_label(self.conn, ids[0], "anime", "naruto")
        with self.conn:
            self.conn.execute("UPDATE images SET sha256 = ? WHERE id = ?", (b"c" * 32, ids[0]))
        self.assertEqual([label.name for label in labels_for(self.conn, ids[0])], ["naruto"])
        InferenceJob(self.conn, options, bundle, ScanControl(), status.append, events.append, FakeModel).run()
        self.assertEqual(calls[4:], ["1.png", "4.png"])
        self.assertEqual(latest_session(self.conn)["total"], 2)

    def test_pixai_precision_is_saved_per_result_and_resume_keeps_history(self):
        with self.conn:
            self.conn.execute("INSERT INTO scans(roots,status) VALUES('[]','complete')")
            ids = [record(self.conn, self.paths.project_root, f"{item}.png", item) for item in range(1, 4)]
            self.conn.execute("UPDATE images SET image_type='digital_art',image_type_source='manual'")
        reference = AiOptions(model=PIXAI_SOURCE)
        self.assertEqual(load_options(self.paths).pixai_precision, "fp32")
        mixed = replace(reference, pixai_precision="fp16")
        bundle = Bundle(self.paths.models, "test", PIXAI_SOURCE)
        self.assertEqual(bundle.key(reference), bundle.key(mixed))
        control, calls, events, progress = ScanControl(), [], [], []

        class Model:
            device = "CUDA"
            precision_notice = ""

            def __init__(self, _, options):
                self.last_precision = options.pixai_precision

            def predict(self, path, signature):
                calls.append(path.name)
                if len(calls) == 1:
                    control.cancel()
                if path.name == "3.png":
                    self.last_precision = "fp32"
                    self.precision_notice = "Se recuperó en FP32"
                return [TagSuggestion("visual", "blue_eyes", PIXAI_SOURCE, .9)], False

        def run(options, scan, resume=False):
            InferenceJob(self.conn, options, bundle, scan, progress.append, events.append, Model).run(resume)

        run(reference, control)
        self.assertEqual(progress[-1].status, "cancelled")
        first = tuple(self.conn.execute("SELECT * FROM analysis_label_runs").fetchone())
        save_options(self.paths, mixed)
        self.assertEqual(load_options(self.paths), mixed)
        run(load_options(self.paths), ScanControl(), True)
        self.assertEqual(progress[-1].status, "complete")
        self.assertEqual(calls, ["1.png", "2.png", "3.png"])
        history = self.conn.execute("SELECT * FROM analysis_label_runs ORDER BY id").fetchall()
        self.assertEqual(tuple(history[0]), first)
        self.assertEqual([(row["image_id"], row["device"]) for row in history],
                         list(zip(ids, ("CUDA · FP32", "CUDA · FP16 mixto", "CUDA · FP32"))))
        self.assertEqual(events.count("Se recuperó en FP32"), 1)
        run(reference, ScanControl())
        self.assertEqual(calls, ["1.png", "2.png", "3.png"])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM analysis_label_runs").fetchone()[0], 3)

    def test_specialist_reuses_only_verified_exact_copies(self):
        source = self.paths.project_root / "origen"
        source.mkdir()
        paths = {name: source / f"{name}.bmp" for name in ("a", "b", "c")}
        with Image.new("RGB", (12, 12), "blue") as image:
            image.save(paths["a"])
        paths["b"].write_bytes(paths["a"].read_bytes())
        with Image.new("RGB", (12, 12), "red") as image:
            image.save(paths["c"])
        originals = {key: file.read_bytes() for key, file in paths.items()}
        storage.configure(self.conn, "source", source, self.paths.data)
        Indexer(Catalog(self.conn), self.paths.data, ScanControl()).run((source,))
        rows = {row["name"]: row for row in self.conn.execute("SELECT id,name,sha256 FROM images")}
        set_image_type(self.conn, tuple(row["id"] for row in rows.values()), DIGITAL_ART)
        edit_label(self.conn, rows["b.bmp"]["id"], "visual", "manual")
        with self.conn:
            self.conn.execute("UPDATE images SET sha256=? WHERE id=?", (rows["a.bmp"]["sha256"], rows["c.bmp"]["id"]))
        calls, progress, logs = [], [], []

        class Model:
            device = "CPU"

            def __init__(self, *_):
                pass

            def predict(self, path, expected):
                if signature(quick_record(path)) != expected:
                    raise AssertionError("El motor recibió una firma distinta de la indexada")
                calls.append(path.name)
                return [TagSuggestion("visual", "azul", AI_SOURCE, .9)], False

        options = AiOptions(batch=2)
        job = InferenceJob(self.conn, options, Bundle(self.paths.models, "synthetic"),
                           ScanControl(), progress.append, logs.append, Model)
        job.run()
        self.assertEqual(calls, ["a.bmp"])
        self.assertEqual((progress[-1].status, progress[-1].processed, progress[-1].errors), ("complete", 3, 1))
        self.assertEqual(job.duplicate_hits, 1)
        self.assertTrue(any("copias exactas verificadas" in message for message in logs))
        self.assertEqual({label.name for label in labels_for(self.conn, rows["b.bmp"]["id"])}, {"azul", "manual"})
        self.assertFalse(labels_for(self.conn, rows["c.bmp"]["id"]))
        self.assertEqual({key: file.read_bytes() for key, file in paths.items()}, originals)

    @unittest.skipUnless(find_spec("onnxruntime"), "Dependencias opcionales de IA")
    def test_import_and_cpu_runtime_with_a_tiny_local_onnx_fixture(self):
        original = self.paths.project_root / "entradas"
        original.mkdir()
        path = original / "azul.png"
        with Image.new("RGB", (16, 16), "blue") as image:
            image.save(path)
        before = path.read_bytes()
        model_dir = self.paths.project_root / "origen modelo"
        model_dir.mkdir()
        (model_dir / "model.onnx").write_bytes(small_model())
        (model_dir / "selected_tags.csv").write_text(
            "name,category\nblue_eyes,0\nsample_character,4\nwhite_hair,0\n", encoding="utf-8"
        )
        bundle = import_bundle(self.paths, model_dir)
        self.assertEqual(bundle, import_bundle(self.paths, model_dir))
        self.assertEqual(load_bundle(self.paths), bundle)
        options = AiOptions(device="cpu")
        model = WdModel(bundle, options)
        labels, uncertain = model.predict(path, signature(quick_record(path)))
        self.assertFalse(uncertain)
        self.assertEqual(model.device, "CPU")
        self.assertEqual([label.name for label in labels], ["blue_eyes"])

        storage.configure(self.conn, "source", original, self.paths.data)
        Indexer(Catalog(self.conn), self.paths.data, ScanControl()).run([original])
        image_id = self.conn.execute("SELECT id FROM images").fetchone()[0]
        set_image_type(self.conn, (image_id,), DIGITAL_ART)
        InferenceJob(self.conn, options, bundle, ScanControl(), lambda _: None, lambda _: None).run()
        item, = labels_for(self.conn, image_id)
        self.assertFalse(item.manual)
        self.assertAlmostEqual(item.confidence, 1.0)
        self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
