"""Recover authenticated scratch paths left by process death, never arbitrary files."""

import multiprocessing
import os
import tempfile
import unittest
from pathlib import Path

from archive.blobs import sync_directory
from archive.import_staging import import_stage, reconcile_stages, require_no_stages
from archive.private_vault_enrollment import VaultAccessDenied
from scripts.backup import _persistent_files


def _stage_child(root, key, lineage, vault, window, result):
    with import_stage(root, key, lineage, vault) as stage:
        objects = stage / "objects"
        objects.mkdir(mode=0o700)
        (stage / "pending.sqlite3").write_bytes(b"synthetic ciphertext index")
        part = objects / ("stage-" + "0" * 32 + ".part")
        part.write_bytes(b"synthetic ciphertext")
        canonical = objects / (vault + "-" + "1" * 32 + ".age")
        os.link(part, canonical)
        if window == "publish":
            part.unlink()
            destination = root / "private-vault" / "archive" / "objects" / canonical.name
            os.link(canonical, destination)
            sync_directory(destination.parent)
        sync_directory(objects)
        sync_directory(stage)
        result.send(str(stage))
        result.close()
        multiprocessing.Event().wait()


def crash_stage(root, key, lineage, vault, window):
    ctx = multiprocessing.get_context("fork")
    read, write = ctx.Pipe(duplex=False)
    process = ctx.Process(target=_stage_child, args=(root, key, lineage, vault, window, write))
    process.start()
    write.close()
    try:
        if not read.poll(10):
            raise AssertionError("Synthetic stage was not installed")
        stage = Path(read.recv())
    finally:
        read.close()
        if process.is_alive():
            process.kill()
        process.join(10)
        if process.is_alive():
            raise AssertionError("Synthetic process did not stop")
    return stage


@unittest.skipUnless(os.name == "posix", "Synthetic process death uses POSIX hard links")
class StageRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temp).resolve()
        self.key = b"k" * 32
        self.lineage, self.vault = "a" * 32, "b" * 32
        self.live = self.root / "private-vault" / "archive" / "objects"
        self.live.mkdir(mode=0o700, parents=True)

    def test_both_interrupted_link_windows(self):
        for window in ("part", "publish"):
            with self.subTest(window=window):
                stage = crash_stage(self.root, self.key, self.lineage, self.vault, window)
                self.assertTrue(stage.is_dir())
                with self.assertRaises(VaultAccessDenied):
                    require_no_stages(self.root)
                with self.assertRaisesRegex(ValueError, "pending history transfer"):
                    list(_persistent_files(self.root, False))
                reconcile_stages(self.root, self.key, self.lineage)
                self.assertFalse(stage.exists())
                require_no_stages(self.root)
        (destination,) = self.live.iterdir()
        self.assertEqual(destination.read_bytes(), b"synthetic ciphertext")
        self.assertEqual(destination.stat().st_nlink, 1)

    def test_unrelated_or_untrusted_stage_and_links_are_never_removed(self):
        owned = crash_stage(self.root, self.key, self.lineage, self.vault, "part")
        untrusted = self.root / ".td-vault-import-foreign"
        untrusted.mkdir(mode=0o700)
        (untrusted / "KEEP").write_text("unrelated synthetic data")
        with self.assertRaises(VaultAccessDenied):
            reconcile_stages(self.root, self.key, self.lineage)
        self.assertTrue(owned.exists())
        self.assertEqual((untrusted / "KEEP").read_text(), "unrelated synthetic data")
        (untrusted / "KEEP").unlink()
        untrusted.rmdir()
        unrelated = self.root / "other-file"
        unrelated.write_bytes(b"outside")
        for entry in (owned / "objects").iterdir():
            entry.unlink()
        os.link(unrelated, owned / "objects" / ("stage-" + "3" * 32 + ".part"))
        with self.assertRaises(VaultAccessDenied):
            reconcile_stages(self.root, self.key, self.lineage)
        self.assertEqual(unrelated.read_bytes(), b"outside")
        self.assertTrue(owned.exists())
