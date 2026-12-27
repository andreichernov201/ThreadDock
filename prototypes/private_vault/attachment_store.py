"""Ciphertext-only staging and immutable publication for the offline private vault."""

import hashlib
import os
import re
import stat
from collections.abc import AsyncGenerator, Iterable, Iterator
from contextlib import aclosing, asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from archive.blobs import sync_directory
from archive.private_vault import OPAQUE_ID, RecordRef, VaultRecipient, positive_integer
from archive.private_vault_media import (
    CHUNK_BYTES,
    Attachment,
    AttachmentSealer,
    CiphertextFile,
    attachment_header,
    attachment_plaintext,
)
from core.paths import local_path

OBJECT_NAME = re.compile(r"[0-9a-f]{32}-[0-9a-f]{32}\.age")
PART_NAME = re.compile(r"stage-[0-9a-f]{32}\.part")


def _object_name(vault_id: str, record_id: str) -> str:
    name = f"{vault_id}-{record_id}.age"
    if not OBJECT_NAME.fullmatch(name):
        raise ValueError("Invalid private attachment object")
    return name


def _sealing_limit(size: int) -> int:
    # Age framing and block allowance, not a second copy of the object.
    return size + 16 * 1024 + 64 * (size // CHUNK_BYTES + 1)


def attachment_stage_limit(
    recipient: VaultRecipient, ref: RecordRef, media: Attachment, *, now: int, max_bytes: int
) -> int:
    header = attachment_header(recipient, ref, media, max_bytes=max_bytes, now=now)
    return _sealing_limit(media.size + len(header))


@dataclass(frozen=True, slots=True, repr=False)
class ExpiredHiddenObject:
    vault_id: str
    record_id: str
    size: int

    def __post_init__(self) -> None:
        _object_name(self.vault_id, self.record_id)
        if not positive_integer(self.size):
            raise ValueError("Invalid hidden attachment size")

    @property
    def object_name(self) -> str:
        return _object_name(self.vault_id, self.record_id)


@dataclass(frozen=True, slots=True)
class StoredAttachment:
    ref: RecordRef
    parent_id: str
    receipt: CiphertextFile

    @property
    def object_name(self) -> str:
        return _object_name(self.ref.vault_id, self.ref.record_id)


@dataclass(frozen=True, slots=True, repr=False)
class StagedAttachment:
    attachment: StoredAttachment
    path: Path


def _file_stamp(info: os.stat_result) -> tuple:
    return info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _path_stamp(path: Path) -> tuple:
    info = path.lstat()
    if os.name != "nt":
        return _file_stamp(info)
    # Windows path and handle metadata can differ. Compare both handles
    # using fstat, and independently reject redirects or path changes.
    if not stat.S_ISREG(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("Invalid private attachment path")
    with path.open("rb") as current:
        stamp = _file_stamp(os.fstat(current.fileno()))
        if _file_stamp(path.lstat()) != _file_stamp(info):
            raise ValueError("Private attachment changed while open")
        return stamp


class PinnedCiphertextFile:
    def __init__(self, path: Path, stream: BinaryIO, size: int):
        self._path, self._stream = path, stream
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            raise ValueError("Private attachment ciphertext length changed")
        self._stamp = _file_stamp(info)
        self._check()

    def _check(self) -> None:
        if _file_stamp(os.fstat(self._stream.fileno())) != self._stamp or _path_stamp(self._path) != self._stamp:
            raise ValueError("Private attachment changed while open")

    def read(self, size: int) -> bytes:
        if not 0 < size <= CHUNK_BYTES:
            raise ValueError("Invalid ciphertext block size")
        self._check()
        chunk = self._stream.read(size)
        self._check()
        return chunk

    def rewind(self) -> None:
        self._check()
        self._stream.seek(0)


class CiphertextFiles:
    def __init__(self, root: Path):
        if not root.is_absolute() or root.resolve() != root:
            raise ValueError("Invalid private attachment root")
        try:
            root.mkdir(mode=0o700)
        except FileExistsError:
            if not root.is_dir():
                raise ValueError("Invalid private attachment root") from None
        else:
            sync_directory(root.parent)
        if os.name == "posix" and stat.S_IMODE(root.stat().st_mode) != 0o700:
            raise ValueError("Private attachment root must be private")
        self.root = root

    @asynccontextmanager
    async def stage(
        self,
        recipient: VaultRecipient,
        ref: RecordRef,
        media: Attachment,
        source: AsyncGenerator[bytes, None],
        sealer: AttachmentSealer,
        *,
        now: int,
        max_bytes: int,
        timeout: float,
    ) -> AsyncGenerator[StagedAttachment, None]:
        temporary = self.root / f"stage-{uuid4().hex}.part"
        created = False
        try:
            async with aclosing(source):
                header = attachment_header(recipient, ref, media, max_bytes=max_bytes, now=now)
                size = media.size + len(header)
                limit = _sealing_limit(size)
                fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                created = True
                with os.fdopen(fd, "wb") as stream:
                    async with aclosing(attachment_plaintext(header, source, media.size)) as plaintext:
                        receipt = await sealer.seal_stream(
                            recipient.public_key, plaintext, stream, output_limit=limit, timeout=timeout
                        )
                    stream.flush()
                    os.fsync(stream.fileno())
                if receipt.size > limit or temporary.stat().st_size != receipt.size:
                    raise ValueError("Invalid staged private attachment length")
            yield StagedAttachment(StoredAttachment(ref, media.parent_id, receipt), temporary)
        finally:
            if created:
                temporary.unlink(missing_ok=True)

    def path(self, attachment: StoredAttachment) -> Path:
        return local_path(self.root, attachment.object_name, allow_hardlink=True)

    def install(self, staged: StagedAttachment, *, required_prefix: bytes | None = None) -> None:
        """Link an already-fsynced file without overwriting an existing object."""
        if staged.path.parent != self.root or not PART_NAME.fullmatch(staged.path.name):
            raise ValueError("Invalid staged private attachment path")
        temporary = local_path(self.root, staged.path.name)
        if temporary.stat().st_size != staged.attachment.receipt.size:
            raise ValueError("Invalid staged private attachment length")
        if required_prefix is not None:
            with temporary.open("rb") as stream:
                if stream.read(len(required_prefix)) != required_prefix or not stream.read(1):
                    raise ValueError("Invalid staged private attachment format")
        os.link(temporary, self.path(staged.attachment), follow_symlinks=False)
        sync_directory(self.root)

    @contextmanager
    def pinned(self, attachment: StoredAttachment) -> Iterator[PinnedCiphertextFile]:
        path = self.path(attachment)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            yield PinnedCiphertextFile(path, stream, attachment.receipt.size)

    def verified_path_length(self, attachment: StoredAttachment) -> Path:
        path = self.path(attachment)
        if path.stat().st_size != attachment.receipt.size:
            raise ValueError("Private attachment ciphertext length changed")
        return path

    def ciphertext(self, attachment: StoredAttachment) -> Iterator[bytes]:
        path = self.verified_path_length(attachment)
        with path.open("rb") as stream:
            yield from iter(lambda: stream.read(CHUNK_BYTES), b"")

    def verify(self, attachment: StoredAttachment) -> None:
        digest = hashlib.sha256()
        for block in self.ciphertext(attachment):
            digest.update(block)
        if digest.hexdigest() != attachment.receipt.sha256:
            raise ValueError("Private attachment ciphertext digest changed")

    def remove_expired_hidden(self, objects: tuple[ExpiredHiddenObject, ...]) -> int:
        """Remove only named, unindexed objects from a durable expiry batch."""
        removed = 0
        for item in objects:
            path = local_path(self.root, item.object_name)
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != item.size:
                raise ValueError("Expired private attachment differs from its receipt")
            path.unlink()
            removed += 1
        if objects:
            # Retry a directory sync even if a previous attempt already unlinked the file.
            sync_directory(self.root)
        return removed

    def selected_stopped(self, vault_id: str, receipts: Iterable[tuple[str, CiphertextFile]], *, unlink: bool) -> None:
        """Verify the exact signed selection; only replay may accept an already missing file."""
        selected = []
        for record_id, receipt in receipts:
            path = local_path(self.root, _object_name(vault_id, record_id))
            flags = (
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
            )
            try:
                fd = os.open(path, flags)
            except FileNotFoundError:
                if unlink:
                    continue
                raise ValueError("Selected private attachment is missing") from None
            with os.fdopen(fd, "rb") as stream:
                file = PinnedCiphertextFile(path, stream, receipt.size)
                digest = hashlib.sha256()
                while block := file.read(CHUNK_BYTES):
                    digest.update(block)
                if digest.hexdigest() != receipt.sha256:
                    raise ValueError("Selected private attachment differs from its erasure receipt")
                selected.append((path, _file_stamp(os.fstat(stream.fileno()))))
        if unlink:
            for path, stamp in selected:
                if _path_stamp(path) != stamp:
                    raise ValueError("Selected private attachment changed before erasure")
                path.unlink()
            sync_directory(self.root)

    def require_no_unowned_stages(self) -> None:
        if any(PART_NAME.fullmatch(path.name) for path in self.root.iterdir()):
            raise ValueError("An unassigned staged attachment must be reconciled before a vault clear")

    def require_no_vault_objects(self, vault_id: str) -> None:
        if any(self._vault_object(path.name, vault_id) for path in self.root.iterdir()):
            raise ValueError("The erased vault still has local ciphertext")

    @staticmethod
    def _vault_object(name: str, vault_id: str) -> bool:
        return bool(name.startswith(vault_id + "-") and OBJECT_NAME.fullmatch(name))

    def reconcile_stopped(self, attachments: Iterable[StoredAttachment], *, vault_id: str | None = None) -> int:
        """Verify indexed files before reaping any orphan; optionally reap just one vault."""
        if vault_id is not None:
            if not isinstance(vault_id, str) or not OPAQUE_ID.fullmatch(vault_id):
                raise ValueError("Invalid vault object scope")
            self.require_no_unowned_stages()
        live = set()
        for attachment in attachments:
            self.verify(attachment)
            live.add(attachment.object_name)
        removed = 0
        for path in self.root.iterdir():
            matches = (
                self._vault_object(path.name, vault_id)
                if vault_id is not None
                else (PART_NAME.fullmatch(path.name) or OBJECT_NAME.fullmatch(path.name))
            )
            if path.name in live or not matches:
                continue
            if not stat.S_ISREG(path.lstat().st_mode):
                raise ValueError("Invalid private attachment orphan")
            path.unlink()
            removed += 1
        if removed:
            sync_directory(self.root)
        return removed
