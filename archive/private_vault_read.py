"""Ciphertext-only read contract for the inactive paired vault."""

import base64
import re
import secrets
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass, field
from typing import Protocol

from archive.private_vault import KEY_FINGERPRINT, OPAQUE_ID, SealedRecord, positive_integer
from archive.private_vault_enrollment import VaultAccessDenied, VerifiedVaultSession

TIMELINE_FORMAT = "threaddock.private-vault.timeline-page.v1"
PAGE_RECORDS = 32
ACCOUNT_PAGE_RECORDS = 192
PAGE_BASE64_BYTES = 512 * 1024
CURSOR_TTL = 120
_CURSOR = re.compile(r"[A-Za-z0-9_-]{32}")


@dataclass(frozen=True, slots=True)
class ReadErasurePosition:
    lineage: str
    sequence: int
    digest: str = field(repr=False)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.lineage, str)
            or not OPAQUE_ID.fullmatch(self.lineage)
            or type(self.sequence) is not int
            or not 0 <= self.sequence < 2**53
            or not isinstance(self.digest, str)
            or not KEY_FINGERPRINT.fullmatch(self.digest)
        ):
            raise VaultAccessDenied("Invalid private history erasure position")


@dataclass(frozen=True, slots=True)
class PairedHpkeReadScope:
    owner_id: int
    vault_id: str
    key_epoch: int
    fingerprint: str
    attachment_fingerprint: str
    erasure_revision: int
    erasure_head: bytes = field(repr=False)
    witness: ReadErasurePosition | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if (
            not positive_integer(self.owner_id)
            or not OPAQUE_ID.fullmatch(self.vault_id)
            or not positive_integer(self.key_epoch)
            or not KEY_FINGERPRINT.fullmatch(self.fingerprint)
            or not KEY_FINGERPRINT.fullmatch(self.attachment_fingerprint)
            or type(self.erasure_revision) is not int
            or not 0 <= self.erasure_revision < 2**53
            or not isinstance(self.erasure_head, bytes)
            or len(self.erasure_head) != 32
            or (self.witness is not None and type(self.witness) is not ReadErasurePosition)
        ):
            raise VaultAccessDenied("Invalid private history scope")


class VaultCiphertextHistory(Protocol):
    def scope(self, owner_id: int) -> PairedHpkeReadScope: ...

    async def read(
        self, scope: PairedHpkeReadScope, *, after: str, limit: int, now: int
    ) -> tuple[SealedRecord, ...]: ...


class VaultCiphertextViews(Protocol):
    def view(self, owner_id: int) -> AbstractContextManager[VaultCiphertextHistory]: ...


class InvalidReadCursor(ValueError):
    """The continuation was not issued for this live view."""


@dataclass(frozen=True, slots=True)
class _Continuation:
    scope: PairedHpkeReadScope
    session: str = field(repr=False)
    after: str
    expires_at: int


class ReadCursors:
    """Volatile, unguessable continuations: no row key or scope goes to the client."""

    def __init__(self, *, capacity: int = 4096):
        self._capacity = capacity
        self._cursors: dict[str, _Continuation] = {}

    def after(self, token: object, actor: VerifiedVaultSession, scope: PairedHpkeReadScope, *, now: int) -> str:
        if token is None:
            return ""
        if not isinstance(token, str) or not _CURSOR.fullmatch(token):
            raise InvalidReadCursor()
        entry = self._cursors.get(token)
        if entry is None or entry.expires_at <= now or entry.session != actor.session_hash or entry.scope != scope:
            raise InvalidReadCursor()
        return entry.after

    def issue(self, after: str, actor: VerifiedVaultSession, scope: PairedHpkeReadScope, *, now: int) -> str:
        if len(self._cursors) >= self._capacity:
            self._cursors = {token: item for token, item in self._cursors.items() if item.expires_at > now}
            if len(self._cursors) >= self._capacity:
                raise VaultAccessDenied("Private timeline cursor capacity reached")
        token = secrets.token_urlsafe(24)
        while token in self._cursors:
            token = secrets.token_urlsafe(24)
        self._cursors[token] = _Continuation(scope, actor.session_hash, after, min(actor.expires_at, now + CURSOR_TTL))
        return token


def page_records(
    rows: tuple[SealedRecord, ...], scope: PairedHpkeReadScope, *, after: str, limit: int, now: int
) -> tuple[list[dict], str | None]:
    if len(rows) > limit + 1:
        raise VaultAccessDenied("Private timeline rows exceed the requested page")
    seen = {after}
    previous = after
    for row in rows:
        ref = row.ref
        if (
            (ref.vault_id, ref.key_epoch, ref.recipient_fingerprint)
            != (
                scope.vault_id,
                scope.key_epoch,
                scope.fingerprint,
            )
            or ref.record_id in seen
            or (scope.witness is None and ref.record_id <= previous)
        ):
            raise VaultAccessDenied("Private timeline records are outside the current view")
        seen.add(ref.record_id)
        previous = ref.record_id

    encoded = []
    size = 0
    boundary = after
    for row in rows[:limit]:
        ref = row.ref
        if ref.expires_at is None or ref.expires_at > now:
            width = 4 * ((len(row.ciphertext) + 2) // 3)
            if size + width > PAGE_BASE64_BYTES:
                return encoded, boundary
            encoded.append({"ref": asdict(ref), "ciphertext": base64.b64encode(row.ciphertext).decode("ascii")})
            size += width
        boundary = ref.record_id
    return encoded, boundary if len(rows) > limit else None
