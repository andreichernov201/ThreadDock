"""Durable, separate erasure intent/receipt witness for the stopped synthetic vault."""

import hmac
import json
import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import AbstractContextManager, closing, contextmanager
from dataclasses import asdict, dataclass, replace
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
from prototypes.private_vault.durable_sqlite import has_durable_writes
from prototypes.private_vault.owner_erasure import (
    OWNER_RESET,
    AppliedVaultReset,
    OwnerVaultReset,
    apply_owner_reset,
    owner_reset_selection,
    require_hidden_cleanup_drained,
    require_vault_floor,
)
from prototypes.private_vault.record_erasure import (
    OWNER_RECORD_ERASURE,
    OwnerRecordErasure,
    apply_record_erasure,
    resolve_selection,
)

FORMAT = "threaddock.private-vault.erasure-intent.v1"
WITNESS_FILE = "erasure.sqlite3"
MAX_EVENTS = 32769
MAX_EVENT_BYTES = 96 * 1024
KINDS = {
    "author-optout",
    "author-optin",
    "expiry-through",
    "owner-delete",
    "account-delete",
    "chat-delete",
    "message-delete",
    "retention-reduce",
    OWNER_RESET,
    OWNER_RECORD_ERASURE,
}
APPLIED_KINDS = {"author-optin", "author-optout", "expiry-through", OWNER_RESET, OWNER_RECORD_ERASURE}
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
    owner_reset: OwnerVaultReset | None = None
    owner_records: OwnerRecordErasure | None = None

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
        if self.kind == OWNER_RESET:
            if type(self.owner_reset) is not OwnerVaultReset:
                raise ErasureAuthorityError("A scoped owner erasure is required")
            _ = self.owner_reset.next_epoch
        elif self.owner_reset is not None:
            raise ErasureAuthorityError("Unexpected owner erasure scope")
        if self.kind == OWNER_RECORD_ERASURE:
            if type(self.owner_records) is not OwnerRecordErasure:
                raise ErasureAuthorityError("A selected owner erasure is required")
        elif self.owner_records is not None:
            raise ErasureAuthorityError("Unexpected selected owner erasure")
        if self.kind in {"author-optout", "author-optin"}:
            if (
                not isinstance(self.author, AuthorExclusion)
                or type(self.author_revision) is not int
                or not 0 <= self.author_revision < 2**53
                or self.scope_id is not None
            ):
                raise ErasureAuthorityError("Invalid author erasure intent")
        elif self.author is not None or self.author_revision is not None:
            raise ErasureAuthorityError("Unexpected author erasure scope")
        elif self.kind in ("expiry-through", OWNER_RESET, OWNER_RECORD_ERASURE):
            if self.scope_id is not None:
                raise ErasureAuthorityError("Unexpected erasure scope")
        elif not isinstance(self.scope_id, str) or not OPAQUE_ID.fullmatch(self.scope_id):
            raise ErasureAuthorityError("An opaque erasure scope is required")

    @property
    def owner_scope(self) -> OwnerVaultReset | None:
        return self.owner_reset if self.owner_records is None else self.owner_records.scope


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
class _ReservedOwnerErasure:
    intent: ErasureIntent
    signed: AuthenticatedIntent

    @property
    def vault_id(self) -> str:
        scope = self.intent.owner_scope
        if scope is None:
            raise ErasureAuthorityError("An owner erasure reservation must be scoped")
        return scope.vault_id

    def install(self, source: sqlite3.Connection) -> None:
        source.execute(
            "INSERT INTO private_vault_clear_pending VALUES (1,?,?,?,?)",
            (self.vault_id, self.intent.request_id, self.signed.body, self.signed.mac),
        )

    def remove(self, source: sqlite3.Connection) -> None:
        removed = source.execute(
            "DELETE FROM private_vault_clear_pending WHERE vault_id=? AND request_id=? AND body=? AND mac=?",
            (self.vault_id, self.intent.request_id, self.signed.body, self.signed.mac),
        )
        if removed.rowcount != 1:
            raise ErasureAuthorityError("The owner clear reservation differs from the witness")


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
        value = {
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
        if intent.owner_reset is not None:
            value["owner_reset"] = asdict(intent.owner_reset)
        if intent.owner_records is not None:
            value["owner_records"] = asdict(intent.owner_records)
        return _json(value)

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
            reset = OwnerVaultReset(**values.pop("owner_reset")) if "owner_reset" in values else None
            records = OwnerRecordErasure.from_wire(values.pop("owner_records")) if "owner_records" in values else None
            intent = ErasureIntent(**values, author=author, owner_reset=reset, owner_records=records)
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
    def _after(
        head: AuthoritativeErasureHead, intent: ErasureIntent, author: AuthorCheckpoint
    ) -> AuthoritativeErasureHead:
        if intent.kind == OWNER_RESET and intent.owner_reset is not None:
            selection = intent.owner_reset
            prior = head.reset_for(selection.vault_id)
            if author != head.author_checkpoint or (
                prior is not None
                and (
                    selection.consent_epoch < prior.selection.next_epoch
                    or intent.effective_at < prior.effective_at
                    or replace(selection, consent_epoch=prior.selection.consent_epoch) != prior.selection
                )
            ):
                raise ErasureAuthorityError("Owner erasure would roll back the vault generation")
            resets = {item.selection.vault_id: item for item in head.vault_resets}
            resets[selection.vault_id] = AppliedVaultReset(selection, intent.effective_at)
            return replace(head, vault_resets=tuple(resets.values()))
        if intent.kind == OWNER_RECORD_ERASURE and intent.owner_records is not None:
            erasure = intent.owner_records
            prior = head.reset_for(erasure.vault_id)
            if author != head.author_checkpoint or (
                prior is not None
                and (
                    erasure.scope.consent_epoch < prior.selection.next_epoch
                    or intent.effective_at < prior.effective_at
                    or replace(erasure.scope, consent_epoch=prior.selection.consent_epoch) != prior.selection
                )
            ):
                raise ErasureAuthorityError("Record erasure would roll back the owner scope")
            return replace(head, record_erasures=(*head.record_erasures, erasure))
        if intent.kind == "expiry-through":
            if author != head.author_checkpoint or intent.effective_at < head.expiry_through:
                raise ErasureAuthorityError("Erasure expiry would move backward or change author history")
            return replace(head, expiry_through=intent.effective_at)
        if intent.kind == "author-optin" and intent.author is not None:
            remaining = tuple(s for s in head.exclusions if s.policy_tag != intent.author.policy_tag)
            if len(remaining) == len(head.exclusions) or author.revision != head.author_checkpoint.revision + 1:
                raise ErasureAuthorityError("Missing witnessed author exclusion")
            return replace(head, author_checkpoint=author, exclusions=remaining)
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
            return replace(head, author_checkpoint=author, exclusions=tuple(scopes.values()))
        raise ErasureAuthorityError("This erasure scope is not supported; restore is blocked")

    def _advance(
        self,
        head: AuthoritativeErasureHead,
        pending: _Pending,
        author: AuthorCheckpoint,
        mac: bytes,
    ) -> AuthoritativeErasureHead:
        return replace(
            self._after(head, pending.intent, author),
            checkpoint=ErasureCheckpoint(self.lineage, head.checkpoint.sequence + 1, mac.hex(), "witness-v1"),
            applied_mac=pending.stamp,
        )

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
                    head = self._advance(head, pending, author, mac)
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
        if intent.owner_scope is not None:
            raise ErasureAuthorityError("Owner erasure requires a durable owner reservation")
        with self._write() as witness:
            return self._enqueue(witness, self._load(witness), intent, signed)

    def request_owner_reset(
        self,
        source: sqlite3.Connection,
        files: CiphertextFiles,
        *,
        expected: ErasureCheckpoint,
        selection: OwnerVaultReset,
        owner_id: int,
        request_id: str,
        author_key: bytes,
        now: int,
    ) -> None:
        intent = ErasureIntent(request_id, expected.sequence, OWNER_RESET, now, owner_reset=selection)
        self._request_owner_erasure(source, files, intent, expected=expected, owner_id=owner_id, author_key=author_key)

    def request_owner_records(
        self,
        source: sqlite3.Connection,
        files: CiphertextFiles,
        *,
        expected: ErasureCheckpoint,
        selection: OwnerRecordErasure,
        owner_id: int,
        request_id: str,
        author_key: bytes,
        now: int,
    ) -> None:
        intent = ErasureIntent(request_id, expected.sequence, OWNER_RECORD_ERASURE, now, owner_records=selection)
        self._request_owner_erasure(source, files, intent, expected=expected, owner_id=owner_id, author_key=author_key)

    def _request_owner_erasure(
        self,
        source: sqlite3.Connection,
        files: CiphertextFiles,
        intent: ErasureIntent,
        *,
        expected: ErasureCheckpoint,
        owner_id: int,
        author_key: bytes,
    ) -> None:
        self._independent_author_key(author_key)
        self._source(source)
        self._objects(files)
        with self._write() as witness:
            state = self._load(witness)
            if state.pending is not None or state.head.checkpoint != expected:
                raise ErasureAuthorityError("The erasure witness changed before owner confirmation")
            if intent.request_id in state.completed or state.next_event + 1 >= MAX_EVENTS:
                raise ErasureAuthorityError("The owner erasure ID is in use or the witness is full")
            files.require_no_unowned_stages()
            reservation = _ReservedOwnerErasure(intent, self.sign(intent))
            if len(reservation.signed.body) > MAX_EVENT_BYTES - 1024:
                raise ErasureAuthorityError("The owner erasure selection is too large")
            # Freeze writes before the independent witness commit. If the
            # process stops between commits, replay has the exact signed intent.
            with source:
                source.execute("BEGIN IMMEDIATE")
                require_hidden_cleanup_drained(source)
                state.head.require_marker(source)
                if (
                    self._reserved_owner(source) is not None
                    or owner_reset_selection(source, owner_id, author_key) != intent.owner_scope
                ):
                    raise ErasureAuthorityError("The confirmed vault no longer belongs to this owner and generation")
                if selected := intent.owner_records:
                    if resolve_selection(source, selected) != selected:
                        raise ErasureAuthorityError("The confirmed private erasure selection has changed")
                reservation.install(source)
            sync_directory(self.archive_root)
            self._enqueue(witness, state, intent, reservation.signed)

    def _enqueue(
        self, witness: sqlite3.Connection, state: _State, intent: ErasureIntent, signed: AuthenticatedIntent
    ) -> ErasureReceipt | None:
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

    def _reserved_owner(self, source: sqlite3.Connection) -> _ReservedOwnerErasure | None:
        row = source.execute("SELECT vault_id,request_id,body,mac FROM private_vault_clear_pending").fetchone()
        if row is None:
            return None
        vault_id, request, body, mac = row
        signed = AuthenticatedIntent(body, mac)
        intent = self._authenticate(signed)
        reservation = _ReservedOwnerErasure(intent, signed)
        if (reservation.vault_id, intent.request_id) != (vault_id, request):
            raise ErasureAuthorityError("The owner erasure reservation is not authentic")
        return reservation

    @staticmethod
    def _marker(db: sqlite3.Connection) -> tuple | None:
        row = db.execute("SELECT lineage,sequence,intent_mac FROM private_vault_erasure_applied").fetchone()
        return tuple(row) if row is not None else None

    def require_archive_storage(self, db: sqlite3.Connection, files: CiphertextFiles, *, author_key: bytes) -> None:
        """Check the stopped durable store and exact object directory before composing the pilot."""
        self._independent_author_key(author_key)
        self._source(db)
        self._objects(files)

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
            or not has_durable_writes(db)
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
        with self._write() as witness:
            if intent.owner_scope is not None or self._reserved_owner(source) is not None:
                raise ErasureAuthorityError("The reserved owner erasure must finish first")
            require_hidden_cleanup_drained(source)
            self._enqueue(witness, self._load(witness), intent, signed)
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
        self._witness_owner_reservation(source, expected_request_id)
        receipt = self._replay(source, files, author_key=author_key, now=now, expected_request_id=expected_request_id)
        if receipt is not None:
            self._release_owner_reservation(source, receipt, author_key=author_key)
        return receipt

    def _witness_owner_reservation(self, source: sqlite3.Connection, expected_request_id: str | None) -> None:
        if self._reserved_owner(source) is None:
            return
        with self._write() as witness:
            reservation = self._reserved_owner(source)
            if reservation is None:
                return
            state = self._load(witness)
            request = reservation.intent.request_id
            if expected_request_id is not None and expected_request_id != request:
                raise ErasureAuthorityError("The reserved owner clear must finish first")
            if state.pending is None and request not in state.completed:
                require_hidden_cleanup_drained(source)
                state.head.require_marker(source)
                self._enqueue(witness, state, reservation.intent, reservation.signed)
        # Exit and durably commit any recovered intent before the source is touched by replay.

    def _release_owner_reservation(
        self, source: sqlite3.Connection, receipt: ErasureReceipt, *, author_key: bytes
    ) -> None:
        reservation = self._reserved_owner(source)
        if reservation is None or reservation.intent.request_id != receipt.request_id:
            return
        with self._write() as witness:
            state = self._load(witness)
            if state.pending is not None or state.completed.get(receipt.request_id) != (reservation.signed, receipt):
                raise ErasureAuthorityError("The owner clear does not have a durable acknowledgment")
            with source:
                source.execute("BEGIN IMMEDIATE")
                state.head.require_marker(source)
                if selection := reservation.intent.owner_reset:
                    reset = AppliedVaultReset(selection, reservation.intent.effective_at)
                    require_vault_floor(source, reset, author_key=author_key, just_cleared=True)
                else:
                    _verify_author_history(source, state.head, author_key)
                reservation.remove(source)
            sync_directory(self.archive_root)

    def _replay(
        self,
        source: sqlite3.Connection,
        files: CiphertextFiles,
        *,
        author_key: bytes,
        now: int,
        expected_request_id: str | None,
    ) -> ErasureReceipt | None:
        with self._write() as witness:
            state = self._load(witness)
            reservation = self._reserved_owner(source)
            if reservation is not None:
                request = reservation.intent.request_id
                if expected_request_id is not None and expected_request_id != request:
                    raise ErasureAuthorityError("The reserved owner clear must finish first")
                expected_request_id = request
                if state.pending is None and request not in state.completed:
                    raise ErasureAuthorityError("The owner clear reservation is not yet independently witnessed")
                if state.pending is not None and state.pending.signed != reservation.signed:
                    raise ErasureAuthorityError("The owner clear reservation differs from the pending witness")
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
            require_hidden_cleanup_drained(source)
            if intent.owner_scope is not None:
                if reservation is None:
                    raise ErasureAuthorityError("The signed owner erasure has no durable write reservation")
                files.require_no_unowned_stages()
            sequence = state.head.checkpoint.sequence + 1
            marker = (self.lineage, sequence, pending.stamp)
            selected = intent.owner_records
            receipts = (
                () if selected is None else tuple((item.record_id, item.receipt) for item in selected.attachments)
            )
            if selected is not None and self._marker(source) != marker:
                files.selected_stopped(selected.vault_id, receipts, unlink=False)
            with source:
                source.execute("BEGIN IMMEDIATE")
                applied = self._marker(source)
                if applied != marker:
                    _verify_author_history(source, state.head, author_key)
                    if intent.kind == "expiry-through":
                        if intent.effective_at < state.head.expiry_through:
                            raise ErasureAuthorityError("The expiry cutoff cannot move backward")
                        from prototypes.private_vault.timeline_index import before_attachment_erasure

                        before_attachment_erasure(source, expires_through=intent.effective_at)
                        source.execute(
                            "DELETE FROM private_vault_attachments WHERE expires_at<=?", (intent.effective_at,)
                        )
                        source.execute(
                            "DELETE FROM private_vault_records_v2 WHERE expires_at<=?", (intent.effective_at,)
                        )
                    elif reservation is not None:
                        # Only this transaction removes the fence, then reinstates it before commit.
                        require_hidden_cleanup_drained(source)
                        reservation.remove(source)
                        if selected is not None:
                            apply_record_erasure(source, selected, author_key=author_key)
                        else:
                            apply_owner_reset(
                                source, intent.owner_reset, author_key=author_key, now=intent.effective_at
                            )
                        reservation.install(source)
                    else:
                        with self._authors(source, author_key) as ledger:
                            replay = ledger.replay_optin if intent.kind == "author-optin" else ledger.replay_exclusion
                            replay(intent.author, expected_revision=intent.author_revision, now=intent.effective_at)
                    source.execute("UPDATE private_vault_erasure_applied SET lineage=?,sequence=?,intent_mac=?", marker)
                with self._authors(source, author_key) as ledger:
                    author = ledger.checkpoint()
                    if intent.author is not None and author != state.head.author_checkpoint:
                        verify = ledger.verify_optin if intent.kind == "author-optin" else ledger.verify_erased
                        if verify(intent.author).revision != author.revision:
                            raise ErasureAuthorityError("The latest author decision is not the pending exclusion")
                evidence = self._advance(state.head, pending, author, pending.stamp)
                _verify_author_history(source, evidence, author_key)
                if intent.owner_reset is not None:
                    require_vault_floor(
                        source,
                        AppliedVaultReset(intent.owner_reset, intent.effective_at),
                        author_key=author_key,
                        just_cleared=True,
                    )

            # FULL does not necessarily sync a DELETE journal's directory.
            # Make the archive commit durable before reaping unindexed objects.
            sync_directory(self.archive_root)
            attachments = _inventory(source).attachments
            objects = self._objects(files)
            if selected is not None:
                for attachment in attachments:
                    files.verify(attachment)
                files.selected_stopped(selected.vault_id, receipts, unlink=True)
            elif intent.owner_reset is None:
                files.reconcile_stopped(attachments)
                _entries(objects, {item.object_name for item in attachments})
            else:
                vault_id = intent.owner_reset.vault_id
                files.reconcile_stopped(attachments, vault_id=vault_id)
                files.require_no_vault_objects(vault_id)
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
