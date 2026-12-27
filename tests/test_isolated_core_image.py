"""Synthetic startup and fail-closed checks for the separate Core target."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from archive.previews import VideoPreviews
from config import Settings
from core import image_policy
from core.errors import MediaError
from services.media_ipc import RemoteMedia
from services.pipeline import MediaPipeline
from services.processes import run_process
from services.runtime import validate_tools


class IsolatedCoreImageTests(unittest.IsolatedAsyncioTestCase):
    async def test_core_marker_disables_local_configuration_probes_and_subprocesses(self):
        local = Settings(token="")
        with (
            patch.object(image_policy, "ISOLATED_CORE", True),
            patch("services.runtime.shutil.which") as resolve,
            patch("services.processes._run_process") as launch,
        ):
            with self.assertRaisesRegex(ValueError, "isolated Core"):
                Settings(token="", media_mode="local")
            with self.assertRaisesRegex(ValueError, "isolated Core"):
                validate_tools(local)
            resolve.assert_not_called()
            with self.assertRaises(MediaError) as caught:
                await run_process(["anything"], timeout=1)
            self.assertEqual(caught.exception.code, "worker_unavailable")
            launch.assert_not_awaited()

    @unittest.skipUnless(os.name == "posix", "Linux container paths")
    async def test_lost_worker_does_not_fall_back_to_local_download_or_preview(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(image_policy, "ISOLATED_CORE", True),
            patch("services.media_ipc.connect", side_effect=FileNotFoundError) as connect,
            patch("services.local_media.LocalMedia.prepare") as local,
            patch("archive.previews.run_process") as render,
        ):
            settings = Settings(
                token="", data_dir=Path(directory), media_mode="isolated", min_free_bytes=1, max_download_bytes=1024
            )
            cache = Mock()
            cache.get_cache.return_value = None
            pipeline = MediaPipeline(settings, cache, None)
            self.assertIsNone(pipeline.local)
            with self.assertRaises(MediaError) as caught:
                await pipeline.fetch("https://www.youtube.com/watch?v=abcdefghijk")
            self.assertEqual(caught.exception.code, "worker_unavailable")
            local.assert_not_awaited()
            source = Path(directory) / "test.mp4"
            source.write_bytes(b"synthetic")
            previews = VideoPreviews(settings.ffmpeg, RemoteMedia.offline_preview(settings))
            self.assertIsNone(await previews.get(source, "video/mp4"))
            render.assert_not_awaited()
            self.assertEqual(
                [c.args[0] for c in connect.await_args_list], [settings.media_socket, settings.preview_socket]
            )

    @unittest.skipUnless(os.name == "posix", "Linux container paths")
    def test_real_core_entry_point_without_media_executables(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory)
            for name in ("config.py", "main.py", "health.py"):
                shutil.copyfile(root / name, image / name)
            for name in ("archive", "core", "handlers", "services", "storage"):
                shutil.copytree(root / name, image / name, ignore=shutil.ignore_patterns("__pycache__"))
            (image / ".isolated-core").touch()
            for mode in ("isolated", "local"):
                env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR") if key in os.environ}
                env.update(PATH=str(image), DATA_DIR=str(image / mode), MEDIA_MODE=mode, PYTHONUTF8="1")
                result = subprocess.run(
                    [sys.executable, "-B", "main.py", "--check", "--no-token"],
                    env=env,
                    cwd=image,
                    capture_output=True,
                    timeout=45,
                )
                if mode == "isolated":
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertTrue((image / mode).is_dir())
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(b"isolated Core", result.stdout)
                    self.assertFalse((image / mode).exists())
