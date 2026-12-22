"""Read the inactive vault's ciphertext index, not the bot archive or its FTS."""

import sqlite3
from collections.abc import Callable

from archive.private_vault import (
    HPKE_MAGIC,
    HPKE_OVERHEAD,
    MAX_RECORD_BYTES,
    OPAQUE_ID,
    RecordRef,
    SealedRecord,
    key_fingerprint,
)
from archive.private_vault_enrollment import VaultAccessDenied
from archive.private_vault_read import PAGE_RECORDS, PairedHpkeReadScope
from prototypes.private_vault.author_policy import AuthorCheckpoint
from prototypes.private_vault.sqlite_store import SQLiteVaultStore


class SQLiteCiphertextHistory:
    def __init__(
        self, database: sqlite3.Connection, *, author_key: bytes, trusted_head: Callable[[], AuthorCheckpoint]
    ):
        self._db = database
        self._vault = SQLiteVaultStore(database, author_key=author_key)
        self._authority = trusted_head
        self._verified_head: AuthorCheckpoint | None = None

    def scope(self, owner_id: int) -> PairedHpkeReadScope:
        expected = self._authority()
        if not isinstance(expected, AuthorCheckpoint) or self._vault.author_checkpoint() != expected:
            raise VaultAccessDenied("Private erasure authority differs from the active history")
        if expected != self._verified_head:
            self._vault.verify_author_checkpoint(expected)
            self._verified_head = expected
        state = self._vault.paired_status(owner_id)
        if state is None or state.key_pair is None:
            raise VaultAccessDenied("Private timeline requires a verified key pair")
        return PairedHpkeReadScope(
            state.owner_id,
            state.vault_id,
            state.key_epoch,
            key_fingerprint(state.key_pair.record_key),
            key_fingerprint(state.key_pair.attachment_key),
            expected.revision,
            expected.mac,
        )

    async def read(self, scope: PairedHpkeReadScope, *, after: str, limit: int, now: int) -> tuple[SealedRecord, ...]:
        if (
            self.scope(scope.owner_id) != scope
            or (after and not OPAQUE_ID.fullmatch(after))
            or not 1 <= limit <= PAGE_RECORDS
        ):
            raise VaultAccessDenied("Invalid private timeline selection")
        rows = self._db.execute(
            """SELECT r.record_id,r.consent_epoch,r.expires_at,
                      CASE WHEN length(r.ciphertext)<=? THEN r.ciphertext END AS ciphertext
               FROM private_vault_records_v2 r JOIN private_vaults v ON v.vault_id=r.vault_id
               WHERE v.owner_id=? AND r.vault_id=? AND v.key_epoch=r.key_epoch AND r.key_epoch=?
               AND r.recipient_fingerprint=? AND r.record_id>? AND r.author_tag IS NOT NULL
               AND (r.expires_at IS NULL OR r.expires_at>?)
               ORDER BY r.record_id LIMIT ?""",
            (
                MAX_RECORD_BYTES + HPKE_OVERHEAD,
                scope.owner_id,
                scope.vault_id,
                scope.key_epoch,
                scope.fingerprint,
                after,
                now,
                limit + 1,
            ),
        ).fetchall()
        records = []
        for row in rows:
            ciphertext = row["ciphertext"]
            if (
                not isinstance(ciphertext, bytes)
                or not ciphertext.startswith(HPKE_MAGIC)
                or len(ciphertext) <= HPKE_OVERHEAD
            ):
                raise VaultAccessDenied("Unsupported private timeline record format")
            records.append(
                SealedRecord(
                    RecordRef(
                        scope.vault_id,
                        row["record_id"],
                        scope.key_epoch,
                        row["consent_epoch"],
                        scope.fingerprint,
                        row["expires_at"],
                    ),
                    ciphertext,
                )
            )
        return tuple(records)
