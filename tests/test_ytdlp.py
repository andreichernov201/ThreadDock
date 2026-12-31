import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.errors import MediaError
from services.cookies import local_scope
from services.links import normalize_url
from services.processes import ProcessResult
from services.ytdlp import IDENTITY_MARKER, YtDlpAdapter, build_command, preferred_format, source_error
from tests.support import DatabaseFixture


class AdapterTests(DatabaseFixture, unittest.TestCase):
    def test_temporary_unavailability_is_not_classified_as_permanent(self):
        error = source_error(b"Video unavailable: HTTP Error 503: temporary service failure")
        self.assertEqual(error.code, "source_temporary")
        self.assertTrue(error.retryable)
        for status in (500, 502, 504):
            self.assertTrue(source_error(f"HTTP Error {status}".encode()).retryable)
        self.assertEqual(source_error(b"HTTP Error 429: Too Many Requests").code, "source_rate_limited")

    def test_tiktok_challenge_is_explained(self):
        self.assertEqual(source_error(b"Video not available, status code 0").code, "source_blocked")

    def test_youtube_public_bot_check_is_not_private_or_age_restricted(self):
        for phrase in ("Sign in to confirm you're not a bot", "Sign in to confirm you’re not a bot"):
            error = source_error(("ERROR: [youtube] " + phrase + ". Use --cookies-from-browser.").encode())
            self.assertEqual(error.code, "source_blocked")
            self.assertTrue(error.retryable)
            self.assertNotIn("cookies", str(error))
        for phrase in ("Sign in to confirm your age", "Private video", "This video is age-restricted"):
            error = source_error(("ERROR: [youtube] " + phrase).encode())
            self.assertEqual(error.code, "authentication")
            self.assertFalse(error.retryable)
        self.assertEqual(
            source_error(b"ERROR: Private video. Sign in to confirm you are not a bot").code, "authentication"
        )

    def test_explicit_access_denial_precedes_network_and_bot_check(self):
        for message in (
            "Private video. HTTP Error 403",
            "Sign in to confirm your age. HTTP Error 403",
            "Login required; connection reset",
            "This video is DRM protected",
            "only available to subscribers",
            "Private video: sign in to confirm you are not a bot",
        ):
            with self.subTest(message=message):
                error = source_error(message.encode())
                self.assertEqual(error.code, "authentication")
                self.assertFalse(error.retryable)
        self.assertEqual(source_error(b"Video has been removed. HTTP Error 404").code, "source_not_found")

    def test_unauthorized_source_is_not_retried_as_an_extractor_bug(self):
        error = source_error(b"401 Unauthorized")
        self.assertEqual(error.code, "authentication")
        self.assertFalse(error.retryable)

    def test_retries_are_bounded_and_missing_fragments_abort_the_download(self):
        command = build_command(self.settings, normalize_url("https://vt.tiktok.com/abc/"), self.root, "http://guard")
        for flag, value in (
            ("--retries", "1"),
            ("--fragment-retries", "1"),
            ("--extractor-retries", "0"),
            ("--concurrent-fragments", "3"),
        ):
            self.assertEqual(command[command.index(flag) + 1], value)
        self.assertIn("--abort-on-unavailable-fragments", command)
        self.assertNotIn("--write-info-json", command)

    def test_external_ffmpeg_fallback_has_local_only_inputs(self):
        command = build_command(self.settings, normalize_url("https://youtu.be/abc"), self.root, "http://guard")
        self.assertEqual(command[command.index("--downloader") + 1], "native")
        expected = "ffmpeg_i:-protocol_whitelist file,pipe,crypto"
        self.assertEqual(command[command.index("--downloader-args") + 1], expected)
        self.assertEqual(command[command.index("--postprocessor-args") + 1], expected)

    def test_upstream_errors_never_echo_credentials(self):
        error = source_error(b"ERROR: 503 https://cdn.example/video?token=private")
        self.assertTrue(error.retryable)
        self.assertNotIn("private", str(error))
        self.assertNotIn("https", str(error))

    def test_instagram_verified_fallback_sets_a_floor_for_every_video_selector(self):
        link = normalize_url("https://www.instagram.com/reel/fixture")
        for split_limit in (None, 24_000_000):
            selection = preferred_format(self.settings, link, split_limit=split_limit, minimum_dimensions=(720, 1280))
            video_parts = [
                part for option in selection.split("/") for part in option.split("+") if not part.startswith("ba")
            ]
            self.assertTrue(video_parts)
            for part in video_parts:
                self.assertIn("[width>=720][height>=1280]", part)


class SessionPreservationTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    async def test_downloading_a_file_uses_a_separate_progress_window(self):
        settings = replace(self.settings, download_timeout=215, extractor_timeout=30)
        with (
            patch("services.ytdlp.SafeProxy") as proxy,
            patch("services.ytdlp.run_process", return_value=ProcessResult(0, b"", b"")) as process,
        ):
            proxy.return_value.__aenter__.return_value = SimpleNamespace(url="http://guard")
            (self.root / "source-001.mp4").write_bytes(b"fixture")
            await YtDlpAdapter(settings).download(normalize_url("https://youtu.be/abc"), self.root)
        options = process.await_args.kwargs
        self.assertEqual((options["timeout"], options["progress_timeout"]), (215, 30))
        self.assertEqual(options["watch_directory"], self.root)
        self.assertEqual(options["max_disk_bytes"], settings.max_download_bytes * 3)

    async def test_public_worker_reserves_real_merge_space_without_shrinking_single_downloads(self):
        from worker.settings import WorkerSettings

        mib = 1024**2
        settings = WorkerSettings(max_download_bytes=256 * mib, public_prepare_source_bytes=256 * mib)
        link = normalize_url("https://youtu.be/abc")
        with (
            patch("services.ytdlp.SafeProxy") as proxy,
            patch("services.ytdlp.shutil.disk_usage", return_value=SimpleNamespace(free=384 * mib)) as usage,
            patch("services.ytdlp.run_process", return_value=ProcessResult(0, b"", b"")) as process,
        ):
            proxy.return_value.__aenter__.return_value = SimpleNamespace(url="http://guard")
            (self.root / "source-001.mp4").write_bytes(b"fixture")
            await YtDlpAdapter(settings).download(link, self.root)
            usage.assert_called_once_with(self.root)
            command = process.await_args.args[0]
            self.assertEqual(command[command.index("--max-filesize") + 1], str(256 * mib))
            expected = preferred_format(settings, link, split_limit=368 * mib * 95 // 200)
            self.assertEqual(command[command.index("--format") + 1], expected)
            self.assertEqual(process.await_args.kwargs["max_disk_bytes"], 368 * mib)
            usage.return_value.free = 16 * mib
            with self.assertRaises(MediaError) as caught:
                await YtDlpAdapter(settings).download(link, self.root)
            self.assertEqual(caught.exception.code, "disk_full")
            process.assert_awaited_once()

    async def test_filtered_live_status_has_a_specific_nonretryable_error(self):
        for marker in (b'true:false:"is_live"', b'false:true:"is_upcoming"', b'false:false:"post_live"'):
            with (
                patch("services.ytdlp.SafeProxy") as proxy,
                patch(
                    "services.ytdlp.run_process",
                    new=AsyncMock(return_value=ProcessResult(0, b"THREDDOCK_LIVE:" + marker, b"")),
                ),
            ):
                proxy.return_value.__aenter__.return_value = SimpleNamespace(url="http://guard")
                with self.assertRaises(MediaError) as caught:
                    await YtDlpAdapter(self.settings).download(normalize_url("https://youtu.be/abc"), self.root)
                self.assertEqual(caught.exception.code, "live_unsupported")
                self.assertFalse(caught.exception.retryable)

    async def test_instagram_exact_post_marker_rejects_another_result(self):
        link = normalize_url("https://www.instagram.com/reel/example/")
        path = self.root / "source-001.mp4"
        path.write_bytes(b"fixture")
        with (
            patch("services.ytdlp.SafeProxy") as proxy,
            patch("services.ytdlp.run_process", new_callable=AsyncMock) as process,
        ):
            proxy.return_value.__aenter__.return_value = SimpleNamespace(url="http://guard")
            process.return_value = ProcessResult(0, f'{IDENTITY_MARKER}"example"'.encode(), b"")
            result, _ = await YtDlpAdapter(self.settings).download(link, self.root, expected_id="example")
            self.assertEqual(result, path)
            command = process.await_args.args[0]
            self.assertIn("id = 'example'", command[command.index("--match-filter") + 1])
            process.return_value = ProcessResult(0, f'{IDENTITY_MARKER}"another"'.encode(), b"")
            with self.assertRaises(MediaError) as caught:
                await YtDlpAdapter(self.settings).download(link, self.root, expected_id="example")
            self.assertEqual(caught.exception.code, "incomplete_album")

    async def test_failed_extractor_cannot_erase_the_installed_session(self):
        original = self.root / "installed-session.txt"
        original.write_bytes(b"fixture-session")
        settings = replace(self.settings, cookies_file=original)
        copies = []

        async def rejected(command, **kwargs):
            from pathlib import Path

            cookie_copy = Path(command[command.index("--cookies") + 1])
            copies.append(cookie_copy.read_bytes())
            cookie_copy.write_bytes(b"")
            return ProcessResult(1, b"", b"401 Unauthorized")

        with (
            patch("services.ytdlp.SafeProxy") as proxy,
            patch("services.ytdlp.run_process", new=AsyncMock(side_effect=rejected)),
        ):
            proxy.return_value.__aenter__.return_value = SimpleNamespace(url="http://guard")
            for name in ("first", "second"):
                work = self.root / name
                work.mkdir()
                with self.assertRaises(MediaError):
                    await YtDlpAdapter(settings, scope=local_scope(settings, use_cookies=True)).download(
                        normalize_url("https://www.instagram.com/reel/example/"), work
                    )
        self.assertEqual(copies, [b"fixture-session", b"fixture-session"])
        self.assertEqual(original.read_bytes(), b"fixture-session")
