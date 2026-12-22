"""Owner-scoped timeline and search queries over the existing archive tables."""

import json
import re
from dataclasses import dataclass
from typing import NotRequired, Protocol, TypedDict, cast

from archive.categories import FEED_CATEGORIES, FEED_KINDS, RECORD_KINDS, RETAINED_MESSAGE, event_category
from archive.reconnect import resolve_chat_id, version_order
from core import texts as T

PAGE_SIZE = 50


@dataclass(frozen=True, slots=True)
class TimelineQuery:
    chat_id: int = 0
    cursor: int = 0
    before: float | None = None
    kind: str = "all"
    period: tuple[float, float] | None = None
    text: str = ""
    compact: bool = False
    include_counts: bool = True
    limit: int = PAGE_SIZE


@dataclass(frozen=True, slots=True)
class SearchQuery:
    text: str
    chat_id: int = 0
    cursor: int = 0
    mode: str = "all"
    events_only: bool = True
    limit: int = PAGE_SIZE


class EventId(TypedDict):
    id: int


class TimelineItem(EventId):
    owner_id: int
    chat_id: int
    message_id: int | None
    version_id: int | None
    kind: str
    occurred_at: float
    payload: dict[str, object]
    dedupe: str
    chat_title: str
    username: str
    body: str | None
    favorite: int | None
    outgoing: int | None
    media_kinds: list[str]
    category: str
    match_text: NotRequired[str]
    match_filenames: NotRequired[str | None]


class TimelinePage(TypedDict):
    items: list[TimelineItem]
    next_cursor: int | None
    next_before: float | None
    counts: dict[str, int]


class CompactTimelinePage(TypedDict):
    items: list[EventId]


class SearchHit(TypedDict):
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
    chat_title: str
    username: str
    match_text: str
    match_filenames: str | None


class SearchPage(TypedDict):
    items: list[SearchHit]
    next_cursor: int | None


class TimelineReader(Protocol):
    def events(self, owner_id: int, query: TimelineQuery) -> TimelinePage | CompactTimelinePage: ...
    def search(self, owner_id: int, query: SearchQuery) -> SearchPage: ...


def _prefix_match(text: str) -> str:
    """Only words from bounded user input become FTS prefix terms."""
    words = re.findall(r"\w+", text[:200], re.UNICODE)[:12]
    return " AND ".join('"' + word + '"*' for word in words)


class TimelineQueries:
    def __init__(self, connection):
        self._db = connection

    def events(self, owner_id: int, query: TimelineQuery) -> TimelinePage | CompactTimelinePage:
        chat_id = resolve_chat_id(self._db, owner_id, query.chat_id)
        where = "e.owner_id=? AND (?=0 OR e.chat_id=?)"
        values: list[int | float | str] = [owner_id, chat_id, chat_id]
        if query.period:
            where += " AND e.occurred_at>=? AND e.occurred_at<?"
            values.extend(query.period)
        scope, scope_values = where, tuple(values)

        cursor, before = query.cursor, query.before
        if cursor and before is None:
            anchor = self._db.execute(
                "SELECT occurred_at FROM archive_events WHERE owner_id=? AND id=? AND (?=0 OR chat_id=?)",
                (owner_id, cursor, chat_id, chat_id),
            ).fetchone()
            if anchor:
                before = anchor["occurred_at"]
        if cursor and before is not None:
            where += " AND (e.occurred_at,e.id)<(?,?)"
            values.extend((before, cursor))
        elif cursor:
            where += " AND e.id<?"
            values.append(cursor)

        if query.kind == "favorites":
            where += f" AND m.favorite=1 AND e.kind IN {RECORD_KINDS}"
        elif query.kind == "all":
            where += f" AND e.kind IN {FEED_KINDS}"
        else:
            kinds = FEED_CATEGORIES.get(event_category(query.kind))
            if not kinds:
                raise ValueError(T.ARCHIVE_REPOSITORY_UNKNOWN_EVENT_FILTER)
            where += " AND e.kind IN (" + ",".join("?" for _ in kinds) + ")"
            values.extend(kinds)

        order = f"WHERE {where} ORDER BY e.occurred_at DESC,e.id DESC LIMIT ?"
        match_cte, match_join, match_columns = "", "", ""
        match_params: tuple[str | int, ...] = ()
        if query.text:
            match = _prefix_match(query.text)
            if not match:
                return {"items": [], "counts": {}, "next_cursor": None, "next_before": None}
            match_cte = f"""WITH matches AS (
                SELECT s.message_id,v.body AS match_text,v.payload,
                row_number() OVER (PARTITION BY s.message_id ORDER BY {version_order("v", descending=True)}) AS position
                FROM archive_search s JOIN archive_versions v ON v.id=s.rowid AND v.owner_id=s.owner_id AND v.message_id=s.message_id
                WHERE archive_search MATCH ? AND s.owner_id=?
            )"""
            match_params = (match, owner_id)
            match_join = "JOIN matches x ON x.message_id=e.message_id AND x.position=1"
            match_columns = """, x.match_text,
                (SELECT group_concat(json_extract(a.value,'$.filename'),', ')
                FROM json_each(x.payload,'$.media') a) AS match_filenames"""

        if query.compact:
            message_join = (
                "LEFT JOIN archive_messages m ON m.id=e.message_id AND m.owner_id=e.owner_id"
                if query.kind == "favorites"
                else ""
            )
            return {
                "items": [
                    {"id": row["id"]}
                    for row in self._db.execute(
                        f"{match_cte} SELECT e.id FROM archive_events e {match_join} {message_join} {order}",
                        (*match_params, *values, query.limit),
                    )
                ]
            }

        rows = self._db.execute(
            f"""{match_cte} SELECT e.id,e.owner_id,e.chat_id,e.message_id,e.version_id,e.kind,e.occurred_at,e.payload,e.dedupe,
            c.title AS chat_title,c.username,coalesce(v.body,m.body) AS body,m.favorite,m.outgoing,
            (SELECT json_group_array(DISTINCT a.kind) FROM archive_media a
              WHERE a.message_id=e.message_id AND a.owner_id=e.owner_id) AS media_kinds
            {match_columns}
            FROM archive_events e JOIN archive_chats c ON c.id=e.chat_id AND c.owner_id=e.owner_id
            {match_join}
            LEFT JOIN archive_messages m ON m.id=e.message_id AND m.owner_id=e.owner_id
            LEFT JOIN archive_versions v ON v.id=e.version_id AND v.owner_id=e.owner_id AND v.message_id=e.message_id {order}""",
            (*match_params, *values, query.limit + 1),
        ).fetchall()
        items = [
            cast(
                TimelineItem,
                dict(row)
                | {
                    "payload": json.loads(row["payload"]),
                    "category": event_category(row["kind"]),
                    "media_kinds": json.loads(row["media_kinds"]),
                },
            )
            for row in rows[: query.limit]
        ]
        counts = {}
        if query.include_counts and not query.text:
            counts["deleted"] = 0
            for row in self._db.execute(
                f"SELECT e.kind,count(*) AS total FROM archive_events e WHERE {scope} AND e.kind IN {FEED_KINDS} GROUP BY e.kind",
                scope_values,
            ):
                category = event_category(row["kind"])
                counts[category] = counts.get(category, 0) + row["total"]
        tail = items[-1] if len(rows) > query.limit else None
        return {
            "items": items,
            "next_cursor": tail["id"] if tail else None,
            "next_before": tail["occurred_at"] if tail else None,
            "counts": counts,
        }

    def search(self, owner_id: int, query: SearchQuery) -> SearchPage:
        chat_id = resolve_chat_id(self._db, owner_id, query.chat_id)
        match = _prefix_match(query.text)
        if not match:
            return {"items": [], "next_cursor": None}
        conditions = {
            "all": "1",
            "deleted": "m.deleted_at IS NOT NULL",
            "edited": "m.edited_at IS NOT NULL",
            "favorites": "m.favorite=1",
        }
        category = event_category(query.mode)
        kinds = ()
        if category in conditions:
            where = conditions[category]
        elif kinds := FEED_CATEGORIES.get(category):
            where = f"EXISTS(SELECT 1 FROM archive_events e WHERE e.message_id=m.id AND e.kind IN ({','.join('?' for _ in kinds)}))"
        else:
            raise ValueError(T.ARCHIVE_REPOSITORY_UNKNOWN_MESSAGE_FILTER)
        if query.events_only:
            where += f" AND {RETAINED_MESSAGE}"
        rows = self._db.execute(
            f"""SELECT m.id,m.owner_id,m.chat_id,m.telegram_id,m.sent_at,m.edited_at,m.deleted_at,m.outgoing,
            m.sender_id,m.body,m.media_group_id,m.reply_to,m.favorite,m.current_hash,
            c.title AS chat_title,c.username,v.body AS match_text,
              (SELECT group_concat(json_extract(a.value,'$.filename'),', ')
               FROM json_each(v.payload,'$.media') a) AS match_filenames FROM archive_messages m
            JOIN archive_chats c ON c.id=m.chat_id AND c.owner_id=m.owner_id JOIN archive_versions v ON v.id=(
              SELECT s.rowid FROM archive_search s JOIN archive_versions matched ON matched.id=s.rowid
              AND matched.owner_id=s.owner_id AND matched.message_id=s.message_id
              WHERE archive_search MATCH ? AND s.owner_id=? AND s.message_id=m.id
              ORDER BY {version_order("matched", descending=True)} LIMIT 1)
            WHERE m.owner_id=? AND (?=0 OR m.chat_id=?) AND (?=0 OR m.id<?) AND ({where})
            ORDER BY m.id DESC LIMIT ?""",
            (match, owner_id, owner_id, chat_id, chat_id, query.cursor, query.cursor, *kinds, query.limit + 1),
        ).fetchall()
        items = [cast(SearchHit, dict(row)) for row in rows[: query.limit]]
        return {"items": items, "next_cursor": items[-1]["id"] if len(rows) > query.limit else None}
