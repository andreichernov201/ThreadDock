"""Upgrade, cursor seek and owner-specific cache lifetime on synthetic Vaults."""

import sqlite3
import unittest
from uuid import UUID

from archive.import_order import backfill_import_order, source_identity, source_key
from archive.private_vault_enrollment import VaultAccessDenied
from prototypes.private_vault.backup import _require_prototype
from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA, LEGACY_SCHEMA
from prototypes.private_vault.timeline_index import account_revision, upgrade_order


def opaque(value):
    return UUID(int=value, version=4).hex


class PageOrderTests(unittest.TestCase):
    def database(self, schema=EXPERIMENT_SCHEMA):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript(schema)
        db.execute("PRAGMA foreign_keys=ON")
        for owner in (1, 2):
            db.execute("INSERT INTO private_vaults(owner_id,vault_id) VALUES(?,?)", (owner, opaque(owner)))
        db.commit()
        return db

    @staticmethod
    def record(db, vault, name, expiry=None):
        db.execute(
            "INSERT INTO private_vault_records_v2 VALUES(?,?,1,1,'test',?,x'78',?)",
            (opaque(vault), name, expiry, bytes(32)),
        )

    def test_exact_v1_upgrades_without_changing_originals(self):
        db = self.database(LEGACY_SCHEMA)
        vault, record = opaque(1), "a" * 32
        self.record(db, 1, record)
        db.execute(
            "INSERT INTO private_vault_live_history VALUES (?,?,?,20,21,88,'edit',2,1,1,82)", (vault, record, "b" * 32)
        )
        db.commit()
        _require_prototype(db)
        upgrade_order(db)
        _require_prototype(db)
        upgrade_order(db)
        self.assertEqual(
            db.execute("SELECT event_key,sequence_key,visible,proof FROM private_vault_page_order").fetchone(),
            (-21, -2, 1, None),
        )
        self.assertEqual(db.execute("SELECT ciphertext FROM private_vault_records_v2").fetchone(), (b"x",))
        self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        db.execute("CREATE TABLE unrelated(a)")
        with self.assertRaises(ValueError):
            upgrade_order(db)

    def test_old_import_uses_only_existing_owner_scoped_source(self):
        db = self.database()
        core = sqlite3.connect(":memory:")
        self.addCleanup(core.close)
        core.executescript("""
          CREATE TABLE archive_versions(id INTEGER PRIMARY KEY, message_id INTEGER, owner_id INTEGER, changed_at REAL);
          CREATE TABLE archive_events(id INTEGER PRIMARY KEY, owner_id INTEGER, version_id INTEGER,
            message_id INTEGER, kind TEXT, occurred_at REAL);
          INSERT INTO archive_versions VALUES(1,10,1,140),(2,10,1,300),(3,20,2,900);
          INSERT INTO archive_events VALUES(5,1,NULL,10,'deleted',700),(6,2,NULL,20,'deleted',999);
        """)
        key = b"x" * 32
        vault = opaque(1)
        db.execute("INSERT INTO private_vault_imports VALUES(?,?,?)", (vault, bytes(32), bytes(32)))
        ids = [source_identity(source_key(key, vault), "record", i) for i in (1, 2, 3)]
        for id_ in ids:
            self.record(db, 1, id_)
        backfill_import_order(core, db, key)
        actual = db.execute("""SELECT record_id,event_key,sequence_key FROM private_vault_page_order
          ORDER BY event_key,sequence_key,record_id""").fetchall()
        self.assertEqual(actual, [(ids[1], -700, -5), (ids[0], -140, -1), (ids[2], 0, 0)])
        self.assertFalse(account_revision(db, 1, False, 500)["timeline_order_complete"])

    def test_revisions_expiration_and_repeated_mode_switches(self):
        db = self.database()

        def token(o, mode=False, now=100):
            return account_revision(db, o, mode, now)

        a, b = token(1), token(2)
        with db:
            self.record(db, 1, "r", 110)
        self.assertEqual(b, token(2))
        self.assertNotEqual(a["timeline_revision"], token(1)["timeline_revision"])
        self.assertEqual(a["timeline_erasure_revision"], token(1)["timeline_erasure_revision"])
        self.assertEqual(token(1)["timeline_valid_until"], 110)
        self.assertNotEqual(token(1)["timeline_erasure_revision"], token(1, now=110)["timeline_erasure_revision"])
        rev = token(1)
        for i in range(10):
            ordinary = token(1, mode=str(i))
            self.assertTrue(ordinary["ordinary"])
            self.assertNotEqual(ordinary["timeline_revision"], rev["timeline_revision"])
            self.assertEqual(token(1), rev)
        with db:
            db.execute("DELETE FROM private_vault_records_v2 WHERE record_id='r'")
        self.assertNotEqual(token(1)["timeline_erasure_revision"], rev["timeline_erasure_revision"])
        self.assertEqual(token(2), b)

    def test_keyset_index_cost_is_bounded_at_50000_records(self):
        from types import SimpleNamespace

        from archive.private_vault import HPKE_MAGIC, HPKE_OVERHEAD
        from prototypes.private_vault.timeline_store import SQLiteCiphertextHistory

        db = self.database()
        db.row_factory = sqlite3.Row
        v = opaque(1)
        fingerprint = "0" * 64
        sample = HPKE_MAGIC.ljust(HPKE_OVERHEAD + 1, b"x")
        db.executemany(
            "INSERT INTO private_vault_records_v2 VALUES(?,?,1,1,?,NULL,?,?)",
            ((v, opaque(i), fingerprint, sample, bytes(32)) for i in range(50000)),
        )
        db.executemany(
            "UPDATE private_vault_page_order SET event_key=?,sequence_key=? WHERE vault_id=? AND record_id=?",
            ((-i // 3, -i, v, opaque(i)) for i in range(50000)),
        )
        db.commit()
        reader = SQLiteCiphertextHistory(db, author_key=bytes(32))
        scope = SimpleNamespace(vault_id=v, key_epoch=1, owner_id=1, fingerprint=fingerprint)
        fence = SimpleNamespace(require_row=lambda *a: None)

        def read(after):
            instructions = 0

            def step():
                nonlocal instructions
                instructions += 100
                return 0

            db.set_progress_handler(step, 100)
            try:
                rows = list(reader._records(scope, after=after, limit=32, now=4000, erasure_scope=fence))
            finally:
                db.set_progress_handler(None, 0)
            self.assertLess(instructions, 10000)
            return [r.ref.record_id for r in rows[:32]]

        page = read("")
        self.assertEqual(page, [opaque(n) for n in range(49999, 49967, -1)])
        self.assertEqual(read(page[-1]), [opaque(n) for n in range(49967, 49935, -1)])
        self.assertEqual(read(opaque(50))[0], opaque(49))
        with self.assertRaises(VaultAccessDenied):
            read("f" * 32)
