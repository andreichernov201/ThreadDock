import asyncio
import sys
import tempfile
import unittest
from contextlib import aclosing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from archive.vault_runtime import TelegramFiles
from config import Settings
from services.disk_spool import require_disk_spool, worker_spool_lock
from services.local_bot_api import LocalBotApiFiles, local_api


@unittest.skipUnless(sys.platform == "linux", "The shared Local Bot API profile uses Linux paths")
class LocalBotApiTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.shared = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.api = local_api("http://telegram-api:8081", self.shared, Path("/var/lib/bot-api"))
        self.local_file = self.shared / "123:fixture" / "voice" / "one.ogg"
        self.local_file.parent.mkdir(parents=True)
        self.local_file.write_bytes(b"fixture")
        self.remote_file = "/var/lib/bot-api/123:fixture/voice/one.ogg"
        self.bot = SimpleNamespace(
            session=SimpleNamespace(api=self.api, stream_content=Mock()),
            get_file=AsyncMock(return_value=SimpleNamespace(file_path=self.remote_file, file_size=7)),
        )

    async def test_archive_reads_the_mapped_path_without_http(self):
        self.api.wrap_local_file.check_mount()
        self.assertEqual(self.api.wrap_local_file.to_local(self.remote_file), self.local_file)
        self.assertEqual(self.api.wrap_local_file.to_server(self.local_file), self.remote_file)
        chunks = [block async for block in TelegramFiles(self.bot).stream("voice-fixture", size=7)]
        self.assertEqual(chunks, [b"fixture"])
        self.bot.get_file.assert_awaited_once_with("voice-fixture", request_timeout=60)
        self.bot.session.stream_content.assert_not_called()

    async def test_archive_uses_exact_local_size_when_api_omits_size(self):
        self.bot.get_file.return_value.file_size = None
        files = TelegramFiles(self.bot)
        self.assertEqual(await files.file_size("voice-fixture"), 7)
        self.assertEqual([block async for block in files.stream("voice-fixture", size=7)], [b"fixture"])
        with self.assertRaisesRegex(ValueError, "^Attachment unavailable$"):
            _ = [block async for block in files.stream("voice-fixture", size=8)]
        self.bot.session.stream_content.assert_not_called()

    async def test_wrong_size_and_missing_or_unmapped_path_fail_without_exposing_path(self):
        self.local_file.write_bytes(b"incorrect-size")
        with self.assertRaisesRegex(ValueError, "^Attachment unavailable$"):
            _ = [block async for block in TelegramFiles(self.bot).stream("voice-fixture", size=7)]
        for path in ("/other/123:fixture/file", "/var/lib/bot-api/../123:fixture/file", "file"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "^Local Bot API file is unavailable$"):
                self.api.wrap_local_file.to_local(path)
        # Leaf aliases are not returned, even to another file in the same mount.
        link = self.local_file.with_name("link")
        link.symlink_to(self.local_file)
        with self.assertRaises(ValueError):
            self.api.wrap_local_file.to_local(self.remote_file.replace("one.ogg", "link"))

    async def test_large_local_file_streams_in_chunks(self):
        # Sparse fixture: model the bytes a real 500 MB voice/video spool
        # would transfer, without writing a large fixture to the host disk.
        asyncio.get_running_loop().set_debug(False)
        size = 500_000_000
        with self.local_file.open("wb") as file:
            file.truncate(size)
        self.bot.get_file.return_value.file_size = size
        received = 0
        async with aclosing(TelegramFiles(self.bot).stream("video-fixture", size=size)) as stream:
            async for block in stream:
                self.assertLessEqual(len(block), 64 * 1024)
                received += len(block)
        self.assertEqual(received, size)
        self.bot.get_file.assert_awaited_once_with("video-fixture", request_timeout=1800)

    def test_explicit_mapped_mode_not_inferred_without_api_endpoint(self):
        for overrides in (
            {"api_files_directory": self.shared},
            {"api_base": "https://user:pass@example.invalid"},
            {"api_base": "file:///tmp/api"},
            {"api_base": "https://example.invalid/{token}"},
            {"api_base": "http://telegram-api:8081", "api_server_files_directory": Path("/files")},
            {
                "api_base": "http://telegram-api:8081",
                "api_files_directory": self.shared,
                "media_disk_spool": self.shared,
            },
        ):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                Settings(token="", **overrides)
        with self.assertRaises(OSError):
            LocalBotApiFiles(self.shared / "missing").check_mount()


@unittest.skipUnless(sys.platform == "linux", "Spool worker is a Linux process")
class DiskSpoolTest(unittest.TestCase):
    def test_only_one_worker_cleans_its_own_stale_work(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            stale = root / "media-old"
            stale.mkdir()
            (stale / "sample").write_bytes(b"discarded")
            unrelated = root / "keep"
            unrelated.mkdir()
            with worker_spool_lock(root):
                self.assertFalse(stale.exists())
                self.assertTrue(unrelated.is_dir())
                live = root / "media-new"
                live.mkdir()
                with self.assertRaises(BlockingIOError), worker_spool_lock(root):
                    self.fail("another worker acquired the spool")
                self.assertTrue(live.is_dir())

    def test_spool_must_be_separate_from_private_archive(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            storage = root / "archive"
            storage.mkdir()
            with self.assertRaisesRegex(ValueError, "must be separate"):
                require_disk_spool(root, needed=0, separate_from=(storage,))

    def test_mount_is_not_memory_backed_and_holds_full_job_budget(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            mount = f"1 0 0:44 / {root} rw -"
            for filesystem in ("tmpfs", "ramfs"):
                with (
                    self.subTest(filesystem=filesystem),
                    patch("services.disk_spool.Path.read_text", return_value=f"{mount} {filesystem} /local rw"),
                    self.assertRaisesRegex(ValueError, "memory-backed"),
                ):
                    require_disk_spool(root, needed=512)
            with (
                patch("services.disk_spool.Path.read_text", return_value=f"{mount} ext4 /local rw"),
                patch("services.disk_spool.shutil.disk_usage", return_value=SimpleNamespace(free=511)),
                self.assertRaisesRegex(ValueError, "Not enough free space"),
            ):
                require_disk_spool(root, needed=512)
