"""Exercise the pre-stop policy in isolation. No host configuration, Docker or SSH."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

DEPLOY = Path(__file__).resolve().parents[1] / "scripts" / "deploy.sh"


@unittest.skipUnless(sys.platform == "linux" and shutil.which("bash"), "Linux deployment script")
class BackupDeploymentTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.shared = self.base / "shared"
        self.shared.mkdir()
        self.copies = self.base / "backups"
        self.copies.mkdir()
        self.marker = self.shared / "backup-age.enabled"
        self.configuration = self.shared / "backup-age"
        source = DEPLOY.read_text()
        self.assertNotIn('"${compose[@]}" logs', source)
        self.assertNotIn("docker image prune", source)
        preflight, stop, after = source.partition('"${compose[@]}" stop -t 35 bot')
        self.assertTrue(stop)
        self.assertIn('"${backup_command[@]}"', after)
        start = preflight.index('backup="$base/backups/')
        self.policy = preflight[start : preflight.index("\ncompose=(", start)]
        self.assertIn('docker image inspect "$old_image"', preflight)
        self.assertIn("The production web profile must be prepared", preflight)
        self.assertLess(after.index("python scripts/check_web.py"), after.index('ln -sfn "$release"'))
        self.assertNotIn("docker volume create", preflight)
        self.assertNotIn("scripts/configure_web.py", preflight)

    def probe(self, reject=False):
        # Run only the policy section, with a stub accepting the preflight command.
        code = (
            """
set -eu
base=$1
image=fixture
sha=fixture
reject=$2
docker() {
  [[ "$*" == *"scripts/backup.py --recipients /recipients.txt /source"* &&
     "$*" == *".full.tar.age"* && "$*" != *"--database-only"* &&
     "$*" != *"--keep"* && "$*" == *" --check --require-space" ]] || exit 3
  [[ "$reject" == no ]] || exit 4
}
"""
            + self.policy
            + '\nprintf "%s" "${backup##*.}"'
        )
        return subprocess.run(
            ["bash", "-c", code, "policy", self.base, "yes" if reject else "no"],
            env={"PATH": os.defpath},
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )

    def test_protected_cutover_blocks_legacy_under_the_deploy_lock(self):
        source = DEPLOY.read_text()
        _, lock, tail = source.partition("flock -w 1800 9\n")
        guard, boundary, _ = tail.partition("old_release=")
        self.assertTrue(lock and boundary)

        def probe():
            return subprocess.run(
                ["bash", "-c", "set -eu; base=$1\n" + guard, "guard", self.base],
                env={"PATH": os.defpath},
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )

        path = self.shared / "protected-cutover"
        self.assertEqual(probe().returncode, 0)
        path.touch()
        self.assertIn("legacy deployment is disabled", probe().stderr)
        self.assertNotEqual(probe().returncode, 0)
        path.unlink()
        path.mkdir()
        self.assertNotEqual(probe().returncode, 0)
        path.rmdir()
        path.symlink_to(self.base / "missing")
        self.assertNotEqual(probe().returncode, 0)

    def test_first_deployment_requires_full_encrypted_backup(self):
        self.assertNotEqual(self.probe().returncode, 0)
        self.configuration.mkdir()
        self.assertNotEqual(self.probe().returncode, 0)
        recipients = self.configuration / "recipients.txt"
        recipients.write_text("fixture")
        self.assertEqual(self.probe(reject=True).returncode, 4)
        self.assertEqual(self.probe().stdout, "age")
        self.assertFalse(self.marker.is_file())
        recipients.unlink()
        self.configuration.rmdir()
        self.assertNotEqual(self.probe().returncode, 0)

    def test_existing_encrypted_copy_or_marker_blocks_unencrypted_fallback(self):
        encrypted = self.copies / "prior.tar.age"
        encrypted.touch()
        self.assertNotEqual(self.probe().returncode, 0)
        encrypted.unlink()
        self.marker.touch()
        self.assertNotEqual(self.probe().returncode, 0)
