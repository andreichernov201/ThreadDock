"""Read the inactive vault's ciphertext index, not the bot archive or its FTS."""

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from archive.private_vault import (
    HPKE_MAGIC,
    HPKE_OVERHEAD,
    MAX_RECORD_BYTES,
    OPAQUE_ID,
    RecordRef,
    SealedRecord,
    key_fingerprint,
)
from archive.private_vault_attachment_read import AttachmentReadPermit, AttachmentSelection
from archive.private_vault_enrollment import VaultAccessDenied
from archive.private_vault_read import (
    ACCOUNT_PAGE_RECORDS,
    PAGE_BASE64_BYTES,
    PAGE_RECORDS,
    PairedHpkeReadScope,
    ReadErasurePosition,
)
from prototypes.private_vault.author_policy import AuthorCheckpoint
from prototypes.private_vault.backup import AuthoritativeErasureHead, ErasureCheckpoint
from prototypes.private_vault.owner_erasure import has_owner_reset_reservation, require_vault_floor
from prototypes.private_vault.sqlite_store import SQLiteVaultStore

if TYPE_CHECKING:
    from prototypes.private_vault.erasure_authority import ErasureReadGuard


@contextmanager
def current_erasure(
    guard: "ErasureReadGuard", expected: Callable[[], ErasureCheckpoint]
) -> Iterator[AuthoritativeErasureHead]:
    """Pin the external view only while checking local ciphertext authorization."""
    with guard.fence() as head:
        if head is not guard.head or head.checkpoint != expected():
            raise VaultAccessDenied("Private erasure state changed during reading")
        yield head


@dataclass(frozen=True, slots=True)
class ReadErasureScope:
    head: AuthoritativeErasureHead
    vault_id: str
    blocked: frozenset[bytes] = field(init=False, repr=False)
    floor: int = field(init=False)
    blocked_entries: frozenset[tuple[str, str]] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        reset = self.head.reset_for(self.vault_id)
        object.__setattr__(self, "floor", 0 if reset is None else reset.selection.next_epoch)
        object.__setattr__(
            self,
            "blocked",
            frozenset(
                author_tag
                for exclusion in self.head.exclusions
                for vault_id, author_tag in exclusion.targets
                if vault_id == self.vault_id
            ),
        )

        object.__setattr__(
            self,
            "blocked_entries",
            frozenset(scope for item in self.head.erasures_for(self.vault_id) for scope in item.exclusions()),
        )

    def require_row(
        self,
        tag: object,
        expires_at: int | None,
        consent_epoch: int,
        identity: str,
        route: str | None,
        *,
        kind: str = "record",
    ) -> None:
        if (
            not isinstance(tag, bytes)
            or len(tag) != 32
            or tag in self.blocked
            or (kind, identity) in self.blocked_entries
            or ("route", route) in self.blocked_entries
            or consent_epoch < self.floor
            or (expires_at is not None and expires_at <= self.head.expiry_through)
        ):
            raise VaultAccessDenied("Private history row is outside the witnessed erasure policy")


class SQLiteCiphertextHistory:
    def __init__(
        self,
        database: sqlite3.Connection,
        *,
        author_key: bytes,
        trusted_head: Callable[[], AuthorCheckpoint] | None = None,
    ):
        self._db, self._author_key = database, author_key
        self._vault = SQLiteVaultStore(database, author_key=author_key)
        self._authority = trusted_head
        self._verified_head: AuthorCheckpoint | None = None

    @contextmanager
    def _snapshot(self) -> Iterator[None]:
        if self._db.in_transaction:
            raise VaultAccessDenied("Private history connection is already in use")
        with self._db:
            self._db.execute("BEGIN")
            yield

    def _scope(
        self, owner_id: int, expected: AuthorCheckpoint, *, witness: ReadErasurePosition | None = None
    ) -> PairedHpkeReadScope:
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
            witness,
        )

    def _unmanaged_scope(self, owner_id: int) -> PairedHpkeReadScope:
        if (
            self._authority is None
            or self._db.execute("SELECT 1 FROM main.private_vault_erasure_applied LIMIT 1").fetchone()
        ):
            raise VaultAccessDenied("Private history requires the managed read authority")
        return self._scope(owner_id, self._authority())

    def scope(self, owner_id: int) -> PairedHpkeReadScope:
        with self._snapshot():
            return self._unmanaged_scope(owner_id)

    def _managed_scope(self, owner_id: int, erasure: AuthoritativeErasureHead) -> PairedHpkeReadScope:
        position = erasure.checkpoint
        if position.authority != "witness-v1":
            raise VaultAccessDenied("Private history requires verified witness evidence")
        erasure.require_marker(self._db)
        scope = self._scope(
            owner_id,
            erasure.author_checkpoint,
            witness=ReadErasurePosition(position.lineage, position.sequence, position.head_digest),
        )
        if has_owner_reset_reservation(self._db, scope.vault_id):
            raise VaultAccessDenied("The vault clear is not yet finalized")
        if reset := erasure.reset_for(scope.vault_id):
            require_vault_floor(self._db, reset, author_key=self._author_key)
        return scope

    def managed_scope(self, owner_id: int, erasure: AuthoritativeErasureHead) -> PairedHpkeReadScope:
        with self._snapshot():
            return self._managed_scope(owner_id, erasure)

    def available_attachments(self, scope, parent_ids, *, now, erasure_scope):
        if not parent_ids:
            return []
        slots = ",".join("?" for _ in parent_ids)
        with self._snapshot():
            if self._managed_scope(scope.owner_id, erasure_scope.head) != scope:
                raise VaultAccessDenied("Private attachment view changed")
            rows = self._db.execute(
                f"""SELECT a.parent_id,a.record_id,a.expires_at,a.consent_epoch,
                r.expires_at AS parent_expiry,r.author_tag,h.route_id
                FROM private_vault_attachments a
                JOIN private_vault_records_v2 r ON (r.vault_id,r.record_id)=(a.vault_id,a.parent_id)
                JOIN private_vault_ordinary_captures c ON (c.vault_id,c.record_id)=(a.vault_id,a.record_id)
                LEFT JOIN private_vault_live_history h ON (h.vault_id,h.record_id)=(r.vault_id,r.record_id)
                WHERE a.vault_id=? AND a.parent_id IN ({slots})
                  AND a.key_epoch=r.key_epoch AND a.consent_epoch=r.consent_epoch AND a.key_epoch=?
                  AND a.recipient_fingerprint=? AND r.recipient_fingerprint=?
                  AND (a.expires_at IS NULL OR a.expires_at>?) AND (r.expires_at IS NULL OR r.expires_at>?)
                  AND (h.retained IS NULL OR h.retained=1) AND r.author_tag IS NOT NULL""",
                (
                    scope.vault_id,
                    *parent_ids,
                    scope.key_epoch,
                    scope.attachment_fingerprint,
                    scope.fingerprint,
                    now,
                    now,
                ),
            )
            result = []
            for row in rows:
                erasure_scope.require_row(
                    row["author_tag"], row["parent_expiry"], row["consent_epoch"], row["parent_id"], row["route_id"]
                )
                erasure_scope.require_row(
                    row["author_tag"],
                    row["expires_at"],
                    row["consent_epoch"],
                    row["record_id"],
                    row["route_id"],
                    kind="attachment",
                )
                result.append([row["parent_id"], row["record_id"]])
            return result

    def publish_thumbnail(self, selection, ciphertext, quota):
        from archive.private_thumbnail import MAX_SEALED

        if not (
            isinstance(ciphertext, bytes)
            and HPKE_OVERHEAD < len(ciphertext) <= MAX_SEALED
            and ciphertext.startswith(HPKE_MAGIC)
        ):
            raise VaultAccessDenied("Invalid private thumbnail")
        with self._vault._write():
            if self.thumbnail(selection) is not None:
                return
            if self._vault.media_bytes(selection.parent.vault_id) + len(ciphertext) > quota:
                raise VaultAccessDenied("Private thumbnail quota reached")
            self._db.execute(
                "INSERT INTO private_vault_media_thumbs VALUES(?,?,?)",
                (selection.parent.vault_id, selection.attachment.record_id, ciphertext),
            )
            self._db.execute(
                """UPDATE private_vault_live_history SET ciphertext_bytes=ciphertext_bytes+?
                WHERE (vault_id,record_id)=(?,?)""",
                (len(ciphertext), selection.parent.vault_id, selection.parent.record_id),
            )

    def thumbnail(self, selection: AttachmentSelection) -> bytes | None:
        row = self._db.execute(
            """SELECT t.ciphertext FROM private_vault_media_thumbs t
            JOIN private_vault_attachments a ON (a.vault_id,a.record_id)=(t.vault_id,t.child_id)
            WHERE t.vault_id=? AND t.child_id=? AND a.parent_id=?""",
            (selection.parent.vault_id, selection.attachment.record_id, selection.parent.record_id),
        ).fetchone()
        return row[0] if row is not None else None

    def attachment(
        self, owner_id: int, selection: AttachmentSelection, *, now: int, erasure_scope: ReadErasureScope
    ) -> AttachmentReadPermit:
        parent_ref, child_ref = selection.parent, selection.attachment
        erasure = erasure_scope.head
        # This read snapshot ends before opening or transferring any file bytes.
        with self._snapshot():
            scope = self._managed_scope(owner_id, erasure)
            state = self._vault.paired_status(owner_id)
            if (
                erasure_scope.vault_id != scope.vault_id
                or state is None
                or (parent_ref.vault_id, parent_ref.key_epoch, parent_ref.recipient_fingerprint)
                != (scope.vault_id, scope.key_epoch, scope.fingerprint)
                or child_ref.recipient_fingerprint != scope.attachment_fingerprint
            ):
                raise VaultAccessDenied("Private attachment is not available")
            eligible = self._db.execute(
                """SELECT r.author_tag,h.route_id FROM private_vault_ordinary_captures c
                   JOIN private_vault_records_v2 r ON (r.vault_id,r.record_id)=(c.vault_id,?)
                   LEFT JOIN private_vault_live_history h ON (h.vault_id,h.record_id)=(r.vault_id,r.record_id)
                   WHERE (c.vault_id,c.record_id)=(?,?) AND r.author_tag IS NOT NULL
                   AND (h.retained IS NULL OR h.retained=1)""",
                (parent_ref.record_id, scope.vault_id, child_ref.record_id),
            ).fetchone()
            if eligible is None:
                raise VaultAccessDenied("Private attachment is outside the author erasure policy")
            erasure_scope.require_row(
                eligible["author_tag"],
                parent_ref.expires_at,
                parent_ref.consent_epoch,
                parent_ref.record_id,
                eligible["route_id"],
            )
            erasure_scope.require_row(
                eligible["author_tag"],
                child_ref.expires_at,
                child_ref.consent_epoch,
                child_ref.record_id,
                eligible["route_id"],
                kind="attachment",
            )
            record = self._vault.get(owner_id, parent_ref.record_id, now=now)
            child = self._vault.get_attachment(owner_id, child_ref.record_id, now=now)
            if (
                record is None
                or record.ref != parent_ref
                or not _is_hpke(record.ciphertext)
                or child is None
                or child.ref != child_ref
                or child.parent_id != parent_ref.record_id
            ):
                raise VaultAccessDenied("Private attachment index does not match")
            head = erasure.checkpoint
            return AttachmentReadPermit(
                selection, scope, state.consent_epoch, (head.lineage, head.sequence, head.head_digest), child.receipt
            )

    async def read(self, scope: PairedHpkeReadScope, *, after: str, limit: int, now: int) -> tuple[SealedRecord, ...]:
        with self._snapshot():
            if self._unmanaged_scope(scope.owner_id) != scope:
                raise VaultAccessDenied("Invalid private timeline selection")
            return self._records(scope, after=after, limit=limit, now=now)

    def read_managed(
        self, scope: PairedHpkeReadScope, *, after: str, limit: int, now: int, erasure_scope: ReadErasureScope
    ) -> tuple[SealedRecord, ...]:
        with self._snapshot():
            if (
                erasure_scope.vault_id != scope.vault_id
                or self._managed_scope(scope.owner_id, erasure_scope.head) != scope
            ):
                raise VaultAccessDenied("Invalid managed private timeline selection")
            return self._records(scope, after=after, limit=limit, now=now, erasure_scope=erasure_scope)

    def delta_bounds(self, scope, mode, base, target, *, now):
        from prototypes.private_vault.timeline_index import delta_bounds

        return delta_bounds(self._db, scope.owner_id, mode, now, base, target, scope.vault_id)

    def delta_managed(self, scope, bounds, *, after, limit, now, erasure_scope):
        with self._snapshot():
            if self._managed_scope(scope.owner_id, erasure_scope.head) != scope:
                raise VaultAccessDenied("Invalid private delta selection")
            return self._records(scope, after=after, limit=limit, now=now, erasure_scope=erasure_scope, delta=bounds)

    def _records(
        self,
        scope: PairedHpkeReadScope,
        *,
        after: str,
        limit: int,
        now: int,
        erasure_scope: ReadErasureScope | None = None,
        delta: tuple[int, int] | None = None,
    ) -> tuple[SealedRecord, ...]:
        maximum = ACCOUNT_PAGE_RECORDS if erasure_scope is not None else PAGE_RECORDS
        if (after and not OPAQUE_ID.fullmatch(after)) or not 1 <= limit <= maximum:
            raise VaultAccessDenied("Invalid private timeline selection")
        # Seek the covering time index first. Joining the whole ciphertext table
        # and sorting all retained history would make every page cost O(history).
        if delta is not None:
            stream = """(SELECT DISTINCT record_id FROM temp.td_delta_rows
                       WHERE vault_id=? AND seq>? AND seq<=? AND record_id>?) d
                CROSS JOIN private_vault_page_order o ON o.record_id=d.record_id
                CROSS JOIN private_vault_records_v2 r ON (r.vault_id,r.record_id)=(o.vault_id,o.record_id)"""
            order = "o.record_id"
            where, parameters = "o.vault_id=? AND o.visible=1", [scope.vault_id, *delta, after, scope.vault_id]
        elif erasure_scope is not None:
            stream = """private_vault_page_order o INDEXED BY private_vault_page_seek
                CROSS JOIN private_vault_records_v2 r ON (r.vault_id,r.record_id)=(o.vault_id,o.record_id)"""
            order = "o.event_key,o.sequence_key,o.record_id"
            where, parameters = "o.vault_id=? AND o.visible=1", [scope.vault_id]
            if after:
                anchor = self._db.execute(
                    """SELECT event_key,sequence_key FROM private_vault_page_order
                    WHERE vault_id=? AND record_id=? AND visible=1""",
                    (scope.vault_id, after),
                ).fetchone()
                if anchor is None:
                    raise VaultAccessDenied("Timeline cursor no longer available")
                where += " AND (o.event_key,o.sequence_key,o.record_id)>(?,?,?)"
                parameters.extend((*anchor, after))
        else:
            stream, order = "private_vault_records_v2 r", "r.record_id"
            where, parameters = (
                "r.vault_id=? AND r.record_id>? AND (h.retained IS NULL OR h.retained=1)",
                [scope.vault_id, after],
            )
        rows = self._db.execute(
            f"""SELECT r.record_id,r.consent_epoch,r.expires_at,r.author_tag,h.route_id,
                       CASE WHEN length(r.ciphertext)<=? THEN r.ciphertext END AS ciphertext
                FROM {stream} LEFT JOIN private_vault_live_history h
                ON (h.vault_id,h.record_id)=(r.vault_id,r.record_id)
                WHERE {where} AND (h.retained IS NULL OR h.retained=1) AND r.key_epoch=? AND r.recipient_fingerprint=? AND r.author_tag IS NOT NULL
                AND (r.expires_at IS NULL OR r.expires_at>?) ORDER BY {order} LIMIT ?""",
            (MAX_RECORD_BYTES + HPKE_OVERHEAD, *parameters, scope.key_epoch, scope.fingerprint, now, limit + 1),
        )
        records = []
        encoded_size = 0
        for row in rows:
            if erasure_scope is not None:
                erasure_scope.require_row(
                    row["author_tag"], row["expires_at"], row["consent_epoch"], row["record_id"], row["route_id"]
                )
            ciphertext = row["ciphertext"]
            if not _is_hpke(ciphertext):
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
            # One lookahead row is sufficient to issue a continuation.
            encoded_size += 4 * ((len(ciphertext) + 2) // 3)
            if encoded_size > PAGE_BASE64_BYTES:
                break
        return tuple(records)


def _is_hpke(ciphertext: object) -> bool:
    return (
        isinstance(ciphertext, bytes)
        and HPKE_OVERHEAD < len(ciphertext) <= MAX_RECORD_BYTES + HPKE_OVERHEAD
        and ciphertext.startswith(HPKE_MAGIC)
    )
