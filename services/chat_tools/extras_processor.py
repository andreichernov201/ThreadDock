"""Offline implementation of bounded, cancellable Chat Tools transformations."""

import json
import shutil
import sys
from pathlib import Path

from core import texts as T
from core.errors import MediaError
from services.chat_tools.extra_wire import OCR_MAX_BYTES, SOUND_SECONDS, ExtraRequest, ExtraResult, validate_file
from services.processes import directory_size, run_process

_WORKSPACE = Path(__file__).resolve().parents[2]
# Files arrive from getFile, and decoding occurs without egress. Never treat a
# local attachment as a playlist that is allowed to read neighboring files.
_CONTAINERS = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,ogg,mp3,wav,aac,flac,avi,mpegts,mpeg,asf,gif,amr,aiff,ac3"
_INPUT_LIMITS = ["-max_pixels", "16000000", "-max_streams", "32"]
_OCR_LANGUAGES = {"en": "eng", "ru": "rus", "en+ru": "eng+rus"}
_SPEECH_LANGUAGES = {"en": "en-us", "ru": "ru"}


def _error(code: str) -> MediaError:
    # The transport exposes only these fixed codes, never process output.
    return MediaError(T.DOWNLOAD_UNAVAILABLE, code=code)


def _binary(name: str) -> str:
    if executable := shutil.which(name):
        return executable
    raise _error("encoder_unavailable")


def _inputs(source: Path) -> list[str]:
    return ["-protocol_whitelist", "file,pipe", "-format_whitelist", _CONTAINERS, *_INPUT_LIMITS, "-i", str(source)]


async def _run(settings, command: list[str], directory: Path, *, output_limit: int = 32_768, extra_bytes: int = 2**20):
    return await run_process(
        command,
        timeout=min(60, settings.process_timeout),
        cwd=_WORKSPACE,
        output_limit=output_limit,
        watch_directory=directory,
        max_disk_bytes=directory_size(directory) + extra_bytes,
        resource="compute",
    )


async def _render(settings, request: ExtraRequest, source: Path | None, directory: Path) -> None:
    control = directory / "chat-image.json"
    with control.open("x", encoding="utf-8") as output:
        json.dump(request.encode(), output, ensure_ascii=False)
    try:
        command = [sys.executable, "-B", "-m", "services.chat_tools.extra_render", str(control)]
        if source is not None:
            command.extend(("--source", str(source)))
        if request.operation == "ocr":
            maximum = 16_000_000 + 4096
        else:
            maximum = 2 * request.max_bytes
        result = await _run(settings, command, directory, extra_bytes=maximum)
    finally:
        control.unlink(missing_ok=True)
    if result.returncode:
        raise _error(
            "encoder_unavailable"
            if result.returncode == 2 or b"No module named 'PIL'" in result.stderr
            else "invalid_image"
        )


async def _ocr(settings, request: ExtraRequest, directory: Path) -> ExtraResult:
    command = _binary("tesseract")
    available = await _run(settings, [command, "--list-langs"], directory)
    language = _OCR_LANGUAGES[request.language]
    models = set(available.stdout.decode("utf-8", errors="replace").splitlines())
    if available.returncode or not set(language.split("+")).issubset(models):
        raise _error("encoder_unavailable")
    result = await _run(
        settings,
        [command, str(directory / "ocr-input.pgm"), "stdout", "-l", language, "--psm", "3", "quiet"],
        directory,
        output_limit=OCR_MAX_BYTES,
    )
    if result.returncode:
        raise _error("invalid_image")
    text = result.stdout.decode("utf-8").replace("\f", "\n").replace("\0", "").strip()
    return ExtraResult(text=text)


async def _voice(settings, source: Path, directory: Path, target: Path, *, seconds: int | None = None):
    command = [
        settings.ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-max_alloc",
        "67108864",
        "-threads",
        "1",
        *_inputs(source),
    ]
    if seconds is not None:
        command.extend(("-t", str(seconds)))
    command.extend(
        (
            "-map",
            "0:a:0",
            "-vn",
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-c:a",
            "libopus",
            "-application",
            "voip",
            "-ac",
            "1",
            "-ar",
            "48000",
            "-b:a",
            "48k",
            "-f",
            "ogg",
            str(target),
        )
    )
    result = await _run(settings, command, directory, extra_bytes=4 * 1024**2)
    if result.returncode or not target.is_file():
        raise _error("no_audio" if seconds is not None else "conversion_failed")


async def _speech(settings, request: ExtraRequest, directory: Path, target: Path):
    engine = _binary("espeak-ng")
    words, pcm = directory / "speech.txt", directory / "speech.wav"
    with words.open("x", encoding="utf-8") as output:
        output.write(request.text)
    try:
        result = await _run(
            settings,
            [
                engine,
                "-b",
                "1",
                "-v",
                _SPEECH_LANGUAGES[request.language],
                "-s",
                "165",
                "-f",
                str(words),
                "-w",
                str(pcm),
            ],
            directory,
            extra_bytes=12 * 1024**2,
        )
        if result.returncode or not pcm.is_file():
            raise _error("encoder_unavailable")
        await _voice(settings, pcm, directory, target)
    finally:
        words.unlink(missing_ok=True)
        pcm.unlink(missing_ok=True)


async def _video_sticker(settings, request: ExtraRequest, source: Path, directory: Path) -> None:
    target = request.path(directory)
    video_filter = (
        "fps=24,scale=512:512:force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1,"
        "format=yuva420p,pad=512:512:(ow-iw)/2:(oh-ih)/2:color=0x00000000"
    )
    for quality in (35, 44, 54):
        result = await _run(
            settings,
            [
                settings.ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-filter_threads",
                "1",
                "-max_alloc",
                "67108864",
                "-threads",
                "1",
                *_inputs(source),
                "-map",
                "0:v:0",
                "-an",
                "-sn",
                "-dn",
                "-map_metadata",
                "-1",
                "-map_chapters",
                "-1",
                "-t",
                "3",
                "-vf",
                video_filter,
                "-c:v",
                "libvpx-vp9",
                "-pix_fmt",
                "yuva420p",
                "-b:v",
                "0",
                "-crf",
                str(quality),
                "-deadline",
                "good",
                "-cpu-used",
                "4",
                "-threads",
                "1",
                "-auto-alt-ref",
                "0",
                "-f",
                "webm",
                str(target),
            ],
            directory,
            extra_bytes=2**20,
        )
        if result.returncode:
            raise _error("invalid_media")
        if target.is_file() and 0 < target.stat().st_size <= request.max_bytes:
            return
        target.unlink(missing_ok=True)
    raise _error("file_too_large")


async def process_extra(settings, request: ExtraRequest, source: Path | None, directory: Path) -> ExtraResult:
    request.check_source(source is not None)
    target = None if request.operation == "ocr" else request.path(directory)
    match request.operation:
        case "quote" | "sticker_photo" | "ocr":
            await _render(settings, request, source, directory)
            if target is None:
                return await _ocr(settings, request, directory)
        case "sticker_video":
            assert source is not None
            await _video_sticker(settings, request, source, directory)
        case "tts":
            assert target is not None
            await _speech(settings, request, directory, target)
        case "sound":
            assert source is not None and target is not None
            await _voice(settings, source, directory, target, seconds=SOUND_SECONDS)
    if target is None or not target.is_file():
        raise _error("invalid_output")
    size = target.stat().st_size
    if not 0 < size <= min(settings.max_upload_bytes, request.max_bytes):
        raise _error("file_too_large")
    result = ExtraResult(path=target, size=size)
    validate_file(request, result)
    return result
