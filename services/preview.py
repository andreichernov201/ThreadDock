"""Fixed, local ffmpeg command for archive previews."""

from pathlib import Path

VIDEO_FORMATS = {"video/mp4": "mov", "video/webm": "matroska"}
PREVIEW_BYTES = 64 * 1024


def preview_command(ffmpeg: str, path: Path, mime_type: str) -> list[str]:
    return [
        ffmpeg,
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
    ]
