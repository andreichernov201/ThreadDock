"""Open only a previously migrated ThreadDock database; no provisioning or fallback."""

import stat
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True, slots=True)
class SqlCipher:
    """Explicit adapter; the composing process supplies an independent 256-bit key."""

    key: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.key, bytes) or len(self.key) != 32:
            raise ValueError("Expected a 256-bit database key")

    def open_existing(self, path: Path, *, readonly: bool = False):
        # Optional at import time. Missing native bindings must stop this path.
        import sqlcipher3 as sql

        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or not info.st_size or info.st_nlink != 1:
            raise ValueError("Expected a populated database on a private volume")
        uri = path.absolute().as_uri() + ("?mode=ro" if readonly else "?mode=rw")
        db = sql.connect(uri, uri=True, timeout=1)
        try:
            # Match the protocol of the offline migration. No keys in SQL text.
            db.set_key(self.key.hex())
            db.execute("PRAGMA cipher_log_level=NONE")
            version = db.execute("PRAGMA cipher_version").fetchone()
            if not version or not version[0]:
                raise RuntimeError("SQLCipher unavailable")
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("PRAGMA foreign_keys=ON")
            if db.execute("PRAGMA temp_store").fetchone()[0] != 2:
                raise RuntimeError("In-memory temporary storage unavailable")
            if readonly:
                db.execute("PRAGMA query_only=ON")
            # SQLCipher defers key validation until the first page is read.
            # Check for the state and jobs tables before application setup. This is not a full schema check.
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            if not {"state", "jobs"}.issubset(tables):
                raise ValueError("Expected an existing ThreadDock database")
            db.row_factory = sql.Row
            return db
        except BaseException:
            db.close()
            raise
