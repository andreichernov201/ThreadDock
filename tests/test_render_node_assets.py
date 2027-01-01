import asyncio
import io
import json
import shutil
import socket
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from core.models import Asset, MediaBundle
from services.links import normalize_url
from services.render_nodes import HEADER, SIZE, RenderNodes, verify_assets
from worker.public_node import prepare, send_body
from worker.settings import WorkerSettings


def make_clip(clip):
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=size=32x24:rate=5",
            "-t",
            "1",
            "-c:v",
            "libx264",
            "-an",
            str(clip),
        ],
        check=True,
    )


class HeaderCheckTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg needed")
    async def test_header_probe_compares_declared_and_actual_stream_shape(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            clip = folder / "clip.mp4"
            make_clip(clip)
            video = Asset(clip.name, "video", 1, 32, 24)
            actual = MediaBundle(folder, "", "TikTok", "", video, has_audio=False)
            await verify_assets(actual, WorkerSettings(), {"max_duration": 5})
            with self.assertRaises(ValueError):
                await verify_assets(
                    replace(actual, video=replace(video, width=640)), WorkerSettings(), {"max_duration": 5}
                )

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg needed")
    async def test_real_clip_survives_full_node_transfer_without_reencoding(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            pc = folder / "pc"
            pc.mkdir()
            clip = pc / "clip.mp4"
            make_clip(clip)
            link = normalize_url("https://www.instagram.com/p/NodeFixture/")
            original = MediaBundle(
                pc, link.url, link.platform, "", Asset(clip.name, "video", 1, 32, 24), has_audio=False
            )
            pool = RenderNodes(100)
            local, remote = socket.socketpair()
            pool.accept(*await asyncio.open_connection(sock=local))
            peer, writer = await asyncio.open_connection(sock=remote)
            try:
                pending = asyncio.create_task(
                    pool.fetch(
                        link,
                        folder,
                        WorkerSettings(),
                        {"url": link.url, "photo_seconds": 3, "live_limit": 0, "prefer_tiktok_page": False},
                    )
                )
                _, length, *_ = HEADER.unpack(await asyncio.wait_for(peer.readexactly(HEADER.size), 5))
                writer.write(b"P")
                payload = await peer.readexactly(length)
                # The only stub is the external source. Use both actual protocol ends
                # and the VPS stream/codec validation; no network or Telegram token.
                with patch("worker.server.LocalMedia.prepare", new=AsyncMock(return_value=original)):
                    body, paths = await prepare(payload, pc)
                header = json.dumps(body).encode()
                stream = io.BytesIO()
                for path, (_, size) in zip(paths, body["files"], strict=True):
                    send_body(path, size, stream)
                writer.write(SIZE.pack(len(header)) + header + stream.getvalue())
                await writer.drain()
                received = await asyncio.wait_for(pending, 20)
                self.assertEqual(received.video.path(folder).read_bytes(), clip.read_bytes())
                self.assertEqual(pool.active, 0)
            finally:
                pool.close()
                writer.close()
                await writer.wait_closed()
