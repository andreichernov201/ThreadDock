"""One job per authenticated stream. Only the public worker may offer a file."""

import asyncio
import logging
import struct
from collections import deque
from pathlib import Path

from services.quality import MediaInfo, QualityPlan

HEADER = struct.Struct("!4sIIIIII")
SIZE = struct.Struct("!I")
BLOCK = 65536
MAX_SOURCE = 256 * 1024**2
logger = logging.getLogger("services.media")


class RenderNodes:
    """Idle SSH bridges, with no pending jobs. The VPS always retains the input."""

    def __init__(self, mbps: int):
        if not 1 <= mbps <= 1000:
            raise ValueError("Invalid measured transfer speed")
        self.mbps = mbps
        self.idle = deque()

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
        if not self.idle or plan.copy_video or info.hdr or not info.copy_audio or info.duration < 30:
            return False
        size = source.stat().st_size
        transfer = (size + limit) * 8 / (self.mbps * 1_000_000)
        work = info.duration * info.width * info.height * (info.frame_rate or 30) / (1280 * 720 * 30)
        if not 0 < size <= MAX_SOURCE or transfer + 5 > min(35, work / 4):
            return False
        if not 80000 <= plan.video_bitrate <= 12_000_000 or not 1 <= limit <= 49_000_000:
            return False
        with source.open("rb") as stream:
            if stream.read(8)[4:] != b"ftyp":
                return False
            stream.seek(0)
            while self.idle:
                reader, writer = self.idle.popleft()
                if reader.at_eof() or writer.is_closing():
                    writer.close()
                    continue
                try:
                    async with asyncio.timeout(min(60, transfer * 2 + 12)):
                        writer.write(HEADER.pack(b"TDR1", size, limit, plan.video_bitrate, *plan.bounds))
                        await writer.drain()
                        if await asyncio.wait_for(reader.readexactly(1), 2) != b"+":
                            return False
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
                    return False
                finally:
                    writer.close()
        return False
