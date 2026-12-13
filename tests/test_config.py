import logging
import os
import unittest
from unittest.mock import patch

from config import Settings, load_settings
from core.errors import MediaError
from core.logging import SafeFormatter
from services.http import check_https_url


class ConfigurationTests(unittest.TestCase):
    def settings(self, environment):
        with patch("config.load_dotenv"), patch.dict(os.environ, environment, clear=True):
            return load_settings(require_token=False)

    def test_environment_and_group_ids(self):
        settings = self.settings({"DOWNLOAD_WORKERS": "3", "ALLOWED_GROUP_IDS": "-1, -2", "ENABLE_BUSINESS": "false"})
        self.assertEqual(settings.workers, 3)
        self.assertEqual(settings.groups_enabled, frozenset({-1, -2}))
        self.assertFalse(settings.business_enabled)

    def test_cookie_access_requires_explicit_positive_user_ids(self):
        self.assertFalse(self.settings({}).cookies_allowed_user_ids)
        self.assertEqual(self.settings({"COOKIES_ALLOWED_USER_IDS": "10, 20"}).cookies_allowed_user_ids, {10, 20})
        for value in ("0", "-1", "*", "10, bad"):
            with self.assertRaises(ValueError):
                self.settings({"COOKIES_ALLOWED_USER_IDS": value})

    def test_bad_numbers_boolean_and_ids(self):
        for environment in (
            {"DOWNLOAD_WORKERS": "0"},
            {"QUEUE_USER_CAPACITY": "0"},
            {"DOWNLOAD_TIMEOUT_SECONDS": "nan"},
            {"REQUEST_TIMEOUT_SECONDS": "61"},
            {"REQUEST_TIMEOUT_SECONDS": "0"},
            {"ENABLE_BUSINESS": "maybe"},
            {"ALLOWED_GROUP_IDS": "text"},
            {"DOWNLOAD_NETWORK_PROCESSES": "0"},
            {"MEDIA_COMPUTE_PROCESSES": "17"},
            {"FFMPEG_VIDEO_ENCODER": "incompatible"},
        ):
            with self.subTest(environment=environment), self.assertRaises(ValueError):
                self.settings(environment)

    def test_personal_queue_limit_is_configurable(self):
        self.assertEqual(self.settings({}).queue_user_capacity, 20)
        self.assertEqual(self.settings({"QUEUE_USER_CAPACITY": "3"}).queue_user_capacity, 3)

    def test_shared_slots_are_opt_in_and_isolated_only(self):
        self.assertEqual(self.settings({}).media_shared_slots, 0)
        with self.assertRaises(ValueError):
            self.settings({"MEDIA_SHARED_SLOTS": "1"})
        with self.assertRaises(ValueError):
            Settings(token="", media_mode="isolated", media_shared_slots=True)
        for value in ("-1", "17", "bad"):
            with self.assertRaises(ValueError):
                self.settings({"MEDIA_MODE": "isolated", "MEDIA_SHARED_SLOTS": value})
        self.assertEqual(self.settings({"MEDIA_MODE": "isolated", "MEDIA_SHARED_SLOTS": "2"}).media_shared_slots, 2)

    def test_process_slots_and_encoder_are_configurable(self):
        settings = self.settings(
            {"DOWNLOAD_NETWORK_PROCESSES": "3", "MEDIA_COMPUTE_PROCESSES": "2", "FFMPEG_VIDEO_ENCODER": "h264_nvenc"}
        )
        self.assertEqual(
            (settings.network_processes, settings.compute_processes, settings.video_encoder), (3, 2, "h264_nvenc")
        )

    def test_cloud_upload_limit_is_checked(self):
        with self.assertRaises(ValueError):
            Settings(token="", max_upload_bytes=100_000_000)

    def test_http_adapter_rejects_unsafe_schemes_and_credentials(self):
        for url in (
            "http://example.com/a",
            "file:///etc/passwd",
            "https://user:pass@example.com/a",
            "https://example.com:444/a",
        ):
            with self.subTest(url=url), self.assertRaises(MediaError):
                check_https_url(url)

    def test_formatter_removes_tokens_and_urls(self):
        record = logging.LogRecord(
            "test",
            logging.ERROR,
            "file",
            1,
            "Failed https://cdn.example/video?secret=123 123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef",
            (),
            None,
        )
        result = SafeFormatter("%(message)s").format(record)
        self.assertNotIn("secret", result)
        self.assertNotIn("ABCDEFGHIJKLMNOPQRSTUVWXYZ", result)
