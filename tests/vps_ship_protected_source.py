import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ship_protected_source.sh"
UTILS = ("bash", "git", "sha256sum", "timeout", "flock", "stat")
LINUX = os.name == "posix" and Path("/proc").is_dir()


@unittest.skipUnless(LINUX and all(shutil.which(x) for x in UTILS), "Linux release runner tools required")
class TransportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / "source").write_text("only committed fixture")
        (self.repo / "scripts").mkdir()
        shutil.copyfile(
            SCRIPT.with_name("preflight_staged_source.py"), self.repo / "scripts" / "preflight_staged_source.py"
        )
        self.git("init", "-q")
        self.git("add", "source", "scripts")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
        self.sha = self.git("rev-parse", "HEAD").strip()
        (self.repo / "untracked").write_text("not shipped")
        self.packet = self.root / "packet"
        self.packet.mkdir()
        manifest = json.dumps({"schema": 1, "commit": self.sha, "profile": "isolated"}).encode()
        (self.packet / "manifest").write_bytes(manifest)
        (self.packet / "bundle").write_bytes(b"synthetic bundle")
        self.hash = hashlib.sha256(manifest).hexdigest()
        self.remote_base = self.root / "remote-private"
        self.stage = self.remote_base / "staged-protected"
        self.stage.mkdir(parents=True, mode=0o700)
        (self.remote_base / "releases").mkdir(mode=0o700)
        fake = self.root / "ssh"
        fake.write_text(
            "#!/usr/bin/env python3\n"
            "import os, subprocess, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "assert 'StrictHostKeyChecking=yes' in args and '-T' in args\n"
            "assert 'IdentityAgent=none' in args and args[-2] == 'server.invalid'\n"
            "assert 'SSH_PRIVATE_KEY' not in os.environ\n"
            "Path(os.environ['FAKE_CALLED']).touch()\n"
            "program = args[-1].replace('/opt/threaddock', os.environ['FAKE_STAGE'])\n"
            "payload = sys.stdin.buffer.read()\n"
            "if os.environ.get('FAKE_CORRUPT'): payload = payload[:-1] + b'X'\n"
            "raise SystemExit(subprocess.run(['sh', '-c', program], input=payload).returncode)\n"
        )
        fake.chmod(0o700)
        self.env = {
            **os.environ,
            "PATH": f"{self.root}{os.pathsep}{os.environ['PATH']}",
            "VPS_HOST": "server.invalid",
            "VPS_USER": "deployer",
            "SSH_PRIVATE_KEY": "synthetic SSH key",
            "SSH_KNOWN_HOSTS": "synthetic host key",
            "GITHUB_SHA": self.sha,
            "FAKE_STAGE": str(self.remote_base),
            "FAKE_CALLED": str(self.root / "called"),
        }

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True)

    def invoke(self, manifest_hash=None, previous=None, **extra_env):
        return subprocess.run(
            [
                "bash",
                str(SCRIPT),
                self.sha,
                manifest_hash or self.hash,
                str(self.packet / "manifest"),
                str(self.packet / "bundle"),
                *([previous] if previous is not None else []),
            ],
            check=False,
            cwd=self.repo,
            env={**self.env, **extra_env},
            capture_output=True,
            timeout=30,
            text=True,
        )

    def test_exact_commit_and_manifest_transfer_atomically(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["protected-source-staged", "protected-checkout-ready"])
        checkout = self.remote_base / "releases" / self.sha
        self.assertEqual((checkout / "source").read_text(), "only committed fixture")
        self.assertFalse((checkout / "untracked").exists())
        self.assertEqual((checkout / "release-images.json").read_bytes(), (self.packet / "manifest").read_bytes())
        staged = self.stage / self.sha
        self.assertEqual((staged / "release-images.json").read_bytes(), (self.packet / "manifest").read_bytes())
        self.assertEqual((staged / "release-images.sigstore.json").read_bytes(), b"synthetic bundle")
        self.assertEqual(
            (staged / "source.tar.gz").read_bytes(),
            subprocess.check_output(["git", "archive", "--format=tar.gz", self.sha], cwd=self.repo),
        )
        self.assertEqual(staged.stat().st_mode & 0o777, 0o500)
        duplicate = self.invoke()
        self.assertNotEqual(duplicate.returncode, 0)
        self.assertEqual((staged / "release-images.sigstore.json").read_bytes(), b"synthetic bundle")

    def test_corrupted_transfer_is_not_published(self):
        result = self.invoke(FAKE_CORRUPT="yes")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.stage / self.sha).exists())
        self.assertFalse(list(self.stage.glob(".incoming.*")))

    def test_invalid_source_manifest_and_recipient_do_not_call_ssh(self):
        for hash_pin, env in (
            ("e" * 64, {}),
            (None, {"GITHUB_SHA": "f" * 40}),
            (None, {"VPS_USER": "root"}),
        ):
            with self.subTest(env=env):
                self.assertNotEqual(self.invoke(hash_pin, **env).returncode, 0)
                self.assertFalse((self.root / "called").exists())

    def test_only_exact_forward_ancestor_can_be_staged_for_refresh(self):
        previous = self.sha
        (self.repo / "source").write_text("next fixture")
        self.git("add", "source")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "next")
        self.sha = self.git("rev-parse", "HEAD").strip()
        self.env["GITHUB_SHA"] = self.sha
        manifest = json.dumps({"schema": 1, "commit": self.sha, "profile": "isolated"}).encode()
        (self.packet / "manifest").write_bytes(manifest)
        self.hash = hashlib.sha256(manifest).hexdigest()
        for invalid in (self.sha, "f" * 40, "not-a-commit"):
            self.assertNotEqual(self.invoke(previous=invalid).returncode, 0)
            self.assertFalse((self.root / "called").exists())
        result = self.invoke(previous=previous)
        self.assertEqual(result.returncode, 0, result.stderr)
        evidence = self.remote_base / "releases" / self.sha / "release-refresh-from.json"
        self.assertEqual(
            json.loads(evidence.read_text()),
            {
                "schema": "threaddock-protected-forward-v1",
                "previous": previous,
                "candidate": self.sha,
                "manifest_sha256": self.hash,
            },
        )
        self.assertEqual(evidence.stat().st_mode & 0o777, 0o400)
