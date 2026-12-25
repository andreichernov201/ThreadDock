"""Stopped, owner-scoped import. The source and its attachments are read-only."""

import argparse
import asyncio
import json
import os
import sqlite3
import time
from contextlib import closing
from dataclasses import asdict, astuple
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from archive.blobs import LocalBlobStore, sync_directory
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


async def migrate(source, blobs, runtime, age, owner, approval=None, clock=time.time):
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
    legacy = LegacyArchive(source, saved_bytes=True)
    counts = legacy.inventory(owner)
    if not counts.retained.versions:
        raise MigrationRefused("No retained versions")
    pair = state.key_pair
    fingerprint = key_fingerprint(pair.record_key + "/" + pair.attachment_key)
    report = {"inventory": asdict(counts), "recipient": fingerprint, "published": False}
    if approval is None:
        return report
    if approval != fingerprint:
        raise MigrationRefused("Recipient changed")
    db = runtime.db
    ledger = AuthorLedger(db, runtime.author_key)
    writer = PrivateVaultWriter(HpkeSealer(), runtime.store)
    scope = (owner, state.vault_id, state.key_epoch, state.consent_epoch)
    record, media = (VaultRecipient(*scope, key) for key in (pair.record_key, pair.attachment_key))
    now = int(clock())
    used = db.execute("SELECT coalesce(sum(ciphertext_size),0) FROM private_vault_attachments").fetchone()[0]
    limits = runtime.service.config
    marker = runtime.checkpoint.parent / ("import-" + state.vault_id)
    if marker.exists():
        raise MigrationRefused("An import has already been attempted for this vault")
    # Only ciphertext and opaque lookup fields enter the temporary database.
    with closing(sqlite3.connect("")) as pending:
        pending.executescript("""CREATE TABLE records(v,r,k,c,f,e,b,a);
                           CREATE TABLE objects(v,r,p,k,c,f,e,s,h);""")
        try:
            for _, version in _checked_versions(legacy, record, counts, retention_seconds=None, now=now):
                ref = record.record_ref(uuid4().hex, version.expires_at)
                capture = version.capture
                permit = ledger.permit(ref, capture["sender_id"], int(capture["sent_at"]))
                tag = ledger.authorize_record(ref, permit)
                imported = capture["payload"]["legacy_import"]
                for old, item in zip(version.saved_media, imported.get("media_metadata", ()), strict=True):
                    child = media.record_ref(uuid4().hex, ref.expires_at)
                    metadata = Attachment(
                        owner, ref.record_id, old.filename, old.mime_type, old.source.size, old.protected, old.ephemeral
                    )
                    if used + old.source.size > limits.storage_bytes:
                        raise MigrationRefused("Attachment quota exceeded")
                    async with runtime.files.stage(
                        media,
                        child,
                        metadata,
                        _all_legacy_blocks(blobs, old.source),
                        age,
                        now=now,
                        max_bytes=limits.media_download_bytes,
                        timeout=120,
                    ) as staged:
                        runtime.files.install(staged, required_prefix=AGE_MAGIC)
                        obj = staged.attachment
                    runtime.files.verify(obj)
                    used += obj.receipt.size
                    if used > limits.storage_bytes:
                        raise MigrationRefused("Attachment quota exceeded")
                    pending.execute(
                        "INSERT INTO objects VALUES(?,?,?,?,?,?,?,?,?)",
                        (
                            child.vault_id,
                            child.record_id,
                            ref.record_id,
                            *astuple(child)[2:],
                            obj.receipt.size,
                            obj.receipt.sha256,
                        ),
                    )
                    item.update(copied_bytes=True, attachment_record_id=child.record_id)
                _check_imported_view(capture)
                sealed = writer.prepare(record, ref, capture, now=now)
                pending.execute("INSERT INTO records VALUES(?,?,?,?,?,?,?,?)", (*astuple(ref), sealed.ciphertext, tag))
            with runtime.witness.fence(expected=runtime.head()) as head:
                head.require_applied(db, runtime.author_key)
                if (
                    runtime.store.paired_status(owner) != state
                    or pending.execute(
                        "SELECT 1 FROM records WHERE e<=? LIMIT 1", (max(int(clock()), head.expiry_through),)
                    ).fetchone()
                ):
                    raise MigrationRefused("Expired record or changed enrollment")
                # A crash with the marker present requires inspection, never a blind second import.
                with marker.open("xb") as receipt:
                    receipt.write(b"v1")
                    receipt.flush()
                    os.fsync(receipt.fileno())
                sync_directory(marker.parent)
                with db:
                    db.executemany(
                        "INSERT INTO private_vault_records_v2 VALUES(?,?,?,?,?,?,?,?)",
                        pending.execute("SELECT * FROM records"),
                    )
                    db.executemany(
                        "INSERT INTO private_vault_attachments VALUES(?,?,?,?,?,?,?,?,?)",
                        pending.execute("SELECT * FROM objects"),
                    )
                    db.executemany(
                        "INSERT INTO private_vault_ordinary_captures(vault_id,record_id) VALUES(?,?)",
                        pending.execute("SELECT v,r FROM objects"),
                    )
                report["published"] = True
        finally:
            runtime.store.reconcile_attachments_stopped(runtime.files)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", required=True, type=int)
    parser.add_argument("--approve-recipient")
    args = parser.parse_args()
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
            runtime = VaultRuntime(service)
            with closing(runtime.db):
                blobs = storage.blobs or LocalBlobStore(settings.data_dir.resolve() / "archive")
                report = asyncio.run(
                    migrate(
                        source, blobs, runtime, AgeSealer(Path("/opt/vault/age")), args.owner, args.approve_recipient
                    )
                )
                print(json.dumps(report))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        raise SystemExit(f"Vault import stopped ({type(error).__name__})") from None
