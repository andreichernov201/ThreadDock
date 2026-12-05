"""Merge archives that were split when Telegram changed a business connection ID."""

import json
from collections import defaultdict, deque

from archive.content import visible_content

LATEST_VERSION = "changed_at DESC,coalesce(json_extract(payload,'$.archive_edit'),1) DESC,id DESC"
CHAT_ID_INDEX = "archive_chats_owner_telegram"


def migrate_chat_identity(db):
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (CHAT_ID_INDEX,)).fetchone():
            return
        columns = {row[1] for row in db.execute("PRAGMA table_info(archive_connection_details)")}
        if "connected_at" not in columns:
            db.execute("ALTER TABLE archive_connection_details ADD COLUMN connected_at REAL NOT NULL DEFAULT 0")
        db.execute("""CREATE TABLE IF NOT EXISTS archive_current_connections (
            owner_id INTEGER PRIMARY KEY REFERENCES archive_owners(owner_id) ON DELETE CASCADE,
            connection_id TEXT NOT NULL REFERENCES archive_connection_details(connection_id) ON DELETE CASCADE
        )""")
        db.execute("""INSERT OR IGNORE INTO archive_current_connections(owner_id,connection_id)
            SELECT owner_id,connection_id FROM (
                SELECT owner_id,connection_id,row_number() OVER (
                    PARTITION BY owner_id ORDER BY enabled DESC,disconnected_at DESC,rowid DESC
                ) AS position FROM archive_connection_details
            ) WHERE position=1""")
        db.execute("""CREATE TABLE IF NOT EXISTS archive_chat_aliases (
            old_id INTEGER PRIMARY KEY, owner_id INTEGER NOT NULL REFERENCES archive_owners(owner_id) ON DELETE CASCADE,
            chat_id INTEGER NOT NULL REFERENCES archive_chats(id) ON DELETE CASCADE
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS archive_message_aliases (
            old_id INTEGER PRIMARY KEY, owner_id INTEGER NOT NULL REFERENCES archive_owners(owner_id) ON DELETE CASCADE,
            message_id INTEGER REFERENCES archive_messages(id) ON DELETE SET NULL
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS archive_message_aliases_target ON archive_message_aliases(message_id)")
        duplicates = db.execute("""SELECT owner_id,telegram_id,min(id) AS stable_id
            FROM archive_chats GROUP BY owner_id,telegram_id HAVING count(*)>1""").fetchall()
        for owner_id, telegram_id, stable_id in duplicates:
            merge_chats(db, owner_id, telegram_id, stable_id)
        db.execute(f"CREATE UNIQUE INDEX {CHAT_ID_INDEX} ON archive_chats(owner_id,telegram_id)")


def merge_chats(db, owner_id, telegram_id, stable_id):
    chats = db.execute(
        """SELECT * FROM archive_chats WHERE owner_id=? AND telegram_id=?
        ORDER BY last_at DESC,id DESC""",
        (owner_id, telegram_id),
    ).fetchall()
    latest = chats[0]
    stable = next(chat for chat in chats if chat["id"] == stable_id)
    topic = stable["topic_id"] or next((chat["topic_id"] for chat in chats if chat["topic_id"]), None)
    db.execute(
        """UPDATE archive_chats SET title=?,username=?,last_at=?,excluded=?,muted=?,topic_id=? WHERE id=?""",
        (
            latest["title"],
            latest["username"],
            latest["last_at"],
            max(chat["excluded"] for chat in chats),
            max(chat["muted"] for chat in chats),
            topic,
            stable_id,
        ),
    )
    for chat in chats:
        old_id = chat["id"]
        if old_id == stable_id:
            continue
        merge_chat_messages(db, stable_id, old_id)
        db.execute(
            """UPDATE OR IGNORE archive_events SET chat_id=?,dedupe=? || substr(dedupe,length(?)+1)
            WHERE owner_id=? AND chat_id=? AND kind='profile' AND dedupe LIKE ?""",
            (stable_id, f"profile:{stable_id}", f"profile:{old_id}", owner_id, old_id, f"profile:{old_id}:%"),
        )
        db.execute(
            "DELETE FROM archive_events WHERE owner_id=? AND chat_id=? AND kind='profile' AND dedupe LIKE ?",
            (owner_id, old_id, f"profile:{old_id}:%"),
        )
        for table in ("archive_events", "archive_stat_events"):
            db.execute(f"UPDATE {table} SET chat_id=? WHERE owner_id=? AND chat_id=?", (stable_id, owner_id, old_id))
        db.execute(
            """UPDATE archive_tasks SET payload=json_set(payload,'$.chat_id',?)
            WHERE owner_id=? AND kind IN ('read','export') AND json_extract(payload,'$.chat_id')=?""",
            (stable_id, owner_id, old_id),
        )
        db.execute("INSERT INTO archive_chat_aliases VALUES (?,?,?)", (old_id, owner_id, stable_id))
        db.execute("DELETE FROM archive_chats WHERE id=?", (old_id,))


def merge_chat_messages(db, stable_chat, old_chat):
    collisions = db.execute(
        """WITH
        stable AS (SELECT telegram_id FROM archive_messages WHERE chat_id=?
                   UNION ALL SELECT telegram_id FROM archive_stat_messages WHERE chat_id=?),
        old AS (SELECT telegram_id FROM archive_messages WHERE chat_id=?
                UNION ALL SELECT telegram_id FROM archive_stat_messages WHERE chat_id=?)
        SELECT telegram_id FROM stable INTERSECT SELECT telegram_id FROM old
        """,
        (stable_chat, stable_chat, old_chat, old_chat),
    ).fetchall()
    for (telegram_id,) in collisions:
        records = db.execute(
            """SELECT * FROM archive_messages
            WHERE chat_id IN (?,?) AND telegram_id=? ORDER BY id""",
            (stable_chat, old_chat, telegram_id),
        ).fetchall()
        stats = db.execute(
            """SELECT * FROM archive_stat_messages
            WHERE chat_id IN (?,?) AND telegram_id=? ORDER BY id""",
            (stable_chat, old_chat, telegram_id),
        ).fetchall()
        if stats:
            merge_statistics(db, stats, records)
        else:
            merge_messages(db, *records)
    db.execute("UPDATE archive_messages SET chat_id=? WHERE chat_id=?", (stable_chat, old_chat))
    db.execute("UPDATE archive_stat_messages SET chat_id=? WHERE chat_id=?", (stable_chat, old_chat))


def merge_messages(db, stable, old):
    keep, remove = stable["id"], old["id"]
    versions = defaultdict(deque)
    hashes = {}
    stable_versions = db.execute("SELECT * FROM archive_versions WHERE message_id=? ORDER BY id", (keep,)).fetchall()
    old_versions = db.execute("SELECT * FROM archive_versions WHERE message_id=? ORDER BY id", (remove,)).fetchall()
    old_hashes = {(version["changed_at"], version["content_hash"]) for version in old_versions}
    for version in stable_versions:
        hashed = (version["changed_at"], version["content_hash"])
        if hashed in old_hashes:
            hashes[hashed] = version
        else:
            versions[version_identity(version, stable["sent_at"])].append(version)
    # Match each snapshot only once. A → B → A within one second is still two edits.
    for version in old_versions:
        candidates = versions.get(version_identity(version, old["sent_at"]))
        matching = hashes.get((version["changed_at"], version["content_hash"]))
        if not matching and candidates:
            matching = candidates.popleft()
        if not matching:
            db.execute("UPDATE archive_versions SET message_id=? WHERE id=?", (keep, version["id"]))
            db.execute("UPDATE archive_search SET message_id=? WHERE rowid=?", (keep, version["id"]))
            continue
        db.execute("UPDATE archive_events SET version_id=? WHERE version_id=?", (matching["id"], version["id"]))
        if json.loads(matching["payload"]).get("archive_from_reply") and not json.loads(version["payload"]).get(
            "archive_from_reply"
        ):
            db.execute("UPDATE archive_versions SET payload=? WHERE id=?", (version["payload"], matching["id"]))
            db.execute(
                "UPDATE archive_search SET body=(SELECT body FROM archive_search WHERE rowid=?) WHERE rowid=?",
                (version["id"], matching["id"]),
            )
        db.execute("DELETE FROM archive_versions WHERE id=?", (version["id"],))
    merge_media(db, keep, remove)
    db.execute("UPDATE archive_events SET message_id=? WHERE message_id=?", (keep, remove))
    db.execute(
        """WITH ranked AS (
            SELECT e.id,row_number() OVER (
                PARTITION BY CASE WHEN e.kind IN ('deleted','unknown_deleted') THEN 'deleted'
                    WHEN e.kind IN ('new','edited') THEN 'version' ELSE e.kind END,
                    CASE WHEN e.kind IN ('new','edited','keyword') THEN e.version_id ELSE 0 END
                ORDER BY (e.kind='new') DESC,coalesce(t.status IN ('done','sending','uncertain'),0) DESC,e.id
            ) AS position
            FROM archive_events e LEFT JOIN archive_tasks t ON t.dedupe='notify:' || e.id
            WHERE e.message_id=?
        )
        DELETE FROM archive_events WHERE id IN (SELECT id FROM ranked WHERE position>1)""",
        (keep,),
    )
    latest = db.execute(
        f"SELECT * FROM archive_versions WHERE message_id=? ORDER BY {LATEST_VERSION} LIMIT 1", (keep,)
    ).fetchone()
    deleted_at = min((value for value in (stable["deleted_at"], old["deleted_at"]) if value is not None), default=None)
    source = stable if stable["current_hash"] or not old["current_hash"] else old
    db.execute(
        """UPDATE archive_messages SET sent_at=?,outgoing=?,sender_id=?,media_group_id=?,
        favorite=?,deleted_at=?,edited_at=(SELECT max(occurred_at) FROM archive_events WHERE message_id=? AND kind='edited'),
        body=?,current_hash=?,reply_to=? WHERE id=?""",
        (
            source["sent_at"],
            source["outgoing"],
            source["sender_id"],
            source["media_group_id"],
            max(stable["favorite"], old["favorite"]),
            deleted_at,
            keep,
            latest["body"] if latest else source["body"],
            latest["content_hash"] if latest else source["current_hash"],
            json.loads(latest["payload"]).get("reply_to") if latest else source["reply_to"],
            keep,
        ),
    )
    if latest and deleted_at is not None:
        db.execute(
            """UPDATE archive_events SET kind='deleted',version_id=?,occurred_at=?
            WHERE message_id=? AND kind IN ('deleted','unknown_deleted')""",
            (latest["id"], deleted_at, keep),
        )
    db.execute(
        """UPDATE archive_events SET dedupe=kind || ':' || message_id
        WHERE message_id=? AND kind IN ('deleted','reply_media','protected_media')""",
        (keep,),
    )
    db.execute(
        """UPDATE archive_events SET dedupe='deleted:' || message_id
        WHERE message_id=? AND kind='unknown_deleted'""",
        (keep,),
    )
    retire_message(db, old, keep)


def version_identity(version, sent_at):
    payload = json.loads(version["payload"])
    return (
        version["changed_at"],
        payload.get("archive_edit", version["changed_at"] > sent_at),
        visible_content(payload),
    )


def retire_message(db, old, keep=None):
    owner, identifier = old["owner_id"], old["id"]
    if keep is not None:
        db.execute("UPDATE archive_message_aliases SET message_id=? WHERE message_id=?", (keep, identifier))
        db.execute(
            """UPDATE archive_tasks SET payload=json_set(payload,'$.message_id',?)
            WHERE owner_id=? AND kind='sync_copies' AND json_extract(payload,'$.message_id')=?""",
            (keep, owner, identifier),
        )
    db.execute("INSERT INTO archive_message_aliases VALUES (?,?,?)", (identifier, owner, keep))
    db.execute("DELETE FROM archive_messages WHERE id=?", (identifier,))


def merge_media(db, keep, remove):
    pairs = db.execute(
        """SELECT a.id AS stable_id,b.id AS old_id
        FROM archive_media a JOIN archive_media b ON b.unique_id=a.unique_id AND b.kind=a.kind
        WHERE a.message_id=? AND b.message_id=?""",
        (keep, remove),
    ).fetchall()
    for stable_id, old_id in pairs:
        best, other = db.execute(
            """SELECT a.*,p.media_id IS NOT NULL AS cached FROM archive_media a
            LEFT JOIN archive_media_cache p ON p.media_id=a.id WHERE a.id IN (?,?)
            ORDER BY (a.local_path IS NOT NULL) DESC,cached DESC,(a.vault_message_id IS NOT NULL) DESC,
                (a.status IN ('pending','staged')) DESC,a.created_at DESC,a.id""",
            (stable_id, old_id),
        ).fetchall()
        db.execute(
            """UPDATE archive_media SET protected=max(protected,?),ephemeral=max(ephemeral,?),
            vault_message_id=coalesce(vault_message_id,?) WHERE id=?""",
            (other["protected"], other["ephemeral"], other["vault_message_id"], best["id"]),
        )
        db.execute(
            "UPDATE archive_vault_copies SET media_id=? WHERE owner_id=? AND media_id=?",
            (best["id"], best["owner_id"], other["id"]),
        )
        db.execute(
            """UPDATE archive_tasks SET payload=json_set(payload,'$.media_id',?)
            WHERE owner_id=? AND json_extract(payload,'$.media_id')=? AND kind IN ('media','prefetch','send_media')""",
            (best["id"], best["owner_id"], other["id"]),
        )
        db.execute("DELETE FROM archive_media WHERE id=?", (other["id"],))
    db.execute("UPDATE archive_media SET message_id=? WHERE message_id=?", (keep, remove))


def merge_statistics(db, stats, records):
    # A previous history or retention cleanup must still apply to a duplicate capture.
    keep = stats[0]["id"]
    for row in stats[1:]:
        combine_stat_fields(db, keep, row)
        db.execute("UPDATE archive_stat_events SET message_id=? WHERE message_id=?", (keep, row["id"]))
        combine_stat_media(
            db,
            keep,
            db.execute(
                "SELECT kind,files,declared_bytes FROM archive_stat_media WHERE message_id=?", (row["id"],)
            ).fetchall(),
        )
        db.execute("DELETE FROM archive_stat_messages WHERE id=?", (row["id"],))
    for row in records:
        combine_stat_fields(db, keep, dict(row) | {"edited": int(row["edited_at"] is not None)})
        db.execute(
            """INSERT INTO archive_stat_events(owner_id,chat_id,message_id,kind,occurred_at)
            SELECT owner_id,chat_id,?,kind,occurred_at FROM archive_events WHERE message_id=? AND kind!='new'""",
            (keep, row["id"]),
        )
        combine_stat_media(
            db,
            keep,
            db.execute(
                """SELECT kind,count(*),sum(size) FROM archive_media
            WHERE message_id=? GROUP BY kind""",
                (row["id"],),
            ).fetchall(),
        )
        retire_message(db, row)
    db.execute(
        """DELETE FROM archive_stat_events WHERE message_id=? AND rowid NOT IN (
        SELECT min(rowid) FROM archive_stat_events WHERE message_id=? GROUP BY
        CASE WHEN kind IN ('deleted','unknown_deleted') THEN 'deleted' ELSE kind END,
        CASE WHEN kind IN ('deleted','unknown_deleted','reply_media','protected_media') THEN 0 ELSE occurred_at END
    )""",
        (keep, keep),
    )


def combine_stat_fields(db, keep, row):
    db.execute(
        """UPDATE archive_stat_messages SET sent_at=min(sent_at,?), sender_id=coalesce(sender_id,?),
        deleted_at=coalesce(min(deleted_at,?),deleted_at,?),edited=max(edited,?) WHERE id=?""",
        (row["sent_at"], row["sender_id"], row["deleted_at"], row["deleted_at"], row["edited"], keep),
    )


def combine_stat_media(db, keep, media):
    db.executemany(
        """INSERT INTO archive_stat_media(message_id,kind,files,declared_bytes) VALUES (?,?,?,?)
        ON CONFLICT(message_id,kind) DO UPDATE SET files=max(files,excluded.files),
        declared_bytes=max(declared_bytes,excluded.declared_bytes)""",
        [(keep, *row) for row in media],
    )
