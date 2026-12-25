"""Author exclusion and its audit checkpoint for the synthetic Vault store."""

import hmac
import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field

from archive.private_vault import OPAQUE_ID, AuthorWritePermit, RecordRef, positive_integer
from archive.private_vault_enrollment import VaultAccessDenied

AUTHOR_POLICY_SCHEMA = """
CREATE TABLE private_vault_author_control (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1),
 key_id BLOB NOT NULL CHECK(length(key_id)=32)
) STRICT;
CREATE TABLE private_vault_author_changes (
 revision INTEGER PRIMARY KEY CHECK(revision>0),
 policy_tag BLOB NOT NULL CHECK(length(policy_tag)=32),
 excluded INTEGER NOT NULL CHECK(excluded IN (0,1)),
 blocked_through INTEGER NOT NULL CHECK(blocked_through>0),
 previous_mac BLOB NOT NULL CHECK(length(previous_mac)=32),
 mac BLOB NOT NULL CHECK(length(mac)=32)
) STRICT;
CREATE INDEX private_vault_author_latest ON private_vault_author_changes(policy_tag,revision DESC);
"""


@dataclass(frozen=True, slots=True)
class AuthorDecision:
    revision: int = 0
    excluded: bool = False
    blocked_through: int = 0

    def permits(self, sent_at: int) -> bool:
        return not self.excluded and sent_at > self.blocked_through


@dataclass(frozen=True, slots=True)
class AuthorPolicyReceipt:
    decision: AuthorDecision
    removed_records: int


@dataclass(frozen=True, slots=True)
class AuthorCheckpoint:
    revision: int
    mac: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if (
            type(self.revision) is not int
            or not 0 <= self.revision < 2**53
            or not isinstance(self.mac, bytes)
            or len(self.mac) != 32
        ):
            raise ValueError("Invalid private author checkpoint")


@dataclass(frozen=True, slots=True, repr=False)
class AuthorExclusion:
    """Replayable removal selectors, without a clear sender or chat ID."""

    policy_tag: bytes
    targets: tuple[tuple[str, bytes], ...]

    def __post_init__(self) -> None:
        if (
            not isinstance(self.policy_tag, bytes)
            or len(self.policy_tag) != 32
            or not isinstance(self.targets, tuple)
            or len(self.targets) > 512
        ):
            raise ValueError("Invalid private author erasure scope")
        previous = ""
        for vault, tag in self.targets:
            if not isinstance(vault, str) or not OPAQUE_ID.fullmatch(vault) or previous >= vault:
                raise ValueError("Invalid private author erasure scope")
            if not isinstance(tag, bytes) or len(tag) != 32:
                raise ValueError("Invalid private author erasure scope")
            previous = vault


def _wire(parts: tuple) -> bytes:
    return json.dumps(parts, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


class AuthorLedger:
    """Use the vault DB transaction supplied by the calling store for mutations."""

    def __init__(self, database: sqlite3.Connection, routing_key: bytes | None):
        if routing_key is not None and (not isinstance(routing_key, bytes) or len(routing_key) != 32):
            raise ValueError("Invalid private author routing key")
        self._db, self._key = database, routing_key

    def _tag(self, domain: bytes, *parts) -> bytes:
        if self._key is None:
            raise VaultAccessDenied("Private author policy key unavailable")
        return hmac.digest(self._key, b"ThreadDock private author v1\0" + domain + b"\0" + _wire(parts), "sha256")

    def _enabled(self) -> bool:
        row = self._db.execute("SELECT key_id FROM private_vault_author_control WHERE singleton=1").fetchone()
        if row is None:
            tagged = self._db.execute(
                "SELECT 1 FROM private_vault_records_v2 WHERE author_tag IS NOT NULL LIMIT 1"
            ).fetchone()
            changes = self._db.execute("SELECT 1 FROM private_vault_author_changes LIMIT 1").fetchone()
            if tagged is not None or changes is not None:
                raise VaultAccessDenied("Private author policy control is missing")
            return False
        if not hmac.compare_digest(row["key_id"], self._tag(b"key-id")):
            raise VaultAccessDenied("Private author policy key changed")
        return True

    def _require_enabled(self) -> None:
        if not self._enabled():
            raise VaultAccessDenied("Private author policy is not initialized")

    def initialize(self) -> None:
        if self._enabled():
            return
        if self._db.execute("SELECT 1 FROM private_vault_records_v2 LIMIT 1").fetchone() is not None:
            raise VaultAccessDenied("Private author policy requires an empty record store")
        self._db.execute("INSERT INTO private_vault_author_control VALUES (1,?)", (self._tag(b"key-id"),))

    def _identity(self, sender_id: int) -> bytes:
        if not positive_integer(sender_id):
            raise VaultAccessDenied("Private author identity unavailable")
        return self._tag(b"policy-tag", sender_id)

    def _vault_tag(self, vault_id: str, sender_id: int) -> bytes:
        return self._tag(b"vault-tag", vault_id, sender_id)

    def _change_mac(self, revision: int, tag: bytes, excluded: bool, cutoff: int, previous: bytes) -> bytes:
        return self._tag(b"ledger-change", revision, tag.hex(), excluded, cutoff, previous.hex())

    def _verify_change(self, row: sqlite3.Row) -> AuthorDecision:
        decision = AuthorDecision(row["revision"], bool(row["excluded"]), row["blocked_through"])
        expected = self._change_mac(
            decision.revision, row["policy_tag"], decision.excluded, decision.blocked_through, row["previous_mac"]
        )
        if not hmac.compare_digest(expected, row["mac"]):
            raise VaultAccessDenied("Private author change authentication failed")
        return decision

    def _current(self, policy_tag: bytes) -> AuthorDecision:
        row = self._db.execute(
            "SELECT * FROM private_vault_author_changes WHERE policy_tag=? ORDER BY revision DESC LIMIT 1",
            (policy_tag,),
        ).fetchone()
        return self._verify_change(row) if row is not None else AuthorDecision()

    def _head(self) -> AuthorCheckpoint:
        row = self._db.execute("SELECT * FROM private_vault_author_changes ORDER BY revision DESC LIMIT 1").fetchone()
        if row is None:
            return AuthorCheckpoint(0, self._tag(b"genesis"))
        return AuthorCheckpoint(self._verify_change(row).revision, row["mac"])

    def status(self, sender_id: int) -> AuthorDecision:
        self._require_enabled()
        return self._current(self._identity(sender_id))

    def _vaults(self) -> Iterable[str]:
        return (row[0] for row in self._db.execute("SELECT vault_id FROM private_vaults ORDER BY vault_id"))

    def exclusion(self, sender_id: int) -> AuthorExclusion:
        self._require_enabled()
        tag = self._identity(sender_id)
        vaults = self._db.execute("SELECT vault_id FROM private_vaults ORDER BY vault_id LIMIT 513").fetchall()
        return AuthorExclusion(tag, tuple((vault, self._vault_tag(vault, sender_id)) for (vault,) in vaults))

    def replay_exclusion(self, scope: AuthorExclusion, *, expected_revision: int, now: int) -> AuthorPolicyReceipt:
        """The caller must authenticate the previously prepared stopped-store scope."""
        self._require_enabled()
        if not isinstance(scope, AuthorExclusion) or tuple(vault for vault, _ in scope.targets) != tuple(
            self._vaults()
        ):
            raise VaultAccessDenied("Private author erasure scope changed")
        return self._change(scope.policy_tag, True, expected_revision, now, scope.targets)

    def replay_optin(self, scope: AuthorExclusion, *, expected_revision: int, now: int):
        self._require_enabled()
        self.verify_erased(scope)
        return self._change(scope.policy_tag, False, expected_revision, now, ())

    def verify_optin(self, scope: AuthorExclusion):
        decision = self._current(scope.policy_tag)
        if decision.excluded:
            raise VaultAccessDenied("Author opted out")
        return decision

    def verify_erased(self, scope: AuthorExclusion) -> AuthorDecision:
        self._require_enabled()
        decision = self._current(scope.policy_tag)
        if not decision.excluded or any(
            self._db.execute(
                "SELECT 1 FROM private_vault_records_v2 WHERE vault_id=? AND author_tag=? LIMIT 1", (vault, tag)
            ).fetchone()
            for vault, tag in scope.targets
        ):
            raise VaultAccessDenied("Private author erasure has not been applied")
        return decision

    def change(self, sender_id: int, *, excluded: bool, expected_revision: int, now: int) -> AuthorPolicyReceipt:
        self._require_enabled()
        tag = self._identity(sender_id)
        targets = ((vault, self._vault_tag(vault, sender_id)) for vault in self._vaults()) if excluded is True else ()
        return self._change(tag, excluded, expected_revision, now, targets)

    def _change(
        self, tag: bytes, excluded: bool, expected_revision: int, now: int, targets: Iterable[tuple[str, bytes]]
    ) -> AuthorPolicyReceipt:
        current = self._current(tag)
        if (
            type(excluded) is not bool
            or type(expected_revision) is not int
            or expected_revision != current.revision
            or not positive_integer(now)
        ):
            raise VaultAccessDenied("Private author policy has changed")
        if excluded == current.excluded:
            return AuthorPolicyReceipt(current, 0)
        checkpoint = self._head()
        decision = AuthorDecision(checkpoint.revision + 1, excluded, max(current.blocked_through, now))
        mac = self._change_mac(decision.revision, tag, excluded, decision.blocked_through, checkpoint.mac)
        self._db.execute(
            "INSERT INTO private_vault_author_changes VALUES (?,?,?,?,?,?)",
            (decision.revision, tag, excluded, decision.blocked_through, checkpoint.mac, mac),
        )
        removed = 0
        if excluded:
            for vault_id, vault_tag in targets:
                removed += self._db.execute(
                    "DELETE FROM private_vault_records_v2 WHERE vault_id=? AND author_tag=?", (vault_id, vault_tag)
                ).rowcount
        return AuthorPolicyReceipt(decision, removed)

    def _permit_mac(self, ref: RecordRef, policy: bytes, scoped: bytes, revision: int, sent_at: int) -> bytes:
        return self._tag(
            b"write-permit",
            ref.vault_id,
            ref.record_id,
            ref.key_epoch,
            ref.consent_epoch,
            ref.recipient_fingerprint,
            ref.expires_at,
            policy.hex(),
            scoped.hex(),
            revision,
            sent_at,
        )

    def permit(self, ref: RecordRef, sender_id: int, sent_at: int) -> AuthorWritePermit:
        self._require_enabled()
        policy = self._identity(sender_id)
        current = self._current(policy)
        if not positive_integer(sent_at) or not current.permits(sent_at):
            raise VaultAccessDenied("Private author excluded this event")
        scoped = self._vault_tag(ref.vault_id, sender_id)
        return AuthorWritePermit(
            ref,
            policy,
            scoped,
            current.revision,
            sent_at,
            self._permit_mac(ref, policy, scoped, current.revision, sent_at),
        )

    def authorize_writer(self) -> bool:
        active = self._enabled()
        if not active and self._key is not None:
            raise VaultAccessDenied("Private author policy is not initialized")
        return active

    def authorize_record(self, ref: RecordRef, permit: AuthorWritePermit | None) -> bytes | None:
        if not self.authorize_writer():
            if permit is not None:
                raise VaultAccessDenied("Private author policy is not initialized")
            return None  # The earlier, separate envelope/stream rehearsal has no author index.
        if not isinstance(permit, AuthorWritePermit) or permit.ref != ref:
            raise VaultAccessDenied("Private author permit does not match the record")
        expected = self._permit_mac(ref, permit.policy_tag, permit.vault_tag, permit.revision, permit.sent_at)
        if not hmac.compare_digest(expected, permit.mac):
            raise VaultAccessDenied("Private author permit authentication failed")
        current = self._current(permit.policy_tag)
        if permit.revision != current.revision or not current.permits(permit.sent_at):
            raise VaultAccessDenied("Private author permission changed")
        return permit.vault_tag

    def checkpoint(self) -> AuthorCheckpoint:
        self._require_enabled()
        return self._head()

    def verify_checkpoint(self, expected: AuthorCheckpoint) -> None:
        """Compare a stopped snapshot with a trusted head obtained outside the snapshot."""
        self._require_enabled()
        if not isinstance(expected, AuthorCheckpoint):
            raise VaultAccessDenied("Private author checkpoint is required")
        prior = AuthorCheckpoint(0, self._tag(b"genesis"))
        for row in self._db.execute("SELECT * FROM private_vault_author_changes ORDER BY revision"):
            decision = self._verify_change(row)
            if decision.revision != prior.revision + 1 or not hmac.compare_digest(row["previous_mac"], prior.mac):
                raise VaultAccessDenied("Private author ledger has a gap")
            prior = AuthorCheckpoint(decision.revision, row["mac"])
        if prior.revision != expected.revision or not hmac.compare_digest(prior.mac, expected.mac):
            raise VaultAccessDenied("Private author checkpoint does not match")
        if self._db.execute("SELECT 1 FROM private_vault_records_v2 WHERE author_tag IS NULL LIMIT 1").fetchone():
            raise VaultAccessDenied("Private author policy does not cover every record")
