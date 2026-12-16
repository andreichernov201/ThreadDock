"""The orchestration fixture stubs both Docker and SSH. It cannot target a deployed instance."""

import hashlib
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.backup import backup
from scripts.receive_offsite import HEADER, receive

ROOT = Path(__file__).resolve().parents[1]
LINUX = sys.platform == "linux"


class StreamTests(unittest.TestCase):
    def test_streaming_cannot_silently_select_plaintext(self):
        with tempfile.TemporaryDirectory() as folder, self.assertRaises(ValueError):
            backup(Path(folder), Path("-"))


@unittest.skipUnless(LINUX, "Linux receiver and sender")
class OffsiteTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.root / "shared/offsite"
        self.state.mkdir(parents=True)
        for name in ["known_hosts", "id_ed25519", "../backup-age/recipients.txt"]:
            path = self.state / name
            path.parent.mkdir(exist_ok=True)
            path.write_text("fixture")
        self.script = self.root / "sender"
        text = (ROOT / "scripts/offsite-backup.sh").read_text()
        self.assertIn("base=/opt/threaddock", text)
        self.script.write_text(text.replace("base=/opt/threaddock", 'base="$TEST_ROOT"'))
        self.trace = self.root / "trace"
        self.trace.touch()
        self.stub("df", "echo 10737418240")
        self.stub(
            "docker",
            """
case "$1" in
  ps) if [[ ! -f "$TEST_ROOT/stopped" ]]; then printf '%064d\\n' 1; fi ;;
  inspect) if [[ "$*" == *'.Image'* ]]; then printf 'sha256:%064d\\n' 2; else echo healthy; fi ;;
  run)
    [[ "$*" == *"--network none"* && "$*" == *"/source,readonly"* && "$*" == *"--recipients /recipients.txt"* ]] || exit 10
    [[ "$*" != *".env"* && "$*" != *"id_ed25519"* ]] || exit 11
    if [[ "${!#}" == --check ]]; then step check; echo 2048000; else step snapshot; printf 'synthetic'; fi ;;
  stop) ! flock -n "$TEST_ROOT/deploy.lock" true || exit 12; touch "$TEST_ROOT/stopped"; step stop ;;
  start) step start; unlink "$TEST_ROOT/stopped" ;;
  container) true ;;
  *) exit 90 ;;
esac
""",
        )
        self.stub(
            "ssh",
            """
[[ "$*" == *"StrictHostKeyChecking=yes"* && "$*" == *"UserKnownHostsFile=$TEST_ROOT/shared/offsite/known_hosts"* ]] || exit 13
if [[ "${!#}" == probe ]]; then
  step probe; echo ready
else
  [[ ! -f "$TEST_ROOT/stopped" ]] || exit 14
  flock -n "$TEST_ROOT/deploy.lock" true || exit 15
  step transfer; cat >/dev/null; echo stored
fi
""",
        )

    def stub(self, name, body):
        path = self.root / name
        path.write_text(
            """#!/bin/bash
set -eu
step() {
  echo "$1" >> "$TEST_ROOT/trace"
  [[ "$FAIL" != "$1" ]] || exit 22
}
"""
            + body
        )
        path.chmod(0o700)

    def run_sender(self, failure="", *args):
        self.trace.write_text("")
        result = subprocess.run(
            ["/bin/bash", self.script, *args],
            env={
                "PATH": f"{self.root}:/usr/bin:/bin",
                "OFFSITE_HOST": "backup.example.invalid",
                "OFFSITE_USER": "receiver",
                "TEST_ROOT": str(self.root),
                "FAIL": failure,
            },
            capture_output=True,
            timeout=5,
            check=False,
        )
        self.assertEqual(result.returncode == 0, not failure)
        return self.trace.read_text().splitlines()

    def test_preflight_and_stop_failures_leave_bot_running(self):
        for stage in ("probe", "check", "stop", "snapshot"):
            with self.subTest(stage=stage):
                trace = self.run_sender(stage)
                self.assertEqual("start" in trace, stage in {"stop", "snapshot"})
                self.assertNotIn("transfer", trace)
                self.assertFalse((self.root / "stopped").exists())
                self.assertFalse((self.state / "pending.tar.age").exists())
                self.assertFalse(list(self.state.glob("partial.*")))

    def test_space_estimate_refuses_downtime_and_timeout_resumes_bot(self):
        self.stub("df", "echo 1073741824")
        self.assertEqual(self.run_sender("space"), ["probe", "check"])
        self.stub("df", "echo 10737418240")
        self.stub("timeout", '[[ "$1" == --kill-after=10s && "$2" == 10m ]] && step limit; exit 124')
        self.assertEqual(self.run_sender("deadline"), ["probe", "check", "stop", "limit", "start"])

    def test_restart_precedes_transfer_and_failure_retries_only_ciphertext(self):
        self.assertEqual(self.run_sender("transfer"), ["probe", "check", "stop", "snapshot", "start", "transfer"])
        self.assertTrue((self.state / "pending.tar.age").exists())
        self.assertEqual(self.run_sender(), ["probe", "transfer", "check", "stop", "snapshot", "start", "transfer"])
        self.assertFalse((self.state / "pending.tar.age").exists())

    def test_restart_failure_keeps_marker_for_post_stop_recovery(self):
        self.assertNotIn("transfer", self.run_sender("start"))
        self.assertTrue((self.state / "restart-pending").exists())
        self.assertEqual(self.run_sender("", "--recover"), ["start"])
        self.assertEqual(self.run_sender("", "--recover"), [])

    def test_receiver_rejects_bad_uploads_and_never_replaces_existing_copy(self):
        directory = self.root / "incoming"
        directory.mkdir()
        payload = HEADER + b"fixture"
        digest = hashlib.sha256(payload).hexdigest()
        command = f"put {digest} {len(payload)}"
        for cmd, data in [
            ("put ../outside 30", payload),
            (command, payload[:-1]),
            (command, payload + b"x"),
            (command, payload[:-1] + b"y"),
            ("delete", payload),
            (command, b"x" * len(payload)),
        ]:
            with self.assertRaises(ValueError):
                receive(directory, cmd, io.BytesIO(data))
            self.assertEqual(list(directory.iterdir()), [])
        self.assertEqual(receive(directory, "probe", io.BytesIO()), "ready")
        for _ in range(2):
            self.assertEqual(receive(directory, command, io.BytesIO(payload)), "stored")
        stored = directory / (digest + ".full.tar.age")
        stored.write_bytes(b"existing")
        with self.assertRaises(FileExistsError):
            receive(directory, command, io.BytesIO(payload))
        self.assertEqual(stored.read_bytes(), b"existing")
