"""Offline v2 SQLite COPY -> private SQLCipher candidate. Never select a volume or start the application."""

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
from contextlib import ExitStack, closing
from pathlib import Path

import sqlcipher3
from cryptography.exceptions import InvalidTag

from archive.blobs import BLOCK_BYTES, BlobRef, ensure_directory, sync_directory
from archive.encrypted_blobs import EncryptedBlobs
from core.paths import local_path
from scripts import protected_backup as vault
from storage.keys import STORAGE_BINDING, CoreKeys, FileKeyProvider, KeyID
from storage.v2_schema import EXPORT_GRANT_DDL, REPLY_DDL

# Only this reviewed ThreadDock schema family. Do not silently downgrade newer layouts.
TABLES = frozenset(
    """
    archive_author_optouts archive_biometrics archive_chat_aliases archive_chats archive_connection_details
    archive_current_connections archive_errors archive_events archive_export_grants archive_media
    archive_media_cache archive_message_aliases archive_messages archive_owners archive_search archive_sessions
    archive_stat_events archive_stat_media archive_stat_messages archive_statistics_resets archive_tasks
    archive_unlock_limits archive_vault_copies archive_vault_requests archive_versions
    business_chats business_event_routes business_events business_requests cache cache_aliases connections
    deliveries download_preferences groups guest_replies inline_tickets jobs reply_jobs sender_allowlist
    state telegram_cache telegram_files
    """.split()
)
OPTIONAL = frozenset({"archive_vault_topic_attempts"})
# Before export permissions and durable replies landed, none of these tables existed.
EARLY_V2_MISSING = frozenset({"archive_export_grants", "inline_tickets", "reply_jobs"})


def require(ok) -> None:
    if not ok:
        raise ValueError("Offline migration refused")


def _logical_copy(db, tables: frozenset[str]) -> int:
    """Compare schema and every logical row while the read-only source remains attached."""
    schema = "SELECT type,name,tbl_name,sql FROM {}.sqlite_schema ORDER BY type,name"
    require(db.execute(schema.format("legacy")).fetchall() == db.execute(schema.format("main")).fetchall())
    rows = 0
    for name in sorted(tables):
        # The FTS rowid is the archive version id. Other logical ids are explicit
        # columns; implicit rowids of ordinary tables can be compacted by export.
        fields = "rowid,*" if name == "archive_search" else "*"
        query = f'SELECT {fields} FROM {{}}."{name}" ORDER BY rowid'
        left, right = db.execute(query.format("legacy")), db.execute(query.format("main"))
        for previous, current in zip(left, right, strict=True):
            require(previous == current and tuple(map(type, previous)) == tuple(map(type, current)))
            rows += 1
    return rows


def _check_grant_parents(db) -> None:
    # SQLite accepts triggers on non-existent UPDATE OF columns; check the
    # referenced keys and fields before creating any grants or triggers.
    for table, key, kind, fields in (
        ("archive_tasks", "id", "INTEGER", {"owner_id": "INTEGER", "kind": "TEXT", "status": "TEXT"}),
        ("archive_owners", "owner_id", "INTEGER", {"pin_hash": "TEXT"}),
        ("archive_sessions", "token_hash", "TEXT", {"owner_id": "INTEGER", "unlocked_until": "REAL"}),
    ):
        columns = {
            name: (column_type, required, pk)
            for _, name, column_type, required, _, pk in db.execute(f'PRAGMA legacy.table_info("{table}")')
        }
        require([(name, spec[0], spec[2]) for name, spec in columns.items() if spec[2]] == [(key, kind, 1)])
        for name, column_type in fields.items():
            require(columns[name] == (column_type, int(name != "pin_hash"), 0))
    require(
        not db.execute(
            """SELECT 1 FROM legacy.archive_tasks
               WHERE kind='export' AND status IN ('pending','running','sending') LIMIT 1"""
        ).fetchone()
    )


def _validate_source(db) -> frozenset[str]:
    require(db.execute("PRAGMA legacy.user_version").fetchone() == (2,))
    require(db.execute("PRAGMA legacy.integrity_check").fetchall() == [("ok",)])
    require(not db.execute("PRAGMA legacy.foreign_key_check").fetchone())
    tables = dict(
        db.execute(
            """SELECT name,type FROM pragma_table_list WHERE schema='legacy'
               AND type IN ('table','virtual') AND name NOT GLOB 'sqlite_*'"""
        )
    )
    present = frozenset(tables)
    require(present <= TABLES | OPTIONAL)
    missing = TABLES - present
    require(not missing or missing == EARLY_V2_MISSING)
    if missing:
        _check_grant_parents(db)
    require({name for name, kind in tables.items() if kind == "virtual"} == {"archive_search"})
    require(not db.execute("SELECT 1 FROM legacy.state WHERE key=?", (STORAGE_BINDING,)).fetchone())
    require(
        not db.execute(
            """SELECT 1 FROM legacy.archive_messages m JOIN legacy.archive_chats c ON c.id=m.chat_id
                WHERE m.owner_id<>c.owner_id
               UNION ALL SELECT 1 FROM legacy.archive_versions v JOIN legacy.archive_messages m ON m.id=v.message_id
                WHERE v.owner_id<>m.owner_id
               UNION ALL SELECT 1 FROM legacy.archive_media a JOIN legacy.archive_messages m ON m.id=a.message_id
                WHERE a.owner_id<>m.owner_id
               UNION ALL SELECT 1 FROM legacy.archive_search s LEFT JOIN legacy.archive_versions v ON v.id=s.rowid
                WHERE v.id IS NULL OR v.owner_id IS NOT s.owner_id OR v.message_id IS NOT s.message_id
               UNION ALL SELECT 1 FROM legacy.archive_versions v LEFT JOIN legacy.archive_search s ON s.rowid=v.id
                WHERE s.rowid IS NULL"""
        ).fetchone()
    )
    return present


def _export(source: Path, target: Path, keys: CoreKeys) -> int:
    target.touch(mode=0o600, exist_ok=False)
    with closing(sqlcipher3.connect(target.as_uri() + "?mode=rw", uri=True)) as db:
        db.set_key(keys.cipher.key.hex())
        db.execute("PRAGMA cipher_log_level=NONE")
        require(db.execute("PRAGMA cipher_version").fetchone()[0])
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        require(db.execute("PRAGMA temp_store").fetchone() == (2,))
        db.execute("ATTACH DATABASE ? AS legacy KEY ''", (source.as_uri() + "?mode=ro&immutable=1",))
        tables = _validate_source(db)
        db.execute("SELECT sqlcipher_export('main','legacy')").fetchall()
        db.execute("PRAGMA main.user_version=2")
        db.execute("DETACH DATABASE legacy")
    # sqlcipher_export writes the FTS schema entries directly. Reopen to load
    # their virtual-table module, then compare the persisted data, not a cache.
    with closing(keys.cipher.open_existing(target)) as db:
        db.row_factory = None
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("ATTACH DATABASE ? AS legacy KEY ''", (source.as_uri() + "?mode=ro&immutable=1",))
        rows = _logical_copy(db, tables)
        db.execute("DETACH DATABASE legacy")
        db.set_authorizer(
            lambda op, table, column, schema, origin: sqlcipher3.SQLITE_DENY if origin else sqlcipher3.SQLITE_OK
        )
        with db:
            if TABLES - tables:
                # Only after exact comparison and DETACH. Do not run runtime
                # initialization, backfills, pruning or implicit script commits.
                db.execute("BEGIN IMMEDIATE")
                for statement in REPLY_DDL + EXPORT_GRANT_DDL:
                    # Existing object names are not a reason to reuse old DDL.
                    db.execute(statement.replace(" IF NOT EXISTS ", " ", 1))
                require(not db.execute("PRAGMA foreign_key_check").fetchone())
                for table in EARLY_V2_MISSING:
                    require(not db.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone())
            db.execute("INSERT INTO state(key, value) VALUES(?, ?)", (STORAGE_BINDING, keys.binding))
    return rows


def _encrypt(source: Path, work: Path, files: dict, keys: CoreKeys) -> tuple[dict, int]:
    """Bind the intermediate's ciphertext to exactly one recorded source per attachment."""
    target = work / vault.DATABASE
    rows = _export(source / vault.DATABASE, target, keys)
    store = EncryptedBlobs(work / "archive", keys.attachment_version, keys.attachment_key)
    remaining = set(files) - {vault.DATABASE}
    with closing(keys.open_existing(target)) as db:
        vault.require_retained_media(db)
        for owner, identifier, size, cached, pinned in db.execute(
            """SELECT owner_id,id,size,0,0 FROM archive_media WHERE local_path IS NOT NULL
               UNION ALL
               SELECT a.owner_id,a.id,p.size,1,p.pinned FROM archive_media_cache p
               LEFT JOIN archive_media a ON a.id=p.media_id"""
        ):
            ref = BlobRef(owner, identifier, size)
            dest = "archive/" + ref.relative
            name = dest
            if cached:
                cached_name = f"archive/cache/{ref.owner_id}/{ref.identifier}"
                if cached_name in files:
                    require(dest not in files)
                    name = cached_name
                else:
                    require(pinned == 1)
            remaining.remove(name)
            require(files[name][0] == ref.size)
            with local_path(source, name).open("rb") as stream:
                store.write_stream(ref, iter(lambda: stream.read(BLOCK_BYTES), b""))
            digest = hashlib.sha256()
            for chunk in store.read_range(ref):
                digest.update(chunk)
            require(digest.digest() == files[name][1])
            if name != dest:
                cache_path = local_path(work, name)
                ensure_directory(cache_path.parent)
                store.encrypted_path(ref).rename(cache_path)
        require(not remaining)
    # The private intermediate contains no plaintext copies. Reuse the same
    # canonicalization, retained-event and pinned receipt policy as the sealer.
    encrypted = {}
    total = 0
    for name in files:
        path = local_path(work, name)
        size = vault.regular(path, vault.MAX_BYTES - total)
        total += size
        with path.open("rb") as stream:
            encrypted[name] = (size, vault.transfer(stream, None, size))
            require(not stream.read(1))
    return encrypted, rows


def run(args) -> dict:
    import fcntl

    require(sys.platform == "linux" and args.stopped)
    source = args.source
    before, after = {}, {}
    files = vault._inventory(source, working_metadata=before, plaintext=True)
    with ExitStack() as stack:
        if "app.lock" in before:
            lock = stack.enter_context(local_path(source, "app.lock").open("rb"))
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        digest = vault.fingerprint(files)
        if args.command == "inspect":
            return {"source_sha256": digest}
        require(args.command == "prepare" and args.source_sha256 == digest)
        dest = args.destination
        require(dest.is_absolute() and dest.name not in ("", ".."))
        vault.private(dest.parent)
        vault.private(args.key_directory)
        require(not dest.is_relative_to(source) and not dest.is_relative_to(args.key_directory))
        provider = FileKeyProvider(args.key_directory, source)
        provider.require_only(KeyID("database", args.database_version), KeyID("attachments", args.attachment_version))
        keys = CoreKeys.load(
            provider,
            database_version=args.database_version,
            attachment_version=args.attachment_version,
            expected_generation=args.storage_generation,
        )
        # Two encrypted copies, transient SQL space and filesystem overhead.
        # This is only a conservative preflight. ENOSPC still blocks publication.
        require(shutil.disk_usage(dest.parent).free >= 4 * sum(n for n, _ in files.values()) + 64 * 1024**2)
        dest.mkdir(mode=0o700)
        sync_directory(dest.parent)
        with tempfile.TemporaryDirectory(dir=dest, prefix=".pending-") as dirname:
            candidate = Path(dirname)
            with tempfile.TemporaryDirectory(dir=dest, prefix=".encrypt-") as scratch:
                work = Path(scratch)
                encrypted, rows = _encrypt(source, work, files, keys)
                promoted = vault._prepare_copy(work, candidate, encrypted, keys)
            tree = vault.fingerprint(vault.inventory(candidate))
            require(files == vault._inventory(source, working_metadata=after, plaintext=True) and before == after)
            candidate.rename(dest / "candidate")
            sync_directory(dest)
    return {
        "source_sha256": digest,
        "tree_sha256": tree,
        "storage_generation": args.storage_generation,
        "compared_rows": rows,
        "promoted": promoted,
    }


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("inspect", "prepare"):
        cmd = commands.add_parser(name, allow_abbrev=False)
        cmd.add_argument("source", type=Path)
        cmd.add_argument("--stopped", action="store_true", required=True, help="All writers stopped; offline copy only")
        if name == "prepare":
            cmd.add_argument("destination", type=Path)
            cmd.add_argument("--source-sha256", required=True)
            cmd.add_argument("--key-directory", type=Path, required=True)
            for option in ("storage-generation", "database-version", "attachment-version"):
                cmd.add_argument("--" + option, type=int, required=True)
    try:
        print(json.dumps(run(parser.parse_args()), sort_keys=True))
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, InvalidTag, sqlcipher3.Error):
        parser.exit(1, "Migration refused. Quarantine any output; the source was not selected or replaced.\n")


if __name__ == "__main__":
    main()
