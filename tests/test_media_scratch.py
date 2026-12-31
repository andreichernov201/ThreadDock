import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from config import Settings
from core.errors import MediaError
from core.models import Asset, MediaBundle
from services.media_scratch import require_media_scratch, verify_mount
from services.pipeline import MediaPipeline
from services.scratch_capacity import ScratchCapacity
from storage.database import Database


class MediaScratchTests(unittest.TestCase):
    def test_exact_concurrent_reservations_release_written_and_cancelled_bytes(self):
        reclaim = Mock()
        scratch = ScratchCapacity(10, reclaim)
        directory = Path("/fixture")
        with patch("services.scratch_capacity.shutil.disk_usage", return_value=SimpleNamespace(free=100)):
            with scratch.claim(directory, 75) as received:
                with self.assertRaises(MediaError) as full:
                    with scratch.claim(directory, 16):
                        self.fail("overlapping reservations exceed the free budget")
                self.assertEqual(full.exception.code, "disk_full")
                self.assertTrue(full.exception.retryable)
                reclaim.assert_called_once_with(needed_free=101)
                received(50)
                self.assertEqual(scratch.pending, 25)
                with self.assertRaises(TimeoutError), scratch.claim(directory, 60):
                    raise TimeoutError
                self.assertEqual(scratch.pending, 25)
            self.assertEqual(scratch.pending, 0)
            with scratch.claim(directory, 90):
                self.assertEqual(scratch.pending, 90)

    @unittest.skipUnless(sys.platform == "linux", "mountinfo describes Linux mounts")
    def test_requires_exact_mount_with_no_swap_or_executable_files(self):
        root = Path("/run/media scratch")
        flags = "rw,nosuid,nodev,noexec"
        line = r"40 25 0:27 / /run/media\040scratch " + flags + " - tmpfs tmpfs rw,size=196608k,noswap"
        verify_mount(line, root, os.makedev(0, 27))
        invalid = (
            line.replace(",noswap", ""),
            line.replace(",noexec", ""),
            line.replace(" - tmpfs", " - ext4"),
            line.replace(" / /run", " /nested /run"),
            line.replace("0:27", "0:28"),
            f"{line}\n{line}",
        )
        for mountinfo in invalid:
            with self.subTest(mountinfo=mountinfo), self.assertRaises(ValueError):
                verify_mount(mountinfo, root, os.makedev(0, 27))

    def test_protected_startup_rejects_an_ordinary_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory).resolve()
            scratch, data = parent / "scratch", parent / "data"
            scratch.mkdir(mode=0o700)
            data.mkdir()
            with self.assertRaises(ValueError):
                require_media_scratch(scratch, data)

    def test_cache_manifest_and_atomic_move_share_one_scratch_root(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory).resolve()
            scratch, data = parent / "scratch", parent / "data"
            scratch.mkdir()
            data.mkdir()
            db = Database(data / "fixture.sqlite3", scratch)
            try:
                pipeline = MediaPipeline(Settings(token="", data_dir=data), db, None, media_root=scratch)
                temporary = pipeline.work / "job"
                temporary.mkdir()
                (temporary / "video.mp4").write_bytes(b"synthetic")
                key = "a" * 64
                stored = pipeline.cache / (key + "-" + "b" * 16)
                temporary.replace(stored)
                bundle = MediaBundle(
                    stored, "https://youtu.be/abc", "youtube", "Synthetic", Asset("video.mp4", "video")
                )
                db.put_cache(key, bundle, 60)
                self.assertEqual(db.get_cache(key).directory, stored)
                self.assertFalse((data / "cache").exists())
                self.assertFalse((data / "work").exists())
                pipeline.maintain()
                self.assertEqual((stored / "video.mp4").read_bytes(), b"synthetic")
            finally:
                db.close()
