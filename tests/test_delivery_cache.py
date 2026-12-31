import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendVideo

from services.delivery import TelegramDelivery
from services.jobs import JobQueue
from storage.database import Database
from tests.support import DatabaseFixture
from tests.test_delivery import sent


class DeliveryCacheTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.bot = SimpleNamespace(id=123, send_video=AsyncMock(return_value=sent()))
        self.delivery = TelegramDelivery(self.bot, self.database, self.settings)
        self.pipeline = SimpleNamespace(using=lambda bundle: nullcontext(), fetch=AsyncMock())

    async def saved_video(self):
        job = self.job()
        bundle = self.bundle()
        self.database.put_cache(job.cache_key, bundle, 60)
        await self.delivery.deliver(job, bundle)
        self.database.status(job.id, "done")
        (bundle.directory / "video.mp4").unlink()
        self.database.delete_cache(job.cache_key)
        return bundle

    async def test_disk_eviction_still_sends_telegram_file_without_downloading(self):
        await self.saved_video()
        job = self.job(message_id=2)
        queue = JobQueue(self.settings, self.database, self.pipeline, self.delivery)
        await queue._process(job)
        self.pipeline.fetch.assert_not_awaited()
        self.assertEqual(self.bot.send_video.call_args.kwargs["video"], "remote-1")
        self.assertEqual(self.database.get_job(job.id)["status"], "done")

    async def test_stale_remote_reference_refetches_once(self):
        await self.saved_video()
        job = self.job(message_id=2)
        self.bot.send_video.side_effect = [
            TelegramBadRequest(method=SendVideo(chat_id=10, video="old"), message="wrong file identifier"),
            sent(2),
        ]
        self.pipeline.fetch.side_effect = lambda url, **kwargs: self.bundle()
        queue = JobQueue(self.settings, self.database, self.pipeline, self.delivery)
        await queue._process(job)
        self.pipeline.fetch.assert_awaited_once_with(job.url, scope=job.cache_scope, force=True)
        self.assertEqual(self.database.get_job(job.id)["status"], "done")

    async def test_cached_video_does_not_promise_unavailable_audio(self):
        await self.saved_video()
        job = self.job(mode="audio", message_id=2)
        self.assertIsNone(self.delivery.cached(job))

    async def test_plain_video_has_no_redundant_source_button(self):
        markup = self.delivery.keyboard(self.job(), self.bundle())
        self.assertTrue(all(button.url is None for row in markup.inline_keyboard for button in row))

    async def test_recovered_job_and_callback_ignore_unscoped_manifests_and_ids(self):
        job, bundle = self.job(), self.bundle()
        self.database.put_cache(job.media_key, bundle, 60)
        self.database.save_file_id(123, job.media_key, "video.mp4", "video", "legacy")
        self.database.close()
        self.database = Database(self.root / "test.sqlite3", self.root)
        self.addCleanup(self.database.close)
        self.database.recover()
        restored = self.database.claim()
        self.assertEqual(restored.cache_key, job.cache_key)
        self.assertIsNotNone(self.database.get_delivery_cache(123, job.media_key, "video"))
        self.assertIsNone(self.database.get_cache(restored.cache_key))
        self.assertIsNone(self.database.get_delivery_cache(123, restored.cache_key, "video"))
        self.assertIsNone(self.database.file_id(123, restored.cache_key, "video.mp4", "video"))
        self.database.complete_job(job.id)
        self.assertEqual(self.database.request_media(job.id, "audio", 100), "accepted")
        self.assertEqual(self.database.claim().cache_key, restored.cache_key)

    async def test_telegram_cache_isolated_between_users_groups_and_business_routes(self):
        await self.saved_video()
        for chat, user, business in [(11, 21, ""), (-11, 20, ""), (10, 20, "a"), (10, 20, "b"), (11, 20, "a")]:
            job = self.job(chat_id=chat, requester_id=user, business_id=business)
            self.assertIsNone(self.delivery.cached(job))
            self.assertIsNone(self.database.file_id(123, job.cache_key, "video.mp4", "video"))
            self.database.save_file_id(123, job.cache_key, "video.mp4", "video", "scoped")
            self.database.remember_delivery(job.cache_key, self.bundle())
            self.database.complete_job(job.id)

    async def test_existing_sent_cache_is_migrated_before_disk_cleanup(self):
        job, bundle = self.job(), self.bundle()
        self.database.put_cache(job.cache_key, bundle, 0)
        self.database.save_file_id(123, job.cache_key, "video.mp4", "video", "old-remote")
        self.database.close()
        self.database = Database(self.root / "test.sqlite3", self.root)
        self.addCleanup(self.database.close)
        self.database.delete_cache(job.cache_key)
        self.assertIsNotNone(self.database.get_delivery_cache(123, job.cache_key, "video"))

    async def test_old_file_id_is_not_reused_for_replaced_bytes_with_same_filename(self):
        from dataclasses import replace

        from aiogram.types import FSInputFile

        old_job, old = self.job(), self.bundle()
        self.database.put_cache(old_job.cache_key, old, 60)
        await self.delivery.deliver(old_job, old)
        self.database.complete_job(old_job.id)
        new_dir = old.directory.with_name("new-generation")
        new_dir.mkdir()
        (new_dir / "video.mp4").write_bytes(b"new")
        new = replace(old, directory=new_dir)
        self.database.put_cache(old_job.cache_key, new, 60)
        new_job = self.job(message_id=2)
        self.assertIsNone(self.delivery.cached(new_job))
        self.database.remember_delivery(new_job.cache_key, old)
        self.assertIsNone(self.delivery.cached(new_job))
        await self.delivery.deliver(new_job, new)
        self.assertIsInstance(self.bot.send_video.await_args.kwargs["video"], FSInputFile)
        self.assertIsNone(
            self.database.file_id(123, new_job.cache_key, "video.mp4", "video", generation=old.directory.name)
        )
        self.assertEqual(self.delivery.cached(new_job).directory, new_dir)
