"""SQLite adapter for the offline private vault rehearsal."""

import hmac
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import uuid4

from archive.private_vault import (
    AGE_MAGIC,
    HPKE_MAGIC,
    HPKE_OVERHEAD,
    OPAQUE_ID,
    AuthorWritePermit,
    PairedVaultRecipients,
    RecordRef,
    SealedRecord,
    VaultKeyPair,
    VaultRecipient,
    key_fingerprint,
    positive_integer,
)
from archive.private_vault_enrollment import (
    ChallengeRef,
    KeyProof,
    Purpose,
    VaultAccessDenied,
    VaultState,
    VerifiedVaultSession,
)
from archive.private_vault_media import CiphertextFile
from archive.private_vault_pairs import PairChallengeRef, PairDigests, Role
from archive.private_vault_retention import (
    MAX_HISTORY_POSITION,
    CaptureHistoryChange,
    CaptureHistoryHead,
    HiddenContextBudget,
    HiddenContextFull,
)
from prototypes.private_vault.attachment_store import (
    CiphertextFiles,
    ExpiredHiddenObject,
    StagedAttachment,
    StoredAttachment,
)
from prototypes.private_vault.author_policy import (
    AUTHOR_POLICY_SCHEMA,
    AuthorCheckpoint,
    AuthorDecision,
    AuthorLedger,
    AuthorPolicyReceipt,
)
from prototypes.private_vault.durable_sqlite import has_durable_writes
from prototypes.private_vault.erasure_types import (
    CLEAR_FROZEN,
    ERASURE_APPLIED_SCHEMA,
    OWNER_CLEAR_SCHEMA,
    RECORD_ERASED,
    RECORD_ERASURE_SCHEMA,
)
from prototypes.private_vault.timeline_index import TIMELINE_SCHEMA

DUE_SCHEMA = """CREATE INDEX IF NOT EXISTS private_vault_due_context
 ON private_vault_live_history(context_until,vault_id) WHERE retained=0;"""

RETIRED_SCHEMA = """
CREATE TABLE IF NOT EXISTS private_vault_retired (
 vault_id TEXT PRIMARY KEY, receipt BLOB NOT NULL CHECK(length(receipt)=32)
) STRICT, WITHOUT ROWID;
"""

IMPORT_SCHEMA = """
CREATE TABLE IF NOT EXISTS private_vault_imports (
 vault_id TEXT PRIMARY KEY REFERENCES private_vaults(vault_id) ON DELETE CASCADE,
 source_mac BLOB NOT NULL CHECK(length(source_mac)=32),
 archive_mac BLOB NOT NULL CHECK(length(archive_mac)=32)
) STRICT, WITHOUT ROWID;
"""

LEGACY_SCHEMA = (
    f"""
CREATE TABLE private_vaults (
 owner_id INTEGER PRIMARY KEY,
 vault_id TEXT NOT NULL UNIQUE,
 public_key TEXT UNIQUE,
 attachment_public_key TEXT UNIQUE,
 key_epoch INTEGER NOT NULL DEFAULT 0,
 consent_epoch INTEGER NOT NULL DEFAULT 0,
 capture_enabled INTEGER NOT NULL DEFAULT 0 CHECK(capture_enabled IN (0,1)),
 retention_seconds INTEGER,
 capture_after INTEGER NOT NULL DEFAULT 0,
 CHECK((public_key IS NULL AND key_epoch=0 AND capture_enabled=0)
       OR (public_key IS NOT NULL AND key_epoch>0)),
 CHECK(attachment_public_key IS NULL OR public_key IS NOT NULL)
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
 attachment_public_key TEXT,
 attachment_proof BLOB CHECK(attachment_proof IS NULL OR length(attachment_proof)=32),
 CHECK((attachment_public_key IS NULL)=(attachment_proof IS NULL))
) STRICT;
CREATE UNIQUE INDEX private_vault_single_pending ON private_vault_challenges(owner_id,session_hash,purpose)
 WHERE attachment_public_key IS NULL;
CREATE UNIQUE INDEX private_vault_pair_pending ON private_vault_challenges(owner_id,session_hash,purpose)
 WHERE attachment_public_key IS NOT NULL;
CREATE INDEX private_vault_challenges_expiry ON private_vault_challenges(expires_at);
CREATE TABLE private_vault_records_v2 (
 vault_id TEXT NOT NULL REFERENCES private_vaults(vault_id),
 record_id TEXT NOT NULL,
 key_epoch INTEGER NOT NULL,
 consent_epoch INTEGER NOT NULL,
 recipient_fingerprint TEXT NOT NULL,
 expires_at INTEGER,
 ciphertext BLOB NOT NULL,
 author_tag BLOB CHECK(author_tag IS NULL OR length(author_tag)=32),
 PRIMARY KEY (vault_id, record_id)
) STRICT, WITHOUT ROWID;
CREATE INDEX private_vault_expiry_v2 ON private_vault_records_v2(expires_at) WHERE expires_at IS NOT NULL;
CREATE INDEX private_vault_record_author ON private_vault_records_v2(vault_id,author_tag) WHERE author_tag IS NOT NULL;
CREATE TABLE private_vault_attachments (
 vault_id TEXT NOT NULL,
 record_id TEXT NOT NULL,
 parent_id TEXT NOT NULL,
 key_epoch INTEGER NOT NULL,
 consent_epoch INTEGER NOT NULL,
 recipient_fingerprint TEXT NOT NULL,
 expires_at INTEGER,
 ciphertext_size INTEGER NOT NULL,
 ciphertext_sha256 TEXT NOT NULL,
 PRIMARY KEY (vault_id,record_id),
 FOREIGN KEY (vault_id,parent_id) REFERENCES private_vault_records_v2(vault_id,record_id) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;
CREATE INDEX private_vault_attachment_parent ON private_vault_attachments(vault_id,parent_id);
CREATE TABLE private_vault_live_history (
 vault_id TEXT NOT NULL,
 record_id TEXT NOT NULL,
 route_id TEXT NOT NULL,
 sent_at INTEGER NOT NULL,
 changed_at INTEGER NOT NULL,
 context_until INTEGER NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('initial','edit','deleted')),
 position INTEGER NOT NULL CHECK(position BETWEEN 1 AND {MAX_HISTORY_POSITION}),
 retained INTEGER NOT NULL CHECK(retained IN (0,1)),
 objects INTEGER NOT NULL CHECK(objects IN (1,2)),
 ciphertext_bytes INTEGER NOT NULL CHECK(ciphertext_bytes>0),
 CHECK(retained=1 OR kind='initial'),
 PRIMARY KEY (vault_id,record_id),
 FOREIGN KEY (vault_id,record_id) REFERENCES private_vault_records_v2(vault_id,record_id) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;
CREATE UNIQUE INDEX private_vault_live_route ON private_vault_live_history(vault_id,route_id,position DESC);
CREATE INDEX private_vault_hidden_expiry
 ON private_vault_live_history(vault_id,context_until,record_id,objects,ciphertext_bytes) WHERE retained=0;
CREATE TABLE private_vault_hidden_cleanup (
 vault_id TEXT NOT NULL REFERENCES private_vaults(vault_id),
 record_id TEXT NOT NULL,
 ciphertext_bytes INTEGER NOT NULL CHECK(ciphertext_bytes>0),
 PRIMARY KEY (vault_id,record_id)
) STRICT, WITHOUT ROWID;
CREATE TABLE private_vault_ordinary_captures (
 vault_id TEXT NOT NULL,
 record_id TEXT NOT NULL,
 PRIMARY KEY (vault_id,record_id),
 FOREIGN KEY (vault_id,record_id) REFERENCES private_vault_attachments(vault_id,record_id) ON DELETE CASCADE
) STRICT, WITHOUT ROWID;
"""
    + DUE_SCHEMA
    + RETIRED_SCHEMA
    + IMPORT_SCHEMA
    + AUTHOR_POLICY_SCHEMA
    + ERASURE_APPLIED_SCHEMA
    + OWNER_CLEAR_SCHEMA
    + RECORD_ERASURE_SCHEMA
)


EXPERIMENT_SCHEMA = LEGACY_SCHEMA + TIMELINE_SCHEMA


class RecordConflict(ValueError):
    pass


@dataclass(frozen=True, slots=True, repr=False)
class HiddenExpiryBatch:
    removed_records: int
    objects: tuple[ExpiredHiddenObject, ...]


MAX_HIDDEN_SWEEP_BATCH = 32


class SQLiteVaultStore:
    def __init__(
        self,
        database: sqlite3.Connection,
        *,
        author_key: bytes | None = None,
        hidden_budget: HiddenContextBudget = HiddenContextBudget(),
    ):
        self._db = database
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys=ON")
        self._authors = AuthorLedger(self._db, author_key)
        if not isinstance(hidden_budget, HiddenContextBudget):
            raise TypeError("Invalid hidden private capture budget")
        self._hidden_budget = hidden_budget

    @contextmanager
    def _write(self):
        # Consent changes and publishing take the same write lock before reading current state.
        try:
            with self._db:
                self._db.execute("BEGIN IMMEDIATE")
                yield
        except sqlite3.IntegrityError as error:
            if error.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_TRIGGER and str(error) in (
                CLEAR_FROZEN,
                RECORD_ERASED,
            ):
                raise VaultAccessDenied(str(error)) from None
            raise

    def initialize_author_policy(self) -> None:
        with self._write():
            self._authors.initialize()

    def author_status(self, sender_id: int) -> AuthorDecision:
        return self._authors.status(sender_id)

    def change_author_policy(
        self, sender_id: int, *, excluded: bool, expected_revision: int, now: int
    ) -> AuthorPolicyReceipt:
        """Change policy for a trusted sender and delete its rows in the same commit."""
        with self._write():
            return self._authors.change(sender_id, excluded=excluded, expected_revision=expected_revision, now=now)

    def prepare_author(self, ref: RecordRef, sender_id: int, sent_at: int) -> AuthorWritePermit:
        return self._authors.permit(ref, sender_id, sent_at)

    def author_checkpoint(self) -> AuthorCheckpoint:
        return self._authors.checkpoint()

    def verify_author_checkpoint(self, expected: AuthorCheckpoint) -> None:
        self._authors.verify_checkpoint(expected)

    def _state(self, column: str, identifier: int | str) -> VaultState | None:
        query = {
            "owner_id": "SELECT * FROM private_vaults WHERE owner_id=?",
            "vault_id": "SELECT * FROM private_vaults WHERE vault_id=?",
        }[column]
        row = self._db.execute(query, (identifier,)).fetchone()
        if row is None:
            return None
        fields = dict(row)
        attachment_key = fields.pop("attachment_public_key")
        if attachment_key is not None:
            fields["key_pair"] = VaultKeyPair(row["public_key"], attachment_key)
        fields["capture_enabled"] = bool(row["capture_enabled"])
        return VaultState(**fields)

    def _owner_state(self, owner_id: int, *, paired: bool) -> VaultState | None:
        state = self._state("owner_id", owner_id)
        if state is not None and state.public_key is not None and (state.key_pair is not None) != paired:
            raise VaultAccessDenied("Private vault uses a different recipient protocol")
        return state

    def status(self, owner_id: int) -> VaultState | None:
        return self._owner_state(owner_id, paired=False)

    def paired_status(self, owner_id: int) -> VaultState | None:
        return self._owner_state(owner_id, paired=True)

    def _ensure(self, owner_id: int, *, paired: bool) -> VaultState:
        with self._write():
            self._db.execute(
                "INSERT INTO private_vaults(owner_id,vault_id) VALUES (?,?) ON CONFLICT(owner_id) DO NOTHING",
                (owner_id, uuid4().hex),
            )
            state = self._owner_state(owner_id, paired=paired)
            if state is None:
                raise VaultAccessDenied("Private vault unavailable")
            return state

    def ensure(self, owner_id: int) -> VaultState:
        return self._ensure(owner_id, paired=False)

    def ensure_pair(self, owner_id: int) -> VaultState:
        return self._ensure(owner_id, paired=True)

    @staticmethod
    def _keys(state: VaultState) -> tuple[str | None, str | None]:
        return state.public_key, state.key_pair.attachment_key if state.key_pair else None

    def _bind(self, state: VaultState, public_key: str, attachment_key: str | None) -> int:
        # Even a native age key used in the old protocol cannot be reused as a paired attachment key.
        if self._db.execute(
            """SELECT 1 FROM private_vaults WHERE public_key IN (?,?) OR attachment_public_key IN (?,?)""",
            (public_key, attachment_key, public_key, attachment_key),
        ).fetchone():
            raise VaultAccessDenied("Invalid private vault key proof")
        if not self._db.execute(
            """UPDATE private_vaults SET public_key=?, attachment_public_key=?, key_epoch=1
               WHERE owner_id=? AND key_epoch=0 AND public_key IS NULL AND attachment_public_key IS NULL""",
            (public_key, attachment_key, state.owner_id),
        ).rowcount:
            raise VaultAccessDenied("Private vault already has a key")
        return 1

    def _purge_challenges(self, now: int) -> None:
        self._db.execute("DELETE FROM private_vault_challenges WHERE expires_at<=?", (now,))

    def issue(
        self, actor: VerifiedVaultSession, ref: ChallengeRef, public_key: str, digest: bytes, *, now: int
    ) -> None:
        self._issue(actor, ref, public_key, digest, now=now)

    def issue_pair(
        self, actor: VerifiedVaultSession, ref: PairChallengeRef, keys: VaultKeyPair, digests: PairDigests, *, now: int
    ) -> None:
        if ref != PairChallengeRef.for_keys(ref.scope, keys):
            raise VaultAccessDenied("Private vault paired challenge has a different key pair")
        self._issue(
            actor,
            ref.scope,
            keys.record_key,
            digests.record,
            now=now,
            attachment_key=keys.attachment_key,
            attachment_digest=digests.attachment,
        )

    def _issue(
        self,
        actor: VerifiedVaultSession,
        ref: ChallengeRef,
        public_key: str,
        digest: bytes,
        *,
        now: int,
        attachment_key: str | None = None,
        attachment_digest: bytes | None = None,
    ) -> None:
        actor.require_current(now)
        paired = attachment_key is not None
        with self._write():
            state = self._owner_state(actor.owner_id, paired=paired)
            if (
                state is None
                or (state.owner_id, state.vault_id, state.key_epoch, state.consent_epoch)
                != (ref.owner_id, ref.vault_id, ref.key_epoch, ref.consent_epoch)
                or not now < ref.expires_at <= actor.expires_at
                or (ref.purpose == "enroll" and state.public_key is not None)
                or (ref.purpose == "recover" and self._keys(state) != (public_key, attachment_key))
            ):
                raise VaultAccessDenied("Private vault key challenge is stale")
            self._purge_challenges(now)
            self._db.execute(
                """DELETE FROM private_vault_challenges WHERE owner_id=? AND session_hash=? AND purpose=?
                   AND (attachment_public_key IS NOT NULL)=?""",
                (actor.owner_id, actor.session_hash, ref.purpose, paired),
            )
            self._db.execute(
                """INSERT INTO private_vault_challenges(
                   challenge_id,owner_id,session_hash,vault_id,purpose,key_epoch,consent_epoch,public_key,
                   expires_at,proof_digest,attachment_public_key,attachment_proof
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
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
                    attachment_key,
                    attachment_digest,
                ),
            )

    def _challenge(
        self, actor: VerifiedVaultSession, challenge_id: str | None, now: int, *, paired: bool
    ) -> sqlite3.Row | None:
        return self._db.execute(
            """SELECT * FROM private_vault_challenges
            WHERE owner_id=? AND session_hash=? AND challenge_id=? AND expires_at>?
            AND (attachment_public_key IS NOT NULL)=?""",
            (actor.owner_id, actor.session_hash, challenge_id, now, paired),
        ).fetchone()

    @staticmethod
    def _current_scope(state: VaultState, row: sqlite3.Row) -> bool:
        return (state.vault_id, state.consent_epoch) == (row["vault_id"], row["consent_epoch"])

    def confirm(
        self, actor: VerifiedVaultSession, challenge_id: str, purpose: Purpose, digest: bytes, *, now: int
    ) -> KeyProof:
        return self._confirm(actor, challenge_id, purpose, digest, now=now)

    def confirm_pair(
        self, actor: VerifiedVaultSession, challenge_id: str, purpose: Purpose, digests: PairDigests, *, now: int
    ) -> KeyProof:
        return self._confirm(
            actor, challenge_id, purpose, digests.record, now=now, attachment_digest=digests.attachment
        )

    def _confirm(
        self,
        actor: VerifiedVaultSession,
        challenge_id: str,
        purpose: Purpose,
        digest: bytes,
        *,
        now: int,
        attachment_digest: bytes | None = None,
    ) -> KeyProof:
        actor.require_current(now)
        paired = attachment_digest is not None
        denied = "Invalid private vault key proof"
        with self._write():
            state = self._owner_state(actor.owner_id, paired=paired)
            row = self._challenge(actor, challenge_id, now, paired=paired)
            if state is None or row is None or not self._current_scope(state, row) or row["purpose"] != purpose:
                raise VaultAccessDenied(denied)
            record_ok = hmac.compare_digest(row["proof_digest"], digest)
            attachment_ok = attachment_digest is None or hmac.compare_digest(row["attachment_proof"], attachment_digest)
            if not (record_ok and attachment_ok):
                raise VaultAccessDenied(denied)
            keys = (row["public_key"], row["attachment_public_key"])
            confirmed = row["confirmed_key_epoch"]
            if confirmed is not None:
                if state.key_epoch != confirmed or self._keys(state) != keys:
                    raise VaultAccessDenied(denied)
                return KeyProof(challenge_id, state.owner_id, state.vault_id, confirmed)
            if state.key_epoch != row["key_epoch"]:
                raise VaultAccessDenied(denied)
            if purpose == "enroll":
                confirmed = self._bind(state, *keys)
            else:
                if state.public_key is None or self._keys(state) != keys:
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
        return self._set_capture(
            actor,
            expected_epoch=expected_epoch,
            enabled=enabled,
            retention_seconds=retention_seconds,
            proof_id=proof_id,
            now=now,
            paired=False,
        )

    def set_paired_capture(
        self,
        actor: VerifiedVaultSession,
        *,
        expected_epoch: int,
        enabled: bool,
        retention_seconds: int | None,
        proof_id: str | None,
        now: int,
    ) -> VaultState:
        return self._set_capture(
            actor,
            expected_epoch=expected_epoch,
            enabled=enabled,
            retention_seconds=retention_seconds,
            proof_id=proof_id,
            now=now,
            paired=True,
        )

    def _set_capture(
        self,
        actor: VerifiedVaultSession,
        *,
        expected_epoch: int,
        enabled: bool,
        retention_seconds: int | None,
        proof_id: str | None,
        now: int,
        paired: bool,
    ) -> VaultState:
        actor.require_current(now)
        with self._write():
            state = self._owner_state(actor.owner_id, paired=paired)
            if state is None or state.consent_epoch != expected_epoch:
                raise VaultAccessDenied("Private vault consent has changed")
            if enabled:
                row = self._challenge(actor, proof_id, now, paired=paired)
                if (
                    row is None
                    or state.public_key is None
                    or not self._current_scope(state, row)
                    or row["confirmed_key_epoch"] != state.key_epoch
                    or (row["public_key"], row["attachment_public_key"]) != self._keys(state)
                ):
                    raise VaultAccessDenied("Confirm the private vault keys before enabling capture")
            else:
                retention_seconds = state.retention_seconds
            if enabled and (state.capture_enabled, state.retention_seconds) == (enabled, retention_seconds):
                return state
            if state.consent_epoch >= 2**53 - 1:
                raise VaultAccessDenied("Private vault consent generation cannot advance")
            capture_after = max(state.capture_after, now)
            self._db.execute(
                """UPDATE private_vaults SET capture_enabled=?,retention_seconds=?,capture_after=?,
                   consent_epoch=consent_epoch+1 WHERE owner_id=?""",
                (enabled, retention_seconds, capture_after, state.owner_id),
            )
            return replace(
                state,
                capture_enabled=enabled,
                retention_seconds=retention_seconds,
                capture_after=capture_after,
                consent_epoch=state.consent_epoch + 1,
            )

    @staticmethod
    def _recipient(state: VaultState, public_key: str) -> VaultRecipient:
        return VaultRecipient(state.owner_id, state.vault_id, state.key_epoch, state.consent_epoch, public_key)

    def recipient_for_capture(self, owner_id: int) -> VaultRecipient | None:
        state = self._state("owner_id", owner_id)
        if state is None or state.key_pair is not None or state.public_key is None or not state.capture_enabled:
            return None
        return self._recipient(state, state.public_key)

    def paired_recipients_for_capture(self, owner_id: int) -> PairedVaultRecipients | None:
        state = self.paired_status(owner_id)
        if state is None or state.key_pair is None or not state.capture_enabled:
            return None
        return PairedVaultRecipients(
            self._recipient(state, state.key_pair.record_key), self._recipient(state, state.key_pair.attachment_key)
        )

    def paired_writes(self) -> "PairedVaultWrites":
        return PairedVaultWrites(self)

    def _authorize_write(self, ref: RecordRef, now: int, *, paired: bool, role: Role) -> VaultState:
        state = self._state("vault_id", ref.vault_id)
        if (
            state is None
            or not state.capture_enabled
            or state.public_key is None
            or (state.key_pair is not None) != paired
            or (state.key_epoch, state.consent_epoch) != (ref.key_epoch, ref.consent_epoch)
        ):
            raise VaultAccessDenied("Private vault write no longer authorized")
        if self._db.execute(
            "SELECT 1 FROM private_vault_record_exclusions WHERE (vault_id,kind,identity)=(?,?,?)",
            (ref.vault_id, role, ref.record_id),
        ).fetchone():
            raise VaultAccessDenied(RECORD_ERASED)
        key = state.key_pair.attachment_key if state.key_pair is not None and role == "attachment" else state.public_key
        if key_fingerprint(key) != ref.recipient_fingerprint:
            raise VaultAccessDenied("Private vault recipient role does not match")
        if ref.expires_at is not None and ref.expires_at <= now:
            raise VaultAccessDenied("Private record already expired")
        if state.retention_seconds is not None and (
            ref.expires_at is None or ref.expires_at > now + state.retention_seconds
        ):
            raise VaultAccessDenied("Private record exceeds the authorized retention")
        return state

    def append(self, record: SealedRecord, *, now: int, author: AuthorWritePermit | None = None) -> bool:
        return self._append(record, now=now, author=author, paired=False)

    def _append(self, record: SealedRecord, *, now: int, author: AuthorWritePermit | None, paired: bool) -> bool:
        """Check current consent, key and author policy at the commit boundary."""
        ref = record.ref
        with self._write():
            state = self._authorize_write(ref, now, paired=paired, role="record")
            self._require_record_format(record, paired=paired)
            author_tag = self._record_author(ref, state, author, now=now)
            return self._insert_record(record, state.owner_id, author_tag, now=now)

    @staticmethod
    def _require_record_format(record: SealedRecord, *, paired: bool) -> None:
        if paired and (not record.ciphertext.startswith(HPKE_MAGIC) or len(record.ciphertext) <= HPKE_OVERHEAD):
            raise VaultAccessDenied("Paired vault record requires the HPKE format")

    def _record_author(
        self, ref: RecordRef, state: VaultState, author: AuthorWritePermit | None, *, now: int
    ) -> bytes | None:
        author_tag = self._authors.authorize_record(ref, author)
        if author is not None:
            if not state.capture_after < author.sent_at <= now:
                raise VaultAccessDenied("Private record is outside the authorized intake period")
            duration = state.retention_seconds
            if ref.expires_at != (None if duration is None else author.sent_at + duration):
                raise VaultAccessDenied("Private record has a different retention deadline")
        return author_tag

    def _insert_record(self, record: SealedRecord, owner_id: int, author_tag: bytes | None, *, now: int) -> bool:
        ref = record.ref
        inserted = self._db.execute(
            """INSERT INTO private_vault_records_v2(
                 vault_id,record_id,key_epoch,consent_epoch,recipient_fingerprint,expires_at,ciphertext,author_tag
            ) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(vault_id,record_id) DO NOTHING""",
            (
                ref.vault_id,
                ref.record_id,
                ref.key_epoch,
                ref.consent_epoch,
                ref.recipient_fingerprint,
                ref.expires_at,
                record.ciphertext,
                author_tag,
            ),
        ).rowcount
        if not inserted:
            row = self._db.execute(
                "SELECT author_tag FROM private_vault_records_v2 WHERE vault_id=? AND record_id=?",
                (ref.vault_id, ref.record_id),
            ).fetchone()
            if row["author_tag"] != author_tag or self.get(owner_id, ref.record_id, now=now) != record:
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

    @staticmethod
    def _attachment(row: sqlite3.Row) -> StoredAttachment:
        ref = RecordRef(
            row["vault_id"],
            row["record_id"],
            row["key_epoch"],
            row["consent_epoch"],
            row["recipient_fingerprint"],
            row["expires_at"],
        )
        return StoredAttachment(ref, row["parent_id"], CiphertextFile(row["ciphertext_size"], row["ciphertext_sha256"]))

    def get_attachment(self, owner_id: int, record_id: str, *, now: int) -> StoredAttachment | None:
        row = self._db.execute(
            """SELECT a.* FROM private_vault_attachments a
            JOIN private_vaults v ON v.vault_id=a.vault_id
            JOIN private_vault_records_v2 r ON (r.vault_id,r.record_id)=(a.vault_id,a.parent_id)
            WHERE v.owner_id=? AND a.record_id=?
            AND (a.expires_at IS NULL OR a.expires_at>?) AND (r.expires_at IS NULL OR r.expires_at>?)""",
            (owner_id, record_id, now, now),
        ).fetchone()
        return self._attachment(row) if row is not None else None

    def append_attachment(self, staged: StagedAttachment, files: CiphertextFiles, *, now: int) -> bool:
        return self._append_attachment(staged, files, now=now, paired=False)

    def _append_attachment(self, staged: StagedAttachment, files: CiphertextFiles, *, now: int, paired: bool) -> bool:
        attachment = staged.attachment
        ref = attachment.ref
        with self._write():
            state = self._authorize_attachment(attachment, now=now, paired=paired)
            old = self.get_attachment(state.owner_id, ref.record_id, now=now)
            if old is None:
                self._insert_attachment(staged, files, paired=paired)
                return True
            if old != attachment:
                raise RecordConflict("Private attachment identity is already in use")
        # Read potentially large ciphertext without holding a SQLite write lock.
        files.verify(attachment)
        with self._write():
            state = self._authorize_attachment(attachment, now=now, paired=paired)
            if self.get_attachment(state.owner_id, ref.record_id, now=now) != attachment:
                raise VaultAccessDenied("Private attachment changed during verification")
        return False

    def _authorize_attachment(self, attachment: StoredAttachment, *, now: int, paired: bool) -> VaultState:
        self._authors.authorize_writer()
        ref = attachment.ref
        state = self._authorize_write(ref, now, paired=paired, role="attachment")
        parent = self.get(state.owner_id, attachment.parent_id, now=now)
        if (
            parent is None
            or parent.ref
            != replace(
                ref,
                record_id=attachment.parent_id,
                recipient_fingerprint=key_fingerprint(state.public_key),
                expires_at=parent.ref.expires_at,
            )
            or (
                parent.ref.expires_at is not None and (ref.expires_at is None or ref.expires_at > parent.ref.expires_at)
            )
        ):
            raise VaultAccessDenied("Private attachment parent no longer authorized")
        return state

    def _insert_attachment(
        self, staged: StagedAttachment, files: CiphertextFiles, *, paired: bool, reserved_hidden: bool = False
    ) -> None:
        attachment = staged.attachment
        ref = attachment.ref
        if self._db.execute(
            "SELECT 1 FROM private_vault_hidden_cleanup WHERE vault_id=? AND record_id=?",
            (ref.vault_id, ref.record_id),
        ).fetchone():
            raise RecordConflict("Private attachment expiry is still pending")
        if (
            not reserved_hidden
            and self._db.execute(
                "SELECT 1 FROM private_vault_live_history WHERE vault_id=? AND record_id=? AND retained=0",
                (ref.vault_id, attachment.parent_id),
            ).fetchone()
        ):
            raise VaultAccessDenied("An unretained attachment must be published with its parent")
        # A crash before the index commit can leave an unindexed ciphertext link, never plaintext.
        if paired:
            files.install(staged, required_prefix=AGE_MAGIC)
        else:
            files.install(staged)
        self._db.execute(
            """INSERT INTO private_vault_attachments(vault_id,record_id,parent_id,key_epoch,consent_epoch,
               recipient_fingerprint,expires_at,ciphertext_size,ciphertext_sha256) VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                ref.vault_id,
                ref.record_id,
                attachment.parent_id,
                ref.key_epoch,
                ref.consent_epoch,
                ref.recipient_fingerprint,
                ref.expires_at,
                attachment.receipt.size,
                attachment.receipt.sha256,
            ),
        )

    def _stored_capture(
        self, ref: RecordRef, state: VaultState, *, now: int, author_tag: bytes | None
    ) -> StoredAttachment | None:
        record = self.get(state.owner_id, ref.record_id, now=now)
        if record is None:
            return None
        rows = self._db.execute(
            "SELECT * FROM private_vault_attachments WHERE vault_id=? AND parent_id=? LIMIT 33",
            (ref.vault_id, ref.record_id),
        ).fetchall()
        saved_author = self._db.execute(
            "SELECT author_tag FROM private_vault_records_v2 WHERE vault_id=? AND record_id=?",
            (ref.vault_id, ref.record_id),
        ).fetchone()[0]
        if record.ref != ref or saved_author != author_tag or len(rows) != 1:
            raise RecordConflict("Private capture identity is already in use")
        attachment = self._attachment(rows[0])
        self._authorize_attachment(attachment, now=now, paired=True)
        return attachment

    def _capture_attachment(self, ref: RecordRef, *, now: int, author: AuthorWritePermit) -> StoredAttachment | None:
        with self._write():
            state = self._authorize_write(ref, now, paired=True, role="record")
            author_tag = self._record_author(ref, state, author, now=now)
            return self._stored_capture(ref, state, now=now, author_tag=author_tag)

    def _history_head(self, ref: RecordRef, route_id: str, *, now: int) -> CaptureHistoryHead | None:
        if self._db.execute(
            "SELECT 1 FROM private_vault_record_exclusions WHERE (vault_id,kind,identity)=(?,'route',?)",
            (ref.vault_id, route_id),
        ).fetchone():
            raise VaultAccessDenied(RECORD_ERASED)
        row = self._db.execute(
            """SELECT r.record_id,r.expires_at,r.author_tag,h.sent_at,h.changed_at,h.kind,h.position
               FROM private_vault_live_history h JOIN private_vault_records_v2 r
               ON (r.vault_id,r.record_id)=(h.vault_id,h.record_id)
               WHERE h.vault_id=? AND h.route_id=? AND r.key_epoch=? AND r.consent_epoch=?
               AND r.recipient_fingerprint=? AND (r.expires_at IS NULL OR r.expires_at>?)
               AND (h.retained=1 OR h.context_until>?)
               ORDER BY h.position DESC LIMIT 1""",
            (ref.vault_id, route_id, ref.key_epoch, ref.consent_epoch, ref.recipient_fingerprint, now, now),
        ).fetchone()
        if row is None:
            return None
        if row["author_tag"] is None:
            raise VaultAccessDenied("Private capture history lacks author evidence")
        return CaptureHistoryHead(
            replace(ref, record_id=row["record_id"], expires_at=row["expires_at"]),
            row["sent_at"],
            row["changed_at"],
            row["kind"],
            row["position"],
            row["author_tag"],
        )

    def _check_history(
        self, ref: RecordRef, change: CaptureHistoryChange, author: AuthorWritePermit, *, now: int
    ) -> None:
        previous = self._history_head(ref, change.route_id, now=now)
        if (
            previous != change.previous
            or author.sent_at != change.sent_at
            or change.changed_at > now + 30
            or (ref.expires_at is not None and change.context_until > ref.expires_at)
            or (previous is None and (change.kind == "deleted" or change.context_until <= now))
            or (
                previous is not None
                and (
                    previous.kind == "deleted"
                    or change.kind == "initial"
                    or previous.sent_at != change.sent_at
                    or previous.author_tag != author.vault_tag
                    or previous.changed_at > change.changed_at
                )
            )
        ):
            raise VaultAccessDenied("Private capture history changed before publication")

    def _require_hidden_room(
        self, record: SealedRecord, change: CaptureHistoryChange, attachment_bytes: int = 0
    ) -> None:
        if change.kind != "initial" or change.retain_initial:
            return
        self._check_hidden_growth(
            record.ref.vault_id, objects=1 + bool(attachment_bytes), size=len(record.ciphertext) + attachment_bytes
        )

    def _check_hidden_growth(self, vault_id: str, *, objects: int, size: int):
        usage = self._db.execute(
            """SELECT coalesce(sum(objects),0),coalesce(sum(bytes),0),
               coalesce(sum(CASE WHEN vault_id=? THEN objects ELSE 0 END),0),
               coalesce(sum(CASE WHEN vault_id=? THEN bytes ELSE 0 END),0)
               FROM (
                  SELECT vault_id,objects,ciphertext_bytes AS bytes FROM private_vault_live_history WHERE retained=0
                  UNION ALL
                  SELECT vault_id,1,ciphertext_bytes FROM private_vault_hidden_cleanup
               )""",
            (vault_id, vault_id),
        ).fetchone()
        all_objects, all_bytes, owner_objects, owner_bytes = usage
        budget = self._hidden_budget
        if (
            owner_objects + objects > budget.per_vault_objects
            or owner_bytes + size > budget.per_vault_bytes
            or all_objects + objects > budget.all_vaults_objects
            or all_bytes + size > budget.all_vaults_bytes
        ):
            raise HiddenContextFull("Private capture exceeds the hidden context budget")

    def _check_hidden_media_room(
        self,
        record: SealedRecord,
        change: CaptureHistoryChange,
        attachment_limit: int,
        *,
        now: int,
        author: AuthorWritePermit,
    ) -> None:
        if change.kind != "initial":
            return
        if not positive_integer(attachment_limit):
            raise ValueError("Invalid private attachment budget")
        ref = record.ref
        with self._write():
            state = self._authorize_write(ref, now, paired=True, role="record")
            self._record_author(ref, state, author, now=now)
            self._check_history(ref, change, author, now=now)
            self._require_hidden_room(record, change, attachment_limit)

    def _publish_history(
        self, record: SealedRecord, change: CaptureHistoryChange, author_tag: bytes, *, attachment_bytes: int = 0
    ) -> None:
        ref = record.ref
        retained = change.kind != "initial" or change.retain_initial
        self._db.execute(
            """INSERT INTO private_vault_live_history
               (vault_id,record_id,route_id,sent_at,changed_at,context_until,kind,position,retained,objects,ciphertext_bytes)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                ref.vault_id,
                ref.record_id,
                change.route_id,
                change.sent_at,
                change.changed_at,
                change.context_until,
                change.kind,
                change.position,
                retained,
                1 + bool(attachment_bytes),
                len(record.ciphertext) + attachment_bytes,
            ),
        )
        # Replace evidence only after the history insert succeeds, in the same
        # transaction. A deleted or superseded version no longer needs it.
        if change.previous:
            self._db.execute(
                "UPDATE private_vault_page_order SET proof=NULL,proof_until=NULL WHERE vault_id=? AND record_id=?",
                (ref.vault_id, change.previous.ref.record_id),
            )
        if change.proof is not None or change.sequence is not None:
            self._db.execute(
                "UPDATE private_vault_page_order SET proof=?,proof_until=?,sequence_key=? WHERE vault_id=? AND record_id=?",
                (
                    change.proof,
                    change.context_until if change.proof else None,
                    -(change.sequence or change.position),
                    ref.vault_id,
                    ref.record_id,
                ),
            )
        if retained:
            self._db.execute(
                """UPDATE private_vault_live_history SET retained=1 WHERE vault_id=? AND route_id=?
                   AND record_id IN (SELECT record_id FROM private_vault_records_v2
                   WHERE vault_id=? AND key_epoch=? AND consent_epoch=? AND recipient_fingerprint=? AND author_tag=?)""",
                (
                    ref.vault_id,
                    change.route_id,
                    ref.vault_id,
                    ref.key_epoch,
                    ref.consent_epoch,
                    ref.recipient_fingerprint,
                    author_tag,
                ),
            )

    def _append_history(
        self, record: SealedRecord, change: CaptureHistoryChange, *, now: int, author: AuthorWritePermit, job=None
    ) -> bool:
        ref = record.ref
        with self._write():
            state = self._authorize_write(ref, now, paired=True, role="record")
            self._require_record_format(record, paired=True)
            tag = self._record_author(ref, state, author, now=now)
            self._check_history(ref, change, author, now=now)
            self._require_hidden_room(record, change)
            inserted = self._insert_record(record, state.owner_id, tag, now=now)
            if inserted:
                self._publish_history(record, change, tag)
                if job is not None:
                    if job.parent != ref or job.valid_until > change.context_until:
                        raise ValueError("Invalid pending attachment binding")
                    self._db.execute(
                        """INSERT INTO private_vault_media_retries
                        (vault_id,parent_id,child_id,due_at,valid_until,attempts,descriptor)
                        VALUES (?,?,?,?,?,0,?)""",
                        (*job.key, now, job.valid_until, job.descriptor),
                    )
            return inserted

    def media_bytes(self, vault_id: str) -> int:
        row = self._db.execute("SELECT bytes FROM private_vault_media_usage WHERE vault_id=?", (vault_id,)).fetchone()
        return row[0] if row else 0

    def _append_capture(
        self,
        record: SealedRecord,
        staged: StagedAttachment,
        files: CiphertextFiles,
        *,
        now: int,
        author: AuthorWritePermit,
        quota_bytes: int,
        history: CaptureHistoryChange | None = None,
    ) -> None:
        """Publish the sealed record and its one attachment in the same index transaction."""
        ref, child = record.ref, staged.attachment
        if (
            child.parent_id != ref.record_id
            or replace(child.ref, record_id=ref.record_id, recipient_fingerprint=ref.recipient_fingerprint) != ref
        ):
            raise ValueError("Private capture attachment does not belong to its record")
        if not positive_integer(quota_bytes):
            raise ValueError("Invalid private capture quota")
        with self._write():
            state = self._authorize_write(ref, now, paired=True, role="record")
            self._require_record_format(record, paired=True)
            author_tag = self._record_author(ref, state, author, now=now)
            if self._stored_capture(ref, state, now=now, author_tag=author_tag) is not None:
                raise RecordConflict("Private capture already exists")
            used = self.media_bytes(ref.vault_id)
            if used + child.receipt.size > quota_bytes:
                raise VaultAccessDenied("Private capture exceeds the ciphertext quota")
            if history is not None:
                self._check_history(ref, history, author, now=now)
                self._require_hidden_room(record, history, child.receipt.size)
            self._insert_record(record, state.owner_id, author_tag, now=now)
            self._authorize_attachment(child, now=now, paired=True)
            self._insert_attachment(staged, files, paired=True)
            self._db.execute(
                "INSERT INTO private_vault_ordinary_captures(vault_id,record_id) VALUES (?,?)",
                (child.ref.vault_id, child.ref.record_id),
            )
            if history is not None:
                self._publish_history(record, history, author_tag, attachment_bytes=child.receipt.size)

    def require_hidden_objects(self, files: CiphertextFiles) -> Path:
        main = next(row[2] for row in self._db.execute("PRAGMA database_list") if row[1] == "main")
        database = Path(main)
        if (
            not database.is_absolute()
            or database.resolve(strict=True) != database
            or database.parent / "objects" != files.root
            or files.root.resolve(strict=True) != files.root
        ):
            raise VaultAccessDenied("Private expiry object directory does not belong to this archive")
        return database.parent

    def _require_hidden_scope(self, owner_id: int, vault_id: str) -> None:
        state = self._owner_state(owner_id, paired=True)
        if state is None or state.vault_id != vault_id or state.key_pair is None or state.consent_epoch == 0:
            raise VaultAccessDenied("Private expiry scope is unavailable")
        if not has_durable_writes(self._db):
            raise VaultAccessDenied("Private expiry requires durable SQLite writes")

    def _hidden_pending(self, vault_id: str, limit: int) -> tuple[ExpiredHiddenObject, ...]:
        pending = []
        for vault, record, size, live in self._db.execute(
            """SELECT q.vault_id,q.record_id,q.ciphertext_bytes,a.record_id
               FROM private_vault_hidden_cleanup q LEFT JOIN private_vault_attachments a
               ON (a.vault_id,a.record_id)=(q.vault_id,q.record_id)
               WHERE q.vault_id=? ORDER BY q.record_id LIMIT ?""",
            (vault_id, limit),
        ):
            if live is not None:
                raise VaultAccessDenied("A pending private expiry object still has a live index")
            pending.append(ExpiredHiddenObject(vault, record, size))
        return tuple(pending)

    def expire_hidden(
        self, owner_id: int, vault_id: str, *, now: int, limit: int, include_retained: bool = False
    ) -> HiddenExpiryBatch:
        """Delete a bounded set of expired context, leaving a receipt before any file unlink."""
        if (
            not positive_integer(owner_id)
            or not isinstance(vault_id, str)
            or not OPAQUE_ID.fullmatch(vault_id)
            or not positive_integer(now)
            or type(limit) is not int
            or not 1 <= limit <= MAX_HIDDEN_SWEEP_BATCH
        ):
            raise ValueError("Invalid private expiry batch")
        with self._write():
            self._require_hidden_scope(owner_id, vault_id)
            pending = self._hidden_pending(vault_id, limit)
            if len(pending) == limit:
                return HiddenExpiryBatch(0, pending)
            expired = self._db.execute(
                """SELECT record_id,objects FROM private_vault_live_history
                   WHERE vault_id=? AND retained=0 AND context_until<=?
                   ORDER BY context_until,record_id LIMIT ?""",
                (vault_id, now, limit - len(pending)),
            ).fetchall()
            if include_retained:
                # The authenticated deadline already makes these records unreadable. Reuse
                # the durable unlink queue without appending one witness event per timer tick.
                seen = {record for record, _ in expired}
                for (record,) in self._db.execute(
                    """SELECT record_id FROM private_vault_records_v2
                       WHERE vault_id=? AND expires_at<=? ORDER BY expires_at LIMIT ?""",
                    (vault_id, now, limit - len(pending)),
                ):
                    if len(expired) + len(pending) >= limit:
                        break
                    if record not in seen:
                        expired.append((record, None))
            for row in expired:
                record_id, objects = row
                linked = self._db.execute(
                    """SELECT record_id,ciphertext_size FROM private_vault_attachments
                       WHERE vault_id=? AND parent_id=? LIMIT 33""",
                    (vault_id, record_id),
                ).fetchall()
                if objects is not None and len(linked) != objects - 1:
                    raise VaultAccessDenied("Private expiry attachment inventory changed")
                if len(linked) > MAX_HIDDEN_SWEEP_BATCH:
                    raise VaultAccessDenied("Unexpected number of expired attachments")
                self._db.executemany(
                    "INSERT INTO private_vault_hidden_cleanup VALUES (?,?,?)",
                    ((vault_id, child_id, child_size) for child_id, child_size in linked),
                )
                self._db.execute(
                    "DELETE FROM private_vault_records_v2 WHERE vault_id=? AND record_id=?",
                    (vault_id, record_id),
                )
            return HiddenExpiryBatch(len(expired), self._hidden_pending(vault_id, limit))

    def complete_hidden_expiry(self, owner_id: int, vault_id: str, objects: tuple[ExpiredHiddenObject, ...]) -> None:
        if len(objects) > MAX_HIDDEN_SWEEP_BATCH or any(item.vault_id != vault_id for item in objects):
            raise ValueError("Invalid private expiry receipt")
        with self._write():
            self._require_hidden_scope(owner_id, vault_id)
            self._db.executemany(
                """DELETE FROM private_vault_hidden_cleanup
                   WHERE vault_id=? AND record_id=? AND ciphertext_bytes=?""",
                ((item.vault_id, item.record_id, item.size) for item in objects),
            )

    def reconcile_attachments_stopped(self, files: CiphertextFiles) -> int:
        with self._write():
            rows = self._db.execute("SELECT * FROM private_vault_attachments")
            return files.reconcile_stopped(self._attachment(row) for row in rows)

    def purge_expired(self, *, now: int) -> int:
        """Offline unmanaged rehearsal only; managed expiry has its own authorities."""
        with self._write():
            if self._db.execute("SELECT 1 FROM private_vault_erasure_applied LIMIT 1").fetchone():
                raise VaultAccessDenied("Use the managed private vault expiry authority")
            self._purge_challenges(now)
            from prototypes.private_vault.timeline_index import before_attachment_erasure

            before_attachment_erasure(self._db, expires_through=now)
            self._db.execute("DELETE FROM private_vault_attachments WHERE expires_at<=?", (now,))
            return self._db.execute(
                """DELETE FROM private_vault_records_v2 AS r WHERE expires_at<=? OR EXISTS (
                   SELECT 1 FROM private_vault_live_history h WHERE (h.vault_id,h.record_id)=(r.vault_id,r.record_id)
                   AND h.retained=0 AND h.context_until<=?)""",
                (now, now),
            ).rowcount


class PairedVaultWrites:
    """An explicit write port; a single-key caller cannot select it by supplying a reference."""

    def __init__(self, store: SQLiteVaultStore):
        self._store = store

    def append(self, record: SealedRecord, *, now: int, author: AuthorWritePermit | None = None) -> bool:
        return self._store._append(record, now=now, author=author, paired=True)

    def append_attachment(self, staged: StagedAttachment, files: CiphertextFiles, *, now: int) -> bool:
        return self._store._append_attachment(staged, files, now=now, paired=True)

    def capture_attachment(self, ref: RecordRef, *, now: int, author: AuthorWritePermit) -> StoredAttachment | None:
        """Read an authorized immutable receipt, not a verification of the bytes."""
        return self._store._capture_attachment(ref, now=now, author=author)

    def proof(self, ref: RecordRef, *, now: int) -> bytes | None:
        row = self._store._db.execute(
            "SELECT proof FROM private_vault_page_order WHERE vault_id=? AND record_id=? AND proof_until>?",
            (ref.vault_id, ref.record_id, now),
        ).fetchone()
        return row[0] if row else None

    def advance_proof(self, ref: RecordRef, previous: bytes, next_proof: bytes) -> bool:
        with self._store._write():
            return bool(
                self._store._db.execute(
                    "UPDATE private_vault_page_order SET proof=? WHERE vault_id=? AND record_id=? AND proof=?",
                    (next_proof, ref.vault_id, ref.record_id, previous),
                ).rowcount
            )

    def forget_proofs(self, *, owner: int | None = None, author: int | None = None) -> None:
        db = self._store._db
        with self._store._write():
            if author is not None:
                for vault, tag in self._store._authors.exclusion(author).targets:
                    db.execute(
                        """UPDATE private_vault_page_order SET proof=NULL,proof_until=NULL
                        WHERE vault_id=? AND record_id IN
                        (SELECT record_id FROM private_vault_records_v2 WHERE vault_id=? AND author_tag=?)""",
                        (vault, vault, tag),
                    )
                    db.execute(
                        """UPDATE private_vault_media_retries SET descriptor=NULL WHERE vault_id=? AND descriptor IS NOT NULL
                        AND parent_id IN (SELECT record_id FROM private_vault_records_v2 WHERE vault_id=? AND author_tag=?)""",
                        (vault, vault, tag),
                    )
            elif owner is not None:
                db.execute(
                    """UPDATE private_vault_page_order SET proof=NULL,proof_until=NULL
                    WHERE vault_id=(SELECT vault_id FROM private_vaults WHERE owner_id=?) AND proof IS NOT NULL""",
                    (owner,),
                )

                db.execute(
                    """UPDATE private_vault_media_retries SET descriptor=NULL WHERE descriptor IS NOT NULL
                       AND vault_id=(SELECT vault_id FROM private_vaults WHERE owner_id=?)""",
                    (owner,),
                )

    def history_head(self, ref: RecordRef, route_id: str, *, now: int) -> CaptureHistoryHead | None:
        return self._store._history_head(ref, route_id, now=now)

    def append_history(
        self, record: SealedRecord, change: CaptureHistoryChange, *, now: int, author: AuthorWritePermit, job=None
    ) -> bool:
        return self._store._append_history(record, change, now=now, author=author, job=job)

    def check_hidden_media_room(
        self,
        record: SealedRecord,
        change: CaptureHistoryChange,
        attachment_limit: int,
        *,
        now: int,
        author: AuthorWritePermit,
    ) -> None:
        self._store._check_hidden_media_room(record, change, attachment_limit, now=now, author=author)

    def append_capture(
        self,
        record: SealedRecord,
        staged: StagedAttachment,
        files: CiphertextFiles,
        *,
        now: int,
        author: AuthorWritePermit,
        quota_bytes: int,
        history: CaptureHistoryChange | None = None,
    ) -> None:
        self._store._append_capture(
            record, staged, files, now=now, author=author, quota_bytes=quota_bytes, history=history
        )
