import hashlib
import json
import os
import sqlite3
import tempfile
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from unittest import TestCase

from archive.private_vault import SealedRecord
from archive.private_vault_enrollment import VaultAccessDenied
from archive.private_vault_media import CiphertextFile
from prototypes.private_vault.age_sealer import AGE_MAGIC
from prototypes.private_vault.attachment_store import CiphertextFiles, StagedAttachment, StoredAttachment
from prototypes.private_vault.backup import (
    DATABASE,
    MANIFEST,
    OBJECTS,
    RESTORE_RECEIPT,
    ErasureCheckpoint,
    VaultBackupError,
    _inventory,
    _schema,
    backup_stopped,
    restore_paused,
)
from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA, LEGACY_SCHEMA, SQLiteVaultStore
from prototypes.private_vault.timeline_index import consistent, upgrade_order

NOW = 1760000000
PROOF_DIGEST = hashlib.sha256(b"fixture-grant-digest-never-store").digest()


class PrivateVaultBackupTests(TestCase):
    schema = EXPERIMENT_SCHEMA

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source = sqlite3.connect(self.root / "source.sqlite3")
        self.addCleanup(self.source.close)
        self.source.execute("PRAGMA journal_mode=WAL")
        self.source.executescript(self.schema)
        self.store = SQLiteVaultStore(self.source)
        self.files = CiphertextFiles(self.root / "source-objects")
        self.bundle = self.root / "sealed-backup"
        self.restored = self.root / "restored-fixture"
        self.checkpoint = ErasureCheckpoint(uuid.uuid4().hex, 7, "a" * 64)
        self.records, self.attachments = {}, {}
        for owner in (1, 2):
            self.store.ensure(owner)
            with self.source:
                self.source.execute(
                    """UPDATE private_vaults SET public_key=?, key_epoch=1, consent_epoch=1,
                       capture_enabled=1, retention_seconds=90 WHERE owner_id=?""",
                    (f"synthetic-recipient-{owner}", owner),
                )
            recipient = self.store.recipient_for_capture(owner)
            parent = recipient.record_ref(uuid.uuid4().hex, NOW + 80)
            record = SealedRecord(parent, AGE_MAGIC + hashlib.sha256(f"record-fixture-{owner}".encode()).digest())
            self.store.append(record, now=NOW)
            self.records[owner] = record
            payload = AGE_MAGIC + hashlib.sha256(f"attachment-fixture-{owner}".encode()).digest()
            attachment = StoredAttachment(
                recipient.record_ref(uuid.uuid4().hex, NOW + 50),
                parent.record_id,
                CiphertextFile(len(payload), hashlib.sha256(payload).hexdigest()),
            )
            stage = self.files.root / f"stage-{uuid.uuid4().hex}.part"
            stage.touch(mode=0o600)
            stage.write_bytes(payload)
            self.store.append_attachment(StagedAttachment(attachment, stage), self.files, now=NOW)
            stage.unlink()
            self.attachments[owner] = attachment
        with self.source:
            self.source.execute(
                """INSERT INTO private_vault_challenges(
                   challenge_id,owner_id,session_hash,vault_id,purpose,key_epoch,consent_epoch,public_key,
                   expires_at,proof_digest,confirmed_key_epoch) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    "fixture-old-grant",
                    1,
                    "1" * 64,
                    self.records[1].ref.vault_id,
                    "recover",
                    1,
                    1,
                    "synthetic-recipient-1",
                    NOW + 40,
                    PROOF_DIGEST,
                    1,
                ),
            )

    def save(self):
        return backup_stopped(
            self.source,
            self.files,
            self.bundle,
            applied_erasure=self.checkpoint,
            erasure_fence=lambda: nullcontext(self.checkpoint),
        )

    def verify(self, digest, fence=None):
        return restore_paused(
            self.bundle,
            self.restored,
            trusted_digest=digest,
            erasure_fence=fence if fence is not None else lambda: nullcontext(self.checkpoint),
        )

    def test_inventory_complete_and_restore_pauses_without_changing_source(self):
        digest = self.save()
        manifest = json.loads((self.bundle / MANIFEST).read_bytes())
        self.assertEqual(len(manifest["vaults"]), 2)
        self.assertEqual(len(manifest["objects"]), 2)
        self.assertTrue(all(vault["records"] == vault["attachments"] == 1 for vault in manifest["vaults"]))
        self.assertNotIn(PROOF_DIGEST, (self.bundle / DATABASE).read_bytes())
        with sqlite3.connect(self.bundle / DATABASE) as backup:
            self.addCleanup(backup.close)
            self.assertEqual(backup.execute("SELECT count(*) FROM private_vault_challenges").fetchone()[0], 0)
            self.assertEqual(backup.execute("SELECT sum(capture_enabled) FROM private_vaults").fetchone()[0], 0)

        inventory = self.verify(digest)
        self.assertEqual(len(inventory.attachments), 2)
        self.assertEqual(json.loads((self.restored / RESTORE_RECEIPT).read_bytes())["source"], digest)
        with sqlite3.connect(self.restored / DATABASE) as db:
            self.addCleanup(db.close)
            repaired = SQLiteVaultStore(db)
            restored_files = CiphertextFiles(self.restored / OBJECTS)
            self.assertEqual(db.execute("SELECT count(*) FROM private_vault_challenges").fetchone()[0], 0)
            for owner, record in self.records.items():
                attachment = self.attachments[owner]
                state = repaired.status(owner)
                self.assertFalse(state.capture_enabled)
                self.assertEqual((state.key_epoch, state.consent_epoch, state.retention_seconds), (1, 3, 90))
                self.assertEqual(state.public_key, f"synthetic-recipient-{owner}")
                self.assertEqual(repaired.get(owner, record.ref.record_id, now=NOW), record)
                self.assertEqual(repaired.get_attachment(owner, attachment.ref.record_id, now=NOW), attachment)
                self.assertIsNone(repaired.get(3 - owner, record.ref.record_id, now=NOW))
                self.assertIsNone(repaired.get_attachment(3 - owner, attachment.ref.record_id, now=NOW))
                self.assertIsNone(repaired.recipient_for_capture(owner))
                restored_files.verify(attachment)
                with self.assertRaises(VaultAccessDenied):
                    repaired.append(record, now=NOW)
        self.assertIsNotNone(self.store.recipient_for_capture(1))
        self.assertEqual(self.source.execute("SELECT count(*) FROM private_vault_challenges").fetchone()[0], 1)

    def test_additive_schema_preserves_exact_053_fixture_and_repeats_safely(self):
        # The canonical 0.5.3 source schema was independently read from its pinned
        # checkout. Preserve the old model and every original table/byte.
        predecessor = PrivateVaultBackupTests()
        predecessor.schema = LEGACY_SCHEMA
        self.addCleanup(predecessor.doCleanups)
        predecessor.setUp()
        database = predecessor.source
        self.assertEqual(
            hashlib.sha256(json.dumps(_schema(database), separators=(",", ":")).encode()).hexdigest(),
            "53f5d0ac9303c748fbff13e3b21d8d7b9df09f37bbe8bfc0f9eed9379cc48e56",
        )
        before = _inventory(database)
        tables = ("private_vault_records_v2", "private_vault_attachments", "private_vaults")
        values = {name: [tuple(row) for row in database.execute(f"SELECT * FROM {name}")] for name in tables}
        files = {path.name: path.read_bytes() for path in predecessor.files.root.iterdir()}
        for _ in range(2):
            upgrade_order(database)
            self.assertTrue(consistent(database))
            self.assertEqual(_inventory(database), before)
            for name in tables:
                self.assertEqual([tuple(row) for row in database.execute(f"SELECT * FROM {name}")], values[name])
        self.assertEqual({path.name: path.read_bytes() for path in predecessor.files.root.iterdir()}, files)
        self.assertEqual(
            database.execute("SELECT sum(bytes) FROM private_vault_media_usage").fetchone()[0],
            sum(item.receipt.size for item in before.attachments),
        )
        self.assertEqual(database.execute("SELECT count(*) FROM private_vault_media_thumbs").fetchone()[0], 0)

    def test_refuses_to_stamp_an_old_source_with_a_new_erasure_head(self):
        stale = replace(self.checkpoint, sequence=6)
        with self.assertRaisesRegex(VaultBackupError, "Erasure ledger"):
            backup_stopped(
                self.source,
                self.files,
                self.bundle,
                applied_erasure=stale,
                erasure_fence=lambda: nullcontext(self.checkpoint),
            )
        self.assertFalse(self.bundle.exists())

    def test_refuses_open_write_transaction(self):
        self.source.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaisesRegex(VaultBackupError, "writer has not stopped"):
                self.save()
        finally:
            self.source.rollback()
        self.assertFalse(self.bundle.exists())

    def test_refuses_missing_or_advanced_independent_evidence(self):
        digest = self.save()
        for options in (
            {},
            {"trusted_digest": digest},
            {"trusted_digest": "0" * 64, "erasure_fence": lambda: nullcontext(self.checkpoint)},
            {"trusted_digest": digest, "erasure_fence": lambda: nullcontext(replace(self.checkpoint, sequence=8))},
            {"trusted_digest": digest, "erasure_fence": lambda: nullcontext(replace(self.checkpoint, sequence=6))},
            {
                "trusted_digest": digest,
                "erasure_fence": lambda: nullcontext(replace(self.checkpoint, head_digest="b" * 64)),
            },
            {
                "trusted_digest": digest,
                "erasure_fence": lambda: nullcontext(replace(self.checkpoint, lineage=uuid.uuid4().hex)),
            },
        ):
            with self.subTest(options=tuple(options)), self.assertRaises(VaultBackupError):
                restore_paused(self.bundle, self.restored, **options)
            self.assertFalse(self.restored.exists())

    def test_refuses_if_erasure_advances_during_copy(self):
        digest = self.save()
        heads = iter((self.checkpoint, replace(self.checkpoint, sequence=8)))

        @contextmanager
        def fence():
            yield next(heads)

        with self.assertRaisesRegex(VaultBackupError, "Erasure ledger"):
            self.verify(digest, fence)
        self.assertFalse(self.restored.exists())

    def test_missing_copied_attachment_and_extra_file_fail_before_publication(self):
        digest = self.save()
        target = self.bundle / OBJECTS / self.attachments[1].object_name
        payload = target.read_bytes()
        target.unlink()
        with self.assertRaisesRegex(VaultBackupError, "inventory"):
            self.verify(digest)
        self.assertFalse(self.restored.exists())
        target.touch(mode=0o600)
        target.write_bytes(payload)
        extra = self.bundle / OBJECTS / "orphan.age"
        extra.touch(mode=0o600)
        with self.assertRaisesRegex(VaultBackupError, "inventory"):
            self.verify(digest)
        self.assertFalse(self.restored.exists())

    def test_same_size_corruption_of_database_or_attachment_is_refused(self):
        digest = self.save()
        for path in (self.bundle / DATABASE, self.bundle / OBJECTS / self.attachments[2].object_name):
            saved = path.read_bytes()
            path.write_bytes(saved[:-1] + bytes([saved[-1] ^ 1]))
            with self.subTest(name=path.name), self.assertRaisesRegex(VaultBackupError, "digest changed"):
                self.verify(digest)
            self.assertFalse(self.restored.exists())
            path.write_bytes(saved)

    def test_trusted_but_inconsistent_inventory_is_refused(self):
        self.save()
        path = self.bundle / MANIFEST
        manifest = json.loads(path.read_bytes())
        manifest["vaults"][0]["records"] = 0
        changed = json.dumps(manifest, separators=(",", ":"), sort_keys=True).encode("ascii")
        path.write_bytes(changed)
        with self.assertRaisesRegex(VaultBackupError, "inventory differs"):
            self.verify(hashlib.sha256(changed).hexdigest())
        self.assertFalse(self.restored.exists())

    def test_refuses_incomplete_bundle_and_never_overwrites_a_destination(self):
        digest = self.save()
        self.restored.mkdir(mode=0o700)
        with self.assertRaisesRegex(VaultBackupError, "destination already exists"):
            self.verify(digest)
        self.assertEqual(list(self.restored.iterdir()), [])
        with self.assertRaisesRegex(VaultBackupError, "destination already exists"):
            self.save()
        self.restored.rmdir()
        (self.bundle / MANIFEST).unlink()
        with self.assertRaisesRegex(VaultBackupError, "inventory"):
            self.verify(digest)
        self.assertFalse(self.restored.exists())

    def test_refuses_source_missing_attachment_or_cross_tenant_reference(self):
        damaged = self.files.root / self.attachments[1].object_name
        payload = damaged.read_bytes()
        damaged.unlink()
        with self.assertRaisesRegex(VaultBackupError, "inventory"):
            self.save()
        self.assertFalse(self.bundle.exists())
        damaged.touch(mode=0o600)
        damaged.write_bytes(payload)
        self.source.execute("PRAGMA foreign_keys=OFF")
        with self.source:
            self.source.execute(
                "UPDATE private_vault_attachments SET parent_id=? WHERE vault_id=?",
                (self.records[2].ref.record_id, self.records[1].ref.vault_id),
            )
        with self.assertRaisesRegex(VaultBackupError, "SQLite checks"):
            self.save()
        self.assertFalse(self.bundle.exists())

    def test_prototype_only_and_no_unsealed_source_object(self):
        self.source.execute("CREATE TABLE unrelated (body TEXT NOT NULL)")
        with self.assertRaisesRegex(VaultBackupError, "experimental"):
            self.save()
        self.assertFalse(self.bundle.exists())
        self.source.execute("DROP TABLE unrelated")
        target = self.files.root / self.attachments[1].object_name
        unsealed = b"ordinary but indexed fixture"
        target.write_bytes(unsealed)
        with self.source:
            self.source.execute(
                "UPDATE private_vault_attachments SET ciphertext_size=?,ciphertext_sha256=? WHERE vault_id=?",
                (len(unsealed), hashlib.sha256(unsealed).hexdigest(), self.records[1].ref.vault_id),
            )
        with self.assertRaisesRegex(VaultBackupError, "timeline index differs"):
            self.save()
        # Isolate the older content validator from the new independent quota check:
        # even if both metadata and the quota agree, unsealed file bytes are refused.
        with self.source:
            self.source.execute(
                "UPDATE private_vault_media_usage SET bytes=? WHERE vault_id=?",
                (len(unsealed), self.records[1].ref.vault_id),
            )
        with self.assertRaisesRegex(VaultBackupError, "sealed private attachment"):
            self.save()
        self.assertFalse(self.bundle.exists())

    def test_refuses_symlinked_object(self):
        if os.name != "posix":
            self.skipTest("Unprivileged symlinks are not available on all test computers")
        digest = self.save()
        name = self.attachments[1].object_name
        target = self.bundle / OBJECTS / name
        target.unlink()
        target.symlink_to(self.files.root / name)
        with self.assertRaisesRegex(VaultBackupError, "regular private vault file"):
            self.verify(digest)
        self.assertFalse(self.restored.exists())
