"""Private capture for explicitly selected synthetic Business sessions."""

import asyncio
import errno
import hmac
import json
import logging
import math
import re
import sqlite3
import struct
import time
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import aclosing
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID, uuid4

from archive.account_actions import committed
from archive.intake import VAULT_MEDIA_TYPES, CapturedDeletion, CapturedMessage, VaultCaptureDenied, VaultCaptureResult
from archive.private_vault import (
    AuthorWritePermit,
    MissingVaultRecipient,
    PrivateVaultWriter,
    RecordRef,
    RecordSealer,
    SealedRecord,
    VaultRecipient,
    positive_integer,
)
from archive.private_vault_enrollment import VaultAccessDenied, VaultState
from archive.private_vault_media import Attachment, AttachmentSealer
from archive.private_vault_retention import CaptureHistoryChange, HiddenContextFull
from archive.protected import finish_io
from prototypes.private_vault.attachment_store import CiphertextFiles, attachment_stage_limit
from prototypes.private_vault.intake_history import IntakeHistory
from prototypes.private_vault.sqlite_store import RecordConflict, SQLiteVaultStore


@dataclass(frozen=True, slots=True, repr=False)
class VaultIntakeBinding:
    connection_id: str
    chat_ids: frozenset[int]
    consent_epoch: int | None


@dataclass(frozen=True, slots=True, repr=False)
class _CapturePlan:
    recipient: VaultRecipient
    attachment: VaultRecipient | None
    ref: RecordRef
    author: AuthorWritePermit
    now: int


TELEGRAM_FILE_ID = re.compile(r"[A-Za-z0-9_-]{1,512}")


def _at_capacity(error: Exception) -> bool:
    if isinstance(error, HiddenContextFull):
        logging.getLogger(__name__).warning("private_archive_capacity limit=hidden_context")
        return True
    return (
        isinstance(error, OSError)
        and error.errno in {errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)}
        or isinstance(error, sqlite3.Error)
        and getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL
    )


class VaultAttachmentSource(Protocol):
    def stream(self, file_id: str, *, size: int) -> AsyncGenerator[bytes, None]:
        """Yield at most one CHUNK_BYTES block at a time; close the upstream on exit."""
        ...


class VaultTextIntake:
    def __init__(
        self,
        store: SQLiteVaultStore,
        writer: PrivateVaultWriter,
        bindings: Mapping[int, VaultIntakeBinding],
        routing_key: bytes,
        *,
        clock: Callable[[], int] = lambda: int(time.time()),
        scope_guard: Callable[[object], None] | None = None,
    ):
        if not isinstance(routing_key, bytes) or len(routing_key) != 32:
            raise ValueError("Invalid private intake routing key")
        self._store, self._writer = store, writer
        self._bindings = dict(bindings)
        self.permits: Callable[[int, str, int], bool] | None = None
        self._scope_guard = scope_guard
        self._routing_key, self._clock = routing_key, clock

    def _record_id(self, item: CapturedMessage, vault_id: str) -> str:
        # A store snapshot does not contain a list of Telegram routes. A holder of the routing key can correlate known routes.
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

    def _active(self, owner_id: int) -> tuple[VaultState | None, VaultRecipient | None, VaultRecipient | None]:
        return self._store.status(owner_id), self._store.recipient_for_capture(owner_id), None

    def _authorized_scope(
        self, owner_id: int, connection_id: str, source_chat_id: int
    ) -> tuple[VaultState, VaultRecipient, VaultRecipient | None]:
        binding = self._bindings.get(owner_id)
        if self.permits is not None:
            if not self.permits(owner_id, connection_id, source_chat_id):
                raise VaultCaptureDenied("Inactive connection")
        elif binding is None or binding.connection_id != connection_id or source_chat_id not in binding.chat_ids:
            raise VaultCaptureDenied("Private intake is not authorized for this connection")
        state, recipient, attachment = self._active(owner_id)
        if (
            state is None
            or recipient is None
            or state.consent_epoch != recipient.consent_epoch
            or (
                self.permits is None
                and (
                    binding is None
                    or (
                        binding.consent_epoch != recipient.consent_epoch
                        and not (binding.consent_epoch is None and self._scope_guard is not None)
                    )
                )
            )
        ):
            raise VaultCaptureDenied("Private intake has no active consent")
        if self._scope_guard is not None:
            self._scope_guard({"owner_id": owner_id, "connection_id": connection_id, "source_chat_id": source_chat_id})
        return state, recipient, attachment

    def _plan(self, item: CapturedMessage, authorize: Callable[[], None]) -> _CapturePlan | VaultCaptureResult:
        authorize()
        state, recipient, attachment = self._authorized_scope(
            item["owner_id"], item["connection_id"], item["source_chat_id"]
        )
        now = self._clock()
        sent_at, changed_at = item["sent_at"], item["changed_at"]
        if not 0 < sent_at <= min(changed_at, now) or changed_at > now + 30:
            return VaultCaptureResult.UNSUPPORTED
        sender_id = item["sender_id"]
        original = int(sent_at)
        if original <= state.capture_after or sender_id is None:
            return VaultCaptureResult.DENIED

        expires_at = None if state.retention_seconds is None else original + state.retention_seconds
        if expires_at is not None and expires_at <= now:
            return VaultCaptureResult.DENIED
        ref = recipient.record_ref(self._record_id(item, recipient.vault_id), expires_at)
        author = self._store.prepare_author(ref, sender_id, original)
        return _CapturePlan(recipient, attachment, ref, author, now)

    async def _prepare(self, plan: _CapturePlan, item: CapturedMessage) -> SealedRecord:
        return await finish_io(self._writer.prepare, plan.recipient, plan.ref, item, now=plan.now)

    async def __call__(self, item: CapturedMessage, authorize: Callable[[], None]) -> VaultCaptureResult:
        payload = item["payload"]
        if payload["media"] or payload["ephemeral"] or payload["protected"]:
            return VaultCaptureResult.UNSUPPORTED
        owner_id = item["owner_id"]
        try:
            plan = self._plan(item, authorize)
            if isinstance(plan, VaultCaptureResult):
                return plan
            if self._store.get(owner_id, plan.ref.record_id, now=plan.now) is not None:
                return VaultCaptureResult.REPEATED
            sealed = await self._prepare(plan, item)
            authorize()
            inserted = self._writer.publish(sealed, now=self._clock(), author=plan.author)
        except (MissingVaultRecipient, VaultAccessDenied):
            raise VaultCaptureDenied("Private vault authorization changed") from None
        except RecordConflict:
            if self._store.get(owner_id, plan.ref.record_id, now=self._clock()) is None:
                raise
            return VaultCaptureResult.REPEATED
        return VaultCaptureResult.STORED if inserted else VaultCaptureResult.REPEATED


class PairedVaultIntake(VaultTextIntake):
    """Text and one bounded, ordinary attachment per authorized Business update."""

    def __init__(
        self,
        store: SQLiteVaultStore,
        record_sealer: RecordSealer,
        bindings: Mapping[int, VaultIntakeBinding],
        routing_key: bytes,
        *,
        source: VaultAttachmentSource,
        files: CiphertextFiles,
        attachment_sealer: AttachmentSealer,
        max_bytes: int,
        quota_bytes: int,
        timeout: float = 30,
        clock: Callable[[], int] = lambda: int(time.time()),
        scope_guard: Callable[[object], None] | None = None,
    ):
        if (
            not positive_integer(max_bytes)
            or not positive_integer(quota_bytes)
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("Invalid private attachment budget")
        self._paired = store.paired_writes()
        super().__init__(
            store,
            PrivateVaultWriter(record_sealer, self._paired),
            bindings,
            routing_key,
            clock=clock,
            scope_guard=scope_guard,
        )
        self._source, self._files, self._attachment_sealer = source, files, attachment_sealer
        self._max_bytes, self._quota_bytes, self._timeout = max_bytes, quota_bytes, timeout
        self._admission = asyncio.BoundedSemaphore(1)
        self._history = IntakeHistory(self._paired, routing_key)

    def _active(self, owner_id: int) -> tuple[VaultState | None, VaultRecipient | None, VaultRecipient | None]:
        state = self._store.paired_status(owner_id)
        recipients = self._store.paired_recipients_for_capture(owner_id)
        return (state, None, None) if recipients is None else (state, recipients.record, recipients.attachment)

    @staticmethod
    def _event_capture(item: CapturedMessage, change: CaptureHistoryChange) -> CapturedMessage:
        if change.kind == "edit" and change.previous is None:
            return {**item, "original_missing": True}
        return item

    def author_policy_changed(self, author_id: int) -> None:
        self._history.forget_author(author_id)

    def connection_changed(self, owner_id: int) -> None:
        self._history.forget_connection(owner_id)

    async def __call__(self, item: CapturedMessage, authorize: Callable[[], None]) -> VaultCaptureResult:
        payload = item["payload"]
        if payload["media"] or payload["ephemeral"] or payload["protected"]:
            return VaultCaptureResult.UNSUPPORTED
        try:
            plan = self._plan(item, authorize)
            if isinstance(plan, VaultCaptureResult):
                return plan
            if self._store.get(item["owner_id"], plan.ref.record_id, now=plan.now) is not None:
                return VaultCaptureResult.REPEATED
            observed = self._history.observe(item, plan.recipient, plan.ref, now=plan.now)
            if isinstance(observed, VaultCaptureResult):
                return observed
            sealed = await self._prepare(plan, self._event_capture(item, observed.change))
            authorize()
            now = self._clock()
            self._history.require_current(observed, now=now)
            if self._paired.append_history(sealed, observed.change, now=now, author=plan.author):
                self._history.remember(observed, plan.ref, item["owner_id"])
                committed(plan.ref, item["sender_id"])
                return VaultCaptureResult.STORED
        except (HiddenContextFull, OSError, sqlite3.Error) as error:
            if _at_capacity(error):
                return VaultCaptureResult.QUOTA
            raise
        except (MissingVaultRecipient, VaultAccessDenied):
            raise VaultCaptureDenied("Private vault authorization changed") from None
        return VaultCaptureResult.REPEATED

    async def delete(self, item: CapturedDeletion, authorize: Callable[[int | None], None]) -> VaultCaptureResult:
        try:
            authorize(None)
            state, recipient, _ = self._authorized_scope(item.owner_id, item.connection_id, item.source_chat_id)
            now = self._clock()
            known = self._history.prior_deletion(item, recipient, now=now)
            if isinstance(known, VaultCaptureResult):
                return known
            observed, ref = known
            change, sender_id = observed.change, observed.author_id
            if change.sent_at <= state.capture_after:
                raise VaultCaptureDenied("Private message predates the current consent")
            authorize(sender_id)
            capture = CapturedMessage(
                owner_id=item.owner_id,
                connection_id=item.connection_id,
                source_chat_id=item.source_chat_id,
                title=item.title,
                username=item.username,
                telegram_id=item.telegram_id,
                sent_at=change.sent_at,
                changed_at=now,
                outgoing=sender_id == item.owner_id,
                sender_id=sender_id,
                media_group=None,
                payload={
                    "body": "",
                    "media": [],
                    "protected": False,
                    "ephemeral": False,
                    "temporary_kind": None,
                    "reply_to": None,
                },
                captured_from_reply=False,
                edited_update=False,
                update_id=item.update_id,
                deleted_update=True,
            )
            author = self._store.prepare_author(ref, sender_id, change.sent_at)
            sealed = await self._prepare(_CapturePlan(recipient, None, ref, author, now), capture)
            authorize(sender_id)
            now = self._clock()
            self._history.require_current(observed, now=now)
            if self._paired.append_history(sealed, change, now=now, author=author):
                self._history.remember(observed, ref, item.owner_id)
                committed(ref, sender_id)
                return VaultCaptureResult.STORED
            return VaultCaptureResult.REPEATED
        except (MissingVaultRecipient, VaultAccessDenied):
            raise VaultCaptureDenied("Private vault authorization changed") from None

    async def capture_media(self, item: CapturedMessage, authorize: Callable[[], None]) -> VaultCaptureResult:
        payload = item["payload"]
        parts = payload["media"]
        paired_photo = self.permits is not None and [part["kind"] for part in parts] == ["photo", "live_photo"]
        if (
            (len(parts) != 1 and not paired_photo)
            or item["captured_from_reply"]
            or (
                self.permits is None
                and (
                    payload["ephemeral"]
                    or payload["protected"]
                    or payload["reply_to"] is not None
                    or item["media_group"] is not None
                )
            )
        ):
            return VaultCaptureResult.UNSUPPORTED
        if any(
            part["kind"] not in VAULT_MEDIA_TYPES
            or not isinstance(part["file_id"], str)
            or not TELEGRAM_FILE_ID.fullmatch(part["file_id"])
            or not positive_integer(part["size"])
            for part in parts
        ):
            return VaultCaptureResult.UNSUPPORTED
        metadata = parts[-1]
        kind, filename, mime = metadata["kind"], metadata["filename"], metadata["mime_type"]
        size = sum(part["size"] for part in parts)
        prefix = b""
        if paired_photo:
            # One authenticated stream and one atomic publication for both originals.
            # Inside age only: TDL1, uint32 big-endian JPEG length, JPEG, MP4.
            if parts[0]["size"] >= 2**32 or mime != "video/mp4":
                return VaultCaptureResult.UNSUPPORTED
            prefix = struct.pack(">4sI", b"TDL1", parts[0]["size"])
            filename, mime = "Live Photo", "application/vnd.threaddock.live-photo"
            size += len(prefix)
        if size > min(self._max_bytes, self._quota_bytes):
            return VaultCaptureResult.UNSUPPORTED
        try:
            plan = self._plan(item, authorize)
            if isinstance(plan, VaultCaptureResult):
                return plan
            recipient = plan.attachment
            if recipient is None:
                raise VaultCaptureDenied("No paired attachment recipient")
            if self._admission.locked() and self.permits is None:
                return VaultCaptureResult.FAILED
            ref = recipient.record_ref(uuid4().hex, plan.ref.expires_at)
            media = Attachment(
                item["owner_id"],
                plan.ref.record_id,
                filename,
                mime,
                size,
                payload["protected"],
                payload["ephemeral"],
            )
            capture = item | {
                "payload": payload
                | {
                    "media": [
                        {
                            "attachment_id": ref.record_id,
                            "kind": kind,
                            "filename": media.filename,
                            "mime_type": media.mime_type,
                            "size": media.size,
                        }
                    ]
                }
            }
            async with self._admission:
                if await self._verified_repeat(plan, authorize):
                    return VaultCaptureResult.REPEATED
                observed = self._history.observe(item, plan.recipient, plan.ref, now=plan.now)
                if isinstance(observed, VaultCaptureResult):
                    return observed
                record = await self._prepare(plan, self._event_capture(capture, observed.change))
                if await self._verified_repeat(plan, authorize):
                    return VaultCaptureResult.REPEATED
                if observed.change.kind == "initial":
                    now = self._clock()
                    self._paired.check_hidden_media_room(
                        record,
                        observed.change,
                        attachment_stage_limit(recipient, ref, media, now=now, max_bytes=self._max_bytes),
                        now=now,
                        author=plan.author,
                    )
                async with self._files.stage(
                    recipient,
                    ref,
                    media,
                    self._media_chunks(parts, prefix, authorize),
                    self._attachment_sealer,
                    now=plan.now,
                    max_bytes=self._max_bytes,
                    timeout=self._timeout,
                ) as staged:
                    authorize()
                    now = self._clock()
                    self._history.require_current(observed, now=now)
                    try:
                        self._paired.append_capture(
                            record,
                            staged,
                            self._files,
                            now=now,
                            author=plan.author,
                            quota_bytes=self._quota_bytes,
                            history=observed.change,
                        )
                    except RecordConflict:
                        if await self._verified_repeat(plan, authorize):
                            return VaultCaptureResult.REPEATED
                        raise
                    self._history.remember(observed, plan.ref, item["owner_id"])
                    committed(plan.ref, item["sender_id"])
        except (HiddenContextFull, OSError, sqlite3.Error) as error:
            if _at_capacity(error):
                return VaultCaptureResult.QUOTA
            raise
        except (MissingVaultRecipient, VaultAccessDenied):
            raise VaultCaptureDenied("Private vault authorization changed") from None
        return VaultCaptureResult.STORED

    async def _verified_repeat(self, plan: _CapturePlan, authorize: Callable[[], None]) -> bool:
        authorize()
        stored = self._paired.capture_attachment(plan.ref, now=self._clock(), author=plan.author)
        if stored is None:
            return False
        await finish_io(self._files.verify, stored)
        authorize()
        if self._paired.capture_attachment(plan.ref, now=self._clock(), author=plan.author) != stored:
            raise VaultCaptureDenied("Private capture changed during verification")
        return True

    async def _media_chunks(
        self, parts: list[dict], prefix: bytes, authorize: Callable[[], None]
    ) -> AsyncGenerator[bytes, None]:
        if prefix:
            authorize()
            yield prefix
        for part in parts:
            remaining = part["size"]
            async with aclosing(self._chunks(part["file_id"], remaining, authorize)) as chunks:
                async for chunk in chunks:
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise ValueError("Oversized private media part")
                    yield chunk
            if remaining:
                raise ValueError("Incomplete private media part")

    async def _chunks(self, file_id: str, size: int, authorize: Callable[[], None]) -> AsyncGenerator[bytes, None]:
        authorize()
        async with aclosing(self._source.stream(file_id, size=size)) as chunks:
            async for chunk in chunks:
                authorize()
                yield chunk
