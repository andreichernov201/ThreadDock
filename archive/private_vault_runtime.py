"""Attach an explicitly prepared Vault to the default ingress; never create or migrate a live store."""

import hashlib
import json
import os
import sqlite3
import stat
from dataclasses import replace
from pathlib import Path

from archive.intake import ArchiveWriteMode
from archive.private_vault_candidate import CandidateAssets, PrivateVaultCandidateWeb
from archive.private_vault_default import AUTHOR_RECONCILIATION, VAULT_STARTED, author_erasure_pending, legacy_cohort
from archive.private_vault_source import TelegramVaultSource
from prototypes.private_vault.attachment_store import CiphertextFiles
from prototypes.private_vault.author_policy import AuthorLedger
from prototypes.private_vault.backup import DATABASE, OBJECTS, VaultBackupError, _private_directory, _read_file
from prototypes.private_vault.erasure_authority import SQLiteErasureWitness
from prototypes.private_vault.intake_adapter import VaultIntakeBinding
from prototypes.private_vault.pilot_composition import PairedVaultPilot, PilotCohort, PinnedPilotHead

_FIELDS = {
    "archive_root",
    "witness_root",
    "checkpoint",
    "lineage",
    "author_key",
    "routing_key",
    "witness_key",
    "age",
    "age_sha256",
    "candidate_dir",
    "candidate_sha256",
    "bindings",
    "max_bytes",
    "quota_bytes",
}


def _absolute(value):
    if not isinstance(value, str):
        raise ValueError("Invalid prepared Vault location")
    path = Path(value)
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("Prepared Vault locations must be canonical")
    return path


def _raw(path, limit):
    _private_directory(path.parent)
    with _read_file(path) as source:
        return source.read(limit + 1)


def _key(value):
    result = _raw(_absolute(value), 32)
    if len(result) != 32:
        raise ValueError("Invalid prepared Vault key")
    return result


def _disjoint(paths):
    for i, path in enumerate(paths):
        if any(path.is_relative_to(other) or other.is_relative_to(path) for other in paths[i + 1 :]):
            raise ValueError("Prepared Vault storage and witness roots must be disjoint")


def _require_posix_storage():
    if os.name != "posix":
        raise ValueError("Prepared Vault requires POSIX file modes and ownership")


def _checked_db(path):
    metadata = path.lstat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_nlink != 1
        or stat.S_IMODE(metadata.st_mode) != 0o600
        or metadata.st_uid != os.getuid()
    ):
        raise ValueError("Invalid prepared ciphertext database")


def _read_profile(path, digest):
    raw = _raw(path, 64 * 1024)
    if len(raw) > 65536 or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("Prepared Vault profile pin mismatch")
    value = json.loads(raw)
    if not isinstance(value, dict) or set(value) != _FIELDS:
        raise ValueError("Invalid prepared Vault profile")
    return value


def require_author_exclusions(repository, database, author_key, head):
    row_factory = database.row_factory
    database.row_factory = sqlite3.Row
    try:
        ledger = AuthorLedger(database, author_key)
        witnessed = {item.policy_tag for item in head.exclusions}
        for row in repository.db.execute("SELECT sender_id FROM archive_author_optouts"):
            selected = ledger.exclusion(row[0])
            if selected.policy_tag not in witnessed:
                raise VaultBackupError("Independent author reconciliation is incomplete")
            ledger.verify_erased(selected)
    finally:
        database.row_factory = row_factory


def reconcile_author_exclusions_stopped(repository, database, author_key, witness, checkpoint):
    """Clear only the local protective fence after independently applied erasures are verified.

    Call with both writers stopped and the independently updated authenticated head.
    Never create or advance the witness, and never delete owners or other records here.
    """
    _require_posix_storage()
    _private_directory(witness.archive_root / OBJECTS)
    _checked_db(witness.archive_root / DATABASE)
    witness.require_archive_storage(database, CiphertextFiles(witness.archive_root / OBJECTS), author_key=author_key)
    with witness.fence(expected=PinnedPilotHead(checkpoint, witness)()) as head:
        head.require_marker(database)
        head.require_applied(database, author_key)
        require_author_exclusions(repository, database, author_key, head)
        with repository.db:
            repository.db.execute("DELETE FROM state WHERE key=?", (AUTHOR_RECONCILIATION,))


class PrivateVaultRuntime:
    def __init__(self, database, pilot, assets):
        self.database = database
        self.pairing = pilot.pairing
        self.candidate = PrivateVaultCandidateWeb(assets, pilot.views, pilot.attachments)

    def close(self):
        self.database.close()


def prepare_runtime(service, *, profile_path: str, profile_sha256: str):
    if not profile_path and not profile_sha256:
        return None
    if service.protected is None or service.settings.media_mode != "isolated":
        raise ValueError("Prepared Vault needs protected isolated Core")
    _require_posix_storage()
    profile_path = _absolute(profile_path)
    value = _read_profile(profile_path, profile_sha256)
    archive_root, witness_root, checkpoint = map(
        _absolute, (value["archive_root"], value["witness_root"], value["checkpoint"])
    )
    _private_directory(archive_root)
    _private_directory(witness_root)
    _private_directory(checkpoint.parent)
    _disjoint([service.settings.data_dir.resolve(), archive_root, witness_root, checkpoint.parent])
    key_paths = [_absolute(value[field]) for field in ("author_key", "routing_key", "witness_key")]
    if any(path.is_relative_to(archive_root) for path in [profile_path, *key_paths]):
        raise ValueError("Keep prepared routing and witness configuration outside the restorable root")
    keys = [_key(str(path)) for path in key_paths]
    if len(set(keys)) != 3:
        raise ValueError("Prepared Vault needs independent keys")
    author_key, routing_key, witness_key = keys
    age = _absolute(value["age"])
    if not age.is_file() or not os.access(age, os.X_OK):
        raise ValueError("Prepared age executable unavailable")
    with age.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != value["age_sha256"]:
            raise ValueError("Prepared age executable pin mismatch")
    assets = CandidateAssets.load(_absolute(value["candidate_dir"]), manifest_sha256=value["candidate_sha256"])
    cohort = legacy_cohort(service.repository.db)
    if cohort is None:
        raise ValueError("Initialize private-by-default routing before prepared Vault")
    bindings = {}
    if not isinstance(value["bindings"], list) or not 1 <= len(value["bindings"]) <= 512:
        raise ValueError("Invalid prepared owner scope")
    for item in value["bindings"]:
        if not isinstance(item, dict) or set(item) != {"owner_id", "connection_id", "chat_ids"}:
            raise ValueError("Invalid prepared owner scope")
        owner = item["owner_id"]
        chats = item["chat_ids"]
        if (
            type(owner) is not int
            or owner in bindings
            or not isinstance(chats, list)
            or not 1 <= len(chats) <= 512
            or not all(type(chat) is int for chat in chats)
            or len(set(chats)) != len(chats)
        ):
            raise ValueError("Invalid prepared owner scope")
        bindings[owner] = VaultIntakeBinding(item["connection_id"], frozenset(chats), None)
    selected = PilotCohort(bindings, legacy=cohort, scope_review=True)
    path = archive_root / DATABASE
    _checked_db(path)
    _private_directory(archive_root / OBJECTS)
    files = CiphertextFiles(archive_root / OBJECTS)
    source = TelegramVaultSource(service.bot)
    witness = SQLiteErasureWitness(witness_root, archive_root, lineage=value["lineage"], authority_key=witness_key)
    database = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=1)
    try:
        database.execute("PRAGMA foreign_keys=ON")
        database.execute("PRAGMA synchronous=FULL")
        with witness.read_guard(expected=PinnedPilotHead(checkpoint, witness)()) as guard:
            with guard.fence() as head:
                head.require_marker(database)
                head.require_applied(database, author_key)
                require_author_exclusions(service.repository, database, author_key, head)
        if author_erasure_pending(service.repository.db):
            raise VaultBackupError("Independent reconciliation remains pending")
        if (
            type(value["max_bytes"]) is not int
            or type(value["quota_bytes"]) is not int
            or not 0 < value["max_bytes"] <= 20 * 1024**2
            or not value["max_bytes"] <= value["quota_bytes"] <= 2 * 1024**3
        ):
            raise ValueError("Invalid prepared file budget")
        pilot = PairedVaultPilot(
            cohort=selected,
            database=database,
            files=files,
            witness=witness,
            checkpoint=checkpoint,
            author_key=author_key,
            routing_key=routing_key,
            age=age,
            source=source,
            max_bytes=value["max_bytes"],
            quota_bytes=value["quota_bytes"],
            scope_repository=service.repository,
        )
        runtime = PrivateVaultRuntime(database, pilot, assets)
        service.repository.database.set_state(VAULT_STARTED, "prepared")
        # Unprepared new owners are still private-paused, including if the profile omits them on restart.
        original_mode = service._ingress.mode_for

        def mode_for(owner_id):
            requested = original_mode(owner_id)
            if requested is None:
                return None
            if requested is ArchiveWriteMode.LEGACY:
                return pilot.ingress.mode_for(owner_id)  # Existing Vault owners cannot downgrade.
            return ArchiveWriteMode.VAULT

        service._ingress = replace(pilot.ingress, mode_for=mode_for, private_by_default=True)
        return runtime
    except BaseException:
        database.close()
        raise
