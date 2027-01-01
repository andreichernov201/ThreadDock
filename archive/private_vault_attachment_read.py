"""Read permits for ordinary captured attachments in the inactive paired vault."""

from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Protocol

from archive.private_vault import AGE_MAGIC, RecordRef
from archive.private_vault_enrollment import VaultAccessDenied
from archive.private_vault_media import CiphertextFile
from archive.private_vault_read import PairedHpkeReadScope

ATTACHMENT_STREAM_FORMAT = "threaddock.private-vault.attachment-stream.v1"
ATTACHMENT_STREAM_PATH = "/api/private-vault/v2/attachment"
MAX_CIPHERTEXT_BYTES = 32 * 1024**2


@dataclass(frozen=True, slots=True)
class AttachmentSelection:
    parent: RecordRef
    attachment: RecordRef

    def __post_init__(self) -> None:
        a, b = self.parent, self.attachment
        if (
            (a.vault_id, a.key_epoch, a.consent_epoch, a.expires_at)
            != (b.vault_id, b.key_epoch, b.consent_epoch, b.expires_at)
            or a.record_id == b.record_id
            or a.recipient_fingerprint == b.recipient_fingerprint
        ):
            raise ValueError("Invalid private attachment selection")


@dataclass(frozen=True, slots=True)
class AttachmentReadPermit:
    selection: AttachmentSelection
    scope: PairedHpkeReadScope
    current_consent_epoch: int
    erasure_stamp: tuple[str, int, str]
    receipt: CiphertextFile

    def __post_init__(self) -> None:
        a, b = self.selection.parent, self.selection.attachment
        if (
            (a.vault_id, a.key_epoch, a.recipient_fingerprint, b.recipient_fingerprint)
            != (self.scope.vault_id, self.scope.key_epoch, self.scope.fingerprint, self.scope.attachment_fingerprint)
            or type(self.current_consent_epoch) is not int
            or not a.consent_epoch <= self.current_consent_epoch < 2**53
            or not len(AGE_MAGIC) < self.receipt.size <= MAX_CIPHERTEXT_BYTES
        ):
            raise VaultAccessDenied("Private attachment is outside the authorized scope")


class CiphertextFileCursor(Protocol):
    def read(self, size: int) -> bytes: ...

    def rewind(self) -> None: ...


class VaultAttachmentTransfer(Protocol):
    @property
    def permit(self) -> AttachmentReadPermit: ...

    def recheck(self, *, now: int) -> None: ...

    def thumbnail(self, *, now: int) -> bytes | None: ...

    def publish_thumbnail(self, ciphertext: bytes, *, now: int) -> None: ...

    def open(self) -> AbstractContextManager[CiphertextFileCursor]: ...


class VaultAttachmentCiphertext(Protocol):
    def prepare(
        self, owner_id: int, selection: AttachmentSelection, *, now: int
    ) -> AbstractContextManager[VaultAttachmentTransfer]: ...
