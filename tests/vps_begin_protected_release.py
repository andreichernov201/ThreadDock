import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from scripts import begin_protected_release as host

COMMIT = "a" * 40


@unittest.skipUnless(os.name == "posix", "Host maintenance requires Unix file modes")
class BeginTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.protected = self.base / "shared" / "protected"
        self.protected.mkdir(mode=0o700, parents=True)
        recipient_dir = self.base / "shared" / "backup-age"
        recipient_dir.mkdir()
        (recipient_dir / "recipients.txt").write_bytes(b"synthetic recipient")
        (self.base / "backups" / "protected").mkdir(mode=0o700, parents=True)
        release = self.base / "releases" / COMMIT
        release.mkdir(parents=True)
        self.manifest = release / "release-images.json"
        self.manifest.write_bytes(b"synthetic manifest")
        self.manifest_sha = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        self.policy = self.protected / "maintenance-policy.json"
        self.policy.write_text(
            json.dumps(
                {
                    "schema": host.POLICY_SCHEMA,
                    "commit": COMMIT,
                    "manifest_sha256": self.manifest_sha,
                    "previous_commit": "b" * 40,
                    "old_container_id": "c" * 64,
                    "old_image_id": "sha256:" + "d" * 64,
                    "candidate_volume": "threaddock-protected-test",
                    "recipient_sha256": hashlib.sha256(b"synthetic recipient").hexdigest(),
                    "operator_key_sha256": "e" * 64,
                }
            )
        )
        self.policy.chmod(0o600)
        mocked = patch.object(host, "BASE", self.base)
        mocked.start()
        self.addCleanup(mocked.stop)

    def test_durable_session_precedes_capture_callback(self):
        def capture(pins, legacy, **kwargs):
            session = host.load_session(self.base, COMMIT)
            self.assertIsNone(session.snapshot_sha256)
            self.assertEqual(kwargs["destination"], host.snapshot_path(self.base, session))
            self.assertEqual(kwargs["verified_manifest_sha256"], self.manifest_sha)
            self.assertEqual(legacy.container_id, "c" * 64)
            return replace(pins, backup_sha256="f" * 64)

        with patch.object(host, "stop_and_snapshot", side_effect=capture) as stop:
            session = host.begin(COMMIT, self.manifest_sha)
            with self.assertRaises(FileExistsError):
                host.begin(COMMIT, self.manifest_sha)
        stop.assert_called_once()
        self.assertEqual(session.snapshot_sha256, "f" * 64)
        self.assertGreaterEqual(session.snapshot_created_at, session.fence_started_at)
        self.assertEqual(host.load_session(self.base, COMMIT), session)
        self.assertEqual((self.protected / COMMIT / "session.json").stat().st_mode & 0o777, 0o600)

    def test_missing_policy_does_not_stop(self):
        self.policy.unlink()
        with patch.object(host, "stop_and_snapshot") as stop, self.assertRaises(FileNotFoundError):
            host.begin(COMMIT, self.manifest_sha)
        stop.assert_not_called()

    def test_world_readable_policy_and_wrong_runner_pin_refused(self):
        with patch.object(host, "stop_and_snapshot") as stop:
            with self.assertRaises(ValueError):
                host.begin(COMMIT, "f" * 64)
            self.policy.chmod(0o644)
            with self.assertRaises(ValueError):
                host.begin(COMMIT, self.manifest_sha)
        stop.assert_not_called()

    def test_mutated_manifest_refused(self):
        self.manifest.write_bytes(b"changed")
        with patch.object(host, "stop_and_snapshot") as stop, self.assertRaises(ValueError):
            host.begin(COMMIT, self.manifest_sha)
        stop.assert_not_called()

    def test_stop_timeout_leaves_preparing_session_no_claim_of_backup(self):
        with (
            patch.object(host, "stop_and_snapshot", side_effect=subprocess.TimeoutExpired("synthetic stop", 65)),
            self.assertRaises(subprocess.TimeoutExpired),
        ):
            host.begin(COMMIT, self.manifest_sha)
        session = host.load_session(self.base, COMMIT)
        self.assertIsNone(session.snapshot_sha256)
        self.assertIsNone(session.snapshot_created_at)
