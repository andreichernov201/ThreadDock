"""Resolve and apply an owner-confirmed selection without opening any ciphertext."""

import sqlite3
from dataclasses import dataclass

from archive.private_vault import MAX_SELECTED_RECORDS, OPAQUE_ID
from archive.private_vault_enrollment import VaultAccessDenied
from archive.private_vault_media import CiphertextFile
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
            or not _ids(self.records, MAX_ERASURE_IDENTITIES, required=not self.attachment_selection)
            or not _ids(self.routes, MAX_ERASURE_IDENTITIES)
            or (not self.attachment_selection and not set(self.requested) <= set(self.records))
            or type(self.attachments) is not tuple
            or len(self.records) + len(self.routes) + len(self.attachments) > MAX_ERASURE_IDENTITIES
            or not all(type(item) is ErasedAttachment for item in self.attachments)
            or not _ids(tuple(item.record_id for item in self.attachments), MAX_ERASURE_IDENTITIES)
        ):
            raise VaultAccessDenied("Invalid private erasure scope")

    @property
    def attachment_selection(self) -> bool:
        # Preserve the witness's existing wire format. A distinct attachment ID is
        # never a parent record ID. A media selection can optionally erase one parent.
        return (
            type(self.attachments) is tuple
            and all(type(item) is ErasedAttachment for item in self.attachments)
            and len(self.attachments) == 1
            and len(self.requested) == 2
            and self.attachments[0].record_id in self.requested
            and not self.routes
            and len(self.records) <= 1
            and set(self.records) <= set(self.requested) - {self.attachments[0].record_id}
        )

    @property
    def attachment_parent(self) -> str | None:
        if not self.attachment_selection:
            return None
        return next(value for value in self.requested if value != self.attachments[0].record_id)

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


def resolve_attachment(
    db: sqlite3.Connection, scope: OwnerVaultReset, attachment_id: str, *, remove_empty_record: bool
) -> OwnerRecordErasure:
    if not _opaque(attachment_id) or type(remove_empty_record) is not bool:
        raise VaultAccessDenied("Invalid private attachment selection")
    row = db.execute(
        """SELECT a.parent_id,a.ciphertext_size,a.ciphertext_sha256
           FROM private_vault_attachments a
           JOIN private_vault_records_v2 r ON (a.vault_id,a.parent_id)=(r.vault_id,r.record_id)
           LEFT JOIN private_vault_live_history h ON (h.vault_id,h.record_id)=(r.vault_id,r.record_id)
           WHERE a.vault_id=? AND a.record_id=? AND a.key_epoch=? AND a.consent_epoch<=?
             AND a.recipient_fingerprint=? AND r.key_epoch=a.key_epoch AND r.consent_epoch=a.consent_epoch
             AND r.recipient_fingerprint=? AND r.author_tag IS NOT NULL AND (h.retained IS NULL OR h.retained=1)""",
        (
            scope.vault_id,
            attachment_id,
            scope.key_epoch,
            scope.consent_epoch,
            scope.attachment_fingerprint,
            scope.record_fingerprint,
        ),
    ).fetchone()
    if row is None:
        raise VaultAccessDenied("The selected private attachment is unavailable")
    parent, size, digest = row
    if parent == attachment_id:
        raise VaultAccessDenied("Invalid private attachment parent")
    if (
        remove_empty_record
        and db.execute(
            "SELECT count(*) FROM private_vault_attachments WHERE vault_id=? AND parent_id=?", (scope.vault_id, parent)
        ).fetchone()[0]
        != 1
    ):
        raise VaultAccessDenied("Other attachments belong to the selected record")
    return OwnerRecordErasure(
        scope,
        tuple(sorted((parent, attachment_id))),
        (parent,) if remove_empty_record else (),
        (),
        (ErasedAttachment(attachment_id, CiphertextFile(size, digest)),),
    )


def resolve_selection(db: sqlite3.Connection, selected: OwnerRecordErasure) -> OwnerRecordErasure:
    if selected.attachment_selection:
        return resolve_attachment(
            db, selected.scope, selected.attachments[0].record_id, remove_empty_record=bool(selected.records)
        )
    return resolve_records(db, selected.scope, selected.requested)


def apply_record_erasure(db: sqlite3.Connection, erasure: OwnerRecordErasure, *, author_key: bytes) -> None:
    owner = db.execute("SELECT owner_id FROM private_vaults WHERE vault_id=?", (erasure.vault_id,)).fetchone()
    if (
        owner is None
        or owner_reset_selection(db, owner[0], author_key) != erasure.scope
        or resolve_selection(db, erasure) != erasure
    ):
        raise VaultAccessDenied("The confirmed private erasure selection has changed")
    if erasure.attachment_selection and not erasure.records:
        # Keep the encrypted message body, detach only the selected object and correct
        # the physical archive counters. The witnessed exclusion prevents restoration.
        item = erasure.attachments[0]
        parent = db.execute(
            "SELECT parent_id FROM private_vault_attachments WHERE vault_id=? AND record_id=?",
            (erasure.vault_id, item.record_id),
        ).fetchone()[0]
        db.execute(
            "DELETE FROM private_vault_attachments WHERE vault_id=? AND record_id=?",
            (erasure.vault_id, item.record_id),
        )
        db.execute(
            """UPDATE private_vault_live_history SET objects=objects-1,ciphertext_bytes=ciphertext_bytes-?
               WHERE vault_id=? AND record_id=?""",
            (item.receipt.size, erasure.vault_id, parent),
        )
    db.executemany(
        "DELETE FROM private_vault_records_v2 WHERE vault_id=? AND record_id=?",
        ((erasure.vault_id, record_id) for record_id in erasure.records),
    )
    db.executemany(
        "INSERT INTO private_vault_record_exclusions VALUES (?,?,?)",
        ((erasure.vault_id, kind, value) for kind, value in erasure.exclusions()),
    )


def require_record_erasures(
    db: sqlite3.Connection, erasures: tuple[OwnerRecordErasure, ...], *, retired: frozenset[str] = frozenset()
) -> None:
    # A fully retired account has no vault row or exclusion table entries. Its
    # independent reset receipt, checked before this call, still rejects old backups.
    expected = {
        (item.vault_id, kind, value)
        for item in erasures
        if item.vault_id not in retired
        for kind, value in item.exclusions()
    }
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
