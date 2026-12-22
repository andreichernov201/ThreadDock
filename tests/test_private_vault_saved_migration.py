import asyncio
import base64
import hashlib
import json
import os
import sqlite3
import struct
import subprocess
import tempfile
import time
from contextlib import closing
from dataclasses import asdict, replace
from pathlib import Path
from secrets import token_bytes
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from archive.blobs import BLOCK_BYTES, BlobRef
from archive.encrypted_blobs import EncryptedBlobs
from archive.private_vault import HPKE_KEY_PREFIX, HPKE_MAGIC, RecordRef, VaultKeyPair
from archive.private_vault_pairs import PairAnswers, PairedVaultEnrollment
from prototypes.private_vault.age_sealer import AgeSealer
from prototypes.private_vault.rehearsal import NOW, actor
from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA, SQLiteVaultStore

MARKER = b"synthetic authenticated saved media, not a Telegram resource\n"


class SavedMigrationTests(IsolatedAsyncioTestCase):
    def setUp(self):
        if os.name != "posix" or not (age_path := os.environ.get("VAULT_AGE")):
            self.skipTest("Set VAULT_AGE to official age 1.4 with age-keygen beside it on POSIX")
        try:
            from cryptography.exceptions import InvalidTag
            from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
            from cryptography.hazmat.primitives.hpke import AEAD, KDF, KEM, Suite

            from prototypes.private_vault import migration_saved_bytes as migration
            from prototypes.private_vault.hpke_sealer import HpkeSealer
            from prototypes.private_vault.migration_fixture import protected_source
        except ImportError:
            self.skipTest("SQLCipher or PyCA with HPKE is not installed")
        self.migration = migration
        self.invalid_tag = InvalidTag
        self.suite = Suite(KEM.X25519, KDF.HKDF_SHA256, AEAD.AES_128_GCM)
        self.age = AgeSealer(Path(age_path).resolve(strict=True))
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name).resolve()
        source_root = self.root / "source-only"
        source_root.mkdir(mode=0o700)
        self.source = source_root / "archive.sqlite3"
        self.cipher = protected_source(self.source)
        self.blobs = EncryptedBlobs(source_root, 1, token_bytes(32))
        self.target = self.root / "inactive-candidate"
        self.size = int(os.environ.get("VAULT_SAVED_FIXTURE_BYTES", 2 * BLOCK_BYTES + 37))
        self.digest = hashlib.sha256()
        self.make_saved_media()
        self.snapshot = migration.source_fingerprint(self.source)

        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(EXPERIMENT_SCHEMA)
        self.store = SQLiteVaultStore(self.db)
        self.enrollment = PairedVaultEnrollment(self.store, HpkeSealer(), self.age)
        client = self.root / "client-only"
        client.mkdir(mode=0o700)
        self.identities = {owner: client / f"owner{owner}.age-key" for owner in (1, 2)}
        self.record_keys = {owner: X25519PrivateKey.generate() for owner in (1, 2)}
        self.grants = tuple(self.enroll(owner) for owner in (1, 2))

    def make_saved_media(self):
        def chunks():
            pattern = (MARKER * (BLOCK_BYTES // len(MARKER) + 1))[:BLOCK_BYTES]
            for offset in range(0, self.size, BLOCK_BYTES):
                block = pattern[: self.size - offset]
                self.digest.update(block)
                yield block

        with closing(self.cipher.open_existing(self.source)) as db:
            row = db.execute("SELECT id FROM archive_media WHERE owner_id=1").fetchone()
            self.ref = BlobRef(1, row[0], self.size)
            saved = self.blobs.write_stream(self.ref, chunks())
            with db:
                db.execute(
                    "UPDATE archive_media SET size=?,status='ready',local_path=? WHERE id=?",
                    (saved.size, saved.relative, self.ref.identifier),
                )
        self.old_blob = self.blobs.encrypted_path(self.ref)
        self.expected_blob_sha = self.blob_sha()

    def blob_sha(self):
        with self.old_blob.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()

    def command(self, executable, *args, data=b"", check=True):
        return subprocess.run(
            [str(executable), *map(str, args)],
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={},
            check=check,
            timeout=10,
        )

    def decrypt(self, owner, envelope, info):
        self.assertTrue(envelope.startswith(HPKE_MAGIC))
        return json.loads(self.suite.decrypt(envelope[len(HPKE_MAGIC) :], self.record_keys[owner], info=info))

    def enroll(self, owner):
        executable = self.age.executable.with_name("age-keygen")
        identity = self.identities[owner]
        self.command(executable, "-o", identity)
        age_public = self.command(executable, "-y", identity).stdout.decode("ascii").strip()
        public = self.record_keys[owner].public_key().public_bytes_raw()
        pair = VaultKeyPair(HPKE_KEY_PREFIX + base64.urlsafe_b64encode(public).decode("ascii").rstrip("="), age_public)
        session = actor(owner, "saved-migration")
        challenge = self.enrollment.begin_enrollment(session, pair, now=NOW)
        record = self.decrypt(owner, challenge.record_ciphertext, challenge.ref.seal_info("record"))
        media = json.loads(
            self.command(self.age.executable, "-d", "-i", identity, data=challenge.attachment_ciphertext).stdout
        )
        self.assertEqual((record["role"], media["role"]), ("record", "attachment"))
        self.assertEqual(record["ref"], media["ref"])
        proof = self.enrollment.confirm(
            session,
            challenge.ref.scope.challenge_id,
            "enroll",
            PairAnswers(record["answer"], media["answer"]),
            now=NOW,
        )
        self.enrollment.set_capture(
            session, expected_epoch=0, enabled=True, retention_seconds=60, proof_id=proof.challenge_id, now=NOW
        )
        approval = self.migration.SavedBlobApproval(self.ref, self.expected_blob_sha)
        return self.migration.SavedMigrationConsent(
            session,
            self.store.paired_recipients_for_capture(owner),
            self.snapshot,
            60,
            (approval,) if owner == 1 else (),
        )

    async def run_migration(self, **overrides):
        overrides = {
            "cipher": self.cipher,
            "source_sha256": self.snapshot,
            "source_blobs": self.blobs,
            "consents": self.grants,
            "enrollment": self.store,
            "age": self.age,
            "routing_key": b"m" * 32,
            "clock": lambda: NOW,
        } | overrides
        return await self.migration.migrate_saved_bytes_rehearsal(self.source, self.target, **overrides)

    def verify_no_candidate(self):
        self.assertFalse(self.target.exists())
        self.assertEqual(list(self.root.glob(".vault-migration-saved-*")), [])

    def local_records(self):
        database = self.target / self.migration.DATABASE
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            for row in db.execute(
                """SELECT vault_id,record_id,key_epoch,consent_epoch,recipient_fingerprint,expires_at,ciphertext
                   FROM migration_records"""
            ):
                yield RecordRef(*row[:6]), row[6]

    def read_media(self, file):
        launch = [str(self.age.executable), "-d", "-i", str(self.identities[1]), str(file)]
        with subprocess.Popen(launch, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env={}) as child:
            with child.stdout as stream:
                size = struct.unpack(">I", stream.read(4))[0]
                header = json.loads(stream.read(size))
                digest = hashlib.sha256()
                count = 0
                for chunk in iter(lambda: stream.read(BLOCK_BYTES), b""):
                    count += len(chunk)
                    digest.update(chunk)
            self.assertEqual(child.wait(timeout=10), 0)
        return header, count, digest.hexdigest()

    def scan_no_plaintext(self, files):
        markers = (
            MARKER,
            b"fixture-file-token-1",
            b"fixture-unique-1",
            b"synthetic-1.txt",
            b"Updated synthetic archive version",
            b"synthetic ordinary message outside retained",
            b"synthetic source owner never selected",
        )
        for path in files:
            if not path.is_file():
                continue
            with path.open("rb") as stream:
                previous = b""
                for block in iter(lambda: stream.read(1024**2), b""):
                    self.assertTrue(all(marker not in previous + block for marker in markers), path.name)
                    previous = block[-max(map(len, markers)) :]

    async def test_real_saved_bytes_versions_dispositions_and_two_client_slots(self):
        original = AgeSealer.seal_stream

        async def inspect(age, *args, **kwargs):
            result = await original(age, *args, **kwargs)
            staged = list(self.root.glob(".vault-migration-saved-*/bundle"))
            self.assertEqual(len(staged), 1)
            self.assertTrue(list(staged[0].rglob("*.part")))
            self.scan_no_plaintext(staged[0].rglob("*"))
            self.assertFalse(self.target.exists())
            return result

        started = time.perf_counter()
        with patch.object(AgeSealer, "seal_stream", inspect):
            receipt = await self.run_migration()
        if os.environ.get("VAULT_SAVED_FIXTURE_BYTES"):
            print(f"saved-stream bytes={self.size} migrate_seconds={time.perf_counter() - started:.3f}")
        self.assertEqual(self.migration.source_fingerprint(self.source), self.snapshot)
        self.assertEqual(self.blob_sha(), self.expected_blob_sha)
        self.assertEqual((self.target.stat().st_mode & 0o777, len(receipt.objects)), (0o700, 1))
        self.assertEqual([scope.counts.versions for scope in receipt.records.scopes], [2, 1])
        self.assertEqual(receipt.records.scopes[1].excluded_unretained.media_metadata, 1)
        manifest = json.loads((self.target / self.migration.RECEIPT).read_bytes())
        self.assertEqual(manifest, json.loads(json.dumps({"format": self.migration.FORMAT, **asdict(receipt)})))
        self.assertEqual(
            receipt.database_sha256, self.migration.source_fingerprint(self.target / self.migration.DATABASE)
        )
        (saved,) = receipt.objects
        sealed = self.target / self.migration.OBJECTS / saved.object_name
        self.assertNotEqual(
            saved.ref.recipient_fingerprint,
            self.grants[0].pair.record.record_ref(saved.ref.record_id, saved.ref.expires_at).recipient_fingerprint,
        )
        header, length, digest = self.read_media(sealed)
        self.assertEqual(header["ref"], asdict(saved.ref))
        self.assertEqual(
            (header["media"]["parent_id"], header["media"]["protected"], header["media"]["ephemeral"]),
            (saved.parent_id, True, True),
        )
        self.assertEqual((length, digest), (self.size, self.digest.hexdigest()))
        wrong = self.command(self.age.executable, "-d", "-i", self.identities[2], sealed, check=False)
        self.assertNotEqual(wrong.returncode, 0)
        self.assertEqual(wrong.stdout, b"")
        latest = None
        for ref, envelope in self.local_records():
            if ref.vault_id != saved.ref.vault_id:
                self.assertEqual(self.decrypt(2, envelope, ref.seal_info(2))["capture"]["owner_id"], 2)
                continue
            with self.assertRaises((ValueError, self.invalid_tag)):
                self.decrypt(2, envelope, ref.seal_info(1))
            self.assertEqual(ref.expires_at, saved.ref.expires_at)
            payload = self.decrypt(1, envelope, ref.seal_info(1))["capture"]["payload"]
            self.assertTrue(payload["protected"] and payload["ephemeral"])
            if ref.record_id == saved.parent_id:
                latest = payload
                (media,) = payload["legacy_import"]["media_metadata"]
                self.assertTrue(media["copied_bytes"] and media["protected"] and media["ephemeral"])
                self.assertEqual(media["attachment_record_id"], saved.ref.record_id)
        self.assertIsNotNone(latest)
        self.assertEqual(latest["legacy_import"]["position_from_latest"], 0)
        self.scan_no_plaintext(self.target.rglob("*"))

    async def test_invalid_last_legacy_block_rejects_even_with_matching_approved_digest(self):
        with self.old_blob.open("r+b") as stream:
            stream.seek(-1, os.SEEK_END)
            tail = stream.read(1)
            stream.seek(-1, os.SEEK_END)
            stream.write(bytes([tail[0] ^ 1]))
        after = self.blob_sha()
        changed = replace(self.grants[0].blobs[0], ciphertext_sha256=after)
        grant = replace(self.grants[0], blobs=(changed,))
        with patch.object(self.migration.CiphertextFiles, "install") as install:
            with self.assertRaisesRegex(self.migration.MigrationRefused, "could not be verified"):
                await self.run_migration(consents=(grant, self.grants[1]))
            install.assert_not_called()
        self.verify_no_candidate()
        self.assertEqual(self.blob_sha(), after)
        self.assertEqual(self.migration.source_fingerprint(self.source), self.snapshot)

    async def test_missing_size_mismatch_and_wrong_inventory_digest_are_refused(self):
        wrong = replace(self.grants[0].blobs[0], ciphertext_sha256="b" * 64)
        with patch.object(AgeSealer, "seal_stream") as age:
            with self.assertRaisesRegex(self.migration.MigrationRefused, "approved ciphertext inventory"):
                await self.run_migration(consents=(replace(self.grants[0], blobs=(wrong,)),))
            with self.old_blob.open("ab") as stream:
                stream.write(b"x")
            with self.assertRaisesRegex(self.migration.MigrationRefused, "ciphertext length"):
                await self.run_migration()
            self.old_blob.unlink()
            with self.assertRaises(self.migration.MigrationRefused):
                await self.run_migration()
            age.assert_not_called()
        self.verify_no_candidate()

    async def test_selection_rejects_remote_only_even_with_valid_approval(self):
        with closing(self.cipher.open_existing(self.source)) as db, db:
            db.execute("UPDATE archive_media SET status='remote',local_path=NULL WHERE id=?", (self.ref.identifier,))
        snapshot = self.migration.source_fingerprint(self.source)
        grants = tuple(replace(grant, source_sha256=snapshot) for grant in self.grants)
        with self.assertRaisesRegex(self.migration.MigrationRefused, "without verified local saved bytes"):
            await self.run_migration(source_sha256=snapshot, consents=grants)
        self.verify_no_candidate()

    async def test_legacy_path_must_match_canonical_owner_and_object(self):
        with closing(self.cipher.open_existing(self.source)) as db, db:
            db.execute(
                "UPDATE archive_media SET local_path=? WHERE id=?",
                ("blobs/2/" + self.ref.identifier, self.ref.identifier),
            )
        source = self.migration.source_fingerprint(self.source)
        grants = tuple(replace(grant, source_sha256=source) for grant in self.grants)
        with self.assertRaisesRegex(self.migration.MigrationRefused, "does not match the archive reference"):
            await self.run_migration(source_sha256=source, consents=grants)
        self.verify_no_candidate()

    async def test_approval_pair_or_blob_owner_cannot_be_substituted(self):
        first, second = self.grants
        with self.assertRaisesRegex(self.migration.MigrationRefused, "approved owner"):
            replace(second, blobs=first.blobs)
        with self.assertRaisesRegex(self.migration.MigrationRefused, "approved owner"):
            await self.run_migration(consents=(replace(first, pair=second.pair),))
        with self.assertRaisesRegex(self.migration.MigrationRefused, "does not cover"):
            await self.run_migration(consents=(replace(first, blobs=()),))
        self.verify_no_candidate()

    async def test_source_checked_again_after_seal(self):
        original = AgeSealer.seal_stream

        async def change_after(age, *args, **kwargs):
            result = await original(age, *args, **kwargs)
            with self.old_blob.open("r+b") as stream:
                tail = stream.read(1)
                stream.seek(0)
                stream.write(bytes([tail[0] ^ 1]))
            return result

        with patch.object(AgeSealer, "seal_stream", change_after):
            with self.assertRaisesRegex(self.migration.MigrationRefused, "approved ciphertext inventory"):
                await self.run_migration()
        self.verify_no_candidate()

    async def test_pause_between_seal_and_publication_refuses_entire_bundle(self):
        original = AgeSealer.seal_stream
        consents = list(self.grants)

        async def pause_after(age, *args, **kwargs):
            result = await original(age, *args, **kwargs)
            self.enrollment.set_capture(
                self.grants[0].actor, expected_epoch=1, enabled=False, retention_seconds=None, proof_id=None, now=NOW
            )
            consents.clear()
            return result

        with patch.object(AgeSealer, "seal_stream", pause_after):
            with self.assertRaisesRegex(self.migration.MigrationRefused, "approved owner"):
                await self.run_migration(consents=consents)
        self.verify_no_candidate()
        self.assertEqual(self.blob_sha(), self.expected_blob_sha)

    async def test_cancel_between_seal_and_publication_sweeps_hidden_candidate(self):
        reached = asyncio.Event()
        original = AgeSealer.seal_stream

        async def pause_before_receipt(age, *args, **kwargs):
            await original(age, *args, **kwargs)
            reached.set()
            await asyncio.Future()

        with patch.object(AgeSealer, "seal_stream", pause_before_receipt):
            task = asyncio.create_task(self.run_migration())
            try:
                await asyncio.wait_for(reached.wait(), timeout=12)
                self.assertFalse(self.target.exists())
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.verify_no_candidate()

    async def test_destination_reserved_anew_and_never_overwritten(self):
        self.target.mkdir()
        foreign = self.target / "keep"
        foreign.write_bytes(b"fixture-owned")
        with self.assertRaises(self.migration.MigrationRefused):
            await self.run_migration()
        self.assertEqual(foreign.read_bytes(), b"fixture-owned")
        foreign.unlink()
        self.target.rmdir()
        with patch.object(self.migration.os, "replace", side_effect=OSError):
            with self.assertRaises(self.migration.MigrationRefused):
                await self.run_migration()
        self.verify_no_candidate()
