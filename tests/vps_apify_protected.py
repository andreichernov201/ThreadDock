"""Opt-in protected deployment and configuration-only Apify reload."""

import asyncio
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext, redirect_stdout
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from config import load_settings
from core.instagram_apify import APIFY_SOCKET
from scripts import isolated_production_apify as apify
from scripts import refresh_protected_release as refresh
from scripts import reload_protected_apify as reload
from services import egress
from services.apify_requests import apify_allowed
from worker.settings import load_worker

CORE_STAMP = b"1 2 3 4 5\n"
TOKEN_STAMP = b"1 2 3 4 5 6 7 8 9 10\n"
TOKEN_OUTPUT = b"protected-apify-mount-ok\n" + TOKEN_STAMP


def base_model():
    def gateway(read_only):
        return {"source": "gateway", "type": "volume", "target": "/run/egress", "read_only": read_only}

    return {
        "name": "threaddock-protected",
        "services": {
            "bot": {
                "image": "verified-core-image",
                "environment": {"MEDIA_MODE": "isolated"},
                "volumes": [{"source": "live", "target": "/app/data"}],
            },
            "media": {
                "environment": {
                    "MEDIA_EGRESS_SOCKET": "/run/egress/connect.sock",
                },
                "network_mode": "none",
                "volumes": [gateway(True)],
            },
            "egress": {
                "image": "verified-gateway-image",
                "user": apify.EGRESS_USER,
                "environment": {},
                "volumes": [gateway(False)],
            },
            "preview": {},
            "backup": {},
            "caddy": {},
        },
    }


class ApifyTopologyTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.directory = self.folder / "apify-egress"

    def test_authenticated_profile_distinguishes_existing_and_new_models(self):
        release = self.folder / "release"
        profile = release / apify.PROFILE
        profile.parent.mkdir(parents=True)
        self.assertIsNone(apify.profile_directory(release, self.folder))
        unchanged = base_model()
        self.assertIs(apify.runtime_model(unchanged, None), unchanged)
        profile.write_bytes(apify.PROFILE_BYTES)
        profile.chmod(0o644)
        self.assertEqual(apify.profile_directory(release, self.folder), self.directory)
        profile.write_bytes(b"unknown version\n")
        with self.assertRaises(ValueError):
            apify.profile_directory(release, self.folder)

    def test_only_egress_sees_secret_path_while_apify_uses_existing_worker(self):
        base = base_model()
        updated = apify.runtime_model(base, self.directory)
        services = updated["services"]
        self.assertEqual(set(services), set(base["services"]))
        self.assertEqual(services["egress"]["environment"]["APIFY_API_TOKEN_FILE"], apify.TOKEN_MOUNT)
        self.assertEqual(
            services["egress"]["volumes"][-1],
            {
                "source": str(self.directory),
                "type": "bind",
                "target": apify.SECRET_MOUNT,
                "read_only": True,
                "bind": {"create_host_path": False},
            },
        )
        for role, service in services.items():
            if role in {"bot", "preview", "backup", "caddy"}:
                self.assertEqual(service, base["services"][role])
            if role != "egress":
                self.assertFalse(any(m["source"] == str(self.directory) for m in service.get("volumes", [])))
                self.assertNotIn("APIFY_API_TOKEN_FILE", service.get("environment", {}))
        self.assertNotIn("APIFY_ALLOWED_USER_IDS", services["bot"]["environment"])
        with patch.dict(os.environ, services["media"]["environment"], clear=True):
            self.assertTrue(load_worker(authorized=False).apify_enabled)
        with patch.dict(os.environ, services["bot"]["environment"], clear=True), patch("config.load_dotenv"):
            self.assertFalse(load_settings(require_token=False).apify_allowed_user_ids)
            os.environ["APIFY_ALLOWED_USER_IDS"] = "13"
            os.environ["APIFY_DAILY_RUNS"] = "3"
            settings = load_settings(require_token=False)
            request = SimpleNamespace(chat_id=13, requester_id=13, business_id=None)
            self.assertTrue(apify_allowed(settings, request))
            request.chat_id = -123
            self.assertFalse(apify_allowed(settings, request))

    def test_rejects_nonisolated_worker_and_leaked_credential_mount(self):
        for service, key, value in (
            ("media", "network_mode", "bridge"),
            ("media", "environment", {"MEDIA_EGRESS_SOCKET": "/other"}),
            ("egress", "user", "0:0"),
            ("bot", "environment", {"MEDIA_MODE": "isolated", "APIFY_API_TOKEN": "fixture"}),
            ("bot", "volumes", [{"source": str(self.directory), "target": "/wrong"}]),
        ):
            base = base_model()
            base["services"][service][key] = value
            with self.subTest(service=service, key=key), self.assertRaises(ValueError):
                apify.runtime_model(base, self.directory)

    def test_live_mount_check_requires_exact_read_only_secret_and_gateway_boundaries(self):
        base = base_model()
        base["volumes"] = {"gateway": {"name": "protected_gateway"}}
        model = apify.runtime_model(base, self.directory)
        secret = {"Type": "bind", "Source": str(self.directory), "Destination": apify.SECRET_MOUNT, "RW": False}
        gateway = {"Type": "volume", "Name": "protected_gateway", "Destination": "/run/egress", "RW": True}
        apify.verify_live_mounts(model, "egress", [secret, gateway])
        apify.verify_live_mounts(model, "media", [{**gateway, "RW": False}])
        with self.assertRaises(ValueError):
            apify.verify_live_mounts(model, "egress", [{**secret, "RW": True}, gateway])
        with self.assertRaises(ValueError):
            apify.verify_live_mounts(model, "media", [secret, {**gateway, "RW": False}])

    def test_roundtrip_rejects_changes_to_existing_isolation(self):
        model = apify.runtime_model(base_model(), self.directory)
        result = deepcopy(model)
        result["services"]["egress"]["volumes"][-1]["bind"] = {}
        docker = Mock(return_value=json.dumps(result).encode())
        apify.validate_roundtrip(self.folder, model, docker)
        self.assertIn("config", docker.call_args.args)
        self.assertEqual(json.loads(docker.call_args.kwargs["data"]), model)
        result["services"]["media"]["network_mode"] = "bridge"
        docker.return_value = json.dumps(result).encode()
        with self.assertRaises(ValueError):
            apify.validate_roundtrip(self.folder, model, docker)

    def test_custom_budget_only_reaches_egress_and_is_validated_live(self):
        default = apify.runtime_model(base_model(), self.directory)
        self.assertNotIn(apify.CAP_ENV, default["services"]["egress"]["environment"])
        model = apify.runtime_model(base_model(), self.directory, monthly_cap_cents=1500)
        for role, service in model["services"].items():
            value = service.get("environment", {}).get(apify.CAP_ENV)
            self.assertEqual(value, "1500" if role == "egress" else None)
        docker = Mock(return_value=b"APIFY_MONTHLY_MAX_CENTS=1500\n\n")
        self.assertEqual(apify.live_monthly_cap(docker), 1500)
        self.assertIn(apify.CAP_ENV, docker.call_args.args[3])
        for malformed in (
            b"APIFY_MONTHLY_MAX_CENTS=500=secret\n",
            b"APIFY_MONTHLY_MAX_CENTS=-1\n",
            b"secret\n",
            b"APIFY_MONTHLY_MAX_CENTS=500\nAPIFY_MONTHLY_MAX_CENTS=1000\n",
        ):
            docker.return_value = malformed
            with self.assertRaises(ValueError):
                apify.live_monthly_cap(docker)
        docker.return_value = b"\n"
        self.assertEqual(apify.live_monthly_cap(docker), 500)

    def test_offline_core_probe_exports_only_validated_numeric_budget(self):
        core = {"APIFY_ENABLED": "true", "APIFY_MONTHLY_MAX_CENTS": "1500", "BOT_TOKEN": "fixture-do-not-export"}
        with (
            patch.dict(sys.modules, {"dotenv": SimpleNamespace(dotenv_values=lambda *args, **kwargs: core)}),
            redirect_stdout(io.StringIO()) as stdout,
        ):
            exec(refresh.runtime_config_probe(True, report_cap=True), {})
        output = stdout.getvalue().encode()
        self.assertNotIn(b"fixture-do-not-export", output)
        self.assertEqual(apify.core_config_output(output), (True, 1500))
        for malformed in (
            b"protected-apify-config-active\napify-monthly-max-cents=-1\n",
            b"protected-apify-config-active\nsecret\n",
        ):
            with self.assertRaises(ValueError):
                apify.core_config_output(malformed)
        outputs = iter((output, TOKEN_OUTPUT))
        with (
            patch.object(apify, "check_directory"),
            patch.object(apify, "mount_stamp", return_value=CORE_STAMP),
            patch.object(refresh, "docker", side_effect=lambda *args, **kwargs: next(outputs)),
        ):
            result = refresh.verify_runtime_config(base_model(), self.folder / "core.env", self.directory)
        self.assertEqual(result, apify.RuntimeConfig(True, CORE_STAMP, TOKEN_STAMP, 1500))

    def test_config_probe_checks_only_the_egress_mount_with_egress_identity(self):
        outputs = iter((b"protected-apify-config-active\n", TOKEN_OUTPUT))
        with (
            patch.object(apify, "check_directory") as metadata,
            patch.object(apify, "mount_stamp", return_value=CORE_STAMP),
            patch.object(refresh, "docker", side_effect=lambda *args, **kwargs: next(outputs)) as docker,
        ):
            result = refresh.verify_runtime_config(base_model(), self.folder / "core.env", self.directory)
            self.assertEqual(result, apify.RuntimeConfig(True, CORE_STAMP, TOKEN_STAMP))
            metadata.assert_called_once_with(self.directory)
            core, gateway = docker.call_args_list
            for call, user, mount in (
                (core, "10001:10001", f"source={self.folder / 'core.env'},target=/app/.env,readonly"),
                (gateway, apify.EGRESS_USER, f"source={self.directory},target={apify.SECRET_MOUNT},readonly"),
            ):
                args = call.args
                self.assertEqual(args[args.index("--network") + 1], "none")
                self.assertEqual(args[args.index("--user") + 1], user)
                self.assertIn("--read-only", args)
                self.assertEqual(args.count("--mount"), 1)
                self.assertEqual(args[args.index("--mount") + 1], f"type=bind,{mount}")
            self.assertIn("verified-gateway-image", gateway.args)

    def test_egress_probe_refuses_malformed_or_dormant_credentials(self):
        self.directory.mkdir(mode=0o700)
        token = self.directory / "token"
        with patch.object(apify, "SECRET_MOUNT", str(self.directory)):
            disabled = apify.token_probe(False)
            enabled = apify.token_probe(True)
        with redirect_stdout(io.StringIO()) as stdout:
            exec(disabled, {})
            self.assertTrue(apify.token_stamp(stdout.getvalue().encode()))
        token.write_bytes(b"fixture_apify_not_a_real_secret\n")
        token.chmod(0o644)
        for probe in (disabled, enabled):
            with self.assertRaises(SystemExit):
                exec(probe, {})

    def test_core_probe_admits_only_explicit_apify_not_other_optional_profiles(self):
        core = {"APIFY_ALLOWED_USER_IDS": "13,15", "APIFY_DAILY_RUNS": "3"}
        with (
            patch.dict(sys.modules, {"dotenv": SimpleNamespace(dotenv_values=lambda *args, **kwargs: core)}),
            redirect_stdout(io.StringIO()) as stdout,
        ):
            with self.assertRaises(SystemExit):
                exec(refresh.DORMANT_PROBE, {})
            exec(refresh.DORMANT_PROBE, {"ALLOW_APIFY": True})
            self.assertEqual(stdout.getvalue(), "protected-apify-config-active\n")
            for key, value in (
                ("ENABLE_CHAT_TOOLS", "true"),
                ("APIFY_API_TOKEN", "fixture-token"),
                ("APIFY_ALLOWED_USER_IDS", "13,13"),
            ):
                with patch.dict(core, {key: value}), self.assertRaises(SystemExit):
                    exec(refresh.DORMANT_PROBE, {"ALLOW_APIFY": True})

    def test_socket_failure_does_not_turn_into_failed_base_release(self):
        with (
            patch.object(refresh, "docker", side_effect=subprocess.TimeoutExpired("probe", 5)) as docker,
            redirect_stdout(io.StringIO()) as stdout,
        ):
            refresh.report_apify_socket(True)
            self.assertEqual(stdout.getvalue(), "protected-refresh-apify-socket-unavailable\n")
            self.assertEqual(
                docker.call_args.args,
                ("exec", "threaddock-protected-media-1", "python", "-B", "-c", apify.SOCKET_PROBE),
            )


class ApifyReloadTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        release = root / "releases" / ("a" * 40)
        release.mkdir(parents=True)
        (root / "current").symlink_to(release)
        protected = root / "shared/protected"
        protected.mkdir(parents=True)
        self.observed = ["egress-id", "media-id", "preview-id", "bot-id"]
        host = SimpleNamespace(core_env=protected / "core.env")
        fence = SimpleNamespace(_read=lambda: (refresh.WRITES_ALLOWED, SimpleNamespace(candidate_volume="data")))
        self.enterContext(patch.object(reload, "__file__", str(release / "scripts/reload_protected_apify.py")))
        self.enterContext(patch.object(apify, "profile_directory", return_value=protected / apify.SECRET_DIRECTORY))
        self.enterContext(
            patch.multiple(
                refresh,
                BASE=root,
                locked_cutover=lambda _: nullcontext(fence),
                _directory=Mock(),
                host_runtime=Mock(return_value=(host, None, "https://archive.example.org", b"")),
                manifest=Mock(return_value=({"images": {"core": "core@sha256:pinned"}}, {}, "")),
                prepare_model=Mock(return_value=base_model()),
                _paths=Mock(),
                image_ids=Mock(return_value={}),
                running=Mock(return_value=self.observed),
                inspect=Mock(side_effect=lambda role: (self.observed[refresh.RUNTIME.index(role)],)),
                verify_runtime_config=Mock(return_value=apify.RuntimeConfig(True, CORE_STAMP, TOKEN_STAMP)),
                docker=Mock(),
            )
        )
        self.enterContext(patch.object(apify, "mount_stamp", return_value=CORE_STAMP))
        self.live_cap = self.enterContext(patch.object(apify, "live_monthly_cap", return_value=500))
        self.enterContext(redirect_stdout(io.StringIO()))

    def test_configuration_check_does_not_restart_or_replace(self):
        reload.reload(apply=False)
        refresh.docker.assert_not_called()

    def test_same_container_reload_refuses_changed_cap_before_restart(self):
        refresh.verify_runtime_config.return_value = apify.RuntimeConfig(True, CORE_STAMP, TOKEN_STAMP, 1500)
        with self.assertRaisesRegex(ValueError, "changed monthly cap"):
            reload.reload(apply=True)
        refresh.docker.assert_not_called()
        self.live_cap.return_value = 1500
        reload.reload(apply=False)
        self.assertEqual(refresh.running.call_args.args[1]["services"]["egress"]["environment"][apify.CAP_ENV], "1500")

    def test_apply_restarts_same_core_and_egress_ids_and_checks_live_binds(self):
        refresh.docker.side_effect = [b"", TOKEN_OUTPUT, b"", b"", b"protected-apify-config-active\n" + CORE_STAMP]
        reload.reload(apply=True)
        actions = [call.args for call in refresh.docker.call_args_list]
        self.assertEqual(actions[0], ("container", "restart", "--time", "10", "egress-id"))
        self.assertEqual(actions[1][:2], ("exec", "egress-id"))
        self.assertEqual(
            actions[2],
            ("exec", "threaddock-protected-media-1", "python", "-B", "-c", apify.SOCKET_PROBE),
        )
        self.assertEqual(actions[3], ("container", "restart", "--time", "45", "bot-id"))
        self.assertEqual(actions[4][:2], ("exec", "bot-id"))

    def test_replaced_token_stops_before_core_restart(self):
        refresh.docker.side_effect = [b"", TOKEN_OUTPUT.replace(b" 10\n", b" 11\n")]
        with self.assertRaisesRegex(ValueError, "Egress token mount changed"):
            reload.reload(apply=True)
        self.assertEqual(refresh.docker.call_count, 2)

    def test_stale_core_bind_reports_error_without_faking_success(self):
        refresh.docker.side_effect = [
            b"",
            TOKEN_OUTPUT,
            b"",
            b"",
            b"protected-apify-config-active\n" + CORE_STAMP.replace(b" 5", b" 6"),
        ]
        with self.assertRaisesRegex(ValueError, "Core is not using the checked configuration"):
            reload.reload(apply=True)

    def test_replaced_container_fails_before_restart(self):
        refresh.inspect.return_value = ("different-id",)
        refresh.inspect.side_effect = None
        with self.assertRaises(ValueError):
            reload.reload(apply=True)
        refresh.docker.assert_not_called()


class ApifySocketTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_gateway_handler_receives_no_actor_request_from_empty_readiness_connection(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        token = folder / "token"
        token.write_bytes(b"fixture_apify_not_a_real_secret\n")
        ready = asyncio.Event()
        serve = {}

        async def open_socket(_, path, handler, limit):
            serve[path] = handler
            if path == APIFY_SOCKET:
                ready.set()

        with (
            patch.dict(os.environ, {"APIFY_API_TOKEN_FILE": str(token)}, clear=True),
            patch.object(egress, "serve_unix", side_effect=open_socket),
            patch.object(egress.ApifyGateway, "_run_actor", new_callable=AsyncMock) as actor,
        ):
            task = asyncio.create_task(egress.main())
            try:
                await asyncio.wait_for(ready.wait(), timeout=3)
                self.assertIn(egress.SOCKET, serve)
                client, peer = socket.socketpair()
                reader, writer = await asyncio.open_connection(sock=peer)
                client.close()
                await asyncio.wait_for(serve[APIFY_SOCKET].handle(reader, writer), timeout=3)
                await writer.wait_closed()
                actor.assert_not_called()
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
