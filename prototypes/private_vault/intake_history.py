"""Opaque routes and expiring, authenticated author/order evidence. No message bodies."""

import hmac
import json
import os
import struct
from dataclasses import astuple, dataclass, replace
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from archive.content import visible_content
from archive.intake import CapturedDeletion, CapturedMessage, VaultCaptureDenied, VaultCaptureResult
from archive.private_vault import RecordRef, VaultRecipient, positive_integer
from archive.private_vault_retention import CONTEXT_SECONDS, CaptureHistoryChange, CaptureHistoryHead
from prototypes.private_vault.sqlite_store import PairedVaultWrites


@dataclass(frozen=True, slots=True, repr=False)
class _Observation:
    author_id: int
    update_id: int
    changed_at: int
    digest: bytes


@dataclass(frozen=True, slots=True, repr=False)
class ObservedCapture:
    change: CaptureHistoryChange
    update_id: int
    author_id: int
    digest: bytes | None


# Paired records with indefinite retention use NULL expiry. This value is an
# operational validity horizon only; revocation, erasure or replacement wins.
_UNLIMITED_EVIDENCE = 2**53 - 1
_TELEGRAM_SEQUENCE_GAP = 7 * 86400


class IntakeHistory:
    def __init__(self, writes: PairedVaultWrites, route_key: bytes):
        self._writes, self._route_key = writes, route_key
        self._equality_key = hmac.digest(route_key, b"ThreadDock/context/equality/v1", "sha256")
        self._proofs = AESGCM(hmac.digest(route_key, b"ThreadDock/context/proof/v1", "sha256"))

    @staticmethod
    def _binding(route: str, ref: RecordRef) -> bytes:
        return json.dumps((route, astuple(ref)), separators=(",", ":"), ensure_ascii=True).encode()

    def _seal(self, route: str, ref: RecordRef, entry: _Observation) -> bytes:
        nonce = os.urandom(12)
        plain = struct.pack(">QQQ32s", entry.author_id, entry.update_id, entry.changed_at, entry.digest)
        return nonce + self._proofs.encrypt(nonce, plain, self._binding(route, ref))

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
        self,
        route_id: str,
        previous: CaptureHistoryHead,
        update_id: int,
        changed_at: int,
        *,
        now: int,
        telegram_date=False,
    ) -> tuple[_Observation, bytes] | None:
        proof = self._writes.proof(previous.ref, now=now)
        if proof is None:
            return None  # Pre-upgrade rows have no verified author/update evidence.
        try:
            raw = self._proofs.decrypt(proof[:12], proof[12:], self._binding(route_id, previous.ref))
            entry = _Observation(*struct.unpack(">QQQ32s", raw))
        except (InvalidTag, ValueError, struct.error):
            return None
        # Telegram may restart update numbering after a week of inactivity.
        # Edits have an authoritative Telegram timestamp; delete batches do not.
        later = update_id > entry.update_id or (
            telegram_date and changed_at - entry.changed_at >= _TELEGRAM_SEQUENCE_GAP
        )
        return (entry, proof) if later and changed_at >= entry.changed_at else None

    def require_current(self, observed: ObservedCapture, *, now: int) -> None:
        change = observed.change
        if change.previous is None:
            return
        found = self._following(
            change.route_id,
            change.previous,
            observed.update_id,
            change.changed_at,
            now=now,
            telegram_date=change.kind == "edit",
        )
        if not found or found[0].author_id != observed.author_id:
            raise VaultCaptureDenied("Private capture evidence changed before publication")

    def forget_author(self, author_id: int) -> None:
        self._writes.forget_proofs(author=author_id)

    def forget_connection(self, owner_id: int) -> None:
        self._writes.forget_proofs(owner=owner_id)

    def observe(
        self, item: CapturedMessage, recipient: VaultRecipient, ref: RecordRef, *, now: int
    ) -> ObservedCapture | VaultCaptureResult:
        update_id, author_id = item["update_id"], item["sender_id"]
        if item["captured_from_reply"]:
            if (
                update_id is not None
                or item["edited_update"]
                or item["payload"]["protected"]
                or item["payload"]["ephemeral"]
            ):
                return VaultCaptureResult.UNSUPPORTED
            update_id = item.get("_reply_observed_update_id")
        if update_id is None or not positive_integer(update_id) or author_id is None:
            return VaultCaptureResult.UNSUPPORTED
        route = self.route_id(recipient, item["connection_id"], item["source_chat_id"], item["telegram_id"])
        previous = self._writes.history_head(ref, route, now=now)
        sent_at, changed_at = int(item["sent_at"]), int(item["changed_at"])
        until = min(ref.expires_at or sent_at + CONTEXT_SECONDS, sent_at + CONTEXT_SECONDS)
        ordinary_edit = item["edited_update"] and not (item["payload"]["protected"] or item["payload"]["ephemeral"])
        if until <= now and not (ordinary_edit and previous is not None and previous.kind == "edit"):
            return VaultCaptureResult.UNRESOLVED
        if ordinary_edit:
            # The edit is itself retained. Keep evidence for its next version with this
            # record's own expiry; initial hidden messages keep their 72-hour deadline.
            until = ref.expires_at or _UNLIMITED_EVIDENCE
        digest = self._fingerprint(item)
        if previous is not None:
            if not item["edited_update"]:
                return VaultCaptureResult.REPEATED
            found = self._following(route, previous, update_id, changed_at, now=now, telegram_date=True)
            if (
                previous.kind == "deleted"
                or found is None
                or found[0].author_id != author_id
                or previous.sent_at != sent_at
            ):
                return VaultCaptureResult.UNRESOLVED
            entry, proof = found
            if hmac.compare_digest(entry.digest, digest):
                # An unchanged edit is still a newer observation. A late older
                # update cannot use the unchanged body as stale equality evidence.
                advanced = self._seal(route, previous.ref, replace(entry, update_id=update_id, changed_at=changed_at))
                if not self._writes.advance_proof(previous.ref, proof, advanced):
                    return VaultCaptureResult.UNRESOLVED
                return VaultCaptureResult.UNCHANGED
        change = CaptureHistoryChange(
            route,
            sent_at,
            changed_at,
            until,
            "edit" if item["edited_update"] else "initial",
            previous,
            bool(item["payload"]["protected"] or item["payload"]["ephemeral"]),
            self._seal(route, ref, _Observation(author_id, update_id, changed_at, digest)),
            update_id,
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
        found = self._following(route, previous, item.update_id, now, now=now)
        if found is None:
            return VaultCaptureResult.UNRESOLVED
        ref = recipient.record_ref(self.delete_id(route), previous.ref.expires_at)
        until = min(ref.expires_at or now + CONTEXT_SECONDS, now + CONTEXT_SECONDS)
        change = CaptureHistoryChange(route, previous.sent_at, now, until, "deleted", previous, sequence=item.update_id)
        return ObservedCapture(change, item.update_id, found[0].author_id, None), ref
