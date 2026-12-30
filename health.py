"""Read-only readiness and local Prometheus textfile output. No public listener."""

import argparse
import json
import math
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from config import load_settings
from services.phase_metrics import KEY, render
from services.resources import metrics as resource_metrics
from storage.cipher import SqlCipher
from storage.keys import CoreKeys, FileKeyProvider, KeyID

STATES = {
    "jobs": ("queued", "running", "ready", "sending", "failed", "uncertain"),
    "archive_tasks": ("pending", "running", "sending", "failed", "uncertain"),
    "reply_jobs": ("queued", "uploading", "sending", "failed", "uncertain"),
}


def archive_pressure(directory: Path) -> list[str]:
    """Expose the highest utilization only. No owner, record or content labels."""
    path = directory / "private-vault/archive/sealed.sqlite3"
    if not path.is_file():
        return []
    from archive.private_vault_retention import HiddenContextBudget

    limits = HiddenContextBudget()
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as vault:
            row = vault.execute("""
                SELECT max(n),max(b),sum(n),sum(b) FROM (
                    SELECT sum(objects) n,sum(size) b FROM (
                        SELECT vault_id,objects,ciphertext_bytes AS size FROM private_vault_live_history WHERE retained=0
                        UNION ALL SELECT vault_id,1,ciphertext_bytes FROM private_vault_hidden_cleanup
                    ) GROUP BY vault_id
                )
            """).fetchone()
    except sqlite3.Error:
        return ["threaddock_context_probe_ok 0"]
    capacities = (limits.per_vault_objects, limits.per_vault_bytes, limits.all_vaults_objects, limits.all_vaults_bytes)
    pressure = max((value or 0) / limit for value, limit in zip(row, capacities, strict=True))
    return ["threaddock_context_probe_ok 1", f"threaddock_context_percent {pressure * 100:.3f}"]


def apify_metrics(db) -> list[str]:
    row = db.execute("SELECT value FROM state WHERE key='apify-cycle-v2' AND length(value)<1048576").fetchone()
    if not row:
        return []
    try:
        data = json.loads(row[0])
        balance, posts = data.get("available_cents", data["remaining_cents"]), data["posts"]
        if not (data["start"] <= time.time() < data["end"]):
            return []
    except (ValueError, KeyError, TypeError, RecursionError):
        return []
    if type(balance) is not int or not 0 <= balance < 10**19 or not isinstance(posts, dict):
        return []
    return [f"threaddock_apify_remaining_cents {balance}", f"threaddock_apify_reserved_posts {len(posts)}"]


def inspect(path: Path, metrics: bool = False, *, cipher: SqlCipher | CoreKeys | None = None) -> tuple[bool, list[str]]:
    lines = []
    connection = (
        sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=1)
        if cipher is None
        else cipher.open_existing(path, readonly=True)
    )
    with closing(connection) as db:
        row = db.execute("SELECT value FROM state WHERE key='heartbeat'").fetchone()
        age = time.time() - float(row[0]) if row else -1
        ready = math.isfinite(age) and 0 <= age < 60
        db.execute("SELECT id FROM jobs LIMIT 1")
        if metrics:
            lines.extend(resource_metrics(path.parent))
            lines.extend(archive_pressure(path.parent))
            lines.extend(apify_metrics(db))
            snapshot = db.execute("SELECT value FROM state WHERE key=? AND length(value)<4096", (KEY,)).fetchone()
            if ready and snapshot:
                lines.extend(render(snapshot[0]))
            lines.append(f"threaddock_heartbeat_age_seconds {age if math.isfinite(age) else -1:.3f}")
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table, states in STATES.items():
                if table not in tables:
                    continue
                counts = dict(db.execute(f"SELECT status,count(*) FROM {table} GROUP BY status"))
                for state in states:
                    lines.append(f'threaddock_jobs{{queue="{table}",state="{state}"}} {counts.get(state, 0)}')
            oldest = db.execute("SELECT min(created_at) FROM jobs WHERE status='queued'").fetchone()[0]
            lines.append(f"threaddock_oldest_queued_seconds {max(0, time.time() - oldest) if oldest else 0:.3f}")
    return ready, lines


def _probe(args: argparse.Namespace) -> tuple[bool, list[str]]:
    settings = load_settings(require_token=False)
    data = settings.data_dir
    path = data / "threaddock.sqlite3"
    if settings.storage_mode == "sqlcipher":
        from services.secure_storage import pinned_keys

        if args.storage_mode is not None or args.key_directory is not None or args.key_version is not None:
            raise ValueError("Cannot override the Core key policy")
        cipher = pinned_keys(settings)
    elif args.storage_mode in (None, "sqlite"):
        if args.key_directory is not None or args.key_version is not None:
            raise ValueError("Key options require explicit SQLCipher mode")
        return inspect(path, args.metrics)
    else:
        if args.storage_mode != "sqlcipher" or args.key_directory is None or args.key_version is None:
            raise ValueError("Expected an explicit SQLCipher key directory and version")
        provider = FileKeyProvider(args.key_directory, data)
        provider.require_only(KeyID("database", args.key_version))
        cipher = provider.database(args.key_version)
    # Native errors are not subclasses of sqlite3.Error. Keep this import optional.
    from sqlcipher3 import Error

    try:
        return inspect(path, args.metrics, cipher=cipher)
    except Error:
        return False, []


def main() -> int:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--metrics", action="store_true")
    parser.add_argument("--storage-mode", choices=("sqlite", "sqlcipher"))
    parser.add_argument("--key-directory", type=Path)
    parser.add_argument("--key-version", type=int)
    args = parser.parse_args()
    try:
        ready, lines = _probe(args)
    except (ImportError, OSError, RuntimeError, sqlite3.Error, ValueError, TypeError):
        ready, lines = False, []
    if args.metrics:
        print(*lines, f"threaddock_ready {int(ready)}", sep="\n")
    return int(not ready)


if __name__ == "__main__":
    raise SystemExit(main())
