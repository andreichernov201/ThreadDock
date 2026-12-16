import os
import tempfile
import unittest
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from scripts import resume_protected_release as resume
from scripts.begin_protected_release import POLICY_SCHEMA, SESSION_SCHEMA, Policy, Session
from scripts.finish_protected_release import LegacyCaddy
from scripts.prepare_protected_production import HostPins
from scripts.run_protected_migration import RestoredSource


@unittest.skipUnless(os.name == "posix", "Host cutover requires Unix file operations")
class ResumeTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.policy = Policy(
            POLICY_SCHEMA,
            "a" * 40,
            "b" * 64,
            "c" * 40,
            "d" * 64,
            "sha256:" + "e" * 64,
            "threaddock-protected-generation-1",
            "f" * 64,
            "0" * 64,
        )
        self.session = Session(SESSION_SCHEMA, self.policy, "1" * 64, 100, "2" * 64, 101)
        self.host = HostPins(
            self.policy.candidate_volume,
            1,
            1,
            1,
            self.base / "core.env",
            self.base / "keys",
            self.base / "recipients.txt",
            "archive.example.org",
            "3" * 64,
        )
        self.scratch = self.base / "scratch"
        self.runtime = resume.Runtime(
            self.host, LegacyCaddy("4" * 64, "sha256:" + "5" * 64), None, self.scratch, "backup-image"
        )
        self.calls = []
        self.enterContext(patch.object(resume, "load_session", return_value=self.session))
        self.runtime_load = self.enterContext(patch.object(resume, "_runtime", return_value=self.runtime))
        self.enterContext(patch.object(resume, "_file", side_effect=self.read))
        self.copy = self.enterContext(patch.object(resume, "copy_migration_source", side_effect=self.copy_source))
        self.enterContext(patch.object(resume, "locked_cutover", side_effect=self.lock))
        self.enterContext(patch.object(resume, "verify_cutover_readiness", side_effect=self.readiness))
        self.migrate = self.enterContext(patch.object(resume, "migrate_into_new_volume", side_effect=self.migration))
        self.activate = self.enterContext(patch.object(resume, "activate", side_effect=self.activation))

    def read(self, path, limit):
        return {
            "receipt.json": b'{"source_sha256":"' + b"6" * 64 + b'"}',
            "receipt.sig": b"signature",
            "operator.der": b"operator public key",
        }[path.name]

    def copy_source(self, base, cutover, proof, **kwargs):
        self.calls.append("verified-signed-source")
        self.assertEqual(proof.pins.source_sha256, "6" * 64)
        self.assertEqual(proof.pins.maintenance_nonce, self.session.maintenance_nonce)
        self.assertEqual(cutover.backup_sha256, self.session.snapshot_sha256)
        self.assertEqual(kwargs["scratch"], self.scratch)
        return RestoredSource(self.scratch, cutover.backup_sha256, proof.pins.source_sha256)

    @contextmanager
    def lock(self, base):
        self.calls.append("lock")
        yield self
        self.calls.append("unlock")

    def awaiting_first_writer(self, cutover):
        return cutover.backup_sha256 == self.session.snapshot_sha256

    def readiness(self, **kwargs):
        self.calls.append("legacy-fenced")
        self.assertFalse(kwargs["candidate_created"])

    def migration(self, source, pins, **kwargs):
        self.calls.append("separate-volume")
        self.assertEqual(pins.candidate_volume, self.policy.candidate_volume)
        self.assertEqual(source.source_sha256, "6" * 64)
        return "mock-receipt"

    def activation(self, base, plan):
        self.calls.append("activate")
        self.assertEqual(plan.migration, "mock-receipt")
        self.assertEqual(plan.expected_source_sha256, plan.offsite.source_sha256)
        return "running"

    def test_preflight_checks_existing_project_and_caddy_holders_before_scratch(self):
        for refusal in ("_require_no_candidate", "_require_caddy_certificate_holders", None):
            with (
                self.subTest(refusal=refusal),
                patch.object(resume, "_directory"),
                patch.object(resume, "_file", return_value=b"{}"),
                patch.object(resume, "Policy", return_value=self.policy),
                patch.object(resume.subprocess, "run") as process,
                patch.object(resume, "_require_no_candidate") as no_candidate,
                patch.object(resume, "_require_caddy_certificate_holders") as holders,
                patch.object(resume, "preflight_empty_scratch") as scratch,
            ):
                process.return_value.stdout = b"-rawin"
                process.return_value.stderr = b""
                if refusal:
                    blockers = {"_require_no_candidate": no_candidate, "_require_caddy_certificate_holders": holders}
                    blockers[refusal].side_effect = ValueError("unexpected existing Docker holder")
                    with self.assertRaisesRegex(ValueError, "existing Docker holder"):
                        resume.preflight(self.base, self.policy.commit, self.policy.manifest_sha256)
                    scratch.assert_not_called()
                else:
                    resume.preflight(self.base, self.policy.commit, self.policy.manifest_sha256)
                    no_candidate.assert_called_once_with()
                    holders.assert_called_once_with(self.runtime.caddy)
                    scratch.assert_called_once_with(self.scratch, self.runtime.backup_image, self.host.volume)

    def test_signed_copy_migration_and_activation_follow_in_order(self):
        self.assertEqual(resume.resume(self.base, self.policy.commit, self.policy.manifest_sha256), "running")
        self.assertEqual(
            self.calls, ["verified-signed-source", "lock", "legacy-fenced", "separate-volume", "unlock", "activate"]
        )

    def test_only_exact_local_omission_policy_omits_legacy_credentials(self):
        self.assertEqual(resume._authorization(None, self.base), (None, False))
        self.assertEqual(resume._authorization("omit-legacy-session", self.base), (None, True))
        for value in (True, "disabled", {"credential_epoch": "epoch", "owners": [True]}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                resume._authorization(value, self.base)

    def test_explicit_omission_follows_migration_into_activation(self):
        self.runtime_load.return_value = replace(self.runtime, omit_legacy_session=True)
        self.assertEqual(resume.resume(self.base, self.policy.commit, self.policy.manifest_sha256), "running")
        plan = self.activate.call_args.args[1]
        self.assertTrue(plan.omit_legacy_session)
        self.assertIsNone(plan.authorized)

    def test_different_release_or_failed_migration_never_activates(self):
        with self.assertRaises(ValueError):
            resume.resume(self.base, self.policy.commit, "9" * 64)
        self.runtime_load.assert_not_called()
        self.migrate.side_effect = ValueError("quarantined migration")
        with self.assertRaises(ValueError):
            resume.resume(self.base, self.policy.commit, self.policy.manifest_sha256)
        self.activate.assert_not_called()

    def test_failed_offsite_copy_never_migrates_or_activates(self):
        self.copy.side_effect = ValueError("off-host receipt failed")
        with self.assertRaises(ValueError):
            resume.resume(self.base, self.policy.commit, self.policy.manifest_sha256)
        self.migrate.assert_not_called()
        self.activate.assert_not_called()
