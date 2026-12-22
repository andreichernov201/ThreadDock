"""Synthetic stopped-store erasure, process death, and independent restore evidence."""

import hashlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, nullcontext
from dataclasses import replace
from functools import partial
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from archive.private_vault import AGE_MAGIC, SealedRecord
from archive.private_vault_enrollment import VaultEnrollment
from archive.private_vault_media import CiphertextFile
from prototypes.private_vault.attachment_store import CiphertextFiles, StagedAttachment, StoredAttachment
from prototypes.private_vault.author_policy import AuthorLedger
from prototypes.private_vault.backup import (
    DATABASE,
    ErasureCheckpoint,
    VaultBackupError,
    backup_stopped,
    restore_paused,
)
from prototypes.private_vault.erasure_authority import (
    WITNESS_FILE,
    AuthenticatedIntent,
    ErasureAuthorityError,
    ErasureIntent,
    SQLiteErasureWitness,
)
from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA, SQLiteVaultStore
from tests.test_private_vault_enrollment import NOW, FixtureSealer, session

AUTHOR_KEY = b"A" * 32
WITNESS_KEY = b"W" * 32
ERASED_AUTHOR = 900123456789012
OTHER_AUTHOR = 800987654321098
RETENTION = 100


class ErasureAuthorityTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.archive = self.private("archive")
        self.witness_dir = self.private("witness")
        self.output = self.private("copies")
        self.db_path = self.archive / "fixture.sqlite3"
        self.db = sqlite3.connect(self.db_path)
        self.addCleanup(self.db.close)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(EXPERIMENT_SCHEMA)
        self.store = SQLiteVaultStore(self.db, author_key=AUTHOR_KEY)
        self.store.initialize_author_policy()
        self.files = CiphertextFiles(self.archive / "objects")
        self.lineage = uuid4().hex
        self.witness = self.new_witness()
        self.witness.bootstrap_stopped(self.db, author_key=AUTHOR_KEY)

    def private(self, name):
        path = self.root / name
        path.mkdir(mode=0o700)
        return path

    def new_witness(self, root=None, key=WITNESS_KEY):
        return SQLiteErasureWitness(root or self.witness_dir, self.archive, lineage=self.lineage, authority_key=key)

    def head(self):
        with self.witness.fence() as head:
            return head

    def enable(self, owner):
        sealer = FixtureSealer()
        enrollment = VaultEnrollment(self.store, sealer)
        who = session(owner, ttl=1000)
        challenge = enrollment.begin_enrollment(who, f"synthetic-recipient-{owner}", now=NOW)
        proof = enrollment.confirm(who, challenge.ref.challenge_id, "enroll", sealer.answer(challenge), now=NOW)
        enrollment.set_capture(
            who, expected_epoch=0, enabled=True, retention_seconds=RETENTION, proof_id=proof.challenge_id, now=NOW
        )

    def record(self, owner, sender, sent_at, *, attachment=True):
        recipient = self.store.recipient_for_capture(owner)
        ref = recipient.record_ref(uuid4().hex, sent_at + RETENTION)
        permit = self.store.prepare_author(ref, sender, sent_at)
        sealed = SealedRecord(ref, AGE_MAGIC + b"opaque-stored-record-fixture")
        self.store.append(sealed, now=sent_at, author=permit)
        if not attachment:
            return ref.record_id, None
        data = AGE_MAGIC + hashlib.sha256(ref.record_id.encode()).digest()
        child = StoredAttachment(
            recipient.record_ref(uuid4().hex, ref.expires_at),
            ref.record_id,
            CiphertextFile(len(data), hashlib.sha256(data).hexdigest()),
        )
        stage = self.files.root / f"stage-{uuid4().hex}.part"
        stage.touch(mode=0o600)
        stage.write_bytes(data)
        self.store.append_attachment(StagedAttachment(child, stage), self.files, now=sent_at)
        stage.unlink()
        return ref.record_id, self.files.root / child.object_name

    def backup(self, name, *, head=None):
        path = self.output / name
        checkpoint = (head or self.head()).checkpoint
        digest = backup_stopped(
            self.db,
            self.files,
            path,
            applied_erasure=checkpoint,
            erasure_fence=self.witness.fence,
            author_key=AUTHOR_KEY,
        )
        return path, digest

    def restore(self, snapshot, name, *, witness=None, expected=None):
        source, digest = snapshot
        witness = witness or self.witness
        fence = partial(witness.fence, expected=expected)
        path = self.output / name
        restore_paused(source, path, trusted_digest=digest, erasure_fence=fence, author_key=AUTHOR_KEY)
        return path

    def author_intent(self, sender=ERASED_AUTHOR, *, after=0):
        ledger = AuthorLedger(self.db, AUTHOR_KEY)
        return ErasureIntent(uuid4().hex, after, "author-optout", NOW + 105, ledger.exclusion(sender), 0)

    def assert_ids(self, db, *expected):
        self.assertEqual(
            {row[0] for row in db.execute("SELECT record_id FROM private_vault_records_v2")}, set(expected)
        )

    def test_author_replay_after_intent_only_erases_all_scopes_and_old_backups_fail(self):
        for owner in (10, 20):
            self.enable(owner)
        erased1, path1 = self.record(10, ERASED_AUTHOR, NOW + 1)
        erased2, path2 = self.record(20, ERASED_AUTHOR, NOW + 1)
        kept, keep_path = self.record(20, OTHER_AUTHOR, NOW + 2)
        older = self.backup("older")
        intent = self.author_intent()
        signed = self.witness.sign(intent)
        self.assertIsNone(self.witness.enqueue(signed))
        self.assert_ids(self.db, erased1, erased2, kept)
        self.witness = self.new_witness()  # Restart, only the separately fsynced intent exists.
        with self.assertRaisesRegex(ErasureAuthorityError, "pending"):
            self.restore(older, "blocked_pending")
        receipt = self.witness.replay_stopped(self.db, self.files, author_key=AUTHOR_KEY, now=NOW + 105)
        self.assertEqual(receipt.request_id, intent.request_id)
        self.assertEqual(receipt, self.witness.enqueue(signed))
        head = self.head()
        self.assertEqual(head.checkpoint, receipt.checkpoint)
        self.assertEqual(head.author_checkpoint.revision, 1)
        self.assertEqual(head.checkpoint.sequence, 1)
        head.require_applied(self.db, AUTHOR_KEY)
        self.assertTrue(self.store.author_status(ERASED_AUTHOR).excluded)
        self.assert_ids(self.db, kept)
        self.assertFalse(path1.exists())
        self.assertFalse(path2.exists())
        self.assertTrue(keep_path.exists())
        self.assertNotIn(str(ERASED_AUTHOR).encode(), (self.witness_dir / WITNESS_FILE).read_bytes())
        with self.assertRaisesRegex(VaultBackupError, "ledger does not match"):
            self.restore(older, "blocked_older", expected=receipt.checkpoint)
        restored = self.restore(self.backup("fresh"), "fresh_paused", expected=receipt.checkpoint)
        with closing(sqlite3.connect(restored / DATABASE)) as db:
            self.assert_ids(db, kept)
            head.require_applied(db, AUTHOR_KEY)
            self.assertEqual(
                db.execute("SELECT count(*) FROM private_vaults WHERE capture_enabled!=0").fetchone()[0], 0
            )
            self.assertEqual({p.name for p in (restored / "objects").iterdir()}, {keep_path.name})

    def test_process_exit_after_archive_commit_leaves_pending_until_expiry_is_replayed(self):
        self.enable(10)
        expired, expired_file = self.record(10, OTHER_AUTHOR, NOW + 1)
        kept, keep_path = self.record(10, OTHER_AUTHOR, NOW + 80)
        older = self.backup("older_expiry")
        intent = ErasureIntent(uuid4().hex, 0, "expiry-through", NOW + 120)
        self.witness.enqueue(self.witness.sign(intent))
        code = """
import os, sqlite3, sys
from pathlib import Path
from prototypes.private_vault.attachment_store import CiphertextFiles
from prototypes.private_vault.erasure_authority import SQLiteErasureWitness
class ExitAfterArchiveCommit(CiphertextFiles):
    def reconcile_stopped(self, attachments):
        os._exit(73)
root = Path(sys.argv[1])
archive = root / 'archive'
with sqlite3.connect(archive / 'fixture.sqlite3') as db:
    db.execute('PRAGMA foreign_keys=ON')
    SQLiteErasureWitness(root / 'witness', archive, lineage=sys.argv[2], authority_key=b'W' * 32).replay_stopped(
        db, ExitAfterArchiveCommit(archive / 'objects'), author_key=b'A' * 32, now=int(sys.argv[3]))
"""
        ran = subprocess.run(
            [sys.executable, "-B", "-c", code, str(self.root), self.lineage, str(NOW + 121)],
            capture_output=True,
            check=False,
            timeout=15,
        )
        self.assertEqual(ran.returncode, 73, ran.stderr.decode())
        self.assert_ids(self.db, kept)
        self.assertTrue(expired_file.exists())
        with self.assertRaisesRegex(ErasureAuthorityError, "pending"):
            self.restore(older, "pending_expiry")
        self.witness = self.new_witness()
        receipt = self.witness.replay_stopped(self.db, self.files, author_key=AUTHOR_KEY, now=NOW + 121)
        self.assertEqual(receipt.request_id, intent.request_id)
        self.assertIsNone(self.witness.replay_stopped(self.db, self.files, author_key=AUTHOR_KEY, now=NOW + 121))
        self.assertFalse(expired_file.exists())
        self.assertEqual(self.head().expiry_through, NOW + 120)
        self.assertEqual(self.head().author_checkpoint.revision, 0)
        with self.assertRaises(VaultBackupError):
            self.restore(older, "unrestorable_expired", expected=receipt.checkpoint)
        restored = self.restore(self.backup("fresh_expiry"), "paused_expiry", expected=receipt.checkpoint)
        with closing(sqlite3.connect(restored / DATABASE)) as db:
            self.assert_ids(db, kept)
            self.assertEqual({p.name for p in (restored / "objects").iterdir()}, {keep_path.name})
            self.assertIsNone(
                db.execute("SELECT 1 FROM private_vault_records_v2 WHERE record_id=?", (expired,)).fetchone()
            )

    def test_unsupported_scope_is_durable_and_refuses_restore_instead_of_silently_acknowledging(self):
        older = self.backup("pre_unsupported")
        intent = ErasureIntent(uuid4().hex, 0, "retention-reduce", NOW + 100, scope_id=uuid4().hex)
        signed = self.witness.sign(intent)
        self.assertIsNone(self.witness.enqueue(signed))
        with self.assertRaisesRegex(ErasureAuthorityError, "not supported"):
            self.witness.replay_stopped(self.db, self.files, author_key=AUTHOR_KEY, now=NOW + 100)
        self.assertIsNone(self.witness.enqueue(signed))
        with self.assertRaisesRegex(ErasureAuthorityError, "pending"):
            self.restore(older, "blocked_retention")
        self.assertFalse((self.output / "blocked_retention").exists())
        current = self.store.author_checkpoint()
        legacy = ErasureCheckpoint(self.lineage, current.revision, current.mac.hex(), "author-v1")
        with self.assertRaisesRegex(VaultBackupError, "older erasure protocol"):
            backup_stopped(
                self.db,
                self.files,
                self.output / "no_downgrade",
                applied_erasure=legacy,
                erasure_fence=lambda: nullcontext(legacy),
                author_key=AUTHOR_KEY,
            )

    def test_missing_corrupt_wrong_key_and_valid_old_witness_cannot_bless_restore(self):
        older = self.backup("old_witness_snapshot")
        previous = self.private("previous-witness")
        shutil.copy2(self.witness_dir / WITNESS_FILE, previous / WITNESS_FILE)
        intent = ErasureIntent(uuid4().hex, 0, "expiry-through", NOW + 1)
        self.witness.enqueue(self.witness.sign(intent))
        receipt = self.witness.replay_stopped(self.db, self.files, author_key=AUTHOR_KEY, now=NOW + 1)
        with self.assertRaisesRegex(ErasureAuthorityError, "pinned latest head"):
            self.restore(older, "stale_authority", witness=self.new_witness(previous), expected=receipt.checkpoint)
        with self.assertRaises(ErasureAuthorityError):
            self.restore(older, "missing", witness=self.new_witness(self.private("missing-witness")))
        with self.assertRaises(ErasureAuthorityError):
            self.restore(older, "wrong_key", witness=self.new_witness(previous, key=b"X" * 32))
        with closing(sqlite3.connect(previous / WITNESS_FILE)) as forged, forged:
            forged.execute("UPDATE events SET mac=zeroblob(32) WHERE number=0")
        with self.assertRaisesRegex(ErasureAuthorityError, "valid, complete chain"):
            self.restore(older, "corrupt_witness", witness=self.new_witness(previous))
        with self.assertRaises(ErasureAuthorityError):
            self.new_witness(self.archive)

    def test_signature_idempotency_order_and_unknown_pending_token_are_enforced(self):
        intent = ErasureIntent(uuid4().hex, 0, "expiry-through", NOW + 1)
        signed = self.witness.sign(intent)
        changed_body = signed.body.replace(b"expiry-through", b"message-delete")
        with self.assertRaisesRegex(ErasureAuthorityError, "authentication failed"):
            self.witness.enqueue(AuthenticatedIntent(changed_body, signed.mac))
        self.assertEqual(self.head().checkpoint.sequence, 0)
        self.witness.enqueue(signed)
        self.witness.enqueue(signed)
        with self.assertRaisesRegex(ErasureAuthorityError, "finish first"):
            self.witness.enqueue(self.witness.sign(replace(intent, request_id=uuid4().hex)))
        receipt = self.witness.replay_stopped(self.db, self.files, author_key=AUTHOR_KEY, now=NOW + 1)
        self.assertEqual(receipt, self.witness.enqueue(signed))
        with self.assertRaisesRegex(ErasureAuthorityError, "already used"):
            self.witness.enqueue(self.witness.sign(replace(intent, effective_at=NOW + 2)))
        with self.assertRaisesRegex(ErasureAuthorityError, "stale predecessor"):
            self.witness.enqueue(self.witness.sign(replace(intent, request_id=uuid4().hex)))

    def test_matching_marker_is_not_enough_if_erased_author_row_is_reintroduced(self):
        self.enable(10)
        erased, _ = self.record(10, ERASED_AUTHOR, NOW + 1, attachment=False)
        row = tuple(self.db.execute("SELECT * FROM private_vault_records_v2 WHERE record_id=?", (erased,)).fetchone())
        intent = self.author_intent()
        self.witness.enqueue(self.witness.sign(intent))
        self.witness.replay_stopped(self.db, self.files, author_key=AUTHOR_KEY, now=NOW + 105)
        with self.db:
            self.db.execute("INSERT INTO private_vault_records_v2 VALUES (?,?,?,?,?,?,?,?)", row)
        with self.assertRaisesRegex(VaultBackupError, "history differs"):
            self.backup("forged_same_marker")

    def test_restore_cannot_switch_from_verified_evidence_to_a_bare_matching_checkpoint(self):
        older, digest = self.backup("managed_pair_of_fences")
        head = self.head()
        replies = iter((head, head.checkpoint))
        with self.assertRaisesRegex(VaultBackupError, "evidence changed"):
            restore_paused(
                older,
                self.output / "downgraded_mid_copy",
                trusted_digest=digest,
                erasure_fence=lambda: nullcontext(next(replies)),
                author_key=AUTHOR_KEY,
            )
        self.assertFalse((self.output / "downgraded_mid_copy").exists())

    def test_backward_expiry_or_reused_witness_key_never_advances_head(self):
        first = ErasureIntent(uuid4().hex, 0, "expiry-through", NOW + 100)
        signed = self.witness.sign(first)
        with self.assertRaisesRegex(ErasureAuthorityError, "separate"):
            self.witness.apply_stopped(signed, self.db, self.files, author_key=WITNESS_KEY, now=NOW + 100)
        self.assertEqual(self.head().checkpoint.sequence, 0)
        receipt = self.witness.apply_stopped(signed, self.db, self.files, author_key=AUTHOR_KEY, now=NOW + 100)
        backwards = ErasureIntent(uuid4().hex, 1, "expiry-through", NOW + 99)
        with self.assertRaisesRegex(ErasureAuthorityError, "backward"):
            self.witness.enqueue(self.witness.sign(backwards))
        self.assertEqual(self.head().checkpoint, receipt.checkpoint)

    def test_nondurable_archive_modes_cannot_remove_records_or_acknowledge(self):
        self.enable(10)
        record, path = self.record(10, OTHER_AUTHOR, NOW + 1)
        ciphertext = path.read_bytes()
        intent = ErasureIntent(uuid4().hex, 0, "expiry-through", NOW + 120)
        signed = self.witness.sign(intent)
        initial = self.head()
        self.db.execute("PRAGMA main.synchronous=FULL")

        for mode in ("off", "memory"):
            with self.subTest(entrypoint="apply", mode=mode):
                self.assertEqual(self.db.execute(f"PRAGMA main.journal_mode={mode}").fetchone()[0], mode)
                self.assertEqual(self.db.execute("PRAGMA main.synchronous").fetchone()[0], 2)
                with self.assertRaisesRegex(ErasureAuthorityError, "durable"):
                    self.witness.apply_stopped(signed, self.db, self.files, author_key=AUTHOR_KEY, now=NOW + 120)
                self.assertEqual(self.head(), initial)
                self.assert_ids(self.db, record)
                self.assertEqual(path.read_bytes(), ciphertext)

        self.assertIsNone(self.witness.enqueue(signed))
        for mode, synchronous in (("off", "FULL"), ("memory", "FULL"), ("wal", "NORMAL")):
            with self.subTest(entrypoint="replay", mode=mode, synchronous=synchronous):
                self.assertEqual(self.db.execute(f"PRAGMA main.journal_mode={mode}").fetchone()[0], mode)
                self.db.execute(f"PRAGMA main.synchronous={synchronous}")
                with self.assertRaisesRegex(ErasureAuthorityError, "durable"):
                    self.witness.replay_stopped(self.db, self.files, author_key=AUTHOR_KEY, now=NOW + 120)
                self.assertIsNone(self.witness.enqueue(signed))  # Still pending, not an acknowledgment.
                self.assert_ids(self.db, record)
                self.assertEqual(path.read_bytes(), ciphertext)

        self.db.execute("PRAGMA main.synchronous=FULL")
        receipt = self.witness.replay_stopped(self.db, self.files, author_key=AUTHOR_KEY, now=NOW + 120)
        self.assertEqual(receipt.checkpoint.sequence, 1)
        self.assert_ids(self.db)
        self.assertFalse(path.exists())

    def test_each_supported_archive_journal_commits_with_full_synchronous(self):
        self.db.execute("PRAGMA main.synchronous=FULL")
        for after, mode in enumerate(("delete", "truncate", "persist", "wal")):
            with self.subTest(mode=mode):
                self.assertEqual(self.db.execute(f"PRAGMA main.journal_mode={mode}").fetchone()[0], mode)
                now = NOW + after + 1
                signed = self.witness.sign(ErasureIntent(uuid4().hex, after, "expiry-through", now))
                receipt = self.witness.apply_stopped(signed, self.db, self.files, author_key=AUTHOR_KEY, now=now)
                self.assertEqual(self.head().checkpoint, receipt.checkpoint)
                self.assertEqual(receipt.checkpoint.sequence, after + 1)

    def test_wrong_objects_directory_preserves_unrelated_ciphertext_and_pending_intent(self):
        self.enable(10)
        record, path = self.record(10, OTHER_AUTHOR, NOW + 1)
        ciphertext = path.read_bytes()
        wrong_archive = self.archive / "another-archive"
        wrong_archive.mkdir(mode=0o700)
        wrong = CiphertextFiles(wrong_archive / "objects")
        unrelated = wrong.root / f"{uuid4().hex}-{uuid4().hex}.age"
        unrelated.touch(mode=0o600)
        unrelated.write_bytes(AGE_MAGIC + b"another archive's object")
        expected = unrelated.read_bytes()
        now = NOW + 120
        signed = self.witness.sign(ErasureIntent(uuid4().hex, 0, "expiry-through", now))
        initial = self.head()
        with self.assertRaisesRegex(ErasureAuthorityError, "exact archive object directory"):
            self.witness.apply_stopped(signed, self.db, wrong, author_key=AUTHOR_KEY, now=now)
        self.assertEqual(self.head(), initial)
        self.assert_ids(self.db, record)
        self.assertEqual(path.read_bytes(), ciphertext)
        self.assertEqual(unrelated.read_bytes(), expected)

        self.assertIsNone(self.witness.enqueue(signed))
        with self.assertRaisesRegex(ErasureAuthorityError, "exact archive object directory"):
            self.witness.replay_stopped(self.db, wrong, author_key=AUTHOR_KEY, now=now)
        self.assertIsNone(self.witness.enqueue(signed))
        self.assert_ids(self.db, record)
        self.assertEqual(path.read_bytes(), ciphertext)
        self.assertEqual(unrelated.read_bytes(), expected)

        receipt = self.witness.replay_stopped(self.db, self.files, author_key=AUTHOR_KEY, now=now)
        self.assertEqual(receipt.checkpoint.sequence, 1)
        self.assert_ids(self.db)
        self.assertFalse(path.exists())
        self.assertEqual(unrelated.read_bytes(), expected)

    def test_archive_directory_sync_failure_leaves_ciphertext_and_pending_intent(self):
        self.enable(10)
        record, path = self.record(10, OTHER_AUTHOR, NOW + 1)
        now = NOW + 120
        signed = self.witness.sign(ErasureIntent(uuid4().hex, 0, "expiry-through", now))
        self.assertIsNone(self.witness.enqueue(signed))
        with (
            patch("prototypes.private_vault.erasure_authority.sync_directory", side_effect=OSError) as sync,
            self.assertRaises(ErasureAuthorityError),
        ):
            self.witness.replay_stopped(self.db, self.files, author_key=AUTHOR_KEY, now=now)
        sync.assert_called_once_with(self.archive)
        self.assert_ids(self.db)
        self.assertTrue(path.exists())
        self.assertIsNone(self.witness.enqueue(signed))
        receipt = self.witness.replay_stopped(self.db, self.files, author_key=AUTHOR_KEY, now=now)
        self.assertEqual(receipt.checkpoint.sequence, 1)
        self.assertFalse(path.exists())

    def test_receipt_not_issued_if_replay_tries_to_mutate_rolled_back_source(self):
        older = self.backup("wrong_source")
        intent = ErasureIntent(uuid4().hex, 0, "expiry-through", NOW + 1)
        signed = self.witness.sign(intent)
        receipt = self.witness.apply_stopped(signed, self.db, self.files, author_key=AUTHOR_KEY, now=NOW + 1)
        self.assertEqual(
            receipt, self.witness.apply_stopped(signed, self.db, self.files, author_key=AUTHOR_KEY, now=NOW + 2)
        )
        rolled_back = self.archive / "old.sqlite3"
        shutil.copyfile(older[0] / DATABASE, rolled_back)
        with closing(sqlite3.connect(rolled_back)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            with self.assertRaisesRegex(VaultBackupError, "differs from the independent witness"):
                self.witness.apply_stopped(signed, db, self.files, author_key=AUTHOR_KEY, now=NOW + 2)
