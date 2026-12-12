import asyncio
import tempfile
import unittest
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiogram import Bot, Dispatcher
from aiogram.methods import AnswerInlineQuery, EditMessageMedia, EditMessageReplyMarkup, SendMessage
from aiogram.types import InlineQueryResultArticle, InlineQueryResultCachedVideo, Update

from core import texts as T
from core.models import Asset, MediaBundle, RenderOptions
from handlers import inline_video, start
from services.application import Application
from services.inline_video import InlineVideos, inline_link
from services.telegram_setup import localize_update
from tests.support import DatabaseFixture


class InlineHelpTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = Bot(self.settings.token)
        self.addAsyncCleanup(self.bot.session.close)
        self.app = Application(self.settings, self.database, self.bot, None)
        self.dispatcher = Dispatcher(app=self.app)
        self.dispatcher.update.outer_middleware(localize_update)
        self.dispatcher.include_routers(deepcopy(inline_video.router), deepcopy(start.router))

    async def feed(self, **payload):
        with patch.object(Bot, "__call__", new_callable=AsyncMock) as telegram:
            await self.dispatcher.feed_update(self.bot, Update.model_validate({"update_id": 1, **payload}))
            telegram.assert_awaited_once()
            return telegram.await_args.args[0]

    async def query(self, user, text):
        answer = await self.feed(inline_query={"id": "test", "from": user, "query": text, "offset": ""})
        self.assertIsInstance(answer, AnswerInlineQuery)
        self.assertEqual(answer.cache_time, 0)
        self.assertTrue(answer.is_personal)
        return answer

    async def test_empty_and_unsupported_queries_offer_localized_help(self):
        for language, locale in (("ru", "ru"), ("en-US", "en"), ("fr", "ru")):
            user = {"id": 456, "first_name": "Test", "is_bot": False, "language_code": language}
            with self.subTest(language=language):
                for query in ("", "  ", "https://example.com/video"):
                    answer = await self.query(user, query)
                    self.assertEqual(answer.results, [])
                    self.assertEqual(answer.button.text, T.text("INLINE_HELP_BUTTON", locale))
                    self.assertEqual(answer.button.start_parameter, "inline_help")

                reply = await self.feed(
                    message={
                        "message_id": 1,
                        "from": user,
                        "chat": {"id": user["id"], "type": "private"},
                        "date": 1700000000,
                        "text": f"/start {answer.button.start_parameter}",
                    }
                )
                self.assertIsInstance(reply, SendMessage)
                self.assertEqual(reply.chat_id, user["id"])
                self.assertEqual(reply.text, T.text("INLINE_HELP", locale))
                self.assertIsNone(reply.reply_markup)
        self.assertIsNone(self.app.archive.repository.owner(456))
        self.assertIsNone(self.app.inline_videos.task)
        self.assertIsNone(self.database.claim())

    async def test_supported_link_keeps_cached_video_and_private_fallback(self):
        user = {"id": 456, "first_name": "Test", "is_bot": False, "language_code": "en"}
        url = "https://youtu.be/abcdefghijk"
        video = InlineQueryResultCachedVideo(id="cached", video_file_id="telegram-video", title="Send video")
        with patch.object(self.app.inline_videos, "result", return_value=video):
            cached = await self.query(user, url)
        self.assertEqual(cached.results, [video])
        self.assertIsNone(cached.button)

        fallback = await self.query(user, url)
        self.assertEqual(fallback.results, [])
        self.assertEqual(fallback.button.text, T.text("INLINE_OPEN_BOT", "en"))
        self.assertTrue(fallback.button.start_parameter.startswith("iv_"))
        self.assertEqual(self.app.inline_videos.consume(user["id"], fallback.button.start_parameter), url)

    async def test_when_stopping_inline_query_returns_an_empty_answer(self):
        self.app.accepting = False
        user = {"id": 456, "first_name": "Test", "is_bot": False}
        answer = await self.query(user, "")
        self.assertEqual(answer.results, [])
        self.assertIsNone(answer.button)


class InlineSelectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_video_send_and_guest_reply_share_the_request_deadline(self):
        async def slow(**kwargs):
            await asyncio.sleep(10)

        bot = SimpleNamespace(
            edit_message_media=AsyncMock(side_effect=slow),
            edit_message_text=AsyncMock(),
            answer_guest_query=AsyncMock(side_effect=slow),
        )
        database = Mock()
        database.claim_guest_reply.side_effect = [True, False]
        videos = InlineVideos(SimpleNamespace(request_timeout=60), database, bot, Mock())
        result = InlineQueryResultCachedVideo(id="cached", video_file_id="video", title="Video")

        async with asyncio.timeout(1):
            await videos._edit_inline("send", result, deadline=asyncio.get_running_loop().time() + 0.02)
            await videos._answer_guest("insert", result, deadline=asyncio.get_running_loop().time() + 0.02)
            await videos._answer_guest("insert", result)
            await videos._edit_inline("expired", result, deadline=0)

        bot.edit_message_media.assert_awaited_once()
        bot.answer_guest_query.assert_awaited_once()
        self.assertEqual(bot.edit_message_text.await_args.kwargs["text"], T.DOWNLOAD_TIME_LIMIT.format(seconds=60))

    async def test_video_with_pending_motion_is_returned_for_this_request_only(self):
        link = inline_link("https://www.tiktok.com/@test/photo/123456789")
        settings = SimpleNamespace(inline_cache_chat_id=-100123, request_timeout=5, max_upload_bytes=1000)
        database = Mock()
        database.get_delivery_cache.return_value = None
        bot = SimpleNamespace(
            id=123,
            send_video=AsyncMock(
                return_value=SimpleNamespace(video=SimpleNamespace(file_id="telegram-video"), message_id=1)
            ),
            delete_message=AsyncMock(),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "video.mp4").write_bytes(b"synthetic fixture")
            bundle = MediaBundle(
                root, link.url, link.platform, "Test", Asset("video.mp4", "video"), motion_pending=True
            )
            pipeline = SimpleNamespace(fetch=AsyncMock(return_value=bundle), using=lambda _: nullcontext())
            videos = InlineVideos(settings, database, bot, pipeline)
            try:
                render = RenderOptions()
                for _ in range(2):
                    result = await videos._prepared_result(link, render)
                    self.assertEqual(result.video_file_id, "telegram-video")
                self.assertEqual(pipeline.fetch.await_count, 2)
                self.assertEqual(bot.delete_message.await_count, 2)
                database.save_file_id.assert_not_called()
                database.remember_delivery.assert_not_called()
            finally:
                await videos.close()

    async def test_query_waits_for_selection_then_edits_the_sent_message(self):
        settings = SimpleNamespace(inline_cache_chat_id=-100123, queue_capacity=4, request_timeout=5)
        database = Mock()
        database.preferences.return_value = {"photo_seconds": 3, "live_limit": 0}
        database.get_delivery_cache.return_value = None
        url = "https://youtu.be/abcdefghijk"
        user = {"id": 456, "first_name": "Test", "is_bot": False}

        async def cache_prepared_video(*args, **kwargs):
            cache = Mock()
            cache.items.return_value = (Asset("video.mp4", "video"),)
            database.get_delivery_cache.return_value = cache
            database.file_id.return_value = "telegram-video"

        async with Bot("123:test").context() as bot:
            videos = InlineVideos(settings, database, bot, Mock())
            archive = SimpleNamespace(config=SimpleNamespace(public_url="https://archive.example.org"))
            app = SimpleNamespace(accepting=True, settings=settings, inline_videos=videos, archive=archive)
            dispatcher = Dispatcher(app=app)
            dispatcher.include_router(deepcopy(inline_video.router))
            self.assertIn("chosen_inline_result", dispatcher.resolve_used_update_types())
            prepare = AsyncMock(side_effect=cache_prepared_video)
            with (
                patch.object(Bot, "__call__", new_callable=AsyncMock) as telegram,
                patch.object(videos, "_prepare", prepare),
            ):
                try:
                    await dispatcher.feed_update(
                        bot,
                        Update.model_validate(
                            {
                                "update_id": 1,
                                "inline_query": {"id": "test", "from": user, "query": url, "offset": ""},
                            }
                        ),
                    )
                    answer = telegram.await_args.args[0]
                    self.assertIsInstance(answer, AnswerInlineQuery)
                    result = answer.results[0]
                    self.assertIsInstance(result, InlineQueryResultArticle)
                    self.assertEqual(result.title, T.INLINE_SEND_VIDEO)
                    self.assertEqual(result.thumbnail_url, "https://archive.example.org/assets/inline-video.png")
                    self.assertEqual(result.input_message_content.message_text, T.INLINE_LOADING)
                    self.assertTrue(result.reply_markup.inline_keyboard)
                    self.assertIsNone(videos.task)
                    prepare.assert_not_awaited()

                    await dispatcher.feed_update(
                        bot,
                        Update.model_validate(
                            {
                                "update_id": 2,
                                "chosen_inline_result": {
                                    "result_id": result.id,
                                    "from": user,
                                    "query": url,
                                    "inline_message_id": "selected-message",
                                },
                            }
                        ),
                    )
                    await videos.inline_tasks["selected-message"]
                    prepare.assert_awaited_once()
                    _, clear_keyboard, edit = (call.args[0] for call in telegram.await_args_list)
                    self.assertIsInstance(clear_keyboard, EditMessageReplyMarkup)
                    self.assertEqual(clear_keyboard.inline_message_id, "selected-message")
                    self.assertIsNone(clear_keyboard.reply_markup)
                    self.assertIsInstance(edit, EditMessageMedia)
                    self.assertEqual(edit.inline_message_id, "selected-message")
                    self.assertEqual(edit.media.media, "telegram-video")
                finally:
                    await videos.close()


class InlineVideosTests(unittest.TestCase):
    def setUp(self):
        self.settings = Mock(inline_cache_chat_id=0)
        self.database = Mock()
        self.bot = Mock(id=123)
        self.inline = InlineVideos(self.settings, self.database, self.bot, Mock())

    def test_one_supported_link_only(self):
        self.assertIsNotNone(inline_link("https://youtu.be/abcdefghijk"))
        for raw in ("", "hello", "https://example.com/video", "https://www.tiktok.com/@test/live"):
            self.assertIsNone(inline_link(raw))
        self.assertIsNone(inline_link("https://youtu.be/abcdefghijk https://youtu.be/12345678901"))

    def test_ticket_is_user_bound_and_single_use(self):
        raw = "https://youtu.be/abcdefghijk"
        ticket = self.inline.ticket(1, raw)
        self.assertEqual(self.inline.ticket(1, raw), ticket)
        self.assertIsNone(self.inline.consume(2, ticket))
        self.assertEqual(self.inline.consume(1, ticket), raw)
        self.assertIsNone(self.inline.consume(1, ticket))

    def test_cached_single_video(self):
        link = inline_link("https://youtu.be/abcdefghijk")
        self.database.get_delivery_cache.return_value.items.return_value = (Asset("video.mp4", "video"),)
        self.database.file_id.return_value = "telegram-file"
        result = self.inline.result(link, RenderOptions())
        self.assertEqual(result.video_file_id, "telegram-file")
        self.assertEqual(result.id, link.cache_key)
        self.database.get_delivery_cache.return_value.items.return_value = (Asset("photo.jpg", "photo"),)
        self.assertIsNone(self.inline.result(link, RenderOptions()))

    def test_no_staging_without_config(self):
        self.assertFalse(self.inline.prepare(inline_link("https://youtu.be/abcdefghijk"), RenderOptions()))
