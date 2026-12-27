"""Resolve and apply an owner-confirmed selection without opening any ciphertext."""

import sqlite3
from dataclasses import dataclass

from archive.private_vault import OPAQUE_ID
from archive.private_vault_enrollment import VaultAccessDenied
from archive.private_vault_media import CiphertextFile
from archive.private_vault_record_erasure_http import MAX_SELECTED_RECORDS
from prototypes.private_vault.owner_erasure import OwnerVaultReset, owner_reset_selection

OWNER_RECORD_ERASURE = "paired-vault-erase-records"
# Keep SQL variables and the independently journaled intent bounded.
MAX_ERASURE_IDENTITIES = 512


def _opaque(value: object) -> bool:
    return isinstance(value, str) and OPAQUE_ID.fullmatch(value) is not None


def _ids(values: tuple[str, ...], limit: int, *, required: bool = False) -> bool:
    return (
        type(values) is tuple
        and int(required) <= len(values) <= limit
        and all(_opaque(value) for value in values)
        and values == tuple(sorted(set(values)))
    )


@dataclass(frozen=True, slots=True, repr=False)
class ErasedAttachment:
    record_id: str
    receipt: CiphertextFile

    def __post_init__(self) -> None:
        if not _opaque(self.record_id) or type(self.receipt) is not CiphertextFile:
            raise ValueError("Invalid private erasure attachment")


@dataclass(frozen=True, slots=True, repr=False)
class OwnerRecordErasure:
    scope: OwnerVaultReset
    requested: tuple[str, ...]
    records: tuple[str, ...]
    routes: tuple[str, ...]
    attachments: tuple[ErasedAttachment, ...]

    def __post_init__(self) -> None:
        if (
            type(self.scope) is not OwnerVaultReset
            or not _ids(self.requested, MAX_SELECTED_RECORDS, required=True)
            or not _ids(self.records, MAX_ERASURE_IDENTITIES, required=True)
            or not _ids(self.routes, MAX_ERASURE_IDENTITIES)
            or not set(self.requested) <= set(self.records)
            or type(self.attachments) is not tuple
            or len(self.records) + len(self.routes) + len(self.attachments) > MAX_ERASURE_IDENTITIES
            or not all(type(item) is ErasedAttachment for item in self.attachments)
            or not _ids(tuple(item.record_id for item in self.attachments), MAX_ERASURE_IDENTITIES)
        ):
            raise VaultAccessDenied("Invalid private erasure scope")

    @classmethod
    def from_wire(cls, value: dict) -> "OwnerRecordErasure":
        if set(value) != {"scope", "requested", "records", "routes", "attachments"}:
            raise ValueError("Invalid private erasure scope")
        if not all(type(value[name]) is list for name in ("requested", "records", "routes", "attachments")):
            raise ValueError("Invalid private erasure scope")
        return cls(
            OwnerVaultReset(**value["scope"]),
            tuple(value["requested"]),
            tuple(value["records"]),
            tuple(value["routes"]),
            tuple(
                ErasedAttachment(item["record_id"], CiphertextFile(**item["receipt"])) for item in value["attachments"]
            ),
        )

    @property
    def vault_id(self) -> str:
        return self.scope.vault_id

    def exclusions(self) -> tuple[tuple[str, str], ...]:
        return (
            tuple(("record", record) for record in self.records)
            + tuple(("route", route) for route in self.routes)
            + tuple(("attachment", item.record_id) for item in self.attachments)
        )


def resolve_records(db: sqlite3.Connection, scope: OwnerVaultReset, requested: tuple[str, ...]) -> OwnerRecordErasure:
    if not _ids(requested, MAX_SELECTED_RECORDS, required=True):
        raise VaultAccessDenied("Invalid private erasure selection")
    slots = ",".join("?" for _ in requested)
    matches = db.execute(
        f"""SELECT h.route_id,h.sent_at,r.author_tag FROM private_vault_records_v2 r
            LEFT JOIN private_vault_live_history h USING(vault_id,record_id)
            WHERE r.vault_id=? AND r.key_epoch=? AND r.consent_epoch<=?
              AND r.recipient_fingerprint=? AND r.author_tag IS NOT NULL
              AND (h.retained IS NULL OR h.retained=1) AND r.record_id IN ({slots})""",
        (scope.vault_id, scope.key_epoch, scope.consent_epoch, scope.record_fingerprint, *requested),
    ).fetchall()
    if len(matches) != len(requested):
        raise VaultAccessDenied("The selected private history is unavailable")
    route_scopes = {}
    for route, sent_at, author in matches:
        if route is not None and route_scopes.setdefault(route, (sent_at, author)) != (sent_at, author):
            raise VaultAccessDenied("The selected private history has inconsistent scope")
    routes = tuple(sorted(route_scopes))
    records = set(requested)
    if routes:
        slots = ",".join("?" for _ in routes)
        rows = db.execute(
            f"""SELECT r.record_id,r.key_epoch,r.consent_epoch,r.recipient_fingerprint,r.author_tag,h.route_id,h.sent_at
                FROM private_vault_live_history h JOIN private_vault_records_v2 r USING(vault_id,record_id)
                WHERE h.vault_id=? AND h.route_id IN ({slots}) LIMIT ?""",
            (scope.vault_id, *routes, MAX_ERASURE_IDENTITIES + 1),
        ).fetchall()
        for identity, key_epoch, consent_epoch, fingerprint, author, route, sent_at in rows:
            if (
                key_epoch != scope.key_epoch
                or consent_epoch > scope.consent_epoch
                or fingerprint != scope.record_fingerprint
                or route_scopes[route] != (sent_at, author)
            ):
                raise VaultAccessDenied("The selected private history has inconsistent scope")
            records.add(identity)
    if len(records) + len(routes) > MAX_ERASURE_IDENTITIES:
        raise VaultAccessDenied("The private erasure selection exceeds the operation limit")
    records = tuple(sorted(records))
    slots = ",".join("?" for _ in records)
    rows = db.execute(
        f"""SELECT record_id,ciphertext_size,ciphertext_sha256 FROM private_vault_attachments
            WHERE vault_id=? AND parent_id IN ({slots}) ORDER BY record_id LIMIT ?""",
        (scope.vault_id, *records, MAX_ERASURE_IDENTITIES + 1 - len(records) - len(routes)),
    )
    attachments = tuple(ErasedAttachment(row[0], CiphertextFile(row[1], row[2])) for row in rows)
    return OwnerRecordErasure(scope, requested, records, routes, attachments)


def apply_record_erasure(db: sqlite3.Connection, erasure: OwnerRecordErasure, *, author_key: bytes) -> None:
    owner = db.execute("SELECT owner_id FROM private_vaults WHERE vault_id=?", (erasure.vault_id,)).fetchone()
    if (
        owner is None
        or owner_reset_selection(db, owner[0], author_key) != erasure.scope
        or resolve_records(db, erasure.scope, erasure.requested) != erasure
    ):
        raise VaultAccessDenied("The confirmed private erasure selection has changed")
    db.executemany(
        "DELETE FROM private_vault_records_v2 WHERE vault_id=? AND record_id=?",
        ((erasure.vault_id, record_id) for record_id in erasure.records),
    )
    db.executemany(
        "INSERT INTO private_vault_record_exclusions VALUES (?,?,?)",
        ((erasure.vault_id, kind, value) for kind, value in erasure.exclusions()),
    )


def require_record_erasures(db: sqlite3.Connection, erasures: tuple[OwnerRecordErasure, ...]) -> None:
    expected = {(item.vault_id, kind, value) for item in erasures for kind, value in item.exclusions()}
    actual = {
        tuple(row)
        for row in db.execute(
            "SELECT vault_id,kind,identity FROM private_vault_record_exclusions LIMIT ?", (len(expected) + 1,)
        )
    }
    if expected != actual:
        raise VaultAccessDenied("Private record erasure exclusions differ from the witness")
    for kind, table, column in (
        ("record", "private_vault_records_v2", "record_id"),
        ("route", "private_vault_live_history", "route_id"),
        ("attachment", "private_vault_attachments", "record_id"),
    ):
        if db.execute(
            f"""SELECT 1 FROM private_vault_record_exclusions e JOIN {table} r
                ON (r.vault_id,r.{column})=(e.vault_id,e.identity) WHERE e.kind=? LIMIT 1""",
            (kind,),
        ).fetchone():
            raise VaultAccessDenied("Private archive contains witnessed erased ciphertext")
