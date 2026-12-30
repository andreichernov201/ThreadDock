import asyncio
import io
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from ops import render_node
from services.media import MediaTools
from services.quality import MediaInfo, Strategy, plan_quality
from services.render_nodes import HEADER, SIZE, RenderNodes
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
        self.pool = RenderNodes(100)
        self.addCleanup(self.pool.close)

    async def connect(self):
        server = await asyncio.start_unix_server(self.pool.accept, self.root / "node.sock")
        self.addCleanup(server.close)
        reader, writer = await asyncio.open_unix_connection(self.root / "node.sock")
        self.addCleanup(writer.close)
        async with asyncio.timeout(2):
            while not self.pool.idle:
                await asyncio.sleep(0)
        return reader, writer

    async def test_unavailable_slow_or_compatible_never_offered(self):
        self.assertIsNone(MediaTools(WorkerSettings()).render_nodes)
        self.assertFalse(await self.pool.render(self.source, self.target, self.info, self.plan, 49_000_000))
        await self.connect()
        for plan in (replace(self.plan, copy_video=True), self.plan):
            if not plan.copy_video:
                self.pool.mbps = 1
            self.assertFalse(await self.pool.render(self.source, self.target, self.info, plan, 49_000_000))
        self.assertFalse(self.target.exists())

    async def test_disconnect_and_invalid_output_fall_back_to_original(self):
        for result in (b"", SIZE.pack(3) + b"bad"):
            nodes = RenderNodes(100)
            self.pool = nodes
            tools = MediaTools(WorkerSettings())
            tools.render_nodes = nodes
            tools.ffmpeg = AsyncMock()
            server = await asyncio.start_unix_server(nodes.accept, self.root / ("bridge" + str(len(result))))
            async with server:
                reader, writer = await asyncio.open_unix_connection(self.root / ("bridge" + str(len(result))))
                async with asyncio.timeout(2):
                    while not nodes.idle:
                        await asyncio.sleep(0)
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
