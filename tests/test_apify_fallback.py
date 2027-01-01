import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from core.errors import MediaError
from core.models import Asset, RenderOptions
from services.apify_fallback import accepts_fallback, can_fallback, fallback_request
from services.apify_video import download_direct, prepare_video, verify_candidate
from services.http import DownloadBudget
from services.links import normalize_url
from services.pipeline import MediaPipeline
from tests.support import DatabaseFixture

YOUTUBE = normalize_url("https://youtube.com/shorts/AbCdEfGhIj0?is=example")
TIKTOK = normalize_url("https://www.tiktok.com/@fixture/video/1234567890123456789")


class FallbackTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.pipeline = MediaPipeline(self.settings, self.database, None)
        self.directory = self.root / "attempt"
        self.directory.mkdir()
        self.render = RenderOptions()
        now = int(time.time())
        self.billing = (now - 100, now + 24 * 3600, 500, 0, now)

    def test_only_supported_public_video_routes(self):
        self.assertTrue(accepts_fallback(YOUTUBE.url))
        route = fallback_request(YOUTUBE)
        self.assertEqual((route.provider, route.publication_id), ("youtube", "AbCdEfGhIj0"))
        for raw in (
            "https://www.youtube.com/watch?v=AbCdEfGhIj0&t=3",
            "https://www.youtube.com/post/abcdefghijk",
            "https://www.tiktok.com/@fixture/photo/1234567890123456789",
            "https://www.tiktok.com/@fixture/video/1234567890123456789?comment_id=1",
            "https://vkvideo.ru/video-23_45?access_key=secret",
            "https://www.instagram.com/reel/example/",
            "https://www.reddit.com/r/demo/comments/abc/",
        ):
            with self.subTest(raw=raw):
                self.assertIsNone(fallback_request(normalize_url(raw)))

    def test_no_paid_retry_for_explicit_denials_limits_or_audio(self):
        for code in (
            "authentication",
            "private",
            "restricted",
            "source_rate_limited",
            "source_http",
            "file_too_large",
            "no_audio",
            "live_unsupported",
            "worker_unavailable",
        ):
            self.assertFalse(can_fallback(MediaError("error", code=code)), code)
        self.assertFalse(can_fallback(MediaError("error", code="source_temporary", retry_after=1)))
        self.assertTrue(can_fallback(MediaError("error", code="extractor_failed")))

    async def test_native_success_has_no_paid_reservation(self):
        result = self.bundle()
        executor = SimpleNamespace(prepare=AsyncMock(return_value=result))
        actual = await self.pipeline._public_with_fallback(executor, YOUTUBE, self.directory, self.render, False, True)
        self.assertIs(actual, result)
        executor.prepare.assert_awaited_once_with(YOUTUBE, self.directory, render=self.render, prefer_tiktok_page=False)

    async def test_fallback_is_single_and_reserves_exact_post_before_bytes(self):
        (self.directory / "partial").write_bytes(b"not a result")
        result = self.bundle()
        calls = []

        async def execute(link, directory, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise MediaError("primary", code="extractor_failed")
            self.assertFalse((directory / "partial").exists())
            self.assertEqual(kwargs["provider"], "youtube")
            kwargs["reserve"]("AbCdEfGhIj0", *self.billing)
            return result

        executor = SimpleNamespace(prepare=AsyncMock(side_effect=execute))
        actual = await self.pipeline._public_with_fallback(executor, YOUTUBE, self.directory, self.render, False, True)
        self.assertEqual(actual.source_url, YOUTUBE.url)
        self.assertEqual(len(calls), 2)
        route = fallback_request(YOUTUBE)
        self.assertFalse(
            self.database.reserve_apify_run(
                billing=self.billing[:3],
                code=route.publication_id,
                measurement=self.billing[3:],
                provider=route.provider,
                max_charge_microusd=route.max_charge_microusd,
            )
        )

    async def test_denial_and_paid_failure_preserve_primary(self):
        for code, enabled, expected_calls in (
            ("authentication", True, 1),
            ("extractor_failed", False, 1),
            ("extractor_failed", True, 2),
        ):
            primary = MediaError("primary", code=code)
            executor = SimpleNamespace(
                prepare=AsyncMock(side_effect=[primary, MediaError("provider", code="apify_unavailable")])
            )
            with self.assertRaises(MediaError) as error:
                await self.pipeline._public_with_fallback(
                    executor, YOUTUBE, self.directory, self.render, False, enabled
                )
            self.assertIs(error.exception, primary)
            self.assertEqual(executor.prepare.await_count, expected_calls)

    async def test_tiktok_proof_rejects_photo_or_changed_id(self):
        route = fallback_request(TIKTOK)
        http = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(url=TIKTOK.url, body=b"<html/>")))
        with patch("services.tiktok.parse_video_page", return_value=None):
            with self.assertRaises(MediaError):
                await verify_candidate(http, route)
        with patch("services.tiktok.parse_video_page", return_value=("video", ("https://example.test/never-fetched",))):
            await verify_candidate(http, route)
        http.get.return_value.url = TIKTOK.url.replace("1234567890123456789", "1234567890123456790")
        with self.assertRaises(MediaError):
            await verify_candidate(http, route)

    async def test_pinterest_cdn_photo_streams_without_redirects_or_trusting_media_type(self):
        url = "https://i.pinimg.com/originals/ab/cd/ef/abcdef123456.jpg"
        data = b"\xff\xd8\xfftest image signature"

        async def chunks(_):
            yield data

        response = SimpleNamespace(
            status=200,
            content_type="image/jpeg",
            content_length=len(data),
            headers={},
            content=SimpleNamespace(iter_chunked=chunks),
        )
        session = MagicMock()
        session.get.return_value.__aenter__.return_value = response
        http = SimpleNamespace(session=session, proxy=SimpleNamespace(url="unused"), file_timeout=1)
        destination = self.directory / "fixture.jpg"
        budget = DownloadBudget(1024)
        await download_direct(http, "pinterest", url, 1024, destination=destination, budget=budget)
        self.assertEqual(destination.read_bytes(), data)
        self.assertEqual(budget.remaining, 1024 - len(data))
        self.assertFalse(session.get.call_args.kwargs["allow_redirects"])

        session.get.reset_mock()
        with self.assertRaises(MediaError):
            await download_direct(
                http, "pinterest", url.replace("originals", "profiles"), 1024, destination=destination, budget=budget
            )
        session.get.assert_not_called()
        response.status = 302
        response.headers = {"Location": "https://other.invalid/file.jpg"}
        with self.assertRaises(MediaError):
            await download_direct(http, "pinterest", url, 1024, destination=destination, budget=budget)
        session.get.assert_called_once()

    async def test_threads_direct_worker_checks_exact_media_kind_and_never_redirects(self):
        from tests.test_apify_threads import _PHOTO, _VIDEO

        data = b"\xff\xd8\xfftest image signature"

        async def chunks(_):
            yield data

        response = SimpleNamespace(
            status=200,
            content_type="image/jpeg",
            content_length=len(data),
            headers={},
            content=SimpleNamespace(iter_chunked=chunks),
        )
        session = MagicMock()
        session.get.return_value.__aenter__.return_value = response
        http = SimpleNamespace(session=session, proxy=SimpleNamespace(url="unused"), file_timeout=1)
        destination = self.directory / "fixture.jpg"
        budget = DownloadBudget(1024)
        await download_direct(http, "threads", _PHOTO, 1024, destination=destination, budget=budget)
        self.assertEqual(destination.read_bytes(), data)
        self.assertFalse(session.get.call_args.kwargs["allow_redirects"])
        session.get.reset_mock()
        for bad in (
            _VIDEO,
            _PHOTO.replace(".cdninstagram.com", ".cdninstagram.com.invalid"),
            _PHOTO.replace(".jpg", ".gif"),
        ):
            with self.assertRaises(MediaError):
                await download_direct(http, "threads", bad, 1024, destination=destination, budget=budget)
        session.get.assert_not_called()
        response.status = 302
        response.headers = {"Location": "https://other.invalid/file.jpg"}
        with self.assertRaises(MediaError):
            await download_direct(http, "threads", _PHOTO, 1024, destination=destination, budget=budget)
        session.get.assert_called_once()

    async def test_ticket_identity_and_probe_validation(self):
        route = fallback_request(YOUTUBE)
        data = {"publication_id": route.publication_id, "ticket": "a" * 48, "size": 32, "duration": 2.0}
        info = SimpleNamespace(video_codec="h264", duration=2.0, width=320, height=240)
        tools = SimpleNamespace(
            probe=AsyncMock(return_value=info),
            compatible_video=AsyncMock(return_value=(Asset("video.mp4", "video", 2, 320, 240), True)),
        )
        with (
            patch("services.apify_video.Apify.exchange", AsyncMock(return_value=json.dumps(data).encode())),
            patch("services.apify_artifact_client.download_ticket", AsyncMock()) as transfer,
            patch("services.apify_video.MediaTools", return_value=tools),
        ):
            bundle = await prepare_video(None, self.settings, YOUTUBE, route, self.directory, self.render)
            self.assertEqual(bundle.publication_kinds, ("video",))
            transfer.assert_awaited_once()
            self.assertEqual(transfer.await_args.args, ("a" * 48, 32))
            self.assertEqual(transfer.await_args.kwargs["destination"], self.directory / "apify-source.mp4")
        data["publication_id"] = "wrong"
        with (
            patch("services.apify_video.Apify.exchange", AsyncMock(return_value=json.dumps(data).encode())),
            patch("services.apify_artifact_client.download_ticket", AsyncMock()) as transfer,
        ):
            with self.assertRaises(MediaError):
                await prepare_video(None, self.settings, YOUTUBE, route, self.directory, self.render)
            transfer.assert_not_awaited()
