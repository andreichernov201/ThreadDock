"""Separate ciphertext-only storage used by the offline experiment."""

import sqlite3

from archive.private_vault import RecordRef, SealedRecord

EXPERIMENT_SCHEMA = """
CREATE TABLE private_vault_records_v1 (
 vault_id TEXT NOT NULL,
 record_id TEXT NOT NULL,
 key_epoch INTEGER NOT NULL,
 expires_at INTEGER,
 ciphertext BLOB NOT NULL,
 PRIMARY KEY (vault_id, record_id)
) STRICT, WITHOUT ROWID;
CREATE INDEX private_vault_expiry_v1 ON private_vault_records_v1(expires_at) WHERE expires_at IS NOT NULL;
"""


class RecordConflict(ValueError):
    pass


class SQLiteVaultRecords:
    def __init__(self, database: sqlite3.Connection):
        self._db = database

    def append(self, record: SealedRecord, *, now: int) -> bool:
        """Retry the same sealed record, never overwrite an existing identity."""
        ref = record.ref
        if ref.expires_at is not None and ref.expires_at <= now:
            raise ValueError("Private record already expired")
        with self._db:
            inserted = self._db.execute(
                """INSERT INTO private_vault_records_v1(vault_id,record_id,key_epoch,expires_at,ciphertext)
                VALUES (?,?,?,?,?) ON CONFLICT(vault_id,record_id) DO NOTHING""",
                (ref.vault_id, ref.record_id, ref.key_epoch, ref.expires_at, record.ciphertext),
            ).rowcount
            if not inserted and self.get(ref.vault_id, ref.record_id, now=now) != record:
                raise RecordConflict("Private record identity is already in use")
            return bool(inserted)

    def get(self, vault_id: str, record_id: str, *, now: int) -> SealedRecord | None:
        """Vault scope is selected by the caller, not by inspecting the encrypted record."""
        row = self._db.execute(
            """SELECT key_epoch,expires_at,ciphertext FROM private_vault_records_v1
            WHERE vault_id=? AND record_id=? AND (expires_at IS NULL OR expires_at>?)""",
            (vault_id, record_id, now),
        ).fetchone()
        if row is None:
            return None
        key_epoch, expires_at, ciphertext = row
        return SealedRecord(RecordRef(vault_id, record_id, key_epoch, expires_at), ciphertext)

    def purge_expired(self, *, now: int) -> int:
        with self._db:
            return self._db.execute("DELETE FROM private_vault_records_v1 WHERE expires_at<=?", (now,)).rowcount
