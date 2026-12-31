"""Read-only aggregate inventory of sealed archive objects and unfinished work."""

import argparse
import hashlib
import json
import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

from archive.private_vault import OPAQUE_ID
from archive.private_vault_media import CHUNK_BYTES
from prototypes.private_vault.attachment_store import OBJECT_NAME, PART_NAME, _file_stamp
from prototypes.private_vault.backup import DATABASE

COUNTS = {
    "vaults": "private_vaults",
    "records": "private_vault_records_v2",
    "attachments": "private_vault_attachments",
    "pending_hidden_cleanup": "private_vault_hidden_cleanup",
    "pending_owner_erasure": "private_vault_clear_pending",
}


def _check_file(path: Path, size: int, expected_sha: str, *, hashes: bool) -> str:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            return "invalid"
        if not hashes:
            return "ok"
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or opened.st_size != size or not os.path.samestat(info, opened):
                return "invalid"
            digest = hashlib.sha256()
            while block := stream.read(CHUNK_BYTES):
                digest.update(block)
            if _file_stamp(os.fstat(stream.fileno())) != _file_stamp(opened) or _file_stamp(
                path.lstat()
            ) != _file_stamp(opened):
                return "changed"
            return "ok" if digest.hexdigest() == expected_sha else "invalid"
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unreadable"


def _inventory(db: sqlite3.Connection, objects: Path, *, hashes: bool) -> dict:
    report = {name: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for name, table in COUNTS.items()}
    report["sqlite_ok"] = db.execute("PRAGMA quick_check").fetchall() == [("ok",)]
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    if "private_vault_media_retries" in tables:
        report["pending_media"] = db.execute(
            "SELECT count(*) FROM private_vault_media_retries WHERE descriptor IS NOT NULL"
        ).fetchone()[0]
        report["unavailable_media"] = db.execute(
            "SELECT count(*) FROM private_vault_media_retries WHERE descriptor IS NULL"
        ).fetchone()[0]
        report["indexed_retry_conflicts"] = db.execute("""
            SELECT count(*) FROM private_vault_media_retries p
            JOIN private_vault_attachments a ON (a.vault_id,a.record_id)=(p.vault_id,p.child_id)
        """).fetchone()[0]
    else:
        report.update(pending_media=0, unavailable_media=0, indexed_retry_conflicts=0)
    if "private_vault_page_order" in tables:
        from prototypes.private_vault.timeline_index import consistent

        report["timeline_index_ok"] = consistent(db)
        report["thumbnails"] = db.execute("SELECT count(*) FROM private_vault_media_thumbs").fetchone()[0]
    else:
        report.update(timeline_index_ok=True, thumbnails=0)
    report["foreign_key_errors"] = sum(1 for _ in db.execute("PRAGMA foreign_key_check"))
    report["attachment_scope_errors"] = db.execute("""
        SELECT count(*) FROM private_vault_attachments a
        LEFT JOIN private_vault_records_v2 r ON (r.vault_id,r.record_id)=(a.vault_id,a.parent_id)
        WHERE r.record_id IS NULL OR a.record_id=a.parent_id OR a.key_epoch!=r.key_epoch
            OR a.consent_epoch!=r.consent_epoch OR
            (r.expires_at IS NOT NULL AND (a.expires_at IS NULL OR a.expires_at>r.expires_at))
    """).fetchone()[0]
    report["history_counter_errors"] = db.execute("""
        SELECT count(*) FROM private_vault_live_history h
        JOIN private_vault_records_v2 r USING(vault_id,record_id)
        LEFT JOIN (
            SELECT vault_id,parent_id,count(*) AS n,sum(ciphertext_size) AS size
            FROM private_vault_attachments GROUP BY vault_id,parent_id
        ) a ON (a.vault_id,a.parent_id)=(h.vault_id,h.record_id)
        WHERE h.objects!=1+coalesce(a.n,0) OR h.ciphertext_bytes!=length(r.ciphertext)+coalesce(a.size,0)
    """).fetchone()[0]
    report["retained_events"] = db.execute(
        "SELECT count(*) FROM private_vault_live_history WHERE retained=1"
    ).fetchone()[0]
    report["staged_files"] = report["unindexed_files"] = report["unknown_entries"] = 0
    report.update({f"object_{state}": 0 for state in ("ok", "invalid", "missing", "unreadable", "changed")})
    report["ciphertext_bytes"] = 0
    indexed = set()
    for vault_id, record_id, size, digest in db.execute(
        "SELECT vault_id,record_id,ciphertext_size,ciphertext_sha256 FROM private_vault_attachments"
    ):
        if (
            not isinstance(vault_id, str)
            or not OPAQUE_ID.fullmatch(vault_id)
            or not isinstance(record_id, str)
            or not OPAQUE_ID.fullmatch(record_id)
            or type(size) is not int
            or size <= 0
            or not isinstance(digest, str)
            or len(digest) != 64
            or any(bit not in "0123456789abcdef" for bit in digest)
        ):
            report["object_invalid"] += 1
            continue
        name = f"{vault_id}-{record_id}.age"
        indexed.add(name)
        report["ciphertext_bytes"] += size
        state = _check_file(objects / name, size, digest, hashes=hashes)
        report[f"object_{state}"] += 1
    for entry in objects.iterdir():
        if entry.name in indexed:
            continue
        if PART_NAME.fullmatch(entry.name):
            report["staged_files"] += 1
        elif OBJECT_NAME.fullmatch(entry.name):
            report["unindexed_files"] += 1
        else:
            report["unknown_entries"] += 1
    return report


def inspect(root: Path, *, hashes: bool = False) -> dict:
    root = root.absolute()
    if root.resolve() != root or not root.is_dir():
        raise ValueError("Invalid sealed archive directory")
    path, objects = root / DATABASE, root / "objects"
    if not stat.S_ISREG(path.lstat().st_mode) or objects.resolve() != objects or not objects.is_dir():
        raise ValueError("Invalid sealed archive paths")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.execute("PRAGMA query_only=ON")
        # Never repair or delete anything. A concurrent commit can invalidate the file inventory.
        before = db.execute("PRAGMA data_version").fetchone()[0]
        db.execute("BEGIN")
        report = _inventory(db, objects, hashes=hashes)
        db.rollback()
        report["stable_snapshot"] = db.execute("PRAGMA data_version").fetchone()[0] == before
    report["hashes_checked"] = hashes
    report["healthy"] = (
        report["stable_snapshot"]
        and report["sqlite_ok"]
        and report["timeline_index_ok"]
        and not any(
            report[key]
            for key in (
                "foreign_key_errors",
                "attachment_scope_errors",
                "history_counter_errors",
                "pending_media",
                "unavailable_media",
                "indexed_retry_conflicts",
                "object_invalid",
                "object_missing",
                "object_unreadable",
                "object_changed",
                "unknown_entries",
                "pending_hidden_cleanup",
                "pending_owner_erasure",
                "staged_files",
                "unindexed_files",
            )
        )
    )
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="private-vault/archive directory or verified offline copy")
    parser.add_argument("--hashes", action="store_true", help="Read sealed attachment bytes and compare SHA-256")
    args = parser.parse_args(argv)
    try:
        result = inspect(args.archive, hashes=args.hashes)
    except (OSError, sqlite3.Error, ValueError):
        print(json.dumps({"healthy": False, "error": "inventory_unavailable"}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0 if result["healthy"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
