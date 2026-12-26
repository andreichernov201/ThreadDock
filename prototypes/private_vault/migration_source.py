"""Read a bounded owner projection from the existing synthetic SQLCipher archive."""

import json
from dataclasses import dataclass
from math import floor, isfinite

from archive.blobs import BlobRef
from archive.categories import RETAINED_MESSAGE
from archive.intake import CapturedMessage
from archive.private_vault import MAX_RECORD_BYTES
from archive.reconnect import version_order

SOURCE_MARKER = "private_vault_migration_fixture"
SOURCE_FORMAT = "threaddock.private-vault.legacy-metadata.v1"
_DAY = 86400
_MAX_RELATED = 128


class MigrationRefused(ValueError):
    """The selected copy cannot be represented without losing or reviving data."""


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
        raise MigrationRefused("An archived payload is outside the rehearsal size limit")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise MigrationRefused("An archived payload does not match the record format")
    return value


def _flag(value: int) -> bool:
    if type(value) not in (int, bool) or value not in (0, 1):
        raise MigrationRefused("An archived flag has an unknown representation")
    return bool(value)


def _deadline(message, source_days: int, approved_seconds: int | None, now: int) -> int | None:
    sent_at = message["sent_at"]
    if type(sent_at) not in (float, int) or not isfinite(sent_at) or not 0 < sent_at <= now:
        raise MigrationRefused("An archived message has an invalid source timestamp")
    original = floor(sent_at)
    deadlines = []
    if source_days and not _flag(message["favorite"]):
        deadlines.append(original + source_days * _DAY)
    if approved_seconds is not None:
        deadlines.append(original + approved_seconds)
    if deadlines and min(deadlines) <= now:
        raise MigrationRefused("The source contains history past its allowed retention")
    return min(deadlines) if deadlines else None


class LegacyArchive:
    def __init__(self, source, *, saved_bytes: bool = False, shared_owner_state: bool = False):
        self._source = source
        self._saved_bytes = saved_bytes
        self._shared_owner_state = shared_owner_state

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
            raise MigrationRefused("The selected owner has attachment erasures that this Vault cannot preserve")
        # In-place imports keep numeric summaries and identity tables in Core.
        # Standalone rehearsal bundles must still reject unsupported side tables.
        additional = _SHARED_ONLY if self._shared_owner_state else _STANDALONE_ONLY
        for reason, query in _UNSUPPORTED + additional:
            if self._source.execute(query + " LIMIT 1", (owner_id,)).fetchone() is not None:
                raise MigrationRefused(f"The selected owner has unsupported {reason}")
        condition = (
            "a.local_path IS NULL OR a.status!='ready' OR a.size<=0 OR a.vault_message_id IS NOT NULL"
            if self._saved_bytes
            else "a.local_path IS NOT NULL OR a.vault_message_id IS NOT NULL OR a.status NOT IN ('remote','protected')"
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
            raise MigrationRefused(f"The selected owner has retained media {action}")
        totals, retained = [], []
        for table in _OWNED_TABLES:
            totals.append(
                self._source.execute(f"SELECT count(*) FROM {table} WHERE owner_id=?", (owner_id,)).fetchone()[0]
            )
            if table == "archive_messages":
                owner_rows = "FROM archive_messages m WHERE m.owner_id=?"
            else:
                owner_rows = f"FROM {table} r JOIN archive_messages m ON (m.id,m.owner_id)=(r.message_id,r.owner_id) WHERE r.owner_id=?"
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
                raise MigrationRefused("An archived message has too many linked events")
            event = dict(row)
            event["payload"] = _json_object(event["payload"])
            events.append(event)
        media = []
        saved = []
        for row in self._source.execute(
            """SELECT id,file_id,unique_id,kind,filename,mime_type,size,protected,ephemeral,status,created_at,local_path
               FROM archive_media WHERE owner_id=? AND message_id=? ORDER BY unique_id,kind LIMIT ?""",
            (owner_id, message_id, _MAX_RELATED + 1),
        ):
            if len(media) == _MAX_RELATED:
                raise MigrationRefused("An archived message has too many attachment references")
            item = dict(row)
            item["protected"] = _flag(item["protected"])
            item["ephemeral"] = _flag(item["ephemeral"])
            item["copied_bytes"] = False
            path = item.pop("local_path")
            if self._saved_bytes:
                ref = BlobRef(owner_id, item["id"], item["size"])
                if path != ref.relative:
                    raise MigrationRefused("A saved legacy attachment path does not match the archive reference")
                saved.append(
                    LegacySavedMedia(ref, item["filename"], item["mime_type"], item["protected"], item["ephemeral"])
                )
            media.append(item)
        return events, media, tuple(saved)

    def versions(self, owner_id: int, *, retention_seconds: int | None, now: int):
        scope = self._source.execute(
            "SELECT enabled,retention_days FROM archive_owners WHERE owner_id=?", (owner_id,)
        ).fetchone()
        if scope is None or not _flag(scope["enabled"]) or not 0 <= scope["retention_days"] <= 3650:
            raise MigrationRefused("The source owner does not have a supported archive")
        messages = self._source.execute(
            f"""SELECT m.id,m.telegram_id,m.sender_id,m.sent_at,m.edited_at,m.deleted_at,m.outgoing,m.favorite,
                      m.media_group_id,m.chat_id,c.telegram_id AS source_chat_id,c.connection_id,c.title,c.username
               FROM archive_messages m JOIN archive_chats c ON c.id=m.chat_id AND c.owner_id=m.owner_id
               WHERE m.owner_id=? AND {RETAINED_MESSAGE} ORDER BY m.id""",
            (owner_id,),
        )
        for message in messages:
            original_id = message["id"]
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
                    raise MigrationRefused("An archived version or attachment relationship is inconsistent")
                protected, ephemeral = _flag(payload["protected"]), _flag(payload["ephemeral"])
                for item in payload["media"]:
                    stored = by_media[item["unique_id"], item["kind"]]
                    if (protected and not stored["protected"]) or (ephemeral and not stored["ephemeral"]):
                        raise MigrationRefused("A stored attachment would weaken its archived disposition")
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
