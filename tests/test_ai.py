import struct
import unittest
from contextlib import closing
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image

from animelibrary import locations as storage
from animelibrary.ai_jobs import InferenceJob, latest_session
from animelibrary.ai_model import AiOptions, Bundle, WdModel, import_bundle, load_bundle
from animelibrary.config import AppPaths
from animelibrary.database import Catalog, connect, initialize
from animelibrary.files import quick_record, signature
from animelibrary.image_types import DIGITAL_ART, set_image_type
from animelibrary.indexer import Indexer, ScanControl
from animelibrary.tag_store import AI_SOURCE, edit_label, labels_for, needs_review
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

        InferenceJob(self.conn, options, bundle, ScanControl(), status.append, events.append, FakeModel).run(True)
        self.assertEqual((status[-1].status, status[-1].processed, status[-1].errors), ("complete", 4, 1))
        self.assertEqual(calls, ["1.png", "2.png", "3.png", "4.png"])
        self.assertTrue(needs_review(self.conn, ids[0]))
        self.assertIn("Fallo simulado", events[-1])

        edit_label(self.conn, ids[0], "anime", "naruto")
        with self.conn:
            self.conn.execute("UPDATE images SET sha256 = ? WHERE id = ?", (b"c" * 32, ids[0]))
        self.assertEqual([label.name for label in labels_for(self.conn, ids[0])], ["naruto"])
        InferenceJob(self.conn, options, bundle, ScanControl(), status.append, events.append, FakeModel).run()
        self.assertEqual(calls[4:], ["1.png", "4.png"])
        self.assertEqual(latest_session(self.conn)["total"], 2)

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
