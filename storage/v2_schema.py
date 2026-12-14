"""Only the three additive v2 tables shared by Core and the isolated backup image."""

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
