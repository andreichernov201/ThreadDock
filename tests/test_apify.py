"""One deliberate comparison, synthetic source/actor/CDN and no external network."""

import asyncio
import json
import os
import shutil
import socket
import subprocess
import unittest
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

from aiogram import Bot, Dispatcher
from aiogram.types import Message, Update

from core.errors import MediaError
from core.instagram_apify import APIFY_BODY_LIMIT, APIFY_REPLY, APIFY_SOCKET
from core.models import CacheScope, Destination
from handlers import chat_tools, commands, links
from services.apify import Apify, first_party_items, parse_entries
from services.apify_gateway import ACTOR, HOST, MAX_CLIENTS, ApifyGateway, actor_response
from services.apify_requests import apify_link
from services.application import Application
from services.cookies import media_permitted
from services.resources import Pressure
from storage.database import Database
from tests.support import DatabaseFixture
from tests.test_handlers import incoming
from worker.server import Server
from worker.settings import WorkerSettings, load_worker

CODE = "CdSynthetic"
POST = f"https://www.instagram.com/p/{CODE}/"
REEL = f"https://www.instagram.com/reel/{CODE}/"
SHARE = "https://www.instagram.com/share/ZZZsynthetic/"
EMBED = POST + "embed/captioned/"
CDN_VIDEO = "https://unit-test.cdninstagram.com/video.mp4?fake-signature=1"
CDN_PHOTO = "https://unit-test.fbcdn.net/sample.jpg"
TOKEN = "fixture_apify_not_a_real_secret"


def embed(media: dict) -> bytes:
    return ('"contextJSON":' + json.dumps({"gql_data": {"shortcode_media": media}})).encode()


def photo_row(code: str, url: str) -> dict:
    return {"type": "Image", "shortCode": code, "displayUrl": url, "url": POST}


def video_row(code: str, url: str) -> dict:
    return {"type": "Video", "shortCode": code, "videoUrl": url, "url": POST, "childPosts": []}


def stream(*items: bytes) -> asyncio.StreamReader:
    result = asyncio.StreamReader()
    for item in items:
        result.feed_data(item)
    result.feed_eof()
    return result


class _Response:
    def __init__(self, status, content_type="", body=b"", headers=None):
        self.status, self.content_type, self.headers = status, content_type, headers or {}
        self.content_length = len(body)
        self.content = SimpleNamespace(iter_chunked=lambda amount: self._chunks(body, amount))

    @staticmethod
    async def _chunks(body, amount):
        for start in range(0, len(body), amount):
            yield body[start : start + amount]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None


class ApifyPolicyTests(DatabaseFixture, unittest.TestCase):
    def test_strips_tracking_and_rejects_non_public_path_types(self):
        self.assertEqual(apify_link(REEL + "?igsh=hidden&access_key=hidden#test").url, REEL)
        self.assertEqual(apify_link(SHARE + "?tracking=hidden").url, SHARE)
        self.assertIsNone(apify_link(SHARE, shares=False))
        for url in (
            "https://instagram.com.evil.example/reel/Code/",
            "https://fake@instagram.com/reel/Code/",
            "https://instagram.com/owner/stories/123/",
            "https://instagram.com/owner/",
            "https://instagram.com/reel/a%0d/",
        ):
            with self.subTest(url=url):
                self.assertIsNone(apify_link(url))

    def test_album_matches_exact_order_and_never_uses_cover_for_video(self):
        expected = (("child1", "Image"), ("child2", "Video"))
        link = apify_link(POST)
        first = photo_row("child1", CDN_PHOTO)
        second = video_row("child2", CDN_VIDEO)
        parent = {"shortCode": CODE, "url": POST, "type": "Sidecar", "childPosts": [first, second]}
        self.assertEqual(
            [url for url, _ in parse_entries(json.dumps([parent]).encode(), link, expected)], [CDN_PHOTO, CDN_VIDEO]
        )
        variants = [
            {**parent, "shortCode": "Wrong"},
            {**parent, "url": POST.replace("instagram.com", "example.com")},
            {**parent, "url": {"href": POST}},
            {**parent, "childPosts": [second, first]},
            {**parent, "childPosts": [first]},
            {**parent, "childPosts": [first, {**second, "displayUrl": CDN_PHOTO, "videoUrl": ""}]},
            {**parent, "childPosts": [first, {**second, "videoUrl": "https://cdninstagram.com.example.org/video.mp4"}]},
            {**parent, "childPosts": [first, {**second, "videoUrl": "https://127.0.0.1/video.mp4"}]},
            {**parent, "isPrivate": True},
            {**parent, "error": "Login required"},
            {**parent, "requires_login": True},
            {**parent, "isPublic": False},
        ]
        for item in variants:
            with self.subTest(item=item), self.assertRaises(MediaError):
                parse_entries(json.dumps([item]).encode(), link, expected)

        duplicate = b'[{"isPrivate":true,"isPrivate":false,' + json.dumps(parent).encode()[1:] + b"]"
        with self.assertRaises(MediaError):
            parse_entries(duplicate, link, expected)

    def test_public_embed_does_not_require_filename_but_rejects_private_or_partial(self):
        media = {"shortcode": CODE, "is_video": True, "owner": {"is_private": False}}
        self.assertEqual(first_party_items(embed(media).decode(), CODE, 10), ((CODE, "Video"),))
        for item in (
            {**media, "is_private": True},
            {**media, "owner": {"is_private": True}},
            {**media, "is_paid": True},
            {**media, "is_embeddable": False},
            {**media, "edge_sidecar_to_children": {"count": 2, "edges": [{"node": media}]}},
        ):
            with self.subTest(item=item), self.assertRaises(MediaError):
                first_party_items(embed(item).decode(), CODE, 10)

    def test_quota_survives_reopen_and_date_rollover(self):
        with patch("storage.database.time.time", return_value=100 * 86400):
            self.assertTrue(self.database.reserve_apify_run(1))
            self.assertFalse(self.database.reserve_apify_run(1))
            other = Database(self.root / self.database_name, self.root)
            self.addCleanup(other.close)
            self.assertFalse(other.reserve_apify_run(1))
        with patch("storage.database.time.time", return_value=101 * 86400):
            self.assertTrue(other.reserve_apify_run(1))
            self.assertFalse(self.database.reserve_apify_run(1))
        with patch("storage.database.time.time", return_value=99 * 86400):
            self.assertFalse(other.reserve_apify_run(20))

    def test_disabled_default_and_recheck_scopes(self):
        settings = replace(
            self.settings,
            media_mode="isolated",
            media_socket=str(self.root / "media.sock"),
            preview_socket=str(self.root / "preview.sock"),
        )
        enabled = replace(settings, apify_allowed_user_ids=frozenset({10}))
        uid = Destination(10, 1, 10)
        key = CacheScope("user", 10, apify=True).media_key("example")
        # The previous release understood only "cookies-v1:<sha256>:".
        legacy_prefix, legacy_profile, _ = key.split(":", 2)
        self.assertEqual(legacy_prefix, "cookies-v1")
        self.assertNotRegex(legacy_profile, r"^[0-9a-f]{64}$")
        self.assertFalse(media_permitted(settings, uid, key))
        self.assertTrue(media_permitted(enabled, uid, key))
        self.assertFalse(media_permitted(enabled, replace(uid, business_id="connection"), key))
        self.assertFalse(media_permitted(enabled, replace(uid, chat_id=-1), key))
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(load_worker(False).apify_enabled)
        with patch.dict(
            os.environ, {"MEDIA_APIFY_SOCKET": str(APIFY_SOCKET), "MEDIA_EGRESS_SOCKET": "/some.sock"}, clear=True
        ):
            self.assertTrue(load_worker(False).apify_enabled)
            with self.assertRaises(ValueError):
                load_worker(True)
        with patch.dict(os.environ, {"APIFY_API_TOKEN_FILE": "/forbidden"}, clear=True), self.assertRaises(ValueError):
            load_worker(False)


class ApifyGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_upstream_http_201_chunked_and_content_length(self):
        base = b"HTTP/1.1 201 Created\r\nContent-Type: application/json\r\n"
        self.assertEqual(await actor_response(stream(base + b"Content-Length: 2\r\n\r\n[]")), (200, 0, b"[]"))
        chunked = b"Transfer-Encoding: chunked\r\n\r\n1\r\n[\r\n1\r\n]\r\n0\r\n\r\n"
        self.assertEqual(await actor_response(stream(base + chunked)), (200, 0, b"[]"))
        for bad in (
            b"Content-Length: 2\r\nTransfer-Encoding: chunked\r\n\r\n[]",
            b"Content-Length: 2\r\nContent-Length: 2\r\n\r\n[]",
            b"Content-Length: " + str(APIFY_BODY_LIMIT + 1).encode() + b"\r\n\r\n[]",
            b"Content-Encoding: gzip\r\nContent-Length: 2\r\n\r\n[]",
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                await actor_response(stream(base + bad))
        self.assertEqual(
            await actor_response(stream(b"HTTP/1.1 302 Found\r\nLocation: https://example.com/\r\n\r\n")), (302, 0, b"")
        )
        self.assertEqual(
            await actor_response(stream(b"HTTP/1.1 429 Rate\r\nRetry-After: 500\r\n\r\n")), (429, 500, b"")
        )

    async def test_gateway_only_sends_one_fixed_authorized_post(self):
        upstream = stream(b"HTTP/1.1 201 Created\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n[]")
        writer = Mock(drain=AsyncMock(), start_tls=AsyncMock())
        gateway = ApifyGateway(TOKEN)
        with patch(
            "services.apify_gateway.SafeProxy.connect_public", new=AsyncMock(return_value=(upstream, writer))
        ) as connect:
            self.assertEqual(await gateway._run_actor(REEL, "reel"), (200, 0, b"[]"))
        connect.assert_awaited_once_with(HOST, 443)
        self.assertEqual(writer.start_tls.await_args.kwargs["server_hostname"], HOST)
        wire = writer.write.call_args.args[0]
        headers, body = wire.split(b"\r\n\r\n", 1)
        self.assertIn(f"Authorization: Bearer {TOKEN}".encode(), headers)
        target = urlsplit(headers.splitlines()[0].split()[1].decode())
        self.assertEqual(target.path, ACTOR)
        params = parse_qs(target.query)
        self.assertEqual(params["maxTotalChargeUsd"], ["0.01"])
        self.assertEqual(params["restartOnError"], ["false"])
        self.assertEqual(params["timeout"], ["20"])
        self.assertNotIn(TOKEN, target.query)
        self.assertEqual(json.loads(body), {"directUrls": [REEL], "resultsType": "reels", "resultsLimit": 1})
        gate_output = Mock(drain=AsyncMock())
        with patch.object(gateway, "_run_actor", new=AsyncMock(return_value=(429, 120, b""))) as actor:
            await gateway.handle(stream(SHARE.encode() + b"\n"), gate_output)
            actor.assert_not_awaited()
            await gateway.handle(stream(REEL.encode() + b"\n"), gate_output)
            await gateway.handle(stream(REEL.encode() + b"\n"), gate_output)
            actor.assert_awaited_once_with(REEL, "reel")

    async def test_relay_caps_accepted_clients(self):
        gateway = ApifyGateway(TOKEN)
        release = asyncio.Event()

        async def hold():
            await release.wait()
            return b""

        with patch.object(gateway, "_run_actor", new=AsyncMock()) as actor:
            clients = [
                asyncio.create_task(gateway.handle(SimpleNamespace(readline=hold), Mock())) for _ in range(MAX_CLIENTS)
            ]
            try:
                await asyncio.sleep(0)
                output = Mock()
                await gateway.handle(stream(REEL.encode() + b"\n"), output)
                output.close.assert_called_once()
                actor.assert_not_awaited()
            finally:
                release.set()
                await asyncio.gather(*clients)

    async def test_disconnect_keeps_single_active_run(self):
        gateway = ApifyGateway(TOKEN)
        started, release = asyncio.Event(), asyncio.Event()

        async def hold(*_):
            started.set()
            await release.wait()
            return 502, 0, b""

        with (
            patch.object(gateway, "_run_actor", new=AsyncMock(side_effect=hold)) as actor,
            patch("services.apify_gateway.monotonic", new=Mock(return_value=100)) as clock,
        ):
            first = asyncio.create_task(gateway.handle(stream(REEL.encode() + b"\n"), Mock(drain=AsyncMock())))
            try:
                await started.wait()
                first.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await first
                clock.return_value = 110
                output = Mock(drain=AsyncMock())
                await gateway.handle(stream(REEL.encode() + b"\n"), output)
                self.assertEqual(APIFY_REPLY.unpack(output.write.call_args.args[0]), (503, 0, 0))
            finally:
                release.set()
                await gateway._active
            clock.return_value = 115
            await gateway.handle(stream(REEL.encode() + b"\n"), Mock(drain=AsyncMock()))
            actor.assert_awaited_once()

    async def test_actor_deadline_closes_trickling_response(self):
        upstream = asyncio.StreamReader()
        upstream.feed_data(b"HTTP/1.1 201 Created\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n[")
        writer = Mock(drain=AsyncMock(), start_tls=AsyncMock())
        gateway = ApifyGateway(TOKEN)
        with (
            patch("services.apify_gateway.APIFY_HTTP_SECONDS", 0.01),
            patch(
                "services.apify_gateway.SafeProxy.connect_public",
                new=AsyncMock(return_value=(upstream, writer)),
            ),
        ):
            self.assertEqual(await asyncio.wait_for(gateway._run_actor(REEL, "reel"), timeout=0.25), (502, 0, b""))
        writer.close.assert_called_once()


@unittest.skipUnless(os.name == "posix", "Unix transports")
class ApifyFlowTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.upstream = AsyncMock()
        self.gateway = ApifyGateway(TOKEN)
        self.enterContext(patch.object(self.gateway, "_run_actor", self.upstream))
        self.server = Server(WorkerSettings(apify_enabled=True, threads=1))
        self.path = self.root / "media.sock"
        self.tasks = []
        self.addAsyncCleanup(self._close)
        self.enterContext(patch("services.resources.sample", return_value=Pressure(free=256 * 1024**2)))
        self.enterContext(
            patch.object(asyncio.get_running_loop(), "create_unix_connection", side_effect=self._socket_pair)
        )
        self.responses = {}
        self.http = SimpleNamespace(
            proxy=SimpleNamespace(url="fixture-proxy"),
            file_timeout=9,
            session=SimpleNamespace(get=self._get),
        )
        self.enterContext(patch("worker.server.PublicHttp.__aenter__", new=AsyncMock(return_value=self.http)))
        self.enterContext(patch("worker.server.PublicHttp.__aexit__", new=AsyncMock(return_value=None)))
        self.settings = replace(
            self.settings,
            media_mode="isolated",
            media_socket=str(self.path),
            preview_socket=str(self.root / "preview.sock"),
            apify_allowed_user_ids=frozenset({20}),
            apify_daily_runs=1,
            chat_tools_enabled=True,
            chat_tools_owner_ids=frozenset({20}),
        )
        self.bot = Bot(self.settings.token)
        self.addAsyncCleanup(self.bot.session.close)
        self.send_video = self.enterContext(
            patch.object(
                self.bot,
                "send_video",
                new=AsyncMock(
                    return_value=SimpleNamespace(message_id=55, video=SimpleNamespace(file_id="fixture-video"))
                ),
            )
        )
        self.send_message = self.enterContext(patch.object(self.bot, "send_message", new=AsyncMock()))
        self.answer = self.enterContext(patch.object(Message, "answer", new=AsyncMock()))
        self.app = Application(self.settings, self.database, self.bot, None)
        self.addAsyncCleanup(self.app.chat_tools.close)
        self.dispatcher = Dispatcher(app=self.app)
        self.dispatcher.include_routers(deepcopy(commands.router), deepcopy(chat_tools.router), deepcopy(links.router))

    async def _close(self):
        await self.server.shutdown()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def _socket_pair(self, factory, path, *args, **kwargs):
        handler = {str(self.path): self.server.handle, str(APIFY_SOCKET): self.gateway.handle}[path]
        client, peer = socket.socketpair()
        reader, writer = await asyncio.open_connection(sock=peer)
        self.tasks.append(asyncio.create_task(handler(reader, writer)))
        return await asyncio.get_running_loop().create_connection(factory, sock=client)

    def _get(self, url, **options):
        self.calls.append((url, options))
        return self.responses[url]

    async def submit(self, text, *, sender=20, chat_id=20, message_id=1, **overrides):
        message = incoming(text, sender=sender, chat_id=chat_id).model_copy(
            update={"message_id": message_id, **overrides}
        )
        await self.dispatcher.feed_update(self.bot, Update(update_id=message_id, message=message))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg is not installed")
    async def test_share_delivers_real_video_and_cache_without_repeating_actor(self):
        out = self.root / "media.mp4"
        await asyncio.to_thread(
            subprocess.run,
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=s=64x64:d=0.5",
                "-c:v",
                "libx264",
                "-threads",
                "1",
                str(out),
            ],
            check=True,
            timeout=10,
            capture_output=True,
        )
        self.responses = {
            SHARE: _Response(302, headers={"Location": REEL + "?tracking=discard"}),
            EMBED: _Response(200, "text/html", embed({"shortcode": CODE, "is_video": True})),
            CDN_VIDEO: _Response(200, "video/mp4", out.read_bytes()),
        }
        self.upstream.return_value = (200, 0, json.dumps([video_row(CODE, CDN_VIDEO)]).encode())
        await self.submit(f"/apify public {SHARE}?igsh=private-marker")
        job = self.database.claim()
        self.assertEqual(job.url, SHARE)
        self.assertTrue(job.cache_scope.apify)
        await self.app.queue._process(job)
        self.assertEqual(self.database.get_job(job.id)["status"], "done")
        self.send_video.assert_awaited_once()
        self.upstream.assert_awaited_once_with(REEL, "reel")
        self.assertEqual([url for url, _ in self.calls], [SHARE, EMBED, CDN_VIDEO])
        for _, options in self.calls:
            self.assertFalse(options["allow_redirects"])
            self.assertNotIn("Authorization", options["headers"])
            self.assertNotIn("Cookie", options["headers"])
        await self.submit(f"/apify public {SHARE}", message_id=2)
        same = self.database.claim()
        await self.app.queue._process(same)
        self.assertEqual(self.database.get_job(same.id)["status"], "done")
        self.upstream.assert_awaited_once()
        self.assertNotEqual(job.cache_key, CacheScope.user(20).key(apify_link(SHARE).cache_key))

    async def test_chat_tools_and_apify_use_separate_routes(self):
        from datetime import datetime, timedelta

        await self.submit(".random 7 7", date=datetime.now().astimezone() + timedelta(seconds=1))
        async with asyncio.timeout(2):
            while not self.send_message.await_count:
                await asyncio.sleep(0.01)
        self.assertEqual(self.send_message.await_args.kwargs["text"], "7")
        self.assertIsNone(self.database.claim())
        await self.submit(f"/apify public {REEL}", message_id=2)
        pilot = self.database.claim()
        self.assertTrue(pilot.cache_scope.apify)
        self.database.status(pilot.id, "cancelled")
        await self.submit(REEL, message_id=3)
        self.assertFalse(self.database.claim().cache_scope.apify)
        self.upstream.assert_not_awaited()

    async def test_default_off_consent_owner_and_revocation(self):
        await self.submit(f"/apify {REEL}")
        self.assertIn("Apify", self.answer.await_args.args[0])
        self.assertIsNone(self.database.claim())
        await self.submit(f"/apify public {REEL}", sender=30, chat_id=30, message_id=2)
        await self.submit(f"/apify public {REEL}", chat_id=-10, message_id=3)
        await self.submit(f"/apify public {REEL}", message_id=4, has_protected_content=True)
        self.assertIsNone(self.database.claim())
        await self.submit(f"/apify public {REEL}", message_id=5)
        job = self.database.claim()
        self.app.queue.settings = replace(self.settings, apify_allowed_user_ids=frozenset())
        await self.app.queue._process(job)
        self.assertEqual(self.database.get_job(job.id)["status"], "cancelled")
        self.upstream.assert_not_awaited()
        self.assertEqual(self.calls, [])

    async def test_login_redirect_stops_before_actor_and_no_repeat_after_restart(self):
        self.responses[SHARE] = _Response(302, headers={"Location": "/accounts/login/?opaque=1"})
        await self.submit(f"/apify public {SHARE}")
        job = self.database.claim()
        await self.app.queue._process(job)
        self.assertEqual(self.database.get_job(job.id)["error_code"], "apify_public_unverified")
        self.upstream.assert_not_awaited()
        self.database.status(job.id, "queued")
        retried = self.database.claim()
        await self.app.queue._process(retried)
        self.assertEqual(self.database.get_job(retried.id)["error_code"], "apify_uncertain")
        self.assertEqual([url for url, _ in self.calls], [SHARE])

    async def test_first_party_rate_limit_stays_terminal_and_does_not_send_actor(self):
        self.responses[EMBED] = _Response(429, headers={"Retry-After": "120"})
        await self.submit(f"/apify public {REEL}")
        job = self.database.claim()
        await self.app.queue._process(job)
        row = self.database.get_job(job.id)
        self.assertEqual((row["status"], row["error_code"], row["retryable"]), ("failed", "source_rate_limited", 0))
        self.assertIsNone(self.database.claim())
        self.upstream.assert_not_awaited()
        self.assertEqual([url for url, _ in self.calls], [EMBED])

    async def test_ordinary_link_never_selects_apify(self):
        await self.submit(REEL)
        job = self.database.claim()
        self.assertFalse(job.cache_scope.apify)
        with patch("worker.server.LocalMedia.prepare", new=AsyncMock(side_effect=MediaError("fixture"))) as normal:
            await self.app.queue._process(job)
        normal.assert_awaited_once()
        self.upstream.assert_not_awaited()

    async def test_meta_cdn_rate_limit_is_not_an_apify_error(self):
        self.responses[CDN_VIDEO] = _Response(429, headers={"Retry-After": "120"})
        with self.assertRaises(MediaError) as caught:
            await Apify(self.http, self.settings).download(
                CDN_VIDEO, 1000, destination=self.root / "bad.mp4", budget=SimpleNamespace(remaining=1000)
            )
        error = caught.exception
        self.assertEqual((error.code, error.retryable, error.retry_after), ("source_rate_limited", False, 120))
        self.assertFalse((self.root / "bad.mp4").exists())
        self.assertEqual([url for url, _ in self.calls], [CDN_VIDEO])

    async def test_unexpected_content_and_actor_billing_failure_are_terminal(self):
        self.responses[EMBED] = _Response(200, "text/html", embed({"shortcode": CODE, "is_video": True}))
        self.upstream.return_value = (402, 0, b"")
        await self.submit(f"/apify public {REEL}")
        job = self.database.claim()
        await self.app.queue._process(job)
        self.assertEqual(self.database.get_job(job.id)["error_code"], "apify_budget")
        self.assertIsNone(self.database.claim())
        self.upstream.assert_awaited_once()
        self.send_video.assert_not_awaited()
        self.responses[CDN_VIDEO] = _Response(302, headers={"Location": "https://127.0.0.1/"})
        with self.assertRaises(MediaError):
            await Apify(self.http, self.settings).download(
                CDN_VIDEO, 1000, destination=self.root / "bad.mp4", budget=SimpleNamespace(remaining=1000)
            )
        self.assertFalse((self.root / "bad.mp4").exists())
        self.assertEqual(self.calls[-1][0], CDN_VIDEO)
