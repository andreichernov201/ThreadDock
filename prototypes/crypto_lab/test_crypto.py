"""No configured paths, secrets, Telegram, network sources or production handlers."""

import asyncio
import hashlib
import json
import secrets
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import aclosing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zipfile import ZipFile

import sqlcipher3 as sql
from aiohttp.test_utils import TestClient, TestServer
from cryptography.exceptions import InvalidTag

from archive.analytics import statistics_for
from archive.auth import token_hash
from archive.blobs import BLOCK_BYTES, BlobRef, LocalBlobStore
from archive.dashboard import dashboard_for
from archive.exports import bundle_export, write_export
from archive.previews import VideoPreviews
from archive.protected import EXPORT_BYTES, SCRATCH_BYTES
from archive.repository import ArchiveRepository
from archive.service import ArchiveService
from archive.timezones import date_bounds
from archive.web import create_web_app
from prototypes.crypto_lab.blobs import PREFIX, TAG, EncryptedBlobs, copy_verified
from prototypes.crypto_lab.database import copy_stopped, encrypted_connection, verify
from tests.test_archive import ArchiveFixture


class CipherTests(ArchiveFixture, unittest.TestCase):
    def test_owner_reports_match_after_encrypted_restore(self):
        dates = ("2026-03-08", "2026-03-08")
        owner = self.repo.update_owner(10, {"timezone_name": "America/Los_Angeles"})
        start, end = date_bounds(owner, *dates)
        self.ingest(telegram_id=2, at=start + 15)
        self.ingest(telegram_id=3, at=start + 75, outgoing=True, sender_id=10)
        other = self.ingest(owner=20, at=start + 25)
        foreign_chat = self.repo.message(20, other)["chat_id"]

        def read_reports(repo):
            return (
                statistics_for(repo, 10, start=start, end=end),
                dashboard_for(repo, owner, dates=dates, group="hour"),
                statistics_for(repo, 20, start=start, end=end),
            )

        expected = read_reports(self.repo)
        self.assertEqual(expected[0]["totals"]["messages"], 2)
        self.assertEqual(expected[0]["reply_median_seconds"], 60)
        self.assertEqual(expected[2]["totals"]["messages"], 1)
        self.database.close()
        key = secrets.token_bytes(32)
        target = self.root / "report-copy"
        copy_stopped(self.root / self.database_name, target, key)

        with encrypted_connection(target, key) as db:
            repo = ArchiveRepository(SimpleNamespace(connection=db))
            changes = db.total_changes
            self.assertEqual(read_reports(repo), expected)
            with self.assertRaises(LookupError):
                statistics_for(repo, 10, chat_id=foreign_chat, start=start, end=end)
            with self.assertRaises(LookupError):
                dashboard_for(repo, owner, chat_id=foreign_chat, dates=dates)
            self.assertEqual(db.total_changes, changes)

    def test_copy_wal_fts_rotation_and_wrong_keys(self):
        message = self.ingest(archived=True, body="syntheticsearchword")
        self.ingest(20, archived=True, body="otherfixture")
        job = self.job()
        self.database.status(job.id, "uncertain")
        version = self.repo.db.execute("PRAGMA user_version").fetchone()[0]
        self.database.close()
        original, first, second = (self.root / name for name in (self.database_name, "first", "second"))
        before = hashlib.sha256(original.read_bytes()).digest()
        key, new = secrets.token_bytes(32), secrets.token_bytes(32)
        copy_stopped(original, first, key)
        self.assertEqual(before, hashlib.sha256(original.read_bytes()).digest())
        self.assertFalse(b"syntheticsearchword" in first.read_bytes())
        marker = "synthetictransaction"
        with encrypted_connection(first, key) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            db.execute("PRAGMA wal_autocheckpoint=0")
            db.execute("CREATE TABLE lab(value TEXT)")
            db.execute("INSERT INTO lab VALUES (?)", (marker,))
            db.commit()
            wal = Path(str(first) + "-wal").read_bytes()
            self.assertTrue(len(wal) > 32 and marker.encode() not in wal)
            with encrypted_connection(first, key) as reader:
                self.assertEqual(reader.execute("SELECT value FROM lab").fetchone()[0], marker)
            with self.assertRaises(ValueError):
                copy_stopped(first, second, new, previous=key)
        with self.assertRaises(sql.DatabaseError):
            copy_stopped(first, second, new, previous=new)
        self.assertFalse(second.exists())
        copy_stopped(first, second, new, previous=key)
        with self.assertRaises(FileExistsError):
            copy_stopped(first, second, new, previous=key)
        for path, right, wrong in ((first, key, new), (second, new, key)):
            with self.assertRaises(sql.DatabaseError), encrypted_connection(path, wrong):
                self.fail("Opened ciphertext under the wrong key")
            with encrypted_connection(path, right) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], version)
                self.assertEqual(db.execute("SELECT value FROM lab").fetchone()[0], marker)
                self.assertEqual(db.execute("SELECT status FROM jobs WHERE id=?", (job.id,)).fetchone()[0], "uncertain")
                repo = ArchiveRepository(SimpleNamespace(connection=db))
                self.assertEqual([x["id"] for x in repo.search(10, "syntheticsearchword")["items"]], [message])
                self.assertEqual(repo.search(20, "syntheticsearchword")["items"], [])
        damaged = bytearray(second.read_bytes())
        damaged[-64] ^= 1
        second.write_bytes(damaged)
        with self.assertRaises((ValueError, sql.DatabaseError)), encrypted_connection(second, new) as db:
            verify(db)


class AttachmentTests(ArchiveFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.store = EncryptedBlobs(self.root / "encrypted", 1, secrets.token_bytes(32))
        self.data = b"A" * BLOCK_BYTES + b"B" * BLOCK_BYTES + b"last"
        self.ref = BlobRef(10, "a" * 32, len(self.data))
        self.store.write_stream(self.ref, [self.data[:13], self.data[13:]])
        self.path = self.store.root / self.ref.relative

    def test_identity_integrity_and_truncation(self):
        ref, store, path = self.ref, self.store, self.path
        raw = path.read_bytes()
        self.assertFalse(self.data[:100] in raw)
        for other in (replace(store, key=secrets.token_bytes(32)), replace(store, key_version=2)):
            with self.assertRaises(InvalidTag):
                next(other.read_range(ref))
        for other in (
            replace(ref, owner_id=20),
            replace(ref, identifier="b" * 32),
            replace(ref, revision=2),
            replace(ref, size=ref.size - 1),
        ):
            target = store.root / other.relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            with self.assertRaises((ValueError, InvalidTag)):
                next(store.read_range(other))
        stride = BLOCK_BYTES + TAG
        path.write_bytes(
            raw[:PREFIX]
            + raw[PREFIX + stride : PREFIX + 2 * stride]
            + raw[PREFIX : PREFIX + stride]
            + raw[PREFIX + 2 * stride :]
        )
        with self.assertRaises(InvalidTag):
            next(store.read_range(ref))
        self.assertEqual(list(store.read_range(ref, start=2 * BLOCK_BYTES)), [b"last"])
        for invalid in (raw[:-1], raw + b"x"):
            path.write_bytes(invalid)
            with self.assertRaises(ValueError):
                next(store.read_range(ref, stop=1))
        empty = replace(ref, identifier="c" * 32, size=0)
        store.write_stream(empty, [])
        self.assertEqual(list(store.read_range(empty)), [])
        with self.assertRaises(InvalidTag):
            list(store.read_range(replace(empty, revision=2)))

    def test_corrupted_late_block_aborts_rotation_without_publication(self):
        rotated = EncryptedBlobs(self.root / "next", 2, secrets.token_bytes(32))
        changed = bytearray(self.path.read_bytes())
        changed[-1] ^= 1
        self.path.write_bytes(changed)
        with self.assertRaises(InvalidTag):
            copy_verified(self.ref, self.store, rotated)
        self.assertEqual(list((rotated.root / self.ref.relative).parent.iterdir()), [])
        self.assertEqual(list(self.store.read_range(self.ref, stop=3)), [b"AAA"])

    async def test_loopback_range(self):
        message = self.ingest(archived=True, media=[self.photo(size=len(self.data))])
        ref = replace(self.ref, identifier=self.repo.message(10, message)["media"][0]["id"])
        stored = self.store.write_stream(ref, [self.data])
        with self.repo.db:
            self.repo.db.execute(
                "UPDATE archive_media SET local_path=?,size=?,status='ready' WHERE id=? AND owner_id=?",
                (stored.relative, stored.size, ref.identifier, ref.owner_id),
            )
        token, _ = self.repo.create_session(10, 3600)
        headers = {"Authorization": "Bearer " + token}
        path = f"/api/media/{ref.identifier}/file"
        app = create_web_app(self.service, attachment_reader=self.store)
        async with TestClient(TestServer(app)) as client:
            async with client.get(path, headers=headers) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.content_length, ref.size)
                self.assertEqual(await response.read(), self.data)
            for value, start, stop in (
                ("65530-65542", 65530, 65543),
                ("-7", ref.size - 7, ref.size),
                ("65536-", 65536, ref.size),
            ):
                async with client.get(path, headers={**headers, "Range": f"bytes={value}"}) as response:
                    self.assertEqual(response.status, 206)
                    self.assertEqual(response.headers["Content-Range"], f"bytes {start}-{stop - 1}/{ref.size}")
                    self.assertEqual(await response.read(), self.data[start:stop])
            async with client.get(path, headers={**headers, "Range": f"bytes={ref.size}-"}) as response:
                self.assertEqual(response.status, 416)

    async def test_migrate_rotate_preview_and_export(self):
        video = self.root / "fixture.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=s=160x120:r=10:d=1",
                "-threads",
                "1",
                "-c:v",
                "libx264",
                str(video),
            ],
            check=True,
            timeout=15,
        )
        data = video.read_bytes()
        media = self.photo(kind="video", mime_type="video/mp4", filename="fixture.mp4", size=len(data))
        message = self.ingest(archived=True, body="fixtureone", media=[media])
        self.ingest(20, archived=True, body="fixturetwo")
        ref = BlobRef(10, self.repo.message(10, message)["media"][0]["id"], len(data))
        source = self.service.blob_store
        source.write_stream(ref, [data])
        self.service._store_archive_file(self.repo.media(10, ref.identifier), self.service.root / ref.relative)
        self.database.close()
        key = secrets.token_bytes(32)
        database = self.root / "encrypted.db"
        copy_stopped(self.root / self.database_name, database, key)
        with encrypted_connection(database, key) as db:
            repo = ArchiveRepository(SimpleNamespace(connection=db))
            self.assertIsNone(repo.media(20, ref.identifier))
            item = repo.media(10, ref.identifier)
            self.assertEqual(BlobRef(item["owner_id"], item["id"], item["size"]), ref)
            self.assertEqual(item["local_path"], ref.relative)
            copy_verified(ref, source, self.store)
            rotated = EncryptedBlobs(self.root / "rotated", 2, secrets.token_bytes(32))
            copy_verified(ref, self.store, rotated)
            self.assertEqual(b"".join(self.store.read_range(ref)), data)
            with self.assertRaises(InvalidTag):
                next(replace(rotated, key=self.store.key).read_range(ref))
            with tempfile.TemporaryDirectory(dir=self.root) as directory:
                clear = LocalBlobStore(Path(directory))
                clear.write_stream(ref, rotated.read_range(ref))
                path = clear.path(10, ref.relative)
                preview = await VideoPreviews("ffmpeg").get(path, "video/mp4")
                self.assertTrue(preview and preview[8:12] == b"WEBP")
                records = await write_export(repo, 10, Path(directory))
                self.assertIn("fixtureone", records[0].read_text())
                self.assertNotIn("fixturetwo", records[0].read_text())
                attachments = [{"path": path, "id": ref.identifier, "filename": "fixture.mp4", "status": "ready"}]
                parts = bundle_export(records, attachments, 1_000_000, threading.Event())
                with ZipFile(parts[0]) as archive:
                    self.assertEqual(archive.read(f"attachments/{ref.identifier}/fixture.mp4"), data)
            self.assertFalse(path.exists())


class SnapshotTests(ArchiveFixture, unittest.TestCase):
    def _sealed_rotation_fixture(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        from prototypes.crypto_lab.snapshot import SnapshotKeys, seal_fixture

        data = b"A" * BLOCK_BYTES + b"finish"
        message = self.ingest(archived=True, body="rotationword", media=[self.photo(size=len(data))])
        self.ingest(20, body="hiddenrotation")
        ref = BlobRef(10, self.repo.message(10, message)["media"][0]["id"], len(data))
        self.service.blob_store.write_stream(ref, [data])
        self.service._store_archive_file(self.repo.media(10, ref.identifier), self.service.root / ref.relative)
        job = self.job()
        self.database.status(job.id, "sending")
        self.database.close()
        signer = Ed25519PrivateKey.generate()
        old = SnapshotKeys(secrets.token_bytes(32), secrets.token_bytes(32))
        source = self.root / "sealed"
        receipt = seal_fixture(
            self.root / self.database_name,
            self.service.blob_store,
            source,
            generation=7,
            key_version=3,
            keys=old,
            signer=signer,
        )
        opts = dict(expected_generation=7, keyring={3: old}, trusted=signer.public_key())
        return source, receipt, signer, opts, ref, message, job

    def test_signed_rotation_opens_both_generations_with_independent_keys(self):
        import shutil
        from contextlib import closing

        from prototypes.crypto_lab.snapshot import SnapshotKeys, check_restored, rotate_fixture
        from storage.cipher import SqlCipher
        from storage.database import Database

        source, receipt, signer, opts, ref, message, job = self._sealed_rotation_fixture()
        old = opts["keyring"][3]
        new = SnapshotKeys(secrets.token_bytes(32), secrets.token_bytes(32))
        target = self.root / "rotated"
        before = {p: p.read_bytes() for p in source.rglob("*") if p.is_file()}
        rotated = rotate_fixture(source, receipt, target, **opts, key_version=4, keys=new, signer=signer)
        self.assertEqual((rotated.generation, rotated.key_version), (8, 4))
        self.assertEqual(before, {p: p.read_bytes() for p in source.rglob("*") if p.is_file()})
        for name in ("archive.db", ref.relative):
            self.assertNotEqual((source / name).read_bytes(), (target / name).read_bytes())
        with self.assertRaises(ValueError):
            check_restored(source, receipt, **(opts | dict(expected_generation=8)))
        for root, signed, keys, wrong in ((source, receipt, old, new), (target, rotated, new, old)):
            verify_opts = dict(expected_generation=signed.generation, trusted=signer.public_key())
            self.assertEqual(check_restored(root, signed, **verify_opts, keyring={signed.key_version: keys}), 1)
            working = self.root / f"working-{signed.generation}"
            shutil.copytree(root, working)
            with self.assertRaises(sql.DatabaseError):
                SqlCipher(wrong.database).open_existing(working / "archive.db", readonly=True)
            with self.assertRaises(InvalidTag):
                next(EncryptedBlobs(working, signed.key_version, wrong.attachments).read_range(ref))
            with closing(Database(working / "archive.db", working, cipher=SqlCipher(keys.database))) as db:
                repo = ArchiveRepository(db)
                self.assertEqual([x["id"] for x in repo.search(10, "rotationword")["items"]], [message])
                self.assertEqual(repo.search(20, "rotationword")["items"], [])
                self.assertIsNone(repo.media(20, ref.identifier))
                self.assertEqual(repo.events(20)["items"], [])
                self.assertEqual(
                    db.connection.execute(
                        "SELECT count(*) FROM archive_versions WHERE payload LIKE '%hiddenrotation%'"
                    ).fetchone()[0],
                    1,
                )
                store = EncryptedBlobs(working, signed.key_version, keys.attachments)
                self.assertEqual(b"".join(store.read_range(ref, start=BLOCK_BYTES - 1, stop=BLOCK_BYTES + 1)), b"Af")
                db.recover()
                self.assertEqual(
                    db.connection.execute("SELECT status FROM jobs WHERE id=?", (job.id,)).fetchone()[0], "uncertain"
                )
            self.assertEqual(check_restored(root, signed, **verify_opts, keyring={signed.key_version: keys}), 1)

    def test_rotation_rejects_bad_inputs_without_signing(self):
        from unittest.mock import Mock, patch

        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        from prototypes.crypto_lab.snapshot import SnapshotKeys, check_restored, rotate_fixture

        source, receipt, signer, opts, *_ = self._sealed_rotation_fixture()
        old = opts["keyring"][3]
        new = SnapshotKeys(secrets.token_bytes(32), secrets.token_bytes(32))
        target = self.root / "incomplete"
        signing = Mock(wraps=signer)
        rotation = opts | dict(key_version=4, keys=new, signer=signing)
        with patch("prototypes.crypto_lab.snapshot.copy_stopped") as copy:
            for changes in (
                dict(keyring={}),
                dict(expected_generation=8),
                dict(key_version=3),
                dict(keys=replace(new, database=old.attachments)),
                dict(keys=replace(new, attachments=old.database)),
                dict(signer=Ed25519PrivateKey.generate()),
            ):
                with self.assertRaises(ValueError):
                    rotate_fixture(source, receipt, target, **(rotation | changes))
            with self.assertRaises(InvalidSignature):
                rotate_fixture(source, replace(receipt, signature=bytes(64)), target, **rotation)
            with self.assertRaises(ValueError):
                rotate_fixture(source, receipt, source / "inside", **rotation)
            copy.assert_not_called()
        self.assertFalse(target.exists())
        with self.assertRaises(InvalidTag):
            wrong = replace(old, attachments=secrets.token_bytes(32))
            rotate_fixture(source, receipt, target, **(rotation | dict(keyring={3: wrong})))
        with self.assertRaises(FileExistsError):
            rotate_fixture(source, receipt, target, **rotation)
        signing.sign.assert_not_called()
        self.assertEqual(check_restored(source, receipt, **opts), 1)

    def test_signed_but_unbound_file_blocks_restore_and_rotation(self):
        from unittest.mock import Mock

        from prototypes.crypto_lab.snapshot import SnapshotKeys, _digest, check_restored, rotate_fixture

        source, receipt, signer, opts, *_ = self._sealed_rotation_fixture()
        store = EncryptedBlobs(source, receipt.key_version, opts["keyring"][3].attachments)
        store.write_stream(BlobRef(10, "f" * 32, 3), [b"new"])
        digest, _ = _digest(source, receipt.generation, receipt.key_version)
        signed = replace(receipt, signature=signer.sign(digest))
        with self.assertRaisesRegex(ValueError, "Unbound attachment"):
            check_restored(source, signed, **opts)
        mock = Mock(wraps=signer)
        new = SnapshotKeys(secrets.token_bytes(32), secrets.token_bytes(32))
        with self.assertRaisesRegex(ValueError, "Unbound attachment"):
            rotate_fixture(source, signed, self.root / "incomplete", **opts, key_version=4, keys=new, signer=mock)
        mock.sign.assert_not_called()

    def test_promotion_rejects_mismatched_plaintext_before_signing(self):
        from unittest.mock import Mock, patch

        from prototypes.crypto_lab.snapshot import SnapshotKeys, seal_fixture

        message = self.ingest(archived=True, media=[self.photo()])
        identifier = self.repo.message(10, message)["media"][0]["id"]
        cached = self.service.root / "cache" / "10" / identifier
        cached.parent.mkdir(parents=True, exist_ok=True)
        cached.write_bytes(b"test")
        with self.repo.db:
            self.repo.db.execute("INSERT INTO archive_media_cache VALUES (?,4,0,1)", (identifier,))
        self.database.close()
        signer = Mock()
        with (
            patch.object(EncryptedBlobs, "read_range", return_value=iter([b"diff"])),
            self.assertRaisesRegex(ValueError, "Attachment verification failed"),
        ):
            seal_fixture(
                self.root / self.database_name,
                self.service.blob_store,
                self.root / "incomplete",
                generation=1,
                key_version=1,
                keys=SnapshotKeys(secrets.token_bytes(32), secrets.token_bytes(32)),
                signer=signer,
            )
        signer.sign.assert_not_called()
        self.assertEqual(cached.read_bytes(), b"test")

    def test_signed_restore_with_pending_attachment_and_hidden_history(self):
        import shutil

        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        from prototypes.crypto_lab.snapshot import SnapshotKeys, check_restored, seal_fixture

        self.ingest(20, body="hiddenfixture")
        job = self.job()
        self.database.status(job.id, "uncertain")
        staged = self.ingest(telegram_id=3, media=[self.photo("unretained")])
        with self.repo.db:
            self.repo.db.execute(
                "INSERT INTO archive_media_cache SELECT id,4,0,0 FROM archive_media WHERE message_id=?", (staged,)
            )
        self.assertEqual(self.repo.db.execute("SELECT COUNT(*) FROM archive_media_cache").fetchone()[0], 1)
        for index in (1, 2):
            message = self.ingest(telegram_id=index, archived=True, media=[self.photo(str(index))])
            ref = BlobRef(10, self.repo.message(10, message)["media"][0]["id"], 4)
            if index == 1:
                self.service.blob_store.write_stream(ref, [b"test"])
                self.service._store_archive_file(self.repo.media(10, ref.identifier), self.service.root / ref.relative)
            else:
                cached = self.service.root / "cache" / "10" / ref.identifier
                cached.parent.mkdir(parents=True, exist_ok=True)
                cached.write_bytes(b"test")
                with self.repo.db:
                    self.repo.db.execute("INSERT INTO archive_media_cache VALUES (?,4,0,1)", (ref.identifier,))
        self.database.close()
        signer = Ed25519PrivateKey.generate()
        keys = SnapshotKeys(secrets.token_bytes(32), secrets.token_bytes(32))
        sealed = self.root / "sealed"
        receipt = seal_fixture(
            self.root / self.database_name,
            self.service.blob_store,
            sealed,
            generation=7,
            key_version=3,
            keys=keys,
            signer=signer,
        )
        recovered = self.root / "restore"
        shutil.copytree(sealed, recovered)
        opts = dict(expected_generation=7, keyring={3: keys}, trusted=signer.public_key())
        self.assertEqual(check_restored(recovered, receipt, **opts), 2)
        # Never mutate the signed restore candidate while proving the application can open its copy.
        from contextlib import closing

        from archive.encrypted_blobs import EncryptedBlobs as LiveBlobs
        from storage.cipher import SqlCipher
        from storage.database import Database

        working = self.root / "isolated-working-copy"
        shutil.copytree(recovered, working)
        with closing(Database(working / "archive.db", working, cipher=SqlCipher(keys.database))) as restored_db:
            restored_repo = ArchiveRepository(restored_db)
            item = restored_repo.media(10, ref.identifier)
            self.assertIsNone(restored_repo.media(20, ref.identifier))
            restored_ref = BlobRef(item["owner_id"], item["id"], item["size"])
            store = LiveBlobs(working, receipt.key_version, keys.attachments)
            self.assertEqual(b"".join(store.read_range(restored_ref, start=1, stop=3)), b"es")
            self.assertEqual(restored_db.recover(), 0)
            status = restored_db.connection.execute("SELECT status FROM jobs WHERE id=?", (job.id,)).fetchone()[0]
            self.assertEqual(status, "uncertain")
        self.assertEqual(check_restored(recovered, receipt, **opts), 2)
        with encrypted_connection(recovered / "archive.db", keys.database) as db:
            repo = ArchiveRepository(SimpleNamespace(connection=db))
            self.assertEqual(repo.events(20)["items"], [])
            self.assertIsNone(db.execute("SELECT 1 FROM archive_media_cache").fetchone())
            self.assertEqual(
                db.execute("SELECT count(*) FROM archive_versions WHERE payload LIKE '%hiddenfixture%'").fetchone()[0],
                1,
            )
            self.assertIsNone(repo.media(20, ref.identifier))
            self.assertEqual(db.execute("SELECT status FROM jobs WHERE id=?", (job.id,)).fetchone()[0], "uncertain")
        for changes in (dict(expected_generation=8), dict(keyring={})):
            with self.assertRaises(ValueError):
                check_restored(sealed, receipt, **(opts | changes))
        with self.assertRaises(InvalidSignature):
            check_restored(sealed, replace(receipt, generation=8), **(opts | dict(expected_generation=8)))
        with self.assertRaises(InvalidSignature):
            check_restored(sealed, receipt, **(opts | dict(trusted=Ed25519PrivateKey.generate().public_key())))
        for path in (sealed / ref.relative, sealed / "archive.db"):
            raw = path.read_bytes()
            path.unlink()
            with self.assertRaises(InvalidSignature):
                check_restored(sealed, receipt, **opts)
            path.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
            with self.assertRaises(InvalidSignature):
                check_restored(sealed, receipt, **opts)
            path.write_bytes(raw)


class ProtectedArchiveTests(ArchiveFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        from archive.encrypted_blobs import verify_tmpfs
        from archive.service import ArchiveService
        from storage.cipher import SqlCipher
        from storage.database import Database

        for candidate in (Path("/tmp"), Path("/dev/shm")):
            try:
                verify_tmpfs(candidate)
                scratch = tempfile.TemporaryDirectory(dir=candidate)
            except (OSError, ValueError):
                continue
            self.addCleanup(scratch.cleanup)
            break
        else:
            self.fail("Synthetic protected archive tests require a writable tmpfs")
        self.scratch = Path(scratch.name)
        self.store = EncryptedBlobs(self.service.root, 3, secrets.token_bytes(32), scratch=self.scratch)
        self.database.close()
        key = secrets.token_bytes(32)
        target = self.root / "protected.db"
        copy_stopped(self.root / self.database_name, target, key)
        self.database = Database(target, self.root, cipher=SqlCipher(key))
        self.addCleanup(self.database.close)
        self.service = ArchiveService(
            self.settings, self.database, self.bot, self.service.config, blob_store=self.store
        )
        self.repo = self.service.repository
        self.payload = b"synthetic-attachment-data" * 3000
        self.bot.download.side_effect = lambda *_, destination, **__: destination.write(self.payload)

    def check_cleanup(self):
        self.assertEqual(list(self.scratch.iterdir()), [])
        self.assertEqual(self.service.scratch.reserved, 0)
        self.assertEqual(self.service._reserved_bytes, 0)
        self.assertFalse(list(self.service.root.rglob("*.part")))
        for file in self.service.root.rglob("*"):
            if file.is_file():
                self.assertNotIn(self.payload[:32], file.read_bytes())

    async def test_protected_prefetch_promotion_and_cleanup(self):
        message = self.ingest(media=[self.photo(size=len(self.payload))])
        await self.service._process(self.repo.claim())
        row = self.repo.db.execute("SELECT id FROM archive_media WHERE message_id=?", (message,)).fetchone()
        ref = BlobRef(10, row[0], len(self.payload))
        cached = self.store.encrypted_path(ref, cached=True)
        sealed = cached.read_bytes()
        self.assertEqual(len(sealed), self.store.stored_size(ref.size))
        self.assertEqual(self.store.verify_existing(self.repo.db), 1)
        self.check_cleanup()
        self.repo.delete_messages(10, "connection-10", 30, [1], "Test chat")
        self.service.maintain()
        self.assertFalse(cached.exists())
        self.assertEqual(self.store.encrypted_path(ref).read_bytes(), sealed)
        self.assertEqual(b"".join(self.store.read_range(ref)), self.payload)
        self.bot.download.assert_awaited_once()
        self.assertEqual(self.store.verify_existing(self.repo.db), 1)
        self.repo.purge_message(10, message)
        self.service.cleanup_owner_blobs(10)
        self.assertFalse(self.store.encrypted_path(ref).exists())
        self.assertEqual(self.store.verify_existing(self.repo.db), 0)
        self.check_cleanup()

    async def test_pinned_ciphertext_survives_interrupted_promotion_and_sweeps(self):
        import os
        from unittest.mock import patch

        message = self.ingest(media=[self.photo(size=len(self.payload))])
        await self.service._process(self.repo.claim())
        row = self.repo.db.execute("SELECT id FROM archive_media WHERE message_id=?", (message,)).fetchone()
        ref = BlobRef(10, row[0], len(self.payload))
        cached = self.store.encrypted_path(ref, cached=True)
        sealed = cached.read_bytes()
        os.utime(cached, (1, 1))  # Old enough for the permanent-orphan sweep.
        self.repo.delete_messages(10, "connection-10", 30, [1], "Test chat")
        with patch("archive.encrypted_blobs.sync_publication", side_effect=OSError("synthetic sync failure")):
            self.service.maintain()
        self.assertFalse(cached.exists())
        self.assertIsNone(self.repo.media(10, ref.identifier)["local_path"])
        self.assertEqual(self.store.verify_existing(self.repo.db), 1)
        self.service.cleanup_owner_blobs(10)
        self.assertEqual(self.store.encrypted_path(ref).read_bytes(), sealed)
        self.service.maintain()
        self.assertEqual(self.repo.media(10, ref.identifier)["local_path"], ref.relative)
        self.assertEqual(b"".join(self.store.read_range(ref)), self.payload)
        self.bot.download.assert_awaited_once()
        self.check_cleanup()

    async def test_protected_preview_download_resend_and_export(self):
        from unittest.mock import AsyncMock

        self.payload = b"synthetic-video-data" * 4000
        message = self.ingest(
            media=[self.photo(kind="video", filename="clip.mp4", mime_type="video/mp4", size=len(self.payload))],
            ephemeral=True,
        )
        await self.service._process(self.repo.claim(lane="urgent"))
        item = self.repo.message(10, message)["media"][0]
        ref = BlobRef(10, item["id"], len(self.payload))
        self.assertEqual(item["status"], "ready")
        self.assertEqual(self.store.verify_existing(self.repo.db), 1)
        token, csrf = self.repo.create_session(10, 3600)
        headers = {"Authorization": "Bearer " + token, "X-CSRF-Token": csrf}
        webp = b"RIFF\x04\x00\x00\x00WEBP"

        async def offline(path, mime):
            self.assertTrue(path.is_relative_to(self.scratch))
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(path.read_bytes(), self.payload)
            self.assertEqual(mime, "video/mp4")
            return webp

        self.service.previews.remote = SimpleNamespace(preview=AsyncMock(side_effect=offline))
        async with TestClient(TestServer(create_web_app(self.service))) as client:
            response = await client.get(f"/api/media/{ref.identifier}/file", headers=headers)
            self.assertEqual(await response.read(), self.payload)
            response = await client.get(f"/api/media/{ref.identifier}/preview", headers=headers)
            self.assertEqual(await response.read(), webp)
            self.service.previews.remote.preview.assert_awaited_once()
            self.check_cleanup()

            async def deliver(**kwargs):
                self.assertEqual(kwargs["chat_id"], 10)
                self.assertEqual(b"".join([part async for part in kwargs["video"].read(self.bot)]), self.payload)

            self.bot.send_video = AsyncMock(side_effect=deliver)
            send = await client.post(f"/api/media/{ref.identifier}/send", headers=headers, json={})
            self.assertEqual(send.status, 202)
            await self.service._send_media(
                {"id": (await send.json())["task_id"], "payload": {"media_id": ref.identifier}}, self.repo.owner(10)
            )
            self.bot.send_video.assert_awaited_once()

            async def export(owner, document, **kwargs):
                self.assertEqual(owner, 10)
                self.assertTrue(Path(document.path).is_relative_to(self.scratch))
                with ZipFile(document.path) as part:
                    self.assertEqual(part.read(f"attachments/{ref.identifier}/clip.mp4"), self.payload)
                    self.assertNotIn(b"local_path", part.read("manifest.json"))

            self.bot.send_document = AsyncMock(side_effect=export)
            grant = await client.post("/api/export", headers=headers, json={"format": "json"})
            self.assertEqual(grant.status, 202)
            task = {"id": (await grant.json())["task_id"], "payload": {"format": "json"}}
            self.assertEqual(await self.service._export(task, self.repo.owner(10)), {"parts": 1})
            self.bot.send_document.assert_awaited_once()
            self.check_cleanup()

    async def test_incomplete_or_cancelled_download_does_not_publish(self):
        import asyncio

        message = self.ingest(archived=True, media=[self.photo(size=len(self.payload))])
        identifier = self.repo.message(10, message)["media"][0]["id"]
        task = {"kind": "media", "payload": {"media_id": identifier}}
        owner = self.repo.owner(10)
        self.bot.download.side_effect = lambda *_, destination, **__: destination.write(self.payload[:10])
        await self.service._save_media(task, owner)
        self.assertIsNone(self.repo.media(10, identifier)["local_path"])
        self.check_cleanup()
        self.bot.download.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await self.service._save_media(task, owner)
        self.assertIsNone(self.repo.media(10, identifier)["local_path"])
        self.check_cleanup()

    async def test_cancel_twice_while_sealing_does_not_publish_or_close_early(self):
        import asyncio
        from unittest.mock import patch

        message = self.ingest(archived=True, media=[self.photo(size=len(self.payload))])
        identifier = self.repo.message(10, message)["media"][0]["id"]
        task = {"kind": "media", "payload": {"media_id": identifier}}
        original = EncryptedBlobs.seal_partial
        started = asyncio.Event()
        resume = threading.Event()
        loop = asyncio.get_running_loop()
        completed = []

        def seal(store, ref, source, target):
            loop.call_soon_threadsafe(started.set)
            resume.wait(5)
            original(store, ref, source, target)
            completed.append(True)

        with patch.object(EncryptedBlobs, "seal_partial", seal):
            worker = asyncio.create_task(self.service._save_media(task, self.repo.owner(10)))
            try:
                await asyncio.wait_for(started.wait(), 5)
                for _ in range(2):
                    worker.cancel()
                    await asyncio.sleep(0)
                    self.assertFalse(worker.done())
            finally:
                resume.set()
            with self.assertRaises(asyncio.CancelledError):
                await worker
        self.assertEqual(completed, [True])
        self.assertIsNone(self.repo.media(10, identifier)["local_path"])
        self.assertEqual(self.store.verify_existing(self.repo.db), 0)
        self.check_cleanup()

    async def test_missing_export_scratch_aborts_before_upload_and_cleans_workspace(self):
        message = self.ingest(archived=True, media=[self.photo(size=len(self.payload))])
        identifier = self.repo.message(10, message)["media"][0]["id"]
        await self.service._save_media({"kind": "media", "payload": {"media_id": identifier}}, self.repo.owner(10))
        self.bot.send_document = AsyncMock()
        task = self.repo.request_export(10, {"format": "json"}, session_hash=None)
        with (
            self.service.scratch.reserve(SCRATCH_BYTES - EXPORT_BYTES + 1),
            self.assertRaisesRegex(OSError, "Archive scratch capacity unavailable"),
        ):
            await self.service._export({"id": task, "payload": {"format": "json"}}, self.repo.owner(10))
        self.bot.send_document.assert_not_awaited()
        self.assertEqual(self.store.verify_existing(self.repo.db), 1)
        self.check_cleanup()


class StorageAdapterTests(ArchiveFixture, unittest.TestCase):
    """Use real application database and health readers but only synthetic stopped input."""

    def test_file_backed_health_command_has_no_plaintext_or_version_fallback(self):
        import shutil
        import sys
        import time

        from storage.keys import KeyID

        self.database.set_state("heartbeat", str(time.time()))
        self.database.close()
        source = self.root / self.database_name
        data, plain, keys = (self.root / name for name in ("encrypted", "plain", "keys"))
        for directory in (data, plain, keys):
            directory.mkdir(mode=0o700)
        key = secrets.token_bytes(32)
        selected = keys / KeyID("database", 3).filename
        selected.write_bytes(key)
        selected.chmod(0o400)
        target = data / "threaddock.sqlite3"
        copy_stopped(source, target, key)
        shutil.copyfile(source, plain / target.name)
        before = target.read_bytes()

        def probe(root, expected, *args):
            result = subprocess.run(
                [sys.executable, "-B", "health.py", "--metrics", *args],
                cwd=Path(__file__).resolve().parents[2],
                env={"DATA_DIR": str(root), "PYTHON_DOTENV_DISABLED": "1"},
                capture_output=True,
                timeout=20,
            )
            self.assertEqual(result.returncode, int(not expected))
            self.assertEqual(result.stderr, b"")
            if expected:
                self.assertIn(b"threaddock_heartbeat_age_seconds", result.stdout)
                self.assertTrue(result.stdout.endswith(b"threaddock_ready 1\n"))
            else:
                self.assertEqual(result.stdout, b"threaddock_ready 0\n")

        mode = ["--storage-mode", "sqlcipher"]
        pins = ["--key-directory", str(keys), "--key-version"]
        probe(plain, True)
        probe(data, True, *mode, *pins, "3")
        for extra in (KeyID("database", 4), KeyID("attachments", 2), KeyID("backup", 1)):
            with self.subTest(extra=extra):
                path = keys / extra.filename
                path.write_bytes(secrets.token_bytes(32))
                path.chmod(0o400)
                try:
                    probe(data, False, *mode, *pins, "3")
                finally:
                    path.unlink()
        probe(data, True, *mode, *pins, "3")
        probe(data, False, *mode, *pins, "4")
        probe(data, False, *mode, *pins, "5")
        probe(data, False, *mode)
        probe(plain, False, *pins, "3")
        probe(plain, False, *mode, *pins, "3")
        selected.unlink()
        wrong = keys / KeyID("database", 4).filename
        wrong.write_bytes(secrets.token_bytes(32))
        wrong.chmod(0o400)
        probe(data, False, *mode, *pins, "4")
        self.assertEqual(target.read_bytes(), before)

    def test_migrated_database_health_and_reopen(self):
        import time
        from contextlib import closing

        from health import inspect
        from storage.cipher import SqlCipher
        from storage.database import Database

        message = self.ingest(archived=True, body="syntheticadaptersearch")
        self.ingest(20, body="synthetichiddenmessage")
        job = self.job()
        self.database.status(job.id, "uncertain")
        self.database.close()
        source = self.root / self.database_name
        before = hashlib.sha256(source.read_bytes()).digest()
        target = self.root / "restored.db"
        key = secrets.token_bytes(32)
        copy_stopped(source, target, key)
        cipher = SqlCipher(key)
        self.assertNotIn(key.hex(), repr(cipher))
        with closing(Database(target, self.root, cipher=cipher)) as database:
            db = database.connection
            self.assertEqual(db.execute("PRAGMA temp_store").fetchone()[0], 2)
            self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            db.execute("PRAGMA wal_autocheckpoint=0")
            database.set_state("heartbeat", str(time.time()))
            database.set_state("new_marker", "syntheticnewencryptedstate")
            self.assertTrue(inspect(target, metrics=True, cipher=cipher)[0])
            with closing(cipher.open_existing(target, readonly=True)) as reader:
                self.assertEqual(reader.execute("PRAGMA query_only").fetchone()[0], 1)
                with self.assertRaises(sql.DatabaseError):
                    reader.execute("DELETE FROM state")
            wal = Path(str(target) + "-wal").read_bytes()
            self.assertGreater(len(wal), 32)
            self.assertNotIn(b"syntheticnewencryptedstate", wal)
            repo = ArchiveRepository(database)
            self.assertEqual([x["id"] for x in repo.search(10, "syntheticadaptersearch")["items"]], [message])
            self.assertEqual(repo.search(20, "syntheticadaptersearch")["items"], [])
            self.assertEqual(repo.events(20)["items"], [])
        with closing(Database(target, self.root, cipher=cipher)) as reopened:
            db = reopened.connection
            verify(db)
            self.assertEqual(db.execute("SELECT status FROM jobs WHERE id=?", (job.id,)).fetchone()[0], "uncertain")
            self.assertEqual(
                db.execute("SELECT value FROM state WHERE key='new_marker'").fetchone()[0],
                "syntheticnewencryptedstate",
            )
        self.assertEqual(before, hashlib.sha256(source.read_bytes()).digest())
        for marker in (b"syntheticadaptersearch", b"synthetichiddenmessage", b"syntheticnewencryptedstate"):
            self.assertNotIn(marker, target.read_bytes())

    def test_no_creation_no_fallback_on_missing_empty_wrong_or_cleartext(self):
        from health import inspect
        from storage.cipher import SqlCipher
        from storage.database import Database

        self.database.close()
        source = self.root / self.database_name
        target = self.root / "restored.db"
        wrong = SqlCipher(secrets.token_bytes(32))
        with self.assertRaises(ValueError):
            SqlCipher(b"")
        missing = self.root / "absent" / "new.db"
        with self.assertRaises(FileNotFoundError):
            Database(missing, self.root, cipher=wrong)
        self.assertFalse(missing.parent.exists())
        empty = self.root / "empty.db"
        empty.touch()
        with self.assertRaises(ValueError):
            Database(empty, self.root, cipher=wrong)
        self.assertEqual(empty.stat().st_size, 0)
        copy_stopped(source, target, secrets.token_bytes(32))
        for path in (target, source):
            before = hashlib.sha256(path.read_bytes()).digest()
            with self.assertRaises(sql.DatabaseError):
                Database(path, self.root, cipher=wrong)
            with self.assertRaises(sql.DatabaseError):
                inspect(path, cipher=wrong)
            self.assertEqual(hashlib.sha256(path.read_bytes()).digest(), before)
            for suffix in ("-wal", "-shm", "-journal"):
                self.assertFalse(Path(str(path) + suffix).exists())

    def test_foreign_schema_is_not_bootstrapped(self):
        from storage.cipher import SqlCipher
        from storage.database import Database

        target = self.root / "other.db"
        key = secrets.token_bytes(32)
        target.touch()
        with encrypted_connection(target, key) as db:
            db.execute("CREATE TABLE unrelated(value TEXT)")
            db.commit()
        before = target.read_bytes()
        with self.assertRaisesRegex(ValueError, "existing ThreadDock"):
            Database(target, self.root, cipher=SqlCipher(key))
        self.assertEqual(before, target.read_bytes())


class EncryptedCoreTests(ArchiveFixture, unittest.TestCase):
    """Cold start a synthetic working copy. Never touch Telegram or a configured volume."""

    def setUp(self):
        import time

        from storage.keys import STORAGE_BINDING, CoreKeys, FileKeyProvider

        super().setUp()
        self.ingest(archived=True, body="encryptedstartup")
        self.uncertain = self.job().id
        self.database.status(self.uncertain, "uncertain")
        self.database.set_state("heartbeat", str(time.time()))
        self.database.close()
        self.data = self.root / "working"
        self.data.mkdir(mode=0o700)
        (self.data / "archive").mkdir(mode=0o700)
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/dev/shm")))
        key_dir = self.root / "pins"
        key_dir.mkdir(mode=0o700)
        for purpose in ("database-v7", "attachments-v2"):
            path = key_dir / (purpose + ".key")
            path.write_bytes(secrets.token_bytes(32))
            path.chmod(0o400)
        self.provider = FileKeyProvider(key_dir, self.data)
        self.pair = CoreKeys.load(self.provider, database_version=7, attachment_version=2, expected_generation=11)
        self.path = self.data / "threaddock.sqlite3"
        copy_stopped(self.root / self.database_name, self.path, self.pair.cipher.key)
        with encrypted_connection(self.path, self.pair.cipher.key) as db, db:
            db.execute("INSERT INTO state(key, value) VALUES (?, ?)", (STORAGE_BINDING, self.pair.binding))
        self.env = {
            "DATA_DIR": str(self.data),
            "MEDIA_MODE": "isolated",
            "STORAGE_MODE": "sqlcipher",
            "STORAGE_EXPECTED_GENERATION": "11",
            "STORAGE_KEY_DIRECTORY": str(key_dir),
            "STORAGE_MEDIA_SCRATCH": str(self.scratch),
            "DATABASE_KEY_VERSION": "7",
            "ATTACHMENT_KEY_VERSION": "2",
            "MAX_DOWNLOAD_MB": "1",
            "MIN_FREE_DISK_MB": "1",
            "PYTHON_DOTENV_DISABLED": "1",
        }

    def test_entry_points_reject_wrong_pins_downgrade_and_unverified_mount(self):
        import sys

        def run(*cmd):
            return subprocess.run(
                [sys.executable, "-B", *cmd],
                cwd=Path(__file__).resolve().parents[2],
                env=self.env,
                capture_output=True,
                timeout=45,
            )

        before = self.path.read_bytes()
        # Real tmpfs subdirectory, not the dedicated no-swap mount required for startup.
        self.assertEqual(run("main.py", "--check", "--no-token").returncode, 1)
        self.assertEqual(run("health.py").returncode, 0)
        self.assertEqual(run("health.py", "--storage-mode", "sqlite").returncode, 1)
        self.env["STORAGE_EXPECTED_GENERATION"] = "12"
        result = run("health.py", "--metrics")
        self.assertEqual((result.returncode, result.stdout, result.stderr), (1, b"threaddock_ready 0\n", b""))
        self.env["STORAGE_EXPECTED_GENERATION"] = "11"
        wrong = self.provider.directory / "attachments-v3.key"
        wrong.write_bytes(self.pair.attachment_key)
        wrong.chmod(0o400)
        self.env["ATTACHMENT_KEY_VERSION"] = "3"
        result = run("health.py", "--metrics")
        self.assertEqual((result.returncode, result.stdout, result.stderr), (1, b"threaddock_ready 0\n", b""))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse((self.data / "app.lock").exists())

    def test_legacy_plaintext_workspaces_block_encrypted_start_without_cleanup(self):
        from unittest.mock import patch

        from config import load_settings
        from services.runtime import validate_runtime

        before = self.path.read_bytes()
        with (
            patch.dict("os.environ", self.env, clear=True),
            patch("services.secure_storage.require_media_scratch", return_value=self.scratch),
        ):
            settings = load_settings(require_token=False)
            for name in ("work", "cache", "archive/exports", "archive/uploads"):
                with self.subTest(name=name):
                    folder = self.data / name
                    folder.mkdir()
                    validate_runtime(settings, require_token=False)
                    residue = folder / "synthetic"
                    residue.write_bytes(b"fixture")
                    with self.assertRaises(RuntimeError):
                        validate_runtime(settings, require_token=False)
                    self.assertEqual(residue.read_bytes(), b"fixture")
                    self.assertEqual(self.path.read_bytes(), before)
                    residue.unlink()
        self.assertFalse((self.data / "app.lock").exists())

    def test_core_composition_and_native_ingestion_failure(self):
        import asyncio
        import os
        from contextlib import closing
        from functools import partial
        from unittest.mock import AsyncMock, patch

        import main
        from archive.encrypted_blobs import EncryptedBlobs
        from archive.vault_runtime import VaultRuntime
        from core.models import Asset, MediaBundle
        from services.runtime import check_configuration

        bot = SimpleNamespace(
            id=123456,
            get_me=AsyncMock(return_value=SimpleNamespace(id=123456, username="fixture")),
            get_webhook_info=AsyncMock(return_value=SimpleNamespace(url="")),
            session=SimpleNamespace(close=AsyncMock()),
        )
        age = Path(os.environ["VAULT_AGE"]).resolve()
        assets = Path(os.environ["VAULT_CANDIDATE_DIR"]).resolve()
        handlers = []

        async def stop_after_composition(*args):
            app = dispatcher.call_args.kwargs["app"]
            self.assertIsInstance(app.database.connection, sql.Connection)
            self.assertIsInstance(app.archive.blob_store, EncryptedBlobs)
            self.assertEqual(app.pipeline.work.parent, self.scratch)
            self.assertEqual(app.database.data_root, self.scratch)
            self.assertEqual(app.archive.blob_store.scratch, self.scratch)
            self.assertIsInstance(app.archive.vault_runtime, VaultRuntime)
            db = app.database.connection
            self.assertEqual(db.execute("SELECT COUNT(*) FROM archive_search").fetchone()[0], 0)
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM archive_versions WHERE body=?", ("encryptedstartup",)).fetchone()[0],
                1,
            )
            directory = self.scratch / "cache" / "fixture"
            directory.mkdir()
            (directory / "video.mp4").write_bytes(b"fixture")
            bundle = MediaBundle(directory, "https://example.test/", "youtube", "title", Asset("video.mp4", "video", 1))
            app.database.put_cache("fixture", bundle, 60)
            self.assertEqual(app.database.get_cache("fixture").directory, directory)
            app.database.set_state("syntheticmarker", "verifiedencryptedwriter")
            # A native DB-API exception must pause ingestion, not acknowledge the update.
            event = SimpleNamespace(exception=sql.OperationalError("synthetic"))
            task = asyncio.create_task(handlers[0](event))
            await asyncio.sleep(0)
            try:
                self.assertFalse(task.done())
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            raise RuntimeError("end synthetic startup")

        # Exercise real SQLCipher and Vault startup with the CI artifacts outside the image.
        with (
            patch.dict(os.environ, self.env | {"BOT_TOKEN": self.settings.token}, clear=True),
            patch("services.secure_storage.require_media_scratch", return_value=self.scratch),
            patch("archive.vault_runtime.VaultRuntime", partial(VaultRuntime, age=age, assets=assets)),
            patch("main.Bot", return_value=bot),
            patch("main.AiohttpSession"),
            patch("main.configure_logging"),
            patch("main.Dispatcher") as dispatcher,
            patch("main.configure_telegram", side_effect=stop_after_composition),
            patch("main.logger"),
        ):
            dispatcher.return_value.errors.return_value = handlers.append
            self.assertEqual(check_configuration(require_token=False), 0)
            with self.assertRaisesRegex(RuntimeError, "end synthetic startup"):
                asyncio.run(main.main())
        with closing(self.pair.open_existing(self.path, readonly=True)) as db:
            row = db.execute("SELECT value FROM state WHERE key='syntheticmarker'").fetchone()
            self.assertEqual(row[0], "verifiedencryptedwriter")
        self.assertNotIn(b"verifiedencryptedwriter", self.path.read_bytes())
        self.assertFalse((self.data / "cache").exists())
        self.assertFalse((self.data / "work").exists())

    def test_generation_is_external_authenticated_and_rechecked_before_writes(self):
        from contextlib import closing
        from unittest.mock import patch

        from config import load_settings
        from services.runtime import validate_runtime
        from storage.keys import STORAGE_BINDING

        with (
            patch.dict("os.environ", self.env, clear=True),
            patch("services.secure_storage.require_media_scratch", return_value=self.scratch),
        ):
            settings = load_settings(require_token=False)
            prepared = validate_runtime(settings, require_token=False)
            for generation in (10, 12):
                changed = replace(settings, storage_expected_generation=generation)
                with self.assertRaises(RuntimeError):
                    validate_runtime(changed, require_token=False)
                with self.assertRaises(ValueError):
                    prepared.open_database(changed)

            old = replace(self.pair, expected_generation=10)
            # A different valid generation may arrive after the initial probe.
            # Relabeling just the generation must not make its tag valid either.
            for marker in (old.binding, "11:" + old.binding.partition(":")[2]):
                with closing(self.pair.cipher.open_existing(self.path)) as db, db:
                    db.execute("UPDATE state SET value=? WHERE key=?", (marker, STORAGE_BINDING))
                before = self.path.read_bytes()
                with self.assertRaises(RuntimeError):
                    validate_runtime(settings, require_token=False)
                with self.assertRaises(ValueError):
                    prepared.open_database(settings)
                self.assertEqual(before, self.path.read_bytes())
                with closing(self.pair.cipher.open_existing(self.path, readonly=True)) as db:
                    status = db.execute("SELECT status FROM jobs WHERE id=?", (self.uncertain,)).fetchone()[0]
                    self.assertEqual(status, "uncertain")

    def test_absent_binding_wrong_secret_or_replaced_writer_never_bootstraps(self):
        from contextlib import closing
        from unittest.mock import patch

        from config import load_settings
        from services.runtime import validate_runtime
        from storage.keys import STORAGE_BINDING

        with (
            patch.dict("os.environ", self.env, clear=True),
            patch("services.secure_storage.require_media_scratch", return_value=self.scratch),
        ):
            settings = load_settings(require_token=False)
            storage = validate_runtime(settings, require_token=False)
            path = self.provider.directory / "attachments-v2.key"
            path.chmod(0o600)
            path.write_bytes(secrets.token_bytes(32))
            with self.assertRaises(RuntimeError):
                validate_runtime(settings, require_token=False)
            path.write_bytes(self.pair.attachment_key)
            with closing(self.pair.open_existing(self.path)) as db, db:
                db.execute("DELETE FROM state WHERE key=?", (STORAGE_BINDING,))
            before = self.path.read_bytes()
            with self.assertRaises(RuntimeError):
                validate_runtime(settings, require_token=False)
            with self.assertRaises(ValueError):
                storage.open_database(settings)
            self.assertEqual(self.path.read_bytes(), before)


class ProtectedExportTests(ArchiveFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.scratch = self.root / "private-scratch-fixture"
        self.scratch.mkdir()
        self.store = EncryptedBlobs(self.service.root, 1, secrets.token_bytes(32), self.scratch)
        # Portable filesystem fixture. The exact runtime tmpfs check is exercised separately.
        with patch("archive.encrypted_blobs.verify_tmpfs"):
            self.service = ArchiveService(self.settings, self.database, self.bot, blob_store=self.store)
        self.repo = self.service.repository

    def attachment(self, telegram_id, pattern, blocks):
        size = blocks * BLOCK_BYTES
        message = self.ingest(telegram_id=telegram_id, media=[self.photo(str(telegram_id), size=size)], archived=True)
        item = self.repo.message(10, message)["media"][0]
        ref = BlobRef(10, item["id"], size)
        output = self.store.write_stream(ref, (pattern * BLOCK_BYTES for _ in range(blocks)))
        with self.repo.db:
            self.repo.db.execute(
                "UPDATE archive_media SET local_path=?, status='ready' WHERE id=? AND owner_id=?",
                (output.relative, ref.identifier, 10),
            )
        return ref.identifier

    def grant(self, *, session=None):
        with self.repo.db:
            self.repo.db.execute("UPDATE archive_tasks SET available_at=? WHERE kind!='export'", (time.time() + 600,))
        identifier = self.repo.request_export(10, {"format": "json"}, session_hash=session)
        task = self.repo.claim()
        self.assertEqual(task["id"], identifier)
        return task

    def assert_no_workspace(self):
        self.assertEqual(list(self.scratch.iterdir()), [])
        self.assertEqual(list(self.service.exports.iterdir()), [])
        self.assertEqual(self.service.scratch.reserved, 0)
        self.assertNotIn(10, self.service._active_exports)

    async def test_large_protected_export_sends_bounded_independent_parts(self):
        body = "🎵" * 4096
        for number in range(1, 1345):
            self.ingest(telegram_id=number, body=body, archived=True)
        self.ingest(telegram_id=2000, body="ordinary, not retained")
        self.ingest(owner=20, archived=True, body="foreign, not authorized")
        expected = {self.attachment(3000 + index, bytes([index]), 256): index for index in range(1, 4)}
        received = {}
        messages, names = [], []
        transcript_bytes = payload_bytes = 0

        async def send(owner, document, **_):
            nonlocal transcript_bytes, payload_bytes
            self.assertEqual(owner, 10)
            file = Path(document.path)
            self.assertEqual(file.parent.parent, self.scratch)
            self.assertEqual(list(file.parent.iterdir()), [file])
            self.assertLessEqual(file.stat().st_size, EXPORT_BYTES)
            self.assertEqual(file.name, f"threaddock-{len(names) + 1:03}.zip")
            names.append(file.name)
            with ZipFile(file) as part:
                self.assertIsNone(part.testzip())
                for name in part.namelist():
                    if name.startswith("records/"):
                        data = part.read(name)
                        transcript_bytes += len(data)
                        messages.extend(item["message_id"] for item in json.loads(data)["records"])
                for item in json.loads(part.read("manifest.json")):
                    name = item["entry"]
                    original = expected[item["id"]]
                    self.assertEqual(item["offset"], received.get(item["id"], 0))
                    self.assertEqual(item["total_bytes"], 256 * BLOCK_BYTES)
                    with part.open(name) as contents:
                        for chunk in iter(lambda: contents.read(BLOCK_BYTES), b""):
                            self.assertEqual(chunk, bytes([original]) * len(chunk))
                            payload_bytes += len(chunk)
                    received[item["id"]] = item["offset"] + item["bytes"]
            if len(names) == 1:
                self.ingest(telegram_id=4000, body="arrived after export began", archived=True)

        self.bot.send_document = AsyncMock(side_effect=send)
        task = self.grant()
        await self.service._process(task)
        result = self.repo.task(10, task["id"])
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["result"], {"parts": len(names)})
        self.assertGreater(len(names), 2)
        self.assertGreater(transcript_bytes, 20 * 1024**2)
        self.assertGreater(payload_bytes, EXPORT_BYTES)
        self.assertEqual(messages, sorted([*range(1, 1345), 3001, 3002, 3003]))
        self.assertEqual(received, {key: 256 * BLOCK_BYTES for key in expected})
        self.assert_no_workspace()

    async def test_protected_export_cuts_off_stream_when_grant_is_revoked(self):
        self.attachment(1, b"a", 3)
        token, _ = self.repo.create_session(10, 3600)
        session = token_hash(token)
        task = self.grant(session=session)

        async def send(owner, document, **_):
            async with aclosing(document.read(self.bot)) as chunks:
                self.assertEqual(len(await anext(chunks)), document.chunk_size)
                with self.repo.db:
                    self.repo.db.execute("DELETE FROM archive_sessions WHERE token_hash=?", (session,))
                await anext(chunks)
                self.fail("A revoked grant released another ZIP chunk")

        self.bot.send_document = AsyncMock(side_effect=send)
        await self.service._process(task)
        self.bot.send_document.assert_awaited_once()
        self.assertEqual(self.repo.task(10, task["id"])["error_code"], "export_invalidated")
        self.assert_no_workspace()

    async def test_interrupting_multipart_delivery_does_not_retry_delivered_parts(self):
        self.attachment(1, b"a", 5)
        self.service.settings = replace(self.settings, max_upload_bytes=200_000)
        task = self.grant()
        attempts = 0

        async def send(owner, document, **_):
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                raise asyncio.CancelledError

        self.bot.send_document = AsyncMock(side_effect=send)
        with self.assertRaises(asyncio.CancelledError):
            await self.service._process(task)
        self.repo.recover()
        self.assertEqual(attempts, 2)
        self.assertEqual(self.repo.task(10, task["id"])["status"], "uncertain")
        self.assertIsNone(self.repo.claim())
        self.assert_no_workspace()
