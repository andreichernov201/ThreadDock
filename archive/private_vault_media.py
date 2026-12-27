"""Private attachment framing. Encryption and persistence are separate adapters."""

import json
import re
import struct
from collections.abc import AsyncGenerator, AsyncIterable
from dataclasses import asdict, dataclass
from typing import BinaryIO, Protocol

from archive.private_vault import (
    KEY_FINGERPRINT,
    OPAQUE_ID,
    RecordRef,
    VaultRecipient,
    require_write_recipient,
)

ATTACHMENT_FORMAT = "threaddock.private-attachment.v1"
CHUNK_BYTES = 64 * 1024
MAX_HEADER_BYTES = 4096
MIME_TYPE = re.compile(r"[a-z0-9][a-z0-9!#$&^_.+-]{0,62}/[a-z0-9][a-z0-9!#$&^_.+-]{0,62}")


@dataclass(frozen=True, slots=True, repr=False)
class Attachment:
    owner_id: int
    parent_id: str
    filename: str
    mime_type: str
    size: int
    protected: bool = False
    ephemeral: bool = False

    def __post_init__(self) -> None:
        if (
            not OPAQUE_ID.fullmatch(self.parent_id)
            or not isinstance(self.filename, str)
            or not 1 <= len(self.filename) <= 160
            or any(ord(char) < 32 or ord(char) == 127 for char in self.filename)
            or not MIME_TYPE.fullmatch(self.mime_type)
            or type(self.size) is not int
            or not 0 <= self.size < 2**53
            or type(self.protected) is not bool
            or type(self.ephemeral) is not bool
        ):
            raise ValueError("Invalid private attachment metadata")


@dataclass(frozen=True, slots=True)
class CiphertextFile:
    size: int
    sha256: str

    def __post_init__(self) -> None:
        if type(self.size) is not int or self.size <= 0 or not KEY_FINGERPRINT.fullmatch(self.sha256):
            raise ValueError("Invalid private attachment receipt")


class AttachmentSealer(Protocol):
    async def seal_stream(
        self,
        public_key: str,
        chunks: AsyncIterable[bytes],
        output: BinaryIO,
        *,
        output_limit: int,
        timeout: float,
    ) -> CiphertextFile: ...


def attachment_header(
    recipient: VaultRecipient | None, ref: RecordRef, media: Attachment, *, max_bytes: int, now: int
) -> bytes:
    require_write_recipient(recipient, ref, media.owner_id, now=now)
    if ref.record_id == media.parent_id or not 0 <= media.size <= max_bytes:
        raise ValueError("Invalid private attachment size or parent")
    header = json.dumps(
        {"format": ATTACHMENT_FORMAT, "ref": asdict(ref), "media": asdict(media)},
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    if len(header) > MAX_HEADER_BYTES:
        raise ValueError("Private attachment header is too large")
    # The prefix is application data inside the age stream, not a cryptographic frame.
    return struct.pack(">I", len(header)) + header


async def attachment_plaintext(header: bytes, chunks: AsyncIterable[bytes], size: int) -> AsyncGenerator[bytes, None]:
    yield header
    remaining = size
    async for chunk in chunks:
        if type(chunk) is not bytes or not 0 < len(chunk) <= min(remaining, CHUNK_BYTES):
            raise ValueError("Invalid private attachment block")
        remaining -= len(chunk)
        yield chunk
    if remaining:
        raise ValueError("Private attachment input is incomplete")
