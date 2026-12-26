"""Owner-scoped expiry for hidden capture only. No default process starts it."""

import asyncio
import logging
import math
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from archive.blobs import sync_directory
from archive.private_vault_enrollment import VaultAccessDenied
from archive.protected import finish_io
from prototypes.private_vault.attachment_store import CiphertextFiles, ExpiredHiddenObject
from prototypes.private_vault.sqlite_store import MAX_HIDDEN_SWEEP_BATCH, SQLiteVaultStore

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class HiddenSweepResult:
    expired_records: int
    removed_objects: int


class HiddenContextSweeper:
    """One maintenance loop per opened store and explicit owner scope."""

    def __init__(
        self,
        store: SQLiteVaultStore,
        files: CiphertextFiles,
        *,
        owner_id: int,
        vault_id: str,
        batch_size: int = 16,
        clock: Callable[[], int] = lambda: int(time.time()),
    ):
        if type(batch_size) is not int or not 1 <= batch_size <= MAX_HIDDEN_SWEEP_BATCH:
            raise ValueError("Invalid hidden expiry batch size")
        self._store, self._files = store, files
        self._owner_id, self._vault_id = owner_id, vault_id
        self._batch_size, self._clock = batch_size, clock
        self._lock = asyncio.Lock()

    def _unlink(self, archive_root: Path, objects: tuple[ExpiredHiddenObject, ...]) -> int:
        # FULL SQLite writes do not necessarily sync the rollback journal's directory.
        sync_directory(archive_root)
        return self._files.remove_expired_hidden(objects)

    async def sweep_once(self, *, include_retained: bool = False) -> HiddenSweepResult:
        async with self._lock:
            archive_root = self._store.require_hidden_objects(self._files)
            batch = self._store.expire_hidden(
                self._owner_id,
                self._vault_id,
                now=self._clock(),
                limit=self._batch_size,
                include_retained=include_retained,
            )
            removed = 0
            if batch.objects:
                removed = await finish_io(self._unlink, archive_root, batch.objects)
                self._store.complete_hidden_expiry(self._owner_id, self._vault_id, batch.objects)
            return HiddenSweepResult(batch.removed_records, removed)

    async def run(self, stop: asyncio.Event, *, interval: float = 60) -> None:
        if not math.isfinite(interval) or interval <= 0:
            raise ValueError("Invalid hidden expiry interval")
        reported = False
        while not stop.is_set():
            try:
                await self.sweep_once()
            except (OSError, sqlite3.Error, VaultAccessDenied, ValueError):
                if not reported:
                    logger.warning("private_archive_hidden_sweep unavailable")
                reported = True
            else:
                reported = False
            try:
                await asyncio.wait_for(stop.wait(), interval)
            except TimeoutError:
                continue
