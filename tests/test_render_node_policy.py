import asyncio
import hashlib
import io
import ipaddress
import json
import os
import socket
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, call, patch

from core.models import Asset, MediaBundle
from ops import render_node
from services import media_wire as wire
from services.links import normalize_url
from services.quality import MediaInfo, Strategy, plan_quality
from services.render_nodes import HEADER, PROBE_AFTER, SIZE, RenderNodes, fetch_class, output_budget, peer_uid
from worker import public_node
from worker.node_gateway import local_networks
from worker.settings import WorkerSettings


class NodePolicy(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.now = 100.0
        self.enterContext(patch("services.render_nodes.verify_assets", new=AsyncMock()))
        self.pool = RenderNodes(100, clock=lambda: self.now)
        self.addCleanup(self.pool.close)
        self.link = normalize_url("https://www.tiktok.com/@sample/video/1234567890123456789")
        self.params = dict(url=self.link.url, photo_seconds=3, live_limit=0, prefer_tiktok_page=False)
        self.settings = WorkerSettings()

    async def connect(self):
        a, b = socket.socketpair()
        reader, writer = await asyncio.open_connection(sock=a)
        self.pool.accept(reader, writer)
        peer, end = await asyncio.open_connection(sock=b)
        self.addCleanup(end.close)
        return peer_uid(writer), peer, end

    async def test_old_slow_observation_expires_and_is_specific_to_node_and_workload(self):
        uid, _, _ = await self.connect()
        route = fetch_class(self.link, self.params)
        self.pool.observe(route, False, 1)
        self.pool.observe(route, True, 4, uid)
        self.assertFalse(self.pool.preferred(route, uid))
        self.assertTrue(self.pool.preferred(route, "other"))
        self.assertTrue(self.pool.preferred((route[0], "album", False), uid))
        self.now += PROBE_AFTER
        self.assertTrue(self.pool.preferred(route, uid))
        self.pool.observe(route, False, 1)
        self.pool.observe(route, True, 0.99, uid)
        self.assertTrue(self.pool.preferred(route, uid))  # No minimum percentage.

    async def test_hung_accepted_offer_has_idle_deadline_and_cooldown(self):
        uid, reader, writer = await self.connect()
        with patch("services.render_nodes.NODE_IDLE", 0.03):
            job = asyncio.create_task(self.pool.fetch(self.link, self.work, self.settings, self.params))
            await reader.readexactly(HEADER.size)
            writer.write(b"P")
            self.assertIsNone(await asyncio.wait_for(job, 5))
        self.assertFalse(self.pool.preferred(fetch_class(self.link, self.params), uid))
        self.assertEqual(list(self.work.iterdir()), [])

    async def test_progress_extends_idle_deadline_without_holding_source_lock(self):
        _, reader, writer = await self.connect()
        lock = asyncio.Lock()
        files = self.work / "node"
        files.mkdir()
        raw = b"0000ftypfixture"
        (files / "clip.mp4").write_bytes(raw)
        bundle = MediaBundle(files, self.link.url, self.link.platform, "", Asset("clip.mp4", "video", 1, 2, 2))
        body, _ = wire.encode_bundle(bundle, self.settings)
        body = json.dumps(body).encode()
        with patch("services.render_nodes.NODE_IDLE", 2):
            job = asyncio.create_task(
                self.pool.fetch(self.link, self.work, self.settings, self.params, source_lock=lock)
            )
            _, size, *_ = HEADER.unpack(await reader.readexactly(HEADER.size))
            writer.write(b"P")
            await reader.readexactly(size)
            async with lock:
                for _ in range(3):
                    await asyncio.sleep(0)
                    writer.write(SIZE.pack(0))
                self.assertFalse(job.done())
            writer.write(SIZE.pack(len(body)) + body + raw + hashlib.sha256(raw).digest())
            self.assertIsNotNone(await asyncio.wait_for(job, 5))

    async def test_2g_transport_doesnt_reserve_2g_and_audio_plan_is_preserved(self):
        info = MediaInfo(5, 1920, 1080, "hevc", "", frame_rate=30)
        plan = plan_quality(info, 2_000_000_000, 0.9, True, Strategy.BALANCED)
        self.assertLess(output_budget(info, plan, 2_000_000_000), 9_000_000)
        info = replace(
            info, duration=1800, audio_codec="aac", audio_profile="LC", audio_channels=2, audio_bitrate=256000
        )
        plan = plan_quality(info, 49_000_000, 0.9, True, Strategy.BALANCED)
        self.assertFalse(plan.copy_audio)
        self.assertLess(plan.audio_bitrate, info.audio_bitrate)
        await self.connect()
        self.assertFalse(await self.pool.render(self.work / "unused", self.work / "result", info, plan, 49_000_000))

    async def test_node_rejects_duplicate_fields_and_clamps_to_host_policy(self):
        with patch.object(public_node, "execute", new=AsyncMock()) as execute:
            for body in (b'{"limits":{},"params":{},"limits":{}}', b'{"limits":{},"params":{"a":NaN}}'):
                with self.assertRaises(ValueError):
                    await public_node.prepare(body, self.work)
            execute.assert_not_awaited()
        offered = {k: v for k, v in wire.LIMITS.items()}
        with patch("worker.public_node.shutil.disk_usage") as disk:
            disk.return_value.free = public_node.HEADROOM + 128 * 1024**2
            actual = public_node.limits_for_node(offered, self.work, WorkerSettings())
        self.assertEqual(actual["max_download_bytes"], 64 * 1024**2)
        self.assertEqual(actual["max_duration"], self.settings.max_duration)
        self.assertEqual(actual["max_photos"], self.settings.max_photos)

    async def test_interface_global_and_connected_networks_are_excluded(self):
        rows = [{"addr_info": [{"family": "inet6", "local": "2001:4860:abcd::2", "prefixlen": 64}]}]
        routes = [{"dst": "9.8.7.4/30", "dev": "eth0", "scope": "link"}, {"dst": "default", "dev": "eth0"}]
        blocked = local_networks(rows, routes)
        for address, expected in (("9.8.7.5", True), ("2001:4860:abcd::3", True), ("9.9.9.9", False)):
            self.assertEqual(any(ipaddress.ip_address(address) in subnet for subnet in blocked), expected)

    @unittest.skipUnless(hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW"), "Requires POSIX descriptor guards")
    async def test_output_descriptor_only_accepts_a_single_link_regular_file(self):
        (self.work / "output.mp4").write_bytes(b"fixture")
        with render_node.readable_output(self.work) as source:
            self.assertEqual(source.read(), b"fixture")
        os.link(self.work / "output.mp4", self.work / "other")
        with self.assertRaises(ValueError):
            render_node.readable_output(self.work)
        (self.work / "output.mp4").unlink()
        (self.work / "output.mp4").symlink_to("other")
        with self.assertRaises(OSError):
            render_node.readable_output(self.work)

    async def test_server_large_remote_does_not_block_second_local_source(self):
        from worker.server import Server

        _, reader, peer = await self.connect()
        started = asyncio.Event()
        settings = replace(self.settings, slots=2, render_nodes=self.pool, public_prepare_source_bytes=256 * 1024**2)
        server = Server(settings)

        async def hold_local(*_):
            started.set()
            await asyncio.Future()

        async def dispatch(params):
            a, b = socket.socketpair()
            r, w = await asyncio.open_connection(sock=a)
            _, client = await asyncio.open_connection(sock=b)
            try:
                await server._lease(r, w, "a" * 32, settings, "prepare", params, asyncio.Event())
            finally:
                w.close()
                client.close()

        with (
            patch("worker.server.LocalMedia.prepare", new=hold_local),
            patch.object(server.governor, "update", return_value=2),
        ):
            remote = asyncio.create_task(dispatch(self.params))
            local = None
            try:
                _, length, *_ = HEADER.unpack(await asyncio.wait_for(reader.readexactly(HEADER.size), 3))
                peer.write(b"P")
                await reader.readexactly(length)
                self.assertFalse(server.large_source.locked())
                local = asyncio.create_task(dispatch({**self.params, "url": "https://vimeo.com/123456"}))
                await asyncio.wait_for(started.wait(), 3)
                self.assertTrue(server.large_source.locked())
                self.assertFalse(remote.done())
            finally:
                tasks = [task for task in (remote, local) if task]
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            self.assertFalse(server.large_source.locked())
            self.assertEqual(self.pool.active_fetches, 0)

    async def test_result_reservation_overlaps_only_when_both_jobs_fit(self):
        from services.resources import SourceScratch

        mib = 1024**2
        gate = SourceScratch(self.work, 80 * mib)
        with patch("services.resources.shutil.disk_usage") as disk:
            disk.return_value.free = 100 * mib
            async with gate:
                async with gate.result(3 * mib) as admitted:
                    self.assertTrue(admitted)
                    self.assertEqual(gate.reserved, 3 * mib)

                async def receive():
                    async with gate.result(30 * mib) as admitted:
                        self.assertTrue(admitted)

                waiting = asyncio.create_task(receive())
                await asyncio.sleep(0)
                self.assertFalse(waiting.done())
            await asyncio.wait_for(waiting, 2)
            async with gate.result(30 * mib):
                source = asyncio.create_task(gate.acquire())
                await asyncio.sleep(0)
                self.assertFalse(source.done())
            self.assertTrue(await asyncio.wait_for(source, 2))
            gate.release()
            self.assertEqual(gate.reserved, 0)

    @unittest.skipUnless(hasattr(os, "O_NOFOLLOW"), "Requires POSIX descriptor guards")
    async def test_byte_identical_fast_path_can_stream_a_job_local_hardlink(self):
        original = self.work / "source.mp4"
        data = b"0000ftypfixture"
        original.write_bytes(data)
        output = self.work / "copy.mp4"
        output.hardlink_to(original)
        stream = io.BytesIO()
        public_node.send_body(output, len(data), stream)
        self.assertEqual(stream.getvalue(), data + hashlib.sha256(data).digest())

    @unittest.skipUnless(hasattr(render_node.select, "poll"), "Requires POSIX poll")
    async def test_local_input_reader_times_out_a_partial_offer(self):
        with patch("ops.render_node.select.poll") as new_poll:
            new_poll.return_value.poll.return_value = []
            reader = render_node.TimedReader(type("Stream", (), {"fileno": lambda self: 5})(), idle=3)
            with self.assertRaises(TimeoutError):
                reader.read(4)
            self.assertEqual(new_poll.return_value.poll.call_args.args[0], 3000)

    async def test_declared_result_is_bounded_by_core_not_larger_source_allowance(self):
        _, reader, peer = await self.connect()
        files = self.work / "node"
        files.mkdir()
        (files / "clip.mp4").write_bytes(b"0000ftypfixture")
        bundle = MediaBundle(files, self.link.url, self.link.platform, "", Asset("clip.mp4", "video", 1, 2, 2))
        body, _ = wire.encode_bundle(bundle, self.settings)
        body["files"][0][1] = 1024
        header = json.dumps(body).encode()
        job = asyncio.create_task(self.pool.fetch(self.link, self.work, self.settings, self.params, return_limit=10))
        _, length, *_ = HEADER.unpack(await reader.readexactly(HEADER.size))
        peer.write(b"P")
        await reader.readexactly(length)
        peer.write(SIZE.pack(len(header)) + header)  # No body required to reject.
        self.assertIsNone(await asyncio.wait_for(job, 5))
        self.assertFalse(any(self.work.glob("asset-*")))

    async def test_native_4k_render_offer_uses_planned_size_not_local_api_ceiling(self):
        from services.render_nodes import MAX_RENDER_RATE

        self.assertEqual(render_node.MAX_RENDER_RATE, MAX_RENDER_RATE)
        info = MediaInfo(40, 3840, 2160, "hevc", "", frame_rate=60)
        plan = replace(
            plan_quality(info, 2_000_000_000, 0.9, True, Strategy.BALANCED),
            video_bitrate=36_000_000,
            bounds=(3840, 2160, 60),
        )
        self.assertIn(plan.bounds, render_node.BOUNDS)
        self.assertIn((2560, 1440, 60), render_node.BOUNDS)
        source = self.work / "source.mp4"
        source.write_bytes(b"0000ftypfixture")
        _, reader, writer = await self.connect()
        job = asyncio.create_task(self.pool.render(source, self.work / "result.mp4", info, plan, 2_000_000_000))
        magic, size, budget, bitrate, *bounds = HEADER.unpack(
            await asyncio.wait_for(reader.readexactly(HEADER.size), 5)
        )
        self.assertEqual(
            (magic, size, bitrate, tuple(bounds)), (b"TDR1", source.stat().st_size, 36_000_000, plan.bounds)
        )
        self.assertLess(budget, 203_000_000)
        writer.write(b"-")
        self.assertFalse(await asyncio.wait_for(job, 5))

    async def test_admitted_busy_frame_falls_back_without_cooldown(self):
        info = MediaInfo(40, 3840, 2160, "hevc", "", frame_rate=60)
        plan = replace(
            plan_quality(info, 2_000_000_000, 0.9, True, Strategy.BALANCED),
            video_bitrate=36_000_000,
            bounds=(3840, 2160, 60),
        )
        source = self.work / "source.mp4"
        source.write_bytes(b"0000ftypfixture")
        _, reader, writer = await self.connect()
        job = asyncio.create_task(self.pool.render(source, self.work / "result.mp4", info, plan, 2_000_000_000))
        await reader.readexactly(HEADER.size)
        writer.write(b"P")
        await reader.readexactly(source.stat().st_size)
        writer.write(SIZE.pack(1) + b"-")
        self.assertFalse(await asyncio.wait_for(job, 5))
        self.assertEqual(self.pool.active, 0)
        self.assertEqual(self.pool.retry_at, {})
        self.assertFalse((self.work / "result.mp4").exists())


class AdmittedRenderPolicy(unittest.TestCase):
    def request(self):
        raw = b"0000ftypfixture"
        return io.BytesIO(HEADER.pack(b"TDR1", len(raw), 1024**2, 500000, 640, 360, 24) + raw)

    @unittest.skipUnless(hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW"), "Requires POSIX descriptor guards")
    def test_second_check_preserves_in_progress_load_budget(self):
        output = io.BytesIO()

        def render(directory, *_args, **_kwargs):
            (directory / "output.mp4").write_bytes(b"0000ftyprendered")
            return True

        with (
            patch.object(render_node, "available", side_effect=[True, True]) as available,
            patch.object(render_node, "monitor_peer", return_value=lambda: False),
            patch.object(render_node, "render", side_effect=render),
        ):
            render_node.serve(self.request(), output)
        self.assertEqual(available.call_args_list, [call(), call(encoding=True)])
        self.assertEqual(output.getvalue(), b"P" + SIZE.pack(16) + b"0000ftyprendered")

    def test_explicit_busy_refusal_after_acceptance(self):
        for available_values, during_render in (([True, False], False), ([True, True], True)):
            with self.subTest(during_render=during_render):
                output = io.BytesIO()
                with (
                    patch.object(render_node, "available", side_effect=available_values) as available,
                    patch.object(render_node, "monitor_peer", return_value=lambda: False),
                    patch.object(render_node, "render", side_effect=render_node.RenderBusy) as render,
                ):
                    render_node.serve(self.request(), output)
                self.assertEqual(available.call_args_list, [call(), call(encoding=True)])
                self.assertEqual(render.called, during_render)
                self.assertEqual(output.getvalue(), b"P" + SIZE.pack(1) + b"-")


class NodeSystemdPolicy(unittest.TestCase):
    def test_openat2_compatible_unit_preserves_other_boundaries(self):
        unit = (Path(__file__).resolve().parents[1] / "ops/systemd/threaddock-render-node.service").read_text()
        lines = set(unit.splitlines())
        self.assertIn("RestrictSUIDSGID=no", lines)
        self.assertNotIn("RestrictSUIDSGID=yes", lines)
        for constraint in (
            "NoNewPrivileges=yes",
            "CapabilityBoundingSet=",
            "ProtectSystem=strict",
            "ProtectHome=yes",
            "DevicePolicy=closed",
            "ProtectKernelTunables=no",
            "ProtectKernelModules=yes",
            "ProtectKernelLogs=no",
            "ProtectControlGroups=yes",
            "ReadOnlyPaths=/sys",
            "SystemCallFilter=~syslog:EPERM",
            "TemporaryFileSystem=/tmp:rw,nosuid,nodev,noexec,size=1280M,mode=1777",
        ):
            self.assertIn(constraint, lines)
        self.assertTrue(any(line.startswith("InaccessiblePaths=") and "-/dev/kmsg" in line.split() for line in lines))
        self.assertNotIn("ProtectKernelTunables=yes", lines)
        self.assertNotIn("ProtectKernelLogs=yes", lines)
        self.assertEqual(
            {line for line in lines if line.startswith("DeviceAllow=")},
            {"DeviceAllow=/dev/nvidia0 rw", "DeviceAllow=/dev/nvidiactl rw", "DeviceAllow=/dev/nvidia-uvm rw"},
        )
