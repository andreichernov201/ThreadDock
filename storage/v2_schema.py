"""Shared v2 schema additions and validation for offline legacy data."""

import re

STORAGE_BINDING = "encrypted_storage_binding_v2"

REPLY_DDL = (
    """CREATE TABLE IF NOT EXISTS reply_jobs (
 id INTEGER PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('inline','guest')),
 digest TEXT NOT NULL,
 target TEXT, requester_id INTEGER, url TEXT, mode TEXT, language TEXT,
 status TEXT NOT NULL CHECK(status IN ('queued','uploading','sending','rejected','done','failed','uncertain','expired')),
 expires_at REAL NOT NULL, keyboard_attempted INTEGER NOT NULL DEFAULT 0,
 UNIQUE(kind,digest)
);""",
    "CREATE INDEX IF NOT EXISTS reply_jobs_expiry ON reply_jobs(expires_at);",
    "CREATE INDEX IF NOT EXISTS reply_jobs_active ON reply_jobs(requester_id) WHERE requester_id IS NOT NULL;",
    """CREATE TABLE IF NOT EXISTS inline_tickets (
 digest TEXT PRIMARY KEY, requester_id INTEGER NOT NULL, url TEXT NOT NULL,
 mode TEXT NOT NULL, expires_at REAL NOT NULL
);""",
    "CREATE INDEX IF NOT EXISTS inline_tickets_expiry ON inline_tickets(expires_at);",
)

EXPORT_GRANT_DDL = (
    """CREATE TABLE IF NOT EXISTS archive_export_grants (
 task_id INTEGER PRIMARY KEY REFERENCES archive_tasks(id) ON DELETE CASCADE,
 owner_id INTEGER NOT NULL REFERENCES archive_owners(owner_id) ON DELETE CASCADE,
 channel TEXT NOT NULL CHECK(channel IN ('web','telegram')),
 session_hash TEXT REFERENCES archive_sessions(token_hash) ON DELETE CASCADE,
 CHECK((channel='web' AND session_hash IS NOT NULL) OR (channel='telegram' AND session_hash IS NULL))
);""",
    "CREATE INDEX IF NOT EXISTS archive_export_session ON archive_export_grants(session_hash);",
    """CREATE TRIGGER IF NOT EXISTS archive_export_lock AFTER UPDATE OF unlocked_until ON archive_sessions
WHEN new.unlocked_until=0 BEGIN
 DELETE FROM archive_export_grants WHERE session_hash=old.token_hash;
END;""",
    """CREATE TRIGGER IF NOT EXISTS archive_export_pin AFTER UPDATE OF pin_hash ON archive_owners BEGIN
 DELETE FROM archive_export_grants WHERE owner_id=old.owner_id;
END;""",
    """CREATE TRIGGER IF NOT EXISTS archive_export_terminal AFTER UPDATE OF status ON archive_tasks
WHEN new.kind='export' AND new.status NOT IN ('pending','running','sending') BEGIN
 DELETE FROM archive_export_grants WHERE task_id=old.id;
END;""",
)


# Only this reviewed ThreadDock schema family. Do not silently downgrade newer layouts.
TABLES = frozenset(
    [
        "archive_author_optouts",
        "archive_biometrics",
        "archive_chat_aliases",
        "archive_chats",
        "archive_connection_details",
        "archive_current_connections",
        "archive_errors",
        "archive_events",
        "archive_export_grants",
        "archive_media",
        "archive_media_cache",
        "archive_message_aliases",
        "archive_messages",
        "archive_owners",
        "archive_search",
        "archive_sessions",
        "archive_stat_events",
        "archive_stat_media",
        "archive_stat_messages",
        "archive_statistics_resets",
        "archive_tasks",
        "archive_unlock_limits",
        "archive_vault_copies",
        "archive_vault_requests",
        "archive_versions",
        "business_chats",
        "business_event_routes",
        "business_events",
        "business_requests",
        "cache",
        "cache_aliases",
        "connections",
        "deliveries",
        "download_preferences",
        "groups",
        "guest_replies",
        "inline_tickets",
        "jobs",
        "reply_jobs",
        "sender_allowlist",
        "state",
        "telegram_cache",
        "telegram_files",
    ]
)
CHAT_SOUND_DDL = """
CREATE TABLE IF NOT EXISTS chat_tool_sounds (
 bot_id INTEGER NOT NULL CHECK(bot_id>0), owner_id INTEGER NOT NULL CHECK(owner_id>0),
 clip_id TEXT NOT NULL CHECK(length(clip_id)=20), title TEXT NOT NULL CHECK(length(title) BETWEEN 1 AND 64),
 file_id TEXT NOT NULL CHECK(length(file_id) BETWEEN 1 AND 512), created_at INTEGER NOT NULL,
 PRIMARY KEY(bot_id,owner_id,clip_id)
)
"""
OPTIONAL = frozenset({"archive_vault_topic_attempts", "archive_media_removals", "chat_tool_sounds"})
# Before export permissions and durable replies landed, none of these tables existed.
EARLY_V2_MISSING = frozenset({"archive_export_grants", "inline_tickets", "reply_jobs"})


def _require_legacy(ok) -> None:
    if not ok:
        raise ValueError("Offline migration refused")


def _check_grant_parents(db) -> None:
    # SQLite accepts triggers on non-existent UPDATE OF columns; check the
    # referenced keys and fields before creating any grants or triggers.
    for table, key, kind, fields in (
        ("archive_tasks", "id", "INTEGER", {"owner_id": "INTEGER", "kind": "TEXT", "status": "TEXT"}),
        ("archive_owners", "owner_id", "INTEGER", {"pin_hash": "TEXT"}),
        ("archive_sessions", "token_hash", "TEXT", {"owner_id": "INTEGER", "unlocked_until": "REAL"}),
    ):
        columns = {
            name: (column_type, required, pk)
            for _, name, column_type, required, _, pk in db.execute(f'PRAGMA legacy.table_info("{table}")')
        }
        _require_legacy([(name, spec[0], spec[2]) for name, spec in columns.items() if spec[2]] == [(key, kind, 1)])
        for name, column_type in fields.items():
            _require_legacy(columns[name] == (column_type, int(name != "pin_hash"), 0))
    _require_legacy(
        not db.execute(
            """SELECT 1 FROM legacy.archive_tasks
               WHERE kind='export' AND status IN ('pending','running','sending') LIMIT 1"""
        ).fetchone()
    )


def _check_sound_library(db) -> None:
    # This optional table holds owner-selected references, not private archive
    # objects. Accept only the reviewed standalone schema and bounded records.
    objects = [
        tuple(row)
        for row in db.execute(
            "SELECT type,name,sql FROM legacy.sqlite_schema WHERE tbl_name='chat_tool_sounds' ORDER BY type,name"
        )
    ]
    expected = CHAT_SOUND_DDL.replace(" IF NOT EXISTS ", " ", 1).strip()
    _require_legacy(
        objects
        == [
            ("index", "sqlite_autoindex_chat_tool_sounds_1", None),
            ("table", "chat_tool_sounds", expected),
        ]
    )
    limits = {}
    for index, (bot, owner, identifier, title, file_id, created) in enumerate(
        db.execute("SELECT bot_id,owner_id,clip_id,title,file_id,created_at FROM legacy.chat_tool_sounds")
    ):
        _require_legacy(index < 2000)
        _require_legacy(type(bot) is int and bot > 0 and type(owner) is int and owner > 0)
        _require_legacy(isinstance(identifier, str) and re.fullmatch(r"[a-f0-9]{20}", identifier))
        _require_legacy(isinstance(title, str) and 1 <= len(title.strip()) <= 64 and "\0" not in title)
        _require_legacy(
            isinstance(file_id, str) and 1 <= len(file_id) <= 512 and file_id.isascii() and file_id.isprintable()
        )
        _require_legacy(type(created) is int and created > 0)
        scope = (bot, owner)
        limits[scope] = limits.get(scope, 0) + 1
        _require_legacy(limits[scope] <= 50)


def validate_legacy_source(db) -> frozenset[str]:
    _require_legacy(db.execute("PRAGMA legacy.user_version").fetchone() == (2,))
    _require_legacy(db.execute("PRAGMA legacy.integrity_check").fetchall() == [("ok",)])
    _require_legacy(not db.execute("PRAGMA legacy.foreign_key_check").fetchone())
    tables = dict(
        db.execute(
            """SELECT name,type FROM pragma_table_list WHERE schema='legacy'
               AND type IN ('table','virtual') AND name NOT GLOB 'sqlite_*'"""
        )
    )
    present = frozenset(tables)
    _require_legacy(present <= TABLES | OPTIONAL)
    if "chat_tool_sounds" in present:
        _check_sound_library(db)
    missing = TABLES - present
    _require_legacy(not missing or missing == EARLY_V2_MISSING)
    if missing:
        _check_grant_parents(db)
    _require_legacy({name for name, kind in tables.items() if kind == "virtual"} == {"archive_search"})
    _require_legacy(not db.execute("SELECT 1 FROM legacy.state WHERE key=?", (STORAGE_BINDING,)).fetchone())
    _require_legacy(
        not db.execute(
            """SELECT 1 FROM legacy.archive_messages m JOIN legacy.archive_chats c ON c.id=m.chat_id
                WHERE m.owner_id<>c.owner_id
               UNION ALL SELECT 1 FROM legacy.archive_versions v JOIN legacy.archive_messages m ON m.id=v.message_id
                WHERE v.owner_id<>m.owner_id
               UNION ALL SELECT 1 FROM legacy.archive_media a JOIN legacy.archive_messages m ON m.id=a.message_id
                WHERE a.owner_id<>m.owner_id
               UNION ALL SELECT 1 FROM legacy.archive_search s LEFT JOIN legacy.archive_versions v ON v.id=s.rowid
                WHERE v.id IS NULL OR v.owner_id IS NOT s.owner_id OR v.message_id IS NOT s.message_id
               UNION ALL SELECT 1 FROM legacy.archive_versions v LEFT JOIN legacy.archive_search s ON s.rowid=v.id
                WHERE s.rowid IS NULL"""
        ).fetchone()
    )
    return present
