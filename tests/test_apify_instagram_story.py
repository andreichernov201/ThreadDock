"""Exact Story Actor contract and route admission; no live media or paid tests."""

import json
import time
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from core.apify_instagram_story import parse_story_direct, verify_story_status
from core.apify_provider import actor_input, actor_spec, provider_request
from core.errors import MediaError
from core.instagram_apify import APIFY_REPLY, APIFY_STORY_UNAVAILABLE, LIMITS
from core.models import RenderOptions
from services.apify import Apify
from services.apify_fallback import accepts_fallback, can_fallback, fallback_request
from services.apify_gateway import ApifyGateway
from services.apify_video import verify_candidate
from services.links import normalize_url
from services.pipeline import MediaPipeline
from tests.support import DatabaseFixture
from tests.test_apify_artifact import TOKEN, FakeWriter, stream
from tests.test_apify_provider_gateway import DATASET, STORE, result, run_payload

CANONICAL = "https://www.instagram.com/stories/fixture/1234567890123456789/"
ID = "1234567890123456789"
OWNER_ID = "8877665544"
IMAGE = "https://fixture.cdninstagram.com/example.jpg?signature=test"
VIDEO = "https://fixture.cdninstagram.com/example.mp4?signature=test"


def stamp(seconds):
    return datetime.fromtimestamp(seconds, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def row(*, now=None, **changes):
    now = time.time() if now is None else now
    return {
        "id": ID + "_" + OWNER_ID,
        "url": CANONICAL,
        "type": "story",
        "mediaType": "video",
        "username": "fixture",
        "userId": OWNER_ID,
        "input": "fixture",
        "takenAt": stamp(now - 3600),
        "expiringAt": stamp(now + 23 * 3600),
        "scrapedAt": stamp(now - 1),
        "imageUrl": IMAGE,
        "videoUrl": VIDEO,
        "thumbnailUrl": IMAGE,
        "videoDuration": 12,
        "downloadUrl": None,
        "highlightId": None,
        **changes,
    }


def body(data):
    return json.dumps(data).encode()


def status(**changes):
    return body(
        [{"input": CANONICAL, "status": "ok", "itemsSaved": 1, "type": "story", "username": "fixture", **changes}]
    )


class StoryContractTests(unittest.TestCase):
    def test_exact_input_no_account_or_archive(self):
        link = normalize_url(CANONICAL + "?utm_source=ignored")
        route = fallback_request(link)
        self.assertEqual((route.provider, route.publication_id), ("instagramstory", ID))
        self.assertTrue(accepts_fallback(link.url))
        self.assertEqual(actor_spec(route.provider).actor_id, "JKVy5Y2JdZp3cJx9V")
        self.assertEqual(actor_spec(route.provider).build, "1.0.11")
        self.assertEqual(
            actor_input(route),
            {
                "startUrls": [{"url": CANONICAL}],
                "usernames": [],
                "highlightIds": [],
                "contentType": "stories",
                "maxItems": 1,
                "downloadMedia": False,
                "debugMode": False,
            },
        )
        for raw in (
            "https://www.instagram.com/fixture/",
            "https://www.instagram.com/stories/fixture/",
            "https://www.instagram.com/stories/highlights/1234567890123456789/",
            "https://www.instagram.com/reel/Example/",
            "https://www.instagram.com/share/Synthetic/",
        ):
            self.assertIsNone(provider_request("instagramstory", raw))
            self.assertIsNone(fallback_request(normalize_url(raw)))
        self.assertFalse(can_fallback(MediaError("auth", code="authentication")))

    def test_one_exact_active_media_not_thumbnail(self):
        now = time.time()
        video = parse_story_direct(body([row(now=now)]), CANONICAL, now=now)
        self.assertEqual((video.publication_id, video.items[0].kind, video.items[0].url), (ID, "video", VIDEO))
        photo = parse_story_direct(body([row(now=now, mediaType="image", videoUrl=None)]), CANONICAL, now=now)
        self.assertEqual((photo.items[0].kind, photo.items[0].url), ("photo", IMAGE))
        for changes in (
            {"id": "456_8877665544"},
            {"username": "other"},
            {"userId": "123"},
            {"url": CANONICAL.replace("fixture", "other")},
            {"input": None},
            {"type": "highlight"},
            {"highlightId": "456"},
            {"isPrivate": True},
            {"isCloseFriends": True},
            {"viewer_can_see": False},
            {"requiresLogin": True},
            {"isExpired": True},
            {"expiringAt": stamp(now - 1)},
            {"takenAt": stamp(now + 3600)},
            {"takenAt": stamp(now - 26 * 3600)},
            {"scrapedAt": stamp(now - 3600)},
            {"downloadUrl": "https://example.test/record.mp4"},
            {"videoUrl": None},
            {"videoUrl": "https://cdninstagram.com.example.test/a.mp4"},
            {"videoUrl": "https://127.0.0.1/a.mp4"},
            {"mediaType": "image"},
            {"mediaType": "audio"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                parse_story_direct(body([row(now=now, **changes)]), CANONICAL, now=now)
        for payload in (body([]), body([row(), row()])):
            with self.assertRaises(ValueError):
                parse_story_direct(payload, CANONICAL, now=now)

    def test_status_must_affirm_exact_input_and_one_item(self):
        verify_story_status(status(), CANONICAL)
        for changes in (
            {"status": "private"},
            {"status": "expired"},
            {"status": "not_found"},
            {"status": "partial"},
            {"itemsSaved": 0},
            {"itemsSaved": 2},
            {"itemsSaved": True},
            {"type": "highlight"},
            {"username": "other"},
            {"viewer_can_see": False},
            {"input": "https://www.instagram.com/fixture/"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                verify_story_status(status(**changes), CANONICAL)


class StoryPreflightTests(unittest.IsolatedAsyncioTestCase):
    async def verify(
        self,
        code=200,
        payload=b"<html><head><title>Instagram</title><meta property='og:type' content='profile'></head></html>",
        url=CANONICAL,
        content_type="text/html",
    ):
        async def chunks(size):
            yield payload

        response = SimpleNamespace(
            status=code, url=url, content_type=content_type, headers={}, content=SimpleNamespace(iter_chunked=chunks)
        )
        context = AsyncMock()
        context.__aenter__.return_value = response
        http = SimpleNamespace(
            session=SimpleNamespace(get=Mock(return_value=context)), proxy=SimpleNamespace(url="http://guard")
        )
        await verify_candidate(http, fallback_request(normalize_url(CANONICAL)))
        self.assertFalse(http.session.get.call_args.kwargs["allow_redirects"])

    async def test_neutral_shell_may_use_public_actor_not_an_access_grant(self):
        await self.verify()
        await self.verify(
            payload=b'<title>Instagram</title><script>{"recommendations":[{"is_public":false,"id":"999","username":"other"}]}</script>'
        )

    async def test_explicit_refusal_or_redirect_never_admitted(self):
        for code, payload, url in (
            (401, b"", CANONICAL),
            (403, b"", CANONICAL),
            (429, b"", CANONICAL),
            (302, b"", CANONICAL),
            (404, b"", CANONICAL),
            (200, b"<title>Login</title>", CANONICAL),
            (200, b'<script>{"is_private": true}</script>', CANONICAL),
            (200, b'<script>{"is_close_friends":true}</script>', CANONICAL),
            (200, b'<script>{"is_public":false}</script>', CANONICAL),
            (200, b'<script>{"viewer_can_see":false,"id":"1234567890123456789"}</script>', CANONICAL),
            (200, b'<script>{"isProtected":true,"id":"1234567890123456789"}</script>', CANONICAL),
            (200, b'<script>{"isPaywalled":true,"story_id":"1234567890123456789"}</script>', CANONICAL),
            (200, b"<title>Story expired</title>", CANONICAL),
            (200, b"<title>Instagram</title>", "https://www.instagram.com/accounts/login/"),
        ):
            with self.subTest(code=code, payload=payload), self.assertRaises(MediaError):
                await self.verify(code, payload, url)


class StoryPipelineTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.pipeline = MediaPipeline(self.settings, self.database, None)
        self.directory = self.root / "story"
        self.directory.mkdir()
        now = int(time.time())
        self.billing = (now - 100, now + 24 * 3600, 500, 0, now)

    async def test_story_priority_reserves_exact_id_once_and_returns_assets(self):
        bundle = self.bundle()

        async def prepare(link, directory, **kwargs):
            self.assertEqual(kwargs["provider"], "instagramstory")
            kwargs["reserve"](ID, *self.billing)
            return bundle

        execute = SimpleNamespace(prepare=AsyncMock(side_effect=prepare))
        out = await self.pipeline._public_with_fallback(
            execute, normalize_url(CANONICAL), self.directory, RenderOptions(), False, True
        )
        self.assertEqual(out.source_url, CANONICAL)
        execute.prepare.assert_awaited_once()
        route = fallback_request(normalize_url(CANONICAL))
        self.assertFalse(
            self.database.reserve_apify_run(
                billing=self.billing[:3],
                code=ID,
                measurement=self.billing[3:],
                provider=route.provider,
                max_charge_microusd=route.max_charge_microusd,
            )
        )

    async def test_provider_miss_falls_back_to_native_but_never_retries_refusal(self):
        bundle = self.bundle()
        link = normalize_url(CANONICAL)
        executor = SimpleNamespace(prepare=AsyncMock(side_effect=[MediaError("budget", code="apify_budget"), bundle]))
        self.assertIs(
            await self.pipeline._public_with_fallback(executor, link, self.directory, RenderOptions(), False, True),
            bundle,
        )
        self.assertNotIn("provider", executor.prepare.await_args.kwargs)
        for code in ("source_http", "apify_story_unavailable"):
            executor.prepare = AsyncMock(side_effect=MediaError("denied", code=code))
            with self.assertRaises(MediaError):
                await self.pipeline._public_with_fallback(executor, link, self.directory, RenderOptions(), False, True)
            executor.prepare.assert_awaited_once()


class StoryGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_gateway_verified_refusal_is_terminal(self):
        for response, code in (
            (403, "apify_unavailable"),
            (APIFY_STORY_UNAVAILABLE, "apify_story_unavailable"),
        ):
            with self.subTest(response=response):
                with (
                    patch(
                        "services.apify.asyncio.open_unix_connection",
                        new=AsyncMock(return_value=(stream(APIFY_REPLY.pack(response, 0, 0)), FakeWriter())),
                        create=True,
                    ),
                    self.assertRaises(MediaError) as caught,
                ):
                    await Apify.exchange("RUN instagramstory " + CANONICAL)
                self.assertEqual(caught.exception.code, code)

    async def test_exact_receipt_and_status_from_own_run(self):
        for state, dataset, expected in (
            (status(), [row()], 200),
            (status(status="private"), [], APIFY_STORY_UNAVAILABLE),
            (status(), [row(isPrivate=True)], APIFY_STORY_UNAVAILABLE),
            (status(viewer_can_see=False), [row()], APIFY_STORY_UNAVAILABLE),
            (status(), [row(id="999_8877665544")], 422),
        ):
            gateway = ApifyGateway(TOKEN)
            now = int(time.time())
            gateway._checked = (time.monotonic(), LIMITS.pack(now - 10, now + 600, 500))
            calls = []

            async def upstream(target, input_body):
                calls.append(target)
                if target.startswith("POST "):
                    self.assertEqual(json.loads(input_body), actor_input(provider_request("instagramstory", CANONICAL)))
                    self.assertIn("build=1.0.11", target)
                    return 200, 0, run_payload("instagramstory", STORE)
                if target.startswith(f"GET /v2/datasets/{DATASET}/items?"):
                    return 200, 0, body(dataset)
                if target == f"GET /v2/key-value-stores/{STORE}/records/INPUT_STATUS":
                    return 200, 0, state
                self.fail("unexpected provider target")

            output = FakeWriter()
            with patch.object(gateway, "_http", new=AsyncMock(side_effect=upstream)):
                await gateway.handle(stream(f"RUN instagramstory {CANONICAL}\n".encode()), output)
            code, _, payload = result(output)
            self.assertEqual(code, expected)
            self.assertEqual(sum(call.startswith("POST ") for call in calls), 1)
            if code == 200:
                self.assertEqual(payload["publication_id"], ID)
                self.assertEqual(payload["entries"][0][0], VIDEO)
                self.assertNotIn(STORE.encode(), output.data)
