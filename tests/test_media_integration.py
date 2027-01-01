"""Real FFmpeg/ffprobe commands against generated local fixtures, never the internet."""

import json
import shutil
import subprocess
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, patch

from core.errors import MediaError
from services.links import normalize_url
from services.media import MediaTools
from services.pipeline import MediaPipeline
from services.processes import ProcessResult
from services.ytdlp import LIVE_MARKER, build_command
from tests.support import DatabaseFixture


async def local_process(command, *, timeout, cwd=None, **kwargs):
    # Synchronous execution avoids Windows sandbox socketpair restrictions while
    # testing the exact production FFmpeg arguments and its real output files.
    result = subprocess.run(command, cwd=cwd, capture_output=True, timeout=timeout)
    return ProcessResult(result.returncode, result.stdout, result.stderr)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg is not installed")
class FFmpegIntegrationTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.tools = MediaTools(self.settings)
        self.patch = patch("services.media.run_process", side_effect=local_process)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def fixture(self, name, color):
        path = self.root / name
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"color={color}:s=160x120",
                "-frames:v",
                "1",
                "-update",
                "1",
                str(path),
            ],
            check=True,
            capture_output=True,
            timeout=20,
        )
        return path

    def video_fixture(self, name, *, video="libx264", audio="aac", extra=()):
        path = self.root / name
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=320x180:rate=24:duration=2",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=2",
                "-c:v",
                video,
                "-threads:v",
                "2",
                "-c:a",
                audio,
                *extra,
                str(path),
            ],
            check=True,
            capture_output=True,
            timeout=20,
        )
        return path

    async def test_public_faststart_copies_packets_without_reencoding(self):
        source = self.video_fixture("public.mp4", extra=("-movflags", "+faststart"))
        self.tools.public_original = True
        self.tools.ffmpeg = AsyncMock(wraps=self.tools.ffmpeg)
        asset, _ = await self.tools.compatible_video(source, self.root)
        self.assertTrue(any("copy" in call.args[0] for call in self.tools.ffmpeg.call_args_list))
        self.assertTrue(any("-ss" in call.args[0] for call in self.tools.ffmpeg.call_args_list))
        self.assertEqual(source.read_bytes(), asset.path(self.root).read_bytes())

    async def test_public_sample_rejects_payload_corruption_that_packet_scan_cannot_see(self):
        source = self.video_fixture("corrupt-payload.mp4", extra=("-movflags", "+faststart"))
        packets = json.loads(
            subprocess.check_output(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_packets",
                    "-show_entries",
                    "packet=pos,size,flags",
                    "-of",
                    "json",
                    str(source),
                ],
                timeout=30,
            )
        )["packets"]
        first = next(packet for packet in packets if "K" in packet["flags"])
        position, end = int(first["pos"]), int(first["pos"]) + int(first["size"])
        data = bytearray(source.read_bytes())
        changed = False
        while position + 5 < end:
            length = int.from_bytes(data[position : position + 4], "big")
            left, right = position + 4, position + 4 + length
            if not 1 <= length <= end - left:
                break
            if data[left] & 31 == 5 and length > 16:
                # Preserve all NAL lengths and container offsets; corrupt only
                # the encoded payload of a synthetic IDR frame.
                data[left + 1 : right] = b"\xff" * (right - left - 1)
                changed = True
                break
            position = right
        self.assertTrue(changed)
        source.write_bytes(data)
        await self.tools.ffmpeg(
            [
                "-xerror",
                "-i",
                str(source),
                "-map",
                "0:v:0",
                "-c",
                "copy",
                "-bsf:v",
                "h264_mp4toannexb",
                "-f",
                "null",
                "-",
            ],
            self.root,
        )
        self.tools.public_original = True
        with self.assertRaises(MediaError):
            await self.tools.compatible_video(source, self.root)

    async def test_public_remux_retains_video_packets_with_bounded_validation_and_quality_logs(self):
        source = self.video_fixture("public-remux.mp4", extra=("-metadata", "title=fixture-sensitive-marker"))
        self.tools.public_original = True
        self.tools.ffmpeg = AsyncMock(wraps=self.tools.ffmpeg)
        with self.assertLogs("services.media", level="INFO") as logged:
            asset, sound = await self.tools.compatible_video(source, self.root)
        self.assertTrue(sound)
        result = asset.path(self.root)

        def video_packets(path):
            return subprocess.check_output(
                ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v:0", "-c:v", "copy", "-f", "h264", "-"],
                timeout=30,
            )

        self.assertEqual(video_packets(source), video_packets(result))
        calls = [call.args[0] for call in self.tools.ffmpeg.call_args_list]
        self.assertTrue(any("h264_mp4toannexb" in command for command in calls))
        self.assertTrue(any("-frames:v" in command for command in calls))
        self.assertFalse(
            any(
                command[-2:] == ["null", "-"] and "-frames:v" not in command and "copy" not in command
                for command in calls
            )
        )
        joined = " ".join(logged.output)
        self.assertIn("source_width=320 source_height=180", joined)
        self.assertIn("output_width=320 output_height=180", joined)
        self.assertIn("source_total_bps=", joined)
        self.assertNotIn("fixture-sensitive-marker", joined)

    async def test_faststart_mp4_is_verified_and_passed_through(self):
        source = self.video_fixture("fast.mp4", extra=("-movflags", "+faststart"))
        self.tools.probe = AsyncMock(wraps=self.tools.probe)
        self.tools.ffmpeg = AsyncMock(wraps=self.tools.ffmpeg)

        asset, has_audio = await self.tools.compatible_video(source, self.root)

        self.assertTrue(has_audio)
        self.assertEqual(source.read_bytes(), asset.path(self.root).read_bytes())
        self.tools.probe.assert_awaited_once_with(source)
        self.tools.ffmpeg.assert_awaited_once()
        self.assertIn("null", self.tools.ffmpeg.call_args.args[0])

    async def test_remux_uses_faststart_and_normalizes_metadata_without_encoding(self):
        source = self.video_fixture("late.mp4", extra=("-metadata", "title=private-fixture"))
        self.tools.ffmpeg = AsyncMock(wraps=self.tools.ffmpeg)

        asset, has_audio = await self.tools.compatible_video(source, self.root)

        self.assertTrue(has_audio)
        result = asset.path(self.root).read_bytes()
        self.assertLess(result.index(b"moov"), result.index(b"mdat"))
        self.assertNotIn(b"private-fixture", result)
        mux, verification = (call.args[0] for call in self.tools.ffmpeg.call_args_list)
        self.assertEqual(mux[mux.index("-c:v") + 1], "copy")
        self.assertEqual(mux[mux.index("-c:a") + 1], "copy")
        self.assertIn("null", verification)

    async def test_extra_streams_are_discarded_before_resizing_an_oversized_source(self):
        short = self.video_fixture("single-audio.mp4")
        source = self.root / "extra-audio.mkv"
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-i",
                str(short),
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=880:duration=2",
                "-map",
                "0:v",
                "-map",
                "0:a",
                "-map",
                "1:a",
                "-c",
                "copy",
                "-c:a:1",
                "pcm_s16le",
                str(source),
            ],
            check=True,
            capture_output=True,
            timeout=20,
        )
        limit = short.stat().st_size + 1000
        self.assertGreater(source.stat().st_size, limit)
        tools = MediaTools(replace(self.settings, max_upload_bytes=limit))
        tools.ffmpeg = AsyncMock(wraps=tools.ffmpeg)

        asset, has_audio = await tools.compatible_video(source, self.root)

        self.assertTrue(has_audio)
        self.assertLessEqual(asset.path(self.root).stat().st_size, limit)
        mux, _ = (call.args[0] for call in tools.ffmpeg.call_args_list)
        self.assertEqual(mux[mux.index("-c:v") + 1], "copy")
        self.assertEqual((await tools.probe(asset.path(self.root))).stream_count, 2)

    async def test_fit_preserves_aac_packets_and_timing(self):
        source = self.video_fixture("large.mp4", extra=("-crf", "0"))
        limit = source.stat().st_size * 2 // 3
        tools = MediaTools(replace(self.settings, max_upload_bytes=limit))
        asset, _ = await tools.compatible_video(source, self.root)
        target = asset.path(self.root)
        self.assertLessEqual(target.stat().st_size, limit)
        before, after = await tools.probe(source), await tools.probe(target)
        self.assertAlmostEqual(before.audio_duration, after.audio_duration, delta=0.03)
        self.assertAlmostEqual(after.video_duration, after.audio_duration, delta=0.05)

        def audio(path):
            return subprocess.run(
                ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a", "-c", "copy", "-f", "hash", "-"],
                capture_output=True,
                check=True,
                timeout=20,
            ).stdout

        self.assertEqual(audio(source), audio(target))

    async def test_pq_tagged_source_tone_maps_to_bt709(self):
        filters = subprocess.run(["ffmpeg", "-filters"], capture_output=True, timeout=20).stdout
        if b"zscale" not in filters or b"tonemap " not in filters:
            self.skipTest("FFmpeg lacks SDR conversion filters")
        source = self.video_fixture(
            "pq.mp4", extra=("-x264-params", "colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc")
        )
        self.assertTrue((await self.tools.probe(source)).hdr)
        asset, _ = await self.tools.compatible_video(source, self.root)
        self.assertEqual((await self.tools.probe(asset.path(self.root))).transfer, "bt709")

    async def test_incompatible_audio_preserves_compatible_video(self):
        source = self.video_fixture("opus.mkv", audio="libopus")
        self.tools.ffmpeg = AsyncMock(wraps=self.tools.ffmpeg)

        asset, has_audio = await self.tools.compatible_video(source, self.root)

        self.assertTrue(has_audio)
        self.assertEqual((await self.tools.probe(asset.path(self.root))).audio_codec, "aac")
        mux, verification = (call.args[0] for call in self.tools.ffmpeg.call_args_list)
        self.assertEqual(mux[mux.index("-c:v") + 1], "copy")
        self.assertEqual(mux[mux.index("-c:a") + 1], "aac")
        self.assertIn("0:V:0", verification)
        self.assertNotIn("0:a:0", verification)

    async def test_encoder_initialization_failure_falls_back_once_to_cpu(self):
        source = self.video_fixture("vp9.webm", video="libvpx-vp9", audio="libopus")
        tools = MediaTools(replace(self.settings, video_encoder="h264_nvenc"))
        accelerated = []

        async def fail_nvenc(command, **kwargs):
            if "h264_nvenc" in command:
                accelerated.append(command)
                return ProcessResult(1, b"", b"[h264_nvenc] Cannot load libcuda.so.1")
            return await local_process(command, **kwargs)

        tools.ffmpeg = AsyncMock(wraps=tools.ffmpeg)
        with patch("services.media.run_process", side_effect=fail_nvenc):
            asset, has_audio = await tools.compatible_video(source, self.root)

        self.assertTrue(has_audio)
        self.assertEqual((await tools.probe(asset.path(self.root))).video_codec, "h264")
        self.assertEqual(len(accelerated), 1)
        self.assertEqual(tools.ffmpeg.await_count, 2)
        self.assertIn("libx264", tools.ffmpeg.call_args.args[0])

    async def test_fast_path_checks_late_frames_even_when_header_is_intact(self):
        source = self.video_fixture("corrupt.mp4", extra=("-movflags", "+faststart"))
        with source.open("r+b") as file:
            file.seek(-4000, 2)
            file.write(bytes(4000))
        self.tools.ffmpeg = AsyncMock(wraps=self.tools.ffmpeg)

        with self.assertRaises(MediaError):
            await self.tools.compatible_video(source, self.root)

        self.tools.ffmpeg.assert_awaited_once()
        self.assertIn("null", self.tools.ffmpeg.call_args.args[0])
        self.assertFalse((self.root / "video.mp4").exists())

    async def test_damaged_public_faststart_is_rejected(self):
        self.tools.public_original = True
        source = self.video_fixture("broken.mp4", extra=("-movflags", "+faststart"))
        raw = source.read_bytes()
        for payload in (raw[:-4000] + bytes(4000), raw[:-2000]):
            source.write_bytes(payload)
            with self.assertRaises(MediaError):
                await self.tools.compatible_video(source, self.root)
            self.assertFalse((self.root / "video.mp4").exists())

    async def test_truncated_mp4_is_rejected_and_partial_output_is_removed(self):
        source = self.video_fixture("truncated.mp4", extra=("-movflags", "+faststart"))
        source.write_bytes(source.read_bytes()[:-2000])

        with self.assertRaises(MediaError):
            await self.tools.compatible_video(source, self.root)

        self.assertFalse((self.root / "video.mp4").exists())
        self.assertEqual(list(self.root.glob(".video-*.mp4")), [])

    async def test_one_photo_without_music(self):
        photo = self.fixture("one.jpg", "red")
        asset, has_audio = await self.tools.slideshow([photo], None, self.root)
        info = await self.tools.probe(self.root / asset.filename)
        self.assertFalse(has_audio)
        self.assertAlmostEqual(info.duration, 3, delta=0.15)
        self.assertEqual(info.video_codec, "h264")

    async def test_audio_only_preserves_real_music_tags_and_embedded_cover(self):
        src = self.root / "track.m4a"
        cover = self.fixture("cover.jpg", "blue")
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=duration=1",
                "-i",
                str(cover),
                "-map",
                "0:a",
                "-map",
                "1:v",
                "-c:a",
                "aac",
                "-c:v",
                "copy",
                "-disposition:v",
                "attached_pic",
                "-metadata",
                "title=Тест",
                "-metadata",
                "artist=Artist",
                "-metadata",
                "album=Album",
                "-metadata",
                "album_artist=Ensemble",
                "-metadata",
                "track=2/12",
                "-metadata",
                "disc=1/2",
                "-metadata",
                "date=2026",
                "-metadata",
                "genre=Jazz",
                "-metadata",
                "comment=https://private.example",
                str(src),
            ],
            check=True,
            capture_output=True,
            timeout=20,
        )
        asset = await self.tools.extract_audio(src, self.root)
        self.assertIsNotNone(asset)
        self.assertEqual((asset.audio_title, asset.audio_performer), ("Тест", "Artist"))
        output = await self.tools.probe(asset.path(self.root))
        self.assertEqual(
            dict(output.music_tags),
            {
                "title": "Тест",
                "artist": "Artist",
                "album": "Album",
                "album_artist": "Ensemble",
                "track": "2/12",
                "disc": "1/2",
                "date": "2026",
                "genre": "Jazz",
            },
        )
        self.assertIsNotNone(output.cover_stream)
        info = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format_tags=comment",
                "-of",
                "json",
                str(asset.path(self.root)),
            ],
            timeout=10,
        )
        self.assertNotIn(b"private.example", info)

    async def test_audio_is_extracted_from_cached_video_only_when_requested(self):
        source = self.root / "source.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=red:s=160x120:d=1",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=1",
                "-c:v",
                "libx264",
                "-c:a",
                "aac",
                "-shortest",
                str(source),
            ],
            check=True,
            capture_output=True,
            timeout=20,
        )
        pipeline = MediaPipeline(self.settings, self.database, None)
        pipeline.local.tools = self.tools
        pipeline.local.tools.extract_audio = AsyncMock(wraps=self.tools.extract_audio)
        pipeline.local.video.download = AsyncMock(return_value=(source, "Fixture"))
        url = "https://youtu.be/fixture"
        video = await pipeline.fetch(url)
        pipeline.local.tools.extract_audio.assert_not_awaited()
        self.assertTrue((await self.tools.probe(video.video.path(video.directory))).audio_codec)
        audio = await pipeline.fetch(url, audio=True)
        info = await self.tools.probe(audio.audio.path(audio.directory))
        self.assertEqual(info.video_codec, "")
        self.assertEqual(info.audio_codec, "aac")
        self.assertAlmostEqual(info.duration, 1, delta=0.1)
        pipeline.local.tools.extract_audio.assert_awaited_once()
        pipeline.local.video.download.assert_awaited_once()
        self.assertEqual(await pipeline.fetch(url, audio=True), audio)
        self.assertEqual(pipeline.local.tools.extract_audio.await_count, 1)

    async def test_webp_with_jpeg_extension_is_still_converted_for_telegram(self):
        source = self.fixture("source.webp", "red")
        disguised = self.root / "photo.jpg"
        source.rename(disguised)
        asset = await self.tools.photo(disguised, self.root)
        self.assertNotEqual(asset.filename, disguised.name)
        self.assertEqual((await self.tools.probe(asset.path(self.root))).video_codec, "mjpeg")

    async def test_oversized_video_fits_in_one_encode_with_audio_and_full_duration(self):
        source = self.root / "large.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=640x360:rate=24:duration=10",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=10",
                "-c:v",
                "libx264",
                "-crf",
                "0",
                "-c:a",
                "aac",
                str(source),
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
        tools = MediaTools(replace(self.settings, max_upload_bytes=300000))
        tools.ffmpeg = AsyncMock(wraps=tools.ffmpeg)
        self.assertGreater(source.stat().st_size, 300000)
        asset, audio = await tools.compatible_video(source, self.root)
        self.assertTrue(audio)
        self.assertAlmostEqual(asset.duration, 10, delta=0.15)
        self.assertLessEqual(asset.path(self.root).stat().st_size, 300000)
        encodes = [call for call in tools.ffmpeg.call_args_list if "libx264" in call.args[0]]
        self.assertEqual(len(encodes), 1)

    async def test_multiple_photos_have_three_seconds_each_with_continuous_audio(self):
        photos = [self.fixture("one.jpg", "red"), self.fixture("two.jpg", "blue")]
        music = self.root / "music.m4a"
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=1.2",
                "-c:a",
                "aac",
                str(music),
            ],
            check=True,
            capture_output=True,
            timeout=20,
        )
        asset, has_audio = await self.tools.slideshow(photos, music, self.root)
        info = await self.tools.probe(self.root / asset.filename)
        self.assertTrue(has_audio)
        self.assertAlmostEqual(info.duration, 6, delta=0.15)
        self.assertEqual(info.audio_codec, "aac")
        for second, expected in (("0.1", "red"), ("4.0", "blue")):
            result = subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-ss",
                    second,
                    "-i",
                    str(self.root / asset.filename),
                    "-vf",
                    "crop=10:10:540:960",
                    "-frames:v",
                    "1",
                    "-pix_fmt",
                    "rgb24",
                    "-f",
                    "rawvideo",
                    "pipe:1",
                ],
                capture_output=True,
                check=True,
                timeout=20,
            )
            red, blue = sum(result.stdout[0::3]), sum(result.stdout[2::3])
            self.assertGreater(red if expected == "red" else blue, blue if expected == "red" else red)

    async def test_single_photo_has_three_seconds_and_short_audio_is_not_extended(self):
        photo = self.fixture("one.jpg", "red")
        for duration in (8, 1.2):
            music = self.root / "music.m4a"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    f"sine=frequency=440:duration={duration}",
                    "-c:a",
                    "aac",
                    str(music),
                ],
                check=True,
                capture_output=True,
                timeout=20,
            )
            asset, has_audio = await self.tools.slideshow([photo], music, self.root)
            self.assertTrue(has_audio)
            self.assertLessEqual(asset.duration, 5.0)
            self.assertAlmostEqual(asset.duration, min(3, duration), delta=0.1)

    async def test_all_slides_follow_full_live_duration_and_preserve_motion(self):
        photos = [self.fixture("one.jpg", "red"), self.fixture("two.jpg", "blue")]
        clip = self.root / "motion.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=160x120:rate=15:duration=3.4",
                "-c:v",
                "libx264",
                str(clip),
            ],
            check=True,
            capture_output=True,
            timeout=20,
        )
        music = self.root / "music.m4a"
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=1",
                "-c:a",
                "aac",
                str(music),
            ],
            check=True,
            capture_output=True,
            timeout=20,
        )
        asset, has_audio = await self.tools.slideshow(photos, music, self.root, motion={1: clip})
        self.assertAlmostEqual(asset.duration, 6.8, delta=0.1)
        self.assertTrue(has_audio)
        result = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-ss",
                "3.4",
                "-i",
                str(asset.path(self.root)),
                "-vf",
                "fps=5,scale=64:64",
                "-an",
                "-f",
                "framemd5",
                "-",
            ],
            capture_output=True,
            check=True,
            timeout=20,
        )
        hashes = {line.split(",")[-1] for line in result.stdout.decode().splitlines() if not line.startswith("#")}
        self.assertGreater(len(hashes), 3)

    async def test_multiple_live_photos_use_longest_with_two_second_minimum(self):
        photos = [self.fixture("one.jpg", "red"), self.fixture("two.jpg", "blue")]
        clips = []
        for index, duration in enumerate((1, 2.4)):
            clip = self.root / f"motion-{index}.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    f"testsrc2=size=160x120:rate=15:duration={duration}",
                    "-c:v",
                    "libx264",
                    str(clip),
                ],
                check=True,
                capture_output=True,
                timeout=20,
            )
            clips.append(clip)
        asset, _ = await self.tools.slideshow(photos, None, self.root, motion={0: clips[0], 1: clips[1]})
        self.assertAlmostEqual(asset.duration, 4.8, delta=0.1)
        asset, _ = await self.tools.slideshow(photos, None, self.root, motion={1: clips[0]})
        self.assertAlmostEqual(asset.duration, 4, delta=0.1)

    async def test_single_live_photo_is_not_cut_to_short_music(self):
        photo = self.fixture("one.jpg", "red")
        clip, music = self.root / "motion.mp4", self.root / "music.m4a"
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=160x120:rate=15:duration=6.4",
                "-c:v",
                "libx264",
                str(clip),
            ],
            check=True,
            capture_output=True,
            timeout=20,
        )
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=1",
                "-c:a",
                "aac",
                str(music),
            ],
            check=True,
            capture_output=True,
            timeout=20,
        )
        asset, has_audio = await self.tools.slideshow([photo], music, self.root, motion={0: clip})
        self.assertAlmostEqual(asset.duration, 6.4, delta=0.1)
        self.assertTrue(has_audio)
        limited = MediaTools(replace(self.settings, live_photo_limit=5))
        asset, _ = await limited.slideshow([photo], music, self.root, motion={0: clip})
        self.assertAlmostEqual(asset.duration, 5, delta=0.1)


@unittest.skipUnless(shutil.which("yt-dlp"), "yt-dlp is not installed")
class ExtractorOptionsTests(DatabaseFixture, unittest.TestCase):
    def test_real_cli_marks_and_skips_live_without_a_network_download(self):
        for status in ("is_live", "is_upcoming", "post_live", "was_live", "not_live"):
            with self.subTest(status=status):
                metadata = self.root / "live.json"
                metadata.write_text(
                    json.dumps(
                        {
                            "id": "fixture",
                            "title": "Live music",
                            "extractor": "test",
                            "extractor_key": "Test",
                            "live_status": status,
                            "is_live": status == "is_live",
                            "is_upcoming": status == "is_upcoming",
                            "formats": [
                                {
                                    "format_id": "ready",
                                    "url": "https://cdn.example/video.mp4",
                                    "ext": "mp4",
                                    "protocol": "https",
                                    "vcodec": "avc1",
                                    "acodec": "mp4a",
                                }
                            ],
                        }
                    ),
                    encoding="utf-8",
                )
                command = build_command(
                    self.settings, normalize_url("https://youtu.be/abc"), self.root, "http://127.0.0.1:1"
                )
                command = command[: command.index("--")] + [
                    "--simulate",
                    "--print",
                    "after_filter:THREDDOCK_ACCEPTED:%(id)s",
                    "--dump-single-json",
                    "--load-info-json",
                    str(metadata),
                ]
                result = subprocess.run(command, capture_output=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
                self.assertIn(LIVE_MARKER.encode(), result.stdout)
                self.assertEqual(b"THREDDOCK_ACCEPTED" in result.stdout, status in {"was_live", "not_live"})

    def test_instagram_prefers_ready_hd_but_does_not_degrade_to_low_resolution(self):
        formats = [
            {
                "format_id": "video-1080",
                "url": "https://cdn.example/video.mp4",
                "protocol": "https",
                "ext": "mp4",
                "width": 1080,
                "height": 1920,
                "vcodec": "vp9",
                "acodec": "none",
            },
            {
                "format_id": "audio",
                "url": "https://cdn.example/audio.m4a",
                "protocol": "https",
                "ext": "m4a",
                "vcodec": "none",
                "acodec": "mp4a",
            },
            {
                "format_id": "ready-480",
                "url": "https://cdn.example/low.mp4",
                "protocol": "https",
                "ext": "mp4",
                "width": 480,
                "height": 854,
                "vcodec": "h264",
                "acodec": "aac",
            },
        ]
        metadata = self.root / "ready-quality.json"
        for addition, expected in (
            (None, "video-1080+audio"),
            (
                {
                    "format_id": "ready-720",
                    "url": "https://cdn.example/hd.mp4",
                    "protocol": "https",
                    "ext": "mp4",
                    "width": 720,
                    "height": 1280,
                    "vcodec": "h264",
                    "acodec": "aac",
                },
                "ready-720",
            ),
            (
                {
                    "format_id": "ready-1080",
                    "url": "https://cdn.example/fullhd.mp4",
                    "protocol": "https",
                    "ext": "mp4",
                    "width": 1080,
                    "height": 1920,
                },
                "ready-1080",
            ),
            (
                {
                    "format_id": "ready-vp9",
                    "url": "https://cdn.example/vp9.mp4",
                    "protocol": "https",
                    "ext": "mp4",
                    "width": 1080,
                    "height": 1920,
                    "vcodec": "vp9",
                    "acodec": "aac",
                },
                "ready-1080",
            ),
        ):
            if addition:
                formats.append(addition)
            metadata.write_text(
                json.dumps(
                    {
                        "id": "fixture",
                        "title": "Fixture",
                        "extractor": "test",
                        "extractor_key": "Test",
                        "formats": formats,
                    }
                ),
                encoding="utf-8",
            )
            command = build_command(
                self.settings, normalize_url("https://www.instagram.com/reel/example/"), self.root, "http://127.0.0.1:1"
            )
            command = command[: command.index("--")] + [
                "--simulate",
                "--dump-single-json",
                "--load-info-json",
                str(metadata),
            ]
            result = subprocess.run(command, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
            self.assertEqual(json.loads(result.stdout.splitlines()[-1])["format_id"], expected)

    def test_fitting_fullhd_transcode_beats_lower_compatible_video_with_audio(self):
        metadata = self.root / "quality-vs-copy.json"
        formats = [
            {
                "format_id": "low",
                "url": "https://cdn.example/low.mp4",
                "protocol": "https",
                "ext": "mp4",
                "width": 720,
                "height": 1280,
                "vcodec": "h264",
                "acodec": "aac",
                "filesize": 10_000_000,
            },
            {
                "format_id": "high",
                "url": "https://cdn.example/high.mp4",
                "protocol": "https",
                "ext": "mp4",
                "width": 1080,
                "height": 1920,
                "vcodec": "vp9",
                "acodec": "none",
                "filesize": 22_000_000,
            },
            {
                "format_id": "audio",
                "url": "https://cdn.example/audio.m4a",
                "protocol": "https",
                "ext": "m4a",
                "vcodec": "none",
                "acodec": "aac",
                "filesize": 2_000_000,
            },
        ]
        metadata.write_text(
            json.dumps(
                {"id": "example", "title": "Fixture", "extractor": "test", "extractor_key": "Test", "formats": formats}
            )
        )
        for upload in (49_000_000, 500_000_000):
            with self.subTest(upload=upload):
                settings = replace(
                    self.settings,
                    max_download_bytes=500_000_000,
                    max_upload_bytes=upload,
                    api_base="http://127.0.0.1:8081",
                )
                command = build_command(
                    settings,
                    normalize_url("https://www.instagram.com/reel/example/"),
                    self.root,
                    "http://127.0.0.1:1",
                    expected_id="example",
                    require_audio=True,
                )
                command = command[: command.index("--")] + [
                    "--simulate",
                    "--dump-single-json",
                    "--load-info-json",
                    str(metadata),
                ]
                result = subprocess.run(command, capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
                selected = json.loads(result.stdout.splitlines()[-1])
                self.assertEqual([f["format_id"] for f in selected["requested_formats"]], ["high", "audio"])

    def test_instagram_prefers_fullhd_without_changing_other_sites(self):
        metadata = self.root / "quality.json"
        formats = [
            {
                "format_id": f"video-{resolution}",
                "url": f"https://cdn.example/{resolution}.mp4",
                "protocol": "https",
                "ext": "mp4",
                "width": resolution,
                "height": resolution * 16 // 9,
                "vcodec": "vp9",
                "acodec": "none",
            }
            for resolution in (720, 1080, 1440)
        ]
        formats.append(
            {
                "format_id": "audio",
                "url": "https://cdn.example/audio.m4a",
                "protocol": "https",
                "ext": "m4a",
                "vcodec": "none",
                "acodec": "mp4a",
            }
        )
        metadata.write_text(
            json.dumps(
                {"id": "fixture", "title": "Fixture", "extractor": "test", "extractor_key": "Test", "formats": formats}
            ),
            encoding="utf-8",
        )
        for url, expected in (
            ("https://www.instagram.com/reel/example/", "video-1080"),
            ("https://youtu.be/example", "video-1440"),
        ):
            command = build_command(self.settings, normalize_url(url), self.root, "http://127.0.0.1:1")
            command = command[: command.index("--")] + [
                "--simulate",
                "--dump-single-json",
                "--load-info-json",
                str(metadata),
            ]
            result = subprocess.run(command, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
            selected = json.loads(result.stdout.splitlines()[-1])
            self.assertEqual([f["format_id"] for f in selected["requested_formats"]], [expected, "audio"])

    def test_high_resolution_source_selection_uses_real_transport_budget(self):
        metadata = self.root / "large-quality.json"
        formats = [
            {
                "format_id": "1080",
                "url": "https://cdn.example/1080.mp4",
                "protocol": "https",
                "ext": "mp4",
                "width": 1920,
                "height": 1080,
                "vcodec": "avc1",
                "acodec": "mp4a",
                "filesize": 20_000_000,
            },
            {
                "format_id": "4k",
                "url": "https://cdn.example/4k.mp4",
                "protocol": "https",
                "ext": "mp4",
                "width": 3840,
                "height": 2160,
                "vcodec": "avc1",
                "acodec": "mp4a",
                "filesize": 40_000_000,
            },
        ]
        link = normalize_url("https://www.instagram.com/reel/example/")
        for size, codec, upload, expected in (
            (40_000_000, "avc1", 49_000_000, "4k"),
            (60_000_000, "avc1", 49_000_000, "1080"),
            (60_000_000, "hevc", 2_000_000_000, "4k"),
            (None, "avc1", 49_000_000, "1080"),
        ):
            with self.subTest(upload=upload, size=size, codec=codec):
                formats[1]["vcodec"] = codec
                if size is None:
                    formats[1].pop("filesize", None)
                else:
                    formats[1]["filesize"] = size
                metadata.write_text(
                    json.dumps(
                        {
                            "id": "fixture",
                            "title": "Fixture",
                            "extractor": "test",
                            "extractor_key": "Test",
                            "formats": formats,
                        }
                    )
                )
                settings = replace(
                    self.settings,
                    max_download_bytes=2_000_000_000,
                    max_upload_bytes=upload,
                    api_base="http://127.0.0.1:8081",
                )
                command = build_command(settings, link, self.root, "http://127.0.0.1:1")
                command = command[: command.index("--")] + [
                    "--simulate",
                    "--dump-single-json",
                    "--load-info-json",
                    str(metadata),
                ]
                result = subprocess.run(command, capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
                self.assertEqual(json.loads(result.stdout.splitlines()[-1])["format_id"], expected)

    def test_generic_extractor_reserves_space_for_audio_and_treats_estimates_as_hints(self):
        mib = 1024**2
        settings = replace(self.settings, max_download_bytes=256 * mib)
        link = normalize_url("https://youtu.be/example")
        metadata = self.root / "source-budget.json"
        video = {"url": "https://cdn.example/video.mp4", "vcodec": "vp9", "acodec": "none"}
        audio = {
            "format_id": "audio",
            "url": "https://cdn.example/audio.m4a",
            "vcodec": "none",
            "acodec": "mp4a",
            "filesize": 12 * mib,
        }
        for sizes, smaller, split_limit, expected in (
            ({"filesize": 240 * mib}, True, None, "full+audio"),
            ({"filesize": 250 * mib}, True, None, "hd+audio"),
            ({"filesize_approx": 300 * mib}, True, None, "hd+audio"),
            ({"filesize_approx": 300 * mib}, False, None, "full+audio"),
            ({"filesize": 240 * mib}, True, 174 * mib, "hd+audio"),
            ({"filesize": 240 * mib}, False, 174 * mib, "single"),
            ({"filesize": 240 * mib}, False, 174 * mib, None),
            ({}, False, 174 * mib, "full+audio"),
        ):
            with self.subTest(sizes=sizes, smaller=smaller, split=split_limit, expected=expected):
                command = build_command(settings, link, self.root, "http://127.0.0.1:1", split_limit=split_limit)
                command = command[: command.index("--")] + [
                    "--simulate",
                    "--dump-single-json",
                    "--load-info-json",
                    str(metadata),
                ]
                formats = [audio, dict(video, format_id="full", height=1080, **sizes)]
                if expected == "single":
                    formats.append(dict(video, format_id="single", height=720, acodec="aac", filesize=255 * mib))
                if smaller:
                    formats.append(dict(video, format_id="hd", height=720, filesize=120 * mib))
                    formats.append(dict(video, format_id="low", height=480, acodec="aac", filesize=20 * mib))
                metadata.write_text(
                    json.dumps(
                        {
                            "id": "test",
                            "title": "Fixture",
                            "extractor": "test",
                            "extractor_key": "Test",
                            "formats": formats,
                        }
                    ),
                    encoding="utf-8",
                )
                result = subprocess.run(command, capture_output=True, timeout=30)
                if expected is None:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(b"requested format", result.stderr.lower())
                    continue
                self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
                self.assertEqual(json.loads(result.stdout.splitlines()[-1])["format_id"], expected)

    def test_real_cli_selects_separate_https_streams_without_network(self):
        metadata = self.root / "fixture.json"
        metadata.write_text(
            json.dumps(
                {
                    "id": "fixture",
                    "title": "Fixture",
                    "extractor": "test",
                    "extractor_key": "Test",
                    "formats": [
                        {
                            "format_id": "combined",
                            "url": "https://cdn.example/720.mp4",
                            "protocol": "https",
                            "ext": "mp4",
                            "height": 720,
                            "vcodec": "avc1",
                            "acodec": "mp4a",
                        },
                        {
                            "format_id": "video",
                            "url": "https://cdn.example/1080.mp4",
                            "protocol": "https",
                            "ext": "mp4",
                            "height": 1080,
                            "vcodec": "avc1",
                            "acodec": "none",
                        },
                        {
                            "format_id": "audio",
                            "url": "https://cdn.example/audio.m4a",
                            "protocol": "https",
                            "ext": "m4a",
                            "vcodec": "none",
                            "acodec": "mp4a",
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        command = build_command(self.settings, normalize_url("https://youtu.be/abc"), self.root, "http://127.0.0.1:1")
        command = command[: command.index("--")] + [
            "--simulate",
            "--dump-single-json",
            "--load-info-json",
            str(metadata),
        ]
        result = subprocess.run(command, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        selected = json.loads(result.stdout.splitlines()[-1])
        self.assertEqual([item["format_id"] for item in selected["requested_formats"]], ["video", "audio"])
