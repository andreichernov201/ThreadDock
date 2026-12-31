"""One anonymous public preparation inside the node sandbox. No credentials or DB."""

import asyncio
import hashlib
import json
import struct
import sys
import tempfile
from pathlib import Path

from services import media_wire as wire
from services.links import normalize_url
from services.processes import process_limits
from services.render_nodes import public_target
from worker.server import execute
from worker.settings import WorkerSettings


async def prepare(payload: bytes, directory: Path):
    wire.check(len(payload) <= 8192)
    body = wire.fields(json.loads(payload), "params", "limits")
    params = wire.fields(body["params"], "url", "photo_seconds", "live_limit", "prefer_tiktok_page")
    wire.integer(params["photo_seconds"], 10)
    wire.integer(params["live_limit"], 10)
    wire.flag(params["prefer_tiktok_page"])
    link = normalize_url(wire.string(params["url"], 2048))
    wire.check(public_target(link) == params["url"])
    limits = wire.fields(body["limits"], *wire.LIMITS)
    wire.check(wire.integer(limits["max_download_bytes"], 2_000_000_000, 1))
    wire.check(wire.integer(limits["max_duration"], 86400, 1))
    settings = WorkerSettings(
        **{key: wire.integer(limits[key], maximum, 1) for key, maximum in wire.LIMITS.items()},
        threads=3,
        video_encoder="h264_nvenc",
    )
    with process_limits(network=1, compute=1):
        return await execute(settings, "prepare", params, directory)


def main():
    with tempfile.TemporaryDirectory() as work:
        result, paths = asyncio.run(prepare(sys.stdin.buffer.read(8193), Path(work)))
        header = json.dumps(result, allow_nan=False).encode()
        wire.check(len(header) <= wire.HEADER_LIMIT)
        stream = sys.stdout.buffer
        stream.write(struct.pack("!I", len(header)) + header)
        for path in paths:
            digest = hashlib.sha256()
            with path.open("rb") as source:
                while data := source.read(wire.CHUNK):
                    digest.update(data)
                    stream.write(data)
            stream.write(digest.digest())
        stream.flush()


if __name__ == "__main__":
    main()
