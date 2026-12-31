"""Connect the inactive timeline to an independently pinned erasure witness."""

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from archive.private_vault import SealedRecord
from archive.private_vault_enrollment import VaultAccessDenied
from archive.private_vault_read import PairedHpkeReadScope
from prototypes.private_vault.backup import ErasureCheckpoint, VaultBackupError
from prototypes.private_vault.erasure_authority import ErasureReadAuthority, ErasureReadGuard
from prototypes.private_vault.timeline_store import ReadErasureScope, SQLiteCiphertextHistory, current_erasure


@dataclass(frozen=True, slots=True)
class _TimelineView:
    owner_id: int
    history: SQLiteCiphertextHistory
    erasure: ReadErasureScope
    guard: ErasureReadGuard
    expected: Callable[[], ErasureCheckpoint]

    def scope(self, owner_id: int) -> PairedHpkeReadScope:
        if owner_id != self.owner_id:
            raise VaultAccessDenied("Private timeline view belongs to another account")
        with current_erasure(self.guard, self.expected) as head:
            return self.history.managed_scope(owner_id, head)

    def erased_attachments(self, parent_ids: list[str]) -> list[str]:
        selected = set(parent_ids)
        with current_erasure(self.guard, self.expected) as head:
            return sorted(
                {
                    item.attachments[0].record_id
                    for item in head.erasures_for(self.erasure.vault_id)
                    if item.attachment_selection and item.attachment_parent in selected
                }
            )

    def available_attachments(self, scope, parent_ids, *, now):
        with current_erasure(self.guard, self.expected):
            if scope.owner_id != self.owner_id:
                raise VaultAccessDenied("Wrong private attachment owner")
            return self.history.available_attachments(scope, parent_ids, now=now, erasure_scope=self.erasure)

    def delta_bounds(self, scope, mode, base, target, *, now):
        with current_erasure(self.guard, self.expected):
            if scope.owner_id != self.owner_id:
                raise VaultAccessDenied("Wrong private delta owner")
            return self.history.delta_bounds(scope, mode, base, target, now=now)

    def delta(self, scope, bounds, *, after, limit, now):
        with current_erasure(self.guard, self.expected):
            if scope.owner_id != self.owner_id:
                raise VaultAccessDenied("Wrong private delta owner")
            return self.history.delta_managed(
                scope, bounds, after=after, limit=limit, now=now, erasure_scope=self.erasure
            )

    async def read(self, scope: PairedHpkeReadScope, *, after: str, limit: int, now: int) -> tuple[SealedRecord, ...]:
        if self.owner_id != scope.owner_id:
            raise VaultAccessDenied("Private timeline view belongs to another account")
        with current_erasure(self.guard, self.expected):
            return self.history.read_managed(scope, after=after, limit=limit, now=now, erasure_scope=self.erasure)


class SQLiteManagedCiphertextHistory:
    def __init__(
        self,
        history: SQLiteCiphertextHistory,
        *,
        witness: ErasureReadAuthority,
        expected_erasure: Callable[[], ErasureCheckpoint],
    ):
        self._history, self._witness, self._expected = history, witness, expected_erasure

    @contextmanager
    def view(self, owner_id: int) -> Iterator[_TimelineView]:
        try:
            with self._witness.read_guard(expected=self._expected()) as guard:
                with current_erasure(guard, self._expected) as head:
                    scope = self._history.managed_scope(owner_id, head)
                    erasure = ReadErasureScope(head, scope.vault_id)
                yield _TimelineView(owner_id, self._history, erasure, guard, self._expected)
        except (VaultBackupError, sqlite3.Error):
            raise VaultAccessDenied("Private timeline erasure evidence is unavailable") from None
