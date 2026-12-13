"""Offline video-only codec comparison. Run as python -m scripts.benchmark_quality."""

import argparse
import re
import subprocess
import tempfile
import time
from pathlib import Path

from config import Settings
from services.media import MediaInfo, MediaTools
from services.quality import Strategy


def ffmpeg(*args: str) -> str:
    return subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-y", "-threads", "2", *args],
        capture_output=True,
        timeout=120,
        check=True,
        text=True,
    ).stderr


def compare(directory: Path, width: int, height: int, fps: int, nvenc: bool, vaapi: bool) -> None:
    raw = str(directory / "original.mkv")
    target = directory / "encoded.mp4"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size={width}x{height}:rate={fps}:duration=3",
        "-c:v",
        "ffv1",
        "-threads:v",
        "2",
        raw,
    )
    info = MediaInfo(3, width, height, "ffv1", "", frame_rate=fps)
    tools = MediaTools(Settings(token="", data_dir=directory))
    tools.encoder_threads = 2
    variants = [strategy.value for strategy in Strategy if strategy != Strategy.ORIGINAL]
    if nvenc:
        variants.append("nvenc")
    if vaapi:
        variants.append("vaapi")
    for mode in variants:
        if mode == "vaapi":
            args = [
                "-vaapi_device",
                "/dev/dri/renderD128",
                "-i",
                raw,
                "-vf",
                "format=nv12,hwupload",
                "-c:v",
                "h264_vaapi",
                "-qp",
                "20",
            ]
        else:
            tools.strategy = Strategy.BALANCED if mode == "nvenc" else Strategy(mode)
            args = ["-i", raw, *tools._transcode_options(info, False, 0.9, mode == "nvenc")]
        start = time.monotonic()
        try:
            ffmpeg(*args, "-movflags", "+faststart", str(target))
        except subprocess.CalledProcessError:
            if mode not in ("nvenc", "vaapi"):
                raise
            print(mode, "hardware encode failed")
            continue
        elapsed = time.monotonic() - start
        metrics = ffmpeg(
            "-i",
            raw,
            "-i",
            str(target),
            "-filter_complex",
            "[0:v]settb=AVTB,setpts=N*1000000/FRAME_RATE[a0];[a0]split[a][b];[1:v]settb=AVTB,setpts=N*1000000/FRAME_RATE[b0];[b0]split[c][d];[a][c]ssim;[b][d]psnr",
            "-f",
            "null",
            "-",
        )
        ssim = re.search(r"All:([0-9.]+)", metrics).group(1)
        psnr = re.search(r"average:([0-9.]+)", metrics).group(1)
        print(f"{width}x{height}@{fps} {mode} {elapsed:.3f}s {target.stat().st_size} bytes SSIM={ssim} PSNR={psnr}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nvenc", action="store_true")
    parser.add_argument("--vaapi", action="store_true")
    options = parser.parse_args()
    with tempfile.TemporaryDirectory() as root:
        for dimensions in ((1280, 720, 30), (360, 640, 60)):
            compare(Path(root), *dimensions, options.nvenc, options.vaapi)
