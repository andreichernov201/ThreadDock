import sqlite3
import tempfile
import uuid
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest import IsolatedAsyncioTestCase

from archive.private_vault import SealedRecord
from archive.private_vault_enrollment import VaultAccessDenied, VaultEnrollment
from archive.private_vault_media import Attachment
from prototypes.private_vault.attachment_store import CiphertextFiles
from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA, SQLiteVaultStore
from tests.test_private_vault_enrollment import NOW, FixtureSealer, session
from tests.test_private_vault_media import FixtureSealer as StreamFixtureSealer

KEY = b"v" * 32
AUTHOR = 451987355184226
OTHER_AUTHOR = 451987355184227


class PrivateAuthorPolicyTests(IsolatedAsyncioTestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name).resolve()
        self.path = self.root / "policy.sqlite3"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(EXPERIMENT_SCHEMA)
        self.store = SQLiteVaultStore(self.db, author_key=KEY)
        self.store.initialize_author_policy()
        self.sealer = FixtureSealer()
        self.enrollment = VaultEnrollment(self.store, self.sealer)
        for owner_id in (1, 2):
            actor = session(owner_id)
            challenge = self.enrollment.begin_enrollment(actor, f"fixture-recipient-{owner_id}", now=NOW)
            proof = self.enrollment.confirm(
                actor, challenge.ref.challenge_id, "enroll", self.sealer.answer(challenge), now=NOW
            )
            self.enrollment.set_capture(
                actor, expected_epoch=0, enabled=True, retention_seconds=60, proof_id=proof.challenge_id, now=NOW
            )

    def prepare(self, owner_id, sender_id=AUTHOR, *, sent_at=NOW + 1, duration=60):
        recipient = self.store.recipient_for_capture(owner_id)
        ref = recipient.record_ref(uuid.uuid4().hex, None if duration is None else sent_at + duration)
        return SealedRecord(ref, uuid.uuid4().bytes), self.store.prepare_author(ref, sender_id, sent_at)

    def insert(self, owner_id, sender_id=AUTHOR, *, sent_at=NOW + 1):
        record, permit = self.prepare(owner_id, sender_id, sent_at=sent_at)
        self.assertTrue(self.store.append(record, author=permit, now=sent_at))
        return record

    def test_global_author_exclusion_removes_only_that_author_with_vault_scoped_tags(self):
        first = self.insert(1)
        second = self.insert(2)
        unaffected = self.insert(1, OTHER_AUTHOR)
        tags = {row[0] for row in self.db.execute("SELECT author_tag FROM private_vault_records_v2")}
        self.assertEqual(len(tags), 3)
        self.assertTrue(all(isinstance(tag, bytes) and len(tag) == 32 for tag in tags))
        self.assertIsNone(self.store.get(1, second.ref.record_id, now=NOW + 2))
        receipt = self.store.change_author_policy(AUTHOR, excluded=True, expected_revision=0, now=NOW + 2)
        self.assertEqual((receipt.decision.revision, receipt.removed_records), (1, 2))
        policy_tag = self.db.execute("SELECT policy_tag FROM private_vault_author_changes").fetchone()[0]
        self.assertNotIn(policy_tag, tags)
        self.assertIsNone(self.store.get(1, first.ref.record_id, now=NOW + 2))
        self.assertIsNone(self.store.get(2, second.ref.record_id, now=NOW + 2))
        self.assertEqual(self.store.get(1, unaffected.ref.record_id, now=NOW + 2), unaffected)
        self.assertFalse(self.store.author_status(OTHER_AUTHOR).excluded)
        self.assertNotIn(str(AUTHOR), "\n".join(self.db.iterdump()))
        self.assertNotIn(str(OTHER_AUTHOR), "\n".join(self.db.iterdump()))
        self.assertFalse(any(str(AUTHOR).encode() in path.read_bytes() for path in self.root.glob("policy.sqlite3*")))

    def test_stale_author_permit_and_old_source_timestamp_stay_blocked_after_optin(self):
        record, permit = self.prepare(1)
        first = self.store.change_author_policy(AUTHOR, excluded=True, expected_revision=0, now=NOW + 2)
        again = self.store.change_author_policy(AUTHOR, excluded=True, expected_revision=1, now=NOW + 3)
        self.assertEqual(first, again)
        with self.assertRaises(VaultAccessDenied):
            self.store.change_author_policy(AUTHOR, excluded=False, expected_revision=0, now=NOW + 3)
        with self.assertRaises(VaultAccessDenied):
            self.store.append(record, author=permit, now=NOW + 3)
        self.store.change_author_policy(AUTHOR, excluded=False, expected_revision=1, now=NOW + 3)
        with self.assertRaises(VaultAccessDenied):
            self.store.append(record, author=permit, now=NOW + 4)
        for timestamp in (NOW + 1, NOW + 2, NOW + 3):
            with self.subTest(timestamp=timestamp), self.assertRaises(VaultAccessDenied):
                self.prepare(1, sent_at=timestamp)
        self.insert(1, sent_at=NOW + 4)
        self.assertEqual(self.store.author_status(AUTHOR).blocked_through, NOW + 3)

    def test_missing_wrong_cross_vault_or_tampered_permit_never_writes(self):
        record, permit = self.prepare(1)
        wrong_record, _ = self.prepare(2)
        for candidate, authorization in (
            (record, None),
            (wrong_record, permit),
            (wrong_record, replace(permit, ref=wrong_record.ref)),
            (record, replace(permit, sent_at=NOW + 2)),
            (record, replace(permit, vault_tag=b"X" * 32)),
        ):
            with self.assertRaises(VaultAccessDenied):
                self.store.append(candidate, author=authorization, now=NOW + 2)
        for wrong_key in (None, b"w" * 32):
            with closing(sqlite3.connect(self.path)) as db, self.assertRaises(VaultAccessDenied):
                SQLiteVaultStore(db, author_key=wrong_key).append(record, now=NOW + 2)
        self.assertIsNone(self.store.get(1, record.ref.record_id, now=NOW + 2))
        self.assertTrue(self.store.append(record, author=permit, now=NOW + 2))
        self.assertFalse(self.store.append(record, author=permit, now=NOW + 2))

    def test_author_policy_cannot_be_enabled_over_already_unindexed_ciphertext(self):
        with closing(sqlite3.connect(":memory:")) as prior_db:
            prior_db.executescript(EXPERIMENT_SCHEMA)
            prior = SQLiteVaultStore(prior_db)
            prior.ensure(1)
            with prior_db:
                prior_db.execute(
                    """UPDATE private_vaults SET public_key='fixture-recipient',key_epoch=1,consent_epoch=1,
                       capture_enabled=1,retention_seconds=60 WHERE owner_id=1"""
                )
            ref = prior.recipient_for_capture(1).record_ref(uuid.uuid4().hex, NOW + 60)
            prior.append(SealedRecord(ref, b"unindexed-fixture"), now=NOW)
            with self.assertRaises(VaultAccessDenied):
                SQLiteVaultStore(prior_db, author_key=KEY).initialize_author_policy()

    def test_missing_author_control_cannot_downgrade_tagged_or_erased_store(self):
        self.insert(1)
        with closing(sqlite3.connect(":memory:")) as without_control:
            self.db.backup(without_control)
            with without_control:
                without_control.execute("DELETE FROM private_vault_author_control")
            fresh = self.store.recipient_for_capture(1).record_ref(uuid.uuid4().hex, NOW + 60)
            unguarded = SQLiteVaultStore(without_control)
            with self.assertRaises(VaultAccessDenied):
                unguarded.append(SealedRecord(fresh, b"unindexed-fixture"), now=NOW + 2)
        self.store.change_author_policy(AUTHOR, excluded=True, expected_revision=0, now=NOW + 2)
        with self.db:
            self.db.execute("DELETE FROM private_vault_author_control")
        self.assertEqual(self.db.execute("SELECT count(*) FROM private_vault_records_v2").fetchone()[0], 0)
        unguarded = SQLiteVaultStore(self.db)
        with self.assertRaises(VaultAccessDenied):
            unguarded.append(SealedRecord(fresh, b"unindexed-fixture"), now=NOW + 2)

    def test_bookkeeping_failure_rolls_back_exclusion_and_deletions_across_vaults(self):
        rows = [self.insert(owner_id) for owner_id in (1, 2)]
        with self.db:
            self.db.execute(f"""CREATE TRIGGER reject_fixture_delete BEFORE DELETE ON private_vault_records_v2
                WHEN OLD.vault_id='{rows[1].ref.vault_id}' BEGIN SELECT RAISE(ABORT,'fixture'); END;""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.change_author_policy(AUTHOR, excluded=True, expected_revision=0, now=NOW + 2)
        self.assertEqual(self.store.author_checkpoint().revision, 0)
        self.assertFalse(self.store.author_status(AUTHOR).excluded)
        self.assertEqual([self.store.get(n, row.ref.record_id, now=NOW + 2) for n, row in enumerate(rows, 1)], rows)

    async def test_author_exclusion_removes_attachment_index_and_stopped_sweep_reaps_only_orphans(self):
        deleted_parent = self.insert(1)
        retained_parent = self.insert(1, OTHER_AUTHOR)
        recipient = self.store.recipient_for_capture(1)
        files = CiphertextFiles(self.root / "media")
        sealer = StreamFixtureSealer()

        async def source():
            yield b"synthetic object"

        def stage(parent):
            ref = recipient.record_ref(uuid.uuid4().hex, NOW + 60)
            media = Attachment(1, parent.ref.record_id, "fixture-private-filename.txt", "text/plain", 16)
            return files.stage(recipient, ref, media, source(), sealer, now=NOW + 1, max_bytes=1024, timeout=1)

        saved = []
        for parent in (deleted_parent, retained_parent):
            async with stage(parent) as staged:
                self.assertTrue(self.store.append_attachment(staged, files, now=NOW + 1))
                saved.append(staged.attachment)
        async with stage(deleted_parent) as pending:
            with closing(sqlite3.connect(self.path)) as db, self.assertRaises(VaultAccessDenied):
                SQLiteVaultStore(db).append_attachment(pending, files, now=NOW + 2)
            with closing(sqlite3.connect(self.path)) as db:
                competing_store = SQLiteVaultStore(db, author_key=KEY)
                competing_store.change_author_policy(AUTHOR, excluded=True, expected_revision=0, now=NOW + 2)
            with self.assertRaises(VaultAccessDenied):
                self.store.append_attachment(pending, files, now=NOW + 2)
        self.assertIsNone(self.store.get_attachment(1, saved[0].ref.record_id, now=NOW + 2))
        self.assertEqual(self.store.get_attachment(1, saved[1].ref.record_id, now=NOW + 2), saved[1])
        self.assertTrue(files.path(saved[0]).exists(), "SQL publication should not unlink bytes during the transaction")
        self.assertEqual(self.store.reconcile_attachments_stopped(files), 1)
        self.assertEqual(list(files.root.iterdir()), [files.path(saved[1])])

    def test_snapshot_cannot_satisfy_an_independent_newer_checkpoint_or_forged_ledger(self):
        self.insert(1)
        initial = self.store.author_checkpoint()
        with closing(sqlite3.connect(":memory:")) as stale_db:
            self.db.backup(stale_db)
            stale = SQLiteVaultStore(stale_db, author_key=KEY)
            stale.verify_author_checkpoint(initial)
            self.store.change_author_policy(AUTHOR, excluded=True, expected_revision=0, now=NOW + 2)
            self.store.change_author_policy(OTHER_AUTHOR, excluded=True, expected_revision=0, now=NOW + 3)
            recent = self.store.author_checkpoint()
            self.store.verify_author_checkpoint(recent)
            with self.assertRaises(VaultAccessDenied):
                stale.verify_author_checkpoint(recent)
        with self.db:
            self.db.execute("UPDATE private_vault_author_changes SET blocked_through=? WHERE revision=1", (NOW,))
        with self.assertRaises(VaultAccessDenied):
            self.store.verify_author_checkpoint(recent)

    def test_expiry_uses_original_time_and_new_retention_cannot_replay_old_rows(self):
        right = self.insert(1)
        wrong, permit = self.prepare(1, duration=61)
        with self.assertRaises(VaultAccessDenied):
            self.store.append(wrong, author=permit, now=NOW + 2)
        expire_time = NOW + 61
        self.assertIsNone(self.store.get(1, right.ref.record_id, now=expire_time))
        self.assertEqual(self.store.purge_expired(now=expire_time), 1)
        actor = session(1, now=NOW + 62)
        challenge = self.enrollment.begin_recovery(actor, now=NOW + 62)
        proof = self.enrollment.confirm(
            actor, challenge.ref.challenge_id, "recover", self.sealer.answer(challenge), now=NOW + 62
        )
        second = self.enrollment.set_capture(
            actor, expected_epoch=1, enabled=True, retention_seconds=120, proof_id=proof.challenge_id, now=NOW + 62
        )
        self.assertEqual(second.capture_after, NOW + 62)
        replay, permit = self.prepare(1, sent_at=NOW + 1, duration=120)
        with self.assertRaises(VaultAccessDenied):
            self.store.append(replay, author=permit, now=NOW + 63)
        fresh, permit = self.prepare(1, sent_at=NOW + 63, duration=120)
        self.assertTrue(self.store.append(fresh, author=permit, now=NOW + 63))
