"""Small, disposable WebP previews from local archive video."""

import asyncio
from collections import OrderedDict
from contextlib import nullcontext
from os import stat_result
from pathlib import Path

from core.errors import MediaError
from services.media_ipc import RemoteMedia
from services.preview import PREVIEW_BYTES, preview_command
from services.preview import VIDEO_FORMATS as VIDEO_FORMATS
from services.processes import run_process

PREVIEW_LIMIT = 64
PREVIEW_CONCURRENCY = 2


class VideoPreviews:
    def __init__(self, ffmpeg: str, remote: RemoteMedia | None = None):
        self.remote = remote
        self.ffmpeg = ffmpeg
        self._cached: OrderedDict[Path, tuple[int, int, bytes]] = OrderedDict()
        self._rendering: dict[Path, asyncio.Future[bytes | None]] = {}

    async def get(self, path: Path, mime_type: str, *, materialize=None) -> bytes | None:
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
            data = await self._render(path, mime_type, stat, materialize)
            return data
        finally:
            pending.set_result(data)
            del self._rendering[path]

    async def _render(self, path: Path, mime_type: str, stat: stat_result, materialize=None) -> bytes | None:
        try:
            async with asyncio.timeout(5), materialize() if materialize else nullcontext(path) as source:
                if self.remote:
                    data = await self.remote.preview(source, mime_type)
                else:
                    result = await run_process(
                        preview_command(self.ffmpeg, source, mime_type),
                        timeout=4,
                        output_limit=PREVIEW_BYTES,
                        resource="compute",
                    )
                    data = result.stdout if result.returncode == 0 else b""
        except (MediaError, OSError, TimeoutError):
            return None
        try:
            actual = path.stat()
        except FileNotFoundError:
            return None
        if (actual.st_mtime_ns, actual.st_size) != (stat.st_mtime_ns, stat.st_size):
            return None
        if data[:4] != b"RIFF" or data[8:12] != b"WEBP":
            data = b""
        self._cached[path] = (stat.st_mtime_ns, stat.st_size, data)
        if len(self._cached) > PREVIEW_LIMIT:
            self._cached.popitem(last=False)
        return data or None

    def forget(self, path: Path) -> None:
        self._cached.pop(path, None)

    def forget_missing(self, owner_folder: Path | None = None) -> None:
        for path in list(self._cached):
            if (owner_folder is None or path.parent == owner_folder) and not path.is_file():
                del self._cached[path]
