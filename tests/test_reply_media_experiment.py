"""Reply-only media experiment uses Bot API fixtures, never a Telegram session."""

import time
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage
from aiogram.types import Message

from core import texts as T
from tests.test_archive import ArchiveFixture


class ReplyMediaExperimentTests(ArchiveFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.service.settings = replace(self.settings, reply_media_experiment=True)
        self.database.save_connection("connection-10", 10, True, True)
        self.now = int(time.time())
        self.bot.download = AsyncMock(side_effect=lambda *_, destination, **__: destination.write(b"test"))

    def raw(self, identifier, **fields):
        return {
            "message_id": identifier,
            "business_connection_id": "connection-10",
            "date": self.now + identifier,
            "chat": {"id": 30, "type": "private", "first_name": "Fixture"},
            "from": {"id": 30, "first_name": "Fixture", "is_bot": False},
        } | fields

    def photo_message(self, **fields):
        return (
            self.raw(
                1,
                caption="Original photo caption",
                photo=[
                    {
                        "file_id": "fixture-file",
                        "file_unique_id": "fixture-unique",
                        "width": 10,
                        "height": 10,
                        "file_size": 4,
                    }
                ],
            )
            | fields
        )

    async def capture(self, raw, update_id=None):
        await self.service.capture(Message.model_validate(raw), update_id=update_id or raw["message_id"])

    async def reply(self, original, identifier=2, update_id=None):
        return await self.capture(self.raw(identifier, text="Reply text", reply_to_message=original), update_id)

    def events(self):
        return self.repo.events(10)["items"]

    def task_count(self, kind):
        return self.repo.db.execute("SELECT count(*) FROM archive_tasks WHERE kind=?", (kind,)).fetchone()[0]

    async def test_no_reply_and_text_reply_do_not_create_media_event(self):
        await self.capture(self.raw(1, text="Text"))
        await self.reply(self.raw(1, text="Text"))
        self.assertEqual(self.events(), [])
        self.assertEqual(self.task_count("media"), 0)
        self.assertEqual(self.task_count("prefetch"), 0)
        self.bot.download.assert_not_awaited()

    async def test_reply_only_photo_reuses_archive_worker_preserving_original_caption(self):
        self.repo.update_owner(10, {"hide_content": False})
        await self.reply(self.photo_message())
        (event,) = self.events()
        self.assertEqual(event["kind"], "captured_reply_media")
        self.assertEqual(event["payload"], {"from_reply": True, "ephemeral": False})
        self.assertEqual(event["body"], "Original photo caption")
        task = self.repo.claim(lane="urgent")
        self.assertEqual(task["kind"], "media")
        await self.service._process(task)
        record = self.repo.message(10, event["message_id"])
        self.assertEqual(record["kind"], "captured_reply_media")
        self.assertEqual(record["body"], "Original photo caption")
        (media,) = record["media"]
        self.assertEqual((media["status"], media["ephemeral"], media["protected"]), ("ready", 0, 0))
        saved = self.repo.media(10, media["id"])
        self.assertEqual(self.service.safe_path(saved["local_path"]).read_bytes(), b"test")
        # No cross-owner access, and no cleanup of the new record on restart.
        self.assertIsNone(self.repo.media(20, media["id"]))
        self.repo.stage_untriggered_media()
        self.assertEqual(len(self.repo.events(10, kind="captured_reply_media")["items"]), 1)
        self.assertEqual(self.repo.events(10, kind="reply_media")["items"], [])
        self.assertEqual(len(self.repo.search(10, "Original photo", mode="captured_reply_media")["items"]), 1)
        await self.service._process(self.repo.claim())
        notice = self.bot.send_message.call_args.args[1]
        self.assertIn(T.ARCHIVE_SERVICE_CAPTURED_REPLY_MEDIA, notice)
        self.assertIn("Original photo caption", notice)
        self.assertNotIn(T.ARCHIVE_SERVICE_EPHEMERAL, notice)

    async def test_duplicate_update_and_different_replies_create_one_event_and_one_download(self):
        original = self.photo_message()
        await self.reply(original)
        await self.reply(original)
        await self.reply(original, identifier=3)
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(self.task_count("media"), 1)
        self.assertEqual(self.task_count("notify"), 1)
        await self.service._process(self.repo.claim(lane="urgent"))
        await self.reply(original, identifier=4)
        self.assertEqual(self.task_count("media"), 1)
        self.bot.download.assert_awaited_once()
        await self.capture(original)
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(self.task_count("media"), 1)
        self.assertEqual(self.task_count("prefetch"), 0)

    async def test_unavailable_reference_remains_remote_without_false_saved_claim(self):
        await self.reply(self.photo_message())
        self.bot.download.side_effect = TelegramBadRequest(method=SendMessage(chat_id=10, text=""), message="expired")
        await self.service._process(self.repo.claim(lane="urgent"))
        (event,) = self.events()
        (media,) = self.repo.message(10, event["message_id"])["media"]
        self.assertEqual((media["status"], media["ephemeral"]), ("remote", 0))
        self.assertFalse(list(self.service.blobs.rglob("*.part")))
        await self.service._process(self.repo.claim())
        notice = self.bot.send_message.call_args.args[1]
        self.assertIn(T.ARCHIVE_SERVICE_CAPTURED_REPLY_MEDIA, notice)
        self.assertNotIn(T.ARCHIVE_SERVICE_EPHEMERAL, notice)

    async def test_known_normal_photo_retains_original_prefetch_policy_after_reply(self):
        original = self.photo_message()
        await self.capture(original)
        await self.reply(original)
        self.assertEqual(self.events(), [])
        self.assertEqual(self.task_count("media"), 0)
        self.assertEqual(self.task_count("prefetch"), 1)
        self.assertIsNone(self.repo.claim(lane="urgent"))
        self.bot.download.assert_not_awaited()
        await self.capture(self.raw(3, caption="Normal direct photo", photo=original["photo"]))
        self.assertEqual(self.events(), [])
        self.assertEqual(self.task_count("prefetch"), 2)

    async def test_outer_photo_is_not_labelled_as_reply_capture(self):
        original = self.photo_message()
        await self.capture(
            self.raw(
                2,
                caption="Outer photo",
                photo=[
                    {
                        "file_id": "other-file",
                        "file_unique_id": "other-id",
                        "width": 5,
                        "height": 5,
                    }
                ],
                reply_to_message=original,
            )
        )
        (event,) = self.events()
        record = self.repo.message(10, event["message_id"])
        self.assertEqual(record["telegram_id"], 1)
        self.assertEqual(record["body"], "Original photo caption")
        self.assertEqual(self.task_count("prefetch"), 1)
        self.assertEqual(self.task_count("media"), 1)

    async def test_experiment_disabled_leaves_reply_only_media_staged(self):
        self.service.settings = self.settings
        await self.reply(self.photo_message())
        self.assertEqual(self.events(), [])
        self.assertEqual(self.task_count("media"), 0)

    async def test_verified_disappearing_marker_uses_existing_label_and_flag(self):
        await self.reply(self.photo_message(is_view_once=True))
        (event,) = self.events()
        self.assertEqual(event["kind"], "reply_media")
        self.assertTrue(event["payload"]["ephemeral"])
        self.assertEqual(self.repo.message(10, event["message_id"])["media"][0]["ephemeral"], 1)

    async def test_cross_chat_and_opted_out_reply_are_not_ingested(self):
        await self.reply(self.photo_message(chat={"id": 99, "type": "private", "first_name": "Other"}))
        self.repo.set_author_optout(30, True)
        await self.reply(self.photo_message(), identifier=3)
        self.assertEqual(self.events(), [])
        self.assertEqual(self.task_count("media"), 0)
