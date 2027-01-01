import asyncio
import unittest
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

from core.errors import MediaError
from handlers.links import handle_links
from services.application import Application
from services.jobs import JobQueue
from tests.support import DatabaseFixture
from tests.test_handlers import incoming


class RequestDeadlineTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.pipeline = SimpleNamespace(using=lambda b: nullcontext(), fetch=AsyncMock(return_value=self.bundle()))
        self.delivery = SimpleNamespace(
            permitted=lambda d: True,
            cached=lambda j: None,
            deliver=AsyncMock(),
            text=AsyncMock(),
        )
        self.queue = JobQueue(self.settings, self.database, self.pipeline, self.delivery)

    async def test_link_handler_resumes_a_large_video_after_a_minute_without_resetting_the_budget(self):
        async def prepare(link, directory, **options):
            bundle = replace(self.bundle(), directory=directory)
            with bundle.video.path(directory).open("wb") as stream:
                stream.truncate(32 * 1024**2)
            return bundle

        bot = SimpleNamespace(
            id=123,
            send_message=AsyncMock(),
            send_video=AsyncMock(
                return_value=SimpleNamespace(message_id=55, video=SimpleNamespace(file_id="uploaded"))
            ),
        )
        settings = replace(self.settings, max_download_bytes=64 * 1024**2)
        executor = SimpleNamespace(prepare=AsyncMock(side_effect=prepare))
        app = Application(settings, self.database, bot, None, executor=executor)
        await handle_links(incoming("https://www.youtube.com/watch?v=fixture1234"), app)
        job = self.database.claim(parallel=True)
        with self.database.connection as db:
            db.execute("UPDATE jobs SET active_elapsed=75 WHERE id=?", (job.id,))
        await app.queue._process(job, prepare_only=True)
        self.assertEqual(self.database.get_job(job.id)["status"], "ready")
        app.queue.prepared.clear()
        self.database.recover()
        await app.queue._deliver_ready(self.database.claim_ready())
        executor.prepare.assert_awaited_once()
        bot.send_video.assert_awaited_once()
        self.assertEqual(bot.send_video.await_args.kwargs["request_timeout"], 148)
        row = self.database.get_job(job.id)
        self.assertEqual((row["status"], row["progress"]), ("done", 1))
        self.assertGreaterEqual(row["active_elapsed"], 75)
        self.assertIsNone(self.database.claim())

    async def test_exhausted_active_budget_never_sends_even_with_telegram_cache(self):
        job = self.job()
        self.database.connection.execute(
            "UPDATE jobs SET active_elapsed=? WHERE id=?", (self.settings.request_timeout + 1, job.id)
        )
        self.database.connection.commit()
        self.delivery.cached = lambda j: self.bundle()
        await self.queue._process(job)
        self.assertEqual(self.database.get_job(job.id)["error_code"], "request_expired")
        self.pipeline.fetch.assert_not_awaited()
        self.delivery.deliver.assert_not_awaited()
        self.assertIsNone(self.database.claim())

    async def test_timeout_cancels_processing_and_never_sends_a_late_result(self):
        cancelled = asyncio.Event()

        async def slow(*args, **kwargs):
            try:
                await asyncio.sleep(10)
            finally:
                cancelled.set()

        self.pipeline.fetch.side_effect = slow
        self.queue.settings = replace(self.settings, request_timeout=0.15)
        job = self.job()
        await self.queue._process(job)
        self.assertTrue(cancelled.is_set())
        self.assertEqual(self.database.get_job(job.id)["status"], "failed")
        self.delivery.deliver.assert_not_awaited()
        self.assertIsNone(self.database.claim())

    async def test_timeout_during_upload_is_uncertain_and_never_auto_replayed(self):
        async def upload(job, bundle):
            self.database.status(job.id, "sending")
            await asyncio.sleep(10)

        self.delivery.deliver.side_effect = upload
        self.queue.settings = replace(self.settings, request_timeout=0.15)
        job = self.job()
        await self.queue._process(job)
        row = self.database.get_job(job.id)
        self.assertEqual(row["status"], "uncertain")
        self.assertFalse(row["retryable"])
        self.assertIsNone(self.database.claim())

    async def test_retry_after_cannot_extend_active_deadline(self):
        job = self.job()
        self.pipeline.fetch.side_effect = MediaError(
            "temporary", code="source_rate_limited", retryable=True, retry_after=self.settings.request_timeout + 5
        )
        await self.queue._process(job, prepare_only=True)
        row = self.database.get_job(job.id)
        self.assertEqual((row["status"], row["error_code"]), ("ready", "request_expired"))
        self.assertIsNone(self.database.claim())

    async def test_accepted_media_stays_done_if_optional_keyboard_runs_out_of_time(self):
        async def upload(job, bundle):
            self.database.bind_album(job.id, "test-generation", 1)
            self.database.delivered_piece(job.id, 0, [1])
            await asyncio.sleep(10)

        self.delivery.deliver.side_effect = upload
        self.queue.settings = replace(self.settings, request_timeout=0.15)
        job = self.job()
        await self.queue._process(job)
        self.assertEqual(self.database.get_job(job.id)["status"], "done")
        self.delivery.text.assert_not_awaited()

    async def test_successful_processing_does_not_extend_an_expired_delivery_window(self):
        async def fetch(*args, **kwargs):
            self.database.connection.execute(
                "UPDATE jobs SET active_elapsed=? WHERE id=?", (self.settings.request_timeout + 1, job.id)
            )
            self.database.connection.commit()
            # This models a source client that returns after consuming its budget.
            return self.bundle()

        from services.delivery import TelegramDelivery

        bot = SimpleNamespace(id=123, send_video=AsyncMock(), send_message=AsyncMock())
        self.queue.delivery = TelegramDelivery(bot, self.database, self.settings)
        self.pipeline.fetch.side_effect = fetch
        job = self.job()
        await self.queue._process(job)
        bot.send_video.assert_not_awaited()
        self.assertEqual(self.database.get_job(job.id)["error_code"], "request_expired")

    async def test_timeout_checks_receipts_from_bound_generation_not_shorter_replacement(self):
        job = self.job(mode="photos")
        self.database.bind_album(job.id, "eleven", 2)
        self.database.delivered_piece(job.id, 0, list(range(10)))
        await self.queue._expire(job, self.bundle(photos=9))
        row = self.database.get_job(job.id)
        self.assertEqual((row["status"], row["progress"], row["delivery_pieces"]), ("failed", 1, 2))
        self.assertFalse(self.database.delivery_confirmed(job.id))
        self.assertIn("1 из 2", self.delivery.text.await_args.args[1])
