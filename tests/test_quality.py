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
