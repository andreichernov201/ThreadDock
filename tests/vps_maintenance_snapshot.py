import hashlib
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import maintenance_snapshot as backup
from scripts.protected_cutover_fence import MARKER, CutoverPins, locked_cutover

RECIPIENTS = b"age1" + b"q" * 58 + b"\n"
IMAGE = backup.BACKUP_REPOSITORY + "@sha256:" + "a" * 64
PAYLOAD = backup.AGE_MAGIC + b"synthetic ciphertext only"


@unittest.skipUnless(os.name == "posix", "Host snapshot uses Unix file operations")
class SnapshotTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dest = Path(temp.name) / "test.tar.age"

    def snapshot(self, **overrides):
        args = {
            "volume": "source-vol",
            "verified_backup_image": IMAGE,
            "recipients": RECIPIENTS,
            "recipient_sha256": hashlib.sha256(RECIPIENTS).hexdigest(),
            "destination": self.dest,
            "prove_quiescence": lambda: True,
        }
        args.update(overrides)
        return backup.snapshot(**args)

    @staticmethod
    def docker_run(cmd, **kwargs):
        if cmd[len(backup.DOCKER)] == "run":
            if cmd[-1] == backup.ESTIMATE:
                return subprocess.CompletedProcess(cmd, 0, stdout=b"1000\n")
            kwargs["stdout"].write(PAYLOAD)
        return subprocess.CompletedProcess(cmd, 0, stdout=b"")

    def test_ciphertext_is_private_and_docker_has_only_two_readonly_inputs(self):
        with patch.object(backup.subprocess, "run", side_effect=self.docker_run) as call:
            digest = self.snapshot()
        self.assertEqual(digest, hashlib.sha256(PAYLOAD).hexdigest())
        self.assertEqual(self.dest.read_bytes(), PAYLOAD)
        self.assertEqual(self.dest.stat().st_mode & 0o777, 0o400)
        for args in (x.args[0] for x in call.call_args_list if x.args[0][len(backup.DOCKER)] == "run"):
            mounts = [args[i + 1] for i, part in enumerate(args) if part == "--mount"]
            self.assertEqual(len(mounts), 2)
            self.assertIn("target=/source,readonly,volume-nocopy", mounts[0])
            self.assertIn("target=/recipients.txt,readonly", mounts[1])
            self.assertNotIn("--env-file", args)
            self.assertNotIn("--privileged", args)
            self.assertNotIn("/var/run/docker.sock", " ".join(mounts))
            self.assertEqual(tuple(args[: len(backup.DOCKER)]), backup.DOCKER)
            self.assertEqual(args[args.index("--user") + 1], "10001:10001")
            self.assertEqual(args[args.index("--network") + 1], "none")
            self.assertIn("--read-only", args)
            self.assertIn("pipefail", args)

    def test_refuses_untrusted_inputs_without_docker(self):
        with patch.object(backup.subprocess, "run") as call:
            for override in (
                {"volume": "bad,option"},
                {"verified_backup_image": backup.BACKUP_REPOSITORY + ":latest"},
                {"recipient_sha256": "bad"},
                {"recipients": b"AGE-SECRET-KEY-1TEST"},
            ):
                with self.subTest(override=override), self.assertRaises(ValueError):
                    self.snapshot(**override)
            call.assert_not_called()

    def test_refuses_before_copy_when_volume_running(self):
        def running(cmd, **kwargs):
            if cmd[len(backup.DOCKER)] == "ps":
                return subprocess.CompletedProcess(cmd, 0, stdout=b"fake-running\n")
            return self.docker_run(cmd, **kwargs)

        with patch.object(backup.subprocess, "run", side_effect=running) as call, self.assertRaises(ValueError):
            self.snapshot()
        self.assertFalse(any(x.args[0][len(backup.DOCKER)] == "run" for x in call.call_args_list))
        self.assertFalse(self.dest.exists())

    def test_refuses_if_fence_lost_during_snapshot(self):
        with patch.object(backup.subprocess, "run", side_effect=self.docker_run), self.assertRaises(ValueError):
            remaining = iter([True, True, False])
            self.snapshot(prove_quiescence=lambda: next(remaining))
        self.assertFalse(self.dest.exists())

    def test_existing_destination_is_unchanged(self):
        self.dest.write_bytes(b"old")
        with patch.object(backup.subprocess, "run") as call, self.assertRaises(FileExistsError):
            self.snapshot()
        call.assert_not_called()
        self.assertEqual(self.dest.read_bytes(), b"old")

    def test_digest_is_bound_only_after_capture_under_the_maintenance_lock(self):
        base = self.dest.parent
        shared = base / "shared"
        shared.mkdir()
        pins = CutoverPins("a" * 40, "legacy-data", "protected-data")
        with locked_cutover(base) as fence:
            fence.begin(pins)
        marker = shared / MARKER
        self.assertIn('"backup_sha256": null', marker.read_text())

        def old_writer_is_stopped():
            self.assertIn('"phase": "preparing"', marker.read_text())
            with self.assertRaises(BlockingIOError), locked_cutover(base):
                self.fail("Snapshot released the lock too soon")
            return True

        with patch.object(backup.subprocess, "run", side_effect=self.docker_run):
            ready = backup.capture_maintenance_snapshot(
                base,
                pins,
                verified_backup_image=IMAGE,
                recipients=RECIPIENTS,
                recipient_sha256=hashlib.sha256(RECIPIENTS).hexdigest(),
                destination=self.dest,
                verify_old_writer_stopped=old_writer_is_stopped,
            )
        self.assertEqual(ready.backup_sha256, hashlib.sha256(PAYLOAD).hexdigest())
        self.assertIn('"phase": "fenced"', marker.read_text())
