from dataclasses import replace

from animelibrary import threshold_profiles as presets
from animelibrary.ai_model import AiOptions, load_options, save_options
from animelibrary.database import connect
from animelibrary.organization import settings
from contextlib import closing
from test_faces import FaceFixture


class ThresholdProfilesTests(FaceFixture):
    def test_defaults_legacy_switch_and_validation_preserve_precision_and_history(self):
        conn = self.catalog()
        original = replace(AiOptions(), pixai_character=.41, pixai_precision="fp16")
        save_options(self.paths, original)
        with conn:
            conn.execute("UPDATE organization_settings SET confidence=.88,candidate=.60")
        presets.initialize(conn, original)
        legacy = presets.active(conn)
        self.assertEqual(legacy["name"], "Configuración anterior")
        self.assertEqual(load_options(self.paths).pixai_character, .41)
        self.assertEqual(dict(settings(conn))["confidence"], .88)
        self.assertEqual((presets.DEFAULTS["general"], presets.DEFAULTS["character"]), (.35, .85))
        self.assertEqual((presets.DEFAULTS["confidence"], presets.DEFAULTS["candidate"]), (.80, .45))
        new = presets.duplicate(conn, presets.DEFAULT_ID, "Permisivo")
        values = presets.values_for(conn, new)
        for invalid in (values | {"candidate": .9}, values | {"pixai_character": 1}):
            with self.assertRaises(ValueError):
                presets.save(conn, new, invalid)
        with self.assertRaisesRegex(ValueError, "protegido"):
            presets.save(conn, presets.DEFAULT_ID, values)
        with self.assertRaisesRegex(ValueError, "protegido"):
            presets.delete(conn, presets.DEFAULT_ID)
        presets.save(conn, new, values | {"pixai_character": .20, "confidence": .72})
        presets.rename(conn, new, "Prueba")
        self.assertEqual(load_options(self.paths).pixai_character, .20)
        self.assertEqual(load_options(self.paths).pixai_precision, "fp16")
        self.assertEqual(settings(conn)["confidence"], .72)
        with closing(connect(self.paths.database)) as reopened:
            self.assertEqual(presets.active(reopened)["name"], "Prueba")
            presets.delete(reopened, new)
        self.assertEqual(load_options(self.paths).pixai_character, .27)
        self.assertEqual(load_options(self.paths).pixai_precision, "fp16")
        self.assertEqual(settings(conn)["confidence"], .80)
        self.assertEqual(conn.execute("SELECT count(*) FROM analysis_label_runs").fetchone()[0], 0)
