"""Synthetic prototype only. No application registration, paths or configured secrets."""

import hashlib
import os
import struct
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from archive.blobs import BLOCK_BYTES, BlobRef, LocalBlobStore, StoredBlob, StreamingBlobStore, bounded_chunks, new_blob

# 32 random salt bytes, authenticated even for an empty attachment.
TAG = 16
SALT = 32
PREFIX = SALT + TAG


@dataclass(frozen=True)
class EncryptedBlobs:
    root: Path
    key_version: int
    key: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if len(self.key) != 32 or not 0 < self.key_version < 2**32:
            raise ValueError("Invalid laboratory key")

    def _cipher(self, ref: BlobRef, salt: bytes) -> tuple[AESGCM, bytes]:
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

    def write_stream(self, ref: BlobRef, chunks: Iterable[bytes]) -> StoredBlob:
        path = LocalBlobStore(self.root).path(ref.owner_id, ref.relative)
        salt = os.urandom(SALT)
        cipher, aad = self._cipher(ref, salt)
        with new_blob(path) as stream:
            stream.write(salt + cipher.encrypt(bytes(12), b"", aad))
            for number, block in enumerate(bounded_chunks(chunks, ref.size), start=1):
                stream.write(cipher.encrypt(number.to_bytes(12), block, aad))
        return StoredBlob(ref.relative, ref.size)

    def read_range(self, ref: BlobRef, *, start: int = 0, stop: int | None = None) -> Iterator[bytes]:
        start, stop = ref.bounds(start, stop)
        path = LocalBlobStore(self.root).path(ref.owner_id, ref.relative)
        with path.open("rb") as stream:
            blocks = (ref.size + BLOCK_BYTES - 1) // BLOCK_BYTES
            if os.fstat(stream.fileno()).st_size != PREFIX + ref.size + blocks * TAG:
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


def copy_verified(ref: BlobRef, source: StreamingBlobStore, target: EncryptedBlobs) -> None:
    write_verified(ref, source.read_range(ref), target)


def write_verified(ref: BlobRef, source: Iterable[bytes], target: EncryptedBlobs) -> None:
    """Compare plaintext hashes across migration/rotation, keeping originals untouched."""
    original = hashlib.sha256()

    def chunks() -> Iterator[bytes]:
        for block in source:
            original.update(block)
            yield block

    target.write_stream(ref, chunks())
    decrypted = hashlib.sha256()
    for block in target.read_range(ref):
        decrypted.update(block)
    if original.digest() != decrypted.digest():
        raise ValueError("Attachment verification failed")
