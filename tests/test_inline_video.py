import asyncio
import tempfile
import unittest
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerInlineQuery, EditMessageMedia, EditMessageReplyMarkup, EditMessageText, SendMessage
from aiogram.types import InlineQueryResultArticle, InlineQueryResultCachedPhoto, InlineQueryResultCachedVideo, Update

from core import texts as T
from core.errors import MediaError
from core.models import Asset, CacheScope, Destination, MediaBundle, RenderOptions
from handlers import inline_video, start
from services.application import Application
from services.inline_video import InlineContext, InlineVideos, PrepareFailure, inline_link
from services.telegram_setup import localize_update
from tests.support import DatabaseFixture

CONTEXT = InlineContext(CacheScope.user(456), RenderOptions())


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
        video = InlineQueryResultCachedVideo(id="cached", video_file_id="telegram-video", title="Send")
        with patch.object(
            self.app.inline_videos, "result", side_effect=lambda link, render, mode: video if mode == "video" else None
        ):
            cached = await self.query(user, url)
        self.assertEqual(cached.results, [video])
        self.assertIsNone(cached.button)

        fallback = await self.query(user, url)
        self.assertEqual(fallback.results, [])
        self.assertEqual(fallback.button.text, T.text("INLINE_OPEN_BOT", "en"))
        self.assertTrue(fallback.button.start_parameter.startswith("iv_"))
        self.assertEqual(self.app.inline_videos.consume(user["id"], fallback.button.start_parameter), (url, "video"))

    async def test_rejected_cached_file_offers_only_private_fallback(self):
        url = "https://youtu.be/abcdefghijk"
        photo = InlineQueryResultCachedPhoto(id="test", photo_file_id="photo", title="Photo")
        query = SimpleNamespace(
            query=url,
            from_user=SimpleNamespace(id=456),
            answer=AsyncMock(
                side_effect=[
                    TelegramBadRequest(
                        method=AnswerInlineQuery(inline_query_id="q", results=[photo]), message="Bad Request"
                    ),
                    True,
                ]
            ),
        )
        with patch.object(self.app.inline_videos, "result", return_value=photo):
            await inline_video.handle_inline(query, self.app)
        self.assertEqual(query.answer.await_count, 2)
        fallback = query.answer.await_args
        self.assertEqual(fallback.args, ([],))
        token = fallback.kwargs["button"].start_parameter
        self.assertEqual(self.app.inline_videos.consume(456, token), (url, "video"))

    async def test_only_requester_can_reuse_private_delivery_in_inline_query(self):
        url = "https://youtu.be/abcdefghijk"
        user = {"id": 456, "first_name": "Test", "is_bot": False}
        self.assertEqual(self.app.submit(Destination(456, 1, 456), url), (1, []))
        job = self.database.claim()
        bundle = self.bundle()
        self.database.remember_delivery(job.cache_key, bundle)
        self.database.save_file_id(self.bot.id, job.cache_key, "video.mp4", "video", "mine")
        mine = await self.query(user, url)
        self.assertEqual(mine.results[0].video_file_id, "mine")
        other = await self.query(dict(user, id=789), url)
        self.assertEqual(other.results, [])
        self.assertIsNotNone(other.button)

    async def test_cached_album_with_originals_and_sound_offers_one_send(self):
        user = {"id": 456, "first_name": "Test", "is_bot": False}
        url = "https://www.instagram.com/p/example/"
        link = inline_link(url)
        context = self.app.inline_videos.context(456)
        key = context.cache_key(link.cache_key)
        bundle = self.bundle()
        assets = (Asset("one.jpg", "photo"), Asset("two.mp4", "video"))

        bundle = replace(bundle, media=assets, originals=assets[:1], audio=Asset("song.m4a", "audio"))
        self.database.remember_delivery(key, bundle)
        for asset in bundle.assets:
            self.database.save_file_id(self.bot.id, key, asset.filename, asset.kind, asset.filename)
        answer = await self.query(user, url)
        self.assertEqual([r.title for r in answer.results], ["Отправить"])
        self.assertIsNone(answer.button)
        blocks = answer.results[0].input_message_content.rich_message.blocks[0].blocks
        self.assertEqual([b.type for b in blocks], ["photo", "video"])

    async def test_single_action_carries_saved_album_preference_to_private_fallback(self):
        user = {"id": 456, "first_name": "Test", "is_bot": False}
        url = "https://www.instagram.com/p/example/"
        self.database.set_preference("user", 456, "mode", "photos")
        answer = await self.query(user, url)
        self.assertEqual(answer.results, [])
        self.assertEqual(self.app.inline_videos.consume(456, answer.button.start_parameter), (url, "album"))

    def test_ticket_is_user_bound_and_single_use(self):
        raw = "https://youtu.be/abcdefghijk"
        ticket = self.app.inline_videos.ticket(1, raw)
        self.assertEqual(self.app.inline_videos.ticket(1, raw), ticket)
        self.assertIsNone(self.app.inline_videos.consume(2, ticket))
        self.assertEqual(self.app.inline_videos.consume(1, ticket), (raw, "video"))
        self.assertIsNone(self.app.inline_videos.consume(1, ticket))

    async def test_when_stopping_inline_query_returns_an_empty_answer(self):
        self.app.accepting = False
        user = {"id": 456, "first_name": "Test", "is_bot": False}
        answer = await self.query(user, "")
        self.assertEqual(answer.results, [])
        self.assertIsNone(answer.button)


class InlineSelectionTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_preparation_does_not_share_another_users_result(self):
        link = inline_link("https://youtu.be/abcdefghijk")
        database = Mock()
        database.get_delivery_cache.return_value = None
        videos = InlineVideos(SimpleNamespace(inline_cache_chat_id=-100123), database, Mock(), Mock())
        other = InlineContext(CacheScope.user(789), CONTEXT.render)
        first = InlineQueryResultCachedVideo(id="first", video_file_id="mine", title="Test")
        second = InlineQueryResultCachedVideo(id="second", video_file_id="other", title="Test")
        with patch.object(videos, "_prepare", new=AsyncMock(side_effect=[first, second])) as prepare:
            results = await asyncio.gather(videos._prepared_result(link, CONTEXT), videos._prepared_result(link, other))
        self.assertEqual(results, [first, second])
        self.assertEqual(prepare.await_count, 2)

    async def test_inline_source_failure_reports_source_not_format_and_remains_typed_during_backoff(self):
        link = inline_link("https://www.instagram.com/share/Synthetic1/")
        settings = SimpleNamespace(inline_cache_chat_id=-100123, request_timeout=5)
        pipeline = SimpleNamespace(fetch=AsyncMock(side_effect=MediaError("private detail", code="authentication")))
        videos = InlineVideos(settings, self.database, SimpleNamespace(id=123), pipeline)
        self.addAsyncCleanup(videos.close)
        with T.use_language("en"), self.assertLogs("services.inline_video", level="WARNING") as logs:
            deadline = asyncio.get_running_loop().time() + 5
            first = await videos._reply_result(link, 456, deadline)
            second = await videos._reply_result(link, 456, deadline)
            third = await videos._reply_result(link, 789, deadline)
            self.assertEqual((first, second, third), (T.text("DOWNLOAD_UNAVAILABLE"),) * 3)
            self.assertNotEqual(first, T.text("INLINE_REGULAR_REQUIRED"))
        self.assertEqual(pipeline.fetch.await_count, 2)
        self.assertIn("code=authentication", " ".join(logs.output))
        self.assertNotIn("private detail", " ".join(logs.output))

    async def test_inline_source_rate_limit_and_internal_failure_use_localized_copy(self):
        link = inline_link("https://www.instagram.com/p/FixtureCode/")
        settings = SimpleNamespace(inline_cache_chat_id=-100123, request_timeout=5)
        cases = (
            (MediaError("fixture", code="source_rate_limited", retryable=True), "DOWNLOAD_SOURCE_RATE_LIMITED"),
            (MediaError("fixture", code="apify_public_unverified"), "HANDLERS_APIFY_UNVERIFIED"),
            (MediaError("fixture", code="file_too_large"), "DOWNLOAD_TOO_LARGE"),
            (MediaError("fixture", code="network", retryable=True), "DOWNLOAD_TRY_LATER"),
            (RuntimeError("fixture"), "SERVICES_JOBS_INTERNAL_ERROR"),
        )
        for error, key in cases:
            with self.subTest(key=key), T.use_language("ru"):
                pipeline = SimpleNamespace(fetch=AsyncMock(side_effect=error))
                videos = InlineVideos(settings, self.database, SimpleNamespace(id=123), pipeline)
                deadline = asyncio.get_running_loop().time() + 5
                try:
                    self.assertEqual(await videos._reply_result(link, 456, deadline), T.text(key))
                finally:
                    await videos.close()

    async def test_inline_failed_prepare_does_not_shadow_successful_delivery_cache(self):
        link = inline_link("https://www.instagram.com/p/FixtureCode/")
        settings = SimpleNamespace(inline_cache_chat_id=-100123, request_timeout=5)
        videos = InlineVideos(settings, self.database, SimpleNamespace(id=123), Mock())
        self.addAsyncCleanup(videos.close)
        cached = InlineQueryResultCachedVideo(id="cached", video_file_id="mine", title="Test")
        with (
            patch.object(videos, "result", side_effect=[None, cached]),
            patch.object(videos, "_prepare", new=AsyncMock(return_value=PrepareFailure("authentication"))),
        ):
            self.assertEqual(await videos._prepared_result(link, CONTEXT), cached)

    async def test_cold_single_photo_replaces_the_placeholder_with_a_photo(self):
        link = inline_link("https://www.instagram.com/p/example/")
        settings = SimpleNamespace(inline_cache_chat_id=-100123, request_timeout=5, max_upload_bytes=1000)
        database = Mock()
        database.get_delivery_cache.return_value = None
        database.file_id.return_value = None
        bot = SimpleNamespace(
            id=123,
            send_photo=AsyncMock(
                return_value=SimpleNamespace(
                    message_id=1, photo=[SimpleNamespace(file_id="small"), SimpleNamespace(file_id="large")]
                )
            ),
            delete_message=AsyncMock(),
            edit_message_media=AsyncMock(),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            photo = Asset("photo.jpg", "photo")
            photo.path(root).write_bytes(b"synthetic fixture")
            bundle = MediaBundle(root, link.url, link.platform, "Test", None, originals=(photo,))
            pipeline = SimpleNamespace(fetch=AsyncMock(return_value=bundle), using=lambda _: nullcontext())
            videos = InlineVideos(settings, database, bot, pipeline)
            self.addAsyncCleanup(videos.close)
            result = await videos._prepared_result(link, CONTEXT)
            await videos._edit_inline("inline-photo", result)
        self.assertIsInstance(result, InlineQueryResultCachedPhoto)
        media = bot.edit_message_media.await_args.kwargs["media"]
        self.assertEqual((media.type, media.media), ("photo", "large"))
        database.save_file_id.assert_called_once_with(
            123, CONTEXT.cache_key(link.cache_key), "photo.jpg", "photo", "large", generation=root.name
        )

    async def test_cold_mixed_album_keeps_order_across_cache_and_new_uploads(self):
        link = inline_link("https://www.instagram.com/p/example/")
        settings = SimpleNamespace(inline_cache_chat_id=-100123, request_timeout=5, max_upload_bytes=1000)
        database = Mock()
        database.get_delivery_cache.return_value = None
        database.file_id.side_effect = lambda _, key, filename, kind, *, generation: (
            "cached-video" if kind == "video" else None
        )
        bot = SimpleNamespace(
            id=123,
            send_media_group=AsyncMock(
                return_value=[
                    SimpleNamespace(message_id=1, photo=[SimpleNamespace(file_id="first-photo")]),
                    SimpleNamespace(message_id=2, photo=[SimpleNamespace(file_id="last-photo")]),
                ]
            ),
            delete_messages=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            assets = (Asset("first.jpg", "photo"), Asset("middle.mp4", "video"), Asset("last.jpg", "photo"))
            for asset in (assets[0], assets[2]):
                asset.path(root).write_bytes(b"synthetic fixture")
            bundle = MediaBundle(root, link.url, link.platform, "Test", None, media=assets, comment="Comment")
            videos = InlineVideos(
                settings,
                database,
                bot,
                SimpleNamespace(fetch=AsyncMock(return_value=bundle), using=lambda _: nullcontext()),
            )
            self.addAsyncCleanup(videos.close)
            result = await videos._prepared_result(link, CONTEXT)
            await videos._edit_inline("album", result)
        bot.send_media_group.assert_awaited_once()
        bot.delete_messages.assert_awaited_once()
        rich = bot.edit_message_text.await_args.kwargs["rich_message"]
        self.assertEqual(rich, result.input_message_content.rich_message)
        album = rich.blocks[0]
        self.assertEqual([block.type for block in album.blocks], ["photo", "video", "photo"])
        self.assertEqual(
            [album.blocks[0].photo.media, album.blocks[1].video.media, album.blocks[2].photo.media],
            ["first-photo", "cached-video", "last-photo"],
        )
        self.assertIn("Comment", album.caption.text)
        self.assertEqual(database.save_file_id.call_count, 2)
        database.remember_delivery.assert_called_once()

    async def test_cold_audio_requests_extraction_and_replaces_the_placeholder(self):
        link = inline_link("https://youtu.be/abcdefghijk")
        settings = SimpleNamespace(inline_cache_chat_id=-100123, request_timeout=5, max_upload_bytes=1000)
        database = Mock()
        database.get_delivery_cache.return_value = None
        database.file_id.return_value = None
        bot = SimpleNamespace(
            id=123,
            send_audio=AsyncMock(return_value=SimpleNamespace(message_id=1, audio=SimpleNamespace(file_id="track"))),
            delete_message=AsyncMock(),
            edit_message_media=AsyncMock(),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            audio = Asset("audio.mp3", "audio")
            audio.path(root).write_bytes(b"synthetic fixture")
            bundle = MediaBundle(root, link.url, link.platform, "Test", None, audio=audio)
            pipeline = SimpleNamespace(fetch=AsyncMock(return_value=bundle), using=lambda _: nullcontext())
            videos = InlineVideos(settings, database, bot, pipeline)
            self.addAsyncCleanup(videos.close)
            result = await videos._prepared_result(link, CONTEXT, "audio")
            await videos._edit_inline("audio", result)
        self.assertTrue(pipeline.fetch.await_args.kwargs["audio"])
        media = bot.edit_message_media.await_args.kwargs["media"]
        self.assertEqual((media.type, media.media), ("audio", "track"))

    async def test_definite_media_rejection_offers_regular_delivery_with_same_mode(self):
        link = inline_link("https://www.instagram.com/p/example/")
        result = InlineQueryResultCachedPhoto(id="test", photo_file_id="photo", title="Photo")
        error = TelegramBadRequest(method=EditMessageText(text="Preparing"), message="Bad Request: media unavailable")
        bot = SimpleNamespace(
            edit_message_media=AsyncMock(side_effect=error),
            edit_message_text=AsyncMock(),
            me=AsyncMock(return_value=SimpleNamespace(username="ExampleBot")),
        )
        videos = InlineVideos(SimpleNamespace(), self.database, bot, Mock())
        await videos._edit_inline("photo", result, regular=(456, link.url, "photos"))
        payload = bot.edit_message_text.await_args.kwargs
        self.assertEqual(payload["text"], T.INLINE_REGULAR_REQUIRED)
        ticket = payload["reply_markup"].inline_keyboard[0][0].url.split("start=")[1]
        self.assertIsNone(videos.consume(999, ticket))
        self.assertEqual(videos.consume(456, ticket), (link.url, "photos"))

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
                for _ in range(2):
                    result = await videos._prepared_result(link, CONTEXT)
                    self.assertEqual(result.video_file_id, "telegram-video")
                self.assertEqual(pipeline.fetch.await_count, 2)
                self.assertEqual(bot.delete_message.await_count, 2)
                database.save_file_id.assert_not_called()
                database.remember_delivery.assert_not_called()
            finally:
                await videos.close()

    async def test_query_waits_for_selection_then_edits_the_sent_message(self):
        settings = SimpleNamespace(
            inline_cache_chat_id=-100123, queue_capacity=4, queue_user_capacity=2, request_timeout=5
        )
        database = Mock(wraps=self.database)
        database.preferences.return_value = {"photo_seconds": 3, "live_limit": 0}
        database.get_delivery_cache.return_value = None
        database.get_cache.return_value = None
        url = "https://youtu.be/abcdefghijk"
        user = {"id": 456, "first_name": "Test", "is_bot": False}

        async def cache_prepared_video(*args, **kwargs):
            cache = Mock()
            cache.items.return_value = (Asset("video.mp4", "video"),)
            cache.comment = ""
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
                    self.assertEqual(
                        [option.title for option in answer.results],
                        [T.INLINE_SEND_MEDIA],
                    )
                    self.assertIsNone(answer.button)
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

    def test_cached_single_video(self):
        link = inline_link("https://youtu.be/abcdefghijk")
        self.database.get_delivery_cache.return_value.items.return_value = (Asset("video.mp4", "video"),)
        self.database.file_id.return_value = "telegram-file"
        result = self.inline.result(link, CONTEXT)
        self.assertEqual(result.video_file_id, "telegram-file")
        self.assertEqual(result.id, CONTEXT.cache_key(link.cache_key))
        self.database.get_delivery_cache.return_value.items.return_value = (Asset("photo.jpg", "photo"),)
        photo = self.inline.result(link, CONTEXT)
        self.assertIsInstance(photo, InlineQueryResultCachedPhoto)
        self.assertEqual(photo.photo_file_id, "telegram-file")
        self.assertIsNone(self.inline.result(link, CONTEXT, video_only=True))

    def test_cached_audio_and_document_keep_their_media_types(self):
        link = inline_link("https://youtu.be/abcdefghijk")
        with tempfile.TemporaryDirectory() as directory:
            document = Asset("file.pdf", "document")
            audio = Asset("track.mp3", "audio")
            bundle = MediaBundle(Path(directory), link.url, link.platform, "Test", None, audio=audio, media=(document,))
            self.database.get_delivery_cache.return_value = bundle
            self.database.file_id.side_effect = lambda _, key, filename, kind, *, generation: filename
            video_mode = self.inline.result(link, CONTEXT)
            audio_mode = self.inline.result(link, CONTEXT, "audio")
        self.assertEqual(video_mode.document_file_id, "file.pdf")
        self.assertEqual(audio_mode.audio_file_id, "track.mp3")
        self.assertNotEqual(video_mode.id, audio_mode.id)

    def test_primary_audio_when_no_visual_media(self):
        link = inline_link("https://youtu.be/abcdefghijk")
        bundle = MediaBundle(Path("."), link.url, link.platform, "Test", None, audio=Asset("track.m4a", "audio"))
        self.database.get_delivery_cache.return_value = bundle
        self.database.file_id.return_value = "track"
        self.assertEqual(self.inline.result(link, CONTEXT).audio_file_id, "track")

    def test_no_staging_without_config(self):
        self.assertFalse(self.inline.prepare(inline_link("https://youtu.be/abcdefghijk"), CONTEXT))
