import json
import os
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from scripts import deployment_profiles as profiles

DIGESTS = {key: "sha256:" + "a" * 64 for key in profiles.IMAGES}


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

    @unittest.skipUnless(shutil.which("docker") and os.name == "posix", "Docker Compose required")
    def test_real_compose_roundtrip(self):
        if subprocess.run(["docker", "compose", "version"], capture_output=True).returncode:
            self.skipTest("Compose plugin missing")
        for auth in (True, False):
            model = profiles.configure(profiles.compose_model(auth), profiles.PROFILES["small"], DIGESTS, auth)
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
