"""Synthetic restart boundaries for inline edits and guest answers."""

import asyncio
import hashlib
import time
import unittest
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import AnswerGuestQuery

from core import texts as T
from core.errors import QueueFull
from core.models import Destination
from services.inline_video import InlineVideos
from services.links import normalize_url
from storage.database import Database
from storage.replies import ReplyRequest
from tests.support import DatabaseFixture

LINK = normalize_url("https://youtu.be/synthetic")


class ReplyRecoveryTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.settings = replace(self.settings, inline_cache_chat_id=-100, queue_capacity=4, queue_user_capacity=2)
        self.bot = SimpleNamespace(
            id=123,
            answer_guest_query=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
            edit_message_text=AsyncMock(),
            me=AsyncMock(return_value=SimpleNamespace(username="Bot")),
        )
        self.pipeline = SimpleNamespace(fetch=AsyncMock(), using=lambda _: nullcontext())
        self.videos = InlineVideos(self.settings, self.database, self.bot, self.pipeline)

    async def asyncTearDown(self):
        await self.videos.close()

    async def restart(self):
        await self.videos.close()
        self.database.close()
        self.database = Database(self.root / self.database_name, self.root)
        self.addCleanup(self.database.close)
        self.videos = InlineVideos(self.settings, self.database, self.bot, self.pipeline)

    def jobs(self):
        return self.database.connection.execute("SELECT * FROM reply_jobs ORDER BY id").fetchall()

    async def drain(self):
        await asyncio.wait_for(asyncio.gather(*self.videos.inline_tasks.values(), *self.videos.guest_tasks.values()), 3)

    async def test_upgrade_retains_guest_receipts_and_existing_jobs(self):
        self.assertTrue(self.database.claim_guest_reply("legacy"))
        existing = self.job()
        with self.database.connection:
            self.database.connection.execute("DROP TABLE reply_jobs")
            self.database.connection.execute("DROP TABLE inline_tickets")
        await self.restart()
        self.videos.start()
        await self.videos.submit_guest("legacy", 10, LINK)
        self.assertFalse(self.videos.guest_tasks)
        self.assertEqual(self.database.get_job(existing.id)["status"], "running")
        self.assertFalse(self.jobs())
        self.pipeline.fetch.assert_not_awaited()

    async def test_pending_restart_keeps_mode_order_language_quota_and_original_deadline(self):
        entered = asyncio.Event()

        async def pause(*args, **kwargs):
            self.assertFalse(self.database.connection.in_transaction)
            entered.set()
            await asyncio.Event().wait()

        self.videos._reply_result = AsyncMock(side_effect=pause)
        await self.videos.submit_inline("first", 10, LINK, "audio", language="en")
        await asyncio.wait_for(entered.wait(), 2)
        await self.videos.submit_guest("second", 10, LINK)
        await self.videos.submit_inline("third", 20, LINK)
        await self.videos.submit_guest("second", 10, LINK)
        self.assertEqual(len(self.jobs()), 3)
        self.bot.edit_message_reply_markup.assert_awaited_once()
        expires = self.jobs()[0]["expires_at"]
        await self.restart()
        with self.assertRaises(QueueFull):
            self.database.enqueue([("one", "one", "one")], Destination(10, 1, 10), "video", 4, user_capacity=2)
        order = []

        async def prepare(link, user, deadline, mode, **kwargs):
            self.assertLessEqual(deadline - asyncio.get_running_loop().time(), expires - time.time() + 0.5)
            order.append((user, mode))
            return T.text("INLINE_REGULAR_REQUIRED")

        self.videos._reply_result = AsyncMock(side_effect=prepare)
        self.videos.start()
        self.videos.start()
        await self.drain()
        self.assertEqual(order, [(10, "audio"), (20, "video"), (10, "video")])
        self.assertEqual(self.bot.edit_message_reply_markup.await_count, 2)
        self.assertEqual(
            self.bot.edit_message_text.await_args_list[0].kwargs["text"], T.text("INLINE_REGULAR_REQUIRED", "en")
        )
        self.bot.answer_guest_query.assert_awaited_once()
        for row in self.jobs():
            self.assertEqual(row["status"], "done")
            self.assertIsNone(row["url"])
            self.assertIsNone(row["target"])
            self.assertIsNone(row["requester_id"])
        await self.restart()
        self.videos.start()
        await self.videos.submit_inline("first", 20, LINK)
        await self.videos.submit_guest("second", 10, LINK)
        self.assertFalse(self.videos.guest_tasks or self.videos.inline_tasks)

    async def test_crash_after_claim_and_expired_jobs_are_never_sent(self):
        for kind, phase in (("inline", "uploading"), ("guest", "sending"), ("inline", "sending"), ("guest", "queued")):
            request = ReplyRequest(kind, kind + phase, 10, LINK.url, "video", "ru", time.time() + 10)
            identifier = self.database.enqueue_reply(request, 10, 10)
            if phase != "queued":
                self.database.mark_reply_io(identifier, phase)
        await self.restart()
        with patch("storage.replies.time.time", return_value=time.time() + 20):
            self.videos.start()
        self.assertEqual([row["status"] for row in self.jobs()], ["uncertain"] * 3 + ["expired"])
        self.assertFalse(self.videos.guest_tasks or self.videos.inline_tasks)
        self.bot.answer_guest_query.assert_not_awaited()
        self.bot.edit_message_text.assert_not_awaited()
        self.pipeline.fetch.assert_not_awaited()
        with patch("storage.replies.time.time", return_value=time.time() + 2 * 86400):
            self.database.prune_jobs(7)
        self.assertFalse(self.jobs())

    async def test_cancel_during_staging_upload_does_not_retry_after_restart(self):
        started = asyncio.Event()
        self.pipeline.fetch.return_value = self.bundle()

        async def upload(*args):
            self.assertEqual(self.jobs()[0]["status"], "uploading")
            self.assertFalse(self.database.connection.in_transaction)
            started.set()
            await asyncio.Event().wait()

        self.videos._upload = AsyncMock(side_effect=upload)
        await self.videos.submit_guest("staging", 10, LINK)
        await asyncio.wait_for(started.wait(), 2)
        await self.restart()
        self.videos.start()
        await self.videos.submit_guest("staging", 10, LINK)
        self.assertEqual(self.jobs()[0]["status"], "uncertain")
        self.assertFalse(self.videos.guest_tasks)
        self.bot.answer_guest_query.assert_not_awaited()
        self.pipeline.fetch.assert_awaited_once()

    async def test_cancel_during_final_edit_does_not_repeat(self):
        started = asyncio.Event()

        async def send(**kwargs):
            self.assertFalse(self.database.connection.in_transaction)
            self.assertEqual(self.jobs()[0]["status"], "sending")
            started.set()
            await asyncio.Event().wait()

        self.videos._reply_result = AsyncMock(return_value="fixture")
        self.bot.edit_message_text.side_effect = send
        await self.videos.submit_inline("active", 10, LINK)
        await asyncio.wait_for(started.wait(), 2)
        await self.restart()
        self.videos.start()
        await self.videos.submit_inline("active", 10, LINK)
        self.assertEqual(self.jobs()[0]["status"], "uncertain")
        self.assertFalse(self.videos.inline_tasks)
        self.bot.edit_message_text.assert_awaited_once()

    async def test_definite_failure_and_unknown_send_have_distinct_receipts(self):
        method = AnswerGuestQuery.model_construct()
        self.bot.answer_guest_query.side_effect = [
            TelegramBadRequest(method=method, message="rejected"),
            TelegramNetworkError(method=method, message="network"),
        ]
        await self.videos.submit_guest("bad", 10, None)
        await self.videos.submit_guest("unknown", 10, None)
        await self.drain()
        self.assertEqual([row["status"] for row in self.jobs()], ["failed", "uncertain"])
        await self.restart()
        self.videos.start()
        await self.videos.submit_guest("unknown", 10, None)
        self.assertEqual(self.bot.answer_guest_query.await_count, 2)

    async def test_deep_link_survives_restart_only_for_owner_and_original_ttl(self):
        token = self.videos.ticket(10, LINK.url, "audio")
        ttl = self.videos.ticket(30, LINK.url)
        stored = self.database.connection.execute("SELECT digest FROM inline_tickets WHERE requester_id=10").fetchone()
        self.assertEqual(stored[0], hashlib.sha256(token.encode()).hexdigest())
        await self.restart()
        self.assertIsNone(self.videos.consume(20, token))
        self.assertEqual(self.videos.consume(10, token), (LINK.url, "audio"))
        await self.restart()
        self.assertIsNone(self.videos.consume(10, token))
        with patch("storage.replies.time.time", return_value=time.time() + 601):
            self.assertIsNone(self.videos.lookup_ticket(30, ttl))
            self.database.prune_jobs(7)
        self.assertIsNone(self.database.connection.execute("SELECT 1 FROM inline_tickets").fetchone())
