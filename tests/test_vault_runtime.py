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

    async def test_switching_business_bots_preserves_owner_preferences_and_pause(self):
        import asyncio
        import time
        from unittest.mock import AsyncMock

        from archive import account_actions
        from archive.account_privacy import exclusions
        from archive.intake import ArchiveCaptureInterrupted, VaultCaptureResult
        from archive.service import ArchiveService
        from config import Settings
        from prototypes.private_vault.rehearsal import fixture
        from services.application import Application
        from storage.database import Database

        settings = Settings(token="test", data_dir=self.root, business_enabled=True)
        bot = SimpleNamespace(id=11, get_business_connection=AsyncMock())

        def start():
            database = Database(self.root / "return.sqlite3", self.root)
            self.addCleanup(database.close)
            service = ArchiveService(settings, database, bot)
            service.repository.ensure_owner(1)
            runtime = self.runtime(service)
            service.use_vault(runtime)
            return SimpleNamespace(archive=service, database=database, chat_tools=None)

        app = start()

        def connection(key, enabled, owner=1):
            return SimpleNamespace(
                id=key, user=SimpleNamespace(id=owner), is_enabled=enabled, rights=SimpleNamespace(can_reply=True)
            )

        def switch(key, enabled):
            Application.connection_changed(app, connection(key, enabled))

        async def message(key, index, peer=101):
            base = fixture(1, sent_at=int(time.time()) - 1)
            item = base.model_copy(
                update={
                    "document": None,
                    "caption": None,
                    "text": "fixture",
                    "business_connection_id": key,
                    "message_id": index,
                    "chat": base.chat.model_copy(update={"id": peer}),
                }
            )
            return await app.archive.capture(item, update_id=index)

        switch("first", True)
        runtime = app.archive.vault_runtime
        self.store = runtime.store
        self.enrollment = runtime.stack.pairing.enrollment
        self.identities[1] = self.root / "return.age-key"
        self.enroll(1)
        state = self.store.paired_status(1)
        account_actions._put(
            app.database.connection, account_actions.SETTINGS + "1", dict(ordinary=True, read=True, selected=[101])
        )
        exclusions(app.archive, 1, 102, True)
        self.assertEqual(await message("first", 1), VaultCaptureResult.STORED)
        switch("first", False)
        self.assertIsNone(await message("first", 2))
        runtime.db.close()
        app.database.close()
        app = start()
        switch("second", True)
        self.assertEqual(await message("second", 3), VaultCaptureResult.STORED)
        self.assertEqual(await message("second", 4, 102), VaultCaptureResult.DENIED)
        self.assertIsNone(await message("first", 5))
        self.assertEqual(app.archive.vault_runtime.store.paired_status(1), state)
        preferences = account_actions.settings(app.archive, 1)
        self.assertTrue(preferences["ordinary"])
        self.assertEqual(preferences["selected"], [101])
        bot.get_business_connection.assert_not_awaited()
        switch("second", False)
        switch("second", True)
        self.assertEqual(await message("second", 6), VaultCaptureResult.STORED)
        # Missing disconnect. A stale connection must be confirmed by Telegram.
        switch("third", True)
        bot.get_business_connection.side_effect = [connection("second", False, owner=2)]
        self.assertEqual(await message("third", 7), VaultCaptureResult.DENIED)
        self.assertTrue(app.database.connection_info("second")["enabled"])
        switch("third", True)
        bot.get_business_connection.side_effect = TimeoutError()
        with self.assertRaises(ArchiveCaptureInterrupted):
            await message("third", 11)
        self.assertTrue(app.database.connection_info("second")["enabled"])
        switch("third", True)

        async def verify(key):
            await asyncio.sleep(0)
            return connection(key, key == "third")

        bot.get_business_connection.reset_mock()
        bot.get_business_connection.side_effect = verify
        self.assertEqual(
            await asyncio.gather(message("third", 12), message("third", 13)), [VaultCaptureResult.STORED] * 2
        )
        self.assertEqual(bot.get_business_connection.await_count, 2)
        # A temporary network error defers the update; it is not acknowledged
        # and silently lost to the old thirty second conflict cache.
        switch("stale-connection", True)
        bot.get_business_connection.side_effect = [
            TimeoutError(),
            connection("stale-connection", False),
            connection("third", True),
        ]
        self.assertEqual(await message("third", 113), VaultCaptureResult.STORED)
        self.assertFalse(app.database.connection_info("stale-connection")["enabled"])
        self.assertFalse(app.database.connection_info("second")["enabled"])
        self.assertIsNone(await message("second", 9))
        account_actions._put(app.database.connection, account_actions.SETTINGS + "1", dict(ordinary=False))
        switch("third", False)
        switch("fourth", True)
        self.assertEqual(await message("fourth", 14), VaultCaptureResult.STORED)
        self.assertFalse(account_actions.settings(app.archive, 1)["ordinary"])
        # An intervening revocation wins over a stale response from Telegram.
        switch("fifth", True)

        async def revoke(key):
            if key == "fifth":
                switch("fifth", False)
            return connection(key, key == "fifth")

        bot.get_business_connection.side_effect = revoke
        self.assertIsNone(await message("fifth", 15))
        self.assertTrue(app.database.connection_info("fourth")["enabled"])
        self.assertFalse(app.database.connection_info("fifth")["enabled"])
        app.archive.vault_runtime.pause(1)
        switch("fourth", False)
        switch("sixth", True)
        self.assertEqual(await message("sixth", 16), VaultCaptureResult.DENIED)
        self.assertFalse(app.archive.vault_runtime.store.paired_status(1).capture_enabled)
        self.assertFalse(account_actions.settings(app.archive, 1)["ordinary"])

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
            ("document", dict(single, file_name="Файл\x7f.txt"), "application/octet-stream"),
            ("live_photo", live, "application/vnd.threaddock.live-photo"),
        ]
        with patch("archive.vault_runtime.TelegramFiles.stream", stream):
            for seq, (kind, part, mime) in enumerate(cases, 10):
                message = Message.model_validate(original | {"message_id": seq, kind: part})
                self.assertEqual(await service.capture(message, update_id=seq), VaultCaptureResult.STORED, mime)
                self.assertEqual(await service.capture(message, update_id=seq), VaultCaptureResult.REPEATED)
            short = Message.model_validate(original | {"message_id": 25, "live_photo": dict(live, file_size=5)})
            self.assertEqual(await service.capture(short, update_id=25), VaultCaptureResult.PENDING)
        self.assertFalse(list(runtime.files.root.glob("*.part")))
        restored = [self.read_media(path) for path in runtime.files.root.glob("*.age")]
        self.assertCountEqual([row[0]["media"]["mime_type"] for row in restored], [case[2] for case in cases])
        self.assertEqual(
            [
                row[0]["media"]["filename"]
                for row in restored
                if row[0]["media"]["mime_type"] == "application/octet-stream"
            ],
            ["Файл_.txt"],
        )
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

    async def test_incomplete_event_or_deletion_batch_replays_without_duplicates(self):
        import sqlite3
        import time
        from dataclasses import replace
        from unittest.mock import AsyncMock

        from aiogram.types import BusinessMessagesDeleted

        from archive.intake import ArchiveCaptureInterrupted
        from archive.intake import VaultCaptureResult as R
        from archive.service import ArchiveService
        from config import Settings
        from main import intake_must_retry
        from prototypes.private_vault.rehearsal import fixture
        from prototypes.private_vault.sqlite_store import PairedVaultWrites
        from storage.database import Database

        db = Database(self.root / "replay.sqlite3", self.root)
        self.addCleanup(db.close)
        db.save_connection("fixture-routing-1", 1, True, True)
        service = ArchiveService(
            Settings(token="test", data_dir=self.root, business_enabled=True), db, SimpleNamespace(id=11)
        )
        service.repository.ensure_owner(1)
        runtime = self.runtime(service)
        service.use_vault(runtime)
        self.store, self.enrollment = runtime.store, runtime.stack.pairing.enrollment
        self.identities[1] = self.root / "polling.age-key"
        self.enroll(1)
        fixture_msg = fixture(1, sent_at=int(time.time()) - 1)

        def message(i):
            return fixture_msg.model_copy(
                update={"document": None, "caption": None, "text": "fixture body", "message_id": i}
            )

        def saved(kind):
            return runtime.db.execute(
                "SELECT COUNT(*) FROM private_vault_live_history WHERE kind=?", (kind,)
            ).fetchone()[0]

        def retried(error):
            return intake_must_retry(
                SimpleNamespace(exception=error, update=SimpleNamespace(business_message=fixture_msg)), db.error_types
            )

        for result in (TimeoutError(), RuntimeError("private diagnostic payload"), R.TIMEOUT, R.FAILED):
            stub = AsyncMock(side_effect=result) if isinstance(result, Exception) else AsyncMock(return_value=result)
            with patch.object(service, "_ingress", replace(service._ingress, write_vault=stub)):
                with self.assertRaises(ArchiveCaptureInterrupted) as blocked:
                    await service.capture(message(301), update_id=410)
                self.assertTrue(retried(blocked.exception))
                self.assertNotIn("private diagnostic", str(blocked.exception))
        self.assertEqual(saved("initial"), 0)
        for terminal in (R.DENIED, R.UNSUPPORTED, R.EXCLUDED):
            with patch.object(
                service, "_ingress", replace(service._ingress, write_vault=AsyncMock(return_value=terminal))
            ):
                self.assertEqual(await service.capture(message(301), update_id=410), terminal)
        self.assertFalse(retried(ValueError("unrelated-handler-error")))
        with patch.object(
            PairedVaultWrites,
            "append_history",
            side_effect=sqlite3.OperationalError("database temporarily unavailable"),
        ):
            with self.assertRaises(ArchiveCaptureInterrupted):
                await service.capture(message(301), update_id=410)
        self.assertEqual(saved("initial"), 0)
        with patch("archive.account_actions.deliver", side_effect=TimeoutError) as notice:
            for i in (301, 302):
                self.assertEqual(await service.capture(message(i), update_id=i + 109), R.STORED)
                self.assertEqual(await service.capture(message(i), update_id=i + 109), R.REPEATED)
            self.assertEqual(notice.await_count, 2)
        self.assertEqual(saved("initial"), 2)

        event = BusinessMessagesDeleted(
            business_connection_id=fixture_msg.business_connection_id, chat=fixture_msg.chat, message_ids=[301, 302]
        )
        append = PairedVaultWrites.append_history

        def fail_second(writes, record, change, **kwargs):
            if change.kind == "deleted" and saved("deleted") == 1:
                raise sqlite3.OperationalError("second append interrupted")
            return append(writes, record, change, **kwargs)

        with patch.object(PairedVaultWrites, "append_history", fail_second):
            with self.assertRaises(ArchiveCaptureInterrupted) as blocked:
                await service.deleted(event, update_id=414)
            self.assertTrue(retried(blocked.exception))
        self.assertEqual(saved("deleted"), 1)
        self.assertEqual(await service.deleted(event, update_id=414), R.STORED)
        self.assertEqual(await service.deleted(event, update_id=414), R.REPEATED)
        self.assertEqual(saved("deleted"), 2)
        with patch.object(
            service, "_ingress", replace(service._ingress, delete_vault=AsyncMock(return_value=R.DENIED))
        ):
            self.assertEqual(await service.deleted(event, update_id=414), R.DENIED)

    async def test_deleted_file_survives_transfer_failure_and_restarts_once(self):
        import hashlib
        import time

        from archive.intake import VaultCaptureResult as R
        from archive.service import ArchiveService
        from config import Settings
        from prototypes.private_vault.rehearsal import fixture
        from storage.database import Database

        db = Database(self.root / "pending.sqlite3", self.root)
        self.addCleanup(db.close)
        db.save_connection("fixture-routing-1", 1, True, True)
        bot = SimpleNamespace(id=11, token="fixture")
        service = ArchiveService(Settings(token="test", data_dir=self.root, business_enabled=True), db, bot)
        service.repository.ensure_owner(1)
        runtime = self.runtime(service)
        service.use_vault(runtime)
        self.store, self.enrollment = runtime.store, runtime.stack.pairing.enrollment
        self.identities[1] = self.root / "another.age-key"
        self.enroll(1)
        message = fixture(1, sent_at=int(time.time()) - 1)
        marker = "ordinary-retry-file-id"
        payload = b"voice fixture"

        def item(number, **attrs):
            return message.model_copy(
                update={
                    "message_id": number,
                    "caption": "caption only in encrypted event",
                    "document": message.document.model_copy(
                        update={"file_id": marker, "file_size": len(payload), **attrs}
                    ),
                }
            )

        def counts():
            return [
                runtime.db.execute(sql).fetchone()[0]
                for sql in (
                    "SELECT COUNT(*) FROM private_vault_records_v2",
                    "SELECT COUNT(*) FROM private_vault_attachments",
                    "SELECT COUNT(*) FROM private_vault_media_retries WHERE descriptor IS NOT NULL",
                    "SELECT COUNT(*) FROM private_vault_media_retries WHERE descriptor IS NULL",
                )
            ]

        async def broken(_, file, *, size):
            yield b"v"
            raise ConnectionResetError

        async def get_file(file_id):
            self.assertEqual(file_id, marker)
            # Telegram may omit the duplicate size in its getFile result.
            return SimpleNamespace(file_path="fixture", file_size=None)

        async def recovered(**_):
            yield payload

        with patch("archive.vault_runtime.TelegramFiles.stream", broken):
            self.assertEqual(await service.capture(item(10), update_id=10), R.PENDING)
            self.assertEqual(await service.capture(item(10), update_id=10), R.PENDING)
        self.assertEqual(counts(), [1, 0, 1, 0])
        descriptor, due, attempts = runtime.db.execute(
            "SELECT descriptor,due_at,attempts FROM private_vault_media_retries"
        ).fetchone()
        self.assertNotIn(marker.encode(), descriptor)
        self.assertNotIn(b"caption only", descriptor)
        self.assertGreaterEqual(due, int(time.time()))
        self.assertEqual(attempts, 1)
        self.assertFalse(list(runtime.files.root.glob("*.part")))
        # Telegram deletion makes the original version visible; it is not
        # an archive erasure and must not cancel an already authorized file job.
        deletion = SimpleNamespace(
            chat=message.chat, business_connection_id=message.business_connection_id, message_ids=[10]
        )
        self.assertEqual(await service.deleted(deletion, update_id=12), R.STORED)
        self.assertEqual(await service.deleted(deletion, update_id=12), R.REPEATED)
        self.assertEqual(counts(), [2, 0, 1, 0])
        self.assertEqual(
            [
                tuple(row)
                for row in runtime.db.execute("SELECT kind,retained FROM private_vault_live_history ORDER BY position")
            ],
            [("initial", 1), ("deleted", 1)],
        )
        # New process state, same encrypted directory, witness, and authenticated connection.
        runtime.db.close()
        runtime = self.runtime(service)
        service.use_vault(runtime)
        with runtime.db:
            runtime.db.execute("UPDATE private_vault_media_retries SET due_at=0")
        bot.get_file = get_file
        bot.session = SimpleNamespace(
            api=SimpleNamespace(is_local=False, file_url=lambda *_: "fixture"), stream_content=recovered
        )
        self.assertEqual(await runtime.stack.resume_media(service._vault_authorization), R.STORED)
        self.assertIsNone(await runtime.stack.resume_media(service._vault_authorization))
        self.assertEqual(await service.capture(item(10), update_id=10), R.REPEATED)
        self.assertEqual(counts(), [2, 1, 0, 0])
        _, size, digest = self.read_media(next(runtime.files.root.glob("*.age")))
        self.assertEqual((size, digest), (len(payload), hashlib.sha256(payload).hexdigest()))
        # Neither Telegram response declares a length: keep metadata, but never start a download.
        with patch("archive.vault_runtime.TelegramFiles.stream", side_effect=AssertionError):
            self.assertEqual(await service.capture(item(11, file_size=0), update_id=13), R.METADATA_ONLY)
        self.assertEqual(counts(), [3, 1, 0, 1])
        # Another failure then an operator pauses the owner. Never re-fetch it.
        with patch("archive.vault_runtime.TelegramFiles.stream", broken):
            self.assertEqual(await service.capture(item(12), update_id=14), R.PENDING)
        runtime.pause(1)
        self.assertEqual(counts(), [4, 1, 0, 2])
        with patch("archive.vault_runtime.TelegramFiles.stream", side_effect=AssertionError):
            self.assertIsNone(await runtime.stack.resume_media(service._vault_authorization))

    async def test_ordinary_photo_uses_only_small_preview_and_erases_it_with_child(self):
        import asyncio
        import base64
        import time

        from aiogram.types import Message

        from archive import private_thumbnail as thumb
        from archive.intake import VaultCaptureResult
        from archive.service import ArchiveService
        from config import Settings
        from prototypes.private_vault.rehearsal import fixture
        from prototypes.private_vault.timeline_index import (
            before_attachment_erasure,
            consistent,
            history_counter_errors,
        )
        from storage.database import Database

        # A generated 16×16 solid-color MJPEG frame. No external media or service.
        jpeg = base64.b64decode(
            "/9j/4AAQSkZJRgABAgAAAQABAAD//gAQTGF2YzYxLjE5LjEwMQD/2wBDAAgEBAQEBAUFBQUFBQYGBgYGBgYGBgYGBgYHBwcICAgHBwcGBgcHCAgICAkJCQgICAgJCQoKCgwMCwsODg4RERT/xABLAAEBAAAAAAAAAAAAAAAAAAAABAEBAAAAAAAAAAAAAAAAAAAABhABAAAAAAAAAAAAAAAAAAAAABEBAAAAAAAAAAAAAAAAAAAAAP/AABEIABAAEAMBIgACEQADEQD/2gAMAwEAAhEDEQA/AJQCMdf/2Q=="
        )
        db = Database(self.root / "thumb.sqlite3", self.root)
        self.addCleanup(db.close)
        db.save_connection("fixture-routing-1", 1, True, True)
        service = ArchiveService(
            Settings(token="test", data_dir=self.root, business_enabled=True), db, SimpleNamespace(id=11)
        )
        service.repository.ensure_owner(1)
        runtime = self.runtime(service)
        service.use_vault(runtime)
        self.store, self.enrollment = runtime.store, runtime.stack.pairing.enrollment
        self.identities[1] = self.root / "thumb.age-key"
        self.enroll(1)
        msg = fixture(1, sent_at=int(time.time()) - 1).model_dump(exclude_none=True, by_alias=True)
        msg.pop("document")
        media = b"test-original"
        opened = []

        async def streams(_source, file_id, *, size):
            opened.append(file_id)
            if file_id == "small_fixture":
                yield jpeg
            elif file_id == "original_fixture":
                await asyncio.sleep(0.2)
                yield media
            else:
                self.fail("Unexpected file lookup")

        msg["photo"] = [
            {"file_id": "small_fixture", "file_unique_id": "testS", "file_size": len(jpeg), "width": 16, "height": 16},
            {
                "file_id": "original_fixture",
                "file_unique_id": "testL",
                "file_size": len(media),
                "width": 1024,
                "height": 1024,
            },
        ]
        with patch("archive.vault_runtime.TelegramFiles.stream", streams):
            self.assertEqual(
                await service.capture(Message.model_validate(msg), update_id=30), VaultCaptureResult.STORED
            )
        self.assertCountEqual(opened, ["small_fixture", "original_fixture"])
        vault, child, cipher = runtime.db.execute(
            "SELECT vault_id,child_id,ciphertext FROM private_vault_media_thumbs"
        ).fetchone()
        parent = runtime.db.execute(
            "SELECT parent_id FROM private_vault_attachments WHERE record_id=?", (child,)
        ).fetchone()[0]
        record = self.store.get(1, parent, now=int(time.time()))
        sealed = self.decrypt(1, cipher, thumb.info(1, record.ref, child))
        self.assertEqual(base64.b64decode(sealed["data"]), thumb.small_jpeg(jpeg))
        self.assertNotIn(b"Lavc", base64.b64decode(sealed["data"]))
        with self.assertRaises(self.invalid_tag):
            self.decrypt(1, cipher, thumb.info(2, record.ref, child))
        capture = self.decrypt(1, record.ciphertext, record.ref.seal_info(1))
        self.assertNotIn("small_fixture", str(capture))
        self.assertNotIn("original_fixture", str(capture))
        self.assertTrue(consistent(runtime.db))
        self.assertEqual(history_counter_errors(runtime.db), 0)
        with runtime.db:
            before_attachment_erasure(runtime.db, key=(vault, child))
            runtime.db.execute("DELETE FROM private_vault_attachments WHERE vault_id=? AND record_id=?", (vault, child))
        self.assertIsNone(runtime.db.execute("SELECT 1 FROM private_vault_media_thumbs").fetchone())
        self.assertEqual(self.store.media_bytes(vault), 0)
        self.assertTrue(consistent(runtime.db))
        self.assertEqual(history_counter_errors(runtime.db), 0)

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

    async def test_preserving_legacy_retention_neither_truncates_nor_changes_new_capture(self):
        from archive.vault_migrate import migrate

        # The fixture has a 60-second new capture setting; the old owner kept history indefinitely.
        with closing(self.cipher.open_existing(self.source)) as source, source:
            source.execute("UPDATE archive_owners SET retention_days=0 WHERE owner_id=1")
        snapshot = self.migration.source_fingerprint(self.source)
        runtime = self.runtime()
        self.store = runtime.store
        self.enrollment = runtime.stack.pairing.enrollment
        self.identities[1] = self.root / "another.age-key"
        self.enroll(1)
        runtime.pause(1)
        state = runtime.store.paired_status(1)

        async def run(approve=None, *, preserve=True, verify=False, now=NOW + 120):
            with closing(self.cipher.open_existing(self.source, readonly=True)) as source:
                return await migrate(
                    source,
                    self.blobs,
                    runtime,
                    self.age,
                    1,
                    approve,
                    clock=lambda: now,
                    approve_source=plan["source"] if approve else None,
                    preserve_legacy_retention=preserve,
                    verify=verify,
                )

        with self.assertRaisesRegex(ValueError, "past its allowed retention"):
            await run(preserve=False)
        plan = await run()
        unrelated_stage = runtime.files.root / ("stage-" + "0" * 32 + ".part")
        unrelated_stage.write_bytes(b"fixture representing another operation")
        with self.assertRaisesRegex(ValueError, "Source changed"):
            await run(plan["recipient"], preserve=False, now=NOW)
        self.assertFalse(list(runtime.files.root.glob("*.age")))
        self.assertTrue(unrelated_stage.is_file())
        runtime.db.execute(
            """CREATE TEMP TRIGGER fail_import_receipt BEFORE INSERT ON private_vault_imports
               BEGIN SELECT RAISE(ABORT, 'fixture commit failure'); END"""
        )
        with self.assertRaisesRegex(ValueError, "independent erasure witness is unavailable"):
            await run(plan["recipient"])
        self.assertFalse(list(runtime.files.root.glob("*.age")))
        self.assertFalse(runtime.db.execute("SELECT 1 FROM private_vault_records_v2").fetchone())
        self.assertTrue(unrelated_stage.is_file())
        runtime.db.execute("DROP TRIGGER fail_import_receipt")
        self.assertTrue((await run(plan["recipient"]))["published"])
        self.assertTrue((await run(verify=True))["verified"])
        self.assertTrue(unrelated_stage.is_file())
        self.assertIsNone(runtime.db.execute("SELECT DISTINCT expires_at FROM private_vault_records_v2").fetchone()[0])
        (published,) = runtime.files.root.glob("*.age")
        self.assertEqual(published.stat().st_nlink, 1)
        with self.assertRaisesRegex(ValueError, "Missing or changed attachment|verification failed"):
            await run(preserve=False, verify=True, now=NOW)
        self.assertEqual(runtime.store.paired_status(1), state)
        self.assertEqual(self.migration.source_fingerprint(self.source), snapshot)
        self.assertEqual(self.blob_sha(), self.expected_blob_sha)

    async def test_historical_events_publish_without_inventing_a_sender_or_message(self):
        import sqlite3

        from archive.repository import ArchiveRepository
        from archive.vault_migrate import migrate
        from storage.database import Database

        with closing(Database(self.source, self.source.parent, cipher=self.cipher)) as database:
            repo = ArchiveRepository(database)
            chat = next(iter(database.connection.execute("SELECT * FROM archive_chats WHERE owner_id=1")))
            peer = chat["telegram_id"]
            repo.save_connection(chat["connection_id"], 1, True, {"can_reply": True})
            with patch("archive.repository.time.time", return_value=NOW - 10):
                self.assertEqual(repo.delete_messages(1, chat["connection_id"], peer, [987654321], chat["title"]), 1)
            with database.connection:
                repo._update_chat_profile(chat, "Updated profile", "profile_new", NOW - 8, 999)
                database.connection.execute("UPDATE archive_tasks SET status='done'")
            database.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            database.connection.execute("PRAGMA journal_mode=DELETE")
        snapshot = self.migration.source_fingerprint(self.source)

        runtime = self.runtime()
        self.store = runtime.store
        self.enrollment = runtime.stack.pairing.enrollment
        self.identities[1] = self.root / "another.age-key"
        self.enroll(1)
        runtime.pause(1)

        async def run(approve=None, *, include=True, verify=False):
            with closing(self.cipher.open_existing(self.source, readonly=True)) as source:
                return await migrate(
                    source,
                    self.blobs,
                    runtime,
                    self.age,
                    1,
                    approve,
                    clock=lambda: NOW,
                    approve_source=plan["source"] if approve else None,
                    preserve_legacy_retention=True,
                    include_historical_events=include,
                    verify=verify,
                )

        with self.assertRaisesRegex(ValueError, "missing archived version or author"):
            await run(include=False)
        plan = await run()
        self.assertEqual(plan["historical_events"], {"messages": 1, "versions": 0, "events": 2, "media_metadata": 0})
        self.assertTrue((await run(plan["recipient"]))["published"])
        self.assertTrue((await run(verify=True))["verified"])
        decoded = {}
        for row in runtime.db.execute("SELECT * FROM private_vault_records_v2"):
            reference = RecordRef(*row[:6])
            capture = self.decrypt(1, row[6], reference.seal_info(1))["capture"]
            if detail := capture.get("historical_event"):
                self.assertNotIn("sender_id", capture)
                self.assertNotIn("telegram_id", capture)
                decoded[detail["kind"]] = detail
        self.assertEqual(set(decoded), {"unknown_deleted", "profile"})
        self.assertEqual(decoded["unknown_deleted"]["telegram_id"], 987654321)
        self.assertIsNone(decoded["profile"]["telegram_id"])
        self.assertEqual(decoded["profile"]["profile"]["after"]["title"], "Updated profile")
        runtime.author_policy(peer, True)
        row_count = runtime.db.execute("SELECT count(*) FROM private_vault_records_v2").fetchone()[0]
        self.assertLessEqual(row_count, plan["inventory"]["retained"]["versions"])
        self.assertRaises(
            sqlite3.IntegrityError,
            runtime.db.execute,
            "INSERT INTO private_vault_imports SELECT * FROM private_vault_imports",
        )
        self.assertEqual(self.migration.source_fingerprint(self.source), snapshot)

    async def test_startup_reconciles_killed_transfer_before_backup(self):
        from scripts.backup import vault_files
        from tests.test_import_staging import crash_stage

        runtime = self.runtime()
        stage = crash_stage(self.root, runtime.author_key, runtime.witness.lineage, "b" * 32, "publish")
        self.assertTrue(stage.exists())
        with self.assertRaises(ValueError):
            runtime.assert_no_history_stages()
        runtime.db.close()
        reopened = self.runtime()
        reopened.assert_no_history_stages()
        self.assertFalse(stage.exists())
        self.assertFalse(list(reopened.files.root.glob("*.age")))
        self.assertTrue(list(vault_files(self.root)))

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

    async def test_vault_telegram_actions_after_commit_only(self):
        import time
        from unittest.mock import AsyncMock

        from archive import account_actions as actions
        from archive.intake import VaultCaptureResult
        from archive.service import ArchiveService
        from config import Settings
        from prototypes.private_vault.rehearsal import fixture
        from storage.database import Database

        db = Database(self.root / "notices.sqlite3", self.root)
        self.addCleanup(db.close)
        connection = "fixture-routing-1"
        db.save_connection(connection, 1, True, True)
        result = SimpleNamespace(message_id=35)
        bot = SimpleNamespace(
            id=11,
            send_message=AsyncMock(return_value=result),
            get_business_connection=AsyncMock(
                return_value=SimpleNamespace(
                    id=connection,
                    user=SimpleNamespace(id=1),
                    is_enabled=True,
                    rights=SimpleNamespace(can_read_messages=True),
                )
            ),
            read_business_message=AsyncMock(),
            send_document=AsyncMock(return_value=result),
            get_chat=AsyncMock(return_value=SimpleNamespace(id=-100, type="supergroup", is_forum=True, username=None)),
            get_chat_member=AsyncMock(return_value=SimpleNamespace(status="administrator", can_manage_topics=True)),
            get_chat_member_count=AsyncMock(return_value=2),
            create_forum_topic=AsyncMock(return_value=SimpleNamespace(message_thread_id=12)),
        )
        service = ArchiveService(Settings(token="test", data_dir=self.root, business_enabled=True), db, bot)
        repo = service.repository
        repo.ensure_owner(1)
        runtime = self.runtime(service)
        service.use_vault(runtime)
        self.store = runtime.store
        self.enrollment = runtime.stack.pairing.enrollment
        self.identities[1] = self.root / "another.age-key"
        self.enroll(1)
        now = int(time.time())
        base = fixture(1, sent_at=now - 2)
        original = base.model_copy(
            update={
                "from_user": base.from_user.model_copy(update={"id": 101}),
                "document": None,
                "caption": None,
                "text": "original",
            }
        )
        edited = original.model_copy(update={"edit_date": base.date.replace(microsecond=1), "text": "private change"})
        self.assertTrue(actions.settings(service, 1)["notify_enabled"])
        self.assertEqual(await service.capture(original, update_id=10), VaultCaptureResult.STORED)
        bot.send_message.assert_not_awaited()
        self.assertEqual(await service.capture(edited, edited=True, update_id=11), VaultCaptureResult.STORED)
        bot.send_message.assert_awaited_once()
        self.assertNotIn("private change", str(bot.send_message.await_args))
        self.assertEqual(await service.capture(edited, edited=True, update_id=11), VaultCaptureResult.REPEATED)
        bot.send_message.assert_awaited_once()
        deletion = SimpleNamespace(chat=base.chat, business_connection_id=connection, message_ids=[5])
        self.assertEqual(await service.deleted(deletion, update_id=12), VaultCaptureResult.STORED)
        self.assertEqual(bot.send_message.await_count, 2)
        bot.read_business_message.assert_not_awaited()
        repo.update_owner(1, {"keywords": ["fixture"], "read_mode": "selected"})
        actions._put(repo.db, actions.SETTINGS + "1", dict(read=True, selected=[101]))
        token, _ = repo.create_session(1, 120)
        service.group_prompts[1] = (123, now + 60, repo.session(token)["token_hash"])
        self.assertFalse(await actions.select_group(service, 2, 123, -100))
        self.assertFalse(await actions.select_group(service, 1, 999, -100))
        self.assertTrue(await actions.select_group(service, 1, 123, -100))
        self.assertFalse(await actions.select_group(service, 1, 123, -100))

        async def stream(source, file_id, *, size):
            yield b"synthetic document"

        with patch("archive.vault_runtime.TelegramFiles.stream", stream):
            media = base.model_copy(update={"message_id": 6, "from_user": original.from_user})
            self.assertEqual(await service.capture(media, update_id=13), VaultCaptureResult.STORED)
            self.assertEqual(bot.send_message.await_count, 3)
            bot.read_business_message.assert_awaited_once()
            bot.send_document.assert_awaited_once_with(
                chat_id=-100, message_thread_id=12, caption="", document=base.document.file_id
            )
            bot.get_chat_member_count.return_value = 3
            repo.update_owner(1, {"notify_enabled": False})
            self.assertEqual(
                await service.capture(media.model_copy(update={"message_id": 7}), update_id=14),
                VaultCaptureResult.STORED,
            )
            bot.send_document.assert_awaited_once()
            self.assertEqual(bot.send_message.await_count, 3)
        self.assertFalse(repo.db.execute("SELECT 1 FROM archive_messages").fetchone())
        self.assertFalse(repo.db.execute("SELECT 1 FROM state WHERE value LIKE '%private change%'").fetchone())

        from archive.ordinary_history import OrdinaryHistory

        service.history_cache = OrdinaryHistory(repo)
        self.addCleanup(service.history_cache.clear_all)
        repo.update_owner(1, {"notify_enabled": True, "hide_content": False})
        key = actions.SETTINGS + "1"
        actions._put(repo.db, key, {"ordinary": "fixture", "notices": True})
        self.assertTrue(actions.settings(service, 1)["notify_comparison"])
        original = original.model_copy(update={"message_id": 60, "text": "old <value>"})
        edited = edited.model_copy(update={"message_id": 60, "text": "new & value"})
        self.assertEqual(await service.capture(original, update_id=61), VaultCaptureResult.STORED)
        self.assertEqual(await service.capture(edited, edited=True, update_id=62), VaultCaptureResult.STORED)
        notice = bot.send_message.await_args.args[1]
        self.assertIn("old &lt;value&gt;", notice)
        self.assertIn("new &amp; value", notice)
        self.assertFalse(repo.db.execute("SELECT 1 FROM state WHERE value LIKE '%old <value>%'").fetchone())
        actions._put(repo.db, key, {"notices": True})
        service.history_cache.clear(1)
        self.assertFalse(service.history_cache.previews)
        only_new = edited.model_copy(update={"text": "changed privately"})
        self.assertEqual(await service.capture(only_new, edited=True, update_id=63), VaultCaptureResult.STORED)
        notice = bot.send_message.await_args.args[1]
        self.assertNotIn("new &amp; value", notice)
        self.assertIn("changed privately", notice)
        self.assertFalse(service.history_cache.previews)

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
