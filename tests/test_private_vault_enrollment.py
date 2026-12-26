import hashlib
import json
import sqlite3
import tempfile
import uuid
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest import TestCase

from archive.private_vault import RecordRef, SealedRecord, key_fingerprint
from archive.private_vault_enrollment import (
    CHALLENGE_TTL,
    KeyChallenge,
    VaultAccessDenied,
    VaultEnrollment,
    VerifiedVaultSession,
)
from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA, SQLiteVaultStore

NOW = 1760000000
RETAIN = 60


def session(owner: int, device: str = "first", *, now: int = NOW, ttl: int = 600) -> VerifiedVaultSession:
    scope = hashlib.sha256(f"{owner}:{device}".encode()).hexdigest()
    return VerifiedVaultSession(owner, scope, now + ttl)


class FixtureSealer:
    """Records messages for policy tests. Real encryption is exercised by client interop."""

    def __init__(self):
        self.payloads = {}

    def seal(self, public_key, plaintext, *, info=b""):
        ciphertext = uuid.uuid4().bytes
        self.payloads[ciphertext] = json.loads(plaintext)
        return ciphertext

    def answer(self, challenge: KeyChallenge) -> str:
        return self.payloads[challenge.ciphertext]["answer"]


class VaultEnrollmentTests(TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.path = Path(work.name) / "fixture.sqlite3"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript(EXPERIMENT_SCHEMA)
        self.store = SQLiteVaultStore(self.db)
        self.sealer = FixtureSealer()
        self.service = VaultEnrollment(self.store, self.sealer)
        self.first = session(1)

    def enroll(self, actor=None, key="fixture-first-key"):
        actor = actor or self.first
        challenge = self.service.begin_enrollment(actor, key, now=NOW)
        proof = self.service.confirm(
            actor, challenge.ref.challenge_id, "enroll", self.sealer.answer(challenge), now=NOW
        )
        return challenge, proof

    def enable(self, actor, proof_id, epoch, *, now=NOW):
        return self.service.set_capture(
            actor, expected_epoch=epoch, enabled=True, retention_seconds=RETAIN, proof_id=proof_id, now=now
        )

    def pause(self, service, epoch, *, now=NOW):
        return service.set_capture(
            self.first, expected_epoch=epoch, enabled=False, retention_seconds=None, proof_id=None, now=now
        )

    def record(self, state, *, expires_at=NOW + RETAIN) -> SealedRecord:
        return SealedRecord(
            RecordRef(
                state.vault_id,
                uuid.uuid4().hex,
                state.key_epoch,
                state.consent_epoch,
                key_fingerprint(state.public_key),
                expires_at,
            ),
            b"opaque fixture bytes",
        )

    def test_owner_session_purpose_and_proof_all_must_match(self):
        challenge = self.service.begin_enrollment(self.first, "fixture-first-key", now=NOW)
        challenge_id = challenge.ref.challenge_id
        answer = self.sealer.answer(challenge)
        with self.assertRaises(VaultAccessDenied):
            self.enable(self.first, challenge_id, 0)
        for actor, purpose, candidate in (
            (session(2), "enroll", answer),
            (session(1, "other"), "enroll", answer),
            (self.first, "recover", answer),
            (self.first, "enroll", "A" * 43),
        ):
            with self.subTest(owner=actor.owner_id, purpose=purpose), self.assertRaises(VaultAccessDenied):
                self.service.confirm(actor, challenge_id, purpose, candidate, now=NOW)

        proof = self.service.confirm(self.first, challenge_id, "enroll", answer, now=NOW)
        self.assertEqual(self.service.confirm(self.first, challenge_id, "enroll", answer, now=NOW), proof)
        self.assertEqual(self.store.status(1).key_epoch, 1)
        self.assertIsNone(self.store.recipient_for_capture(1))
        self.assertNotIn(answer.encode(), self.path.read_bytes())
        with self.assertRaises(VaultAccessDenied):
            self.enable(session(1, "other"), proof.challenge_id, 0)

    def test_challenge_expires_and_new_challenge_supersedes_old_one(self):
        old = self.service.begin_enrollment(self.first, "first-candidate", now=NOW)
        current = self.service.begin_enrollment(self.first, "second-candidate", now=NOW + 1)
        for challenge, now in ((old, NOW + 2), (current, NOW + 1 + CHALLENGE_TTL)):
            with self.assertRaises(VaultAccessDenied):
                self.service.confirm(
                    self.first, challenge.ref.challenge_id, "enroll", self.sealer.answer(challenge), now=now
                )
        expired_session = session(1, "expired", ttl=1)
        with self.assertRaises(VaultAccessDenied):
            self.service.begin_enrollment(expired_session, "candidate", now=NOW + 1)
        self.assertIsNone(self.store.status(1).public_key)

    def test_cancelling_even_before_key_confirmation_invalidates_pending_actions(self):
        challenge = self.service.begin_enrollment(self.first, "first-candidate", now=NOW)
        stopped = self.pause(self.service, 0)
        self.assertEqual(stopped.consent_epoch, 1)
        self.assertFalse(stopped.capture_enabled)
        with self.assertRaises(VaultAccessDenied):
            self.service.confirm(
                self.first, challenge.ref.challenge_id, "enroll", self.sealer.answer(challenge), now=NOW
            )

    def test_pending_candidate_cannot_replace_the_first_confirmed_key(self):
        other = session(1, "second")
        losing = self.service.begin_enrollment(other, "losing-candidate", now=NOW)
        _, proof = self.enroll()
        with self.assertRaises(VaultAccessDenied):
            self.service.confirm(other, losing.ref.challenge_id, "enroll", self.sealer.answer(losing), now=NOW)
        with self.assertRaises(VaultAccessDenied):
            self.service.begin_enrollment(other, "another-key", now=NOW)
        with self.assertRaises(VaultAccessDenied):
            self.enroll(session(2))
        self.assertEqual(self.store.status(1).public_key, "fixture-first-key")
        self.assertEqual(self.store.status(1).key_epoch, proof.key_epoch)
        self.assertIsNone(self.store.status(2).public_key)

    def test_stale_recovery_and_revoked_consent_cannot_resume_capture(self):
        _, proof = self.enroll()
        enabled = self.enable(self.first, proof.challenge_id, 0)
        another = session(1, "recovery")
        stale = self.service.begin_recovery(another, now=NOW)
        stopped = self.pause(self.service, enabled.consent_epoch)
        with self.assertRaises(VaultAccessDenied):
            self.service.confirm(another, stale.ref.challenge_id, "recover", self.sealer.answer(stale), now=NOW)
        with self.assertRaises(VaultAccessDenied):
            self.enable(self.first, proof.challenge_id, stopped.consent_epoch)
        recovery = self.service.begin_recovery(another, now=NOW)
        receipt = self.service.confirm(
            another, recovery.ref.challenge_id, "recover", self.sealer.answer(recovery), now=NOW
        )
        self.assertEqual(receipt.key_epoch, proof.key_epoch)
        self.assertEqual(self.store.status(1), stopped)
        with self.assertRaises(VaultAccessDenied):
            self.enable(another, receipt.challenge_id, stopped.consent_epoch, now=NOW + CHALLENGE_TTL)
        self.assertIsNone(self.store.recipient_for_capture(1))

    def test_new_consent_generation_fences_a_prepared_ciphertext(self):
        _, proof = self.enroll()
        first = self.enable(self.first, proof.challenge_id, 0)
        prepared = self.record(first)
        with closing(sqlite3.connect(self.path)) as db:
            other_service = VaultEnrollment(SQLiteVaultStore(db), self.sealer)
            paused = self.pause(other_service, first.consent_epoch, now=NOW + 1)
        with self.assertRaises(VaultAccessDenied):
            self.store.append(prepared, now=NOW + 1)
        self.assertIsNone(self.store.get(1, prepared.ref.record_id, now=NOW + 1))

        recovery = self.service.begin_recovery(self.first, now=NOW + 2)
        receipt = self.service.confirm(
            self.first, recovery.ref.challenge_id, "recover", self.sealer.answer(recovery), now=NOW + 2
        )
        resumed = self.enable(self.first, receipt.challenge_id, paused.consent_epoch, now=NOW + 2)
        self.assertGreater(resumed.consent_epoch, first.consent_epoch)
        with self.assertRaises(VaultAccessDenied):
            self.store.append(prepared, now=NOW + 2)
        current = self.record(resumed)
        wrong_key = replace(current, ref=replace(current.ref, recipient_fingerprint=key_fingerprint("wrong-key")))
        with self.assertRaises(VaultAccessDenied):
            self.store.append(wrong_key, now=NOW + 2)
        self.assertTrue(self.store.append(current, now=NOW + 2))
        self.assertFalse(self.store.append(current, now=NOW + 2))
        self.assertIsNone(self.store.get(2, current.ref.record_id, now=NOW + 2))

    def test_store_rejects_expired_or_overlong_ciphertext_retention(self):
        _, proof = self.enroll()
        state = self.enable(self.first, proof.challenge_id, 0)
        for expiry in (None, NOW + RETAIN + 1, NOW):
            with self.subTest(expiry=expiry), self.assertRaises(ValueError):
                self.store.append(self.record(state, expires_at=expiry), now=NOW)
        self.assertEqual(self.db.execute("SELECT count(*) FROM private_vault_records_v2").fetchone()[0], 0)
