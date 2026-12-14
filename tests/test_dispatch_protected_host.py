import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "dispatch_protected_host.sh"


@unittest.skipUnless(sys.platform == "linux" and shutil.which("bash") and shutil.which("timeout"), "Linux runner")
class DispatchTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.sha = "a" * 40
        self.host = self.root / "host"
        (self.host / "releases" / self.sha).mkdir(parents=True)
        self.trace = self.root / "trace"
        self.stub("git", f"#!/bin/sh\nprintf '%s\\n' {self.sha}\n")
        self.stub(
            "ssh",
            f"#!{sys.executable}\n"
            "import os, subprocess, sys\n"
            "assert 'REGISTRY_TOKEN' not in os.environ and 'SSH_PRIVATE_KEY' not in os.environ\n"
            "assert 'StrictHostKeyChecking=yes' in sys.argv and 'IdentityAgent=none' in sys.argv\n"
            "assert 'synthetic-registry-token' not in sys.argv[-1]\n"
            "program = sys.argv[-1].replace('/opt/threaddock', os.environ['FAKE_HOST'])\n"
            "raise SystemExit(subprocess.run(['sh','-c',program]).returncode)\n",
        )
        self.stub(
            "docker",
            "#!/bin/sh\n"
            "set -eu\n"
            'test "$(cat)" = synthetic-registry-token\n'
            'test -d "$DOCKER_CONFIG"\n'
            'echo login >> "$TRACE"\n',
        )
        self.stub(
            "python3",
            "#!/bin/sh\n"
            "set -eu\n"
            'case "$3" in\n'
            '  scripts.host_maintenance) test -d "$DOCKER_CONFIG"; echo preload >> "$TRACE"; test "${FAIL_PULL:-0}" = 0 ;;\n'
            '  scripts.resume_protected_release) test -z "${DOCKER_CONFIG:-}"; echo "$4" >> "$TRACE"; test "$4" != finish || echo protected-release-active ;;\n'
            '  scripts.begin_protected_release) test -z "${DOCKER_CONFIG:-}"; echo begin >> "$TRACE"; echo private-session ;;\n'
            "  *) exit 99 ;;\n"
            "esac\n",
        )
        self.env = {
            **os.environ,
            "PATH": f"{self.root}{os.pathsep}{os.environ['PATH']}",
            "VPS_HOST": "server.invalid",
            "VPS_USER": "deployer",
            "SSH_PRIVATE_KEY": "synthetic SSH key",
            "SSH_KNOWN_HOSTS": "synthetic host key",
            "GITHUB_SHA": self.sha,
            "REGISTRY_USER": "andreichernov201",
            "REGISTRY_TOKEN": "synthetic-registry-token",
            "FAKE_HOST": str(self.host),
            "TRACE": str(self.trace),
        }

    def stub(self, name, text):
        path = self.root / name
        path.write_text(text)
        path.chmod(0o700)

    def invoke(self, operation="begin", **overrides):
        return subprocess.run(
            ["bash", str(SCRIPT), operation, self.sha, "b" * 64],
            capture_output=True,
            text=True,
            check=False,
            env=self.env | overrides,
            timeout=10,
        )

    def test_prefetch_precedes_maintenance_and_only_sentinel_escapes(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "protected-maintenance-begun")
        self.assertEqual(self.trace.read_text().splitlines(), ["login", "preload", "preflight", "begin"])

    def test_prefetch_failure_never_begins_maintenance(self):
        result = self.invoke(FAIL_PULL="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.trace.read_text().splitlines(), ["login", "preload"])
        self.assertNotIn("synthetic-registry-token", result.stderr)

    def test_finish_never_logs_in_or_begins_maintenance(self):
        result = self.invoke("finish", REGISTRY_TOKEN="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "protected-release-active")
        self.assertEqual(self.trace.read_text().splitlines(), ["finish"])
