"""Stopped, owner-scoped import. The source and its attachments are read-only."""

import argparse
import asyncio
import hashlib
import hmac
import json
import sqlite3
import time
from contextlib import aclosing, closing
from dataclasses import asdict, astuple
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

from archive.blobs import LocalBlobStore
from archive.config import ArchiveSettings
from archive.private_vault import AGE_MAGIC, PrivateVaultWriter, VaultRecipient, key_fingerprint
from archive.private_vault_media import Attachment
from archive.vault_runtime import VaultRuntime
from config import load_settings
from prototypes.private_vault.age_sealer import AgeSealer
from prototypes.private_vault.author_policy import AuthorLedger
from prototypes.private_vault.hpke_sealer import HpkeSealer
from prototypes.private_vault.migration_import import _check_imported_view
from prototypes.private_vault.migration_rehearsal import _checked_versions
from prototypes.private_vault.migration_saved_bytes import _all_legacy_blocks
from prototypes.private_vault.migration_source import LegacyArchive, MigrationRefused
from services.secure_storage import RuntimeStorage
from storage.lock import InstanceLock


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

    def __init__(self, runtime, state, fingerprint):
        self.vault = state.vault_id
        self.key = hmac.digest(runtime.author_key, b"ThreadDock/import/v2/" + self.vault.encode(), "sha256")
        self.source = hmac.new(self.key, b"source", "sha256")
        self.archive = hmac.new(self.key, b"archive", "sha256")
        _update(
            self.source, (fingerprint, state.owner_id, state.key_epoch, state.consent_epoch, state.retention_seconds)
        )

    def identity(self, kind, source_id):
        return UUID(bytes=hmac.digest(self.key, f"{kind}/{source_id}".encode(), "sha256")[:16], version=4).hex

    async def stream(self, blobs, ref):
        size = 0
        async with aclosing(_all_legacy_blocks(blobs, ref)) as blocks:
            async for block in blocks:
                self.source.update(block)
                size += len(block)
                yield block
        if size != ref.size:
            raise MigrationRefused("Incomplete attachment")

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
        raise MigrationRefused("Missing source relationship")
    imported.update(dict(row))
    if imported["position_from_latest"] == 0:
        for subject in ("chat", "message"):
            aliases = source.execute(
                f"SELECT old_id FROM archive_{subject}_aliases WHERE owner_id=? AND {subject}_id=? ORDER BY old_id LIMIT 129",
                (owner, imported[subject]),
            ).fetchall()
            if len(aliases) > 128:
                raise MigrationRefused("Too many aliases")
            imported[f"{subject}_aliases"] = [alias[0] for alias in aliases]


def _publish(runtime, state, pending, receipt, clock, expected_head):
    db = runtime.db
    with runtime.witness.fence(expected=expected_head) as head, db:
        db.execute("BEGIN IMMEDIATE")
        head.require_applied(db, runtime.author_key)
        if runtime.store.paired_status(state.owner_id) != state:
            raise MigrationRefused("Changed enrollment")
        db.executemany(
            "INSERT INTO private_vault_records_v2 VALUES(?,?,?,?,?,?,?,?)", pending.execute("SELECT * FROM records")
        )
        db.executemany(
            "INSERT INTO private_vault_attachments VALUES(?,?,?,?,?,?,?,?,?)", pending.execute("SELECT * FROM objects")
        )
        db.executemany(
            "INSERT INTO private_vault_ordinary_captures(vault_id,record_id) VALUES(?,?)",
            pending.execute("SELECT v,r FROM objects"),
        )
        # The receipt commits with the rows. A pre-commit crash leaves only
        # unindexed ciphertext, swept under the instance lock on the next start.
        db.execute(
            "INSERT INTO private_vault_imports VALUES(?,?,?)",
            (state.vault_id, receipt.source.digest(), receipt.archive.digest()),
        )
        if pending.execute(
            "SELECT 1 FROM records WHERE e<=? LIMIT 1", (max(int(clock()), head.expiry_through),)
        ).fetchone():
            raise MigrationRefused("Retention elapsed while importing")


async def migrate(
    source, blobs, runtime, age, owner, approval=None, clock=time.time, *, approve_source=None, verify=False
):
    if not source.execute("PRAGMA query_only").fetchone()[0]:
        raise MigrationRefused("Read-only source required")
    source.execute("BEGIN")
    if (
        source.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok"
        or source.execute("PRAGMA foreign_key_check").fetchone()
    ):
        raise MigrationRefused("Invalid archive")
    state = runtime.store.paired_status(owner)
    if not state or not state.key_pair or state.capture_enabled or not state.consent_epoch:
        raise MigrationRefused("Confirm the keys and pause capture first")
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
    expected_head = runtime.head()
    with runtime.witness.fence(expected=expected_head) as head:
        head.require_applied(db, runtime.author_key)
        if head.reset_for(state.vault_id):
            raise MigrationRefused("History was cleared")
    legacy = LegacyArchive(source, saved_bytes=True, shared_owner_state=True)
    counts = legacy.inventory(owner)
    if not counts.retained.versions:
        raise MigrationRefused("No retained versions")
    pair = state.key_pair
    fingerprint = key_fingerprint(pair.record_key + "/" + pair.attachment_key)
    publish = approval is not None
    if (approve_source is not None) != publish or (publish and (approval != fingerprint or verify)):
        raise MigrationRefused("Invalid approvals")
    receipt = ImportReceipt(runtime, state, fingerprint)
    ledger = AuthorLedger(db, runtime.author_key)
    writer = PrivateVaultWriter(HpkeSealer(), runtime.store)
    scope = (owner, state.vault_id, state.key_epoch, state.consent_epoch)
    record, media = (VaultRecipient(*scope, key) for key in (pair.record_key, pair.attachment_key))
    now = int(clock())
    used = db.execute("SELECT coalesce(sum(ciphertext_size),0) FROM private_vault_attachments").fetchone()[0]
    limits = runtime.service.config
    versions = _checked_versions(legacy, record, counts, retention_seconds=state.retention_seconds, now=now)
    # Only ciphertext and opaque lookup fields enter the temporary database.
    with closing(sqlite3.connect("", isolation_level=None)) as pending:
        pending.executescript("""CREATE TABLE records(v,r,k,c,f,e,b,a);
                           CREATE TABLE objects(v,r,p,k,c,f,e,s,h);""")
        try:
            for _, version in versions:
                ref = record.record_ref(receipt.identity("record", version.source_id), version.expires_at)
                capture = version.capture
                permit = ledger.permit(ref, capture["sender_id"], int(capture["sent_at"]))
                tag = ledger.authorize_record(ref, permit)
                imported = capture["payload"]["legacy_import"]
                _context(source, owner, imported)
                _update(receipt.source, (version.expires_at, capture))
                for old, item in zip(version.saved_media, imported.get("media_metadata", ()), strict=True):
                    child = media.record_ref(receipt.identity("attachment", old.source.identifier), ref.expires_at)
                    metadata = Attachment(
                        owner, ref.record_id, old.filename, old.mime_type, old.source.size, old.protected, old.ephemeral
                    )
                    if old.source.size > limits.media_download_bytes or (
                        not verify and used + old.source.size > limits.storage_bytes
                    ):
                        raise MigrationRefused("Attachment quota exceeded")
                    stream = receipt.stream(blobs, old.source)
                    if publish:
                        async with runtime.files.stage(
                            media,
                            child,
                            metadata,
                            stream,
                            age,
                            now=now,
                            max_bytes=limits.media_download_bytes,
                            timeout=120,
                        ) as staged:
                            runtime.files.install(staged, required_prefix=AGE_MAGIC)
                            obj = staged.attachment
                    else:
                        async for _ in stream:
                            pass
                        obj = runtime.store.get_attachment(owner, child.record_id, now=now) if verify else None
                    if publish or verify:
                        if not obj or obj.ref != child or obj.parent_id != ref.record_id:
                            raise MigrationRefused("Missing or changed attachment")
                        runtime.files.verify(obj)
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
                        raise MigrationRefused("Attachment quota exceeded")
                    item.update(copied_bytes=True, attachment_record_id=child.record_id)
                _check_imported_view(capture)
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
                    if publish:
                        row = (*astuple(ref), sealed.ciphertext, tag)
                        pending.execute("INSERT INTO records VALUES(?,?,?,?,?,?,?,?)", row)
                        receipt.record(row)
            if verify:
                if not hmac.compare_digest(receipt.source.digest(), committed[0]) or not hmac.compare_digest(
                    receipt.archive.digest(), committed[1]
                ):
                    raise MigrationRefused("Import verification failed")
            if publish:
                if not hmac.compare_digest(receipt.source.hexdigest(), approve_source):
                    raise MigrationRefused("Source changed")
                _publish(runtime, state, pending, receipt, clock, expected_head)
        finally:
            if publish:
                runtime.store.reconcile_attachments_stopped(runtime.files)
    return {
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", required=True, type=int)
    parser.add_argument("--approve-recipient")
    parser.add_argument("--approve-source")
    parser.add_argument("--verify", action="store_true")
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
