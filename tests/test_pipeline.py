import asyncio
import errno
import time
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.errors import MediaError
from core.models import Asset, CacheScope, RenderOptions
from services.links import normalize_url
from services.pipeline import KeyedLocks, MediaPipeline
from tests.support import DatabaseFixture


class PipelineTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.pipeline = MediaPipeline(self.settings, self.database, None)
        self.media = self.pipeline.local
        self.media.gallery.download = AsyncMock(side_effect=MediaError("Unavailable", code="unavailable"))
        self.media.video.download = AsyncMock(side_effect=self.download)
        self.media.tools.compatible_video = AsyncMock(side_effect=self.convert)
        self.media.tools.extract_audio = AsyncMock(return_value=None)
        self.media.instagram.entries = AsyncMock(side_effect=MediaError("missing", code="instagram_embed_missing"))
        self.media.comments.resolve = AsyncMock(side_effect=lambda link: link)
        self.media.photos.download = AsyncMock(return_value=None)

    async def download(self, link, directory):
        path = directory / "source.mp4"
        path.write_bytes(b"source")
        (directory / "source.info.json").write_text('{"secret":"signed-url"}')
        return path, "Example"

    async def test_live_rejection_does_not_run_any_downloader(self):
        for url in ["https://www.tiktok.com/@one/live", "https://www.instagram.com/one/live/123"]:
            with self.assertRaises(MediaError) as caught:
                await self.pipeline.fetch(url)
            self.assertEqual(caught.exception.code, "live_unsupported")
        self.media.video.download.assert_not_awaited()
        self.media.gallery.download.assert_not_awaited()

    async def test_metadata_live_rejection_does_not_try_gallery(self):
        self.media.video.download.side_effect = MediaError("Live", code="live_unsupported")
        with self.assertRaises(MediaError):
            await self.pipeline.fetch("https://www.tiktok.com/@one/video/123")
        self.media.gallery.download.assert_not_awaited()

    async def test_comments_never_share_captions_with_other_requests(self):
        base = "https://www.tiktok.com/@one/video/123"
        self.media.comments.text = AsyncMock(side_effect=lambda link: "Comment " + link.comment_id)
        first = await self.pipeline.fetch(base + "?share_comment_id=12")
        second = await self.pipeline.fetch(base + "?share_comment_id=13")
        ordinary = await self.pipeline.fetch(base)
        self.assertEqual(first.comment, "Comment 12")
        self.assertEqual(second.comment, "Comment 13")
        self.assertEqual(ordinary.comment, "")
        self.assertNotEqual(first.directory, second.directory)
        self.assertEqual(self.media.video.download.await_count, 3)
        self.assertEqual((await self.pipeline.fetch(base + "?comment_id=12")).comment, "Comment 12")
        self.assertEqual(self.media.video.download.await_count, 3)

    async def test_comment_lookup_starts_during_video_preparation(self):
        started = asyncio.Event()

        async def comment(link):
            started.set()
            return "Selected"

        async def video(link, directory):
            await asyncio.wait_for(started.wait(), 1)
            return await self.download(link, directory)

        self.media.comments.text = AsyncMock(side_effect=comment)
        self.media.video.download.side_effect = video
        bundle = await self.pipeline.fetch("https://www.tiktok.com/@one/video/123?comment_id=12")
        self.assertEqual(bundle.comment, "Selected")

    async def test_missing_comment_still_returns_the_video(self):
        self.media.comments.text = AsyncMock(return_value="")
        bundle = await self.pipeline.fetch("https://www.tiktok.com/@one/video/123?comment_id=12")
        self.assertIsNotNone(bundle.video)
        self.assertEqual(bundle.comment, "")

    async def test_short_comment_cache_keeps_the_active_job_key_after_redirect(self):
        short = "https://vt.tiktok.com/abc/"
        resolved = normalize_url("https://www.tiktok.com/@one/video/123?share_comment_id=12")
        self.media.comments.resolve.return_value = resolved
        self.media.comments.resolve.side_effect = None
        self.media.comments.text = AsyncMock(return_value="Selected")
        job = self.job(url=short)
        bundle = await self.pipeline.fetch(short, scope=job.cache_scope)
        self.assertEqual(self.database.get_cache(job.cache_key).comment, "Selected")
        self.media.photos.download.assert_awaited_once()
        self.database.connection.execute("UPDATE cache SET expires_at=0")
        self.database.connection.commit()
        self.pipeline.maintain()
        self.assertTrue(bundle.directory.is_dir())

    async def test_canonical_and_short_links_share_files_and_telegram_cache_after_restart(self):
        from storage.database import Database

        short = "https://vt.tiktok.com/abc/"
        canonical = "https://www.tiktok.com/@one/video/123"
        self.media.comments.resolve = AsyncMock(return_value=normalize_url(canonical))
        first, second = await asyncio.gather(self.pipeline.fetch(short), self.pipeline.fetch(canonical))
        self.assertEqual(first, second)
        self.media.video.download.assert_awaited_once()
        self.media.comments.resolve.assert_awaited_once()

        short_key = CacheScope("local").key(normalize_url(short).cache_key)
        canonical_key = CacheScope("local").key(normalize_url(canonical).cache_key)
        self.database.save_file_id(8, short_key, first.video.filename, "video", "fixture-file-id")
        self.database.remember_delivery(canonical_key, first)
        reopened = Database(self.root / "test.sqlite3", self.root)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.get_cache(short_key), first)
        self.assertEqual(reopened.get_delivery_cache(8, canonical_key, "video"), first)
        self.assertEqual(reopened.get_delivery_cache(8, short_key, "video"), first)
        self.assertIsNone(reopened.get_delivery_cache(9, short_key, "video"))
        self.assertIsNone(
            reopened.get_cache(CacheScope("local").key(RenderOptions(5, 0).cache_key(normalize_url(short).cache_key)))
        )

    async def test_short_link_cache_and_retention_follow_the_requesting_user(self):
        short = "https://vt.tiktok.com/abc/"
        canonical = normalize_url("https://www.tiktok.com/@one/video/123")
        self.media.comments.resolve = AsyncMock(return_value=canonical)
        job = self.job(url=short)
        other = CacheScope.user(42)
        first = await self.pipeline.fetch(short, scope=job.cache_scope)
        self.database.save_file_id(8, job.cache_key, first.video.filename, "video", "fixture-file-id")
        self.database.remember_delivery(job.cache_key, first)
        self.assertIsNone(self.database.get_cache_alias(other.key(job.media_key)))
        self.assertIsNone(self.database.get_delivery_cache(8, other.key(canonical.cache_key), "video"))
        second = await self.pipeline.fetch(short, scope=other)
        self.assertNotEqual(first.directory, second.directory)
        self.assertEqual(self.media.comments.resolve.await_count, 2)
        self.assertEqual(self.media.video.download.await_count, 2)
        self.assertIsNone(self.database.file_id(8, other.key(job.media_key), first.video.filename, "video"))

        with self.database.connection as db:
            db.execute("UPDATE cache SET expires_at=0")
            db.execute("UPDATE telegram_cache SET accessed_at=0")
            db.execute("UPDATE cache_aliases SET resolved_at=0")
        self.pipeline.maintain()
        self.database.prune_jobs(7)
        self.assertTrue(first.directory.is_dir())
        self.assertFalse(second.directory.exists())
        self.assertIsNone(self.database.get_cache_alias(other.key(job.media_key)))
        self.assertEqual(self.database.get_delivery_cache(8, job.cache_key, "video"), first)

    async def test_a_source_cooldown_stops_fallback(self):
        self.media.instagram.entries.side_effect = MediaError(
            "Cooldown", code="source_http", retryable=True, retry_after=10
        )
        with self.assertRaises(MediaError) as caught:
            await self.pipeline.fetch("https://www.instagram.com/reel/example")
        self.assertEqual(caught.exception.retry_after, 10)
        self.media.video.download.assert_not_awaited()
        self.media.gallery.download.assert_not_awaited()

    async def test_instagram_short_429_delays_new_short_and_direct_requests_but_not_other_platforms(self):
        short = "https://www.instagram.com/share/First/"
        self.media.http = SimpleNamespace(
            resolve=AsyncMock(side_effect=MediaError("rate", code="source_rate_limited", retryable=True))
        )
        with self.assertRaises(MediaError) as original:
            await self.pipeline.fetch(short)
        self.assertEqual(original.exception.retry_after, 60)
        for url in ("https://www.instagram.com/share/Second/", "https://www.instagram.com/reel/Direct/"):
            with self.assertRaises(MediaError) as declined:
                await self.pipeline.fetch(url)
            self.assertEqual(declined.exception.code, "source_rate_limited")
            self.assertGreater(declined.exception.retry_after, 59)
            key = CacheScope("local").key(normalize_url(url).cache_key)
            self.assertIsNone(self.database.get_cache_alias(key))
        self.media.http.resolve.assert_awaited_once()
        self.media.instagram.entries.assert_not_awaited()
        self.assertIsNotNone((await self.pipeline.fetch("https://www.tiktok.com/@one/video/123")).video)

    async def test_instagram_direct_429_honors_source_delay_without_discarding_cached_results(self):
        cached_url = "https://www.instagram.com/reel/Cached/"
        cached = await self.pipeline.fetch(cached_url)
        self.media.instagram.entries.reset_mock()
        self.media.instagram.entries.side_effect = MediaError(
            "rate", code="source_rate_limited", retryable=True, retry_after=180
        )
        with self.assertRaises(MediaError) as original:
            await self.pipeline.fetch("https://www.instagram.com/reel/Throttled/")
        self.assertEqual(original.exception.retry_after, 180)
        self.assertEqual(await self.pipeline.fetch(cached_url), cached)
        self.media.instagram.entries.assert_awaited_once()

    async def test_instagram_cooldown_allows_only_one_probe_before_new_source_requests(self):
        self.pipeline._instagram_retry_at = time.monotonic() - 0.1
        started = asyncio.Event()
        release = asyncio.Event()

        async def rate_limited(*args):
            started.set()
            await release.wait()
            raise MediaError("rate", code="source_rate_limited", retryable=True, retry_after=90)

        self.media.resolve = AsyncMock(side_effect=lambda link: link)
        self.media.prepare = AsyncMock(side_effect=rate_limited)
        first = asyncio.create_task(self.pipeline.fetch("https://www.instagram.com/share/First/"))
        await started.wait()
        second = asyncio.create_task(self.pipeline.fetch("https://www.instagram.com/share/Second/"))
        await asyncio.sleep(0)
        self.media.prepare.assert_awaited_once()
        release.set()
        for result in await asyncio.gather(first, second, return_exceptions=True):
            self.assertIsInstance(result, MediaError)
            self.assertEqual(result.code, "source_rate_limited")
            self.assertGreater(result.retry_after, 89)
        self.media.prepare.assert_awaited_once()
        self.media.resolve.assert_awaited_once()

    async def test_failed_video_cancels_optional_comment_work(self):
        ended = asyncio.Event()

        async def lookup(link):
            try:
                await asyncio.Future()
            finally:
                ended.set()

        async def failure(link, directory):
            await asyncio.sleep(0)
            raise MediaError("Too large", code="file_too_large")

        self.media.comments.text = AsyncMock(side_effect=lookup)
        self.media.video.download.side_effect = failure
        with self.assertRaises(MediaError):
            await self.pipeline.fetch("https://www.tiktok.com/@one/video/123?comment_id=12")
        self.assertTrue(ended.is_set())
        self.assertEqual(list(self.pipeline.work.iterdir()), [])

    async def convert(self, source, directory, *, info=None):
        (directory / "video.mp4").write_bytes(b"processed")
        return Asset("video.mp4", "video", 1, 320, 240), True

    async def extract(self, source, directory):
        self.assertEqual(source.read_bytes(), b"processed")
        (directory / "audio.m4a").write_bytes(b"track")
        return Asset("audio.m4a", "audio", 1)

    async def test_video_does_not_wait_for_audio(self):
        self.media.tools.extract_audio.side_effect = AssertionError("Audio must wait for a button click")
        bundle = await self.pipeline.fetch("https://youtu.be/abc")
        self.assertTrue(bundle.audio_source.path(bundle.directory).is_file())
        self.assertIsNone(bundle.audio)
        self.media.tools.extract_audio.assert_not_awaited()

    async def test_audio_click_reuses_local_video_and_preserves_cache_expiry(self):
        url = "https://youtu.be/abc"
        first = await self.pipeline.fetch(url)
        self.media.tools.extract_audio.side_effect = self.extract
        before = dict(self.database.connection.execute("SELECT saved_at,expires_at FROM cache").fetchone())
        audio = await self.pipeline.fetch(url, audio=True)
        self.assertEqual(audio.directory, first.directory)
        self.assertEqual(audio.audio.path(audio.directory).read_bytes(), b"track")
        self.assertEqual(audio.video, first.video)
        self.media.video.download.assert_awaited_once()
        self.media.tools.compatible_video.assert_awaited_once()
        after = dict(self.database.connection.execute("SELECT saved_at,expires_at FROM cache").fetchone())
        self.assertEqual(before, after)
        self.assertEqual(self.database.get_cache(CacheScope("local").key(normalize_url(url).cache_key)), audio)
        self.assertEqual(await self.pipeline.fetch(url), audio)

    async def test_concurrent_audio_clicks_extract_once(self):
        url = "https://youtu.be/abc"
        await self.pipeline.fetch(url)
        self.media.tools.extract_audio.side_effect = self.extract
        first, second = await asyncio.gather(self.pipeline.fetch(url, audio=True), self.pipeline.fetch(url, audio=True))
        self.assertEqual(first, second)
        self.media.tools.extract_audio.assert_awaited_once()
        self.media.video.download.assert_awaited_once()

    async def test_audio_does_not_renew_cache_that_expires_during_extraction(self):
        url = "https://youtu.be/abc"
        await self.pipeline.fetch(url)
        before = self.database.connection.execute("SELECT saved_at FROM cache").fetchone()[0]

        async def extract(source, directory):
            self.database.connection.execute("UPDATE cache SET expires_at=0")
            self.database.connection.commit()
            return await self.extract(source, directory)

        self.media.tools.extract_audio.side_effect = extract
        await self.pipeline.fetch(url, audio=True)
        row = self.database.connection.execute("SELECT saved_at,expires_at FROM cache").fetchone()
        self.assertEqual(row["saved_at"], before)
        self.assertEqual(row["expires_at"], 0)
        self.assertIsNone(self.database.get_cache(CacheScope("local").key(normalize_url(url).cache_key)))

    async def test_audio_click_refetches_missing_local_video(self):
        url = "https://youtu.be/abc"
        first = await self.pipeline.fetch(url)
        first.video.path(first.directory).unlink()
        self.media.tools.extract_audio.side_effect = self.extract
        audio = await self.pipeline.fetch(url, audio=True)
        self.assertEqual(audio.audio.path(audio.directory).read_bytes(), b"track")
        self.assertEqual(self.media.video.download.await_count, 2)

    async def test_silent_video_has_no_audio_and_does_not_refetch(self):
        self.media.tools.compatible_video.side_effect = None
        self.media.tools.compatible_video.return_value = (Asset("source.mp4", "video"), False)
        bundle = await self.pipeline.fetch("https://youtu.be/abc")
        self.assertIsNone(bundle.audio_source)
        with self.assertRaises(MediaError) as caught:
            await self.pipeline.fetch("https://youtu.be/abc", audio=True)
        self.assertEqual(caught.exception.code, "no_audio")
        self.media.video.download.assert_awaited_once()
        self.media.tools.extract_audio.assert_not_awaited()

    async def test_cancelled_audio_removes_partial_track_and_preserves_video(self):
        url = "https://youtu.be/abc"
        first = await self.pipeline.fetch(url)
        started = asyncio.Event()

        async def extract(source, directory):
            (directory / "audio.m4a").write_bytes(b"partial")
            started.set()
            await asyncio.Future()

        self.media.tools.extract_audio.side_effect = extract
        task = asyncio.create_task(self.pipeline.fetch(url, audio=True))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(list(self.pipeline.work.iterdir()), [])
        self.assertEqual(await self.pipeline.fetch(url), first)
        self.assertEqual(list(first.directory.iterdir()), [first.video.path(first.directory)])
        self.assertEqual(self.pipeline.leases, {})

    async def test_single_gallery_video_defers_audio_and_keeps_its_sound_flag(self):
        from types import SimpleNamespace

        from services.gallery import GalleryAdapter

        async def download(url, limit, *, destination, budget):
            destination.write_bytes(b"source")

        self.media.tools.probe = AsyncMock(return_value=SimpleNamespace(duration=1, video_codec="h264"))
        gallery = GalleryAdapter(self.settings, SimpleNamespace(get=download), self.media.tools)
        bundle = await gallery.render_entries(
            normalize_url("https://www.instagram.com/reel/example/"),
            self.root,
            [("https://cdninstagram.com/video.mp4", {"type": "video", "extension": "mp4"})],
        )
        self.assertIsNone(bundle.audio)
        self.assertEqual(bundle.audio_source.path(bundle.directory).read_bytes(), b"processed")
        self.media.tools.extract_audio.assert_not_awaited()

    async def test_gallery_aborts_in_flight_downloads_after_a_required_asset_fails(self):
        from types import SimpleNamespace

        from services.gallery import GalleryAdapter

        all_started = asyncio.Event()
        started, stopped = [], []

        async def download(url, limit, **kwargs):
            started.append(url)
            if len(started) == 3:
                all_started.set()
            await all_started.wait()
            if url.endswith("/0"):
                raise MediaError("Denied", code="source_http")
            try:
                await asyncio.Future()
            finally:
                stopped.append(url)

        gallery = GalleryAdapter(self.settings, SimpleNamespace(get=download), self.media.tools)
        link = normalize_url("https://www.reddit.com/comments/abc/")
        entries = [(f"https://cdn.example/{index}", {"extension": "jpg"}) for index in range(4)]
        with self.assertRaises(MediaError) as caught:
            await asyncio.wait_for(gallery.render_entries(link, self.root, entries), 1)
        self.assertEqual(caught.exception.code, "source_http")
        self.assertEqual(stopped, started[1:])
        self.assertEqual(len(started), 3)
        self.media.tools.compatible_video.assert_not_awaited()

    async def test_tiktok_photo_route_never_falls_back_to_partial_video(self):
        self.media.photos.download.side_effect = MediaError("Unavailable", code="source_http")
        with self.assertRaises(MediaError):
            await self.pipeline.fetch("https://www.tiktok.com/@fixture/photo/123")
        self.media.gallery.download.assert_awaited_once()
        self.media.video.download.assert_not_awaited()

    async def test_confirmed_photo_error_never_reaches_video_extractor(self):
        from services.tiktok import PhotoModeError

        self.media.photos.download = AsyncMock(
            side_effect=PhotoModeError("Photo metadata unavailable", code="photo_metadata_missing")
        )
        with self.assertRaises(PhotoModeError):
            await self.pipeline.fetch("https://www.tiktok.com/@someone/photo/123")
        self.media.video.download.assert_not_awaited()

    async def test_direct_size_failure_does_not_restart_other_extractors(self):
        self.media.photos.download = AsyncMock(side_effect=MediaError("Too large", code="file_too_large"))
        with self.assertRaises(MediaError):
            await self.pipeline.fetch("https://vt.tiktok.com/abc/")
        self.media.video.download.assert_not_awaited()
        self.media.gallery.download.assert_not_awaited()

    async def test_video_duration_failure_does_not_restart_photo_or_gallery_extractors(self):
        self.media.photos.download = AsyncMock()
        self.media.video.download.side_effect = MediaError("Too long", code="duration_limit")
        with self.assertRaises(MediaError):
            await self.pipeline.fetch("https://www.tiktok.com/@user/video/123")
        self.media.photos.download.assert_not_awaited()
        self.media.gallery.download.assert_not_awaited()

    async def test_short_tiktok_link_preserves_photo_failure_on_video_fallback(self):
        from core.errors import MediaError

        self.media.photos.download = AsyncMock(
            side_effect=MediaError("Source rejected photo", code="source_http", retryable=True)
        )
        self.media.video.download.side_effect = MediaError("Unsupported URL", code="extractor_failed")
        with self.assertRaises(MediaError) as captured:
            await self.pipeline.fetch("https://vm.tiktok.com/abc/")
        self.assertEqual(captured.exception.code, "source_http")
        self.assertTrue(captured.exception.retryable)

    async def test_access_denial_outlasts_generic_misses_without_trying_a_paid_route(self):
        async def prepare(link, directory, *, render, prefer_tiktok_page, provider=None, **_):
            self.assertIsNone(provider, "An explicit denial must not trigger Apify")
            return await self.media.prepare(link, directory, render, prefer_tiktok_page, CacheScope("local"))

        executor = SimpleNamespace(prepare=AsyncMock(side_effect=prepare))
        for url in ("https://x.com/fixture/status/123", "https://www.pinterest.com/pin/123/"):
            for code in ("authentication", "source_not_found"):
                with self.subTest(url=url, denial=code):
                    self.media.video.download.side_effect = MediaError("Network unavailable", code="source_temporary")
                    denial = MediaError("Explicit source denial", code=code)
                    self.media.gallery.download.side_effect = denial
                    with self.assertRaises(MediaError) as caught:
                        await self.pipeline._public_with_fallback(
                            executor, normalize_url(url), self.root, RenderOptions(), False, True
                        )
                    self.assertIs(caught.exception, denial)
        self.assertEqual(executor.prepare.await_count, 4)

    async def test_access_denial_from_gallery_does_not_break_successful_native_video(self):
        self.media.gallery.download.side_effect = MediaError("Authentication", code="authentication")
        bundle = await self.pipeline.fetch("https://x.com/fixture/status/123")
        self.assertIsNotNone(bundle.video)
        self.media.video.download.assert_awaited_once()

    async def test_video_route_can_use_photo_fallback(self):
        from core.errors import MediaError
        from core.models import MediaBundle

        async def photo_download(link, directory):
            (directory / "video.mp4").write_bytes(b"fixture-video")
            (directory / "original.jpg").write_bytes(b"fixture-image")
            return MediaBundle(
                directory,
                link.url,
                link.platform,
                "Photo",
                Asset("video.mp4", "video", 1, 320, 240),
                (Asset("original.jpg", "document"),),
            )

        self.media.video.download.side_effect = MediaError("Unsupported URL", code="extractor_failed")
        self.media.photos.download = AsyncMock(side_effect=photo_download)
        bundle = await self.pipeline.fetch("https://www.tiktok.com/@someone/video/123")
        self.assertEqual(len(bundle.originals), 1)
        self.media.photos.download.assert_awaited_once()

    async def test_download_publishes_only_result_assets(self):
        bundle = await self.pipeline.fetch("https://youtu.be/abc")
        self.assertEqual([path.name for path in bundle.directory.iterdir()], ["video.mp4"])
        self.assertEqual(list(self.pipeline.work.iterdir()), [])

    async def test_instagram_reel_uses_video_without_waiting_for_gallery(self):
        await self.pipeline.fetch("https://www.instagram.com/reel/example/")
        self.media.video.download.assert_awaited_once()
        self.media.gallery.download.assert_not_awaited()

    async def test_youtube_post_uses_its_photo_entries_and_no_video_extractor(self):
        from core.models import MediaBundle

        async def render(link, directory, entries):
            (directory / "photo.jpg").write_bytes(b"fixture")
            return MediaBundle(directory, link.url, link.platform, "Post", None, (Asset("photo.jpg", "photo"),))

        self.media.youtube_posts.entries = AsyncMock(
            return_value=[("https://yt3.ggpht.com/image=s0-d", {"type": "image", "extension": "jpg"})]
        )
        self.media.gallery.render_entries = AsyncMock(side_effect=render)
        bundle = await self.pipeline.fetch("https://youtube.com/post/UgkxFixture_12345?surface=shorts")
        self.assertEqual(len(bundle.originals), 1)
        self.media.video.download.assert_not_awaited()
        self.media.gallery.download.assert_not_awaited()

    async def test_unavailable_youtube_post_never_returns_a_related_video(self):
        self.media.youtube_posts.entries = AsyncMock(side_effect=MediaError("No photos", code="no_photos"))
        with self.assertRaises(MediaError) as caught:
            await self.pipeline.fetch("https://www.youtube.com/post/UgkxFixture_12345")
        self.assertEqual(caught.exception.code, "no_photos")
        self.media.video.download.assert_not_awaited()
        self.media.gallery.download.assert_not_awaited()

    async def test_instagram_embed_success_skips_both_cli_extractors(self):
        from core.models import MediaBundle

        async def render(link, directory, entries, **kwargs):
            (directory / "native.mp4").write_bytes(b"fixture")
            return MediaBundle(directory, link.url, link.platform, "Video", Asset("native.mp4", "video"))

        self.media.instagram.entries.side_effect = None
        self.media.instagram.entries.return_value = [
            (
                "https://cdninstagram.com/video.mp4",
                {"type": "video", "width": 1080, "height": 1920, "rendition_explicit": True},
            )
        ]
        self.media.gallery.render_entries = AsyncMock(side_effect=render)
        await self.pipeline.fetch("https://www.instagram.com/reel/example/")
        self.media.video.download.assert_not_awaited()
        self.media.gallery.download.assert_not_awaited()
        self.assertEqual(self.media.gallery.render_entries.call_args.kwargs, {})
        self.media.tools.extract_audio.assert_not_awaited()

    async def test_instagram_unverified_embed_uses_exact_quality_extractor_without_duplicate_download(self):
        entries = [
            (
                "https://cdninstagram.com/video.mp4",
                {"type": "video", "shortcode": "example", "width": 720, "height": 1280},
            )
        ]
        self.media.instagram.entries = AsyncMock(return_value=entries)
        self.media.gallery.render_entries = AsyncMock(
            side_effect=AssertionError("Do not fetch a second successful source")
        )

        async def quality_download(link, directory, **kwargs):
            self.assertEqual(kwargs, {"expected_id": "example", "require_audio": False})
            return await self.download(link, directory)

        self.media.video.download = AsyncMock(side_effect=quality_download)
        result = await self.pipeline.fetch("https://www.instagram.com/reel/example/")
        self.assertEqual(result.publication_ids, ("example",))
        self.assertEqual(result.publication_kinds, ("video",))
        self.media.video.download.assert_awaited_once()
        self.media.gallery.render_entries.assert_not_awaited()
        self.media.gallery.download.assert_not_awaited()

    async def test_instagram_quality_extraction_failure_uses_already_verified_embed(self):
        from core.models import MediaBundle

        entries = [("https://cdninstagram.com/video.mp4", {"type": "video", "shortcode": "example"})]
        self.media.instagram.entries = AsyncMock(return_value=entries)

        async def failed(link, directory, **kwargs):
            (directory / "source-001.mp4.part").write_bytes(b"partial")
            raise MediaError("failed", code="extractor_failed")

        self.media.video.download = AsyncMock(side_effect=failed)

        async def render(link, directory, actual):
            self.assertEqual(actual, entries)
            self.assertFalse((directory / "source-001.mp4.part").exists())
            (directory / "native.mp4").write_bytes(b"fixture")
            return MediaBundle(
                directory,
                link.url,
                link.platform,
                "Video",
                Asset("native.mp4", "video"),
                publication_kinds=("video",),
                publication_ids=("example",),
            )

        self.media.gallery.render_entries = AsyncMock(side_effect=render)
        result = await self.pipeline.fetch("https://www.instagram.com/reel/example/")
        self.assertEqual(result.video.filename, "native.mp4")
        self.media.video.download.assert_awaited_once()
        self.media.gallery.render_entries.assert_awaited_once()
        self.media.gallery.download.assert_not_awaited()

    async def test_instagram_verified_embed_prevents_an_optional_low_quality_download(self):
        from core.models import MediaBundle

        entries = [
            (
                "https://cdninstagram.com/video.mp4",
                {"type": "video", "shortcode": "example", "width": 720, "height": 1280, "rendition_explicit": True},
            )
        ]
        self.media.instagram.entries = AsyncMock(return_value=entries)

        async def quality_download(link, directory, **kwargs):
            self.assertEqual(kwargs["expected_id"], "example")
            self.assertEqual(kwargs["minimum_dimensions"], (720, 1280))
            raise MediaError("No matching rendition", code="format_unavailable")

        async def render(link, directory, actual):
            self.assertEqual(actual, entries)
            (directory / "native.mp4").write_bytes(b"fixture")
            return MediaBundle(
                directory,
                link.url,
                link.platform,
                "Reel",
                Asset("native.mp4", "video", width=720, height=1280),
                publication_kinds=("video",),
                publication_ids=("example",),
            )

        self.media.video.download = AsyncMock(side_effect=quality_download)
        self.media.gallery.render_entries = AsyncMock(side_effect=render)
        result = await self.pipeline.fetch("https://www.instagram.com/reel/example/")
        self.assertEqual((result.video.width, result.video.height), (720, 1280))
        self.media.video.download.assert_awaited_once()
        self.media.gallery.render_entries.assert_awaited_once()

    async def test_oversized_optional_instagram_rendition_keeps_verified_embed_under_same_limit(self):
        from core.models import MediaBundle

        entries = [("https://cdninstagram.com/video.mp4", {"type": "video", "shortcode": "example"})]
        self.media.instagram.entries = AsyncMock(return_value=entries)

        async def oversized(link, directory, **kwargs):
            (directory / "source-001.mp4.part").write_bytes(b"partial")
            raise MediaError("source too large", code="file_too_large")

        self.media.video.download = AsyncMock(side_effect=oversized)

        async def render(link, directory, actual):
            self.assertEqual(actual, entries)
            self.assertFalse((directory / "source-001.mp4.part").exists())
            (directory / "native.mp4").write_bytes(b"fixture")
            return MediaBundle(
                directory,
                link.url,
                link.platform,
                "Video",
                Asset("native.mp4", "video"),
                publication_kinds=("video",),
                publication_ids=("example",),
            )

        self.media.gallery.render_entries = AsyncMock(side_effect=render)
        url = "https://www.instagram.com/reel/example/"
        result = await self.pipeline.fetch(url)
        self.assertEqual(result.video.filename, "native.mp4")
        self.media.gallery.download.assert_not_awaited()
        self.media.gallery.render_entries.side_effect = MediaError("embed also too large", code="file_too_large")
        with self.assertRaises(MediaError) as caught:
            await self.pipeline.fetch(url, force=True)
        self.assertEqual(caught.exception.code, "file_too_large")
        self.media.gallery.download.assert_not_awaited()

    async def test_optional_instagram_quality_does_not_bypass_duration_or_source_cooldown(self):
        entries = [("https://cdninstagram.com/video.mp4", {"type": "video", "shortcode": "example"})]
        self.media.instagram.entries = AsyncMock(return_value=entries)
        self.media.gallery.render_entries = AsyncMock(side_effect=AssertionError("Must honor real limit"))
        self.media.video.download.side_effect = MediaError("duration limit", code="duration_limit")
        with self.assertRaises(MediaError) as caught:
            await self.pipeline.fetch("https://www.instagram.com/reel/example/")
        self.assertEqual(caught.exception.code, "duration_limit")
        self.media.video.download.side_effect = MediaError(
            "source cooldown", code="source_rate_limited", retryable=True, retry_after=60
        )
        with self.assertRaises(MediaError) as caught:
            await self.pipeline.fetch("https://www.instagram.com/reel/example/")
        self.assertEqual(caught.exception.code, "source_rate_limited")
        self.media.gallery.render_entries.assert_not_awaited()
        self.media.gallery.download.assert_not_awaited()

    async def test_known_instagram_carousel_cannot_fall_back_to_partial_video(self):
        from services.instagram import InstagramGalleryError

        self.media.instagram.entries.side_effect = InstagramGalleryError("incomplete", code="instagram_embed_missing")
        with self.assertRaises(MediaError):
            await self.pipeline.fetch("https://www.instagram.com/reel/example/")
        self.media.gallery.download.assert_awaited_once()
        self.media.video.download.assert_not_awaited()

    async def test_instagram_reel_can_fall_back_to_gallery(self):
        from core.models import MediaBundle

        async def gallery(link, directory):
            (directory / "video.mp4").write_bytes(b"fixture")
            return MediaBundle(directory, link.url, link.platform, "Reel", Asset("video.mp4", "video"))

        self.media.video.download.side_effect = MediaError("not available", code="extractor_failed")
        self.media.gallery.download.side_effect = gallery
        bundle = await self.pipeline.fetch("https://www.instagram.com/reel/example/")
        self.assertEqual(bundle.video.filename, "video.mp4")
        self.media.gallery.download.assert_awaited_once()

    async def test_instagram_photo_posts_still_try_gallery_first(self):
        from core.models import MediaBundle

        async def gallery(link, directory):
            (directory / "photo.jpg").write_bytes(b"fixture")
            return MediaBundle(
                directory, link.url, link.platform, "Photo", None, originals=(Asset("photo.jpg", "photo"),)
            )

        self.media.gallery.download.side_effect = gallery
        bundle = await self.pipeline.fetch("https://www.instagram.com/p/example/")
        self.assertEqual(len(bundle.originals), 1)
        self.media.video.download.assert_not_awaited()

    async def test_repeated_link_reuses_cache(self):
        first = await self.pipeline.fetch("https://youtu.be/abc?si=one")
        second = await self.pipeline.fetch("https://youtu.be/abc?si=two")
        self.assertEqual(first, second)
        self.media.video.download.assert_awaited_once()

    async def test_non_tiktok_album_and_video_share_one_generation(self):
        url = "https://www.instagram.com/reel/Fixture/"
        first = await self.pipeline.fetch(url, render=RenderOptions(slideshow=False))
        second = await self.pipeline.fetch(url, render=RenderOptions())
        self.assertEqual(first.directory, second.directory)
        self.media.video.download.assert_awaited_once()
        for prefs in (RenderOptions(), RenderOptions(5, 10)):
            photo = replace(prefs, slideshow=False)
            self.assertEqual(prefs.cache_key("post"), photo.cache_key("post", platform="Instagram"))
            self.assertNotEqual(prefs.cache_key("post"), photo.cache_key("post", platform="TikTok"))

    async def test_custom_render_has_own_cache_and_does_not_change_shared_tools(self):
        url = "https://youtu.be/abc"
        base = normalize_url(url).cache_key
        render = RenderOptions(5, 10)
        with patch("services.local_media.MediaTools", return_value=self.media.tools) as constructor:
            custom = await self.pipeline.fetch(url, render=render)
        self.assertEqual(constructor.call_args.args[0].slideshow_seconds, 5)
        self.assertEqual(constructor.call_args.args[0].live_photo_limit, 10)
        default = await self.pipeline.fetch(url)
        self.assertNotEqual(default.directory, custom.directory)
        self.assertEqual(self.database.get_cache(CacheScope("local").key(base)), default)
        self.assertEqual(self.database.get_cache(CacheScope("local").key(render.cache_key(base))), custom)
        self.assertEqual(self.pipeline.settings.slideshow_seconds, 3)

    async def test_missing_motion_is_refetched_instead_of_freezing_a_partial_result(self):
        first = await self.pipeline.fetch("https://youtu.be/abc")
        key = CacheScope("local").key(normalize_url(first.source_url).cache_key)
        self.database.put_cache(key, replace(first, motion_pending=True), 60)
        second = await self.pipeline.fetch("https://youtu.be/abc")
        self.assertEqual(self.media.video.download.await_count, 2)
        self.assertNotEqual(first.directory, second.directory)

    async def test_concurrent_identical_links_download_once(self):
        first, second = await asyncio.gather(
            self.pipeline.fetch("https://youtu.be/abc"), self.pipeline.fetch("https://youtu.be/abc")
        )
        self.assertEqual(first, second)
        self.media.video.download.assert_awaited_once()
        self.assertEqual(self.pipeline.locks._entries, {})

    async def test_failed_download_cleans_workspace(self):
        self.media.video.download.side_effect = OSError("private-url-must-not-be-shown")
        with self.assertRaisesRegex(Exception, "сохранить") as captured:
            await self.pipeline.fetch("https://youtu.be/abc")
        self.assertNotIn("private-url", str(captured.exception))
        self.assertEqual(list(self.pipeline.work.iterdir()), [])

    async def test_download_disk_exhaustion_is_retryable_and_removes_work(self):
        self.media.video.download.side_effect = OSError(errno.ENOSPC, "disk exhausted")
        with self.assertRaises(MediaError) as captured:
            await self.pipeline.fetch("https://youtu.be/example")
        self.assertEqual(captured.exception.code, "disk_full")
        self.assertTrue(captured.exception.retryable)
        self.assertEqual(list(self.pipeline.work.iterdir()), [])

    async def test_failed_cache_publish_removes_the_renamed_generation(self):
        with patch.object(self.database, "put_cache", side_effect=OSError(errno.ENOSPC, "disk exhausted")):
            with self.assertRaises(MediaError) as captured:
                await self.pipeline.fetch("https://youtu.be/example")
        self.assertEqual(captured.exception.code, "disk_full")
        self.assertEqual(list(self.pipeline.work.iterdir()), [])
        self.assertEqual(list(self.pipeline.cache.iterdir()), [])

    async def test_expired_cache_is_removed(self):
        bundle = await self.pipeline.fetch("https://youtu.be/abc")
        self.database.connection.execute("UPDATE cache SET expires_at=0")
        self.database.connection.commit()
        self.pipeline.maintain()
        self.assertFalse(bundle.directory.exists())

    async def test_active_job_pins_cache_during_maintenance(self):
        job = self.job()
        bundle = await self.pipeline.fetch(job.url, scope=job.cache_scope)
        self.database.connection.execute("UPDATE cache SET expires_at=0")
        self.database.connection.commit()
        self.pipeline.maintain()
        self.assertTrue(bundle.directory.exists())

    async def test_orphan_after_interrupted_publish_is_cleaned(self):
        orphan = self.pipeline.cache / ("a" * 64)
        orphan.mkdir()
        (orphan / "video.mp4").write_bytes(b"orphan")
        self.pipeline.maintain()
        self.assertFalse(orphan.exists())

    async def test_failed_audio_click_does_not_discard_video(self):
        url = "https://youtu.be/abc"
        bundle = await self.pipeline.fetch(url)
        for code in ("file_too_large", "conversion_failed"):
            self.media.tools.extract_audio.side_effect = MediaError("Internal failure", code=code)
            with self.assertRaises(MediaError) as caught:
                await self.pipeline.fetch(url, audio=True)
            self.assertEqual(caught.exception.code, code)
            self.assertEqual(await self.pipeline.fetch(url), bundle)
            self.assertEqual(list(self.pipeline.work.iterdir()), [])
        self.media.video.download.assert_awaited_once()


class LockTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_waiter_does_not_leak_lock(self):
        locks = KeyedLocks()
        async with locks.hold("key"):

            async def waiting():
                async with locks.hold("key"):
                    pass

            task = asyncio.create_task(waiting())
            await asyncio.sleep(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(locks._entries, {})
