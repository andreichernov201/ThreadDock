import asyncio
import hashlib
import io
import json
import socket
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from core.errors import MediaError
from core.models import Asset, MediaBundle
from ops import render_node
from services import media_wire as wire
from services.links import VideoLink, normalize_url
from services.media import MediaTools
from services.quality import MediaInfo, Strategy, plan_quality
from services.render_nodes import FETCH_FAILURES, HEADER, SIZE, RenderNodes, public_target
from worker import public_node
from worker.public_node import prepare
from worker.settings import WorkerSettings


class NodeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "source.mp4"
        self.source.write_bytes(b"0000ftypfixture")
        self.target = self.root / "output.mp4"
        self.info = MediaInfo(120, 1280, 720, "hevc", "", frame_rate=30)
        self.plan = plan_quality(self.info, 49_000_000, 0.9, True, Strategy.BALANCED)
        self.enterContext(patch("services.render_nodes.verify_assets", new=AsyncMock()))
        self.pool = RenderNodes(100)
        self.addCleanup(self.pool.close)

    async def connect(self):
        local, peer = socket.socketpair()
        self.pool.accept(*await asyncio.open_connection(sock=local))
        reader, writer = await asyncio.open_connection(sock=peer)
        self.addCleanup(writer.close)
        return reader, writer

    async def test_public_node_roundtrip_and_private_exclusion(self):
        reader, writer = await self.connect()
        link = normalize_url("https://www.tiktok.com/@sample/video/1234567890123456789")
        params = dict(url=link.url, photo_seconds=3, live_limit=0, prefer_tiktok_page=False)
        settings = WorkerSettings()
        for private, request in [
            (replace(settings, profile="private"), params),
            (settings, {**params, "url": link.url + "?share=123"}),
            (settings, {**params, "secret": True}),
        ]:
            self.assertIsNone(await self.pool.fetch(link, self.root, private, request))
        job = asyncio.create_task(self.pool.fetch(link, self.root, settings, params))
        magic, size, *_ = HEADER.unpack(await asyncio.wait_for(reader.readexactly(HEADER.size), 2))
        self.assertEqual(magic, b"TDF1")
        writer.write(b"+")
        data = await reader.readexactly(size)
        node = self.root / "node"
        node.mkdir()
        (node / "clip.mp4").write_bytes(self.source.read_bytes())
        stub = MediaBundle(node, link.url, link.platform, "", Asset("clip.mp4", "video", 3, 1280, 720))
        with patch("worker.server.LocalMedia.prepare", new=AsyncMock(return_value=stub)):
            body, paths = await prepare(data, node)
        header = json.dumps(body).encode()
        writer.write(SIZE.pack(len(header)) + header)
        for path in paths:
            raw = path.read_bytes()
            writer.write(raw + hashlib.sha256(raw).digest())
        bundle = await job
        self.assertEqual(bundle.video.path(self.root).read_bytes(), self.source.read_bytes())

    async def test_new_and_legacy_remote_source_failure_fall_back_without_partial_result(self):
        link = normalize_url("https://www.youtube.com/shorts/Synthetic01")
        params = dict(url=link.url, photo_seconds=3, live_limit=0, prefer_tiktok_page=False)
        settings = WorkerSettings()
        for marker, reason in (*FETCH_FAILURES.items(), (b"?", None), (b"", None)):
            reader, writer = await self.connect()
            with self.assertLogs("services.media", level="INFO") as logs:
                job = asyncio.create_task(self.pool.fetch(link, self.root, settings, params))
                magic, size, *_ = HEADER.unpack(await asyncio.wait_for(reader.readexactly(HEADER.size), 2))
                self.assertEqual(magic, b"TDF1")
                writer.write(b"P")
                await reader.readexactly(size)
                if marker:
                    writer.write(SIZE.pack(1) + marker)
                else:
                    writer.close()  # Legacy fail-by-EOF sender.
                self.assertIsNone(await asyncio.wait_for(job, 2))
            if reason:
                self.assertIn("outcome=fallback", logs.output[-1])
                self.assertIn("reason=" + reason, logs.output[-1])
            else:
                self.assertIn("outcome=invalid" if marker else "outcome=disconnected", logs.output[-1])
            self.assertEqual(self.pool.active, 0)
            self.assertFalse(self.target.exists())
            # Reset per-route transport cooldown for the next independent case.
            self.pool.retry_at.clear()

    async def test_only_closed_public_requests_reach_the_worker(self):
        params = dict(
            url="https://www.instagram.com/p/Example/", photo_seconds=3, live_limit=0, prefer_tiktok_page=False
        )
        settings = WorkerSettings()
        limits = {key: getattr(settings, key) for key in wire.LIMITS}
        with patch("worker.public_node.execute", new=AsyncMock()) as execute:
            for changes in (
                {"command": "unexpected"},
                {"path": "file"},
                {"url": "https://example.invalid/"},
                {"url": params["url"] + "?token=test"},
                {"url": "file:///sample"},
                {"photo_seconds": "3"},
                {"prefer_tiktok_page": 1},
                {"live_limit": 11},
            ):
                payload = json.dumps({"params": {**params, **changes}, "limits": limits}).encode()
                with self.assertRaises(ValueError):
                    await prepare(payload, self.root)
            execute.assert_not_awaited()
        for url in (
            "https://vimeo.com/123456",
            "https://www.pinterest.com/pin/123456789/",
            "https://x.com/sample/status/123456789",
            "https://vk.com/video-1_1",
            "https://www.reddit.com/r/sample/comments/abc12/example/",
        ):
            link = normalize_url(url)
            self.assertEqual(public_target(link), link.url)
        command = render_node.public_command(Path("/tmp/example.sock"))
        self.assertIn("--unshare-all", command)
        self.assertIn("--clearenv", command)
        self.assertNotIn("--share-net", command)
        self.assertNotIn("/etc/threaddock-node", command)

    async def test_recorded_rutube_and_twitch_can_use_only_exact_canonical_public_targets(self):
        identity = "abcdef0123456789abcdef0123456789"
        urls = (
            f"https://rutube.ru/video/{identity}/",
            f"https://rutube.ru/shorts/{identity}/",
            "https://www.twitch.tv/videos/123456789",
            "https://clips.twitch.tv/SyntheticClip-Ab_12",
        )
        settings = WorkerSettings()
        limits = {name: getattr(settings, name) for name in wire.LIMITS}
        with patch("worker.public_node.execute", new=AsyncMock(return_value="prepared")) as execute:
            for url in urls:
                with self.subTest(url=url):
                    link = normalize_url(url)
                    self.assertEqual(public_target(link), url)
                    params = dict(url=url, photo_seconds=3, live_limit=0, prefer_tiktok_page=False)
                    payload = json.dumps({"params": params, "limits": limits}).encode()
                    self.assertEqual(await prepare(payload, self.root), "prepared")
                    self.assertEqual(execute.await_args.args[2], params)
            execute.reset_mock()
            invalid = (
                ("Rutube", f"https://www.rutube.ru/video/{identity}/"),
                ("Rutube", f"https://rutube.ru/video/{identity}"),
                ("Rutube", f"https://rutube.ru/video/{identity.upper()}/"),
                ("Rutube", f"https://rutube.ru/video/{identity}/?token=fake"),
                ("Rutube", f"https://rutube.ru/video/{identity}/#fragment"),
                ("Twitch", "https://twitch.tv/videos/123456789"),
                ("Twitch", "https://www.twitch.tv/sample_user/clip/SyntheticClip-Ab_12"),
                ("Twitch", "https://clips.twitch.tv/SyntheticClip-Ab_12?token=fake"),
                ("Twitch", "https://clips.twitch.tv/embed"),
                ("Twitch", "https://www.twitch.tv/sample_user"),
                ("Twitch", "https://www.twitch.tv:443/videos/123456789"),
                ("Twitch", "https://www.twitch.tv:bad/videos/123456789"),
                ("Twitch", "https://user@www.twitch.tv/videos/123456789"),
            )
            for platform, url in invalid:
                with self.subTest(url=url):
                    self.assertIsNone(public_target(VideoLink(url, platform)))
                    params = dict(url=url, photo_seconds=3, live_limit=0, prefer_tiktok_page=False)
                    payload = json.dumps({"params": params, "limits": limits}).encode()
                    with self.assertRaises(ValueError):
                        await prepare(payload, self.root)
            execute.assert_not_awaited()

    async def test_second_node_gets_the_whole_input_after_interrupted_reply(self):
        reader, first = await self.connect()
        peer, second = await self.connect()
        job = asyncio.create_task(self.pool.render(self.source, self.target, self.info, self.plan, 49000000))
        raw = self.source.read_bytes()
        for source, target in [(reader, first), (peer, second)]:
            await asyncio.wait_for(source.readexactly(HEADER.size), 2)
            target.write(b"+")
            self.assertEqual(await asyncio.wait_for(source.readexactly(len(raw)), 2), raw)
            target.write(SIZE.pack(12) + (b"x" if target is first else b"0000ftypnew!"))
            target.close()
        self.assertTrue(await job)
        self.assertEqual(self.target.read_bytes(), b"0000ftypnew!")

    async def test_unavailable_slow_or_compatible_never_offered(self):
        self.assertIsNone(MediaTools(WorkerSettings()).render_nodes)
        self.assertFalse(await self.pool.render(self.source, self.target, self.info, self.plan, 49_000_000))
        await self.connect()
        for plan in (replace(self.plan, copy_video=True), self.plan):
            if not plan.copy_video:
                self.pool.mbps = 1
            self.assertFalse(await self.pool.render(self.source, self.target, self.info, plan, 49_000_000))
        self.assertFalse(self.target.exists())

    async def test_busy_or_silent_peer_does_not_hide_next_worker(self):
        for busy in (True, False):
            first, unavailable = await self.connect()
            second, available = await self.connect()
            job = asyncio.create_task(self.pool.render(self.source, self.target, self.info, self.plan, 49000000))
            await first.readexactly(HEADER.size)
            if busy:
                unavailable.write(b"-")
            await asyncio.wait_for(second.readexactly(HEADER.size), 1)
            available.write(b"+" + SIZE.pack(12) + b"0000ftypnew!")
            self.assertTrue(await job)
            self.assertEqual(self.target.read_bytes(), b"0000ftypnew!")
            available.close()
            unavailable.close()

    async def test_disconnect_and_invalid_output_fall_back_to_original(self):
        for result in (b"", SIZE.pack(3) + b"bad"):
            nodes = RenderNodes(100)
            self.pool = nodes
            tools = MediaTools(WorkerSettings())
            tools.render_nodes = nodes
            tools.ffmpeg = AsyncMock()
            reader, writer = await self.connect()
            job = asyncio.create_task(
                tools._render_video(self.source, self.target, self.root, self.info, fit=True, fraction=0.9)
            )
            header = await asyncio.wait_for(reader.readexactly(HEADER.size), 2)
            self.assertEqual(HEADER.unpack(header)[0], b"TDR1")
            writer.write(b"+")
            self.assertEqual(await reader.readexactly(self.source.stat().st_size), self.source.read_bytes())
            writer.write(result)
            writer.close()
            self.assertEqual(await job, "libx264")
            tools.ffmpeg.assert_awaited_once()
            self.assertFalse(self.target.exists())

    def test_unknown_operation_and_invalid_mp4_do_not_start_a_decoder(self):
        for magic, expected in [(b"NONE", b"-"), (b"TDF1", b"-"), (b"TDR1", b"P")]:
            raw = b"not an mp4"
            stream = io.BytesIO(HEADER.pack(magic, len(raw), 1000, 1_000_000, 1280, 720, 30) + raw)
            output = io.BytesIO()
            with (
                patch.object(render_node, "available", return_value=True),
                patch.object(render_node, "render") as decoder,
                patch.object(render_node, "fetch") as fetch,
            ):
                render_node.serve(stream, output)
            self.assertEqual(output.getvalue(), expected)
            decoder.assert_not_called()
            fetch.assert_not_called()

    def test_wire_rejects_bad_dimensions_or_busy_gpu_before_any_body(self):
        self.assertEqual(HEADER.format, render_node.HEADER.format)
        self.assertEqual(SIZE.format, render_node.SIZE.format)
        for width in (65535, 1280):
            stream = io.BytesIO(HEADER.pack(b"TDR1", 15, 1000, 1_000_000, width, 720, 30) + b"private")
            output = io.BytesIO()
            with patch.object(render_node, "available", return_value=False):
                render_node.serve(stream, output)
            self.assertEqual(output.getvalue(), b"-")
            self.assertEqual(stream.read(), b"private")


class PublicNodeFailureTests(unittest.TestCase):
    def test_sender_emits_only_fixed_failure_marker_and_old_decoder_rejects_it(self):
        for code, expected in (
            ("authentication", b"A"),
            ("source_blocked", b"B"),
            ("network", b"T"),
            ("unknown_provider_secret", b"E"),
        ):
            stream = io.BytesIO()
            with (
                patch("worker.public_node.sys.stdin", new=type("Input", (), {"buffer": io.BytesIO(b"request")})()),
                patch("worker.public_node.sys.stdout", new=type("Output", (), {"buffer": stream})()),
                patch(
                    "worker.public_node.run",
                    new=AsyncMock(side_effect=MediaError("https://secret.invalid/", code=code)),
                ),
            ):
                public_node.main()
            self.assertEqual(stream.getvalue(), SIZE.pack(1) + expected)
            # Old TDF1 receivers attempt JSON parsing of the result, reject
            # this marker, and follow their existing invalid-result fallback.
            with self.assertRaises(ValueError):
                wire.parse_json(expected)
