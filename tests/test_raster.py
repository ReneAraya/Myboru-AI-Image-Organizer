import hashlib
import struct
import unittest
import zlib
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image

from animelibrary.config import AppPaths
from animelibrary.image_io import ThumbnailCache, preview
from animelibrary.pixai_worker import prepare_pixels
from animelibrary.raster import RasterDecodeError, RasterLimitError, guard_dimensions


def solid_png(path, width, height):
    """Create a large synthetic raster with one scanline in memory."""
    with path.open("wb") as stream:
        def chunk(kind, data):
            stream.write(struct.pack(">I", len(data)))
            stream.write(kind + data)
            stream.write(struct.pack(">I", zlib.crc32(kind + data)))

        stream.write(b"\x89PNG\r\n\x1a\n")
        chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        encoder = zlib.compressobj(level=1)
        row = b"\0" + b"\x78\x91\xc0" * width
        for _ in range(height):
            if block := encoder.compress(row):
                chunk(b"IDAT", block)
        chunk(b"IDAT", encoder.flush())
        chunk(b"IEND", b"")


class RasterTests(unittest.TestCase):
    def setUp(self):
        base = AppPaths()
        base.prepare()
        directory = self.enterContext(TemporaryDirectory(dir=base.data, prefix="test-raster-"))
        self.root = Path(directory)

    def test_large_png_for_pixai_viewer_and_thumbnail_cache(self):
        path = self.root / "60mp.png"
        solid_png(path, 10000, 6000)
        digest = hashlib.sha256(path.read_bytes()).digest()
        initial_stat = path.stat()
        cache = ThumbnailCache(self.root / "thumbnails")
        target = cache.folder / f"v1-{digest.hex()}.png"

        class Processor:
            size = 1008

            def preprocess(self, image, return_tensors):
                return {"pixel_values": (image.size, return_tensors)}

        with patch("animelibrary.raster._pillow_image", side_effect=AssertionError("Se esperaba decodificación reducida")):
            with path.open("rb") as stream:
                dimensions, tensors = prepare_pixels(stream, initial_stat.st_size, Processor())
            self.assertEqual((dimensions, tensors), ((2016, 1210), "pt"))
            image = preview(path)
            self.assertEqual((image.width(), image.height()), (1800, 1080))
            self.assertEqual(image.pixelColor(100, 100).getRgb(), (120, 145, 192, 255))
            thumbnail = cache.get(path, digest)
            self.assertEqual((thumbnail.width(), thumbnail.height()), (224, 134))

        with patch("animelibrary.image_io.preview", side_effect=AssertionError("Se esperaba la miniatura guardada")):
            persisted = ThumbnailCache(cache.folder).get(path, digest)
            self.assertEqual(persisted.convertToFormat(thumbnail.format()), thumbnail)
        target.write_bytes(b"invalid")
        self.assertEqual(cache.get(path, digest), thumbnail)
        self.assertGreater(target.stat().st_size, 7)
        target.unlink()
        self.assertEqual(cache.get(path, digest), thumbnail)
        self.assertTrue(target.is_file())
        self.assertEqual(hashlib.sha256(path.read_bytes()).digest(), digest)
        self.assertEqual(path.stat().st_mtime_ns, initial_stat.st_mtime_ns)

    def test_portrait_panoramic_and_invalid_inputs(self):
        for source, expected in (((600, 1600), (405, 1080)), ((2500, 250), (1920, 192))):
            with self.subTest(source=source):
                path = self.root / "shape.png"
                with Image.new("RGBA", source, (20, 50, 80, 150)) as image:
                    image.save(path)
                actual = preview(path)
                self.assertEqual((actual.width(), actual.height()), expected)
                self.assertTrue(actual.hasAlphaChannel())

        damaged = self.root / "corrupt.png"
        damaged.write_bytes(b"invalid")
        with self.assertRaises(RasterDecodeError):
            preview(damaged)
        with self.assertRaisesRegex(RasterLimitError, "presupuesto"):
            guard_dimensions(15000, 15000)
