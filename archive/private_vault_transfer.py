"""Authenticated owner transfers from the existing protected archive."""

import asyncio
import hmac
import json
import logging
import time
from collections import Counter
from contextlib import asynccontextmanager, closing, contextmanager
from dataclasses import asdict, dataclass, replace
from uuid import uuid4

from aiohttp import web

from archive.account_privacy import HISTORY_TRANSFER, PENDING
from archive.categories import FEED_KINDS
from archive.import_source_snapshot import TransferBudget, source_snapshot
from archive.import_staging import AUTHOR_ERASURE, stage_author_plan, verified_author_plan, verify_author_cleanup
from archive.import_staging import author_erasure_pending as stage_erasure_pending
from archive.intake import ArchiveWriteMode
from archive.private_vault_default import author_erasure_pending
from archive.private_vault_enrollment import VaultAccessDenied
from archive.private_vault_http_access import vault_operation
from prototypes.private_vault.age_sealer import AgeSealer
from prototypes.private_vault.backup import VaultBackupError

PROTOCOL = "threaddock.private-vault.history-transfer.v1"
PREFIX = "/api/private-vault/v2/history-transfer"
STATUS_PATH = f"{PREFIX}/status"
ACTION = "copy-history-with-previous-retention"
_MAX_WAITING = 16
_JOB_SECONDS = 45 * 60
_LOG = logging.getLogger(__name__)
_REFUSALS: Counter[str] = Counter()


def transfer_status(source, vault, owner: int) -> str:
    """An empty Vault is not evidence that the owner's previous archive was empty."""
    if source.execute("SELECT 1 FROM state WHERE key=?", (PENDING + str(owner),)).fetchone():
        raise web.HTTPConflict()
    if vault.execute(
        """SELECT 1 FROM private_vault_imports i JOIN private_vaults v ON v.vault_id=i.vault_id
        WHERE v.owner_id=?""",
        (owner,),
    ).fetchone():
        return "transferred"
    if source.execute(
        f"SELECT 1 FROM archive_events WHERE owner_id=? AND kind IN {FEED_KINDS} LIMIT 1", (owner,)
    ).fetchone():
        return "pending"
    return "none"


@dataclass(frozen=True, slots=True)
class _Job:
    ticket: str
    binding: str
    created: int
    expires: int
    phase: str
    source_digest: str | None = None


class LiveHistoryTransfers:
    """One bounded job, persisted before work and never granted by a status read."""

    def __init__(self, runtime, *, open_source, age, clock=time.time):
        service = runtime.service
        self._runtime = runtime
        self._service = service
        self._db = service.repository.db
        if not service.protected or not self._db.execute("PRAGMA cipher_version").fetchone():
            raise ValueError("A protected source is required")
        self._source, self._age, self._clock = open_source, AgeSealer(age), clock
        self._task = None
        self._task_owner = None
        self._erasing = asyncio.Lock()

    def _row(self, owner):
        return self._db.execute("SELECT value FROM state WHERE key=?", (HISTORY_TRANSFER + str(owner),)).fetchone()

    def status(self, owner):
        available = transfer_status(self._db, self._runtime.db, owner)
        if available != "pending":
            return available
        row = self._row(owner)
        if row is None:
            return available
        try:
            job = _Job(**json.loads(row[0]))
            return job.phase if job.phase in {"queued", "working"} and job.expires > int(self._clock()) else "blocked"
        except (TypeError, ValueError):
            return "blocked"

    def _binding(self, owner):
        runtime, db = self._runtime, self._db
        if (
            self._service.stopping.is_set()
            or stage_erasure_pending(db)
            or self._service._ingress_mode(owner) is not ArchiveWriteMode.VAULT
            or author_erasure_pending(db)
            or db.execute("SELECT 1 FROM state WHERE key=?", (PENDING + str(owner),)).fetchone()
        ):
            raise VaultAccessDenied("Archive policy changed")
        owner_row = db.execute(
            """SELECT created_at,enabled,paused,retention_days,auto_delete_disconnected,pin_hash
            FROM archive_owners WHERE owner_id=?""",
            (owner,),
        ).fetchone()
        state = runtime.store.paired_status(owner)
        if not (owner_row and owner_row["enabled"] and state and state.key_pair and state.consent_epoch):
            raise VaultAccessDenied("An enabled legacy archive and confirmed account are required")
        # Only the owner's policy rows, never their archive contents, are read here.
        exclusions = db.execute(
            "SELECT telegram_id FROM archive_chats WHERE owner_id=? AND excluded=1 ORDER BY telegram_id LIMIT 1025",
            (owner,),
        ).fetchall()
        current = self._service.repository.current_connection(owner)
        connections = db.execute(
            "SELECT id,enabled,can_reply FROM connections WHERE owner_id=? ORDER BY id LIMIT 1025", (owner,)
        ).fetchall()
        source = db.execute("SELECT value FROM state WHERE key='private_vault_lineage'").fetchone()
        expected = runtime.head()
        if len(exclusions) > 1024 or len(connections) > 1024 or source is None or source[0] != expected.lineage:
            raise VaultAccessDenied("Unexpected archive policy scope")
        if (
            owner_row["auto_delete_disconnected"]
            and current
            and not current["enabled"]
            and (current["disconnected_at"] is None or current["disconnected_at"] <= self._clock() - 7 * 86400)
        ):
            raise VaultAccessDenied("Previously scheduled cleanup is due")
        if owner_row["auto_delete_disconnected"] and not any(row["enabled"] for row in connections):
            # Legacy disconnection timestamps stopped updating at the Vault cutover.
            # Do not infer a future retention deadline from the frozen old row.
            raise VaultAccessDenied("Live archive connection is unavailable")
        observed = [
            owner,
            tuple(owner_row),
            asdict(state),
            expected.head_digest,
            expected.sequence,
            expected.lineage,
            [row[0] for row in exclusions],
            [tuple(row) for row in connections],
            [current[name] for name in ("connection_id", "enabled", "disconnected_at")] if current else None,
        ]
        wire = json.dumps(observed, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        digest = hmac.digest(runtime.author_key, b"ThreadDock/history-transfer/v1\0" + wire, "sha256").hex()
        return state, expected, digest

    def _save(self, owner, job):
        raw = self._encode(job)
        with self._db:
            self._db.execute(
                "INSERT INTO state VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (HISTORY_TRANSFER + str(owner), raw),
            )

    def approve(self, actor, now):
        actor.require_current(now)
        owner = actor.owner_id
        status = self.status(owner)
        if status == "transferred":
            return status
        if status == "none":
            raise VaultAccessDenied("No history to migrate")
        # Authentication and consent selection are handled by the HTTP boundary.
        # Verify the witness before persisting a bound approval.
        state, expected, binding = self._binding(owner)
        with self._runtime.witness.read_guard(expected=expected) as guard, guard.fence() as head:
            head.require_marker(self._runtime.db)
            if head.reset_for(state.vault_id) or head.erasures_for(state.vault_id):
                raise VaultAccessDenied("Vault history was erased")
        if status in {"queued", "working"}:
            return status
        if (
            self._db.execute(
                """SELECT count(*) FROM state WHERE key GLOB ? AND
              CASE WHEN json_valid(value) THEN json_extract(value,'$.phase') IN ('queued','working')
                AND json_extract(value,'$.expires')>? ELSE false END""",
                (HISTORY_TRANSFER + "*", now),
            ).fetchone()[0]
            >= _MAX_WAITING
        ):
            raise web.HTTPTooManyRequests(headers={"Retry-After": "30"})
        self._save(owner, _Job(uuid4().hex, binding, now, now + _JOB_SECONDS, "queued"))
        self.kick()
        return "queued"

    def kick(self):
        if self._erasing.locked() or self._service.stopping.is_set() or (self._task and not self._task.done()):
            return
        try:
            self._runtime.assert_no_history_stages()
        except VaultAccessDenied:
            return
        row = self._db.execute(
            """SELECT key,value FROM state WHERE key GLOB ? AND
              CASE WHEN json_valid(value) THEN json_extract(value,'$.phase') IN ('queued','working')
                AND json_extract(value,'$.expires')>? ELSE false END
              ORDER BY json_extract(value,'$.created'),key LIMIT 1""",
            (HISTORY_TRANSFER + "*", int(self._clock())),
        ).fetchone()
        if row:
            try:
                owner, job = int(row[0].removeprefix(HISTORY_TRANSFER)), _Job(**json.loads(row[1]))
                if not 0 < owner < 2**52:
                    raise ValueError
            except (TypeError, ValueError):
                return
            self._task_owner = owner
            self._task = asyncio.create_task(self._run(owner, job), name="vault-history-transfer")

    async def close(self):
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    @asynccontextmanager
    async def erasure_guard(self, sender, excluded):
        async with self._erasing:
            key = AUTHOR_ERASURE + str(sender)
            row = self._db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
            if stage_erasure_pending(self._db) and (not excluded or row is None):
                raise VaultAccessDenied("An author erasure is pending")
            plan = None
            if excluded:
                plan = json.loads(row[0]) if row else stage_author_plan(self._runtime, sender)
                expected = verified_author_plan(plan)
                with self._runtime.witness.fence(expected=expected) as head:
                    head.require_marker(self._runtime.db)
                    if self._runtime.head() != expected:
                        raise VaultAccessDenied("Pending author erasure requires reconciliation")
                with self._db:
                    self._db.execute(
                        "INSERT OR IGNORE INTO state VALUES(?,?)",
                        (key, json.dumps(plan, separators=(",", ":"), sort_keys=True)),
                    )
            await self._cancel_for_erasure()
            self._runtime.assert_no_history_stages()
            yield plan["owners"] if plan else ()
            # An exception leaves the durable admission fence for startup replay.
            if plan is not None:
                verify_author_cleanup(self._service, plan)
                with self._db:
                    self._db.execute("DELETE FROM state WHERE key=?", (key,))

    async def _cancel_for_erasure(self):
        owner = self._task_owner
        if self._task and not self._task.done():
            await self.close()
            if owner is not None and (row := self._row(owner)):
                job = _Job(**json.loads(row[0]))
                if job.phase in {"queued", "working"}:
                    self._replace(owner, job, replace(job, phase="blocked"))

    def _source_version(self, db, owner):
        return source_snapshot(db, self._service.protected, owner, self._runtime.author_key)

    @staticmethod
    def _encode(job):
        return json.dumps(asdict(job), separators=(",", ":"), sort_keys=True)

    def _current_job(self, owner, job):
        row = self._row(owner)
        return bool(row and row[0] == self._encode(job))

    def _replace(self, owner, job, replacement):
        with self._db:
            key, raw = HISTORY_TRANSFER + str(owner), self._encode(job)
            if replacement is None:
                self._db.execute("DELETE FROM state WHERE key=? AND value=?", (key, raw))
            else:
                self._db.execute(
                    "UPDATE state SET value=? WHERE key=? AND value=?",
                    (self._encode(replacement), key, raw),
                )

    async def _run(self, owner, job):
        from archive.vault_migrate import LiveImport, migrate
        from prototypes.private_vault.migration_source import MigrationRefused

        running = replace(job, phase="working")
        budget = monitor = None
        try:
            if transfer_status(self._db, self._runtime.db, owner) == "transferred":
                self._replace(owner, job, None)
                return
            self._replace(owner, job, running)
            state, expected, binding = self._binding(owner)
            budget = TransferBudget(self._db)
            worker = asyncio.current_task()

            async def monitor_pressure():
                while True:
                    await asyncio.sleep(0.5)
                    try:
                        budget.check()
                    except (OSError, VaultAccessDenied):
                        budget.pressure = True
                        worker.cancel()
                        return

            monitor = asyncio.create_task(monitor_pressure(), name="history-transfer-budget")

            def require_current():
                budget.check()
                if (
                    not self._current_job(owner, running)
                    or running.expires <= int(self._clock())
                    or not hmac.compare_digest(binding, running.binding)
                    or self._binding(owner) != (state, expected, binding)
                ):
                    raise VaultAccessDenied("Import approval changed")

            def require_source(source):
                nonlocal running
                require_current()
                lineage = source.execute("SELECT value FROM state WHERE key='private_vault_lineage'").fetchone()
                if (
                    not source.execute("PRAGMA cipher_version").fetchone()
                    or lineage is None
                    or lineage[0] != expected.lineage
                ):
                    raise VaultAccessDenied("Source inventory changed")
                snapshot = self._source_version(source, owner)
                if running.source_digest is not None:
                    if not hmac.compare_digest(running.source_digest, snapshot):
                        raise VaultAccessDenied("Previously approved source changed")
                else:
                    bound = replace(running, source_digest=snapshot)
                    self._replace(owner, running, bound)
                    running = bound
                    require_current()

            @contextmanager
            def commit_guard():
                require_current()
                if self._db.in_transaction or running.source_digest is None:
                    raise VaultAccessDenied("Source transaction is unavailable")
                # Prevent any Core write, including a stale callback or another
                # SQLite connection, until destination publication commits.
                # This section is synchronous and contains no await.
                self._db.execute("BEGIN IMMEDIATE")
                try:
                    require_current()
                    if not hmac.compare_digest(self._source_version(self._db, owner), running.source_digest):
                        raise VaultAccessDenied("Source inventory changed")
                    from prototypes.private_vault.migration_source import LegacyArchive

                    LegacyArchive(
                        self._db, saved_bytes=True, shared_owner_state=True, historical_events=True
                    ).inventory(owner)
                    yield
                finally:
                    self._db.rollback()

            require_current()
            with closing(self._source()) as source:
                await migrate(
                    source,
                    self._service.protected,
                    self._runtime,
                    self._age,
                    owner,
                    clock=self._clock,
                    live=LiveImport(state, expected, require_current, require_source, commit_guard),
                )
        except asyncio.CancelledError:
            if budget is None or not budget.pressure:
                raise
            self._replace(owner, running, replace(running, phase="blocked"))
        except Exception as error:
            code = (
                error.code.value
                if isinstance(error, MigrationRefused)
                else ("access_changed" if isinstance(error, VaultAccessDenied) else "transfer_error")
            )
            _REFUSALS[code] += 1
            _LOG.warning("archive_transfer blocked code=%s count=%d", code, _REFUSALS[code])
            self._replace(owner, running if self._current_job(owner, running) else job, replace(job, phase="blocked"))
        else:
            self._replace(owner, running, None)
        finally:
            if monitor is not None:
                monitor.cancel()
                await asyncio.gather(monitor, return_exceptions=True)


def transfer_status_routes(access, runtime):
    queue = getattr(runtime, "history_transfer", None)

    async def status(request):
        actor, _, _ = await access.authorize(request, protocol=PROTOCOL, fields=set())
        access.recheck(request, actor)
        result = (
            queue.status(actor.owner_id)
            if queue
            else transfer_status(runtime.service.repository.db, runtime.db, actor.owner_id)
        )
        payload = {"status": result}
        if queue:
            payload["can_start"] = result in {"pending", "blocked"}
        return web.json_response(payload)

    async def start(request):
        if queue is None:
            raise web.HTTPNotFound()
        actor, _, body = await access.authorize(request, protocol=PROTOCOL, fields={"action"})
        if body["action"] != ACTION:
            raise web.HTTPBadRequest()
        if request.transport is None or request.transport.is_closing():
            raise web.HTTPServiceUnavailable()
        now = access.recheck(request, actor)
        try:
            with vault_operation():
                result = queue.approve(actor, now)
        except (OSError, VaultBackupError):
            raise web.HTTPServiceUnavailable() from None
        return web.json_response({"status": result}, status=202 if result == "queued" else 200)

    return [web.post(STATUS_PATH, status), web.post(f"{PREFIX}/start", start)]
