"""Exercise the integration seams with local synthetic files and temporary SQLite."""

import asyncio
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, create_autospec, patch

from core.errors import MediaError
from core.models import Asset, CacheScope, Destination, MediaBundle, RenderOptions
from services.application import Application
from services.cookies import private_scope
from services.jobs import JobQueue
from services.links import VideoLink
from services.pipeline import MediaPipeline
from services.ports import JobQueueStore, MediaCache, MediaExecutor
from tests.support import DatabaseFixture


async def prepare(link: VideoLink, directory: Path, *, render: RenderOptions, prefer_tiktok_page: bool):
    (directory / "video.mp4").write_bytes(b"fixture")
    return MediaBundle(directory, link.url, link.platform, "", Asset("video.mp4", "video"))


class PortTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.executor = create_autospec(MediaExecutor, instance=True, spec_set=True)
        self.executor.prepare.side_effect = prepare

    async def test_application_routes_queue_and_inline_through_one_scoped_pipeline(self):
        app = Application(self.settings, self.database, SimpleNamespace(id=123), None, executor=self.executor)
        job = self.job(chat_id=10, requester_id=10)
        regular = await app.queue._fetch(job)
        inline = await app.inline_videos.pipeline.fetch(job.url, scope=app.inline_videos.context(10).scope)
        self.assertEqual(inline, regular)
        self.executor.prepare.assert_awaited_once()
        other = await app.inline_videos.pipeline.fetch(job.url, scope=app.inline_videos.context(20).scope)
        self.assertNotEqual(regular.directory, other.directory)
        self.assertEqual(self.executor.prepare.await_count, 2)

    async def test_preparation_uses_only_queue_and_cache_ports(self):
        store = Mock(spec_set=JobQueueStore, wraps=self.database)
        cache = Mock(spec_set=MediaCache, wraps=self.database)
        pipeline = MediaPipeline(self.settings, cache, None, executor=self.executor)
        delivery = SimpleNamespace(permitted=lambda _: True, cached=lambda _: None)
        queue = JobQueue(self.settings, store, pipeline, delivery)
        job = self.job()
        await queue._process(job, prepare_only=True)
        store.status.assert_called_once_with(job.id, "ready")
        cache.put_cache.assert_called_once()
        self.assertEqual(store.claim_ready(), job)
        self.assertEqual(self.database.get_cache(job.cache_key), queue.prepared[job.id])

    async def test_derived_audio_is_executed_once_and_keeps_render_options(self):
        pipeline = MediaPipeline(self.settings, self.database, None, executor=self.executor)
        render = RenderOptions(5, 10)

        async def audio(source, directory):
            self.assertEqual(source.read_bytes(), b"fixture")
            (directory / "audio.m4a").write_bytes(b"audio")
            return Asset("audio.m4a", "audio")

        self.executor.extract_audio.side_effect = audio
        first, second = await asyncio.gather(
            *(
                pipeline.fetch("https://youtu.be/abc", scope=CacheScope.user(10), render=render, audio=True)
                for _ in range(2)
            )
        )
        self.assertEqual(first, second)
        self.assertEqual(first.audio.path(first.directory).read_bytes(), b"audio")
        self.assertEqual(self.executor.prepare.await_args.kwargs["render"], render)
        self.executor.prepare.assert_awaited_once()
        self.executor.extract_audio.assert_awaited_once()

    async def test_authenticated_source_and_cached_audio_never_reach_injected_executor(self):
        jar = self.root / "fixture"
        jar.touch()
        settings = replace(self.settings, cookies_file=jar, cookies_allowed_user_ids=frozenset({10}))
        scope = private_scope(settings, Destination(10, 1, 10))
        self.assertTrue(scope.cookie_profile)
        pipeline = MediaPipeline(settings, self.database, None, executor=self.executor)
        url = "https://youtu.be/abc"

        async def download(link, directory):
            path = directory / "source.mp4"
            path.write_bytes(b"private")
            return path, ""

        async def audio(source, directory):
            self.assertEqual(source.read_bytes(), b"private")
            (directory / "audio.m4a").write_bytes(b"track")
            return Asset("audio.m4a", "audio")

        pipeline.local.tools.compatible_video = AsyncMock(return_value=(Asset("source.mp4", "video"), True))
        pipeline.local.tools.extract_audio = AsyncMock(side_effect=audio)
        with patch("services.local_media.YtDlpAdapter") as local:
            local.return_value.download = AsyncMock(side_effect=download)
            private = await pipeline.fetch(url, scope=scope)
            track = await pipeline.fetch(url, scope=scope, audio=True)
            local.assert_called_once_with(settings, scope=scope)
        self.assertEqual(private.directory, track.directory)
        pipeline.local.tools.extract_audio.assert_awaited_once()
        self.executor.prepare.assert_not_awaited()
        self.executor.extract_audio.assert_not_awaited()
        public = await pipeline.fetch(url, scope=CacheScope.user(10))
        self.executor.prepare.assert_awaited_once()
        self.assertNotEqual(private.directory, public.directory)
        jar.unlink()
        with self.assertRaises(MediaError) as revoked:
            await pipeline.fetch(url, scope=scope)
        self.assertEqual(revoked.exception.code, "permission_revoked")
        self.executor.prepare.assert_awaited_once()

    async def test_failed_executor_does_not_publish_or_fall_back_to_local_download(self):
        pipeline = MediaPipeline(self.settings, self.database, None, executor=self.executor)
        self.executor.prepare.side_effect = MediaError("fixture", code="worker_unavailable")
        with self.assertRaises(MediaError) as raised:
            await pipeline.fetch("https://youtu.be/abc")
        self.assertEqual(raised.exception.code, "worker_unavailable")
        self.assertFalse(self.database.cache_keys())
        self.assertEqual(list(pipeline.work.iterdir()), [])
