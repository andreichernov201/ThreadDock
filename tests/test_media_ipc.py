"""Loopback Unix protocol, synthetic artifacts only. No Telegram connections."""

import asyncio
import hashlib
import json
import os
import random
import shutil
import socket
import struct
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from archive.previews import VideoPreviews
from archive.service import ArchiveService
from core.errors import MediaError
from core.instagram_apify import child_fingerprint
from core.models import Asset, CacheScope, Destination, MediaBundle, RenderOptions
from services import media_wire as wire
from services.application import Application
from services.cookies import private_scope, remote_profile
from services.links import normalize_url
from services.media_ipc import RemoteMedia, connect, media_budget
from services.pipeline import MediaPipeline
from services.publication_manifest import PublicationManifest
from services.resources import Pressure
from tests.support import DatabaseFixture
from worker.server import Server
from worker.settings import WorkerSettings, load_worker

URL = "https://youtu.be/abc"
MP4 = b"\x00\x00\x00\x18ftypisom"
JPEG = b"\xff\xd8\xff"


async def synthetic(link, directory, render, prefer, scope):
    for name in ("clip.mp4", "moving.mp4", "still.jpg", "sound.m4a"):
        (directory / name).write_bytes((JPEG if name.endswith(".jpg") else MP4) + name.encode() * 20000)
    return MediaBundle(
        directory,
        link.url,
        link.platform,
        "Title",
        Asset("clip.mp4", "video", 3, 320, 240),
        (Asset("moving.mp4", "live_photo", 1, 320, 240, "still.jpg"),),
        Asset("sound.m4a", "audio", 2),
        motion_pending=True,
    )


class LateImageManifestTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    url = "https://www.instagram.com/p/PhotoFixture/"
    code = "PhotoFixture"

    def reserve_frame(self, **overrides):
        return "reserve", {
            "url": self.url,
            "start": 1,
            "end": 100,
            "remaining_cents": 1,
            "image_shell": True,
            **overrides,
        }

    def manifest_frame(self, **overrides):
        return "manifest", {"kinds": ["Image"], "identity": child_fingerprint((self.code,)), **overrides}

    def result_frame(self, **overrides):
        return "result", {
            "publication_kinds": ["photo"],
            "publication_ids": [self.code],
            "video": None,
            "audio": None,
            "media": [],
            "originals": [{"kind": "photo"}],
            "has_audio": False,
            "motion_pending": False,
            **overrides,
        }

    async def frames(self, messages, *, original=None, accepted=False):
        client = RemoteMedia(self.settings)
        reader = Mock(read=AsyncMock(return_value=b""))
        writer = Mock()
        reserve = Mock()
        manifest = PublicationManifest()
        with (
            patch("services.media_ipc.connect", new=AsyncMock(return_value=(reader, writer))),
            patch("services.media_ipc.wire.send", new=AsyncMock()) as send,
            patch(
                "services.media_ipc.wire.receive",
                new=AsyncMock(side_effect=[("attempt", kind, body) for kind, body in messages]),
            ),
        ):
            if accepted:
                async with client._request(
                    "prepare", {"url": original or self.url, "apify": True}, reserve=reserve, manifest=manifest
                ):
                    pass
                reserve.assert_called_once()
                self.assertEqual(manifest.kinds, ("photo",))
                self.assertEqual(manifest.identity, child_fingerprint((self.code,)))
                self.assertEqual(
                    [call.args[2] for call in send.await_args_list], ["prepare", "reserved", "manifest_accepted"]
                )
            else:
                with self.assertRaises(MediaError) as caught:
                    async with client._request(
                        "prepare", {"url": original or self.url, "apify": True}, reserve=reserve, manifest=manifest
                    ):
                        self.fail("Unverified image result admitted")
                self.assertEqual(caught.exception.code, "invalid_output")

    async def test_exact_late_manifest_and_one_photo_only(self):
        await self.frames([self.reserve_frame(), self.manifest_frame(), self.result_frame()], accepted=True)

    async def test_missing_duplicate_wrong_manifest_and_nonphoto_result_refused(self):
        r, m, o = self.reserve_frame(), self.manifest_frame(), self.result_frame()
        for frames in (
            [r, o],
            [r, self.manifest_frame(kinds=["Image", "Image"]), o],
            [r, self.manifest_frame(kinds=["Video"]), o],
            [r, self.manifest_frame(identity=child_fingerprint(("Different",))), o],
            [r, m, m, o],
            [m, r, o],
            [r, m, self.result_frame(publication_ids=[])],
            [r, m, self.result_frame(originals=[{"kind": "video"}])],
            [r, m, self.result_frame(audio={"kind": "audio"})],
            [r, m, self.result_frame(story=True)],
            [self.reserve_frame(image_shell=False), m, o],
        ):
            with self.subTest(frames=frames):
                await self.frames(frames)
        await self.frames([r, m, o], original="https://www.instagram.com/share/Synthetic/")


class WorkerErrorCodeTests(unittest.TestCase):
    def test_network_failures_keep_a_specific_compatible_code(self):
        self.assertEqual(wire.error_code("network"), "source_temporary")
        self.assertEqual(wire.error_code("empty_response"), "source_temporary")
        self.assertEqual(wire.error_code("authentication"), "authentication")
        self.assertEqual(wire.error_code("unknown"), "media_error")


class SharedAdmissionTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    """Drive real request framing with in-memory streams, without a socket or worker."""

    def clients(self, slots):
        settings = replace(
            self.settings,
            media_mode="isolated",
            media_socket=str(self.root / "public.sock"),
            preview_socket=str(self.root / "preview.sock"),
            extra_media_sockets=(str(self.root / "second.sock"),),
            media_auth_socket=str(self.root / "private.sock"),
            media_auth_profile="generation",
            cookies_allowed_user_ids=frozenset({20}),
            media_shared_slots=slots,
        )
        self.pipeline = MediaPipeline(settings, self.database, None)
        self.scope = private_scope(settings, Destination(20, 1, 20))
        self.link = normalize_url("https://vm.tiktok.com/abc/")
        self.pending = asyncio.Queue()

    async def open(self, socket, attempt, profile):
        reader = asyncio.StreamReader()
        writer = Mock(drain=AsyncMock())
        self.pending.put_nowait((attempt, reader, writer))
        return reader, writer

    def request(self, private=False):
        client = self.pipeline._remote(self.scope if private else CacheScope.user(20))
        task = asyncio.create_task(client.resolve(self.link))
        self.addCleanup(task.cancel)
        return task

    async def reply(self, connection, error=False):
        attempt, reader, _ = connection
        response = Mock(drain=AsyncMock())
        response.write.side_effect = reader.feed_data
        if error:
            body = {"code": "source_rate_limited", "retryable": True, "retry_after": 30}
            await wire.send(response, attempt, "error", body)
        else:
            await wire.send(response, attempt, "result", {"url": self.link.url})
        reader.feed_eof()

    async def test_worker_accepts_long_budgets_but_never_extends_a_shorter_local_limit(self):
        server = Server(WorkerSettings(request_timeout=120))
        request = {"budget_ms": 180000, "limits": {k: getattr(self.settings, k) for k in wire.LIMITS}, "params": {}}
        for op, budget in (("prepare", 120), ("audio", 120), ("resolve", 60), ("preview", 5)):
            with (
                self.subTest(op=op),
                patch.object(server, "_lease", new_callable=AsyncMock) as work,
                patch("worker.server.asyncio.timeout", wraps=asyncio.timeout) as timer,
            ):
                await server._run(None, None, "job", op, request)
                timer.assert_called_once_with(budget)
                work.assert_awaited_once()
        for bad in (0, True, 1800001):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                await server._run(None, None, "job", "prepare", {**request, "budget_ms": bad})

    async def test_cancelled_wait_and_active_lease_then_disconnect_without_replay(self):
        self.clients(1)
        with patch("services.media_ipc.connect", side_effect=self.open) as opened:
            async with asyncio.timeout(5):
                private = self.request(True)
                _, _, writer = await self.pending.get()
                waiting = self.request()
                await asyncio.sleep(0)
                waiting.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await waiting
                with self.assertRaises((TimeoutError, MediaError)):
                    async with media_budget(0.05):
                        await self.request()
                self.assertEqual(opened.await_count, 1)
                private.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await private
                writer.transport.abort.assert_called_once()
                public = self.request()
                _, reader, _ = await self.pending.get()
                reader.feed_eof()
                with self.assertRaises(MediaError) as caught:
                    await public
                self.assertEqual(caught.exception.code, "worker_unavailable")
                self.assertEqual(opened.await_count, 2)
                recovered = self.request(True)
                await self.reply(await self.pending.get())
                self.assertEqual(await recovered, self.link)

    async def test_parallel_profiles_block_third_client_until_rate_limit_response(self):
        self.clients(2)
        with patch("services.media_ipc.connect", side_effect=self.open) as opened:
            async with asyncio.timeout(5):
                public = self.request()
                first = await self.pending.get()
                private = self.request(True)
                second = await self.pending.get()
                other = self.request(True)
                await asyncio.sleep(0)
                self.assertEqual(opened.await_count, 2)
                await self.reply(second, error=True)
                with self.assertRaises(MediaError) as caught:
                    await private
                self.assertEqual(caught.exception.retry_after, 30)
                await self.reply(await self.pending.get())
                self.assertEqual(await other, self.link)
                await self.reply(first)
                self.assertEqual(await public, self.link)

    async def test_application_shares_admission_between_media_and_archive_preview(self):
        self.clients(1)
        settings = self.pipeline.settings
        application = Application(settings, self.database, Mock(), None)
        self.pipeline = application.pipeline
        clip = self.root / "fixture.mp4"
        clip.write_bytes(MP4)
        with patch("services.media_ipc.connect", side_effect=self.open) as opened:
            async with asyncio.timeout(5):
                public = self.request()
                first = await self.pending.get()
                preview = asyncio.create_task(application.archive.previews.get(clip, "video/mp4"))
                self.addCleanup(preview.cancel)
                await asyncio.sleep(0)
                self.assertEqual(opened.await_count, 1)
                await self.reply(first)
                self.assertEqual(await public, self.link)
                second = await self.pending.get()
                self.assertEqual(opened.await_args.args[0], settings.preview_socket)
                self.assertEqual(opened.await_args.args[2], wire.OFFLINE)
                await self.reply(second, error=True)
                self.assertIsNone(await preview)

    async def test_disabled_limit_keeps_parallel_socket_pool(self):
        self.clients(0)
        with patch("services.media_ipc.connect", side_effect=self.open) as opened:
            async with asyncio.timeout(5):
                requests = [self.request(), self.request(), self.request(True)]
                connections = [await self.pending.get() for _ in requests]
                self.assertEqual(len({call.args[0] for call in opened.await_args_list}), 3)
                for connection in connections:
                    await self.reply(connection)
                self.assertEqual(await asyncio.gather(*requests), [self.link] * 3)


@unittest.skipUnless(hasattr(asyncio, "start_unix_server"), "Requires Unix worker profiles")
class CachedAlbumTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.settings = replace(self.settings, media_mode="isolated", media_socket=str(self.root / "public.sock"))
        self.worker = Server(WorkerSettings())
        self.pipeline = MediaPipeline(self.settings, self.database, None)
        self.server_tasks = []
        self.addAsyncCleanup(self.close_peers)
        self.enterContext(
            patch.object(asyncio.get_running_loop(), "create_unix_connection", side_effect=self.socket_pair)
        )
        self.enterContext(patch("services.resources.sample", return_value=Pressure(free=256 * 1024**2)))

    async def close_peers(self):
        await self.worker.shutdown()
        await asyncio.gather(*self.server_tasks, return_exceptions=True)

    async def socket_pair(self, factory, path, *args, **kwargs):
        self.assertEqual(path, self.settings.media_socket)
        client, peer = socket.socketpair()
        reader, writer = await asyncio.open_connection(sock=peer)
        self.server_tasks.append(asyncio.create_task(self.worker.handle(reader, writer)))
        return await asyncio.get_running_loop().create_connection(factory, sock=client)

    async def test_cached_album_renders_later_on_the_isolated_worker_without_source_fetch(self):
        link = "https://www.tiktok.com/@fixture/photo/1234567890"

        async def album(link, directory, render, prefer, scope):
            self.assertFalse(render.slideshow)
            for name in ("left.jpg", "right.jpg", "track.m4a"):
                (directory / name).write_bytes((JPEG if name.endswith(".jpg") else MP4) + name.encode())
            return MediaBundle(
                directory,
                link.url,
                "TikTok",
                "",
                None,
                (Asset("left.jpg", "photo"), Asset("right.jpg", "photo")),
                Asset("track.m4a", "audio"),
                slideshow_pending=True,
            )

        async def render_cached(bundle, directory, render):
            self.assertTrue(render.slideshow)
            self.assertEqual(
                [a.path(bundle.directory).read_bytes() for a in bundle.originals],
                [JPEG + b"left.jpg", JPEG + b"right.jpg"],
            )
            self.assertEqual(bundle.audio.path(bundle.directory).read_bytes(), MP4 + b"track.m4a")
            (directory / "rendered.mp4").write_bytes(MP4 + b"rendered")
            return Asset("rendered.mp4", "video", 3, 32, 32), True

        with (
            patch("worker.server.LocalMedia.prepare", side_effect=album) as prepare,
            patch("worker.server.MediaTools.slideshow_from_originals", side_effect=render_cached) as render,
        ):
            albums = await self.pipeline.fetch(link, render=RenderOptions(slideshow=False))
            self.assertIsNone(albums.video)
            self.assertEqual(len(albums.items("album")), 2)
            render.assert_not_awaited()
            video = await self.pipeline.fetch(link)
            self.assertIsNotNone(video.video)
            self.assertEqual(video.video.path(video.directory).read_bytes(), MP4 + b"rendered")
            self.assertEqual(len(video.items("album")), 2)
            self.assertFalse(video.slideshow_pending)
            self.assertEqual((await self.pipeline.fetch(link)).video, video.video)
            self.assertNotEqual(albums.directory, video.directory)
            self.assertEqual(albums.originals[0].path(albums.directory).read_bytes(), JPEG + b"left.jpg")
        prepare.assert_awaited_once()
        render.assert_awaited_once()

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg/ffprobe are not installed")
    async def test_cached_jpegs_become_a_playable_video_in_source_order(self):
        async def run(*cmd):
            process = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            stdout, stderr = await process.communicate()
            self.assertEqual(process.returncode, 0, stderr[-500:])
            return stdout

        async def original(link, directory, render, prefer, scope):
            self.assertFalse(render.slideshow)
            for name, color in (("red.jpg", "red"), ("blue.jpg", "blue")):
                await run(
                    "ffmpeg",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    f"color=c={color}:s=36x64",
                    "-frames:v",
                    "1",
                    "-threads",
                    "1",
                    str(directory / name),
                )
            # Deliberately silent source audio. No external media or service.
            await run(
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=16000:cl=mono",
                "-t",
                "0.5",
                "-c:a",
                "aac",
                str(directory / "track.m4a"),
            )
            return MediaBundle(
                directory,
                link.url,
                "TikTok",
                "",
                None,
                (Asset("red.jpg", "photo"), Asset("blue.jpg", "photo")),
                Asset("track.m4a", "audio"),
                slideshow_pending=True,
            )

        url = "https://www.tiktok.com/@fixture/photo/9876543210"
        with patch("worker.server.LocalMedia.prepare", side_effect=original) as source:
            await self.pipeline.fetch(url, render=RenderOptions(2, 0, slideshow=False))
            rendered = await self.pipeline.fetch(url, render=RenderOptions(2, 0))
            source.assert_awaited_once()
        self.assertIsNotNone(rendered.video)
        path = str(rendered.video.path(rendered.directory))
        info = json.loads(
            await run(
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "stream=codec_name,codec_type:format=duration",
                "-of",
                "json",
                path,
            )
        )
        self.assertEqual({s["codec_type"]: s["codec_name"] for s in info["streams"]}, {"video": "h264", "audio": "aac"})
        self.assertAlmostEqual(float(info["format"]["duration"]), 4, delta=0.25)

        async def pixel(t):
            row = await run(
                "ffmpeg",
                "-v",
                "error",
                "-ss",
                t,
                "-i",
                path,
                "-frames:v",
                "1",
                "-vf",
                "scale=1:1",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-threads",
                "1",
                "pipe:1",
            )
            self.assertEqual(len(row), 3)
            return tuple(row)

        first, second = await pixel("0.3"), await pixel("2.7")
        self.assertGreater(first[0], first[2] + 100)
        self.assertGreater(second[2], second[0] + 100)


@unittest.skipUnless(hasattr(asyncio, "start_unix_server"), "Requires Unix sockets")
class MediaIpcTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.settings = replace(self.settings, media_mode="isolated", media_socket=str(self.root / "public.sock"))
        self.worker = Server(WorkerSettings())
        self.public = await self.listen(self.worker.handle, self.settings.media_socket)
        self.pipeline = MediaPipeline(self.settings, self.database, None)

    async def listen(self, callback, path):
        server = await asyncio.start_unix_server(callback, path=path)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        return server

    async def test_shared_slot_wait_uses_deadline_and_authorized_cancellation_returns_capacity(self):
        settings = replace(
            self.settings,
            media_auth_socket=str(self.root / "private.sock"),
            media_auth_profile="generation",
            cookies_allowed_user_ids=frozenset({20}),
            media_shared_slots=1,
        )
        scope = private_scope(settings, Destination(20, 1, 20))
        worker = Server(WorkerSettings(profile=scope.cookie_profile))
        await self.listen(worker.handle, settings.media_auth_socket)
        self.addAsyncCleanup(worker.shutdown)
        pipeline = MediaPipeline(settings, self.database, None)
        entered = asyncio.Event()
        disconnected = asyncio.Event()

        async def hold_private(settings, op, params, directory):
            if settings.profile:
                entered.set()
                try:
                    await asyncio.Future()
                finally:
                    disconnected.set()
            return wire.encode_bundle(await synthetic(normalize_url(URL), directory, None, False, None), settings)

        with (
            patch("services.resources.sample", return_value=Pressure(free=128 * 1024**2)),
            patch("worker.server.execute", side_effect=hold_private),
            patch("services.media_ipc.connect", wraps=connect) as opened,
        ):
            async with asyncio.timeout(5):
                private = asyncio.create_task(pipeline.fetch(URL, scope=scope))
                try:
                    await entered.wait()
                    with self.assertRaises((TimeoutError, MediaError)):
                        async with media_budget(0.05):
                            await pipeline.fetch(URL, scope=CacheScope.user(20))
                    self.assertEqual(opened.await_count, 1)
                finally:
                    private.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await private
                await disconnected.wait()
                result = await pipeline.fetch(URL, scope=CacheScope.user(20))
                self.assertTrue(result.video.path(result.directory).is_file())
                self.assertEqual(opened.await_count, 2)

    async def test_offline_preview_requires_dedicated_socket_and_unique_file(self):
        path = str(self.root / "preview.sock")
        archive = ArchiveService(
            replace(self.settings, preview_socket=path, extra_media_sockets=(str(self.root / "another.sock"),)),
            self.database,
            None,
        )
        self.assertEqual(archive.previews.remote.sockets, (path,))
        self.assertEqual(archive.previews.remote.profile, wire.OFFLINE)
        offline = Server(WorkerSettings(profile=wire.OFFLINE))
        await self.listen(offline.handle, path)
        client = RemoteMedia.offline_preview(replace(self.settings, preview_socket=path))
        video = self.root / "file.mp4"
        video.write_bytes(MP4)
        image = b"RIFF1234WEBP"
        with patch("worker.server.execute", return_value=({"size": len(image)}, image)) as process:
            self.assertEqual(await client.preview(video, "video/mp4"), image)
            with self.assertRaises(MediaError):
                await client.extract_audio(video, self.root)
            link = self.root / "link.mp4"
            link.hardlink_to(video)
            with self.assertRaises(MediaError):
                await client.preview(video, "video/mp4")
            link.unlink()
            link.symlink_to(video)
            with self.assertRaises(MediaError):
                await client.preview(link, "video/mp4")
            with self.assertRaises(MediaError):
                await RemoteMedia.offline_preview(
                    replace(self.settings, preview_socket=str(self.root / "missing"))
                ).preview(video, "video/mp4")
            process.assert_awaited_once()

    async def test_control_frame_mutations(self):
        rng = random.Random(437)
        for size in range(1, 257):
            reader = asyncio.StreamReader()
            reader.feed_data(struct.pack("!I", size) + rng.randbytes(size))
            reader.feed_eof()
            with self.assertRaises(ValueError):
                await wire.receive(reader)

    async def test_pool_only_retries_absent_public_socket_before_dispatch(self):
        missing = str(self.root / "missing.sock")
        settings = replace(
            self.settings,
            media_socket=missing,
            extra_media_sockets=(self.settings.media_socket,),
            media_auth_profile="epoch",
            media_auth_socket=str(self.root / "private.sock"),
        )
        public = RemoteMedia(settings)
        private = RemoteMedia(settings, remote_profile("epoch"))
        self.assertEqual(private.sockets, (settings.media_auth_socket,))
        with self.assertRaises(FileNotFoundError):
            await private._connect("0" * 32)
        with self.assertRaises(ValueError):
            replace(settings, extra_media_sockets=(settings.media_auth_socket,))
        with patch("services.media_ipc.connect", wraps=connect) as opened:
            for digit in "12":
                _, writer = await public._connect(digit * 32)
                writer.close()
                await writer.wait_closed()
            self.assertEqual(
                [call.args[0] for call in opened.await_args_list],
                [missing, self.settings.media_socket, self.settings.media_socket],
            )

    async def test_bundle_roles_comment_short_link_and_cache_without_local_adapters(self):
        self.assertIsNone(self.pipeline.local)
        canonical = normalize_url("https://www.tiktok.com/@fixture/video/123?comment_id=456")
        with (
            patch("services.comments.TikTokComments.resolve", return_value=canonical) as resolve,
            patch("services.comments.TikTokComments.text", return_value="synthetic") as comment,
            patch("worker.server.LocalMedia.prepare", side_effect=synthetic) as prepare,
        ):
            result = await self.pipeline.fetch("https://vm.tiktok.com/fixture", render=RenderOptions(5, 10))
        resolve.assert_awaited_once()
        comment.assert_awaited_once_with(canonical)
        self.assertEqual(prepare.await_args.args[0], canonical.without_comment)
        self.assertEqual(prepare.await_args.args[2], RenderOptions(5, 10))
        self.assertEqual(result.source_url, canonical.url)
        self.assertEqual(result.comment, "synthetic")
        self.assertTrue(result.motion_pending)
        self.assertEqual(result.audio.duration, 2)
        self.assertEqual(result.video.path(result.directory).read_bytes(), MP4 + b"clip.mp4" * 20000)
        still = result.originals[0].parts[1]
        self.assertEqual(still.path(result.directory).read_bytes(), JPEG + b"still.jpg" * 20000)
        self.assertNotEqual(still.filename, "still.jpg")
        self.assertFalse(list(self.pipeline.work.iterdir()))

    async def test_profile_mismatch_fails_before_any_request_and_no_fallback(self):
        settings = replace(
            self.settings,
            media_auth_socket=str(self.root / "auth.sock"),
            media_auth_profile="generation",
            cookies_allowed_user_ids=frozenset({20}),
        )
        scope = private_scope(settings, Destination(20, 1, 20))
        self.assertEqual(scope.cookie_profile, remote_profile("generation"))
        pipeline = MediaPipeline(settings, self.database, None)
        wrong = Server(WorkerSettings())
        await self.listen(wrong.handle, settings.media_auth_socket)
        with patch("worker.server.execute") as execute, self.assertRaises(MediaError):
            await pipeline.fetch(URL, scope=scope)
        execute.assert_not_awaited()
        with self.assertRaises(MediaError):
            await pipeline.fetch(URL, scope=replace(scope, subject=30))
        self.assertFalse(list(pipeline.cache.iterdir()))
        with self.assertRaises(ValueError):
            replace(settings, cookies_file=self.root / "forbidden")

    async def test_authorized_job_and_cached_audio_use_private_worker(self):
        settings = replace(
            self.settings,
            media_auth_socket=str(self.root / "auth.sock"),
            media_auth_profile="g1",
            cookies_allowed_user_ids=frozenset({20}),
        )
        scope = private_scope(settings, Destination(20, 1, 20))
        jar = self.root / "synthetic"
        jar.touch()
        private = Server(WorkerSettings(cookies_file=jar, profile=scope.cookie_profile))
        await self.listen(private.handle, settings.media_auth_socket)
        pipeline = MediaPipeline(settings, self.database, None)
        profiles = []

        async def prepare(link, directory, render, prefer, local):
            profiles.append(bool(local.cookie_profile))
            return replace(await synthetic(link, directory, render, prefer, local), motion_pending=False, audio=None)

        async def extract(source, directory):
            self.assertEqual(source.read_bytes(), MP4 + b"clip.mp4" * 20000)
            self.assertTrue(private.active)
            self.assertFalse(self.worker.active)
            (directory / "track.m4a").write_bytes(MP4 + b"track")
            return Asset("track.m4a", "audio", 3)

        with (
            patch("worker.server.LocalMedia.prepare", side_effect=prepare),
            patch("worker.server.MediaTools.extract_audio", side_effect=extract),
        ):
            first = await pipeline.fetch(URL, scope=scope)
            second = await pipeline.fetch(URL, scope=scope, audio=True)
            public = await pipeline.fetch(URL, scope=CacheScope.user(20))
        self.assertEqual(first.directory, second.directory)
        self.assertNotEqual(public.directory, second.directory)
        self.assertEqual(second.audio.path(second.directory).read_bytes(), MP4 + b"track")
        self.assertEqual(profiles, [True, False])

    async def test_cancellation_releases_lease_after_heartbeat_then_recovery(self):
        started = asyncio.Event()
        finished = asyncio.Event()

        async def hang(*args):
            started.set()
            try:
                await asyncio.Future()
            finally:
                finished.set()

        with patch("worker.server.execute", side_effect=hang):
            task = asyncio.create_task(self.pipeline.fetch(URL))
            await asyncio.wait_for(started.wait(), 2)
            await asyncio.sleep(1.1)
            self.assertFalse(task.done())
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await asyncio.wait_for(finished.wait(), 2)
        self.assertFalse(list(self.pipeline.work.iterdir()))
        self.assertFalse(list(self.pipeline.cache.iterdir()))
        with patch("worker.server.LocalMedia.prepare", side_effect=synthetic):
            recovered = await self.pipeline.fetch(URL)
        self.assertTrue(recovered.video.path(recovered.directory).is_file())

    async def test_reject_malformed_or_unbound_result_before_publication(self):
        sample = self.bundle()
        sample.video.path(sample.directory).write_bytes(MP4 + b"synthetic")
        for fault in (
            "attempt",
            "path",
            "type",
            "size",
            "signature",
            "checksum",
            "extra",
            "duplicate",
            "oversized",
            "truncated",
        ):
            with self.subTest(fault=fault):

                async def malicious(reader, writer):
                    try:
                        attempt, _, hello = await wire.receive(reader)
                        await wire.send(writer, attempt, "ready", hello)
                        _, _, request = await wire.receive(reader, attempt)
                        self.assertEqual(set(request), {"params", "limits", "budget_ms"})
                        self.assertLessEqual(request["budget_ms"], 3000)
                        data, paths = wire.encode_bundle(sample, self.settings)
                        if fault == "duplicate":
                            raw = b'{"version":1,"version":2}'
                            writer.write(struct.pack("!I", len(raw)) + raw)
                            return
                        if fault == "oversized":
                            writer.write(struct.pack("!I", wire.HEADER_LIMIT + 1))
                            return
                        if fault == "attempt":
                            attempt = "a" * 32
                        elif fault == "path":
                            data["video"]["filename"] = "../other.mp4"
                        elif fault == "type":
                            data["video"]["kind"] = "document"
                        elif fault == "size":
                            data["files"][0][1] = self.settings.max_upload_bytes + 1
                        await wire.send(writer, attempt, "result", data)
                        content = paths[0].read_bytes()
                        if fault == "signature":
                            content = bytes(len(content))
                        if fault == "truncated":
                            writer.write(content[:2])
                        else:
                            writer.write(
                                content + (bytes(32) if fault == "checksum" else hashlib.sha256(content).digest())
                            )
                            if fault == "extra":
                                writer.write(b"!")
                    finally:
                        writer.close()

                path = str(self.root / (fault + ".sock"))
                await self.listen(malicious, path)
                pipeline = MediaPipeline(replace(self.settings, media_socket=path), self.database, None)
                async with media_budget(3):
                    with self.assertRaises(MediaError):
                        await pipeline.fetch(URL)
                self.assertFalse(list(pipeline.work.iterdir()))
                self.assertEqual(list(pipeline.cache.iterdir()), [sample.directory])

    async def test_worker_environment_and_expiry(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(hasattr(load_worker(False), "token"))
            os.environ["DATA_DIR"] = "unused"
            with self.assertRaises(ValueError):
                load_worker(False)
        with patch(
            "worker.server.execute", side_effect=MediaError("suppressed", code="source_rate_limited", retry_after=3)
        ):
            with self.assertRaises(MediaError) as error:
                await self.pipeline.fetch(URL)
            self.assertEqual(error.exception.retry_after, 3)
            self.assertNotIn("suppressed", str(error.exception))
        with self.assertRaises((TimeoutError, MediaError)):
            async with media_budget(0.05):
                async with self.worker.slot:
                    await self.pipeline.fetch(URL)
        self.assertFalse(list(self.pipeline.cache.iterdir()))

    @unittest.skipUnless(
        all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe", "yt-dlp", "gallery-dl", "deno")),
        "Requires media toolchain",
    )
    async def test_worker_process_without_archive_or_storage_active_check_preview_audio(self):
        image = self.root / "worker-image"
        image.mkdir()
        root = Path(__file__).resolve().parents[1]
        for name in ("services", "core", "worker"):
            for file in (root / name).rglob("*.py"):
                destination = image / file.relative_to(root)
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(file, destination)
        shutil.copyfile(root / "config.py", image / "config.py")
        path = str(self.root / "child.sock")
        env = {"PATH": os.environ["PATH"], "TMPDIR": str(self.root), "HOME": str(image)}
        command = [sys.executable, "-m", "worker", "--socket", path]
        process = await asyncio.create_subprocess_exec(*command, env=env, cwd=image)
        try:
            async with asyncio.timeout(30):
                while not Path(path).exists():
                    self.assertIsNone(process.returncode)
                    await asyncio.sleep(0.05)
                check = await asyncio.create_subprocess_exec(*command, "--check", env=env, cwd=image)
                self.assertEqual(await check.wait(), 0)
                self.assertEqual(Path(path).stat().st_mode & 0o777, 0o660)
                source = self.root / "input.mp4"
                generate = await asyncio.create_subprocess_exec(
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=s=64x64:r=8:d=1",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=d=1",
                    "-threads",
                    "1",
                    "-c:v",
                    "libx264",
                    "-c:a",
                    "aac",
                    str(source),
                )
                self.assertEqual(await generate.wait(), 0)
                remote = RemoteMedia(replace(self.settings, media_socket=path))
                result = await VideoPreviews("disabled", remote).get(source, "video/mp4")
                self.assertEqual(result[8:12], b"WEBP")
                asset = await remote.extract_audio(source, self.root)
                self.assertGreater(asset.path(self.root).stat().st_size, 0)
        finally:
            if process.returncode is None:
                process.terminate()
            await asyncio.wait_for(process.wait(), 5)
        self.assertEqual(process.returncode, 0)
