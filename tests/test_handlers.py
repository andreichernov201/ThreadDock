import re
import unittest
from datetime import UTC, datetime
from string import Formatter
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher
from aiogram.types import (
    BusinessBotRights,
    BusinessConnection,
    CallbackQuery,
    Chat,
    Message,
    MessageEntity,
    Update,
    User,
    Video,
)

from core import texts as T
from handlers.archive import archive_command, archive_consent
from handlers.callbacks import media_action
from handlers.links import handle_links
from handlers.start import handle_start
from services.application import Application
from services.telegram_setup import configure_telegram, localize_update
from tests.support import DatabaseFixture


def incoming(text="https://youtu.be/abc", *, chat_id=10, sender=20, business=None, bot_sender=False):
    return Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=Chat(id=chat_id, type="supergroup" if chat_id < 0 else "private"),
        from_user=User(id=sender, is_bot=bot_sender, first_name="User"),
        text=text,
        business_connection_id=business,
    )


class HandlerTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.bot = SimpleNamespace(id=123, send_message=AsyncMock(), get_business_connection=AsyncMock())
        self.app = Application(self.settings, self.database, self.bot, None)

    async def test_archive_on_asks_for_consent_and_checks_the_callback(self):
        message = incoming("/archive_on", chat_id=10, sender=10)
        repository = self.app.archive.repository
        with patch.object(Message, "answer", new_callable=AsyncMock) as answer:
            await archive_command(message, self.app)
            buttons = answer.await_args.kwargs["reply_markup"].inline_keyboard[0]
            self.assertFalse(repository.owner(10)["enabled"])
        query = CallbackQuery(
            id="fixture",
            from_user=message.from_user,
            chat_instance="fixture",
            message=message,
            data=buttons[0].callback_data,
        )
        with (
            patch.object(CallbackQuery, "answer", new_callable=AsyncMock),
            patch.object(Message, "edit_text", new_callable=AsyncMock),
        ):
            await archive_consent(query.model_copy(update={"data": "ac:on:arbitrary"}), self.app)
            await archive_consent(query.model_copy(update={"data": buttons[1].callback_data}), self.app)
            await archive_consent(query, self.app)
            self.assertFalse(repository.owner(10)["enabled"])
            with patch.object(Message, "answer", new_callable=AsyncMock) as answer:
                await archive_command(message, self.app)
                data = answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
            await archive_consent(query.model_copy(update={"data": data}), self.app)
            self.assertTrue(repository.owner(10)["enabled"])
        repository.update_owner(10, {"paused": True})
        with patch.object(Message, "answer", new_callable=AsyncMock):
            await archive_command(message, self.app)
        self.assertFalse(repository.owner(10)["paused"])
        self.assertIsNone(repository.owner(20))

    async def test_telegram_command_menu_keeps_group_controls(self):
        bot = SimpleNamespace(
            set_my_commands=AsyncMock(),
            set_my_description=AsyncMock(),
            set_my_short_description=AsyncMock(),
            set_chat_menu_button=AsyncMock(),
        )
        await configure_telegram(bot, self.app.archive.config)
        calls = bot.set_my_commands.await_args_list
        self.assertEqual(
            [entry.command for entry in calls[0].args[0]], ["start", "settings", "archive", "status", "help"]
        )
        self.assertIn("enable", {entry.command for entry in calls[1].args[0]})
        self.assertEqual([call.kwargs["language_code"] for call in calls], ["", "", "ru", "ru", "en", "en"])
        self.assertEqual(calls[-2].args[0][0].description, "Start")
        self.assertEqual(calls[-1].args[0][0].description, "Enable automatic downloads")
        self.assertEqual(bot.set_my_short_description.await_count, 3)
        for call in bot.set_my_commands.await_args_list:
            for entry in call.args[0]:
                self.assertTrue(1 <= len(entry.description) <= 256)
        for call in bot.set_my_description.await_args_list:
            self.assertTrue(1 <= len(call.args[0]) <= 512)
        for call in bot.set_my_short_description.await_args_list:
            self.assertTrue(1 <= len(call.args[0]) <= 120)

    def test_telegram_translations_preserve_template_parameters(self):
        for key, english in T.TELEGRAM_EN.items():
            with self.subTest(key=key):
                russian = T.text(key, "ru")
                self.assertEqual(
                    sorted(field for _, field, _, _ in Formatter().parse(russian) if field),
                    sorted(field for _, field, _, _ in Formatter().parse(english) if field),
                )
                self.assertEqual(
                    sorted(re.findall(r"(?<![\w<])/[a-z_]+", russian)),
                    sorted(re.findall(r"(?<![\w<])/[a-z_]+", english)),
                )
        self.assertNotEqual(T.text("HANDLERS_START_WELCOME", "en"), T.text("HANDLERS_START_WELCOME", "ru"))

    async def test_update_locale_uses_only_the_current_private_owners_preference(self):
        dispatcher = Dispatcher(app=self.app)
        dispatcher.update.outer_middleware(localize_update)
        dispatcher.message.register(handle_start)
        bot = Bot(self.settings.token)
        self.addAsyncCleanup(bot.session.close)
        owner = self.app.archive.repository.ensure_owner(10, "ru")
        self.assertEqual(owner["language"], "ru")
        with patch.object(Message, "answer", new_callable=AsyncMock) as answer:
            for index, (chat_id, sender, language, expected) in enumerate(
                (
                    (10, 10, "en-US", "ru"),
                    (-25, 10, "en-US", "en"),
                    (20, 20, "en-GB", "en"),
                    (30, 30, "fr", "ru"),
                )
            ):
                with self.subTest(chat=chat_id):
                    message = incoming("/start", chat_id=chat_id, sender=sender)
                    message = message.model_copy(
                        update={"from_user": message.from_user.model_copy(update={"language_code": language})}
                    )
                    await dispatcher.feed_update(bot, Update(update_id=index, message=message))
                    answer.assert_awaited_with(T.text("HANDLERS_START_WELCOME", expected))
        self.assertIsNone(self.app.archive.repository.owner(20))
        self.assertIsNone(self.app.archive.repository.owner(30))

    async def test_download_job_keeps_language_for_later_delivery(self):
        message = incoming(chat_id=20, sender=20)
        message = message.model_copy(
            update={"from_user": message.from_user.model_copy(update={"language_code": "en-GB"})}
        )
        await handle_links(message, self.app)
        self.assertEqual(self.database.claim().destination.language, "en")

    async def test_private_message_queues_real_download(self):
        await handle_links(incoming(), self.app)
        self.assertEqual(self.database.claim().url, "https://www.youtube.com/watch?v=abc")
        self.bot.send_message.assert_not_awaited()

    async def test_unsupported_services_are_silent_in_private_chat(self):
        for value in ("https://example.org/post/123", "https://www.soundcloud.com/artist/track"):
            with self.subTest(value=value):
                await handle_links(incoming(value), self.app)
                self.assertIsNone(self.database.claim())
                self.bot.send_message.assert_not_awaited()

    async def test_recorded_rutube_and_twitch_queue_downloads(self):
        for index, value in enumerate(
            ("https://www.twitch.tv/videos/123", "https://rutube.ru/video/0123456789abcdef0123456789abcdef/")
        ):
            await handle_links(incoming(value, chat_id=20 + index, sender=20 + index), self.app)
            job = self.database.claim()
            self.assertIsNotNone(job)
            self.assertEqual(job.url, value)
        self.bot.send_message.assert_not_awaited()

    async def test_unsupported_link_does_not_block_supported_link(self):
        await handle_links(incoming("https://example.org/post/1 https://youtu.be/abc"), self.app)
        self.assertIsNotNone(self.database.claim())
        self.bot.send_message.assert_not_awaited()

    async def test_plain_text_is_silent(self):
        await handle_links(incoming("Привет"), self.app)
        self.assertIsNone(self.database.claim())
        self.bot.send_message.assert_not_awaited()

    async def test_video_with_hidden_source_link_does_not_download_again(self):
        message = incoming().model_copy(
            update={
                "text": None,
                "caption": "Already downloaded video",
                "video": Video(file_id="video", file_unique_id="unique", width=320, height=240, duration=1),
                "caption_entities": [MessageEntity(type="text_link", offset=0, length=7, url="https://youtu.be/abc")],
            }
        )
        await handle_links(message, self.app)
        self.assertIsNone(self.database.claim())
        self.bot.send_message.assert_not_awaited()

    async def test_ready_attachments_ignore_links_in_captions(self):
        for field in (
            "photo",
            "live_photo",
            "video",
            "animation",
            "document",
            "audio",
            "voice",
            "video_note",
            "sticker",
            "paid_media",
        ):
            with self.subTest(field=field):
                await handle_links(incoming().model_copy(update={field: True}), self.app)
                self.assertIsNone(self.database.claim())

    async def test_business_media_opens_reply_window_without_download(self):
        self.database.save_connection("conn", 99, True, True)
        await handle_links(incoming(business="conn").model_copy(update={"video": True}), self.app)
        self.assertTrue(self.database.business_can_send("conn", 10))
        self.assertIsNone(self.database.claim())
        await handle_links(incoming(sender=99, business="conn"), self.app)
        self.assertIsNotNone(self.database.claim())

    async def test_group_disabled_by_default(self):
        await handle_links(incoming(chat_id=-123), self.app)
        self.assertIsNone(self.database.claim())

    async def test_enabled_group_is_quiet_and_queues(self):
        self.database.set_group(-123, True)
        await handle_links(incoming(chat_id=-123), self.app)
        self.assertIsNotNone(self.database.claim())
        self.bot.send_message.assert_not_awaited()

    async def test_duplicate_update_is_idempotent(self):
        await handle_links(incoming(), self.app)
        await handle_links(incoming(), self.app)
        first = self.database.claim()
        self.database.status(first.id, "done")
        self.assertIsNone(self.database.claim())

    async def test_multiple_urls_preserve_order(self):
        await handle_links(incoming("https://youtu.be/abc https://vk.com/video-1_2"), self.app)
        first = self.database.claim()
        self.assertIn("youtube", first.url)
        self.database.status(first.id, "done")
        self.assertIn("vk.com", self.database.claim().url)

    async def test_business_owner_links_are_accepted_inside_reply_window(self):
        self.database.save_connection("conn", 99, True, True)
        self.database.touch_business_chat("conn", 10, datetime.now(UTC).timestamp())
        await handle_links(incoming(sender=99, business="conn"), self.app)
        self.assertEqual(self.database.claim().destination.requester_id, 99)
        self.assertIsNone(await self.app.destination(incoming(sender=123, business="conn", bot_sender=True)))
        automated = incoming(sender=99, business="conn").model_copy(
            update={"sender_business_bot": User(id=123, is_bot=True, first_name="Bot")}
        )
        self.assertIsNone(await self.app.destination(automated))

    async def test_owner_outgoing_does_not_create_a_reply_window(self):
        self.database.save_connection("conn", 99, True, True)
        self.assertIsNone(await self.app.destination(incoming(sender=99, business="conn")))
        self.assertFalse(self.database.business_can_send("conn", 10))

    async def test_plain_incoming_message_opens_window_for_owner_link(self):
        self.database.save_connection("conn", 99, True, True)
        await handle_links(incoming(text="hello", sender=20, business="conn"), self.app)
        await handle_links(incoming(sender=99, business="conn"), self.app)
        self.assertIsNotNone(self.database.claim())

    async def test_owner_link_does_not_renew_incoming_window(self):
        self.database.save_connection("conn", 99, True, True)
        self.assertIsNone(await self.app.destination(incoming(sender=99, business="conn")))
        self.assertFalse(self.database.business_can_send("conn", 10))

    async def test_business_incoming_can_queue(self):
        self.database.save_connection("conn", 99, True, True)
        await handle_links(incoming(business="conn"), self.app)
        job = self.database.claim()
        self.assertEqual(job.destination.business_id, "conn")
        self.assertTrue(self.database.business_can_send("conn", 10))
        self.bot.send_message.assert_not_awaited()

    async def test_revoked_business_rights_are_enforced(self):
        self.database.save_connection("conn", 99, True, False)
        self.assertIsNone(await self.app.destination(incoming(business="conn")))

    async def test_unknown_business_connection_is_resolved(self):
        connection = BusinessConnection(
            id="conn",
            user=User(id=99, is_bot=False, first_name="Owner"),
            user_chat_id=99,
            date=datetime.now(UTC),
            is_enabled=True,
            rights=BusinessBotRights(can_reply=True),
        )
        self.bot.get_business_connection.return_value = connection
        self.assertIsNotNone(await self.app.destination(incoming(business="conn")))
        self.bot.get_business_connection.assert_awaited_once_with("conn")

    async def test_other_user_cannot_use_media_button(self):
        job = self.job()
        query = SimpleNamespace(
            data=f"m:{job.id}:audio",
            from_user=User(id=999, is_bot=False, first_name="Other"),
            message=incoming(),
            answer=AsyncMock(),
            id="callback",
        )
        await media_action(query, self.app)
        self.assertTrue(query.answer.call_args.kwargs.get("show_alert"))

    async def test_valid_button_enqueues_action(self):
        job = self.job()
        self.database.complete_job(job.id)
        query = SimpleNamespace(
            data=f"m:{job.id}:audio",
            from_user=User(id=20, is_bot=False, first_name="Owner"),
            message=incoming(),
            answer=AsyncMock(),
            id="callback",
        )
        await media_action(query, self.app)
        self.assertEqual(self.database.claim().mode, "audio")

    async def test_ten_button_clicks_only_enqueue_one_action(self):
        job = self.job()
        self.database.complete_job(job.id)
        for index in range(10):
            await media_action(
                SimpleNamespace(
                    data=f"m:{job.id}:audio",
                    from_user=incoming().from_user,
                    message=incoming(),
                    answer=AsyncMock(),
                    id=f"click-{index}",
                ),
                self.app,
            )
        action = self.database.claim()
        self.assertEqual(action.mode, "audio")
        self.database.complete_job(action.id)
        self.assertIsNone(self.database.claim())

    async def test_retry_clicks_reuse_failure_once(self):
        job = self.job(mode="photos")
        self.database.delivered_piece(job.id, 0, [123])
        self.database.status(job.id, "failed", "source_temporary")
        self.database.offer_retry(job.id)
        for index in range(10):
            await media_action(
                SimpleNamespace(
                    data=f"r:{job.id}:{job.attempts}",
                    from_user=incoming().from_user,
                    message=incoming(),
                    answer=AsyncMock(),
                    id=f"click-{index}",
                ),
                self.app,
            )
        retry = self.database.claim()
        self.assertEqual(retry.id, job.id)
        self.assertEqual(retry.mode, "photos")
        self.assertEqual(retry.progress, 1)
        self.database.complete_job(retry.id)
        self.assertIsNone(self.database.claim())
