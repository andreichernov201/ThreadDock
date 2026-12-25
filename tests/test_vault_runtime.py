import os
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from archive.config import ArchiveSettings
from archive.intake import ArchiveWriteMode
from archive.private_vault import RecordRef
from prototypes.private_vault.rehearsal import NOW
from tests.test_private_vault_saved_migration import SavedMigrationFixture


class RuntimeTests(SavedMigrationFixture, IsolatedAsyncioTestCase):
    def runtime(self):
        from archive.vault_runtime import VaultRuntime

        service = SimpleNamespace(
            settings=SimpleNamespace(data_dir=self.root),
            bot=SimpleNamespace(id=11),
            config=ArchiveSettings(),
            database=None,
        )
        asset = self.root / "assets"
        asset.mkdir(exist_ok=True)
        (asset / "manifest.sha256").write_text("0" * 64)
        with patch("archive.vault_runtime.CandidateAssets.load", return_value=None):
            runtime = VaultRuntime(service, age=Path(os.environ["VAULT_AGE"]).resolve(), assets=asset)
        self.addCleanup(runtime.db.close)
        return runtime

    async def test_source_remains_read_only_and_one_account_restores(self):
        from archive.vault_migrate import migrate

        runtime = self.runtime()
        self.store = runtime.store
        self.enrollment = runtime.stack.pairing.enrollment
        self.identities[1] = self.root / "another.age-key"
        self.enroll(1)
        runtime.pause(1)

        async def run(approve=None):
            with closing(self.cipher.open_existing(self.source, readonly=True)) as src:
                return await migrate(src, self.blobs, runtime, self.age, 1, approve, clock=lambda: NOW)

        plan = await run()
        with self.assertRaises(ValueError):
            await run("incorrect")
        self.assertFalse(runtime.db.execute("SELECT * FROM private_vault_records_v2").fetchall())
        result = await run(plan["recipient"])
        self.assertTrue(result["published"])
        with self.assertRaises(ValueError):
            await run(plan["recipient"])
        self.assertEqual(self.migration.source_fingerprint(self.source), self.snapshot)
        self.assertEqual(self.blob_sha(), self.expected_blob_sha)
        runtime.db.close()
        restored = self.runtime()
        self.assertEqual(restored.stack.ingress.mode_for(2), ArchiveWriteMode.VAULT)
        self.assertNotEqual(restored.account_wrap(1), restored.account_wrap(2))
        self.assertEqual(runtime.account_wrap(1), restored.account_wrap(1))
        rows = restored.db.execute("SELECT * FROM private_vault_records_v2").fetchall()
        self.assertEqual(len(rows), result["inventory"]["retained"]["versions"])
        for row in rows:
            ref = RecordRef(*row[:6])
            decoded = self.decrypt(1, row[6], ref.seal_info(1))
            self.assertEqual(decoded["capture"]["owner_id"], 1)
        (file,) = restored.files.root.glob("*.age")
        _, count, digest = self.read_media(file)
        self.assertEqual((count, digest), (self.size, self.plaintext_sha))
        from scripts.backup import vault_files

        self.assertIn(file, list(vault_files(self.root)))
        self.scan_no_plaintext((self.root / "private-vault").rglob("*"))

    async def test_policy_reopens_and_lost_control_fails_closed(self):
        runtime = self.runtime()
        runtime.author_policy(21, True)
        runtime.author_policy(21, False)
        runtime.db.close()
        reopened = self.runtime()
        self.assertEqual(reopened.head().sequence, 2)
        reopened.db.close()
        reopened.checkpoint.unlink()
        with self.assertRaises(ValueError):
            self.runtime()

    async def test_real_service_vault_only_and_restart(self):
        import time

        from archive.intake import VaultCaptureResult
        from archive.service import ArchiveService
        from archive.vault_runtime import VaultRuntime
        from config import Settings
        from prototypes.private_vault.rehearsal import fixture
        from storage.database import Database

        class Telegram:
            id = 11

            async def get_file(self, file_id):
                return SimpleNamespace(file_path="fixture", file_size=18)

            async def stream_content(self, **kwargs):
                yield b"synthetic document"

        bot = Telegram()
        bot.session = bot
        bot.api = SimpleNamespace(is_local=False, file_url=lambda *args: "test")
        bot.token = "fake"
        db = Database(self.root / "threaddock.sqlite3", self.root)
        self.addCleanup(db.close)
        db.save_connection("fixture-routing-1", 1, True, True)
        settings = Settings(token="test", data_dir=self.root, business_enabled=True)
        service = ArchiveService(settings, db, bot)
        service.repository.ensure_owner(1)
        with db.connection:
            db.connection.execute("INSERT INTO archive_search(owner_id,message_id,body) VALUES(1,1,'legacy index')")
        assets = self.root / "assets"
        assets.mkdir()
        (assets / "manifest.sha256").write_text("0" * 64)
        with patch("archive.vault_runtime.CandidateAssets.load", return_value=None):
            runtime = VaultRuntime(service, age=self.age.executable, assets=assets)
        self.addCleanup(runtime.db.close)
        service.use_vault(runtime)
        self.assertIsNone(db.connection.execute("SELECT * FROM archive_search").fetchone())
        message = fixture(1, sent_at=int(time.time()) - 1).model_copy(update={"has_protected_content": True})
        self.assertEqual(await service.capture(message, update_id=19), VaultCaptureResult.DENIED)
        self.store = runtime.store
        self.enrollment = runtime.stack.pairing.enrollment
        self.identities[1] = self.root / "another.age-key"
        self.enroll(1)
        self.assertEqual(await service.capture(message, update_id=20), VaultCaptureResult.STORED)
        self.assertEqual(runtime.db.execute("SELECT retained FROM private_vault_live_history").fetchone()[0], 1)
        self.assertIsNone(db.connection.execute("SELECT 1 FROM archive_messages").fetchone())
        runtime.pause(1)
        self.assertEqual(await service.capture(message, update_id=21), VaultCaptureResult.DENIED)
        runtime.db.close()
        db.close()
        import tarfile

        from scripts.backup import _write_archive
        from scripts.restore import _unpack, _verify

        restored = self.root / "restored"
        restored.mkdir(mode=0o700)
        with (self.root / "copy.tar").open("w+b") as output:
            with tarfile.open(fileobj=output, mode="w|") as archive:
                _write_archive(archive, self.root, False)
            output.seek(0)
            _unpack(output, restored, 16 * 1024**2)
        _verify(restored)
        self.root = restored
        reopened = self.runtime()
        self.assertEqual(reopened.account_wrap(1), runtime.account_wrap(1))
        self.assertFalse(reopened.store.paired_status(1).capture_enabled)
        self.assertEqual(reopened.db.execute("SELECT count(*) FROM private_vault_attachments").fetchone()[0], 1)
