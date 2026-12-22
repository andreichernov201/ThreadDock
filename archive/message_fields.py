"""Message fields shared by the archive search, history and detail reads."""

from typing import TypedDict


class MessageFields(TypedDict):
    id: int
    owner_id: int
    chat_id: int
    telegram_id: int
    sent_at: float
    edited_at: float | None
    deleted_at: float | None
    outgoing: int
    sender_id: int | None
    body: str
    media_group_id: str | None
    reply_to: int | None
    favorite: int
    current_hash: str


MESSAGE_COLUMNS = """m.id,m.owner_id,m.chat_id,m.telegram_id,m.sent_at,m.edited_at,m.deleted_at,m.outgoing,
    m.sender_id,m.body,m.media_group_id,m.reply_to,m.favorite,m.current_hash"""
