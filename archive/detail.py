"""Read archive records, versions and attachment metadata for one owner."""

import json
from typing import Protocol, TypedDict, cast

from archive.categories import RECORD_KINDS, RETAINED_MESSAGE, event_category
from archive.content import word_diff
from archive.message_fields import MESSAGE_COLUMNS, MessageFields
from archive.reconnect import resolve_chat_id, resolve_message_id, version_order
from core import texts as T

HISTORY_PAGE_SIZE = 50
GALLERY_PAGE_SIZE = 40

_MEDIA_COLUMNS = "a.id,a.kind,a.filename,a.mime_type,a.size,a.status,a.protected,a.ephemeral"


class AttachmentLabel(TypedDict):
    kind: str
    filename: str


class AttachmentFields(AttachmentLabel):
    id: str
    mime_type: str
    size: int
    status: str
    protected: int
    ephemeral: int


class MessageAttachment(AttachmentFields):
    vault_message_id: int | None


class MessageVersion(TypedDict):
    id: int
    changed_at: float
    body: str
    edited: bool
    has_previous: bool
    diff: list[dict[str, str]]
    attachments: list[str]


class MessageWithMedia(MessageFields):
    media: list[MessageAttachment]


class MessageDetail(MessageWithMedia):
    chat_title: str
    chat_username: str
    connection_id: str
    source_chat_id: int
    kind: str | None
    category: str | None
    unavailable_media: list[AttachmentLabel]
    versions: list[MessageVersion]


class MessagePage(TypedDict):
    items: list[MessageWithMedia]
    next_cursor: int | None


class GalleryItem(AttachmentFields):
    position: int
    created_at: float
    message_id: int
    chat_id: int
    chat_title: str


class GalleryPage(TypedDict):
    items: list[GalleryItem]
    next_cursor: int | None


class DetailReader(Protocol):
    def retained_message(self, owner_id: int, identifier: int) -> MessageDetail | None: ...

    def messages(
        self, owner_id: int, chat_id: int, *, cursor: int = 0, mode: str = "all", limit: int = HISTORY_PAGE_SIZE
    ) -> MessagePage: ...

    def gallery(
        self, owner_id: int, *, chat_id: int = 0, cursor: int = 0, limit: int = GALLERY_PAGE_SIZE
    ) -> GalleryPage: ...


class DetailQueries:
    def __init__(self, connection):
        self._db = connection

    def _is_retained(self, owner_id: int, message_id: int) -> bool:
        return (
            self._db.execute(
                f"SELECT 1 FROM archive_messages m WHERE m.owner_id=? AND m.id=? AND {RETAINED_MESSAGE}",
                (owner_id, message_id),
            ).fetchone()
            is not None
        )

    def is_retained(self, owner_id: int, identifier: int) -> bool:
        return self._is_retained(owner_id, resolve_message_id(self._db, owner_id, identifier))

    def retained_message(self, owner_id: int, identifier: int) -> MessageDetail | None:
        message_id = resolve_message_id(self._db, owner_id, identifier)
        if not self._is_retained(owner_id, message_id):
            raise LookupError("Message not retained")
        return self._detail(owner_id, message_id)

    def message(self, owner_id: int, identifier: int) -> MessageDetail | None:
        """Read a known owner's record inside Core, including unretained messages."""
        return self._detail(owner_id, resolve_message_id(self._db, owner_id, identifier))

    def _detail(self, owner_id: int, message_id: int) -> MessageDetail | None:
        stored = self._db.execute(
            f"""SELECT {MESSAGE_COLUMNS},c.title AS chat_title,c.username AS chat_username,c.connection_id,
            c.telegram_id AS source_chat_id FROM archive_messages m
            JOIN archive_chats c ON c.id=m.chat_id AND c.owner_id=m.owner_id WHERE m.owner_id=? AND m.id=?""",
            (owner_id, message_id),
        ).fetchone()
        if stored is None:
            return None
        message = cast(MessageDetail, dict(stored))
        event = self._db.execute(
            f"""SELECT kind FROM archive_events WHERE owner_id=? AND message_id=? AND kind IN {RECORD_KINDS}
            ORDER BY CASE kind WHEN 'deleted' THEN 0 WHEN 'unknown_deleted' THEN 0 WHEN 'edited' THEN 1 ELSE 2 END,
            occurred_at DESC,id DESC LIMIT 1""",
            (owner_id, message_id),
        ).fetchone()
        kind = event[0] if event else None
        message["kind"] = kind
        message["category"] = event_category(kind) if kind else None
        message["media"] = self.media_for_message(owner_id, message_id)
        message["unavailable_media"] = [
            cast(AttachmentLabel, dict(item))
            for item in self._db.execute(
                f"""SELECT a.kind,a.filename FROM archive_media a JOIN archive_messages m
                ON m.id=a.message_id AND m.owner_id=a.owner_id
                WHERE a.owner_id=? AND a.message_id=? AND a.status='staged' AND {RETAINED_MESSAGE}
                ORDER BY a.created_at,a.id""",
                (owner_id, message_id),
            )
        ]
        message["versions"] = self._versions(owner_id, message_id)
        return message

    def _versions(self, owner_id: int, message_id: int) -> list[MessageVersion]:
        rows = self._db.execute(
            f"""SELECT v.id,v.changed_at,v.body,v.payload,e.kind AS event_kind FROM archive_versions v
            LEFT JOIN archive_events e ON e.version_id=v.id AND e.owner_id=v.owner_id AND e.message_id=v.message_id
              AND e.kind IN ('new','edited')
            WHERE v.owner_id=? AND v.message_id=? ORDER BY {version_order("v")}""",
            (owner_id, message_id),
        ).fetchall()
        versions = []
        before = None
        for version in rows:
            versions.append(
                MessageVersion(
                    id=version["id"],
                    changed_at=version["changed_at"],
                    body=version["body"],
                    edited=version["event_kind"] == "edited",
                    has_previous=before is not None,
                    diff=word_diff(before or "", version["body"]),
                    attachments=[item["filename"] for item in json.loads(version["payload"])["media"]],
                )
            )
            before = version["body"]
        return versions

    def media_for_message(self, owner_id: int, message_id: int) -> list[MessageAttachment]:
        return [
            cast(MessageAttachment, dict(row))
            for row in self._db.execute(
                f"""SELECT {_MEDIA_COLUMNS},a.vault_message_id FROM archive_media a
                JOIN archive_messages m ON m.id=a.message_id AND m.owner_id=a.owner_id
                WHERE a.owner_id=? AND a.message_id=? AND a.status!='staged' AND {RETAINED_MESSAGE}
                ORDER BY a.created_at,a.id""",
                (owner_id, message_id),
            )
        ]

    def messages(
        self, owner_id: int, chat_id: int, *, cursor: int = 0, mode: str = "all", limit: int = HISTORY_PAGE_SIZE
    ) -> MessagePage:
        chat_id = resolve_chat_id(self._db, owner_id, chat_id)
        if (
            self._db.execute("SELECT 1 FROM archive_chats WHERE owner_id=? AND id=?", (owner_id, chat_id)).fetchone()
            is None
        ):
            raise LookupError("Chat not found")
        conditions = {
            "all": "1",
            "deleted": "m.deleted_at IS NOT NULL",
            "edited": "m.edited_at IS NOT NULL",
            "favorites": "m.favorite=1",
        }
        if mode not in conditions:
            raise ValueError(T.ARCHIVE_REPOSITORY_UNKNOWN_MESSAGE_FILTER)
        rows = self._db.execute(
            f"""SELECT {MESSAGE_COLUMNS} FROM archive_messages m
            WHERE m.owner_id=? AND m.chat_id=? AND {conditions[mode]} AND {RETAINED_MESSAGE} AND (?=0 OR m.id<?)
            ORDER BY m.id DESC LIMIT ?""",
            (owner_id, chat_id, cursor, cursor, limit + 1),
        ).fetchall()
        items = [cast(MessageWithMedia, dict(row)) for row in rows[:limit]]
        for item in items:
            item["media"] = self.media_for_message(owner_id, item["id"])
        return {"items": items, "next_cursor": items[-1]["id"] if len(rows) > limit else None}

    def gallery(
        self, owner_id: int, *, chat_id: int = 0, cursor: int = 0, limit: int = GALLERY_PAGE_SIZE
    ) -> GalleryPage:
        chat_id = resolve_chat_id(self._db, owner_id, chat_id)
        # Album items can have the same timestamp; keep the row position as the cursor.
        rows = self._db.execute(
            f"""SELECT a.rowid AS position,{_MEDIA_COLUMNS},a.created_at,a.message_id,m.chat_id,c.title AS chat_title
            FROM archive_media a JOIN archive_messages m ON m.id=a.message_id AND m.owner_id=a.owner_id
            JOIN archive_chats c ON c.id=m.chat_id AND c.owner_id=m.owner_id
            WHERE a.owner_id=? AND a.status!='staged' AND {RETAINED_MESSAGE} AND (?=0 OR m.chat_id=?)
              AND (?=0 OR a.rowid<?) ORDER BY a.rowid DESC LIMIT ?""",
            (owner_id, chat_id, chat_id, cursor, cursor, limit + 1),
        ).fetchall()
        items = [cast(GalleryItem, dict(row)) for row in rows[:limit]]
        return {"items": items, "next_cursor": items[-1]["position"] if len(rows) > limit else None}
