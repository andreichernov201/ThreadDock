"""Volatile equality and author evidence for the ordinary Business capture path."""

import hmac
import json
import secrets
from dataclasses import dataclass, replace
from uuid import UUID

from archive.content import visible_content
from archive.intake import CapturedDeletion, CapturedMessage, VaultCaptureDenied, VaultCaptureResult
from archive.private_vault import RecordRef, VaultRecipient, positive_integer
from archive.private_vault_retention import CONTEXT_SECONDS, CaptureHistoryChange, CaptureHistoryHead
from prototypes.private_vault.sqlite_store import PairedVaultWrites


@dataclass(frozen=True, slots=True, repr=False)
class _Observation:
    record_id: str
    owner_id: int
    author_id: int
    digest: bytes
    until: int
    changed_at: int
    update_id: int


@dataclass(frozen=True, slots=True, repr=False)
class ObservedCapture:
    change: CaptureHistoryChange
    update_id: int
    author_id: int
    digest: bytes | None


class IntakeHistory:
    def __init__(self, writes: PairedVaultWrites, route_key: bytes, *, capacity: int = 4096):
        self._writes, self._route_key, self._capacity = writes, route_key, capacity
        self._equality_key = secrets.token_bytes(32)
        self._seen: dict[str, _Observation] = {}

    def route_id(self, recipient: VaultRecipient, connection: str, chat: int, message: int) -> str:
        route = (
            recipient.vault_id,
            recipient.owner_id,
            recipient.key_epoch,
            recipient.consent_epoch,
            connection,
            chat,
            message,
        )
        return self._opaque_id(
            b"ThreadDock private capture route v1\0" + json.dumps(route, separators=(",", ":")).encode()
        )

    def delete_id(self, route_id: str) -> str:
        return self._opaque_id(b"ThreadDock private capture deletion v1\0" + route_id.encode("ascii"))

    def _opaque_id(self, value: bytes) -> str:
        return UUID(bytes=hmac.digest(self._route_key, value, "sha256")[:16], version=4).hex

    def _fingerprint(self, item: CapturedMessage) -> bytes:
        content = json.dumps(visible_content(item["payload"]), ensure_ascii=False, separators=(",", ":"))
        return hmac.digest(self._equality_key, content.encode(), "sha256")

    def _following(
        self, route_id: str, previous: CaptureHistoryHead, update_id: int, changed_at: int, *, now: int
    ) -> _Observation | None:
        entry = self._seen.get(route_id)
        if (
            entry is None
            or entry.until <= now
            or entry.record_id != previous.ref.record_id
            or update_id <= entry.update_id
            or changed_at < entry.changed_at
        ):
            return None
        return entry

    def require_current(self, observed: ObservedCapture, *, now: int) -> None:
        change = observed.change
        if change.previous is None:
            return
        entry = self._following(change.route_id, change.previous, observed.update_id, change.changed_at, now=now)
        if entry is None or entry.author_id != observed.author_id:
            raise VaultCaptureDenied("Private capture evidence changed before publication")

    def remember(self, observed: ObservedCapture, ref: RecordRef, owner_id: int) -> None:
        change = observed.change
        self._seen.pop(change.route_id, None)
        if observed.digest is None:
            return
        if len(self._seen) >= self._capacity:
            self._seen.pop(next(iter(self._seen)))
        self._seen[change.route_id] = _Observation(
            ref.record_id,
            owner_id,
            observed.author_id,
            observed.digest,
            change.context_until,
            change.changed_at,
            observed.update_id,
        )

    def forget_author(self, author_id: int) -> None:
        self._seen = {key: entry for key, entry in self._seen.items() if entry.author_id != author_id}

    def forget_connection(self, owner_id: int) -> None:
        self._seen = {key: entry for key, entry in self._seen.items() if entry.owner_id != owner_id}

    def observe(
        self, item: CapturedMessage, recipient: VaultRecipient, ref: RecordRef, *, now: int
    ) -> ObservedCapture | VaultCaptureResult:
        update_id, author_id = item["update_id"], item["sender_id"]
        if update_id is None or not positive_integer(update_id) or author_id is None:
            return VaultCaptureResult.UNSUPPORTED
        route = self.route_id(recipient, item["connection_id"], item["source_chat_id"], item["telegram_id"])
        previous = self._writes.history_head(ref, route, now=now)
        sent_at, changed_at = int(item["sent_at"]), int(item["changed_at"])
        until = min(ref.expires_at or sent_at + CONTEXT_SECONDS, sent_at + CONTEXT_SECONDS)
        if until <= now:
            return VaultCaptureResult.UNRESOLVED
        digest = self._fingerprint(item)
        if previous is not None:
            if not item["edited_update"]:
                return VaultCaptureResult.REPEATED
            entry = self._following(route, previous, update_id, changed_at, now=now)
            if (
                previous.kind == "deleted"
                or entry is None
                or entry.author_id != author_id
                or previous.sent_at != sent_at
            ):
                return VaultCaptureResult.UNRESOLVED
            if hmac.compare_digest(entry.digest, digest):
                # An unchanged edit is still a newer observation. A late older
                # update cannot use the unchanged body as stale equality evidence.
                self._seen[route] = replace(entry, update_id=update_id, changed_at=changed_at)
                return VaultCaptureResult.UNCHANGED
        change = CaptureHistoryChange(
            route,
            sent_at,
            changed_at,
            until,
            "edit" if item["edited_update"] else "initial",
            previous,
            bool(item["payload"]["protected"] or item["payload"]["ephemeral"]),
        )
        return ObservedCapture(change, update_id, author_id, digest)

    def prior_deletion(
        self, item: CapturedDeletion, recipient: VaultRecipient, *, now: int
    ) -> tuple[ObservedCapture, RecordRef] | VaultCaptureResult:
        if not positive_integer(item.update_id):
            return VaultCaptureResult.UNSUPPORTED
        route = self.route_id(recipient, item.connection_id, item.source_chat_id, item.telegram_id)
        previous = self._writes.history_head(recipient.record_ref(route, None), route, now=now)
        if previous is None:
            return VaultCaptureResult.UNRESOLVED
        if previous.kind == "deleted":
            return VaultCaptureResult.REPEATED
        entry = self._following(route, previous, item.update_id, now, now=now)
        if entry is None:
            return VaultCaptureResult.UNRESOLVED
        ref = recipient.record_ref(self.delete_id(route), previous.ref.expires_at)
        change = CaptureHistoryChange(route, previous.sent_at, now, entry.until, "deleted", previous)
        return ObservedCapture(change, item.update_id, entry.author_id, None), ref
