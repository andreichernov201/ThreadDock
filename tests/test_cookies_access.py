"""Synthetic cookie-access and cache boundaries. No external requests."""

import asyncio
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.types import Message

from core.errors import MediaError
from core.models import Asset, CacheScope, Destination
from handlers.callbacks import media_action
from handlers.inline_video import start_inline
from handlers.links import handle_links
from services.application import Application
from services.cookies import cookie_path, local_scope, private_scope
from services.gallery import GalleryAdapter
from services.links import normalize_url
from services.processes import ProcessResult
from storage.database import Database
from tests.support import DatabaseFixture
from tests.test_delivery import sent
from tests.test_handlers import incoming

URL = "https://youtu.be/abc"


class CookieAccessTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.jar = self.root / "synthetic"
        self.jar.touch()
        self.settings = replace(self.settings, cookies_file=self.jar, cookies_allowed_user_ids=frozenset({10}))
        self.bot = SimpleNamespace(id=123, send_video=AsyncMock(), send_message=AsyncMock(), send_document=AsyncMock())
        self.app = Application(self.settings, self.database, self.bot, None)

    async def direct(self):
        await handle_links(incoming(chat_id=10, sender=10), self.app)
        job = self.database.claim()
        self.assertTrue(job.cache_scope.cookie_profile)
        return job

    async def test_only_allowlisted_direct_requests_get_operator_access(self):
        for chat, user, business in [(11, 11, ""), (12, 10, ""), (-1, 10, ""), (10, 10, "business")]:
            self.app.submit(Destination(chat, 1, user, business_id=business), URL, direct=True)
            job = self.database.claim()
            self.assertFalse(job.cache_scope.cookie_profile)
            self.database.complete_job(job.id)
        denied = replace(self.settings, cookies_allowed_user_ids=frozenset())
        self.assertFalse(private_scope(denied, Destination(10, 1, 10)).cookie_profile)
        job = await self.direct()
        self.assertEqual(cookie_path(self.settings, job.cache_scope), self.jar)
        for forbidden in (replace(job.cache_scope, subject=11), replace(job.cache_scope, kind="group")):
            with self.assertRaises(MediaError):
                await self.app.pipeline.fetch(URL, scope=forbidden)

    async def test_guest_inline_and_start_fallback_cannot_reuse_private_files(self):
        job = await self.direct()
        bundle = self.bundle()
        self.database.put_cache(job.cache_key, bundle, 60)
        self.database.remember_delivery(job.cache_key, bundle)
        self.database.save_file_id(123, job.cache_key, "video.mp4", "video", "fixture")
        self.database.complete_job(job.id)
        videos = self.app.inline_videos
        link = normalize_url(URL)
        self.assertIsNone(videos.result(link, videos.context(10)))
        self.assertIsNone(videos.result(link, videos.context(10), video_only=True))
        token = videos.ticket(10, URL)
        message = incoming(chat_id=10, sender=10).model_copy(update={"message_id": 2})
        with patch.object(Message, "answer", new_callable=AsyncMock):
            await start_inline(message, SimpleNamespace(args=token), self.app)
        public = self.database.claim()
        self.assertEqual(public.cache_scope, CacheScope.user(10))
        self.assertIsNone(self.app.delivery.cached(public))
        self.assertIsNone(self.database.get_cache(public.cache_key))

    async def test_concurrent_downloads_do_not_share_adapter_credentials_or_files(self):
        private = await self.direct()
        public = CacheScope.user(10)
        seen = []

        async def run(command, **kwargs):
            directory = Path(command[command.index("--output") + 1]).parent
            await asyncio.sleep(0)
            authorized = "--cookies" in command
            seen.append(authorized)
            (directory / "source-001.mp4").write_bytes(b"private" if authorized else b"public")
            return ProcessResult(0, b"", b"")

        async def convert(source, directory):
            return Asset(source.name, "video"), True

        self.app.pipeline.local.tools.compatible_video = AsyncMock(side_effect=convert)
        with patch("services.ytdlp.SafeProxy") as proxy, patch("services.ytdlp.run_process", side_effect=run):
            proxy.return_value.__aenter__.return_value = SimpleNamespace(url="http://guard")
            first, second = await asyncio.gather(
                self.app.queue._fetch(private), self.app.pipeline.fetch(URL, scope=public)
            )
        self.assertCountEqual(seen, [True, False])
        self.assertEqual(first.video.path(first.directory).read_bytes(), b"private")
        self.assertEqual(second.video.path(second.directory).read_bytes(), b"public")
        self.assertEqual(self.database.get_cache(private.cache_key), first)
        self.assertEqual(list(first.directory.iterdir()), [first.video.path(first.directory)])
        self.assertFalse(any(row["key"] == private.cache_key for row in self.database.cache_candidates()))

    async def test_revocation_blocks_restored_ready_job_and_callbacks(self):
        job = await self.direct()
        bundle = self.bundle()
        self.database.put_cache(job.cache_key, bundle, 60)
        self.database.remember_delivery(job.cache_key, bundle)
        self.database.save_file_id(123, job.cache_key, "video.mp4", "video", "fixture")
        self.database.status(job.id, "ready")
        self.database.close()
        self.database = Database(self.root / "test.sqlite3", self.root)
        self.addCleanup(self.database.close)
        revoked = Application(
            replace(self.settings, cookies_allowed_user_ids=frozenset()), self.database, self.bot, None
        )
        self.database.recover()
        restored = self.database.claim_ready()
        self.assertEqual(restored.cache_key, job.cache_key)
        self.assertIsNone(revoked.delivery.cached(restored))
        with patch.object(self.database, "get_cache", side_effect=AssertionError):
            await revoked.queue._deliver_ready(restored)
        self.assertEqual(self.database.get_job(job.id)["error_code"], "permission_revoked")
        self.bot.send_video.assert_not_awaited()
        message = incoming(chat_id=10, sender=10)
        query = SimpleNamespace(
            data=f"m:{job.id}:audio", from_user=message.from_user, message=message, answer=AsyncMock()
        )
        await media_action(query, revoked)
        self.assertTrue(query.answer.await_args.kwargs["show_alert"])
        self.assertIsNone(self.database.claim())

    async def test_rotated_profile_cannot_deliver_next_album_piece(self):
        job = replace(await self.direct(), mode="photos")

        async def rotate(**kwargs):
            self.jar.write_bytes(b"updated")
            return [sent(i + 1, "document") for i in range(10)]

        self.bot.send_media_group = AsyncMock(side_effect=rotate)
        with self.assertRaises(MediaError) as caught:
            await self.app.delivery.deliver(job, self.bundle(photos=11))
        self.assertEqual(caught.exception.code, "permission_revoked")
        self.bot.send_document.assert_not_awaited()
        self.assertEqual(self.database.get_job(job.id)["progress"], 1)
        self.assertNotEqual(private_scope(self.settings, job.destination), job.cache_scope)

    async def test_cli_and_gallery_require_an_explicit_scope(self):
        self.assertIsNone(cookie_path(self.settings, local_scope(self.settings)))
        local = local_scope(self.settings, use_cookies=True)
        self.assertEqual(cookie_path(self.settings, local), self.jar)
        with patch("services.gallery.SafeProxy") as proxy, patch("services.gallery.run_process") as run:
            proxy.return_value.__aenter__.return_value = SimpleNamespace(url="http://guard")
            run.return_value = ProcessResult(1, b"", b"401")
            for scope in (None, local):
                gallery = GalleryAdapter(self.settings, None, self.app.pipeline.local.tools, scope=scope)
                with self.assertRaises(MediaError):
                    await gallery.download(normalize_url("https://www.instagram.com/p/example/"), self.root)
                self.assertEqual("--cookies" in run.await_args.args[0], scope is not None)
        self.jar.unlink()
        with self.assertRaises(MediaError):
            local_scope(self.settings, use_cookies=True)

    async def test_existing_mixed_cache_is_cold_but_old_alias_still_prevents_replay(self):
        one = self.job(url="https://vt.tiktok.com/abc/")
        self.database.status(one.id, "uncertain", "delivery_uncertain")
        two = self.job(url="https://www.tiktok.com/@one/video/123")
        old_alias = one.cache_scope.stored_key(one.media_key, legacy=True)
        old_target = two.cache_scope.stored_key(two.media_key, legacy=True)
        self.database.remember_cache_alias(old_alias, old_target, two.url)
        self.database.put_cache(old_target, self.bundle(), 60)
        with self.database.connection as db:
            db.execute("UPDATE cache_aliases SET resolved_at=0")
        self.database.prune_jobs(7)
        self.assertIsNone(self.database.get_cache(two.cache_key))
        self.assertIsNone(self.database.get_cache_alias(one.cache_key))
        self.assertTrue(self.app.queue._has_matching_delivery(two))
