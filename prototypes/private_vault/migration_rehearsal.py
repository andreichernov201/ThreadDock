"""Create a ciphertext-only, inactive candidate from a stopped synthetic snapshot."""

import hashlib
import hmac
import json
import os
import sqlite3
import stat
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import UUID

import sqlcipher3

from archive.blobs import sync_directory
from archive.private_vault import (
    KEY_FINGERPRINT,
    AuthorWritePermit,
    PrivateVaultWriter,
    RecordRef,
    RecordSealer,
    SealedRecord,
    VaultRecipient,
)
from archive.private_vault_enrollment import VerifiedVaultSession
from prototypes.private_vault.hpke_sealer import HPKE_MAGIC, HpkeSealer
from prototypes.private_vault.migration_source import (
    LegacyArchive,
    LegacyVersion,
    MigrationRefused,
    ScopeCounts,
    ScopeInventory,
)
from prototypes.private_vault.sqlite_store import SQLiteVaultStore
from storage.cipher import SqlCipher

FORMAT = "threaddock.private-vault.retained-migration-rehearsal.v1"
MAX_SOURCE_BYTES = 2 * 1024**3
MAX_CIPHERTEXT_BYTES = 512 * 1024**2
MAX_VERSIONS = 100_000
_BATCH_RECORDS = 128

_SCHEMA = """
CREATE TABLE migration_records (
 vault_id TEXT NOT NULL, record_id TEXT NOT NULL, key_epoch INTEGER NOT NULL,
 consent_epoch INTEGER NOT NULL, recipient_fingerprint TEXT NOT NULL,
 expires_at INTEGER, ciphertext BLOB NOT NULL, PRIMARY KEY(vault_id,record_id)
) STRICT, WITHOUT ROWID;
CREATE TABLE migration_receipt (singleton INTEGER PRIMARY KEY CHECK(singleton=1), payload TEXT NOT NULL) STRICT;
"""


@dataclass(frozen=True, slots=True, repr=False)
class MigrationConsent:
    """Trusted, explicit rehearsal approval, not a wire request or capture consent."""

    actor: VerifiedVaultSession
    recipient: VaultRecipient
    source_sha256: str
    retention_seconds: int | None

    def check(self, store: SQLiteVaultStore, source_sha256: str, now: int) -> None:
        self.actor.require_current(now)
        state = store.status(self.actor.owner_id)
        if (
            not hmac.compare_digest(source_sha256, self.source_sha256)
            or self.actor.owner_id != self.recipient.owner_id
            or store.recipient_for_capture(self.actor.owner_id) != self.recipient
            or state is None
            or state.retention_seconds != self.retention_seconds
        ):
            raise MigrationRefused("The approved owner, key, retention or source has changed")


@dataclass(frozen=True, slots=True)
class MigrationScope:
    vault_id: str
    counts: ScopeCounts
    excluded_unretained: ScopeCounts
    ciphertext_sha256: str


@dataclass(frozen=True, slots=True)
class MigrationReceipt:
    source_sha256: str
    scopes: tuple[MigrationScope, ...]


def source_fingerprint(source: Path) -> str:
    if not source.is_absolute() or source.resolve() != source:
        raise MigrationRefused("Expected an absolute synthetic source path without aliases")
    info = source.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= MAX_SOURCE_BYTES:
        raise MigrationRefused("Expected a stopped, single-file synthetic source")
    if any(os.path.lexists(f"{source}{suffix}") for suffix in ("-wal", "-shm", "-journal")):
        raise MigrationRefused("Source sidecars must be checkpointed by the fixture writer before migration")
    digest = hashlib.sha256()
    with source.open("rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise MigrationRefused("The synthetic source changed while opening")
        observed = 0
        for block in iter(lambda: stream.read(1024**2), b""):
            observed += len(block)
            if observed > info.st_size:
                raise MigrationRefused("The synthetic source changed size during fingerprinting")
            digest.update(block)
        if observed != info.st_size:
            raise MigrationRefused("The synthetic source changed size during fingerprinting")
    return digest.hexdigest()


class _SealedCandidate:
    def __init__(self, file: Path):
        self._file = file
        self._bytes = 0
        self.first_expiry = None
        self._db: sqlite3.Connection | None = None

    def __enter__(self):
        self._file.touch(mode=0o600, exist_ok=False)
        self._db = sqlite3.connect(self._file)
        try:
            self._db.execute("PRAGMA temp_store=MEMORY")
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(_SCHEMA)
        except BaseException:
            self._db.close()
            raise
        return self

    def __exit__(self, *_):
        self._db.close()

    def append(self, record: SealedRecord, *, now: int, author: AuthorWritePermit | None = None) -> bool:
        if author is not None:
            raise MigrationRefused("A live capture permit cannot publish to the synthetic migration candidate")
        ref = record.ref
        if (
            not record.ciphertext.startswith(HPKE_MAGIC)
            or len(record.ciphertext) <= len(HPKE_MAGIC) + 32 + 16  # X25519 encapsulation and GCM tag.
            or (ref.expires_at is not None and ref.expires_at <= now)
        ):
            raise MigrationRefused("Invalid staging envelope or elapsed retention")
        if ref.expires_at is not None:
            self.first_expiry = min(self.first_expiry or ref.expires_at, ref.expires_at)
        self._bytes += len(record.ciphertext)
        if self._bytes > MAX_CIPHERTEXT_BYTES:
            raise MigrationRefused("The candidate exceeds the ciphertext budget")
        self._db.execute(
            "INSERT INTO migration_records VALUES (?,?,?,?,?,?,?)",
            (
                ref.vault_id,
                ref.record_id,
                ref.key_epoch,
                ref.consent_epoch,
                ref.recipient_fingerprint,
                ref.expires_at,
                record.ciphertext,
            ),
        )
        return True

    def has_record(self, ref: RecordRef) -> bool:
        row = self._db.execute(
            """SELECT key_epoch,consent_epoch,recipient_fingerprint,expires_at FROM migration_records
               WHERE vault_id=? AND record_id=?""",
            (ref.vault_id, ref.record_id),
        ).fetchone()
        return row == (ref.key_epoch, ref.consent_epoch, ref.recipient_fingerprint, ref.expires_at)

    def checkpoint(self) -> None:
        self._db.commit()

    def scope(self, vault_id: str, inventory: ScopeInventory) -> MigrationScope:
        digest = hashlib.sha256()
        written = 0
        for row in self._db.execute(
            """SELECT vault_id,record_id,key_epoch,consent_epoch,recipient_fingerprint,expires_at,ciphertext
               FROM migration_records WHERE vault_id=? ORDER BY record_id""",
            (vault_id,),
        ):
            digest.update(json.dumps(row[:6], separators=(",", ":")).encode("ascii"))
            digest.update(hashlib.sha256(row[6]).digest())
            written += 1
        if written != inventory.retained.versions:
            raise MigrationRefused("The candidate has a different number of sealed records")
        return MigrationScope(vault_id, inventory.retained, inventory.excluded_unretained, digest.hexdigest())

    def complete(self, receipt: MigrationReceipt, *, format_name: str = FORMAT) -> None:
        self._db.execute(
            "INSERT INTO migration_receipt VALUES (1,?)",
            (json.dumps({"format": format_name, **asdict(receipt)}, sort_keys=True, separators=(",", ":")),),
        )
        self._db.commit()
        if self._db.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
            raise MigrationRefused("The sealed candidate failed its integrity check")
        if self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] != 0:
            raise MigrationRefused("The sealed candidate could not be checkpointed")


def _record_id(key: bytes, source_sha256: str, vault_id: str, version_id: int) -> str:
    return _opaque_id(key, source_sha256, vault_id, str(version_id))


def _opaque_id(key: bytes, source_sha256: str, vault_id: str, source_ref: str) -> str:
    scope = f"{source_sha256}/{vault_id}/{source_ref}".encode("ascii")
    digest = hmac.digest(key, b"ThreadDock private-vault synthetic migration v1\0" + scope, "sha256")
    return UUID(bytes=digest[:16], version=4).hex


def _checked_versions(
    source: LegacyArchive,
    recipient: VaultRecipient,
    inventory: ScopeInventory,
    *,
    retention_seconds: int | None,
    now: int,
) -> Iterator[tuple[int, LegacyVersion]]:
    expected = inventory.retained
    messages = versions = events = media = 0
    for version in source.versions(recipient.owner_id, retention_seconds=retention_seconds, now=now):
        imported = version.capture["payload"]["legacy_import"]
        if imported["position_from_latest"] == 0:
            messages += 1
            events += len(imported["events"])
            media += len(imported["media_metadata"])
        versions += 1
        if versions > expected.versions:
            raise MigrationRefused("The source has more versions than its frozen inventory")
        yield versions, version
    if ScopeCounts(messages, versions, events, media) != expected:
        raise MigrationRefused("The migration did not cover the expected owner relationships")


def _migrate_owner(
    source: LegacyArchive,
    candidate: _SealedCandidate,
    writer: PrivateVaultWriter,
    consent: MigrationConsent,
    inventory: ScopeInventory,
    routing_key: bytes,
    now: int,
    verify_consent: Callable[[], None],
) -> MigrationScope:
    owner = consent.recipient
    for number, version in _checked_versions(
        source, owner, inventory, retention_seconds=consent.retention_seconds, now=now
    ):
        identity = _record_id(routing_key, consent.source_sha256, owner.vault_id, version.source_id)
        ref = owner.record_ref(identity, version.expires_at)
        writer.publish(writer.prepare(owner, ref, version.capture, now=now), now=now)
        if number % _BATCH_RECORDS == 0:
            verify_consent()
            candidate.checkpoint()
    return candidate.scope(owner.vault_id, inventory)


def _check_request(destination: Path, source_sha256: str, owners: Sequence[int], routing_key: bytes) -> None:
    if (
        not destination.is_absolute()
        or destination.parent.resolve() != destination.parent
        or not destination.parent.is_dir()
        or (os.name == "posix" and stat.S_IMODE(destination.parent.stat().st_mode) != 0o700)
        or os.path.lexists(destination)
        or not 0 < len(owners) <= 32
        or len(set(owners)) != len(owners)
        or not isinstance(source_sha256, str)
        or not KEY_FINGERPRINT.fullmatch(source_sha256)
        or not isinstance(routing_key, bytes)
        or len(routing_key) != 32
    ):
        raise MigrationRefused("A new destination and explicit synthetic owner approvals are required")


def migrate_rehearsal(
    source: Path,
    destination: Path,
    *,
    cipher: SqlCipher,
    source_sha256: str,
    consents: Sequence[MigrationConsent],
    enrollment: SQLiteVaultStore,
    routing_key: bytes,
    sealer: RecordSealer | None = None,
    clock: Callable[[], int] = lambda: int(time.time()),
) -> MigrationReceipt:
    """Publish an inert rehearsal artifact, never an application-selectable Vault."""
    _check_request(destination, source_sha256, [consent.actor.owner_id for consent in consents], routing_key)
    try:
        if not hmac.compare_digest(source_fingerprint(source), source_sha256):
            raise MigrationRefused("The stopped source does not match the approved fingerprint")
        now = clock()
        for consent in consents:
            consent.check(enrollment, source_sha256, now)
        # Failure to sweep an already sealed private scratch directory must
        # not change the result of a successful atomic publication.
        with tempfile.TemporaryDirectory(
            prefix=".vault-migration-", dir=destination.parent, ignore_cleanup_errors=True
        ) as work:
            file = Path(work) / "sealed.sqlite3"
            with closing(cipher.open_existing(source, readonly=True)) as db, _SealedCandidate(file) as candidate:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("BEGIN")
                archive = LegacyArchive(db)
                archive.verify_copy()
                inventories = [archive.inventory(consent.actor.owner_id) for consent in consents]
                if sum(scope.retained.versions for scope in inventories) > MAX_VERSIONS:
                    raise MigrationRefused("The synthetic version inventory exceeds the rehearsal budget")
                writer = PrivateVaultWriter(sealer if sealer is not None else HpkeSealer(), candidate)
                scopes = []
                for consent, expected in zip(consents, inventories, strict=True):

                    def verify_consent(approved=consent):
                        approved.check(enrollment, source_sha256, clock())

                    verify_consent()
                    scopes.append(
                        _migrate_owner(archive, candidate, writer, consent, expected, routing_key, now, verify_consent)
                    )
                receipt = MigrationReceipt(source_sha256, tuple(scopes))
                candidate.complete(receipt)
            wal = file.with_name(file.name + "-wal")
            if wal.exists() and wal.stat().st_size != 0:
                raise MigrationRefused("The candidate still depends on a WAL sidecar")
            with file.open("rb") as stream:
                os.fsync(stream.fileno())
            if not hmac.compare_digest(source_fingerprint(source), source_sha256):
                raise MigrationRefused("The synthetic source changed while sealing the candidate")
            published_at = clock()
            for consent in consents:
                consent.check(enrollment, source_sha256, published_at)
            if candidate.first_expiry is not None and candidate.first_expiry <= published_at:
                raise MigrationRefused("A sealed record expired before the candidate could be published")
            # The private directory is trusted. The hard link never overwrites an
            # existing destination and no WAL file is published with the candidate.
            os.link(file, destination)
            try:
                sync_directory(destination.parent)
            except BaseException:
                try:
                    destination.unlink()
                except OSError:
                    raise MigrationRefused("The inactive candidate requires manual cleanup") from None
                raise
            return receipt
    except MigrationRefused:
        raise
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, sqlite3.Error, sqlcipher3.Error):
        raise MigrationRefused("The synthetic migration could not be verified and published") from None
