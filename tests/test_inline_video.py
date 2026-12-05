import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiogram import Bot, Dispatcher
from aiogram.methods import AnswerInlineQuery, SendMessage
from aiogram.types import Update

from core import texts as T
from core.models import Asset, RenderOptions
from handlers import inline_video, start
from services.inline_video import InlineVideos, inline_link


class InlineQueryHelpTests(unittest.IsolatedAsyncioTestCase):
    async def test_empty_and_unsupported_queries_offer_help_in_private_chat(self):
        app = Mock(accepting=True)
        dispatcher = Dispatcher(app=app)
        dispatcher.include_routers(inline_video.router, start.router)
        user = {"id": 456, "is_bot": False, "first_name": "Test"}
        async with Bot("123:test").context() as bot:
            with patch.object(Bot, "__call__", new_callable=AsyncMock) as send:
                for text in ("", "https://example.com/video"):
                    with self.subTest(text=text):
                        await dispatcher.feed_update(
                            bot,
                            Update.model_validate(
                                {
                                    "update_id": 1,
                                    "inline_query": {
                                        "id": "test",
                                        "from": user,
                                        "query": text,
                                        "offset": "",
                                    },
                                }
                            ),
                        )
                        answer = send.await_args.args[0]
                        self.assertIsInstance(answer, AnswerInlineQuery)
                        self.assertEqual(answer.results, [])
                        self.assertEqual(answer.button.text, T.INLINE_HELP_BUTTON)
                        self.assertEqual(answer.cache_time, 0)
                await dispatcher.feed_update(
                    bot,
                    Update.model_validate(
                        {
                            "update_id": 2,
                            "message": {
                                "message_id": 1,
                                "from": user,
                                "chat": {"id": user["id"], "type": "private"},
                                "date": 1700000000,
                                "text": f"/start {answer.button.start_parameter}",
                            },
                        }
                    ),
                )
                reply = send.await_args.args[0]
                self.assertIsInstance(reply, SendMessage)
                self.assertEqual(reply.chat_id, user["id"])
                self.assertEqual(reply.text, T.INLINE_HELP)
        self.assertEqual(app.inline_videos.mock_calls, [])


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
