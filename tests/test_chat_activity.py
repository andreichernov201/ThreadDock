import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendChatAction

from core.models import Asset, Destination
from handlers.links import handle_links
from services.application import Application
from services.chat_activity import ChatActivity, prepare_action, upload_action
from tests.support import DatabaseFixture
from tests.test_handlers import incoming


async def wait_for_calls(mock, count):
    async with asyncio.timeout(1):
        while mock.await_count < count:
            await asyncio.sleep(0)


class NativeDownloadActivityTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.bot = SimpleNamespace(
            id=123,
            send_chat_action=AsyncMock(),
            send_message=AsyncMock(),
            send_video=AsyncMock(),
        )
        self.app = Application(self.settings, self.database, self.bot, None)
        self.enterContext(patch("services.chat_activity.REFRESH_SECONDS", 0.02))

    async def exercise_download(self, message):
        finish_prep, finish_upload = asyncio.Event(), asyncio.Event()
        prep_started, upload_started = asyncio.Event(), asyncio.Event()

        async def fetch(*args, **kwargs):
            prep_started.set()
            await finish_prep.wait()
            return self.bundle()

        async def send(*args, **kwargs):
            upload_started.set()
            await finish_upload.wait()
            return SimpleNamespace(message_id=55, video=SimpleNamespace(file_id="uploaded"))

        self.app.pipeline.fetch = AsyncMock(side_effect=fetch)
        self.bot.send_video.side_effect = send
        await handle_links(message, self.app)
        self.bot.send_chat_action.assert_not_awaited()
        job = self.database.claim()
        self.assertIsNotNone(job)
        prep = asyncio.create_task(self.app.queue._process(job, prepare_only=True))
        try:
            await asyncio.wait_for(prep_started.wait(), 1)
            if job.destination.business_id:
                await asyncio.sleep(0.03)
                self.bot.send_chat_action.assert_not_awaited()
            else:
                await wait_for_calls(self.bot.send_chat_action, 2)
        finally:
            finish_prep.set()
            await prep
        self.assertEqual(self.database.get_job(job.id)["status"], "ready")
        count_after_prep = self.bot.send_chat_action.await_count
        await asyncio.sleep(0.03)
        self.assertEqual(self.bot.send_chat_action.await_count, count_after_prep)
        ready = self.database.claim_ready()
        sending = asyncio.create_task(self.app.queue._deliver_ready(ready))
        try:
            await asyncio.wait_for(upload_started.wait(), 1)
            await wait_for_calls(self.bot.send_chat_action, count_after_prep + 2)
            self.assertEqual(self.database.get_job(job.id)["status"], "sending")
        finally:
            finish_upload.set()
            await sending
        self.assertEqual(self.database.get_job(job.id)["status"], "done")
        self.bot.send_message.assert_not_awaited()
        self.bot.send_video.assert_awaited_once()
        expected = {
            "chat_id": message.chat.id,
            "message_thread_id": message.message_thread_id,
            "business_connection_id": message.business_connection_id,
            "action": ChatAction.UPLOAD_VIDEO,
            "request_timeout": 2,
        }
        self.assertTrue(all(call.kwargs == expected for call in self.bot.send_chat_action.await_args_list))
        stopped_at = self.bot.send_chat_action.await_count
        await asyncio.sleep(0.03)
        self.assertEqual(self.bot.send_chat_action.await_count, stopped_at)

    async def test_real_private_link_handler_prepares_and_uploads_without_status_messages(self):
        await self.exercise_download(incoming())

    async def test_group_upload_actions_stay_in_the_original_forum_topic(self):
        self.database.set_group(-123, True)
        message = incoming(chat_id=-123).model_copy(update={"message_thread_id": 88, "is_topic_message": True})
        await self.exercise_download(message)

    async def test_business_action_waits_for_selected_delivery_and_uses_its_connection(self):
        self.database.save_connection("business-route", 99, True, True)
        await self.exercise_download(incoming(business="business-route"))

    async def test_cancellation_cancels_the_in_flight_action_and_stops_refreshing(self):
        action_cancelled = asyncio.Event()

        async def hang(*args, **kwargs):
            await asyncio.Future()

        async def action(*args, **kwargs):
            try:
                await asyncio.Future()
            finally:
                action_cancelled.set()

        self.bot.send_chat_action.side_effect = action
        self.app.pipeline.fetch = AsyncMock(side_effect=hang)
        await handle_links(incoming(), self.app)
        job = self.database.claim()
        task = asyncio.create_task(self.app.queue._process(job, prepare_only=True))
        await wait_for_calls(self.bot.send_chat_action, 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(action_cancelled.wait(), 1)
        await asyncio.sleep(0.03)
        self.bot.send_chat_action.assert_awaited_once()
        self.bot.send_video.assert_not_awaited()

    async def test_unavailable_chat_action_does_not_change_successful_media_delivery(self):
        action_seen = asyncio.Event()

        async def forbidden(**kwargs):
            action_seen.set()
            raise TelegramForbiddenError(SendChatAction(chat_id=10, action="upload_video"), "fixture")

        async def fetch(*args, **kwargs):
            await asyncio.wait_for(action_seen.wait(), 1)
            return self.bundle()

        self.bot.send_chat_action.side_effect = forbidden
        self.bot.send_video.return_value = SimpleNamespace(message_id=55, video=SimpleNamespace(file_id="uploaded"))
        self.app.pipeline.fetch = AsyncMock(side_effect=fetch)
        await handle_links(incoming(), self.app)
        job = self.database.claim()
        await self.app.queue._process(job)
        self.assertEqual(self.database.get_job(job.id)["status"], "done")
        self.bot.send_message.assert_not_awaited()
        self.bot.send_video.assert_awaited_once()


class ActivityCoalescingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = SimpleNamespace(send_chat_action=AsyncMock())
        self.activity = ChatActivity(self.bot, lambda _: True)
        self.enterContext(patch("services.chat_activity.REFRESH_SECONDS", 0.02))

    async def test_same_topic_coalesces_but_another_topic_gets_its_own_action(self):
        original = Destination(-123, 1, 23, 45)
        same = Destination(-123, 2, 24, 45)
        other = Destination(-123, 3, 25, 46)
        with self.activity.hold(original, ChatAction.UPLOAD_VIDEO):
            with self.activity.hold(same, ChatAction.UPLOAD_DOCUMENT, uploading=True):
                with self.activity.hold(other, ChatAction.UPLOAD_PHOTO):
                    await wait_for_calls(self.bot.send_chat_action, 2)
                    statuses = {
                        (call.kwargs["message_thread_id"], call.kwargs["action"])
                        for call in self.bot.send_chat_action.await_args_list
                    }
                    self.assertEqual(statuses, {(45, ChatAction.UPLOAD_DOCUMENT), (46, ChatAction.UPLOAD_PHOTO)})
            await wait_for_calls(self.bot.send_chat_action, 3)
            self.assertEqual(self.bot.send_chat_action.await_args.kwargs["action"], ChatAction.UPLOAD_VIDEO)
        count = self.bot.send_chat_action.await_count
        await asyncio.sleep(0.04)
        self.assertEqual(self.bot.send_chat_action.await_count, count)

    async def test_telegram_rate_limit_suppresses_chat_actions_across_routes(self):
        method = SendChatAction(chat_id=10, action="upload_video")
        self.bot.send_chat_action.side_effect = TelegramRetryAfter(method, "fixture", retry_after=3)
        with self.activity.hold(Destination(10, 1, 10), ChatAction.UPLOAD_VIDEO):
            await wait_for_calls(self.bot.send_chat_action, 1)
            with self.activity.hold(Destination(11, 1, 11), ChatAction.UPLOAD_VIDEO):
                await asyncio.sleep(0.05)
        self.bot.send_chat_action.assert_awaited_once()

    def test_selects_an_action_valid_for_the_actual_media(self):
        self.assertEqual(prepare_action("audio"), ChatAction.UPLOAD_DOCUMENT)
        self.assertEqual(prepare_action("photos"), ChatAction.UPLOAD_PHOTO)
        self.assertEqual(upload_action((Asset("a.jpg", "photo"),)), ChatAction.UPLOAD_PHOTO)
        self.assertEqual(upload_action((Asset("a.jpg", "photo"), Asset("b.mp4", "video"))), ChatAction.UPLOAD_VIDEO)
