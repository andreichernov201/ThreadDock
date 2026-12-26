"""Migrate already saved, authenticated fixture bytes into an inactive bundle."""

import hashlib
import hmac
import json
import os
import sqlite3
import stat
import tempfile
import time
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path

import sqlcipher3
from cryptography.exceptions import InvalidTag

from archive.blobs import BlobRef, new_blob, sync_directory, sync_publication
from archive.encrypted_blobs import EncryptedBlobs
from archive.private_vault import AGE_MAGIC, KEY_FINGERPRINT, PairedVaultRecipients, PrivateVaultWriter, RecordRef
from archive.private_vault_enrollment import VerifiedVaultSession
from archive.private_vault_media import Attachment
from prototypes.private_vault.age_sealer import AgeSealer
from prototypes.private_vault.attachment_store import CiphertextFiles, StoredAttachment
from prototypes.private_vault.hpke_sealer import HpkeSealer
from prototypes.private_vault.migration_rehearsal import (
    _BATCH_RECORDS,
    MAX_VERSIONS,
    MigrationReceipt,
    _check_request,
    _checked_versions,
    _opaque_id,
    _record_id,
    _SealedCandidate,
    source_fingerprint,
)
from prototypes.private_vault.migration_source import LegacyArchive, LegacySavedMedia, LegacyVersion, MigrationRefused
from prototypes.private_vault.sqlite_store import SQLiteVaultStore
from storage.cipher import SqlCipher

FORMAT = "threaddock.private-vault.retained-saved-bytes-rehearsal.v1"
DATABASE = "sealed.sqlite3"
OBJECTS = "objects"
RECEIPT = "receipt.json"
MAX_OBJECTS = 1000
MAX_OBJECT_BYTES = 256 * 1024**2
MAX_ATTACHMENT_BYTES = 512 * 1024**2


@dataclass(frozen=True, slots=True, repr=False)
class SavedBlobApproval:
    """A trusted source inventory entry, not a path or a request to Telegram."""

    ref: BlobRef
    ciphertext_sha256: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.ref, BlobRef)
            or not 0 < self.ref.size <= MAX_OBJECT_BYTES
            or not isinstance(self.ciphertext_sha256, str)
            or not KEY_FINGERPRINT.fullmatch(self.ciphertext_sha256)
        ):
            raise MigrationRefused("Invalid saved ciphertext inventory entry")


@dataclass(frozen=True, slots=True, repr=False)
class SavedMigrationConsent:
    actor: VerifiedVaultSession
    pair: PairedVaultRecipients
    source_sha256: str
    retention_seconds: int | None
    blobs: tuple[SavedBlobApproval, ...]

    def __post_init__(self) -> None:
        if (
            not isinstance(self.blobs, tuple)
            or len(self.blobs) > MAX_OBJECTS
            or any(
                not isinstance(item, SavedBlobApproval) or item.ref.owner_id != self.actor.owner_id
                for item in self.blobs
            )
            or len({item.ref for item in self.blobs}) != len(self.blobs)
        ):
            raise MigrationRefused("The saved ciphertext inventory does not match the approved owner")

    def check(self, store: SQLiteVaultStore, source_sha256: str, now: int) -> None:
        self.actor.require_current(now)
        state = store.paired_status(self.actor.owner_id)
        if (
            not hmac.compare_digest(source_sha256, self.source_sha256)
            or self.pair.record.owner_id != self.actor.owner_id
            or store.paired_recipients_for_capture(self.actor.owner_id) != self.pair
            or state is None
            or state.retention_seconds != self.retention_seconds
        ):
            raise MigrationRefused("The approved owner, key pair, retention or source has changed")


@dataclass(frozen=True, slots=True)
class SavedMigrationReceipt:
    records: MigrationReceipt
    objects: tuple[StoredAttachment, ...]
    database_sha256: str


def saved_receipt_bytes(receipt: SavedMigrationReceipt) -> bytes:
    return json.dumps({"format": FORMAT, **asdict(receipt)}, sort_keys=True, separators=(",", ":")).encode("ascii")


def _verify_source_blob(blobs: EncryptedBlobs, approved: SavedBlobApproval) -> None:
    file = blobs.encrypted_path(approved.ref)
    info = file.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_size != blobs.stored_size(approved.ref.size)
    ):
        raise MigrationRefused("A saved attachment does not have its approved ciphertext length or mode")
    with file.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(info, opened) or opened.st_size != info.st_size:
            raise MigrationRefused("A saved attachment changed while opening")
        digest = hashlib.sha256()
        remaining = opened.st_size
        while remaining:
            block = stream.read(min(remaining, 1024**2))
            if not block:
                raise MigrationRefused("A saved attachment ended before its approved length")
            digest.update(block)
            remaining -= len(block)
        if stream.read(1):
            raise MigrationRefused("A saved attachment exceeds its approved length")
        checked = os.fstat(stream.fileno())
    if (checked.st_size, checked.st_mtime_ns, checked.st_ctime_ns) != (
        opened.st_size,
        opened.st_mtime_ns,
        opened.st_ctime_ns,
    ) or not hmac.compare_digest(digest.hexdigest(), approved.ciphertext_sha256):
        raise MigrationRefused("A saved attachment differs from the approved ciphertext inventory")


async def _all_legacy_blocks(blobs: EncryptedBlobs, ref: BlobRef) -> AsyncGenerator[bytes, None]:
    # The existing reader authenticates the header and every requested block.
    # Do not publish a prefix or allow a fallback to Telegram/local plaintext.
    with closing(blobs.read_range(ref, start=0, stop=ref.size)) as stream:
        for clear in stream:
            yield clear


def _prepare_attachments(
    version: LegacyVersion,
    parent: RecordRef,
    consent: SavedMigrationConsent,
    unseen: set[BlobRef],
    routing_key: bytes,
) -> list[tuple[LegacySavedMedia, RecordRef]]:
    if not version.saved_media:
        return []
    attachments = []
    imported = version.capture["payload"]["legacy_import"]
    for media, old in zip(imported["media_metadata"], version.saved_media, strict=True):
        if media["id"] != old.source.identifier or old.source not in unseen:
            raise MigrationRefused("Saved attachment inventory and archive relationship differ")
        unseen.remove(old.source)
        identity = _opaque_id(routing_key, consent.source_sha256, parent.vault_id, f"saved/{old.source.identifier}")
        child = consent.pair.attachment.record_ref(identity, parent.expires_at)
        media.update(copied_bytes=True, attachment_record_id=child.record_id)
        attachments.append((old, child))
    return attachments


async def _stage_attachment(
    files: CiphertextFiles,
    source: EncryptedBlobs,
    sealer: AgeSealer,
    consent: SavedMigrationConsent,
    parent: RecordRef,
    child: RecordRef,
    old: LegacySavedMedia,
    now: int,
) -> StoredAttachment:
    media = Attachment(
        old.source.owner_id,
        parent.record_id,
        old.filename,
        old.mime_type,
        old.source.size,
        old.protected,
        old.ephemeral,
    )
    async with files.stage(
        consent.pair.attachment,
        child,
        media,
        _all_legacy_blocks(source, old.source),
        sealer,
        now=now,
        max_bytes=MAX_OBJECT_BYTES,
        timeout=120,
    ) as staged:
        files.install(staged, required_prefix=AGE_MAGIC)
        return staged.attachment


def _publish_bundle(staged: Path, destination: Path) -> None:
    sync_directory(staged)
    # Reserve an absent name in a trusted, private POSIX parent. An interruption
    # before the rename can leave an empty reservation, never a partial bundle.
    destination.mkdir(mode=0o700)
    try:
        os.replace(staged, destination)
    except BaseException:
        destination.rmdir()
        raise
    try:
        sync_publication(staged, destination)
    except BaseException:
        try:
            os.rename(destination, staged)
        except OSError:
            raise MigrationRefused("The inactive candidate requires manual cleanup") from None
        raise


async def migrate_saved_bytes_rehearsal(
    source: Path,
    destination: Path,
    *,
    cipher: SqlCipher,
    source_sha256: str,
    source_blobs: EncryptedBlobs,
    consents: Sequence[SavedMigrationConsent],
    enrollment: SQLiteVaultStore,
    age: AgeSealer,
    routing_key: bytes,
    clock: Callable[[], int] = lambda: int(time.time()),
) -> SavedMigrationReceipt:
    """Publish a complete fixture bundle. Nothing selects it for live reads or writes."""
    consents = tuple(consents)
    _check_request(destination, source_sha256, [consent.actor.owner_id for consent in consents], routing_key)
    approvals = tuple(item for consent in consents for item in consent.blobs)
    if (
        os.name != "posix"
        or not source_blobs.root.is_absolute()
        or source_blobs.root.resolve() != source_blobs.root
        or not source_blobs.root.is_dir()
        or stat.S_IMODE(source_blobs.root.stat().st_mode) != 0o700
        or destination.is_relative_to(source_blobs.root)
        or len(approvals) > MAX_OBJECTS
        or sum(item.ref.size for item in approvals) > MAX_ATTACHMENT_BYTES
    ):
        raise MigrationRefused("Expected separate, bounded POSIX synthetic attachment storage")
    try:
        now = clock()
        if not hmac.compare_digest(source_fingerprint(source), source_sha256):
            raise MigrationRefused("The stopped source does not match the approved fingerprint")
        for consent in consents:
            consent.check(enrollment, source_sha256, now)
        for approval in approvals:
            _verify_source_blob(source_blobs, approval)
        with tempfile.TemporaryDirectory(
            prefix=".vault-migration-saved-", dir=destination.parent, ignore_cleanup_errors=True
        ) as work:
            pending = Path(work) / "bundle"
            pending.mkdir(mode=0o700)
            database = pending / DATABASE
            files = CiphertextFiles(pending / OBJECTS)
            attachments: list[StoredAttachment] = []
            with closing(cipher.open_existing(source, readonly=True)) as db, _SealedCandidate(database) as candidate:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("BEGIN")
                archive = LegacyArchive(db, saved_bytes=True)
                archive.verify_copy()
                inventories = [archive.inventory(consent.actor.owner_id) for consent in consents]
                if sum(scope.retained.versions for scope in inventories) > MAX_VERSIONS:
                    raise MigrationRefused("The synthetic version inventory exceeds the rehearsal budget")
                writer = PrivateVaultWriter(HpkeSealer(), candidate)
                scopes = []
                for consent, inventory in zip(consents, inventories, strict=True):
                    if len(consent.blobs) != inventory.retained.media_metadata:
                        raise MigrationRefused("The approval does not cover the retained saved attachments")
                    unseen = {item.ref for item in consent.blobs}
                    owner = consent.pair.record
                    for number, version in _checked_versions(
                        archive, owner, inventory, retention_seconds=consent.retention_seconds, now=now
                    ):
                        identifier = _record_id(routing_key, source_sha256, owner.vault_id, version.source_id)
                        parent = owner.record_ref(identifier, version.expires_at)
                        parts = _prepare_attachments(version, parent, consent, unseen, routing_key)
                        writer.publish(writer.prepare(owner, parent, version.capture, now=now), now=now)
                        if parts and not candidate.has_record(parent):
                            raise MigrationRefused("Saved attachment has no matching sealed parent")
                        for old, child in parts:
                            checked_at = clock()
                            consent.check(enrollment, source_sha256, checked_at)
                            attachments.append(
                                await _stage_attachment(
                                    files, source_blobs, age, consent, parent, child, old, checked_at
                                )
                            )
                        if number % _BATCH_RECORDS == 0:
                            consent.check(enrollment, source_sha256, clock())
                            candidate.checkpoint()
                    if unseen:
                        raise MigrationRefused("The approved attachment inventory was not fully represented")
                    scopes.append(candidate.scope(owner.vault_id, inventory))
                records = MigrationReceipt(source_sha256, tuple(scopes))
                candidate.complete(records, format_name=FORMAT)
            if len(attachments) != len(approvals) or {item.object_name for item in attachments} != {
                path.name for path in files.root.iterdir()
            }:
                raise MigrationRefused("The sealed attachment inventory is incomplete")
            for attachment in attachments:
                files.verify(attachment)
            with database.open("rb") as stream:
                os.fsync(stream.fileno())
            receipt = SavedMigrationReceipt(records, tuple(attachments), source_fingerprint(database))
            with new_blob(pending / RECEIPT) as stream:
                stream.write(saved_receipt_bytes(receipt))
            if not hmac.compare_digest(source_fingerprint(source), source_sha256):
                raise MigrationRefused("The synthetic source changed while sealing the candidate")
            for approval in approvals:
                _verify_source_blob(source_blobs, approval)
            published_at = clock()
            for consent in consents:
                consent.check(enrollment, source_sha256, published_at)
            if candidate.first_expiry is not None and candidate.first_expiry <= published_at:
                raise MigrationRefused("A sealed record expired before the candidate could be published")
            _publish_bundle(pending, destination)
            return receipt
    except MigrationRefused:
        raise
    except (InvalidTag, ValueError, KeyError, TypeError, OSError, RuntimeError, sqlite3.Error, sqlcipher3.Error):
        raise MigrationRefused("The synthetic saved-byte migration could not be verified and published") from None
