"""Key confirmation and consent for the inactive private archive."""

import hashlib
import json
import re
import secrets
from dataclasses import asdict, dataclass, field
from typing import Literal, Protocol
from uuid import uuid4

from archive.private_vault import OPAQUE_ID, RecordSealer, VaultKeyPair, positive_integer, seal_info, valid_public_key

CHALLENGE_FORMAT = "threaddock.private-vault.key-proof.v1"
CHALLENGE_TTL = 120
MAX_RETENTION_SECONDS = 3650 * 24 * 3600
PROOF = re.compile(r"[A-Za-z0-9_-]{43}")
SESSION_HASH = re.compile(r"[0-9a-f]{64}")
Purpose = Literal["enroll", "recover"]


class VaultAccessDenied(ValueError):
    """The operation does not match the authorized vault or current state."""


@dataclass(frozen=True, slots=True)
class VerifiedVaultSession:
    """Built from a verified server session, never from request parameters."""

    owner_id: int
    session_hash: str = field(repr=False)
    expires_at: int

    def require_current(self, now: int) -> None:
        if (
            not positive_integer(now)
            or not positive_integer(self.owner_id)
            or not isinstance(self.session_hash, str)
            or not SESSION_HASH.fullmatch(self.session_hash)
            or not positive_integer(self.expires_at)
            or self.expires_at <= now
        ):
            raise VaultAccessDenied("Private vault authorization expired")


@dataclass(frozen=True, slots=True)
class VaultState:
    owner_id: int
    vault_id: str
    key_epoch: int
    consent_epoch: int
    public_key: str | None = field(repr=False)
    capture_enabled: bool
    retention_seconds: int | None
    capture_after: int
    key_pair: VaultKeyPair | None = None


@dataclass(frozen=True, slots=True)
class ChallengeRef:
    challenge_id: str
    owner_id: int
    vault_id: str
    purpose: Purpose
    key_epoch: int
    consent_epoch: int
    expires_at: int

    def seal_info(self) -> bytes:
        return seal_info(
            CHALLENGE_FORMAT,
            (
                self.challenge_id,
                self.owner_id,
                self.vault_id,
                self.purpose,
                self.key_epoch,
                self.consent_epoch,
                self.expires_at,
            ),
        )


@dataclass(frozen=True, slots=True)
class KeyChallenge:
    ref: ChallengeRef
    ciphertext: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class KeyProof:
    challenge_id: str
    owner_id: int
    vault_id: str
    key_epoch: int


class EnrollmentStore(Protocol):
    def ensure(self, owner_id: int) -> VaultState: ...

    def status(self, owner_id: int) -> VaultState | None: ...

    def issue(
        self, actor: VerifiedVaultSession, ref: ChallengeRef, public_key: str, digest: bytes, *, now: int
    ) -> None: ...

    def confirm(
        self, actor: VerifiedVaultSession, challenge_id: str, purpose: Purpose, digest: bytes, *, now: int
    ) -> KeyProof: ...

    def set_capture(
        self,
        actor: VerifiedVaultSession,
        *,
        expected_epoch: int,
        enabled: bool,
        retention_seconds: int | None,
        proof_id: str | None,
        now: int,
    ) -> VaultState: ...


def answer_digest(answer: str) -> bytes:
    return hashlib.sha256(b"ThreadDock private vault proof v1\0" + answer.encode("ascii")).digest()


def validate_capture_request(
    expected_epoch: int, enabled: bool, retention_seconds: int | None, proof_id: str | None
) -> None:
    if (
        type(expected_epoch) is not int
        or not 0 <= expected_epoch < 2**53
        or type(enabled) is not bool
        or (proof_id is not None and (not isinstance(proof_id, str) or not OPAQUE_ID.fullmatch(proof_id)))
        or (
            retention_seconds is not None
            and (type(retention_seconds) is not int or not 0 < retention_seconds <= MAX_RETENTION_SECONDS)
        )
    ):
        raise VaultAccessDenied("Invalid private vault consent")


class VaultEnrollment:
    def __init__(self, store: EnrollmentStore, sealer: RecordSealer):
        self._store = store
        self._sealer = sealer

    def status(self, actor: VerifiedVaultSession, *, now: int) -> VaultState | None:
        actor.require_current(now)
        return self._store.status(actor.owner_id)

    def begin_enrollment(self, actor: VerifiedVaultSession, public_key: str, *, now: int) -> KeyChallenge:
        actor.require_current(now)
        if not valid_public_key(public_key):
            raise VaultAccessDenied("Invalid private vault recipient")
        state = self._store.ensure(actor.owner_id)
        if state.public_key is not None:
            raise VaultAccessDenied("Private vault already has a key")
        return self._issue(actor, state, "enroll", public_key, now=now)

    def begin_recovery(self, actor: VerifiedVaultSession, *, now: int) -> KeyChallenge:
        actor.require_current(now)
        state = self._store.status(actor.owner_id)
        if state is None or state.public_key is None:
            raise VaultAccessDenied("Private vault has no key to recover")
        return self._issue(actor, state, "recover", state.public_key, now=now)

    def _issue(
        self, actor: VerifiedVaultSession, state: VaultState, purpose: Purpose, public_key: str, *, now: int
    ) -> KeyChallenge:
        ref = ChallengeRef(
            uuid4().hex,
            state.owner_id,
            state.vault_id,
            purpose,
            state.key_epoch,
            state.consent_epoch,
            min(actor.expires_at, now + CHALLENGE_TTL),
        )
        answer = secrets.token_urlsafe(32)
        clear = json.dumps(
            {"format": CHALLENGE_FORMAT, "ref": asdict(ref), "answer": answer}, separators=(",", ":"), allow_nan=False
        ).encode("ascii")
        ciphertext = self._sealer.seal(public_key, clear, info=ref.seal_info())
        self._store.issue(actor, ref, public_key, answer_digest(answer), now=now)
        return KeyChallenge(ref, ciphertext)

    def confirm(
        self, actor: VerifiedVaultSession, challenge_id: str, purpose: Purpose, answer: str, *, now: int
    ) -> KeyProof:
        actor.require_current(now)
        if (
            not isinstance(challenge_id, str)
            or not OPAQUE_ID.fullmatch(challenge_id)
            or purpose not in ("enroll", "recover")
            or not isinstance(answer, str)
            or not PROOF.fullmatch(answer)
        ):
            raise VaultAccessDenied("Invalid private vault key proof")
        return self._store.confirm(actor, challenge_id, purpose, answer_digest(answer), now=now)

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
        validate_capture_request(expected_epoch, enabled, retention_seconds, proof_id)
        return self._store.set_capture(
            actor,
            expected_epoch=expected_epoch,
            enabled=enabled,
            retention_seconds=retention_seconds,
            proof_id=proof_id,
            now=now,
        )
