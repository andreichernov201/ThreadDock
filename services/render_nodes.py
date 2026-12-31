"""One job per authenticated stream. Only the public worker may offer a file."""

import asyncio
import json
import logging
import re
import struct
import time
from collections import deque
from pathlib import Path
from urllib.parse import urlsplit

from services.quality import MediaInfo, QualityPlan

HEADER = struct.Struct("!4sIIIIII")
SIZE = struct.Struct("!I")
BLOCK = 65536
MAX_SOURCE = 2_000_000_000
logger = logging.getLogger("services.media")


def public_target(link):
    # No share tokens, comments, signed URLs, playlists, stories or credentials.
    parts = urlsplit(link.url)
    if parts.scheme != "https" or parts.fragment or parts.username or parts.port:
        return None
    if link.platform == "YouTube" and re.fullmatch(
        r"https://(?:www[.])?(?:youtube[.]com/(?:watch[?]v=|shorts/)|youtu[.]be/)[a-zA-Z0-9_-]{11}", link.url
    ):
        return link.url
    if parts.query:
        return None
    if link.platform == "TikTok" and re.fullmatch(
        r"https://www[.]tiktok[.]com/@[a-zA-Z0-9._]+/(video|photo)/[0-9]+/?", link.url
    ):
        return link.url
    if link.platform == "Instagram" and re.fullmatch(
        r"https://www[.]instagram[.]com/(reel|p)/[a-zA-Z0-9_-]+/?", link.url
    ):
        return link.url
    patterns = {
        "Vimeo": r"https://(?:www[.])?vimeo[.]com/[0-9]+/?",
        "Pinterest": r"https://(?:www[.])?pinterest[.]com/pin/[0-9]+/?",
        "Reddit": r"https://(?:www[.])?reddit[.]com/r/[A-Za-z0-9_]+/comments/[a-z0-9]+(?:/[A-Za-z0-9_]+)?/?",
        "VK": r"https://(?:www[.])?(?:vk[.]com|vkvideo[.]ru)/(?:video|clip)-?[0-9]+_[0-9]+/?",
        "X": r"https://(?:www[.])?(?:x|twitter)[.]com/[a-zA-Z0-9_]{1,15}/status/[0-9]+/?",
    }
    if link.platform in patterns and re.fullmatch(patterns[link.platform], link.url):
        return link.url
    return None


class RenderNodes:
    """Idle SSH bridges, with no pending jobs. The VPS always retains the input."""

    def __init__(self, mbps: int):
        if not 1 <= mbps <= 1000:
            raise ValueError("Invalid measured transfer speed")
        self.mbps = mbps
        self.idle = deque()
        self.timings = {}

    def observe(self, platform, remote, elapsed):
        key = (platform, remote)
        self.timings[key] = self.timings.get(key, elapsed) * 0.7 + elapsed * 0.3

    async def fetch(self, link, directory, settings, params):
        from services import media_wire as wire

        if not self.idle or not public_target(link) or settings.profile or settings.cookies_file:
            return None
        if params.keys() != {"url", "photo_seconds", "live_limit", "prefer_tiktok_page"} or params["url"] != link.url:
            return None
        local = self.timings.get((link.platform, False))
        remote = self.timings.get((link.platform, True))
        if local and remote and remote >= local:
            return None
        limits = {key: getattr(settings, key) for key in wire.LIMITS}
        payload = json.dumps({"params": params, "limits": limits}).encode()
        if len(payload) > 8192:
            return None
        while self.idle:
            reader, writer = self.idle.popleft()
            if reader.at_eof() or writer.is_closing():
                writer.close()
                continue
            started = time.monotonic()
            paths = []
            try:
                async with asyncio.timeout(
                    min(settings.request_timeout, max(15, (local or settings.extractor_timeout) * 1.5))
                ):
                    writer.write(HEADER.pack(b"TDF1", len(payload), 0, 0, 0, 0, 0))
                    await writer.drain()
                    if await asyncio.wait_for(reader.readexactly(1), 0.4) != b"+":
                        continue
                    writer.write(payload)
                    await writer.drain()
                    (length,) = SIZE.unpack(await reader.readexactly(4))
                    wire.check(0 < length <= wire.HEADER_LIMIT)
                    body = json.loads(await reader.readexactly(length))
                    bundle, paths = wire.decode_bundle(body, limits, link, directory)
                    wire.check(not bundle.comment and not bundle.motion_pending)
                    for path, size in paths:
                        await wire.receive_file(reader, path, size, output=True)
                    paths = []
                    self.observe(link.platform, True, time.monotonic() - started)
                    return bundle
            except (OSError, EOFError, ValueError, TypeError, RecursionError):
                logger.info("media_stage stage=node_fetch outcome=fallback")
            finally:
                writer.close()
                for path, _ in paths:
                    path.unlink(missing_ok=True)
        return None

    def close(self):
        while self.idle:
            self.idle.popleft()[1].close()

    def accept(self, reader, writer):
        for peer, stream in tuple(self.idle):
            if peer.at_eof() or stream.is_closing():
                self.idle.remove((peer, stream))
                stream.close()
        if len(self.idle) >= 8:
            writer.close()
            return
        self.idle.append((reader, writer))

    async def render(self, source: Path, target: Path, info: MediaInfo, plan: QualityPlan, limit: int) -> bool:
        if not self.idle or plan.copy_video or info.hdr or not info.copy_audio:
            return False
        size = source.stat().st_size
        transfer = (size + limit) * 8 / (self.mbps * 1_000_000)
        work = info.duration * info.width * info.height * (info.frame_rate or 30) / (1280 * 720 * 30)
        if not 0 < size <= MAX_SOURCE or transfer + 0.35 + work / 18 >= work / 4:
            return False
        if not 80000 <= plan.video_bitrate <= 12_000_000 or not 1 <= limit <= 2_000_000_000:
            return False
        with source.open("rb") as stream:
            if stream.read(8)[4:] != b"ftyp":
                return False
            while self.idle:
                stream.seek(0)
                reader, writer = self.idle.popleft()
                if reader.at_eof() or writer.is_closing():
                    writer.close()
                    continue
                try:
                    async with asyncio.timeout(transfer * 2 + work / 6 + 8):
                        writer.write(HEADER.pack(b"TDR1", size, limit, plan.video_bitrate, *plan.bounds))
                        await writer.drain()
                        if await asyncio.wait_for(reader.readexactly(1), 0.25) != b"+":
                            continue
                        while chunk := stream.read(BLOCK):
                            writer.write(chunk)
                            await writer.drain()
                        (length,) = SIZE.unpack(await reader.readexactly(SIZE.size))
                        if not 0 < length <= limit:
                            return False
                        with target.open("wb") as output:
                            while length:
                                part = await reader.readexactly(min(BLOCK, length))
                                output.write(part)
                                length -= len(part)
                        return True
                except (OSError, EOFError):
                    logger.info("media_stage stage=remote_render outcome=disconnected")
                    continue
                finally:
                    writer.close()
        return False
