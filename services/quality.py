"""Pure decisions about stream compatibility and the Telegram upload budget."""

from dataclasses import dataclass
from enum import StrEnum


@dataclass(frozen=True)
class MediaInfo:
    duration: float
    width: int
    height: int
    video_codec: str
    audio_codec: str
    pixel_format: str = ""
    audio_profile: str = ""
    audio_channels: int = 0
    frame_rate: float = 0
    stream_count: int = 0
    video_duration: float = 0
    audio_duration: float = 0
    mp4_metadata_safe: bool = False
    audio_bitrate: int = 0
    transfer: str = ""
    music_tags: tuple[tuple[str, str], ...] = ()
    cover_stream: int | None = None
    frame_count: int = 0

    @property
    def hdr(self) -> bool:
        return self.transfer in {"smpte2084", "arib-std-b67"}

    @property
    def copy_video(self) -> bool:
        return not self.hdr and self.video_codec == "h264" and self.pixel_format in {"yuv420p", "yuvj420p"}

    @property
    def copy_audio(self) -> bool:
        return not self.audio_codec or (
            self.audio_codec == "aac" and self.audio_profile == "LC" and 1 <= self.audio_channels <= 2
        )


class Strategy(StrEnum):
    ORIGINAL = "original"
    MAXIMUM = "maximum"
    BALANCED = "balanced"
    FAST = "fast"
    CONSTRAINED = "constrained"


@dataclass(frozen=True)
class QualityPlan:
    strategy: Strategy
    copy_video: bool
    copy_audio: bool
    video_bitrate: int
    audio_bitrate: int
    bounds: tuple[int, int, int]
    preset: str
    crf: int


def plan_quality(info: MediaInfo, upload_bytes: int, fraction: float, fit: bool, strategy: Strategy) -> QualityPlan:
    """Reserve room for muxing. Always validate the actual output, including copied tracks."""
    budget = int(upload_bytes * 8 * fraction / max(info.duration, 0.001))
    copy_video = info.copy_video and not fit
    reserve = info.audio_bitrate or 128_000
    copy_audio = bool(info.audio_codec and info.copy_audio) and (
        copy_video or ((not fit or info.audio_bitrate > 0) and reserve <= budget - 80_000)
    )
    if copy_video and (not info.audio_codec or copy_audio):
        strategy = Strategy.ORIGINAL
    elif strategy == Strategy.ORIGINAL:
        strategy = Strategy.BALANCED

    audio = 0
    if copy_audio:
        audio = reserve
    elif info.audio_codec:
        preferred = 128_000 if info.audio_channels == 1 else 192_000
        audio = min(preferred, max(64_000, budget // 4))
    available = budget - audio
    short_edge, long_edge = min(info.width, info.height), max(info.width, info.height)
    if available >= 18_000_000 and (short_edge > 1440 or long_edge > 2560):
        # The real transport has sufficient room for a high-resolution encode.
        # The scale filter still caps at source dimensions and never upscales.
        bounds, video = (3840, 2160, 60), min(50_000_000, available)
    elif available >= 8_000_000 and (short_edge > 1080 or long_edge > 1920):
        bounds, video = (2560, 1440, 60), min(25_000_000, available)
    else:
        video = min(12_000_000, available)
        if video < 250_000:
            bounds = 640, 360, 24
        elif video < 600_000:
            bounds = 854, 480, 24
        elif video < 1_500_000:
            bounds = 1280, 720, 30
        else:
            bounds = 1920, 1080, 60

    preset, crf = {
        Strategy.ORIGINAL: ("veryfast", 20),
        Strategy.MAXIMUM: ("medium", 17),
        Strategy.BALANCED: ("veryfast", 19 if info.frame_rate > 30 else 20),
        Strategy.FAST: ("superfast", 20),
        Strategy.CONSTRAINED: ("superfast", 23),
    }[strategy]
    return QualityPlan(strategy, copy_video, copy_audio, video, audio, bounds, preset, crf)
