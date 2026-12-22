"""Connect the disabled Business text path to the existing test vault."""

import asyncio
import hmac
import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from uuid import UUID

from archive.intake import CapturedMessage, VaultCaptureDenied, VaultCaptureResult
from archive.private_vault import MissingVaultRecipient, PrivateVaultWriter
from archive.private_vault_enrollment import VaultAccessDenied
from prototypes.private_vault.sqlite_store import RecordConflict, SQLiteVaultStore


@dataclass(frozen=True, slots=True, repr=False)
class VaultIntakeBinding:
    connection_id: str
    chat_ids: frozenset[int]
    consent_epoch: int


class VaultTextIntake:
    def __init__(
        self,
        store: SQLiteVaultStore,
        writer: PrivateVaultWriter,
        bindings: Mapping[int, VaultIntakeBinding],
        routing_key: bytes,
        *,
        clock: Callable[[], int] = lambda: int(time.time()),
    ):
        if not isinstance(routing_key, bytes) or len(routing_key) != 32:
            raise ValueError("Invalid private intake routing key")
        self._store, self._writer = store, writer
        self._bindings = dict(bindings)
        self._routing_key, self._clock = routing_key, clock

    def _record_id(self, item: CapturedMessage, vault_id: str) -> str:
        # Use a keyed tag so a store snapshot alone does not list Telegram routes.
        # The operator with this routing key can still correlate known routes.
        route = json.dumps(
            (
                vault_id,
                item["connection_id"],
                item["source_chat_id"],
                item["telegram_id"],
                item["sent_at"],
                item["changed_at"],
                item["update_id"],
                item["edited_update"],
            ),
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
        digest = hmac.digest(self._routing_key, b"ThreadDock private intake v1\0" + route, "sha256")
        return UUID(bytes=digest[:16], version=4).hex

    async def __call__(self, item: CapturedMessage, authorize: Callable[[], None]) -> VaultCaptureResult:
        binding = self._bindings.get(item["owner_id"])
        if (
            binding is None
            or binding.connection_id != item["connection_id"]
            or item["source_chat_id"] not in binding.chat_ids
        ):
            raise VaultCaptureDenied("Private intake is not authorized for this connection")

        authorize()
        owner_id = item["owner_id"]
        state = self._store.status(owner_id)
        recipient = self._store.recipient_for_capture(owner_id)
        if (
            state is None
            or recipient is None
            or state.consent_epoch != recipient.consent_epoch
            or binding.consent_epoch != recipient.consent_epoch
        ):
            raise VaultCaptureDenied("Private intake has no active consent")
        now = self._clock()
        sent_at, changed_at = item["sent_at"], item["changed_at"]
        if not 0 < sent_at <= min(changed_at, now) or changed_at > now + 30:
            return VaultCaptureResult.UNSUPPORTED
        if sent_at <= state.capture_after or item["sender_id"] is None:
            return VaultCaptureResult.DENIED
        record_id = self._record_id(item, recipient.vault_id)

        # A replay does not extend an original message's retention period.
        original = int(sent_at)
        expires_at = None if state.retention_seconds is None else original + state.retention_seconds
        if expires_at is not None and expires_at <= now:
            return VaultCaptureResult.DENIED
        ref = recipient.record_ref(record_id, expires_at)
        try:
            author = self._store.prepare_author(ref, item["sender_id"], original)
            if self._store.get(owner_id, record_id, now=now) is not None:
                return VaultCaptureResult.REPEATED
            sealed = await asyncio.to_thread(self._writer.prepare, recipient, ref, item, now=now)
            authorize()
            inserted = self._writer.publish(sealed, now=self._clock(), author=author)
        except (MissingVaultRecipient, VaultAccessDenied):
            raise VaultCaptureDenied("Private vault authorization changed") from None
        except RecordConflict:
            # The same Bot API update may have won the publication race.
            if self._store.get(owner_id, record_id, now=self._clock()) is None:
                raise
            return VaultCaptureResult.REPEATED
        return VaultCaptureResult.STORED if inserted else VaultCaptureResult.REPEATED
