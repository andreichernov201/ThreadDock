"""Offline backup/restore for the experimental ciphertext store, not runtime backups."""

import hashlib
import hmac
import json
import os
import shutil
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager
from dataclasses import asdict, dataclass
from functools import cache
from pathlib import Path
from typing import BinaryIO, Literal

from archive.blobs import sync_directory
from archive.private_vault import (
    AGE_MAGIC,
    HPKE_MAGIC,
    HPKE_OVERHEAD,
    KEY_FINGERPRINT,
    MAX_ENVELOPE_BYTES,
    OPAQUE_ID,
    RecordRef,
    VaultKeyPair,
    key_fingerprint,
    positive_integer,
    valid_public_key,
)
from archive.private_vault_media import CHUNK_BYTES, CiphertextFile
from prototypes.private_vault.attachment_store import CiphertextFiles, StoredAttachment
from prototypes.private_vault.author_policy import AuthorCheckpoint, AuthorExclusion, AuthorLedger
from prototypes.private_vault.owner_erasure import AppliedVaultReset, has_owner_reset_reservation, require_vault_floor
from prototypes.private_vault.record_erasure import OwnerRecordErasure, require_record_erasures
from prototypes.private_vault.sqlite_store import EXPERIMENT_SCHEMA, LEGACY_SCHEMA

FORMAT = "threaddock.private-vault.snapshot.v1"
MANIFEST = "inventory.json"
DATABASE = "sealed.sqlite3"
OBJECTS = "objects"
RESTORE_RECEIPT = "restored-paused.json"
MAX_MANIFEST_BYTES = 8 * 1024**2


class VaultBackupError(ValueError):
    """The snapshot or its independently verified restore evidence is invalid."""


@dataclass(frozen=True, slots=True)
class ErasureCheckpoint:
    lineage: str
    sequence: int
    head_digest: str
    authority: Literal["external", "author-v1", "witness-v1"] = "external"

    def __post_init__(self) -> None:
        if (
            not isinstance(self.lineage, str)
            or not OPAQUE_ID.fullmatch(self.lineage)
            or type(self.sequence) is not int
            or not 0 <= self.sequence < 2**53
            or not isinstance(self.head_digest, str)
            or not KEY_FINGERPRINT.fullmatch(self.head_digest)
            or self.authority not in ("external", "author-v1", "witness-v1")
        ):
            raise VaultBackupError("Invalid erasure ledger checkpoint")


@dataclass(frozen=True, slots=True, repr=False)
class AuthoritativeErasureHead:
    checkpoint: ErasureCheckpoint
    author_checkpoint: AuthorCheckpoint
    expiry_through: int
    applied_mac: bytes
    exclusions: tuple[AuthorExclusion, ...]
    root: Path
    vault_resets: tuple[AppliedVaultReset, ...] = ()
    record_erasures: tuple[OwnerRecordErasure, ...] = ()

    def reset_for(self, vault_id: str) -> AppliedVaultReset | None:
        return next((reset for reset in self.vault_resets if reset.selection.vault_id == vault_id), None)

    def erasures_for(self, vault_id: str) -> tuple[OwnerRecordErasure, ...]:
        return tuple(item for item in self.record_erasures if item.vault_id == vault_id)

    def require_marker(self, db: sqlite3.Connection) -> None:
        applied = db.execute("SELECT lineage,sequence,intent_mac FROM private_vault_erasure_applied").fetchall()
        if [tuple(row) for row in applied] != [(self.checkpoint.lineage, self.checkpoint.sequence, self.applied_mac)]:
            raise VaultBackupError("Archive erasure state differs from the independent witness")

    def require_applied(self, db: sqlite3.Connection, author_key: bytes) -> None:
        _require_prototype(db)
        _require_owner_reset_finalized(db)
        _verify_author_history(db, self, author_key)


ErasureEvidence = ErasureCheckpoint | AuthoritativeErasureHead
ErasureFence = Callable[[], AbstractContextManager[ErasureEvidence]]


@dataclass(frozen=True, slots=True)
class VaultInventory:
    counts: tuple[tuple[str, int, int], ...]
    attachments: tuple[StoredAttachment, ...]

    def manifest(self, checkpoint: ErasureCheckpoint, database: CiphertextFile) -> bytes:
        manifest = {
            "format": FORMAT,
            "erasure": asdict(checkpoint),
            "database": asdict(database),
            "vaults": [
                {"id": vault_id, "records": records, "attachments": attachments}
                for vault_id, records, attachments in self.counts
            ],
            "objects": [{"name": item.object_name, **asdict(item.receipt)} for item in self.attachments],
        }
        return _canonical_json(manifest)


def _canonical_json(value: dict) -> bytes:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")
    if len(raw) > MAX_MANIFEST_BYTES:
        raise VaultBackupError("Private vault inventory is too large")
    return raw


def _schema(db: sqlite3.Connection) -> tuple[tuple, ...]:
    return tuple(
        tuple(row)
        for row in db.execute(
            "SELECT type,name,sql FROM main.sqlite_schema WHERE name NOT GLOB 'sqlite_*' ORDER BY type,name"
        )
    )


@cache
def _prototype_schema(*, legacy: bool = False) -> tuple[tuple, ...]:
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(LEGACY_SCHEMA if legacy else EXPERIMENT_SCHEMA)
        return _schema(db)


def _require_prototype(db: sqlite3.Connection) -> None:
    if _schema(db) not in (_prototype_schema(), _prototype_schema(legacy=True)):
        raise VaultBackupError("Only the experimental private-vault SQLite schema can be copied")


@dataclass(frozen=True, slots=True)
class _VaultScope:
    key_epoch: int
    consent_epoch: int
    record_fingerprint: str | None
    attachment_fingerprint: str | None
    record_prefix: bytes
    record_overhead: int


def _inventory(db: sqlite3.Connection) -> VaultInventory:
    _require_prototype(db)
    if [row[0] for row in db.execute("PRAGMA integrity_check")] != ["ok"] or db.execute(
        "PRAGMA foreign_key_check"
    ).fetchone():
        raise VaultBackupError("Private vault SQLite checks failed")

    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='private_vault_page_order'").fetchone():
        from prototypes.private_vault.timeline_index import consistent

        if not consistent(db):
            raise VaultBackupError("Private vault timeline index differs from its records")
    if db.execute("SELECT 1 FROM private_vault_hidden_cleanup LIMIT 1").fetchone():
        raise VaultBackupError("Private vault has an unfinished hidden attachment expiry")

    scopes = {}
    seen_keys = set()
    for owner, vault, key, public, attachment, consent in db.execute(
        """SELECT owner_id,vault_id,key_epoch,public_key,attachment_public_key,consent_epoch
           FROM private_vaults ORDER BY vault_id"""
    ):
        if (
            not positive_integer(owner)
            or not OPAQUE_ID.fullmatch(vault)
            or not 0 <= consent < 2**53
            or (public is not None and (not valid_public_key(public) or not positive_integer(key)))
        ):
            raise VaultBackupError("Invalid private vault scope")
        if attachment is not None:
            try:
                VaultKeyPair(public, attachment)
            except ValueError:
                raise VaultBackupError("Invalid private vault key pair") from None
        for recipient in (public, attachment):
            if recipient is not None:
                if recipient in seen_keys:
                    raise VaultBackupError("Private vault recipient is bound more than once")
                seen_keys.add(recipient)
        record_fingerprint = key_fingerprint(public) if public is not None else None
        scopes[vault] = _VaultScope(
            key,
            consent,
            record_fingerprint,
            key_fingerprint(attachment) if attachment is not None else record_fingerprint,
            HPKE_MAGIC if attachment is not None else AGE_MAGIC,
            HPKE_OVERHEAD if attachment is not None else len(AGE_MAGIC),
        )
    counts = {vault_id: [0, 0] for vault_id in scopes}
    for vault_id, record_id, key_epoch, consent, fingerprint, expiry, size, magic in db.execute(
        """SELECT vault_id, record_id, key_epoch, consent_epoch, recipient_fingerprint, expires_at,
                  length(ciphertext), substr(ciphertext,1,?)
           FROM private_vault_records_v2""",
        (max(len(AGE_MAGIC), len(HPKE_MAGIC)),),
    ):
        ref = RecordRef(vault_id, record_id, key_epoch, consent, fingerprint, expiry)
        scope = scopes[ref.vault_id]
        if (
            key_epoch != scope.key_epoch
            or fingerprint != scope.record_fingerprint
            or consent > scope.consent_epoch
            or not magic.startswith(scope.record_prefix)
            or not scope.record_overhead < size <= MAX_ENVELOPE_BYTES
        ):
            raise VaultBackupError("Record is outside the expected sealed vault")
        counts[vault_id][0] += 1

    attachments = []
    for row in db.execute(
        """SELECT a.vault_id, a.record_id, a.key_epoch, a.consent_epoch, a.recipient_fingerprint, a.expires_at,
                  a.parent_id, a.ciphertext_size, a.ciphertext_sha256,
                  r.key_epoch, r.consent_epoch, r.recipient_fingerprint, r.expires_at
           FROM private_vault_attachments a JOIN private_vault_records_v2 r
           ON (a.vault_id,a.parent_id)=(r.vault_id,r.record_id) ORDER BY a.vault_id,a.record_id"""
    ):
        ref = RecordRef(*row[:6])
        parent, size, digest, parent_key, parent_consent, parent_fingerprint, parent_expiry = row[6:]
        scope = scopes[ref.vault_id]
        if (
            ref.record_id == parent
            or (ref.key_epoch, ref.consent_epoch) != (parent_key, parent_consent)
            or parent_fingerprint != scope.record_fingerprint
            or ref.recipient_fingerprint != scope.attachment_fingerprint
            or (parent_expiry is not None and (ref.expires_at is None or ref.expires_at > parent_expiry))
        ):
            raise VaultBackupError("Attachment is outside the expected sealed parent")
        attachments.append(StoredAttachment(ref, parent, CiphertextFile(size, digest)))
        counts[ref.vault_id][1] += 1
    return VaultInventory(tuple((vault, *counts[vault]) for vault in counts), tuple(attachments))


def _private_directory(path: Path) -> None:
    if not path.is_absolute() or path.resolve() != path or not path.is_dir() or path.is_junction():
        raise VaultBackupError("Invalid private vault directory")
    if os.name == "posix" and stat.S_IMODE(path.stat().st_mode) != 0o700:
        raise VaultBackupError("Private vault directory must have mode 0700")


@contextmanager
def _new_directory(path: Path) -> Iterator[Path]:
    _private_directory(path.parent)
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        raise VaultBackupError("Private vault destination already exists") from None
    try:
        yield path
        sync_directory(path)
        sync_directory(path.parent)
    except BaseException:
        # Only the destination created above, under a trusted private parent.
        shutil.rmtree(path)
        sync_directory(path.parent)
        raise


def _entries(path: Path, expected: set[str]) -> None:
    _private_directory(path)
    if {entry.name for entry in path.iterdir()} != expected:
        raise VaultBackupError("Incomplete or unexpected private vault inventory")


@contextmanager
def _read_file(path: Path) -> Iterator[BinaryIO]:
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or path.is_junction():
        raise VaultBackupError("Expected a regular private vault file")
    if os.name == "posix" and stat.S_IMODE(before.st_mode) != 0o600:
        raise VaultBackupError("Private vault file must have mode 0600")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        after = os.fstat(stream.fileno())
        if not os.path.samestat(before, after) or after.st_nlink != 1:
            raise VaultBackupError("Private vault file changed while opening")
        yield stream


@contextmanager
def _new_file(path: Path) -> Iterator[BinaryIO]:
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as stream:
        yield stream
        stream.flush()
        os.fsync(stream.fileno())


def _publish_marker(path: Path, content: bytes) -> None:
    temporary = path.with_suffix(".pending")
    with _new_file(temporary) as output:
        if output.write(content) != len(content):
            raise VaultBackupError("Private vault marker could not be fully written")
    os.link(temporary, path, follow_symlinks=False)
    temporary.unlink()
    sync_directory(path.parent)


def _transfer(
    source: Path, target: BinaryIO | None, expected: CiphertextFile | None = None, *, age_object: bool = False
) -> CiphertextFile:
    digest = hashlib.sha256()
    size = 0
    with _read_file(source) as stream:
        if expected is not None and os.fstat(stream.fileno()).st_size != expected.size:
            raise VaultBackupError("Private vault file size changed")
        while block := stream.read(CHUNK_BYTES):
            if not size and age_object and not block.startswith(AGE_MAGIC):
                raise VaultBackupError("Expected a sealed private attachment")
            size += len(block)
            if expected is not None and size > expected.size:
                raise VaultBackupError("Private vault file grew during verification")
            if target is not None and target.write(block) != len(block):
                raise VaultBackupError("Private vault file could not be fully copied")
            digest.update(block)
    receipt = CiphertextFile(size, digest.hexdigest())
    if expected is not None and receipt != expected:
        raise VaultBackupError("Private vault file digest changed")
    return receipt


def _copy_objects(
    source: Path, target: Path, inventory: VaultInventory, *, source_inventory: VaultInventory | None = None
) -> None:
    _entries(source, {item.object_name for item in (source_inventory or inventory).attachments})
    target_files = CiphertextFiles(target)
    for item in inventory.attachments:
        with _new_file(target_files.path(item)) as output:
            _transfer(source / item.object_name, output, item.receipt, age_object=True)
    sync_directory(target)


def _freeze(db: sqlite3.Connection) -> None:
    # Do not keep one-time proofs, their receipts, or previous write grants.
    # VACUUM is for the sealed fixture copy, never the active database.
    db.execute("PRAGMA journal_mode=DELETE")
    db.execute("PRAGMA secure_delete=ON")
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM private_vault_challenges")
        if db.execute("SELECT 1 FROM private_vaults WHERE consent_epoch>=? LIMIT 1", (2**53 - 1,)).fetchone():
            raise VaultBackupError("Private vault consent generation cannot advance")
        db.execute("UPDATE private_vaults SET capture_enabled=0,consent_epoch=consent_epoch+1")
    db.execute("VACUUM")


def _checkpoint(evidence: ErasureEvidence) -> ErasureCheckpoint:
    return evidence.checkpoint if isinstance(evidence, AuthoritativeErasureHead) else evidence


def _separate_witness(evidence: ErasureEvidence, *paths: Path) -> None:
    if not isinstance(evidence, AuthoritativeErasureHead):
        return
    root = evidence.root.resolve()
    for path in paths:
        path = path.resolve()
        if path == root or path in root.parents or root in path.parents:
            raise VaultBackupError("The erasure witness must be outside the restorable data")


def _verify_author_history(db: sqlite3.Connection, evidence: ErasureEvidence, author_key: bytes | None) -> None:
    checkpoint = _checkpoint(evidence)
    witness = isinstance(evidence, AuthoritativeErasureHead)
    if witness != (checkpoint.authority == "witness-v1"):
        raise VaultBackupError("A managed archive requires verified erasure evidence")
    author_mode = witness or checkpoint.authority == "author-v1"
    if author_mode != (author_key is not None):
        raise VaultBackupError("Private author history requires its verified checkpoint and routing key")
    if witness:
        evidence.require_marker(db)
        retired = set()
        try:
            for reset in evidence.vault_resets:
                require_vault_floor(db, reset, author_key=author_key, verify_rows=True)
                if (
                    db.execute("SELECT 1 FROM private_vaults WHERE vault_id=?", (reset.selection.vault_id,)).fetchone()
                    is None
                ):
                    retired.add(reset.selection.vault_id)
        except ValueError:
            raise VaultBackupError("A cleared vault generation differs from the independent witness") from None
        try:
            require_record_erasures(db, evidence.record_erasures, retired=frozenset(retired))
        except ValueError:
            raise VaultBackupError("Private record erasure differs from the independent witness") from None
    elif db.execute("SELECT 1 FROM private_vault_erasure_applied LIMIT 1").fetchone():
        raise VaultBackupError("A managed archive cannot use an older erasure protocol")

    row_factory = db.row_factory
    db.row_factory = sqlite3.Row
    try:
        ledger = AuthorLedger(db, author_key)
        if witness:
            ledger.verify_checkpoint(evidence.author_checkpoint)
            for scope in evidence.exclusions:
                ledger.verify_erased(scope)
            for table in ("private_vault_records_v2", "private_vault_attachments"):
                if db.execute(
                    f"SELECT 1 FROM {table} WHERE expires_at<=? LIMIT 1", (evidence.expiry_through,)
                ).fetchone():
                    raise VaultBackupError("Archive contains records covered by a witnessed expiry")
        elif author_mode:
            expected = AuthorCheckpoint(checkpoint.sequence, bytes.fromhex(checkpoint.head_digest))
            ledger.verify_checkpoint(expected)
        else:
            ledger.authorize_writer()
    except VaultBackupError:
        raise
    except ValueError:
        raise VaultBackupError("Private author history differs from the independent checkpoint") from None
    finally:
        db.row_factory = row_factory


def _require_owner_reset_finalized(db: sqlite3.Connection) -> None:
    if has_owner_reset_reservation(db):
        raise VaultBackupError("An owner clear reservation must be finalized before copying the vault")


def _discard_unretained_context(db: sqlite3.Connection) -> int:
    db.execute("PRAGMA foreign_keys=ON")
    with db:
        return db.execute(
            """DELETE FROM private_vault_records_v2 AS r WHERE EXISTS (
               SELECT 1 FROM private_vault_live_history h
               WHERE (h.vault_id,h.record_id)=(r.vault_id,r.record_id) AND h.retained=0)"""
        ).rowcount


def backup_stopped(
    source: sqlite3.Connection,
    files: CiphertextFiles,
    destination: Path,
    *,
    applied_erasure: ErasureCheckpoint,
    erasure_fence: ErasureFence,
    author_key: bytes | None = None,
) -> str:
    """The stopped writer's last applied erasure head must match the independent ledger."""
    if source.in_transaction:
        raise VaultBackupError("The private vault writer has not stopped")
    _require_prototype(source)  # Reject the ordinary archive before copying any pages.
    try:
        # Preserve the pairing until the backup inventory is durable. The
        # caller supplies the source's applied head, not a head read from a copy.
        with erasure_fence() as evidence, _new_directory(destination):
            checkpoint = _checkpoint(evidence)
            _require_current(applied_erasure, checkpoint)
            main = next(row[2] for row in source.execute("PRAGMA database_list") if row[1] == "main")
            _separate_witness(evidence, Path(main).parent, files.root, destination)
            snapshot = destination / DATABASE
            with _new_file(snapshot):
                pass
            with closing(sqlite3.connect(snapshot)) as db:
                source.backup(db)
                _require_owner_reset_finalized(db)
                _verify_author_history(db, evidence, author_key)
                source_inventory = _inventory(db)
                removed = _discard_unretained_context(db)
                inventory = _inventory(db) if removed else source_inventory
                _freeze(db)
            _copy_objects(files.root, destination / OBJECTS, inventory, source_inventory=source_inventory)
            manifest = inventory.manifest(checkpoint, _transfer(snapshot, None))
            _publish_marker(destination / MANIFEST, manifest)
            return hashlib.sha256(manifest).hexdigest()
    except (OSError, sqlite3.Error):
        raise VaultBackupError("Private vault snapshot could not be verified and copied") from None


def _verify_manifest(bundle: Path, expected_digest: str) -> tuple[bytes, ErasureCheckpoint, CiphertextFile]:
    _entries(bundle, {DATABASE, OBJECTS, MANIFEST})
    with _read_file(bundle / MANIFEST) as source:
        raw = source.read(MAX_MANIFEST_BYTES + 1)
    if len(raw) > MAX_MANIFEST_BYTES or not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), expected_digest):
        raise VaultBackupError("Private vault inventory does not match the independently held digest")
    try:
        manifest = json.loads(raw)
        if manifest["format"] != FORMAT:
            raise ValueError
        checkpoint = ErasureCheckpoint(**manifest["erasure"])
        database = CiphertextFile(**manifest["database"])
    except (KeyError, TypeError, ValueError):
        raise VaultBackupError("Invalid private vault inventory") from None
    return raw, checkpoint, database


def _require_current(expected: ErasureCheckpoint, current: ErasureCheckpoint) -> None:
    if not isinstance(current, ErasureCheckpoint) or current != expected:
        raise VaultBackupError(
            "Erasure ledger does not match snapshot; do not restore without replaying newer erasures"
        )


def restore_paused(
    bundle: Path,
    destination: Path,
    *,
    trusted_digest: str | None = None,
    erasure_fence: ErasureFence | None = None,
    author_key: bytes | None = None,
) -> VaultInventory:
    """Verify into a new paused copy. The external fence must hold the ledger head stable while acquired."""
    if not isinstance(trusted_digest, str) or not KEY_FINGERPRINT.fullmatch(trusted_digest) or erasure_fence is None:
        raise VaultBackupError("An independent inventory digest and authoritative erasure fence are required")
    try:
        raw, checkpoint, database = _verify_manifest(bundle, trusted_digest)
        with erasure_fence() as evidence:
            _require_current(checkpoint, _checkpoint(evidence))
            _separate_witness(evidence, bundle, destination)
        with _new_directory(destination):
            restored = destination / DATABASE
            with _new_file(restored) as output:
                _transfer(bundle / DATABASE, output, database)
            with closing(sqlite3.connect(restored)) as db:
                inventory = _inventory(db)
                _require_owner_reset_finalized(db)
                if inventory.manifest(checkpoint, database) != raw:
                    raise VaultBackupError("Private vault inventory differs from its database")
                _verify_author_history(db, evidence, author_key)
                _freeze(db)
            _copy_objects(bundle / OBJECTS, destination / OBJECTS, inventory)
            with erasure_fence() as current:
                _require_current(checkpoint, _checkpoint(current))
                if current != evidence:
                    raise VaultBackupError("Authoritative erasure evidence changed during restore")
                # Until this receipt exists, the output is incomplete. Even
                # with it, no application is started and capture stays paused.
                _publish_marker(
                    destination / RESTORE_RECEIPT,
                    _canonical_json({"source": trusted_digest, "erasure": asdict(checkpoint)}),
                )
            return inventory
    except (OSError, sqlite3.Error):
        raise VaultBackupError("Private vault restore could not be verified and copied") from None
