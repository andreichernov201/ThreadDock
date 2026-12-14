import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from scripts import protected_first_start as first
from scripts.protected_cutover_fence import MARKER, CutoverPins, FenceRefused, locked_cutover
from scripts.verify_maintenance_receipt import ReceiptPins


@unittest.skipUnless(os.name == "posix", "Host cutover requires Unix flock and fsync")
class FirstStartTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.base / "shared").mkdir()
        self.marker = self.base / "shared" / MARKER
        self.pins = CutoverPins("a" * 40, "legacy-data", "protected-data", "b" * 64)
        self.receipt = first.OffsiteProof(
            b"receipt",
            b"proof",
            b"test public",
            ReceiptPins(self.pins.commit, "c" * 64, self.pins.backup_sha256, "d" * 64, "e" * 64, 1, "f" * 64),
        )
        with locked_cutover(self.base) as fence:
            fence.begin(replace(self.pins, backup_sha256=None))
            fence.bind_backup(self.pins)

    def start(self, receipt=None, *, migration=None, before_admission=None):
        return first.authorize_first_start(
            self.base,
            self.pins,
            receipt or self.receipt,
            old_container_id="0" * 64,
            old_image_id="sha256:" + "1" * 64,
            verify_migration=migration if migration is not None else lambda _: True,
            before_admission=before_admission,
        )

    def test_denies_forged_receipt_or_unverified_migration_without_admission(self):
        bad = replace(self.receipt, pins=replace(self.receipt.pins, snapshot_sha256="f" * 64))
        with self.assertRaises(FenceRefused), self.start(bad):
            self.fail("mismatched backup reached startup")
        with (
            patch.object(first, "verify_maintenance_receipt", return_value="verified"),
            patch.object(first, "verify_cutover_readiness") as readiness,
            self.assertRaises(FenceRefused),
            self.start(migration=lambda _: False),
        ):
            self.fail("unverified migration reached startup")
        self.assertIn('"phase": "fenced"', self.marker.read_text())
        readiness.assert_not_called()

    def test_refusal_by_daemon_check_keeps_fence_closed(self):
        with (
            patch.object(first, "verify_maintenance_receipt", return_value="verified"),
            patch.object(first, "verify_cutover_readiness", side_effect=ValueError("old writer still running")),
            self.assertRaises(ValueError),
            self.start(),
        ):
            self.fail("running legacy reached startup")
        self.assertIn('"phase": "fenced"', self.marker.read_text())

    def test_start_follows_admission_under_lock_and_error_does_not_allow_legacy_restart(self):
        with (
            patch.object(first, "verify_maintenance_receipt", return_value="verified"),
            patch.object(first, "verify_cutover_readiness") as readiness,
            self.assertRaisesRegex(RuntimeError, "failed to start"),
            self.start() as receipt_hash,
        ):
            self.assertEqual(receipt_hash, "verified")
            self.assertIn('"phase": "writes-allowed"', self.marker.read_text())
            with self.assertRaises(BlockingIOError), locked_cutover(self.base):
                self.fail("maintenance lock was released before startup")
            raise RuntimeError("failed to start")
        readiness.assert_called_once()
        with locked_cutover(self.base) as fence, self.assertRaises(FenceRefused):
            fence.abort_before_writes(self.pins, lambda _: True)

    def test_ingress_hook_after_readiness_before_durable_admission_under_same_lock(self):
        order = []

        def ingress(pins):
            self.assertEqual(pins, self.pins)
            self.assertIn('"phase": "fenced"', self.marker.read_text())
            with self.assertRaises(BlockingIOError), locked_cutover(self.base):
                self.fail("maintenance lock was released before ingress")
            order.append("ingress")

        with (
            patch.object(
                first, "verify_maintenance_receipt", side_effect=lambda *a, **k: order.append("offsite") or "verified"
            ),
            patch.object(first, "verify_cutover_readiness", side_effect=lambda **k: order.append("old-writer")),
            self.start(migration=lambda _: order.append("migration") or True, before_admission=ingress),
        ):
            self.assertIn('"phase": "writes-allowed"', self.marker.read_text())
        self.assertEqual(order, ["offsite", "migration", "old-writer", "ingress"])
