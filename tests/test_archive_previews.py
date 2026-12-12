import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from archive.previews import PREVIEW_BYTES, VideoPreviews
from services.processes import run_process


@unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is not installed")
class VideoPreviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_single_webp_from_local_mp4_and_webm_with_cache_and_corrupt_input(self):
        with tempfile.TemporaryDirectory() as directory:
            for mime, container, encoder in (
                ("video/mp4", "mp4", "libx264"),
                ("video/webm", "webm", "libvpx-vp9"),
            ):
                with self.subTest(container=container):
                    source = Path(directory) / "archived"
                    subprocess.run(
                        [
                            "ffmpeg",
                            "-nostdin",
                            "-v",
                            "error",
                            "-y",
                            "-f",
                            "lavfi",
                            "-i",
                            "testsrc2=s=640x480:r=10:d=1",
                            "-threads",
                            "1",
                            "-c:v",
                            encoder,
                            "-f",
                            container,
                            str(source),
                        ],
                        check=True,
                        timeout=5,
                    )
                    previews = VideoPreviews("ffmpeg")
                    with patch("archive.previews.run_process", wraps=run_process) as runner:
                        webp = await previews.get(source, mime)
                        self.assertIsNotNone(webp)
                        self.assertEqual(webp[:4] + webp[8:12], b"RIFFWEBP")
                        self.assertLess(len(webp), PREVIEW_BYTES)
                        self.assertEqual(await previews.get(source, mime), webp)
                        runner.assert_awaited_once()
                        source.write_bytes(b"incomplete synthetic media")
                        self.assertIsNone(await previews.get(source, mime))
                        self.assertIsNone(await previews.get(source, mime))
                        self.assertEqual(runner.await_count, 2)
