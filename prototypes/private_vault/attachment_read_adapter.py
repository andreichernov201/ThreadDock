"""Read ordinary captures using the same paired scope as the ciphertext timeline."""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from archive.private_vault_attachment_read import (
    AttachmentReadPermit,
    AttachmentSelection,
    CiphertextFileCursor,
    VaultAttachmentTransfer,
)
from archive.private_vault_enrollment import VaultAccessDenied
from prototypes.private_vault.attachment_store import CiphertextFiles, StoredAttachment
from prototypes.private_vault.backup import ErasureCheckpoint
from prototypes.private_vault.timeline_store import ReadErasureScope, SQLiteCiphertextHistory, current_erasure

if TYPE_CHECKING:
    from prototypes.private_vault.erasure_authority import ErasureReadAuthority


@dataclass(frozen=True, slots=True)
class _AttachmentTransfer:
    permit: AttachmentReadPermit
    _files: CiphertextFiles
    _current: Callable[[int], AttachmentReadPermit]
    _preview: Callable[[], bytes | None]
    _publish_preview: Callable[[bytes, int, AttachmentReadPermit], None]

    def recheck(self, *, now: int) -> None:
        if self._current(now) != self.permit:
            raise VaultAccessDenied("Private attachment changed during transfer")

    def thumbnail(self, *, now: int) -> bytes | None:
        self.recheck(now=now)
        return self._preview()

    def publish_thumbnail(self, ciphertext: bytes, *, now: int) -> None:
        self._publish_preview(ciphertext, now, self.permit)

    def open(self) -> AbstractContextManager[CiphertextFileCursor]:
        selection = self.permit.selection
        return self._files.pinned(
            StoredAttachment(selection.attachment, selection.parent.record_id, self.permit.receipt)
        )


class SQLiteCiphertextAttachments:
    def __init__(
        self,
        history: SQLiteCiphertextHistory,
        files: CiphertextFiles,
        *,
        witness: "ErasureReadAuthority",
        expected_erasure: Callable[[], ErasureCheckpoint],
        thumbnail_quota: int | None = None,
    ):
        self._history, self._files, self._witness = history, files, witness
        self._expected = expected_erasure
        self._thumbnail_quota = thumbnail_quota

    @contextmanager
    def prepare(self, owner_id: int, selection: AttachmentSelection, *, now: int) -> Iterator[VaultAttachmentTransfer]:
        with self._witness.read_guard(expected=self._expected()) as guard:
            erasure_scope = ReadErasureScope(guard.head, selection.parent.vault_id)

            def current(at: int) -> AttachmentReadPermit:
                # Guard the snapshot only. The HTTP stream holds no witness lock during file or network I/O.
                with current_erasure(guard, self._expected):
                    return self._history.attachment(owner_id, selection, now=at, erasure_scope=erasure_scope)

            def preview():
                with current_erasure(guard, self._expected):
                    return self._history.thumbnail(selection)

            def publish(ciphertext, at, permit):
                with current_erasure(guard, self._expected):
                    if (
                        self._thumbnail_quota is None
                        or self._history.attachment(owner_id, selection, now=at, erasure_scope=erasure_scope) != permit
                    ):
                        raise VaultAccessDenied("Private thumbnail is outside the authorized scope")
                    self._history.publish_thumbnail(selection, ciphertext, self._thumbnail_quota)

            yield _AttachmentTransfer(current(now), self._files, current, preview, publish)
