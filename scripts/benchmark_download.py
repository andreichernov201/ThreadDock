"""Benchmark download orchestration with synthetic latency and no network or Telegram."""

import argparse
import asyncio
import json
import math
import statistics
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace


def timing(samples: list[float]) -> dict:
    ordered = sorted(samples)
    return {
        "median_ms": round(statistics.median(ordered) * 1000, 2),
        "p95_ms": round(ordered[math.ceil(0.95 * len(ordered)) - 1] * 1000, 2),
    }


async def measure(rounds: int, delay: float) -> dict:
    from config import Settings
    from core.models import Asset
    from services.gallery import GalleryAdapter
    from services.links import normalize_url
    from services.media import MediaInfo
    from services.pipeline import MediaPipeline
    from storage.database import Database

    canonical = normalize_url("https://www.tiktok.com/@fixture/video/123")
    short = "https://vt.tiktok.com/fixture/"
    post = normalize_url("https://www.reddit.com/comments/abc/")
    entries = [(f"https://cdn.example/image/{index}", {"extension": "jpg", "type": "image"}) for index in range(8)]
    gallery_samples = []
    alias_samples = []
    video_downloads = 0
    open_requests = 0
    peak_requests = 0

    async def get_image(url, limit, *, destination, **kwargs):
        nonlocal open_requests, peak_requests
        open_requests += 1
        peak_requests = max(peak_requests, open_requests)
        try:
            await asyncio.sleep(delay)
            destination.write_bytes(b"synthetic image")
        finally:
            open_requests -= 1

    async def probe(path):
        return MediaInfo(0, 100, 100, "mjpeg", "")

    async def photo(path, _directory, **kwargs):
        return Asset(path.name, "photo")

    async def resolve(_link):
        await asyncio.sleep(delay)
        return canonical

    async def direct(_link, _directory):
        return None

    async def download(_link, directory):
        nonlocal video_downloads
        video_downloads += 1
        await asyncio.sleep(delay * 2)
        source = directory / "source.mp4"
        source.write_bytes(b"synthetic source")
        return source, "Fixture"

    async def convert(_source, directory):
        target = directory / "video.mp4"
        target.write_bytes(b"synthetic video")
        return Asset(target.name, "video", 1, 320, 240), True

    for _ in range(rounds):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            settings = Settings(token="fixture", data_dir=root, min_free_bytes=1, max_download_bytes=1024**2)
            gallery = GalleryAdapter(
                settings, SimpleNamespace(get=get_image), SimpleNamespace(probe=probe, photo=photo)
            )
            album = root / "album"
            album.mkdir()
            started = time.monotonic()
            result = await gallery.render_entries(post, album, entries)
            gallery_samples.append(time.monotonic() - started)
            if len(result.originals) != len(entries):
                raise RuntimeError("Incomplete gallery fixture")

            database = Database(root / "jobs.sqlite3", root)
            try:
                pipeline = MediaPipeline(settings, database, None)
                pipeline.local.comments.resolve = resolve
                pipeline.local.photos.download = direct
                pipeline.local.video.download = download
                pipeline.local.tools.compatible_video = convert
                await pipeline.fetch(canonical.url)
                started = time.monotonic()
                await pipeline.fetch(short)
                alias_samples.append(time.monotonic() - started)
            finally:
                database.close()

    return {
        "rounds": rounds,
        "synthetic_http_delay_ms": delay * 1000,
        "gallery_eight_assets": {**timing(gallery_samples), "peak_downloads": peak_requests},
        "short_link_after_warm_canonical_cache": {
            **timing(alias_samples),
            "additional_video_downloads": video_downloads - rounds,
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--rounds", type=int, default=20)
    parser.add_argument("--latency-ms", type=float, default=25)
    args = parser.parse_args()
    if args.rounds < 1 or args.latency_ms < 0 or not math.isfinite(args.latency_ms):
        parser.error("Use positive rounds and finite, nonnegative latency")
    sys.path.insert(0, str(args.checkout.resolve()))
    print(json.dumps(asyncio.run(measure(args.rounds, args.latency_ms / 1000)), indent=2))


if __name__ == "__main__":
    main()
