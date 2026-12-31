"""One anonymous public job inside the node sandbox. No credentials or database."""

import asyncio
import hashlib
import json
import logging
import os
import shutil
import stat
import struct
import sys
import tempfile
from pathlib import Path

from core.errors import MediaError
from services import media_wire as wire
from services.links import normalize_url
from services.processes import process_limits
from services.render_nodes import fetch_failure_marker, public_target
from worker.server import execute
from worker.settings import WorkerSettings

MIB = 1024**2
HEADROOM = 64 * MIB


def limits_for_node(offered, directory, policy):
    offered = wire.fields(offered, *wire.LIMITS)
    limits = {
        name: min(wire.integer(offered[name], maximum, 1), getattr(policy, name))
        for name, maximum in wire.LIMITS.items()
    }
    # A source, its result and intermediate work share the service tmpfs.
    free = shutil.disk_usage(directory).free - HEADROOM
    wire.check(free > 0)
    limits["max_download_bytes"] = min(limits["max_download_bytes"], free // 2)
    limits["max_upload_bytes"] = min(limits["max_upload_bytes"], free // 2)
    wire.check(min(limits.values()) > 0)
    return limits


async def prepare(payload: bytes, directory: Path):
    wire.check(len(payload) <= 8192)
    body = wire.fields(wire.parse_json(payload), "params", "limits")
    params = body["params"]
    wire.check(isinstance(params, dict))
    keys = ["url", "photo_seconds", "live_limit", "prefer_tiktok_page"]
    if "slideshow" in params:
        wire.flag(params["slideshow"])
        keys.append("slideshow")
    wire.fields(params, *keys)
    wire.integer(params["photo_seconds"], 10)
    wire.integer(params["live_limit"], 10)
    wire.flag(params["prefer_tiktok_page"])
    link = normalize_url(wire.string(params["url"], 2048))
    wire.check(public_target(link) == params["url"])
    # The host, not the VPS, owns the ceiling. Final transport limits are also checked by Core.
    policy = WorkerSettings(max_download_bytes=2_000_000_000, max_upload_bytes=2_000_000_000)
    settings = WorkerSettings(
        **limits_for_node(body["limits"], directory, policy), threads=3, video_encoder="h264_nvenc"
    )
    with process_limits(network=1, compute=1):
        return await execute(settings, "prepare", params, directory)


class Progress(logging.Handler):
    def __init__(self):
        super().__init__()
        self.sequence = 0

    def emit(self, record):
        if record.getMessage().startswith("media_stage "):
            self.sequence += 1


async def track_progress(task, directory, stream, stages):
    previous = None
    while not task.done():
        done, _ = await asyncio.wait([task], timeout=2)
        if done:
            break
        # The directory is a private tmpfs; free blocks include buffered ffmpeg
        # output and downloads without following untrusted sandbox filenames.
        state = (stages.sequence, shutil.disk_usage(directory).free)
        if state != previous:
            stream.write(struct.pack("!I", 0))
            stream.flush()
            previous = state


async def run(payload, work, stream):
    stages = Progress()
    logger = logging.getLogger("services.media_stages")
    logger.addHandler(stages)
    logger.setLevel(logging.INFO)
    task = asyncio.create_task(prepare(payload, work))
    try:
        await track_progress(task, work, stream, stages)
        return await task
    finally:
        logger.removeHandler(stages)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def send_body(path, length, stream):
    digest = hashlib.sha256()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        current = os.fstat(fd)
        # A compatible public MP4 can be hardlinked to its original inside this
        # job's tmpfs. The host-side render result is checked separately.
        wire.check(stat.S_ISREG(current.st_mode) and current.st_size == length)
        while length:
            data = source.read(min(length, wire.CHUNK))
            wire.check(data)
            digest.update(data)
            stream.write(data)
            length -= len(data)
    stream.write(digest.digest())


def main():
    stream = sys.stdout.buffer
    with tempfile.TemporaryDirectory() as work:
        try:
            result, paths = asyncio.run(run(sys.stdin.buffer.read(8193), Path(work), stream))
        except MediaError as error:
            # No exception text or arbitrary provider result crosses the bridge.
            marker = fetch_failure_marker(wire.error_code(error.code))
            stream.write(struct.pack("!I", 1) + marker)
            stream.flush()
            return
        header = json.dumps(result, allow_nan=False).encode()
        wire.check(len(header) <= wire.HEADER_LIMIT)
        stream.write(struct.pack("!I", len(header)) + header)
        for path, (_, length) in zip(paths, result["files"], strict=True):
            send_body(path, length, stream)
        stream.flush()


if __name__ == "__main__":
    main()
