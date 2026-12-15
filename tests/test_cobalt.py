"""Public Instagram fixtures; no real Telegram, Cobalt credentials or Instagram requests."""

import asyncio
import json
import os
import shutil
import socket
import subprocess
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp import web

from core.errors import MediaError
from core.models import Asset, CacheScope, MediaBundle, RenderOptions
from handlers.links import handle_links
from services.application import Application
from services.cobalt import JSON_BYTES, Cobalt, parse_entries, public_post
from services.cobalt_wire import COBALT_ORIGIN, COBALT_SOCKET, post_body, relay_request
from services.egress import CobaltGateway
from services.http import DownloadBudget, PublicHttp
from services.links import normalize_url
from services.pipeline import LocalMedia
from services.resources import Pressure
from tests.support import DatabaseFixture
from tests.test_handlers import incoming
from worker.server import Server
from worker.settings import WorkerSettings, load_worker

POST = "https://www.instagram.com/reel/FixtureReel/"
URL = POST + "?share_secret=discard-me"


def tunnel(marker="a"):
    return COBALT_ORIGIN + f"/tunnel?id={marker * 21}&exp=1900000000000&sig={'b' * 43}&sec={'c' * 43}&iv={'d' * 22}"


class CobaltPolicyTests(unittest.TestCase):
    def test_only_canonical_post_or_reel_without_sharing_tokens(self):
        self.assertEqual(public_post(normalize_url(URL)), POST)
        self.assertEqual(
            public_post(normalize_url("https://m.instagram.com/p/Test_photo?sig=discard-me#fragment")),
            "https://www.instagram.com/p/Test_photo/",
        )
        for url in (
            "https://www.instagram.com/stories/reel/123/",
            "https://www.instagram.com/share/reel/FixtureReel/",
            "https://www.instagram.com/tv/FixtureReel/",
            "https://www.tiktok.com/@fixture/video/123",
        ):
            self.assertIsNone(public_post(normalize_url(url)))

    def test_relay_only_forwards_fixed_http_and_known_instagram_fields(self):
        body = json.dumps(post_body(POST)).encode()
        header = (
            b"POST / HTTP/1.1\r\nHost: arbitrary.example\r\nAuthorization: secret\r\nCookie: session=secret\r\n"
            b"X-Forwarded-For: 192.0.2.1\r\n" + f"Content-Length: {len(body)}\r\n\r\n".encode()
        )
        forwarded = relay_request(header, body)
        head, _, encoded = forwarded.partition(b"\r\n\r\n")
        self.assertTrue(head.startswith(b"POST / HTTP/1.1\r\nHost: 127.0.0.1:9000\r\n"))
        self.assertNotIn(b"secret", forwarded)
        self.assertNotIn(b"X-Forwarded", forwarded)
        self.assertEqual(json.loads(encoded), post_body(POST))
        for bad in (
            b"CONNECT example.test:443 HTTP/1.1\r\n\r\n",
            b"GET /session HTTP/1.1\r\n\r\n",
            b"GET http://example.test/tunnel HTTP/1.1\r\n\r\n",
            b"POST / HTTP/1.1\r\nContent-Length: 9\r\nTransfer-Encoding: chunked\r\n\r\n",
        ):
            with self.assertRaises(ValueError):
                relay_request(bad, b"")
        for bad in (
            {**post_body(POST), "url": "https://www.instagram.com/stories/fixture/123/"},
            {**post_body(POST), "url": URL},
            {**post_body(POST), "alwaysProxy": 1},
            {**post_body(POST), "downloadMode": "audio"},
        ):
            encoded = json.dumps(bad).encode()
            with self.assertRaises(ValueError):
                relay_request(f"POST / HTTP/1.1\r\nContent-Length: {len(encoded)}\r\n\r\n".encode(), encoded)

    def test_picker_does_not_follow_external_malformed_or_oversized_results(self):
        record = {"status": "tunnel", "filename": "untrusted.mp4", "url": tunnel()}
        self.assertEqual(parse_entries(record, 2, {}), [(tunnel(), {"type": "video", "extension": "mp4"})])
        for url in (
            "https://example.test/video.mp4",
            tunnel().replace("127.0.0.1:9000", "127.0.0.1:9000@192.0.2.1"),
            COBALT_ORIGIN + "/not-a-tunnel",
            tunnel() + "&forward=arbitrary",
        ):
            with self.assertRaises(MediaError) as raised:
                parse_entries({**record, "url": url}, 2, {})
            self.assertEqual(raised.exception.code, "cobalt_invalid_response")
        with self.assertRaises(MediaError) as raised:
            parse_entries({"status": "picker", "picker": [{"type": "photo", "url": tunnel()}] * 3}, 2, {})
        self.assertEqual(raised.exception.code, "photo_count")

    def test_socket_opt_in_is_public_only_and_not_configurable_to_another_service(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(load_worker(False).cobalt_socket)
            with patch.dict(os.environ, MEDIA_COBALT_SOCKET=str(COBALT_SOCKET)):
                self.assertEqual(load_worker(False).cobalt_socket, COBALT_SOCKET)
            with patch.dict(os.environ, MEDIA_COBALT_SOCKET="/var/run/docker.sock"):
                with self.assertRaises(ValueError):
                    load_worker(False)
        with patch("pathlib.Path.is_file", return_value=True):
            with patch.dict(
                os.environ,
                {
                    "MEDIA_COBALT_SOCKET": str(COBALT_SOCKET),
                    "WORKER_COOKIES_FILE": os.path.abspath("fixture-cookies"),
                    "MEDIA_AUTH_PROFILE": "generation",
                },
                clear=True,
            ):
                with self.assertRaisesRegex(ValueError, "Invalid public Cobalt socket"):
                    load_worker(True)


@unittest.skipUnless(os.name == "posix", "Unix transports")
class CobaltFlowTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.posts = []
        self.downloads = []
        self.tasks = []
        self.items = {}
        self.media_server = Server(WorkerSettings(cobalt_socket=COBALT_SOCKET, threads=1))
        self.gateway = CobaltGateway()
        self.cobalt = Cobalt(COBALT_SOCKET, 4)
        self.metadata = web.json_response({"status": "tunnel", "url": tunnel(), "filename": "fake.mp4"})
        fake = web.Application()
        fake.router.add_post("/", self._post)
        fake.router.add_get("/tunnel", self._get)
        runner = web.AppRunner(fake, access_log=None)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        server = web.TCPSite(runner, "127.0.0.1", 0)
        await server.start()
        self.enterContext(patch("services.egress.COBALT_PORT", runner.addresses[0][1]))
        self.enterContext(patch("services.resources.sample", return_value=Pressure(free=256 * 1024**2)))
        self.media_path = self.root / "media.sock"
        self.addAsyncCleanup(self._close_tasks)
        self.enterContext(
            patch.object(asyncio.get_running_loop(), "create_unix_connection", side_effect=self._socket_pair)
        )

    async def _close_tasks(self):
        await self.media_server.shutdown()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def _socket_pair(self, factory, path, *args, **kwargs):
        # Exercise the actual aiohttp Unix connector and Worker IPC streams.
        # Socketpairs replace named binds, so a cloud sandbox can run this too.
        callback = self.gateway.handle if path == str(COBALT_SOCKET) else self.media_server.handle
        self.assertIn(path, {str(COBALT_SOCKET), str(self.media_path)})
        client, peer = socket.socketpair()
        reader, writer = await asyncio.open_connection(sock=peer, limit=8192)
        self.tasks.append(asyncio.create_task(callback(reader, writer)))
        return await asyncio.get_running_loop().create_connection(factory, sock=client)

    async def _post(self, request):
        self.posts.append((await request.json(), dict(request.headers)))
        return web.Response(body=self.metadata.body, status=self.metadata.status, headers=self.metadata.headers)

    async def _get(self, request):
        marker = request.query["id"][0]
        self.downloads.append(marker)
        result = self.items[marker]
        if isinstance(result, tuple):
            body, content_type, delay = result
            await asyncio.sleep(delay)
            return web.Response(body=body, content_type=content_type)
        if callable(result):
            return await result(request)
        return result

    def fake_bot(self):
        async def send_group(**kwargs):
            return [
                SimpleNamespace(
                    message_id=50 + i,
                    photo=[SimpleNamespace(file_id=f"photo-{i}")],
                    video=SimpleNamespace(file_id=f"video-{i}"),
                )
                for i, _ in enumerate(kwargs["media"])
            ]

        return SimpleNamespace(
            id=123,
            send_message=AsyncMock(),
            send_photo=AsyncMock(
                return_value=SimpleNamespace(message_id=55, photo=[SimpleNamespace(file_id="uploaded-photo")])
            ),
            send_video=AsyncMock(
                return_value=SimpleNamespace(message_id=56, video=SimpleNamespace(file_id="uploaded-video"))
            ),
            send_media_group=AsyncMock(side_effect=send_group),
        )

    async def telegram(self, url=URL):
        bot = self.fake_bot()
        settings = replace(self.settings, media_mode="isolated", media_socket=str(self.media_path))
        app = Application(settings, self.database, bot, None)
        await handle_links(incoming(url), app)
        job = self.database.claim()
        self.assertIsNotNone(job)
        await app.queue._process(job)
        return bot, self.database.get_job(job.id)

    def ffmpeg(self, name, *options):
        output = self.root / name
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", *options, str(output)],
            check=True,
            timeout=10,
            capture_output=True,
        )
        return output.read_bytes()

    def photo(self, name):
        return self.ffmpeg(name, "-f", "lavfi", "-i", "color=red:s=64x64", "-frames:v", "1", "-threads", "1")

    def reel(self):
        return self.ffmpeg(
            "test.mp4",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=128x72:rate=15:duration=1",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
        )

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg is not installed")
    async def test_video_goes_through_telegram_handler_queue_ipc_and_cobalt(self):
        self.items["a"] = (self.reel(), "video/mp4", 0)
        with (
            patch("services.instagram.InstagramEmbed.entries") as old_route,
            patch("services.ytdlp.YtDlpAdapter.download") as old_video,
            self.assertLogs("services.pipeline", level="INFO") as logs,
        ):
            bot, row = await self.telegram()
        old_route.assert_not_called()
        old_video.assert_not_called()
        bot.send_video.assert_awaited_once()
        self.assertEqual((row["status"], row["progress"]), ("done", 1))
        self.assertEqual(self.posts[0][0], post_body(POST))
        self.assertEqual(self.downloads, ["a"])
        self.assertNotIn("Cookie", self.posts[0][1])
        self.assertNotIn("Authorization", self.posts[0][1])
        recorded = "\n".join(logs.output)
        self.assertIn("instagram_cobalt", recorded)
        for private in (POST, "discard-me", tunnel()):
            self.assertNotIn(private, recorded)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg is not installed")
    async def test_mixed_picker_delivers_every_item_in_original_order(self):
        self.metadata = web.json_response(
            {
                "status": "picker",
                "picker": [
                    {"type": "photo", "url": tunnel("a"), "thumb": "https://ignored.example/cover"},
                    {"type": "video", "url": tunnel("e")},
                    {"type": "photo", "url": tunnel("f")},
                ],
            }
        )
        photo = self.photo("test.jpg")
        self.items.update(a=(photo, "image/jpeg", 0.08), e=(self.reel(), "video/mp4", 0.01), f=(photo, "image/jpeg", 0))
        bot, row = await self.telegram("https://www.instagram.com/p/FixtureAlbum/")
        self.assertEqual((row["status"], row["progress"]), ("done", 1))
        bot.send_media_group.assert_awaited_once()
        self.assertEqual(
            [x.type for x in bot.send_media_group.call_args.kwargs["media"]],
            ["photo", "video", "photo"],
        )
        self.assertCountEqual(self.downloads, ["a", "e", "f"])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg is not installed")
    async def test_single_photo_tunnel_is_delivered_as_photo(self):
        self.metadata = web.json_response({"status": "tunnel", "url": tunnel(), "filename": "fake.jpg"})
        self.items["a"] = (self.photo("single.jpg"), "image/jpeg", 0)
        bot, row = await self.telegram("https://www.instagram.com/p/FixturePhoto/")
        self.assertEqual((row["status"], row["progress"]), ("done", 1))
        bot.send_photo.assert_awaited_once()
        bot.send_video.assert_not_called()

    async def test_cobalt_errors_fall_back_publicly_with_temporary_and_unavailable_distinct(self):
        media = LocalMedia(self.settings, PublicHttp(), cobalt=self.cobalt)
        for status, code, error, retryable in (
            (400, "error.api.fetch.empty", "unavailable", False),
            (400, "error.api.fetch.fail", "source_temporary", True),
        ):
            self.metadata = web.json_response({"status": "error", "error": {"code": code}}, status=status)
            async with self.cobalt:
                with self.assertRaises(MediaError) as raised:
                    await self.cobalt.entries(POST, 2)
            self.assertEqual((raised.exception.code, raised.exception.retryable), (error, retryable))
            backup = MediaBundle(self.root, POST, "Instagram", "fixture", Asset("fixture.mp4", "video"))
            media.instagram.entries = AsyncMock(return_value=[("https://direct.example/fixture.mp4", {})])
            media.gallery.render_entries = AsyncMock(return_value=backup)
            self.assertEqual(
                await media._prepare_local(normalize_url(URL), self.root, RenderOptions(), False, CacheScope("public")),
                backup,
            )
            media.instagram.entries.assert_awaited_once()
            self.assertFalse((self.root / "cobalt").exists())

    async def test_rate_limit_auth_and_private_are_terminal_without_public_fallback(self):
        media = LocalMedia(self.settings, PublicHttp(), cobalt=self.cobalt)
        media.instagram.entries = AsyncMock()
        media.gallery.download = AsyncMock()
        media.video.download = AsyncMock()
        for status, headers, value, code in (
            (429, {"Retry-After": "9"}, "error.api.rate_exceeded", "source_rate_limited"),
            (429, {}, "error.api.rate_exceeded", "source_rate_limited"),
            (401, {}, "error.api.auth.key.missing", "authentication"),
            (400, {}, "error.api.content.post.private", "private"),
        ):
            self.metadata = web.json_response(
                {"status": "error", "error": {"code": value}}, status=status, headers=headers
            )
            with self.assertRaises(MediaError) as raised:
                await media._prepare_local(normalize_url(URL), self.root, RenderOptions(), False, CacheScope("public"))
            self.assertEqual(raised.exception.code, code)
            if status == 429:
                self.assertEqual(raised.exception.retry_after, 9 if headers else 60)
        media.instagram.entries.assert_not_called()
        media.gallery.download.assert_not_called()
        media.video.download.assert_not_called()

    async def test_picker_rejects_all_tunnels_before_media_and_incomplete_fallback_is_refused(self):
        self.metadata = web.json_response(
            {
                "status": "picker",
                "picker": [
                    {"type": "photo", "url": tunnel()},
                    {"type": "video", "url": "https://direct.example/fixture.mp4"},
                ],
            }
        )
        media = LocalMedia(self.settings, PublicHttp(), cobalt=self.cobalt)
        media.instagram.entries = AsyncMock()
        media.video.download = AsyncMock()
        media.gallery.download = AsyncMock(
            return_value=MediaBundle(self.root, POST, "Instagram", "fixture", Asset("partial.mp4", "video"))
        )
        with self.assertRaises(MediaError) as raised:
            await media._prepare_local(normalize_url(URL), self.root, RenderOptions(), False, CacheScope("public"))
        self.assertEqual(raised.exception.code, "unavailable")
        media.gallery.download.assert_awaited_once()
        media.instagram.entries.assert_not_called()
        media.video.download.assert_not_called()
        self.assertEqual(self.downloads, [])

    async def test_oversize_and_redirect_tunnels_never_publish_or_follow(self):
        destination = self.root / "bounded.mp4"
        budget = DownloadBudget(32)

        async def oversize(request):
            response = web.StreamResponse(headers={"Content-Type": "video/mp4"})
            await response.prepare(request)
            await response.write(b"a" * 24)
            await response.write(b"b" * 24)
            return response

        self.items["a"] = oversize
        self.items["e"] = web.Response(status=302, headers={"Location": tunnel("f")})
        self.items["g"] = web.Response(body=b"fixture", content_type="image/jpeg")
        async with self.cobalt:
            with self.assertRaises(MediaError) as raised:
                await self.cobalt.download(tunnel(), 40, destination=destination, budget=budget)
            self.assertEqual(raised.exception.code, "file_too_large")
            self.assertEqual(budget.remaining, 32)
            self.assertFalse(destination.exists())
            with self.assertRaises(MediaError) as raised:
                await self.cobalt.download(tunnel("e"), 40, destination=destination, budget=budget)
            self.assertEqual(raised.exception.code, "cobalt_invalid_response")
            with self.assertRaises(MediaError) as raised:
                await self.cobalt.download(tunnel("g"), 40, destination=destination, budget=budget)
            self.assertEqual(raised.exception.code, "cobalt_invalid_response")
        self.assertEqual(self.downloads, ["a", "e", "g"])
        self.assertFalse(list(self.root.glob(".download-*")))

    async def test_metadata_size_limit_and_nonlocal_redirect(self):
        for response in (
            web.Response(body=b"x" * (JSON_BYTES + 1), content_type="application/json"),
            web.Response(status=307, headers={"Location": "https://not-our-instance.example/"}),
        ):
            self.metadata = response
            async with self.cobalt:
                with self.assertRaises(MediaError) as raised:
                    await self.cobalt.entries(POST, 2)
            self.assertEqual(raised.exception.code, "cobalt_invalid_response")
        self.assertEqual(self.downloads, [])
