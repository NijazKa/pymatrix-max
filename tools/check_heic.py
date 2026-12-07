"""Offline HEIC conversion regressions using synthetic, non-personal images."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PIL import Image
from pymax import File, Photo
import pillow_heif

from mautrix_max.media_convert import convert_to_jpeg
from mautrix_max.max_client import MaxClientWrapper

FIXTURES = Path(__file__).resolve().parent / "heic_fixtures"


def assert_color(test, actual, expected, tolerance=20):
    test.assertTrue(all(abs(a - b) <= tolerance for a, b in zip(actual, expected)),
                    (actual, expected))


class ImageChecks(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.output = Path(self.directory.name) / "out.jpg"

    def test_grid_thumbnail_and_second_primary_use_complete_image(self):
        source = FIXTURES / "grid-primary.heic"
        container = pillow_heif.open_heif(source)
        self.assertEqual(container.primary_index, 1)
        self.assertEqual(container[0].size, (96, 64))
        self.assertEqual(container.info["tiling"]["num_columns"], 4)
        self.assertEqual(container.info["tiling"]["num_rows"], 3)
        self.assertTrue(container.info["thumbnails"])
        metadata = convert_to_jpeg(source, self.output)
        self.assertEqual((metadata["width"], metadata["height"]), (1024, 768))
        self.assertEqual(metadata["primary_index"], 1)
        with Image.open(self.output) as result:
            self.assertEqual(result.format, "JPEG")
            self.assertEqual(result.size, (1024, 768))
            self.assertEqual(result.mode, "RGB")
            for point, expected in [((128,128),(255,0,0)), ((896,128),(0,255,0)),
                                    ((128,640),(0,0,255)), ((896,640),(255,255,0))]:
                assert_color(self, result.getpixel(point), expected)

    def test_rotation_applied_once(self):
        convert_to_jpeg(FIXTURES / "rotated.heic", self.output)
        with Image.open(self.output) as result:
            self.assertEqual(result.size, (96, 192))
            self.assertIn(result.getexif().get(274), (None, 1))
            assert_color(self, result.getpixel((48, 24)), (255,0,0))
            assert_color(self, result.getpixel((48,168)), (0,0,255))

    def test_alpha_composited_on_white(self):
        convert_to_jpeg(FIXTURES / "alpha.heic", self.output)
        with Image.open(self.output) as result:
            self.assertEqual(result.mode, "RGB")
            assert_color(self, result.getpixel((16,48)), (255,255,255))
            assert_color(self, result.getpixel((112,48)), (255,0,0))

    def test_tagged_rgb_profile_is_preserved_as_srgb(self):
        convert_to_jpeg(FIXTURES / "profile.heic", self.output)
        with Image.open(self.output) as result:
            self.assertTrue(result.info.get("icc_profile"))
            assert_color(self, result.getpixel((64,48)), (30,130,220))

    def test_avif_still_converts(self):
        metadata = convert_to_jpeg(FIXTURES / "image.avif", self.output)
        self.assertEqual(metadata["decoder"], "pillow")
        with Image.open(self.output) as result:
            self.assertEqual(result.size, (128,96))
            assert_color(self, result.getpixel((64,48)), (30,130,220))

    def test_invalid_heic_is_rejected(self):
        source = Path(self.directory.name) / "invalid.heic"
        source.write_bytes(b"not an image")
        with self.assertRaises((ValueError, OSError, SyntaxError)):
            convert_to_jpeg(source, self.output)


class BridgeChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.wrapper = MaxClientWrapper("+70000000000", self.directory.name, AsyncMock())
        self.addAsyncCleanup(self.wrapper.stop)
        self.wrapper._ready.set()
        self.wrapper._task = asyncio.create_task(asyncio.Event().wait())
        self.wrapper.client._app = SimpleNamespace(connection=SimpleNamespace(is_open=True))
        self.wrapper.client.send_message = AsyncMock()

    async def test_real_worker_full_image_and_dimension_log(self):
        data = (FIXTURES / "grid-primary.heic").read_bytes()
        with self.assertLogs("mau.max.client", level="INFO") as logs:
            with patch("mautrix_max.max_client.shutil.which", side_effect=AssertionError("No FFmpeg for HEIC")):
                jpeg, name = await self.wrapper._convert_heif_to_jpeg(data, "photo.heic")
        self.assertEqual(name, "photo.jpg")
        with Image.open(BytesIO(jpeg)) as result:
            self.assertEqual(result.size, (1024,768))
        self.assertTrue(any("width=1024 height=768 decoder=libheif-primary primary_index=1" in line
                            for line in logs.output))

    async def test_send_image_keeps_reply_and_caption(self):
        data = (FIXTURES / "grid-primary.heic").read_bytes()
        await self.wrapper.send_media(34, data, "photo.heic", "image", "caption", 99)
        kwargs = self.wrapper.client.send_message.call_args.kwargs
        self.assertEqual((kwargs["chat_id"],kwargs["text"],kwargs["reply_to"]), (34,"caption",99))
        self.assertIsInstance(kwargs["attachments"][0], Photo)
        self.assertEqual(kwargs["attachments"][0].name, "photo.jpg")

    async def test_corrupt_heic_sent_as_original_file(self):
        with self.assertLogs("mau.max.client", level="ERROR"):
            await self.wrapper.send_media(34, b"corrupt heic", "photo.heic", "image", "caption", 99)
        kwargs = self.wrapper.client.send_message.call_args.kwargs
        attachment = kwargs["attachments"][0]
        self.assertIsInstance(attachment, File)
        self.assertNotIsInstance(attachment, Photo)
        self.assertEqual(await attachment.read(), b"corrupt heic")
        self.assertEqual((attachment.name,kwargs["text"],kwargs["reply_to"]), ("photo.heic","caption",99))

    async def test_existing_jpeg_bypasses_heic_conversion(self):
        self.wrapper._convert_heif_to_jpeg = AsyncMock(side_effect=AssertionError("JPEG must bypass HEIC"))
        await self.wrapper.send_media(34, b"existing jpeg", "photo.jpg", "image")
        self.wrapper._convert_heif_to_jpeg.assert_not_awaited()
        attachment = self.wrapper.client.send_message.call_args.kwargs["attachments"][0]
        self.assertIsInstance(attachment, Photo)
        self.assertEqual(await attachment.read(), b"existing jpeg")

    async def test_timeout_kills_worker_and_waits_for_exit(self):
        worker = SimpleNamespace(returncode=None, kill=Mock(),
                                 communicate=AsyncMock(side_effect=[asyncio.TimeoutError(), (b"", b"")]))
        with patch("mautrix_max.max_client.asyncio.create_subprocess_exec", return_value=worker):
            with self.assertRaises(TimeoutError):
                await self.wrapper._convert_heif_to_jpeg(b"test", "photo.heic")
        worker.kill.assert_called_once()
        self.assertEqual(worker.communicate.await_count, 2)

    async def test_cancellation_kills_worker_and_waits_for_exit(self):
        worker = SimpleNamespace(returncode=None, kill=Mock(),
                                 communicate=AsyncMock(side_effect=[asyncio.CancelledError(), (b"", b"")]))
        with patch("mautrix_max.max_client.asyncio.create_subprocess_exec", return_value=worker):
            with self.assertRaises(asyncio.CancelledError):
                await self.wrapper._convert_heif_to_jpeg(b"test", "photo.heic")
        worker.kill.assert_called_once()
        self.assertEqual(worker.communicate.await_count, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
