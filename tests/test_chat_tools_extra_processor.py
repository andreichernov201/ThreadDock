import json
import shutil
import subprocess
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace

from core.errors import MediaError
from services.chat_tools.extra_wire import ExtraRequest, decode_request, decode_result, encode_request, encode_result
from services.chat_tools.extras_processor import process_extra

_FONTS = Path("/usr/share/fonts/truetype/dejavu")
_FFMPEG = shutil.which("ffmpeg")
_FFPROBE = shutil.which("ffprobe")
_PILLOW = find_spec("PIL") is not None


class ExtrasWireTests(unittest.TestCase):
    def test_strict_request_shapes_and_source_contract(self):
        quote = ExtraRequest("quote", text="Привет!", author="Анна", avatar=True)
        self.assertEqual(decode_request(encode_request(quote)), quote)
        self.assertTrue(quote.needs_source)
        with self.assertRaises(ValueError):
            quote.check_source(False)
        for fields in (
            {"operation": "../../foo"},
            {"avatar": 1},
            {"text": "\x00"},
            {"text": "a" * 481},
            {"language": "-f"},
            {"destination": "file:///etc/passwd"},
        ):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                decode_request(encode_request(quote) | fields)
        with self.assertRaises(ValueError):
            ExtraRequest("tts", text="Speech", language="es")
        with self.assertRaises(ValueError):
            ExtraRequest("ocr", language="en", avatar=True)

    def test_result_not_allowed_to_choose_path_or_format(self):
        request = ExtraRequest("sticker_photo")
        directory = Path("work")
        self.assertEqual(
            decode_result(request, {"size": 14, "text": ""}, directory, 50).path, directory / "chat-tool.webp"
        )
        for body in (
            {"size": 0, "text": ""},
            {"size": True, "text": ""},
            {"size": 51, "text": ""},
            {"size": 1, "text": "extra"},
            {"size": 14, "text": "", "path": "../other"},
        ):
            with self.subTest(body=body), self.assertRaises(ValueError):
                decode_result(request, body, directory, 50)
        for prefix in (b"RIFF1234WAVE", b"OggS", b"GIF89a"):
            with self.subTest(prefix=prefix), self.assertRaises(ValueError):
                request.check_signature(prefix)
        with self.assertRaises(ValueError):
            decode_result(ExtraRequest("ocr", language="en"), {"size": 0, "text": "Т" * 9000}, directory, 50)


class ExtrasProcessorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.settings = SimpleNamespace(process_timeout=35, max_upload_bytes=49_000_000, ffmpeg=_FFMPEG)

    def _image(self, text: str) -> Path:
        from PIL import Image, ImageDraw, ImageFont

        path = self.root / "image.png"
        with Image.new("RGB", (900, 400), "white") as image:
            ImageDraw.Draw(image).text(
                (50, 180), text, fill="black", font=ImageFont.truetype(_FONTS / "DejaVuSans-Bold.ttf", 48)
            )
            image.save(path)
        return path

    def _media(self) -> Path:
        path = self.root / "media.mp4"
        subprocess.run(
            [
                str(_FFMPEG),
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=s=160x120:r=24:d=4",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=20",
                "-threads",
                "1",
                "-c:v",
                "libx264",
                "-c:a",
                "aac",
                str(path),
            ],
            check=True,
            timeout=30,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        return path

    def _probe(self, path: Path) -> dict:
        return json.loads(
            subprocess.check_output(
                [str(_FFPROBE), "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)], timeout=15
            )
        )

    async def _run(self, request: ExtraRequest, source: Path | None = None):
        directory = self.root / request.operation
        directory.mkdir()
        result = await process_extra(self.settings, request, source, directory)
        body, files = encode_result(request, result, directory, self.settings.max_upload_bytes)
        self.assertEqual(decode_result(request, body, directory, self.settings.max_upload_bytes), result)
        self.assertEqual(files, [result.path] if result.path else [])
        self.assertEqual(list(directory.glob("*.json")), [])
        self.assertEqual(list(directory.glob("speech*")), [])
        return result

    @unittest.skipUnless(_PILLOW and _FONTS.is_dir(), "install Pillow and DejaVu Sans for sticker tests")
    async def test_cyrillic_quote_avatar_and_transparent_photo_sticker(self):
        from PIL import Image

        source = self._image("ThreadDock")
        quote = await self._run(
            ExtraRequest("quote", text="Тест: цитата на русском.", author="Анна Тест", avatar=True), source
        )
        sticker = await self._run(ExtraRequest("sticker_photo"), source)
        for result in (quote, sticker):
            with Image.open(result.path) as image:
                self.assertEqual(image.format, "WEBP")
                self.assertEqual(max(image.size), 512)
                self.assertEqual(image.mode, "RGBA")
                self.assertEqual(image.getpixel((0, 0))[3], 0)
                self.assertGreater(image.getpixel((100, 100))[3], 0)
                self.assertLessEqual(result.size, 512 * 1024)

    @unittest.skipUnless(_PILLOW and _FONTS.is_dir(), "install Pillow and DejaVu Sans for image tests")
    async def test_image_rejects_bad_format_and_overlarge_pixel_count(self):
        from PIL import Image

        stranger = self.root / "garbage"
        stranger.write_bytes(b"not an image")
        with self.assertRaises(MediaError) as error:
            await self._run(ExtraRequest("sticker_photo"), stranger)
        self.assertEqual(error.exception.code, "invalid_image")
        large = self.root / "large.png"
        with Image.new("1", (4001, 4000)) as image:
            image.save(large)
        with self.assertRaises(MediaError) as error:
            await self._run(ExtraRequest("ocr", language="en"), large)
        self.assertEqual(error.exception.code, "invalid_image")

    @unittest.skipUnless(_PILLOW and _FONTS.is_dir() and shutil.which("tesseract"), "install English OCR tools")
    async def test_ocr_real_image_english(self):
        result = await self._run(ExtraRequest("ocr", language="en"), self._image("THREADDOCK TEST 42"))
        self.assertIn("THREADDOCK TEST 42", result.text)

    @unittest.skipUnless(_PILLOW and _FONTS.is_dir() and shutil.which("tesseract"), "install OCR tools")
    async def test_ocr_real_image_russian(self):
        languages = subprocess.check_output(["tesseract", "--list-langs"], text=True, timeout=10).splitlines()
        if "rus" not in languages:
            self.skipTest("install tesseract-ocr-rus for Cyrillic OCR")
        result = await self._run(ExtraRequest("ocr", language="ru"), self._image("ПРОВЕРКА ТЕКСТА 42"))
        self.assertIn("ПРОВЕРКА ТЕКСТА 42", result.text)

    @unittest.skipUnless(_FFMPEG and _FFPROBE, "install FFmpeg and ffprobe")
    async def test_video_sticker_and_sound_are_playable_and_bounded(self):
        source = self._media()
        sticker = await self._run(ExtraRequest("sticker_video"), source)
        info = self._probe(sticker.path)
        self.assertEqual(
            [(stream["codec_name"], stream["width"], stream["height"]) for stream in info["streams"]],
            [("vp9", 512, 512)],
        )
        self.assertAlmostEqual(float(info["format"]["duration"]), 3, places=2)
        self.assertLessEqual(sticker.size, 256 * 1024)
        sound = await self._run(ExtraRequest("sound"), source)
        metadata = self._probe(sound.path)
        self.assertEqual([stream["codec_name"] for stream in metadata["streams"]], ["opus"])
        self.assertAlmostEqual(float(metadata["format"]["duration"]), 15, places=1)

    @unittest.skipUnless(_FFMPEG and _FFPROBE and shutil.which("espeak-ng"), "install local speech tools")
    async def test_speaks_cyrillic_locally_and_removes_input_text(self):
        result = await self._run(ExtraRequest("tts", text="Локальная проверка голоса.", language="ru"))
        info = self._probe(result.path)
        self.assertEqual(info["streams"][0]["codec_name"], "opus")
        self.assertGreater(float(info["format"]["duration"]), 0.1)
