import logging
import os
import tempfile
import unittest
from pathlib import Path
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

    def test_apify_budget_is_configurable_and_zero_disables_reservations(self):
        self.assertEqual(self.settings({}).apify_monthly_max_cents, 500)
        self.assertEqual(self.settings({"APIFY_MONTHLY_MAX_CENTS": "1500"}).apify_monthly_max_cents, 1500)
        self.assertEqual(self.settings({"APIFY_MONTHLY_MAX_CENTS": "0"}).apify_monthly_max_cents, 0)
        for value in ("-1", "inf", "1000000001", "1.50"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.settings({"APIFY_MONTHLY_MAX_CENTS": value})
        with self.assertRaises(ValueError):
            Settings(token="", apify_monthly_max_cents=True)

    def test_bad_numbers_boolean_and_ids(self):
        for environment in (
            {"DOWNLOAD_WORKERS": "0"},
            {"QUEUE_USER_CAPACITY": "0"},
            {"DOWNLOAD_TIMEOUT_SECONDS": "nan"},
            {"REQUEST_TIMEOUT_SECONDS": "1801"},
            {"REQUEST_TIMEOUT_SECONDS": "0"},
            {"ENABLE_BUSINESS": "maybe"},
            {"ALLOWED_GROUP_IDS": "text"},
            {"DOWNLOAD_NETWORK_PROCESSES": "0"},
            {"MEDIA_COMPUTE_PROCESSES": "17"},
            {"FFMPEG_VIDEO_ENCODER": "incompatible"},
        ):
            with self.subTest(environment=environment), self.assertRaises(ValueError):
                self.settings(environment)

    def test_worker_and_core_share_a_finite_request_ceiling(self):
        from worker.settings import load_worker

        for value, expected in ((None, 600), ("45", 45), ("1800", 1800)):
            environment = {"REQUEST_TIMEOUT_SECONDS": value} if value else {}
            self.assertEqual(self.settings(environment).request_timeout, expected)
            with patch.dict(os.environ, environment, clear=True):
                self.assertEqual(load_worker(False).request_timeout, expected)
        with patch.dict(os.environ, {"REQUEST_TIMEOUT_SECONDS": "1801"}, clear=True), self.assertRaises(ValueError):
            load_worker(False)
        with self.assertRaises(ValueError):
            Settings(token="", request_timeout=1801)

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
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            environment = {
                "MEDIA_MODE": "isolated",
                "MEDIA_SHARED_SLOTS": "2",
                "MEDIA_SOCKET": str(root / "media.sock"),
                "MEDIA_PREVIEW_SOCKET": str(root / "preview.sock"),
            }
            settings = self.settings(environment)
            self.assertEqual(settings.media_shared_slots, 2)
            self.assertEqual(settings.preview_socket, environment["MEDIA_PREVIEW_SOCKET"])

    def test_isolated_socket_paths_must_be_absolute_and_distinct(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            environment = {
                "MEDIA_MODE": "isolated",
                "MEDIA_SOCKET": str(root / "media.sock"),
                "MEDIA_PREVIEW_SOCKET": str(root / "preview.sock"),
                "MEDIA_AUTH_SOCKET": str(root / "auth.sock"),
                "MEDIA_AUTH_PROFILE": "test",
                "MEDIA_EXTRA_SOCKETS": str(root / "extra.sock"),
            }
            self.assertEqual(self.settings(environment).media_mode, "isolated")
            for name in ("MEDIA_SOCKET", "MEDIA_PREVIEW_SOCKET", "MEDIA_AUTH_SOCKET", "MEDIA_EXTRA_SOCKETS"):
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, "Invalid MEDIA_EXTRA_SOCKETS"):
                    self.settings({**environment, name: "relative.sock"})
            with self.assertRaisesRegex(ValueError, "Invalid MEDIA_EXTRA_SOCKETS"):
                self.settings({**environment, "MEDIA_EXTRA_SOCKETS": str(root / "unused" / ".." / "preview.sock")})

    def test_scratch_reserve_cannot_lower_the_durable_archive_floor(self):
        self.assertEqual(self.settings({}).effective_media_min_free_bytes, 1024 * 1024**2)
        with self.assertRaises(ValueError):
            self.settings({"MEDIA_SCRATCH_MIN_FREE_MB": "16"})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            settings = self.settings(
                {
                    "MEDIA_MODE": "isolated",
                    "MEDIA_SOCKET": str(root / "media.sock"),
                    "MEDIA_PREVIEW_SOCKET": str(root / "preview.sock"),
                    "STORAGE_MODE": "sqlcipher",
                    "STORAGE_KEY_DIRECTORY": str(root / "keys"),
                    "STORAGE_MEDIA_SCRATCH": str(root / "ram"),
                    "DATABASE_KEY_VERSION": "1",
                    "ATTACHMENT_KEY_VERSION": "1",
                    "STORAGE_EXPECTED_GENERATION": "2",
                    "MEDIA_SCRATCH_MIN_FREE_MB": "16",
                }
            )
            self.assertEqual(settings.min_free_bytes, 1024 * 1024**2)
            self.assertEqual(settings.effective_media_min_free_bytes, 16 * 1024**2)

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
