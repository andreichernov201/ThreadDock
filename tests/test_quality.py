import unittest
from dataclasses import replace

from services.quality import MediaInfo, Strategy, plan_quality


class QualityTests(unittest.TestCase):
    source = MediaInfo(120, 720, 1280, "h264", "aac", "yuv420p", "LC", 2, 60, audio_bitrate=192_000)

    def test_all_profiles_prefer_original(self):
        for strategy in Strategy:
            plan = plan_quality(self.source, 49_000_000, 0.9, False, strategy)
            self.assertTrue(plan.copy_audio and plan.copy_video)
            self.assertEqual(plan.strategy, Strategy.ORIGINAL)

    def test_oversize_or_incompatible_video_can_keep_audio(self):
        for codec in ("h264", "hevc", "av1", "vp9"):
            plan = plan_quality(
                replace(self.source, video_codec=codec), 49_000_000, 0.9, codec == "h264", Strategy.BALANCED
            )
            self.assertTrue(plan.copy_audio)
            self.assertFalse(plan.copy_video)
            self.assertEqual(plan.audio_bitrate, self.source.audio_bitrate)
            self.assertEqual(plan.bounds, (1920, 1080, 60))

    def test_tight_budget_limits_audio_and_preserves_video_floor(self):
        plan = plan_quality(self.source, 3_000_000, 0.8, True, Strategy.BALANCED)
        self.assertFalse(plan.copy_audio)
        self.assertEqual(plan.audio_bitrate, 64_000)
        self.assertGreaterEqual(plan.video_bitrate, 80_000)

    def test_large_transport_can_preserve_high_resolution_without_upscaling_1080p(self):
        source = replace(self.source, width=3840, height=2160, video_codec="hevc")
        high = plan_quality(source, 2_000_000_000, 0.9, False, Strategy.BALANCED)
        self.assertEqual(high.bounds, (3840, 2160, 60))
        self.assertEqual(high.video_bitrate, 50_000_000)
        middle = plan_quality(source, 200_000_000, 0.9, False, Strategy.BALANCED)
        self.assertEqual(middle.bounds, (2560, 1440, 60))
        cloud = plan_quality(source, 49_000_000, 0.9, False, Strategy.BALANCED)
        self.assertEqual(cloud.bounds, (1920, 1080, 60))
        ordinary = plan_quality(replace(source, width=1920, height=1080), 2_000_000_000, 0.9, False, Strategy.BALANCED)
        self.assertEqual(ordinary.bounds, (1920, 1080, 60))
        original = plan_quality(replace(source, video_codec="h264"), 49_000_000, 0.9, False, Strategy.BALANCED)
        self.assertTrue(original.copy_video)
