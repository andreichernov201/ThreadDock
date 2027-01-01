import hashlib
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from aiogram import Bot, Dispatcher, Router
from aiogram.types import Update

from archive import account_actions
from archive.intake import ArchiveCaptureInterrupted, VaultCaptureResult
from archive.private_vault import RecordRef
from archive.service import ArchiveService
from archive.vault_runtime import TelegramFiles, VaultRuntime
from config import Settings
from handlers.archive import archive_deleted, archive_edit, archive_message
from prototypes.private_vault.rehearsal import fixture
from storage.database import Database
from tests.test_private_vault_saved_migration import SavedMigrationFixture

_BODY = b"synthetic original attachment"


class VaultReplyCaptureTests(SavedMigrationFixture, IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        settings = Settings(token="11:synthetic-fixture-token", data_dir=self.root, business_enabled=True)
        self.bot = Bot(settings.token)
        self.addAsyncCleanup(self.bot.session.close)
        telegram = self.enterContext(patch.object(self.bot.session, "make_request", side_effect=AssertionError))
        self.addCleanup(telegram.assert_not_called)
        self.action = self.enterContext(patch.object(account_actions, "deliver"))
        database = Database(self.root / "reply.sqlite3", self.root)
        self.addCleanup(database.close)
        database.save_connection("fixture-routing-1", 1, True, True)
        self.service = ArchiveService(settings, database, self.bot)
        self.service.repository.ensure_owner(1)
        asset = self.root / "assets"
        asset.mkdir()
        (asset / "manifest.sha256").write_text("0" * 64)
        with patch("archive.vault_runtime.CandidateAssets.load", return_value=None):
            self.runtime = VaultRuntime(self.service, age=Path(self.age.executable), assets=asset)
        self.addCleanup(self.runtime.db.close)
        self.service.use_vault(self.runtime)
        self.store = self.runtime.store
        self.enrollment = self.runtime.stack.pairing.enrollment
        self.identities[1] = self.root / "replies.age-key"
        self.enroll(1)
        self.dispatcher = Dispatcher(app=SimpleNamespace(archive=self.service))
        router = Router()
        router.business_message.register(archive_message)
        router.edited_business_message.register(archive_edit)
        router.deleted_business_messages.register(archive_deleted)
        self.dispatcher.include_router(router)
        self.now = int(time.time())
        self.message = fixture(1, sent_at=self.now - 2).model_dump(exclude_none=True, by_alias=True)
        self.message.pop("document")
        self.message.pop("caption")

    def reply(self, number, original):
        return self.message | {"message_id": number, "text": "Synthetic reply", "reply_to_message": original}

    def original(self, number=7, **overrides):
        return (
            self.message
            | {
                "message_id": number,
                "date": self.now - 4,
                "business_connection_id": None,
                "from": {"id": self.message["chat"]["id"], "is_bot": False, "first_name": "Synthetic peer"},
                "caption": "Synthetic original",
                "document": {
                    "file_id": "synthetic-document-source",
                    "file_unique_id": "synthetic-document-unique",
                    "file_size": len(_BODY),
                    "file_name": "synthetic-original.txt",
                    "mime_type": "text/plain",
                },
            }
            | overrides
        )

    async def feed(self, number, body, *, kind="business_message"):
        update = Update.model_validate({"update_id": number, kind: body}, context={"bot": self.bot})
        await self.dispatcher.feed_update(self.bot, update)

    def history(self, number):
        history = []
        for row in self.runtime.db.execute(
            """SELECT r.vault_id,r.record_id,r.key_epoch,r.consent_epoch,r.recipient_fingerprint,r.expires_at,
                      r.ciphertext,h.kind,h.retained
               FROM private_vault_live_history h JOIN private_vault_records_v2 r USING(vault_id,record_id)
               ORDER BY h.position"""
        ):
            record = self.decrypt(1, row[6], RecordRef(*row[:6]).seal_info(1))["capture"]
            if record["telegram_id"] == number:
                history.append((row[7], bool(row[8]), record))
        return history

    async def test_reply_only_document_retained_on_delete_with_one_fetch(self):
        opened = []

        async def stream(_, file_id, *, size):
            opened.append((file_id, size))
            yield _BODY

        original = self.original(edit_date=self.now - 3)
        deletion = {
            "business_connection_id": self.message["business_connection_id"],
            "chat": self.message["chat"],
            "message_ids": [original["message_id"]],
        }
        with patch.object(TelegramFiles, "stream", stream):
            await self.feed(100, self.reply(11, original))
            await self.feed(100, self.reply(11, original))
            await self.feed(101, self.reply(12, original))
            [(kind, retained, capture)] = self.history(7)
            self.assertEqual((kind, retained), ("initial", False))
            self.assertTrue(capture["captured_from_reply"])
            self.assertFalse(capture["edited_update"])
            self.assertIsNone(capture["update_id"])
            self.assertNotIn("_reply_observed_update_id", capture)
            self.assertEqual(capture["changed_at"], original["edit_date"])
            self.assertEqual([call.args[2]["telegram_id"] for call in self.action.await_args_list], [11, 12])
            await self.feed(99, deletion, kind="deleted_business_messages")
            self.assertEqual(len(self.history(7)), 1)
            await self.feed(102, deletion, kind="deleted_business_messages")
            await self.feed(102, deletion, kind="deleted_business_messages")
            await self.feed(103, self.reply(13, original))
        self.assertEqual(opened, [("synthetic-document-source", len(_BODY))])
        self.assertEqual([(k, v) for k, v, _ in self.history(7)], [("initial", True), ("deleted", True)])
        [file] = self.runtime.files.root.glob("*.age")
        header, size, digest = self.read_media(file)
        self.assertEqual(header["media"]["filename"], "synthetic-original.txt")
        self.assertEqual((size, digest), (len(_BODY), hashlib.sha256(_BODY).hexdigest()))

    async def test_denied_reply_does_not_drop_the_valid_outer_message(self):
        original = self.original()
        wrong_sources = (
            original | {"chat": {"id": 102, "type": "private"}},
            original | {"business_connection_id": "different-connection"},
            original | {"from": {"id": 102, "first_name": "Unrelated", "is_bot": False}},
            original | {"from": original["from"] | {"is_bot": True}},
            original | {"has_protected_content": True},
            original | {"paid_star_count": 1},
            original | {"ephemeral_message_id": 9},
            original | {"document": original["document"] | {"is_view_once": True}},
        )
        with patch.object(TelegramFiles, "stream", side_effect=AssertionError("unexpected file access")) as stream:
            for i, reply in enumerate(wrong_sources, 10):
                await self.feed(i, self.reply(i, reply))
                self.assertEqual(len(self.history(i)), 1)
            self.runtime.author_policy(original["from"]["id"], True)
            self.service.repository.set_author_optout(original["from"]["id"], True)
            await self.feed(90, self.reply(90, original))
            self.assertEqual(len(self.history(90)), 1)
        stream.assert_not_called()
        self.assertEqual(self.history(7), [])

    async def test_nested_snapshot_does_not_overwrite_direct_version(self):
        original = self.original(document=None, text="First version")
        await self.feed(10, original | {"business_connection_id": self.message["business_connection_id"]})
        await self.feed(11, self.reply(11, original | {"text": "Nested copy", "edit_date": self.now - 3}))
        self.assertEqual(
            [(k, v, c["payload"]["body"]) for k, v, c in self.history(7)], [("initial", False, "First version")]
        )
        await self.feed(
            12,
            original
            | {
                "business_connection_id": self.message["business_connection_id"],
                "text": "Direct edit",
                "edit_date": self.now - 1,
            },
            kind="edited_business_message",
        )
        await self.feed(13, self.reply(13, original))
        self.assertEqual(
            [(k, v, c["payload"]["body"]) for k, v, c in self.history(7)],
            [("initial", True, "First version"), ("edit", True, "Direct edit")],
        )

    async def test_authentic_new_edit_retains_the_nested_baseline(self):
        original = self.original(document=None, text="First version", edit_date=self.now - 3)
        await self.feed(100, self.reply(11, original))
        direct = original | {"business_connection_id": self.message["business_connection_id"]}
        await self.feed(101, direct | {"edit_date": self.now - 1, "text": "Edited"}, kind="edited_business_message")
        self.assertEqual(
            [(k, v, c["payload"]["body"]) for k, v, c in self.history(7)],
            [("initial", True, "First version"), ("edit", True, "Edited")],
        )

    async def test_retry_after_outer_commit_completes_nested_original_without_duplicate(self):
        original = self.original(document=None, text="Synthetic original text")
        routing = self.service._ingress
        failed = False

        async def write(item, authorize):
            nonlocal failed
            if item["captured_from_reply"] and not failed:
                failed = True
                return VaultCaptureResult.FAILED
            return await routing.write_vault(item, authorize)

        with patch.object(self.service, "_ingress", replace(routing, write_vault=write)):
            with self.assertRaises(ArchiveCaptureInterrupted):
                await self.feed(110, self.reply(11, original))
            self.assertEqual(len(self.history(11)), 1)
            self.assertEqual(self.history(7), [])
            await self.feed(110, self.reply(11, original))
        self.assertEqual(len(self.history(11)), 1)
        self.assertEqual(len(self.history(7)), 1)
