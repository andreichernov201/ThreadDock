"""Owner-verified, exact Business chat scope for a paired Private Vault."""

import hmac
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

from archive.intake import CapturedDeletion, VaultCaptureDenied
from archive.private_vault_default import author_erasure_pending, legacy_cohort, routing_policy_current
from archive.private_vault_enrollment import VaultAccessDenied, VerifiedVaultSession
from core.private_vault_scope import approval_key

if TYPE_CHECKING:
    from archive.repository import ArchiveRepository


@dataclass(frozen=True, slots=True)
class _Grant:
    digest: str
    purpose: str
    epoch: int | None
    retention: int | None
    expires: int
    vault_id: str | None
    key_epoch: int | None


class PrivateScopeReview:
    def __init__(self, repository: "ArchiveRepository", bindings, routing_key: bytes, store):
        if not isinstance(routing_key, bytes) or len(routing_key) != 32:
            raise ValueError("Invalid private scope key")
        self.repo, self.bindings, self.store = repository, dict(bindings), store
        self._key = hmac.digest(routing_key, b"ThreadDock exact Business scope v1", "sha256")
        self._grants: dict[tuple[int, str], _Grant] = {}

    def _current(self, owner_id):
        binding = self.bindings.get(owner_id)
        cohort = legacy_cohort(self.repo.db)
        if binding is None or cohort is None or not routing_policy_current(self.repo.db, cohort) or owner_id in cohort:
            return None
        info = self.repo.database.connection_info(binding.connection_id)
        if (
            info is None
            or info["owner_id"] != owner_id
            or not info["enabled"]
            or self.repo.database.has_other_enabled_connection(owner_id, binding.connection_id)
        ):
            return None
        observed = {
            row[0]
            for row in self.repo.db.execute(
                "SELECT chat_id FROM business_chats WHERE connection_id=?", (binding.connection_id,)
            )
        }
        if not binding.chat_ids or not binding.chat_ids <= observed:
            return None
        chats = sorted(binding.chat_ids)
        wire = json.dumps([owner_id, binding.connection_id, chats], separators=(",", ":")).encode()
        return {"scope_digest": hmac.digest(self._key, wire, "sha256").hex(), "chat_ids": chats}

    def review(self, actor: VerifiedVaultSession, *, now: int):
        actor.require_current(now)
        return self._current(actor.owner_id)

    def confirm(
        self, actor: VerifiedVaultSession, *, scope_digest, chat_ids, purpose, expected_epoch, retention_seconds, now
    ):
        current = self.review(actor, now=now)
        if (
            current is None
            or not isinstance(chat_ids, list)
            or not all(type(chat) is int for chat in chat_ids)
            or current != {"scope_digest": scope_digest, "chat_ids": chat_ids}
        ):
            raise VaultAccessDenied("Private scope is unavailable")
        state = self.store.paired_status(actor.owner_id)
        if purpose == "enrollment":
            if expected_epoch is not None or retention_seconds is not None or (state and state.key_pair is not None):
                raise VaultAccessDenied("Invalid enrollment scope")
        elif purpose == "capture":
            if (
                state is None
                or state.key_pair is None
                or state.capture_enabled
                or type(expected_epoch) is not int
                or expected_epoch != state.consent_epoch
                or type(retention_seconds) is not int
                or not 1 <= retention_seconds <= 3650 * 24 * 3600
            ):
                raise VaultAccessDenied("Invalid capture scope")
        else:
            raise VaultAccessDenied("Unknown review purpose")
        self._grants = {key: grant for key, grant in self._grants.items() if grant.expires > now}
        key = (actor.owner_id, actor.session_hash)
        if key not in self._grants and len(self._grants) >= 4096:
            raise VaultAccessDenied("Review capacity exhausted")
        self._grants[key] = _Grant(
            scope_digest,
            purpose,
            expected_epoch,
            retention_seconds,
            min(now + 120, actor.expires_at),
            state.vault_id if purpose == "capture" else None,
            state.key_epoch if purpose == "capture" else None,
        )

    def _require(self, actor, purpose, epoch, retention, *, now):
        reviewed = self.review(actor, now=now)
        grant = self._grants.get((actor.owner_id, actor.session_hash))
        if (
            reviewed is None
            or grant is None
            or grant.expires <= now
            or (grant.digest, grant.purpose, grant.epoch, grant.retention)
            != (reviewed["scope_digest"], purpose, epoch, retention)
        ):
            raise VaultAccessDenied("Confirm the exact current chat scope")
        return grant

    def require_enrollment(self, actor, *, now):
        self._require(actor, "enrollment", None, None, now=now)

    def capture_grant(self, actor, *, expected_epoch, retention_seconds, now):
        grant = self._require(actor, "capture", expected_epoch, retention_seconds, now=now)
        state = self.store.paired_status(actor.owner_id)
        if (
            state is None
            or state.key_pair is None
            or state.capture_enabled
            or (state.vault_id, state.key_epoch, state.consent_epoch)
            != (grant.vault_id, grant.key_epoch, expected_epoch)
        ):
            raise VaultAccessDenied("Private key or consent generation changed")
        return grant

    @staticmethod
    def _approval(digest, state):
        return json.dumps(
            [digest, state.vault_id, state.key_epoch, state.consent_epoch, state.retention_seconds],
            separators=(",", ":"),
        )

    def record_capture(self, actor, grant, state, *, now):
        reviewed = self.review(actor, now=now)
        if (
            reviewed is None
            or reviewed["scope_digest"] != grant.digest
            or grant.expires <= now
            or grant.purpose != "capture"
            or self._grants.get((actor.owner_id, actor.session_hash)) is not grant
            or state.owner_id != actor.owner_id
            or (state.vault_id, state.key_epoch) != (grant.vault_id, grant.key_epoch)
            or not state.capture_enabled
            or state.consent_epoch != grant.epoch + 1
            or state.retention_seconds != grant.retention
            or author_erasure_pending(self.repo.db)
        ):
            raise VaultAccessDenied("Private consent changed")
        # If interrupted between paired consent and approval, there is no matching approval; capture remains off.
        self.repo.database.set_state(approval_key(actor.owner_id), self._approval(grant.digest, state))
        self._grants.pop((actor.owner_id, actor.session_hash), None)

    def capture_approved(self, owner_id):
        reviewed = self._current(owner_id)
        state = self.store.paired_status(owner_id)
        if reviewed is None or state is None or not state.capture_enabled or author_erasure_pending(self.repo.db):
            return False
        row = self.repo.db.execute("SELECT value FROM state WHERE key=?", (approval_key(owner_id),)).fetchone()
        return row is not None and hmac.compare_digest(row[0], self._approval(reviewed["scope_digest"], state))

    def require_capture(self, item):
        owner, connection, chat = (
            (item.owner_id, item.connection_id, item.source_chat_id)
            if isinstance(item, CapturedDeletion)
            else (item["owner_id"], item["connection_id"], item["source_chat_id"])
        )
        binding = self.bindings.get(owner)
        if (
            binding is None
            or binding.connection_id != connection
            or chat not in binding.chat_ids
            or not self.capture_approved(owner)
        ):
            raise VaultCaptureDenied("Private scope or consent is unavailable")

    def invalidate(self, owner):
        self._grants = {key: grant for key, grant in self._grants.items() if key[0] != owner}
        with self.repo.db:
            self.repo.db.execute("DELETE FROM state WHERE key=?", (approval_key(owner),))
