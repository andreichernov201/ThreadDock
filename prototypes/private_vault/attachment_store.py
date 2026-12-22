"""Ciphertext-only staging and immutable publication for the offline private vault."""

import hashlib
import os
import re
import stat
from collections.abc import AsyncGenerator, Iterable, Iterator
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from archive.blobs import sync_directory
from archive.private_vault import RecordRef, VaultRecipient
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


@dataclass(frozen=True, slots=True)
class StoredAttachment:
    ref: RecordRef
    parent_id: str
    receipt: CiphertextFile

    @property
    def object_name(self) -> str:
        return f"{self.ref.vault_id}-{self.ref.record_id}.age"


@dataclass(frozen=True, slots=True, repr=False)
class StagedAttachment:
    attachment: StoredAttachment
    path: Path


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
                # Allow age's header and block overhead, not another copy of the object.
                limit = size + 16 * 1024 + 64 * (size // CHUNK_BYTES + 1)
                fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                created = True
                with os.fdopen(fd, "wb") as stream:
                    async with aclosing(attachment_plaintext(header, source, media.size)) as plaintext:
                        receipt = await sealer.seal_stream(
                            recipient.public_key, plaintext, stream, output_limit=limit, timeout=timeout
                        )
                    stream.flush()
                    os.fsync(stream.fileno())
                if temporary.stat().st_size != receipt.size:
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

    def reconcile_stopped(self, attachments: Iterable[StoredAttachment]) -> int:
        """With the writer stopped, verify referenced objects before reaping unindexed files."""
        live = set()
        for attachment in attachments:
            self.verify(attachment)
            live.add(attachment.object_name)
        removed = 0
        for path in self.root.iterdir():
            if path.name in live or not (PART_NAME.fullmatch(path.name) or OBJECT_NAME.fullmatch(path.name)):
                continue
            if not stat.S_ISREG(path.lstat().st_mode):
                raise ValueError("Invalid private attachment orphan")
            path.unlink()
            removed += 1
        if removed:
            sync_directory(self.root)
        return removed
