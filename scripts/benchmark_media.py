"""Measure local video preparation using repeatable, generated media fixtures."""

import argparse
import asyncio
import json
import math
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(os.environ.get("THREDDOCK_BENCH_REPO", Path(__file__).resolve().parents[1]))))

from config import Settings  # noqa: E402
from services.media import MediaTools  # noqa: E402


def ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args], check=True, timeout=90)


def make_fixtures(directory: Path) -> dict[str, Path]:
    fast, remux, transcode = (directory / name for name in ("fast.mp4", "remux.mp4", "transcode.webm"))
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=1280x720:rate=30:duration=6",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=6",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-threads:v",
        "2",
        "-c:a",
        "aac",
        "-movflags",
        "+faststart",
        str(fast),
    )
    ffmpeg("-i", str(fast), "-c", "copy", str(remux))
    ffmpeg(
        "-i", str(fast), "-c:v", "libvpx-vp9", "-cpu-used", "6", "-threads:v", "2", "-c:a", "libopus", str(transcode)
    )
    return {"fast": fast, "remux": remux, "transcode": transcode}


async def benchmark(directory: Path, runs: int, encoder: str) -> dict:
    fixtures = make_fixtures(directory)
    options = {"video_encoder": encoder} if encoder != "libx264" else {}
    tools = MediaTools(Settings(token="", data_dir=directory, **options))
    samples: dict[str, list[float]] = {case: [] for case in fixtures}
    outputs: dict[str, int] = {}
    for run in range(runs + 1):
        for case, source in fixtures.items():
            with tempfile.TemporaryDirectory(dir=directory) as name:
                work = Path(name)
                local = work / source.name
                shutil.copyfile(source, local)
                start = time.perf_counter()
                asset, audio = await tools.compatible_video(local, work)
                elapsed = time.perf_counter() - start
                if not audio or abs(asset.duration - 6) > 0.2:
                    raise ValueError(f"Unexpected output from {case}")
                outputs[case] = asset.path(work).stat().st_size
                if run:
                    samples[case].append(elapsed)
    return {
        case: {
            "runs": runs,
            "p50_ms": round(statistics.median(times) * 1000, 1),
            "p95_ms": round(sorted(times)[math.ceil(runs * 0.95) - 1] * 1000, 1),
            "input_bytes": fixtures[case].stat().st_size,
            "output_bytes": outputs[case],
        }
        for case, times in samples.items()
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=20, help="measured iterations per fixture after one warm-up")
    parser.add_argument("--encoder", choices=("libx264", "h264_nvenc"), default="libx264")
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be positive")
    with tempfile.TemporaryDirectory(prefix="threaddock-media-bench-") as name:
        print(json.dumps(asyncio.run(benchmark(Path(name), args.runs, args.encoder)), indent=2))
