import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts import operator_storage, sign_refresh_receipt
from scripts.verify_maintenance_receipt import VAULT_REFRESH_REPORT, RefreshPins, verify_refresh_receipt


class LinuxOperatorStorageTest(unittest.TestCase):
    def test_btrfs_requires_single_direct_luks2_device(self):
        mounts = {"filesystems": [{"source": "/dev/mapper/home[/@home]", "fstype": "btrfs"}]}
        with (
            patch.object(operator_storage.subprocess, "run", return_value=SimpleNamespace(stdout=json.dumps(mounts))),
            patch.object(operator_storage, "_luks2_device", return_value=True) as luk,
            patch.object(operator_storage, "_single_btrfs_device", return_value=False) as single,
        ):
            with self.assertRaisesRegex(ValueError, "direct LUKS2"):
                operator_storage._require_luks2_mount(Path("/home/fixture"))
            luk.assert_called_once_with(Path("/dev/mapper/home"))
            single.return_value = True
            operator_storage._require_luks2_mount(Path("/home/fixture"))

    def test_unencrypted_swap_partition_rejected(self):
        swaps = "Filename Type Size Used Priority\n/dev/sda2 partition 2048000 0 -2\n"
        with (
            patch.object(operator_storage.Path, "read_text", return_value=swaps),
            patch.object(operator_storage.Path, "stat", return_value=SimpleNamespace(st_rdev=0)),
            patch.object(operator_storage, "_sys_device") as device,
            patch.object(operator_storage, "_luks2_device", return_value=False),
            self.assertRaisesRegex(ValueError, "Unencrypted operator swap"),
        ):
            device.return_value.resolve.return_value = Path("/sys/devices/mock/sda2")
            operator_storage._check_swap()

    def test_empty_swap_and_zram_without_writeback_are_accepted(self):
        header = "Filename Type Size Used Priority\n"
        with patch.object(operator_storage.Path, "read_text", return_value=header):
            operator_storage._check_swap()
        swaps = header + "/dev/zram0 partition 2048000 0 100\n"
        with (
            patch.object(operator_storage.Path, "read_text", side_effect=[swaps, "none\n"]),
            patch.object(operator_storage.Path, "stat", return_value=SimpleNamespace(st_rdev=0)),
            patch.object(operator_storage.Path, "exists", return_value=True),
            patch.object(operator_storage, "_sys_device") as device,
        ):
            device.return_value.resolve.return_value = Path("/sys/devices/virtual/block/zram0")
            operator_storage._check_swap()

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("openssl"), "Needs Linux and OpenSSL")
    def test_linux_signer_creates_a_verifiable_checked_vault_receipt(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            pem, report, destination = root / "operator.pem", root / "report.json", root / "receipt"
            subprocess.run(
                ["openssl", "genpkey", "-algorithm", "Ed25519", "-out", str(pem)], check=True, capture_output=True
            )
            pem.chmod(0o600)
            der = subprocess.run(
                ["openssl", "pkey", "-in", str(pem), "-pubout", "-outform", "DER"], check=True, capture_output=True
            ).stdout
            pins = RefreshPins(
                "a7d3c3d5a927b0ce462b6be5e25c1f72b6d03d5d",
                "a" * 40,
                "b" * 64,
                "c" * 64,
                "d" * 64,
                int(time.time()) - 1,
                1,
                1,
                1,
                hashlib.sha256(der).hexdigest(),
                "e" * 64,
            )
            report.write_text(
                json.dumps(
                    {
                        "schema": VAULT_REFRESH_REPORT,
                        "snapshot_sha256": pins.snapshot_sha256,
                        "source_sha256": "f" * 64,
                        "vault_checkpoint_sha256": pins.vault_checkpoint_sha256,
                        "storage_generation": pins.storage_generation,
                        "database_version": pins.database_version,
                        "attachment_version": pins.attachment_version,
                        "promoted": 0,
                    }
                )
            )
            report.chmod(0o600)
            args = ["sign_refresh_receipt", "--verified-offline"]
            for key, value in (("report", report), ("signer", pem), ("destination", destination), *vars(pins).items()):
                args.extend(["--" + key.replace("_", "-"), str(value)])
            with (
                patch("sys.argv", args),
                patch.object(operator_storage.Path, "home", return_value=root),
                patch.object(operator_storage.sys, "platform", "linux"),
                patch.object(operator_storage, "_require_luks2_mount") as luks,
                patch.object(operator_storage, "_check_swap") as swap,
            ):
                sign_refresh_receipt.main()
                luks.assert_called_once_with(root)
                swap.assert_called_once_with()
            self.assertEqual(destination.stat().st_mode & 0o777, 0o700)
            files = [destination / name for name in ("receipt.json", "receipt.sig", "operator.der")]
            self.assertTrue(all(path.stat().st_mode & 0o777 == 0o600 for path in files))
            self.assertEqual(set(destination.iterdir()), set(files))
            self.assertTrue(verify_refresh_receipt(*(path.read_bytes() for path in files), pins, now=int(time.time())))
