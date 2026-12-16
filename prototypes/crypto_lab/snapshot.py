"""Offline drill on a stopped fixture. No configuration or production entry point."""

import hashlib
import re
import struct
from collections.abc import Iterator, Mapping
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

import sqlcipher3 as sql
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from archive.blobs import BLOCK_BYTES, BlobRef, LocalBlobStore
from core.paths import local_path
from prototypes.crypto_lab.blobs import EncryptedBlobs, copy_verified, write_verified
from prototypes.crypto_lab.database import copy_stopped, encrypted_connection, verify
from storage.cipher import SqlCipher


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


def _digest(root: Path, generation: int, version: int) -> tuple[bytes, int]:
    """Bind all paths and bytes, including the database. Reject extra files and sidecars."""
    local_path(root.parent, root.name)
    digest = hashlib.sha256(b"ThreadDock.snapshot.lab.v1" + struct.pack(">QI", generation, version))
    attachments = 0

    def visit(directory: Path):
        nonlocal attachments
        for entry in sorted(directory.iterdir()):
            name = entry.relative_to(root).as_posix()
            path = local_path(root, name)
            if path.is_dir() and re.fullmatch(r"blobs(?:/[1-9][0-9]{0,18})?", name):
                visit(path)
            elif path.is_file() and re.fullmatch(r"archive\.db|blobs/[1-9][0-9]{0,18}/[0-9a-f]{32}", name):
                if name != "archive.db":
                    attachments += 1
                digest.update(name.encode("ascii") + b"\0")
                with path.open("rb") as stream:
                    digest.update(hashlib.file_digest(stream, "sha256").digest())
            else:
                raise ValueError("Unexpected snapshot member")

    visit(root)
    return digest.digest(), attachments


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
    digest, _ = _digest(dest, generation, key_version)
    return Receipt(generation, key_version, signer.sign(digest))


def _authenticate(
    root: Path,
    receipt: Receipt,
    *,
    expected_generation: int,
    keyring: Mapping[int, SnapshotKeys],
    trusted: Ed25519PublicKey,
) -> tuple[SnapshotKeys, int]:
    """Verify a private, quiescent restore directory before touching its SQL schema."""
    if (
        not 0 < expected_generation < 2**63
        or receipt.generation != expected_generation
        or receipt.key_version not in keyring
    ):
        raise ValueError("Stale snapshot or unavailable key")
    digest, attachments = _digest(root, expected_generation, receipt.key_version)
    trusted.verify(receipt.signature, digest)
    return keyring[receipt.key_version], attachments


def check_restored(
    root: Path,
    receipt: Receipt,
    *,
    expected_generation: int,
    keyring: Mapping[int, SnapshotKeys],
    trusted: Ed25519PublicKey,
) -> int:
    keys, attachments = _authenticate(
        root, receipt, expected_generation=expected_generation, keyring=keyring, trusted=trusted
    )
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
    if count != attachments:
        raise ValueError("Unbound attachment")
    return count


def rotate_fixture(
    root: Path,
    receipt: Receipt,
    dest: Path,
    *,
    expected_generation: int,
    keyring: Mapping[int, SnapshotKeys],
    trusted: Ed25519PublicKey,
    key_version: int,
    keys: SnapshotKeys,
    signer: Ed25519PrivateKey,
) -> Receipt:
    """Rotate a stopped signed fixture into a fresh directory. Never sign partial output."""
    previous, attachments = _authenticate(
        root, receipt, expected_generation=expected_generation, keyring=keyring, trusted=trusted
    )
    generation = expected_generation + 1
    if generation >= 2**63 or not max(keyring) < key_version < 2**32:
        raise ValueError("Expected a new generation and key version")
    used = {value for pair in keyring.values() for value in (pair.database, pair.attachments)}
    if keys.database in used or keys.attachments in used:
        raise ValueError("Expected independent replacement keys")
    if dest.resolve().is_relative_to(root.resolve()):
        raise ValueError("Destination inside source snapshot")
    if signer.public_key().public_bytes_raw() != trusted.public_bytes_raw():
        raise ValueError("Replacement snapshot signer is not the trusted signer")

    source = EncryptedBlobs(root, receipt.key_version, previous.attachments)
    target = EncryptedBlobs(dest, key_version, keys.attachments)
    dest.mkdir(mode=0o700)
    database = dest / "archive.db"
    # copy_stopped attaches the original read-only, checks counts and verifies the new DB.
    copy_stopped(root / "archive.db", database, keys.database, previous=previous.database)
    with closing(SqlCipher(keys.database).open_existing(database)) as db:
        if db.execute("SELECT 1 FROM archive_media_cache").fetchone():
            raise ValueError("Incomplete promotion")
        for ref in _refs(db):
            copy_verified(ref, source, target)
    # Each output path came from a distinct bound source. Never drop a signed orphan.
    digest, copied = _digest(dest, generation, key_version)
    if copied != attachments:
        raise ValueError("Unbound attachment")
    signature = signer.sign(digest)
    trusted.verify(signature, digest)
    return Receipt(generation, key_version, signature)
