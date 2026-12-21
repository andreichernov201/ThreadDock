import io
import json
import os
import tempfile
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import URLError

from scripts import refresh_protected_release as refresh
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


class ProtectedRefreshPublicationTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.before = "1" * 40
        self.after = "2" * 40
        self.packet_hash = "a" * 64
        self.previous = self.base / "releases" / self.before
        self.candidate = self.base / "releases" / self.after
        self.current = self.base / "current"
        self.volume = "protected-data"
        self.events = []
        self.failure = None
        self.runtime, self.writer, self.restart = self.previous, True, "unless-stopped"
        self.real_replace = os.replace
        self.prior_link_target = str(self.previous)
        for release in (self.previous, self.candidate):
            release.mkdir(parents=True)
            (release / "Caddyfile").write_bytes(b"same Caddy configuration")
        self.current.symlink_to(self.prior_link_target)

        fence = SimpleNamespace(_read=lambda: (refresh.WRITES_ALLOWED, SimpleNamespace(candidate_volume=self.volume)))
        policy = {
            "authorized": False,
            "storage_generation": 1,
            "database_version": 1,
            "attachment_version": 1,
            "caddy_sha256": "c" * 64,
        }
        maintenance = {
            "candidate_volume": self.volume,
            "recipient_sha256": refresh.hashlib.sha256(b"public recipient").hexdigest(),
        }
        files = {
            "runtime-policy.json": json.dumps(policy).encode(),
            "maintenance-policy.json": json.dumps(maintenance).encode(),
            "recipients.txt": b"public recipient",
            "web-origin": b"https://archive.example.org",
        }
        self.enterContext(
            patch.multiple(
                refresh,
                BASE=self.base,
                locked_cutover=lambda base: nullcontext(fence),
                _directory=lambda *args, **kwargs: None,
                _file=lambda path, *args, **kwargs: files[path.name],
                manifest=self.manifest,
                _authorization=lambda *args: (None, None),
                prepare_model=self.model,
                inspect=self.inspect,
                image_ids=lambda refs: {ref: "id-" + ref for ref in refs},
                running=self.running,
                public_check=lambda *_: None,
                wait_for_public_app=lambda *_: None,
                docker=self.docker,
                start=self.start,
                _sync=self.sync,
            )
        )
        self.enterContext(patch.object(refresh.os, "replace", self.replace))
        self.enterContext(patch.object(refresh.maintenance_snapshot, "snapshot", self.snapshot))

    def manifest(self, release):
        return {"images": {"backup": "backup-" + release.name}}, {}, self.packet_hash

    def model(self, release, digests, host, *, authorized):
        model = ProtectedRefreshTests.model(release, "image-" + release.name)
        model["services"]["backup"] = {"image": "backup-" + release.name}
        return model

    def inspect(self, service):
        if service == "caddy":
            mounts = [{"Destination": "/etc/caddy/Caddyfile", "Source": str(self.previous / "Caddyfile"), "RW": False}]
            return "caddy", "id-caddy", "caddy", {"Running": True}, None, None, mounts
        self.assertEqual(service, "bot")
        state = {"Status": "running" if self.writer else "exited", "ExitCode": 0, "OOMKilled": False, "Error": ""}
        return self.runtime.name, None, None, state, self.restart, None, None

    def running(self, release, model, images, volume, restart_policy="unless-stopped"):
        self.assertEqual(release, self.runtime)
        self.assertTrue(self.writer)
        self.assertEqual((volume, restart_policy), (self.volume, self.restart))
        return [release.name]

    def docker(self, *args, **kwargs):
        if args[:4] == ("ps", "--no-trunc", "--quiet", "--filter"):
            self.assertEqual(args[4], f"volume={self.volume}")
            return self.runtime.name.encode() if self.writer else b""
        self.assertEqual(args[0], "container")
        self.assertEqual(args[-1], self.runtime.name)
        if args[1] == "update":
            self.assertEqual(args[2], "--restart")
            self.restart = args[3]
        else:
            self.assertEqual(args[1], "stop")
            self.assertEqual(self.restart, "no")
            self.assertTrue(self.writer)
            self.writer = False
            self.events.append(("stop", self.runtime.name))
        return b""

    def snapshot(self, *, volume, prove_quiescence, **kwargs):
        self.assertEqual(volume, self.volume)
        self.assertTrue(prove_quiescence())
        self.events.append(("snapshot", volume))
        return "backup-digest"

    def start(self, release, model, restart_policy):
        self.assertFalse(self.writer)
        self.runtime, self.writer, self.restart = release, True, restart_policy
        self.events.append(("start", release.name))

    def replace(self, source, destination):
        self.assertEqual(destination, self.current)
        self.events.append(("replace", source.name))
        if (self.failure, source.name) in (("rename", "candidate"), ("restore", "previous")):
            raise OSError("injected replace failure")
        self.real_replace(source, destination)

    def sync(self, path):
        self.assertEqual(path, self.base)
        target = self.current.resolve(strict=True)
        self.events.append(("sync", target.name))
        if self.failure == "both-syncs" or (self.failure in {"sync", "restore"} and target == self.candidate):
            raise OSError("injected sync failure")

    def run_apply(self):
        out, err = io.StringIO(), io.StringIO()
        argv = ["refresh", self.before, self.after, self.packet_hash, "--apply"]
        with patch.object(refresh.sys, "argv", argv), redirect_stdout(out), redirect_stderr(err):
            try:
                refresh.main()
            except SystemExit as error:
                return error.code, out.getvalue(), err.getvalue()
        return 0, out.getvalue(), err.getvalue()

    def assert_runtime(self, release):
        self.assertEqual(self.runtime, release)
        self.assertTrue(self.writer)
        self.assertEqual(self.restart, "unless-stopped")
        self.assertEqual(self.current.resolve(strict=True), release)
        self.assertEqual(self.events.count(("snapshot", self.volume)), 1)

    def test_publication_switches_both_runtime_and_current(self):
        status, out, err = self.run_apply()
        self.assertEqual(status, 0, err)
        self.assertIn(f"protected-refresh-active {self.after}", out)
        self.assert_runtime(self.candidate)

    def test_failed_rename_rolls_runtime_back_without_changing_current(self):
        self.failure = "rename"
        status, out, _ = self.run_apply()
        self.assertEqual(status, 1)
        self.assertIn("protected-refresh-reverted-to-prior-images", out)
        self.assertNotIn("protected-refresh-active", out)
        self.assertNotIn(("replace", "previous"), self.events)
        self.assertEqual(os.readlink(self.current), self.prior_link_target)
        self.assert_runtime(self.previous)

    def test_failed_sync_after_rename_restores_current_before_stopping_candidate(self):
        self.failure = "sync"
        status, out, _ = self.run_apply()
        self.assertEqual(status, 1)
        self.assertIn("protected-refresh-reverted-to-prior-images", out)
        self.assertNotIn("protected-refresh-active", out)
        self.assertLess(self.events.index(("sync", self.after)), self.events.index(("replace", "previous")))
        self.assertLess(self.events.index(("sync", self.before)), self.events.index(("stop", self.after)))
        self.assertEqual(os.readlink(self.current), self.prior_link_target)
        self.assert_runtime(self.previous)

    def test_failed_pointer_recovery_keeps_matching_candidate_runtime(self):
        self.failure = "restore"
        status, out, err = self.run_apply()
        self.assertEqual(status, 1)
        self.assertIn("Protected refresh needs manual recovery", err)
        self.assertNotIn("protected-refresh-reverted-to-prior-images", out)
        self.assertNotIn(("stop", self.after), self.events)
        self.assert_runtime(self.candidate)

    def test_persistent_sync_failure_does_not_claim_a_durable_rollback(self):
        self.failure = "both-syncs"
        status, out, err = self.run_apply()
        self.assertEqual(status, 1)
        self.assertIn("link could not be synced", err)
        self.assertNotIn("protected-refresh-reverted-to-prior-images", out)
        self.assert_runtime(self.previous)
