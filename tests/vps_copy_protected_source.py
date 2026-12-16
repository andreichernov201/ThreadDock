"""Private tmpfs source copy verification with fake containers and synthetic evidence."""

import ast
import stat
import sys
import tempfile
import unittest
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts import backup
from scripts import copy_protected_source as copy
from scripts.protected_cutover_fence import CutoverPins
from scripts.protected_first_start import OffsiteProof
from scripts.verify_maintenance_receipt import ReceiptPins

BASE = Path("/opt/synthetic")
MOUNT = Path("/run/synthetic-scratch")
CUTOVER = CutoverPins("a" * 40, "threaddock_threaddock-data", "threaddock-protected-generation1", "b" * 64)
PINS = ReceiptPins(CUTOVER.commit, "c" * 64, CUTOVER.backup_sha256, "d" * 64, "e" * 64, 1, source_sha256="f" * 64)
PROOF = OffsiteProof(b"synthetic-receipt", b"fixture-signature", b"fixture-public", PINS)
IMAGE = "sha256:" + "1" * 64


class CopyTests(unittest.TestCase):
    def setUp(self):
        self.order = []
        self.after = PINS.source_sha256
        self.fenced = True
        self.copy = self.enterContext(patch.object(copy, "_container", side_effect=self.container))
        self.start = self.enterContext(patch.object(copy, "locked_cutover", side_effect=self.locked))
        self.receipt = self.enterContext(
            patch.object(copy, "verify_maintenance_receipt", side_effect=self.receipt_check)
        )
        self.writer = self.enterContext(patch.object(copy, "verify_cutover_readiness", side_effect=self.writer_check))
        self.scratch = self.enterContext(patch.object(copy, "_scratch_identity", return_value=("1", 2, 3)))
        self.enterContext(patch.object(copy, "verify_backup_image", return_value=IMAGE))

    @contextmanager
    def locked(self, base):
        self.assertEqual(base, BASE)
        self.order.append("lock")
        yield SimpleNamespace(awaiting_first_writer=lambda pins: self.fenced and pins == CUTOVER)
        self.order.append("unlock")

    def receipt_check(self, receipt, signature, public, pins, **_):
        self.order.append("verify-signed-copy")
        self.assertEqual(
            (receipt, signature, public, pins), (PROOF.receipt, PROOF.signature, PROOF.public_key_der, PINS)
        )

    def writer_check(self, **pins):
        self.order.append("confirm-stopped")
        self.assertFalse(pins["candidate_created"])
        self.assertEqual(
            (pins["source_volume"], pins["candidate_volume"]), (CUTOVER.source_volume, CUTOVER.candidate_volume)
        )

    def container(self, image, mounts, program, *args, **kwargs):
        self.assertEqual(image, IMAGE)
        self.assertFalse(kwargs.get("provision", False))
        ast.parse(program)
        if program == copy.COPY:
            self.order.append("copy-to-private-ram")
            self.assertEqual(
                mounts,
                [
                    f"type=volume,source={CUTOVER.source_volume},target=/legacy-stopped,readonly,volume-nocopy",
                    f"type=bind,source={MOUNT},target=/migration-scratch,bind-recursive=disabled",
                ],
            )
            return {"files": 101}
        self.order.append("inspect-readonly-source-copy")
        self.assertEqual(program, copy.INSPECT)
        self.assertEqual(mounts, [f"type=bind,source={MOUNT},target=/migration-copy,readonly,bind-recursive=disabled"])
        return {"source_sha256": self.after}

    def run_copy(self, proof=PROOF):
        return copy.copy_migration_source(
            BASE,
            CUTOVER,
            proof,
            old_container_id="2" * 64,
            old_image_id="sha256:" + "3" * 64,
            scratch=MOUNT,
            verified_backup_image="verified-ref",
        )

    def test_copies_only_after_fence_signature_and_writer_checks_then_inspects_readonly(self):
        result = self.run_copy()
        self.assertEqual(result.directory, MOUNT)
        self.assertEqual((result.snapshot_sha256, result.source_sha256), (CUTOVER.backup_sha256, PINS.source_sha256))
        self.assertEqual(
            self.order,
            [
                "lock",
                "verify-signed-copy",
                "confirm-stopped",
                "copy-to-private-ram",
                "inspect-readonly-source-copy",
                "unlock",
            ],
        )
        self.assertEqual(self.scratch.call_count, 3)
        self.assertFalse(self.scratch.call_args.kwargs["preflight"])

    def test_wrong_fence_or_offsite_signature_creates_no_plaintext_copy(self):
        self.fenced = False
        with self.assertRaisesRegex(ValueError, "durable fence"):
            self.run_copy()
        self.receipt.assert_not_called()
        self.fenced = True
        self.receipt.side_effect = ValueError("invalid signature")
        with self.assertRaisesRegex(ValueError, "invalid signature"):
            self.run_copy()
        self.copy.assert_not_called()

    def test_source_mismatch_quarantines_even_after_successful_copy(self):
        self.after = "0" * 64
        with self.assertRaisesRegex(ValueError, "quarantine"):
            self.run_copy()
        self.assertEqual(self.copy.call_count, 2)

    def test_offsite_snapshot_scope_must_match_before_lock(self):
        with self.assertRaisesRegex(ValueError, "fenced snapshot"):
            self.run_copy(replace(PROOF, pins=replace(PINS, snapshot_sha256="0" * 64)))
        self.start.assert_not_called()


@unittest.skipUnless(sys.platform == "linux", "Exercise Linux VPS host APIs")
class ScratchPolicyTests(unittest.TestCase):
    def preflight(self, mount, mem, size_mib=512):
        fixture = {
            "/proc/self/mountinfo": mount,
            "/proc/meminfo": f"MemAvailable: {mem} kB\n",
        }
        with (
            patch.object(Path, "resolve", autospec=True, side_effect=lambda path, **_: path),
            patch.object(
                Path,
                "lstat",
                return_value=SimpleNamespace(
                    st_mode=stat.S_IFDIR | 0o700, st_uid=10001, st_gid=10001, st_dev=2, st_ino=3
                ),
            ),
            patch.object(Path, "read_text", autospec=True, side_effect=lambda path, **_: fixture[str(path)]),
            patch.object(
                copy.os,
                "statvfs",
                return_value=SimpleNamespace(f_blocks=size_mib * 256, f_frsize=4096, f_bavail=size_mib * 256),
            ),
        ):
            return copy._scratch_identity(MOUNT, copy.MAX_SCRATCH, copy.RESERVE)

    def test_existing_destination_rejects_before_backup_image_probe(self):
        names = f"old-volume\n{CUTOVER.candidate_volume}\n".encode("ascii")
        with (
            patch.object(copy, "_scratch_identity"),
            patch.object(copy, "_docker", return_value=names),
            patch.object(copy, "verify_backup_image") as verify,
            patch.object(copy, "_container") as container,
            self.assertRaisesRegex(ValueError, "destination volume already exists"),
        ):
            copy.preflight_empty_scratch(MOUNT, IMAGE, CUTOVER.candidate_volume)
        verify.assert_not_called()
        container.assert_not_called()

    def test_live_probe_charges_wal_and_archive_cache_without_opening_sqlite(self):
        with tempfile.TemporaryDirectory() as work:
            source = Path(work)
            cache = source / "archive" / "cache" / "1"
            cache.mkdir(parents=True)
            for path, mib in ((source / backup.DATABASE, 40), (cache / ("1" * 32), 400)):
                with path.open("xb") as stream:
                    stream.truncate(mib * copy.MIB)
            with patch.object(backup.sqlite3, "connect", side_effect=AssertionError):
                small = backup.estimate_stream_bytes(source)
                with (source / (backup.DATABASE + "-wal")).open("xb") as stream:
                    stream.truncate(70 * copy.MIB)
                large = backup.estimate_stream_bytes(source)
        self.assertGreaterEqual(large, 510 * copy.MIB)
        with (
            patch.object(copy, "_scratch_identity"),
            patch.object(copy, "_docker", return_value=b"local\n"),
            patch.object(copy, "verify_backup_image", return_value=IMAGE),
            patch.object(copy, "_container") as container,
        ):
            for size, estimate, fits in ((512, small, True), (512, large, False), (640, large, True)):
                container.return_value = {"estimate": estimate, "free": size * copy.MIB}
                if fits:
                    copy.preflight_empty_scratch(MOUNT, IMAGE, CUTOVER.candidate_volume)
                else:
                    with self.assertRaisesRegex(ValueError, "live source"):
                        copy.preflight_empty_scratch(MOUNT, IMAGE, CUTOVER.candidate_volume)
            image, mounts, code = container.call_args.args
            self.assertEqual(image, IMAGE)
            self.assertEqual(
                mounts,
                [
                    f"type=bind,source={MOUNT},target=/migration-scratch,readonly,bind-recursive=disabled",
                    f"type=volume,source={CUTOVER.source_volume},target=/legacy-live,readonly,volume-nocopy",
                ],
            )
            ast.parse(code)
            self.assertIn("estimate_stream_bytes(source)", code)
            self.assertNotIn("sqlite3.connect", code)

    def test_larger_scratch_requires_current_host_margin_and_has_a_hard_ceiling(self):
        mount = f"1 0 0:1 / {MOUNT} rw,nosuid,nodev,noexec - tmpfs tmpfs rw,size=640M,noswap\n"
        self.assertEqual(self.preflight(mount, 896 * 1024, 640), ("1", 2, 3))
        with self.assertRaisesRegex(ValueError, "present host RAM"):
            self.preflight(mount, 896 * 1024 - 1, 640)
        with self.assertRaisesRegex(ValueError, "non-swappable"):
            self.preflight(mount.replace("640M", "769M"), 2048 * 1024, 769)

    def test_exact_bounded_noswap_tmpfs_with_current_ram_required(self):
        mount = f"1 0 0:1 / {MOUNT} rw,nosuid,nodev,noexec - tmpfs tmpfs rw,size=512M,noswap\n"
        self.assertEqual(self.preflight(mount, 1024**2), ("1", 2, 3))
        with self.assertRaisesRegex(ValueError, "mountpoint"):
            self.preflight(mount.replace(str(MOUNT), "/run"), 1024**2)
        with self.assertRaisesRegex(ValueError, "non-swappable"):
            self.preflight(mount.replace(",noswap", ""), 1024**2)
        with self.assertRaisesRegex(ValueError, "present host RAM"):
            self.preflight(mount, 64 * 1024)
