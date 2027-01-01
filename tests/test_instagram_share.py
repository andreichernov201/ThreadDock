import asyncio
import importlib.util
import json
import socket
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from core.errors import MediaError
from services.apify import Apify, PublicItem
from services.http import HttpResult, PublicHttp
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
            "https://www.instagram.com/reel/FixtureCode/?avpt=opaque",
            "https://www.instagram.com/reel/FixtureCode/?bqrl=opaque",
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

    async def test_opaque_redirect_value_is_discarded_before_independent_public_proof(self):
        # Sanitized shape observed from an actual Instagram share redirect.
        redirect = CANONICAL.url + "?avpt=SyntheticOpaque"
        self.http.get_browser.return_value = HttpResult(b"", redirect, "")
        with patch(
            "services.apify.Apify.verify_public",
            new=AsyncMock(return_value=(CANONICAL, (PublicItem("FixtureCode", "Video"),))),
        ) as verify:
            self.assertEqual(await resolve_instagram_share(self.http, self.settings, SHARE), CANONICAL)
            verify.assert_awaited_once_with(CANONICAL)
        options = self.http.get_browser.await_args.kwargs
        self.assertTrue(options["accept"](redirect))
        self.assertTrue(options["allowed"](redirect))
        for target in (
            redirect + "&avpt=duplicate",
            redirect + "&bqrl=mixed",
            redirect + "&img_index=2",
            redirect + "&access_key=private",
            SHARE.url + "?avpt=opaque",
            "https://www.instagram.com/share/reel/FixtureCode/?avpt=opaque",
            "https://www.instagram.com/stories/reel/FixtureCode/?avpt=opaque",
        ):
            self.assertFalse(options["accept"](target))
            self.assertFalse(options["allowed"](target))
        self.assertIsNone(public_permalink(redirect, tracking=True))

    @unittest.skipUnless(importlib.util.find_spec("curl_cffi"), "curl_cffi media extra is not installed")
    async def test_browser_stops_at_opaque_redirect_and_checks_only_clean_permalink(self):
        client = PublicHttp()
        client.proxy = SimpleNamespace(url="http://guard")
        client.resolve = AsyncMock(return_value=SHARE.url)
        response = SimpleNamespace(
            status_code=302,
            headers={"Location": CANONICAL.url + "?avpt=SyntheticOpaque"},
            aclose=AsyncMock(),
            aiter_content=Mock(side_effect=AssertionError("Must not download a body")),
        )
        browser = SimpleNamespace(get=AsyncMock(return_value=response))
        context = AsyncMock()
        context.__aenter__.return_value = browser
        with (
            patch("curl_cffi.requests.AsyncSession", return_value=context),
            patch(
                "services.apify.Apify.verify_public",
                new=AsyncMock(return_value=(CANONICAL, (PublicItem("FixtureCode", "Video"),))),
            ) as verify,
        ):
            self.assertEqual(await resolve_instagram_share(client, self.settings, SHARE), CANONICAL)
        browser.get.assert_awaited_once_with(SHARE.url, timeout=8, allow_redirects=False, stream=True)
        response.aclose.assert_awaited_once()
        verify.assert_awaited_once_with(CANONICAL)

    async def test_opaque_redirect_cannot_use_unverified_target_or_repeat_probe(self):
        self.http.resolve.return_value = CANONICAL.url + "?avpt=SyntheticOpaque"
        with patch(
            "services.apify.Apify.verify_public",
            new=AsyncMock(side_effect=MediaError("unverified", code="apify_public_unverified")),
        ) as verify:
            self.assertEqual(await resolve_instagram_share(self.http, self.settings, SHARE), SHARE)
            verify.assert_awaited_once_with(CANONICAL)
            self.http.get_browser.assert_not_awaited()
        with patch(
            "services.apify.Apify.verify_public",
            new=AsyncMock(side_effect=MediaError("throttled", code="source_rate_limited", retry_after=5)),
        ):
            with self.assertRaises(MediaError):
                await resolve_instagram_share(self.http, self.settings, SHARE)
            self.http.get_browser.assert_not_awaited()

    async def test_terminal_metadata_requires_anonymous_public_embed_proof(self):
        self.http.get_browser.return_value = HttpResult(head(CANONICAL.url, ALIAS), SHARE.url, "text/html")
        with patch(
            "services.apify.Apify.verify_public",
            new=AsyncMock(return_value=(CANONICAL, (PublicItem("FixtureCode", "Video"),))),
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


class PaidShareResolutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = WorkerSettings(apify_enabled=True)
        self.client = PublicHttp()
        self.client.proxy = SimpleNamespace(url="http://guard")
        self.client.get_browser = AsyncMock()
        self.client.resolve = AsyncMock()
        self.provider = Apify(self.client, self.settings)

    @staticmethod
    def response(status, *, content_type="", headers=None, body=b""):
        async def chunks(size):
            yield body

        response = SimpleNamespace(
            status=status,
            content_type=content_type,
            headers=headers or {},
            content_length=len(body),
            content=SimpleNamespace(iter_chunked=chunks),
        )
        context = AsyncMock()
        context.__aenter__.return_value = response
        return context

    def embed(self):
        body = (
            b'"contextJSON":'
            + json.dumps({"gql_data": {"shortcode_media": {"shortcode": "FixtureCode", "is_video": True}}}).encode()
        )
        return self.response(200, content_type="text/html", body=body)

    async def test_plain_200_browser_302_avpt_uses_exact_anonymous_proof(self):
        self.client.session = SimpleNamespace(
            get=Mock(
                side_effect=[
                    self.response(200, content_type="text/html"),
                    self.embed(),
                ]
            )
        )
        redirect = CANONICAL.url + "?avpt=SyntheticOpaque"
        self.client.get_browser.return_value = HttpResult(b"", redirect, "")
        self.assertEqual(await self.provider.resolve_share(SHARE), CANONICAL)
        requests = [item.args[0] for item in self.client.session.get.call_args_list]
        self.assertEqual(requests, [SHARE.url, "https://www.instagram.com/p/FixtureCode/embed/captioned/"])
        self.client.resolve.assert_not_awaited()
        self.client.get_browser.assert_awaited_once()
        self.assertTrue(self.client.get_browser.await_args.kwargs["accept"](redirect))

    async def test_share_tv_resolves_but_cannot_trigger_actor(self):
        short = normalize_url("https://www.instagram.com/share/tv/Synthetic1/")
        tv = normalize_url("https://www.instagram.com/tv/FixtureCode/")
        self.client.session = SimpleNamespace(get=Mock(return_value=self.response(302, headers={"Location": tv.url})))
        self.assertEqual(await self.provider.resolve_share(short), tv)
        self.client.session.get.assert_called_once()
        with self.assertRaises(MediaError) as caught:
            await self.provider.verify_public(tv)
        self.assertEqual(caught.exception.code, "apify_public_unverified")
        self.client.session.get.assert_called_once()
        self.assertIsNone(public_target(tv))

    async def test_clean_story_and_highlight_redirects_remain_native_only(self):
        for path in ("/stories/fixture/123/", "/stories/highlights/456/?story_media_id=123"):
            with self.subTest(path=path):
                direct = normalize_url("https://www.instagram.com" + path)
                separator = "&" if "?" in path else "?"
                self.client.session = SimpleNamespace(
                    get=Mock(return_value=self.response(302, headers={"Location": path + separator + "igsh=fixture"}))
                )
                target = await self.provider.resolve_share(SHARE)
                self.assertEqual(target, direct)
                self.assertEqual(SHARE.short_target(target.url), direct)
                self.assertIsNone(public_target(target))
                with self.assertRaises(MediaError) as caught:
                    await self.provider.verify_public(target)
                self.assertEqual(caught.exception.code, "apify_public_unverified")
                self.client.session.get.assert_called_once()

    async def test_direct_302_keeps_fast_path_and_never_uses_opaque_token(self):
        self.client.session = SimpleNamespace(
            get=Mock(return_value=self.response(302, headers={"Location": CANONICAL.url}))
        )
        self.assertEqual(await self.provider.resolve_share(SHARE), CANONICAL)
        self.client.session.get.assert_called_once()
        self.client.get_browser.assert_not_awaited()
        self.client.resolve.assert_not_awaited()

        self.client.session.get = Mock(
            side_effect=[
                self.response(302, headers={"Location": CANONICAL.url + "?avpt=Opaque"}),
                self.embed(),
            ]
        )
        self.assertEqual(await self.provider.resolve_share(SHARE), CANONICAL)
        requests = [item.args[0] for item in self.client.session.get.call_args_list]
        self.assertEqual(requests, [SHARE.url, "https://www.instagram.com/p/FixtureCode/embed/captioned/"])
        self.client.get_browser.assert_not_awaited()

    def _identity_response(self, body, *, status=200, url=CANONICAL.url, headers=None):
        context = self.response(status, content_type="text/html", body=body, headers=headers)
        context.__aenter__.return_value.url = url
        return context

    async def test_bqrl_redirect_only_proves_clean_exact_identity(self):
        redirect = CANONICAL.url + "?bqrl=SyntheticOpaque"
        self.client.session = SimpleNamespace(
            get=Mock(
                side_effect=[
                    self.response(302, headers={"Location": redirect}),
                    self._identity_response(head(CANONICAL.url)),
                    self.response(200, content_type="text/html", body=b'"contextJSON":null'),
                ]
            )
        )
        canonical = await self.provider.resolve_share(SHARE)
        self.assertEqual(canonical, CANONICAL)
        with self.assertRaises(MediaError) as caught:
            await self.provider.verify_public(canonical)
        self.assertEqual(caught.exception.code, "apify_public_unverified")
        self.assertEqual(
            [item.args[0] for item in self.client.session.get.call_args_list],
            [SHARE.url, CANONICAL.url, "https://www.instagram.com/p/FixtureCode/embed/captioned/"],
        )
        self.client.get_browser.assert_not_awaited()
        # Use the same anonymous client identity as the first-party share GET.
        requests = self.client.session.get.call_args_list
        self.assertEqual(requests[0].kwargs["headers"], requests[1].kwargs["headers"])
        self.assertFalse(requests[1].kwargs["allow_redirects"])

    async def test_bqrl_rejects_mixed_duplicate_unknown_and_non_post_targets(self):
        for target in (
            CANONICAL.url + "?bqrl=one&bqrl=duplicate",
            CANONICAL.url + "?bqrl=one&avpt=mixed",
            CANONICAL.url + "?bqrl=one&img_index=2",
            CANONICAL.url + "?bqrl=one&access_key=hidden",
            SHARE.url + "?bqrl=one",
            "https://www.instagram.com/stories/fixture/123/?bqrl=one",
            "https://www.instagram.com.evil.example/reel/FixtureCode/?bqrl=one",
        ):
            with self.subTest(target=target):
                self.client.session = SimpleNamespace(
                    get=Mock(return_value=self.response(302, headers={"Location": target}))
                )
                with self.assertRaises(MediaError):
                    await self.provider.resolve_share(SHARE)
                self.client.session.get.assert_called_once()
                self.assertIsNone(public_permalink(target, tracking=True))

    async def test_bqrl_rejects_unproven_clean_landing(self):
        redirect = CANONICAL.url + "?bqrl=SyntheticOpaque"
        canonical = head(CANONICAL.url)
        cases = (
            self._identity_response(head(CANONICAL.url, "https://www.instagram.com/reel/Other/")),
            self._identity_response(canonical, url="https://www.instagram.com/reel/Other/"),
            self._identity_response(canonical.replace(b"</head>", b"<title>Log in</title></head>")),
            self._identity_response(canonical + b'{"is_private":true}'),
            self._identity_response(canonical + b'{"is_public":false}'),
            self._identity_response(canonical, status=403),
            self._identity_response(canonical, status=302, headers={"Location": "/accounts/login/"}),
        )
        for response in cases:
            self.client.session = SimpleNamespace(
                get=Mock(side_effect=[self.response(302, headers={"Location": redirect}), response])
            )
            with self.assertRaises(MediaError):
                await self.provider.resolve_share(SHARE)
            self.assertEqual(
                [item.args[0] for item in self.client.session.get.call_args_list], [SHARE.url, CANONICAL.url]
            )
        self.client.session = SimpleNamespace(
            get=Mock(
                side_effect=[
                    self.response(302, headers={"Location": redirect}),
                    self._identity_response(canonical, status=429, headers={"Retry-After": "30"}),
                ]
            )
        )
        with self.assertRaises(MediaError) as caught:
            await self.provider.resolve_share(SHARE)
        self.assertEqual(caught.exception.code, "source_rate_limited")
        self.assertEqual(caught.exception.retry_after, 30)

    async def test_login_private_throttle_selector_and_non_html_never_trigger_browser(self):
        cases = [
            self.response(302, headers={"Location": "/accounts/login/?opaque=1"}),
            self.response(302, headers={"Location": CANONICAL.url + "?access_key=hidden"}),
            self.response(302, headers={"Location": CANONICAL.url + "?img_index=2"}),
            self.response(403),
            self.response(429, headers={"Retry-After": "30"}),
            self.response(200, content_type="video/mp4"),
        ]
        for response in cases:
            self.client.session = SimpleNamespace(get=Mock(return_value=response))
            with self.assertRaises(MediaError):
                await self.provider.resolve_share(SHARE)
            self.client.session.get.assert_called_once()
            self.client.resolve.assert_not_awaited()
            self.client.get_browser.assert_not_awaited()
