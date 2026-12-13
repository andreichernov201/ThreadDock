"""No configured paths, secrets, Telegram, network sources or production handlers."""

import hashlib
import secrets
import subprocess
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import sqlcipher3 as sql
from aiohttp.test_utils import TestClient, TestServer
from cryptography.exceptions import InvalidTag

from archive.blobs import BLOCK_BYTES, BlobRef, LocalBlobStore
from archive.exports import bundle_export, write_export
from archive.previews import VideoPreviews
from archive.repository import ArchiveRepository
from archive.web import create_web_app
from prototypes.crypto_lab.blobs import PREFIX, TAG, EncryptedBlobs, copy_verified
from prototypes.crypto_lab.database import copy_stopped, encrypted_connection, verify
from tests.test_archive import ArchiveFixture


class CipherTests(ArchiveFixture, unittest.TestCase):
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


class StorageAdapterTests(ArchiveFixture, unittest.TestCase):
    """Use real application database and health readers but only synthetic stopped input."""

    def test_file_backed_health_command_has_no_plaintext_or_version_fallback(self):
        import shutil
        import sys
        import time

        self.database.set_state("heartbeat", str(time.time()))
        self.database.close()
        source = self.root / self.database_name
        data, plain, keys = (self.root / name for name in ("encrypted", "plain", "keys"))
        for directory in (data, plain, keys):
            directory.mkdir(mode=0o700)
        key = secrets.token_bytes(32)
        for version, value in ((3, key), (4, secrets.token_bytes(32))):
            path = keys / f"database-v{version}.key"
            path.write_bytes(value)
            path.chmod(0o400)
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
        probe(data, False, *mode, *pins, "4")
        probe(data, False, *mode, *pins, "5")
        probe(data, False, *mode)
        probe(plain, False, *pins, "3")
        probe(plain, False, *mode, *pins, "3")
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
