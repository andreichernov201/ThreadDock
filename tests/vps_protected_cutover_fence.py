import os
import stat
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from scripts import protected_cutover_fence as cutover

PINS = cutover.CutoverPins("a" * 40, "legacy-data", "protected-data", "b" * 64)
OTHER = cutover.CutoverPins("a" * 40, "legacy-data", "other-data", "b" * 64)


@unittest.skipUnless(os.name == "posix", "Host cutover requires Unix flock and fsync")
class FenceTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        (self.base / "shared").mkdir()
        self.marker = self.base / "shared" / cutover.MARKER

    def test_abort_requires_pins_and_proof_before_candidate_writes(self):
        with cutover.locked_cutover(self.base) as fence:
            fence.begin(replace(PINS, backup_sha256=None))
            fence.bind_backup(PINS)
            with self.assertRaises(cutover.FenceRefused):
                fence.abort_before_writes(OTHER, lambda _: True)
            with self.assertRaises(cutover.FenceRefused):
                fence.abort_before_writes(PINS, lambda _: False)
            self.assertTrue(self.marker.is_file())
            fence.abort_before_writes(PINS, lambda p: p == PINS)
            self.assertFalse(self.marker.exists())

    def test_preparing_survives_reopen_but_cannot_admit_a_writer(self):
        pending = replace(PINS, backup_sha256=None)
        with cutover.locked_cutover(self.base) as fence:
            fence.begin(pending)
        with cutover.locked_cutover(self.base) as fence:
            self.assertTrue(fence.awaiting_snapshot(pending))
            with self.assertRaises(cutover.FenceRefused):
                fence.allow_candidate_writes(PINS, lambda _: self.fail("not eligible"))
            with self.assertRaises(cutover.FenceRefused):
                fence.bind_backup(OTHER)
            fence.bind_backup(PINS)
            self.assertFalse(fence.awaiting_snapshot(pending))

    def test_barrier_remains_across_reopens_and_denies_abort(self):
        with cutover.locked_cutover(self.base) as fence:
            fence.begin(replace(PINS, backup_sha256=None))
            fence.bind_backup(PINS)
            fence.allow_candidate_writes(PINS, lambda _: True)
        with (
            cutover.locked_cutover(self.base) as fence,
            self.assertRaises(cutover.FenceRefused),
        ):
            fence.abort_before_writes(PINS, lambda _: True)
        self.assertIn(cutover.WRITES_ALLOWED, self.marker.read_text())

    def test_common_lock_excludes_other_transactions(self):
        with (
            cutover.locked_cutover(self.base) as fence,
            self.assertRaises(BlockingIOError),
            cutover.locked_cutover(self.base),
        ):
            self.fail("Lock admitted a concurrent cutover")
        with self.assertRaises(cutover.FenceRefused):
            fence.begin(replace(PINS, backup_sha256=None))
            fence.bind_backup(PINS)

    def test_fsync_failure_after_barrier_rename_keeps_fence(self):
        with cutover.locked_cutover(self.base) as fence:
            fence.begin(replace(PINS, backup_sha256=None))
            fence.bind_backup(PINS)
            real_fsync = os.fsync

            def drop_directory_sync(fd):
                if stat.S_ISDIR(os.fstat(fd).st_mode):
                    raise OSError("injected directory fsync failure")
                real_fsync(fd)

            with patch.object(cutover.os, "fsync", side_effect=drop_directory_sync), self.assertRaises(OSError):
                fence.allow_candidate_writes(PINS, lambda _: True)
            with self.assertRaises(cutover.FenceRefused):
                fence.abort_before_writes(PINS, lambda _: True)
            self.assertTrue(self.marker.exists())

    def test_malformed_record_is_not_cleared(self):
        self.marker.write_text("{}")
        with (
            cutover.locked_cutover(self.base) as fence,
            self.assertRaises(cutover.FenceRefused),
        ):
            fence.abort_before_writes(PINS, lambda _: True)
        self.assertTrue(self.marker.exists())


if __name__ == "__main__":
    unittest.main()
