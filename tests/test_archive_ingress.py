import asyncio
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher, Router
from aiogram.types import BusinessConnection, Update

from archive.intake import ArchiveIngressRouting, ArchiveWriteMode, VaultCaptureResult
from archive.private_vault import PrivateVaultWriter
from archive.private_vault_enrollment import VaultEnrollment
from handlers.archive import archive_deleted, archive_edit, archive_message
from handlers.business import connection_changed
from handlers.links import handle_links
from prototypes.private_vault.intake_adapter import VaultIntakeBinding, VaultTextIntake
from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA, SQLiteVaultStore
from services.application import Application
from tests.support import DatabaseFixture
from tests.test_private_vault_enrollment import NOW, FixtureSealer, session

VAULT_TEXT = "Private fixture message: do not persist this outside the vault"
VAULT_EDIT = "Private fixture edit: do not index this outside the vault"
DENIED_TEXT = "Refused fixture plaintext: never persist me"
ATTACHMENT_TOKEN = "private-fixture-file-id-never-write"
SAFE_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"


class RecordingSealer(FixtureSealer):
    before_seal = None

    def seal(self, public_key, plaintext, *, info=b""):
        if self.before_seal is not None:
            self.before_seal()
        return super().seal(public_key, plaintext, info=info)


class ArchiveIngressFixture(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.private_path = self.root / "vault-fixture.sqlite3"
        self.private = sqlite3.connect(self.private_path)
        self.addCleanup(self.private.close)
        self.private.execute("PRAGMA journal_mode=WAL")
        self.private.executescript(EXPERIMENT_SCHEMA)
        self.routing_key = b"r" * 32
        self.store = SQLiteVaultStore(self.private, author_key=self.routing_key)
        self.store.initialize_author_policy()
        self.clock = NOW
        self.mode = {
            10: ArchiveWriteMode.LEGACY,
            20: ArchiveWriteMode.VAULT,
            30: ArchiveWriteMode.VAULT,
        }
        self.bindings = {
            20: VaultIntakeBinding("conn-20", frozenset({120}), 1),
            30: VaultIntakeBinding("conn-30", frozenset({130}), 1),
        }
        self.configure_writer()
        self.adapter = self.build_adapter()
        self.bot = Bot(self.settings.token)
        self.addAsyncCleanup(self.bot.session.close)
        self.app = Application(
            self.settings,
            self.database,
            self.bot,
            None,
            archive_ingress=self.routing(),
        )
        self.dispatcher = Dispatcher(app=self.app)
        archive_router, business_router, download_router = Router(), Router(), Router()
        archive_router.business_message.register(archive_message)
        archive_router.edited_business_message.register(archive_edit)
        archive_router.deleted_business_messages.register(archive_deleted)
        business_router.business_connection.register(connection_changed)
        download_router.business_message.register(handle_links)
        self.dispatcher.include_routers(archive_router, business_router, download_router)

        for owner in (10, 20, 30, 40):
            # Old consent must not be used as permission to fall back.
            repo = self.app.archive.repository
            repo.ensure_owner(owner)
            repo.update_owner(owner, {"enabled": True, "paused": False})

        self.vault_session = session(20, now=NOW - 1)
        self.enabled = self.enroll_owner()

    def configure_writer(self):
        self.sealer = RecordingSealer()
        self.writer = PrivateVaultWriter(self.sealer, self.store)

    def routing(self):
        return ArchiveIngressRouting(self.mode.get, self.write, text_timeout_seconds=1)

    def enroll_owner(self):
        enrollment = VaultEnrollment(self.store, self.sealer)
        challenge = enrollment.begin_enrollment(self.vault_session, "fixture-owner-recipient", now=NOW - 1)
        proof = enrollment.confirm(
            self.vault_session,
            challenge.ref.challenge_id,
            "enroll",
            self.sealer.answer(challenge),
            now=NOW - 1,
        )
        return enrollment.set_capture(
            self.vault_session,
            expected_epoch=0,
            enabled=True,
            retention_seconds=300,
            proof_id=proof.challenge_id,
            now=NOW - 1,
        )

    def build_adapter(self):
        return VaultTextIntake(self.store, self.writer, self.bindings, self.routing_key, clock=lambda: self.clock)

    async def write(self, item, authorize):
        return await self.adapter(item, authorize)

    def message(self, owner, text, *, connection=None, **changes):
        return {
            "message_id": owner + 1,
            "business_connection_id": connection or f"conn-{owner}",
            "date": NOW,
            "chat": {"id": 100 + owner, "type": "private", "first_name": f"Fixture peer {owner}"},
            "from": {"id": 100 + owner, "first_name": "Fixture", "is_bot": False},
            "text": text,
        } | changes

    async def feed(self, update_id, kind, value):
        update = Update.model_validate({"update_id": update_id, kind: value}, context={"bot": self.bot})
        await self.dispatcher.feed_update(self.bot, update)

    async def connect(self, owner, *, identifier=None, enabled=True):
        await self.feed(
            500 + owner,
            "business_connection",
            {
                "id": identifier or f"conn-{owner}",
                "user": {"id": owner, "first_name": "Fixture owner", "is_bot": False},
                "user_chat_id": owner,
                "date": NOW,
                "is_enabled": enabled,
                "rights": {"can_reply": True},
            },
        )

    def private_payloads(self):
        rows = list(self.private.execute("SELECT ciphertext FROM private_vault_records_v2"))
        return [self.sealer.payloads[row[0]]["capture"] for row in rows]

    def assert_no_plaintext(self, *markers):
        for db in (self.database.connection, self.private):
            visible = "\n".join(db.iterdump())
            for marker in markers:
                self.assertNotIn(marker, visible)
        for prefix in (self.database_name, self.private_path.name):
            for path in self.root.glob(prefix + "*"):
                raw = path.read_bytes()
                for marker in markers:
                    self.assertNotIn(marker.encode(), raw)

    def assert_no_legacy_vault_writes(self):
        for name in (
            "archive_chats",
            "archive_messages",
            "archive_versions",
            "archive_search",
            "archive_media",
            "archive_events",
            "archive_tasks",
            "archive_connection_details",
            "archive_current_connections",
        ):
            with self.subTest(table=name):
                self.assertEqual(
                    self.database.connection.execute(f"SELECT count(*) FROM {name} WHERE owner_id!=10").fetchone()[0],
                    0,
                )


class ArchiveIngressTests(ArchiveIngressFixture):
    async def test_dispatcher_routes_legacy_and_vault_text_edit_and_replay_separately(self):
        for owner in (10, 20):
            await self.connect(owner)
        await self.feed(1, "business_message", self.message(10, "Legacy fixture is indexed"))
        first = self.message(20, VAULT_TEXT + " " + SAFE_URL)
        await self.feed(2, "business_message", first)
        await self.feed(3, "edited_business_message", first | {"text": VAULT_EDIT, "edit_date": NOW + 1})

        self.adapter = self.build_adapter()
        await self.feed(2, "business_message", first)
        payloads = {event["edited_update"]: event for event in self.private_payloads()}
        self.assertEqual(len(self.private_payloads()), 2)
        self.assertEqual(payloads[False]["payload"]["body"], first["text"])
        self.assertEqual(payloads[True]["payload"]["body"], VAULT_EDIT)
        self.assertEqual(payloads[True]["changed_at"], NOW + 1)
        self.assertEqual(
            self.database.connection.execute("SELECT body FROM archive_search WHERE archive_search MATCH 'Legacy'")
            .fetchone()[0]
            .strip(),
            "Legacy fixture is indexed",
        )
        jobs = self.database.connection.execute("SELECT business_id,url FROM jobs").fetchall()
        self.assertEqual([tuple(job) for job in jobs], [("conn-20", SAFE_URL)])
        self.assert_no_legacy_vault_writes()
        self.assert_no_plaintext(VAULT_TEXT, VAULT_EDIT)

    async def test_vault_first_message_can_resolve_the_operational_connection_without_legacy_registration(self):
        connection = BusinessConnection.model_validate(
            {
                "id": "conn-20",
                "user": {"id": 20, "first_name": "Fixture owner", "is_bot": False},
                "user_chat_id": 20,
                "date": NOW,
                "is_enabled": True,
                "rights": {"can_reply": True},
            }
        )
        with patch.object(self.bot, "get_business_connection", AsyncMock(return_value=connection)) as lookup:
            await self.feed(1, "business_message", self.message(20, VAULT_TEXT))
        lookup.assert_awaited_once_with("conn-20")
        self.assertEqual(self.database.connection_info("conn-20")["owner_id"], 20)
        self.assertEqual([item["payload"]["body"] for item in self.private_payloads()], [VAULT_TEXT])
        self.assert_no_legacy_vault_writes()
        self.assert_no_plaintext(VAULT_TEXT)

    async def test_no_key_unknown_mode_and_backend_failure_never_fall_back(self):
        for owner in (20, 30, 40):
            await self.connect(owner)
        with self.assertLogs("archive.service", level="WARNING") as logs:
            await self.feed(1, "business_message", self.message(30, DENIED_TEXT + " " + SAFE_URL))
            await self.feed(2, "business_message", self.message(40, DENIED_TEXT))

            async def fail_before_publication(item, authorize):
                authorize()
                raise RuntimeError(item["payload"]["body"])

            self.adapter = fail_before_publication
            await self.feed(3, "business_message", self.message(20, DENIED_TEXT))
        self.assertIn("result=denied operation=message", "\n".join(logs.output))
        self.assertIn("result=failed operation=message", "\n".join(logs.output))
        self.assertNotIn(DENIED_TEXT, "\n".join(logs.output))
        self.assertEqual(self.private_payloads(), [])
        jobs = self.database.connection.execute("SELECT business_id,url FROM jobs").fetchall()
        self.assertEqual([tuple(job) for job in jobs], [("conn-30", SAFE_URL)])
        self.assert_no_legacy_vault_writes()
        self.assert_no_plaintext(DENIED_TEXT)

    async def test_text_writer_timeout_continues_to_downloader_without_plaintext_fallback(self):
        await self.connect(20)
        cancelled = asyncio.Event()

        async def stall(item, authorize):
            authorize()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        self.adapter = stall
        with self.assertLogs("archive.service", level="WARNING") as logs:
            await self.feed(1, "business_message", self.message(20, DENIED_TEXT + " " + SAFE_URL))
        self.assertTrue(cancelled.is_set())
        self.assertIn("result=timeout operation=message", "\n".join(logs.output))
        self.assertNotIn(DENIED_TEXT, "\n".join(logs.output))
        jobs = self.database.connection.execute("SELECT business_id,url FROM jobs").fetchall()
        self.assertEqual([tuple(job) for job in jobs], [("conn-20", SAFE_URL)])
        self.assertEqual(self.private_payloads(), [])
        self.assert_no_legacy_vault_writes()
        self.assert_no_plaintext(DENIED_TEXT)

    async def test_intake_prior_to_consent_or_outside_the_selected_chat_is_refused(self):
        await self.connect(20)
        with self.assertLogs("archive.service", level="WARNING") as logs:
            await self.feed(1, "business_message", self.message(20, DENIED_TEXT, date=NOW - 20))
            await self.feed(
                2,
                "business_message",
                self.message(20, DENIED_TEXT, chat={"id": 221, "type": "private", "first_name": "Excluded"}),
            )
        self.assertEqual("\n".join(logs.output).count("result=denied operation=message"), 2)
        self.assertEqual(self.private_payloads(), [])
        self.assert_no_legacy_vault_writes()
        self.assert_no_plaintext(DENIED_TEXT)

    async def test_vault_rejects_media_replies_deletions_and_unbound_reconnect(self):
        await self.connect(20)
        with self.assertLogs("archive.service", level="WARNING") as logs:
            await self.feed(
                1,
                "business_message",
                self.message(
                    20,
                    None,
                    caption=DENIED_TEXT,
                    document={"file_id": ATTACHMENT_TOKEN, "file_unique_id": "test-existing-file"},
                ),
            )
            await self.feed(
                2,
                "business_message",
                self.message(20, DENIED_TEXT, reply_to_message=self.message(20, "Test nested reply", message_id=500)),
            )
            await self.feed(
                3,
                "deleted_business_messages",
                {
                    "business_connection_id": "conn-20",
                    "chat": {"id": 120, "type": "private", "first_name": "Fixture"},
                    "message_ids": [21],
                },
            )
            await self.connect(20, identifier="conn-reconnected")
            await self.feed(4, "business_message", self.message(20, DENIED_TEXT, connection="conn-reconnected"))
        report = "\n".join(logs.output)
        self.assertEqual(report.count("result=unsupported operation=message"), 2)
        self.assertIn("result=unsupported operation=delete", report)
        self.assertIn("result=denied operation=message", report)
        self.assertNotIn(DENIED_TEXT, report)
        self.assertNotIn(ATTACHMENT_TOKEN, report)
        self.assertEqual(self.private_payloads(), [])
        self.assert_no_legacy_vault_writes()
        self.assert_no_plaintext(DENIED_TEXT, ATTACHMENT_TOKEN)

    async def test_stale_consent_while_sealing_does_not_store_or_dispatch_legacy_tasks(self):
        await self.connect(20)

        def pause_in_another_connection():
            with closing(sqlite3.connect(self.private_path)) as db:
                service = VaultEnrollment(SQLiteVaultStore(db), self.sealer)
                service.set_capture(
                    self.vault_session,
                    expected_epoch=self.enabled.consent_epoch,
                    enabled=False,
                    retention_seconds=None,
                    proof_id=None,
                    now=NOW,
                )

        self.sealer.before_seal = pause_in_another_connection
        with self.assertLogs("archive.service", level="WARNING") as logs:
            await self.feed(1, "business_message", self.message(20, DENIED_TEXT))
        self.assertIn("result=denied operation=message", "\n".join(logs.output))
        self.assertEqual(self.private_payloads(), [])
        self.assert_no_legacy_vault_writes()
        self.assert_no_plaintext(DENIED_TEXT)

    async def test_author_optout_before_publication_denies_vault_capture(self):
        await self.connect(20)

        def exclude_in_another_connection():
            with closing(sqlite3.connect(self.root / self.database_name)) as db, db:
                db.execute("INSERT INTO archive_author_optouts(sender_id,created_at) VALUES (?,?)", (120, NOW))

        self.sealer.before_seal = exclude_in_another_connection
        with self.assertLogs("archive.service", level="WARNING") as logs:
            await self.feed(1, "business_message", self.message(20, DENIED_TEXT))
        self.assertIn("result=denied operation=message", "\n".join(logs.output))
        result = await self.app.archive.capture(
            Update.model_validate(
                {"update_id": 2, "business_message": self.message(20, DENIED_TEXT, message_id=22)}
            ).business_message,
            update_id=2,
        )
        self.assertEqual(result, VaultCaptureResult.EXCLUDED)
        self.assertEqual(self.private_payloads(), [])
        self.assert_no_legacy_vault_writes()
        self.assert_no_plaintext(DENIED_TEXT)

    async def test_vault_author_removal_fences_the_actual_intake_after_sealing_and_resume(self):
        await self.connect(20)
        first = self.message(20, VAULT_TEXT)
        await self.feed(1, "business_message", first)
        await self.feed(2, "edited_business_message", first | {"text": VAULT_EDIT, "edit_date": NOW + 1})
        self.assertEqual(len(self.private_payloads()), 2)

        def revoke_after_seal_started():
            with closing(sqlite3.connect(self.private_path)) as db:
                other = SQLiteVaultStore(db, author_key=self.routing_key)
                receipt = other.change_author_policy(120, excluded=True, expected_revision=0, now=NOW + 1)
                self.assertEqual(receipt.removed_records, 2)

        self.clock = NOW + 1
        self.sealer.before_seal = revoke_after_seal_started
        with self.assertLogs("archive.service", level="WARNING") as logs:
            await self.feed(3, "business_message", self.message(20, DENIED_TEXT, message_id=22, date=NOW + 1))
        self.assertIn("result=denied operation=message", "\n".join(logs.output))
        self.assertEqual(self.private_payloads(), [])

        self.sealer.before_seal = None
        self.clock = NOW + 4
        revision = self.store.author_status(120).revision
        self.store.change_author_policy(120, excluded=False, expected_revision=revision, now=NOW + 3)
        self.adapter = self.build_adapter()
        with self.assertLogs("archive.service", level="WARNING") as logs:
            await self.feed(1, "business_message", first)
            await self.feed(4, "edited_business_message", first | {"text": DENIED_TEXT, "edit_date": NOW + 4})
            await self.feed(5, "business_message", self.message(20, DENIED_TEXT, message_id=23, date=NOW + 3))
        self.assertEqual("\n".join(logs.output).count("result=denied"), 3)
        self.assertEqual(self.private_payloads(), [])
        await self.feed(6, "business_message", self.message(20, VAULT_TEXT, message_id=24, date=NOW + 4))
        self.assertEqual([item["payload"]["body"] for item in self.private_payloads()], [VAULT_TEXT])
        self.assert_no_legacy_vault_writes()
        self.assert_no_plaintext(VAULT_TEXT, VAULT_EDIT, DENIED_TEXT)

    async def test_old_binding_stays_fenced_after_resume_and_cannot_replay_preconsent_edits(self):
        await self.connect(20)
        service = VaultEnrollment(self.store, self.sealer)
        paused = service.set_capture(
            self.vault_session, expected_epoch=1, enabled=False, retention_seconds=None, proof_id=None, now=NOW + 1
        )
        challenge = service.begin_recovery(self.vault_session, now=NOW + 2)
        proof = service.confirm(
            self.vault_session,
            challenge.ref.challenge_id,
            "recover",
            self.sealer.answer(challenge),
            now=NOW + 2,
        )
        resumed = service.set_capture(
            self.vault_session,
            expected_epoch=paused.consent_epoch,
            enabled=True,
            retention_seconds=300,
            proof_id=proof.challenge_id,
            now=NOW + 2,
        )
        self.clock = NOW + 3
        with self.assertLogs("archive.service", level="WARNING") as logs:
            await self.feed(1, "business_message", self.message(20, DENIED_TEXT, date=NOW + 1))
            self.bindings[20] = VaultIntakeBinding("conn-20", frozenset({120}), resumed.consent_epoch)
            self.adapter = self.build_adapter()
            await self.feed(2, "edited_business_message", self.message(20, DENIED_TEXT, edit_date=NOW + 3))
            await self.feed(3, "business_message", self.message(20, DENIED_TEXT, date=NOW + 2))
            await self.feed(
                4,
                "edited_business_message",
                self.message(20, DENIED_TEXT, date=NOW + 3, edit_date=NOW + 1),
            )
            await self.feed(5, "edited_business_message", self.message(20, DENIED_TEXT, date=NOW + 3))
        self.assertIn("result=unsupported operation=edit", "\n".join(logs.output))
        await self.feed(6, "business_message", self.message(20, VAULT_TEXT, date=NOW + 3))
        self.assertEqual([item["payload"]["body"] for item in self.private_payloads()], [VAULT_TEXT])
        self.assert_no_legacy_vault_writes()
        self.assert_no_plaintext(DENIED_TEXT, VAULT_TEXT)

    async def test_ambiguous_reconnect_blocks_both_connections_without_stopping_downloader(self):
        await self.connect(20)
        await self.connect(20, identifier="conn-reconnected")
        with self.assertLogs("archive.service", level="WARNING") as logs:
            await self.feed(1, "business_message", self.message(20, DENIED_TEXT))
            await self.feed(
                2, "business_message", self.message(20, DENIED_TEXT + " " + SAFE_URL, connection="conn-reconnected")
            )
        self.assertEqual("\n".join(logs.output).count("result=denied operation=message"), 2)
        self.assertEqual(self.private_payloads(), [])
        jobs = self.database.connection.execute("SELECT business_id,url FROM jobs").fetchall()
        self.assertEqual([tuple(job) for job in jobs], [("conn-reconnected", SAFE_URL)])
        self.assert_no_legacy_vault_writes()
        self.assert_no_plaintext(DENIED_TEXT)


class ConnectionDiscoveryTests(ArchiveIngressFixture):
    async def test_stale_first_lookup_cannot_replace_disconnect_in_archive_or_downloader(self):
        from aiogram.types import BusinessConnection, Message

        for action in ("archive", "downloader"):
            identifier = f"new-{action}"
            saved = BusinessConnection.model_validate(
                {
                    "id": identifier,
                    "user": {"id": 20, "first_name": "owner", "is_bot": False},
                    "user_chat_id": 20,
                    "date": NOW,
                    "is_enabled": True,
                    "rights": {"can_reply": True},
                }
            )

            async def stale(key):
                self.assertEqual(key, identifier)
                await self.connect(20, identifier=identifier, enabled=False)
                return saved

            with patch.object(self.bot, "get_business_connection", side_effect=stale):
                if action == "archive":
                    result = await self.app.archive.ensure_connection(identifier)
                else:
                    item = Message.model_validate(
                        self.message(20, VAULT_TEXT, connection=identifier), context={"bot": self.bot}
                    )
                    result = await self.app.destination(item)
            self.assertIsNone(result)
            self.assertFalse(self.database.connection_info(identifier)["enabled"])
