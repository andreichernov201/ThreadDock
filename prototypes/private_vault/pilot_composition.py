"""Compose the paired archive for the isolated, synthetic owner pilot only."""

import json
import sqlite3
import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from pathlib import Path
from types import MappingProxyType

from archive.intake import ArchiveIngressRouting, ArchiveWriteMode, VaultCaptureDenied
from archive.private_vault_candidate import CandidateAssets, PrivateVaultCandidateWeb
from archive.private_vault_default import author_erasure_pending, routing_policy_current
from archive.private_vault_enrollment import VaultAccessDenied
from archive.private_vault_paired_http import PairedPrivateVaultWeb
from archive.private_vault_pairs import PairedVaultEnrollment
from archive.private_vault_scope import PrivateScopeReview
from archive.web import create_web_app
from prototypes.private_vault.age_sealer import AgeSealer
from prototypes.private_vault.attachment_read_adapter import SQLiteCiphertextAttachments
from prototypes.private_vault.attachment_store import CiphertextFiles
from prototypes.private_vault.backup import ErasureCheckpoint, VaultBackupError, _private_directory, _read_file
from prototypes.private_vault.erasure_authority import SQLiteErasureWitness
from prototypes.private_vault.intake_adapter import PairedVaultIntake, VaultAttachmentSource, VaultIntakeBinding
from prototypes.private_vault.sqlite_store import SQLiteVaultStore
from prototypes.private_vault.timeline_read_adapter import SQLiteManagedCiphertextHistory
from prototypes.private_vault.timeline_store import SQLiteCiphertextHistory, current_erasure


def _user_id(value: object) -> bool:
    return type(value) is int and 0 < value < 2**52


class PilotCohort:
    """No implicit legacy cohort: an unknown account uses neither archive."""

    def __init__(
        self, bindings: Mapping[int, VaultIntakeBinding], *, legacy: frozenset[int], scope_review: bool = False
    ):
        private = dict(bindings)
        if (
            not private
            or not isinstance(legacy, frozenset)
            or not all(_user_id(owner) for owner in (*private, *legacy))
            or not legacy.isdisjoint(private)
        ):
            raise ValueError("The pilot needs distinct, explicitly selected test accounts")
        for binding in private.values():
            if (
                not isinstance(binding, VaultIntakeBinding)
                or not isinstance(binding.connection_id, str)
                or not 1 <= len(binding.connection_id) <= 256
                or not isinstance(binding.chat_ids, frozenset)
                or not binding.chat_ids
                or not all(_user_id(chat) for chat in binding.chat_ids)
                or not (
                    binding.consent_epoch is None
                    if scope_review
                    else type(binding.consent_epoch) is int and binding.consent_epoch >= 1
                )
            ):
                raise ValueError("The pilot needs a specific private chat, connection and consent generation")
        if len({binding.connection_id for binding in private.values()}) != len(private):
            raise ValueError("A pilot connection cannot belong to two owners")
        self.bindings = MappingProxyType(private)
        self.scope_review = scope_review
        self._legacy = legacy

    def mode_for(self, owner_id: int) -> ArchiveWriteMode | None:
        if _user_id(owner_id):
            if owner_id in self.bindings:
                return ArchiveWriteMode.VAULT
            if owner_id in self._legacy:
                return ArchiveWriteMode.LEGACY
        return None


class PinnedPilotHead:
    """Read the operator's last receipt, never infer or refresh it from the two databases."""

    def __init__(self, path: Path, witness: SQLiteErasureWitness):
        parent = path.parent
        _private_directory(parent)
        if any(
            parent.is_relative_to(root) or root.is_relative_to(parent) for root in (witness.root, witness.archive_root)
        ):
            raise ValueError("Keep the pilot checkpoint outside the archive and witness roots")
        self._path, self._lineage = path, witness.lineage

    def __call__(self) -> ErasureCheckpoint:
        try:
            _private_directory(self._path.parent)
            with _read_file(self._path) as source:
                raw = source.read(513)
            if not 0 < len(raw) <= 512:
                raise ValueError
            head = ErasureCheckpoint(**json.loads(raw))
            if head.authority != "witness-v1" or head.lineage != self._lineage:
                raise ValueError
            return head
        except (OSError, TypeError, ValueError, RecursionError):
            raise VaultBackupError("The independently pinned pilot checkpoint is unavailable") from None


class _PilotAdmission:
    def __init__(self, db, author_key, witness, expected):
        self.db, self.author_key, self.witness, self.expected = db, author_key, witness, expected
        self._verified = None

    @contextmanager
    def open(self):
        with self.witness.read_guard(expected=self.expected()) as guard:
            with current_erasure(guard, self.expected) as head:
                head.require_marker(self.db)
                if self._verified != head.checkpoint:
                    head.require_applied(self.db, self.author_key)
                    self._verified = head.checkpoint
            yield guard

    def guard_write(self, operation, scope=None, *, account=False):
        async def write(item, authorize):
            try:
                with self.open() as guard:

                    def current(*args):
                        authorize(*args)
                        if scope is not None:
                            scope.require_capture(item)
                        with current_erasure(guard, self.expected) as head:
                            head.require_marker(self.db)

                    return await operation(item, current)
            except (VaultBackupError, sqlite3.Error):
                if account:
                    raise
                raise VaultCaptureDenied("The pilot erasure state is unavailable") from None
            except VaultAccessDenied:
                raise VaultCaptureDenied("Private archive access changed") from None

        return write


class PairedVaultPilot:
    """Use one cohort and one independently pinned witness for ingress, pairing, search and media."""

    def __init__(
        self,
        *,
        cohort: PilotCohort,
        database: sqlite3.Connection,
        files: CiphertextFiles,
        witness: SQLiteErasureWitness,
        checkpoint: Path,
        author_key: bytes,
        routing_key: bytes,
        age: Path,
        source: VaultAttachmentSource,
        max_bytes: int,
        quota_bytes: int,
        permits: Callable[[int, str, int], bool] | None = None,
        clock: Callable[[], int] = lambda: int(time.time()),
        scope_repository=None,
    ):
        from prototypes.private_vault.hpke_sealer import HpkeSealer

        if cohort.scope_review != (scope_repository is not None):
            raise ValueError("Exact owner scope review is required for dynamic consent")
        witness.require_archive_storage(database, files, author_key=author_key)
        expected = PinnedPilotHead(checkpoint, witness)
        admission = _PilotAdmission(database, author_key, witness, expected)
        with admission.open():
            pass  # An unprepared, restored or stale database cannot start this composition.

        def check_local(owner_id: int) -> None:
            if scope_repository is not None:
                policy_current = routing_policy_current(scope_repository.db, cohort._legacy)
                if not policy_current or author_erasure_pending(scope_repository.db):
                    raise VaultAccessDenied("Private routing policy or author erasure state is unavailable")
            if cohort.mode_for(owner_id) is not ArchiveWriteMode.VAULT:
                raise VaultAccessDenied("This account is outside the private pilot")

        def admit(owner_id: int) -> None:
            check_local(owner_id)
            try:
                with admission.open():
                    pass
            except (VaultAccessDenied, VaultBackupError, sqlite3.Error):
                raise VaultAccessDenied("The pilot erasure state is unavailable") from None

        store = SQLiteVaultStore(database, author_key=author_key)
        record, attachment = HpkeSealer(), AgeSealer(age)
        scope = (
            PrivateScopeReview(scope_repository, cohort.bindings, routing_key, store)
            if scope_repository is not None
            else None
        )
        intake = PairedVaultIntake(
            store,
            record,
            cohort.bindings,
            routing_key,
            source=source,
            files=files,
            attachment_sealer=attachment,
            max_bytes=max_bytes,
            quota_bytes=quota_bytes,
            clock=clock,
            scope_guard=scope.require_capture if scope is not None else None,
        )

        intake.permits = permits

        async def resume(authorization):
            return await intake.resume_media(admission, authorization)

        self.resume_media = resume

        def mode_for(owner_id: int) -> ArchiveWriteMode | None:
            mode = cohort.mode_for(owner_id)
            if mode is ArchiveWriteMode.LEGACY and store.paired_status(owner_id) is not None:
                return None  # A changed cohort cannot send an existing Vault owner to legacy storage.
            return mode

        def connection_changed(owner_id):
            intake.connection_changed(owner_id)
            if scope is not None:
                scope.invalidate(owner_id)

        self.ingress = ArchiveIngressRouting(
            mode_for,
            admission.guard_write(intake, scope, account=permits is not None),
            write_vault_media=admission.guard_write(intake.capture_media, scope, account=permits is not None),
            delete_vault=admission.guard_write(intake.delete, scope, account=permits is not None),
            invalidate_vault_author=intake.author_policy_changed,
            invalidate_vault_connection=connection_changed,
        )
        self.pairing = PairedPrivateVaultWeb(
            PairedVaultEnrollment(store, record, attachment), admit=admit, scope_review=scope, recheck=check_local
        )
        history = SQLiteCiphertextHistory(database, author_key=author_key)
        self.views = SQLiteManagedCiphertextHistory(history, witness=witness, expected_erasure=expected)
        self.attachments = SQLiteCiphertextAttachments(
            history,
            files,
            witness=witness,
            expected_erasure=expected,
            thumbnail_quota=quota_bytes if permits is not None else None,
        )

    def web_app(self, archive, *, assets: CandidateAssets):
        return create_web_app(
            archive,
            paired_vault=self.pairing,
            vault_candidate=PrivateVaultCandidateWeb(assets, self.views, self.attachments),
        )
