"""Public extraction, worker pressure and extra sockets using synthetic inputs."""

import asyncio
import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.models import Asset, CacheScope, MediaBundle
from core.scheduling import Estimate
from services.http import transfer_window
from services.media_ipc import RemoteMedia
from services.pipeline import MediaPipeline
from services.processes import ProcessResult, process_limits, run_process
from services.resources import Pressure, source_complete, source_permit
from services.tiktok import _sources, parse_video_page
from tests.support import DatabaseFixture


class SpeedTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.settings = replace(
            self.settings,
            media_mode="isolated",
            media_socket=str(self.root / "main"),
            preview_socket=str(self.root / "preview"),
            extra_media_sockets=(str(self.root / "nas"),),
        )

    def test_slow_transfer_has_room_without_moving_an_idle_timer_forever(self):
        self.assertGreater(transfer_window(65536, 1024**2, 4), 60)
        self.assertLess(transfer_window(65536, 1024**2, 0.1), 20)
        self.assertLess(transfer_window(1000, None, 12), 20)

    async def test_resolve_does_not_consume_nas_prepare_turn(self):
        remote = RemoteMedia(self.settings)
        with patch("services.media_ipc.connect", new_callable=AsyncMock) as call:
            for n, op in enumerate(("resolve", "prepare", "resolve", "prepare")):
                await remote._connect(str(n) * 32, op)
            self.assertEqual(
                [x.args[0] for x in call.await_args_list],
                [remote.socket, remote.socket, remote.sockets[1], remote.sockets[1]],
            )

    async def test_tiktok_shares_preparation_without_shared_cache_files(self):
        pipeline = MediaPipeline(self.settings, self.database, None)

        async def extract(link, directory, **kw):
            await asyncio.sleep(0)
            (directory / "clip.mp4").write_bytes(b"fixture")
            return MediaBundle(directory, link.url, "TikTok", "", Asset("clip.mp4", "video"))

        url = "https://www.tiktok.com/@fixture/video/7000000000000000001"
        with patch.object(pipeline.executor, "prepare", side_effect=extract) as call:
            a, b = await asyncio.gather(*(pipeline.fetch(url, scope=CacheScope.user(i)) for i in [3, 4]))
            again = await pipeline.fetch(url, scope=CacheScope.user(3))
        call.assert_awaited_once()
        self.assertEqual(a.directory, again.directory)
        self.assertNotEqual(a.directory, b.directory)
        self.assertFalse(a.video.path(a.directory).samefile(b.video.path(b.directory)))

    def test_select_fit_at_equal_resolution(self):
        variants = [
            {
                "CodecType": "h264",
                "FPS": 30,
                "Bitrate": size // 8,
                "PlayAddr": {
                    "Width": 1920,
                    "Height": 1080,
                    "DataSize": size,
                    "UrlList": [f"https://v.tiktokcdn.com/{size}"],
                },
            }
            for size in (60000000, 37500000)
        ]
        data = {"id": "123", "video": {"bitrateInfo": variants}}
        _, urls = parse_video_page('<script id="SIGI_STATE">' + json.dumps(data) + "</script>", "123")
        self.assertTrue(urls[0].endswith("/37500000"))

    async def test_player_only_on_failure_and_preserve_resolution(self):
        def variant(kind, width, rate):
            return {
                "CodecType": kind,
                "FPS": 30,
                "Bitrate": rate,
                "PlayAddr": {"Width": width, "Height": 720, "UrlList": [f"https://v.tiktokcdn.com/{rate}"]},
            }

        variants = [variant("h265", 1280, 2000), variant("h264", 1280, 1800), variant("h264", 720, 2500)]
        data = {"id": "123", "video": {"bitrateInfo": variants}}
        _, urls = parse_video_page('<script id="SIGI_STATE">' + json.dumps(data) + "</script>", "123")
        self.assertTrue(urls[0].endswith("/1800"))
        with patch("services.tiktok.public_video_urls", new=AsyncMock(return_value=(urls[0], urls[1]))) as player:
            items = _sources(None, "7000000000000000001", urls)
            self.assertEqual(await anext(items), urls[0])
            player.assert_not_awaited()
            self.assertEqual([url async for url in items], list(urls[1:]))
            player.assert_awaited_once()

    async def test_tiktok_quality_order_is_not_replaced_by_cdn_hostname_order(self):
        high = "https://webapp-prime.tiktokcdn.com/1080"
        lower = "https://v.tiktokcdn.com/720"
        alternate = "https://v.tiktokcdn.com/another"
        with patch("services.tiktok.public_video_urls", new=AsyncMock(return_value=())) as player:
            choices = _sources(None, "7000000000000000001", (high, alternate, lower))
            self.assertEqual(await anext(choices), high)
            self.assertEqual(await anext(choices), alternate)
            player.assert_not_awaited()
            self.assertEqual(await anext(choices), lower)
            await choices.aclose()
            player.assert_not_awaited()

    async def test_low_memory_and_disk_keep_large_permit(self):
        lock = asyncio.Lock()
        mib = 1024**2
        settings = SimpleNamespace(max_download_bytes=256 * mib, max_upload_bytes=49_000_000)
        async with source_permit(lock):
            for state in [Pressure(200 * mib), Pressure(384 * mib, 700 * mib, 832 * mib)]:
                with patch("services.resources.sample", return_value=state):
                    source_complete(self.root, settings)
                    self.assertTrue(lock.locked())
            with patch("services.resources.sample", return_value=Pressure(370 * mib)):
                source_complete(self.root, settings)
                self.assertFalse(lock.locked())
            await lock.acquire()
        self.assertTrue(lock.locked())
        lock.release()

    async def test_small_process_finishes_during_encode_and_second_encode_waits(self):
        started = asyncio.Event()
        done = asyncio.Event()

        async def fake(command, **kw):
            if command == ["long"]:
                started.set()
                await done.wait()
            return ProcessResult(0, b"", b"")

        with (
            process_limits(network=1, compute=1, overlap=True),
            patch("services.processes._run_process", side_effect=fake),
        ):
            async with asyncio.timeout(3), asyncio.TaskGroup() as group:
                group.create_task(run_process(["long"], timeout=2, resource="compute"))
                await started.wait()
                other = group.create_task(run_process(["other"], timeout=2, resource="compute"))
                await run_process(["probe"], timeout=1, resource="compute", estimate=Estimate(interactive=True))
                self.assertFalse(other.done())
                done.set()
