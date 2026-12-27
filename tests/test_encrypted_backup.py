import hashlib
import io
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from scripts.backup import DATABASE, backup
from scripts.receive_offsite import receive
from scripts.restore import _unpack, restore
from scripts.verify_offsite import verify
from tests.test_archive import ArchiveFixture


class AttachmentErasureBackupTests(ArchiveFixture, unittest.TestCase):
    database_name = DATABASE

    def _retained_blob(self, owner, token, body):
        message = self.ingest(owner=owner, body=body, media=[self.photo(token)], archived=True)
        media = self.repo.message(owner, message)["media"][0]
        path = self.service.blobs / str(owner) / media["id"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fixture bytes")
        self.service._store_archive_file(self.repo.media(owner, media["id"]), path)
        return media["id"], path

    def test_committed_erase_blocks_orphan_before_any_member_and_next_backup_preserves_neighbor(self):
        from scripts import backup as legacy

        selected, orphan = self._retained_blob(10, "selected", "")
        _, neighbor = self._retained_blob(20, "neighbor", "Keep this")
        self.repo.purge_media(10, selected)  # Simulate a crash before post-commit unlink.
        self.database.close()
        target = Path(self.enterContext(tempfile.TemporaryDirectory())) / "archive.tar.gz"
        with patch.object(legacy, "_write_member", wraps=legacy._write_member) as write:
            with self.assertRaisesRegex(ValueError, "Unindexed archive attachment"):
                backup(self.root, target)
            write.assert_not_called()
        self.assertFalse(target.exists())
        self.assertTrue(orphan.is_file())
        orphan.unlink()
        backup(self.root, target)
        with tarfile.open(target) as saved:
            self.assertNotIn(orphan.relative_to(self.root).as_posix(), saved.getnames())
            self.assertEqual(saved.extractfile(neighbor.relative_to(self.root).as_posix()).read(), b"fixture bytes")

    def test_linked_source_fails_before_sqlite_opens_database_or_sidecars(self):
        from scripts import backup as legacy

        self.database.close()
        sandbox = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (sandbox / "other-name").hardlink_to(self.root / DATABASE)
        target = sandbox / "output.tar.gz"
        with patch.object(legacy, "_stopped_index") as open_index:
            with self.assertRaisesRegex(ValueError, "Invalid database file"):
                backup(self.root, target)
            open_index.assert_not_called()
        self.assertFalse(target.exists())

    def test_full_scope_guard_uses_committed_wal_even_after_owner_purges_all_their_receipts(self):
        selected, orphan = self._retained_blob(10, "wal-source", "")
        self._retained_blob(20, "neighbor", "Keep this")
        self.repo.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        self.repo.purge_media(10, selected)
        self.repo.purge_owner(10)
        self.assertIsNone(self.repo.db.execute("SELECT 1 FROM archive_media_removals LIMIT 1").fetchone())
        sandbox = Path(self.enterContext(tempfile.TemporaryDirectory()))
        stopped = sandbox / "stopped"
        shutil.copytree(self.root, stopped, ignore=shutil.ignore_patterns("*-shm"))
        self.assertGreater((stopped / (DATABASE + "-wal")).stat().st_size, 0)
        self.assertTrue((stopped / orphan.relative_to(self.root)).is_file())
        target = sandbox / "new.tar.gz"
        try:
            with self.assertRaisesRegex(ValueError, "Unindexed archive attachment"):
                backup(stopped, target)
        except sqlite3.OperationalError as error:
            if "no such vfs" not in str(error):
                raise
            # This platform cannot safely read the stopped WAL, so must also refuse publication.
        self.assertFalse(target.exists())


class BackupSafetyTests(unittest.TestCase):
    def test_controlled_update_space_preflight_never_creates_a_copy(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            volume = root / "volume"
            volume.mkdir()
            recipients = root / "recipients"
            recipients.write_text("synthetic-public-recipient")
            destination = root / "release.full.tar.age"
            options = {"recipients": recipients, "check": True, "require_space": True}
            database = volume / DATABASE
            with self.assertRaises(FileNotFoundError):
                backup(volume, destination, **options)
            database.touch()
            with self.assertRaisesRegex(ValueError, "nonempty database"):
                backup(volume, destination, **options)
            database.write_bytes(b"fixture metadata only")
            with patch("scripts.backup.shutil.disk_usage") as capacity, patch("scripts.backup.subprocess.run") as age:
                capacity.return_value.free = 1024**2
                with self.assertRaisesRegex(ValueError, "Insufficient space"):
                    backup(volume, destination, **options)
                age.assert_not_called()
                capacity.return_value.free = 1024**3
                age.return_value.returncode = 0
                backup(volume, destination, **options)
                age.assert_called_once()
            self.assertFalse(destination.exists())
            self.assertEqual(database.read_bytes(), b"fixture metadata only")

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

    @unittest.skipUnless(sys.platform == "linux", "Linux offsite receiver")
    def test_full_stream_remote_receipt_and_disposable_rehearsal(self):
        command = [sys.executable, "-m", "scripts.backup", "--recipients", self.recipients, self.root, "-"]
        estimate = int(subprocess.check_output([*command, "--check"], timeout=15))
        stream = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=True,
        ).stdout
        self.assertGreater(estimate, len(stream))
        directory = self.sandbox / "incoming"
        directory.mkdir()
        digest = hashlib.sha256(stream).hexdigest()
        command = f"put {digest} {len(stream)}"
        self.assertEqual(receive(directory, command, io.BytesIO(stream)), "stored")
        copy = directory / (digest + ".full.tar.age")
        self.target.mkdir()
        with self.assertRaises(ValueError):
            verify(copy, self.identity, self.target, "0" * 64)
        self.assertEqual(verify(copy, self.identity, self.target, digest), 2)
        self.assertEqual(list(self.target.iterdir()), [])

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
        with self.assertRaises(sqlite3.DatabaseError):
            backup(self.root, damaged, recipients=self.recipients)
        self.assertFalse(damaged.exists())
        (self.root / DATABASE).write_bytes(b"")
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


class PinnedBackupTests(ArchiveFixture, unittest.IsolatedAsyncioTestCase):
    database_name = DATABASE

    async def asyncSetUp(self):
        self.sandbox = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.target = self.sandbox / "restored"
        self.copy = self.sandbox / "full.tar.gz"
        self.bot.download.side_effect = lambda *_, destination, **__: destination.write(b"file")
        for owner in (10, 20):
            message = self.ingest(owner=owner, media=[self.photo()])
            identifier = self.repo.db.execute("SELECT id FROM archive_media WHERE message_id=?", (message,)).fetchone()[
                0
            ]
            await self.service._save_media(
                {"kind": "prefetch", "payload": {"media_id": identifier}}, self.repo.owner(owner)
            )
            if owner == 10:
                self.identifier = identifier
                self.cached = self.service.prefetch_cache / "10" / identifier
                self.name = f"archive/blobs/10/{identifier}"
        self.repo.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        self.repo.delete_messages(10, "connection-10", 30, [1], "Test chat")

    async def test_committed_pin_in_wal_without_shm_preserves_only_retained_media(self):
        stopped = self.sandbox / "stopped"
        shutil.copytree(self.root, stopped, ignore=shutil.ignore_patterns("*-shm"))
        self.database.close()
        self.assertGreater((stopped / (DATABASE + "-wal")).stat().st_size, 0)

        def fingerprint():
            return {path: (path.stat().st_mtime_ns, path.read_bytes()) for path in stopped.rglob("*") if path.is_file()}

        before = fingerprint()
        try:
            backup(stopped, self.copy)
        except sqlite3.OperationalError as error:
            if "no such vfs" not in str(error):
                raise
            self.assertFalse(self.copy.exists())
            self.assertEqual(fingerprint(), before)
            return
        self.assertEqual(fingerprint(), before)
        with tarfile.open(self.copy) as archive:
            self.assertEqual([name for name in archive.getnames() if name.startswith("archive/")], [self.name])
            self.assertEqual(archive.extractfile(self.name).read(), b"file")
        partial = self.sandbox / "deploy.tar.gz"
        backup(stopped, partial, database_only=True)
        with tarfile.open(partial) as archive:
            self.assertFalse(any(name.startswith("archive/") for name in archive.getnames()))

    async def test_completed_rename_is_included_exactly_once(self):
        self.database.close()
        permanent = self.root / self.name
        permanent.parent.mkdir()
        self.cached.replace(permanent)
        backup(self.root, self.copy)
        with tarfile.open(self.copy) as archive:
            self.assertEqual(archive.getnames().count(self.name), 1)

    async def test_wrong_size_missing_and_linked_pending_files_prevent_publication(self):
        self.database.close()
        self.cached.write_bytes(b"bad")
        with self.assertRaises(ValueError):
            backup(self.root, self.copy)
        self.cached.unlink()
        with self.assertRaises(FileNotFoundError):
            backup(self.root, self.copy)
        other = next((self.service.prefetch_cache / "20").iterdir())
        self.cached.hardlink_to(other)
        with self.assertRaises(ValueError):
            backup(self.root, self.copy)
        self.assertFalse(self.copy.exists())
        self.assertEqual(other.read_bytes(), b"file")

    @unittest.skipUnless(shutil.which("age") and shutil.which("age-keygen"), "install age for backup integration")
    async def test_encrypted_backup_recovers_pending_promotion_and_rejects_legacy_omission(self):
        import time
        from dataclasses import replace
        from unittest.mock import patch

        from archive.service import ArchiveService
        from storage.database import Database

        self.database.close()
        recipients, identity = self.sandbox / "recipients", self.sandbox / "identity"
        EncryptedBackupTests.keygen("-o", identity)
        EncryptedBackupTests.keygen("-y", "-o", recipients, identity)
        incomplete = self.sandbox / "legacy.age"
        with patch("scripts.backup._pending_files", return_value=()):
            backup(self.root, incomplete, recipients=recipients)
        with self.assertRaises(FileNotFoundError):
            restore(incomplete, self.target, identity)
        self.assertFalse(self.target.exists())
        encrypted = self.sandbox / "full.age"
        backup(self.root, encrypted, recipients=recipients)
        self.assertEqual(restore(encrypted, self.target, identity), 1)
        self.assertTrue(self.cached.exists())
        self.assertFalse((self.root / self.name).exists())
        with closing(Database(self.target / DATABASE, self.target)) as database:
            service = ArchiveService(
                replace(self.settings, data_dir=self.target), database, self.bot, self.service.config
            )
            service._maintain_prefetch_cache(time.time(), reconcile=True)
            item = service.repository.media(10, self.identifier)
            self.assertEqual(item["status"], "ready")
            self.assertEqual((self.target / self.name).read_bytes(), b"file")
            self.assertIsNone(database.connection.execute("SELECT 1 FROM archive_media_cache").fetchone())
            self.assertIsNone(service.repository.media(20, self.identifier))
