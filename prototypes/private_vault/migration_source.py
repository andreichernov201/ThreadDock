"""Read a bounded owner projection from the existing synthetic SQLCipher archive."""

import hashlib
import json
from dataclasses import dataclass
from enum import StrEnum
from math import floor, isfinite

from archive.blobs import BlobRef
from archive.categories import RETAINED_MESSAGE
from archive.intake import CapturedMessage
from archive.private_vault import MAX_RECORD_BYTES
from archive.reconnect import version_order

SOURCE_MARKER = "private_vault_migration_fixture"
SOURCE_FORMAT = "threaddock.private-vault.legacy-metadata.v1"
HISTORICAL_FORMAT = "threaddock.private-vault.historical-event.v1"
_DAY = 86400
_MAX_RELATED = 128


class RefusalCode(StrEnum):
    SOURCE = "legacy_source"
    FLAGS = "legacy_flags"
    TEMPORARY = "legacy_temporary_kind"
    SEQUENCE = "legacy_sequence"
    VIEW = "legacy_timeline"
    ATTACHMENT = "legacy_attachment"
    BUSY = "legacy_tasks"
    EMPTY = "legacy_no_history"
    INTEGRITY = "legacy_integrity"
    POLICY = "legacy_policy"
    RECORD_LIMIT = "legacy_record_limit"
    RELATIONSHIP = "legacy_relationship"
    RETENTION = "legacy_retention"
    SHAPE = "legacy_record_shape"
    STORAGE = "legacy_storage_limit"


class MigrationRefused(ValueError):
    """The selected copy cannot be represented without losing or reviving data."""

    def __init__(self, message: str, *, code: RefusalCode = RefusalCode.SOURCE):
        super().__init__(message)
        self.code = code


def _legacy_payload(payload: dict, sequence: int | None) -> None:
    # merge_versions assigns -N..-1 before later inserts (NULL falls back to id).
    # Preserve this signed key verbatim. SQL version_order defines the client rank.
    if sequence is not None and (type(sequence) is not int or not -(2**53) < sequence < 2**53):
        raise MigrationRefused("Invalid legacy version order", code=RefusalCode.SEQUENCE)
    if any(type(payload.get(key)) is not bool for key in ("protected", "ephemeral")):
        raise MigrationRefused("Invalid legacy disposition", code=RefusalCode.FLAGS)
    if not payload["ephemeral"]:
        payload.setdefault("temporary_kind", None)
    if (
        "temporary_kind" not in payload
        or payload["temporary_kind"] not in (None, "view_once", "disappearing")
        or payload["ephemeral"] != (payload["temporary_kind"] is not None)
    ):
        raise MigrationRefused("Invalid legacy temporary kind", code=RefusalCode.TEMPORARY)


@dataclass(frozen=True, slots=True)
class ScopeCounts:
    messages: int = 0
    versions: int = 0
    events: int = 0
    media_metadata: int = 0


@dataclass(frozen=True, slots=True)
class ScopeInventory:
    retained: ScopeCounts
    excluded_unretained: ScopeCounts


@dataclass(frozen=True, slots=True, repr=False)
class LegacySavedMedia:
    source: BlobRef
    filename: str
    mime_type: str
    protected: bool
    ephemeral: bool


@dataclass(frozen=True, slots=True, repr=False)
class LegacyVersion:
    source_id: int
    expires_at: int | None
    capture: CapturedMessage
    saved_media: tuple[LegacySavedMedia, ...] = ()


@dataclass(frozen=True, slots=True, repr=False)
class HistoricalEvent:
    """An event from Core, not a received Telegram message or an inferred author."""

    source_id: int
    expires_at: int | None
    policy_subject: int
    capture: dict


_OWNED_TABLES = ("archive_messages", "archive_versions", "archive_events", "archive_media")
_STANDALONE_ONLY = (
    ("legacy chat aliases", "SELECT 1 FROM archive_chat_aliases WHERE owner_id=?"),
    ("legacy message aliases", "SELECT 1 FROM archive_message_aliases WHERE owner_id=?"),
    ("statistics-only history", "SELECT 1 FROM archive_stat_messages WHERE owner_id=?"),
    ("statistics-only events", "SELECT 1 FROM archive_stat_events WHERE owner_id=?"),
)

_SHARED_ONLY = (
    (
        "cross-owner chat aliases",
        """SELECT 1 FROM archive_chat_aliases a JOIN archive_chats c ON c.id=a.chat_id
           WHERE (a.owner_id=?1 OR c.owner_id=?1) AND a.owner_id!=c.owner_id""",
    ),
    (
        "cross-owner message aliases",
        """SELECT 1 FROM archive_message_aliases a JOIN archive_messages m ON m.id=a.message_id
           WHERE (a.owner_id=?1 OR m.owner_id=?1) AND a.owner_id!=m.owner_id""",
    ),
)

_UNSUPPORTED = (
    (
        "missing archived version or author",
        f"""SELECT 1 FROM archive_messages m WHERE m.owner_id=? AND {RETAINED_MESSAGE} AND
      (m.sender_id IS NULL OR NOT EXISTS (SELECT 1 FROM archive_versions v WHERE v.message_id=m.id AND v.owner_id=m.owner_id))""",
    ),
    (
        "excluded chat or author",
        """SELECT 1 FROM archive_messages m JOIN archive_chats c ON c.id=m.chat_id
      WHERE m.owner_id=? AND (c.excluded!=0 OR EXISTS
      (SELECT 1 FROM archive_author_optouts o WHERE o.sender_id=m.sender_id))""",
    ),
    ("existing Telegram attachment copies", "SELECT 1 FROM archive_vault_copies WHERE owner_id=?"),
    (
        "unsettled legacy tasks",
        """SELECT 1 FROM archive_tasks WHERE owner_id=? AND
      status NOT IN ('done','failed','superseded')""",
    ),
    ("chat events without a message", "SELECT 1 FROM archive_events WHERE owner_id=? AND message_id IS NULL"),
    (
        "unmatched archive relationships",
        """SELECT 1 FROM archive_messages m JOIN archive_chats c ON c.id=m.chat_id
       LEFT JOIN archive_versions v ON v.message_id=m.id
       WHERE (m.owner_id=?1 OR v.owner_id=?1) AND (c.owner_id!=m.owner_id OR v.owner_id!=m.owner_id)""",
    ),
    (
        "unmatched archived event relationships",
        """SELECT 1 FROM archive_events e JOIN archive_messages m ON m.id=e.message_id
       LEFT JOIN archive_versions v ON v.id=e.version_id WHERE (e.owner_id=?1 OR m.owner_id=?1) AND
       (m.owner_id!=e.owner_id OR m.chat_id!=e.chat_id OR (v.id IS NOT NULL AND (v.owner_id!=e.owner_id OR v.message_id!=m.id)))""",
    ),
    (
        "unmatched attachment relationships",
        """SELECT 1 FROM archive_media a JOIN archive_messages m ON m.id=a.message_id
           WHERE (a.owner_id=?1 OR m.owner_id=?1) AND a.owner_id!=m.owner_id""",
    ),
)


def _json_object(raw: str) -> dict:
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_RECORD_BYTES:
        raise MigrationRefused("An archived payload is outside the rehearsal size limit", code=RefusalCode.SHAPE)

    def unique_object(pairs):
        value = dict(pairs)
        if len(pairs) != len(value):
            raise MigrationRefused("Duplicate archived payload field", code=RefusalCode.SHAPE)
        return value

    def reject_constant(_):
        raise MigrationRefused("Non-finite archived payload value", code=RefusalCode.SHAPE)

    try:
        value = json.loads(raw, object_pairs_hook=unique_object, parse_constant=reject_constant)
    except (json.JSONDecodeError, RecursionError):
        raise MigrationRefused("Invalid archived payload", code=RefusalCode.SHAPE) from None
    if not isinstance(value, dict):
        raise MigrationRefused("An archived payload does not match the record format", code=RefusalCode.SHAPE)
    return value


def _flag(value: int) -> bool:
    if type(value) not in (int, bool) or value not in (0, 1):
        raise MigrationRefused("An archived flag has an unknown representation", code=RefusalCode.FLAGS)
    return bool(value)


def _deadline(message, source_days: int, approved_seconds: int | None, now: int) -> int | None:
    sent_at = message["sent_at"]
    if type(sent_at) not in (float, int) or not isfinite(sent_at) or not 0 < sent_at <= now:
        raise MigrationRefused("An archived message has an invalid source timestamp", code=RefusalCode.SHAPE)
    original = floor(sent_at)
    deadlines = []
    if source_days and not _flag(message["favorite"]):
        deadlines.append(original + source_days * _DAY)
    if approved_seconds is not None:
        deadlines.append(original + approved_seconds)
    if deadlines and min(deadlines) <= now:
        raise MigrationRefused("The source contains history past its allowed retention", code=RefusalCode.RETENTION)
    return min(deadlines) if deadlines else None


def _identifier(value) -> bool:
    return type(value) is int and 0 < value < 2**52


def _text(value, maximum, minimum=0):
    return isinstance(value, str) and minimum <= len(value.encode("utf-16-le")) // 2 <= maximum


def _profile_fields(value):
    return (
        isinstance(value, dict) and set(value) == {"title", "username"} and all(_text(value[key], 500) for key in value)
    )


class LegacyArchive:
    def __init__(
        self,
        source,
        *,
        saved_bytes: bool = False,
        shared_owner_state: bool = False,
        historical_events: bool = False,
        allow_metadata_only: bool = False,
    ):
        self._source = source
        self._saved_bytes = saved_bytes
        self._shared_owner_state = shared_owner_state
        if historical_events and not shared_owner_state:
            raise MigrationRefused("Historical event transfer requires the shared owner state")
        if allow_metadata_only and not (saved_bytes and shared_owner_state):
            raise ValueError("Metadata-only attachments require in-place archive transfer")
        self._historical_events = historical_events
        self._allow_metadata_only = allow_metadata_only

    @classmethod
    def in_place(cls, source, *, historical_events: bool):
        return cls(
            source,
            saved_bytes=True,
            shared_owner_state=True,
            historical_events=historical_events,
            allow_metadata_only=True,
        )

    def verify_copy(self) -> None:
        marker = self._source.execute("SELECT value FROM state WHERE key=?", (SOURCE_MARKER,)).fetchone()
        if (
            self._source.execute("PRAGMA query_only").fetchone()[0] != 1
            or self._source.execute("PRAGMA user_version").fetchone()[0] != 2
            or marker is None
            or marker[0] != SOURCE_FORMAT
        ):
            raise MigrationRefused("A stopped, read-only synthetic ThreadDock v2 copy is required")
        if self._source.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
            raise MigrationRefused("The synthetic source failed its integrity check")
        if self._source.execute("PRAGMA foreign_key_check").fetchone():
            raise MigrationRefused("The synthetic source has invalid relationships")

    def inventory(self, owner_id: int) -> ScopeInventory:
        has_removals = self._source.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='archive_media_removals'"
        ).fetchone()
        if (
            has_removals
            and self._source.execute(
                "SELECT 1 FROM archive_media_removals WHERE owner_id=? LIMIT 1", (owner_id,)
            ).fetchone()
        ):
            raise MigrationRefused(
                "The selected owner has attachment erasures that this Vault cannot preserve", code=RefusalCode.POLICY
            )
        # In-place imports keep numeric summaries and identity tables in Core.
        # Standalone rehearsal bundles must still reject unsupported side tables.
        additional = _SHARED_ONLY if self._shared_owner_state else _STANDALONE_ONLY
        for reason, query in _UNSUPPORTED + additional:
            if self._historical_events:
                if reason == "missing archived version or author":
                    query += """ AND NOT EXISTS (SELECT 1 FROM archive_events e
                        WHERE e.owner_id=m.owner_id AND e.message_id=m.id AND e.kind='unknown_deleted')"""
                elif reason == "chat events without a message":
                    query += " AND kind!='profile'"
            if self._source.execute(query + " LIMIT 1", (owner_id,)).fetchone() is not None:
                code = {
                    "excluded chat or author": RefusalCode.POLICY,
                    "existing Telegram attachment copies": RefusalCode.ATTACHMENT,
                    "unsettled legacy tasks": RefusalCode.BUSY,
                }.get(reason, RefusalCode.RELATIONSHIP)
                raise MigrationRefused(f"The selected owner has unsupported {reason}", code=code)
        if self._saved_bytes:
            saved = "(a.local_path IS NOT NULL AND a.status='ready' AND a.size>0)"
            metadata = "(a.local_path IS NULL AND a.status IN ('staged','remote','protected') AND a.size>=0)"
            supported = f"({saved} OR {metadata})" if self._allow_metadata_only else saved
            condition = f"NOT {supported} OR a.vault_message_id IS NOT NULL"
        else:
            condition = (
                "a.local_path IS NOT NULL OR a.vault_message_id IS NOT NULL OR a.status NOT IN ('remote','protected')"
            )
        if self._source.execute(
            f"""SELECT 1 FROM archive_media a JOIN archive_messages m ON (m.id,m.owner_id)=(a.message_id,a.owner_id)
                WHERE a.owner_id=? AND {RETAINED_MESSAGE} AND ({condition}
                OR EXISTS (SELECT 1 FROM archive_media_cache x WHERE x.media_id=a.id)) LIMIT 1""",
            (owner_id,),
        ).fetchone():
            action = (
                "without verified local saved bytes"
                if self._saved_bytes
                else "with unsupported attachment copies or pending attachment transfer"
            )
            raise MigrationRefused(f"The selected owner has retained media {action}", code=RefusalCode.ATTACHMENT)
        historical = self.historical_inventory(owner_id) if self._historical_events else ScopeCounts()
        totals, retained = [], []
        for table in _OWNED_TABLES:
            totals.append(
                self._source.execute(f"SELECT count(*) FROM {table} WHERE owner_id=?", (owner_id,)).fetchone()[0]
            )
            if self._historical_events:
                if table == "archive_messages":
                    totals[-1] -= historical.messages
                elif table == "archive_events":
                    totals[-1] -= historical.events
            if table == "archive_messages":
                owner_rows = "FROM archive_messages m WHERE m.owner_id=?"
            else:
                owner_rows = f"FROM {table} r JOIN archive_messages m ON (m.id,m.owner_id)=(r.message_id,r.owner_id) WHERE r.owner_id=?"
            if self._historical_events:
                owner_rows += """ AND NOT EXISTS (SELECT 1 FROM archive_events e
                    WHERE e.owner_id=m.owner_id AND e.message_id=m.id AND e.kind='unknown_deleted')"""
            retained.append(
                self._source.execute(f"SELECT count(*) {owner_rows} AND {RETAINED_MESSAGE}", (owner_id,)).fetchone()[0]
            )
        return ScopeInventory(
            ScopeCounts(*retained), ScopeCounts(*(total - kept for total, kept in zip(totals, retained, strict=True)))
        )

    def _related(self, owner_id: int, message_id: int) -> tuple[list[dict], list[dict], tuple[LegacySavedMedia, ...]]:
        events = []
        for row in self._source.execute(
            """SELECT id,version_id,kind,occurred_at,payload FROM archive_events INDEXED BY archive_events_message
               WHERE owner_id=? AND message_id=? ORDER BY occurred_at,id LIMIT ?""",
            (owner_id, message_id, _MAX_RELATED + 1),
        ):
            if len(events) == _MAX_RELATED:
                raise MigrationRefused("An archived message has too many linked events", code=RefusalCode.RECORD_LIMIT)
            event = dict(row)
            event["payload"] = _json_object(event["payload"])
            if self._historical_events and (
                not _identifier(event["id"])
                or (event["version_id"] is not None and not _identifier(event["version_id"]))
                or event["kind"]
                not in {"new", "edited", "deleted", "keyword", "view_once", "reply_media", "protected_media"}
                or type(event["occurred_at"]) not in (int, float)
                or not 0 < event["occurred_at"] <= 253402300799
            ):
                raise MigrationRefused("Unverified linked event shape", code=RefusalCode.SHAPE)
            events.append(event)
        media = []
        saved = []
        for row in self._source.execute(
            """SELECT id,file_id,unique_id,kind,filename,mime_type,size,protected,ephemeral,status,created_at,local_path
               FROM archive_media WHERE owner_id=? AND message_id=? ORDER BY unique_id,kind LIMIT ?""",
            (owner_id, message_id, _MAX_RELATED + 1),
        ):
            if len(media) == _MAX_RELATED:
                raise MigrationRefused(
                    "An archived message has too many attachment references", code=RefusalCode.RECORD_LIMIT
                )
            item = dict(row)
            item["protected"] = _flag(item["protected"])
            item["ephemeral"] = _flag(item["ephemeral"])
            item["copied_bytes"] = False
            path = item.pop("local_path")
            if self._saved_bytes:
                if path is None and self._allow_metadata_only and item["status"] in {"staged", "remote", "protected"}:
                    # No copy was ever committed. Keep the descriptive reference without opening Telegram.
                    media.append(item)
                    continue
                try:
                    ref = BlobRef(owner_id, item["id"], item["size"])
                except (TypeError, ValueError):
                    raise MigrationRefused("Invalid saved legacy attachment", code=RefusalCode.ATTACHMENT) from None
                if path != ref.relative:
                    raise MigrationRefused(
                        "A saved legacy attachment path does not match the archive reference",
                        code=RefusalCode.ATTACHMENT,
                    )
                saved.append(
                    LegacySavedMedia(ref, item["filename"], item["mime_type"], item["protected"], item["ephemeral"])
                )
            media.append(item)
        return events, media, tuple(saved)

    def _historical_rows(self, owner_id):
        # Existence of an event name is not proof of its meaning. Every candidate
        # must match the exact legacy writer's shape, including missing content.
        rows = self._source.execute(
            """SELECT e.id AS event_id,e.owner_id,e.chat_id,e.message_id,e.version_id,e.kind,e.occurred_at,
                      e.payload,e.dedupe,c.owner_id AS chat_owner,c.telegram_id AS peer,c.connection_id,
                      c.title,c.username,c.excluded,m.id AS known_message,m.owner_id AS message_owner,
                      m.chat_id AS message_chat,m.telegram_id,m.sender_id,m.sent_at,m.deleted_at,m.edited_at,
                      m.outgoing,m.favorite,m.body,m.current_hash,m.media_group_id,m.reply_to
               FROM archive_events e LEFT JOIN archive_chats c ON c.id=e.chat_id
               LEFT JOIN archive_messages m ON m.id=e.message_id
               WHERE e.owner_id=? AND e.kind IN ('unknown_deleted','profile')
               ORDER BY e.occurred_at,e.id""",
            (owner_id,),
        )
        for row in rows:
            peer, at = row["peer"], row["occurred_at"]
            if (
                row["chat_owner"] != owner_id
                or not _identifier(peer)
                or peer == owner_id
                or not _identifier(row["chat_id"])
                or not _identifier(row["event_id"])
                or row["excluded"]
                or not _text(row["connection_id"], 512, minimum=1)
                or not self._source.execute(
                    "SELECT 1 FROM archive_connection_details WHERE connection_id=? AND owner_id=?",
                    (row["connection_id"], owner_id),
                ).fetchone()
                or self._source.execute(
                    "SELECT 1 FROM connections WHERE id=? AND owner_id!=?",
                    (row["connection_id"], owner_id),
                ).fetchone()
                or not _text(row["title"], 500)
                or not _text(row["username"], 500)
                or type(at) not in (int, float)
                or not 0 < at <= 253402300799
                or row["version_id"] is not None
                or self._source.execute(
                    "SELECT 1 FROM archive_author_optouts WHERE sender_id IN (?,?)", (owner_id, peer)
                ).fetchone()
            ):
                raise MigrationRefused("Unverified historical event scope", code=RefusalCode.RELATIONSHIP)
            payload = _json_object(row["payload"])
            if row["kind"] == "unknown_deleted":
                if (
                    not _identifier(row["known_message"])
                    or row["message_owner"] != owner_id
                    or row["message_chat"] != row["chat_id"]
                    or not _identifier(row["telegram_id"])
                    or row["sender_id"] is not None
                    or row["sent_at"] != at
                    or row["deleted_at"] != at
                    or row["edited_at"] is not None
                    or row["outgoing"] != 0
                    or row["body"] != ""
                    or row["current_hash"] != ""
                    or row["media_group_id"] is not None
                    or row["reply_to"] is not None
                    or payload != {}
                    or row["dedupe"] != f"deleted:{row['message_id']}"
                    or self._source.execute(
                        """SELECT 1 FROM archive_versions WHERE message_id=? UNION ALL
                           SELECT 1 FROM archive_media WHERE message_id=? UNION ALL
                           SELECT 1 FROM archive_events WHERE message_id=? AND id!=? LIMIT 1""",
                        (row["message_id"], row["message_id"], row["message_id"], row["event_id"]),
                    ).fetchone()
                ):
                    raise MigrationRefused("Unverified legacy unknown-deletion shape", code=RefusalCode.SHAPE)
            else:
                if (
                    row["message_id"] is not None
                    or set(payload) != {"before", "after"}
                    or not all(_profile_fields(payload[key]) for key in ("before", "after"))
                    or payload["before"] == payload["after"]
                ):
                    raise MigrationRefused("Unverified legacy profile change", code=RefusalCode.SHAPE)
                final = payload["after"]
                digest = hashlib.sha256((final["title"] + final["username"]).encode()).hexdigest()
                if row["dedupe"] != f"profile:{row['chat_id']}:{digest}:{int(at // 60)}":
                    raise MigrationRefused("Unverified profile event provenance", code=RefusalCode.RELATIONSHIP)
            yield row, payload

    def historical_inventory(self, owner_id: int) -> ScopeCounts:
        if not self._historical_events:
            return ScopeCounts()
        messages = events = 0
        for row, _ in self._historical_rows(owner_id):
            events += 1
            messages += row["kind"] == "unknown_deleted"
        return ScopeCounts(messages=messages, events=events)

    def standalone_events(self, owner_id: int, *, retention_seconds: int | None, now: int):
        """Project validated historical events. Policy subject is the known private-chat peer."""
        if not self._historical_events:
            return
        scope = self._source.execute(
            "SELECT enabled,retention_days FROM archive_owners WHERE owner_id=?", (owner_id,)
        ).fetchone()
        if scope is None or not _flag(scope["enabled"]) or not 0 <= scope["retention_days"] <= 3650:
            raise MigrationRefused("The source owner does not have a supported archive", code=RefusalCode.POLICY)
        for source, payload in self._historical_rows(owner_id):
            at = source["occurred_at"]
            unknown = source["kind"] == "unknown_deleted"
            favorite = _flag(source["favorite"]) if unknown else False
            deadline = _deadline({"sent_at": at, "favorite": favorite}, scope["retention_days"], retention_seconds, now)
            detail = {
                "format": HISTORICAL_FORMAT,
                "kind": source["kind"],
                "source_event_id": source["event_id"],
                "source_chat_row_id": source["chat_id"],
                "occurred_at": at,
                "telegram_id": source["telegram_id"] if unknown else None,
                "source_message_id": source["message_id"] if unknown else None,
                "favorite": favorite,
                "profile": payload if not unknown else None,
            }
            for subject in ("chat", "message"):
                identifier = detail[f"source_{subject}_row_id" if subject == "chat" else "source_message_id"]
                aliases = self._source.execute(
                    f"SELECT old_id FROM archive_{subject}_aliases WHERE owner_id=? AND {subject}_id=? ORDER BY old_id LIMIT 129",
                    (owner_id, identifier),
                ).fetchall()
                if len(aliases) > 128 or any(not _identifier(item[0]) for item in aliases):
                    raise MigrationRefused("Too many historical event aliases", code=RefusalCode.RECORD_LIMIT)
                detail[f"{subject}_aliases"] = [alias[0] for alias in aliases]
            yield HistoricalEvent(
                source["event_id"],
                deadline,
                source["peer"],
                {
                    "owner_id": owner_id,
                    "connection_id": source["connection_id"],
                    "source_chat_id": source["peer"],
                    "title": source["title"],
                    "username": source["username"],
                    "historical_event": detail,
                },
            )

    def versions(self, owner_id: int, *, retention_seconds: int | None, now: int):
        scope = self._source.execute(
            "SELECT enabled,retention_days FROM archive_owners WHERE owner_id=?", (owner_id,)
        ).fetchone()
        if scope is None or not _flag(scope["enabled"]) or not 0 <= scope["retention_days"] <= 3650:
            raise MigrationRefused("The source owner does not have a supported archive", code=RefusalCode.POLICY)
        ordinary_only = (
            """AND NOT EXISTS (SELECT 1 FROM archive_events e
            WHERE e.owner_id=m.owner_id AND e.message_id=m.id AND e.kind='unknown_deleted')"""
            if self._historical_events
            else ""
        )
        messages = self._source.execute(
            f"""SELECT m.id,m.telegram_id,m.sender_id,m.sent_at,m.edited_at,m.deleted_at,m.outgoing,m.favorite,
                      m.media_group_id,m.chat_id,c.telegram_id AS source_chat_id,c.connection_id,c.title,c.username
               FROM archive_messages m JOIN archive_chats c ON c.id=m.chat_id AND c.owner_id=m.owner_id
               WHERE m.owner_id=? AND {RETAINED_MESSAGE} {ordinary_only} ORDER BY m.id""",
            (owner_id,),
        )
        for message in messages:
            original_id = message["id"]
            if self._historical_events and not all(_identifier(message[key]) for key in ("id", "chat_id")):
                raise MigrationRefused(
                    "An archived source identifier is outside the timeline contract", code=RefusalCode.RELATIONSHIP
                )
            deadline = _deadline(message, scope["retention_days"], retention_seconds, now)
            events, media, saved = self._related(owner_id, original_id)
            by_media = {(item["unique_id"], item["kind"]): item for item in media}
            versions = self._source.execute(
                f"""SELECT id,changed_at,body,payload,sequence FROM archive_versions
                    WHERE owner_id=? AND message_id=? ORDER BY {version_order(descending=True)}""",
                (owner_id, original_id),
            )
            for index, version in enumerate(versions):
                payload = _json_object(version["payload"])
                if self._historical_events and not _identifier(version["id"]):
                    raise MigrationRefused(
                        "An archived version identifier is outside the timeline contract", code=RefusalCode.RELATIONSHIP
                    )
                if (
                    "legacy_import" in payload
                    or not isinstance(version["body"], str)
                    or payload.get("body") != version["body"]
                    or not isinstance(payload.get("media"), list)
                    or any(
                        not isinstance(item, dict) or (item.get("unique_id"), item.get("kind")) not in by_media
                        for item in payload["media"]
                    )
                    or not isfinite(version["changed_at"])
                    or not message["sent_at"] <= version["changed_at"] <= now
                ):
                    raise MigrationRefused(
                        "An archived version or attachment relationship is inconsistent", code=RefusalCode.RELATIONSHIP
                    )
                _legacy_payload(payload, version["sequence"])
                protected, ephemeral = payload["protected"], payload["ephemeral"]
                for item in payload["media"]:
                    stored = by_media[item["unique_id"], item["kind"]]
                    if (protected and not stored["protected"]) or (ephemeral and not stored["ephemeral"]):
                        raise MigrationRefused(
                            "A stored attachment would weaken its archived disposition", code=RefusalCode.POLICY
                        )
                # Preserve the source snapshot's fields; the latest version carries the
                # final disposition and all related events, not copies of attachment bytes.
                imported = {
                    "format": SOURCE_FORMAT,
                    "message": original_id,
                    "chat": message["chat_id"],
                    "version": version["id"],
                    "sequence": version["sequence"],
                    "position_from_latest": index,
                    "favorite": _flag(message["favorite"]),
                    "deleted_at": message["deleted_at"],
                    "edited_at": message["edited_at"],
                }
                if self._historical_events:
                    # Each event is discoverable in the window containing its
                    # actual version, even if the latest source version has
                    # not been loaded. The latest version keeps the full receipt.
                    imported["version_events"] = [event for event in events if event["version_id"] == version["id"]]
                if index == 0:
                    imported.update(events=events, media_metadata=media)
                yield LegacyVersion(
                    version["id"],
                    deadline,
                    CapturedMessage(
                        owner_id=owner_id,
                        connection_id=message["connection_id"],
                        source_chat_id=message["source_chat_id"],
                        title=message["title"],
                        username=message["username"],
                        telegram_id=message["telegram_id"],
                        sent_at=message["sent_at"],
                        changed_at=version["changed_at"],
                        outgoing=_flag(message["outgoing"]),
                        sender_id=message["sender_id"],
                        media_group=message["media_group_id"],
                        payload=payload | {"legacy_import": imported},
                        captured_from_reply=_flag(payload.get("archive_from_reply", False)),
                        edited_update=_flag(payload.get("archive_edit", version["changed_at"] > message["sent_at"])),
                        update_id=None,
                    ),
                    saved if index == 0 else (),
                )
