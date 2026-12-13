import os
import sys
import tempfile
import unittest
from pathlib import Path

from config import Settings
from core.models import Asset, MediaBundle
from services.media_scratch import require_media_scratch, verify_mount
from services.pipeline import MediaPipeline
from storage.database import Database


class MediaScratchTests(unittest.TestCase):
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
