import asyncio
import json
import socket
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.errors import MediaError
from services.http import HttpResult
from services.instagram_share import metadata_permalink, public_permalink, resolve_instagram_share
from services.links import normalize_url
from services.render_nodes import HEADER, RenderNodes, public_target
from worker.settings import WorkerSettings

SHARE = normalize_url("https://www.instagram.com/share/Synthetic1/")
CANONICAL = normalize_url("https://www.instagram.com/reel/FixtureCode/")
ALIAS = "https://m.instagram.com/example/reels/FixtureCode/?igsh=tracking&utm_source=test"


def head(canonical, og=None):
    return (
        '<html><head><link rel="canonical" href="' + canonical + '">'
        '<meta property="og:url" content="' + (og or canonical) + '"></head><body></body></html>'
    ).encode()


class SharePermalinkTests(unittest.TestCase):
    def test_exact_public_aliases_and_query_boundaries(self):
        self.assertEqual(public_permalink(ALIAS, tracking=True), CANONICAL)
        self.assertIsNone(public_permalink(ALIAS))
        for url in (
            SHARE.url,
            "https://www.instagram.com/accounts/login/",
            "https://www.instagram.com/stories/reel/FixtureCode/",
            "https://www.instagram.com/share/p/FixtureCode/",
            "https://www.instagram.com/share/reel/FixtureCode/",
            "https://www.instagram.com/share/reels/FixtureCode/",
            "https://www.instagram.com/challenge/p/FixtureCode/",
            "https://www.instagram.com/reel/FixtureCode/?access_key=hidden",
            "https://www.instagram.com/reel/FixtureCode/?img_index=2",
            "https://www.instagram.com.evil.example/reel/FixtureCode/",
            "https://a@www.instagram.com/reel/FixtureCode/",
            "http://www.instagram.com/reel/FixtureCode/",
            "https://www.instagram.com:443/reel/FixtureCode/",
        ):
            with self.subTest(url=url):
                self.assertIsNone(public_permalink(url, tracking=True))

    def test_html_requires_unique_matching_page_level_identity(self):
        self.assertEqual(metadata_permalink(head(CANONICAL.url, ALIAS)), CANONICAL)
        for content in (
            head(CANONICAL.url, "https://www.instagram.com/reel/Other/"),
            head(CANONICAL.url).replace(
                b"</head>", b'<link rel="canonical" href="https://www.instagram.com/reel/Other/"></head>'
            ),
            head(CANONICAL.url).replace(b"</head>", b""),
            b'<html><head></head><body><link rel="canonical" href="https://www.instagram.com/reel/FixtureCode/"><meta property="og:url" content="https://www.instagram.com/reel/FixtureCode/">',
        ):
            self.assertIsNone(metadata_permalink(content))


class ShareResolutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.http = SimpleNamespace(resolve=AsyncMock(return_value=SHARE.url), get_browser=AsyncMock())
        self.settings = WorkerSettings()

    async def test_first_party_redirect_canonicalized_without_duplicate_fetch(self):
        self.http.resolve.return_value = ALIAS
        self.assertEqual(await resolve_instagram_share(self.http, self.settings, SHARE), CANONICAL)
        self.http.get_browser.assert_not_awaited()
        allowed = self.http.resolve.await_args.kwargs["allowed"]
        accept = self.http.resolve.await_args.args[1]
        self.assertTrue(allowed(SHARE.url))
        self.assertTrue(accept(ALIAS))
        for url in (
            "https://www.instagram.com/share/different/",
            "https://www.instagram.com/accounts/login/",
            "https://evil.example/",
            "https://www.instagram.com/p/FixtureCode/?access_key=secret",
        ):
            self.assertFalse(allowed(url))

    async def test_browser_redirect_fallback_preserves_public_canonical_only(self):
        self.http.get_browser.return_value = HttpResult(b"", ALIAS, "")
        self.assertEqual(await resolve_instagram_share(self.http, self.settings, SHARE), CANONICAL)
        self.http.get_browser.assert_awaited_once()
        self.assertTrue(self.http.get_browser.await_args.kwargs["allowed"](ALIAS))

    async def test_terminal_metadata_requires_anonymous_public_embed_proof(self):
        self.http.get_browser.return_value = HttpResult(head(CANONICAL.url, ALIAS), SHARE.url, "text/html")
        with patch(
            "services.apify.Apify.verify_public", new=AsyncMock(return_value=(CANONICAL, (("FixtureCode", "Video"),)))
        ) as verify:
            self.assertEqual(await resolve_instagram_share(self.http, self.settings, SHARE), CANONICAL)
            verify.assert_awaited_once_with(CANONICAL)
        with patch(
            "services.apify.Apify.verify_public",
            new=AsyncMock(side_effect=MediaError("unverified", code="apify_public_unverified")),
        ):
            self.assertEqual(await resolve_instagram_share(self.http, self.settings, SHARE), SHARE)
        self.http.get_browser.return_value = HttpResult(
            head(CANONICAL.url, "https://www.instagram.com/reel/Other/"), SHARE.url, "text/html"
        )
        with patch("services.apify.Apify.verify_public", new=AsyncMock()) as verify:
            self.assertEqual(await resolve_instagram_share(self.http, self.settings, SHARE), SHARE)
            verify.assert_not_awaited()

    async def test_no_retry_after_rate_limit_or_auth_denial(self):
        self.http.resolve.side_effect = MediaError("throttled", code="source_rate_limited", retry_after=5)
        with self.assertRaises(MediaError):
            await resolve_instagram_share(self.http, self.settings, SHARE)
        self.http.get_browser.assert_not_awaited()
        self.http.resolve.side_effect = MediaError("denied", code="source_http")
        self.assertEqual(await resolve_instagram_share(self.http, self.settings, SHARE), SHARE)
        self.http.get_browser.assert_not_awaited()

    async def test_unresolved_or_oversized_metadata_keeps_original_local_fallback(self):
        self.http.get_browser.side_effect = MediaError("metadata too large", code="file_too_large")
        self.assertEqual(await resolve_instagram_share(self.http, self.settings, SHARE), SHARE)
        selector = normalize_url(SHARE.url + "?img_index=2")
        self.http.resolve.reset_mock()
        self.assertEqual(await resolve_instagram_share(self.http, self.settings, selector), selector)
        self.http.resolve.assert_not_awaited()

    async def test_node_receives_only_canonical_link_not_alias_or_raw_share(self):
        alias = normalize_url("https://m.instagram.com/example/reels/FixtureCode/")
        self.assertEqual(public_target(alias), CANONICAL.url)
        self.assertIsNone(public_target(SHARE))
        with tempfile.TemporaryDirectory() as work:
            pool = RenderNodes(1000)
            a, b = socket.socketpair()
            reader, writer = await asyncio.open_connection(sock=a)
            pool.accept(reader, writer)
            peer, end = await asyncio.open_connection(sock=b)
            params = {"url": alias.url, "photo_seconds": 3, "live_limit": 0, "prefer_tiktok_page": False}
            job = asyncio.create_task(pool.fetch(alias, Path(work), WorkerSettings(), params))
            try:
                magic, size, *_ = HEADER.unpack(await asyncio.wait_for(peer.readexactly(HEADER.size), 2))
                self.assertEqual(magic, b"TDF1")
                end.write(b"P")
                payload = json.loads(await asyncio.wait_for(peer.readexactly(size), 2))
                self.assertEqual(payload["params"]["url"], CANONICAL.url)
                end.close()
                self.assertIsNone(await asyncio.wait_for(job, 2))
            finally:
                end.close()
                pool.close()
                if not job.done():
                    job.cancel()
