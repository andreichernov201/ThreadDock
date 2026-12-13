"""Owner-bound storage of permanent attachments. Temporary downloads belong to the service."""

import os
import re
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Protocol, runtime_checkable

from core.paths import local_path


@dataclass(frozen=True)
class StoredBlob:
    relative: str
    size: int


BLOCK_BYTES = 64 * 1024


@dataclass(frozen=True)
class BlobRef:
    """Expected identity and length from an owner-scoped repository lookup."""

    owner_id: int
    identifier: str
    size: int
    revision: int = 1

    def __post_init__(self) -> None:
        if (
            not re.fullmatch(r"[0-9a-f]{32}", self.identifier)
            or not 0 < self.owner_id < 2**63
            or not 0 < self.revision < 2**63
            or not 0 <= self.size < 2**63
        ):
            raise ValueError("Invalid attachment reference")

    @property
    def relative(self) -> str:
        return f"blobs/{self.owner_id}/{self.identifier}"

    def bounds(self, start: int, stop: int | None) -> tuple[int, int]:
        """Half-open interval. Normalize HTTP suffix ranges before calling."""
        stop = self.size if stop is None else stop
        if not 0 <= start <= stop <= self.size:
            raise ValueError("Invalid attachment range")
        return start, stop


class StreamingBlobStore(Protocol):
    def read_range(self, ref: BlobRef, *, start: int = 0, stop: int | None = None) -> Iterator[bytes]: ...
    def write_stream(self, ref: BlobRef, chunks: Iterable[bytes]) -> StoredBlob: ...


@runtime_checkable
class ProtectedBlobStore(StreamingBlobStore, Protocol):
    root: Path
    scratch: Path

    def verify_existing(self, db) -> int: ...
    def encrypted_path(self, ref: BlobRef, *, cached: bool = False) -> Path: ...
    def seal_partial(self, ref: BlobRef, source: BinaryIO, target: Path) -> None: ...
    def check_file(self, ref: BlobRef, path: Path) -> None: ...
    def promote(self, ref: BlobRef, source: Path) -> StoredBlob: ...
    def stored_size(self, size: int) -> int: ...


def sync_directory(path: Path) -> None:
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def ensure_directory(path: Path) -> None:
    """Persist each newly created ancestor, including an owner's first directory."""
    if path.is_dir():
        return
    if path.parent != path:
        ensure_directory(path.parent)
    path.mkdir(exist_ok=True)
    sync_directory(path.parent)


def sync_publication(source: Path, target: Path) -> None:
    """Persist the destination before recording a successful receipt in SQLite."""
    sync_directory(target.parent)
    if source.parent != target.parent:
        sync_directory(source.parent)


@contextmanager
def new_blob(target: Path) -> Iterator[BinaryIO]:
    """Publish a new immutable stream only after its producer has finished."""
    ensure_directory(target.parent)
    temporary = target.with_name(f"{target.name}.{uuid.uuid4().hex}.part")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            yield stream
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    sync_directory(target.parent)


def bounded_chunks(chunks: Iterable[bytes], size: int) -> Iterator[bytes]:
    """Reblock a finite iterator without buffering an entire attachment."""
    pending = bytearray()
    for chunk in chunks:
        if not isinstance(chunk, bytes) or len(chunk) > size:
            raise ValueError("Invalid attachment stream")
        size -= len(chunk)
        view = memoryview(chunk)
        while view:
            count = min(BLOCK_BYTES - len(pending), len(view))
            pending.extend(view[:count])
            view = view[count:]
            if len(pending) == BLOCK_BYTES:
                yield bytes(pending)
                pending.clear()
    if size:
        raise ValueError("Truncated attachment")
    if pending:
        yield bytes(pending)


class ArchiveBlobStore(StreamingBlobStore, Protocol):
    def path(self, owner_id: int, relative: str) -> Path: ...
    def publish(self, owner_id: int, identifier: str, source: Path) -> StoredBlob: ...


@dataclass(frozen=True)
class LocalBlobStore:
    root: Path

    def path(self, owner_id: int, relative: str) -> Path:
        local_path(self.root.parent, self.root.name)
        path = local_path(self.root, relative)
        if path.parent != self.root / "blobs" / str(owner_id):
            raise ValueError("Invalid archive owner directory")
        return path

    def publish(self, owner_id: int, identifier: str, source: Path) -> StoredBlob:
        if not re.fullmatch(r"[0-9a-f]{32}", identifier):
            raise ValueError("Invalid attachment identifier")
        relative = f"blobs/{owner_id}/{identifier}"
        target = self.path(owner_id, relative)
        source = local_path(self.root, source.relative_to(self.root))
        if source.parent not in (target.parent, self.root / "cache" / str(owner_id)) or not source.is_file():
            raise ValueError("Invalid archive source")
        if source != target:
            if source.name != identifier and not re.fullmatch(identifier + r"\.[0-9a-f]{32}\.part", source.name):
                raise ValueError("Unexpected archive attachment")
            ensure_directory(target.parent)
            source.replace(target)
        sync_publication(source, target)
        return StoredBlob(relative, target.stat().st_size)

    def read_range(self, ref: BlobRef, *, start: int = 0, stop: int | None = None) -> Iterator[bytes]:
        if ref.revision != 1:
            raise ValueError("Unknown local revision")
        start, stop = ref.bounds(start, stop)
        path = self.path(ref.owner_id, ref.relative)
        with path.open("rb") as stream:
            if os.fstat(stream.fileno()).st_size != ref.size:
                raise ValueError("Unexpected attachment length")
            stream.seek(start)
            while start < stop:
                block = stream.read(min(BLOCK_BYTES, stop - start))
                if not block:
                    raise ValueError("Truncated attachment")
                start += len(block)
                yield block

    def write_stream(self, ref: BlobRef, chunks: Iterable[bytes]) -> StoredBlob:
        if ref.revision != 1:
            raise ValueError("Unknown local revision")
        with new_blob(self.path(ref.owner_id, ref.relative)) as stream:
            for block in bounded_chunks(chunks, ref.size):
                stream.write(block)
        return StoredBlob(ref.relative, ref.size)
