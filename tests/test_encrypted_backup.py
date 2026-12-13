import hashlib
import io
import os
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from scripts.backup import DATABASE, backup
from scripts.restore import _unpack, restore
from tests.test_archive import ArchiveFixture


class BackupSafetyTests(unittest.TestCase):
    def test_invalid_member_type_path_size_or_digest_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name, kind, size, digest in (
                ("../outside", tarfile.REGTYPE, 0, True),
                (DATABASE, tarfile.SYMTYPE, 0, True),
                (DATABASE, tarfile.LNKTYPE, 0, True),
                (DATABASE, tarfile.REGTYPE, 10, True),
                (DATABASE, tarfile.REGTYPE, 0, False),
            ):
                with self.subTest(kind=kind, name=name, size=size):
                    content = io.BytesIO()
                    data = bytes(size)
                    with tarfile.open(fileobj=content, mode="w") as archive:
                        item = tarfile.TarInfo(name)
                        item.type, item.size = kind, size
                        item.linkname = "../outside" if kind != tarfile.REGTYPE else ""
                        item.pax_headers = {
                            "ThreadDock.scope": "full",
                            "ThreadDock.sha256": hashlib.sha256(data).hexdigest() if digest else "wrong",
                        }
                        archive.addfile(item, io.BytesIO(data))
                    content.seek(0)
                    with self.assertRaises(ValueError):
                        _unpack(content, root / "trial", 5)
                    self.assertFalse((root / "outside").exists())

    def test_first_deploy_allows_empty_volume_but_not_missing_database_with_other_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            volume = root / "volume"
            volume.mkdir()
            destination = root / "deploy.tar.gz"
            backup(volume, destination, database_only=True, check=True)
            self.assertFalse(destination.exists())
            backup(volume, destination, database_only=True)
            with tarfile.open(destination) as archive:
                self.assertEqual(archive.getnames(), [])
            (volume / "unknown").touch()
            with self.assertRaises(FileNotFoundError):
                backup(volume, root / "next.tar.gz", database_only=True)

    def test_legacy_tar_excludes_unrelated_files_and_rejects_hard_links(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            volume = root / "volume"
            blob = "archive/blobs/10/" + "a" * 32
            for item in [
                DATABASE,
                DATABASE + "-journal",
                "test.sqlite3",
                "ignored.sqlite3",
                "trace",
                "logs/output",
                blob,
                blob + ".part",
            ]:
                target = volume / item
                target.parent.mkdir(parents=True, exist_ok=True)
                target.touch()
            destination = root / "copy.tar.gz"
            backup(volume, destination)
            with tarfile.open(destination) as archive:
                self.assertEqual(set(archive.getnames()), {DATABASE, DATABASE + "-journal", blob})
            (root / "duplicate").hardlink_to(volume / blob)
            with self.assertRaises(ValueError):
                backup(volume, root / "invalid.tar.gz")
            self.assertFalse((root / "invalid.tar.gz").exists())

    def test_no_accidental_plaintext_or_replacement(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            volume = root / "volume"
            volume.mkdir()
            destination = root / "copy.age"
            with self.assertRaises(ValueError):
                backup(volume, destination)
            self.assertFalse(destination.exists())
            destination.write_bytes(b"keep")
            with self.assertRaises(FileExistsError):
                backup(volume, destination, recipients=root / "recipients")
            self.assertEqual(destination.read_bytes(), b"keep")


@unittest.skipUnless(shutil.which("age") and shutil.which("age-keygen"), "install age for backup integration")
class EncryptedBackupTests(ArchiveFixture, unittest.TestCase):
    database_name = DATABASE

    def setUp(self):
        super().setUp()
        self.sandbox = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.identity = self.sandbox / "identity"
        self.recipients = self.sandbox / "recipients"
        self.copy = self.sandbox / "full.tar.age"
        self.target = self.sandbox / "restore"
        self.keygen("-o", self.identity)
        self.keygen("-y", "-o", self.recipients, self.identity)
        for owner in (10, 20):
            message = self.ingest(owner=owner, media=[self.photo()], archived=True)
            media = self.repo.message(owner, message)["media"][0]
            self.blob = self.service.blobs / str(owner) / media["id"]
            self.blob.parent.mkdir(parents=True, exist_ok=True)
            self.blob.write_bytes(bytes([owner]) * 125000)
            self.service._store_archive_file(self.repo.media(owner, media["id"]), self.blob)
        self.job()
        self.database.close()
        (self.root / "ignored").write_bytes(b"unrelated")

    @staticmethod
    def keygen(*args):
        subprocess.run(["age-keygen", *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)

    def test_full_copy_restores_two_owners_fts_and_queue_without_overwriting(self):
        backup(self.root, self.copy, recipients=self.recipients)
        self.assertTrue(self.copy.read_bytes().startswith(b"age-encryption.org/v1"))
        self.assertEqual(restore(self.copy, self.target, self.identity), 2)
        self.assertFalse((self.target / "ignored").exists())
        self.assertEqual((self.target / self.blob.relative_to(self.root)).read_bytes(), self.blob.read_bytes())
        if os.name == "posix":
            for path, mode in [(self.copy, 0o600), (self.target, 0o700), (self.target / DATABASE, 0o600)]:
                self.assertEqual(path.stat().st_mode & 0o777, mode)
        with self.assertRaises(FileExistsError):
            restore(self.copy, self.target, self.identity)
        with closing(sqlite3.connect(self.target / DATABASE)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)
            self.assertEqual(
                db.execute("SELECT count(*) FROM archive_search WHERE archive_search MATCH 'Original'").fetchone()[0], 2
            )

    def test_corrupt_last_chunk_wrong_identity_and_database_only_never_publish(self):
        backup(self.root, self.copy, recipients=self.recipients)
        other = self.sandbox / "other"
        self.keygen("-o", other)
        with self.assertRaises((ValueError, tarfile.ReadError)):
            restore(self.copy, self.target, other)
        self.assertFalse(self.target.exists())
        damaged = bytearray(self.copy.read_bytes())
        damaged[-1] ^= 1
        self.copy.write_bytes(damaged)
        with self.assertRaises((ValueError, tarfile.ReadError)):
            restore(self.copy, self.target, self.identity)
        self.assertFalse(self.target.exists())
        partial = self.sandbox / "partial.tar.age"
        backup(self.root, partial, recipients=self.recipients, database_only=True)
        with self.assertRaises(ValueError):
            restore(partial, self.target, self.identity)
        self.assertFalse(self.target.exists())

    def test_missing_permanent_attachment_and_corrupt_database_fail_verification(self):
        self.blob.unlink()
        backup(self.root, self.copy, recipients=self.recipients)
        with self.assertRaises(FileNotFoundError):
            restore(self.copy, self.target, self.identity)
        self.assertFalse(self.target.exists())
        (self.root / DATABASE).write_bytes(b"invalid")
        damaged = self.sandbox / "damaged.tar.age"
        backup(self.root, damaged, recipients=self.recipients)
        with self.assertRaises(sqlite3.DatabaseError):
            restore(damaged, self.target, self.identity)
        self.assertFalse(self.target.exists())

    def test_preflight_probes_age_without_reading_volume_or_creating_backup(self):
        empty = self.sandbox / "empty"
        empty.mkdir()
        backup(empty, self.copy, recipients=self.recipients, check=True)
        self.assertFalse(self.copy.exists())
        backup(empty, self.copy, recipients=self.recipients, database_only=True)
        self.assertTrue(self.copy.stat().st_size)
        self.recipients.write_text("invalid")
        with self.assertRaises(ValueError):
            backup(empty, self.sandbox / "invalid.age", recipients=self.recipients, check=True)

    def test_relocated_volume_preserves_committed_wal_for_both_formats(self):
        # Freeze an uncheckpointed synthetic volume before closing the final SQLite connection.
        stopped = self.sandbox / "stopped"
        with closing(sqlite3.connect(self.root / DATABASE)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            db.execute("PRAGMA wal_autocheckpoint=0")
            db.execute("CREATE TABLE wal_fixture (value INTEGER)")
            db.execute("INSERT INTO wal_fixture VALUES (47)")
            db.commit()
            shutil.copytree(self.root, stopped)
        self.assertGreater((stopped / (DATABASE + "-wal")).stat().st_size, 0)
        backup(stopped, self.copy, recipients=self.recipients)
        self.assertEqual(restore(self.copy, self.target, self.identity), 2)
        legacy = self.sandbox / "legacy.tar.gz"
        backup(stopped, legacy)
        plain = self.sandbox / "plain"
        with tarfile.open(legacy) as archive:
            self.assertIn(DATABASE + "-wal", archive.getnames())
            archive.extractall(plain, filter="data")
        for directory in (self.target, plain):
            with closing(sqlite3.connect(directory / DATABASE)) as db:
                self.assertEqual(db.execute("SELECT value FROM wal_fixture").fetchone(), (47,))

    def test_unknown_blob_name_rejects_both_formats(self):
        self.blob.with_name("photo").touch()
        for dest, recipients in [(self.copy, self.recipients), (self.sandbox / "copy.tar.gz", None)]:
            with self.assertRaises(ValueError):
                backup(self.root, dest, recipients=recipients)
            self.assertFalse(dest.exists())

    def test_invalid_recipients_leave_no_copy_or_temporary_file(self):
        self.recipients.write_text("invalid")
        before = set(self.sandbox.iterdir())
        with self.assertRaises((ValueError, OSError)):
            backup(self.root, self.copy, recipients=self.recipients)
        self.assertEqual(set(self.sandbox.iterdir()), before)
