"""Owner-scoped erasure for the downloader, independent of archive internals."""

import hashlib
import re
import shutil
from pathlib import Path

from core.models import CacheScope
from core.paths import local_path

# A user can also be the peer of someone else's Business connection. Never
# infer ownership of that route from a chat ID, or even from the sender.
JOBS = """((business_id='' AND requester_id=:id)
    OR business_id IN (SELECT id FROM connections WHERE owner_id=:id))"""

_PREFIX = "media-owner/"
_GENERATION = re.compile(r"([0-9a-f]{64})(?:-[0-9a-f]{16})?")


def _tag(key: str, owner: int) -> str:
    # Each tag is specific to one scoped key, not a stable account identifier.
    return hashlib.sha256(f"media-owner-v1:{key}:{owner}".encode()).hexdigest()


def track_cache(db, scope: CacheScope | None, key: str) -> None:
    """Bind the cache lifetime to an owner even if the request has been pruned."""
    if not scope or scope.kind not in {"user", "business"}:
        return
    owner = scope.subject
    if scope.kind == "business":
        row = db.execute("SELECT owner_id FROM connections WHERE id=?", (scope.business_id,)).fetchone()
        if not row:
            return
        owner = row[0]
    db.execute("INSERT OR REPLACE INTO state VALUES(?,?)", (_PREFIX + key, _tag(key, owner)))


def prune_tags(db) -> None:
    db.execute(
        """DELETE FROM state WHERE key GLOB 'media-owner/*'
        AND substr(key,?) NOT IN (
            SELECT key FROM cache UNION SELECT key FROM telegram_cache
            UNION SELECT alias_key FROM cache_aliases UNION SELECT cache_key FROM cache_aliases
        )""",
        (len(_PREFIX) + 1,),
    )


def _owner_keys(db, owner: int) -> set[str]:
    keys = set()
    for name, tag in db.execute("SELECT key,value FROM state WHERE key GLOB 'media-owner/*'"):
        key = name[len(_PREFIX) :]
        if tag == _tag(key, owner):
            keys.add(key)
    # Older regular downloads can be identified while their receipts survive.
    # Group caches belong to the entire group and must stay intact.
    for chat, requester, business, base in db.execute(
        f"SELECT chat_id,requester_id,business_id,cache_key FROM jobs WHERE {JOBS} AND chat_id>0", {"id": owner}
    ):
        scope = CacheScope.route(chat, requester, business)
        for legacy in (False, True):
            key = scope.stored_key(base, legacy=legacy)
            keys.add(key)
            alias = db.execute("SELECT cache_key FROM cache_aliases WHERE alias_key=?", (key,)).fetchone()
            if alias:
                target = alias[0]
                row = db.execute("SELECT value FROM state WHERE key=?", (_PREFIX + target,)).fetchone()
                if not row or row[0] == _tag(target, owner):
                    keys.add(target)
    return keys


def erase_downloads(db, owner: int, data_root: Path) -> None:
    """Run after blocking active work, before the enclosing erasure commits."""
    keys = _owner_keys(db, owner)
    cache = local_path(data_root, "cache")
    if keys and cache.is_dir():
        # Never follow paths from manifests. Remove only generated names,
        # including superseded generations awaiting cache maintenance.
        for entry in cache.iterdir():
            match = _GENERATION.fullmatch(entry.name)
            if match and match[1] in keys:
                shutil.rmtree(local_path(cache, entry.name))
    for key in keys:
        for table, field in (
            ("cache", "key"),
            ("telegram_cache", "key"),
            ("telegram_files", "cache_key"),
            ("cache_aliases", "alias_key"),
            ("cache_aliases", "cache_key"),
        ):
            db.execute(f"DELETE FROM {table} WHERE {field}=?", (key,))
        db.execute("DELETE FROM state WHERE key=?", (_PREFIX + key,))
    args = {"id": owner}
    db.execute(f"DELETE FROM deliveries WHERE job_id IN (SELECT id FROM jobs WHERE {JOBS})", args)
    db.execute(f"DELETE FROM jobs WHERE {JOBS}", args)
    for table in ("inline_tickets", "reply_jobs"):
        db.execute(f"DELETE FROM {table} WHERE requester_id=?", (owner,))
    db.execute("DELETE FROM download_preferences WHERE scope='user' AND subject=?", (owner,))
    db.execute("DELETE FROM sender_allowlist WHERE user_id=?", (owner,))
    db.execute(
        "DELETE FROM business_chats WHERE connection_id IN (SELECT id FROM connections WHERE owner_id=?)", (owner,)
    )
    db.execute("DELETE FROM connections WHERE owner_id=?", (owner,))
    # Preserve the other mirror's arbitration state (including accepted sends).
    db.execute(
        """DELETE FROM business_requests WHERE event_id IN
        (SELECT event_id FROM business_event_routes WHERE owner_id=:id
         EXCEPT SELECT event_id FROM business_event_routes WHERE owner_id!=:id)""",
        args,
    )
    db.execute(
        """DELETE FROM business_events WHERE id IN
        (SELECT event_id FROM business_event_routes WHERE owner_id=:id
         EXCEPT SELECT event_id FROM business_event_routes WHERE owner_id!=:id)""",
        args,
    )
    db.execute("DELETE FROM business_event_routes WHERE owner_id=?", (owner,))
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chat_tool_sounds'").fetchone():
        db.execute("DELETE FROM chat_tool_sounds WHERE owner_id=?", (owner,))
