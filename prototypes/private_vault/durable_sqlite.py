"""Common durability gate for archive commits that precede file removal."""

import sqlite3

DURABLE_JOURNALS = frozenset({"delete", "truncate", "persist", "wal"})


def has_durable_writes(db: sqlite3.Connection) -> bool:
    return (
        db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        and db.execute("PRAGMA main.synchronous").fetchone()[0] in (2, 3)  # FULL or EXTRA
        and db.execute("PRAGMA main.journal_mode").fetchone()[0] in DURABLE_JOURNALS
    )
