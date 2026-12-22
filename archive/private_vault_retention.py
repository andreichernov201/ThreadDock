"""Visibility metadata for live capture; content and source IDs stay in the envelope."""

from dataclasses import dataclass, field
from typing import Literal

from archive.private_vault import OPAQUE_ID, RecordRef, positive_integer

CONTEXT_SECONDS = 72 * 60 * 60
MAX_HISTORY_POSITION = (1 << 31) - 1
HistoryKind = Literal["initial", "edit", "deleted"]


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

    @property
    def position(self) -> int:
        return 1 if self.previous is None else self.previous.position + 1

    def __post_init__(self) -> None:
        if (
            not isinstance(self.route_id, str)
            or not OPAQUE_ID.fullmatch(self.route_id)
            or not all(positive_integer(n) for n in (self.sent_at, self.changed_at, self.context_until))
            or not self.sent_at <= self.changed_at
            or not self.sent_at < self.context_until <= self.sent_at + CONTEXT_SECONDS
            or self.kind not in ("initial", "edit", "deleted")
            or not 1 <= self.position <= MAX_HISTORY_POSITION
        ):
            raise ValueError("Invalid private capture history")
