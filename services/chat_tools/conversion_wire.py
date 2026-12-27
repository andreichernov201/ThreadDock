"""Strict control records for the optional offline chat conversion operation."""

import re
from dataclasses import asdict, dataclass
from pathlib import Path

from services import media_wire as wire
from services.chat_tools.conversion import ConversionRequest, Output


@dataclass(frozen=True)
class MediaDetails:
    format_name: str
    size: int
    duration: float
    width: int
    height: int
    fps: float
    bitrate: int
    video: str
    audio: str


@dataclass(frozen=True)
class ConversionResult:
    details: MediaDetails
    output: Output | None = None
    path: Path | None = None


def encode_request(request: ConversionRequest) -> dict:
    return {key: value for key, value in asdict(request).items() if value is not None}


def decode_request(params: dict) -> ConversionRequest:
    wire.check(params.keys() <= {"name", "start", "end", "factor", "target_bytes", "quality", "output", "prefer_voice"})
    raw = params.copy()
    raw["name"] = wire.string(raw.get("name"), 12)
    if "quality" in raw:
        raw["quality"] = wire.string(raw["quality"], 8)
    if "output" in raw:
        raw["output"] = Output(wire.string(raw["output"], 6))
    wire.check(all(value is not None for value in raw.values()))
    return ConversionRequest(**raw)


def _token(value: str, limit: int, pattern: str) -> str:
    value = wire.string(value, limit)
    wire.check(re.fullmatch(pattern, value) is not None)
    return value


def decode_details(raw: dict) -> MediaDetails:
    wire.fields(raw, "format_name", "size", "duration", "width", "height", "fps", "bitrate", "video", "audio")
    width, height = (wire.integer(raw[key], 65536) for key in ("width", "height"))
    wire.check(width * height <= 80_000_000)
    return MediaDetails(
        _token(raw["format_name"], 64, r"[a-z0-9_,]+"),
        wire.integer(raw["size"], wire.LIMITS["max_download_bytes"], 1),
        wire.number(raw["duration"], wire.LIMITS["max_duration"] * 4),
        width,
        height,
        wire.number(raw["fps"], 1000),
        wire.integer(raw["bitrate"], 10**12),
        _token(raw["video"], 32, r"[a-z0-9_]*"),
        _token(raw["audio"], 32, r"[a-z0-9_]*"),
    )


def encode_result(result: ConversionResult, limit: int) -> tuple[dict, list[Path]]:
    if result.output is None:
        wire.check(result.path is None)
        return {"details": asdict(result.details), "output": None}, []
    wire.check(result.path is not None)
    wire.check(result.details.size == wire.file_size(result.path, limit))
    return {"details": asdict(result.details), "output": result.output}, [result.path]


def decode_result(
    body: dict, directory: Path, limit: int, request: ConversionRequest, source_size: int
) -> ConversionResult:
    wire.fields(body, "details", "output")
    details = decode_details(body["details"])
    if request.name == "info":
        wire.check(body["output"] is None and details.size == source_size)
        return ConversionResult(details)
    output = Output(wire.string(body["output"], 6))
    wire.check(output in allowed_outputs(request))
    wire.integer(details.size, min(limit, request.target_bytes or limit), 1)
    validate_streams(output, details)
    return ConversionResult(details, output, directory / ("result" + output.suffix))


def validate_streams(output: Output, details: MediaDetails) -> None:
    expected_video, expected_audio = {
        Output.MP4: ("h264", ("", "aac")),
        Output.CIRCLE: ("h264", ("", "aac")),
        Output.WEBM: ("vp9", ("", "opus")),
        Output.GIF: ("gif", ("",)),
        Output.PNG: ("png", ("",)),
        Output.JPG: ("mjpeg", ("",)),
        Output.WEBP: ("webp", ("",)),
        Output.MP3: ("", ("mp3",)),
        Output.M4A: ("", ("aac",)),
        Output.OGG: ("", ("opus",)),
        Output.VOICE: ("", ("opus",)),
        Output.WAV: ("", ("pcm_s16le",)),
        Output.FLAC: ("", ("flac",)),
    }[output]
    wire.check(details.video == expected_video and details.audio in expected_audio)
    if expected_video:
        wire.check(details.width > 0 and details.height > 0)
    else:
        wire.check(details.width == 0 and details.height == 0)
    if output == Output.CIRCLE:
        wire.check(0 < details.width == details.height <= 640 and 0 < details.duration <= 60)


def allowed_outputs(request: ConversionRequest) -> frozenset[Output]:
    if request.output:
        return frozenset({request.output})
    fixed = {
        "video": Output.MP4,
        "round": Output.CIRCLE,
        "voice": Output.VOICE,
        "mp3": Output.MP3,
        "gif": Output.GIF,
        "frame": Output.PNG,
    }
    if request.name in fixed:
        return frozenset({fixed[request.name]})
    return frozenset({Output.MP4, Output.M4A, Output.VOICE})


def check_file(result: ConversionResult) -> None:
    if result.path is None or result.output is None:
        raise ValueError("Missing media result")
    with result.path.open("rb") as stream:
        header = stream.read(16)
    match result.output:
        case Output.MP4 | Output.M4A | Output.CIRCLE:
            valid = len(header) >= 12 and header[4:8] == b"ftyp"
        case Output.VOICE | Output.OGG:
            valid = header.startswith(b"OggS")
        case Output.MP3:
            valid = bool(header.startswith(b"ID3") or len(header) >= 2 and header[0] == 255 and header[1] & 224 == 224)
        case Output.GIF:
            valid = header.startswith((b"GIF87a", b"GIF89a"))
        case Output.PNG:
            valid = header.startswith(b"\x89PNG\r\n\x1a\n")
        case Output.JPG:
            valid = header.startswith(b"\xff\xd8\xff")
        case Output.WEBP:
            valid = header[:4] == b"RIFF" and header[8:12] == b"WEBP"
        case Output.WAV:
            valid = header[:4] == b"RIFF" and header[8:12] == b"WAVE"
        case Output.WEBM:
            valid = header.startswith(b"\x1a\x45\xdf\xa3")
        case Output.FLAC:
            valid = header.startswith(b"fLaC")
    wire.check(valid)
