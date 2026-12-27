"""Private, authenticated ciphertext staging; recover only owned scratch trees."""

import hmac
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from archive.blobs import sync_directory
from archive.private_vault_enrollment import VaultAccessDenied

PREFIX = ".td-vault-import-"
AUTHOR_ERASURE = "privacy_history_erasure_pending/"
_NAME = re.compile(re.escape(PREFIX) + r"([a-f0-9]{32})-([a-f0-9]{32})-([a-f0-9]{64})")
_PART = re.compile(r"stage-[a-f0-9]{32}\.part")
_DATABASE = {"pending.sqlite3", "pending.sqlite3-journal", "pending.sqlite3-wal", "pending.sqlite3-shm"}
MAX_OBJECTS = 100_000
_MAX_STAGES = 4


def _tag(key, lineage, vault, ticket):
    return hmac.digest(key, f"ThreadDock/history-stage/v1/{lineage}/{vault}/{ticket}".encode("ascii"), "sha256").hex()


def _owned_name(path, key, lineage):
    match = _NAME.fullmatch(path.name)
    if not match:
        raise VaultAccessDenied("Unexpected history staging directory")
    vault, ticket, tag = match.groups()
    if not hmac.compare_digest(_tag(key, lineage, vault, ticket), tag):
        raise VaultAccessDenied("Unrecognized history staging ownership")
    return vault


def _directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or path.resolve() != path or path.is_junction():
        raise VaultAccessDenied("Invalid history staging directory")
    if os.name == "posix" and (stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.geteuid()):
        raise VaultAccessDenied("History staging directory is not private")


def _regular(path, *, allow_links=False):
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or (not allow_links and info.st_nlink != 1)
        or (os.name == "posix" and info.st_uid != os.geteuid())
    ):
        raise VaultAccessDenied("Unexpected history staging object")


def _owned_inventory(path, key, lineage):
    vault = _owned_name(path, key, lineage)
    _directory(path)
    files = []
    objects = None
    for entry in path.iterdir():
        if entry.name in _DATABASE:
            _regular(entry)
            files.append(entry)
        elif entry.name == "objects":
            _directory(entry)
            objects = entry
        else:
            raise VaultAccessDenied("Unexpected history staging entry")
    ciphertext = []
    if objects is not None:
        canonical = re.compile(re.escape(vault) + r"-[a-f0-9]{32}\.age")
        linked = {}
        for entry in objects.iterdir():
            staged = bool(canonical.fullmatch(entry.name))
            if not staged and not _PART.fullmatch(entry.name):
                raise VaultAccessDenied("Unexpected history staging entry")
            _regular(entry, allow_links=True)
            info = entry.lstat()
            if info.st_nlink != 1:
                if info.st_nlink != 2:
                    raise VaultAccessDenied("Unexpected history staging links")
                linked.setdefault((info.st_dev, info.st_ino), []).append((entry, staged))
            ciphertext.append(entry)
            if len(ciphertext) > MAX_OBJECTS + 1:
                raise VaultAccessDenied("History staging exceeds the recovery budget")
        for (device, inode), entries in linked.items():
            # A crash can occur either inside CiphertextFiles.install (part and
            # canonical names share one inode) or during destination publication.
            if len(entries) == 2 and sum(staged for _, staged in entries) == 1:
                continue
            if len(entries) != 1 or not entries[0][1]:
                raise VaultAccessDenied("Unexpected history staging links")
            live = path.parent / "private-vault" / "archive" / "objects" / entries[0][0].name
            _directory(live.parent)
            info = live.lstat()
            if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino, info.st_nlink) != (device, inode, 2):
                raise VaultAccessDenied("Unexpected history staging links")
    return path, files, objects, ciphertext


def _remove(inventory):
    path, files, objects, ciphertext = inventory
    if objects is not None:
        for entry in ciphertext:
            entry.unlink()
        sync_directory(objects)
        objects.rmdir()
    for entry in files:
        entry.unlink()
    sync_directory(path)
    path.rmdir()
    sync_directory(path.parent)


def _paths(root):
    paths = []
    for path in root.iterdir():
        if path.name.startswith(PREFIX):
            paths.append(path)
            if len(paths) > _MAX_STAGES:
                raise VaultAccessDenied("Too many history staging directories")
    return paths


def require_no_stages(root):
    if _paths(root):
        raise VaultAccessDenied("Wait for history transfer cleanup")


def reconcile_stages(root, key, lineage):
    """Only under the stopped Core instance lock, before any erasure or backup."""
    inventories = [_owned_inventory(path, key, lineage) for path in _paths(root)]
    for inventory in inventories:
        _remove(inventory)


@contextmanager
def import_stage(root: Path, key: bytes, lineage: str, vault: str):
    require_no_stages(root)
    ticket = uuid4().hex
    path = root / (PREFIX + vault + "-" + ticket + "-" + _tag(key, lineage, vault, ticket))
    path.mkdir(mode=0o700)
    try:
        # The authenticated name itself is the durable stage ownership receipt:
        # no crash window between directory creation and a separate marker.
        _owned_name(path, key, lineage)
        sync_directory(root)
        yield path
    finally:
        _remove(_owned_inventory(path, key, lineage))


def author_erasure_pending(db):
    return db.execute("SELECT 1 FROM state WHERE key GLOB ? LIMIT 1", (AUTHOR_ERASURE + "*",)).fetchone() is not None


def stage_author_plan(runtime, sender):
    """Persist the exact pre-erasure checkpoint and legacy file disposition."""
    from dataclasses import asdict

    db = runtime.service.repository.db
    expected = runtime.head()
    with runtime.witness.fence(expected=expected) as head:
        head.require_marker(runtime.db)
    owners = [
        row[0]
        for row in db.execute(
            "SELECT DISTINCT owner_id FROM archive_messages WHERE sender_id=? ORDER BY owner_id LIMIT 513", (sender,)
        )
    ]
    media = [
        list(row)
        for row in db.execute(
            """SELECT a.owner_id,a.id FROM archive_media a JOIN archive_messages m
               ON m.id=a.message_id AND m.owner_id=a.owner_id
               WHERE m.sender_id=? ORDER BY a.owner_id,a.id LIMIT 20001""",
            (sender,),
        )
    ]
    if len(owners) > 512 or len(media) > 20_000:
        raise VaultAccessDenied("Author erasure scope exceeds the recovery budget")
    return {"predecessor": asdict(expected), "owners": owners, "media": media}


def verified_author_plan(value):
    from archive.blobs import BlobRef
    from prototypes.private_vault.backup import ErasureCheckpoint

    if not isinstance(value, dict) or set(value) != {"predecessor", "owners", "media"}:
        raise VaultAccessDenied("Invalid pending author erasure")
    owners, media = value["owners"], value["media"]
    if (
        not isinstance(owners, list)
        or len(owners) > 512
        or any(type(owner) is not int or not 0 < owner < 2**52 for owner in owners)
        or owners != sorted(set(owners))
        or not isinstance(media, list)
        or len(media) > 20_000
    ):
        raise VaultAccessDenied("Invalid pending author erasure")
    for item in media:
        if not isinstance(item, list) or len(item) != 2 or item[0] not in owners:
            raise VaultAccessDenied("Invalid pending author erasure")
        BlobRef(item[0], item[1], 0)
    return ErasureCheckpoint(**value["predecessor"])


def verify_author_cleanup(service, plan):
    verified_author_plan(plan)
    directories = set()
    for owner, identifier in plan["media"]:
        for folder in (service.blobs / str(owner), service.prefetch_cache / str(owner)):
            if os.path.lexists(folder / identifier):
                raise VaultAccessDenied("Legacy author erasure is incomplete")
            if folder.exists():
                if folder.resolve() != folder:
                    raise VaultAccessDenied("Unexpected legacy author directory")
                directories.add(folder)
    for folder in directories:
        sync_directory(folder)
