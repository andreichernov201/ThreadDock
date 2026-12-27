"""Local worker contract for optional Chat Tools; no arbitrary commands or paths."""

import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

ExtraOperation = Literal["quote", "ocr", "sticker_photo", "sticker_video", "tts", "sound"]
SourceMode = Literal["none", "optional", "required"]
Language = Literal["en", "ru", "en+ru"]

QUOTE_CHARACTERS = 480
AUTHOR_CHARACTERS = 128
TTS_CHARACTERS = 1000
OCR_MAX_BYTES = 16_384
SOUND_SECONDS = 15


@dataclass(frozen=True, slots=True)
class _Spec:
    source: SourceMode
    suffix: str
    maximum: int
    signature: bytes


_SPECS: dict[str, _Spec] = {
    "quote": _Spec("optional", ".webp", 512 * 1024, b"RIFF"),
    "ocr": _Spec("required", "", 0, b""),
    "sticker_photo": _Spec("required", ".webp", 512 * 1024, b"RIFF"),
    "sticker_video": _Spec("required", ".webm", 256 * 1024, b"\x1aE\xdf\xa3"),
    "tts": _Spec("none", ".ogg", 4 * 1024**2, b"OggS"),
    "sound": _Spec("required", ".ogg", 512 * 1024, b"OggS"),
}


def _bounded(value: str, limit: int, *, required: bool = False) -> bool:
    return type(value) is str and (not required or bool(value.strip())) and len(value) <= limit and "\0" not in value


@dataclass(frozen=True, slots=True, repr=False)
class ExtraRequest:
    operation: ExtraOperation
    text: str = ""
    author: str = ""
    language: Language | Literal[""] = ""
    avatar: bool = False

    def __post_init__(self):
        if type(self.operation) is not str or self.operation not in _SPECS:
            raise ValueError("Invalid chat tool operation")
        match self.operation:
            case "quote":
                valid = (
                    _bounded(self.text, QUOTE_CHARACTERS, required=True)
                    and _bounded(self.author, AUTHOR_CHARACTERS, required=True)
                    and self.language == ""
                )
            case "tts":
                valid = (
                    _bounded(self.text, TTS_CHARACTERS, required=True)
                    and self.author == ""
                    and self.language in ("en", "ru")
                )
            case "ocr":
                valid = self.text == self.author == "" and self.language in ("en", "ru", "en+ru")
            case _:
                valid = self.text == self.author == self.language == ""
        if not valid or type(self.avatar) is not bool or (self.avatar and self.operation != "quote"):
            raise ValueError("Invalid chat tool fields")

    @property
    def source(self) -> SourceMode:
        return _SPECS[self.operation].source

    @property
    def needs_source(self) -> bool:
        return self.source == "required" or self.avatar

    @property
    def max_bytes(self) -> int:
        return _SPECS[self.operation].maximum

    def path(self, directory: Path) -> Path:
        suffix = _SPECS[self.operation].suffix
        if not suffix:
            raise ValueError("This chat tool has no file output")
        return directory / ("chat-tool" + suffix)

    def check_source(self, exists: bool) -> None:
        if exists != self.needs_source:
            raise ValueError("Unexpected chat tool input")

    def check_signature(self, prefix: bytes) -> None:
        spec = _SPECS[self.operation]
        if (
            not spec.signature
            or not prefix.startswith(spec.signature)
            or (spec.suffix == ".webp" and prefix[8:12] != b"WEBP")
        ):
            raise ValueError("Invalid chat tool output")

    def encode(self) -> dict[str, str | bool]:
        return {key: getattr(self, key) for key in ("operation", "text", "author", "language", "avatar")}

    @classmethod
    def decode(cls, data: dict) -> "ExtraRequest":
        strings = {"operation", "text", "author", "language"}
        if (
            type(data) is not dict
            or set(data) != strings | {"avatar"}
            or not all(type(data[key]) is str for key in strings)
        ):
            raise ValueError("Invalid chat tool request")
        return cls(**data)


@dataclass(frozen=True, slots=True, repr=False)
class ExtraResult:
    text: str = ""
    path: Path | None = None
    size: int = 0

    def check(self, request: ExtraRequest, directory: Path) -> None:
        if request.operation == "ocr":
            if (
                self.path is not None
                or not isinstance(self.text, str)
                or len(self.text.encode()) > OCR_MAX_BYTES
                or "\0" in self.text
            ):
                raise ValueError("Invalid OCR result")
        elif self.text or self.path != request.path(directory):
            raise ValueError("Invalid chat tool output path")


def encode_request(request: ExtraRequest) -> dict[str, str | bool]:
    return request.encode()


def decode_request(data: dict) -> ExtraRequest:
    return ExtraRequest.decode(data)


def validate_file(request: ExtraRequest, result: ExtraResult) -> None:
    if result.path is None:
        if result.size != 0:
            raise ValueError("Invalid chat tool output size")
        return
    info = result.path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != result.size:
        raise ValueError("Invalid chat tool output file")
    with result.path.open("rb") as stream:
        request.check_signature(stream.read(12))


def decode_result(request: ExtraRequest, body: dict, directory: Path, max_upload_bytes: int) -> ExtraResult:
    if type(body) is not dict or set(body) != {"size", "text"} or type(body["size"]) is not int:
        raise ValueError("Invalid chat tool result")
    size = body["size"]
    if request.operation == "ocr":
        if size != 0:
            raise ValueError("Unexpected OCR file")
        result = ExtraResult(text=body["text"])
    else:
        if not 0 < size <= min(request.max_bytes, max_upload_bytes) or body["text"] != "":
            raise ValueError("Invalid chat tool file size")
        result = ExtraResult(path=request.path(directory), size=size)
    result.check(request, directory)
    return result


def encode_result(
    request: ExtraRequest, result: ExtraResult, directory: Path, max_upload_bytes: int
) -> tuple[dict, list[Path]]:
    result.check(request, directory)
    body = {"size": result.size, "text": result.text}
    decode_result(request, body, directory, max_upload_bytes)
    validate_file(request, result)
    return body, [result.path] if result.path is not None else []
