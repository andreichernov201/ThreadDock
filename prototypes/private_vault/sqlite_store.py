"""SQLite adapter for the offline private vault rehearsal."""

import hmac
import sqlite3
from contextlib import contextmanager
from dataclasses import replace
from uuid import uuid4

from archive.private_vault import RecordRef, SealedRecord, VaultRecipient, key_fingerprint
from archive.private_vault_enrollment import (
    ChallengeRef,
    KeyProof,
    Purpose,
    VaultAccessDenied,
    VaultState,
    VerifiedVaultSession,
)

EXPERIMENT_SCHEMA = """
CREATE TABLE private_vaults (
 owner_id INTEGER PRIMARY KEY,
 vault_id TEXT NOT NULL UNIQUE,
 public_key TEXT UNIQUE,
 key_epoch INTEGER NOT NULL DEFAULT 0,
 consent_epoch INTEGER NOT NULL DEFAULT 0,
 capture_enabled INTEGER NOT NULL DEFAULT 0 CHECK(capture_enabled IN (0,1)),
 retention_seconds INTEGER,
 CHECK((public_key IS NULL AND key_epoch=0 AND capture_enabled=0)
       OR (public_key IS NOT NULL AND key_epoch>0))
) STRICT;
CREATE TABLE private_vault_challenges (
 challenge_id TEXT PRIMARY KEY,
 owner_id INTEGER NOT NULL REFERENCES private_vaults(owner_id),
 session_hash TEXT NOT NULL,
 vault_id TEXT NOT NULL,
 purpose TEXT NOT NULL CHECK(purpose IN ('enroll','recover')),
 key_epoch INTEGER NOT NULL,
 consent_epoch INTEGER NOT NULL,
 public_key TEXT NOT NULL,
 expires_at INTEGER NOT NULL,
 proof_digest BLOB NOT NULL CHECK(length(proof_digest)=32),
 confirmed_key_epoch INTEGER,
 UNIQUE(owner_id,session_hash,purpose)
) STRICT;
CREATE INDEX private_vault_challenges_expiry ON private_vault_challenges(expires_at);
CREATE TABLE private_vault_records_v2 (
 vault_id TEXT NOT NULL REFERENCES private_vaults(vault_id),
 record_id TEXT NOT NULL,
 key_epoch INTEGER NOT NULL,
 consent_epoch INTEGER NOT NULL,
 recipient_fingerprint TEXT NOT NULL,
 expires_at INTEGER,
 ciphertext BLOB NOT NULL,
 PRIMARY KEY (vault_id, record_id)
) STRICT, WITHOUT ROWID;
CREATE INDEX private_vault_expiry_v2 ON private_vault_records_v2(expires_at) WHERE expires_at IS NOT NULL;
"""


class RecordConflict(ValueError):
    pass


class SQLiteVaultStore:
    def __init__(self, database: sqlite3.Connection):
        self._db = database
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys=ON")

    @contextmanager
    def _write(self):
        # Consent changes and publishing take the same write lock before reading current state.
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            yield

    def _state(self, column: str, identifier: int | str) -> VaultState | None:
        query = {
            "owner_id": "SELECT * FROM private_vaults WHERE owner_id=?",
            "vault_id": "SELECT * FROM private_vaults WHERE vault_id=?",
        }[column]
        row = self._db.execute(query, (identifier,)).fetchone()
        if row is None:
            return None
        return VaultState(**(dict(row) | {"capture_enabled": bool(row["capture_enabled"])}))

    def status(self, owner_id: int) -> VaultState | None:
        return self._state("owner_id", owner_id)

    def ensure(self, owner_id: int) -> VaultState:
        with self._write():
            self._db.execute(
                "INSERT INTO private_vaults(owner_id,vault_id) VALUES (?,?) ON CONFLICT(owner_id) DO NOTHING",
                (owner_id, uuid4().hex),
            )
            state = self.status(owner_id)
            if state is None:
                raise VaultAccessDenied("Private vault unavailable")
            return state

    def issue(
        self, actor: VerifiedVaultSession, ref: ChallengeRef, public_key: str, digest: bytes, *, now: int
    ) -> None:
        actor.require_current(now)
        with self._write():
            state = self.status(actor.owner_id)
            if (
                state is None
                or (state.owner_id, state.vault_id, state.key_epoch, state.consent_epoch)
                != (ref.owner_id, ref.vault_id, ref.key_epoch, ref.consent_epoch)
                or not now < ref.expires_at <= actor.expires_at
                or (ref.purpose == "enroll" and state.public_key is not None)
                or (ref.purpose == "recover" and state.public_key != public_key)
            ):
                raise VaultAccessDenied("Private vault key challenge is stale")
            self._db.execute("DELETE FROM private_vault_challenges WHERE expires_at<=?", (now,))
            self._db.execute(
                "DELETE FROM private_vault_challenges WHERE owner_id=? AND session_hash=? AND purpose=?",
                (actor.owner_id, actor.session_hash, ref.purpose),
            )
            self._db.execute(
                """INSERT INTO private_vault_challenges(
                    challenge_id,owner_id,session_hash,vault_id,purpose,key_epoch,consent_epoch,public_key,
                    expires_at,proof_digest
                ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    ref.challenge_id,
                    ref.owner_id,
                    actor.session_hash,
                    ref.vault_id,
                    ref.purpose,
                    ref.key_epoch,
                    ref.consent_epoch,
                    public_key,
                    ref.expires_at,
                    digest,
                ),
            )

    def _challenge(self, actor: VerifiedVaultSession, challenge_id: str | None, now: int) -> sqlite3.Row | None:
        return self._db.execute(
            """SELECT * FROM private_vault_challenges
            WHERE owner_id=? AND session_hash=? AND challenge_id=? AND expires_at>?""",
            (actor.owner_id, actor.session_hash, challenge_id, now),
        ).fetchone()

    @staticmethod
    def _current_scope(state: VaultState, row: sqlite3.Row) -> bool:
        return (state.vault_id, state.consent_epoch) == (row["vault_id"], row["consent_epoch"])

    def confirm(
        self, actor: VerifiedVaultSession, challenge_id: str, purpose: Purpose, digest: bytes, *, now: int
    ) -> KeyProof:
        actor.require_current(now)
        denied = "Invalid private vault key proof"
        with self._write():
            state = self.status(actor.owner_id)
            row = self._challenge(actor, challenge_id, now)
            if (
                state is None
                or row is None
                or not self._current_scope(state, row)
                or row["purpose"] != purpose
                or not hmac.compare_digest(row["proof_digest"], digest)
            ):
                raise VaultAccessDenied(denied)
            confirmed = row["confirmed_key_epoch"]
            if confirmed is not None:
                if (state.key_epoch, state.public_key) != (confirmed, row["public_key"]):
                    raise VaultAccessDenied(denied)
                return KeyProof(challenge_id, state.owner_id, state.vault_id, confirmed)
            if state.key_epoch != row["key_epoch"]:
                raise VaultAccessDenied(denied)
            if purpose == "enroll":
                if state.public_key is not None:
                    raise VaultAccessDenied(denied)
                try:
                    self._db.execute(
                        "UPDATE private_vaults SET public_key=?,key_epoch=1 WHERE owner_id=?",
                        (row["public_key"], state.owner_id),
                    )
                except sqlite3.IntegrityError:
                    raise VaultAccessDenied(denied) from None
                confirmed = 1
            else:
                if state.public_key is None or state.public_key != row["public_key"]:
                    raise VaultAccessDenied(denied)
                confirmed = state.key_epoch
            self._db.execute(
                "UPDATE private_vault_challenges SET confirmed_key_epoch=? WHERE challenge_id=?",
                (confirmed, challenge_id),
            )
            return KeyProof(challenge_id, state.owner_id, state.vault_id, confirmed)

    def set_capture(
        self,
        actor: VerifiedVaultSession,
        *,
        expected_epoch: int,
        enabled: bool,
        retention_seconds: int | None,
        proof_id: str | None,
        now: int,
    ) -> VaultState:
        actor.require_current(now)
        with self._write():
            state = self.status(actor.owner_id)
            if state is None or state.consent_epoch != expected_epoch:
                raise VaultAccessDenied("Private vault consent has changed")
            if enabled:
                row = self._challenge(actor, proof_id, now)
                if (
                    row is None
                    or state.public_key is None
                    or not self._current_scope(state, row)
                    or (row["confirmed_key_epoch"], row["public_key"]) != (state.key_epoch, state.public_key)
                ):
                    raise VaultAccessDenied("Confirm the private vault key before enabling capture")
            else:
                retention_seconds = state.retention_seconds
            if enabled and (state.capture_enabled, state.retention_seconds) == (enabled, retention_seconds):
                return state
            self._db.execute(
                """UPDATE private_vaults
                SET capture_enabled=?,retention_seconds=?,consent_epoch=consent_epoch+1 WHERE owner_id=?""",
                (enabled, retention_seconds, actor.owner_id),
            )
            return replace(
                state,
                capture_enabled=enabled,
                retention_seconds=retention_seconds,
                consent_epoch=state.consent_epoch + 1,
            )

    def recipient_for_capture(self, owner_id: int) -> VaultRecipient | None:
        state = self.status(owner_id)
        if state is None or state.public_key is None or not state.capture_enabled:
            return None
        return VaultRecipient(state.owner_id, state.vault_id, state.key_epoch, state.consent_epoch, state.public_key)

    def append(self, record: SealedRecord, *, now: int) -> bool:
        """Check consent and key generation before any write, even on retry."""
        ref = record.ref
        with self._write():
            state = self._state("vault_id", ref.vault_id)
            if (
                state is None
                or not state.capture_enabled
                or state.public_key is None
                or key_fingerprint(state.public_key) != ref.recipient_fingerprint
                or (state.key_epoch, state.consent_epoch) != (ref.key_epoch, ref.consent_epoch)
            ):
                raise VaultAccessDenied("Private vault write no longer authorized")
            if ref.expires_at is not None and ref.expires_at <= now:
                raise ValueError("Private record already expired")
            if state.retention_seconds is not None and (
                ref.expires_at is None or ref.expires_at > now + state.retention_seconds
            ):
                raise VaultAccessDenied("Private record exceeds the authorized retention")
            inserted = self._db.execute(
                """INSERT INTO private_vault_records_v2(
                     vault_id,record_id,key_epoch,consent_epoch,recipient_fingerprint,expires_at,ciphertext
                ) VALUES (?,?,?,?,?,?,?) ON CONFLICT(vault_id,record_id) DO NOTHING""",
                (
                    ref.vault_id,
                    ref.record_id,
                    ref.key_epoch,
                    ref.consent_epoch,
                    ref.recipient_fingerprint,
                    ref.expires_at,
                    record.ciphertext,
                ),
            ).rowcount
            if not inserted and self.get(state.owner_id, ref.record_id, now=now) != record:
                raise RecordConflict("Private record identity is already in use")
            return bool(inserted)

    def get(self, owner_id: int, record_id: str, *, now: int) -> SealedRecord | None:
        """Fetch encrypted content scoped to the verified owner."""
        row = self._db.execute(
            """SELECT r.vault_id,r.key_epoch,r.consent_epoch,r.recipient_fingerprint,r.expires_at,r.ciphertext
            FROM private_vault_records_v2 r JOIN private_vaults v ON v.vault_id=r.vault_id
            WHERE v.owner_id=? AND r.record_id=? AND (r.expires_at IS NULL OR r.expires_at>?)""",
            (owner_id, record_id, now),
        ).fetchone()
        if row is None:
            return None
        vault_id, key_epoch, consent_epoch, fingerprint, expires_at, ciphertext = row
        return SealedRecord(
            RecordRef(vault_id, record_id, key_epoch, consent_epoch, fingerprint, expires_at), ciphertext
        )

    def purge_expired(self, *, now: int) -> int:
        with self._write():
            self._db.execute("DELETE FROM private_vault_challenges WHERE expires_at<=?", (now,))
            return self._db.execute("DELETE FROM private_vault_records_v2 WHERE expires_at<=?", (now,)).rowcount
