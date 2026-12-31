import asyncio
import importlib.util
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from core.errors import MediaError
from services.http import DownloadBudget, PublicHttp


class Response:
    def __init__(self, *, status=200, body=b"body", headers=None, content_length=None):
        self.status, self.headers = status, headers or {}
        self.content_length, self.content_type, self.body = content_length, "text/html", body
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def iter_chunked(self, size):
        yield self.body


class HttpTests(unittest.IsolatedAsyncioTestCase):
    def client(self, responses):
        client = PublicHttp()
        client.proxy = SimpleNamespace(url="http://guarded-proxy")
        client.session = SimpleNamespace(get=Mock(side_effect=responses))
        return client

    async def test_https_redirect_uses_guard_for_every_request(self):
        client = self.client([Response(status=302, headers={"Location": "https://cdn.example/image"}), Response()])
        result = await client.get("https://site.example/post", 100)
        self.assertEqual(result.url, "https://cdn.example/image")
        for call in client.session.get.call_args_list:
            self.assertEqual(call.kwargs["proxy"], "http://guarded-proxy")
            self.assertFalse(call.kwargs["allow_redirects"])

    async def test_long_file_transfer_preserves_short_idle_timeouts_and_guarded_redirects(self):
        client = self.client(
            [Response(), Response(status=302, headers={"Location": "https://cdn.example/clip"}), Response()]
        )
        await client.get("https://site.example/page", 100)
        with tempfile.TemporaryDirectory() as temporary:
            await client.get("https://site.example/clip", 100, destination=Path(temporary) / "clip")
        metadata, *media = client.session.get.call_args_list
        self.assertNotIn("timeout", metadata.kwargs)
        for call in media:
            timeout = call.kwargs["timeout"]
            self.assertEqual((timeout.total, timeout.connect, timeout.sock_read), (300, 8, 8))
            self.assertEqual(call.kwargs["proxy"], "http://guarded-proxy")
            self.assertFalse(call.kwargs["allow_redirects"])

    async def test_file_timeout_discards_temporary_download_and_releases_budget(self):
        class Stalled(Response):
            async def iter_chunked(self, size):
                yield b"first"
                await asyncio.Future()

        client = PublicHttp(download_timeout=0.05)
        client.proxy = SimpleNamespace(url="http://guarded-proxy")
        client.session = SimpleNamespace(get=Mock(return_value=Stalled()))
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            budget = DownloadBudget(100)
            with self.assertRaises(MediaError) as caught:
                await client.get("https://site.example/clip", 100, destination=directory / "clip", budget=budget)
            self.assertEqual(caught.exception.code, "network")
            self.assertEqual(budget.remaining, 100)
            self.assertFalse(list(directory.iterdir()))

    async def test_http_redirect_is_blocked_before_request(self):
        client = self.client([Response(status=302, headers={"Location": "http://127.0.0.1/secret"})])
        with self.assertRaises(MediaError):
            await client.get("https://site.example/post", 100)
        self.assertEqual(client.session.get.call_count, 1)

    async def test_resolver_rejects_nonpublication_https_redirect_before_request(self):
        client = self.client([Response(status=302, headers={"Location": "https://site.example/accounts/login/"})])
        with self.assertRaises(MediaError) as caught:
            await client.resolve(
                "https://site.example/share/Fixture",
                lambda url: "/reel/" in url,
                allowed=lambda url: "/share/" in url or "/reel/" in url,
            )
        self.assertEqual(caught.exception.code, "unsafe_url")
        client.session.get.assert_called_once()

    async def test_unknown_content_length_is_still_bounded(self):
        client = self.client([Response(body=b"x" * 101)])
        with self.assertRaisesRegex(MediaError, "большой"):
            await client.get("https://site.example/post", 100)

    async def test_tiktok_can_skip_a_large_rendition_only_before_reading_the_file(self):
        from core.models import Asset
        from services.links import normalize_url
        from services.tiktok import TikTokPhotos

        page = Response(
            body=b'<script id="SIGI_STATE">{"id":"123","video":{"playAddr":'
            b'["https://v.tiktokcdn.com/large","https://v.tiktokcdn.com/small"]}}</script>'
        )
        link = normalize_url("https://www.tiktok.com/@user/video/123")
        large = Response(content_length=5)
        large.iter_chunked = Mock(side_effect=AssertionError("Known oversized file must not be read"))
        for first, second, code, calls in (
            (large, Response(body=b"fits", content_length=4), None, 3),
            (large, large, "file_too_large", 3),
            (large, Response(status=429), "source_rate_limited", 3),
            (Response(body=b"large"), Response(), "file_too_large", 2),
            (Response(status=429), Response(), "source_rate_limited", 2),
        ):
            with self.subTest(code=code, calls=calls), tempfile.TemporaryDirectory() as temporary:
                client = self.client([page, first, second])
                media = SimpleNamespace(
                    probe=AsyncMock(return_value=SimpleNamespace(video_codec="h264")),
                    compatible_video=AsyncMock(return_value=(Asset("video.mp4", "video"), True)),
                )
                settings = SimpleNamespace(max_download_bytes=4, download_timeout=30)
                source = TikTokPhotos(settings, client, media)
                if code:
                    with self.assertRaises(MediaError) as caught:
                        await source.download(link, Path(temporary))
                    self.assertEqual(caught.exception.code, code)
                    media.probe.assert_not_awaited()
                    self.assertFalse(list(Path(temporary).iterdir()))
                else:
                    await source.download(link, Path(temporary))
                    self.assertEqual(media.probe.await_args.args[0].read_bytes(), b"fits")
                    media.compatible_video.assert_awaited_once()
                self.assertEqual(client.session.get.call_count, calls)

    async def test_temporary_source_status_is_retryable(self):
        client = self.client([Response(status=503), Response(status=503)])
        with self.assertRaises(MediaError) as captured:
            await client.get("https://site.example/post", 100)
        self.assertTrue(captured.exception.retryable)

    async def test_cooldown_and_denied_status_are_not_retried_inline(self):
        for status, headers, after, code in (
            (403, {}, None, "source_http"),
            (429, {"Retry-After": "12"}, 12, "source_rate_limited"),
            (503, {"Retry-After": "8"}, 8, "source_http"),
        ):
            with self.subTest(status=status):
                client = self.client([Response(status=status, headers=headers)])
                with self.assertRaises(MediaError) as captured:
                    await client.get("https://site.example/post", 100)
                self.assertEqual(captured.exception.retry_after, after)
                self.assertEqual(captured.exception.code, code)
                client.session.get.assert_called_once()

    async def test_transient_status_can_recover_in_one_bounded_retry(self):
        client = self.client([Response(status=502), Response(body=b"recovered")])
        self.assertEqual((await client.get("https://site.example/post", 100)).body, b"recovered")
        self.assertEqual(client.session.get.call_count, 2)

    async def test_share_redirect_stops_before_downloading_canonical_page(self):
        target = "https://site.example/post"
        client = self.client([Response(status=302, headers={"Location": target})])
        self.assertEqual(await client.resolve("https://site.example/short", lambda url: url == target), target)
        client.session.get.assert_called_once()

    async def test_atomic_file_and_shared_budget_are_restored_after_cancellation(self):
        started = asyncio.Event()

        class InterruptedResponse(Response):
            async def iter_chunked(self, size):
                yield b"first chunk"
                started.set()
                await asyncio.Future()

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            target = directory / "existing"
            target.write_bytes(b"existing contents")
            client = self.client([InterruptedResponse()])
            budget = DownloadBudget(100)
            request = asyncio.create_task(
                client.get("https://site.example/file", 100, destination=target, budget=budget)
            )
            await asyncio.wait_for(started.wait(), 1)
            self.assertLess(budget.remaining, 100)
            request.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await request
            self.assertEqual(budget.remaining, 100)
            self.assertEqual(target.read_bytes(), b"existing contents")
            self.assertEqual(list(directory.iterdir()), [target])

    async def test_shared_budget_bounds_sum_of_otherwise_valid_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            client = self.client([Response(body=b"1234"), Response(body=b"5678")])
            budget = DownloadBudget(7)
            await client.get("https://site.example/one", 100, destination=directory / "one", budget=budget)
            with self.assertRaises(MediaError) as captured:
                await client.get("https://site.example/two", 100, destination=directory / "two", budget=budget)
            self.assertEqual(captured.exception.code, "file_too_large")
            self.assertEqual(budget.remaining, 3)
            self.assertEqual([item.name for item in directory.iterdir()], ["one"])


@unittest.skipUnless(importlib.util.find_spec("curl_cffi"), "curl_cffi media extra is not installed")
class BrowserHttpTests(unittest.IsolatedAsyncioTestCase):
    async def test_browser_metadata_uses_proxy_and_blocks_unsafe_redirect(self):
        response = SimpleNamespace(
            status_code=302, headers={"Location": "http://127.0.0.1/private"}, aclose=AsyncMock()
        )
        session = SimpleNamespace(get=AsyncMock(return_value=response))
        context = AsyncMock()
        context.__aenter__.return_value = session
        client = PublicHttp()
        client.proxy = SimpleNamespace(url="http://guard")
        with patch("curl_cffi.requests.AsyncSession", return_value=context) as factory:
            with self.assertRaises(MediaError):
                await client.get_browser("https://site.example/metadata", 100)
        factory.assert_called_once_with(proxy="http://guard", impersonate="chrome", trust_env=False)
        session.get.assert_awaited_once()
        response.aclose.assert_awaited_once()

    async def test_browser_share_guard_and_body_type(self):
        source = "https://site.example/share/Fixture"
        for status, headers in (
            (302, {"Location": "https://site.example/accounts/login/"}),
            (200, {"Content-Type": "video/mp4"}),
        ):
            response = SimpleNamespace(
                status_code=status,
                headers=headers,
                aiter_content=Mock(side_effect=AssertionError("Must not read the body")),
                aclose=AsyncMock(),
            )
            session = SimpleNamespace(get=AsyncMock(return_value=response))
            context = AsyncMock()
            context.__aenter__.return_value = session
            client = PublicHttp()
            client.proxy = SimpleNamespace(url="http://guard")
            with patch("curl_cffi.requests.AsyncSession", return_value=context):
                options = dict(
                    accept=lambda url: "/reel/" in url, allowed=lambda url: url == source, terminal_html=True
                )
                if status == 302:
                    with self.assertRaises(MediaError) as caught:
                        await client.get_browser(source, 100, **options)
                    self.assertEqual(caught.exception.code, "unsafe_url")
                else:
                    result = await client.get_browser(source, 100, **options)
                    self.assertEqual(result.body, b"")
            session.get.assert_awaited_once()
            response.aclose.assert_awaited_once()

    async def test_browser_stream_is_bounded_and_closed(self):
        async def chunks():
            yield b"x" * 101

        response = SimpleNamespace(status_code=200, headers={}, aiter_content=chunks, aclose=AsyncMock())
        session = SimpleNamespace(get=AsyncMock(return_value=response))
        context = AsyncMock()
        context.__aenter__.return_value = session
        client = PublicHttp()
        client.proxy = SimpleNamespace(url="http://guard")
        with patch("curl_cffi.requests.AsyncSession", return_value=context):
            with self.assertRaises(MediaError):
                await client.get_browser("https://site.example/metadata", 100)
        response.aclose.assert_awaited_once()
