"""Archive ingestion and a durable outbox, independent of downloader jobs."""

import asyncio
import logging
import os
import secrets
import shutil
import tempfile
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from pathlib import Path
from threading import Event
from weakref import WeakValueDictionary

from aiogram.enums import ContentType
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import FSInputFile, InlineKeyboardMarkup, Message

from archive import account_actions
from archive.blobs import (
    ArchiveBlobStore,
    BlobRef,
    LocalBlobStore,
    ProtectedBlobStore,
    ensure_directory,
    sync_publication,
)
from archive.config import PREFETCH_TTL, ArchiveSettings
from archive.exports import bundle_export, iter_bundle_parts, write_export
from archive.intake import (
    VAULT_MEDIA_TYPES,
    ArchiveCaptureInterrupted,
    ArchiveIngressRoute,
    ArchiveIngressRouting,
    ArchiveWriteMode,
    CapturedDeletion,
    VaultCaptureDenied,
    VaultCaptureResult,
    captured_message,
    captured_messages,
    eligible_vault_reply,
    private_source_is_ordinary,
)
from archive.notifications import ArchiveNotifications, archive_button
from archive.outbox import VaultTopicBusy, VaultTopicUncertain
from archive.previews import VideoPreviews
from archive.protected import (
    EXPORT_BYTES,
    SCRATCH_BYTES,
    AttachmentInput,
    ExportInputFile,
    Scratch,
    bound_ref,
    finish_io,
)
from archive.repository import RETAINED_MESSAGE, ArchiveRepository
from archive.timezones import zone_info, zoned_quiet_delay
from archive.transfer_budget import transfer_seconds
from core import texts as T
from core.errors import MediaError
from core.paths import local_path
from services.media_ipc import RemoteMedia
from services.processes import remove_directory

logger = logging.getLogger(__name__)


class LimitedWriter:
    def __init__(self, file, limit: int):
        self.file, self.limit, self.written = file, limit, 0

    def write(self, data):
        self.written += len(data)
        if self.written > self.limit:
            raise MediaError(T.text("ARCHIVE_SERVICE_MEDIA_PREVIEW_TOO_LARGE"), code="archive_media_size")
        return self.file.write(data)

    def __getattr__(self, name):
        return getattr(self.file, name)


def quiet_delay(owner: dict, now: float | None = None) -> float:
    now = time.time() if now is None else now
    start, end = owner["quiet_start"], owner["quiet_end"]
    if start < 0 or end < 0 or start == end:
        return 0
    if name := owner.get("timezone_name"):
        return zoned_quiet_delay(start, end, zone_info(name), now)
    minute = int((now + owner["utc_offset"] * 60) // 60) % 1440
    quiet = start <= minute < end if start < end else minute >= start or minute < end
    return ((end - minute) % 1440) * 60 + 1 if quiet else 0


class ArchiveService:
    def __init__(
        self,
        settings,
        database,
        bot,
        config: ArchiveSettings | None = None,
        *,
        blob_store: ArchiveBlobStore | ProtectedBlobStore | None = None,
        media_admission: asyncio.BoundedSemaphore | None = None,
        ingress: ArchiveIngressRouting | None = None,
    ):
        self.settings, self.database, self.bot = settings, database, bot
        self.config = config or ArchiveSettings.from_environment()
        self.repository = ArchiveRepository(database)
        self._notifications = ArchiveNotifications(self.repository, bot)
        self.vault_runtime = None
        self._ingress = ingress
        self._vault_connections_in_flight: dict[int, set[asyncio.Event]] = {}
        self._recheck_connections: dict[int, tuple[str, float]] = {}
        self._connection_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
        self.history_cache = None
        self._vault_authors_in_flight: dict[int, set[asyncio.Event]] = {}
        self.previews = VideoPreviews(
            settings.ffmpeg,
            RemoteMedia.offline_preview(settings, admission=media_admission)
            if settings.media_mode == "isolated"
            else None,
        )
        self.root = local_path(settings.data_dir, "archive")
        self.blob_store = blob_store if blob_store is not None else LocalBlobStore(self.root)
        self.protected = blob_store if isinstance(blob_store, ProtectedBlobStore) else None
        self.scratch = None
        if self.protected is not None:
            if self.protected.root != self.root:
                raise ValueError("Archive store root mismatch")
            self.protected.verify_existing(self.repository.db)
            self.scratch = Scratch(self.protected.scratch)
        self.blobs, self.exports, self.uploads = (self.root / name for name in ("blobs", "exports", "uploads"))
        self.prefetch_cache = self.root / "cache"
        for path in (self.blobs, self.exports, self.uploads, self.prefetch_cache):
            ensure_directory(local_path(self.root, path.name))
        self.stopping = asyncio.Event()
        self._urgent_ready = asyncio.Event()
        self.task: asyncio.Task | None = None
        self._locks: dict[int, asyncio.Lock] = {}
        self._last_maintenance = 0.0
        self._reserved_bytes = 0
        self._media_in_flight: set[str] = set()
        self._consent_prompts: dict[int, tuple[str, float, float]] = {}
        self.group_prompts: dict[int, tuple[int, float, str]] = {}
        self._active_exports: dict[int, Event] = {}

    def create_consent_prompt(self, owner: dict) -> str:
        nonce = secrets.token_urlsafe(16)
        owner_id = owner["owner_id"]
        self._consent_prompts.pop(owner_id, None)
        if len(self._consent_prompts) >= 1024:
            del self._consent_prompts[next(iter(self._consent_prompts))]
        self._consent_prompts[owner_id] = (nonce, time.monotonic() + 300, owner["created_at"])
        return nonce

    def consume_consent_prompt(self, owner: dict, nonce: str) -> bool:
        owner_id = owner["owner_id"]
        prompt = self._consent_prompts.get(owner_id)
        if not prompt or prompt[0] != nonce:
            return False
        del self._consent_prompts[owner_id]
        return prompt[1] >= time.monotonic() and prompt[2] == owner["created_at"]

    def owner_lock(self, owner_id: int) -> asyncio.Lock:
        return self._locks.setdefault(owner_id, asyncio.Lock())

    def _ingress_mode(self, owner_id: int) -> ArchiveWriteMode | None:
        try:
            if self._ingress is None:
                from archive.private_vault_default import permits_legacy

                return ArchiveWriteMode.LEGACY if permits_legacy(self.repository.db, owner_id) else None
            mode = self._ingress.mode_for(owner_id)
        except Exception:
            if self.vault_runtime is not None:
                raise ArchiveCaptureInterrupted("Archive routing unavailable") from None
            return None
        return mode if isinstance(mode, ArchiveWriteMode) else None

    def legacy_archive_available(self, owner_id: int) -> bool:
        return self._ingress_mode(owner_id) is ArchiveWriteMode.LEGACY

    def _save_legacy_connection(self, connection) -> None:
        rights = connection.rights.model_dump(exclude_none=True) if connection.rights else {}
        self.repository.save_connection(
            connection.id, connection.user.id, connection.is_enabled, rights, connected_at=connection.date.timestamp()
        )

    def connection_changed(self, connection) -> None:
        owner_id = connection.user.id
        self._invalidate_connection(owner_id)
        if self._ingress_mode(owner_id) is ArchiveWriteMode.LEGACY:
            self._save_legacy_connection(connection)

    def _invalidate_connection(self, owner_id: int) -> None:
        self._recheck_connections.pop(owner_id, None)
        for capture in self._vault_connections_in_flight.get(owner_id, ()):
            capture.set()
        if self._ingress is not None and self._ingress.invalidate_vault_connection is not None:
            self._ingress.invalidate_vault_connection(owner_id)

    async def _check_previous_connection(self, owner: int, identifier: str) -> None:
        # Let concurrent messages wait for the same Telegram decision.
        async with self._connection_locks.setdefault(owner, asyncio.Lock()):
            # Keep this update in its handler while a transient check is retried.
            # Waiting handlers share the result instead of hammering Telegram.
            for attempt in range(3):
                retry = await self._reconcile_connections(owner, identifier)
                if retry is None:
                    return
                if attempt == 2 or retry > 30:
                    raise ArchiveCaptureInterrupted("Business connection check unavailable") from None
                await asyncio.sleep(min(30.0, max(retry, 0.25 * 2**attempt)))

    async def _reconcile_connections(self, owner: int, identifier: str) -> float | None:
        # A disconnect update can be missed while ThreadDock is offline.
        now = time.monotonic()
        last, retry = self._recheck_connections.get(owner, ("", 0))
        if last == identifier and retry > now:
            return
        previous = self.database.other_enabled_connections(owner, identifier)
        if not previous:
            return
        changed = asyncio.Event()
        inflight = self._vault_connections_in_flight.setdefault(owner, set())
        inflight.add(changed)
        try:
            async with asyncio.timeout(5):
                for old in previous:
                    prior = await self.bot.get_business_connection(old)
                    if changed.is_set() or prior.id != old or prior.user.id != owner:
                        return None
                    if prior.is_enabled is not False:
                        self._recheck_connections[owner] = (identifier, time.monotonic() + 30)
                        return None
                current = await self.bot.get_business_connection(identifier)
                if current.id != identifier or current.user.id != owner or current.is_enabled is not True:
                    return
            if changed.is_set() or previous != self.database.other_enabled_connections(owner, identifier):
                return
            info = self.database.connection_info(identifier)
            if not info or info["owner_id"] != owner or not info["enabled"]:
                return
            for old in previous:
                self.database.save_connection(old, owner, False, False)
            self._invalidate_connection(owner)
        except TelegramRetryAfter as error:
            logger.warning("archive_connection_check result=rate_limited")
            return float(error.retry_after)
        except (TelegramNetworkError, TelegramServerError, OSError, TimeoutError):
            logger.warning("archive_connection_check result=unconfirmed")
            return 0
        except TelegramAPIError:
            logger.warning("archive_connection_check result=rejected")
            return None
        finally:
            inflight.discard(changed)
            if not inflight:
                self._vault_connections_in_flight.pop(owner, None)

    async def ensure_connection(self, identifier: str) -> ArchiveIngressRoute | None:
        info = self.database.connection_info(identifier)
        connection = None
        if info is None:
            connection = await self.bot.get_business_connection(identifier)
            if connection.id != identifier:
                return None
            info, inserted = self.database.discover_connection(
                connection.id,
                connection.user.id,
                connection.is_enabled,
                bool(connection.rights and connection.rights.can_reply),
            )
            # A disconnect received while getBusinessConnection was awaiting must
            # win, including the archive's legacy connection details.
            if info is None or info["owner_id"] != connection.user.id:
                return None
            if not inserted:
                connection = None
        if info is None:
            return None
        owner_id = info["owner_id"]
        mode = self._ingress_mode(owner_id)
        if (
            self.vault_runtime is not None
            and mode is ArchiveWriteMode.VAULT
            and info["enabled"]
            and self.database.has_other_enabled_connection(owner_id, identifier)
        ):
            await self._check_previous_connection(owner_id, identifier)
            info = self.database.connection_info(identifier)
            if not info or info["owner_id"] != owner_id or not info["enabled"]:
                return None
            mode = self._ingress_mode(owner_id)
        if mode is ArchiveWriteMode.LEGACY:
            if connection is None and self.repository.connection(owner_id, identifier) is None:
                connection = await self.bot.get_business_connection(identifier)
                if (connection.id, connection.user.id) != (identifier, owner_id):
                    return None
                info = self.database.connection_info(identifier)
                if info is None or not info["enabled"] or info["owner_id"] != owner_id or not connection.is_enabled:
                    return None
                mode = self._ingress_mode(owner_id)
            if connection is not None and mode is ArchiveWriteMode.LEGACY:
                # Authoritative listeners store connection details themselves.
                # A completed lookup must not overwrite those newer rights.
                if self.repository.connection(owner_id, identifier) is None:
                    self._save_legacy_connection(connection)
        return ArchiveIngressRoute(owner_id, mode) if info["enabled"] else None

    def author_policy_changed(self, sender_id: int) -> None:
        if self.history_cache:
            # There is deliberately no searchable author index in this cache.
            self.history_cache.clear_all()
        for capture in self._vault_authors_in_flight.get(sender_id, ()):
            capture.set()
        if self._ingress is not None and self._ingress.invalidate_vault_author is not None:
            self._ingress.invalidate_vault_author(sender_id)

    @contextmanager
    def _vault_authorization(self, owner_id: int, connection_id: str):
        changed = asyncio.Event()
        captures = self._vault_connections_in_flight.setdefault(owner_id, set())
        captures.add(changed)
        authors = set()

        def authorize(sender_id: int | None) -> None:
            info = self.database.connection_info(connection_id)
            if (
                changed.is_set()
                or self._ingress_mode(owner_id) is not ArchiveWriteMode.VAULT
                or self.repository.private_erasure_pending()
                or info is None
                or not info["enabled"]
                or info["owner_id"] != owner_id
                or self.database.has_other_enabled_connection(owner_id, connection_id)
                or self.repository.author_excluded(sender_id)
            ):
                raise VaultCaptureDenied("Private archive authorization changed")
            if sender_id is not None and sender_id not in authors:
                authors.add(sender_id)
                self._vault_authors_in_flight.setdefault(sender_id, set()).add(changed)

        try:
            yield authorize
        finally:
            for sender_id in authors:
                authored = self._vault_authors_in_flight[sender_id]
                authored.remove(changed)
                if not authored:
                    del self._vault_authors_in_flight[sender_id]
            captures.remove(changed)
            if not captures:
                del self._vault_connections_in_flight[owner_id]

    @staticmethod
    def _report_vault_capture(result: VaultCaptureResult, operation: str) -> VaultCaptureResult:
        if result in {
            VaultCaptureResult.UNSUPPORTED,
            VaultCaptureResult.UNRESOLVED,
            VaultCaptureResult.PENDING,
            VaultCaptureResult.METADATA_ONLY,
            VaultCaptureResult.QUOTA,
            VaultCaptureResult.DENIED,
            VaultCaptureResult.TIMEOUT,
            VaultCaptureResult.FAILED,
        }:
            logger.warning("private_archive_ingress result=%s operation=%s", result.value, operation)
        return result

    def _capture_outcome(self, result) -> VaultCaptureResult:
        if not isinstance(result, VaultCaptureResult):
            result = VaultCaptureResult.FAILED
        if self.vault_runtime is not None and result in {VaultCaptureResult.TIMEOUT, VaultCaptureResult.FAILED}:
            raise ArchiveCaptureInterrupted("Archive event not committed") from None
        return result

    async def _capture_vault(
        self, message: Message, *, owner_id: int, edited: bool, update_id: int | None
    ) -> VaultCaptureResult:
        if type(update_id) is not int or update_id <= 0 or (edited and message.edit_date is None):
            return VaultCaptureResult.UNSUPPORTED
        result = await self._write_vault_source(message, message, owner_id, edited, update_id)
        if (
            self.vault_runtime is not None
            and (reply := eligible_vault_reply(message, owner_id)) is not None
            and not self.repository.author_excluded(message.from_user.id)
        ):
            nested = await self._write_vault_source(message, reply, owner_id, edited, update_id)
            self._report_vault_capture(nested, "reply")
        return result

    async def _write_vault_source(
        self, message: Message, source: Message, owner_id: int, edited: bool, update_id: int
    ) -> VaultCaptureResult:
        routing = self._ingress
        if routing is None:
            return VaultCaptureResult.DENIED
        from_reply = source is not message
        media = source.content_type in VAULT_MEDIA_TYPES
        if not private_source_is_ordinary(
            source, account_media=media and self.vault_runtime is not None and not from_reply
        ):
            return VaultCaptureResult.UNSUPPORTED
        supported_text = {ContentType.TEXT}
        if self.vault_runtime is not None:
            supported_text.update({ContentType.LOCATION, ContentType.CONTACT, ContentType.POLL})
        if (
            (not media and source.content_type not in supported_text)
            or (
                media
                and (
                    routing.write_vault_media is None
                    or (source.media_group_id is not None and self.vault_runtime is None)
                    or source.paid_media
                )
            )
            or (source.reply_to_message is not None and self.vault_runtime is None)
            or source.from_user is None
        ):
            return VaultCaptureResult.UNSUPPORTED
        receipts = []
        writer = routing.write_vault_media if media else routing.write_vault
        if writer is None:
            return VaultCaptureResult.DENIED
        try:
            item = captured_message(
                message,
                source,
                owner_id=owner_id,
                edited=edited,
                update_id=update_id,
                author_excluded=self.repository.author_excluded,
            )
            if item is None:
                return VaultCaptureResult.EXCLUDED
            if from_reply:
                # The outer update proves observation, not delivery of an edit to the source.
                item["edited_update"] = False
                item["_reply_observed_update_id"] = update_id
            payload = item["payload"]
            paired_photo = (
                self.vault_runtime is not None
                and source.content_type == ContentType.LIVE_PHOTO
                and [part["kind"] for part in payload["media"]] == ["photo", "live_photo"]
            )
            if (not paired_photo and len(payload["media"]) != int(media)) or (
                (payload["ephemeral"] or payload["protected"]) and (not media or self.vault_runtime is None)
            ):
                return VaultCaptureResult.UNSUPPORTED

            if media and self.vault_runtime is not None and not (payload["protected"] or payload["ephemeral"]):
                from archive.private_thumbnail import candidate

                if variant := candidate(source, payload["media"]):
                    item["_thumbnail_source"] = variant

            timeout = (
                transfer_seconds(sum(part.get("size") or 0 for part in payload["media"]), routing.media_timeout_seconds)
                if media
                else routing.text_timeout_seconds
            )
            connection_id, sender_id = item["connection_id"], item["sender_id"]

            with self._vault_authorization(owner_id, connection_id) as check:

                def authorize() -> None:
                    check(sender_id)

                authorize()
                with account_actions.observe_commit() as receipts:
                    try:
                        async with asyncio.timeout(timeout):
                            result = await writer(item, authorize)
                    except VaultCaptureDenied:
                        raise
                    except Exception:
                        if not receipts:
                            raise
                        result = VaultCaptureResult.PENDING if media else VaultCaptureResult.STORED
                    if receipts and result in {VaultCaptureResult.TIMEOUT, VaultCaptureResult.FAILED}:
                        result = VaultCaptureResult.PENDING if media else VaultCaptureResult.STORED
                # Observing an older source is archive-only; do not notify, copy or mark it read.
                if (
                    not from_reply
                    and receipts
                    and result
                    in {
                        VaultCaptureResult.STORED,
                        VaultCaptureResult.PENDING,
                        VaultCaptureResult.METADATA_ONLY,
                    }
                ):
                    try:
                        await account_actions.deliver(self, receipts, item, check)
                    except Exception:
                        # Keep the writer's actual result, including a completed attachment.
                        logger.warning("private_archive_notice result=unavailable")
        except VaultCaptureDenied:
            return VaultCaptureResult.DENIED
        except TimeoutError:
            result = (
                (VaultCaptureResult.PENDING if media else VaultCaptureResult.STORED)
                if receipts
                else VaultCaptureResult.TIMEOUT
            )
        except Exception:
            # A notice failure is not an event failure. Do not retry a committed
            # update just to resend an ambiguous Telegram notification.
            result = (
                (VaultCaptureResult.PENDING if media else VaultCaptureResult.STORED)
                if receipts
                else VaultCaptureResult.FAILED
            )
        return self._capture_outcome(result)

    async def capture(
        self, message: Message, *, edited: bool = False, update_id: int | None = None
    ) -> VaultCaptureResult | None:
        if (
            not message.business_connection_id
            or message.chat.type != "private"
            or not self.settings.business_enabled
            or (self.settings.business_chats and message.chat.id not in self.settings.business_chats)
        ):
            return None
        if message.sender_business_bot:
            return None
        # Telegram sends live-location movement and stopping as edits. A stopped
        # update can omit live_period; a static pin has no editable coordinates.
        if edited and message.content_type == ContentType.LOCATION:
            return None
        route = await self.ensure_connection(message.business_connection_id)
        if route is None:
            return None
        owner_id = route.owner_id
        operation = "edit" if edited else "message"
        if route.mode is ArchiveWriteMode.VAULT:
            # Observe only the actual private participant, not arbitrary replied/forwarded authors.
            if message.from_user and not message.from_user.is_bot and message.from_user.id == message.chat.id:
                self.database.touch_business_chat(
                    message.business_connection_id, message.chat.id, message.date.timestamp()
                )
            result = await self._capture_vault(message, owner_id=owner_id, edited=edited, update_id=update_id)
            return self._report_vault_capture(result, operation)
        if route.mode is not ArchiveWriteMode.LEGACY:
            return self._report_vault_capture(VaultCaptureResult.DENIED, operation)

        if message.from_user and message.from_user.id != owner_id and not message.from_user.is_bot:
            self.database.touch_business_chat(message.business_connection_id, message.chat.id, message.date.timestamp())
        owner = self.repository.owner(owner_id)
        if not owner or not owner["enabled"] or owner["paused"]:
            return None
        for item in captured_messages(
            message,
            owner_id=owner_id,
            edited=edited,
            update_id=update_id,
            author_excluded=self.repository.author_excluded,
        ):
            message_id = self.repository.ingest(**item)
            payload = item["payload"]
            if message_id and payload["media"] and (payload["ephemeral"] or item["captured_from_reply"]):
                self._urgent_ready.set()
        return None

    async def deleted(self, event, *, update_id: int | None = None) -> VaultCaptureResult | None:
        if (
            event.chat.type != "private"
            or not self.settings.business_enabled
            or (self.settings.business_chats and event.chat.id not in self.settings.business_chats)
        ):
            return None
        route = await self.ensure_connection(event.business_connection_id)
        if route is None:
            return None
        title = " ".join(part for part in (event.chat.first_name, event.chat.last_name) if part) or str(event.chat.id)
        if route.mode is ArchiveWriteMode.VAULT:
            result = await self._delete_vault(event, route.owner_id, title, update_id)
            return self._report_vault_capture(result, "delete")
        if route.mode is not ArchiveWriteMode.LEGACY:
            return self._report_vault_capture(VaultCaptureResult.DENIED, "delete")
        self.repository.delete_messages(
            route.owner_id,
            event.business_connection_id,
            event.chat.id,
            event.message_ids,
            title,
            event.chat.username or "",
        )
        return None

    async def _delete_vault(self, event, owner_id: int, title: str, update_id: int | None) -> VaultCaptureResult:
        routing = self._ingress
        if (
            routing is None
            or routing.delete_vault is None
            or type(update_id) is not int
            or update_id <= 0
            or not 1 <= len(event.message_ids) <= 100
            or any(type(value) is not int or value <= 0 for value in event.message_ids)
        ):
            return VaultCaptureResult.UNSUPPORTED
        outcomes = set()
        try:
            with self._vault_authorization(owner_id, event.business_connection_id) as authorize:
                authorize(None)
                accepted = []
                async with asyncio.timeout(routing.text_timeout_seconds):
                    for telegram_id in dict.fromkeys(event.message_ids):
                        item = CapturedDeletion(
                            owner_id,
                            event.business_connection_id,
                            event.chat.id,
                            telegram_id,
                            title[:250],
                            event.chat.username or "",
                            update_id,
                        )
                        with account_actions.observe_commit() as receipts:
                            result = await routing.delete_vault(item, authorize)
                        outcomes.add(self._capture_outcome(result))
                        if result is VaultCaptureResult.STORED and receipts:
                            accepted.append((item, receipts))
                if accepted:
                    item, receipts = accepted[0]
                    try:
                        await account_actions.deliver(self, receipts, item, authorize)
                    except Exception:
                        logger.warning("private_archive_notice result=unavailable")
        except VaultCaptureDenied:
            return VaultCaptureResult.DENIED
        except TimeoutError:
            return self._capture_outcome(VaultCaptureResult.TIMEOUT)
        except Exception:
            # Replay the whole Telegram batch. Each deletion has a stable record
            # identity, including those committed before another element failed.
            return self._capture_outcome(VaultCaptureResult.FAILED)
        for result in (
            VaultCaptureResult.FAILED,
            VaultCaptureResult.TIMEOUT,
            VaultCaptureResult.UNRESOLVED,
            VaultCaptureResult.STORED,
            VaultCaptureResult.REPEATED,
            *VaultCaptureResult,
        ):
            if result in outcomes:
                return result
        return self._capture_outcome(VaultCaptureResult.FAILED)

    def web_button(
        self, text: str | None = None, *, chat_id: int = 0, message_id: int = 0
    ) -> InlineKeyboardMarkup | None:
        return archive_button(
            self.config.public_url, text, chat_id=chat_id if chat_id or message_id else None, message_id=message_id
        )

    def use_vault(self, runtime):
        self.vault_runtime = runtime
        self._ingress = runtime.stack.ingress

    def start(self) -> None:
        if self.vault_runtime is not None:
            self.task = asyncio.create_task(self._maintain_account(), name="vault-maintenance")
            return
        removed = self.repository.stage_untriggered_media()
        for relative_path in removed:
            self.safe_path(relative_path, self.blobs).unlink(missing_ok=True)
        if self.protected is None:
            self._migrate_legacy_prefetch()
        self._maintain_prefetch_cache(time.time(), reconcile=True)
        cancelled = self.repository.retire_caption_downloads()
        logger.info("archive_policy retired_blobs=%s cancelled_caption_jobs=%s", len(removed), cancelled)
        self.repository.recover()
        self.task = asyncio.create_task(self._run_workers(), name="archive-outbox")

    async def _maintain_account(self):
        async with asyncio.TaskGroup() as group:
            group.create_task(self.vault_runtime.maintain())
            group.create_task(account_actions.cleanup_copies(self))

    async def close(self) -> None:
        self.stopping.set()
        self._urgent_ready.set()
        if self.task:
            try:
                await asyncio.wait_for(asyncio.shield(self.task), self.settings.shutdown_timeout)
            except TimeoutError:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)

    async def _idle(self, seconds: float, *, wake: asyncio.Event | None = None):
        try:
            await asyncio.wait_for((wake or self.stopping).wait(), seconds)
        except TimeoutError:
            pass

    async def _run_workers(self):
        async with asyncio.TaskGroup() as group:
            for index in range(2):
                group.create_task(self._worker("urgent"), name=f"archive-urgent-media-{index + 1}")
            group.create_task(self._vault_cleanup(), name="archive-vault-cleanup")
            for index in range(2):
                group.create_task(self._worker("standard"), name=f"archive-worker-{index + 1}")

    async def _worker(self, lane: str):
        while not self.stopping.is_set():
            if time.time() - self._last_maintenance > 60:
                self.maintain()
                self._last_maintenance = time.time()
            busy = {owner for owner, lock in self._locks.items() if lock.locked()} if lane == "standard" else set()
            task = self.repository.claim(lane=lane, busy_owners=busy)
            if task is None:
                if lane == "urgent":
                    self._urgent_ready.clear()
                    await self._idle(0.1, wake=self._urgent_ready)
                else:
                    await self._idle(0.25)
                continue
            if lane == "urgent":
                await self._process(task)
            else:
                async with self.owner_lock(task["owner_id"]):
                    await self._process(task)

    async def _vault_cleanup(self):
        while not self.stopping.is_set():
            row = self.repository.db.execute(
                """SELECT * FROM archive_vault_copies WHERE state='pending' AND available_at<=?
                ORDER BY available_at,chat_id,telegram_id LIMIT 1""",
                (time.time(),),
            ).fetchone()
            if row is None:
                await self._idle(1)
                continue
            key = row["chat_id"], row["telegram_id"]
            try:
                async with asyncio.timeout(30):
                    await self.bot.delete_message(*key)
            except TelegramRetryAfter as error:
                self._delay_vault_cleanup(key, error.retry_after + 1)
            except (TelegramNetworkError, TelegramServerError, TimeoutError):
                if row["attempts"] < 4:
                    self._delay_vault_cleanup(key, 2 ** row["attempts"])
                else:
                    self._mark_vault_manual(key, "network")
            except TelegramBadRequest as error:
                if "message to delete not found" in error.message.lower():
                    self._finish_vault_cleanup(key)
                else:
                    self._mark_vault_manual(key, "rejected")
            except TelegramAPIError:
                self._mark_vault_manual(key, "forbidden")
            else:
                self._finish_vault_cleanup(key)

    def _delay_vault_cleanup(self, key: tuple[int, int], delay: float):
        with self.repository.db:
            self.repository.db.execute(
                "UPDATE archive_vault_copies SET attempts=attempts+1,available_at=? WHERE chat_id=? AND telegram_id=?",
                (time.time() + delay, *key),
            )

    def _mark_vault_manual(self, key: tuple[int, int], code: str):
        with self.repository.db:
            self.repository.db.execute(
                "UPDATE archive_vault_copies SET state='manual' WHERE chat_id=? AND telegram_id=?",
                key,
            )
        self.repository.record_error(f"vault_cleanup:{code}")

    def _finish_vault_cleanup(self, key: tuple[int, int]):
        with self.repository.db:
            self.repository.db.execute("DELETE FROM archive_vault_copies WHERE chat_id=? AND telegram_id=?", key)

    async def _process(self, task: dict):
        identifier, owner_id = task["id"], task["owner_id"]
        started = time.monotonic()
        logger.info("archive_task=%s kind=%s attempt=%s state=started", identifier, task["kind"], task["attempts"])
        try:
            owner = self.repository.owner(owner_id)
            if owner is None:
                return
            if (
                (not owner["enabled"] or owner["paused"])
                and task["kind"] in {"notify", "read", "sync_copies", "media", "prefetch"}
                and not task["payload"].get("explicit")
            ):
                self.repository.task_status(identifier, "done", code="paused")
                return
            result = None
            with T.use_language(owner["language"]):
                async with asyncio.timeout(180):
                    if task["kind"] == "notify":
                        delay = quiet_delay(owner)
                        if delay:
                            self.repository.task_status(identifier, "pending", delay=delay)
                            return
                        await self._notifications.send(task, owner, public_url=self.config.public_url)
                    elif task["kind"] in {"media", "prefetch"}:
                        media_id = task["payload"]["media_id"]
                        if media_id in self._media_in_flight:
                            self.repository.task_status(identifier, "pending", delay=0.5)
                            return
                        self._media_in_flight.add(media_id)
                        try:
                            await self._save_media(task, owner)
                        finally:
                            self._media_in_flight.remove(media_id)
                    elif task["kind"] == "sync_copies":
                        await self._sync_copies(task, owner)
                    elif task["kind"] == "read":
                        await self._read(task, owner)
                    elif task["kind"] == "send_media":
                        await self._send_media(task, owner)
                    elif task["kind"] == "export":
                        result = await self._export(task, owner)
                    elif task["kind"] == "reply":
                        self.repository.task_status(identifier, "failed", code="reply_retired")
                        if upload := task["payload"].get("upload"):
                            self.safe_path(upload, self.uploads / str(owner["owner_id"])).unlink(missing_ok=True)
                        return
                    elif task["kind"] == "vault_prompt":
                        await self._vault_prompt(task, owner)
                    else:
                        raise ValueError("Unknown archive task")
            self.repository.task_status(identifier, "done", result=result)
            logger.info(
                "archive_task=%s kind=%s state=done elapsed_ms=%s",
                identifier,
                task["kind"],
                round((time.monotonic() - started) * 1000),
            )
        except asyncio.CancelledError:
            current = self.repository.task(owner_id, identifier)
            if current:
                self.repository.task_status(
                    identifier,
                    "uncertain" if current["status"] in {"sending", "uncertain"} else "pending",
                    code="shutdown",
                )
            raise
        except VaultTopicBusy:
            self.repository.task_status(identifier, "pending", code="vault_topic_busy", delay=0.5)
        except VaultTopicUncertain:
            self.repository.task_status(identifier, "uncertain", code="vault_topic_uncertain")
            self.repository.record_error("vault_topic_uncertain")
        except TelegramRetryAfter as error:
            self.repository.task_status(identifier, "pending", code="rate_limit", delay=error.retry_after + 1)
        except (TelegramNetworkError, TelegramServerError, TimeoutError):
            current = self.repository.task(owner_id, identifier)
            status = "uncertain" if current and current["status"] in {"sending", "uncertain"} else "pending"
            if status == "pending" and task["attempts"] >= 3:
                status = "failed"
            if status != "pending":
                self.repository.record_error(f"{task['kind']}:telegram_network:{status}")
            if status == "failed" and task["kind"] == "media":
                media = self.repository.media(owner_id, task["payload"]["media_id"])
                if media and not media["local_path"]:
                    self._media_status(media, "unavailable", False)
            self.repository.task_status(identifier, status, code="telegram_network", delay=5 * task["attempts"])
        except Exception as error:
            code = error.code if isinstance(error, MediaError) else type(error).__name__
            self.repository.task_status(identifier, "failed", code=code)
            self.repository.record_error(code)
            logger.error("archive_task=%s kind=%s code=%s", identifier, task["kind"], code)

    async def _save_media(self, task: dict, owner: dict):
        prefetch = task["kind"] == "prefetch"
        lookup = self.repository.staged_media if prefetch else self.repository.media
        media = lookup(owner["owner_id"], task["payload"]["media_id"])
        if not media or media["kind"] not in owner["media_types"]:
            return
        if prefetch:
            if media["cached_size"] is not None or media["created_at"] <= time.time() - PREFETCH_TTL:
                return
        elif media["cache_pinned"]:
            self._promote_prefetched(media)
            media = lookup(owner["owner_id"], media["id"])
        elif media["cache_expires_at"] is not None and media["cache_expires_at"] <= time.time():
            if not self._discard_prefetch(media):
                return
        if media["size"] <= self.config.media_download_bytes and not media["local_path"]:
            budget = self._archive_download_budget(media["size"], prefetch)
            reserved = min(budget, media["size"] or self.config.media_download_bytes)
            if budget > 0 and budget >= media["size"]:
                path = self._media_path(media, self.prefetch_cache if prefetch else self.blobs)
                ensure_directory(path.parent)
                partial = path.with_name(f"{path.name}.{uuid.uuid4().hex}.part")
                charged = self.protected.stored_size(reserved) if self.protected else reserved
                self._reserved_bytes += charged
                try:
                    actual = await self._receive_media(media, partial, reserved, task["payload"].get("urgent"))
                    self.safe_path(partial.relative_to(self.root), path.parent)
                    # Consent or retention may have changed during the download or encryption.
                    current = self.repository.media(owner["owner_id"], media["id"])
                    if current and not current["local_path"]:
                        self._store_archive_file(current, partial, actual)
                    elif prefetch and self.repository.staged_media(owner["owner_id"], media["id"]):
                        if self.protected and path.exists():
                            raise FileExistsError("Archive cache entry already present")
                        partial.replace(path)
                        sync_publication(partial, path)
                        try:
                            with self.repository.db:
                                self.repository.db.execute(
                                    "INSERT INTO archive_media_cache(media_id,size,expires_at) VALUES (?,?,?)",
                                    (media["id"], actual, time.time() + PREFETCH_TTL),
                                )
                        except BaseException:
                            path.unlink(missing_ok=True)
                            raise
                except (TelegramBadRequest, TelegramForbiddenError, MediaError, OSError) as error:
                    code = "get_file_rejected" if isinstance(error, TelegramAPIError) else type(error).__name__
                    self.repository.record_error(f"archive_media:{code}")
                    self._media_status(media, "protected" if media["protected"] else "remote", prefetch)
                finally:
                    self._reserved_bytes -= charged
                    self.safe_path(partial.relative_to(self.root), path.parent).unlink(missing_ok=True)
            else:
                self._media_status(media, "storage_full", prefetch)
        elif media["size"] > self.config.media_download_bytes:
            self._media_status(media, "remote", prefetch)
        if prefetch:
            return
        if media["local_path"]:
            self._media_status(media, "ready", prefetch)
        if owner["vault_chat_id"] and not media["vault_message_id"]:
            if current := self.repository.media(owner["owner_id"], media["id"]):
                await self._copy_to_vault(task, owner, current)

    async def _receive_media(self, media: dict, partial: Path, limit: int, urgent: bool) -> int:
        async def receive(output):
            writer = LimitedWriter(output, limit)
            await self.bot.download(media["file_id"], destination=writer, timeout=30 if urgent else 60)
            if not writer.written or (media["size"] and media["size"] != writer.written):
                raise OSError("Incomplete archive download")
            return writer.written

        if not self.protected:
            with partial.open("xb") as output:
                await receive(output)
                output.flush()
                await finish_io(os.fsync, output.fileno())
            return partial.stat().st_size
        # The plaintext descriptor has no directory entry and never touches the data volume.
        with self.scratch.reserve(limit), tempfile.TemporaryFile(dir=self.scratch.root) as output:
            size = await receive(output)
            ref = BlobRef(media["owner_id"], media["id"], size)
            await finish_io(self.protected.seal_partial, ref, output, partial)
            return size

    def _archive_download_budget(self, size: int, prefetch: bool) -> int:
        stored = self.repository.db.execute(
            """SELECT (SELECT coalesce(sum(size),0) FROM archive_media WHERE local_path IS NOT NULL)
            + (SELECT coalesce(sum(size),0) FROM archive_media_cache)"""
        ).fetchone()[0]
        free = shutil.disk_usage(self.root).free
        required = size or self.config.media_download_bytes
        overhead = 0
        if self.protected:
            if required > SCRATCH_BYTES - self.scratch.reserved:
                return 0
            overhead = self.protected.stored_size(required) - required
            count, blocks = self.repository.db.execute(
                """SELECT count(*),coalesce(sum((size+65535)/65536),0) FROM (
                   SELECT size FROM archive_media WHERE local_path IS NOT NULL UNION ALL
                   SELECT size FROM archive_media_cache)"""
            ).fetchone()
            prefix = self.protected.stored_size(0)
            stored += count * prefix + blocks * (self.protected.stored_size(1) - prefix - 1)
        available = (
            min(self.config.storage_bytes - stored, free - self.settings.min_free_bytes)
            - self._reserved_bytes
            - overhead
        )
        if prefetch or available >= required:
            return min(available, self.config.media_download_bytes)
        candidates = self.repository.db.execute(
            """SELECT a.owner_id,a.id,p.size FROM archive_media_cache p JOIN archive_media a ON a.id=p.media_id
            WHERE p.pinned=0 ORDER BY p.expires_at,p.media_id"""
        ).fetchall()
        for row in candidates:
            if row["id"] in self._media_in_flight:
                continue
            try:
                if not self._discard_prefetch(row):
                    continue
            except OSError:
                logger.warning("archive_cache eviction_failed media=%s", row["id"])
                continue
            stored -= self.protected.stored_size(row["size"]) if self.protected else row["size"]
            free = shutil.disk_usage(self.root).free
            available = (
                min(self.config.storage_bytes - stored, free - self.settings.min_free_bytes)
                - self._reserved_bytes
                - overhead
            )
            if available >= required:
                break
        return min(available, self.config.media_download_bytes)

    def _media_path(self, media: dict, parent: Path) -> Path:
        relative = parent.relative_to(self.root) / str(media["owner_id"]) / media["id"]
        if self.protected:
            return self.protected.encrypted_path(
                BlobRef(media["owner_id"], media["id"], 0), cached=parent == self.prefetch_cache
            )
        if parent == self.blobs:
            return self.blob_store.path(media["owner_id"], relative.as_posix())
        return self.safe_path(relative, parent / str(media["owner_id"]))

    def _store_archive_file(self, media: dict, source: Path, actual: int | None = None) -> None:
        if self.protected:
            ref = BlobRef(media["owner_id"], media["id"], media["size"] if actual is None else actual)
            stored = self.protected.promote(ref, source)
        else:
            stored = self.blob_store.publish(media["owner_id"], media["id"], source)
        try:
            with self.repository.db:
                saved = self.repository.db.execute(
                    "UPDATE archive_media SET local_path=?,size=?,status='ready' WHERE owner_id=? AND id=?",
                    (stored.relative, stored.size, media["owner_id"], media["id"]),
                )
                if saved.rowcount != 1:
                    raise LookupError("Attachment no longer retained")
                self.repository.db.execute("DELETE FROM archive_media_cache WHERE media_id=?", (media["id"],))
        except BaseException:
            if self.protected and (target := self.protected.encrypted_path(ref)) != source:
                target.rename(source)
                sync_publication(target, source)
            raise

    def _promote_prefetched(self, media: dict) -> None:
        cached = self._media_path(media, self.prefetch_cache)
        # Recover a move interrupted between the file rename and the database commit.
        source = cached if cached.is_file() else self._media_path(media, self.blobs)
        if source.is_file():
            if self.protected:
                row = self.repository.db.execute(
                    "SELECT size FROM archive_media_cache WHERE media_id=? AND pinned=1", (media["id"],)
                ).fetchone()
                if not row:
                    raise LookupError("Missing pinned attachment receipt")
                self._store_archive_file(media, source, row[0])
            else:
                self._store_archive_file(media, source)
        elif self.protected:
            raise FileNotFoundError("Missing pinned archive attachment")
        else:
            with self.repository.db:
                self.repository.db.execute("DELETE FROM archive_media_cache WHERE media_id=?", (media["id"],))

    def _discard_prefetch(self, media: dict) -> bool:
        path = self._media_path(media, self.prefetch_cache)
        if not self.repository.drop_prefetch_cache(media["owner_id"], media["id"]):
            return False
        # A failed unlink leaves only an orphan: the next sweep can retry it.
        path.unlink(missing_ok=True)
        return True

    def _migrate_legacy_prefetch(self) -> None:
        rows = self.repository.db.execute(
            "SELECT id,owner_id,local_path FROM archive_media WHERE status='staged' AND local_path IS NOT NULL"
        ).fetchall()
        now = time.time()
        for media in rows:
            legacy = self.blob_store.path(media["owner_id"], media["local_path"])
            cached = self._media_path(media, self.prefetch_cache)
            source = legacy if legacy.is_file() else cached
            expired = False
            with self.repository.db:
                if source.is_file():
                    file = source.stat()
                    expires = file.st_mtime + PREFETCH_TTL
                    if expires > now:
                        if source != cached:
                            ensure_directory(cached.parent)
                            source.replace(cached)
                            sync_publication(source, cached)
                        self.repository.db.execute(
                            "INSERT OR IGNORE INTO archive_media_cache(media_id,size,expires_at) VALUES (?,?,?)",
                            (media["id"], file.st_size, expires),
                        )
                    else:
                        expired = True
                self.repository.db.execute("UPDATE archive_media SET local_path=NULL WHERE id=?", (media["id"],))
            if expired:
                source.unlink(missing_ok=True)

    def _media_status(self, media: dict, status: str, prefetch: bool):
        if not prefetch:
            with self.repository.db:
                self.repository.db.execute(
                    "UPDATE archive_media SET status=? WHERE owner_id=? AND id=?",
                    (status, media["owner_id"], media["id"]),
                )

    async def _copy_to_vault(self, task: dict, owner: dict, media: dict):
        vault = await self.bot.get_chat(owner["vault_chat_id"])
        member = await self.bot.get_chat_member(owner["vault_chat_id"], owner["owner_id"])
        if (
            vault.username
            or member.status not in {"creator", "administrator"}
            or await self.bot.get_chat_member_count(owner["vault_chat_id"]) > 2
        ):
            raise MediaError(T.text("ARCHIVE_SERVICE_VAULT_NOT_PRIVATE"), code="vault_not_private")
        # Privacy checks yield to other workers. Re-read the destination and topic before any side effect.
        vault_id = owner["vault_chat_id"]
        current_owner = self.repository.owner(owner["owner_id"])
        current = self.repository.media(owner["owner_id"], media["id"])
        if (
            not current_owner
            or current_owner["vault_chat_id"] != vault_id
            or not current
            or current["vault_message_id"]
        ):
            return
        topic_id = current["topic_id"]
        if topic_id is None:
            chat_id = current["chat_id"]
            self.repository.begin_vault_topic(task, chat_id, vault_id)
            try:
                topic = await self.bot.create_forum_topic(vault_id, name=current["chat_title"][:128])
                topic_id = topic.message_thread_id
                if type(topic_id) is not int or topic_id <= 0:
                    raise VaultTopicUncertain
                self.repository.finish_vault_topic(task, chat_id, vault_id, topic_id)
            except (TelegramRetryAfter, TelegramBadRequest, TelegramForbiddenError):
                self.repository.finish_vault_topic(task, chat_id, vault_id, None)
                raise
            except Exception as error:
                # A malformed response or a failed receipt transaction is also an unknown outcome.
                raise VaultTopicUncertain from error
        message = self.repository.message(owner["owner_id"], media["message_id"])
        current = self.repository.media(owner["owner_id"], media["id"])
        if message is None or current is None:
            return
        caption = self._copy_caption(message)
        self.repository.task_status(task["id"], "sending")
        sent = await self._send_file(owner["vault_chat_id"], current, caption=caption, topic_id=topic_id)
        with self.repository.db:
            saved = self.repository.db.execute(
                "UPDATE archive_media SET vault_message_id=? WHERE owner_id=? AND id=?",
                (sent.message_id, owner["owner_id"], media["id"]),
            )
            self.repository.db.execute(
                """INSERT OR IGNORE INTO archive_vault_copies(owner_id,media_id,chat_id,telegram_id,state)
                VALUES (?,?,?,?,?)""",
                (
                    owner["owner_id"],
                    media["id"],
                    owner["vault_chat_id"],
                    sent.message_id,
                    "live" if saved.rowcount else "pending",
                ),
            )

    @staticmethod
    def _copy_caption(message: dict) -> str:
        label = (
            T.text("ARCHIVE_SERVICE_COPY_DELETED")
            if message["deleted_at"]
            else T.text("ARCHIVE_SERVICE_COPY_EDITED")
            if message["edited_at"]
            else T.text("ARCHIVE_SERVICE_COPY_SAVED")
        )
        return f"{label} · {message['chat_title']}\n{message['body']}"[:1000]

    def _attachment_input(self, media):
        if not media["local_path"]:
            return None
        if not self.protected:
            path = self.blob_store.path(media["owner_id"], media["local_path"])
            return FSInputFile(path, filename=media["filename"]) if path.is_file() else None
        ref = bound_ref(media)
        path = self.protected.encrypted_path(ref)
        if not path.is_file():
            return None
        self.protected.check_file(ref, path)

        def authorize():
            current = self.repository.media(ref.owner_id, ref.identifier)
            if not current or bound_ref(current) != ref:
                raise LookupError("Attachment no longer available")

        return AttachmentInput(media["filename"], self.protected, ref, authorize)

    async def _send_file(
        self, chat_id: int, media: dict, *, caption: str = "", topic_id=None, business_id=None, reply_to=None
    ):
        options = {"chat_id": chat_id, "message_thread_id": topic_id}
        if business_id:
            options["business_connection_id"] = business_id
        if reply_to:
            from aiogram.types import ReplyParameters

            options["reply_parameters"] = ReplyParameters(message_id=reply_to, allow_sending_without_reply=True)
        kind, value = media["kind"], media["file_id"]
        local = self._attachment_input(media)
        if kind == "live_photo":
            if not local:
                raise MediaError(T.text("ARCHIVE_WEB_REMOTE_MEDIA"), code="live_photo_unavailable")
            kind, value = "video", local
        elif local is not None:
            value = local
        elif not value:
            raise MediaError(T.text("ARCHIVE_WEB_REMOTE_MEDIA"), code="remote_media")
        if kind not in {"sticker", "video_note"}:
            options["caption"] = caption
        send = getattr(self.bot, f"send_{kind}")
        return await send(**options, **{kind: value})

    async def _sync_copies(self, task: dict, owner: dict):
        if not owner["vault_chat_id"]:
            return
        message = self.repository.message(owner["owner_id"], task["payload"]["message_id"])
        if not message:
            return
        for media in message["media"]:
            if media["vault_message_id"] and media["kind"] not in {"sticker", "video_note"}:
                try:
                    await self.bot.edit_message_caption(
                        chat_id=owner["vault_chat_id"],
                        message_id=media["vault_message_id"],
                        caption=self._copy_caption(message),
                    )
                except TelegramBadRequest:
                    pass

    async def _read(self, task: dict, owner: dict):
        chat = self.repository.chat(owner["owner_id"], task["payload"]["chat_id"])
        if (
            not chat
            or chat["excluded"]
            or owner["read_mode"] == "none"
            or not self.settings.business_enabled
            or (self.settings.business_chats and chat["telegram_id"] not in self.settings.business_chats)
        ):
            return
        if owner["read_mode"] == "selected" and not chat["mark_read"]:
            return
        connection = self.repository.current_connection(owner["owner_id"])
        if connection and connection["enabled"] and connection["rights"].get("can_read_messages"):
            await self.bot.read_business_message(
                business_connection_id=connection["connection_id"],
                chat_id=chat["telegram_id"],
                message_id=task["payload"]["telegram_id"],
            )

    async def _send_media(self, task: dict, owner: dict):
        media = self.repository.media(owner["owner_id"], task["payload"]["media_id"])
        if not media:
            raise LookupError("Media not found")
        self.check_media_send(media)
        self.repository.task_status(task["id"], "sending")
        await self._send_file(owner["owner_id"], media, caption=f"{media['chat_title']} · {media['filename']}"[:1000])

    def check_media_send(self, media: dict) -> None:
        pass

    async def _export(self, task: dict, owner: dict) -> dict:
        owner_id = owner["owner_id"]
        if not self.legacy_archive_available(owner_id) or not self.repository.export_authorized(owner_id, task["id"]):
            raise MediaError(T.text("ARCHIVE_SERVICE_EXPORT_INVALIDATED"), code="export_invalidated")
        folder = self.safe_path(Path("exports") / str(owner_id) / uuid.uuid4().hex, self.exports)
        with self.scratch.directory(EXPORT_BYTES) if self.scratch else nullcontext(folder) as workspace:
            return await self._pack_and_deliver(task, owner_id, workspace)

    async def _pack_and_deliver(self, task: dict, owner_id: int, folder: Path) -> dict:
        format_name = task["payload"].get("format", "json")
        chat_id = self.repository.chat_id_for(owner_id, task["payload"].get("chat_id", 0))
        limit = self.settings.max_upload_bytes
        protected = self.scratch is not None
        stopped = self._active_exports[owner_id] = Event()
        sent = 0

        def authorize():
            if (
                stopped.is_set()
                or not self.legacy_archive_available(owner_id)
                or not self.repository.export_authorized(owner_id, task["id"])
            ):
                stopped.set()
                raise MediaError(T.text("ARCHIVE_SERVICE_EXPORT_INVALIDATED"), code="export_invalidated")

        async def send_part(path: Path, total: int | None = None):
            nonlocal sent
            authorize()
            self.repository.task_status(task["id"], "sending")
            document = ExportInputFile(path, authorize) if protected else FSInputFile(path)
            counter = str(sent + 1) if total is None else f"{sent + 1}/{total}"
            try:
                await self.bot.send_document(owner_id, document, caption=f"ThreadDock · ZIP · {counter}")
            except TelegramRetryAfter:
                if sent:
                    raise MediaError(T.text("ARCHIVE_SERVICE_EXPORT_INCOMPLETE"), code="export_incomplete") from None
                raise
            sent += 1
            with self.repository.db:
                self.repository.db.execute("UPDATE archive_tasks SET progress=? WHERE id=?", (sent, task["id"]))

        async def stream_parts(records: list[Path], attachments: list[dict]):
            parts = iter_bundle_parts(
                records, attachments, min(limit, EXPORT_BYTES), stopped, part_number=sent, reclaim_records=True
            )
            try:
                authorize()
                while True:
                    path = await finish_io(next, parts, None, on_cancel=stopped.set)
                    if path is None:
                        return
                    await send_part(path)
                    path.unlink()
            except InterruptedError:
                authorize()
                raise
            finally:
                # finish_io first waits for the packing thread, even on cancellation.
                parts.close()

        async def transcript_ready(part: Path):
            await stream_parts([part], [])

        try:
            through = (
                self.repository.db.execute(
                    "SELECT coalesce(max(id),0) FROM archive_messages WHERE owner_id=?", (owner_id,)
                ).fetchone()[0]
                if protected
                else None
            )
            files = await write_export(
                self.repository,
                owner_id,
                folder,
                format_name=format_name,
                chat_id=chat_id,
                max_part_bytes=min(10_000_000, limit - 131_072),
                through=through,
                on_part=transcript_ready if protected else None,
                authorize=authorize if protected else None,
            )
            rows = self.repository.db.execute(
                f"""SELECT a.id,a.filename,a.kind,a.status,a.local_path,a.size,a.owner_id,c.telegram_id AS chat_id,
                m.telegram_id AS message_id FROM archive_media a JOIN archive_messages m ON m.id=a.message_id AND m.owner_id=a.owner_id
                JOIN archive_chats c ON m.chat_id=c.id AND c.owner_id=m.owner_id
                WHERE a.owner_id=? AND {RETAINED_MESSAGE} AND (?=0 OR m.chat_id=?) AND (? IS NULL OR m.id<=?)
                ORDER BY m.id,a.rowid""",
                (owner_id, chat_id, chat_id, through, through),
            ).fetchall()
            attachments = []
            for row in rows:
                item = dict(row)
                relative = item["local_path"]
                if self.protected and relative:
                    ref = bound_ref(item)
                    path = self.protected.encrypted_path(ref)
                    if path.is_file():
                        item["stream"] = (self.protected, ref)
                    item["path"] = None
                else:
                    path = self.blob_store.path(owner_id, relative) if relative else None
                    item["path"] = path if path and path.is_file() else None
                for field in ("owner_id", "size", "local_path"):
                    del item[field]
                if relative:
                    item["status"] = "included" if item["path"] or item.get("stream") else "missing_local_file"
                attachments.append(item)
            if protected:
                await stream_parts(files, attachments)
            else:
                files = await finish_io(bundle_export, files, attachments, limit, stopped, on_cancel=stopped.set)
                for path in files:
                    await send_part(path, len(files))
            return {"parts": sent}
        finally:
            self._active_exports.pop(owner_id)
            if not self.scratch and folder.exists():
                remove_directory(folder, self.exports)

    def invalidate_export(self, owner_id: int):
        if active := self._active_exports.get(owner_id):
            active.set()

    def safe_path(self, relative: str, parent: Path | None = None) -> Path:
        parent = parent or self.root
        local_path(self.root.parent, self.root.name)
        path = local_path(self.root, relative)
        if not path.is_relative_to(parent) or path == parent:
            raise ValueError("Invalid archive path")
        return path

    def _retained_blob_paths(self, owner_id: int | None = None) -> set[str]:
        # A pinned promotion may have moved the file but not committed its final path.
        rows = self.repository.db.execute(
            """SELECT a.local_path,a.owner_id,a.id,p.size FROM archive_media a
               LEFT JOIN archive_media_cache p ON p.media_id=a.id
               WHERE (a.local_path IS NOT NULL OR p.pinned=1) AND (? IS NULL OR a.owner_id=?)""",
            (owner_id, owner_id),
        )
        return {
            path if path is not None else BlobRef(owner, identifier, size).relative
            for path, owner, identifier, size in rows
        }

    def cleanup_deleted_media(self, owner_id: int, media: dict) -> None:
        """Remove only unreferenced files from a committed attachment deletion."""
        db = self.repository.db
        identifier = media.get("id")
        if db.in_transaction or media.get("owner_id") != owner_id or not isinstance(identifier, str):
            return
        try:
            ref = BlobRef(owner_id, identifier, 0)
        except (TypeError, ValueError):
            return
        if (
            identifier in self._media_in_flight
            or db.execute("SELECT 1 FROM archive_media WHERE id=?", (identifier,)).fetchone()
        ):
            return

        # A pinned promotion can leave a canonical blob before local_path is committed.
        for parent in (self.blobs, self.prefetch_cache):
            try:
                path = self._media_path(media, parent)
            except (OSError, ValueError):
                logger.warning("archive_cleanup deferred_local_file")
                continue
            self._cleanup_deleted_path(owner_id, path, parent)

        legacy = media.get("local_path")
        if self.protected is None and isinstance(legacy, str) and legacy != ref.relative:
            try:
                path = self.safe_path(legacy, self.blobs / str(owner_id))
            except (OSError, ValueError):
                logger.warning("archive_cleanup deferred_local_file")
                return
            self._cleanup_deleted_path(owner_id, path, self.blobs)

    def _cleanup_deleted_path(self, owner_id: int, path: Path, parent: Path) -> None:
        directory = parent / str(owner_id)
        if path.parent != directory:
            return
        identifier = path.name.split(".", 1)[0]
        if identifier in self._media_in_flight:
            return
        relative = path.relative_to(self.root).as_posix()
        # Older rows can share a local filename; preserve a live canonical location as well.
        if self.repository.db.execute(
            "SELECT 1 FROM archive_media WHERE local_path=? OR (owner_id=? AND id=?) LIMIT 1",
            (relative, owner_id, identifier),
        ).fetchone():
            return
        if self._unlink_orphan(path, directory):
            self.previews.forget(path)

    def _unlink_orphan(self, path: Path, parent: Path) -> bool:
        try:
            self.safe_path(path.relative_to(self.root), parent).unlink(missing_ok=True)
        except (OSError, ValueError):
            # Leave it unindexed for the same maintenance sweep, without exposing a path.
            logger.warning("archive_cleanup deferred_local_file")
            return False
        return True

    def cleanup_owner_blobs(self, owner_id: int):
        folder = self.blobs / str(owner_id)
        known = self._retained_blob_paths(owner_id)
        for path in folder.glob("*"):
            if (
                path.is_file()
                and not path.is_symlink()
                and path.relative_to(self.root).as_posix() not in known
                and path.name.split(".", 1)[0] not in self._media_in_flight
            ):
                self.safe_path(path.relative_to(self.root).as_posix(), folder).unlink()
        self._clean_prefetch_orphans(owner_id)
        self.previews.forget_missing(folder)

    def _clean_prefetch_orphans(self, owner_id: int | None = None) -> None:
        query = """SELECT a.owner_id,a.id FROM archive_media_cache p JOIN archive_media a ON a.id=p.media_id
        WHERE (? IS NULL OR a.owner_id=?)"""
        known = {(str(row["owner_id"]), row["id"]) for row in self.repository.db.execute(query, (owner_id, owner_id))}
        paths = self.prefetch_cache.glob("*/*") if owner_id is None else (self.prefetch_cache / str(owner_id)).glob("*")
        for path in paths:
            if (
                not path.is_symlink()
                and path.is_file()
                and path.name.split(".", 1)[0] not in self._media_in_flight
                and (path.parent.name, path.name) not in known
            ):
                self._unlink_orphan(path, self.prefetch_cache)

    def _maintain_prefetch_cache(self, now: float, *, reconcile: bool = False) -> None:
        rows = self.repository.db.execute(
            """SELECT a.owner_id,a.id,p.pinned,p.expires_at FROM archive_media_cache p
            JOIN archive_media a ON a.id=p.media_id WHERE p.pinned=1 OR p.expires_at<=? OR ?""",
            (now, reconcile),
        ).fetchall()
        for row in rows:
            if row["id"] in self._media_in_flight:
                continue
            try:
                if row["pinned"] and (media := self.repository.media(row["owner_id"], row["id"])):
                    self._promote_prefetched(media)
                elif row["expires_at"] <= now or (
                    reconcile and not self._media_path(row, self.prefetch_cache).is_file()
                ):
                    self._discard_prefetch(row)
            except OSError:
                logger.warning("archive_cache maintenance_failed media=%s", row["id"])
        self._clean_prefetch_orphans()

    async def bind_vault(self, owner_id: int, chat_id: int, *, reauthorize: Callable[[], object] | None = None):
        chat = await self.bot.get_chat(chat_id)
        owner_member = await self.bot.get_chat_member(chat_id, owner_id)
        bot_member = await self.bot.get_chat_member(chat_id, self.bot.id)
        if (
            chat.type != "supergroup"
            or not chat.is_forum
            or chat.username
            or owner_member.status not in {"creator", "administrator"}
            or bot_member.status != "administrator"
            or not bot_member.can_manage_topics
            or await self.bot.get_chat_member_count(chat_id) > 2
        ):
            raise ValueError(T.text("ARCHIVE_SERVICE_VAULT_REQUIREMENTS"))
        if reauthorize is not None:
            reauthorize()
        if self.repository.owner(owner_id)["vault_chat_id"] == chat_id:
            return
        with self.repository.db:
            self.repository.db.execute(
                "UPDATE archive_owners SET vault_chat_id=? WHERE owner_id=?", (chat_id, owner_id)
            )
            self.repository.db.execute("UPDATE archive_chats SET topic_id=NULL WHERE owner_id=?", (owner_id,))
            self.repository.db.execute("UPDATE archive_media SET vault_message_id=NULL WHERE owner_id=?", (owner_id,))
            for media in self.repository.db.execute(
                "SELECT id FROM archive_media WHERE owner_id=?", (owner_id,)
            ).fetchall():
                self.repository._enqueue(owner_id, "media", {"media_id": media[0]}, f"vault:{chat_id}:{media[0]}")

    async def _vault_prompt(self, task: dict | None, owner: dict, *, request_id: int = 8142):
        from aiogram.types import (
            ChatAdministratorRights,
            KeyboardButton,
            KeyboardButtonRequestChat,
            ReplyKeyboardMarkup,
        )

        rights = ChatAdministratorRights(
            is_anonymous=False,
            can_manage_chat=True,
            can_delete_messages=False,
            can_manage_video_chats=False,
            can_restrict_members=False,
            can_promote_members=False,
            can_change_info=False,
            can_invite_users=False,
            can_post_stories=False,
            can_edit_stories=False,
            can_delete_stories=False,
            can_manage_topics=True,
        )
        keyboard = ReplyKeyboardMarkup(
            keyboard=[
                [
                    KeyboardButton(
                        text=T.text("ARCHIVE_SERVICE_SELECT_VAULT"),
                        request_chat=KeyboardButtonRequestChat(
                            request_id=request_id,
                            chat_is_channel=False,
                            chat_is_forum=True,
                            bot_is_member=True,
                            user_administrator_rights=rights,
                            bot_administrator_rights=rights,
                            request_title=True,
                        ),
                    )
                ]
            ],
            resize_keyboard=True,
            one_time_keyboard=True,
        )
        if task is not None:
            with self.repository.db:
                self.repository.db.execute(
                    "INSERT OR REPLACE INTO archive_vault_requests VALUES (?,?)", (owner["owner_id"], time.time() + 300)
                )
            self.repository.task_status(task["id"], "sending")
        await self.bot.send_message(
            owner["owner_id"], T.text("ARCHIVE_SERVICE_VAULT_INSTRUCTIONS"), reply_markup=keyboard
        )

    def maintain(self):
        now = time.time()
        with self.repository.db:
            self.repository.db.execute("DELETE FROM archive_sessions WHERE expires_at<?", (now,))
            self.repository.db.execute("DELETE FROM archive_vault_requests WHERE expires_at<?", (now,))
            for owner in self.repository.db.execute(
                "SELECT owner_id,retention_days,auto_delete_disconnected FROM archive_owners"
            ).fetchall():
                if owner["retention_days"]:
                    deleted = self.repository.expire_messages(owner["owner_id"], now - owner["retention_days"] * 86400)
                    if deleted:
                        self.invalidate_export(owner["owner_id"])
                if owner["auto_delete_disconnected"]:
                    deleted = self.repository.clear_disconnected(owner["owner_id"], now - 7 * 86400)
                    if deleted:
                        self.invalidate_export(owner["owner_id"])
            self.repository.db.execute(
                """DELETE FROM archive_tasks AS t
                WHERE status IN ('done','failed','uncertain','superseded') AND updated_at<?
                AND NOT (t.status='uncertain' AND t.kind='send_media' AND EXISTS (
                    SELECT 1 FROM archive_media a WHERE a.owner_id=t.owner_id AND a.id=json_extract(t.payload,'$.media_id')
                ))""",
                (now - 7 * 86400,),
            )
        self._maintain_prefetch_cache(now)
        known = self._retained_blob_paths()
        for path in self.blobs.glob("*/*"):
            try:
                if (
                    path.is_file()
                    and not path.is_symlink()
                    and path.relative_to(self.root).as_posix() not in known
                    and path.name.split(".", 1)[0] not in self._media_in_flight
                    and path.stat().st_mtime < now - 3600
                ):
                    self._unlink_orphan(path, self.blobs)
            except OSError:
                continue
        self.previews.forget_missing()
        for parent in (self.exports, self.uploads):
            for path in parent.glob("*/*"):
                if path.is_symlink() or path.parent.is_symlink():
                    continue
                path = self.safe_path(path.relative_to(self.root), parent)
                if path.stat().st_mtime < now - 86400:
                    if path.is_dir():
                        remove_directory(path, parent)
                    elif not path.is_symlink():
                        path.unlink()
