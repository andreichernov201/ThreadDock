"""Offline v2 migration tests. Only the read-only mount bit is simulated on the synthetic copy."""

import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from archive.blobs import BLOCK_BYTES, BlobRef
from archive.encrypted_blobs import EncryptedBlobs
from archive.repository import ArchiveRepository
from core.models import Destination
from scripts import protected_backup as vault
from scripts import protected_migrate as migration
from storage.database import Database
from storage.keys import CoreKeys, FileKeyProvider, KeyID
from tests.test_archive import ArchiveFixture


class ProtectedMigration(ArchiveFixture, unittest.TestCase):
    database_name = vault.DATABASE

    def setUp(self):
        super().setUp()
        output = tempfile.TemporaryDirectory()
        self.addCleanup(output.cleanup)
        base = Path(output.name).resolve()
        self.dest, self.pins = base / "output", base / "keys"
        self.pins.mkdir(mode=0o700)
        for role in (KeyID("database", 5), KeyID("attachments", 3)):
            key = self.pins / role.filename
            key.write_bytes(os.urandom(32))
            key.chmod(0o400)
        self.args = [
            "--key-directory",
            self.pins,
            "--database-version",
            "5",
            "--attachment-version",
            "3",
            "--storage-generation",
            "17",
        ]
        self.refs = {}
        for index, owner in enumerate((10, 20, 10), 1):
            content = f"attachment-{index}!".encode() * (BLOCK_BYTES // 10)
            item = self.ingest(
                owner=owner,
                telegram_id=index,
                body=f"syntheticfixture{index}",
                media=[self.photo(str(index), size=len(content) if index == 1 else 1)],
                archived=index != 3,
            )
            identifier = self.repo.db.execute(
                "SELECT id FROM archive_media WHERE owner_id=? AND message_id=?", (owner, item)
            ).fetchone()[0]
            ref = BlobRef(owner, identifier, len(content))
            self.refs[index] = ref, content
            if index == 1:
                self.service.blob_store.write_stream(ref, [content])
                self.service._store_archive_file(
                    self.repo.media(owner, ref.identifier), self.service.root / ref.relative
                )
            else:
                path = self.service.root / "cache" / str(owner) / ref.identifier
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
                with self.repo.db:
                    self.repo.db.execute(
                        "INSERT INTO archive_media_cache VALUES (?,?,0,?)",
                        (ref.identifier, len(content), int(index == 2)),
                    )
        job = self.job()
        self.database.delivered_piece(job.id, 0, [99])
        self.database.status(job.id, "uncertain")
        self.database.enqueue([("queued", "https://youtu.be/abc", "key")], Destination(10, 2, 20), "video", 100)
        self.receipts = self.receipt_rows(self.repo.db)
        self.database.close()
        statvfs = os.statvfs

        def mounted(path):
            stats = statvfs(path)
            if path == self.root:
                fields = list(stats)
                fields[8] |= os.ST_RDONLY
                return os.statvfs_result(fields)
            return stats

        self.readonly = mounted

    @staticmethod
    def receipt_rows(db):
        return [
            [tuple(row) for row in db.execute(query)]
            for query in ("SELECT * FROM jobs ORDER BY id", "SELECT * FROM deliveries ORDER BY job_id,piece")
        ]

    def cli(self, *args, fail=False, mount=True):
        argv = ["migrate", *map(str, args)]
        stdout, stderr = io.StringIO(), io.StringIO()
        current = os.umask(0o077)
        try:
            with (
                redirect_stdout(stdout),
                redirect_stderr(stderr),
                patch.object(sys, "argv", argv),
                patch("os.statvfs", side_effect=self.readonly if mount else os.statvfs),
            ):
                if not fail:
                    migration.main()
                    return json.loads(stdout.getvalue())
                with self.assertRaises(SystemExit) as exc:
                    migration.main()
                self.assertNotEqual(exc.exception.code, 0)
                self.assertFalse(stdout.getvalue())
                self.assertNotIn(str(self.root), stderr.getvalue())
                self.assertNotIn("syntheticfixture", stderr.getvalue())
        finally:
            os.umask(current)

    def pin(self):
        return self.cli("inspect", self.root, "--stopped")["source_sha256"]

    def prepare(self, digest, *, fail=False):
        return self.cli("prepare", self.root, self.dest, "--stopped", "--source-sha256", digest, *self.args, fail=fail)

    def test_receipts_owner_fts_pins_and_candidate(self):
        digest = self.pin()
        receipt = self.prepare(digest)
        self.assertEqual(self.pin(), digest)
        self.assertEqual(receipt["promoted"], 1)
        self.assertEqual(receipt["storage_generation"], 17)
        self.assertGreater(receipt["compared_rows"], 10)
        root = self.dest / "candidate"
        self.assertEqual({p.name for p in self.dest.iterdir()}, {"candidate"})
        self.assertEqual(receipt["tree_sha256"], vault.fingerprint(vault.inventory(root)))
        self.prepare(digest, fail=True)
        self.assertEqual(receipt["tree_sha256"], vault.fingerprint(vault.inventory(root)))
        keys = CoreKeys.load(
            FileKeyProvider(self.pins, root), database_version=5, attachment_version=3, expected_generation=17
        )
        self.assertNotIn(b"syntheticfixture", (root / self.database_name).read_bytes())
        with closing(Database(root / self.database_name, root, cipher=keys)) as db:
            repo = ArchiveRepository(db)
            self.assertEqual(self.receipt_rows(db.connection), self.receipts)
            self.assertEqual(db.recover(), 0)
            self.assertEqual(self.receipt_rows(db.connection), self.receipts)
            self.assertFalse(db.connection.execute("SELECT 1 FROM archive_media_cache").fetchone())
            self.assertTrue(repo.search(10, "syntheticfixture1")["items"])
            self.assertFalse(repo.search(20, "syntheticfixture1")["items"])
            self.assertTrue(repo.search(20, "syntheticfixture2")["items"])
            self.assertFalse(repo.search(10, "syntheticfixture2")["items"])
            self.assertFalse(repo.search(10, "syntheticfixture3")["items"])
            self.assertEqual(
                db.connection.execute(
                    "SELECT count(*) FROM archive_search WHERE owner_id=10 AND archive_search MATCH ?",
                    ("syntheticfixture3",),
                ).fetchone()[0],
                1,
            )
            store = EncryptedBlobs(root / "archive", 3, keys.attachment_key)
            self.assertEqual(store.verify_existing(db.connection), 2)
            for i in (1, 2):
                ref, content = self.refs[i]
                self.assertEqual(b"".join(store.read_range(ref)), content)
                self.assertNotIn(content, (root / "archive" / ref.relative).read_bytes())
            self.assertFalse((root / "archive" / self.refs[3][0].relative).exists())
        self.assertEqual(self.pin(), digest)

    def test_interrupted_rename_and_no_lost_pinned_media(self):
        ref, _ = self.refs[2]
        cached = self.service.root / "cache" / str(ref.owner_id) / ref.identifier
        final = self.service.root / ref.relative
        final.parent.mkdir(parents=True, exist_ok=True)
        cached.rename(final)
        digest = self.pin()
        self.assertEqual(self.prepare(digest)["promoted"], 1)
        self.assertEqual(self.pin(), digest)

    def test_refuse_mutable_source_stale_pin_wrong_keys_and_sidecars(self):
        self.cli("inspect", self.root, "--stopped", mount=False, fail=True)
        self.cli("inspect", self.root, fail=True)
        self.prepare("0" * 64, fail=True)
        digest = self.pin()
        (self.pins / "backup-v2.key").write_bytes(os.urandom(32))
        self.prepare(digest, fail=True)
        self.assertFalse(self.dest.exists())
        for name in ("-wal", "-journal", "-shm"):
            path = self.root / (self.database_name + name)
            path.touch()
            self.cli("inspect", self.root, "--stopped", fail=True)
            path.unlink()

    def test_missing_pinned_or_inconsistent_owner_rejected(self):
        ref, _ = self.refs[2]
        cached = self.service.root / "cache" / str(ref.owner_id) / ref.identifier
        cached.unlink()
        self.prepare(self.pin(), fail=True)
        self.assertFalse((self.dest / "candidate").exists())

    def test_unretained_permanent_blocks_before_writing_any_encrypted_blobs(self):
        ref, content = self.refs[1]
        with closing(sqlite3.connect(self.root / self.database_name)) as db, db:
            message = db.execute("SELECT message_id FROM archive_media WHERE id=?", (ref.identifier,)).fetchone()[0]
            removed = db.execute(
                "DELETE FROM archive_events WHERE owner_id=? AND message_id=?", (ref.owner_id, message)
            )
            self.assertGreater(removed.rowcount, 0)
        digest = self.pin()
        with patch.object(EncryptedBlobs, "write_stream", side_effect=AssertionError("premature copy")):
            self.prepare(digest, fail=True)
        self.assertEqual(list(self.dest.iterdir()), [])
        self.assertEqual(self.pin(), digest)
        self.assertEqual((self.root / "archive" / ref.relative).read_bytes(), content)

    def test_reject_fts_and_owner_mismatch(self):
        with closing(sqlite3.connect(self.root / self.database_name)) as db, db:
            db.execute("UPDATE archive_versions SET owner_id=20 WHERE owner_id=10")
        self.prepare(self.pin(), fail=True)
        self.assertFalse((self.dest / "candidate").exists())

    def test_no_publication_on_source_change_or_interruption(self):
        original = vault._prepare_copy

        def drift(*args):
            result = original(*args)
            (self.root / "app.lock").touch()
            return result

        for replacement in (OSError("interruption"), drift):
            self.dest = self.dest.with_name(self.dest.name + "x")
            with patch.object(vault, "_prepare_copy", side_effect=replacement):
                self.prepare(self.pin(), fail=True)
            self.assertTrue(self.dest.exists())
            self.assertFalse(list(self.dest.iterdir()))
