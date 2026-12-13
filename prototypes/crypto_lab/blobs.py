"""Offline migration and rotation verification for synthetic fixtures only."""

import hashlib
from collections.abc import Iterable, Iterator

from archive.blobs import BlobRef, StreamingBlobStore
from archive.encrypted_blobs import PREFIX as PREFIX
from archive.encrypted_blobs import TAG as TAG
from archive.encrypted_blobs import EncryptedBlobs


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
