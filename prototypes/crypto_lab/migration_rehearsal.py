"""Offline transition of a generated legacy fixture only. No user paths, credentials or application startup."""

import hashlib
import json
import os
import secrets
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from archive.blobs import BLOCK_BYTES, BlobRef
from archive.encrypted_blobs import EncryptedBlobs, verify_tmpfs
from archive.repository import ArchiveRepository
from core.models import Destination
from prototypes.crypto_lab.blobs import copy_verified
from prototypes.crypto_lab.database import copy_stopped, encrypted_connection, verify
from prototypes.crypto_lab.snapshot import _promote, _refs
from storage.database import Database
from storage.keys import STORAGE_BINDING, CoreKeys, FileKeyProvider, KeyID
from tests.test_archive import ArchiveFixture

DATABASE = "threaddock.sqlite3"
SEARCH = "syntheticmigrationfixture"
VERSION = 3
GENERATION = 7


def fingerprint(root: Path) -> str:
    """Bind the entire private fixture, not just row counts or the database name."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not (path.is_dir() or (path.is_file() and path.stat().st_nlink == 1)):
            raise ValueError("Unexpected fixture member")
        if path.is_file():
            digest.update(path.relative_to(root).as_posix().encode() + b"\0")
            with path.open("rb") as stream:
                digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.hexdigest()


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sync_tree(root: Path) -> None:
    for path in sorted(root.rglob("*"), reverse=True):
        if path.is_dir():
            sync_directory(path)
        else:
            with path.open("rb") as file:
                os.fsync(file.fileno())
    sync_directory(root)


def receipts(db) -> tuple:
    return tuple(
        [tuple(row) for row in db.execute(query)]
        for query in ("SELECT * FROM jobs ORDER BY id", "SELECT * FROM deliveries ORDER BY job_id,piece")
    )


class OfflineTransition(ArchiveFixture, unittest.TestCase):
    """The pointer is local to this drill. Never roll back after a writer has changed either copy."""

    database_name = DATABASE

    def _select(self, expected: str | None, target: str) -> None:
        current = json.loads(self.pointer.read_bytes()) if self.pointer.exists() else None
        if current != (None if expected is None else [expected, self.known[expected]]):
            raise ValueError("Unexpected previous generation")
        for role in {expected, target} - {None}:
            if fingerprint(self.volumes[role]) != self.known[role]:
                raise ValueError("Changed generation requires reconciliation")
        temporary = self.pointer.with_suffix(".pending")
        with temporary.open("x") as stream:
            json.dump([target, self.known[target]], stream)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(self.pointer)
        sync_directory(self.pointer.parent)

    def _migrate(self, stage: Path, keys: CoreKeys, scratch: Path) -> None:
        stage.mkdir(mode=0o700)
        encrypted = EncryptedBlobs(stage / "archive", VERSION, keys.attachment_key, scratch=scratch)
        copy_stopped(self.root / DATABASE, stage / DATABASE, keys.cipher.key)
        with encrypted_connection(stage / DATABASE, keys.cipher.key) as db:
            promoted = _promote(db, self.service.blob_store, encrypted)
            for ref in _refs(db):
                if ref.identifier not in promoted:
                    copy_verified(ref, self.service.blob_store, encrypted)
            with db:
                db.execute("INSERT INTO state(key, value) VALUES(?, ?)", (STORAGE_BINDING, keys.binding))
            verify(db)
        with closing(Database(stage / DATABASE, scratch, cipher=keys)) as database:
            db = database.connection
            repo = ArchiveRepository(database)
            self.assertEqual(database.recover(), 0)
            self.assertEqual(receipts(db), self.legacy_rows)
            self.assertEqual(len(repo.search(10, SEARCH)["items"]), 2)
            self.assertFalse(repo.search(20, SEARCH)["items"])
            self.assertEqual(encrypted.verify_existing(db), len(self.parts))
            self.assertFalse(db.execute("SELECT 1 FROM archive_media_cache").fetchone())
            self.assertEqual(set(_refs(db)), self.parts.keys())
            for ref, content in self.parts.items():
                self.assertEqual(b"".join(encrypted.read_range(ref)), content)
                self.assertNotIn(content, (stage / "archive" / ref.relative).read_bytes())
            verify(db)
        self.assertNotIn(SEARCH.encode(), (stage / DATABASE).read_bytes())
        self.assertEqual(
            {p.relative_to(stage) for p in stage.rglob("*") if p.is_file()},
            {Path(DATABASE), *(Path("archive") / ref.relative for ref in self.parts)},
        )
        self.assertEqual(fingerprint(self.root), self.known["legacy"])
        sync_tree(stage)

    def test_interrupted_publication_resume_and_prewrite_rollback(self):
        self.parts = {}
        for index, content in enumerate((b"fixture-media-" * (BLOCK_BYTES // 10), b"pinned-fixture"), 1):
            # The pinned cache receipt, not the stale Telegram size estimate, binds its actual size.
            photo = self.photo(str(index), size=len(content) if index == 1 else 1)
            message = self.ingest(telegram_id=index, body=SEARCH, media=[photo], archived=True)
            ref = BlobRef(10, self.repo.message(10, message)["media"][0]["id"], len(content))
            self.parts[ref] = content
            if index == 1:
                self.service.blob_store.write_stream(ref, [content])
                self.service._store_archive_file(self.repo.media(10, ref.identifier), self.service.root / ref.relative)
            else:
                cached = self.service.root / "cache" / "10" / ref.identifier
                cached.parent.mkdir(parents=True, exist_ok=True)
                cached.write_bytes(content)
                with self.repo.db:
                    self.repo.db.execute(
                        "INSERT INTO archive_media_cache VALUES (?,?,0,1)", (ref.identifier, len(content))
                    )
        job = self.job()
        self.database.delivered_piece(job.id, 0, [99])
        self.database.status(job.id, "uncertain")
        self.database.enqueue([("queued", "https://youtu.be/abc", "key")], Destination(10, 2, 20), "video", 100)
        self.legacy_rows = receipts(self.repo.db)
        self.assertEqual(
            [row[0] for row in self.repo.db.execute("SELECT status FROM jobs ORDER BY id")], ["uncertain", "queued"]
        )
        self.assertEqual(len(self.legacy_rows[1]), 1)
        self.database.close()
        with tempfile.TemporaryDirectory(dir="/dev/shm") as directory:
            stand = Path(directory)
            verify_tmpfs(stand)
            keydir, scratch = stand / "keys", stand / "scratch"
            keydir.mkdir(mode=0o700)
            scratch.mkdir(mode=0o700)
            for role in ("database", "attachments"):
                with (keydir / KeyID(role, VERSION).filename).open("xb") as file:
                    os.fchmod(file.fileno(), 0o400)
                    file.write(secrets.token_bytes(32))
            keys = CoreKeys.load(
                FileKeyProvider(keydir, self.root),
                database_version=VERSION,
                attachment_version=VERSION,
                expected_generation=GENERATION,
            )
            candidate = stand / "candidate"
            self.volumes = {"legacy": self.root, "candidate": candidate}
            self.known = {"legacy": fingerprint(self.root)}
            self.pointer = stand / "selected.json"
            self._select(None, "legacy")
            initial = self.pointer.read_bytes()
            # Simulate interruption with a completed DB but no attachment or key binding.
            abandoned = stand / "incomplete"
            abandoned.mkdir(mode=0o700)
            copy_stopped(self.root / DATABASE, abandoned / DATABASE, keys.cipher.key)
            with self.assertRaises(ValueError), closing(keys.open_existing(abandoned / DATABASE)):
                self.fail("An unbound database reached Core")
            self.assertEqual(self.pointer.read_bytes(), initial)
            self.assertFalse(candidate.exists())
            stage = stand / "staging"
            self._migrate(stage, keys, scratch)
            self.known["candidate"] = fingerprint(stage)
            stage.rename(candidate)
            sync_directory(stand)
            # A second interruption after rename does not yet select the new volume.
            self.assertEqual(self.pointer.read_bytes(), initial)
            self._select("legacy", "candidate")
            self.assertEqual(json.loads(self.pointer.read_bytes())[0], "candidate")
            self._select("candidate", "legacy")
            self.assertEqual(self.pointer.read_bytes(), initial)
            with closing(sqlite3.connect((self.root / DATABASE).as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                self.assertEqual(receipts(db), self.legacy_rows)
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self._select("legacy", "candidate")
            with closing(keys.open_existing(candidate / DATABASE)) as db, db:
                db.execute("INSERT INTO state VALUES ('synthetic_after_cutover', '1')")
            with self.assertRaisesRegex(ValueError, "requires reconciliation"):
                self._select("candidate", "legacy")
            self.assertEqual(json.loads(self.pointer.read_bytes())[0], "candidate")
            self.assertEqual(fingerprint(self.root), self.known["legacy"])


if __name__ == "__main__":
    if len(sys.argv) != 1 or sys.platform != "linux":
        raise SystemExit("Synthetic Linux rehearsal only; no arguments accepted")
    os.umask(0o077)
    unittest.main(verbosity=2)
