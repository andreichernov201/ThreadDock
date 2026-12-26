"""Values passed between archive reports and their read adapter."""

from dataclasses import dataclass, field
from typing import NamedTuple, Protocol, TypedDict

AggregateRow = dict[str, int | float | str | None]


@dataclass(frozen=True, slots=True)
class ReportScope:
    owner_id: int
    chat_id: int
    timezone_name: str
    utc_offset: int

    @classmethod
    def from_owner(cls, owner_id: int, chat_id: int, owner: dict) -> "ReportScope":
        name = owner.get("timezone_name")
        return cls(owner_id, chat_id, name or "", 0 if name else owner["utc_offset"])


@dataclass(frozen=True, slots=True)
class ReportPeriod:
    start: float
    end: float
    previous_start: float


class MessageTotals(TypedDict):
    messages: int
    chats: int
    deleted: int
    edited: int
    incoming: int
    outgoing: int
    favorites: int


@dataclass(frozen=True, slots=True)
class MessageSample:
    chat_id: int
    sent_at: float
    outgoing: int
    body: str | None = field(repr=False)
    deleted_at: float | None


class ActiveDay(TypedDict):
    day: str
    messages: int


class EventCount(TypedDict):
    kind: str
    count: int


@dataclass(frozen=True, slots=True)
class InsightRows:
    content: AggregateRow
    hourly: list[AggregateRow]
    weekdays: list[AggregateRow]
    chats: list[AggregateRow]
    media: list[AggregateRow]
    events: list[EventCount]
    daily: list[ActiveDay]


@dataclass(frozen=True, slots=True)
class OverviewRows:
    current: MessageTotals
    previous: MessageTotals
    activity: list[AggregateRow]
    heatmap: list[list[int]]
    deletion_delays: list[int]
    # The sample is used inside Core only. It can contain saved message text.
    sample: list[MessageSample] = field(repr=False)
    largest_chat: AggregateRow | None
    insights: InsightRows


class SlotMessages(NamedTuple):
    total: int
    outgoing: int


class DashboardPeriod(TypedDict):
    total: int
    incoming: int
    outgoing: int
    chats: int


class DashboardEvents(NamedTuple):
    previous: dict[str, int]
    current: dict[str, int]
    current_slots: dict[str, int]


@dataclass(frozen=True, slots=True)
class DashboardRows:
    message_slots: dict[str, SlotMessages]
    previous: DashboardPeriod
    current: DashboardPeriod
    events: DashboardEvents
    chats: list[AggregateRow]


class StatisticsReader(Protocol):
    def overview(self, scope: ReportScope, period: ReportPeriod) -> OverviewRows: ...

    def dashboard(self, scope: ReportScope, period: ReportPeriod, *, hourly: bool) -> DashboardRows: ...


class ReportingSource(Protocol):
    @property
    def reports(self) -> StatisticsReader: ...

    def owner(self, owner_id: int) -> dict | None: ...
    def chat_id_for(self, owner_id: int, identifier: int) -> int: ...
    def chat(self, owner_id: int, identifier: int) -> dict | None: ...
