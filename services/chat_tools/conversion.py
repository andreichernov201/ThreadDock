"""Private chat media contract. No Telegram types, paths in requests, or FFmpeg arguments."""

import math
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import ClassVar


class Output(StrEnum):
    MP4 = "mp4"
    CIRCLE = "circle"
    MP3 = "mp3"
    M4A = "m4a"
    OGG = "ogg"
    VOICE = "voice"
    GIF = "gif"
    PNG = "png"
    JPG = "jpg"
    WEBP = "webp"
    WEBM = "webm"
    WAV = "wav"
    FLAC = "flac"

    @property
    def suffix(self) -> str:
        return "." + {Output.CIRCLE: "mp4", Output.VOICE: "ogg"}.get(self, self.value)


CONVERSION_FORMATS = frozenset(Output) - {Output.CIRCLE, Output.VOICE}
COMMANDS = frozenset(
    {
        "reverse",
        "round",
        "video",
        "voice",
        "mp3",
        "gif",
        "compress",
        "trim",
        "info",
        "speed",
        "volume",
        "frame",
        "convert",
    }
)
MAX_POSITION = 1_000_000_000
MAX_OUTPUT_BYTES = 2_000_000_000


@dataclass(frozen=True)
class ConversionRequest:
    name: str
    start: float | None = None
    end: float | None = None
    factor: float | None = None
    target_bytes: int | None = None
    quality: str | None = None
    output: Output | None = None
    prefer_voice: bool = False

    _fields: ClassVar[dict[str, frozenset[str]]] = {
        "round": frozenset({"start", "end"}),
        "trim": frozenset({"start", "end"}),
        "frame": frozenset({"start"}),
        "gif": frozenset({"start", "end"}),
        "speed": frozenset({"factor"}),
        "volume": frozenset({"factor"}),
        "compress": frozenset({"target_bytes", "quality"}),
        "convert": frozenset({"output"}),
    }

    def __post_init__(self):
        if self.name not in COMMANDS or type(self.prefer_voice) is not bool:
            raise ValueError("Invalid media operation")
        parameters = set(self._fields.get(self.name, ()))
        if any(
            getattr(self, field) is not None and field not in parameters
            for field in ("start", "end", "factor", "target_bytes", "quality", "output")
        ):
            raise ValueError("Unexpected media parameter")
        for value in (self.start, self.end):
            if value is not None and (
                type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= MAX_POSITION
            ):
                raise ValueError("Invalid timestamp")
        if self.end is not None and (self.start is None or self.end <= self.start):
            raise ValueError("Invalid range")
        if self.name == "trim" and self.end is None:
            raise ValueError("Missing range")
        if self.name in {"round", "gif"} and (self.start is None) != (self.end is None):
            raise ValueError("Incomplete range")
        if self.name == "frame" and self.start is None:
            raise ValueError("Missing frame position")
        if self.name in {"speed", "volume"}:
            low, high = (0.25, 4) if self.name == "speed" else (0, 10)
            if type(self.factor) not in (int, float) or not low <= self.factor <= high:
                raise ValueError("Invalid scale")
        if self.name == "convert" and (not isinstance(self.output, Output) or self.output not in CONVERSION_FORMATS):
            raise ValueError("Unsupported output format")
        if self.target_bytes is not None and (
            type(self.target_bytes) is not int or not 128_000 <= self.target_bytes <= MAX_OUTPUT_BYTES
        ):
            raise ValueError("Invalid target size")
        if self.quality is not None and (
            self.quality not in {"high", "medium", "low"} or self.target_bytes is not None
        ):
            raise ValueError("Invalid quality")

    @classmethod
    def parse(cls, name: str, arguments: str) -> "ConversionRequest":
        if len(arguments) > 160:
            raise ValueError("Invalid media arguments")
        terms = arguments.split()
        match name:
            case "trim" | "round" | "gif" if len(terms) == 2:
                return cls(name, start=_timestamp(terms[0]), end=_timestamp(terms[1]))
            case "frame" if len(terms) <= 1:
                return cls(name, start=_timestamp(terms[0]) if terms else 0)
            case "speed" if len(terms) == 1 and re.fullmatch(r"[0-9]{1,2}(?:[.,][0-9]{1,3})?x?", terms[0]):
                return cls(name, factor=float(terms[0].removesuffix("x").replace(",", ".")))
            case "volume" if len(terms) == 1 and re.fullmatch(r"[0-9]{1,4}(?:[.,][0-9]{1,2})?%", terms[0]):
                return cls(name, factor=float(terms[0][:-1].replace(",", ".")) / 100)
            case "compress" if terms:
                target = "".join(terms).lower().replace(",", ".")
                if target in {"high", "medium", "low"}:
                    return cls(name, quality=target)
                if value := re.fullmatch(r"([0-9]{1,4}(?:\.[0-9]{1,3})?)(mb|m|мб)?", target):
                    return cls(name, target_bytes=round(float(value[1]) * 1_000_000))
            case "convert" if len(terms) == 1:
                format_ = terms[0].lower()
                return cls(name, output=Output({"jpeg": "jpg"}.get(format_, format_)))
            case _:
                if not terms:
                    return cls(name)
        raise ValueError("Invalid media arguments")


def _timestamp(value: str) -> float:
    if not re.fullmatch(r"[0-9]{1,5}(?::[0-9]{2}){0,2}(?:[.,][0-9]{1,3})?", value):
        raise ValueError("Invalid time")
    *hours_or_minutes, seconds = value.replace(",", ".").split(":")
    result = float(seconds)
    if hours_or_minutes and (result >= 60 or (len(hours_or_minutes) == 2 and int(hours_or_minutes[-1]) >= 60)):
        raise ValueError("Invalid time")
    for step, unit in enumerate(reversed(hours_or_minutes), 1):
        result += int(unit) * 60**step
    return result
