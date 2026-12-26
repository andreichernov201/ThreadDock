"""Owner-bound scope and stopped SQLite mutation for clearing a paired Vault."""

import hmac
import sqlite3
from dataclasses import dataclass

from archive.private_vault import KEY_FINGERPRINT, OPAQUE_ID, VaultKeyPair, key_fingerprint, positive_integer
from archive.private_vault_enrollment import VaultAccessDenied

OWNER_RESET = "paired-vault-clear"


def has_owner_reset_reservation(db: sqlite3.Connection, vault_id: str | None = None) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM private_vault_clear_pending WHERE (? IS NULL OR vault_id=?)", (vault_id, vault_id)
        ).fetchone()
        is not None
    )


def require_hidden_cleanup_drained(db: sqlite3.Connection) -> None:
    if db.execute("SELECT 1 FROM private_vault_hidden_cleanup LIMIT 1").fetchone():
        raise VaultAccessDenied("Finish hidden ciphertext cleanup before clearing a vault")


def _owner_binding(secret: bytes, vault_id: str, owner: int) -> str:
    if not isinstance(secret, bytes) or len(secret) != 32 or not positive_integer(owner):
        raise VaultAccessDenied("The private vault owner binding is unavailable")
    return hmac.digest(
        secret,
        b"ThreadDock private vault clear owner v1\0" + bytes.fromhex(vault_id) + owner.to_bytes(8, "big"),
        "sha256",
    ).hex()


@dataclass(frozen=True, slots=True, repr=False)
class OwnerVaultReset:
    vault_id: str
    key_epoch: int
    consent_epoch: int
    record_fingerprint: str
    attachment_fingerprint: str
    owner_binding: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.vault_id, str)
            or not OPAQUE_ID.fullmatch(self.vault_id)
            or not positive_integer(self.key_epoch)
            or type(self.consent_epoch) is not int
            or not 0 <= self.consent_epoch < 2**53
            or any(
                not isinstance(value, str) or not KEY_FINGERPRINT.fullmatch(value)
                for value in (self.record_fingerprint, self.attachment_fingerprint, self.owner_binding)
            )
        ):
            raise VaultAccessDenied("Invalid owner erasure scope")

    @property
    def next_epoch(self) -> int:
        if self.consent_epoch >= 2**53 - 1:
            raise VaultAccessDenied("The vault consent generation cannot advance")
        return self.consent_epoch + 1


@dataclass(frozen=True, slots=True, repr=False)
class AppliedVaultReset:
    selection: OwnerVaultReset
    effective_at: int


def _selection(row: sqlite3.Row | tuple | None, key: bytes) -> OwnerVaultReset:
    if row is None or row[4] is None or row[5] is None:
        raise VaultAccessDenied("Owner erasure requires the selected paired vault")
    owner, vault, key_epoch, consent, record, attachment = row[:6]
    pair = VaultKeyPair(record, attachment)
    return OwnerVaultReset(
        vault,
        key_epoch,
        consent,
        key_fingerprint(pair.record_key),
        key_fingerprint(pair.attachment_key),
        _owner_binding(key, vault, owner),
    )


_COLUMNS = "owner_id,vault_id,key_epoch,consent_epoch,public_key,attachment_public_key,capture_enabled,capture_after"


def owner_reset_selection(db: sqlite3.Connection, owner_id: int, author_key: bytes) -> OwnerVaultReset:
    row = db.execute(f"SELECT {_COLUMNS} FROM private_vaults WHERE owner_id=?", (owner_id,)).fetchone()
    return _selection(row, author_key)


def apply_owner_reset(db: sqlite3.Connection, selection: OwnerVaultReset, *, author_key: bytes, now: int) -> None:
    row = db.execute(f"SELECT {_COLUMNS} FROM private_vaults WHERE vault_id=?", (selection.vault_id,)).fetchone()
    if _selection(row, author_key) != selection:
        raise VaultAccessDenied("The selected owner vault changed before erasure")
    # Versions, ordinary-capture markers, hidden context and attachment indices all cascade here.
    db.execute("DELETE FROM private_vault_records_v2 WHERE vault_id=?", (selection.vault_id,))
    db.execute("DELETE FROM private_vault_challenges WHERE owner_id=?", (row[0],))
    db.execute(
        """UPDATE private_vaults SET capture_enabled=0,consent_epoch=?,capture_after=max(capture_after,?)
           WHERE vault_id=?""",
        (selection.next_epoch, now, selection.vault_id),
    )


def retirement_receipt(target: OwnerVaultReset, key: bytes) -> bytes:
    scope = f"retire-v1/{target.vault_id}/{target.owner_binding}/{target.next_epoch}"
    return hmac.digest(key, scope.encode("ascii"), "sha256")


def require_vault_floor(
    db: sqlite3.Connection,
    applied: AppliedVaultReset,
    *,
    author_key: bytes,
    verify_rows: bool = False,
    just_cleared: bool = False,
) -> None:
    target = applied.selection
    row = db.execute(f"SELECT {_COLUMNS} FROM private_vaults WHERE vault_id=?", (target.vault_id,)).fetchone()
    if row is None and not just_cleared:
        retired = db.execute(
            "SELECT receipt FROM private_vault_retired WHERE vault_id=?", (target.vault_id,)
        ).fetchone()
        if retired and hmac.compare_digest(retired[0], retirement_receipt(target, author_key)):
            if not db.execute("SELECT 1 FROM private_vault_records_v2 WHERE vault_id=?", (target.vault_id,)).fetchone():
                return
    current = _selection(row, author_key)
    if (
        current.owner_binding != target.owner_binding
        or current.key_epoch != target.key_epoch
        or current.record_fingerprint != target.record_fingerprint
        or current.attachment_fingerprint != target.attachment_fingerprint
        or current.consent_epoch < target.next_epoch
        or row[7] < applied.effective_at
        or (current.consent_epoch == target.next_epoch and row[6] != 0)
    ):
        raise VaultAccessDenied("The cleared vault generation does not match the erasure witness")
    if just_cleared and current.consent_epoch != target.next_epoch:
        raise VaultAccessDenied("The vault must remain paused until erasure is confirmed")
    if verify_rows or just_cleared:
        if (
            db.execute(
                "SELECT 1 FROM private_vault_records_v2 WHERE vault_id=? AND (consent_epoch<? OR ?) LIMIT 1",
                (target.vault_id, target.next_epoch, just_cleared),
            ).fetchone()
            or db.execute(
                "SELECT 1 FROM private_vault_challenges WHERE owner_id=? AND (consent_epoch<? OR ?) LIMIT 1",
                (row[0], target.next_epoch, just_cleared),
            ).fetchone()
        ):
            raise VaultAccessDenied("The archive contains a cleared vault generation")
