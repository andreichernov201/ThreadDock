"""FFmpeg side of chat transformations; no URLs, Telegram state or durable storage."""

import errno
import json
import math
import shutil
from dataclasses import replace
from pathlib import Path

from core import texts as T
from core.errors import MediaError
from core.scheduling import Estimate
from services.chat_tools.conversion import ConversionRequest, Output
from services.chat_tools.conversion_wire import (
    ConversionResult,
    MediaDetails,
    check_file,
    decode_details,
    validate_streams,
)
from services.media import MAX_FRAME_PIXELS, STRICT_DECODE, MediaInfo, parse_probe, video_estimate
from services.processes import run_process
from services.quality import Strategy, plan_quality
from services.resources import sample

MiB = 1024**2
# Do not auto-demux playlists, concat scripts, manifests, external data references
# or filenames supplied by a message. The only concat manifest is generated here.
DEMUXERS = (
    "aac,avi,flac,gif,gif_pipe,jpeg_pipe,matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,mp3,mpegts,ogg,png_pipe,wav,webp_pipe"
)
VIDEO = {Output.MP4, Output.CIRCLE, Output.WEBM}
IMAGES = {Output.PNG, Output.JPG, Output.WEBP}
CIRCLE_SECONDS = 60
CIRCLE_EDGE = 640
MAX_THREADS = 2


def _media_error(code: str, message: str = T.SERVICES_MEDIA_PREPARATION_FAILED) -> MediaError:
    return MediaError(message, code=code)


def _seconds(value: float) -> str:
    return f"{value:.6f}"


def _tempo(factor: float) -> list[str]:
    parts = []
    while factor < 0.5:
        parts.append("atempo=0.5")
        factor *= 2
    while factor > 2:
        parts.append("atempo=2")
        factor /= 2
    return [*parts, f"atempo={_seconds(factor)}"]


def _output(request: ConversionRequest, info: MediaInfo) -> Output:
    if request.output:
        return request.output
    explicit = {
        "video": Output.MP4,
        "round": Output.CIRCLE,
        "voice": Output.VOICE,
        "mp3": Output.MP3,
        "gif": Output.GIF,
        "frame": Output.PNG,
    }
    if request.name in explicit:
        return explicit[request.name]
    if info.video_codec:
        return Output.MP4
    return Output.VOICE if request.prefer_voice else Output.M4A


def _select_span(request: ConversionRequest, details: MediaDetails, info: MediaInfo, output: Output) -> float:
    if output in VIDEO | IMAGES | {Output.GIF} and not info.video_codec:
        raise _media_error("no_video")
    if output not in VIDEO | IMAGES | {Output.GIF} and not info.audio_codec:
        raise _media_error("no_audio", T.DOWNLOAD_NO_AUDIO)
    if output not in VIDEO | IMAGES | {Output.GIF}:
        duration = info.audio_duration or details.duration
    elif output == Output.GIF:
        duration = info.video_duration or details.duration
    else:
        duration = details.duration
    if output in IMAGES:
        if request.start and request.start >= duration:
            raise _media_error("invalid_range")
        return 0
    if not duration:
        # A GIF of a still photo emits one frame rather than inventing a time span.
        if output == Output.GIF and request.start is None:
            return 0
        raise _media_error("invalid_media")
    if request.end is not None:
        if request.end > duration + 0.02 or request.start >= duration:
            raise _media_error("invalid_range")
        duration = min(duration, request.end) - request.start
    return duration


class ChatMediaProcessor:
    def __init__(self, settings):
        self.settings = settings
        self.threads = max(1, min(MAX_THREADS, getattr(settings, "threads", 0) or MAX_THREADS))

    def _memory(self, directory: Path) -> int:
        state = sample(directory)
        if not state.maximum:
            return 384 * MiB
        return max(0, state.maximum - max(0, state.memory - state.reclaimable))

    def _input(self, directory: Path, source: Path) -> list[str]:
        # Decoder buffers, fixed filter/encoder scratch and Python/wire overhead
        # are charged to the current cgroup. Never rely on the Telegram MIME field.
        pixels = min(MAX_FRAME_PIXELS, max(0, (self._memory(directory) - 24 * MiB) // 20))
        if pixels < 230_400:
            raise _media_error("worker_unavailable", T.SERVICES_PROCESSES_RESOURCE_UNAVAILABLE)
        return [
            "-protocol_whitelist",
            "file,pipe",
            "-format_whitelist",
            DEMUXERS,
            "-max_pixels",
            str(pixels),
            "-max_streams",
            "32",
            "-max_alloc",
            str(96 * MiB),
            "-threads",
            str(self.threads),
            "-i",
            str(source),
        ]

    async def probe(self, source: Path, directory: Path) -> tuple[MediaInfo, MediaDetails]:
        result = await run_process(
            [
                self.settings.ffprobe,
                "-v",
                "error",
                *self._input(directory, source),
                "-show_entries",
                "format=format_name,duration,size,bit_rate:"
                "stream=codec_type,codec_name,width,height,profile,pix_fmt,duration,channels,bit_rate,avg_frame_rate,"
                "color_transfer:stream_disposition=attached_pic",
                "-of",
                "json",
            ],
            cwd=directory,
            timeout=min(20, self.settings.process_timeout),
            resource="compute",
            estimate=Estimate(interactive=True),
            output_limit=96 * 1024,
        )
        if result.returncode:
            raise _media_error("invalid_media", T.SERVICES_MEDIA_INVALID_FILE)
        try:
            format_ = json.loads(result.stdout)["format"]
            info = parse_probe(result.stdout)
            size = source.stat().st_size
            details = decode_details(
                {
                    "format_name": format_["format_name"],
                    "size": size,
                    "duration": info.duration,
                    "width": info.width,
                    "height": info.height,
                    "fps": info.frame_rate,
                    "bitrate": int(format_.get("bit_rate", 0) or 0) if format_.get("bit_rate") != "N/A" else 0,
                    "video": info.video_codec,
                    "audio": info.audio_codec,
                }
            )
            if not (info.video_codec or info.audio_codec):
                raise ValueError("Missing supported streams")
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise _media_error("invalid_media", T.SERVICES_MEDIA_INVALID_FILE) from exc
        return info, details

    async def process(self, request: ConversionRequest, source: Path, directory: Path) -> ConversionResult:
        info, details = await self.probe(source, directory)
        if request.name == "info":
            return ConversionResult(details)
        output = _output(request, info)
        span = _select_span(request, details, info, output)
        expected = span / request.factor if request.name == "speed" else span
        if output == Output.CIRCLE and span > CIRCLE_SECONDS:
            raise _media_error("round_duration")
        if expected > self.settings.max_duration:
            raise _media_error("duration_limit")
        limit = min(self.settings.max_upload_bytes, request.target_bytes or self.settings.max_upload_bytes)
        target = directory / ("result" + output.suffix)
        # Keep the original and the result in the private work directory. A reserve
        # remains for other requests; never silently truncate a file to fit.
        free = shutil.disk_usage(directory).free - 16 * MiB
        if free <= 0:
            raise _media_error("disk_full", T.SERVICES_PIPELINE_INSUFFICIENT_DISK)
        limit = min(limit, free)
        scratch = details.size + limit
        if request.name == "reverse":
            pieces = await self._reverse(source, target, info, span, limit, scratch, output)
        else:
            pieces = 1
            await self._render(request, source, target, info, span, expected, limit, scratch, output)
        return await self._validate_output(target, output, expected, limit, pieces)

    async def _run(self, args: list[str], directory: Path, scratch: int, estimate: Estimate) -> None:
        try:
            result = await run_process(
                [
                    self.settings.ffmpeg,
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-n",
                    "-filter_threads",
                    "1",
                    "-filter_complex_threads",
                    "1",
                    *STRICT_DECODE,
                    *args,
                ],
                cwd=directory,
                timeout=self.settings.process_timeout,
                watch_directory=directory,
                max_disk_bytes=scratch,
                output_limit=64 * 1024,
                resource="compute",
                estimate=estimate,
            )
        except MediaError as exc:
            if exc.code == "timeout":
                raise _media_error("processing_timeout") from exc
            raise
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                raise _media_error("worker_unavailable") from exc
            raise
        if result.returncode:
            # No upstream diagnostic, path or source attachment can reach a chat.
            failure = result.stderr.lower()
            if b"no space left on device" in failure:
                raise _media_error("disk_full", T.SERVICES_PIPELINE_INSUFFICIENT_DISK)
            if b"unknown encoder" in failure or b"no such filter" in failure:
                raise _media_error("encoder_unavailable")
            raise _media_error("conversion_failed")

    @staticmethod
    def _color_filter(info: MediaInfo) -> list[str]:
        if not info.hdr:
            return []
        return [
            "zscale=t=linear:npl=100",
            "format=gbrpf32le",
            "zscale=p=bt709",
            "tonemap=tonemap=mobius:desat=2",
            "zscale=t=bt709:m=bt709:r=tv",
        ]

    def _video_filters(self, info: MediaInfo, output: Output, bounds: tuple[int, int, int]) -> list[str]:
        if output == Output.CIRCLE:
            filters = [
                "crop=w='min(iw,ih)':h='min(iw,ih)'",
                f"scale=w='min(iw,{CIRCLE_EDGE})':h='min(ih,{CIRCLE_EDGE})':"
                "force_original_aspect_ratio=decrease:force_divisible_by=2:flags=lanczos",
            ]
            max_fps = 60
        else:
            long, short, max_fps = bounds
            filters = [
                f"scale=w='min(iw,if(gte(iw,ih),{long},{short}))':"
                f"h='min(ih,if(gte(iw,ih),{long},{short}))':"
                "force_original_aspect_ratio=decrease:force_divisible_by=2:flags=lanczos"
            ]
        if info.frame_rate > max_fps:
            filters.append(f"fps={max_fps}")
        return [*filters, *self._color_filter(info), "setsar=1", "format=yuv420p"]

    def _video_encode(self, output: Output, crf: int, bitrate: int | None = None) -> list[str]:
        if output == Output.WEBM:
            args = ["-c:v", "libvpx-vp9", "-row-mt", "1", "-deadline", "good", "-cpu-used", "4", "-b:v", "0"]
        else:
            args = ["-c:v", "libx264", "-preset", "veryfast"]
        if bitrate:
            args += ["-b:v", str(bitrate), "-maxrate", str(bitrate), "-bufsize", str(2 * bitrate)]
        else:
            args += ["-crf", str(crf if output != Output.WEBM else min(48, crf + 6))]
        return [*args, "-threads:v", str(self.threads)]

    def _audio_encode(self, output: Output, info: MediaInfo, bitrate: int | None = None):
        channels = str(1 if info.audio_channels == 1 else 2)
        if output == Output.MP3:
            return ["-c:a", "libmp3lame", "-q:a", "2", "-ac", channels, "-threads:a", "1"]
        if output in {Output.VOICE, Output.OGG, Output.WEBM}:
            voice = output == Output.VOICE
            return [
                "-c:a",
                "libopus",
                "-ac",
                "1" if voice else channels,
                "-ar",
                "48000",
                "-b:a",
                str(bitrate or (48_000 if voice else 128_000)),
                "-threads:a",
                "1",
                *(["-application", "voip"] if voice else []),
            ]
        if output == Output.WAV:
            return ["-c:a", "pcm_s16le", "-threads:a", "1"]
        if output == Output.FLAC:
            return ["-c:a", "flac", "-threads:a", "1"]
        return ["-c:a", "aac", "-b:a", str(bitrate or (128_000 if channels == "1" else 192_000)), "-ac", channels]

    @staticmethod
    def _output_options(output: Output) -> list[str]:
        return ["-movflags", "+faststart"] if output in {Output.MP4, Output.CIRCLE, Output.M4A} else []

    async def _render(
        self,
        request: ConversionRequest,
        source: Path,
        target: Path,
        info: MediaInfo,
        span: float,
        expected: float,
        limit: int,
        scratch: int,
        output: Output,
    ) -> None:
        directory = target.parent
        rewind = ["-ss", _seconds(request.start)] if request.start else []
        if request.end is not None:
            rewind += ["-t", _seconds(span)]
        input_ = rewind + self._input(directory, source)
        clean = ["-map_metadata", "-1", "-map_chapters", "-1", "-sn", "-dn"]
        if output == Output.CIRCLE:
            clean += ["-t", str(CIRCLE_SECONDS)]
        estimate = video_estimate(info, transcode=True)
        if request.start is not None and (request.end is not None or output in IMAGES):
            estimate = replace(estimate, duration=span or 1)
        if output in IMAGES:
            encode = {
                Output.PNG: ["-c:v", "png", "-compression_level", "6"],
                Output.JPG: ["-c:v", "mjpeg", "-q:v", "2"],
                Output.WEBP: ["-c:v", "libwebp", "-quality", "92"],
            }[output]
            await self._run(
                input_ + ["-map", "0:V:0", "-frames:v", "1", "-threads:v", "1"] + clean + encode + [str(target)],
                directory,
                scratch,
                estimate,
            )
            return
        if output == Output.GIF:
            scale = "scale=w='min(640,iw)':h='min(640,ih)':force_original_aspect_ratio=decrease:flags=lanczos"
            if span:
                graph = (
                    f"[0:V:0]fps=15,{scale},setsar=1,split[g][p];"
                    "[p]palettegen=stats_mode=diff[c];[g][c]paletteuse=dither=sierra2_4a[out]"
                )
                gif = ["-filter_complex", graph, "-map", "[out]", "-loop", "0"]
            else:
                gif = ["-map", "0:V:0", "-vf", scale, "-frames:v", "1"]
            await self._run(
                input_ + gif + ["-an"] + clean + [str(target)],
                directory,
                scratch,
                estimate,
            )
            return
        video, audio = output in VIDEO, bool(info.audio_codec)
        maps = (["-map", "0:V:0"] if video else []) + (["-map", "0:a:0"] if audio else [])
        audio_filters = []
        if request.name == "speed":
            audio_filters = _tempo(request.factor)
        if request.name == "volume":
            if not audio:
                raise _media_error("no_audio", T.DOWNLOAD_NO_AUDIO)
            audio_filters = [f"volume={_seconds(request.factor)}", "alimiter=limit=0.98:level=0:latency=1"]
        remux = (
            output == Output.MP4
            and (request.name in {"video", "convert"} or request.target_bytes is not None)
            and info.copy_video
            and info.copy_audio
            and source.stat().st_size <= limit
        )
        quality = {"high": 18, "medium": 24, "low": 30}.get(request.quality, 20)
        profile = replace(info, duration=expected)
        # First use the requested quality or copy. If the measured file is
        # too large, compress to a byte budget without silently shortening it.
        explicit_size = request.target_bytes is not None
        fit_supported = output in VIDEO | {Output.M4A, Output.VOICE}
        attempts = (
            (True, True) if explicit_size else (False, True) if fit_supported and request.quality is None else (False,)
        )
        for index, fit in enumerate(attempts):
            fraction = 0.90 if index == 0 else 0.79
            bounds = (3840, 2160, 60)
            copy = remux and index == 0
            if copy:
                codecs = ["-c:v", "copy"] + (["-c:a", "copy"] if audio else [])
            else:
                codecs = []
                bitrate = None
                plan = None
                if fit and video:
                    plan = plan_quality(profile, limit, fraction, True, Strategy.BALANCED)
                    if plan.video_bitrate < 80_000:
                        raise _media_error("file_too_large")
                    bounds = plan.bounds
                    bitrate = plan.video_bitrate
                if video:
                    filters = self._video_filters(info, output, bounds)
                    if request.name == "speed":
                        filters += ["setpts=PTS/" + _seconds(request.factor)]
                        # Speeding up must not exceed the output compatibility envelope.
                        if (info.frame_rate or 30) * request.factor > bounds[2]:
                            filters += [f"fps={bounds[2]}"]
                    codecs += ["-vf", ",".join(filters)] + self._video_encode(output, quality, bitrate)
                if audio:
                    if audio_filters:
                        codecs += ["-af", ",".join(audio_filters)]
                    if plan:
                        bitrate = plan.audio_bitrate
                    elif fit:
                        bitrate = min(256_000, int(limit * 8 * fraction / max(expected, 0.001)))
                        if bitrate < 24_000:
                            raise _media_error("file_too_large")
                    else:
                        bitrate = {"high": 192_000, "medium": 128_000, "low": 64_000}.get(request.quality)
                    codecs += self._audio_encode(output, info, bitrate)
            ran = False
            try:
                await self._run(
                    input_ + maps + clean + codecs + self._output_options(output) + [str(target)],
                    directory,
                    scratch,
                    replace(estimate, transcode=not copy),
                )
                ran = True
            except MediaError as exc:
                if index + 1 == len(attempts) or exc.code != "file_too_large":
                    raise
            if ran and target.is_file() and 0 < target.stat().st_size <= limit:
                if copy:
                    # Refuse a damaged tail that an otherwise compatible
                    # container could hide from a header-only probe.
                    await self._run(
                        self._input(directory, target) + maps + ["-f", "null", "-"],
                        directory,
                        scratch,
                        estimate,
                    )
                return
            target.unlink(missing_ok=True)
        raise _media_error("file_too_large")

    async def _reverse(
        self,
        source: Path,
        target: Path,
        info: MediaInfo,
        span: float,
        limit: int,
        scratch: int,
        output: Output,
    ) -> int:
        directory = target.parent
        has_video, has_audio = bool(info.video_codec), bool(info.audio_codec)
        channels = 1 if info.audio_channels == 1 else 2
        fps = min(60, max(1, info.frame_rate or 30))
        # FFmpeg's reverse/areverse retain their entire filter input. Cap it by
        # decoded bytes and create as many consecutive chunks as remaining work
        # allows. The final concat contains only worker-generated basenames.
        memory = max(0, self._memory(directory) - 48 * MiB)
        buffer = min(128 * MiB, memory // 2)
        if buffer < 2 * MiB:
            raise _media_error("worker_unavailable", T.SERVICES_PROCESSES_RESOURCE_UNAVAILABLE)
        resolution = min(info.width * info.height, 3840 * 2160)
        video_bytes = resolution * 2 * fps if has_video else 0
        audio_bytes = 48_000 * channels * 4 if has_audio else 0
        frame_budget = video_bytes + audio_bytes
        if frame_budget <= 0:
            raise _media_error("invalid_media")
        step = math.floor(buffer / frame_budget * fps) / fps
        if step < 1 / fps:
            raise _media_error("worker_unavailable", T.SERVICES_PROCESSES_RESOURCE_UNAVAILABLE)
        count = math.ceil(span / step)
        # A continuous request timer also covers wrapper work and queue waits.
        # Avoid creating more segment files than the admitted time can support.
        if count > self.settings.process_timeout * 8:
            raise _media_error("processing_timeout")
        maps = (["-map", "0:V:0"] if has_video else []) + (["-map", "0:a:0"] if has_audio else [])
        segment_options = []
        final_options = []
        if has_video:
            filters = self._video_filters(info, Output.MP4, (3840, 2160, 60))
            if info.frame_rate <= 60:
                filters += [f"fps={fps:.6f}"]
            segment_options += ["-vf", ",".join([*filters, "reverse", "setpts=PTS-STARTPTS"])]
            segment_options += self._video_encode(Output.MP4, 20)
            final_options += ["-c:v", "copy"]
        if has_audio:
            audio = f"aresample=48000,aformat=sample_fmts=s16:channel_layouts={'mono' if channels == 1 else 'stereo'}"
            segment_options += ["-af", audio + ",areverse,asetpts=N/SR/TB", "-c:a", "flac", "-threads:a", "1"]
            final_options += self._audio_encode(output, info)
        free = shutil.disk_usage(directory).free - 16 * MiB
        intermediates = min(free - limit, max(scratch, limit * 3))
        if intermediates <= 0:
            raise _media_error("disk_full", T.SERVICES_PIPELINE_INSUFFICIENT_DISK)
        names = []
        for index in range(count):
            start = index * step
            end = min(span, (index + 1) * step)
            if end - start < 1e-6:
                break
            name = f"chunk-{index:05}.mkv"
            names.append(name)
            await self._run(
                [
                    "-ss",
                    _seconds(start),
                    "-t",
                    _seconds(end - start),
                    *self._input(directory, source),
                    *maps,
                    "-map_metadata",
                    "-1",
                    "-map_chapters",
                    "-1",
                    *segment_options,
                    name,
                ],
                directory,
                source.stat().st_size + intermediates,
                replace(video_estimate(info, transcode=True), duration=end - start),
            )
        manifest = directory / "chunks.ffconcat"
        manifest.write_text("ffconcat version 1.0\n" + "".join(f"file {name}\n" for name in reversed(names)), "ascii")
        await self._run(
            [
                "-protocol_whitelist",
                "file",
                "-f",
                "concat",
                "-safe",
                "1",
                "-i",
                str(manifest),
                *maps,
                *final_options,
                *self._output_options(output),
                str(target),
            ],
            directory,
            scratch + intermediates,
            Estimate(duration=span),
        )
        return len(names)

    async def _validate_output(
        self,
        path: Path,
        output: Output,
        expected: float,
        limit: int,
        pieces: int,
    ) -> ConversionResult:
        if not path.is_file() or not 0 < path.stat().st_size <= limit:
            raise _media_error("file_too_large")
        _, details = await self.probe(path, path.parent)
        result = ConversionResult(details, output, path)
        try:
            check_file(result)
            validate_streams(output, details)
        except ValueError as exc:
            raise _media_error("invalid_output") from exc
        tolerance = min(1.0, max(0.35, (3 + pieces) / max(1, details.fps or 30)))
        if expected and (not details.duration or abs(details.duration - expected) > tolerance):
            raise _media_error("invalid_output")
        return result
