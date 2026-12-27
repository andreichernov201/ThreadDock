"""Remove one owner-selected attachment from the mutable archive and its versions."""

import hashlib
import json

from archive.categories import RECORD_KINDS
from archive.content import version_search_text, visible_content
from archive.reconnect import LATEST_VERSION


def _receipt(owner_id, peer_id, telegram_id, item) -> bytes:
    # Connections and Bot API file_id can change. Neither is the attachment's identity.
    scope = ["archive:media-removal:v1", owner_id, peer_id, telegram_id, item["kind"], item["unique_id"]]
    return hashlib.sha256(json.dumps(scope, separators=(",", ":"), ensure_ascii=False).encode()).digest()


def without_removed_media(db, owner_id, peer_id, telegram_id, payload):
    """Filter before snapshotting, searching, staging or scheduling a repeated update."""
    if not payload["media"]:
        return payload
    kept = [
        item
        for item in payload["media"]
        if not db.execute(
            "SELECT 1 FROM archive_media_removals WHERE owner_id=? AND token=?",
            (owner_id, _receipt(owner_id, peer_id, telegram_id, item)),
        ).fetchone()
    ]
    if len(kept) == len(payload["media"]):
        return payload
    return (payload | {"media": kept}) if kept or payload["body"] else None


def _redact_versions(db, owner, message_id, media) -> set[int]:
    """Forget the file references and search terms, including in superseded versions."""
    emptied = set()
    for version in db.execute(
        "SELECT id,payload FROM archive_versions WHERE owner_id=? AND message_id=? ORDER BY id", (owner, message_id)
    ):
        payload = json.loads(version["payload"])
        remaining = [i for i in payload["media"] if (i["kind"], i["unique_id"]) != (media["kind"], media["unique_id"])]
        if len(remaining) == len(payload["media"]):
            continue
        payload["media"] = remaining
        version_id = version["id"]
        snapshot = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        # Distinct same-second versions can become identical after erasure; preserve their order and IDs.
        digest = hashlib.sha256(json.dumps(("redacted", version_id, visible_content(payload))).encode()).hexdigest()
        db.execute(
            "UPDATE archive_versions SET payload=?,content_hash=? WHERE id=? AND owner_id=? AND message_id=?",
            (snapshot, digest, version_id, owner, message_id),
        )
        db.execute(
            "UPDATE archive_search SET body=? WHERE rowid=? AND owner_id=? AND message_id=?",
            (version_search_text(payload), version_id, owner, message_id),
        )
        if not remaining and not payload["body"]:
            emptied.add(version_id)
    return emptied


def _finish_work(db, owner, media):
    # A Telegram send already in progress or with unknown outcome retains its receipt.
    db.execute(
        """UPDATE archive_tasks SET status='done',error_code='record_removed',dedupe=NULL
        WHERE owner_id=? AND kind IN ('prefetch','media','send_media') AND status IN ('pending','running')
        AND json_extract(payload,'$.media_id')=?""",
        (owner, media["id"]),
    )
    db.execute(
        """DELETE FROM archive_export_grants WHERE owner_id=? AND task_id IN (
        SELECT t.id FROM archive_tasks t LEFT JOIN archive_chat_aliases c
          ON c.owner_id=t.owner_id AND c.old_id=json_extract(t.payload,'$.chat_id')
        WHERE t.owner_id=? AND t.kind='export'
          AND coalesce(c.chat_id,json_extract(t.payload,'$.chat_id'),0) IN (0,?))""",
        (owner, owner, media["chat_id"]),
    )


class MediaErasure:
    def __init__(self, repository):
        self.repository = repository
        self.db = repository.db

    def _events(self, owner, message_id):
        return self.db.execute(
            f"""SELECT id,version_id,kind FROM archive_events WHERE owner_id=? AND message_id=?
                AND kind IN {RECORD_KINDS} ORDER BY occurred_at DESC,id DESC""",
            (owner, message_id),
        ).fetchall()

    def _detach_notice_receipts(self, owner, message_id, version_id=None):
        # The older event-delete trigger finishes queued notifications. Do not let it
        # report an already in-flight or uncertain Telegram delivery as completed.
        self.db.execute(
            """UPDATE archive_tasks SET dedupe=NULL WHERE owner_id=? AND kind='notify'
            AND status IN ('sending','uncertain') AND dedupe IN (
                SELECT 'notify:' || id FROM archive_events WHERE owner_id=? AND message_id=?
                AND (? IS NULL OR version_id=?))""",
            (owner, owner, message_id, version_id, version_id),
        )

    def _retire_message_work(self, owner, message_id):
        # Both message and version integer IDs may be reused after a complete deletion.
        # Complete undelivered work for this record; release its global keys even for
        # historical tasks without changing the outcome of an issued delivery.
        self.db.execute(
            """UPDATE archive_tasks SET dedupe=NULL,
            error_code=CASE WHEN status IN ('pending','running') THEN 'record_removed' ELSE error_code END,
            status=CASE WHEN status IN ('pending','running') THEN 'done' ELSE status END
            WHERE owner_id=? AND ((kind='sync_copies' AND json_extract(payload,'$.message_id')=?)
                OR (kind='read' AND dedupe=?))""",
            (owner, message_id, f"read:{message_id}"),
        )

    def _retain_record(self, owner, message_id, previous_events, emptied):
        if not emptied:
            return
        affected = [event for event in previous_events if event["version_id"] in emptied]
        # A Telegram message deletion is a separate fact. Its version points to a display
        # snapshot, not to the attachment being removed. Keep it when any content survives.
        anchors = [event for event in affected if event["kind"] in {"deleted", "unknown_deleted"}]
        if affected and len(affected) == len(previous_events) and not anchors:
            # The only surviving text can be in an initially hidden version. Keep one
            # message-level event so the owner can still open that text, without inventing an edit.
            anchors.append(affected[0])
        self.db.executemany(
            """UPDATE archive_events SET version_id=NULL,
                dedupe=CASE WHEN kind='edited' THEN 'media-erasure-anchor:' || id ELSE dedupe END
                WHERE id=? AND owner_id=? AND message_id=?""",
            [(event["id"], owner, message_id) for event in anchors],
        )
        # A later edit can receive the same SQLite version ID (including for a different owner).
        # A queued caption update may still run for the surviving record, but not own that ID.
        self.db.executemany(
            """UPDATE archive_tasks SET dedupe=NULL WHERE owner_id=? AND kind='sync_copies'
                AND json_extract(payload,'$.message_id')=? AND dedupe=?""",
            [(owner, message_id, f"sync:{version_id}") for version_id in emptied],
        )
        for version_id in emptied:
            self._detach_notice_receipts(owner, message_id, version_id)
        self.db.executemany(
            "DELETE FROM archive_versions WHERE id=? AND owner_id=? AND message_id=?",
            [(version_id, owner, message_id) for version_id in emptied],
        )

    def remove(self, owner: int, identifier: str) -> tuple[dict, int]:
        """Return the committed file receipt for targeted cleanup, never for a client response."""
        db = self.db
        with db:
            db.execute("BEGIN IMMEDIATE")
            media = self.repository.media(owner, identifier)
            if media is None:
                raise LookupError("Media not found")
            message_id = media["message_id"]
            scope = (owner, message_id)
            source = db.execute(
                "SELECT telegram_id,body FROM archive_messages WHERE owner_id=? AND id=?", scope
            ).fetchone()
            db.execute(
                "INSERT OR IGNORE INTO archive_media_removals(owner_id,token) VALUES (?,?)",
                (owner, _receipt(owner, media["source_chat_id"], source["telegram_id"], media)),
            )
            previous_events = self._events(*scope)
            emptied = _redact_versions(db, *scope, media)
            _finish_work(db, owner, media)
            # The cache FK and vault-copy cleanup trigger are part of this same transaction.
            db.execute("DELETE FROM archive_media WHERE owner_id=? AND id=?", (owner, identifier))
            latest = db.execute(
                f"""SELECT * FROM archive_versions WHERE owner_id=? AND message_id=?
                    AND (body!='' OR json_array_length(payload,'$.media')>0) ORDER BY {LATEST_VERSION} LIMIT 1""",
                scope,
            ).fetchone()
            sibling = db.execute(
                "SELECT 1 FROM archive_media WHERE owner_id=? AND message_id=? LIMIT 1", scope
            ).fetchone()
            if latest is None and sibling is None and not source["body"]:
                self._detach_notice_receipts(*scope)
                self._retire_message_work(*scope)
                self.repository._clear_messages(owner, "m.id=?", (message_id,))
                return media, len(previous_events)

            self._retain_record(*scope, previous_events, emptied)
            if latest is not None:
                db.execute(
                    "UPDATE archive_messages SET body=?,current_hash=?,reply_to=? WHERE owner_id=? AND id=?",
                    (latest["body"], latest["content_hash"], json.loads(latest["payload"]).get("reply_to"), *scope),
                )
            return media, len(previous_events) - len(self._events(*scope))
