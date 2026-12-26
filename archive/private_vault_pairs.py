"""Both private vault recipient roles must be confirmed in one session."""

import hashlib
import json
import secrets
from dataclasses import asdict, dataclass, field
from typing import Literal, Protocol
from uuid import uuid4

from archive.private_vault import OPAQUE_ID, RecordSealer, VaultKeyPair, key_fingerprint, seal_info
from archive.private_vault_enrollment import (
    CHALLENGE_TTL,
    PROOF,
    ChallengeRef,
    KeyProof,
    Purpose,
    VaultAccessDenied,
    VaultState,
    VerifiedVaultSession,
    validate_capture_request,
)

PAIR_FORMAT = "threaddock.private-vault.paired-key-proof.v1"
Role = Literal["record", "attachment"]


@dataclass(frozen=True, slots=True)
class PairChallengeRef:
    scope: ChallengeRef
    record_fingerprint: str
    attachment_fingerprint: str

    @classmethod
    def for_keys(cls, scope: ChallengeRef, keys: VaultKeyPair) -> "PairChallengeRef":
        return cls(scope, key_fingerprint(keys.record_key), key_fingerprint(keys.attachment_key))

    def seal_info(self, role: Role) -> bytes:
        ref = self.scope
        return seal_info(
            PAIR_FORMAT,
            (
                ref.challenge_id,
                ref.owner_id,
                ref.vault_id,
                ref.purpose,
                ref.key_epoch,
                ref.consent_epoch,
                ref.expires_at,
                role,
                self.record_fingerprint,
                self.attachment_fingerprint,
            ),
        )


@dataclass(frozen=True, slots=True)
class PairChallenge:
    ref: PairChallengeRef
    record_ciphertext: bytes = field(repr=False)
    attachment_ciphertext: bytes = field(repr=False)


@dataclass(frozen=True, slots=True, repr=False)
class PairAnswers:
    record: str
    attachment: str

    def digests(self) -> "PairDigests":
        if not all(isinstance(answer, str) and PROOF.fullmatch(answer) for answer in (self.record, self.attachment)):
            raise VaultAccessDenied("Invalid private vault paired proof")
        return PairDigests(_answer_digest("record", self.record), _answer_digest("attachment", self.attachment))


@dataclass(frozen=True, slots=True, repr=False)
class PairDigests:
    record: bytes
    attachment: bytes

    def __post_init__(self) -> None:
        if not all(isinstance(digest, bytes) and len(digest) == 32 for digest in (self.record, self.attachment)):
            raise VaultAccessDenied("Invalid private vault paired digests")


@dataclass(frozen=True, slots=True, repr=False)
class PairChallengePlan:
    actor: VerifiedVaultSession
    ref: PairChallengeRef
    keys: VaultKeyPair


@dataclass(frozen=True, slots=True, repr=False)
class SealedPairChallenge:
    plan: PairChallengePlan
    challenge: PairChallenge
    digests: PairDigests


class PairedEnrollmentStore(Protocol):
    def ensure_pair(self, owner_id: int) -> VaultState: ...

    def paired_status(self, owner_id: int) -> VaultState | None: ...

    def issue_pair(
        self, actor: VerifiedVaultSession, ref: PairChallengeRef, keys: VaultKeyPair, digests: PairDigests, *, now: int
    ) -> None: ...

    def confirm_pair(
        self, actor: VerifiedVaultSession, challenge_id: str, purpose: Purpose, digests: PairDigests, *, now: int
    ) -> KeyProof: ...

    def set_paired_capture(
        self,
        actor: VerifiedVaultSession,
        *,
        expected_epoch: int,
        enabled: bool,
        retention_seconds: int | None,
        proof_id: str | None,
        now: int,
    ) -> VaultState: ...


def _answer_digest(role: Role, answer: str) -> bytes:
    return hashlib.sha256(f"{PAIR_FORMAT}:{role}\0{answer}".encode("ascii")).digest()


class PairedVaultEnrollment:
    """The pair protocol neither upgrades nor proves an already bound single key."""

    def __init__(self, store: PairedEnrollmentStore, record_sealer: RecordSealer, attachment_sealer: RecordSealer):
        self._store = store
        self._record_sealer = record_sealer
        self._attachment_sealer = attachment_sealer

    def status(self, actor: VerifiedVaultSession, *, now: int) -> VaultState | None:
        actor.require_current(now)
        return self._store.paired_status(actor.owner_id)

    def begin_enrollment(self, actor: VerifiedVaultSession, keys: VaultKeyPair, *, now: int) -> PairChallenge:
        plan = self.prepare_enrollment(actor, keys, now=now)
        return self.publish_challenge(actor, self.seal_challenge(plan), now=now)

    def begin_recovery(self, actor: VerifiedVaultSession, *, now: int) -> PairChallenge:
        plan = self.prepare_recovery(actor, now=now)
        return self.publish_challenge(actor, self.seal_challenge(plan), now=now)

    def prepare_enrollment(self, actor: VerifiedVaultSession, keys: VaultKeyPair, *, now: int) -> PairChallengePlan:
        actor.require_current(now)
        if not isinstance(keys, VaultKeyPair):
            raise VaultAccessDenied("Invalid private vault key pair")
        state = self._store.ensure_pair(actor.owner_id)
        if state.public_key is not None:
            raise VaultAccessDenied("Private vault already has a key")
        return self._plan(actor, state, "enroll", keys, now=now)

    def prepare_recovery(self, actor: VerifiedVaultSession, *, now: int) -> PairChallengePlan:
        actor.require_current(now)
        state = self._store.paired_status(actor.owner_id)
        if state is None or state.key_pair is None:
            raise VaultAccessDenied("Private vault has no key pair to recover")
        return self._plan(actor, state, "recover", state.key_pair, now=now)

    @staticmethod
    def _plan(
        actor: VerifiedVaultSession, state: VaultState, purpose: Purpose, keys: VaultKeyPair, *, now: int
    ) -> PairChallengePlan:
        scope = ChallengeRef(
            uuid4().hex,
            state.owner_id,
            state.vault_id,
            purpose,
            state.key_epoch,
            state.consent_epoch,
            min(actor.expires_at, now + CHALLENGE_TTL),
        )
        return PairChallengePlan(actor, PairChallengeRef.for_keys(scope, keys), keys)

    def seal_challenge(self, plan: PairChallengePlan) -> SealedPairChallenge:
        """Cryptographic work only. This phase never reads or writes the store."""
        ref, keys = plan.ref, plan.keys
        answers = PairAnswers(secrets.token_urlsafe(32), secrets.token_urlsafe(32))
        record = self._seal(self._record_sealer, keys.record_key, ref, "record", answers.record)
        attachment = self._seal(self._attachment_sealer, keys.attachment_key, ref, "attachment", answers.attachment)
        return SealedPairChallenge(plan, PairChallenge(ref, record, attachment), answers.digests())

    def publish_challenge(self, actor: VerifiedVaultSession, sealed: SealedPairChallenge, *, now: int) -> PairChallenge:
        """Persist both digests together after the caller rechecks the live session."""
        actor.require_current(now)
        plan = sealed.plan
        if plan.actor != actor or sealed.challenge.ref != plan.ref:
            raise VaultAccessDenied("Private vault paired proof scope changed")
        # The store rechecks the vault owner, both epochs and the expiry in its write transaction.
        self._store.issue_pair(actor, plan.ref, plan.keys, sealed.digests, now=now)
        return sealed.challenge

    @staticmethod
    def _seal(sealer: RecordSealer, public_key: str, ref: PairChallengeRef, role: Role, answer: str) -> bytes:
        clear = json.dumps(
            {"format": PAIR_FORMAT, "ref": asdict(ref), "role": role, "answer": answer},
            separators=(",", ":"),
            allow_nan=False,
        ).encode("ascii")
        return sealer.seal(public_key, clear, info=ref.seal_info(role))

    def confirm(
        self, actor: VerifiedVaultSession, challenge_id: str, purpose: Purpose, answers: PairAnswers, *, now: int
    ) -> KeyProof:
        actor.require_current(now)
        if (
            not isinstance(challenge_id, str)
            or not OPAQUE_ID.fullmatch(challenge_id)
            or purpose not in ("enroll", "recover")
            or not isinstance(answers, PairAnswers)
        ):
            raise VaultAccessDenied("Invalid private vault paired proof")
        return self._store.confirm_pair(actor, challenge_id, purpose, answers.digests(), now=now)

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
        return self._store.set_paired_capture(
            actor,
            expected_epoch=expected_epoch,
            enabled=enabled,
            retention_seconds=retention_seconds,
            proof_id=proof_id,
            now=now,
        )
