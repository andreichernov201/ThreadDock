"""One real SQLite witness connection for an entire stopped-fixture read."""

import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from prototypes.private_vault.attachment_store import CiphertextFiles
from prototypes.private_vault.erasure_authority import (
    WITNESS_FILE,
    ErasureAuthorityError,
    ErasureIntent,
    SQLiteErasureWitness,
    _witness_identity,
)
from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA, SQLiteVaultStore

NOW = 2_000_000_000
AUTHOR_KEY = b"A" * 32


class ErasureReadGuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        source, witness = self.root / "archive", self.root / "witness"
        for directory in (source, witness):
            directory.mkdir(mode=0o700)
        self.source = sqlite3.connect(source / "sealed.sqlite3")
        self.addCleanup(self.source.close)
        self.source.execute("PRAGMA journal_mode=WAL")
        self.source.executescript(EXPERIMENT_SCHEMA)
        SQLiteVaultStore(self.source, author_key=AUTHOR_KEY).initialize_author_policy()
        self.objects = CiphertextFiles(source / "objects")
        self.witness = SQLiteErasureWitness(witness, source, lineage=uuid4().hex, authority_key=b"W" * 32)
        self.witness.bootstrap_stopped(self.source, author_key=AUTHOR_KEY)
        self.database = witness / WITNESS_FILE

    def current(self):
        with self.witness.fence() as head:
            return head.checkpoint

    def signed(self, after=0):
        return self.witness.sign(ErasureIntent(uuid4().hex, after, "expiry-through", NOW + after))

    def apply(self, after=0):
        return self.witness.apply_stopped(
            self.signed(after),
            self.source,
            self.objects,
            author_key=AUTHOR_KEY,
            now=NOW + after,
        ).checkpoint

    def test_authenticates_the_full_chain_once_then_checks_marker_in_short_snapshots(self):
        checkpoint = self.apply()
        with (
            patch.object(self.witness, "_load", wraps=self.witness._load) as authenticate,
            self.witness.read_guard(expected=checkpoint) as guard,
        ):
            self.assertEqual(guard.head.checkpoint, checkpoint)
            for _ in range(24):
                with guard.fence() as head:
                    self.assertIs(head, guard.head)
                    head.require_marker(self.source)
            self.assertEqual(authenticate.call_count, 1)
        with self.assertRaisesRegex(ErasureAuthorityError, "no longer active"), guard.fence():
            self.fail("A closed guard must not resume")

    def test_new_pending_intent_interrupts_existing_read_and_blocks_new_reads(self):
        checkpoint = self.current()
        with self.witness.read_guard(expected=checkpoint) as guard:
            with guard.fence() as head:
                head.require_marker(self.source)
            # The connection stays open, not the database transaction.
            self.assertIsNone(self.witness.enqueue(self.signed()))
            with self.assertRaisesRegex(ErasureAuthorityError, "changed"), guard.fence():
                self.fail("A pending erasure must stop the read")
            with self.assertRaisesRegex(ErasureAuthorityError, "no longer active"), guard.fence():
                self.fail("An invalidated guard must not resume")
            with self.assertRaisesRegex(ErasureAuthorityError, "pinned latest head"):
                with self.witness.read_guard(expected=checkpoint):
                    self.fail("Pending witness must not start a new read")

    def test_sqlite_same_inode_corruption_with_unchanged_tail_and_masked_stat_is_detected(self):
        checkpoint = self.apply()
        identity = _witness_identity(self.database)
        inode = self.database.stat().st_ino
        with self.witness.read_guard(expected=checkpoint) as guard:
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute("UPDATE events SET mac=zeroblob(32) WHERE number=0")
            self.assertEqual(self.database.stat().st_ino, inode)
            with (
                patch("prototypes.private_vault.erasure_authority._witness_identity", return_value=identity),
                self.assertRaisesRegex(ErasureAuthorityError, "changed"),
                guard.fence(),
            ):
                self.fail("An earlier event changed on the same connection's data_version")
        with self.assertRaisesRegex(ErasureAuthorityError, "complete chain"):
            with self.witness.read_guard(expected=checkpoint):
                self.fail("A corrupt full chain must always fail")

    def test_same_file_valid_signed_prefix_cannot_continue_or_reopen(self):
        checkpoint = self.apply()
        with self.witness.read_guard(expected=checkpoint) as guard:
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute("DELETE FROM events WHERE number>0")
            with self.assertRaisesRegex(ErasureAuthorityError, "changed"), guard.fence():
                self.fail("A valid older journal prefix cannot continue this read")
        with self.assertRaisesRegex(ErasureAuthorityError, "pinned latest head"):
            with self.witness.read_guard(expected=checkpoint):
                self.fail("A valid older journal prefix cannot match the latest known receipt")

    @unittest.skipUnless(os.name == "posix", "POSIX path replacement and ctime fixture")
    def test_same_chain_atomic_file_replacement_invalidates_open_guard(self):
        checkpoint = self.apply()
        replacement = self.root / "replacement.sqlite3"
        shutil.copy2(self.database, replacement)
        with self.witness.read_guard(expected=checkpoint) as guard:
            replacement.replace(self.database)
            with self.assertRaises(ErasureAuthorityError), guard.fence():
                self.fail("An open connection to the old inode does not vouch for a replacement file")
        with self.witness.read_guard(expected=checkpoint) as fresh, fresh.fence() as head:
            self.assertEqual(head.checkpoint, checkpoint)  # Only after a new full verification.

    @unittest.skipUnless(os.name == "posix", "POSIX in-place ctime fixture")
    def test_in_place_file_write_cannot_hide_behind_preserved_size_and_mtime(self):
        checkpoint = self.apply()
        before = self.database.stat()
        offset = self.database.read_bytes().index(b'"lineage"')
        with self.witness.read_guard(expected=checkpoint) as guard:
            with self.database.open("r+b") as output:
                output.seek(offset + 1)
                output.write(b"X")
                output.flush()
                os.fsync(output.fileno())
            os.utime(self.database, ns=(before.st_atime_ns, before.st_mtime_ns))
            after = self.database.stat()
            self.assertEqual(
                (after.st_ino, after.st_size, after.st_mtime_ns), (before.st_ino, before.st_size, before.st_mtime_ns)
            )
            with self.assertRaises(ErasureAuthorityError), guard.fence():
                self.fail("An in-place file write must interrupt the read")
