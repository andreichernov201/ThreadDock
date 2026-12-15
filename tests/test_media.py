import json
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, patch

from core.errors import MediaError
from core.models import Asset
from services import media_wire
from services.media import MediaInfo, MediaTools, parse_probe
from tests.support import DatabaseFixture


class ProbeTests(unittest.TestCase):
    def test_video_and_audio_are_detected(self):
        payload = json.dumps(
            {
                "format": {"duration": "1.5"},
                "streams": [
                    {"codec_type": "video", "codec_name": "h264", "width": 320, "height": 240},
                    {"codec_type": "audio", "codec_name": "aac"},
                ],
            }
        ).encode()
        info = parse_probe(payload)
        self.assertEqual((info.video_codec, info.audio_codec, info.duration), ("h264", "aac", 1.5))

    def test_probe_does_not_promote_video_metadata_or_use_large_cover(self):
        payload = {
            "format": {"duration": "1", "tags": {"title": "Video title", "comment": "private"}},
            "streams": [
                {"codec_type": "audio", "codec_name": "aac"},
                {
                    "index": 1,
                    "codec_type": "video",
                    "codec_name": "mjpeg",
                    "width": 5000,
                    "height": 5000,
                    "disposition": {"attached_pic": 1},
                },
            ],
        }
        audio = parse_probe(json.dumps(payload).encode())
        self.assertIsNone(audio.cover_stream)
        self.assertEqual(dict(audio.music_tags), {"title": "Video title"})
        payload["streams"].append({"codec_type": "video", "codec_name": "h264"})
        video = parse_probe(json.dumps(payload).encode())
        self.assertEqual(video.music_tags, ())

    def test_invalid_and_non_finite_duration_is_rejected(self):
        for payload in (b"broken", b'{"format":{"duration":"nan"}}', b'{"format":{"duration":"inf"}}'):
            with self.subTest(payload=payload), self.assertRaises(MediaError):
                parse_probe(payload)


class MusicWireTests(unittest.TestCase):
    def test_audio_metadata_round_trip_keeps_non_ascii_titles(self):
        track = Asset("audio.m4a", "audio", audio_title="Я" * 64, audio_performer="Björk")
        fields = media_wire.audio_labels(track)
        self.assertEqual(media_wire.read_audio_labels({"duration": 12, **fields}, "audio", "duration"), fields)
        self.assertEqual(media_wire.read_audio_labels({"duration": 12}, "audio", "duration"), {})
        for raw, kind in ((fields, "video"), ({**fields, "audio_title": "Я" * 65}, "audio")):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                media_wire.read_audio_labels(raw, kind)


class SlideshowLimitTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    async def test_encoding_timeout_is_not_retried_as_network_failure(self):
        tools = MediaTools(self.settings)
        with patch(
            "services.media.run_process",
            new=AsyncMock(side_effect=MediaError("deadline", code="timeout", retryable=True)),
        ):
            with self.assertRaises(MediaError) as caught:
                await tools.ffmpeg(["-f", "null", "-"], self.root)
        self.assertEqual(caught.exception.code, "processing_timeout")
        self.assertFalse(caught.exception.retryable)

    async def test_live_duration_total_is_checked_before_rendering(self):
        tools = MediaTools(replace(self.settings, max_duration=5))
        tools.probe = AsyncMock(return_value=MediaInfo(3.4, 160, 120, "h264", ""))
        tools.ffmpeg = AsyncMock()
        with self.assertRaises(MediaError) as caught:
            await tools.slideshow(
                [self.root / "one.jpg", self.root / "two.jpg"],
                None,
                self.root,
                motion={1: self.root / "motion.mp4"},
            )
        self.assertEqual(caught.exception.code, "duration_limit")
        tools.ffmpeg.assert_not_awaited()
