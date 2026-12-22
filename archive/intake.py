"""Normalize Telegram Business messages before selecting an archive writer."""

from collections.abc import Callable, Iterator
from datetime import datetime
from typing import TypedDict

from aiogram.enums import ContentType
from aiogram.types import Message

from archive.content import message_payload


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


def captured_messages(
    message: Message,
    *,
    owner_id: int,
    edited: bool,
    update_id: int | None,
    author_excluded: Callable[[int | None], bool],
) -> Iterator[CapturedMessage]:
    """Convert an already authorized update and its eligible reply, without saving either."""
    connection_id = message.business_connection_id
    if not connection_id:
        return
    chat = message.chat
    title = " ".join(part for part in (chat.first_name, chat.last_name) if part) or chat.title or str(chat.id)
    for item in (message, message.reply_to_message):
        if (
            item is None
            or item.chat.id != chat.id
            or item.sender_business_bot
            or item.message_id <= 0
            or item.business_connection_id not in {None, connection_id}
        ):
            continue
        sender_id = item.from_user.id if item.from_user else None
        if author_excluded(sender_id):
            continue
        sent_at = item.date.timestamp()
        edit_date = item.edit_date
        changed_at = edit_date.timestamp() if isinstance(edit_date, datetime) else edit_date
        from_reply = item is message.reply_to_message
        if from_reply and changed_at is not None and item.content_type == ContentType.LOCATION:
            continue
        yield CapturedMessage(
            owner_id=owner_id,
            connection_id=connection_id,
            source_chat_id=chat.id,
            title=title[:250],
            username=chat.username or "",
            telegram_id=item.message_id,
            sent_at=sent_at,
            changed_at=changed_at if changed_at is not None else sent_at,
            outgoing=sender_id == owner_id,
            sender_id=sender_id,
            media_group=item.media_group_id,
            payload=message_payload(item),
            captured_from_reply=from_reply,
            edited_update=edit_date is not None if from_reply else edited,
            update_id=None if from_reply else update_id,
        )
