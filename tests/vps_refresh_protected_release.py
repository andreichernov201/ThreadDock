import json
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError

from scripts.activate_protected_production import COMMIT_LABEL
from scripts.refresh_protected_release import RUNTIME, WORKERS, start, topology, wait_for_public_app


class ProtectedRefreshTests(unittest.TestCase):
    @staticmethod
    def model(release, image):
        return {
            "services": {
                **{name: {"image": image} for name in RUNTIME},
                "caddy": {
                    "image": "caddy",
                    "volumes": [{"source": str(release / "Caddyfile"), "target": "/etc/caddy/Caddyfile"}],
                },
            },
            "volumes": {"candidate-data": {"external": True, "name": "protected-data"}},
            "x-worker": {"image": image},
        }

    def test_compare_ignores_only_pinned_image_and_release_specific_caddy_path(self):
        old = Path("/releases/old")
        new = Path("/releases/new")
        previous, candidate = self.model(old, "old-image"), self.model(new, "new-image")
        self.assertEqual(topology(previous, old), topology(candidate, new))

        candidate["volumes"]["candidate-data"]["name"] = "different-volume"
        self.assertNotEqual(topology(previous, old), topology(candidate, new))

        candidate["x-worker"]["image"] = "unrelated-worker-image"
        with self.assertRaises(ValueError):
            topology(candidate, new)

    def test_restart_starts_only_workers_then_core_from_local_images(self):
        release = Path("/releases/pinned")
        model = self.model(release, "pinned-image")
        with patch("scripts.refresh_protected_release.docker") as docker:
            start(release, model, "no")

        workers, core = docker.call_args_list
        self.assertEqual(workers.args[-len(WORKERS) :], WORKERS)
        self.assertEqual(core.args[-1], "bot")
        for call in (workers, core):
            self.assertIn("--no-deps", call.args)
            self.assertIn("--no-build", call.args)
            self.assertEqual(call.args[call.args.index("--pull") + 1], "never")
            payload = json.loads(call.kwargs["data"])
            self.assertEqual(payload["volumes"], model["volumes"])
            for service in RUNTIME:
                self.assertEqual(payload["services"][service]["labels"][COMMIT_LABEL], "pinned")
                self.assertEqual(payload["services"][service]["restart"], "no")

    def test_https_is_retried_after_core_replacement(self):
        release = Path("/releases/pinned")
        with (
            patch("scripts.refresh_protected_release.public_check", side_effect=[URLError("refused"), None]) as check,
            patch("scripts.refresh_protected_release.time.sleep") as sleep,
        ):
            wait_for_public_app("https://archive.example.org", release)
        self.assertEqual(check.call_count, 2)
        sleep.assert_called_once_with(2)
