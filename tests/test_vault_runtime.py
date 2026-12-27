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
    def runtime(self, service=None):
        from archive.vault_runtime import VaultRuntime

        service = service or SimpleNamespace(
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

    async def test_vault_extended_media_roundtrip(self):
        import hashlib
        import time

        from aiogram.types import Message

        from archive.intake import VaultCaptureResult
        from archive.service import ArchiveService
        from config import Settings
        from prototypes.private_vault.rehearsal import fixture
        from storage.database import Database

        db = Database(self.root / "media.sqlite3", self.root)
        self.addCleanup(db.close)
        db.save_connection("fixture-routing-1", 1, True, True)
        service = ArchiveService(
            Settings(token="test", data_dir=self.root, business_enabled=True), db, SimpleNamespace(id=11)
        )
        service.repository.ensure_owner(1)
        runtime = self.runtime(service)
        service.use_vault(runtime)
        self.store = runtime.store
        self.enrollment = runtime.stack.pairing.enrollment
        self.identities[1] = self.root / "another.age-key"
        self.enroll(1)

        async def stream(source, file_id, *, size):
            yield file_id.encode()

        original = fixture(1, sent_at=int(time.time()) - 1).model_dump(exclude_none=True, by_alias=True)
        original.pop("document")
        single = {"file_id": "clip", "file_unique_id": "unique", "file_size": 4, "width": 10, "height": 10}
        still = dict(single, file_id="jpeg", file_unique_id="poster")
        sticker = dict(single, type="regular", is_animated=False, is_video=False)
        live = dict(single, duration=1, photo=[still])
        cases = [
            ("animation", dict(single, duration=1), "video/mp4"),
            ("animation", dict(single, duration=1, mime_type="image/gif"), "image/gif"),
            ("sticker", sticker, "image/webp"),
            ("sticker", dict(sticker, is_video=True), "video/webm"),
            ("sticker", dict(sticker, is_animated=True), "application/x-tgsticker"),
            ("live_photo", live, "application/vnd.threaddock.live-photo"),
        ]
        with patch("archive.vault_runtime.TelegramFiles.stream", stream):
            for seq, (kind, part, mime) in enumerate(cases, 10):
                message = Message.model_validate(original | {"message_id": seq, kind: part})
                self.assertEqual(await service.capture(message, update_id=seq), VaultCaptureResult.STORED, mime)
                self.assertEqual(await service.capture(message, update_id=seq), VaultCaptureResult.REPEATED)
            short = Message.model_validate(original | {"message_id": 25, "live_photo": dict(live, file_size=5)})
            self.assertEqual(await service.capture(short, update_id=25), VaultCaptureResult.FAILED)
        self.assertFalse(list(runtime.files.root.glob("*.part")))
        restored = [self.read_media(path) for path in runtime.files.root.glob("*.age")]
        self.assertCountEqual([row[0]["media"]["mime_type"] for row in restored], [case[2] for case in cases])
        for header, size, digest in restored:
            payload = b"TDL1\0\0\0\4jpegclip" if header["media"]["mime_type"] == cases[-1][2] else b"clip"
            self.assertEqual((size, digest), (len(payload), hashlib.sha256(payload).hexdigest()))

        expiry = runtime.db.execute("SELECT max(expires_at) FROM private_vault_records_v2").fetchone()[0]
        self.assertIsNotNone(expiry)
        head = runtime.head()
        with patch.object(runtime.files, "reconcile_stopped", side_effect=AssertionError):
            self.assertTrue(await runtime.expire_batch(expiry))
            self.assertFalse(await runtime.expire_batch(expiry))
        self.assertEqual(head, runtime.head())
        self.assertEqual(list(runtime.files.root.glob("*.age")), [])
        self.assertFalse(runtime.db.execute("SELECT 1 FROM private_vault_records_v2").fetchone())

    async def test_source_remains_read_only_and_one_account_restores(self):
        from archive.vault_migrate import migrate

        runtime = self.runtime()
        self.store = runtime.store
        self.enrollment = runtime.stack.pairing.enrollment
        self.identities[1] = self.root / "another.age-key"
        self.enroll(1)
        runtime.pause(1)

        async def run(approve=None, *, verify=False):
            with closing(self.cipher.open_existing(self.source, readonly=True)) as src:
                return await migrate(
                    src,
                    self.blobs,
                    runtime,
                    self.age,
                    1,
                    approve,
                    clock=lambda: NOW,
                    approve_source=plan["source"] if approve else None,
                    verify=verify,
                )

        plan = await run()
        with self.assertRaises(ValueError):
            await run("incorrect")
        self.assertFalse(runtime.db.execute("SELECT * FROM private_vault_records_v2").fetchall())
        result = await run(plan["recipient"])
        self.assertTrue(result["published"])
        self.assertTrue((await run(verify=True))["verified"])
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

    async def test_real_encrypted_snapshot_blocked_after_account_erasure(self):
        import time

        from archive.account_privacy import PENDING, recover_erasures
        from archive.private_vault_enrollment import VerifiedVaultSession
        from archive.private_vault_owner_erasure_http import ClearVaultContext
        from archive.service import ArchiveService
        from config import Settings
        from scripts.backup import backup
        from scripts.restore import restore
        from storage.database import Database

        env = patch.dict(os.environ, {"PATH": str(self.age.executable.parent) + os.pathsep + os.environ["PATH"]})
        env.start()
        self.addCleanup(env.stop)
        data = self.root / "volume"
        data.mkdir(mode=0o700)
        db = Database(data / "threaddock.sqlite3", data)
        self.addCleanup(db.close)
        service = ArchiveService(
            Settings(token="test", data_dir=data, business_enabled=True), db, SimpleNamespace(id=11)
        )
        for owner in (1, 2):
            db.save_connection(f"fixture-routing-{owner}", owner, True, True)
            service.repository.ensure_owner(owner)
        runtime = self.runtime(service)
        service.use_vault(runtime)
        self.store = runtime.store
        self.enrollment = runtime.stack.pairing.enrollment
        identity = self.root / "synthetic.age-key"
        self.identities[1] = identity
        self.enroll(1)
        now = int(time.time())
        actor = VerifiedVaultSession(1, "b" * 64, now + 90)
        state = runtime.store.paired_status(1)
        context = ClearVaultContext(state.vault_id, state.key_epoch, state.consent_epoch)
        recipients = self.root / "recipients"
        recipients.write_bytes(self.command(self.age.executable.with_name("age-keygen"), "-y", identity).stdout)
        snapshot = self.root / "before.tar.age"
        with self.assertRaises(ValueError):
            backup(data, self.root / "plain.tar")
        backup(data, snapshot, recipients=recipients)
        with self.assertRaises(ValueError):
            restore(snapshot, self.root / "missing", identity)
        restore(snapshot, self.root / "before", identity, current_checkpoint=runtime.checkpoint)
        plan = runtime.clear.prepare(actor, context, now=now)
        runtime.clear.confirm(actor, plan.confirmation, now=now)
        db.set_state(PENDING + "1", "1")
        runtime.db.close()
        restarted = self.runtime(service)
        recover_erasures(restarted)
        self.assertIsNone(restarted.store.paired_status(1))
        self.assertIsNone(service.repository.owner(1))
        self.assertIsNotNone(service.repository.owner(2))
        self.assertIsNone(db.connection_info("fixture-routing-1"))
        with self.assertRaises(ValueError):
            restore(snapshot, self.root / "rollback", identity, current_checkpoint=restarted.checkpoint)
        self.assertFalse((self.root / "rollback").exists())
        after = self.root / "after.tar.age"
        backup(data, after, recipients=recipients)
        restore(after, self.root / "after", identity, current_checkpoint=restarted.checkpoint)
        restarted.db.close()
        self.assertIsNone(self.runtime(service).store.paired_status(1))
