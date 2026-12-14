import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import maintenance_transfer as transfer
from scripts.begin_protected_release import POLICY_SCHEMA, SESSION_SCHEMA, Policy, Session


@unittest.skipUnless(os.name == "posix", "Host transfer uses Unix file ownership and flock")
class MaintenanceTransferTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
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
        self.session = Session(SESSION_SCHEMA, self.policy, "1" * 64, 1, "2" * 64, 2)
        self.directory = self.base / "shared" / "protected" / self.policy.commit
        self.directory.mkdir(mode=0o700, parents=True)
        self.mac = self.base / "mac"
        self.mac.mkdir(mode=0o700)
        for name, value in {
            "receipt.json": b'{"source_sha256":"' + b"3" * 64 + b'"}',
            "receipt.sig": b"public synthetic signature",
            "operator.der": b"synthetic public key",
        }.items():
            (self.mac / name).write_bytes(value)
            (self.mac / name).chmod(0o600)
        self.enterContext(patch.object(transfer, "load_session", return_value=self.session))

    def test_import_publishes_only_verified_receipt_and_does_not_replace(self):
        packet = transfer.pack_receipt(self.mac).encode()
        with patch.object(transfer, "verify_maintenance_receipt") as verify:
            transfer.import_receipt(self.base, self.policy.commit, packet)
            with self.assertRaises(FileExistsError):
                transfer.import_receipt(self.base, self.policy.commit, packet)
        pins = verify.call_args.args[3]
        self.assertEqual(pins.operator_key_sha256, self.policy.operator_key_sha256)
        self.assertEqual(pins.source_sha256, "3" * 64)
        self.assertEqual({file.name for file in (self.directory / "offsite-receipt").iterdir()}, set(transfer.FILES))

    def test_unverified_or_oversized_receipt_never_publishes(self):
        with patch.object(transfer, "verify_maintenance_receipt", side_effect=ValueError("invalid signature")):
            with self.assertRaises(ValueError):
                transfer.import_receipt(self.base, self.policy.commit, transfer.pack_receipt(self.mac).encode())
        with self.assertRaises(ValueError):
            transfer.import_receipt(self.base, self.policy.commit, b"x" * 16001)
        self.assertFalse((self.directory / "offsite-receipt").exists())
