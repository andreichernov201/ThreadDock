import sqlite3
import tempfile
from contextlib import closing, nullcontext
from dataclasses import replace
from pathlib import Path
from unittest import TestCase

from prototypes.private_vault.attachment_store import CiphertextFiles
from prototypes.private_vault.backup import DATABASE, VaultBackupError, backup_stopped, restore_paused
from prototypes.private_vault.rehearsal import NOW, FixtureAuthorWitness
from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA, SQLiteVaultStore

KEY = b"f" * 32


class PrivateVaultAuthorBackupTests(TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.db = sqlite3.connect(self.root / "source.sqlite3")
        self.addCleanup(self.db.close)
        self.db.executescript(EXPERIMENT_SCHEMA)
        self.store = SQLiteVaultStore(self.db, author_key=KEY)
        self.store.initialize_author_policy()
        self.store.change_author_policy(70, excluded=True, expected_revision=0, now=NOW)
        self.store.change_author_policy(71, excluded=True, expected_revision=0, now=NOW + 1)
        self.witness = FixtureAuthorWitness(self.root / "independent-author.sqlite3")
        self.checkpoint = self.witness.record(self.store.author_checkpoint())
        self.files = CiphertextFiles(self.root / "source-objects")
        self.backup = self.root / "sealed-backup"
        self.restored = self.root / "restored-copy"

    def save(self, *, author_key=KEY):
        return backup_stopped(
            self.db,
            self.files,
            self.backup,
            applied_erasure=self.checkpoint,
            erasure_fence=self.witness.fence,
            author_key=author_key,
        )

    def test_requires_matching_author_routing_key_even_with_trusted_receipts(self):
        for bad in (None, b"x" * 32):
            with self.subTest(key_present=bad is not None), self.assertRaisesRegex(VaultBackupError, "author history"):
                self.save(author_key=bad)
            self.assertFalse(self.backup.exists())
        digest = self.save()
        for bad in (None, b"x" * 32):
            with self.subTest(key_present=bad is not None), self.assertRaisesRegex(VaultBackupError, "author history"):
                restore_paused(
                    self.backup,
                    self.restored,
                    trusted_digest=digest,
                    erasure_fence=self.witness.fence,
                    author_key=bad,
                )
            self.assertFalse(self.restored.exists())
        restore_paused(
            self.backup,
            self.restored,
            trusted_digest=digest,
            erasure_fence=self.witness.fence,
            author_key=KEY,
        )
        with closing(sqlite3.connect(self.restored / DATABASE)) as db:
            reopened = SQLiteVaultStore(db, author_key=KEY)
            reopened.verify_author_checkpoint(self.store.author_checkpoint())
            self.assertTrue(reopened.author_status(71).excluded)

    def test_current_head_does_not_hide_corruption_of_an_earlier_decision(self):
        head = self.store.author_checkpoint()
        with self.db:
            self.db.execute(
                "UPDATE private_vault_author_changes SET blocked_through=blocked_through+1 WHERE revision=1"
            )
        self.assertEqual(self.store.author_checkpoint(), head)
        with self.assertRaisesRegex(VaultBackupError, "history differs"):
            self.save()
        self.assertFalse(self.backup.exists())

    def test_cannot_use_generic_authority_for_an_author_controlled_store(self):
        generic = replace(self.checkpoint, authority="external")
        with self.assertRaisesRegex(VaultBackupError, "history differs"):
            backup_stopped(
                self.db,
                self.files,
                self.backup,
                applied_erasure=generic,
                erasure_fence=lambda: nullcontext(generic),
            )
        self.assertFalse(self.backup.exists())

    def test_fresh_authenticated_witness_rejects_old_intact_backup(self):
        digest = self.save()
        self.store.change_author_policy(72, excluded=True, expected_revision=0, now=NOW + 2)
        newer = self.witness.record(self.store.author_checkpoint())
        self.assertEqual(newer.sequence, self.checkpoint.sequence + 1)
        with self.assertRaisesRegex(VaultBackupError, "Erasure ledger"):
            restore_paused(
                self.backup,
                self.restored,
                trusted_digest=digest,
                erasure_fence=self.witness.fence,
                author_key=KEY,
            )
        self.assertFalse(self.restored.exists())
