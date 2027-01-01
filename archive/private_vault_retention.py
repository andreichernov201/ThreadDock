"""Visibility metadata for live capture; content and source IDs stay in the envelope."""

from dataclasses import dataclass, field
from typing import Literal

from archive.private_vault import OPAQUE_ID, RecordRef, positive_integer

CONTEXT_SECONDS = 72 * 60 * 60
MAX_HISTORY_POSITION = (1 << 31) - 1
HistoryKind = Literal["initial", "edit", "deleted"]
MIB = 1 << 20


class HiddenContextFull(RuntimeError):
    """The selected vault has no room for more unretained context."""


@dataclass(frozen=True, slots=True)
class HiddenContextBudget:
    per_vault_objects: int = 8192
    per_vault_bytes: int = 256 * MIB
    all_vaults_objects: int = 32768
    all_vaults_bytes: int = 1024 * MIB

    def __post_init__(self) -> None:
        if (
            not all(
                positive_integer(n)
                for n in (self.per_vault_objects, self.per_vault_bytes, self.all_vaults_objects, self.all_vaults_bytes)
            )
            or self.per_vault_objects > self.all_vaults_objects
            or self.per_vault_bytes > self.all_vaults_bytes
        ):
            raise ValueError("Invalid hidden private capture budget")


@dataclass(frozen=True, slots=True)
class CaptureHistoryHead:
    ref: RecordRef
    sent_at: int
    changed_at: int
    kind: HistoryKind
    position: int
    author_tag: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class CaptureHistoryChange:
    route_id: str
    sent_at: int
    changed_at: int
    context_until: int
    kind: HistoryKind
    previous: CaptureHistoryHead | None
    retain_initial: bool = False
    proof: bytes | None = field(default=None, repr=False)
    sequence: int | None = None

    @property
    def position(self) -> int:
        return 1 if self.previous is None else self.previous.position + 1

    def __post_init__(self) -> None:
        if (
            not isinstance(self.route_id, str)
            or not OPAQUE_ID.fullmatch(self.route_id)
            or not all(positive_integer(n) for n in (self.sent_at, self.changed_at, self.context_until))
            or not self.sent_at <= self.changed_at
            or self.context_until <= self.sent_at
            or (self.kind == "initial" and self.context_until > self.sent_at + CONTEXT_SECONDS)
            or (
                (self.kind == "deleted" or self.retain_initial)
                and self.context_until > self.changed_at + CONTEXT_SECONDS
            )
            or self.kind not in ("initial", "edit", "deleted")
            or not 1 <= self.position <= MAX_HISTORY_POSITION
        ):
            raise ValueError("Invalid private capture history")
