"""DEV isolation and startup guard tests, with no real credentials or network."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from archive.config import ArchiveSettings
from config import Settings
from dev import DEV_PORT, RUNTIME_NAME, _git_common_dir, prepare_dev, validate_paths
from main import main
from services.processes import worker_environment


class DevPathsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.primary = root / "main"
        self.checkout = root / "dev"
        self.primary.mkdir()
        self.checkout.mkdir()
        self.common = self.primary / ".git"
        self.common.mkdir()
        self.env = self.checkout / ".env.dev"
        self.runtime = self.checkout / RUNTIME_NAME
        self.env.write_text("BOT_TOKEN=\nDEV_BOT_USERNAME=fixture_dev_bot\n", encoding="utf-8")

    def prepare(self, *, require_token=False):
        with patch("dev._git_common_dir", return_value=self.common):
            return prepare_dev(checkout=self.checkout, require_token=require_token)

    def test_primary_and_nested_checkouts_are_rejected(self):
        for checkout in (self.primary, self.primary / "nested", self.primary.parent):
            with self.subTest(checkout=checkout), self.assertRaises(ValueError):
                validate_paths(checkout, self.primary)
        with self.assertRaises(ValueError):
            _git_common_dir(self.primary)
        self.assertFalse((self.primary / RUNTIME_NAME).exists())

    def test_inherited_production_env_is_not_loaded(self):
        (self.primary / ".env").write_text("BOT_TOKEN=not-for-dev\n", encoding="utf-8")
        (self.checkout / ".env").write_text("BOT_TOKEN=not-for-dev\n", encoding="utf-8")
        production_data = self.primary / "data"
        with (
            patch.dict(
                os.environ,
                {
                    "BOT_TOKEN": "production-fixture",
                    "DATA_DIR": str(production_data),
                    "ARCHIVE_PUBLIC_URL": "https://production.invalid",
                    "ARCHIVE_PORT": "8080",
                    "COOKIES_FILE": str(self.primary / "cookies.txt"),
                    "TEMP": str(production_data),
                    "TMPDIR": str(production_data),
                    "DENO_DIR": str(production_data),
                },
            ),
            patch("tempfile.tempdir", None),
        ):
            with self.assertRaises(ValueError):
                self.prepare(require_token=True)
            runtime = self.prepare()
            runtime.activate()
            self.assertEqual(runtime.settings.token, "")
            self.assertEqual(runtime.settings.data_dir, self.runtime / "data")
            self.assertIsNone(runtime.settings.cookies_file)
            self.assertTrue(runtime.settings.reply_media_experiment)
            self.assertNotIn("BOT_TOKEN", os.environ)
            self.assertNotIn("DATA_DIR", os.environ)
            self.assertEqual(ArchiveSettings.from_environment().port, DEV_PORT)
            self.assertEqual(ArchiveSettings.from_environment().public_url, "")
            for key in ("TEMP", "TMP", "TMPDIR", "DENO_DIR", "HOME", "XDG_CACHE_HOME", "LOCALAPPDATA"):
                self.assertTrue(Path(os.environ[key]).is_relative_to(self.runtime), key)
            self.assertEqual(Path(tempfile.gettempdir()), self.runtime / "tmp")
            child = worker_environment()
            for key in ("TEMP", "TMPDIR", "DENO_DIR", "HOME", "APPDATA", "XDG_CACHE_HOME"):
                self.assertTrue(Path(child[key]).is_relative_to(self.runtime), key)
            self.assertNotIn("BOT_TOKEN", child)
        self.assertFalse(production_data.exists())

    def test_only_local_token_and_expected_username_are_used(self):
        self.env.write_text("BOT_TOKEN=fixture-token\nDEV_BOT_USERNAME=@fixture_dev_bot\n", encoding="utf-8")
        runtime = self.prepare(require_token=True)
        self.assertEqual(runtime.settings.token, "fixture-token")
        self.assertEqual(runtime.username, "fixture_dev_bot")
        self.assertFalse(self.runtime.exists())

    def test_path_overrides_in_dev_file_are_rejected(self):
        self.env.write_text("DATA_DIR=../main/data\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertFalse(self.runtime.exists())

    def test_reparse_or_symbolic_link_is_rejected(self):
        self.runtime.mkdir()
        try:
            (self.runtime / "logs").symlink_to(self.primary, target_is_directory=True)
        except OSError:
            self.skipTest("symlink creation unavailable")
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertFalse((self.primary / "data").exists())

    def test_hard_link_inside_runtime_is_rejected(self):
        self.runtime.mkdir()
        production_file = self.primary / "production.sqlite3"
        production_file.write_bytes(b"fixture")
        try:
            os.link(production_file, self.runtime / "linked.sqlite3")
        except OSError:
            self.skipTest("hard link creation unavailable")
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertEqual(production_file.read_bytes(), b"fixture")


class DevIdentityTests(unittest.IsolatedAsyncioTestCase):
    async def test_wrong_bot_stops_before_configuration_or_polling(self):
        with tempfile.TemporaryDirectory() as root:
            settings = Settings(token="fixture-token", data_dir=Path(root), reply_media_experiment=True)
            with (
                patch("main.validate_runtime"),
                patch("main.configure_logging"),
                patch("main.InstanceLock"),
                patch("main.Database") as database,
                patch("main.AiohttpSession"),
                patch("main.Bot") as bot,
                patch("main.configure_telegram", new_callable=AsyncMock) as setup,
                patch("main.Dispatcher") as dispatcher,
            ):
                bot.return_value.get_me = AsyncMock()
                bot.return_value.get_me.return_value.username = "other_bot"
                bot.return_value.session.close = AsyncMock()
                with self.assertRaises(ValueError):
                    await main(settings, expected_bot_username="fixture_dev_bot")
                database.return_value.bind_bot.assert_not_called()
                bot.return_value.get_webhook_info.assert_not_called()
                setup.assert_not_awaited()
                dispatcher.assert_not_called()
