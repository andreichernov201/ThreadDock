"""Merge archives that were split when Telegram changed a business connection ID."""

import json
from difflib import SequenceMatcher
from heapq import merge

from archive.content import visible_content

CHAT_ID_INDEX = "archive_chats_owner_telegram"


def version_fields(alias=""):
    prefix = f"{alias}." if alias else ""
    return (
        f"{prefix}changed_at",
        f"coalesce(json_extract({prefix}payload,'$.archive_edit'),1)",
        f"coalesce({prefix}sequence,{prefix}id)",
    )


def version_order(alias="", *, descending=False):
    return ",".join(field + (" DESC" if descending else "") for field in version_fields(alias))


def version_position(alias):
    return "(" + ",".join(version_fields(alias)) + ")"


LATEST_VERSION = version_order(descending=True)


def resolve_chat_id(db, owner_id: int, identifier: int) -> int:
    row = db.execute(
        "SELECT chat_id FROM archive_chat_aliases WHERE owner_id=? AND old_id=?", (owner_id, identifier)
    ).fetchone()
    return row[0] if row else identifier


def resolve_message_id(db, owner_id: int, identifier: int) -> int:
    row = db.execute(
        "SELECT message_id FROM archive_message_aliases WHERE owner_id=? AND old_id=?", (owner_id, identifier)
    ).fetchone()
    return row[0] if row and row[0] is not None else identifier


def migrate_chat_identity(db):
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (CHAT_ID_INDEX,)).fetchone():
            return
        columns = {row[1] for row in db.execute("PRAGMA table_info(archive_connection_details)")}
        if "connected_at" not in columns:
            db.execute("ALTER TABLE archive_connection_details ADD COLUMN connected_at REAL NOT NULL DEFAULT 0")
        versions = {row[1] for row in db.execute("PRAGMA table_info(archive_versions)")}
        if "sequence" not in versions:
            db.execute("ALTER TABLE archive_versions ADD COLUMN sequence INTEGER")
        chats = {row[1] for row in db.execute("PRAGMA table_info(archive_chats)")}
        if "profile_at" not in chats:
            db.execute("ALTER TABLE archive_chats ADD COLUMN profile_at REAL NOT NULL DEFAULT 0")
            db.execute("UPDATE archive_chats SET profile_at=last_at")
        if "profile_update_id" not in chats:
            db.execute("ALTER TABLE archive_chats ADD COLUMN profile_update_id INTEGER NOT NULL DEFAULT 0")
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
    latest = max(
        chats,
        key=lambda chat: (
            chat["title"] != str(telegram_id) or bool(chat["username"]),
            chat["profile_at"],
            chat["profile_update_id"],
            chat["id"],
        ),
    )
    stable = next(chat for chat in chats if chat["id"] == stable_id)
    topic = stable["topic_id"] or next((chat["topic_id"] for chat in chats if chat["topic_id"]), None)
    db.execute(
        """UPDATE archive_chats SET title=?,username=?,last_at=?,excluded=?,muted=?,topic_id=?,
        profile_at=?,profile_update_id=? WHERE id=?""",
        (
            latest["title"],
            latest["username"],
            chats[0]["last_at"],
            max(chat["excluded"] for chat in chats),
            max(chat["muted"] for chat in chats),
            topic,
            latest["profile_at"],
            latest["profile_update_id"],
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
    merge_versions(db, stable, old)
    merge_media(db, keep, remove)
    db.execute("UPDATE archive_events SET message_id=? WHERE message_id=?", (keep, remove))
    db.execute(
        """UPDATE archive_events SET kind='view_once' WHERE message_id=? AND kind='reply_media'
        AND EXISTS(SELECT 1 FROM archive_events WHERE message_id=? AND kind='view_once')""",
        (keep, keep),
    )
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
        """UPDATE archive_events SET dedupe=(CASE kind WHEN 'view_once' THEN 'reply_media' ELSE kind END) || ':' || message_id
        WHERE message_id=? AND kind IN ('deleted','reply_media','view_once','protected_media')""",
        (keep,),
    )
    db.execute(
        """UPDATE archive_events SET dedupe='deleted:' || message_id
        WHERE message_id=? AND kind='unknown_deleted'""",
        (keep,),
    )
    retire_message(db, old, keep)


def merge_versions(db, stable, old):
    keep = stable["id"]
    query = f"SELECT * FROM archive_versions WHERE message_id=? ORDER BY {version_order()}"
    before = db.execute(query, (keep,)).fetchall()
    after = db.execute(query, (old["id"],)).fetchall()
    stable_by_hash = {version_hash(row): row for row in before}
    shared = stable_by_hash.keys() & {version_hash(row) for row in after}
    alignment = SequenceMatcher(
        None,
        [version_identity(row, shared) for row in before],
        [version_identity(row, shared) for row in after],
        autojunk=False,
    )
    merged_ids = []
    for tag, start_before, end_before, start_after, end_after in alignment.get_opcodes():
        left, right = before[start_before:end_before], after[start_after:end_after]
        if tag == "equal":
            for stable_version, old_version in zip(left, right, strict=True):
                merge_version_pair(db, stable_version, old_version)
                merged_ids.append(stable_version["id"])
        else:
            # Keep each captured sequence intact between shared snapshots.
            for row in merge(left, right, key=lambda version: version["changed_at"]):
                if row["message_id"] != keep:
                    same = stable_by_hash.get(version_hash(row))
                    if same:
                        # The same update can appear in contradictory arrival orders.
                        merge_version_pair(db, same, row)
                        continue
                    db.execute("UPDATE archive_versions SET message_id=? WHERE id=?", (keep, row["id"]))
                    db.execute("UPDATE archive_search SET message_id=? WHERE rowid=?", (keep, row["id"]))
                merged_ids.append(row["id"])
    # New updates at the same timestamp sort after the migrated versions.
    db.executemany(
        "UPDATE archive_versions SET sequence=? WHERE id=?",
        enumerate(merged_ids, start=-len(merged_ids)),
    )


def version_hash(version):
    return version["changed_at"], version["content_hash"]


def version_identity(version, shared):
    hashed = version_hash(version)
    if hashed in shared:
        return hashed
    payload = json.loads(version["payload"])
    return version["changed_at"], payload.get("archive_edit", 1), visible_content(payload)


def merge_version_pair(db, stable, old):
    db.execute("UPDATE archive_events SET version_id=? WHERE version_id=?", (stable["id"], old["id"]))
    if json.loads(stable["payload"]).get("archive_from_reply") and not json.loads(old["payload"]).get(
        "archive_from_reply"
    ):
        db.execute("UPDATE archive_versions SET payload=? WHERE id=?", (old["payload"], stable["id"]))
        db.execute(
            """UPDATE archive_search SET body=coalesce((SELECT body FROM archive_search WHERE rowid=?),body)
            WHERE rowid=?""",
            (old["id"], stable["id"]),
        )
    db.execute("DELETE FROM archive_versions WHERE id=?", (old["id"],))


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
        combine_stat_fields(db, keep, row, row["received"])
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
        record = dict(row)
        body = record["body"]
        record.update(
            edited=int(row["edited_at"] is not None),
            characters=len(body),
            without_text=int(not body),
            has_link=int("https://" in body.lower() or "http://" in body.lower()),
            has_reply=int(row["reply_to"] is not None),
        )
        combine_stat_fields(db, keep, record, int(bool(row["current_hash"])))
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
        """UPDATE archive_stat_events SET kind='view_once' WHERE message_id=? AND kind='reply_media'
        AND EXISTS(SELECT 1 FROM archive_stat_events WHERE message_id=? AND kind='view_once')""",
        (keep, keep),
    )
    db.execute(
        """DELETE FROM archive_stat_events WHERE message_id=? AND rowid NOT IN (
        SELECT min(rowid) FROM archive_stat_events WHERE message_id=? GROUP BY
        CASE WHEN kind IN ('deleted','unknown_deleted') THEN 'deleted' ELSE kind END,
        CASE WHEN kind IN ('deleted','unknown_deleted','reply_media','view_once','protected_media') THEN 0 ELSE occurred_at END
    )""",
        (keep, keep),
    )


def combine_stat_fields(db, keep, row, received):
    db.execute(
        """UPDATE archive_stat_messages SET
        sent_at=CASE WHEN NOT :received THEN sent_at WHEN received THEN min(sent_at,:sent_at) ELSE :sent_at END,
        sender_id=coalesce(sender_id,:sender_id), deleted_at=coalesce(min(deleted_at,:deleted_at),deleted_at,:deleted_at),
        edited=max(edited,:edited), outgoing=CASE WHEN NOT received AND :received THEN :outgoing ELSE outgoing END,
        characters=CASE WHEN NOT received AND :received THEN :characters ELSE characters END,
        has_link=CASE WHEN NOT received AND :received THEN :has_link ELSE has_link END,
        has_reply=CASE WHEN NOT received AND :received THEN :has_reply ELSE has_reply END,
        without_text=CASE WHEN NOT received AND :received THEN :without_text ELSE without_text END,
        received=max(received,:received) WHERE id=:keep""",
        dict(row) | {"received": received, "keep": keep},
    )


def combine_stat_media(db, keep, media):
    db.executemany(
        """INSERT INTO archive_stat_media(message_id,kind,files,declared_bytes) VALUES (?,?,?,?)
        ON CONFLICT(message_id,kind) DO UPDATE SET files=max(files,excluded.files),
        declared_bytes=max(declared_bytes,excluded.declared_bytes)""",
        [(keep, *row) for row in media],
    )
