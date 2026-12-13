"""Offline drill on a stopped fixture. No configuration or production entry point."""

import hashlib
import re
import struct
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

import sqlcipher3 as sql
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from archive.blobs import BLOCK_BYTES, BlobRef, LocalBlobStore
from core.paths import local_path
from prototypes.crypto_lab.blobs import EncryptedBlobs, copy_verified, write_verified
from prototypes.crypto_lab.database import copy_stopped, encrypted_connection, verify


@dataclass(frozen=True)
class SnapshotKeys:
    database: bytes = field(repr=False)
    attachments: bytes = field(repr=False)

    def __post_init__(self):
        if self.database == self.attachments or len(self.database) != 32 or len(self.attachments) != 32:
            raise ValueError("Expected distinct 256-bit laboratory keys")


@dataclass(frozen=True)
class Receipt:
    generation: int
    key_version: int
    signature: bytes


def _digest(root: Path, generation: int, version: int) -> bytes:
    """Bind all paths and bytes, including the database. Reject extra files and sidecars."""
    local_path(root.parent, root.name)
    digest = hashlib.sha256(b"ThreadDock.snapshot.lab.v1" + struct.pack(">QI", generation, version))

    def visit(directory: Path):
        for entry in sorted(directory.iterdir()):
            name = entry.relative_to(root).as_posix()
            path = local_path(root, name)
            if path.is_dir() and re.fullmatch(r"blobs(?:/[1-9][0-9]{0,18})?", name):
                visit(path)
            elif path.is_file() and re.fullmatch(r"archive\.db|blobs/[1-9][0-9]{0,18}/[0-9a-f]{32}", name):
                digest.update(name.encode("ascii") + b"\0")
                with path.open("rb") as stream:
                    digest.update(hashlib.file_digest(stream, "sha256").digest())
            else:
                raise ValueError("Unexpected snapshot member")

    visit(root)
    return digest.digest()


def _refs(db: sql.Connection) -> Iterator[BlobRef]:
    for owner, identifier, size, path, parent in db.execute(
        """SELECT a.owner_id,a.id,a.size,a.local_path,m.owner_id FROM archive_media a
           LEFT JOIN archive_messages m ON a.message_id=m.id
           WHERE a.local_path IS NOT NULL OR a.status='ready'"""
    ):
        ref = BlobRef(owner, identifier, size)
        if path != ref.relative or parent != owner:
            raise ValueError("Invalid archive attachment binding")
        yield ref


def _promote(db: sql.Connection, source: LocalBlobStore, target: EncryptedBlobs) -> set[str]:
    """Handle a pending rename on the stopped volume. Only change the encrypted copy."""
    promoted = set()
    rows = db.execute(
        """SELECT a.owner_id,a.id,p.size,a.local_path FROM archive_media_cache p
           LEFT JOIN archive_media a ON a.id=p.media_id WHERE p.pinned=1"""
    ).fetchall()
    for owner, identifier, size, path in rows:
        ref = BlobRef(owner, identifier, size)
        stored = source.path(owner, ref.relative)
        cached = local_path(source.root, f"cache/{owner}/{identifier}")
        if path is not None or stored.exists() == cached.exists():
            raise ValueError("Ambiguous pending attachment")
        with (cached if cached.exists() else stored).open("rb") as stream:
            write_verified(ref, iter(lambda: stream.read(BLOCK_BYTES), b""), target)
        with db:
            db.execute(
                "UPDATE archive_media SET local_path=?,size=?,status='ready' WHERE id=?",
                (ref.relative, size, identifier),
            )
            db.execute("DELETE FROM archive_media_cache WHERE media_id=?", (identifier,))
        promoted.add(identifier)
    with db:
        db.execute("DELETE FROM archive_media_cache WHERE pinned=0")
        if db.execute("SELECT 1 FROM archive_media_cache").fetchone():
            raise ValueError("Invalid archive cache state")
    return promoted


def seal_fixture(
    source_db: Path,
    source: LocalBlobStore,
    dest: Path,
    *,
    generation: int,
    key_version: int,
    keys: SnapshotKeys,
    signer: Ed25519PrivateKey,
) -> Receipt:
    """Only a successful return creates a usable receipt. Quarantine incomplete output."""
    if not 0 < generation < 2**63:
        raise ValueError("Invalid generation")
    dest.mkdir(mode=0o700)
    target = EncryptedBlobs(dest, key_version, keys.attachments)
    database = dest / "archive.db"
    copy_stopped(source_db, database, keys.database)
    with encrypted_connection(database, keys.database) as db:
        promoted = _promote(db, source, target)
        for ref in _refs(db):
            if ref.identifier not in promoted:
                copy_verified(ref, source, target)
        verify(db)
    return Receipt(generation, key_version, signer.sign(_digest(dest, generation, key_version)))


def check_restored(
    root: Path,
    receipt: Receipt,
    *,
    expected_generation: int,
    keyring: Mapping[int, SnapshotKeys],
    trusted: Ed25519PublicKey,
) -> int:
    """Verify a private, quiescent restore directory before touching its SQL schema."""
    if receipt.generation != expected_generation or receipt.key_version not in keyring:
        raise ValueError("Stale snapshot or unavailable key")
    trusted.verify(receipt.signature, _digest(root, expected_generation, receipt.key_version))
    keys = keyring[receipt.key_version]
    store = EncryptedBlobs(root, receipt.key_version, keys.attachments)
    count = 0
    with encrypted_connection(root / "archive.db", keys.database) as db:
        verify(db)
        if db.execute("SELECT 1 FROM archive_media_cache").fetchone():
            raise ValueError("Incomplete promotion")
        for ref in _refs(db):
            if sum(map(len, store.read_range(ref))) != ref.size:
                raise ValueError("Incomplete restore")
            count += 1
    return count
