import asyncio
import time
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.types import Message

from core import texts as T
from core.errors import InvalidInlineTicket, QueueFull
from core.models import Destination
from handlers.callbacks import media_action
from handlers.inline_video import start_inline
from services.application import Application
from services.inline_video import InlineVideos
from services.links import normalize_url
from storage.database import Database
from storage.replies import ReplyRequest
from tests.support import DatabaseFixture
from tests.test_handlers import incoming


class QueueFairnessTests(DatabaseFixture, unittest.TestCase):
    def submit(self, user, *names, chat=-10, limit=20):
        return self.database.enqueue(
            [(name, f"https://youtu.be/{name}", name) for name in names],
            Destination(chat, user, user),
            "video",
            100,
            user_capacity=limit,
        )

    def test_rotation_is_work_conserving_and_preserves_delivery_order(self):
        self.submit(10, "a1", "a2", "a3")
        self.submit(20, "b1", "b2")
        self.submit(30, "c1")
        jobs = [self.database.claim(parallel=True) for _ in range(6)]
        self.assertEqual([job.media_key for job in jobs], ["a1", "b1", "c1", "a2", "b2", "a3"])
        for job in reversed(jobs):
            self.database.status(job.id, "ready")
        for media in ["a1", "a2", "a3", "b1", "b2", "c1"]:
            next_job = self.database.claim_ready()
            self.assertEqual(next_job.media_key, media)
            self.database.complete_job(next_job.id)

    def test_due_follower_behind_cooldown_does_not_wake_protected_worker(self):
        self.submit(10, "a1", "a2", chat=10)
        head = self.database.claim()
        self.database.status(head.id, "queued", delay=120)
        self.assertIsNone(self.database.claim())
        self.assertEqual(self.database.retry_poll_interval(), 1)
        self.submit(20, "b1", chat=20)
        self.assertEqual(self.database.claim().media_key, "b1")

    def test_new_sender_gets_next_turn_and_cooldown_does_not_stall_others(self):
        self.submit(10, "a1", "a2")
        first = self.database.claim(parallel=True)
        self.database.status(first.id, "queued", delay=60)
        self.submit(20, "b1")
        self.assertEqual(self.database.claim(parallel=True).media_key, "b1")
        self.assertEqual(self.database.claim(parallel=True).media_key, "a2")
        self.assertIsNone(self.database.claim_ready())

    def test_active_preparations_are_summed_but_cannot_starve_the_head(self):
        self.submit(10, "a1", "a2", "a3")
        first = self.database.claim(parallel=True)
        second = self.database.claim(parallel=True)
        self.submit(20, "b1", "b2", "b3")
        self.assertEqual(self.database.claim(parallel=True).media_key, "b1")
        # Two running jobs for 10 versus one for 20. The cheaper owner
        # overtakes once. A further new arrival must not cost 10 another turn.
        self.assertEqual(self.database.claim(parallel=True).media_key, "b2")
        self.submit(30, "c1")
        self.assertEqual(self.database.claim(parallel=True).media_key, "a3")
        self.database.status(second.id, "ready")
        self.assertIsNone(self.database.claim_ready())
        self.database.status(first.id, "ready")
        self.assertEqual(self.database.claim_ready().id, first.id)

    def test_late_arrival_during_expensive_preparation_and_release(self):
        self.submit(10, "a1", "a2", "a3")
        self.submit(20, "b1", "b2", "b3")
        first = self.database.claim(parallel=True)
        self.assertEqual(self.database.claim(parallel=True).media_key, "b1")
        # Simulate a 12-second encode without sleeping or contacting Telegram.
        with self.database.connection:
            self.database.connection.execute("UPDATE jobs SET active_since=active_since-12 WHERE id=?", (first.id,))
        self.assertEqual(self.database.claim(parallel=True).media_key, "b2")
        self.database.status(first.id, "ready")
        self.assertEqual(self.database.claim(parallel=True).media_key, "a2")
        self.assertEqual(self.database.claim(parallel=True).media_key, "a3")

    def test_delivery_does_not_count_as_active_preparation(self):
        self.submit(10, "a1", "a2")
        self.submit(20, "b1", "b2")
        first = self.database.claim(parallel=True)
        second = self.database.claim(parallel=True)
        self.database.status(first.id, "ready")
        self.assertEqual(self.database.claim_ready().id, first.id)
        self.database.status(second.id, "ready")
        self.assertEqual(self.database.claim(parallel=True).media_key, "a2")

    def test_atomic_admission_after_dedup_and_restart(self):
        self.submit(10, "a", limit=2)
        first = self.database.claim()
        self.database.close()
        self.database = Database(self.root / "test.sqlite3", self.root)
        self.addCleanup(self.database.close)
        self.database.recover()
        with self.assertRaises(QueueFull):
            self.submit(10, "b", "c", chat=10, limit=2)
        self.assertEqual(self.submit(10, "a", "b", limit=2), 1)
        self.assertEqual(self.submit(10, "b", limit=2), 0)
        self.assertEqual(self.submit(20, "other", limit=2), 1)
        self.database.status(first.id, "sending")
        with self.assertRaises(QueueFull):
            self.submit(10, "c", limit=2)
        self.database.recover()
        self.assertEqual(self.database.get_job(first.id)["status"], "uncertain")
        self.assertFalse(self.database.retry_job(first.id, first.attempts, 100, user_capacity=2))
        self.assertEqual(self.submit(10, "c", limit=2), 1)

    def test_full_queue_keeps_the_mirror_binding_without_replaying_on_new_capacity(self):
        self.database.save_connection("a", 10, True, True)
        self.database.save_connection("b", 20, True, True)
        app = Application(replace(self.settings, queue_user_capacity=1), self.database, SimpleNamespace(id=123), None)
        first = Destination(20, 1, 20, business_id="a", sent_at=100)
        mirror = Destination(10, 901, 20, business_id="b", sent_at=100)
        url = "https://youtu.be/abc"
        self.assertEqual(app.submit(first, url)[0], 1)
        self.assertEqual(app.submit(mirror, url)[0], 0)
        self.assertEqual(
            self.database.connection.execute("SELECT count(*) FROM business_event_routes").fetchone()[0], 2
        )
        job = self.database.claim()
        self.database.status(job.id, "failed")
        self.assertEqual(app.submit(mirror, url)[0], 0)
        self.assertIsNone(self.database.claim())
        self.assertEqual(app.submit(replace(mirror, message_id=902), url)[0], 1)
        self.assertEqual(self.database.connection.execute("SELECT count(*) FROM business_events").fetchone()[0], 2)

    def test_full_queue_does_not_hide_an_uncovered_business_link(self):
        self.database.save_connection("a", 10, True, True)
        self.database.save_connection("b", 20, True, True)
        app = Application(replace(self.settings, queue_user_capacity=2), self.database, SimpleNamespace(id=123), None)
        first = Destination(20, 1, 20, business_id="a", sent_at=100)
        mirror = Destination(10, 901, 20, business_id="b", sent_at=100)
        urls = "https://youtu.be/one https://youtu.be/two"
        self.assertEqual(app.submit(first, urls)[0], 2)
        failed = self.database.claim()
        self.database.status(failed.id, "failed")
        guest = ReplyRequest("guest", "held", 20, None, "video", "ru", time.time() + 60)
        slot = self.database.enqueue_reply(guest, 2, 2)
        with self.assertRaises(QueueFull):
            app.submit(mirror, urls)
        self.assertEqual(
            self.database.connection.execute("SELECT count(*) FROM business_event_routes").fetchone()[0], 1
        )
        self.database.finish_reply(slot, "done")
        self.assertEqual(app.submit(mirror, urls)[0], 1)
        self.assertEqual(self.database.claim(parallel=True).url, normalize_url("https://youtu.be/two").url)
        self.assertEqual(self.database.claim(parallel=True).url, failed.url)

    def test_business_mirrors_count_physical_work_and_release_loser(self):
        self.database.save_connection("a", 10, True, True)
        self.database.save_connection("b", 20, True, True)
        app = Application(replace(self.settings, queue_user_capacity=2), self.database, SimpleNamespace(id=123), None)
        for connection, peer in [("a", 20), ("b", 10)]:
            target = Destination(peer, 1, 20, business_id=connection, sent_at=100)
            self.assertEqual(app.submit(target, "https://youtu.be/abc")[0], 1)
        with self.assertRaises(QueueFull):
            app.submit(Destination(20, 2, 20), "https://youtu.be/other")
        winner = self.database.claim(parallel=True)
        self.database.status(winner.id, "uncertain")
        self.assertIsNone(self.database.claim(parallel=True))
        self.assertEqual(app.submit(Destination(20, 2, 20), "https://youtu.be/other")[0], 1)


class ReplyFairnessTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    async def test_inline_deep_link_can_retry_after_personal_quota_rejection(self):
        app = Application(replace(self.settings, queue_user_capacity=1), self.database, SimpleNamespace(id=123), None)
        busy = self.job(chat_id=77)
        message = incoming(chat_id=20)
        ticket = app.inline_videos.ticket(20, "https://youtu.be/abc", "audio")
        command = SimpleNamespace(args=ticket)
        with patch.object(Message, "answer", new_callable=AsyncMock) as answer:
            await start_inline(message, command, app)
            answer.assert_awaited_once_with(T.text("CORE_ERRORS_QUEUE_FULL"))
            self.assertIsNone(app.inline_videos.lookup_ticket(21, ticket))
            self.database.complete_job(busy.id)
            await start_inline(message, command, app)
            self.assertEqual(answer.await_args.args[0], T.text("INLINE_QUEUED"))
            self.assertEqual(self.database.claim().mode, "audio")
            await start_inline(message, command, app)
            answer.assert_awaited_with(T.text("INLINE_EXPIRED"))

    async def test_ticket_redeemed_even_if_process_stops_immediately_after_enqueue(self):
        app = Application(self.settings, self.database, SimpleNamespace(id=123), None)
        message = incoming(chat_id=20)
        command = SimpleNamespace(args=app.inline_videos.ticket(20, "https://youtu.be/abc", "audio"))
        with patch.object(app.queue, "wake", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            await start_inline(message, command, app)
        self.database.close()
        reopened = Database(self.root / self.database_name, self.root)
        self.addCleanup(reopened.close)
        restarted = Application(self.settings, reopened, SimpleNamespace(id=123), None)
        job = reopened.claim()
        self.assertEqual(job.mode, "audio")
        reopened.status(job.id, "uncertain")
        with patch.object(Message, "answer", new_callable=AsyncMock) as answer:
            await start_inline(message.model_copy(update={"message_id": 2}), command, restarted)
            answer.assert_awaited_once_with(T.text("INLINE_EXPIRED"))
        self.assertIsNone(reopened.claim())

    async def test_admission_rechecks_ticket_identity_payload_and_expiration(self):
        app = Application(self.settings, self.database, SimpleNamespace(id=123), None)
        url = "https://youtu.be/abc"
        ticket = app.inline_videos.ticket(20, url, "audio")
        owner = Destination(20, 1, 20)
        for destination, link, mode in (
            (Destination(21, 1, 21), url, "audio"),
            (Destination(-1, 1, 20), url, "audio"),
            (owner, "https://youtu.be/other", "audio"),
            (owner, url, "video"),
        ):
            with self.assertRaises(InvalidInlineTicket):
                app.submit(destination, link, mode=mode, inline_ticket=ticket)
        self.assertIsNotNone(app.inline_videos.lookup_ticket(20, ticket))
        with patch("storage.replies.time.time", return_value=time.time() + 601), self.assertRaises(InvalidInlineTicket):
            app.submit(owner, url, mode="audio", inline_ticket=ticket)
        self.assertIsNone(self.database.claim())

    async def test_group_callback_checks_actor_permission_before_the_source_quota(self):
        app = Application(replace(self.settings, queue_user_capacity=1), self.database, SimpleNamespace(id=123), None)
        self.database.set_group(-10, True)
        self.database.only_sender(-10, 20)
        original = self.job(chat_id=-10)
        self.database.complete_job(original.id)
        busy = self.job(chat_id=77)
        message = incoming(chat_id=-10, sender=30)
        query = SimpleNamespace(
            data=f"m:{original.id}:audio", from_user=message.from_user, message=message, answer=AsyncMock()
        )
        await media_action(query, app)
        query.answer.assert_awaited_once_with(T.text("HANDLERS_CALLBACKS_DELIVERY_UNAVAILABLE"), show_alert=True)
        self.database.allow_sender(-10, 30, True)
        await media_action(query, app)
        query.answer.assert_awaited_with(T.text("CORE_ERRORS_QUEUE_FULL"), show_alert=True)
        self.database.complete_job(busy.id)
        await media_action(query, app)
        self.assertEqual(self.database.claim().destination.requester_id, 20)

    async def test_callbacks_share_quota_and_preserve_retry_checkpoint(self):
        settings = replace(self.settings, queue_user_capacity=1)
        app = Application(settings, self.database, SimpleNamespace(id=123), None)
        failed = self.job(mode="photos")
        self.database.delivered_piece(failed.id, 0, [123])
        self.database.status(failed.id, "failed")
        self.database.offer_retry(failed.id)
        busy = self.job(chat_id=88)
        retry = f"r:{failed.id}:{failed.attempts}"
        for button in [retry, f"m:{failed.id}:audio"]:
            query = SimpleNamespace(data=button, from_user=incoming().from_user, message=incoming(), answer=AsyncMock())
            await media_action(query, app)
            query.answer.assert_awaited_once_with(T.text("CORE_ERRORS_QUEUE_FULL"), show_alert=True)
        self.assertIsNone(self.database.claim(parallel=True))
        self.database.complete_job(busy.id)
        query.data = retry
        await media_action(query, app)
        await media_action(query, app)
        self.assertEqual(self.database.claim().progress, 1)
        self.assertIsNone(self.database.claim(parallel=True))

    async def test_persistent_and_both_reply_paths_share_limits_and_rotate(self):
        settings = replace(self.settings, queue_capacity=4, queue_user_capacity=2)
        videos = InlineVideos(settings, self.database, None, None)
        videos._reply_result = AsyncMock(return_value="fixture")
        videos._answer_guest = AsyncMock(return_value="done")
        videos._edit_inline = AsyncMock(return_value="done")
        videos._remove_inline_keyboard = AsyncMock()
        link = normalize_url("https://youtu.be/abc")
        try:
            await videos.submit_guest("a", 10, link)
            await videos.submit_inline("b", 10, link)
            await videos.submit_guest("c", 10, link)
            videos._answer_guest.assert_awaited_once_with("c", T.text("CORE_ERRORS_QUEUE_FULL"))
            with self.assertRaises(QueueFull):
                self.database.enqueue([("a", "a", "a")], Destination(10, 1, 10), "video", 4, user_capacity=2)
            await videos.submit_guest("d", 20, link)
            job = self.job(chat_id=20)
            await videos.submit_inline("e", 30, link)
            videos._edit_inline.assert_awaited_once_with("e", T.text("CORE_ERRORS_QUEUE_FULL"))
            await asyncio.gather(*videos.guest_tasks.values(), *videos.inline_tasks.values())
            self.assertEqual([call.args[1] for call in videos._reply_result.await_args_list], [10, 20, 10])
            self.database.complete_job(job.id)
            self.assertEqual(
                self.database.enqueue(
                    [("a", "a", "a"), ("b", "b", "b")], Destination(10, 1, 10), "video", 4, user_capacity=2
                ),
                2,
            )
            await videos.submit_inline("f", 10, link)
            videos._edit_inline.assert_awaited_with("f", T.text("CORE_ERRORS_QUEUE_FULL"))
        finally:
            await videos.close()

    async def test_shutdown_before_start_keeps_slots_until_recovered(self):
        videos = InlineVideos(
            replace(self.settings, queue_capacity=2, queue_user_capacity=2), self.database, None, None
        )
        await videos.submit_guest("first", 10, None)
        await videos.submit_guest("second", 10, None)
        await videos.close()
        self.assertFalse(videos.guest_tasks)
        with self.assertRaises(QueueFull):
            self.database.enqueue([("a", "a", "a")], Destination(10, 1, 10), "video", 2, user_capacity=2)
        restarted = InlineVideos(videos.settings, self.database, None, None)
        restarted._answer_guest = AsyncMock(return_value="done")
        restarted.start()
        await asyncio.gather(*restarted.guest_tasks.values())
        await restarted.close()
        self.assertEqual(restarted._answer_guest.await_count, 2)
        self.assertEqual(
            self.database.enqueue(
                [("a", "a", "a"), ("b", "b", "b")], Destination(10, 1, 10), "video", 2, user_capacity=2
            ),
            2,
        )
