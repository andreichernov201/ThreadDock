"""Install explicitly approved history in a fresh paused paired Vault fixture."""

from __future__ import annotations

import hashlib
import hmac
import os
import sqlite3
import tempfile
import time
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass
from math import floor
from pathlib import Path
from typing import TYPE_CHECKING

import sqlcipher3

from archive.blobs import new_blob
from archive.encrypted_blobs import EncryptedBlobs
from archive.intake import CapturedMessage
from archive.private_vault import HPKE_MAGIC, HPKE_OVERHEAD, OPAQUE_ID, RecordRef, SealedRecord
from prototypes.private_vault.author_policy import AuthorLedger
from prototypes.private_vault.backup import (
    MAX_MANIFEST_BYTES,
    VaultInventory,
    _canonical_json,
    _copy_objects,
    _entries,
    _freeze,
    _inventory,
    _new_file,
    _read_file,
    _require_prototype,
    _separate_witness,
    _transfer,
)
from prototypes.private_vault.migration_rehearsal import (
    MAX_VERSIONS,
    _check_request,
    _checked_versions,
    _record_id,
    source_fingerprint,
)
from prototypes.private_vault.migration_saved_bytes import (
    DATABASE,
    OBJECTS,
    RECEIPT,
    SavedMigrationConsent,
    SavedMigrationReceipt,
    _prepare_attachments,
    _publish_bundle,
    _verify_source_blob,
    saved_receipt_bytes,
)
from prototypes.private_vault.migration_source import (
    SOURCE_FORMAT,
    LegacyArchive,
    MigrationRefused,
    RefusalCode,
    ScopeInventory,
)
from prototypes.private_vault.sqlite_store import SQLiteVaultStore
from storage.cipher import SqlCipher

if TYPE_CHECKING:
    from prototypes.private_vault.backup import AuthoritativeErasureHead, ErasureFence

FORMAT = "threaddock.private-vault.retained-import-paused.v1"
IMPORT_RECEIPT = "imported-paused.json"


@dataclass(frozen=True, slots=True, repr=False)
class ImportApproval:
    """Held separately from the candidate directory and bound to a single destination."""

    destination: Path
    saved: SavedMigrationReceipt
    erasure: AuthoritativeErasureHead


@dataclass(frozen=True, slots=True)
class ImportReceipt:
    candidate_sha256: str
    database_sha256: str
    erasure_lineage: str
    erasure_sequence: int
    records: int
    attachments: int


def _check_sources(legacy: Path, bundle: Path, approval: ImportApproval) -> bytes:
    if not hmac.compare_digest(source_fingerprint(legacy), approval.saved.records.source_sha256):
        raise MigrationRefused("The legacy snapshot is not the approved copy")
    expected = saved_receipt_bytes(approval.saved)
    _entries(bundle, {DATABASE, OBJECTS, RECEIPT})
    with _read_file(bundle / RECEIPT) as stream:
        if len(expected) > MAX_MANIFEST_BYTES or not hmac.compare_digest(stream.read(MAX_MANIFEST_BYTES + 1), expected):
            raise MigrationRefused("The sealed candidate does not match the independent approval")
    if not hmac.compare_digest(source_fingerprint(bundle / DATABASE), approval.saved.database_sha256):
        raise MigrationRefused("The candidate database differs from its approval")
    return expected


def _verify_registry(
    db: sqlite3.Connection,
    consents: Sequence[SavedMigrationConsent],
    source_sha256: str,
    head: AuthoritativeErasureHead,
    author_key: bytes,
    now: int,
) -> None:
    if db.in_transaction:
        raise MigrationRefused("The paired enrollment registry has not stopped")
    _require_prototype(db)
    if {row[0] for row in db.execute("SELECT owner_id FROM private_vaults")} != {
        consent.actor.owner_id for consent in consents
    } or any(
        db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
        for table in ("private_vault_records_v2", "private_vault_attachments")
    ):
        raise MigrationRefused("The paired registry must contain only the selected empty vaults")
    store = SQLiteVaultStore(db, author_key=author_key)
    for consent in consents:
        vault_id = consent.pair.record.vault_id
        if head.reset_for(vault_id) is not None or head.erasures_for(vault_id):
            raise MigrationRefused("A cleared vault cannot be repopulated by historical import")
        consent.check(store, source_sha256, now)
    head.require_applied(db, author_key)


def _require_head(expected: AuthoritativeErasureHead, current, paths: tuple[Path, ...]) -> AuthoritativeErasureHead:
    from prototypes.private_vault.backup import AuthoritativeErasureHead

    if (
        not isinstance(current, AuthoritativeErasureHead)
        or current != expected
        or current.checkpoint.authority != "witness-v1"
    ):
        raise MigrationRefused("The approved erasure witness is not current")
    _separate_witness(current, *paths)
    return current


def _safe_integer(value, minimum: int = -(2**53 - 1)) -> bool:
    return type(value) in (int, float) and minimum <= value < 2**53 and int(value) == value


def _text(value, limit: int, minimum: int = 0) -> bool:
    # Browser String.length counts UTF-16 code units, not Python code points.
    return isinstance(value, str) and minimum <= len(value.encode("utf-16-le", "surrogatepass")) // 2 <= limit


def _source_time(value) -> bool:
    return type(value) in (int, float) and 0 < value <= 253402300799


def _media_item(value) -> bool:
    return (
        isinstance(value, dict)
        and _text(value.get("kind"), 32)
        and _text(value.get("filename"), 320)
        and _text(value.get("mime_type"), 256)
        and _safe_integer(value.get("size"), 0)
    )


def _saved_media_index(index) -> bool:
    if not isinstance(index, list) or len(index) > 128:
        return False
    seen = set()
    for media in index:
        if not isinstance(media, dict) or type(media.get("copied_bytes")) is not bool:
            return False
        if not media["copied_bytes"]:
            continue
        token = media.get("attachment_record_id")
        if (
            not isinstance(token, str)
            or not OPAQUE_ID.fullmatch(token)
            or token in seen
            or not _media_item(media)
            or not all(type(media.get(flag)) is bool for flag in ("protected", "ephemeral"))
        ):
            return False
        seen.add(token)
    return True


def _import_order(value) -> bool:
    if (
        not isinstance(value, dict)
        or value.get("format") != SOURCE_FORMAT
        or not _safe_integer(value.get("position_from_latest"), 0)
        or "sequence" not in value
        or (value["sequence"] is not None and not _safe_integer(value["sequence"]))
    ):
        return False
    if value["position_from_latest"] == 0:
        return _saved_media_index(value.get("media_metadata"))
    return "media_metadata" not in value


def _check_imported_view(capture: CapturedMessage) -> None:
    """Reject before import any source shape the existing client would omit."""
    payload = capture["payload"]
    temporary = payload.get("temporary_kind")
    media = payload.get("media")
    sent, changed = capture.get("sent_at"), capture.get("changed_at")
    source_chat, update = capture.get("source_chat_id"), capture.get("update_id")
    if (
        not _text(capture.get("connection_id"), 512, minimum=1)
        or not _text(capture.get("title"), 500)
        or not _safe_integer(source_chat)
        or source_chat == 0
        or not _safe_integer(capture.get("telegram_id"), 1)
        or not _source_time(sent)
        or not _source_time(changed)
        or changed < sent
        or not all(type(capture.get(flag)) is bool for flag in ("outgoing", "edited_update", "captured_from_reply"))
        or "update_id" not in capture
        or (update is not None and not _safe_integer(update, 1))
        or not isinstance(payload.get("body"), str)
        or not all(type(payload.get(flag)) is bool for flag in ("protected", "ephemeral"))
        or "temporary_kind" not in payload
        or temporary not in (None, "view_once", "disappearing")
        or payload["ephemeral"] != (temporary is not None)
        or not isinstance(media, list)
        or len(media) > 16
        or not all(_media_item(item) for item in media)
        or not _import_order(payload.get("legacy_import"))
    ):
        raise MigrationRefused("An archived version is outside the private timeline contract", code=RefusalCode.VIEW)


class _ImportRecords:
    def __init__(
        self,
        candidate: sqlite3.Connection,
        target: sqlite3.Connection,
        approval: ImportApproval,
        author_key: bytes,
        now: int,
    ):
        self._source, self._target = candidate, target
        self._ledger = AuthorLedger(target, author_key)
        self._clock = max(approval.erasure.expiry_through, now)
        self._objects = {(item.ref.vault_id, item.ref.record_id): item for item in approval.saved.objects}
        if len(self._objects) != len(approval.saved.objects):
            raise MigrationRefused("Duplicate attachment receipts in the approved candidate")
        self.records = 0

    def _record(self, ref: RecordRef, *, sender: int, sent_at: int) -> None:
        row = self._source.execute(
            """SELECT key_epoch,consent_epoch,recipient_fingerprint,expires_at,ciphertext
               FROM migration_records WHERE vault_id=? AND record_id=?""",
            (ref.vault_id, ref.record_id),
        ).fetchone()
        if row is None or tuple(row[:4]) != (
            ref.key_epoch,
            ref.consent_epoch,
            ref.recipient_fingerprint,
            ref.expires_at,
        ):
            raise MigrationRefused("A retained source version has no matching sealed record")
        record = SealedRecord(ref, row[4])
        if (
            not record.ciphertext.startswith(HPKE_MAGIC)
            or len(record.ciphertext) <= HPKE_OVERHEAD
            or (ref.expires_at is not None and ref.expires_at <= self._clock)
        ):
            raise MigrationRefused("Record expiry or format does not match the approved import")
        permit = self._ledger.permit(ref, sender, sent_at)
        tag = self._ledger.authorize_record(ref, permit)
        self._target.execute(
            """INSERT INTO private_vault_records_v2(vault_id,record_id,key_epoch,consent_epoch,recipient_fingerprint,
               expires_at,ciphertext,author_tag) VALUES (?,?,?,?,?,?,?,?)""",
            (ref.vault_id, ref.record_id, *row[:4], record.ciphertext, tag),
        )
        self.records += 1

    def _attachment(self, parent: RecordRef, ref: RecordRef) -> None:
        item = self._objects.pop((ref.vault_id, ref.record_id), None)
        if item is None or item.ref != ref or item.parent_id != parent.record_id:
            raise MigrationRefused("An attachment has no matching retained parent and recipient")
        self._target.execute(
            """INSERT INTO private_vault_attachments(vault_id,record_id,parent_id,key_epoch,consent_epoch,
               recipient_fingerprint,expires_at,ciphertext_size,ciphertext_sha256) VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                ref.vault_id,
                ref.record_id,
                item.parent_id,
                ref.key_epoch,
                ref.consent_epoch,
                ref.recipient_fingerprint,
                ref.expires_at,
                item.receipt.size,
                item.receipt.sha256,
            ),
        )

    def import_owner(
        self,
        legacy: LegacyArchive,
        consent: SavedMigrationConsent,
        inventory: ScopeInventory,
        routing_key: bytes,
        now: int,
    ) -> None:
        owner = consent.pair.record
        unseen = {item.ref for item in consent.blobs}
        for _, version in _checked_versions(
            legacy, owner, inventory, retention_seconds=consent.retention_seconds, now=now
        ):
            identity = _record_id(routing_key, consent.source_sha256, owner.vault_id, version.source_id)
            ref = owner.record_ref(identity, version.expires_at)
            # Derive the same attachment identities from the approved legacy snapshot.
            # No HPKE records are opened and no bytes are fetched in the import.
            children = _prepare_attachments(version, ref, consent, unseen, routing_key)
            _check_imported_view(version.capture)
            self._record(ref, sender=version.capture["sender_id"], sent_at=floor(version.capture["sent_at"]))
            for _, child in children:
                self._attachment(ref, child)
        if unseen:
            raise MigrationRefused("The approved attachment inventory is not represented in the import")

    def verify_complete(self) -> None:
        if (
            self._objects
            or self.records != self._source.execute("SELECT count(*) FROM migration_records").fetchone()[0]
        ):
            raise MigrationRefused("Extra or missing sealed objects in the approved candidate")


def _load_into_paused(
    legacy_source: Path,
    bundle: Path,
    target: sqlite3.Connection,
    *,
    cipher: SqlCipher,
    consents: Sequence[SavedMigrationConsent],
    approval: ImportApproval,
    author_key: bytes,
    routing_key: bytes,
    now: int,
) -> VaultInventory:
    target.row_factory = sqlite3.Row
    target.execute("PRAGMA foreign_keys=ON")
    target.execute("PRAGMA trusted_schema=OFF")
    uri = (bundle / DATABASE).as_uri() + "?mode=ro&immutable=1"
    with (
        closing(cipher.open_existing(legacy_source, readonly=True)) as raw,
        closing(sqlite3.connect(uri, uri=True)) as sealed,
    ):
        raw.execute("PRAGMA trusted_schema=OFF")
        raw.execute("BEGIN")
        sealed.execute("PRAGMA query_only=ON")
        sealed.execute("PRAGMA trusted_schema=OFF")
        legacy = LegacyArchive(raw, saved_bytes=True)
        legacy.verify_copy()
        inventories = {consent.pair.record.vault_id: legacy.inventory(consent.actor.owner_id) for consent in consents}
        expected = {
            scope.vault_id: ScopeInventory(scope.counts, scope.excluded_unretained)
            for scope in approval.saved.records.scopes
        }
        if (
            expected != inventories
            or len(approval.saved.records.scopes) != len(consents)
            or sum(scope.retained.versions for scope in inventories.values()) > MAX_VERSIONS
        ):
            raise MigrationRefused("The approved import does not have the same retained source rows")
        projection = _ImportRecords(sealed, target, approval, author_key, now)
        with target:
            for consent in consents:
                projection.import_owner(legacy, consent, inventories[consent.pair.record.vault_id], routing_key, now)
            projection.verify_complete()
        approval.erasure.require_applied(target, author_key)
        ready = _inventory(target)
        if set(ready.attachments) != set(approval.saved.objects):
            raise MigrationRefused("The paused Vault attachment inventory changed")
        return ready


def import_saved_rehearsal(
    legacy: Path,
    bundle: Path,
    destination: Path,
    *,
    approval: ImportApproval,
    cipher: SqlCipher,
    source_blobs: EncryptedBlobs,
    consents: Sequence[SavedMigrationConsent],
    registry: sqlite3.Connection,
    author_key: bytes,
    erasure_fence: ErasureFence,
    routing_key: bytes,
    clock: Callable[[], int] = lambda: int(time.time()),
) -> ImportReceipt:
    """Stage selected ciphertext in the real paired store schema, capture still paused."""
    consents = tuple(consents)
    snapshot = approval.saved.records.source_sha256
    _check_request(destination, snapshot, [consent.actor.owner_id for consent in consents], routing_key)
    if (
        os.name != "posix"
        or destination != approval.destination
        or destination.is_relative_to(bundle)
        or destination.is_relative_to(source_blobs.root)
        or not isinstance(author_key, bytes)
        or len(author_key) != 32
    ):
        raise MigrationRefused("The approved paused import destination or routing key changed")
    old_blobs = tuple(item for consent in consents for item in consent.blobs)
    paths = (legacy, bundle, source_blobs.root, destination)
    try:
        now = clock()
        manifest = _check_sources(legacy, bundle, approval)
        for item in old_blobs:
            _verify_source_blob(source_blobs, item)
        with tempfile.TemporaryDirectory(
            prefix=".vault-import-paused-", dir=destination.parent, ignore_cleanup_errors=True
        ) as work:
            pending = Path(work) / "bundle"
            pending.mkdir(mode=0o700)
            database = pending / DATABASE
            with _new_file(database):
                pass
            with closing(sqlite3.connect(database)) as target:
                with erasure_fence() as current:
                    head = _require_head(approval.erasure, current, paths)
                    _verify_registry(registry, consents, snapshot, head, author_key, now)
                    registry.backup(target)
                _freeze(target)
                inventory = _load_into_paused(
                    legacy,
                    bundle,
                    target,
                    cipher=cipher,
                    consents=consents,
                    approval=approval,
                    author_key=author_key,
                    routing_key=routing_key,
                    now=now,
                )
            _copy_objects(bundle / OBJECTS, pending / OBJECTS, inventory)
            receipt = ImportReceipt(
                hashlib.sha256(manifest).hexdigest(),
                _transfer(database, None).sha256,
                head.checkpoint.lineage,
                head.checkpoint.sequence,
                sum(count[1] for count in inventory.counts),
                len(inventory.attachments),
            )
            with new_blob(pending / IMPORT_RECEIPT) as stream:
                stream.write(_canonical_json({"format": FORMAT, **asdict(receipt)}))
            with erasure_fence() as current:
                head = _require_head(approval.erasure, current, paths)
                published_at = clock()
                _verify_registry(registry, consents, snapshot, head, author_key, published_at)
                _check_sources(legacy, bundle, approval)
                for item in old_blobs:
                    _verify_source_blob(source_blobs, item)
                if any(
                    scope.ref.expires_at is not None and scope.ref.expires_at <= published_at
                    for scope in inventory.attachments
                ):
                    raise MigrationRefused("Records expired before the paused import could be published")
                with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro&immutable=1", uri=True)) as checked:
                    if checked.execute(
                        "SELECT 1 FROM private_vault_records_v2 WHERE expires_at<=? LIMIT 1", (published_at,)
                    ).fetchone():
                        raise MigrationRefused("Records expired before the paused import could be published")
                    head.require_applied(checked, author_key)
                _publish_bundle(pending, destination)
            return receipt
    except MigrationRefused:
        raise
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, sqlite3.Error, sqlcipher3.Error):
        raise MigrationRefused("The approved private vault import could not be verified and published") from None
