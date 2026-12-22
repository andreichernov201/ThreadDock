"""Durable, separate erasure intent/receipt witness for the stopped synthetic vault."""

import hmac
import json
import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import AbstractContextManager, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from archive.blobs import sync_directory
from archive.private_vault import OPAQUE_ID, positive_integer
from prototypes.private_vault.attachment_store import CiphertextFiles
from prototypes.private_vault.author_policy import AuthorCheckpoint, AuthorExclusion, AuthorLedger
from prototypes.private_vault.backup import (
    OBJECTS,
    AuthoritativeErasureHead,
    ErasureCheckpoint,
    VaultBackupError,
    _entries,
    _inventory,
    _private_directory,
    _read_file,
    _require_prototype,
    _verify_author_history,
)

FORMAT = "threaddock.private-vault.erasure-intent.v1"
WITNESS_FILE = "erasure.sqlite3"
SOURCE_JOURNALS = frozenset({"delete", "truncate", "persist", "wal"})
MAX_EVENTS = 513
MAX_EVENT_BYTES = 96 * 1024
KINDS = {
    "author-optout",
    "expiry-through",
    "owner-delete",
    "account-delete",
    "chat-delete",
    "message-delete",
    "retention-reduce",
}
APPLIED_KINDS = {"author-optout", "expiry-through"}
EVENTS_SCHEMA = """
CREATE TABLE events (
 number INTEGER PRIMARY KEY CHECK(number>=0),
 kind TEXT NOT NULL CHECK(kind IN ('genesis','intent','commit')),
 body BLOB NOT NULL,
 mac BLOB NOT NULL CHECK(length(mac)=32)
) STRICT;
"""


class ErasureAuthorityError(VaultBackupError):
    """The independent witness is missing, unverified, incomplete or divergent."""


@dataclass(frozen=True, slots=True, repr=False)
class ErasureIntent:
    request_id: str
    after_sequence: int
    kind: str
    effective_at: int
    author: AuthorExclusion | None = None
    author_revision: int | None = None
    scope_id: str | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.request_id, str)
            or not OPAQUE_ID.fullmatch(self.request_id)
            or type(self.after_sequence) is not int
            or not 0 <= self.after_sequence < MAX_EVENTS // 2
            or not isinstance(self.kind, str)
            or self.kind not in KINDS
            or not positive_integer(self.effective_at)
        ):
            raise ErasureAuthorityError("Invalid erasure intent")
        if self.kind == "author-optout":
            if (
                not isinstance(self.author, AuthorExclusion)
                or type(self.author_revision) is not int
                or not 0 <= self.author_revision < 2**53
                or self.scope_id is not None
            ):
                raise ErasureAuthorityError("Invalid author erasure intent")
        elif self.author is not None or self.author_revision is not None:
            raise ErasureAuthorityError("Unexpected author erasure scope")
        elif self.kind == "expiry-through":
            if self.scope_id is not None:
                raise ErasureAuthorityError("Unexpected expiry scope")
        elif not isinstance(self.scope_id, str) or not OPAQUE_ID.fullmatch(self.scope_id):
            raise ErasureAuthorityError("An opaque erasure scope is required")


@dataclass(frozen=True, slots=True, repr=False)
class AuthenticatedIntent:
    body: bytes
    mac: bytes


@dataclass(frozen=True, slots=True)
class ErasureReceipt:
    request_id: str
    checkpoint: ErasureCheckpoint


class ErasureAuthority(Protocol):
    """A durable intent may be replayed; only a verified latest committed head allows restore."""

    def fence(
        self, *, expected: ErasureCheckpoint | None = None
    ) -> AbstractContextManager[AuthoritativeErasureHead]: ...

    def enqueue(self, signed: AuthenticatedIntent) -> ErasureReceipt | None: ...

    def replay_stopped(
        self, source: sqlite3.Connection, files: CiphertextFiles, *, author_key: bytes, now: int
    ) -> ErasureReceipt | None: ...

    def apply_stopped(
        self,
        signed: AuthenticatedIntent,
        source: sqlite3.Connection,
        files: CiphertextFiles,
        *,
        author_key: bytes,
        now: int,
    ) -> ErasureReceipt: ...


class ErasureReadAuthority(Protocol):
    def read_guard(self, *, expected: ErasureCheckpoint) -> AbstractContextManager["ErasureReadGuard"]: ...


@dataclass(frozen=True, slots=True, repr=False)
class _Pending:
    intent: ErasureIntent
    signed: AuthenticatedIntent
    stamp: bytes


@dataclass(frozen=True, slots=True, repr=False)
class _State:
    head: AuthoritativeErasureHead
    pending: _Pending | None
    completed: dict[str, tuple[AuthenticatedIntent, ErasureReceipt]]
    next_event: int
    previous_mac: bytes


def _json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def _hex32(value: object) -> bytes:
    if not isinstance(value, str) or len(value) != 64:
        raise ValueError
    raw = bytes.fromhex(value)
    if len(raw) != 32 or raw.hex() != value:
        raise ValueError
    return raw


def _author_wire(head: AuthorCheckpoint) -> list[int | str]:
    return [head.revision, head.mac.hex()]


def _author_head(value: object) -> AuthorCheckpoint:
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError
    return AuthorCheckpoint(value[0], _hex32(value[1]))


def _witness_identity(path: Path) -> tuple[int, ...]:
    directory, file = path.parent.lstat(), path.lstat()
    if (
        not stat.S_ISDIR(directory.st_mode)
        or not stat.S_ISREG(file.st_mode)
        or file.st_nlink != 1
        or (os.name == "posix" and (stat.S_IMODE(directory.st_mode), stat.S_IMODE(file.st_mode)) != (0o700, 0o600))
    ):
        raise ErasureAuthorityError("The independent erasure witness path is invalid")
    return (
        directory.st_dev,
        directory.st_ino,
        directory.st_ctime_ns,
        file.st_dev,
        file.st_ino,
        file.st_size,
        file.st_mtime_ns,
        file.st_ctime_ns,
    )


@contextmanager
def _read_snapshot(db: sqlite3.Connection) -> Iterator[None]:
    try:
        db.execute("BEGIN")
        try:
            yield
        finally:
            db.rollback()
    except (OSError, sqlite3.Error):
        raise ErasureAuthorityError("The independent erasure witness could not be read") from None


def _tail(db: sqlite3.Connection) -> tuple | None:
    return db.execute(
        """SELECT number,kind,CASE WHEN length(mac)=32 THEN mac END
           FROM main.events ORDER BY number DESC LIMIT 1"""
    ).fetchone()


def _data_version(db: sqlite3.Connection) -> int:
    return db.execute("PRAGMA main.data_version").fetchone()[0]


class ErasureReadGuard:
    """One authenticated witness snapshot; any later change ends this read."""

    def __init__(
        self,
        db: sqlite3.Connection,
        path: Path,
        head: AuthoritativeErasureHead,
        identity: tuple[int, ...],
        tail: tuple,
        version: int,
    ):
        self._db, self._path, self._head = db, path, head
        self._identity, self._tail, self._version = identity, tail, version
        self._active = True

    @property
    def head(self) -> AuthoritativeErasureHead:
        return self._head

    @contextmanager
    def fence(self) -> Iterator[AuthoritativeErasureHead]:
        """Hold a short witness read lock for synchronous authorization only."""
        if not self._active:
            raise ErasureAuthorityError("The erasure read guard is no longer active")
        try:
            with _read_snapshot(self._db):
                # Query the tail first to take the SQLite shared read lock. A
                # writer cannot commit until this immediate scope check exits.
                if (
                    _tail(self._db) != self._tail
                    or _data_version(self._db) != self._version
                    or _witness_identity(self._path) != self._identity
                ):
                    raise ErasureAuthorityError("The independent erasure witness changed during the read")
                yield self._head
        except BaseException:
            self._active = False
            raise


class SQLiteErasureWitness:
    def __init__(self, root: Path, archive_root: Path, *, lineage: str, authority_key: bytes):
        _private_directory(root)
        _private_directory(archive_root)
        if root == archive_root or root in archive_root.parents or archive_root in root.parents:
            raise ErasureAuthorityError("The erasure witness must be outside the restorable root")
        if not isinstance(lineage, str) or not OPAQUE_ID.fullmatch(lineage):
            raise ErasureAuthorityError("A pinned erasure lineage is required")
        if not isinstance(authority_key, bytes) or len(authority_key) != 32:
            raise ErasureAuthorityError("A separate erasure authority key is required")
        self.root, self.archive_root, self.lineage = root, archive_root, lineage
        self._file, self._key = root / WITNESS_FILE, authority_key

    def _mac(self, domain: bytes, metadata: tuple, body: bytes = b"") -> bytes:
        context = b"ThreadDock private vault erasure v1\0" + domain + b"\0" + _json(metadata) + b"\0"
        return hmac.digest(self._key, context + body, "sha256")

    def _intent_wire(self, intent: ErasureIntent) -> bytes:
        author = intent.author
        return _json(
            {
                "format": FORMAT,
                "lineage": self.lineage,
                "request_id": intent.request_id,
                "after_sequence": intent.after_sequence,
                "kind": intent.kind,
                "effective_at": intent.effective_at,
                "author": None
                if author is None
                else [author.policy_tag.hex(), [[vault, tag.hex()] for vault, tag in author.targets]],
                "author_revision": intent.author_revision,
                "scope_id": intent.scope_id,
            }
        )

    def sign(self, intent: ErasureIntent) -> AuthenticatedIntent:
        """Trusted offline issuer only; transport actor authorization is outside the rehearsal."""
        body = self._intent_wire(intent)
        return AuthenticatedIntent(body, self._mac(b"intent", (self.lineage,), body))

    def _authenticate(self, signed: AuthenticatedIntent) -> ErasureIntent:
        if (
            not isinstance(signed, AuthenticatedIntent)
            or not isinstance(signed.body, bytes)
            or not isinstance(signed.mac, bytes)
            or len(signed.body) > MAX_EVENT_BYTES - 1024
            or not hmac.compare_digest(signed.mac, self._mac(b"intent", (self.lineage,), signed.body))
        ):
            raise ErasureAuthorityError("Erasure intent authentication failed")
        try:
            values = json.loads(signed.body)
            if not isinstance(values, dict) or values.pop("format") != FORMAT or values.pop("lineage") != self.lineage:
                raise ValueError
            author = values.pop("author")
            if author is not None:
                author = AuthorExclusion(_hex32(author[0]), tuple((v, _hex32(t)) for v, t in author[1]))
            intent = ErasureIntent(**values, author=author)
            if self._intent_wire(intent) != signed.body:
                raise ValueError
        except (ValueError, KeyError, TypeError, IndexError, RecursionError):
            raise ErasureAuthorityError("Invalid authenticated erasure intent") from None
        return intent

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        try:
            _private_directory(self.root)
            with (
                _read_file(self._file),
                closing(sqlite3.connect(self._file.as_uri() + "?mode=rw", uri=True, timeout=1)) as db,
            ):
                if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                    raise ErasureAuthorityError("Unexpected erasure witness journal")
                db.execute("PRAGMA synchronous=EXTRA")
                db.execute("PRAGMA trusted_schema=OFF")
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    yield db
        except (OSError, sqlite3.Error):
            raise ErasureAuthorityError("The independent erasure witness is unavailable") from None

    def _event_mac(self, number: int, kind: str, previous: bytes, body: bytes) -> bytes:
        return self._mac(b"event", (self.lineage, number, kind, previous.hex()), body)

    def _append(self, db: sqlite3.Connection, number: int, kind: str, previous: bytes, value: dict) -> bytes:
        body = _json(value)
        if number >= MAX_EVENTS or len(body) > MAX_EVENT_BYTES:
            raise ErasureAuthorityError("Erasure witness limit reached; no operation was acknowledged")
        mac = self._event_mac(number, kind, previous, body)
        db.execute("INSERT INTO events VALUES (?,?,?,?)", (number, kind, body, mac))
        return mac

    def _head(
        self,
        sequence: int,
        head_mac: bytes,
        stamp: bytes,
        author: AuthorCheckpoint,
        expiry: int,
        exclusions: tuple[AuthorExclusion, ...],
    ) -> AuthoritativeErasureHead:
        return AuthoritativeErasureHead(
            ErasureCheckpoint(self.lineage, sequence, head_mac.hex(), "witness-v1"),
            author,
            expiry,
            stamp,
            exclusions,
            self.root,
        )

    @staticmethod
    def _after(head: AuthoritativeErasureHead, intent: ErasureIntent, author: AuthorCheckpoint) -> tuple[int, tuple]:
        if intent.kind == "expiry-through":
            if author != head.author_checkpoint or intent.effective_at < head.expiry_through:
                raise ErasureAuthorityError("Erasure expiry would move backward or change author history")
            return intent.effective_at, head.exclusions
        if intent.kind == "author-optout" and intent.author is not None:
            if author != head.author_checkpoint and author.revision != head.author_checkpoint.revision + 1:
                raise ErasureAuthorityError("Author erasure did not produce the next authenticated decision")
            scopes = {scope.policy_tag: scope for scope in head.exclusions}
            if prior := scopes.get(intent.author.policy_tag):
                combined = dict(prior.targets)
                for vault, tag in intent.author.targets:
                    if vault in combined and combined[vault] != tag:
                        raise ErasureAuthorityError("Author erasure routing has changed")
                    combined[vault] = tag
                scopes[intent.author.policy_tag] = AuthorExclusion(
                    intent.author.policy_tag, tuple(sorted(combined.items()))
                )
            else:
                scopes[intent.author.policy_tag] = intent.author
            return head.expiry_through, tuple(scopes.values())
        raise ErasureAuthorityError("This erasure scope is not supported; restore is blocked")

    def _load(self, db: sqlite3.Connection) -> _State:
        head, pending = None, None
        completed: dict[str, tuple[AuthenticatedIntent, ErasureReceipt]] = {}
        next_number, previous = 0, bytes(32)
        try:
            schema = db.execute("SELECT sql FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*' ORDER BY name").fetchall()
            if schema != [(EVENTS_SCHEMA.strip().removesuffix(";"),)]:
                raise ValueError
            for number, kind, body, mac in db.execute(
                """SELECT number,kind,CASE WHEN length(body)<=? THEN body END,mac
                   FROM events ORDER BY number LIMIT ?""",
                (MAX_EVENT_BYTES, MAX_EVENTS + 1),
            ):
                if (
                    number != next_number
                    or number >= MAX_EVENTS
                    or not isinstance(body, bytes)
                    or not isinstance(mac, bytes)
                    or not hmac.compare_digest(mac, self._event_mac(number, kind, previous, body))
                ):
                    raise ValueError
                value = json.loads(body)
                if not isinstance(value, dict) or _json(value) != body:
                    raise ValueError
                if number == 0:
                    if kind != "genesis" or set(value) != {"author", "lineage"} or value["lineage"] != self.lineage:
                        raise ValueError
                    head = self._head(0, mac, mac, _author_head(value["author"]), 0, ())
                elif kind == "intent" and pending is None and head is not None:
                    if set(value) != {"intent", "signature"}:
                        raise ValueError
                    signed = AuthenticatedIntent(_json(value["intent"]), _hex32(value["signature"]))
                    intent = self._authenticate(signed)
                    if intent.after_sequence != head.checkpoint.sequence or intent.request_id in completed:
                        raise ValueError
                    pending = _Pending(intent, signed, mac)
                elif kind == "commit" and pending is not None and head is not None:
                    if set(value) != {"author", "intent_mac"} or _hex32(value["intent_mac"]) != pending.stamp:
                        raise ValueError
                    author = _author_head(value["author"])
                    expiry, scopes = self._after(head, pending.intent, author)
                    head = self._head(head.checkpoint.sequence + 1, mac, pending.stamp, author, expiry, scopes)
                    receipt = ErasureReceipt(pending.intent.request_id, head.checkpoint)
                    completed[receipt.request_id] = pending.signed, receipt
                    pending = None
                else:
                    raise ValueError
                previous, next_number = mac, number + 1
        except (ValueError, KeyError, TypeError, RecursionError):
            raise ErasureAuthorityError("The independent erasure witness is not a valid, complete chain") from None
        if head is None:
            raise ErasureAuthorityError("The independent erasure witness has no pinned genesis")
        return _State(head, pending, completed, next_number, previous)

    @contextmanager
    def fence(self, *, expected: ErasureCheckpoint | None = None) -> Iterator[AuthoritativeErasureHead]:
        with self._write() as witness:
            state = self._load(witness)
            if state.pending is not None:
                raise ErasureAuthorityError("An erasure is still pending; replay it before backup or restore")
            if expected is not None and state.head.checkpoint != expected:
                raise ErasureAuthorityError("Erasure witness differs from the independently pinned latest head")
            yield state.head

    @contextmanager
    def read_guard(self, *, expected: ErasureCheckpoint) -> Iterator[ErasureReadGuard]:
        """Authenticate the latest independently pinned head once for a bounded read."""
        if (
            type(expected) is not ErasureCheckpoint
            or expected.authority != "witness-v1"
            or expected.lineage != self.lineage
        ):
            raise ErasureAuthorityError("An independently pinned witness head is required")
        try:
            _private_directory(self.root)
            identity = _witness_identity(self._file)
            with closing(sqlite3.connect(self._file.as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                if db.execute("PRAGMA main.journal_mode").fetchone()[0] != "delete":
                    raise ErasureAuthorityError("Unexpected erasure witness journal")
                with _read_snapshot(db):
                    state = self._load(db)
                    if state.pending is not None or state.head.checkpoint != expected:
                        raise ErasureAuthorityError("Erasure witness differs from the independently pinned latest head")
                    tail = (state.next_event - 1, "commit" if expected.sequence else "genesis", state.previous_mac)
                    if _tail(db) != tail or _witness_identity(self._file) != identity:
                        raise ErasureAuthorityError("The independent erasure witness changed while opening")
                    guard = ErasureReadGuard(db, self._file, state.head, identity, tail, _data_version(db))
                try:
                    yield guard
                finally:
                    guard._active = False
        except (OSError, sqlite3.Error):
            raise ErasureAuthorityError("The independent erasure witness could not be read") from None

    def enqueue(self, signed: AuthenticatedIntent) -> ErasureReceipt | None:
        intent = self._authenticate(signed)
        with self._write() as witness:
            state = self._load(witness)
            if prior := state.completed.get(intent.request_id):
                if prior[0] != signed:
                    raise ErasureAuthorityError("Erasure request ID was already used")
                return prior[1]
            if state.pending is not None:
                if state.pending.signed == signed:
                    return None
                raise ErasureAuthorityError("Another erasure must finish first")
            if intent.kind == "expiry-through" and intent.effective_at < state.head.expiry_through:
                raise ErasureAuthorityError("The expiry cutoff cannot move backward")
            if intent.after_sequence != state.head.checkpoint.sequence or state.next_event + 1 >= MAX_EVENTS:
                raise ErasureAuthorityError("Erasure intent has a stale predecessor or the witness is full")
            self._append(
                witness,
                state.next_event,
                "intent",
                state.previous_mac,
                {
                    "intent": json.loads(signed.body),
                    "signature": signed.mac.hex(),
                },
            )
        return None  # The intent is durable, not an erasure acknowledgment.

    @staticmethod
    def _marker(db: sqlite3.Connection) -> tuple | None:
        row = db.execute("SELECT lineage,sequence,intent_mac FROM private_vault_erasure_applied").fetchone()
        return tuple(row) if row is not None else None

    def _source(self, db: sqlite3.Connection) -> None:
        _private_directory(self.archive_root)
        main = next(row[2] for row in db.execute("PRAGMA database_list") if row[1] == "main")
        database = Path(main)
        if (
            not main
            or database.parent != self.archive_root
            or database.resolve() != database
            or not database.is_file()
            or db.in_transaction
            or not db.execute("PRAGMA foreign_keys").fetchone()[0]
            or db.execute("PRAGMA main.synchronous").fetchone()[0] not in (2, 3)  # FULL or EXTRA
            or db.execute("PRAGMA main.journal_mode").fetchone()[0] not in SOURCE_JOURNALS
        ):
            raise ErasureAuthorityError("A stopped, durable prototype archive is required")
        _require_prototype(db)

    def _objects(self, files: CiphertextFiles) -> Path:
        root = self.archive_root / OBJECTS
        if files.root != root:
            raise ErasureAuthorityError("The exact archive object directory is required")
        # A previously constructed CiphertextFiles does not prove that the path
        # is still canonical (a renamed or replaced directory must fail closed).
        _private_directory(root)
        return root

    def _independent_author_key(self, key: bytes) -> None:
        if not isinstance(key, bytes) or len(key) != 32 or hmac.compare_digest(self._key, key):
            raise ErasureAuthorityError("The author routing key must be separate from the witness key")

    @staticmethod
    @contextmanager
    def _authors(db: sqlite3.Connection, key: bytes) -> Iterator[AuthorLedger]:
        row_factory = db.row_factory
        db.row_factory = sqlite3.Row
        try:
            yield AuthorLedger(db, key)
        finally:
            db.row_factory = row_factory

    def bootstrap_stopped(self, source: sqlite3.Connection, *, author_key: bytes) -> None:
        """Explicit one-time initialization on a stopped archive at the author genesis only."""
        self._independent_author_key(author_key)
        self._source(source)
        with self._authors(source, author_key) as ledger:
            genesis = ledger.checkpoint()
            ledger.verify_checkpoint(genesis)
        if genesis.revision != 0 or source.execute("SELECT 1 FROM private_vault_records_v2 LIMIT 1").fetchone():
            raise ErasureAuthorityError("A new witness requires an empty archive at the author genesis")
        if self._marker(source) is None and not self._file.exists():
            fd = os.open(self._file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
            with self._write() as witness:
                witness.execute(EVENTS_SCHEMA)
                self._append(
                    witness, 0, "genesis", bytes(32), {"author": _author_wire(genesis), "lineage": self.lineage}
                )
            sync_directory(self.root)
            sync_directory(self.root.parent)
        with self.fence() as head:
            if head.checkpoint.sequence != 0 or head.author_checkpoint != genesis:
                raise ErasureAuthorityError("The witness is already bound to another archive state")
            marker = (self.lineage, 0, head.applied_mac)
            with source:
                source.execute("BEGIN IMMEDIATE")
                if self._marker(source) is None:
                    source.execute("INSERT INTO private_vault_erasure_applied VALUES (1,?,?,?)", marker)
                elif self._marker(source) != marker:
                    raise ErasureAuthorityError("The archive already has a different erasure witness")
            sync_directory(self.archive_root)

    def apply_stopped(
        self,
        signed: AuthenticatedIntent,
        source: sqlite3.Connection,
        files: CiphertextFiles,
        *,
        author_key: bytes,
        now: int,
    ) -> ErasureReceipt:
        """Return a receipt only after the actual source is current, even on an exact retry."""
        intent = self._authenticate(signed)
        self._independent_author_key(author_key)
        self._source(source)
        self._objects(files)
        if not positive_integer(now) or intent.effective_at > now:
            raise ErasureAuthorityError("A stopped archive and current clock are required")
        self.enqueue(signed)
        receipt = self.replay_stopped(
            source, files, author_key=author_key, now=now, expected_request_id=intent.request_id
        )
        if receipt is None:
            raise ErasureAuthorityError("The requested erasure was not acknowledged")
        return receipt

    def replay_stopped(
        self,
        source: sqlite3.Connection,
        files: CiphertextFiles,
        *,
        author_key: bytes,
        now: int,
        expected_request_id: str | None = None,
    ) -> ErasureReceipt | None:
        self._independent_author_key(author_key)
        self._source(source)
        self._objects(files)
        if not positive_integer(now):
            raise ErasureAuthorityError("A stopped archive and current clock are required")
        with self._write() as witness:
            state = self._load(witness)
            pending = state.pending
            if pending is None:
                _verify_author_history(source, state.head, author_key)
                completed = state.completed.get(expected_request_id) if expected_request_id is not None else None
                return completed[1] if completed is not None else None
            intent = pending.intent
            if expected_request_id is not None and intent.request_id != expected_request_id:
                raise ErasureAuthorityError("Another erasure must finish first")
            if intent.kind not in APPLIED_KINDS:
                raise ErasureAuthorityError("This erasure scope is not supported; restore is blocked")
            if intent.effective_at > now:
                raise ErasureAuthorityError("The erasure time is not current")
            sequence = state.head.checkpoint.sequence + 1
            marker = (self.lineage, sequence, pending.stamp)
            with source:
                source.execute("BEGIN IMMEDIATE")
                applied = self._marker(source)
                if applied != marker:
                    _verify_author_history(source, state.head, author_key)
                    if intent.kind == "expiry-through":
                        if intent.effective_at < state.head.expiry_through:
                            raise ErasureAuthorityError("The expiry cutoff cannot move backward")
                        source.execute(
                            "DELETE FROM private_vault_attachments WHERE expires_at<=?", (intent.effective_at,)
                        )
                        source.execute(
                            "DELETE FROM private_vault_records_v2 WHERE expires_at<=?", (intent.effective_at,)
                        )
                    else:
                        with self._authors(source, author_key) as ledger:
                            ledger.replay_exclusion(
                                intent.author, expected_revision=intent.author_revision, now=intent.effective_at
                            )
                    source.execute("UPDATE private_vault_erasure_applied SET lineage=?,sequence=?,intent_mac=?", marker)
                with self._authors(source, author_key) as ledger:
                    author = ledger.checkpoint()
                    if intent.author is not None and author != state.head.author_checkpoint:
                        if ledger.verify_erased(intent.author).revision != author.revision:
                            raise ErasureAuthorityError("The latest author decision is not the pending exclusion")
                expiry, exclusions = self._after(state.head, intent, author)
                evidence = self._head(sequence, pending.stamp, pending.stamp, author, expiry, exclusions)
                _verify_author_history(source, evidence, author_key)

            # FULL does not necessarily sync a DELETE journal's directory.
            # Make the archive commit durable before reaping unindexed objects.
            sync_directory(self.archive_root)
            attachments = _inventory(source).attachments
            objects = self._objects(files)
            files.reconcile_stopped(attachments)
            _entries(objects, {item.object_name for item in attachments})
            sync_directory(objects)
            head_mac = self._append(
                witness,
                state.next_event,
                "commit",
                state.previous_mac,
                {
                    "author": _author_wire(author),
                    "intent_mac": pending.stamp.hex(),
                },
            )
            receipt = ErasureReceipt(
                intent.request_id, ErasureCheckpoint(self.lineage, sequence, head_mac.hex(), "witness-v1")
            )
        return receipt  # Both independent commits and ciphertext reconciliation succeeded.
