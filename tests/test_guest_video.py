import tempfile
import unittest
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import AnswerGuestQuery, DeleteMessage, SendVideo
from aiogram.types import InlineQueryResultCachedVideo, Update

from core import texts as T
from core.models import Asset, CacheScope, MediaBundle
from handlers import inline_video
from services.inline_video import InlineVideos
from storage.database import Database

VIDEO_URL = "https://youtu.be/abcdefghijk"


class GuestVideoTests(unittest.IsolatedAsyncioTestCase):
    async def test_guest_update_prepares_video_and_answers_original_query(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "cache" / "media"
            media.mkdir(parents=True)
            (media / "video.mp4").write_bytes(b"synthetic fixture")
            bundle = MediaBundle(media, VIDEO_URL, "YouTube", "Test", Asset("video.mp4", "video"))
            pipeline = SimpleNamespace(fetch=AsyncMock(return_value=bundle), using=lambda _: nullcontext())
            settings = SimpleNamespace(
                inline_cache_chat_id=-100123,
                queue_capacity=4,
                queue_user_capacity=2,
                max_upload_bytes=1000,
                request_timeout=5,
            )

            async def telegram(method, **kwargs):
                if isinstance(method, SendVideo):
                    return SimpleNamespace(video=SimpleNamespace(file_id="telegram-video"), message_id=71)
                if isinstance(method, AnswerGuestQuery) and method.guest_query_id == "uncertain":
                    raise TelegramNetworkError(method=method, message="test transport timeout")
                return True

            async with Bot("123:test").context() as bot:
                database_path = root / "db.sqlite3"
                database = Database(database_path, root)
                app = SimpleNamespace(accepting=True, inline_videos=InlineVideos(settings, database, bot, pipeline))
                dispatcher = Dispatcher(app=app)
                dispatcher.include_router(deepcopy(inline_video.router))
                self.assertIn("guest_message", dispatcher.resolve_used_update_types())
                send = AsyncMock(side_effect=telegram)
                with patch.object(Bot, "__call__", new=send):
                    try:
                        await dispatcher.feed_update(bot, guest_update("first", f"@bot {VIDEO_URL}"))
                        await app.inline_videos.guest_tasks["first"]
                        upload, delete, answer = (call.args[0] for call in send.await_args_list)
                        self.assertIsInstance(upload, SendVideo)
                        self.assertEqual(upload.chat_id, settings.inline_cache_chat_id)
                        self.assertIsInstance(delete, DeleteMessage)
                        self.assertEqual(delete.message_id, 71)
                        self.assertIsInstance(answer, AnswerGuestQuery)
                        self.assertEqual(answer.guest_query_id, "first")
                        self.assertIsInstance(answer.result, InlineQueryResultCachedVideo)
                        self.assertEqual(answer.result.video_file_id, "telegram-video")

                        await dispatcher.feed_update(bot, guest_update("uncertain", f"@bot {VIDEO_URL}"))
                        await app.inline_videos.guest_tasks["uncertain"]
                    finally:
                        await app.inline_videos.close()
                        database.close()

                    database = Database(database_path, root)
                    app.inline_videos = InlineVideos(settings, database, bot, pipeline)
                    try:
                        send.reset_mock()
                        await dispatcher.feed_update(bot, guest_update("uncertain", f"@bot {VIDEO_URL}"))
                        self.assertNotIn("uncertain", app.inline_videos.guest_tasks)
                        send.assert_not_awaited()

                        await dispatcher.feed_update(bot, guest_update("invalid", "@bot https://example.com/video"))
                        await app.inline_videos.guest_tasks["invalid"]
                        answer = send.await_args.args[0]
                        self.assertEqual(answer.guest_query_id, "invalid")
                        self.assertEqual(answer.result.input_message_content.message_text, T.GUEST_VIDEO_LINK_REQUIRED)
                        pipeline.fetch.assert_awaited_once()
                        self.assertEqual(pipeline.fetch.await_args.kwargs["scope"], CacheScope.user(456))
                        send.reset_mock()
                        await dispatcher.feed_update(bot, guest_update("other", f"@bot {VIDEO_URL}", user_id=789))
                        await app.inline_videos.guest_tasks["other"]
                        upload, delete, answer = (call.args[0] for call in send.await_args_list)
                        self.assertIsInstance(upload, SendVideo)
                        self.assertIsInstance(delete, DeleteMessage)
                        self.assertEqual(answer.guest_query_id, "other")
                        self.assertEqual(answer.result.video_file_id, "telegram-video")
                        self.assertEqual(pipeline.fetch.await_count, 2)
                        self.assertEqual(pipeline.fetch.await_args.kwargs["scope"], CacheScope.user(789))
                    finally:
                        await app.inline_videos.close()
                        database.close()


def guest_update(query_id: str, message: str, user_id: int = 456) -> Update:
    return Update.model_validate(
        {
            "update_id": 1,
            "guest_message": {
                "message_id": 1,
                "date": 1700000000,
                "from": {"id": user_id, "first_name": "Test", "is_bot": False},
                "chat": {"id": -10012345, "type": "supergroup", "title": "Synthetic chat"},
                "guest_query_id": query_id,
                "text": message,
            },
        }
    )
