"""One private archive per bot. Open only under the application's instance lock."""

import asyncio
import hmac
import json
import logging
import os
import sqlite3
import stat
import time
from contextlib import aclosing, contextmanager
from dataclasses import asdict
from pathlib import Path
from secrets import token_bytes
from uuid import uuid4

from archive.blobs import sync_directory
from archive.import_staging import (
    AUTHOR_ERASURE,
    author_erasure_pending,
    reconcile_stages,
    require_no_stages,
    verified_author_plan,
    verify_author_cleanup,
)
from archive.intake import ArchiveWriteMode
from archive.private_vault_candidate import CandidateAssets
from archive.private_vault_enrollment import VaultAccessDenied
from archive.private_vault_media import CHUNK_BYTES
from archive.transfer_budget import download_timeout
from prototypes.private_vault.attachment_store import CiphertextFiles
from prototypes.private_vault.author_policy import AuthorLedger
from prototypes.private_vault.backup import DATABASE, _private_directory
from prototypes.private_vault.erasure_authority import ErasureIntent, SQLiteErasureWitness
from prototypes.private_vault.hidden_context_sweep import HiddenContextSweeper
from prototypes.private_vault.owner_erasure_requests import StoppedOwnerErasureRequests
from prototypes.private_vault.pilot_composition import PairedVaultPilot, PinnedPilotHead
from prototypes.private_vault.sqlite_store import (
    DUE_SCHEMA,
    EXPERIMENT_SCHEMA,
    IMPORT_SCHEMA,
    RETIRED_SCHEMA,
    SQLiteVaultStore,
)


class TelegramFiles:
    def __init__(self, bot):
        self.bot = bot

    @staticmethod
    @contextmanager
    def _local_file(api, path):
        try:
            path = api.wrap_local_file.to_local(path)
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            with open(os.open(path, flags), "rb") as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("Attachment unavailable")
                yield source, info.st_size
        except OSError:
            # The on-disk filename can contain bot credentials.
            raise ValueError("Attachment unavailable") from None

    async def file_size(self, file_id):
        # Both the Business update and getFile can omit file_size.
        lookup = getattr(self.bot, "get_file", None)
        if lookup is None:
            return None
        file = await lookup(file_id)
        if not file.file_path:
            return None
        if file.file_size is not None:
            return file.file_size
        api = self.bot.session.api
        if api.is_local:
            with self._local_file(api, file.file_path) as (_, size):
                return size
        return None

    async def stream(self, file_id, *, size):
        session = self.bot.session
        # Local Bot API completes the Telegram download before returning the
        # absolute file path. Its request timeout must cover a large transfer.
        if session.api.is_local:
            file = await self.bot.get_file(file_id, request_timeout=max(60, download_timeout(size)))
        else:
            file = await self.bot.get_file(file_id)
        # When getFile omits size, the caller still supplies a declared
        # length which the attachment writer checks against the full stream.
        if not file.file_path or file.file_size not in (None, size):
            raise ValueError("Attachment unavailable")
        if session.api.is_local:
            # Local Bot API already owns this file. Never copy it to a scratch file.
            with self._local_file(session.api, file.file_path) as (source, actual_size):
                if actual_size != size:
                    raise ValueError("Attachment unavailable")
                remaining = size
                while remaining:
                    block = await asyncio.to_thread(source.read, min(16 * CHUNK_BYTES, remaining))
                    if not block:
                        raise ValueError("Attachment unavailable")
                    remaining -= len(block)
                    for offset in range(0, len(block), CHUNK_BYTES):
                        yield block[offset : offset + CHUNK_BYTES]
            return
        url = session.api.file_url(self.bot.token, file.file_path)
        async with aclosing(
            session.stream_content(
                url=url, timeout=download_timeout(size), chunk_size=CHUNK_BYTES, raise_for_status=True
            )
        ) as stream:
            async for block in stream:
                yield block


class ConnectedOwners:
    """ArchiveService checks the live connection, chat allowlist and opt-outs on every write."""

    bindings = {}
    scope_review = False

    def __init__(self, database):
        self.database = database

    def mode_for(self, owner_id):
        if self.database is not None and author_erasure_pending(self.database.connection):
            return None
        if type(owner_id) is int and 0 < owner_id < 2**52:
            return ArchiveWriteMode.VAULT
        return None

    def permits(self, owner, connection, chat):
        info = self.database.connection_info(connection)
        return bool(
            info
            and info["enabled"]
            and info["owner_id"] == owner
            and 0 < chat < 2**52
            and not self.database.connection.execute(
                "SELECT 1 FROM archive_chats WHERE owner_id=? AND telegram_id=? AND excluded=1 LIMIT 1",
                (owner, chat),
            ).fetchone()
            and not self.database.has_other_enabled_connection(owner, connection)
        )


def _publish(path, content):
    pending = path.with_name(uuid4().hex)
    with os.fdopen(os.open(pending, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    pending.replace(path)
    sync_directory(path.parent)


class OwnerClear(StoppedOwnerErasureRequests):
    def __init__(self, runtime):
        super().__init__(
            runtime.db, runtime.files, runtime.witness, author_key=runtime.author_key, expected_erasure=runtime.head
        )
        self.runtime = runtime

    def confirm(self, actor, confirmation, *, now):
        return self._apply(actor, confirmation, super().confirm, now=now)

    def confirm_attachment(self, actor, confirmation, *, now):
        return self._apply(actor, confirmation, super().confirm_attachment, now=now)

    def _apply(self, actor, confirmation, confirm, *, now):
        runtime = self.runtime
        if guard := getattr(runtime, "assert_no_history_stages", None):
            guard()
        if runtime.service._vault_connections_in_flight:
            raise VaultAccessDenied("Wait for capture completion")
        operation = confirm(actor, confirmation, now=now)
        receipt = runtime.witness.replay_stopped(
            runtime.db, runtime.files, author_key=runtime.author_key, now=now, expected_request_id=operation
        )
        if receipt is None:
            raise VaultAccessDenied("Missing erasure receipt")
        runtime.pin(receipt.checkpoint)
        runtime.service._ingress.invalidate_vault_connection(actor.owner_id)
        return operation


class VaultRuntime:
    def __init__(self, service, *, age=Path("/opt/vault/age"), assets=Path("/opt/vault/client")):
        if not age.is_file() or not os.access(age, os.X_OK):
            raise RuntimeError("Missing Vault attachment sealer")
        self.assets = CandidateAssets.load(assets, manifest_sha256=(assets / "manifest.sha256").read_text().strip())
        self.service = service
        self.history_transfer = None
        base = service.settings.data_dir.resolve() / "private-vault"
        fresh = not base.exists()
        binding = None
        if service.database is not None:
            from archive.private_vault_default import vault_started

            if vault_started(service.database.connection):
                raise RuntimeError("Account archive requires migration of the previously activated pilot")
            binding = service.database.connection.execute(
                "SELECT value FROM state WHERE key='private_vault_lineage'"
            ).fetchone()
        if fresh and binding:
            raise RuntimeError("Restore the missing Private Vault before starting")
        if fresh:
            base.mkdir(mode=0o700)
        _private_directory(base)
        root, authority, control = (base / name for name in ("archive", "witness", "control"))
        keys = control / "routing.bin"
        self.checkpoint = control / "latest.json"
        if fresh:
            for path in (root, authority, control):
                path.mkdir(mode=0o700)
            _publish(keys, token_bytes(96) + uuid4().bytes)
            _publish(control / "account.bin", token_bytes(32))
            _publish(control / "bot", str(service.bot.id).encode())
            (root / DATABASE).touch(mode=0o600, exist_ok=False)
        for directory in (root, authority, control):
            _private_directory(directory)
        material = keys.read_bytes()
        if len(material) != 112 or (control / "bot").read_text() != str(service.bot.id):
            raise RuntimeError("Wrong Vault identity")
        if binding and binding[0] != material[96:].hex():
            raise RuntimeError("Unexpected Vault lineage")
        self._account_secret = (control / "account.bin").read_bytes()
        if len(self._account_secret) != 32:
            raise RuntimeError("Missing Telegram account wrapping secret")
        self.author_key = material[:32]
        self.db = sqlite3.connect((root / DATABASE).as_uri() + "?mode=rw", uri=True)
        try:
            self.db.executescript("PRAGMA secure_delete=ON; PRAGMA temp_store=MEMORY; PRAGMA synchronous=FULL;")
            if fresh:
                self.db.executescript(EXPERIMENT_SCHEMA)
            self.store = SQLiteVaultStore(self.db, author_key=self.author_key)
            if fresh:
                self.store.initialize_author_policy()
            elif not (root / "objects").is_dir():
                raise RuntimeError("Missing Vault objects")
            else:
                self.db.execute(DUE_SCHEMA)
                self.db.execute(IMPORT_SCHEMA)
                self.db.execute(RETIRED_SCHEMA)
                from prototypes.private_vault.timeline_index import upgrade_order

                upgrade_order(self.db)
                if service.database is not None:
                    from archive.import_order import backfill_import_order

                    backfill_import_order(service.database.connection, self.db, self.author_key)
            self.files = CiphertextFiles(root / "objects")
            self.witness = SQLiteErasureWitness(
                authority, root, lineage=material[96:].hex(), authority_key=material[32:64]
            )
            if fresh:
                self.witness.bootstrap_stopped(self.db, author_key=self.author_key)
                with self.witness.fence() as genesis:
                    self.pin(genesis.checkpoint)
                sync_directory(base)
                sync_directory(base.parent)
            self.head = PinnedPilotHead(self.checkpoint, self.witness)
            # Startup runs under InstanceLock. Reap only authenticated scratch
            # owners before reconciling destination links or replaying erasure.
            reconcile_stages(base.parent, self.author_key, self.witness.lineage)
            with self.witness.fence(expected=self.head()) as head:
                head.require_applied(self.db, self.author_key)
            self.store.reconcile_attachments_stopped(self.files)
            if service.database is not None:
                self.recover_history_author_erasures()

            cohort = ConnectedOwners(service.database)
            self.stack = PairedVaultPilot(
                cohort=cohort,
                database=self.db,
                files=self.files,
                witness=self.witness,
                checkpoint=self.checkpoint,
                author_key=self.author_key,
                routing_key=material[64:96],
                age=age,
                source=TelegramFiles(service.bot),
                max_bytes=service.config.media_download_bytes,
                quota_bytes=service.config.storage_bytes,
                permits=cohort.permits,
            )
            self.clear = OwnerClear(self)
            if service.database is not None:
                from archive.account_privacy import recover_erasures

                recover_erasures(self)
            if service.database is not None and not binding:
                db = service.database.connection
                db.execute("PRAGMA secure_delete=ON")
                db.execute("PRAGMA temp_store=MEMORY")
                with db:
                    # Only the derived search index is discarded. Source versions remain available for import.
                    db.execute("DELETE FROM archive_search")
                    db.execute("INSERT INTO state(key,value) VALUES('private_vault_lineage',?)", (material[96:].hex(),))
        except BaseException:
            self.db.close()
            raise

    def account_wrap(self, owner):
        scope = f"ThreadDock/account/v1/{self.service.bot.id}/{owner}".encode("ascii")
        return hmac.digest(self._account_secret, scope, "sha256").hex()

    def pause(self, owner):
        with self.db:
            self.db.execute(
                """UPDATE private_vaults SET capture_enabled=0,consent_epoch=consent_epoch+1
                        WHERE owner_id=? AND capture_enabled=1""",
                (owner,),
            )
            self.db.execute("DELETE FROM private_vault_challenges WHERE owner_id=?", (owner,))
        self.stack.ingress.invalidate_vault_connection(owner)

    def pin(self, head):
        _publish(self.checkpoint, json.dumps(asdict(head)).encode())

    def recover_history_author_erasures(self):
        db = self.service.repository.db
        rows = db.execute("SELECT key,value FROM state WHERE key GLOB ? LIMIT 17", (AUTHOR_ERASURE + "*",)).fetchall()
        if len(rows) > 16:
            raise VaultAccessDenied("Too many pending author erasures")
        for key, raw in rows:
            sender = int(key.removeprefix(AUTHOR_ERASURE))
            if not 0 < sender < 2**52:
                raise VaultAccessDenied("Invalid pending author erasure")
            plan = json.loads(raw)
            expected = verified_author_plan(plan)
            # Do not infer completion from an advanced or unfinished witness.
            # Such an interruption retains the Core fence for manual reconciliation.
            if self.head() != expected:
                raise VaultAccessDenied("Pending author erasure requires reconciliation")
            with self.witness.fence(expected=expected) as head:
                head.require_marker(self.db)
            self.author_policy(sender, True)
            owners = self.service.repository.set_author_optout(sender, True)
            self.service.author_policy_changed(sender)
            for owner in set(plan["owners"]) | owners:
                self.service.cleanup_owner_blobs(owner)
            verify_author_cleanup(self.service, plan)
            with db:
                db.execute("DELETE FROM state WHERE key=?", (key,))

    def assert_no_history_stages(self):
        require_no_stages(self.files.root.parents[2])

    def erase(self, kind, sender=None):
        self.assert_no_history_stages()
        now = int(time.time())
        with self.witness.fence(expected=self.head()) as head:
            args = (
                ()
                if sender is None
                else (
                    AuthorLedger(self.db, self.author_key).exclusion(sender),
                    self.store.author_status(sender).revision,
                )
            )
            intent = ErasureIntent(uuid4().hex, head.checkpoint.sequence, kind, now, *args)
        receipt = self.witness.apply_stopped(
            self.witness.sign(intent), self.db, self.files, author_key=self.author_key, now=now
        )
        self.pin(receipt.checkpoint)

    def author_policy(self, sender, excluded):
        state = self.store.author_status(sender)
        if state.excluded != excluded:
            self.erase("author-optout" if excluded else "author-optin", sender)

    async def expire_batch(self, now):
        with self.db:
            self.db.execute("DELETE FROM private_vault_challenges WHERE expires_at<=?", (now,))
            self.db.execute(
                """UPDATE private_vault_media_retries SET descriptor=NULL
                    WHERE descriptor IS NOT NULL AND valid_until<=?""",
                (now,),
            )
            self.db.execute(
                "UPDATE private_vault_page_order SET proof=NULL,proof_until=NULL WHERE proof IS NOT NULL AND proof_until<=?",
                (now,),
            )
        # Bound each index scan independently. Unlinks are durable before the file
        # operation, and resumed even when the original parent row no longer exists.
        due = self.db.execute(
            """
            SELECT owner_id,vault_id FROM private_vaults WHERE vault_id IN (
              SELECT vault_id FROM (SELECT vault_id FROM private_vault_hidden_cleanup LIMIT 32)
              UNION ALL SELECT vault_id FROM (SELECT vault_id FROM private_vault_live_history
                  WHERE retained=0 AND context_until<=? ORDER BY context_until LIMIT 32)
              UNION ALL SELECT vault_id FROM (SELECT vault_id FROM private_vault_records_v2
                  WHERE expires_at<=? ORDER BY expires_at LIMIT 32)
            ) LIMIT 8""",
            (now, now),
        ).fetchall()
        for owner, vault in due:
            await HiddenContextSweeper(
                self.store, self.files, owner_id=owner, vault_id=vault, clock=lambda: now, batch_size=32
            ).sweep_once(include_retained=True)
        return bool(due)

    async def _retry_attachments(self):
        while not self.service.stopping.is_set():
            try:
                result = await self.stack.resume_media(self.service._vault_authorization)
                if result is not None:
                    logging.getLogger(__name__).info("private_archive_retry result=%s", result.value)
            except (OSError, sqlite3.Error, VaultAccessDenied, ValueError):
                logging.getLogger(__name__).warning("private_archive_retry result=unavailable")
                result = None
            await self.service._idle(0.25 if result is not None else 5)

    async def maintain(self):
        async with asyncio.TaskGroup() as group:
            group.create_task(self._retry_attachments())
            group.create_task(self._maintain_expiry())

    async def _maintain_expiry(self):
        try:
            while not self.service.stopping.is_set():
                if self.history_transfer is not None:
                    self.history_transfer.kick()
                try:
                    more = await self.expire_batch(int(time.time()))
                except (OSError, sqlite3.Error, VaultAccessDenied, ValueError):
                    logging.getLogger(__name__).warning("archive_expiry unavailable")
                    more = False
                await self.service._idle(0.25 if more else 15)
        finally:
            if self.history_transfer is not None:
                await self.history_transfer.close()
