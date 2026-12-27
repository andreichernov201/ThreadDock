import asyncio
import time
import unittest
from copy import deepcopy
from dataclasses import replace
from unittest.mock import patch

from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import CopyMessage, DeleteBusinessMessages, DeleteMessages, GetBusinessConnection, SendMessage
from aiogram.types import BusinessBotRights, BusinessConnection, Message, MessageId, Update, User

from core import texts as T
from core.models import Destination
from handlers import archive, business, chat_tools, links
from services.application import Application
from services.chat_tools.commands import ascii_art, mute_seconds, parse, random_number
from services.chat_tools.jobs import ToolJobs
from services.chat_tools.models import ChatScope, ChatToolError
from services.chat_tools.runtime import ChatTools
from services.telegram_setup import localize_update, verify_bot_username
from tests.support import DatabaseFixture

OWNER, OTHER = 10, 20
PEER, SECOND = 110, 120
PLAIN_LINK = "https://youtu.be/fixture"
KEEP_PRIVATE = "synthetic-no-command-content-on-disk"


class TelegramFixture(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []
        self.after = None
        self.undo_allowed = True
        self.seconds = int(time.time())

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if self.after is not None:
            await self.after(method)
        if isinstance(method, GetBusinessConnection):
            self.assert_route(method.business_connection_id)
            return BusinessConnection(
                id=method.business_connection_id,
                user=self.user(int(method.business_connection_id[4:])),
                user_chat_id=OWNER,
                date=self.seconds,
                is_enabled=True,
                rights=BusinessBotRights(can_reply=True, can_delete_sent_messages=self.undo_allowed),
            )
        if isinstance(method, (DeleteBusinessMessages, DeleteMessages)):
            return True
        if isinstance(method, CopyMessage):
            return MessageId(message_id=500 + len(self.calls))
        if not isinstance(method, SendMessage):
            raise AssertionError(type(method).__name__)
        return Message(
            message_id=500 + len(self.calls),
            chat={"id": method.chat_id, "type": "private"},
            date=self.seconds,
            from_user=self.user(bot.id, is_bot=True),
            text=method.text,
        )

    @staticmethod
    def user(identity, *, is_bot=False, language="en"):
        return User(id=identity, is_bot=is_bot, first_name="Fixture", language_code=language)

    @staticmethod
    def assert_route(identifier):
        if identifier not in {"biz-10", "biz-20"}:
            raise AssertionError(identifier)

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        raise AssertionError("Unexpected network input")
        yield b""


class ProbeAdapter:
    names = frozenset({"probe", "download"})

    def __init__(self):
        self.calls = []
        self.started = asyncio.Event()
        self.stopped = asyncio.Event()
        self.finish = asyncio.Event()

    async def run(self, request):
        self.calls.append(request)
        self.started.set()
        try:
            await self.finish.wait()
        finally:
            self.stopped.set()
        return ()


class ToolRoutingTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.telegram = TelegramFixture()
        self.bot = Bot(self.settings.token, session=self.telegram)
        self.addAsyncCleanup(self.bot.session.close)
        settings = replace(
            self.settings,
            chat_tools_enabled=True,
            chat_tools_owner_ids=frozenset({OWNER, OTHER}),
            chat_tools_test_owner_ids=frozenset({OWNER, OTHER}),
        )
        self.now = self.telegram.seconds
        self.monotonic = 100.0
        self.adapter = ProbeAdapter()

        def tools(app):
            return ChatTools(app, adapters=(self.adapter,), wall=lambda: self.now, clock=lambda: self.monotonic)

        with patch("services.application.ChatTools", side_effect=tools):
            self.app = Application(settings, self.database, self.bot, None)
        self.tools = self.app.chat_tools
        self.addAsyncCleanup(self.tools.close)
        self.now += 1
        self.counter = 0
        for owner in (OWNER, OTHER):
            self.database.save_connection(f"biz-{owner}", owner, True, True)
            self.app.archive.repository.save_connection(
                f"biz-{owner}", owner, True, {"can_reply": True}, connected_at=self.now
            )
            for chat in (PEER, SECOND):
                self.database.touch_business_chat(f"biz-{owner}", chat, self.now)
        self.dispatcher = Dispatcher(app=self.app)
        self.dispatcher.update.outer_middleware(localize_update)
        self.dispatcher.include_routers(
            deepcopy(archive.router), deepcopy(business.router), deepcopy(chat_tools.router), deepcopy(links.router)
        )

    def message(self, text="", *, chat=PEER, sender=OWNER, connection="biz-10", **fields):
        self.counter += 1
        return Message(
            message_id=fields.pop("message_id", self.counter),
            chat={"id": chat, "type": fields.pop("chat_type", "private")},
            from_user=fields.pop("from_user", self.telegram.user(sender)),
            text=text or None,
            date=fields.pop("date", self.now),
            business_connection_id=connection,
            **fields,
        )

    async def update(self, message, *, edited=False, settle=True):
        self.counter += 1
        field = (
            "edited_business_message" if edited else "business_message" if message.business_connection_id else "message"
        )
        await self.dispatcher.feed_update(self.bot, Update(update_id=self.counter, **{field: message}))
        if settle:
            for _ in range(4):
                await asyncio.sleep(0)

    def direct(self, text="", *, owner=OWNER, **fields):
        return self.message(text, chat=owner, sender=owner, connection=None, **fields)

    def sent(self):
        return [call for call in self.telegram.calls if isinstance(call, SendMessage)]

    async def test_real_dispatcher_owner_reply_and_duplicate(self):
        owned = self.message(".random -7 -7")
        await self.update(owned)
        await self.update(owned)
        [sent] = self.sent()
        self.assertEqual((sent.chat_id, sent.business_connection_id, sent.text), (PEER, "biz-10", "-7"))
        self.assertEqual(sent.reply_parameters.message_id, owned.message_id)
        self.assertTrue(sent.link_preview_options.is_disabled)
        self.assertIsNone(self.database.claim())
        self.assertFalse(self.app.archive.repository.owner(OWNER)["enabled"])

    async def test_outsider_forward_offline_bot_and_edits_do_not_run_commands(self):
        relayed = self.telegram.user(998, is_bot=True)
        for message in (
            self.message(".random 9 9", sender=PEER),
            self.message(".random 9 9", sender=OTHER),
            self.message(".random 9 9", sender_business_bot=relayed),
            self.message(".random 9 9", via_bot=relayed),
            self.message(".random 9 9", is_from_offline=True),
            self.message(".random 9 9", chat_type="group"),
            self.message(".random 9 9", chat=OWNER, connection=None, sender=OTHER),
            self.message(".random 9 9", has_protected_content=True),
            self.message(".random 9 9", message_id=0, ephemeral_message_id=7),
            self.message(
                ".random 9 9",
                forward_origin={"type": "user", "date": self.now, "sender_user": self.telegram.user(PEER)},
            ),
        ):
            await self.update(message)
        await self.update(self.message(".random 1 1", edit_date=self.now), edited=True)
        self.assertEqual(self.telegram.calls, [])
        self.assertEqual(self.tools.state.conversations, {})

    async def test_can_reply_and_age_are_current(self):
        self.database.touch_business_chat("biz-10", 130, self.now - 90_000)
        await self.update(self.message(".status", chat=130))
        self.database.save_connection("biz-10", OWNER, True, False)
        await self.update(self.message(".status"))
        self.database.save_connection("biz-10", OWNER, True, True)
        await self.update(self.message(".status", date=self.now - 1))
        await self.update(self.message(".status", date=self.now - 300))
        self.assertEqual(self.telegram.calls, [])
        original = self.message("incoming", chat=130, sender=130, date=self.now - 10)
        await self.update(self.message(".status", chat=130, reply_to_message=original))
        self.assertEqual(self.sent()[0].chat_id, 130)

    async def test_mute_is_scoped_and_unmute_restores_legacy_links(self):
        await self.update(self.message(".mute 30m"), settle=False)
        await self.update(self.message(PLAIN_LINK))
        await self.update(self.message(".random 2 2"))
        self.assertIsNone(self.database.claim())
        await self.update(self.message(PLAIN_LINK, chat=SECOND))
        self.assertEqual(self.database.claim().destination.chat_id, SECOND)
        await self.update(self.message(".unmute", chat=SECOND))
        await self.update(self.message(PLAIN_LINK))
        self.assertIsNone(self.database.claim())
        await self.update(self.message(".unmute"), settle=False)
        await self.update(self.message(PLAIN_LINK))
        self.assertEqual(self.database.claim().destination.chat_id, PEER)
        self.assertTrue(any(message.text == "2" for message in self.sent()))

    async def test_default_off_uses_existing_pipeline(self):
        self.app.chat_tools = None
        self.app.settings = self.app.delivery.settings = replace(self.app.settings, chat_tools_enabled=False)
        await self.update(self.message(".mute 30m"))
        await self.update(self.message(PLAIN_LINK, sender=PEER))
        self.assertEqual(self.database.claim().destination.chat_id, PEER)
        self.assertEqual(self.telegram.calls, [])

    async def test_automatic_business_download_checks_participant_and_current_permission(self):
        peer = 130
        unrelated = self.message(PLAIN_LINK, chat=peer, sender=OTHER)
        self.assertIsNone(await self.app.destination(unrelated))
        self.assertFalse(self.database.business_can_send("biz-10", peer))
        await self.update(unrelated)
        self.assertIsNone(self.database.claim())
        await self.update(self.message(PLAIN_LINK, chat=peer, sender=peer))
        self.assertIsNone(self.database.claim())
        self.assertTrue(self.database.business_can_send("biz-10", peer))
        self.assertEqual(self.app.submit(Destination(peer, 73, peer, business_id="biz-10"), PLAIN_LINK), (0, []))
        await self.update(self.message(PLAIN_LINK, chat=peer))
        job = self.database.claim()
        self.assertEqual(job.destination.requester_id, OWNER)
        self.assertTrue(self.app.delivery.permitted(job.destination))
        self.database.save_connection("biz-10", OWNER, True, False)
        self.assertFalse(self.app.delivery.permitted(job.destination))
        with patch.object(self.app.queue.pipeline, "fetch") as fetch:
            await self.app.queue._process(job, prepare_only=True)
        fetch.assert_not_called()
        self.assertEqual(self.telegram.calls, [])

    async def test_legacy_peer_download_is_rechecked_after_owner_opts_in(self):
        ordinary = Application(self.settings, self.database, self.bot, None)
        destination = await ordinary.destination(self.message(PLAIN_LINK, sender=PEER))
        self.assertIsNotNone(destination)
        self.assertEqual(ordinary.submit(destination, PLAIN_LINK)[0], 1)
        job = self.database.claim()
        self.assertFalse(job.from_chat_tool)
        self.assertFalse(self.app.delivery.permitted(job.destination))
        with patch.object(self.app.queue.pipeline, "fetch") as fetch:
            await self.app.queue._process(job, prepare_only=True)
        fetch.assert_not_called()
        self.assertEqual(self.telegram.calls, [])

    async def test_only_same_business_peer_reply_can_reopen_window_for_opted_in_owner(self):
        third = 130
        wrong = self.message("peer elsewhere", chat=PEER, sender=PEER)
        await self.update(self.message(PLAIN_LINK, chat=third, reply_to_message=wrong))
        self.assertIsNone(self.database.claim())
        self.assertFalse(self.database.business_can_send("biz-10", third))
        peer = self.message("peer here", chat=third, sender=third, connection=None)
        await self.update(self.message(PLAIN_LINK, chat=third, reply_to_message=peer))
        self.assertEqual(self.database.claim().destination.requester_id, OWNER)
        self.assertTrue(self.database.business_can_send("biz-10", third))

    async def test_protected_ephemeral_external_and_wrong_thread_replies_do_not_reach_adapter(self):
        for fields in (
            {"has_protected_content": True},
            {"receiver_user": self.telegram.user(OWNER)},
            {"ephemeral_message_id": 25},
            {"ttl_seconds": 10},
            {"chat": SECOND},
            {"connection": "biz-20"},
            {"message_thread_id": 4},
        ):
            with self.subTest(fields=fields):
                source = self.message(KEEP_PRIVATE, sender=PEER, **fields)
                await self.update(self.message(".probe", reply_to_message=source))
        self.assertEqual(self.adapter.calls, [])
        self.assertEqual(len(self.sent()), 7)
        self.assertFalse(any(KEEP_PRIVATE in item.text for item in self.sent()))
        # Neither the rejected source nor command created archive history.
        archives = self.database.connection.execute("SELECT COUNT(*) FROM archive_messages").fetchone()[0]
        self.assertEqual(archives, 0)

    async def test_stop_cancels_running_and_waiting_commands_only_in_current_chat(self):
        await self.update(self.message(".probe"))
        await self.adapter.started.wait()
        await self.update(self.message(".probe"))
        await self.update(self.message(".probe", chat=SECOND))
        self.assertEqual(self.tools.jobs.counts(ChatScope(OWNER, PEER, "biz-10")), (1, 1))
        await self.update(self.message(".stop"))
        await self.adapter.stopped.wait()
        self.assertEqual(self.tools.jobs.counts(ChatScope(OWNER, PEER, "biz-10")), (0, 0))
        self.assertEqual(self.tools.jobs.counts(ChatScope(OWNER, SECOND, "biz-10")), (0, 1))
        self.assertEqual([call.destination.chat_id for call in self.adapter.calls], [PEER, SECOND])

    def _download(self, identifier, *, chat=PEER, owner=OWNER, tool=True, connection="biz-10"):
        dest = Destination(chat, identifier, owner, business_id=connection)
        count, _ = self.app.submit(dest, f"https://youtu.be/item{identifier}", from_chat_tool=tool)
        self.assertEqual(count, 1)
        return self.database.connection.execute("SELECT id FROM jobs WHERE message_id=?", (identifier,)).fetchone()[0]

    async def test_stop_only_touches_tagged_downloads_before_delivering(self):
        stop = [self._download(200), self._download(201), self._download(202)]
        self.database.status(stop[1], "ready")
        self.database.status(stop[2], "running")
        with self.database.connection:
            self.database.connection.execute("UPDATE jobs SET phase='prepare' WHERE id=?", (stop[2],))
        self.database.save_connection("different", OWNER, True, True)
        self.database.touch_business_chat("different", PEER, self.now)
        other = [
            self._download(203, tool=False),
            self._download(204, chat=SECOND),
            self._download(205, owner=OTHER, connection="biz-20"),
            self._download(206, connection="different"),
            self._download(207),
            self._download(208),
            self._download(209),
        ]
        self.database.status(other[-3], "sending")
        self.database.status(other[-2], "uncertain")
        self.database.status(other[-1], "running")
        with self.database.connection:
            self.database.connection.execute("UPDATE jobs SET phase='deliver' WHERE id=?", (other[-1],))
        self.app.queue.prepared[stop[1]] = object()
        await self.update(self.message(".status"))
        self.assertIn("Waiting: 2. Running: 3.", self.sent()[-1].text)
        await self.update(self.message(".stop"))
        self.assertEqual([self.database.get_job(key)["status"] for key in stop], ["cancelled"] * 3)
        self.assertEqual(
            [self.database.get_job(key)["status"] for key in other],
            ["queued", "queued", "queued", "queued", "sending", "uncertain", "running"],
        )
        self.assertEqual(self.app.queue.prepared, {})
        self.assertIn("Tasks cancelled in this chat: 3.", self.sent()[-1].text)

    async def test_stop_interrupts_real_queue_preparation(self):
        ready = asyncio.Event()
        stopped = asyncio.Event()

        async def hold(*args, **kwargs):
            ready.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        key = self._download(245)
        with patch.object(self.app.queue.pipeline, "fetch", side_effect=hold):
            self.app.queue.start()
            try:
                await asyncio.wait_for(ready.wait(), 2)
                self.assertEqual(self.database.get_job(key)["status"], "running")
                await self.update(self.message(".stop"))
                await asyncio.wait_for(stopped.wait(), 2)
                self.assertEqual(self.database.get_job(key)["status"], "cancelled")
            finally:
                await self.app.queue.close()

    async def test_revoked_owner_or_disable_after_enqueue_does_not_fetch_notify_or_deliver(self):
        key = self._download(261)
        restarted = Application(self.settings, self.database, self.bot, None)
        claimed = self.database.claim()
        self.assertTrue(claimed.from_chat_tool)
        with patch.object(restarted.queue.pipeline, "fetch") as fetch:
            await restarted.queue._process(claimed, prepare_only=True)
        fetch.assert_not_called()
        self.assertEqual(self.database.get_job(key)["status"], "cancelled")

        key = self._download(262)
        self.database.status(key, "ready")
        self.database.save_connection("biz-10", OTHER, True, True)
        delivery = self.database.claim_ready()
        self.assertTrue(delivery.from_chat_tool)
        await self.app.queue._deliver_ready(delivery)
        self.assertEqual(self.database.get_job(key)["status"], "cancelled")
        self.assertEqual(self.telegram.calls, [])

    async def test_explicit_download_variant_keeps_its_origin(self):
        key = self._download(263)
        self.assertEqual(self.database.request_media(key, "audio", 50), "accepted")
        first = self.database.claim(parallel=True)
        self.assertTrue(first.from_chat_tool)
        second = self.database.claim(parallel=True)
        self.assertTrue(second.from_chat_tool)
        self.assertEqual(second.mode, "audio")

    async def test_revoked_connection_cancels_work_and_invalidates_retained_guard(self):
        await self.update(self.message(".probe"))
        await self.adapter.started.wait()
        [request] = self.adapter.calls
        self.assertTrue(request.can_send())
        connection = BusinessConnection(
            id="biz-10",
            user=self.telegram.user(OWNER),
            user_chat_id=OWNER,
            date=self.now,
            is_enabled=False,
            rights=BusinessBotRights(),
        )
        await self.dispatcher.feed_update(self.bot, Update(update_id=800, business_connection=connection))
        await self.adapter.stopped.wait()
        self.assertFalse(request.can_send())
        self.assertIsNone(self.tools.state.find(ChatScope(OWNER, PEER, "biz-10")))

    async def test_undo_restores_modes_and_deletes_only_confirmed_bot_ids_with_narrow_right(self):
        await self.update(self.message(".mute 30m"))
        await self.update(self.message(".undo"))
        self.assertFalse(self.tools.state.find(ChatScope(OWNER, PEER, "biz-10")).timed_mute(self.monotonic))
        await self.update(self.message(".random 5 5"))
        known_id = 500 + len(self.telegram.calls)
        await self.update(self.message(".undo", chat=SECOND))
        self.assertFalse(any(isinstance(method, DeleteBusinessMessages) for method in self.telegram.calls))
        await self.update(self.message(".undo"))
        [deleted] = [method for method in self.telegram.calls if isinstance(method, DeleteBusinessMessages)]
        self.assertEqual((deleted.business_connection_id, deleted.message_ids), ("biz-10", [known_id]))
        self.telegram.undo_allowed = False
        await self.update(self.message(".random 1 1"))
        await self.update(self.message(".undo"))
        self.assertEqual(sum(isinstance(method, DeleteBusinessMessages) for method in self.telegram.calls), 1)
        self.assertIn("does not let", self.sent()[-1].text)

    async def test_unconfirmed_telegram_send_is_not_replayed(self):
        async def unknown(method):
            if isinstance(method, SendMessage) and method.text == "99":
                raise TelegramNetworkError(method=method, message=KEEP_PRIVATE)

        self.telegram.after = unknown
        message = self.message(".random 99 99")
        await self.update(message)
        await self.update(message)
        await self.update(self.message(".undo"))
        self.assertEqual(sum(item.text == "99" for item in self.sent()), 1)
        self.assertFalse(any(isinstance(item, DeleteBusinessMessages) for item in self.telegram.calls))
        self.assertFalse(any(KEEP_PRIVATE in item.text for item in self.sent()))

    async def test_echo_only_same_owner_dm_with_ordinary_types_and_no_loops(self):
        await self.update(self.message(".echo on"))
        await self.update(self.message("ordinary", sender=PEER))
        await self.update(self.direct(".echo on"))
        await self.update(self.direct("echo this"))
        self.monotonic += 2
        media = self.direct(
            video={"file_id": "test", "file_unique_id": "sample", "width": 64, "height": 64, "duration": 1}
        )
        await self.update(media)
        self.monotonic += 2
        await self.update(self.direct("do not echo protected", has_protected_content=True))
        await self.update(self.direct("bot output", from_user=self.telegram.user(self.bot.id, is_bot=True)))
        await self.update(self.direct(".echo off"))
        await self.update(self.direct("not echoed"))
        copies = [item for item in self.telegram.calls if isinstance(item, CopyMessage)]
        self.assertEqual(len(copies), 2)
        self.assertTrue(all(item.chat_id == item.from_chat_id == OWNER for item in copies))
        self.assertEqual(copies[-1].message_id, media.message_id)

    async def test_echo_from_a_previous_enabled_period_does_not_send_after_reactivation(self):
        await self.update(self.direct(".echo on"))
        waiting = []
        submit = self.tools.jobs.submit

        def delay_echo(scope, action, *, fair, timeout, expired):
            if fair:
                waiting.append(action)
                return True
            return submit(scope, action, fair=fair, timeout=timeout, expired=expired)

        with patch.object(self.tools.jobs, "submit", side_effect=delay_echo):
            await self.update(self.direct("discard this old echo"))
            await self.update(self.direct(".echo off"))
            await self.update(self.direct(".echo on"))
        [old_echo] = waiting
        await old_echo()
        self.assertFalse(any(isinstance(method, CopyMessage) for method in self.telegram.calls))
        self.monotonic += 2
        latest = self.direct("echo after reactivation")
        await self.update(latest)
        [copy] = [method for method in self.telegram.calls if isinstance(method, CopyMessage)]
        self.assertEqual(copy.message_id, latest.message_id)

    async def test_test_series_stays_in_personal_bot_chat_and_has_cooldown(self):
        await self.update(self.message(".spam 2 https://youtu.be/fixture"))
        await self.update(self.message(".echo on"))
        await self.update(
            self.message(".spam 2 https://youtu.be/fixture", chat_type="group", chat=-10, connection=None)
        )
        self.assertEqual(self.telegram.calls, [])
        self.assertIsNone(self.database.claim())
        await self.update(self.direct(".spam 100 too many"))
        with patch("services.chat_tools.runtime.TEST_SPACING_SECONDS", 0):
            await self.update(self.direct(".spam 2 synthetic series"))
            await self.update(self.direct(".spam 2 synthetic series"))
            await self.update(self.direct(".spam 2 different requester", owner=OTHER))
        burst = [item for item in self.sent() if item.text == "synthetic series"]
        self.assertEqual(len(burst), 2)
        self.assertTrue(all(item.business_connection_id is None and item.chat_id == OWNER for item in burst))
        self.assertFalse(
            any(item.text in {"too many", "never go to business chat", "different requester"} for item in self.sent())
        )
        await self.update(self.direct(".undo"))
        [deleted] = [item for item in self.telegram.calls if isinstance(item, DeleteMessages)]
        self.assertEqual(deleted.chat_id, OWNER)
        self.assertEqual(len(deleted.message_ids), 2)

    async def test_help_and_ascii_without_link_preview(self):
        await self.update(self.message(".help trim"))
        self.assertEqual(self.sent()[-1].text, "Unknown command. Use .help.")
        await self.update(self.message(".help random"))
        self.assertEqual(self.sent()[-1].text, "Example: .random 1 100")
        await self.update(self.message(".ascii --style dots Привет"))
        art = self.sent()[-1]
        self.assertTrue(art.text.startswith("<pre>"))
        self.assertIn("*", art.text)
        self.assertEqual(art.parse_mode, "HTML")
        self.assertTrue(art.link_preview_options.is_disabled)

    async def test_missing_current_command_permission_records_no_archive_content(self):
        self.app.settings = replace(
            self.app.settings, chat_tools_owner_ids=frozenset({OTHER}), chat_tools_test_owner_ids=frozenset()
        )
        await self.update(self.message(".random 4 4"))
        self.assertEqual(self.sent(), [])


class ToolCommandTests(unittest.TestCase):
    def test_test_stand_rejects_an_unexpected_bot_identity(self):
        verify_bot_username("", None)
        verify_bot_username("ThreadDockTestBot", "threaddocktestbot")
        with self.assertRaises(RuntimeError):
            verify_bot_username("ThreadDockTestBot", "ThreadDockBot")

    def test_strict_custom_prefix_numbers_and_duration(self):
        command = parse("!RANDOM -7 -7", "!")
        self.assertEqual((command.name, command.arguments), ("random", "-7 -7"))
        for body in ("hello !random", "!я", "! random", "!random@bot", "!!random", ".random"):
            self.assertIsNone(parse(body, "!"))
        self.assertEqual(random_number(command.arguments), -7)
        self.assertEqual(mute_seconds("24h"), 86400)
        for duration in ("4d", "25h", "1.5h", "-1m", "0s", " "):
            with self.assertRaises(ChatToolError):
                mute_seconds(duration)
        for arguments in ("3 2", "none", "0 1 2", "9" * 100 + " 1"):
            with self.assertRaises(ChatToolError):
                random_number(arguments)
        self.assertIn("#", ascii_art("Ёж"))

    def test_ascii_uses_the_rendered_message_limit(self):
        self.assertEqual(len(ascii_art("I" * 205)), 4096)
        self.assertLessEqual(len(ascii_art("--style dots " + "Щ" * 50)), 4096)
        for text in ("A" * 206, "A" * 4097, "   "):
            with self.assertRaises(ChatToolError):
                ascii_art(text)

    def test_opt_in_and_prefix_require_known_ids(self):
        from config import Settings

        self.assertFalse(Settings(token="test").chat_tools_enabled)
        for values in (
            {"chat_tools_enabled": True},
            {"chat_tools_prefix": "/"},
            {"chat_tools_owner_ids": frozenset({-1})},
            {"chat_tools_test_owner_ids": frozenset({7})},
        ):
            with self.assertRaisesRegex(ValueError, "CHAT_TOOLS_OWNER_IDS"):
                Settings(token="test", **values)
        self.assertEqual(T.text("CHAT_TOOLS_ON", "en"), "on")
        for value in ("/run/preview/offline.sock", "relative.sock", "/bad/../socket.sock"):
            with self.assertRaisesRegex(ValueError, "MEDIA_CHAT_TOOLS_SOCKET"):
                Settings(token="test", chat_tools_socket=value)


class ToolJobTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelling_job_still_counts_until_cleanup_finishes(self):
        jobs = ToolJobs(1, 1)
        self.addAsyncCleanup(jobs.close)
        scope = ChatScope(OWNER, PEER, "biz-10")
        cleanup = asyncio.Event()
        teardown = asyncio.Event()

        async def action():
            try:
                await asyncio.Future()
            finally:
                teardown.set()
                await cleanup.wait()

        async def expired():
            raise AssertionError("No waiting job should expire here")

        self.assertTrue(jobs.submit(scope, action, fair=True, timeout=1, expired=expired))
        await asyncio.sleep(0)
        self.assertEqual(jobs.stop(scope), 1)
        await teardown.wait()
        self.assertFalse(jobs.has_room(OWNER, fair=True))
        cleanup.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        self.assertTrue(jobs.has_room(OWNER, fair=True))
