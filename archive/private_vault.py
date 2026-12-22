"""Private archive write contracts. Not selected by the bot runtime."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from archive.intake import CapturedMessage

RECORD_FORMAT = "threaddock.private-record.v1"
MAX_RECORD_BYTES = 64 * 1024
MAX_ENVELOPE_BYTES = MAX_RECORD_BYTES + 4096
OPAQUE_ID = re.compile(r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}")


def positive_integer(value: int) -> bool:
    return type(value) is int and 0 < value < 2**53


@dataclass(frozen=True, slots=True)
class RecordRef:
    vault_id: str
    record_id: str
    key_epoch: int
    expires_at: int | None

    def __post_init__(self) -> None:
        if not OPAQUE_ID.fullmatch(self.vault_id) or not OPAQUE_ID.fullmatch(self.record_id):
            raise ValueError("Invalid private record identifier")
        if not positive_integer(self.key_epoch) or (
            self.expires_at is not None and not positive_integer(self.expires_at)
        ):
            raise ValueError("Invalid private record context")


@dataclass(frozen=True, slots=True)
class VaultRecipient:
    """An authorized vault and key generation resolved before capture."""

    owner_id: int
    vault_id: str
    key_epoch: int
    public_key: str = field(repr=False)

    def __post_init__(self) -> None:
        if not positive_integer(self.owner_id) or not positive_integer(self.key_epoch):
            raise ValueError("Invalid private vault recipient context")
        if not OPAQUE_ID.fullmatch(self.vault_id) or not 1 <= len(self.public_key) <= 4096:
            raise ValueError("Invalid private vault recipient")


@dataclass(frozen=True, slots=True)
class SealedRecord:
    ref: RecordRef
    ciphertext: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.ciphertext, bytes) or not 1 <= len(self.ciphertext) <= MAX_ENVELOPE_BYTES:
            raise ValueError("Invalid private record envelope")


class RecordSealer(Protocol):
    def seal(self, public_key: str, plaintext: bytes) -> bytes: ...


class CiphertextWriter(Protocol):
    def append(self, record: SealedRecord, *, now: int) -> bool: ...


class MissingVaultRecipient(RuntimeError):
    pass


class PrivateVaultWriter:
    def __init__(self, sealer: RecordSealer, store: CiphertextWriter):
        self._sealer = sealer
        self._store = store

    def prepare(
        self,
        recipient: VaultRecipient | None,
        ref: RecordRef,
        capture: CapturedMessage,
        *,
        now: int,
    ) -> SealedRecord:
        """Seal before persistence. Errors never select a different writer."""
        if recipient is None:
            raise MissingVaultRecipient("No confirmed private vault recipient")
        if (ref.vault_id, ref.key_epoch, capture["owner_id"]) != (
            recipient.vault_id,
            recipient.key_epoch,
            recipient.owner_id,
        ):
            raise ValueError("Private record recipient mismatch")
        if ref.expires_at is not None and ref.expires_at <= now:
            raise ValueError("Private record already expired")
        plaintext = json.dumps(
            {"format": RECORD_FORMAT, "kind": "message", "ref": asdict(ref), "capture": capture},
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        if len(plaintext) > MAX_RECORD_BYTES:
            raise ValueError("Private record exceeds the size limit")
        return SealedRecord(ref, self._sealer.seal(recipient.public_key, plaintext))

    def publish(self, record: SealedRecord, *, now: int) -> bool:
        """Retry publication with the same record, not another call to prepare."""
        if not isinstance(record, SealedRecord):
            raise TypeError("Expected a sealed private record")
        return self._store.append(record, now=now)
