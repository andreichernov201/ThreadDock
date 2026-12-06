import tempfile
import unittest
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiogram import Bot, Dispatcher
from aiogram.methods import AnswerInlineQuery, EditMessageMedia, EditMessageReplyMarkup
from aiogram.types import InlineQueryResultArticle, Update

from core import texts as T
from core.models import Asset, MediaBundle, RenderOptions
from handlers import inline_video
from services.inline_video import InlineVideos, inline_link


class InlineSelectionTests(unittest.IsolatedAsyncioTestCase):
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

        async def cache_prepared_video(*args):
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
                    self.assertEqual(result.thumbnail_url, "https://archive.example.org/assets/inline-video.jpg")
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
