"""Copy a stopped synthetic SQLite fixture to a fresh SQLCipher database."""

import os
from contextlib import contextmanager
from pathlib import Path

import sqlcipher3 as sql


def _passphrase(key: bytes) -> str:
    if len(key) != 32:
        raise ValueError("Expected a random 256-bit laboratory secret")
    return key.hex()


@contextmanager
def encrypted_connection(path: Path, key: bytes):
    # No implicit file creation. Never interpolate key material into a statement.
    db = sql.connect(path.as_uri() + "?mode=rw", uri=True)
    try:
        db.set_key(_passphrase(key))
        db.execute("PRAGMA cipher_log_level=NONE")
        if not db.execute("PRAGMA cipher_version").fetchone():
            raise RuntimeError("SQLCipher unavailable")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("SELECT count(*) FROM sqlite_master").fetchone()
        db.row_factory = sql.Row
        yield db
    finally:
        db.close()


def verify(db: sql.Connection) -> None:
    if db.execute("PRAGMA cipher_integrity_check").fetchall():
        raise ValueError("Cipher integrity check failed")
    if [row[0] for row in db.execute("PRAGMA integrity_check")] != ["ok"]:
        raise ValueError("SQLite integrity check failed")
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("Foreign key check failed")
    db.execute("BEGIN")
    try:
        db.execute("INSERT INTO archive_search(archive_search) VALUES ('integrity-check')")
    finally:
        db.rollback()


def _counts(db: sql.Connection, schema: str) -> dict[str, int]:
    """Compare user tables and FTS virtual tables, excluding SQLite internals."""
    totals = {}
    for (name,) in db.execute(
        "SELECT name FROM pragma_table_list WHERE schema=? AND type IN ('table', 'virtual') AND name NOT GLOB 'sqlite_*'",
        (schema,),
    ):
        quoted = '"' + name.replace('"', '""') + '"'
        totals[name] = db.execute(f"SELECT count(*) FROM {schema}.{quoted}").fetchone()[0]
    return totals


def copy_stopped(source: Path, target: Path, key: bytes, *, previous: bytes | None = None) -> None:
    """Always write a new copy. A live database is outside this experiment."""
    if not source.is_file() or source.is_symlink():
        raise ValueError("Expected a stopped fixture")
    for path in (source, target):
        for suffix in ("-wal", "-shm", "-journal"):
            if os.path.lexists(str(path) + suffix):
                raise ValueError("A database sidecar exists")
    os.close(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    try:
        with encrypted_connection(target, key) as db:
            db.execute(
                "ATTACH DATABASE ? AS original KEY ?",
                (source.as_uri() + "?mode=ro&immutable=1", "" if previous is None else _passphrase(previous)),
            )
            version = int(db.execute("PRAGMA original.user_version").fetchone()[0])
            counts = _counts(db, "original")
            db.execute("SELECT sqlcipher_export('main', 'original')").fetchall()
            db.execute(f"PRAGMA main.user_version={version}")
            db.execute("DETACH DATABASE original")
            if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise RuntimeError("WAL unavailable")
        with encrypted_connection(target, key) as db:
            verify(db)
            if _counts(db, "main") != counts:
                raise ValueError("Different table counts after copy")
    except BaseException:
        target.unlink(missing_ok=True)
        raise
