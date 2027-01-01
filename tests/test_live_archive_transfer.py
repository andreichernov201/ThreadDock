"""Owner admission and recovery for a running, protected history import."""

import asyncio
import hashlib
import json
import time
from contextlib import closing
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from archive.blobs import BlobRef
from archive.config import ArchiveSettings
from archive.intake import ArchiveWriteMode, captured_messages
from archive.private_vault import RecordRef
from archive.private_vault_candidate import CandidateAssets, PrivateVaultCandidateWeb
from archive.private_vault_enrollment import VerifiedVaultSession
from archive.private_vault_paired_http import PairedPrivateVaultWeb
from archive.private_vault_transfer import ACTION, PREFIX, PROTOCOL, LiveHistoryTransfers
from archive.repository import ArchiveRepository
from archive.telegram_identity import TelegramEnvironment, TelegramIdentity, TelegramIdentityError
from archive.vault_runtime import VaultRuntime
from archive.web import create_web_app
from prototypes.private_vault.age_sealer import AgeSealer
from prototypes.private_vault.migration_source import LegacyArchive, MigrationRefused
from prototypes.private_vault.rehearsal import NOW, actor, fixture
from storage.database import Database
from tests.test_archive import signed_data
from tests.test_private_vault_saved_migration import SavedMigrationFixture


class LiveTransferTests(SavedMigrationFixture, IsolatedAsyncioTestCase):
    def queue(self, clock=lambda: NOW):
        return LiveHistoryTransfers(
            self.runtime,
            open_source=lambda: self.cipher.open_existing(self.source, readonly=True),
            age=self.age.executable,
            clock=clock,
        )

    def connected_vault(self):
        db = self.enterContext(closing(Database(self.source, self.source.parent, cipher=self.cipher)))
        service = SimpleNamespace(
            repository=ArchiveRepository(db),
            database=db,
            protected=self.blobs,
            stopping=asyncio.Event(),
            settings=SimpleNamespace(data_dir=self.root, token="fixture-server-key"),
            bot=SimpleNamespace(id=11),
            config=ArchiveSettings(),
            _ingress_mode=lambda _owner: ArchiveWriteMode.VAULT,
        )
        with db.connection:
            db.connection.execute("UPDATE archive_owners SET retention_days=0 WHERE owner_id=1")
        assets = self.root / "assets"
        assets.mkdir()
        (assets / "manifest.sha256").write_text("0" * 64)
        with patch("archive.vault_runtime.CandidateAssets.load", return_value=None):
            self.runtime = VaultRuntime(service, age=self.age.executable, assets=assets)
        service.vault_runtime = self.runtime
        self.addCleanup(self.runtime.db.close)
        self.store = self.runtime.store
        self.enrollment = self.runtime.stack.pairing.enrollment
        self.identities[1] = self.root / "live-owner.age-key"
        self.enroll(1)
        return service

    def protected_source_rows(self):
        source = self.runtime.service.repository.db
        return tuple(
            [tuple(row) for row in source.execute(f"SELECT * FROM archive_{name} ORDER BY id")]
            for name in ("messages", "versions", "events", "media")
        )

    async def test_signed_ranks_merge_with_existing_record_and_retry(self):
        from archive.private_vault import PrivateVaultWriter
        from prototypes.private_vault.hpke_sealer import HpkeSealer
        from prototypes.private_vault.timeline_rehearsal import capture

        source = self.connected_vault().repository.db
        recipient = self.store.paired_recipients_for_capture(1).record
        ref = recipient.record_ref("aaaaaaaaaaaa4aaa8aaaaaaaaaaaaaaa", NOW + 61)
        writer = PrivateVaultWriter(HpkeSealer(), self.store.paired_writes())
        live = capture(1, "new", 1, fixture_time=NOW + 91)
        permit = self.store.prepare_author(ref, 1, NOW + 1)
        writer.publish(writer.prepare(recipient, ref, live, now=NOW + 1), now=NOW + 1, author=permit)
        db = self.runtime.db

        def rows():
            return {row[1]: tuple(row) for row in db.execute("SELECT * FROM private_vault_records_v2")}

        before = rows()
        self.assertEqual(len(before), 1)
        with source:
            source.execute(
                """UPDATE archive_versions SET sequence=CASE WHEN id=(SELECT min(id) FROM archive_versions WHERE owner_id=1) THEN -1 ELSE -2 END,
                changed_at=?, payload=json_remove(json_set(payload,'$.ephemeral',json('false'),'$.archive_edit',json('true')), '$.temporary_kind')
                WHERE owner_id=1""",
                (NOW - 28,),
            )
            source.execute("""UPDATE archive_versions SET payload=json_set(payload,'$.protected',json('false'))
                              WHERE owner_id=1 AND sequence=-2""")
        original = self.protected_source_rows()
        queue = self.queue()
        self.addAsyncCleanup(queue.close)
        self.assertEqual(queue.approve(actor(1, "transfer"), NOW), "queued")
        await queue._task
        self.assertEqual(queue.status(1), "transferred")
        after = rows()
        self.assertEqual(len(after), 3)
        self.assertTrue(before.items() <= after.items())
        order = {}
        for key in after.keys() - before.keys():
            row = after[key]
            record = RecordRef(*row[:6])
            payload = self.decrypt(1, row[6], record.seal_info(1))["capture"]["payload"]
            self.assertIsNone(payload["temporary_kind"])
            self.assertIs(payload["protected"], payload["legacy_import"]["sequence"] == -1)
            meta = payload["legacy_import"]
            order[meta["position_from_latest"]] = meta["sequence"]
        self.assertEqual(order, {0: -1, 1: -2})
        self.assertEqual(queue.approve(actor(1, "transfer"), NOW), "transferred")
        self.assertEqual(rows(), after)
        self.assertEqual(db.execute("SELECT count(*) FROM private_vault_attachments").fetchone()[0], 1)
        self.assertEqual(self.protected_source_rows(), original)
        self.assertEqual(self.blob_sha(), self.expected_blob_sha)

    async def test_bad_older_version_refuses_staged_media_without_disclosure(self):
        source = self.connected_vault().repository.db
        queue = self.queue()
        self.addAsyncCleanup(queue.close)
        for expression, code in (
            ("sequence=-9007199254740992", "sequence"),
            ("sequence=1.5", "sequence"),
            ("sequence='secret-marker'", "sequence"),
            ("sequence=NULL,payload=json_remove(payload,'$.temporary_kind')", "temporary_kind"),
            ("payload=json_remove(payload,'$.protected')", "flags"),
            ("payload=json_set(payload,'$.protected',json('true'),'$.ephemeral',0)", "flags"),
        ):
            with self.subTest(expression=expression), source:
                source.execute(
                    f"UPDATE archive_versions SET {expression} WHERE id=(SELECT min(id) FROM archive_versions WHERE owner_id=1)"
                )
            with self.assertLogs("archive.private_vault_transfer", level="WARNING") as logs:
                self.assertEqual(queue.approve(actor(1, "transfer"), NOW), "queued")
                await queue._task
            self.assertRegex(
                logs.records[-1].getMessage(), rf"^archive_transfer blocked code=legacy_{code} count=[1-9][0-9]*$"
            )
            self.assertEqual(queue.status(1), "blocked")
            for table in ("private_vault_records_v2", "private_vault_imports", "private_vault_attachments"):
                self.assertIsNone(self.runtime.db.execute(f"SELECT 1 FROM {table}").fetchone())
            self.assertFalse(list(self.runtime.files.root.iterdir()))

    async def test_signed_request_queue_is_idempotent_and_does_not_pause_capture(self):
        service = self.connected_vault()
        queue = self.runtime.history_transfer = self.queue()
        self.addAsyncCleanup(queue.close)
        # Legacy archive settings could retain an event and its file descriptor
        # without staging any bytes. Mix those rows with one authentic saved copy.
        db = service.repository.db
        with db:
            message = db.execute("SELECT id FROM archive_messages WHERE owner_id=1").fetchone()[0]
            for index, status in enumerate(("staged", "protected", "remote"), 1):
                filename = f"synthetic-{status}.txt"
                descriptor = {
                    "file_id": f"old-locator-{index}",
                    "unique_id": f"old-object-{index}",
                    "filename": filename,
                    "kind": "document",
                    "mime_type": "text/plain",
                    "size": index,
                }
                db.execute(
                    """INSERT INTO archive_media
                       (id,owner_id,message_id,file_id,unique_id,kind,filename,mime_type,size,
                        protected,ephemeral,created_at,status)
                       VALUES (?,1,?,?,?,'document',?,'text/plain',?,1,1,?,?)""",
                    (
                        f"{index:032x}",
                        message,
                        descriptor["file_id"],
                        descriptor["unique_id"],
                        filename,
                        index,
                        NOW - 29,
                        status,
                    ),
                )
                db.execute(
                    """UPDATE archive_versions SET payload=json_insert(payload,'$.media[#]',json(?))
                       WHERE owner_id=1 AND message_id=?""",
                    (json.dumps(descriptor), message),
                )
        before, enrollment = self.protected_source_rows(), self.store.paired_status(1)
        claims = {owner: signed_data(service.settings.token, user_id=owner) for owner in (1, 2)}

        claims[1] = signed_data(service.settings.token, user='{"id":1,"language_code":"en-US"}')

        def synthetic(raw, *, bot_id, environment=TelegramEnvironment.PRODUCTION):
            for owner, assertion in claims.items():
                if raw == assertion and environment is TelegramEnvironment.PRODUCTION:
                    return TelegramIdentity(bot_id, owner, int(time.time()), environment)
            raise TelegramIdentityError("Fixture signature rejected")

        self.enterContext(patch("archive.web.verify_telegram_identity", side_effect=synthetic))
        self.enterContext(patch("archive.private_vault_http_access.verify_telegram_identity", side_effect=synthetic))
        candidate = PrivateVaultCandidateWeb(
            CandidateAssets(b"", b"", b"", ""), SimpleNamespace(view=lambda _: None), None
        )
        app = create_web_app(service, paired_vault=PairedPrivateVaultWeb(self.enrollment), vault_candidate=candidate)
        async with TestClient(TestServer(app)) as client:
            credentials = {}
            for owner, init_data in claims.items():
                async with client.post("/api/auth", json={"init_data": init_data}) as response:
                    self.assertEqual(response.status, 200)
                    login = await response.json()
                    if owner == 1:
                        self.assertEqual(login["language"], "en")
                    credentials[owner] = {
                        "Authorization": "Bearer " + login["token"],
                        "X-CSRF-Token": login["csrf"],
                    }

            url = "/api/private-vault/v2/preferences"
            prefs = {"protocol": "threaddock.account.preferences.v1", "init_data": claims[1], "auto_lock": 900}
            for data, user, expected in (
                (prefs, 2, 401),
                (prefs | {"auto_lock": True}, 1, 400),
                (prefs | {"owner_id": 2}, 1, 400),
                (prefs, 1, 200),
            ):
                async with client.post(url, json=data, headers=credentials[user]) as response:
                    self.assertEqual(response.status, expected)
            self.assertEqual(service.repository.owner(1)["auto_lock"], 900)
            self.assertNotEqual(service.repository.owner(2)["auto_lock"], 900)

            async def submit(path, owner=1, *, identity=None, expected=200, **fields):
                body = {"protocol": PROTOCOL, "init_data": claims[identity or owner]} | fields
                async with client.post(PREFIX + path, json=body, headers=credentials[owner]) as response:
                    self.assertEqual(response.status, expected)
                    return await response.json()

            self.assertEqual(await submit("/status"), {"status": "pending", "can_start": True})
            self.assertIsNone(queue._task)
            await submit("/start", owner=2, identity=1, action=ACTION, expected=401)
            await submit("/start", owner=1, owner_id=2, action=ACTION, expected=400)
            await submit("/start", owner=1, action="start", expected=400)
            self.assertIsNone(queue._task)
            self.assertEqual(await submit("/start", action=ACTION, expected=202), {"status": "queued"})
            await queue._task
            self.assertEqual(await submit("/status"), {"status": "transferred", "can_start": False})
            self.assertEqual(await submit("/start", action=ACTION), {"status": "transferred"})
        self.assertEqual(self.protected_source_rows(), before)
        self.assertEqual(self.blob_sha(), self.expected_blob_sha)
        self.assertTrue(enrollment.capture_enabled)
        self.assertEqual(self.store.paired_status(1), enrollment)
        self.assertEqual(self.runtime.db.execute("SELECT count(*) FROM private_vault_imports").fetchone()[0], 1)
        self.assertEqual(self.runtime.db.execute("SELECT count(*) FROM private_vault_attachments").fetchone()[0], 1)
        self.assertIsNone(
            self.runtime.db.execute("SELECT DISTINCT expires_at FROM private_vault_records_v2").fetchone()[0]
        )
        payloads = []
        for row in self.runtime.db.execute("SELECT * FROM private_vault_records_v2"):
            ref = RecordRef(*row[:6])
            payloads.append(self.decrypt(1, row[6], ref.seal_info(1))["capture"]["payload"])
        self.assertEqual(len(payloads), 2)
        self.assertTrue(
            all("file_id" not in media and "unique_id" not in media for p in payloads for media in p["media"])
        )
        latest = next(p for p in payloads if p["legacy_import"]["position_from_latest"] == 0)
        metadata = latest["legacy_import"]["media_metadata"]
        self.assertEqual(len(metadata), 4)
        self.assertEqual(
            {m["status"] for m in metadata if not m["copied_bytes"]},
            {"staged", "protected", "remote"},
        )
        for media in metadata:
            self.assertNotIn("file_id", media)
            self.assertNotIn("unique_id", media)
            self.assertEqual("attachment_record_id" in media, media["copied_bytes"])
            self.assertTrue(media["protected"] and media["ephemeral"])
        (saved,) = [m for m in metadata if m["copied_bytes"]]
        attachment = self.store.get_attachment(1, saved["attachment_record_id"], now=NOW)
        encoded = self.runtime.files.path(attachment).read_bytes()
        # Match the raw file section via the stream's authenticated metadata,
        # not a copy of the input ciphertext or a generic nonempty check.
        plaintext = self.command(self.age.executable, "-d", "-i", self.identities[1], data=encoded).stdout
        self.assertEqual(hashlib.sha256(plaintext[-self.size :]).hexdigest(), self.plaintext_sha)

    async def test_transfer_exact_legacy_inventory_with_one_remote_file(self):
        service = self.connected_vault()
        repo = service.repository
        (template,) = captured_messages(
            fixture(1, sent_at=NOW - 30),
            owner_id=1,
            edited=False,
            update_id=100,
            author_excluded=lambda _: False,
        )
        media = template["payload"]["media"]
        expected_digests = {self.plaintext_sha}
        with patch("archive.repository.time.time", return_value=NOW - 20):
            for index in range(149):
                telegram_id = 1000 + index
                payload = template["payload"] | {"media": media if index < 26 else []}
                message_id = repo.ingest(
                    **(template | {"telegram_id": telegram_id, "payload": payload, "update_id": telegram_id})
                )
                repo.delete_messages(
                    1,
                    template["connection_id"],
                    template["source_chat_id"],
                    [telegram_id],
                    template["title"],
                    template["username"],
                )
                if index >= 26:
                    continue
                identifier = repo.db.execute(
                    "SELECT id FROM archive_media WHERE owner_id=1 AND message_id=?", (message_id,)
                ).fetchone()[0]
                with repo.db:
                    if index == 25:
                        repo.db.execute("UPDATE archive_media SET status='remote' WHERE id=?", (identifier,))
                    else:
                        data = f"synthetic attachment {telegram_id}".encode()
                        expected_digests.add(hashlib.sha256(data).hexdigest())
                        ref = BlobRef(1, identifier, len(data))
                        copied = self.blobs.write_stream(ref, iter((data,)))
                        repo.db.execute(
                            "UPDATE archive_media SET status='ready',size=?,local_path=? WHERE id=?",
                            (len(data), copied.relative, identifier),
                        )
        with repo.db:
            repo.db.execute("UPDATE archive_tasks SET status='done' WHERE owner_id=1")
        before = self.protected_source_rows()
        legacy = LegacyArchive.in_place(repo.db, historical_events=True)
        inventory = legacy.inventory(1).retained
        self.assertEqual((inventory.versions, inventory.media_metadata), (151, 27))
        with self.assertRaisesRegex(MigrationRefused, "without verified local saved bytes"):
            LegacyArchive(repo.db, saved_bytes=True, shared_owner_state=True, historical_events=True).inventory(1)
        queue = self.queue()
        self.addAsyncCleanup(queue.close)
        self.assertEqual(queue.approve(actor(1, "transfer"), NOW), "queued")
        await queue._task
        self.assertEqual(queue.status(1), "transferred")
        vault = self.runtime.db
        self.assertEqual(vault.execute("SELECT count(*) FROM private_vault_records_v2").fetchone()[0], 151)
        objects = vault.execute("SELECT record_id FROM private_vault_attachments").fetchall()
        self.assertEqual(len(objects), 26)
        actual_digests = set()
        for (identifier,) in objects:
            stored = self.store.get_attachment(1, identifier, now=NOW)
            _, _, digest = self.read_media(self.runtime.files.path(stored))
            actual_digests.add(digest)
        self.assertEqual(actual_digests, expected_digests)
        self.assertEqual(queue.approve(actor(1, "transfer"), NOW), "transferred")
        self.assertEqual(self.protected_source_rows(), before)

    async def test_unavailable_never_substitutes_for_claimed_saved_copy(self):
        service = self.connected_vault()
        queue = self.queue()
        self.addAsyncCleanup(queue.close)
        db = service.repository.db
        with db:
            db.execute("UPDATE archive_media SET local_path=NULL WHERE id=?", (self.ref.identifier,))
        before = self.protected_source_rows()
        with self.assertLogs("archive.private_vault_transfer", level="WARNING") as logs:
            self.assertEqual(queue.approve(actor(1, "transfer"), NOW), "queued")
            await queue._task
        self.assertRegex(logs.records[-1].getMessage(), r"^archive_transfer blocked code=legacy_attachment count=\d+$")
        self.assertEqual(queue.status(1), "blocked")
        self.assertEqual(self.protected_source_rows(), before)
        self.assertIsNone(self.runtime.db.execute("SELECT 1 FROM private_vault_imports").fetchone())
        self.assertIsNone(self.runtime.db.execute("SELECT 1 FROM private_vault_records_v2").fetchone())

    async def test_record_count_limit_has_its_own_code(self):
        self.connected_vault()
        queue = self.queue()
        self.addAsyncCleanup(queue.close)
        with (
            patch("archive.vault_migrate.MAX_LIVE_RECORDS", 1),
            self.assertLogs("archive.private_vault_transfer", level="WARNING") as logs,
        ):
            self.assertEqual(queue.approve(actor(1, "transfer"), NOW), "queued")
            await queue._task
        self.assertRegex(
            logs.records[-1].getMessage(), r"^archive_transfer blocked code=legacy_record_limit count=\d+$"
        )
        self.assertEqual(queue.status(1), "blocked")
        self.assertIsNone(self.runtime.db.execute("SELECT 1 FROM private_vault_imports").fetchone())

    async def test_restarts_resume_approval_but_changed_consent_blocks_publication(self):
        self.connected_vault()
        first = self.queue()
        self.assertEqual(first.approve(actor(1, "transfer"), NOW), "queued")
        await first.close()
        resumed = self.queue()
        self.addAsyncCleanup(resumed.close)
        self.assertEqual(resumed.status(1), "queued")
        seal = AgeSealer.seal_stream

        async def change(sealer, *args, **kwargs):
            self.runtime.pause(1)
            return await seal(sealer, *args, **kwargs)

        with patch.object(AgeSealer, "seal_stream", change):
            resumed.kick()
            await resumed._task
        self.assertEqual(resumed.status(1), "blocked")
        self.assertIsNone(self.runtime.db.execute("SELECT 1 FROM private_vault_imports").fetchone())
        self.assertIsNone(self.runtime.db.execute("SELECT 1 FROM private_vault_records_v2").fetchone())
        self.assertFalse(list(self.runtime.files.root.glob("*.age")))

        self.assertEqual(resumed.approve(actor(1, "transfer"), NOW), "queued")
        await resumed._task
        self.assertEqual(resumed.status(1), "transferred")

    async def test_cancelled_staging_resumes_without_leaving_published_objects(self):
        self.connected_vault()
        queue = self.queue()
        entered = asyncio.Event()

        async def hold(*_args, **_kwargs):
            entered.set()
            await asyncio.Event().wait()

        with patch.object(AgeSealer, "seal_stream", hold):
            self.assertEqual(queue.approve(actor(1, "transfer"), NOW), "queued")
            async with asyncio.timeout(5):
                await entered.wait()
            self.assertEqual(queue.status(1), "working")
            await queue.close()
        self.assertIsNone(self.runtime.db.execute("SELECT 1 FROM private_vault_imports").fetchone())
        self.assertFalse(list(self.runtime.files.root.glob("*.age")))
        self.assertFalse(list(self.root.glob(".td-vault-import-*")))
        resumed = self.queue()
        self.addAsyncCleanup(resumed.close)
        resumed.kick()
        await resumed._task
        self.assertEqual(resumed.status(1), "transferred")
        self.assertEqual(self.runtime.db.execute("SELECT count(*) FROM private_vault_imports").fetchone()[0], 1)

    async def test_expiry_during_live_staging_prevents_publication(self):
        service = self.connected_vault()
        with service.repository.db:
            service.repository.db.execute("UPDATE archive_owners SET retention_days=1 WHERE owner_id=1")
        deadline = NOW - 30 + 86400
        now = deadline - 2
        queue = self.queue(lambda: now)
        self.addAsyncCleanup(queue.close)
        old = self.protected_source_rows()
        seal = AgeSealer.seal_stream

        async def just_expired(sealer, *args, **kwargs):
            nonlocal now
            receipt = await seal(sealer, *args, **kwargs)
            now = deadline
            return receipt

        with patch.object(AgeSealer, "seal_stream", just_expired):
            self.assertEqual(queue.approve(VerifiedVaultSession(1, "1" * 64, now + 60), now), "queued")
            await queue._task
        self.assertEqual(queue.status(1), "blocked")
        self.assertEqual(self.protected_source_rows(), old)
        self.assertIsNone(self.runtime.db.execute("SELECT 1 FROM private_vault_records_v2").fetchone())
        self.assertFalse(list(self.runtime.files.root.glob("*.age")))

    async def test_in_place_source_mutations_block_even_unchanged_counts_and_ids(self):
        service = self.connected_vault()
        queue = self.queue()
        self.addAsyncCleanup(queue.close)
        db = service.repository.db
        seal = AgeSealer.seal_stream
        with db:
            db.execute("UPDATE archive_owners SET retention_days=30 WHERE owner_id=1")
            db.execute("UPDATE archive_messages SET favorite=1 WHERE owner_id=1")
        sender = db.execute("SELECT sender_id FROM archive_messages WHERE owner_id=1").fetchone()[0]
        for sql in (
            "UPDATE archive_messages SET favorite=0 WHERE owner_id=1",
            "UPDATE archive_chats SET muted=1 WHERE owner_id=1",
            "INSERT INTO archive_message_aliases SELECT 99999,owner_id,id FROM archive_messages WHERE owner_id=1 LIMIT 1",
            f"INSERT INTO archive_author_optouts VALUES ({sender},1760000000)",
        ):

            async def mutate(sealer, *args, **kwargs):
                with db:
                    db.execute(sql)
                return await seal(sealer, *args, **kwargs)

            with self.subTest(operation=sql.split()[1]), patch.object(AgeSealer, "seal_stream", mutate):
                self.assertEqual(queue.approve(actor(1, "transfer"), NOW), "queued")
                await queue._task
                self.assertEqual(queue.status(1), "blocked")
                self.assertIsNone(self.runtime.db.execute("SELECT 1 FROM private_vault_imports").fetchone())
                self.assertFalse(list(self.runtime.files.root.glob("*.age")))
        with db:
            db.execute("DELETE FROM archive_author_optouts WHERE sender_id=?", (sender,))
        self.assertEqual(queue.approve(actor(1, "transfer"), NOW), "queued")
        await queue._task
        self.assertEqual(queue.status(1), "transferred")
        expiries = self.runtime.db.execute("SELECT expires_at FROM private_vault_records_v2").fetchall()
        self.assertTrue(expiries and all(row[0] is not None for row in expiries))

    async def test_resumed_approval_does_not_replace_original_source_commitment(self):
        service = self.connected_vault()
        queue = self.queue()
        entered = asyncio.Event()

        async def hold(*_args, **_kwargs):
            entered.set()
            await asyncio.Event().wait()

        with patch.object(AgeSealer, "seal_stream", hold):
            self.assertEqual(queue.approve(actor(1, "transfer"), NOW), "queued")
            async with asyncio.timeout(5):
                await entered.wait()
            await queue.close()
        with service.repository.db:
            service.repository.db.execute("UPDATE archive_messages SET favorite=1 WHERE owner_id=1")
        resumed = self.queue()
        self.addAsyncCleanup(resumed.close)
        resumed.kick()
        await resumed._task
        self.assertEqual(resumed.status(1), "blocked")
        self.assertIsNone(self.runtime.db.execute("SELECT 1 FROM private_vault_imports").fetchone())

    async def test_wal_pressure_cancels_even_without_next_attachment_block(self):
        from archive.import_source_snapshot import TransferBudget
        from archive.private_vault_enrollment import VaultAccessDenied

        service = self.connected_vault()
        queue = self.queue()
        self.addAsyncCleanup(queue.close)
        entered = asyncio.Event()
        original = TransferBudget.check

        async def hold(*_args, **_kwargs):
            entered.set()
            await asyncio.Event().wait()

        def pressure(budget):
            if entered.is_set():
                budget.pressure = True
                raise VaultAccessDenied("Synthetic WAL pressure")
            return original(budget)

        with patch.object(AgeSealer, "seal_stream", hold), patch.object(TransferBudget, "check", pressure):
            self.assertEqual(queue.approve(actor(1, "transfer"), NOW), "queued")
            async with asyncio.timeout(5):
                await queue._task
        self.assertEqual(queue.status(1), "blocked")
        self.assertIsNone(self.runtime.db.execute("SELECT 1 FROM private_vault_imports").fetchone())
        self.assertFalse(list(self.root.glob(".td-vault-import-*")))
        self.assertFalse(service.repository.db.in_transaction)

    async def test_changed_erasure_head_blocks_staging_and_optout_cannot_reimport(self):
        service = self.connected_vault()
        queue = self.queue()
        self.addAsyncCleanup(queue.close)
        seal = AgeSealer.seal_stream

        async def change_head(sealer, *args, **kwargs):
            # Simulate an independently advanced witness; ordinary author
            # commands are now fenced while a stage is on disk.
            from uuid import uuid4

            from prototypes.private_vault.author_policy import AuthorLedger
            from prototypes.private_vault.erasure_authority import ErasureIntent

            runtime = self.runtime
            sender = 987654321
            intent = ErasureIntent(
                uuid4().hex,
                runtime.head().sequence,
                "author-optout",
                NOW,
                AuthorLedger(runtime.db, runtime.author_key).exclusion(sender),
                runtime.store.author_status(sender).revision,
            )
            receipt = runtime.witness.apply_stopped(
                runtime.witness.sign(intent), runtime.db, runtime.files, author_key=runtime.author_key, now=NOW
            )
            runtime.pin(receipt.checkpoint)
            return await seal(sealer, *args, **kwargs)

        with patch.object(AgeSealer, "seal_stream", change_head):
            self.assertEqual(queue.approve(actor(1, "transfer"), NOW), "queued")
            await queue._task
        self.assertEqual(queue.status(1), "blocked")
        self.assertIsNone(self.runtime.db.execute("SELECT 1 FROM private_vault_imports").fetchone())
        self.assertEqual(queue.approve(actor(1, "transfer"), NOW), "queued")
        await queue._task
        self.assertEqual(queue.status(1), "transferred")
        author = service.repository.db.execute("SELECT sender_id FROM archive_messages WHERE owner_id=1").fetchone()[0]
        self.runtime.author_policy(author, True)
        service.repository.set_author_optout(author, True)
        self.assertIsNone(self.runtime.db.execute("SELECT 1 FROM private_vault_records_v2").fetchone())
        self.assertFalse(list(self.runtime.files.root.glob("*.age")))
        self.assertEqual(queue.approve(actor(1, "transfer"), NOW), "transferred")
        self.assertIsNone(self.runtime.db.execute("SELECT 1 FROM private_vault_records_v2").fetchone())

    async def test_author_fence_cancels_staging_and_keeps_scope_until_cleanup(self):
        from archive.import_staging import AUTHOR_ERASURE, author_erasure_pending
        from archive.private_vault_enrollment import VaultAccessDenied

        service = self.connected_vault()
        queue = self.queue()
        self.addAsyncCleanup(queue.close)
        sender = service.repository.db.execute("SELECT sender_id FROM archive_messages WHERE owner_id=1").fetchone()[0]
        entered = asyncio.Event()

        async def hold(*_args, **_kwargs):
            entered.set()
            await asyncio.Event().wait()

        with patch.object(AgeSealer, "seal_stream", hold):
            self.assertEqual(queue.approve(actor(1, "transfer"), NOW), "queued")
            async with asyncio.timeout(5):
                await entered.wait()
            async with queue.erasure_guard(sender, True) as owners:
                self.assertIn(1, owners)
                self.assertTrue(author_erasure_pending(service.repository.db))
                self.assertIsNone(self.runtime.stack.ingress.mode_for(1))
                self.assertFalse(list(self.root.glob(".td-vault-import-*")))
                self.assertTrue(queue._task.done())
                with self.assertRaises(VaultAccessDenied):
                    queue.approve(actor(1, "transfer"), NOW)
                self.runtime.author_policy(sender, True)
                service.repository.set_author_optout(sender, True)
                service.blobs = self.blobs.root / "blobs"
                service.prefetch_cache = self.blobs.root / "cache"
                self.blobs.encrypted_path(self.ref).unlink()
        self.assertFalse(author_erasure_pending(service.repository.db))
        self.assertIsNone(
            service.repository.db.execute("SELECT 1 FROM state WHERE key=?", (AUTHOR_ERASURE + str(sender),)).fetchone()
        )
        self.assertEqual(queue.status(1), "none")

    async def test_interrupted_author_witness_requires_manual_reconciliation(self):
        from archive.import_staging import author_erasure_pending

        service = self.connected_vault()
        queue = self.queue()
        self.addAsyncCleanup(queue.close)
        sender = service.repository.db.execute("SELECT sender_id FROM archive_messages WHERE owner_id=1").fetchone()[0]
        with self.assertRaises(OSError):
            async with queue.erasure_guard(sender, True):
                with patch.object(self.runtime, "pin", side_effect=OSError("synthetic interrupted checkpoint")):
                    self.runtime.author_policy(sender, True)
        self.assertTrue(author_erasure_pending(service.repository.db))
        self.assertIsNone(self.runtime.stack.ingress.mode_for(1))
        self.runtime.db.close()
        with patch("archive.vault_runtime.CandidateAssets.load", return_value=None), self.assertRaises(ValueError):
            VaultRuntime(service, age=self.age.executable, assets=self.root / "assets")
        self.assertTrue(author_erasure_pending(service.repository.db))
