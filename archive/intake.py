"""Normalize Telegram Business messages before selecting an archive writer."""

import math
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import NotRequired, TypedDict

from aiogram.enums import ContentType
from aiogram.types import Message

from archive.content import message_payload

VAULT_MEDIA_TYPES = frozenset(
    {
        ContentType.PHOTO,
        ContentType.ANIMATION,
        ContentType.STICKER,
        ContentType.LIVE_PHOTO,
        ContentType.VIDEO,
        ContentType.VIDEO_NOTE,
        ContentType.AUDIO,
        ContentType.VOICE,
        ContentType.DOCUMENT,
    }
)


class CapturedMessage(TypedDict):
    owner_id: int
    connection_id: str
    source_chat_id: int
    title: str
    username: str
    telegram_id: int
    sent_at: float
    changed_at: float
    outgoing: bool
    sender_id: int | None
    media_group: str | None
    payload: dict
    captured_from_reply: bool
    edited_update: bool
    update_id: int | None
    deleted_update: NotRequired[bool]
    original_missing: NotRequired[bool]
    _thumbnail_source: NotRequired[dict]
    _reply_observed_update_id: NotRequired[int]


@dataclass(frozen=True, slots=True, repr=False)
class CapturedDeletion:
    owner_id: int
    connection_id: str
    source_chat_id: int
    telegram_id: int
    title: str
    username: str
    update_id: int


class ArchiveWriteMode(Enum):
    LEGACY = "legacy"
    VAULT = "vault"


class VaultCaptureResult(Enum):
    STORED = "stored"
    PENDING = "attachment_pending"
    METADATA_ONLY = "attachment_unavailable"
    REPEATED = "repeated"
    UNCHANGED = "unchanged"
    UNRESOLVED = "unresolved"
    QUOTA = "quota"
    EXCLUDED = "excluded"
    UNSUPPORTED = "unsupported"
    DENIED = "denied"
    TIMEOUT = "timeout"
    FAILED = "failed"


class ArchiveCaptureInterrupted(RuntimeError):
    """Retry this unacknowledged Business update; no payload belongs in logs."""


class VaultCaptureDenied(RuntimeError):
    """The selected vault write must not go ahead."""


VaultCapture = Callable[[CapturedMessage, Callable[[], None]], Awaitable[VaultCaptureResult]]
VaultDeletion = Callable[[CapturedDeletion, Callable[[int | None], None]], Awaitable[VaultCaptureResult]]


@dataclass(frozen=True, slots=True)
class ArchiveIngressRouting:
    """Trusted application wiring, not a setting clients can submit."""

    mode_for: Callable[[int], ArchiveWriteMode | None]
    write_vault: VaultCapture | None = None
    text_timeout_seconds: float = 5.0
    write_vault_media: VaultCapture | None = None
    media_timeout_seconds: float = 30.0
    delete_vault: VaultDeletion | None = None
    invalidate_vault_author: Callable[[int], None] | None = None
    invalidate_vault_connection: Callable[[int], None] | None = None
    private_by_default: bool = False
    request_vault_author_erasure: Callable[[int], None] | None = None

    def __post_init__(self) -> None:
        if any(
            not math.isfinite(value) or value <= 0 for value in (self.text_timeout_seconds, self.media_timeout_seconds)
        ):
            raise ValueError("Invalid private capture deadline")


@dataclass(frozen=True, slots=True)
class ArchiveIngressRoute:
    owner_id: int
    mode: ArchiveWriteMode | None


def private_source_is_ordinary(message: Message, *, account_media: bool = False) -> bool:
    """Reject restricted or unverified provenance before any Vault file access."""
    from core.messages import MEDIA_FIELDS, is_disappearing

    if any(
        getattr(message, field, None)
        for field in (
            "forward_origin",
            "forward_from",
            "forward_from_chat",
            "forward_sender_name",
            "forward_date",
            "forward_signature",
            "is_automatic_forward",
            "external_reply",
            "reply_to_story",
            "story",
            "sender_chat",
        )
    ) or (not account_media and is_disappearing(message)):
        return False
    if account_media:
        return not message.paid_media
    values = [message]
    for field in MEDIA_FIELDS:
        attachment = getattr(message, field, None)
        values.extend(attachment if isinstance(attachment, list) else [attachment])
    return not any(
        getattr(item, field, None)
        for item in values
        if item is not None
        for field in (
            "has_protected_content",
            "is_disappearing",
            "ephemeral_message_id",
            "is_view_once",
            "ttl_seconds",
            "paid_media",
        )
    )


def eligible_vault_reply(message: Message, owner_id: int) -> Message | None:
    """Use only the original Telegram included in this authorized private conversation."""
    reply = message.reply_to_message
    if (
        reply is None
        or message.chat.type != "private"
        or message.chat.id <= 0
        or reply.chat.id != message.chat.id
        or reply.chat.type != "private"
        or reply.business_connection_id not in {None, message.business_connection_id}
        or reply.message_id <= 0
        or reply.message_id == message.message_id
        or reply.date > message.date
    ):
        return None
    for item in (message, reply):
        if (
            item.from_user is None
            or item.from_user.id not in {owner_id, message.chat.id}
            or item.from_user.is_bot
            or item.sender_business_bot
            or item.message_thread_id != message.message_thread_id
            or item.via_bot
            or item.receiver_user
            or item.paid_star_count
            or not private_source_is_ordinary(item)
        ):
            return None
    return reply


def captured_message(
    message: Message,
    source: Message,
    *,
    owner_id: int,
    edited: bool,
    update_id: int | None,
    author_excluded: Callable[[int | None], bool],
) -> CapturedMessage | None:
    """Convert one already authorized source without writing it."""
    connection_id = message.business_connection_id
    chat = message.chat
    if (
        not connection_id
        or source.chat.id != chat.id
        or source.sender_business_bot
        or source.message_id <= 0
        or source.business_connection_id not in {None, connection_id}
    ):
        return None
    sender_id = source.from_user.id if source.from_user else None
    if author_excluded(sender_id):
        return None
    sent_at = source.date.timestamp()
    edit_date = source.edit_date
    changed_at = edit_date.timestamp() if isinstance(edit_date, datetime) else edit_date
    from_reply = source is not message
    if from_reply and changed_at is not None and source.content_type == ContentType.LOCATION:
        return None
    title = " ".join(part for part in (chat.first_name, chat.last_name) if part) or chat.title or str(chat.id)
    return CapturedMessage(
        owner_id=owner_id,
        connection_id=connection_id,
        source_chat_id=chat.id,
        title=title[:250],
        username=chat.username or "",
        telegram_id=source.message_id,
        sent_at=sent_at,
        changed_at=changed_at if changed_at is not None else sent_at,
        outgoing=sender_id == owner_id,
        sender_id=sender_id,
        media_group=source.media_group_id,
        payload=message_payload(source),
        captured_from_reply=from_reply,
        edited_update=edit_date is not None if from_reply else edited,
        update_id=None if from_reply else update_id,
    )


def captured_messages(
    message: Message,
    *,
    owner_id: int,
    edited: bool,
    update_id: int | None,
    author_excluded: Callable[[int | None], bool],
) -> Iterator[CapturedMessage]:
    """Convert an already authorized update and its eligible reply, without saving either."""
    for source in (message, message.reply_to_message):
        if source is None:
            continue
        item = captured_message(
            message, source, owner_id=owner_id, edited=edited, update_id=update_id, author_excluded=author_excluded
        )
        if item is not None:
            yield item
