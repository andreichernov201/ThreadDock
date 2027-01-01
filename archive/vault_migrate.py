"""Stopped, owner-scoped import. The source and its attachments are read-only."""

import argparse
import asyncio
import hashlib
import hmac
import json
import os
import shutil
import sqlite3
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, aclosing, closing
from dataclasses import asdict, astuple, dataclass
from pathlib import Path
from types import SimpleNamespace

from archive.blobs import LocalBlobStore, sync_directory
from archive.config import ArchiveSettings
from archive.import_order import source_identity, source_key
from archive.import_staging import MAX_OBJECTS, import_stage
from archive.private_vault import AGE_MAGIC, PrivateVaultWriter, RecordRef, VaultRecipient, key_fingerprint
from archive.private_vault_default import author_erasure_pending
from archive.private_vault_enrollment import VaultState
from archive.private_vault_media import Attachment, CiphertextFile
from archive.vault_runtime import VaultRuntime
from config import load_settings
from prototypes.private_vault.age_sealer import AgeSealer
from prototypes.private_vault.attachment_store import CiphertextFiles, StoredAttachment
from prototypes.private_vault.author_policy import AuthorLedger
from prototypes.private_vault.backup import ErasureCheckpoint
from prototypes.private_vault.hpke_sealer import HpkeSealer
from prototypes.private_vault.migration_import import _check_imported_view
from prototypes.private_vault.migration_rehearsal import _checked_versions
from prototypes.private_vault.migration_saved_bytes import _all_legacy_blocks
from prototypes.private_vault.migration_source import LegacyArchive, MigrationRefused, RefusalCode
from services.secure_storage import RuntimeStorage
from storage.lock import InstanceLock

MAX_LIVE_RECORDS = 5000


@dataclass(frozen=True, slots=True)
class LiveImport:
    """An authenticated job's current binding, not an operator override."""

    state: VaultState
    head: ErasureCheckpoint
    require_current: Callable[[], None]
    require_source: Callable[[object], None]
    commit_guard: Callable[[], AbstractContextManager[None]]


def source_connection(settings, storage):
    path = settings.data_dir.resolve() / "threaddock.sqlite3"
    if storage.keys:
        return storage.keys.open_existing(path, readonly=True)
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA temp_store=MEMORY")
    return db


def _update(mac, value):
    body = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    mac.update(len(body).to_bytes(8, "big"))
    mac.update(body)


class ImportReceipt:
    """Compare two passes without keeping plaintext, private keys or a row-ID map."""

    def __init__(
        self, runtime, state, fingerprint, *, preserve_legacy_retention=False, include_historical_events=False
    ):
        self.vault = state.vault_id
        self.key = source_key(runtime.author_key, self.vault)
        self.source = hmac.new(self.key, b"source", "sha256")
        self.archive = hmac.new(self.key, b"archive", "sha256")
        _update(
            self.source, (fingerprint, state.owner_id, state.key_epoch, state.consent_epoch, state.retention_seconds)
        )
        if preserve_legacy_retention:
            _update(self.source, "preserve-legacy-retention-v1")
        if include_historical_events:
            _update(self.source, "include-historical-events-v1")

    def identity(self, kind, source_id):
        return source_identity(self.key, kind, source_id)

    async def stream(self, blobs, ref, live=None):
        size = 0
        async with aclosing(_all_legacy_blocks(blobs, ref)) as blocks:
            async for block in blocks:
                if live and size % (4 * 1024**2) == 0:
                    live.require_current()
                self.source.update(block)
                size += len(block)
                yield block
        if size != ref.size:
            raise MigrationRefused("Incomplete attachment", code=RefusalCode.ATTACHMENT)

    def record(self, row):
        _update(self.archive, [*row[:6], hashlib.sha256(row[6]).hexdigest(), row[7].hex()])

    def attachment(self, row):
        _update(self.archive, list(row))


def _context(source, owner, imported):
    # The legacy owner settings and PIN remain in their original shared tables.
    # Preserve reply links and per-chat presentation with the sealed version.
    row = source.execute(
        """SELECT m.reply_to,c.muted,c.mark_read,c.topic_id FROM archive_messages m JOIN archive_chats c
           ON (m.owner_id,m.chat_id)=(c.owner_id,c.id) WHERE m.owner_id=? AND m.id=? AND c.id=?""",
        (owner, imported["message"], imported["chat"]),
    ).fetchone()
    if not row:
        raise MigrationRefused("Missing source relationship", code=RefusalCode.RELATIONSHIP)
    imported.update(dict(row))
    if imported["position_from_latest"] == 0:
        for subject in ("chat", "message"):
            aliases = source.execute(
                f"SELECT old_id FROM archive_{subject}_aliases WHERE owner_id=? AND {subject}_id=? ORDER BY old_id LIMIT 129",
                (owner, imported[subject]),
            ).fetchall()
            if len(aliases) > 128:
                raise MigrationRefused("Too many aliases", code=RefusalCode.RECORD_LIMIT)
            imported[f"{subject}_aliases"] = [alias[0] for alias in aliases]


def _sort_keys(capture):
    historical = capture.get("historical_event")
    if historical:
        return -int(historical["occurred_at"]), -int(historical["source_event_id"])
    imported = capture["payload"]["legacy_import"]
    events = imported.get("version_events", [])
    # A linked deletion without its own version lives on the latest version.
    if imported["position_from_latest"] == 0:
        events = [*events, *(e for e in imported.get("events", []) if e["version_id"] is None)]
    return min(
        [(-int(capture["changed_at"]), -int(imported["version"]))]
        + [(-int(e["occurred_at"]), -int(e["id"])) for e in events]
    )


def _publish(runtime, state, pending, staged_files, receipt, clock, expected_head):
    db = runtime.db
    installed = []
    try:
        with runtime.witness.fence(expected=expected_head) as head, db:
            db.execute("BEGIN IMMEDIATE")
            head.require_applied(db, runtime.author_key)
            if runtime.store.paired_status(state.owner_id) != state:
                raise MigrationRefused("Changed enrollment", code=RefusalCode.POLICY)
            if pending.execute(
                "SELECT 1 FROM records WHERE e<=? LIMIT 1", (max(int(clock()), head.expiry_through),)
            ).fetchone():
                raise MigrationRefused("Retention elapsed while importing", code=RefusalCode.RETENTION)
            existing_bytes = db.execute(
                "SELECT coalesce(sum(ciphertext_size),0) FROM private_vault_attachments"
            ).fetchone()[0]
            added_bytes = pending.execute("SELECT coalesce(sum(s),0) FROM objects").fetchone()[0]
            if existing_bytes + added_bytes > runtime.service.config.storage_bytes:
                raise MigrationRefused("Attachment quota changed", code=RefusalCode.STORAGE)
            db.executemany(
                "INSERT INTO private_vault_records_v2 VALUES(?,?,?,?,?,?,?,?)", pending.execute("SELECT * FROM records")
            )
            db.executemany(
                "UPDATE private_vault_page_order SET event_key=?,sequence_key=? WHERE vault_id=? AND record_id=?",
                pending.execute("SELECT event_key,sequence_key,v,r FROM clocks"),
            )
            for vault, record, parent, key, consent, fingerprint, expiry, size, digest in pending.execute(
                "SELECT * FROM objects"
            ):
                stored = StoredAttachment(
                    RecordRef(vault, record, key, consent, fingerprint, expiry), parent, CiphertextFile(size, digest)
                )
                source = staged_files.verified_path_length(stored)
                destination = runtime.files.path(stored)
                os.link(source, destination, follow_symlinks=False)
                installed.append((vault, record, destination))
                source.unlink()
            if installed:
                sync_directory(staged_files.root)
                sync_directory(runtime.files.root)
            db.executemany(
                "INSERT INTO private_vault_attachments VALUES(?,?,?,?,?,?,?,?,?)",
                pending.execute("SELECT * FROM objects"),
            )
            db.executemany(
                "INSERT INTO private_vault_ordinary_captures(vault_id,record_id) VALUES(?,?)",
                pending.execute("SELECT v,r FROM objects"),
            )
            # Readers only see linked files after this receipt and all rows commit.
            db.execute(
                "INSERT INTO private_vault_imports VALUES(?,?,?)",
                (state.vault_id, receipt.source.digest(), receipt.archive.digest()),
            )
    except BaseException:
        for vault, record, path in installed:
            # Never sweep a different owner's object or remove an indexed file if
            # the database cannot tell us whether commit succeeded.
            if not db.execute(
                "SELECT 1 FROM private_vault_attachments WHERE vault_id=? AND record_id=?", (vault, record)
            ).fetchone():
                path.unlink()
        if installed:
            sync_directory(runtime.files.root)
        raise


async def migrate(
    source,
    blobs,
    runtime,
    age,
    owner,
    approval=None,
    clock=time.time,
    *,
    approve_source=None,
    verify=False,
    preserve_legacy_retention=False,
    include_historical_events=False,
    live: LiveImport | None = None,
):
    if live:
        if approval is not None or approve_source is not None or verify or live.state.owner_id != owner:
            raise MigrationRefused("Conflicting live import approval")
        live.require_current()
        preserve_legacy_retention = include_historical_events = True
    if not source.execute("PRAGMA query_only").fetchone()[0]:
        raise MigrationRefused("Read-only source required")
    source.execute("BEGIN")
    if live:
        live.require_source(source)
    # A running import uses an already open, pinned SQLCipher source and
    # verifies its owner projection. Never scan the whole live database.
    if live is None and (
        source.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok"
        or source.execute("PRAGMA foreign_key_check").fetchone()
    ):
        raise MigrationRefused("Invalid archive", code=RefusalCode.INTEGRITY)
    state = runtime.store.paired_status(owner)
    if not state or not state.key_pair or not state.consent_epoch or (live is None and state.capture_enabled):
        raise MigrationRefused("The selected archive is not ready for import")
    if live and live.state != state:
        raise MigrationRefused("Changed enrollment", code=RefusalCode.POLICY)
    db = runtime.db
    if (runtime.checkpoint.parent / ("import-" + state.vault_id)).exists():
        raise MigrationRefused("Legacy import requires manual reconciliation")
    committed = db.execute(
        "SELECT source_mac,archive_mac FROM private_vault_imports WHERE vault_id=?", (state.vault_id,)
    ).fetchone()
    if bool(committed) != verify:
        raise MigrationRefused("No committed import" if verify else "Already imported, use --verify")
    if source.execute("SELECT 1 FROM state WHERE key=?", (f"privacy_erase/{owner}",)).fetchone():
        raise MigrationRefused("Account removal is pending")
    if author_erasure_pending(source):
        raise MigrationRefused("Author erasure reconciliation is pending")
    now = int(clock())
    if source.execute(
        """SELECT 1 FROM archive_owners o JOIN archive_current_connections c ON c.owner_id=o.owner_id
           JOIN archive_connection_details d ON d.connection_id=c.connection_id AND d.owner_id=o.owner_id
           WHERE o.owner_id=? AND o.auto_delete_disconnected=1 AND d.enabled=0
           AND (d.disconnected_at IS NULL OR d.disconnected_at<=?)""",
        (owner, now - 7 * 86400),
    ).fetchone():
        raise MigrationRefused("Disconnected archive cleanup is due")
    expected_head = runtime.head()
    if live and expected_head != live.head:
        raise MigrationRefused("Changed erasure head")
    with runtime.witness.fence(expected=expected_head) as head:
        head.require_applied(db, runtime.author_key)
        if head.reset_for(state.vault_id) or head.erasures_for(state.vault_id):
            raise MigrationRefused("History was erased")
    legacy = LegacyArchive.in_place(source, historical_events=include_historical_events)
    counts = legacy.inventory(owner)
    historical = legacy.historical_inventory(owner)
    if not (counts.retained.versions or historical.events):
        raise MigrationRefused("No retained versions or historical events", code=RefusalCode.EMPTY)
    if live and counts.retained.versions + historical.events > MAX_LIVE_RECORDS:
        raise MigrationRefused("Live import exceeds the bounded record count", code=RefusalCode.RECORD_LIMIT)
    pair = state.key_pair
    fingerprint = key_fingerprint(pair.record_key + "/" + pair.attachment_key)
    publish = approval is not None or live is not None
    if live is None and ((approve_source is not None) != publish or (publish and (approval != fingerprint or verify))):
        raise MigrationRefused("Invalid approvals")
    receipt = ImportReceipt(
        runtime,
        state,
        fingerprint,
        preserve_legacy_retention=preserve_legacy_retention,
        include_historical_events=include_historical_events,
    )
    ledger = AuthorLedger(db, runtime.author_key)
    writer = PrivateVaultWriter(HpkeSealer(), runtime.store)
    scope = (owner, state.vault_id, state.key_epoch, state.consent_epoch)
    record, media = (VaultRecipient(*scope, key) for key in (pair.record_key, pair.attachment_key))
    used = db.execute("SELECT coalesce(sum(ciphertext_size),0) FROM private_vault_attachments").fetchone()[0]
    limits = runtime.service.config
    historical_limit = None if preserve_legacy_retention else state.retention_seconds
    versions = _checked_versions(legacy, record, counts, retention_seconds=historical_limit, now=now)
    # Import staging is separate from the live object directory and stays
    # on the same filesystem for atomic, no-overwrite publication.
    with (
        import_stage(
            runtime.files.root.parents[2], runtime.author_key, expected_head.lineage, state.vault_id
        ) as staging,
        closing(sqlite3.connect(staging / "pending.sqlite3", isolation_level=None)) as pending,
    ):
        staged_files = CiphertextFiles(Path(staging) / "objects") if publish else None
        pending.executescript("""CREATE TABLE records(v,r,k,c,f,e,b,a);
                           CREATE TABLE objects(v,r,p,k,c,f,e,s,h);
                           CREATE TABLE clocks(v,r,event_key,sequence_key);""")

        sealed_bytes = object_count = 0

        def prepare_record(ref, capture, tag):
            nonlocal sealed_bytes
            if verify:
                row = db.execute(
                    "SELECT * FROM private_vault_records_v2 WHERE vault_id=? AND record_id=?",
                    (ref.vault_id, ref.record_id),
                ).fetchone()
                if not row or tuple(row[:6]) != astuple(ref) or row[7] != tag:
                    raise MigrationRefused("Missing or changed record")
                receipt.record(row)
            else:
                sealed = writer.prepare(record, ref, capture, now=now)
                sealed_bytes += len(sealed.ciphertext)
                if live and sealed_bytes > 32 * 1024**2:
                    raise MigrationRefused("Live import exceeds the bounded metadata budget", code=RefusalCode.STORAGE)
                if publish:
                    row = (*astuple(ref), sealed.ciphertext, tag)
                    pending.execute("INSERT INTO records VALUES(?,?,?,?,?,?,?,?)", row)
                    pending.execute(
                        "INSERT INTO clocks VALUES(?,?,?,?)", (ref.vault_id, ref.record_id, *_sort_keys(capture))
                    )
                    receipt.record(row)

        for index, version in versions:
            if live and (index == 1 or index % 32 == 0):
                await asyncio.sleep(0)
                live.require_current()
                if shutil.disk_usage(staging).free < 512 * 1024**2:
                    raise MigrationRefused("Insufficient disk reserve for live import", code=RefusalCode.STORAGE)
            ref = record.record_ref(receipt.identity("record", version.source_id), version.expires_at)
            capture = version.capture
            permit = ledger.permit(ref, capture["sender_id"], int(capture["sent_at"]))
            tag = ledger.authorize_record(ref, permit)
            imported = capture["payload"]["legacy_import"]
            _context(source, owner, imported)
            _update(receipt.source, (version.expires_at, capture))
            saved = {item.source.identifier: item for item in version.saved_media}
            for item in imported.get("media_metadata", ()):
                # No imported descriptor needs a reusable Telegram locator.
                item.pop("file_id", None)
                item.pop("unique_id", None)
                old = saved.pop(item["id"], None)
                if old is None:
                    continue
                child = media.record_ref(receipt.identity("attachment", old.source.identifier), ref.expires_at)
                metadata = Attachment(
                    owner, ref.record_id, old.filename, old.mime_type, old.source.size, old.protected, old.ephemeral
                )
                if old.source.size > limits.media_download_bytes or (
                    not verify and used + old.source.size > limits.storage_bytes
                ):
                    raise MigrationRefused("Attachment quota exceeded", code=RefusalCode.STORAGE)
                if live and shutil.disk_usage(staging).free < old.source.size + 512 * 1024**2:
                    raise MigrationRefused("Insufficient disk reserve for live import", code=RefusalCode.STORAGE)
                stream = receipt.stream(blobs, old.source, live)
                if publish:
                    object_count += 1
                    if object_count > MAX_OBJECTS or (live and object_count > 2000):
                        raise MigrationRefused(
                            "Attachment staging exceeds its recovery budget", code=RefusalCode.STORAGE
                        )
                    async with staged_files.stage(
                        media,
                        child,
                        metadata,
                        stream,
                        age,
                        now=now,
                        max_bytes=limits.media_download_bytes,
                        timeout=120,
                    ) as staged:
                        staged_files.install(staged, required_prefix=AGE_MAGIC)
                        obj = staged.attachment
                else:
                    async for _ in stream:
                        pass
                    obj = runtime.store.get_attachment(owner, child.record_id, now=now) if verify else None
                if publish or verify:
                    if not obj or obj.ref != child or obj.parent_id != ref.record_id:
                        raise MigrationRefused("Missing or changed attachment", code=RefusalCode.ATTACHMENT)
                    (staged_files if publish else runtime.files).verify(obj)
                    row = (
                        child.vault_id,
                        child.record_id,
                        ref.record_id,
                        *astuple(child)[2:],
                        obj.receipt.size,
                        obj.receipt.sha256,
                    )
                    receipt.attachment(row)
                    if publish:
                        pending.execute("INSERT INTO objects VALUES(?,?,?,?,?,?,?,?,?)", row)
                used += obj.receipt.size if obj else old.source.size
                if not verify and used > limits.storage_bytes:
                    raise MigrationRefused("Attachment quota exceeded", code=RefusalCode.STORAGE)
                item.update(copied_bytes=True, attachment_record_id=child.record_id)
            if saved:
                raise MigrationRefused("Unmatched saved attachments", code=RefusalCode.RELATIONSHIP)
            # Imported versions are display-only. Media delivery uses only a
            # derived Vault object ID for bytes verified in the source snapshot.
            for part in capture["payload"]["media"]:
                part.pop("file_id", None)
                part.pop("unique_id", None)
            _check_imported_view(capture)
            prepare_record(ref, capture, tag)
        historical_count = placeholder_count = 0
        for event in legacy.standalone_events(owner, retention_seconds=historical_limit, now=now):
            if live and historical_count % 32 == 0:
                await asyncio.sleep(0)
                live.require_current()
            detail = event.capture["historical_event"]
            observed = int(detail["occurred_at"])
            if not ledger.status(owner).permits(observed):
                raise MigrationRefused("Historical event erase policy changed")
            ref = record.record_ref(receipt.identity("historical-event", event.source_id), event.expires_at)
            permit = ledger.permit(ref, event.policy_subject, observed)
            tag = ledger.authorize_record(ref, permit)
            _update(receipt.source, ("historical-event", event.expires_at, event.policy_subject, event.capture))
            prepare_record(ref, event.capture, tag)
            historical_count += 1
            placeholder_count += detail["kind"] == "unknown_deleted"
        if (historical_count, placeholder_count) != (historical.events, historical.messages):
            raise MigrationRefused("The historical inventory changed", code=RefusalCode.RELATIONSHIP)
        if verify:
            if not hmac.compare_digest(receipt.source.digest(), committed[0]) or not hmac.compare_digest(
                receipt.archive.digest(), committed[1]
            ):
                raise MigrationRefused("Import verification failed")
        if publish:
            if live:
                with live.commit_guard():
                    _publish(runtime, state, pending, staged_files, receipt, clock, expected_head)
            else:
                if not hmac.compare_digest(receipt.source.hexdigest(), approve_source):
                    raise MigrationRefused("Source changed")
                _publish(runtime, state, pending, staged_files, receipt, clock, expected_head)
    result = {
        "inventory": asdict(counts),
        "statistics_left_in_core": {
            name: source.execute(f"SELECT count(*) FROM archive_stat_{name} WHERE owner_id=?", (owner,)).fetchone()[0]
            for name in ("messages", "events")
        },
        "recipient": fingerprint,
        "source": receipt.source.hexdigest(),
        "published": publish or verify,
        "verified": verify,
    }
    if include_historical_events:
        result["historical_events"] = asdict(historical)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", required=True, type=int)
    parser.add_argument("--approve-recipient")
    parser.add_argument("--approve-source")
    parser.add_argument("--verify", action="store_true")
    parser.add_argument(
        "--preserve-legacy-retention",
        action="store_true",
        help="Keep the old retention policy for imported history, not the policy for new entries.",
    )
    parser.add_argument(
        "--include-historical-events",
        action="store_true",
        help="Also migrate verified legacy deletion placeholders and profile events.",
    )
    args = parser.parse_args()
    if bool(args.approve_recipient) != bool(args.approve_source) or (args.verify and args.approve_recipient):
        parser.error("Use --verify alone or provide both approvals for publication")
    settings = load_settings(require_token=False)
    with InstanceLock(settings.data_dir / "app.lock"):
        storage = RuntimeStorage.prepare(settings)
        with closing(source_connection(settings, storage)) as source:
            bot_id = int(source.execute("SELECT value FROM state WHERE key='bot_id'").fetchone()[0])
            service = SimpleNamespace(
                settings=settings,
                bot=SimpleNamespace(id=bot_id),
                database=None,
                config=ArchiveSettings.from_environment(),
            )
            if not (settings.data_dir / "private-vault").is_dir():
                raise MigrationRefused("No enrollment registry")
            lineage = source.execute("SELECT value FROM state WHERE key='private_vault_lineage'").fetchone()
            if not lineage:
                raise MigrationRefused("Missing source lineage")
            runtime = VaultRuntime(service)
            with closing(runtime.db):
                if lineage[0] != runtime.witness.lineage:
                    raise MigrationRefused("Unexpected source lineage")
                blobs = storage.blobs or LocalBlobStore(settings.data_dir.resolve() / "archive")
                report = asyncio.run(
                    migrate(
                        source,
                        blobs,
                        runtime,
                        AgeSealer(Path("/opt/vault/age")),
                        args.owner,
                        args.approve_recipient,
                        approve_source=args.approve_source,
                        verify=args.verify,
                        preserve_legacy_retention=args.preserve_legacy_retention,
                        include_historical_events=args.include_historical_events,
                    )
                )
                print(json.dumps(report))


if __name__ == "__main__":
    try:
        main()
    except MigrationRefused as refusal:
        # Only fixed policy messages. Never expose database, blob or parser errors.
        raise SystemExit(f"Vault import stopped ({refusal})") from None
    except Exception as error:
        raise SystemExit(f"Vault import stopped ({type(error).__name__})") from None
