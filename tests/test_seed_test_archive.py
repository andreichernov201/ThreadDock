import os
import shutil
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from archive.config import ArchiveSettings
from archive.service import ArchiveService
from archive.vault_runtime import VaultRuntime
from config import Settings
from scripts.seed_test_archive import (
    BOT_ID,
    initialize,
    mark_existing,
    populate,
    queue_fixtures,
    read_marker,
    target_path,
    verify_core,
)
from storage.database import Database
from tests.test_private_vault_saved_migration import SavedMigrationFixture


class FixturePathTests(unittest.TestCase):
    def test_separate_fixture_directory_required(self):
        with TemporaryDirectory() as work:
            base = Path(work).resolve()
            root = base / "threaddock-test-fixture"
            self.assertEqual(target_path(root), root)
            with self.assertRaises(ValueError):
                target_path(Path(base.anchor) / "threaddock-production-data")


@unittest.skipUnless(os.name == "posix", "Native fixtures enforce POSIX private directory and marker modes")
class FixtureGuardTests(unittest.TestCase):
    def test_requires_fresh_marked_directory_matching_owner_and_bot(self):
        with TemporaryDirectory() as work:
            root = Path(work).resolve() / "threaddock-test-fixture"
            initialize(root, 1)
            self.assertEqual(read_marker(root, 1), root)
            with self.assertRaises((ValueError, FileExistsError)):
                initialize(root, 1)
            with self.assertRaises(ValueError):
                read_marker(root, 2)
            db = Database(root / "jobs.sqlite3", root)
            db.bind_bot(99)
            db.close()
            (root / "private-vault" / "control").mkdir(parents=True)
            (root / "private-vault" / "control" / "bot").write_text(str(BOT_ID))
            with self.assertRaises(ValueError):
                verify_core(root, 1)
            queue_fixtures(root, 1)
            with closing(sqlite3.connect(root / "fixture-offline" / "fixture-jobs.sqlite3")) as verify:
                self.assertEqual(verify.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 7)
                self.assertEqual(verify.execute("SELECT COUNT(*) FROM cache").fetchone()[0], 1)
                self.assertEqual(verify.execute("SELECT COUNT(*) FROM telegram_files").fetchone()[0], 1)
            with closing(sqlite3.connect(root / "jobs.sqlite3")) as verify:
                self.assertEqual(verify.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)

    def test_existing_nested_test_root_can_be_marked_without_replacing_identity(self):
        with TemporaryDirectory() as work:
            home = Path(work).resolve()
            root = home / ".config" / "threaddock-test" / "rc2" / "data"
            root.mkdir(mode=0o700, parents=True)
            db = Database(root / "jobs.sqlite3", root)
            db.bind_bot(BOT_ID)
            service = ArchiveService(Settings(token="test", data_dir=root), db, SimpleNamespace(id=BOT_ID))
            service.repository.ensure_owner(1)
            db.close()
            control = root / "private-vault" / "control" / "bot"
            control.parent.mkdir(parents=True)
            control.write_text(str(BOT_ID))
            before = (root / "jobs.sqlite3").read_bytes()
            with patch.object(Path, "home", return_value=home):
                self.assertEqual(mark_existing(root, 1), root)
                self.assertEqual(mark_existing(root, 1), root)
            self.assertEqual(read_marker(root, 1), root)
            self.assertEqual((root / "jobs.sqlite3").read_bytes(), before)


class NativeFixtureTests(SavedMigrationFixture, unittest.IsolatedAsyncioTestCase):
    async def test_real_sealing_and_repeat_fixture_seed(self):
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg is required for synthetic media")
        age = Path(os.environ["VAULT_AGE"]).resolve()
        root = initialize(self.root / "threaddock-test-native", 1)
        db = Database(root / "jobs.sqlite3", root)
        self.addCleanup(db.close)
        db.bind_bot(BOT_ID)
        service = ArchiveService(
            Settings(token="test", data_dir=root, business_enabled=True),
            db,
            SimpleNamespace(id=BOT_ID),
            ArchiveSettings(),
        )
        service.repository.ensure_owner(1)
        asset = self.root / "assets"
        asset.mkdir(exist_ok=True)
        (asset / "manifest.sha256").write_text("0" * 64)
        with patch("archive.vault_runtime.CandidateAssets.load", return_value=None):
            runtime = VaultRuntime(service, age=age, assets=asset)
        self.addCleanup(runtime.db.close)
        service.use_vault(runtime)
        self.store, self.enrollment = runtime.store, runtime.stack.pairing.enrollment
        self.identities[1] = self.root / "test-owner.age-key"
        self.enroll(1)  # Test-managed synthetic keys, never use real Telegram credentials.
        with runtime.db:
            runtime.db.execute("UPDATE private_vaults SET retention_seconds=NULL WHERE owner_id=1")
        self.assertEqual(verify_core(root, 1), root / "jobs.sqlite3")
        result = await populate(runtime, 1, age, stress=2)
        self.assertEqual(result["stress_records"], 2)
        self.assertEqual(result["outcomes"]["pending"], "attachment_pending")
        self.assertEqual(result["outcomes"]["retry_recovered"], "stored")
        self.assertEqual(result["outcomes"]["unavailable"], "attachment_unavailable")
        self.assertEqual(result["outcomes"]["same_second"], "stored")
        self.assertEqual(result["outcomes"]["unchanged"], "unchanged")
        self.assertEqual(result["outcomes"]["deleted"], "stored")
        before = runtime.db.execute("SELECT count(*) FROM private_vault_records_v2").fetchone()[0]
        self.assertGreater(before, 20)
        self.assertEqual(await populate(runtime, 1, age), result)
        self.assertEqual(runtime.db.execute("SELECT count(*) FROM private_vault_records_v2").fetchone()[0], before)
        from prototypes.private_vault.timeline_index import consistent, history_counter_errors

        self.assertEqual(history_counter_errors(runtime.db), 0)
        self.assertTrue(consistent(runtime.db))
        with runtime.witness.fence(expected=runtime.head()) as head:
            head.require_applied(runtime.db, runtime.author_key)
