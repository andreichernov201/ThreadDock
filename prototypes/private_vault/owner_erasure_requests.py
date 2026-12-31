"""Volatile owner confirmation for durable stopped vault erasure."""

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace
from uuid import uuid4

from archive.private_vault_enrollment import VaultAccessDenied, VerifiedVaultSession
from archive.private_vault_owner_erasure_http import ClearVaultConfirmation, ClearVaultContext
from archive.private_vault_record_erasure_http import RecordErasureConfirmation
from prototypes.private_vault.attachment_store import CiphertextFiles
from prototypes.private_vault.backup import ErasureCheckpoint
from prototypes.private_vault.erasure_authority import SQLiteErasureWitness
from prototypes.private_vault.owner_erasure import (
    OwnerVaultReset,
    owner_reset_selection,
    require_hidden_cleanup_drained,
)
from prototypes.private_vault.record_erasure import OwnerRecordErasure, resolve_attachment, resolve_records

CONFIRM_SECONDS = 90
MAX_CONFIRMATIONS = 64


@dataclass(frozen=True, slots=True, repr=False)
class _Plan:
    actor: VerifiedVaultSession
    expires_at: int
    expected: ErasureCheckpoint
    selection: OwnerVaultReset | OwnerRecordErasure
    operation_id: str
    requested: bool = False


class StoppedOwnerErasureRequests:
    """Only records an intent; an explicitly stopped replay performs erasure."""

    def __init__(
        self,
        source: sqlite3.Connection,
        files: CiphertextFiles,
        witness: SQLiteErasureWitness,
        *,
        author_key: bytes,
        expected_erasure: Callable[[], ErasureCheckpoint],
    ):
        self._source, self._files, self._witness = source, files, witness
        self._author_key, self._expected = author_key, expected_erasure
        self._plans: dict[str, _Plan] = {}

    def prepare(self, actor: VerifiedVaultSession, context: ClearVaultContext, *, now: int) -> ClearVaultConfirmation:
        token, plan = self._prepare(actor, context, requested=None, now=now)
        return ClearVaultConfirmation(token, plan.expires_at)

    def prepare_records(
        self, actor: VerifiedVaultSession, context: ClearVaultContext, records: tuple[str, ...], *, now: int
    ) -> RecordErasureConfirmation:
        token, plan = self._prepare(actor, context, requested=records, now=now)
        selection = plan.selection
        if not isinstance(selection, OwnerRecordErasure):
            raise VaultAccessDenied("Missing record erasure confirmation")
        return RecordErasureConfirmation(token, plan.expires_at, len(selection.records), len(selection.attachments))

    def prepare_attachment(
        self,
        actor: VerifiedVaultSession,
        context: ClearVaultContext,
        attachment: str,
        *,
        remove_empty_record: bool,
        now: int,
    ) -> RecordErasureConfirmation:
        token, plan = self._prepare(
            actor, context, requested=None, attachment=attachment, remove_empty_record=remove_empty_record, now=now
        )
        selection = plan.selection
        if not isinstance(selection, OwnerRecordErasure) or not selection.attachment_selection:
            raise VaultAccessDenied("Missing attachment erasure confirmation")
        return RecordErasureConfirmation(token, plan.expires_at, len(selection.records), len(selection.attachments))

    def _prepare(
        self,
        actor: VerifiedVaultSession,
        context: ClearVaultContext,
        *,
        requested: tuple[str, ...] | None,
        now: int,
        attachment: str | None = None,
        remove_empty_record: bool = False,
    ) -> tuple[str, _Plan]:
        actor.require_current(now)
        self._plans = {token: plan for token, plan in self._plans.items() if plan.expires_at > now}
        if len(self._plans) >= MAX_CONFIRMATIONS or self._source.in_transaction:
            raise VaultAccessDenied("Owner erasure confirmation is unavailable")
        try:
            with self._witness.fence(expected=self._pinned_head()) as verified:
                verified.require_marker(self._source)
                require_hidden_cleanup_drained(self._source)
                target = owner_reset_selection(self._source, actor.owner_id, self._author_key)
                if (target.vault_id, target.key_epoch, target.consent_epoch) != (
                    context.vault_id,
                    context.key_epoch,
                    context.consent_epoch,
                ):
                    raise VaultAccessDenied("The selected owner vault has changed")
                if attachment is not None:
                    selection = resolve_attachment(
                        self._source, target, attachment, remove_empty_record=remove_empty_record
                    )
                else:
                    selection = target if requested is None else resolve_records(self._source, target, requested)
        except (OSError, ValueError, sqlite3.Error):
            raise VaultAccessDenied("Owner erasure confirmation is unavailable") from None
        token = uuid4().hex
        expires = min(actor.expires_at, now + CONFIRM_SECONDS)
        self._plans[token] = plan = _Plan(actor, expires, verified.checkpoint, selection, uuid4().hex)
        return token, plan

    def confirm(self, actor: VerifiedVaultSession, confirmation: str, *, now: int) -> str:
        return self._confirm(actor, confirmation, OwnerVaultReset, now=now)

    def confirm_records(self, actor: VerifiedVaultSession, confirmation: str, *, now: int) -> str:
        return self._confirm(actor, confirmation, OwnerRecordErasure, now=now)

    def confirm_attachment(self, actor: VerifiedVaultSession, confirmation: str, *, now: int) -> str:
        return self._confirm(actor, confirmation, OwnerRecordErasure, now=now, attachment_selection=True)

    def _confirm(
        self,
        actor: VerifiedVaultSession,
        confirmation: str,
        selection_type: type[OwnerVaultReset] | type[OwnerRecordErasure],
        *,
        now: int,
        attachment_selection: bool = False,
    ) -> str:
        actor.require_current(now)
        plan = self._plans.get(confirmation)
        if (
            plan is None
            or plan.expires_at <= now
            or type(plan.selection) is not selection_type
            or (
                isinstance(plan.selection, OwnerRecordErasure)
                and plan.selection.attachment_selection != attachment_selection
            )
            or plan.actor.owner_id != actor.owner_id
            or plan.actor.session_hash != actor.session_hash
        ):
            raise VaultAccessDenied("The owner erasure confirmation is not current")
        if plan.requested:
            return plan.operation_id
        try:
            if plan.expected != self._pinned_head():
                raise VaultAccessDenied("The erasure witness changed before owner confirmation")
            request = (
                self._witness.request_owner_records
                if isinstance(plan.selection, OwnerRecordErasure)
                else self._witness.request_owner_reset
            )
            request(
                self._source,
                self._files,
                expected=plan.expected,
                selection=plan.selection,
                owner_id=actor.owner_id,
                request_id=plan.operation_id,
                author_key=self._author_key,
                now=now,
            )
        except (OSError, ValueError, sqlite3.Error):
            raise VaultAccessDenied("Owner erasure confirmation is unavailable") from None
        self._plans[confirmation] = replace(plan, requested=True)
        return plan.operation_id

    def _pinned_head(self) -> ErasureCheckpoint:
        expected = self._expected()
        if type(expected) is not ErasureCheckpoint or expected.authority != "witness-v1":
            raise VaultAccessDenied("An independently pinned erasure witness is required")
        return expected
