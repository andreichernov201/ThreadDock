"""Durable private-by-default routing policy, initialized before Telegram polling."""

import hashlib
import json
from contextlib import closing

COHORT = "private-vault-legacy-cohort-v1"
ROUTING_STARTED = "private-vault-routing-initialized-v1"
VAULT_STARTED = "private-vault-started-v1"
AUTHOR_RECONCILIATION = "private-vault-author-reconciliation-v1"


def _get(db, key):
    with closing(db.execute("SELECT value FROM state WHERE key=?", (key,))) as cursor:
        row = cursor.fetchone()
    return row[0] if row is not None else None


def legacy_cohort(db) -> frozenset[int] | None:
    raw = _get(db, COHORT)
    if raw is None:
        return None
    try:
        owners = json.loads(raw)
        if (
            not isinstance(owners, list)
            or not all(type(owner) is int and 0 < owner < 2**52 for owner in owners)
            or owners != sorted(set(owners))
        ):
            raise ValueError
        return frozenset(owners)
    except (TypeError, ValueError, RecursionError):
        raise RuntimeError("Private archive routing policy is invalid") from None


def _cohort_digest(cohort: frozenset[int]) -> str:
    raw = json.dumps(sorted(cohort), separators=(",", ":")).encode("ascii")
    return hashlib.sha256(b"ThreadDock private routing cohort v1\0" + raw).hexdigest()


def routing_policy_current(db, cohort: frozenset[int]) -> bool:
    try:
        return legacy_cohort(db) == cohort and _get(db, ROUTING_STARTED) == _cohort_digest(cohort)
    except RuntimeError:
        return False


def initialize(db) -> frozenset[int]:
    """Freeze existing archives, never reclassify newly authenticated owners on restart."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        existing = legacy_cohort(db)
        marker = _get(db, ROUTING_STARTED)
        if existing is not None and marker == _cohort_digest(existing):
            return existing
        if existing is not None or marker is not None or vault_started(db):
            raise RuntimeError("Private archive routing policy is missing or invalid")
        # Keep enabled/paused owners and any retained legacy history; opening the app alone is not consent.
        rows = db.execute("""SELECT owner_id FROM archive_owners o
            WHERE enabled=1 OR paused=1
              OR EXISTS(SELECT 1 FROM archive_chats c WHERE c.owner_id=o.owner_id)
              OR EXISTS(SELECT 1 FROM archive_messages m WHERE m.owner_id=o.owner_id)
              OR EXISTS(SELECT 1 FROM archive_events e WHERE e.owner_id=o.owner_id)
              OR EXISTS(SELECT 1 FROM archive_stat_messages s WHERE s.owner_id=o.owner_id)
            ORDER BY owner_id""").fetchall()
        selected = frozenset(row[0] for row in rows)
        db.execute("INSERT INTO state(key,value) VALUES (?,?)", (COHORT, json.dumps(sorted(selected))))
        db.execute("INSERT INTO state(key,value) VALUES (?,?)", (ROUTING_STARTED, _cohort_digest(selected)))
        return selected


def permits_legacy(db, owner_id: int) -> bool:
    cohort = legacy_cohort(db)
    marker = _get(db, ROUTING_STARTED)
    if cohort is None:
        return marker is None and not vault_started(db)  # Before this feature only.
    return marker == _cohort_digest(cohort) and owner_id in cohort


def vault_started(db) -> bool:
    return _get(db, VAULT_STARTED) is not None


def author_erasure_pending(db) -> bool:
    return _get(db, AUTHOR_RECONCILIATION) is not None


def default_ingress(db):
    from archive.intake import ArchiveIngressRouting, ArchiveWriteMode

    cohort = initialize(db)

    def mode_for(owner_id):
        # A missing/changed durable policy is not permission to reclassify any owner.
        if not routing_policy_current(db, cohort):
            return None
        return ArchiveWriteMode.LEGACY if owner_id in cohort else ArchiveWriteMode.VAULT

    # No prepared paired profile means no writer. New owners cannot enter legacy storage.
    return ArchiveIngressRouting(mode_for, private_by_default=True)
