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

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter
from aiohttp import ClientConnectionError, ClientPayloadError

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
from archive.private_vault_media import MIME_TYPE, Attachment, AttachmentSealer
from archive.private_vault_retention import CaptureHistoryChange, HiddenContextFull
from archive.protected import finish_io
from archive.transfer_budget import transfer_seconds
from prototypes.private_vault.attachment_store import CiphertextFiles, attachment_stage_limit
from prototypes.private_vault.deferred_media import RETRY_TTL, RetryQueue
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


class SourceInterrupted(Exception):
    """Read failed before publication. Partial ciphertext is discarded before retry."""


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
        if "_thumbnail_source" in item or "_reply_observed_update_id" in item:
            item = item.copy()
            item.pop("_thumbnail_source", None)
            item.pop("_reply_observed_update_id", None)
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
        self._record_sealer = record_sealer
        self._max_bytes, self._quota_bytes, self._timeout = max_bytes, quota_bytes, timeout
        self._admission = asyncio.BoundedSemaphore(1)
        self._history = IntakeHistory(self._paired, routing_key)
        self._retries = RetryQueue(store, routing_key)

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

    async def _prepare_event(self, plan, item, capture, authorize):
        # Do not hold a route lock across sealing: a newer unchanged edit or a
        # revocation must still be able to supersede the pending write.
        for _ in range(3):
            authorize()
            now = self._clock()
            if self._store.get(item["owner_id"], plan.ref.record_id, now=now) is not None:
                return VaultCaptureResult.REPEATED
            observed = self._history.observe(item, plan.recipient, plan.ref, now=now)
            if isinstance(observed, VaultCaptureResult):
                return observed
            record = await self._prepare(plan, self._event_capture(capture, observed.change))
            authorize()
            now = self._clock()
            if self._store.get(item["owner_id"], plan.ref.record_id, now=now) is not None:
                return VaultCaptureResult.REPEATED
            current = self._paired.history_head(plan.ref, observed.change.route_id, now=now)
            if current != observed.change.previous:
                if current is None or not item["edited_update"]:
                    raise VaultCaptureDenied("Private capture evidence changed")
                continue  # Validate author and update order against the new head.
            self._history.require_current(observed, now=now)
            return observed, record, now
        return VaultCaptureResult.FAILED

    async def __call__(self, item: CapturedMessage, authorize: Callable[[], None]) -> VaultCaptureResult:
        payload = item["payload"]
        if payload["media"] or payload["ephemeral"] or payload["protected"]:
            return VaultCaptureResult.UNSUPPORTED
        try:
            plan = self._plan(item, authorize)
            if isinstance(plan, VaultCaptureResult):
                return plan
            prepared = await self._prepare_event(plan, item, item, authorize)
            if isinstance(prepared, VaultCaptureResult):
                return prepared
            observed, sealed, now = prepared
            if self._paired.append_history(sealed, observed.change, now=now, author=plan.author):
                committed(
                    plan.ref, item["sender_id"], observed.change.previous.ref if observed.change.previous else None
                )
                return VaultCaptureResult.STORED
        except (HiddenContextFull, OSError, sqlite3.Error) as error:
            if _at_capacity(error) and (self.permits is None or isinstance(error, HiddenContextFull)):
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
                committed(ref, sender_id)
                return VaultCaptureResult.STORED
            return VaultCaptureResult.REPEATED
        except (MissingVaultRecipient, VaultAccessDenied):
            raise VaultCaptureDenied("Private vault authorization changed") from None

    async def capture_media(self, item: CapturedMessage, authorize: Callable[[], None]) -> VaultCaptureResult:
        ordinary = self.permits is not None and not any(item["payload"][key] for key in ("protected", "ephemeral"))
        if ordinary:
            return await self._capture_media_once(item, authorize, deferred=True)
        for attempt in range(2):
            try:
                return await self._capture_media_once(item, authorize)
            except SourceInterrupted:
                if attempt:
                    return VaultCaptureResult.TIMEOUT
                authorize()
        raise AssertionError("unreachable")

    async def _capture_media_once(
        self, item: CapturedMessage, authorize: Callable[[], None], *, deferred=False
    ) -> VaultCaptureResult:
        payload = item["payload"]
        parts = payload["media"]
        paired_photo = self.permits is not None and [part["kind"] for part in parts] == ["photo", "live_photo"]
        if (
            (len(parts) != 1 and not paired_photo)
            or (item["captured_from_reply"] and (not deferred or payload["protected"] or payload["ephemeral"]))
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
        valid_parts = all(
            part["kind"] in VAULT_MEDIA_TYPES
            and isinstance(part.get("file_id"), str)
            and TELEGRAM_FILE_ID.fullmatch(part["file_id"])
            and (
                positive_integer(part.get("size"))
                or (deferred and part.get("size") in (None, 0) and callable(getattr(self._source, "file_size", None)))
            )
            for part in parts
        )
        metadata = parts[-1]
        kind, filename, mime = metadata["kind"], metadata["filename"], metadata["mime_type"]
        size = sum(part["size"] for part in parts if positive_integer(part.get("size")))
        if deferred and (not isinstance(mime, str) or not MIME_TYPE.fullmatch(mime)):
            mime = "application/octet-stream"
        prefix = b""
        if paired_photo:
            valid_parts = valid_parts and (parts[0].get("size") or 0) < 2**32 and mime == "video/mp4"
            if valid_parts:
                prefix = struct.pack(">4sI", b"TDL1", parts[0].get("size") or 0)
            filename, mime = "Live Photo", "application/vnd.threaddock.live-photo"
            size += len(prefix)
        fetchable = bool(valid_parts and size <= min(self._max_bytes, self._quota_bytes))
        if not fetchable and not deferred:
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
            source = {}
            if all(isinstance(part.get("unique_id"), str) and part["unique_id"] for part in parts):
                binding = [
                    self._history.route_id(
                        plan.recipient, item["connection_id"], item["source_chat_id"], item["telegram_id"]
                    ),
                    [(part["kind"], part["unique_id"]) for part in parts],
                ]
                source["source_media_key"] = hmac.digest(
                    self._routing_key,
                    b"ThreadDock/media-version/v1\0" + json.dumps(binding, separators=(",", ":")).encode(),
                    "sha256",
                ).hex()
            capture = item | {
                "payload": payload
                | {
                    "media": [
                        {
                            **source,
                            "attachment_id": ref.record_id,
                            "kind": kind,
                            "filename": media.filename,
                            "mime_type": media.mime_type,
                            "size": media.size,
                        }
                    ]
                }
            }
            if deferred:
                return await self._queue_media(plan, ref, media, capture, item, parts, prefix, authorize, fetchable)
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
                    timeout=transfer_seconds(size, self._timeout),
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
                    committed(
                        plan.ref, item["sender_id"], observed.change.previous.ref if observed.change.previous else None
                    )
        except (HiddenContextFull, OSError, sqlite3.Error) as error:
            if _at_capacity(error) and (self.permits is None or isinstance(error, HiddenContextFull)):
                return VaultCaptureResult.QUOTA
            raise
        except (MissingVaultRecipient, VaultAccessDenied):
            raise VaultCaptureDenied("Private vault authorization changed") from None
        return VaultCaptureResult.STORED

    async def _queue_media(self, plan, ref, media, capture, item, parts, prefix, authorize, fetchable):
        outcome = await self._reserve_media(plan, ref, media, capture, item, parts, prefix, authorize, fetchable)
        if isinstance(outcome, VaultCaptureResult):
            return outcome
        job, source = outcome
        if not job.descriptor:
            return VaultCaptureResult.METADATA_ONLY
        if self._admission.locked():
            return VaultCaptureResult.PENDING
        return await self._fetch_job(job, source, authorize)

    async def _reserve_media(self, plan, ref, media, capture, item, parts, prefix, authorize, fetchable):
        queue = self._retries
        old = queue.lookup(plan.ref)
        if old is not None:
            return VaultCaptureResult.PENDING if old.descriptor else VaultCaptureResult.METADATA_ONLY
        if await self._verified_repeat(plan, authorize):
            return VaultCaptureResult.REPEATED
        prepared = await self._prepare_event(plan, item, capture, authorize)
        if isinstance(prepared, VaultCaptureResult):
            if prepared is VaultCaptureResult.REPEATED and (old := queue.lookup(plan.ref)) is not None:
                return VaultCaptureResult.PENDING if old.descriptor else VaultCaptureResult.METADATA_ONLY
            return prepared
        observed, record, now = prepared
        # Ordinary file locators only, never raw message bodies, thumbnails, explicit user
        # names or file bytes. All metadata and scope are authenticated behind a local key.
        source = None
        if fetchable:
            source = dict(
                owner=item["owner_id"],
                connection=item["connection_id"],
                chat=item["source_chat_id"],
                sender=item["sender_id"],
                sent=int(item["sent_at"]),
                filename=media.filename,
                mime=media.mime_type,
                size=media.size,
                thumb=item.get("_thumbnail_source"),
                parts=[{"file_id": part["file_id"], "size": part["size"]} for part in parts],
            )
        job = queue.job(plan.ref, ref.record_id, min(observed.change.context_until, now + RETRY_TTL), source)
        if not self._paired.append_history(record, observed.change, author=plan.author, now=now, job=job):
            return VaultCaptureResult.REPEATED
        committed(plan.ref, item["sender_id"], observed.change.previous.ref if observed.change.previous else None)
        return job, source

    async def _fetch_job(self, job, source, authorize):
        queue = self._retries
        try:
            async with self._admission:

                def check():
                    authorize()
                    if self._clock() >= job.valid_until:
                        raise VaultCaptureDenied("Attachment retry expired")
                    if not self.permits(source["owner"], source["connection"], source["chat"]):
                        raise VaultCaptureDenied("Attachment source is no longer authorized")

                check()
                _, recipient, target = self._authorized_scope(source["owner"], source["connection"], source["chat"])
                parent = recipient.record_ref(job.parent.record_id, job.parent.expires_at)
                if parent != job.parent or target is None:
                    raise VaultCaptureDenied("Attachment retry no longer authorized")
                child = target.record_ref(job.child, parent.expires_at)
                author = self._store.prepare_author(parent, source["sender"], source["sent"])
                queue.check(job, source["owner"], author, child, self._clock())
                parts = [dict(p) for p in source["parts"]]
                for part in parts:
                    if not positive_integer(part.get("size")):
                        async with asyncio.timeout(self._timeout):
                            part["size"] = await self._source.file_size(part["file_id"])
                        check()
                        if not positive_integer(part["size"]):
                            queue.defer(job, self._clock(), terminal=True)
                            return VaultCaptureResult.METADATA_ONLY
                prefix = (
                    struct.pack(">4sI", b"TDL1", parts[0]["size"])
                    if len(parts) == 2 and parts[0]["size"] < 2**32
                    else b""
                )
                size = sum(p["size"] for p in parts) + len(prefix)
                if (len(parts) == 2 and not prefix) or size > min(self._max_bytes, self._quota_bytes):
                    queue.defer(job, self._clock(), terminal=True)
                    return VaultCaptureResult.METADATA_ONLY
                media = Attachment(source["owner"], parent.record_id, source["filename"], source["mime"], size)
                from archive.private_thumbnail import seal_preview

                thumb = (
                    asyncio.create_task(
                        seal_preview(
                            self._source,
                            source["thumb"],
                            check,
                            self._record_sealer,
                            source["owner"],
                            parent,
                            job.child,
                            recipient.public_key,
                        )
                    )
                    if source.get("thumb")
                    else None
                )
                try:
                    async with self._files.stage(
                        target,
                        child,
                        media,
                        self._media_chunks(parts, prefix, check),
                        self._attachment_sealer,
                        now=self._clock(),
                        max_bytes=self._max_bytes,
                        timeout=transfer_seconds(media.size, self._timeout),
                    ) as staged:
                        check()
                        preview = (
                            thumb.result() if thumb is not None and thumb.done() and not thumb.cancelled() else None
                        )
                        queue.complete(
                            job, source["owner"], author, staged, self._files, self._quota_bytes, self._clock(), preview
                        )
                finally:
                    if thumb is not None:
                        thumb.cancel()
                        await asyncio.gather(thumb, return_exceptions=True)
                return VaultCaptureResult.STORED
        except TelegramRetryAfter as delay:
            retry = queue.defer(job, self._clock(), retry_after=delay.retry_after)
            return VaultCaptureResult.PENDING if retry else VaultCaptureResult.METADATA_ONLY
        except (
            VaultCaptureDenied,
            MissingVaultRecipient,
            VaultAccessDenied,
            TelegramBadRequest,
            TelegramForbiddenError,
        ):
            # A revoked recipient/route or rejected transfer cannot resume under a different grant.
            queue.defer(job, self._clock(), terminal=True)
            return VaultCaptureResult.METADATA_ONLY
        except Exception:
            # Try a fresh source/stage later. The event and its child ID are already durable.
            retry = queue.defer(job, self._clock())
            return VaultCaptureResult.PENDING if retry else VaultCaptureResult.METADATA_ONLY

    async def resume_media(self, admission, authorization):
        if self.permits is None or self._admission.locked():
            return None
        now = self._clock()
        job = self._retries.next(now)
        if job is None:
            return None
        try:
            source = self._retries.decode(job)
            with admission.open() as guard, authorization(source["owner"], source["connection"]) as allowed:
                from prototypes.private_vault.timeline_store import current_erasure

                def authorize():
                    allowed(source["sender"])
                    with current_erasure(guard, admission.expected) as head:
                        head.require_marker(admission.db)

                return await self._fetch_job(job, source, authorize)
        except Exception:
            # No source read when the descriptor or independently pinned witness cannot be verified.
            retry = self._retries.defer(job, now)
            return VaultCaptureResult.PENDING if retry else VaultCaptureResult.METADATA_ONLY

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
            while True:
                try:
                    async with asyncio.timeout(self._timeout):
                        chunk = await anext(chunks)
                except StopAsyncIteration:
                    break
                except (TimeoutError, ConnectionError, TelegramNetworkError, ClientConnectionError, ClientPayloadError):
                    raise SourceInterrupted from None
                authorize()
                yield chunk
