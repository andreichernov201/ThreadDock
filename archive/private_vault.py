"""Private archive write contracts. Not selected by the bot runtime."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from archive.intake import CapturedMessage

RECORD_FORMAT = "threaddock.private-record.v2"
MAX_RECORD_BYTES = 64 * 1024
MAX_SELECTED_RECORDS = 256
MAX_ENVELOPE_BYTES = MAX_RECORD_BYTES + 4096
AGE_MAGIC = b"age-encryption.org/v1\n"
HPKE_MAGIC = b"TDHPKE\x01"
HPKE_OVERHEAD = len(HPKE_MAGIC) + 32 + 16  # X25519 encapsulation and the AES-GCM tag.
HPKE_INFO = b"ThreadDock vault HPKE v1\0"
HPKE_KEY_PREFIX = "hpke-x25519-v1:"
HPKE_RECIPIENT = re.compile(re.escape(HPKE_KEY_PREFIX) + r"([a-zA-Z0-9_-]{43})")
PQ_RECIPIENT = re.compile(r"age1pq1[023456789acdefghjklmnpqrstuvwxyz]{1952}")
KEY_FINGERPRINT = re.compile(r"[0-9a-f]{64}")
OPAQUE_ID = re.compile(r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}")


def positive_integer(value: int) -> bool:
    return type(value) is int and 0 < value < 2**53


def valid_public_key(value: str) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= 4096 and value.isascii()


def hpke_public_bytes(value: str) -> bytes:
    match = HPKE_RECIPIENT.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError("Invalid private vault HPKE recipient")
    encoded = match.group(1).encode("ascii")
    raw = base64.urlsafe_b64decode(encoded + b"=")
    # Pin a canonical wire identity, not an alias accepted by X25519's decoding.
    if base64.urlsafe_b64encode(raw).rstrip(b"=") != encoded or int.from_bytes(raw, "little") >= 2**255 - 19:
        raise ValueError("Invalid private vault HPKE recipient")
    return raw


@dataclass(frozen=True, slots=True, repr=False)
class VaultKeyPair:
    record_key: str
    attachment_key: str

    def __post_init__(self) -> None:
        hpke_public_bytes(self.record_key)
        if not isinstance(self.attachment_key, str) or not PQ_RECIPIENT.fullmatch(self.attachment_key):
            raise ValueError("Invalid private vault attachment recipient")


def key_fingerprint(public_key: str) -> str:
    return hashlib.sha256(public_key.encode("ascii")).hexdigest()


def seal_info(domain: str, fields: tuple[int | str | None, ...]) -> bytes:
    # The Web Crypto client supplies the same ordered ASCII values independently.
    return HPKE_INFO + json.dumps((domain, *fields), separators=(",", ":"), ensure_ascii=True).encode("ascii")


@dataclass(frozen=True, slots=True)
class RecordRef:
    vault_id: str
    record_id: str
    key_epoch: int
    consent_epoch: int
    recipient_fingerprint: str
    expires_at: int | None

    def __post_init__(self) -> None:
        if (
            not OPAQUE_ID.fullmatch(self.vault_id)
            or not OPAQUE_ID.fullmatch(self.record_id)
            or not KEY_FINGERPRINT.fullmatch(self.recipient_fingerprint)
        ):
            raise ValueError("Invalid private record identifier")
        if (
            not positive_integer(self.key_epoch)
            or not positive_integer(self.consent_epoch)
            or (self.expires_at is not None and not positive_integer(self.expires_at))
        ):
            raise ValueError("Invalid private record context")

    def seal_info(self, owner_id: int) -> bytes:
        return seal_info(
            RECORD_FORMAT,
            (
                owner_id,
                self.vault_id,
                self.record_id,
                self.key_epoch,
                self.consent_epoch,
                self.recipient_fingerprint,
                self.expires_at,
            ),
        )


@dataclass(frozen=True, slots=True)
class VaultRecipient:
    """An authorized vault and key generation resolved before capture."""

    owner_id: int
    vault_id: str
    key_epoch: int
    consent_epoch: int
    public_key: str = field(repr=False)

    def __post_init__(self) -> None:
        if not all(positive_integer(n) for n in (self.owner_id, self.key_epoch, self.consent_epoch)):
            raise ValueError("Invalid private vault recipient context")
        if not OPAQUE_ID.fullmatch(self.vault_id) or not valid_public_key(self.public_key):
            raise ValueError("Invalid private vault recipient")

    def record_ref(self, record_id: str, expires_at: int | None) -> RecordRef:
        return RecordRef(
            self.vault_id, record_id, self.key_epoch, self.consent_epoch, key_fingerprint(self.public_key), expires_at
        )


@dataclass(frozen=True, slots=True)
class PairedVaultRecipients:
    record: VaultRecipient
    attachment: VaultRecipient

    def __post_init__(self) -> None:
        a, b = self.record, self.attachment
        if (a.owner_id, a.vault_id, a.key_epoch, a.consent_epoch) != (
            b.owner_id,
            b.vault_id,
            b.key_epoch,
            b.consent_epoch,
        ):
            raise ValueError("Private vault recipient scopes differ")
        VaultKeyPair(a.public_key, b.public_key)


@dataclass(frozen=True, slots=True)
class SealedRecord:
    ref: RecordRef
    ciphertext: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.ciphertext, bytes) or not 1 <= len(self.ciphertext) <= MAX_ENVELOPE_BYTES:
            raise ValueError("Invalid private record envelope")


@dataclass(frozen=True, slots=True, repr=False)
class AuthorWritePermit:
    """Internal write fence, not part of the stored envelope or the client API."""

    ref: RecordRef
    policy_tag: bytes
    vault_tag: bytes
    revision: int
    sent_at: int
    mac: bytes

    def __post_init__(self) -> None:
        if (
            not isinstance(self.ref, RecordRef)
            or type(self.revision) is not int
            or not 0 <= self.revision < 2**53
            or not positive_integer(self.sent_at)
            or not all(
                isinstance(part, bytes) and len(part) == 32 for part in (self.policy_tag, self.vault_tag, self.mac)
            )
        ):
            raise ValueError("Invalid private author permit")


class RecordSealer(Protocol):
    def seal(self, public_key: str, plaintext: bytes, *, info: bytes = b"") -> bytes: ...


class CiphertextWriter(Protocol):
    def append(self, record: SealedRecord, *, now: int, author: AuthorWritePermit | None = None) -> bool: ...


class MissingVaultRecipient(RuntimeError):
    pass


def require_write_recipient(
    recipient: VaultRecipient | None, ref: RecordRef, owner_id: int, *, now: int
) -> VaultRecipient:
    if recipient is None:
        raise MissingVaultRecipient("No confirmed private vault recipient")
    if ref != recipient.record_ref(ref.record_id, ref.expires_at) or owner_id != recipient.owner_id:
        raise ValueError("Private record recipient mismatch")
    if ref.expires_at is not None and ref.expires_at <= now:
        raise ValueError("Private record already expired")
    return recipient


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
        recipient = require_write_recipient(recipient, ref, capture["owner_id"], now=now)
        plaintext = json.dumps(
            {"format": RECORD_FORMAT, "kind": "message", "ref": asdict(ref), "capture": capture},
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        if len(plaintext) > MAX_RECORD_BYTES:
            raise ValueError("Private record exceeds the size limit")
        return SealedRecord(
            ref, self._sealer.seal(recipient.public_key, plaintext, info=ref.seal_info(recipient.owner_id))
        )

    def publish(self, record: SealedRecord, *, now: int, author: AuthorWritePermit | None = None) -> bool:
        """Retry publication with the same record, not another call to prepare."""
        if not isinstance(record, SealedRecord):
            raise TypeError("Expected a sealed private record")
        return self._store.append(record, now=now, author=author)
