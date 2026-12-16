"""Authenticated streaming attachment adapter. Callers supply trusted BlobRef metadata."""

import os
import re
import struct
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from archive.blobs import (
    BLOCK_BYTES,
    BlobRef,
    LocalBlobStore,
    StoredBlob,
    bounded_chunks,
    ensure_directory,
    new_blob,
    sync_publication,
)
from core.paths import local_path

# 32 random salt bytes, authenticated even for an empty attachment.
TAG = 16
SALT = 32
PREFIX = SALT + TAG


def verify_tmpfs(root: Path) -> None:
    """Check the actual mount, not the name of the temp directory. Never use a disk fallback."""
    if sys.platform != "linux" or not root.is_absolute() or root.resolve(strict=True) != root:
        raise ValueError("Protected archive requires a Linux tmpfs")
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        info = Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines()
        mount = next((line.split()[1] for line in info if line.startswith("mnt_id:")), None)
        with Path("/proc/self/mountinfo").open() as entries:
            if not any(row.split()[0] == mount and row.partition(" - ")[2].startswith("tmpfs ") for row in entries):
                raise ValueError("Protected archive requires tmpfs")
    finally:
        os.close(fd)


@dataclass(frozen=True)
class EncryptedBlobs:
    root: Path
    key_version: int
    key: bytes = field(repr=False)
    scratch: Path = Path("/tmp")

    def __post_init__(self) -> None:
        if not isinstance(self.key, bytes) or len(self.key) != 32 or not 0 < self.key_version < 2**32:
            raise ValueError("Invalid attachment key")

    def _cipher(self, ref: BlobRef, salt: bytes) -> tuple[AESGCM, bytes]:
        # The v1 domain separator is part of the file format. Changing it breaks decryption of existing attachments.
        binding = b"ThreadDock.blob.lab.v1" + struct.pack(
            ">Q16sQQII",
            ref.owner_id,
            bytes.fromhex(ref.identifier),
            ref.revision,
            ref.size,
            self.key_version,
            BLOCK_BYTES,
        )
        # A fresh per-publication key makes deterministic record numbers unique
        # under that key, including when the same object is encrypted again.
        key = HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=binding).derive(self.key)
        return AESGCM(key), binding + salt

    @staticmethod
    def stored_size(size: int) -> int:
        return PREFIX + size + ((size + BLOCK_BYTES - 1) // BLOCK_BYTES) * TAG

    def encrypted_path(self, ref: BlobRef, *, cached: bool = False) -> Path:
        if cached:
            local_path(self.root.parent, self.root.name)
            return local_path(self.root, f"cache/{ref.owner_id}/{ref.identifier}")
        return LocalBlobStore(self.root).path(ref.owner_id, ref.relative)

    def verify_existing(self, db) -> int:
        """Check file sizes and authenticate headers against database records. Reads verify the requested blocks."""
        count = 0
        for owner, identifier, size, relative, parent, status in db.execute(
            """SELECT a.owner_id,a.id,a.size,a.local_path,m.owner_id,a.status FROM archive_media a
               LEFT JOIN archive_messages m ON a.message_id=m.id
               WHERE a.local_path IS NOT NULL OR a.status='ready'"""
        ):
            ref = BlobRef(owner, identifier, size)
            if owner != parent or relative != ref.relative or status == "staged":
                raise ValueError("Invalid attachment binding")
            self.check_file(ref, self.encrypted_path(ref))
            count += 1
        for owner, identifier, size, relative, parent, pinned in db.execute(
            """SELECT a.owner_id,p.media_id,p.size,a.local_path,m.owner_id,p.pinned FROM archive_media_cache p
               LEFT JOIN archive_media a ON a.id=p.media_id LEFT JOIN archive_messages m ON m.id=a.message_id"""
        ):
            if owner is None or parent != owner or relative is not None:
                raise ValueError("Invalid cache binding")
            ref = BlobRef(owner, identifier, size)
            cached = self.encrypted_path(ref, cached=True)
            permanent = self.encrypted_path(ref)
            # A pinned promotion may have renamed its ciphertext just before a restart.
            if permanent.exists() and (not pinned or cached.exists()):
                raise ValueError("Ambiguous cached attachment")
            self.check_file(ref, cached if cached.exists() else permanent)
            count += 1
        return count

    def check_file(self, ref: BlobRef, path: Path) -> None:
        if path not in {self.encrypted_path(ref), self.encrypted_path(ref, cached=True)}:
            raise ValueError("Invalid encrypted attachment path")
        next(self._read(ref, path, 0, 0), None)

    def _partial(self, ref: BlobRef, path: Path) -> None:
        if path.parent not in {
            self.encrypted_path(ref).parent,
            self.encrypted_path(ref, cached=True).parent,
        } or not re.fullmatch(ref.identifier + r"\.[0-9a-f]{32}\.part", path.name):
            raise ValueError("Invalid pending attachment")
        local_path(self.root, path.relative_to(self.root))

    def promote(self, ref: BlobRef, source: Path) -> StoredBlob:
        target = self.encrypted_path(ref)
        if source not in {target, self.encrypted_path(ref, cached=True)}:
            self._partial(ref, source)
        next(self._read(ref, source, 0, 0), None)
        if source != target:
            ensure_directory(target.parent)
            if target.exists():
                raise FileExistsError("Attachment already published")
            source.rename(target)
        sync_publication(source, target)
        return StoredBlob(ref.relative, ref.size)

    def seal_partial(self, ref: BlobRef, source: BinaryIO, target: Path) -> None:
        self._partial(ref, target)
        source.seek(0)
        self._write(ref, iter(lambda: source.read(BLOCK_BYTES), b""), target)

    def write_stream(self, ref: BlobRef, chunks: Iterable[bytes]) -> StoredBlob:
        self._write(ref, chunks, self.encrypted_path(ref))
        return StoredBlob(ref.relative, ref.size)

    def _write(self, ref: BlobRef, chunks: Iterable[bytes], path: Path) -> None:
        salt = os.urandom(SALT)
        cipher, aad = self._cipher(ref, salt)
        with new_blob(path) as stream:
            stream.write(salt + cipher.encrypt(bytes(12), b"", aad))
            for number, block in enumerate(bounded_chunks(chunks, ref.size), start=1):
                stream.write(cipher.encrypt(number.to_bytes(12), block, aad))

    def read_range(self, ref: BlobRef, *, start: int = 0, stop: int | None = None) -> Iterator[bytes]:
        start, stop = ref.bounds(start, stop)
        yield from self._read(ref, self.encrypted_path(ref), start, stop)

    def _read(self, ref: BlobRef, path: Path, start: int, stop: int) -> Iterator[bytes]:
        with path.open("rb") as stream:
            if os.fstat(stream.fileno()).st_size != self.stored_size(ref.size):
                raise ValueError("Invalid ciphertext length")
            salt = stream.read(SALT)
            cipher, aad = self._cipher(ref, salt)
            cipher.decrypt(bytes(12), stream.read(TAG), aad)
            if start == stop:
                return
            first, last = start // BLOCK_BYTES, (stop - 1) // BLOCK_BYTES
            stream.seek(PREFIX + first * (BLOCK_BYTES + TAG))
            for index in range(first, last + 1):
                offset = index * BLOCK_BYTES
                record = stream.read(min(BLOCK_BYTES, ref.size - offset) + TAG)
                clear = cipher.decrypt((index + 1).to_bytes(12), record, aad)
                yield clear[max(0, start - offset) : stop - offset]
