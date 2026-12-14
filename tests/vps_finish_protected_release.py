"""Host cutover intent and Caddy identity checks, with no production service."""

import hashlib
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from scripts import finish_protected_release as finish
from scripts.host_maintenance import LegacyPins
from scripts.prepare_protected_production import Authorized, HostPins
from scripts.protected_cutover_fence import CutoverPins
from scripts.release_images import PLANS, REGISTRY
from scripts.run_protected_migration import MigrationPins, MigrationReceipt
from scripts.verify_maintenance_receipt import ReceiptPins


@unittest.skipUnless(sys.platform == "linux", "Exercise Linux VPS host APIs")
class FinishProtectedReleaseTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.pins = CutoverPins("a" * 40, "threaddock_threaddock-data", "threaddock-protected-generation1", "b" * 64)
        self.legacy = LegacyPins("c" * 40, "1" * 64, "sha256:" + "2" * 64)
        self.caddy = finish.LegacyCaddy("3" * 64, "sha256:" + "4" * 64)
        self.previous = self.base / "releases" / self.legacy.commit
        self.release = self.base / "releases" / self.pins.commit
        self.previous.mkdir(parents=True)
        self.release.mkdir()
        (self.base / "current").symlink_to(self.previous)
        self.shared = self.base / "shared"
        self.protected = self.shared / "protected"
        self.packet = self.protected / self.pins.commit / "offsite-receipt"
        self.packet.parent.mkdir(parents=True, mode=0o700)
        self.packet.mkdir(mode=0o700)
        for file in ("receipt.json", "receipt.sig", "operator.der"):
            (self.packet / file).touch(mode=0o600)
            (self.packet / file).write_bytes(b"synthetic-only")
        self.host = HostPins(
            self.pins.candidate_volume,
            1,
            5,
            3,
            self.protected / "core.env",
            self.protected / "keys",
            self.shared / "recipients",
            "archive.example.org",
            "5" * 64,
        )
        (self.shared / "web-origin").write_text(f"https://{self.host.domain}\n")
        self.manifest = self.release / "release-images.json"
        raw = json.dumps(
            {
                "schema": 1,
                "profile": "isolated",
                "commit": self.pins.commit,
                "images": {
                    role: f"{REGISTRY}{parts[3]}@sha256:{'6' * 64}" for role, parts in PLANS["isolated"].items()
                },
            }
        ).encode()
        self.manifest.write_bytes(raw)
        self.offsite = ReceiptPins(
            self.pins.commit, hashlib.sha256(raw).hexdigest(), self.pins.backup_sha256, "7" * 64, "8" * 64, 1, "9" * 64
        )
        self.migration = MigrationReceipt(
            MigrationPins(self.pins.backup_sha256, self.host.volume, 1, 5, 3), "9" * 64, "a" * 64, "b" * 32, 6
        )
        self.plan = finish.ActivationPlan(
            self.pins,
            self.legacy,
            self.caddy,
            self.host,
            self.offsite,
            self.migration,
            self.migration.source_sha256,
            None,
        )
        self.enterContext(patch.object(finish, "_legacy_backup_quiet", return_value=None))
        self.model = {"verified": "synthetic-only"}
        self.render = self.enterContext(patch.object(finish, "prepare_model", return_value=self.model))
        self.start = self.enterContext(patch.object(finish, "activate_protected", side_effect=self.activate))
        self.cookie = self.enterContext(patch.object(finish, "_legacy_cookie_present", return_value=False))
        self.verify = self.enterContext(patch.object(finish, "verify_migrated_volume", return_value=True))
        self.ingress = self.enterContext(patch.object(finish, "_stop_legacy_caddy"))
        self.has_receipt = True

    def activate(self, model, base, release, pins, proof, **hooks):
        self.assertEqual((model, base, release, pins), (self.model, self.base, self.release, self.pins))
        self.assertEqual(proof.pins, self.offsite)
        self.assertEqual((base / "current").resolve(), self.previous)
        if not self.has_receipt:
            raise ValueError("simulated rejected offsite signature")
        if not hooks["verify_migration"](pins):
            raise ValueError("simulated rejected migration")
        self.ingress.assert_not_called()
        hooks["switch_ingress"](pins)
        self.ingress.assert_called_once_with(self.caddy, self.previous)
        self.assertEqual((base / "current").resolve(), self.previous)
        hooks["publish_current"](pins)
        return "receipt-hash"

    def test_publishes_only_through_post_success_callback(self):
        self.assertEqual(finish.finish_protected_release(self.base, self.plan), "receipt-hash")
        self.assertEqual((self.base / "current").resolve(), self.release)
        self.assertTrue((self.base / "current").is_symlink())

    def test_missing_receipt_and_source_mismatch_fail_without_activation_or_ingress(self):
        (self.packet / "receipt.sig").unlink()
        with self.assertRaisesRegex(ValueError, "handoff file unavailable"):
            finish.finish_protected_release(self.base, self.plan)
        with self.assertRaisesRegex(ValueError, "independently pinned"):
            finish.finish_protected_release(self.base, replace(self.plan, expected_source_sha256="0" * 64))
        self.start.assert_not_called()
        self.ingress.assert_not_called()

    def test_rejected_receipt_or_migration_keeps_legacy_ingress_and_pointer(self):
        self.has_receipt = False
        with self.assertRaisesRegex(ValueError, "offsite signature"):
            finish.finish_protected_release(self.base, self.plan)
        self.verify.assert_not_called()
        self.has_receipt = True
        self.verify.return_value = False
        with self.assertRaisesRegex(ValueError, "rejected migration"):
            finish.finish_protected_release(self.base, self.plan)
        self.ingress.assert_not_called()
        self.assertEqual((self.base / "current").resolve(), self.previous)

    def test_cannot_silently_drop_or_add_authorization(self):
        self.cookie.return_value = True
        with self.assertRaisesRegex(ValueError, "preserved explicitly"):
            finish.finish_protected_release(self.base, self.plan)
        self.cookie.return_value = False
        auth = Authorized(self.protected / "authorized.cookies", "epoch", frozenset({17}))
        with self.assertRaisesRegex(ValueError, "preserved explicitly"):
            finish.finish_protected_release(self.base, replace(self.plan, authorized=auth))
        self.ingress.assert_not_called()

    def test_explicit_omission_keeps_cookies_out_of_candidate_model(self):
        self.cookie.return_value = True
        plan = replace(self.plan, omit_legacy_session=True)
        self.assertEqual(finish.finish_protected_release(self.base, plan), "receipt-hash")
        self.assertIsNone(self.render.call_args.kwargs["authorized"])
        self.assertEqual((self.base / "current").resolve(), self.release)

    def test_omission_cannot_enable_authorized_media(self):
        self.cookie.return_value = True
        auth = Authorized(self.protected / "authorized.cookies", "epoch", frozenset({17}))
        with self.assertRaisesRegex(ValueError, "omitted by local policy"):
            finish.finish_protected_release(self.base, replace(self.plan, authorized=auth, omit_legacy_session=True))
        self.ingress.assert_not_called()

    def test_symlink_or_tampered_manifest_refused(self):
        self.manifest.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "manifest differs"):
            finish.finish_protected_release(self.base, self.plan)
        self.manifest.unlink()
        self.manifest.symlink_to(self.packet / "receipt.json")
        with self.assertRaisesRegex(ValueError, "Unexpected protected handoff path"):
            finish.finish_protected_release(self.base, self.plan)
        self.start.assert_not_called()


class LegacyCaddyTests(unittest.TestCase):
    def test_exclusive_mount_and_pinned_identity_required_before_mutation(self):
        legacy = finish.LegacyCaddy("1" * 64, "sha256:" + "2" * 64)
        previous = Path("/opt/threaddock/releases") / ("3" * 40)
        initial = [
            legacy.container_id,
            legacy.image_id,
            "/threaddock-caddy-1",
            "threaddock",
            "caddy",
            "False",
            "running",
            True,
            False,
            8,
            {"Name": "unless-stopped", "MaximumRetryCount": 0},
            [
                {
                    "Type": "bind",
                    "Source": str(previous / "Caddyfile"),
                    "Destination": "/etc/caddy/Caddyfile",
                    "RW": False,
                },
                *(
                    {"Type": "volume", "Name": volume, "Destination": dest, "RW": True}
                    for dest, volume in finish.CERTIFICATES.items()
                ),
            ],
        ]
        operations = []

        def docker(*args, **_):
            if args[:2] == ("container", "ls"):
                return (legacy.container_id + "\n").encode()
            if args[:2] == ("container", "inspect"):
                self.assertNotIn(".Config.Env", args[-2])
                return json.dumps(initial).encode()
            self.assertEqual(args[-1], legacy.container_id)
            operations.append(args[1])
            if args[1] == "update":
                initial[10] = finish.DISABLED
            if args[1] == "stop":
                initial[6:10] = ["exited", False, False, 0]
            return b""

        with patch.object(finish, "_docker", side_effect=docker):
            initial[1] = "sha256:" + "a" * 64
            with self.assertRaisesRegex(ValueError, "identity changed"):
                finish._stop_legacy_caddy(legacy, previous)
            self.assertEqual(operations, [])
            initial[1] = legacy.image_id
            finish._stop_legacy_caddy(legacy, previous)
            finish._stop_legacy_caddy(legacy, previous)
            self.assertEqual(operations, ["update", "stop"])
