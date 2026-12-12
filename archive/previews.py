"""Small, disposable WebP previews from local archive video."""

import asyncio
from collections import OrderedDict
from os import stat_result
from pathlib import Path

from core.errors import MediaError
from services.processes import run_process

VIDEO_FORMATS = {"video/mp4": "mov", "video/webm": "matroska"}
PREVIEW_BYTES = 64 * 1024
PREVIEW_LIMIT = 64
PREVIEW_CONCURRENCY = 2


class VideoPreviews:
    def __init__(self, ffmpeg: str):
        self.ffmpeg = ffmpeg
        self._cached: OrderedDict[Path, tuple[int, int, bytes]] = OrderedDict()
        self._rendering: dict[Path, asyncio.Future[bytes | None]] = {}

    async def get(self, path: Path, mime_type: str) -> bytes | None:
        try:
            stat = path.stat()
        except FileNotFoundError:
            return None
        if cached := self._cached.get(path):
            if (stat.st_mtime_ns, stat.st_size) == cached[:2]:
                self._cached.move_to_end(path)
                return cached[2] or None
            del self._cached[path]
        if pending := self._rendering.get(path):
            return await asyncio.shield(pending)
        if len(self._rendering) >= PREVIEW_CONCURRENCY:
            return None
        pending = self._rendering[path] = asyncio.get_running_loop().create_future()
        data = None
        try:
            data = await self._render(path, mime_type, stat)
            return data
        finally:
            pending.set_result(data)
            del self._rendering[path]

    async def _render(self, path: Path, mime_type: str, stat: stat_result) -> bytes | None:
        try:
            async with asyncio.timeout(5):
                result = await run_process(
                    [
                        self.ffmpeg,
                        "-nostdin",
                        "-v",
                        "error",
                        "-protocol_whitelist",
                        "file",
                        "-f",
                        VIDEO_FORMATS[mime_type],
                        "-max_pixels",
                        "16777216",
                        "-threads",
                        "1",
                        "-i",
                        str(path),
                        "-map",
                        "0:V:0",
                        "-filter_threads",
                        "1",
                        "-vf",
                        "scale=w='min(384,iw)':h='min(384,ih)':force_original_aspect_ratio=decrease,setsar=1",
                        "-frames:v",
                        "1",
                        "-threads",
                        "1",
                        "-c:v",
                        "libwebp",
                        "-quality",
                        "65",
                        "-f",
                        "webp",
                        "pipe:1",
                    ],
                    timeout=4,
                    output_limit=PREVIEW_BYTES,
                    resource="compute",
                )
        except (MediaError, OSError, TimeoutError):
            return None
        try:
            actual = path.stat()
        except FileNotFoundError:
            return None
        if (actual.st_mtime_ns, actual.st_size) != (stat.st_mtime_ns, stat.st_size):
            return None
        data = result.stdout
        if result.returncode or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
            data = b""
        self._cached[path] = (stat.st_mtime_ns, stat.st_size, data)
        if len(self._cached) > PREVIEW_LIMIT:
            self._cached.popitem(last=False)
        return data or None

    def forget_missing(self, owner_folder: Path | None = None) -> None:
        for path in list(self._cached):
            if (owner_folder is None or path.parent == owner_folder) and not path.is_file():
                del self._cached[path]
