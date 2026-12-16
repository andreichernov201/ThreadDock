import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from scripts import deployment_profiles as profiles

DIGESTS = {key: "sha256:" + "a" * 64 for key in profiles.IMAGES}


def small_slices(root):
    for path, settings in (
        (root, {"memory.low": 256, "memory.high": 1408, "memory.max": 1536}),
        (root / "threaddock-core.slice", {"memory.low": 256, "memory.max": 384, "cpu.weight": 200}),
        (root / "threaddock-media.slice", {"memory.high": 728, "memory.max": 832, "cpu.weight": 100}),
    ):
        path.mkdir(exist_ok=True)
        (path / "cgroup.subtree_control").write_text("cpu memory pids\n")
        for key, value in settings.items():
            (path / key).write_text(f"{value * 1024**2 if key.startswith('memory.') else value}\n")


def fixture():
    worker = {
        "environment": {},
        "build": {"context": "."},
        "network_mode": "none",
        "read_only": True,
        "volumes": [
            {"target": "/run/media", "source": "public-ipc"},
            {"target": "/run/egress", "source": "gateway", "read_only": True},
        ],
        "tmpfs": ["/tmp"],
        "cpus": 0.65,
    }
    return {
        "services": {
            "preview": dict(
                worker,
                environment={"MAX_DOWNLOAD_MB": "64"},
                cap_drop=["ALL"],
                volumes=[{"type": "volume", "target": "/run/preview", "source": "offline-ipc"}],
            ),
            "bot": {"environment": {}},
            "media": worker,
            "egress": {"build": {}, "volumes": [{"type": "volume", "source": "gateway", "target": "/run/egress"}]},
            "caddy": {"environment": {}},
        }
    }


class ProfileTests(unittest.TestCase):
    def test_budget_and_media_limits(self):
        for profile in profiles.PROFILES.values():
            for auth in (True, False):
                self.assertLessEqual(sum(profile.limits(auth).values()), profile.ram_mib * 3 // 4)
            services = profiles.configure(fixture(), profile, DIGESTS, False)["services"]
            for service in services.values():
                self.assertNotIn("build", service)
                self.assertNotIn("cpus", service)
                self.assertIn("@sha256:", service["image"])
            self.assertGreater(services["bot"]["cpu_shares"], services["media"]["cpu_shares"])
            self.assertNotIn("tmpfs", services["media"])
            self.assertFalse(services["media"]["volumes"][-1]["bind"]["create_host_path"])
            for component in ("bot", "media"):
                self.assertEqual(services[component]["environment"]["MAX_DOWNLOAD_MB"], "500")

    def test_reject_incompatible_settings(self):
        profile = profiles.PROFILES["small"]
        for changes in (
            dict(cores=True),
            dict(threads=2),
            dict(compute=2),
            dict(slots=17),
            dict(output_mb=2001),
            dict(ram_mib=1024),
            dict(scratch_mib=256),
            dict(slots=2, scratch_mib=4096),
        ):
            with self.assertRaises(ValueError):
                replace(profile, **changes).limits(True)
        for changes in (dict(network_mode="bridge"), dict(env_file=["bad"]), dict(volumes=[])):
            model = fixture()
            model["services"]["media"].update(changes)
            with self.assertRaises(ValueError):
                profiles.configure(model, profile, DIGESTS, False)
        with self.assertRaises(ValueError):
            profiles.configure(fixture(), profile, DIGESTS | {"media": "latest"}, False)

    @unittest.skipUnless(Path("/proc/self/mountinfo").exists(), "Linux only")
    def test_reject_unbounded_directory(self):
        with tempfile.TemporaryDirectory() as root, patch.object(profiles, "SCRATCH", Path(root)):
            (Path(root) / "media" / "jobs").mkdir(parents=True)
            with self.assertRaises(ValueError):
                profiles.check_scratch("media", 2048)

    def test_shared_media_requires_both_flags(self):
        argv = ["profiles", "small", "--shared-media"]
        for role, digest in DIGESTS.items():
            argv.extend(["--" + role, digest])
        for flag in ("--authorized", "--systemd"):
            with patch("sys.argv", argv + [flag]), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                profiles.main()
            self.assertEqual(exc.exception.code, 2)

    def test_shared_media_rejects_bad_slices_before_raising_caps(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(profiles, "CGROUP", Path(temp)):
            root = Path(temp)
            core = root / "threaddock-core.slice"
            media = root / "threaddock-media.slice"
            for path, bad in (
                (root / "memory.max", "max"),
                (root / "memory.high", "0"),
                (root / "memory.low", "0"),
                (core / "memory.low", "0"),
                (core / "cpu.weight", "100"),
                (media / "memory.max", str(1024 * 1024**2)),
                (media / "memory.high", "max"),
                (media / "cgroup.subtree_control", "cpu pids"),
                (media / "cpu.weight", None),
            ):
                small_slices(root)
                if bad is None:
                    path.unlink()
                else:
                    path.write_text(bad)
                model = {"services": {"media": {"mem_limit": "416m"}, "media-auth": {"mem_limit": "416m"}}}
                with self.subTest(path=path), self.assertRaises((OSError, ValueError)):
                    profiles.configure_shared_media(model, profiles.PROFILES["small"])
                self.assertEqual(model["services"]["media"], {"mem_limit": "416m"})

    def test_shared_media_cli(self):
        argv = ["profiles", "small", "--shared-media", "--systemd", "--authorized"]
        for role, digest in DIGESTS.items():
            argv.extend(["--" + role, digest])
        model = fixture()
        model["services"]["media-auth"] = {}
        output = io.StringIO()
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(profiles, "CGROUP", Path(temp)),
            patch("sys.argv", argv),
            patch.object(profiles, "compose_model", return_value=model),
            patch.object(profiles, "configure", return_value=model),
            patch.object(profiles, "check_scratch") as scratch,
            redirect_stdout(output),
        ):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                profiles.main()
            self.assertEqual(output.getvalue(), "")
            scratch.reset_mock()
            small_slices(Path(temp))
            profiles.main()
            self.assertEqual(scratch.call_count, 2)
        services = json.loads(output.getvalue())["services"]
        for name in ("media", "media-auth"):
            self.assertEqual(services[name]["mem_limit"], "624m")
            self.assertEqual(services[name]["memswap_limit"], "624m")
            self.assertEqual(services[name]["cgroup_parent"], "threaddock-media.slice")
        self.assertEqual(services["bot"]["cgroup_parent"], "threaddock-core.slice")
        for name in ("egress", "caddy", "preview"):
            self.assertEqual(services[name]["cgroup_parent"], "threaddock.slice")

    @unittest.skipUnless(shutil.which("docker") and os.name == "posix", "Docker Compose required")
    def test_real_compose_roundtrip(self):
        if subprocess.run(["docker", "compose", "version"], capture_output=True).returncode:
            self.skipTest("Compose plugin missing")
        for auth, shared in ((False, False), (True, False), (True, True)):
            model = profiles.configure(profiles.compose_model(auth), profiles.PROFILES["small"], DIGESTS, auth)
            if shared:
                with tempfile.TemporaryDirectory() as temp, patch.object(profiles, "CGROUP", Path(temp)):
                    small_slices(Path(temp))
                    profiles.configure_shared_media(model, profiles.PROFILES["small"])
            if auth:
                swapped = profiles.compose_model(True)
                a, b = swapped["services"]["egress"]["volumes"]
                a["target"], b["target"] = b["target"], a["target"]
                with self.assertRaises(ValueError):
                    profiles.configure(swapped, profiles.PROFILES["small"], DIGESTS, True)
            self.assertNotIn("tdfixture", json.dumps(model))
            self.assertNotIn("/fixture", json.dumps(model))
            with tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                (root / "generated.json").write_text(json.dumps(model))
                (root / ".env").touch()
                result = subprocess.run(
                    [
                        "docker",
                        "compose",
                        "-p",
                        "validation",
                        "-f",
                        "generated.json",
                        "--profile",
                        "web",
                        "config",
                        "--format",
                        "json",
                    ],
                    cwd=root,
                    env={
                        "PATH": os.environ["PATH"],
                        "MEDIA_AUTH_PROFILE": "example",
                        "WORKER_COOKIE_PATH": "/example",
                        "COOKIES_ALLOWED_USER_IDS": "42",
                    },
                    check=True,
                    timeout=30,
                    capture_output=True,
                )
                services = json.loads(result.stdout)["services"]
                self.assertEqual("media-auth" in services, auth)
                for service in services.values():
                    self.assertNotIn("build", service)
                    self.assertIn("@sha256:", service["image"])
                if auth:
                    self.assertIn("/example", json.dumps(services["media-auth"]))
                    for name in ("media", "media-auth"):
                        self.assertEqual(int(services[name]["mem_limit"]), (624 if shared else 416) * 1024**2)
                        self.assertEqual(services[name]["mem_limit"], services[name]["memswap_limit"])
                        if shared:
                            self.assertEqual(services[name]["cgroup_parent"], "threaddock-media.slice")
                    self.assertEqual(int(services["preview"]["mem_limit"]), 192 * 1024**2)
