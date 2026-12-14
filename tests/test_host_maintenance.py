import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import host_maintenance as host
from scripts.protected_cutover_fence import MARKER, CutoverPins


@unittest.skipUnless(os.name == "posix", "Host maintenance requires Unix flock")
class MaintenanceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        (self.base / "shared").mkdir()
        (self.base / "backups").mkdir(mode=0o700)
        self.marker = self.base / "shared" / MARKER
        self.pins = CutoverPins("a" * 40, host.SOURCE, "new")
        self.legacy = host.LegacyPins("b" * 40, "c" * 64, "sha256:" + "d" * 64)
        self.state = ("unless-stopped", "running", 0, False, "")
        for target, implementation in (
            ("BASE", self.base),
            ("_assert_current", lambda _: None),
            ("_legacy_backup_quiet", lambda: None),
            ("_legacy_state", lambda _: self.state),
            ("_verify_images", lambda *_: "signed-backup"),
            ("_preflight", lambda *_: None),
        ):
            p = patch.object(host, target, implementation)
            p.start()
            self.addCleanup(p.stop)

    def invoke(self):
        return host.stop_and_snapshot(
            self.pins,
            self.legacy,
            manifest=Path("mock-manifest"),
            verified_manifest_sha256="b" * 64,
            recipients=b"mock",
            recipient_sha256="mock",
            destination=self.base / "backups" / "snapshot.tar.age",
        )

    def docker(self, *args, **kwargs):
        self.assertTrue(self.marker.exists())
        self.assertEqual(args[-1], self.legacy.container_id)
        if args[0] == "update":
            self.state = ("no", "running", 0, False, "")
        elif args[0] == "stop":
            self.state = ("no", "exited", 0, False, "")
        else:
            self.fail(f"Unexpected mutation: {args[0]}")

    def snapshot(self, **args):
        self.assertEqual(args["volume"], host.SOURCE)
        self.assertEqual(args["verified_backup_image"], "signed-backup")
        if not args["prove_quiescence"]():
            raise ValueError("not stopped cleanly")
        return "e" * 64

    def test_persists_fence_before_docker_and_binds_archive_hash(self):
        with patch.object(host, "_docker", self.docker), patch.object(host.backup, "snapshot", self.snapshot):
            pins = self.invoke()
        self.assertEqual(pins.backup_sha256, "e" * 64)
        self.assertIn('"phase": "fenced"', self.marker.read_text())

    def test_preflight_failure_leaves_legacy_untouched(self):
        with (
            patch.object(host, "_preflight", side_effect=ValueError("disk capacity")),
            patch.object(host, "_docker") as docker,
            self.assertRaises(ValueError),
        ):
            self.invoke()
        docker.assert_not_called()
        self.assertFalse(self.marker.exists())

    def test_stop_timeout_leaves_preparing_and_does_not_snapshot(self):
        def docker(*args, **kwargs):
            if args[0] == "stop":
                raise subprocess.TimeoutExpired(args, 65)
            self.docker(*args, **kwargs)

        with (
            patch.object(host, "_docker", docker),
            patch.object(host.backup, "snapshot") as snapshot,
            self.assertRaises(subprocess.TimeoutExpired),
        ):
            self.invoke()
        snapshot.assert_not_called()
        self.assertIn('"phase": "preparing"', self.marker.read_text())

    def test_backup_failure_leaves_preparing(self):
        with (
            patch.object(host, "_docker", self.docker),
            patch.object(host.backup, "snapshot", side_effect=OSError("interrupted")),
            self.assertRaises(OSError),
        ):
            self.invoke()
        self.assertIn('"phase": "preparing"', self.marker.read_text())
        self.assertEqual(self.state[:2], ("no", "exited"))

    def test_unclean_container_exit_refuses_capture(self):
        def docker(*args, **kwargs):
            self.docker(*args, **kwargs)
            if args[0] == "stop":
                self.state = ("no", "exited", 137, False, "")

        with (
            patch.object(host, "_docker", docker),
            patch.object(host.backup, "snapshot", self.snapshot),
            self.assertRaisesRegex(ValueError, "not stopped cleanly"),
        ):
            self.invoke()
        self.assertIn('"phase": "preparing"', self.marker.read_text())


@unittest.skipUnless(sys.platform == "linux", "Exercise Linux VPS host APIs")
class LegacyBackupStateTest(unittest.TestCase):
    def test_inactive_missing_units_allow_maintenance_but_enabled_timer_refuses(self):
        with tempfile.TemporaryDirectory() as work, patch.object(host, "BASE", Path(work)):
            # Use explicit state, not the command's non-zero status for missing units.
            missing = subprocess.CompletedProcess([], 1, "LoadState=not-found\nActiveState=inactive\nUnitFileState=\n")
            with patch.object(host.subprocess, "run", return_value=missing) as check:
                host._legacy_backup_quiet()
            self.assertEqual(check.call_count, 3)
            enabled = subprocess.CompletedProcess(
                [], 0, "LoadState=loaded\nActiveState=inactive\nUnitFileState=enabled\n"
            )
            with patch.object(host.subprocess, "run", return_value=enabled), self.assertRaises(ValueError):
                host._legacy_backup_quiet()
            marker = Path(work) / "shared" / "offsite" / "restart-pending"
            marker.parent.mkdir(parents=True)
            marker.symlink_to(marker.parent / "broken")
            with patch.object(host.subprocess, "run") as query, self.assertRaises(ValueError):
                host._legacy_backup_quiet()
            query.assert_not_called()
