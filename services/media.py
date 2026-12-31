"""Local-only FFmpeg operations: probe, compatible MP4, audio and slideshows."""

import errno
import json
import logging
import math
import os
import re
import tempfile
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import BinaryIO

from config import Settings
from core import texts as T
from core.errors import MediaError
from core.models import Asset, MediaBundle, RenderOptions
from core.scheduling import Estimate
from services.image_formats import complete_image_container, image_format
from services.media_stages import media_stage
from services.processes import run_process
from services.quality import MediaInfo, Strategy, plan_quality

logger = logging.getLogger(__name__)
MAX_FRAME_PIXELS = 80_000_000
LOCAL_INPUT = ["-protocol_whitelist", "file,pipe,crypto", "-max_pixels", str(MAX_FRAME_PIXELS)]
VIDEO_MAP = ["-map", "0:V:0", "-map", "0:a:0?", "-sn", "-dn"]
STRICT_DECODE = ["-xerror", "-abort_on", "empty_output_stream"]
MP4_BRANDS = {b"isom", b"iso2", b"iso4", b"iso5", b"iso6", b"mp41", b"mp42", b"avc1"}
MP4_CONTAINERS = {
    b"moov": {b"mvhd", b"trak", b"udta"},
    b"trak": {b"tkhd", b"edts", b"mdia"},
    b"edts": {b"elst"},
    b"mdia": {b"mdhd", b"hdlr", b"minf"},
    b"minf": {b"vmhd", b"smhd", b"dinf", b"stbl"},
    b"dinf": {b"dref"},
    b"stbl": {b"stsd", b"stts", b"stss", b"ctts", b"stsc", b"stsz", b"stco", b"co64", b"sgpd", b"sbgp"},
    b"stsd": {b"avc1", b"avc3", b"mp4a"},
    b"avc1": {b"avcC", b"pasp", b"btrt", b"colr", b"clap", b"fiel"},
    b"avc3": {b"avcC", b"pasp", b"btrt", b"colr", b"clap", b"fiel"},
    b"mp4a": {b"esds", b"btrt"},
    b"udta": {b"meta"},
    b"meta": {b"hdlr", b"ilst"},
    b"ilst": {b"\xa9too"},
    b"\xa9too": {b"data"},
}
MP4_BOX_HEADERS = {b"meta": 4, b"stsd": 8, b"avc1": 78, b"avc3": 78, b"mp4a": 28}
MUSIC_TAGS = {
    "title": "title",
    "tracktitle": "title",
    "artist": "artist",
    "album": "album",
    "album_artist": "album_artist",
    "albumartist": "album_artist",
    "date": "date",
    "year": "date",
    "genre": "genre",
    "composer": "composer",
    "track": "track",
    "tracknumber": "track",
    "disc": "disc",
    "discnumber": "disc",
    "copyright": "copyright",
}
LOCAL_MP4_REFERENCE = bytes.fromhex("00000000 00000001 0000000C 75726C20 00000001")


def _duration(value: str | None) -> float:
    duration = float(value) if value and value != "N/A" else 0.0
    if not math.isfinite(duration) or duration < 0:
        raise ValueError
    return duration


def _frame_rate(value: str) -> float:
    """FFprobe reports unknown stream frame rates as 0/0."""
    try:
        numerator, denominator = value.split("/", 1)
        return max(0, int(numerator) / int(denominator))
    except (AttributeError, ValueError, ZeroDivisionError):
        return 0


def _music_tags(*sources: dict[str, str]) -> tuple[tuple[str, str], ...]:
    tags = {}
    for source in sources:
        for key, value in source.items():
            name = MUSIC_TAGS.get(key.casefold())
            if not name or not isinstance(value, str) or name in tags:
                continue
            value = " ".join(value.split())
            if not value or len(value) > 512 or any(not char.isprintable() for char in value):
                continue
            if name in {"track", "disc"} and not re.fullmatch(r"[1-9][0-9]{0,3}(?:/[1-9][0-9]{0,3})?", value):
                continue
            tags[name] = value
    return tuple(sorted(tags.items()))


def _cover_stream(streams: list[dict]) -> int | None:
    for stream in streams:
        if stream.get("codec_name") not in {"mjpeg", "png"} or not stream.get("disposition", {}).get("attached_pic"):
            continue
        index = stream.get("index")
        width, height = stream.get("width"), stream.get("height")
        if type(index) is int and 0 <= index < 64 and all(type(n) is int and 1 <= n <= 2048 for n in (width, height)):
            return index
    return None


def parse_probe(payload: bytes) -> MediaInfo:
    try:
        data = json.loads(payload)
        streams = data.get("streams", [])
        video = next(
            (
                stream
                for stream in streams
                if stream.get("codec_type") == "video" and not stream.get("disposition", {}).get("attached_pic")
            ),
            {},
        )
        audio = next((stream for stream in streams if stream.get("codec_type") == "audio"), {})
        container = data.get("format", {})
        tags = container.get("tags", {})
        video_duration = _duration(video.get("duration"))
        audio_duration = _duration(audio.get("duration"))
        return MediaInfo(
            _duration(container.get("duration")) or video_duration or audio_duration,
            int(video.get("width", 0)),
            int(video.get("height", 0)),
            video.get("codec_name", ""),
            audio.get("codec_name", ""),
            pixel_format=video.get("pix_fmt", ""),
            audio_profile=audio.get("profile", ""),
            audio_channels=int(audio.get("channels", 0)),
            frame_rate=_frame_rate(video.get("avg_frame_rate", "")),
            stream_count=len(streams),
            frame_count=int(video.get("nb_frames") or 0) if video.get("nb_frames") != "N/A" else 0,
            audio_bitrate=max(0, int(audio.get("bit_rate") or 0)) if audio.get("bit_rate") != "N/A" else 0,
            transfer=video.get("color_transfer", ""),
            music_tags=_music_tags(tags, audio.get("tags", {})) if audio and not video else (),
            cover_stream=_cover_stream(streams) if audio and not video else None,
            video_duration=video_duration,
            audio_duration=audio_duration,
            mp4_metadata_safe=(
                "mp4" in container.get("format_name", "").split(",")
                and not tags.keys() - {"major_brand", "minor_version", "compatible_brands", "encoder"}
                and bool(re.fullmatch(r"(?:Lavf[0-9.]+)?", tags.get("encoder", "")))
            ),
        )
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as error:
        raise MediaError(T.SERVICES_MEDIA_PROBE_FAILED, code="invalid_media") from error


def _mp4_boxes(file: BinaryIO, start: int, end: int) -> Iterator[tuple[bytes, int, int]]:
    """Read bounded box headers without loading the MP4 or its media data."""
    count = 0
    while start < end:
        count += 1
        if count > 64 or end - start < 8:
            raise ValueError
        file.seek(start)
        header = file.read(8)
        size, kind = int.from_bytes(header[:4]), header[4:]
        overhead = 8
        if size == 1:
            size = int.from_bytes(file.read(8))
            overhead = 16
        if size < overhead or start + size > end:
            raise ValueError
        yield kind, start + overhead, start + size
        start += size


def _plain_mp4_metadata(file: BinaryIO, kind: bytes, start: int, end: int) -> bool:
    if kind == b"dref":
        file.seek(start)
        return end - start == len(LOCAL_MP4_REFERENCE) and file.read(len(LOCAL_MP4_REFERENCE)) == LOCAL_MP4_REFERENCE
    if kind == b"data":
        file.seek(start)
        return end - start <= 40 and bool(re.fullmatch(rb"\x00\x00\x00\x01\x00{4}Lavf[0-9.]+", file.read(end - start)))
    header = MP4_BOX_HEADERS.get(kind, 0)
    if kind == b"stsd":
        file.seek(start)
        if file.read(8) != bytes.fromhex("00000000 00000001"):
            return False
    elif kind in {b"avc1", b"avc3", b"mp4a"}:
        file.seek(start)
        if file.read(8) != bytes.fromhex("00000000 0000 0001"):
            return False
    elif kind in {b"sgpd", b"sbgp"}:
        file.seek(start + 4)
        return end - start >= 8 and file.read(4) in {b"roll", b"prol", b"rap "}
    children = MP4_CONTAINERS.get(kind)
    if children is None:
        return True
    start += header
    if start >= end:
        return False
    boxes = list(_mp4_boxes(file, start, end))
    box_types = [child for child, _, _ in boxes]
    if kind == b"stsd" and len(box_types) != 1:
        return False
    track_count = box_types.count(b"trak")
    if track_count > 2 or len(set(box_types)) != len(box_types) - max(0, track_count - 1):
        return False
    return all(child in children and _plain_mp4_metadata(file, child, left, right) for child, left, right in boxes)


def _faststart_mp4(path: Path, size: int) -> bool:
    """Pass through only a flat, self-contained MP4 with standard track metadata."""
    try:
        with path.open("rb") as file:
            boxes = list(_mp4_boxes(file, 0, size))
            # Padding with a payload is removed by the normal remux path.
            if any(kind == b"free" and start != end for kind, start, end in boxes):
                return False
            boxes = [(kind, start, end) for kind, start, end in boxes if kind != b"free"]
            if [kind for kind, _, _ in boxes] != [b"ftyp", b"moov", b"mdat"]:
                return False
            _, start, end = boxes[0]
            file.seek(start)
            if end - start < 8 or end - start > 256 or file.read(4) not in MP4_BRANDS:
                return False
            return _plain_mp4_metadata(file, *boxes[1])
    except ValueError:
        return False


def video_estimate(info: MediaInfo, *, transcode: bool) -> Estimate:
    return Estimate(
        duration=info.duration,
        pixels=info.width * info.height,
        fps=info.frame_rate or 30,
        codec=info.video_codec,
        transcode=transcode,
        interactive=info.copy_video
        and info.copy_audio
        and info.duration <= 12
        and 0 < info.width * info.height <= 1280 * 720
        and info.frame_rate <= 60,
    )


def _total_bitrate(size: int, duration: float) -> int:
    return round(size * 8 / duration) if duration > 0 else 0


def _log_video_result(path, encoder, source, source_bytes, output, output_bytes, started):
    logger.info(
        "media_stage stage=video path=%s encoder=%s outcome=ok elapsed_ms=%d "
        "source_width=%d source_height=%d source_total_bps=%d source_bytes=%d "
        "output_width=%d output_height=%d output_total_bps=%d output_bytes=%d duration_ms=%d",
        path,
        encoder,
        round((time.monotonic() - started) * 1000),
        source.width,
        source.height,
        _total_bitrate(source_bytes, source.duration),
        source_bytes,
        output.width,
        output.height,
        _total_bitrate(output_bytes, output.duration),
        output_bytes,
        round(output.duration * 1000),
    )


class MediaTools:
    def __init__(self, settings: Settings, *, strategy: Strategy = Strategy.BALANCED):
        self.public_original = False
        self.render_nodes = None
        self.strategy = strategy
        self.settings = settings
        cpu_count = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
        self.encoder_threads = min(
            cpu_count, getattr(settings, "threads", 0) or min(6, max(1, cpu_count // settings.compute_processes))
        )

    async def probe(self, path: Path) -> MediaInfo:
        with media_stage("ffprobe", "media"):
            return await self._probe(path)

    async def _probe(self, path):
        result = await run_process(
            [
                self.settings.ffprobe,
                "-v",
                "error",
                "-threads",
                str(min(2, self.encoder_threads)),
                *LOCAL_INPUT,
                "-show_entries",
                "format=format_name,duration:format_tags:"
                "stream=index,codec_type,codec_name,profile,pix_fmt,width,height,duration,channels,avg_frame_rate,bit_rate,color_transfer,nb_frames:"
                "stream_tags:"
                "stream_disposition=attached_pic",
                "-of",
                "json",
                str(path),
            ],
            timeout=min(30, self.settings.process_timeout),
            output_limit=1024**2,
            resource="compute",
            estimate=Estimate(interactive=True),
        )
        if result.returncode:
            raise MediaError(T.SERVICES_MEDIA_INVALID_FILE, code="invalid_media")
        return parse_probe(result.stdout)

    async def ffmpeg(
        self, arguments: list[str], directory: Path, *, hardware: bool = False, estimate: Estimate = Estimate()
    ) -> None:
        stage = "ffmpeg"
        if arguments[-2:] == ["null", "-"]:
            stage = "verify_packets" if "-c" in arguments and "copy" in arguments else "decode"
        elif "-c:v" in arguments:
            stage = (
                "remux"
                if arguments[arguments.index("-c:v") + 1] == "copy"
                and ("-c:a" not in arguments or arguments[arguments.index("-c:a") + 1] == "copy")
                else "transcode"
            )
        with media_stage(stage, "media"):
            await self._ffmpeg(arguments, directory, hardware, estimate)

    async def _ffmpeg(self, arguments, directory, hardware, estimate):
        try:
            result = await run_process(
                [
                    self.settings.ffmpeg,
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-threads",
                    str(min(2, self.encoder_threads)),
                    "-filter_threads",
                    "1",
                    *arguments,
                ],
                timeout=self.settings.process_timeout,
                cwd=directory,
                watch_directory=directory,
                max_disk_bytes=self.settings.max_download_bytes * 4,
                resource="compute",
                estimate=estimate,
            )
        except MediaError as error:
            if error.code == "timeout":
                raise MediaError(T.SERVICES_MEDIA_PREPARATION_FAILED, code="processing_timeout") from error
            raise
        if result.returncode:
            stderr = result.stderr.lower()
            if (
                hardware
                and b"h264_nvenc" in stderr
                and any(
                    error in stderr
                    for error in (
                        b"cannot load",
                        b"no capable devices",
                        b"driver does not support",
                        b"initializeencoder failed",
                        b"openencodesessionex failed",
                        b"failed to initialize nvenc",
                        b"unknown encoder",
                    )
                )
            ):
                raise MediaError(T.SERVICES_MEDIA_PREPARATION_FAILED, code="encoder_unavailable")
            raise MediaError(T.SERVICES_MEDIA_PREPARATION_FAILED, code="conversion_failed")

    def _transcode_options(self, info: MediaInfo, fit: bool, fraction: float, hardware: bool) -> list[str]:
        strategy = self.strategy
        if strategy == Strategy.BALANCED and (fit or not info.copy_video):
            # Cost units approximate 720p30 frame-seconds. Scale with the available encoder budget.
            if video_estimate(info, transcode=True).cost > self.settings.process_timeout * self.encoder_threads:
                strategy = Strategy.FAST
        plan = plan_quality(info, self.settings.max_upload_bytes, fraction, fit, strategy)
        video_bitrate = plan.video_bitrate
        if plan.copy_video:
            options = ["-c:v", "copy"]
        else:
            if video_bitrate < 80000:
                raise MediaError(T.SERVICES_MEDIA_VIDEO_TOO_LONG, code="file_too_large")
            long_edge, short_edge, fps = plan.bounds
            scale = (
                f"scale=w='min(iw,if(gte(iw,ih),{long_edge},{short_edge}))':"
                f"h='min(ih,if(gte(iw,ih),{short_edge},{long_edge}))':"
                "force_original_aspect_ratio=decrease:force_divisible_by=2:flags=lanczos"
            )
            filters = [f"fps={fps}"] if info.frame_rate > fps else []
            if (
                max(info.width, info.height) > long_edge
                or min(info.width, info.height) > short_edge
                or info.width % 2
                or info.height % 2
            ):
                filters.append(scale)
            if info.hdr:
                filters.extend(
                    (
                        "zscale=t=linear:npl=100",
                        "format=gbrpf32le",
                        "zscale=p=bt709",
                        "tonemap=tonemap=mobius:desat=2",
                        "zscale=t=bt709:m=bt709:r=tv",
                        "format=yuv420p",
                    )
                )
            gop = round(2 * min(info.frame_rate or 30, fps))
            options = ["-vf", ",".join(filters)] if filters else []
            options += ["-pix_fmt", "yuv420p", "-g", str(max(1, gop))]
            if hardware:
                options += ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr"]
                if not fit:
                    options += ["-cq", "21", "-b:v", "0"]
            else:
                threads = (
                    min(self.encoder_threads, 2)
                    if min(short_edge, info.width, info.height) <= 360
                    else self.encoder_threads
                )
                options += ["-c:v", "libx264", "-preset", plan.preset, "-threads:v", str(threads)]
                if (
                    self.encoder_threads == 1
                    and plan.preset == "superfast"
                    and info.video_codec == "hevc"
                    and info.frame_rate > 30
                ):
                    # Fixed B-frame placement avoids lookahead on the single-core
                    # path. Keep the two-second GOP, rate control and frame rate.
                    options += ["-x264-params", "b-adapt=0:scenecut=0"]
                if not fit:
                    options += ["-crf", str(plan.crf)]
            if fit:
                options += ["-b:v", str(video_bitrate)]
            options += ["-maxrate", str(video_bitrate), "-bufsize", str(video_bitrate * 2)]
        if info.audio_codec:
            if plan.copy_audio:
                options += ["-c:a", "copy"]
            else:
                channels = str(1 if info.audio_channels == 1 else 2)
                options += ["-c:a", "aac", "-b:a", str(plan.audio_bitrate), "-ac", channels]
        return options

    async def _verify_decode(self, path: Path, directory: Path, info: MediaInfo, *, video: bool, audio: bool) -> None:
        if video or audio:
            mapping = (["-map", "0:V:0"] if video else []) + (["-map", "0:a:0"] if audio else [])
            await self.ffmpeg(
                # Validate every packet and decode every frame. Deblocking only
                # changes reconstructed pixels that the null sink discards.
                [
                    *STRICT_DECODE,
                    *LOCAL_INPUT,
                    *(["-skip_loop_filter", "all"] if video and info.copy_video else []),
                    "-i",
                    str(path),
                    *mapping,
                    "-f",
                    "null",
                    "-",
                ],
                directory,
                estimate=video_estimate(info, transcode=video),
            )

    async def _sample_video(self, path: Path, directory: Path, info: MediaInfo) -> None:
        """Check decoded frames near the beginning, middle and end of a public MP4.

        Packet scan plus sampled decoding is not full-frame validation. A failed
        sample triggers strict decode; normal originals do not need that work.
        """
        duration = info.video_duration or info.duration
        points = sorted({0.0, duration / 2, max(0.0, duration - 0.5)})
        try:
            with media_stage("verify_samples", "public"):
                for timestamp in points:
                    # Sequential decoder instances keep memory bounded on the VPS.
                    await self.ffmpeg(
                        [
                            *STRICT_DECODE,
                            *LOCAL_INPUT,
                            "-ss",
                            str(timestamp),
                            "-skip_loop_filter",
                            "all",
                            "-i",
                            str(path),
                            "-map",
                            "0:V:0",
                            "-frames:v",
                            "2",
                            "-an",
                            "-f",
                            "null",
                            "-",
                        ],
                        directory,
                        estimate=video_estimate(info, transcode=False),
                    )
        except MediaError as error:
            if error.code != "conversion_failed":
                raise
            await self._verify_decode(path, directory, info, video=True, audio=bool(info.audio_codec))

    async def _verify_copied_video(self, path: Path, directory: Path, info: MediaInfo) -> None:
        if self.public_original and info.duration > 0 and 0 < info.frame_rate <= 120 and not info.hdr:
            # Apply the same packet + sparse decode policy to a locally
            # remuxed public MP4 as to an already clean original. The remux
            # strips source metadata; neither path needs every pixel decoded.
            with media_stage("verify_packets", "public"):
                await self.ffmpeg(
                    [
                        *STRICT_DECODE,
                        *LOCAL_INPUT,
                        "-i",
                        str(path),
                        *VIDEO_MAP,
                        "-c",
                        "copy",
                        "-bsf:v",
                        "h264_mp4toannexb",
                        "-f",
                        "null",
                        "-",
                    ],
                    directory,
                    estimate=video_estimate(info, transcode=False),
                )
            await self._sample_video(path, directory, info)
        else:
            await self._verify_decode(path, directory, info, video=True, audio=bool(info.audio_codec))

    async def _render_video(
        self, source: Path, target: Path, directory: Path, info: MediaInfo, *, fit: bool, fraction: float
    ) -> str:
        if self.render_nodes is not None and (fit or not info.copy_video) and not source.is_symlink():
            plan = plan_quality(info, self.settings.max_upload_bytes, fraction, fit, self.strategy)
            if await self.render_nodes.render(source, target, info, plan, self.settings.max_upload_bytes):
                try:
                    if _faststart_mp4(target, target.stat().st_size):
                        result = await self.probe(target)
                        if (
                            result.copy_video
                            and result.copy_audio
                            and result.stream_count == 1 + bool(info.audio_codec)
                            and bool(result.audio_codec) == bool(info.audio_codec)
                            and abs(result.duration - info.duration) <= 0.5
                            and result.video_duration + 0.5 >= info.video_duration
                            and result.audio_duration + 0.5 >= info.audio_duration
                            and 0 < result.width <= info.width
                            and 0 < result.height <= info.height
                        ):
                            await self._verify_decode(
                                target, directory, result, video=True, audio=bool(info.audio_codec)
                            )
                            return "remote_nvenc"
                except (MediaError, OSError):
                    pass
                logger.info("media_stage stage=remote_render outcome=invalid")
            # An interrupted or rejected transfer cannot become a Telegram result.
            target.unlink(missing_ok=True)
        hardware = (
            self.settings.video_encoder == "h264_nvenc"
            and (fit or not info.copy_video)
            and min(info.width, info.height) >= 144
        )
        input_args = [
            *STRICT_DECODE,
            *LOCAL_INPUT,
            "-i",
            str(source),
            *VIDEO_MAP,
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
        ]
        output_args = ["-movflags", "+faststart", str(target)]
        estimate = video_estimate(info, transcode=fit or not info.copy_video)
        if fit and estimate.interactive:
            estimate = replace(estimate, interactive=False)
        try:
            await self.ffmpeg(
                input_args + self._transcode_options(info, fit, fraction, hardware) + output_args,
                directory,
                hardware=hardware,
                estimate=estimate,
            )
        except MediaError as error:
            if error.code != "encoder_unavailable":
                raise
            logger.info("video_encoder_fallback encoder=h264_nvenc")
            await self.ffmpeg(
                input_args + self._transcode_options(info, fit, fraction, False) + output_args,
                directory,
                estimate=estimate,
            )
            hardware = False
        if not fit and info.copy_video:
            return "copy"
        return "h264_nvenc" if hardware else "libx264"

    async def compatible_video(
        self, source: Path, directory: Path, *, info: MediaInfo | None = None
    ) -> tuple[Asset, bool]:
        started = time.monotonic()
        info = info if info is not None else await self.probe(source)
        if not info.video_codec or not 0 < info.duration <= self.settings.max_duration:
            raise MediaError(T.SERVICES_MEDIA_NO_VIDEO_OR_DURATION, code="duration_limit")
        if min(info.width, info.height) <= 0 or info.width * info.height > MAX_FRAME_PIXELS:
            raise MediaError(T.SERVICES_MEDIA_INVALID_FILE, code="invalid_media")
        source_size = source.stat().st_size
        codec = info.video_codec if info.video_codec in {"h264", "hevc", "vp9", "av1", "mpeg4"} else "other"
        logger.info(
            "media_stage stage=video_source width=%d height=%d fps=%.3f total_bps=%d bytes=%d duration_ms=%d codec=%s",
            info.width,
            info.height,
            info.frame_rate,
            _total_bitrate(source_size, info.duration),
            source_size,
            round(info.duration * 1000),
            codec,
        )
        target = directory / "video.mp4"
        oversized = source_size > self.settings.max_upload_bytes
        stream_copy = info.copy_video and info.copy_audio
        expected_streams = 2 if info.audio_codec else 1
        # Extra tracks can account for the excess size. Try to discard them before resizing.
        fit = oversized and (not stream_copy or info.stream_count <= expected_streams)
        decoded = False
        if (
            not oversized
            and stream_copy
            and info.stream_count == expected_streams
            and info.mp4_metadata_safe
            and not source.is_symlink()
            and _faststart_mp4(source, source_size)
        ):
            await self._verify_copied_video(source, directory, info)
            decoded = True
            try:
                if source != target:
                    target.hardlink_to(source)
            except OSError as error:
                # Another output or a filesystem without hardlinks can still use the remux path.
                if error.errno not in {
                    errno.EACCES,
                    errno.EEXIST,
                    errno.EINVAL,
                    errno.EMLINK,
                    errno.ENOSYS,
                    errno.ENOTSUP,
                    errno.EPERM,
                    errno.EXDEV,
                }:
                    raise
            else:
                _log_video_result("fast", "copy", info, source_size, info, source_size, started)
                return Asset(target.name, "video", info.duration, info.width, info.height), bool(info.audio_codec)

        with tempfile.NamedTemporaryFile(prefix=".video-", suffix=".mp4", dir=directory, delete=False) as file:
            candidate = Path(file.name)
        try:
            fraction = 0.90
            encoder = await self._render_video(source, candidate, directory, info, fit=fit, fraction=fraction)
            if candidate.stat().st_size > self.settings.max_upload_bytes:
                # Fit from the original, so a retry does not encode already converted frames.
                fit = True
                fraction = 0.80
                encoder = await self._render_video(source, candidate, directory, info, fit=True, fraction=fraction)
            verified = await self.probe(candidate)
            if (
                not verified.copy_video
                or not verified.copy_audio
                or bool(info.audio_codec) != bool(verified.audio_codec)
                or not 0 < verified.duration <= self.settings.max_duration + 0.5
                or min(verified.width, verified.height) <= 0
                or candidate.stat().st_size > self.settings.max_upload_bytes
                or (verified.video_duration > 0 and info.video_duration > verified.video_duration + 0.5)
                or (verified.audio_duration > 0 and info.audio_duration > verified.audio_duration + 0.5)
            ):
                raise MediaError(T.SERVICES_MEDIA_COMPATIBLE_VIDEO_FAILED, code="invalid_output")
            # The strict encode has decoded its streams already. A public
            # stream-copy remux uses the same bounded validation as passthrough.
            # Private media and remote render validation retain their strict checks.
            if not decoded and not fit and encoder == "copy" and self.public_original:
                await self._verify_copied_video(candidate, directory, verified)
            else:
                await self._verify_decode(
                    candidate,
                    directory,
                    verified,
                    video=not decoded and not fit and info.copy_video,
                    audio=not decoded
                    and encoder != "remote_nvenc"
                    and plan_quality(info, self.settings.max_upload_bytes, fraction, fit, self.strategy).copy_audio,
                )
            candidate.replace(target)
        finally:
            candidate.unlink(missing_ok=True)
        _log_video_result(
            "remux" if not fit and stream_copy else "transcode",
            encoder,
            info,
            source_size,
            verified,
            target.stat().st_size,
            started,
        )
        return Asset(target.name, "video", verified.duration, verified.width, verified.height), bool(
            verified.audio_codec
        )

    async def extract_audio(self, source: Path, directory: Path) -> Asset | None:
        info = await self.probe(source)
        if not info.audio_codec:
            return None
        target = directory / "audio.m4a"
        # Keep a compatible AAC stream and embedded cover when it fits. If the
        # exact file exceeds the real Telegram transport, fit the ORIGINAL audio
        # rather than encoding an already converted intermediate a second time.
        ceiling = int(self.settings.max_upload_bytes * 8 * 0.90 / max(info.duration, 0.001))
        preferred = 256_000 if ceiling >= 256_000 else 192_000
        bitrate = min(preferred, ceiling)
        mapping = [
            *LOCAL_INPUT,
            "-i",
            str(source),
            "-map",
            "0:a:0",
            *(
                ["-map", f"0:{info.cover_stream}", "-c:v", "copy", "-disposition:v:0", "attached_pic"]
                if info.cover_stream is not None
                else []
            ),
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            *(arg for key, value in info.music_tags for arg in ("-metadata", f"{key}={value}")),
        ]
        if info.copy_audio:
            await self.ffmpeg([*mapping, "-c:a", "copy", "-movflags", "+faststart", str(target)], directory)
        if not info.copy_audio or target.stat().st_size > self.settings.max_upload_bytes:
            if bitrate < 32_000:
                raise MediaError(T.SERVICES_MEDIA_AUDIO_TOO_LARGE, code="file_too_large")
            await self.ffmpeg(
                [*mapping, "-c:a", "aac", "-b:a", str(bitrate), "-movflags", "+faststart", str(target)], directory
            )
        if target.stat().st_size > self.settings.max_upload_bytes:
            raise MediaError(T.SERVICES_MEDIA_AUDIO_TOO_LARGE, code="file_too_large")
        output = await self.probe(target)
        if not output.audio_codec or output.audio_duration + 0.5 < info.audio_duration:
            raise MediaError(T.SERVICES_MEDIA_PREPARATION_FAILED, code="invalid_output")
        tags = dict(info.music_tags)
        return Asset(
            target.name,
            "audio",
            info.duration,
            audio_title=tags.get("title", "")[:64],
            audio_performer=tags.get("artist", "")[:64],
        )

    async def photo(self, source: Path, directory: Path, *, info: MediaInfo | None = None) -> Asset:
        image = image_format(source)
        if image is None:
            raise MediaError(T.SERVICES_TIKTOK_INVALID_IMAGE, code="invalid_image")
        extension, animated = image
        try:
            info = info if info is not None else await self.probe(source)
        except MediaError as error:
            if error.code == "invalid_media" and (extension in {".avif", ".heic", ".heif"} or animated):
                return self._image_document(source, directory, extension)
            raise
        if min(info.width, info.height) <= 0 or info.width * info.height > MAX_FRAME_PIXELS:
            if extension in {".avif", ".heic", ".heif"} or animated:
                return self._image_document(source, directory, extension)
            raise MediaError(T.SERVICES_TIKTOK_INVALID_IMAGE, code="invalid_image")
        if animated:
            try:
                return await self._animated_image(source, directory, info)
            except MediaError as error:
                if error.code in {
                    "conversion_failed",
                    "invalid_output",
                    "invalid_media",
                    "duration_limit",
                    "file_too_large",
                }:
                    return self._image_document(source, directory, extension)
                raise
        limit = min(10_000_000, self.settings.max_upload_bytes)
        if (
            extension in {".jpg", ".png"}
            and info.video_codec in {"mjpeg", "png"}
            and self._photo_fits(source, info, limit)
        ):
            # Keep original bytes and EXIF if Telegram already accepts this image;
            # header dimensions alone do not prove that the image decodes.
            await self._verify_image(source, directory)
            suffix = ".jpg" if source.suffix.lower() == ".jpeg" else source.suffix.lower()
            if suffix != extension:
                target = directory / (source.stem + extension)
                source.replace(target)
                source = target
            return Asset(source.name, "photo", width=info.width, height=info.height)
        if extension not in {".avif", ".heic", ".heif"}:
            await self._verify_image(source, directory)
        alpha = info.pixel_format.startswith(("rgba", "bgra", "argb", "abgr", "yuva", "gbrap", "ya"))
        # Indexed PNG may contain transparency even if ffprobe reports pal8.
        alpha = alpha or (extension == ".png" and info.pixel_format == "pal8")
        target = directory / (source.stem + ("-photo.png" if alpha else "-photo.jpg"))
        try:
            for edge, quality in ((4096, 2), (3072, 4), (2048, 5), (1024, 6), (512, 8)):
                # Fit without upscaling. Even dimensions keep chroma-subsampled
                # images and the panorama padding within Telegram's 20:1 ratio.
                filtergraph = (
                    f"format={'rgba' if alpha else 'rgb24'},"
                    f"scale=w='max(1,floor(iw*min(1,min({edge}/iw,{edge}/ih))))':"
                    f"h='max(1,floor(ih*min(1,min({edge}/iw,{edge}/ih))))':flags=lanczos,"
                    "pad=w='max(ceil(iw/2)*2,ceil(ih/40)*2)':h='max(ceil(ih/2)*2,ceil(iw/40)*2)':"
                    f"x=(ow-iw)/2:y=(oh-ih)/2:color={'black@0' if alpha else 'black'},setsar=1"
                )
                await self.ffmpeg(
                    [
                        *STRICT_DECODE,
                        *LOCAL_INPUT,
                        "-i",
                        str(source),
                        "-frames:v",
                        "1",
                        "-vf",
                        filtergraph,
                        *([] if alpha else ["-q:v", str(quality)]),
                        str(target),
                    ],
                    directory,
                )
                verified = await self.probe(target)
                if self._photo_fits(target, verified, limit):
                    return Asset(target.name, "photo", width=verified.width, height=verified.height)
        except MediaError as error:
            if error.code != "conversion_failed" or extension not in {".avif", ".heic", ".heif"}:
                target.unlink(missing_ok=True)
                raise
        target.unlink(missing_ok=True)
        # Prefer an intact image document over discarding an unusual original.
        return self._image_document(source, directory, extension)

    @staticmethod
    def _photo_fits(path: Path, info: MediaInfo, limit: int) -> bool:
        return (
            0 < path.stat().st_size <= limit
            and min(info.width, info.height) > 0
            and info.width + info.height <= 10000
            and max(info.width, info.height) <= 20 * min(info.width, info.height)
        )

    async def _verify_image(self, source: Path, directory: Path) -> None:
        try:
            await self.ffmpeg(
                [*STRICT_DECODE, *LOCAL_INPUT, "-i", str(source), "-frames:v", "1", "-f", "null", "-"], directory
            )
        except MediaError as error:
            if error.code == "conversion_failed":
                raise MediaError(T.SERVICES_TIKTOK_INVALID_IMAGE, code="invalid_image") from error
            raise

    def _image_document(self, source: Path, directory: Path, extension: str) -> Asset:
        if not complete_image_container(source, extension):
            raise MediaError(T.SERVICES_TIKTOK_INVALID_IMAGE, code="invalid_image")
        if source.stat().st_size > self.settings.max_upload_bytes:
            raise MediaError(T.SERVICES_DELIVERY_FILE_TOO_LARGE, code="file_too_large")
        if source.suffix.lower() != extension:
            target = directory / (source.stem + extension)
            source.replace(target)
            source = target
        return Asset(source.name, "document")

    async def _animated_image(self, source: Path, directory: Path, info: MediaInfo) -> Asset:
        raw = directory / (source.stem + "-animation.mp4")
        try:
            await self.ffmpeg(
                [
                    *STRICT_DECODE,
                    *LOCAL_INPUT,
                    "-i",
                    str(source),
                    "-map",
                    "0:V:0",
                    "-an",
                    "-vf",
                    "scale=w='min(iw,1920)':h='min(ih,1920)':force_original_aspect_ratio=decrease:"
                    "force_divisible_by=2:flags=lanczos,setsar=1,format=yuv420p",
                    "-fps_mode",
                    "vfr",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "18",
                    "-threads:v",
                    str(self.encoder_threads),
                    "-t",
                    str(self.settings.max_duration + 1),
                    "-movflags",
                    "+faststart",
                    str(raw),
                ],
                directory,
            )
            checked = await self.probe(raw)
            if checked.frame_count < 2 or not 0 < checked.duration <= self.settings.max_duration:
                raise MediaError(T.SERVICES_TIKTOK_INVALID_IMAGE, code="invalid_output")
            asset, _ = await self.compatible_video(raw, directory, info=checked)
            target = directory / (source.stem + "-motion.mp4")
            asset.path(directory).replace(target)
            return replace(asset, filename=target.name)
        finally:
            raw.unlink(missing_ok=True)

    async def slideshow_from_originals(
        self, bundle: MediaBundle, directory: Path, render: RenderOptions
    ) -> tuple[Asset, bool]:
        """Render only local, previously prepared originals. No extraction or network."""
        if bundle.motion_pending or bundle.story or not bundle.originals:
            raise MediaError(T.SERVICES_MEDIA_INVALID_SLIDESHOW_DURATION, code="invalid_media")
        images = []
        motion = {}
        for index, item in enumerate(bundle.originals):
            source = item.path(bundle.directory)
            if item.kind in {"video", "live_photo"}:
                motion[index] = source
                poster = Asset(item.photo_filename, "photo").path(bundle.directory) if item.photo_filename else source
                images.append(poster)
            elif item.kind == "photo":
                images.append(source)
            else:
                raise MediaError(T.SERVICES_TIKTOK_INVALID_IMAGE, code="invalid_image")
        audio = bundle.audio.path(bundle.directory) if bundle.audio else None
        if audio is None and not motion:
            raise MediaError(T.SERVICES_MEDIA_INVALID_SLIDESHOW_DURATION, code="invalid_media")
        settings = replace(self.settings, slideshow_seconds=render.photo_seconds, live_photo_limit=render.live_limit)
        tools = MediaTools(settings, strategy=self.strategy)
        tools.public_original = self.public_original
        tools.render_nodes = self.render_nodes
        return await tools.slideshow(images, audio, directory, motion=motion or None)

    async def slideshow(
        self, images: list[Path], audio: Path | None, directory: Path, *, motion: dict[int, Path] | None = None
    ) -> tuple[Asset, bool]:
        slide_duration = float(self.settings.slideshow_seconds)
        if motion:
            durations = [(await self.probe(path)).duration for path in motion.values()]
            if not all(math.isfinite(value) and value > 0 for value in durations):
                raise MediaError(T.SERVICES_MEDIA_INVALID_SLIDESHOW_DURATION, code="duration_limit")
            # Every slide follows the longest live photo, with a two-second floor.
            slide_duration = max(2.0, *durations)
            if self.settings.live_photo_limit:
                slide_duration = min(slide_duration, self.settings.live_photo_limit)
        duration = len(images) * slide_duration
        if audio and len(images) == 1 and not motion:
            duration = min(duration, (await self.probe(audio)).duration)
        if not images or not 0 < duration <= self.settings.max_duration:
            raise MediaError(T.SERVICES_MEDIA_INVALID_SLIDESHOW_DURATION, code="duration_limit")
        if motion:
            return await self._motion_slideshow(images, motion, audio, directory, duration)
        frames: list[str] = []
        for index, image in enumerate(images):
            frame = f"frame-{index:03}.jpg"
            await self.ffmpeg(
                [
                    *LOCAL_INPUT,
                    "-i",
                    str(image),
                    "-frames:v",
                    "1",
                    "-vf",
                    "scale=1080:1920:force_original_aspect_ratio=decrease,pad=1080:1920:(ow-iw)/2:(oh-ih)/2,setsar=1",
                    "-q:v",
                    "2",
                    frame,
                ],
                directory,
            )
            frames.append(frame)
        lines = [f"file '{frame}'\nduration {duration / len(frames):.9f}" for frame in frames]
        lines.append(f"file '{frames[-1]}'")
        (directory / "slides.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        raw = directory / "slideshow.mp4"
        args = [*LOCAL_INPUT, "-f", "concat", "-safe", "1", "-i", "slides.txt"]
        if audio:
            args += [
                *LOCAL_INPUT,
                "-stream_loop",
                "-1",
                "-i",
                str(audio),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
            ]
        args += [
            "-vf",
            "fps=30,format=yuv420p",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-threads:v",
            str(self.encoder_threads),
            "-crf",
            "20",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-t",
            str(duration),
            "-movflags",
            "+faststart",
            str(raw),
        ]
        await self.ffmpeg(args, directory)
        return await self.compatible_video(raw, directory)

    async def _motion_slideshow(
        self, images: list[Path], motion: dict[int, Path], audio: Path | None, directory: Path, duration: float
    ) -> tuple[Asset, bool]:
        segments = []
        audio_by_index = {index: bool((await self.probe(path)).audio_codec) for index, path in motion.items()}
        local_audio = audio is None and any(audio_by_index.values())
        for index, image in enumerate(images):
            name = f"slide-{index:03}.mp4"
            source = motion.get(index, image)
            loop = ["-stream_loop", "-1"] if index in motion else ["-loop", "1"]
            args = [*LOCAL_INPUT, *loop, "-i", str(source)]
            if local_audio:
                if audio_by_index.get(index):
                    # Play the clip's own audio once; pad the longer visual slot
                    # with silence rather than repeating or removing the sound.
                    args += [*LOCAL_INPUT, "-i", str(source)]
                else:
                    args += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
                args += [
                    "-map",
                    "0:v:0",
                    "-map",
                    "1:a:0",
                    "-af",
                    "apad",
                    "-ar",
                    "48000",
                    "-ac",
                    "2",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "192k",
                ]
            else:
                args += ["-an"]
            await self.ffmpeg(
                [
                    *args,
                    "-t",
                    str(duration / len(images)),
                    "-vf",
                    "scale=1080:1920:force_original_aspect_ratio=decrease,"
                    "pad=1080:1920:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,format=yuv420p",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-threads:v",
                    str(self.encoder_threads),
                    "-crf",
                    "20",
                    name,
                ],
                directory,
            )
            segments.append(f"file '{name}'")
        (directory / "motion-slides.txt").write_text("\n".join(segments) + "\n", encoding="utf-8")
        raw = directory / "slideshow.mp4"
        args = [*LOCAL_INPUT, "-f", "concat", "-safe", "1", "-i", "motion-slides.txt"]
        if audio:
            args += [
                *LOCAL_INPUT,
                "-stream_loop",
                "-1",
                "-i",
                str(audio),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
            ]
        if local_audio:
            args += ["-c:a", "copy"]
        args += ["-c:v", "copy", "-t", str(duration), "-movflags", "+faststart", str(raw)]
        await self.ffmpeg(args, directory)
        return await self.compatible_video(raw, directory)
