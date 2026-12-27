import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from scripts import verify_maintenance_receipt as verifier


@unittest.skipUnless(sys.platform == "linux" and shutil.which("openssl"), "Linux host OpenSSL is required")
class ReceiptTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.openssl("genpkey", "-algorithm", "ED25519", "-out", "private.pem")
        self.key = self.openssl("pkey", "-in", "private.pem", "-pubout", "-outform", "DER")
        self.pins = verifier.ReceiptPins(
            "a" * 40, "b" * 64, "c" * 64, "d" * 64, hashlib.sha256(self.key).hexdigest(), 100, "f" * 64
        )
        self.doc = {
            "schema": verifier.SCHEMA,
            "commit": self.pins.commit,
            "manifest_sha256": self.pins.manifest_sha256,
            "snapshot_sha256": self.pins.snapshot_sha256,
            "restored_from_sha256": self.pins.snapshot_sha256,
            "source_sha256": self.pins.source_sha256,
            "maintenance_nonce": self.pins.maintenance_nonce,
            "checks": dict.fromkeys(verifier.CHECKS, "PASS"),
            "snapshot_created_at": 101,
            "verified_at": 109,
        }

    def openssl(self, *args):
        return subprocess.run(["openssl", *args], cwd=self.root, capture_output=True, check=True, timeout=15).stdout

    def sign(self, receipt=None):
        data = json.dumps(self.doc).encode() if receipt is None else receipt
        (self.root / "receipt").write_bytes(data)
        return data, self.openssl("pkeyutl", "-sign", "-rawin", "-inkey", "private.pem", "-in", "receipt")

    def verify(self, receipt, sig, pins=None, now=110):
        return verifier.verify_maintenance_receipt(receipt, sig, self.key, pins or self.pins, now=now)

    def test_signed_current_receipt(self):
        data, signature = self.sign()
        self.assertEqual(self.verify(data, signature), hashlib.sha256(data).hexdigest())

    def test_tampering_and_wrong_key_pin(self):
        data, signature = self.sign()
        with self.assertRaises(ValueError):
            self.verify(data + b" ", signature)
        with self.assertRaises(ValueError):
            self.verify(data, signature, replace(self.pins, operator_key_sha256="e" * 64))

    def test_valid_signature_does_not_override_trusted_pins(self):
        data, signature = self.sign()
        for field in ("manifest_sha256", "snapshot_sha256", "maintenance_nonce", "source_sha256"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.verify(data, signature, replace(self.pins, **{field: "e" * 64}))
        with self.assertRaises(ValueError):
            self.verify(data, signature, replace(self.pins, commit="e" * 40))

    def test_future_stale_and_pre_fence(self):
        data, signature = self.sign()
        for pins, now in ((self.pins, 108), (self.pins, 4000), (replace(self.pins, fence_started_at=102), 110)):
            with self.subTest(now=now), self.assertRaises(ValueError):
                self.verify(data, signature, pins, now)

    def test_reject_incomplete_or_different_restore(self):
        self.doc["checks"].pop("complete_restore")
        with self.assertRaises(ValueError):
            self.verify(*self.sign())
        self.doc["checks"]["complete_restore"] = "PASS"
        self.doc["restored_from_sha256"] = "e" * 64
        with self.assertRaises(ValueError):
            self.verify(*self.sign())

    def test_reject_duplicate_fields_even_when_signed(self):
        data = b'{"schema":"prior",' + json.dumps(self.doc).encode()[1:]
        with self.assertRaises(ValueError):
            self.verify(*self.sign(data))

    def test_exact_fresh_operator_signed_refresh_report_only(self):
        pins = verifier.RefreshPins(
            "1" * 40, "2" * 40, "a" * 64, "b" * 64, "c" * 64, 10, 7, 1, 2, hashlib.sha256(self.key).hexdigest()
        )
        report = {
            "schema": "threaddock-protected-refresh-verified-v1",
            "snapshot_sha256": "c" * 64,
            "source_sha256": "e" * 64,
            "storage_generation": 7,
            "database_version": 1,
            "attachment_version": 2,
            "promoted": 0,
        }
        record = verifier.refresh_record(pins, report, 15)
        raw, sig = self.sign(json.dumps(record).encode())
        self.assertEqual(
            verifier.verify_refresh_receipt(raw, sig, self.key, pins, now=16), hashlib.sha256(raw).hexdigest()
        )
        for field in ("previous", "candidate", "nonce", "manifest_sha256", "schema"):
            bad, signature = self.sign(json.dumps({**record, field: "tampered"}).encode())
            with self.subTest(field=field), self.assertRaises(ValueError):
                verifier.verify_refresh_receipt(bad, signature, self.key, pins, now=16)
        with self.assertRaises(ValueError):
            verifier.verify_refresh_receipt(raw, sig, self.key, pins, now=3700)
        with self.assertRaises(ValueError):
            verifier.verify_refresh_receipt(raw, sig, self.key, replace(pins, operator_key_sha256="f" * 64), now=16)
        with self.assertRaises(ValueError):
            verifier.refresh_record(pins, {**report, "storage_generation": 8}, 15)

    def test_vault_refresh_requires_independent_checkpoint_even_with_valid_v1_signature(self):
        pins = verifier.RefreshPins(
            "1" * 40, "2" * 40, "a" * 64, "b" * 64, "c" * 64, 10, 7, 1, 2, hashlib.sha256(self.key).hexdigest()
        )
        report = {
            "schema": verifier.REFRESH_REPORT,
            "snapshot_sha256": pins.snapshot_sha256,
            "source_sha256": "e" * 64,
            "storage_generation": pins.storage_generation,
            "database_version": pins.database_version,
            "attachment_version": pins.attachment_version,
            "promoted": 0,
        }
        with self.assertRaises(ValueError):
            replace(pins, previous=verifier.ACCOUNT_VAULT_PREDECESSOR)
        legacy = verifier.refresh_record(pins, report, 15)
        vault = replace(pins, previous=verifier.ACCOUNT_VAULT_PREDECESSOR, vault_checkpoint_sha256="d" * 64)
        with self.assertRaises(ValueError):
            verifier.verify_refresh_receipt(*self.sign(json.dumps(legacy).encode()), self.key, vault, now=16)
        with self.assertRaises(ValueError):
            verifier.refresh_record(vault, report, 15)
        report.update(schema=verifier.VAULT_REFRESH_REPORT, vault_checkpoint_sha256=vault.vault_checkpoint_sha256)
        signed = verifier.refresh_record(vault, report, 15)
        raw, sig = self.sign(json.dumps(signed).encode())
        self.assertEqual(signed["schema"], verifier.VAULT_REFRESH_SCHEMA)
        self.assertEqual(
            verifier.verify_refresh_receipt(raw, sig, self.key, vault, now=16), hashlib.sha256(raw).hexdigest()
        )
        with self.assertRaises(ValueError):
            verifier.verify_refresh_receipt(
                raw, sig, self.key, replace(vault, vault_checkpoint_sha256="f" * 64), now=16
            )
