"""The public source allowance must not expand the IPC or authorized limits."""

import asyncio
import os
import tempfile
import unittest
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from config import PUBLIC_PREPARE_SOURCE_MAX_BYTES, Settings, load_settings
from core.models import RenderOptions
from services import media_wire as wire
from services.cookies import remote_profile
from services.links import normalize_url
from services.media_ipc import RemoteMedia
from worker.server import Server
from worker.settings import WorkerSettings, load_worker

MIB = 1024**2
NORMAL = 64 * MIB
LARGE = PUBLIC_PREPARE_SOURCE_MAX_BYTES
OPTION = "MEDIA_PUBLIC_PREPARE_SOURCE_MB"


class SourceAllowanceSettingsTests(unittest.TestCase):
    def test_operator_configuration_is_opt_in_and_bounded(self):
        with tempfile.TemporaryDirectory() as work, patch("config.load_dotenv"):
            root = Path(work)
            core_env = {
                "MEDIA_MODE": "isolated",
                "MEDIA_SOCKET": str(root / "media"),
                "MEDIA_PREVIEW_SOCKET": str(root / "preview"),
                "MAX_DOWNLOAD_MB": "64",
            }
            for raw, expected in ((None, 0), ("0", 0), ("256", LARGE)):
                with self.subTest(raw=raw):
                    env = core_env | ({OPTION: raw} if raw is not None else {})
                    with patch.dict(os.environ, env, clear=True):
                        core, worker = load_settings(require_token=False), load_worker(False)
                    self.assertEqual(
                        (core.public_prepare_source_bytes, worker.public_prepare_source_bytes), (expected,) * 2
                    )
                    self.assertEqual((core.max_download_bytes, worker.max_download_bytes), (NORMAL,) * 2)
            for raw in ("257", "-1", "unknown"):
                with (
                    self.subTest(raw=raw),
                    patch.dict(os.environ, core_env | {OPTION: raw}, clear=True),
                ):
                    with self.assertRaises(ValueError):
                        load_settings(require_token=False)
                    with self.assertRaises(ValueError):
                        load_worker(False)
            cookies = root / "cookies.txt"
            cookies.touch()
            with patch.dict(
                os.environ,
                {OPTION: "256", "WORKER_COOKIES_FILE": str(cookies), "MEDIA_AUTH_PROFILE": "key"},
                clear=True,
            ):
                self.assertEqual(load_worker(True).public_prepare_source_bytes, 0)
        with self.assertRaises(ValueError):
            Settings(token="", public_prepare_source_bytes=LARGE)


class PublicPrepareBudgetTests(unittest.IsolatedAsyncioTestCase):
    def request(self, source: object = LARGE):
        return {
            "budget_ms": 1000,
            "limits": {key: getattr(WorkerSettings(), key) for key in wire.LIMITS},
            "params": {"source_limit_bytes": source},
        }

    async def test_core_adds_hint_only_to_public_prepare_with_unchanged_response_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            settings = Settings(
                token="",
                media_mode="isolated",
                media_socket=str(directory / "public"),
                preview_socket=str(directory / "preview"),
                media_auth_socket=str(directory / "private"),
                media_auth_profile="key",
                cookies_allowed_user_ids=frozenset({1}),
                max_download_bytes=NORMAL,
                public_prepare_source_bytes=LARGE,
            )
            link = normalize_url("https://youtu.be/abc")
            for client, expected in (
                (RemoteMedia(settings), LARGE),
                (RemoteMedia(replace(settings, public_prepare_source_bytes=0)), None),
                (RemoteMedia(settings, remote_profile("key")), None),
            ):

                @asynccontextmanager
                async def request(op, params):
                    self.assertEqual(op, "prepare")
                    self.assertEqual(params.get("source_limit_bytes"), expected)
                    yield None, {}

                with (
                    patch.object(client, "_request", request),
                    patch("services.media_ipc.wire.decode_bundle", return_value=(None, [])) as decode,
                ):
                    await client.prepare(link, directory, render=RenderOptions(), prefer_tiktok_page=False)
                    self.assertEqual(decode.call_args.args[1]["max_download_bytes"], NORMAL)

    async def test_public_allowance_is_clamped_and_never_implicit(self):
        request = self.request()
        for options, expected in ((0, 0), (128 * MIB, 128 * MIB), (LARGE, LARGE)):
            with self.subTest(options=options):
                server = Server(WorkerSettings(public_prepare_source_bytes=options))
                with patch.object(server, "_lease", new_callable=AsyncMock) as work:
                    await server._run(None, None, "job", "prepare", request)
                    passed = work.await_args.args
                    self.assertEqual(passed[3].max_download_bytes, NORMAL)
                    self.assertEqual(passed[3].public_prepare_source_bytes, expected)
                    self.assertEqual(passed[5], {})
                    work.reset_mock()
                    await server._run(None, None, "job", "prepare", {**request, "params": {}})
                    self.assertEqual(work.await_args.args[3].public_prepare_source_bytes, 0)
        self.assertEqual(request["params"], {"source_limit_bytes": LARGE})

    async def test_other_ops_and_profiles_cannot_negotiate_a_source_allowance(self):
        request = self.request()
        for profile in (wire.OFFLINE, remote_profile("key")):
            server = Server(WorkerSettings(profile=profile, public_prepare_source_bytes=LARGE))
            with self.subTest(profile=profile), self.assertRaises(ValueError):
                await server._run(None, None, "job", "prepare", request)
        server = Server(WorkerSettings(public_prepare_source_bytes=LARGE))
        for op in ("resolve", "audio", "preview"):
            with self.subTest(op=op), self.assertRaises(ValueError):
                await server._run(None, None, "job", op, request)
            with patch.object(server, "_lease", new_callable=AsyncMock) as work:
                await server._run(None, None, "job", op, {**request, "params": {}})
                self.assertEqual(work.await_args.args[3].max_download_bytes, NORMAL)
        for value in (True, 0, -1, LARGE + 1, str(LARGE)):
            with self.subTest(value=value), self.assertRaises(ValueError):
                await server._run(None, None, "job", "prepare", self.request(value))

    async def test_extraction_accepts_large_source_but_oversize_bundle_never_starts_streaming(self):
        server = Server(WorkerSettings(public_prepare_source_bytes=LARGE))
        writer = Mock()
        reader = asyncio.StreamReader()
        for sizes, expected in (((3 * MIB,), "result"), ((44 * MIB,) * 3, "error")):
            with (
                self.subTest(sizes=sizes),
                patch("worker.server.execute", new_callable=AsyncMock) as extract,
                patch("worker.server.wire.send", new_callable=AsyncMock) as frame,
                patch("worker.server.wire.send_file", new_callable=AsyncMock) as send,
            ):
                extract.return_value = ({"files": [[".mp4", size] for size in sizes]}, list(map(Path, map(str, sizes))))
                await server._run(reader, writer, "job", "prepare", self.request())
                used_settings = extract.await_args.args[0]
                self.assertEqual(used_settings.max_download_bytes, LARGE)
                self.assertEqual(used_settings.max_upload_bytes, 49_000_000)
                self.assertEqual(frame.await_args.args[2], expected)
                if expected == "error":
                    self.assertEqual(frame.await_args.args[3]["code"], "file_too_large")
                    send.assert_not_awaited()
                else:
                    send.assert_awaited_once()
