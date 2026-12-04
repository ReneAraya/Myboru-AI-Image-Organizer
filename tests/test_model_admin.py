import hashlib
from io import BytesIO
from unittest.mock import patch

from animelibrary import model_admin as admin
from animelibrary.ai_model import AiOptions, MODEL_FILES, import_bundle, load_bundle
from animelibrary.indexer import ScanCancelled
from animelibrary.model_registry import exclusive_inference
from animelibrary.tag_store import AI_SOURCE, PIXAI_SOURCE
from test_faces import FaceFixture


class Response(BytesIO):
    def __init__(self, data, size=None):
        super().__init__(data)
        self.headers = {"Content-Length": str(len(data) if size is None else size)}


class ModelAdminTests(FaceFixture):
    def test_verify_wd_local_without_network_and_detect_modified_files(self):
        original = self.paths.project_root / "modelo-temporal"
        original.mkdir()
        (original / MODEL_FILES[0]).write_bytes(b"onnx de prueba")
        (original / MODEL_FILES[1]).write_bytes(b"name,category\nprueba,0\n")
        bundle = import_bundle(self.paths, original)
        with patch("animelibrary.model_admin.build_opener", side_effect=AssertionError("Acceso externo")):
            result = admin.verify_installation(self.paths, AI_SOURCE, probe=lambda *_: 'CPU simulada')
            self.assertIn("importación local", result.integrity)
            self.assertEqual(result.folder, bundle.path)
            (bundle.path / MODEL_FILES[0]).write_bytes(b"contenido distinto")
            with self.assertRaises(ValueError):
                admin.verify_installation(self.paths, AI_SOURCE)

    def test_verified_update_cancel_hash_compatibility_and_restore(self):
        self.catalog()
        local = self.paths.project_root / "wd-local"
        local.mkdir()
        local_bytes = b"modelo original"
        (local / MODEL_FILES[0]).write_bytes(local_bytes)
        (local / MODEL_FILES[1]).write_bytes(b"name,category\nantes,0\n")
        original = import_bundle(self.paths, local)
        files = {MODEL_FILES[0]: b"modelo aprobado", MODEL_FILES[1]: b"name,category\ndespues,0\n"}
        sizes = {name: len(data) for name, data in files.items()}
        pinned = {name: (len(data), hashlib.sha256(data).hexdigest()) for name, data in files.items()}
        calls = []

        def transport(name, method):
            calls.append((name, method))
            return Response(b"" if method == "HEAD" else files[name], sizes[name])

        received = []
        cancel = False

        def progress(done, total):
            received.append((done, total))

        def checkpoint():
            if cancel and received:
                raise ScanCancelled()

        with patch.object(admin, "WD_FILES", pinned):
            self.assertEqual(admin.discover_wd(self.paths, transport=transport), sizes)
            self.assertEqual([method for _, method in calls], ["HEAD", "HEAD"])
            cancel = True
            with self.assertRaises(ScanCancelled):
                admin.install_wd(self.paths, sizes, checkpoint, progress, transport=transport, validate=lambda _: None)
            self.assertEqual(load_bundle(self.paths), original)
            self.assertFalse(admin.can_restore_wd(self.paths))
            cancel = False
            with self.assertRaisesRegex(ValueError, "huella"):
                admin.install_wd(self.paths, sizes, checkpoint, progress,
                                 transport=lambda name, _: Response(b"X" * sizes[name]), validate=lambda _: None)
            with self.assertRaisesRegex(ValueError, "incompatible"):
                def incompatible(_):
                    raise ValueError("incompatible")
                admin.install_wd(self.paths, sizes, checkpoint, progress, transport=transport, validate=incompatible)
            self.assertEqual(load_bundle(self.paths), original)
            with exclusive_inference(), self.assertRaisesRegex(RuntimeError, "inferencia activa"):
                admin.install_wd(self.paths, sizes, checkpoint, progress, transport=transport, validate=lambda _: None)
            checked = []
            admin.install_wd(self.paths, sizes, checkpoint, progress, transport=transport, validate=checked.append)
            installed = load_bundle(self.paths)
            self.assertEqual(installed.revision, admin.WD_REVISION)
            self.assertIn(admin.WD_REVISION, installed.key(AiOptions()))
            self.assertEqual(received[-1], (sum(sizes.values()), sum(sizes.values())))
            self.assertEqual((original.path / MODEL_FILES[0]).read_bytes(), local_bytes)
            self.assertTrue(admin.can_restore_wd(self.paths))
            self.assertIsNone(admin.discover_wd(self.paths, transport=lambda *_: self.fail("Ya está instalado")))
            admin.restore_wd(self.paths, checkpoint, validate=checked.append)
            self.assertEqual(load_bundle(self.paths), original)
            self.assertEqual(len(checked), 2)
            self.assertTrue(installed.path.is_dir())

    def test_other_integrated_models_verify_expected_local_assets(self):
        cases = ((PIXAI_SOURCE, "pixai.bin"), (admin.siglip_assets.MODEL_ID, "siglip.bin"),
                 ("yunet", admin.face_models.ASSETS[0][0]), ("sface", admin.face_models.ASSETS[1][0]))
        payload = {}
        for key, name in cases:
            folder = self.paths.models / admin.MODELS[key].folder
            folder.mkdir(parents=True, exist_ok=True)
            data = key.encode()
            (folder / name).write_bytes(data)
            payload.setdefault(folder.name, {})[name] = (len(data), hashlib.sha256(data).hexdigest())
        with patch.object(admin, "model_payload", return_value=payload), patch.object(
            admin.pixai_assets, "load_pixai", return_value=True
        ), patch.object(admin.siglip_assets, "installed_siglip", return_value=True), patch(
            "animelibrary.model_admin.build_opener", side_effect=AssertionError("Acceso externo")
        ):
            for key, _ in cases:
                self.assertEqual(admin.verify_installation(self.paths, key, probe=lambda *_: 'CPU simulada').integrity, "Coincide con el origen verificado")
