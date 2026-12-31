import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from prototypes.private_vault.backup import DATABASE
from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA
from scripts.check_vault_integrity import inspect


class VaultIntegrityDiagnosticTests(unittest.TestCase):
    def test_inventory_and_hashes_are_read_only(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            objects = root / "objects"
            objects.mkdir()
            dbpath = root / DATABASE
            vault, parent, attachment = (bit * 12 + "40008000" + bit * 12 for bit in "123")
            contents = b"synthetic sealed bytes"
            digest = hashlib.sha256(contents).hexdigest()
            with closing(sqlite3.connect(dbpath)) as db:
                db.executescript(EXPERIMENT_SCHEMA)
                with db:
                    db.execute("INSERT INTO private_vaults(owner_id,vault_id) VALUES(?,?)", (1, vault))
                    db.execute(
                        "INSERT INTO private_vault_records_v2 VALUES(?,?,?,?,?,?,?,?)",
                        (vault, parent, 1, 0, "fingerprint", None, b"sealed", None),
                    )
                    db.execute(
                        "INSERT INTO private_vault_attachments VALUES(?,?,?,?,?,?,?,?,?)",
                        (vault, attachment, parent, 1, 0, "fingerprint", None, len(contents), digest),
                    )
                    db.execute(
                        "INSERT INTO private_vault_live_history VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (vault, parent, "4" * 32, 1, 2, 100, "edit", 1, 1, 2, 6 + len(contents)),
                    )
            file = objects / f"{vault}-{attachment}.age"
            file.write_bytes(contents)
            before = dbpath.read_bytes()
            report = inspect(root, hashes=True)
            self.assertTrue(report["healthy"], report)
            self.assertEqual(report["object_ok"], 1)
            self.assertEqual(report["retained_events"], 1)
            self.assertTrue(report["timeline_index_ok"])
            self.assertEqual(report["thumbnails"], 0)
            self.assertEqual(dbpath.read_bytes(), before)
            file.write_bytes(b"!" + contents[1:])
            self.assertEqual(inspect(root, hashes=True)["object_invalid"], 1)
            self.assertTrue(file.exists())
            file.unlink()
            self.assertEqual(inspect(root)["object_missing"], 1)
            orphan = objects / f"{vault}-{'5' * 32}.age"
            orphan.write_bytes(contents)
            stage = objects / f"stage-{'6' * 32}.part"
            stage.write_bytes(contents)
            report = inspect(root)
            self.assertEqual((report["unindexed_files"], report["staged_files"]), (1, 1))
            self.assertFalse(report["healthy"])
            self.assertTrue(orphan.exists() and stage.exists())
            self.assertEqual(dbpath.read_bytes(), before)
