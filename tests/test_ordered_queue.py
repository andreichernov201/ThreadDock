import asyncio
import unittest
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.errors import MediaError
from core.models import Destination
from services.jobs import JobQueue
from services.links import normalize_url
from tests.support import DatabaseFixture


class OrderedQueueTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.pipeline = SimpleNamespace(using=lambda b: nullcontext(), fetch=AsyncMock(return_value=self.bundle()))
        self.delivery = SimpleNamespace(
            permitted=lambda d: True, cached=lambda j: None, deliver=AsyncMock(), text=AsyncMock()
        )
        self.queue = JobQueue(self.settings, self.database, self.pipeline, self.delivery)

    def enqueue_pair(self):
        self.database.enqueue(
            [
                (slug, "https://youtu.be/" + slug, normalize_url("https://youtu.be/" + slug).cache_key)
                for slug in ("one", "two")
            ],
            Destination(10, 1, 20),
            "video",
            100,
        )
        return self.database.claim(parallel=True), self.database.claim(parallel=True)

    async def test_parallel_fetch_finishes_out_of_order_but_delivery_stays_ordered(self):
        first, second = self.enqueue_pair()
        entered, release = asyncio.Event(), asyncio.Event()

        async def fetch(url, *, scope):
            if url.endswith("one"):
                entered.set()
                await release.wait()
            return self.bundle()

        self.pipeline.fetch.side_effect = fetch
        task = asyncio.create_task(self.queue._process(first, prepare_only=True))
        await asyncio.wait_for(entered.wait(), 1)
        await self.queue._process(second, prepare_only=True)
        self.assertEqual(self.database.get_job(second.id)["status"], "ready")
        self.assertIsNone(self.database.claim_ready())
        release.set()
        await task
        await self.queue._deliver_ready(self.database.claim_ready())
        await self.queue._deliver_ready(self.database.claim_ready())
        self.assertEqual([call.args[0].id for call in self.delivery.deliver.await_args_list], [first.id, second.id])

    async def test_failure_notice_waits_its_turn(self):
        first, second = self.enqueue_pair()
        self.pipeline.fetch.side_effect = MediaError("gone", code="unavailable")
        await self.queue._process(second, prepare_only=True)
        self.delivery.text.assert_not_awaited()
        self.assertIsNone(self.database.claim_ready())
        self.pipeline.fetch.side_effect = None
        await self.queue._process(first, prepare_only=True)
        await self.queue._deliver_ready(self.database.claim_ready())
        self.delivery.text.assert_not_awaited()
        await self.queue._deliver_ready(self.database.claim_ready())
        self.delivery.text.assert_awaited_once()
        self.assertEqual(self.database.get_job(second.id)["status"], "failed")

    async def test_same_message_alias_does_not_replay_an_uncertain_delivery(self):
        first, second = self.enqueue_pair()
        self.database.remember_cache_alias(first.cache_key, second.cache_key, second.url)
        self.database.status(first.id, "uncertain", "delivery_uncertain")
        await self.queue._process(second, prepare_only=True)

        await self.queue._deliver_ready(self.database.claim_ready())

        self.assertEqual(self.database.get_job(second.id)["status"], "cancelled")
        self.delivery.deliver.assert_not_awaited()

    async def test_invalid_alias_stops_only_the_ambiguous_delivery(self):
        first, second = self.enqueue_pair()
        self.database.remember_cache_alias(first.cache_key, second.cache_key, "invalid")
        self.database.status(first.id, "uncertain", "delivery_uncertain")
        await self.queue._process(second, prepare_only=True)
        await self.queue._deliver_ready(self.database.claim_ready())
        self.assertEqual(self.database.get_job(second.id)["error_code"], "invalid_delivery_identity")
        self.delivery.deliver.assert_not_awaited()
        later = self.job(message_id=2)
        await self.queue._process(later, prepare_only=True)
        await self.queue._deliver_ready(self.database.claim_ready())
        self.delivery.deliver.assert_awaited_once()

    async def test_callback_can_request_a_different_mode_despite_previous_delivery(self):
        first = self.job()
        self.database.complete_job(first.id)
        self.assertEqual(self.database.request_media(first.id, "audio", 100), "accepted")
        callback = self.database.claim()
        await self.queue._process(callback, prepare_only=True)
        await self.queue._deliver_ready(self.database.claim_ready())
        self.delivery.deliver.assert_awaited_once()

    async def test_pruning_preserves_legacy_and_scoped_aliases_for_delivery_evidence(self):
        first, second = self.enqueue_pair()
        self.database.remember_cache_alias(first.media_key, second.media_key, second.url)
        self.database.remember_cache_alias(second.cache_key, first.cache_key, first.url)
        self.database.status(first.id, "uncertain", "delivery_uncertain")
        self.database.complete_job(second.id)
        with self.database.connection as db:
            db.execute("UPDATE cache_aliases SET resolved_at=0")
        self.database.prune_jobs(7)
        self.assertEqual(self.database.canonical_cache_key(first.media_key), second.media_key)
        self.assertEqual(self.database.canonical_cache_key(second.cache_key), first.cache_key)
        with self.database.connection as db:
            db.execute("UPDATE jobs SET updated_at=0")
        self.database.prune_jobs(7)
        self.assertIsNone(self.database.get_cache_alias(first.media_key))
        self.assertIsNone(self.database.get_cache_alias(second.cache_key))

    async def test_ready_bundle_survives_restart(self):
        job = self.job()
        bundle = self.bundle()
        self.database.put_cache(job.cache_key, bundle, 3600)
        await self.queue._process(job, prepare_only=True)
        self.queue.prepared.clear()
        self.database.recover()
        await self.queue._deliver_ready(self.database.claim_ready())
        self.assertEqual(self.database.get_job(job.id)["status"], "done")
        self.assertEqual(self.pipeline.fetch.await_count, 1)

    async def test_submit_and_preparation_wake_idle_workers(self):
        delivered = asyncio.Event()
        self.pipeline.clean_work = lambda: None
        self.pipeline.maintain = lambda: None
        self.delivery.deliver.side_effect = lambda *args: delivered.set()
        self.queue.start()
        try:
            await asyncio.sleep(0)
            self.database.enqueue([("one", "https://youtu.be/one", "one")], Destination(10, 1, 20), "video", 100)
            self.queue.wake()
            await asyncio.wait_for(delivered.wait(), 0.5)
        finally:
            await self.queue.close()

    def test_claimed_delivery_and_its_error_survive_restart(self):
        job = self.job()
        self.database.status(job.id, "ready", "unavailable")
        self.database.claim_ready()
        self.database.recover()
        again = self.database.claim_ready()
        self.assertEqual(again.id, job.id)
        self.assertEqual(self.database.get_job(job.id)["error_code"], "unavailable")

    async def test_timeout_during_preparation_is_reported_in_delivery_order(self):
        job = self.job()
        self.queue.settings = replace(self.settings, request_timeout=0.02)
        self.pipeline.fetch.side_effect = lambda *a: None

        async def slow(*args, **kwargs):
            await asyncio.sleep(1)

        self.pipeline.fetch.side_effect = slow
        await self.queue._process(job, prepare_only=True)
        row = self.database.get_job(job.id)
        self.assertEqual(row["status"], "ready")
        self.assertTrue(row["retryable"])
        self.delivery.text.assert_not_awaited()
        await self.queue._deliver_ready(self.database.claim_ready())
        self.delivery.text.assert_awaited_once()
        self.delivery.deliver.assert_not_awaited()

    def test_queue_and_ready_wait_do_not_consume_budget_but_retries_do(self):
        with patch("storage.database.time.time", return_value=1000):
            self.database.enqueue([("one", "https://youtu.be/one", "one")], Destination(10, 1, 20), "video", 100)
        with patch("storage.database.time.time", return_value=2000):
            job = self.database.claim(parallel=True)
            self.assertEqual(self.database.request_remaining(job.id, 60), 60)
        with patch("storage.database.time.time", return_value=2020):
            self.database.status(job.id, "ready")
        with patch("storage.database.time.time", return_value=3000):
            self.assertEqual(self.database.request_remaining(job.id, 60), 40)
            self.database.claim_ready()
        with patch("storage.database.time.time", return_value=3010):
            self.database.status(job.id, "queued", "rate", delay=2)
        with patch("storage.database.time.time", return_value=3012):
            self.database.claim(parallel=True)
            self.assertEqual(self.database.request_remaining(job.id, 60), 28)

    def test_recovery_preserves_spent_time_without_charging_downtime(self):
        job = self.job()
        with patch("storage.database.time.time", return_value=1000):
            self.database.connection.execute("UPDATE jobs SET active_since=990,active_elapsed=12 WHERE id=?", (job.id,))
            self.database.set_state("heartbeat", "1000")
        with patch("storage.database.time.time", return_value=5000):
            self.database.recover()
            self.database.claim(parallel=True)
            self.assertEqual(self.database.request_remaining(job.id, 60), 28)

    def test_explicit_new_message_after_uncertain_is_accepted_once(self):
        job = self.job()
        self.database.status(job.id, "uncertain", "delivery_uncertain")
        self.assertFalse(self.database.retry_job(job.id, job.attempts, 100))
        request = [("new-message", job.url, job.media_key)]
        destination = replace(job.destination, message_id=2)
        self.assertEqual(self.database.enqueue(request, destination, "video", 100), 1)
        self.assertEqual(self.database.enqueue(request, destination, "video", 100), 0)
        self.assertEqual(self.database.claim().destination.message_id, 2)
