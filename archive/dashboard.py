"""Calendar and period comparisons from the existing owner-scoped archive aggregates."""

import time
from collections import Counter
from datetime import datetime, timedelta

from archive.reporting import ReportingSource, ReportPeriod, ReportScope
from archive.timezones import date_bounds, owner_zone
from core import texts as T

GROUPS = {"hour", "day", "week"}
MAX_DAYS = 366
ARCHIVE_EVENT_KINDS = ("deleted", "edited", "view_once", "disappearing", "attachment", "profile", "keyword")


def dashboard_for(
    repository: ReportingSource,
    owner: dict,
    *,
    chat_id: int = 0,
    days: int = 30,
    dates: tuple[str, str] | None = None,
    group: str = "day",
) -> dict:
    if group not in GROUPS or not 1 <= days <= MAX_DAYS:
        raise ValueError(T.ARCHIVE_WEB_INVALID_QUERY)
    owner_id = owner["owner_id"]
    if chat_id:
        chat = repository.chat(owner_id, chat_id)
        if not chat:
            raise LookupError("Chat not found")
        chat_id = chat["id"]
    zone = owner_zone(owner)
    if dates:
        start, end = date_bounds(owner, *dates)
        first = datetime.fromtimestamp(start, zone).date()
        last = datetime.fromtimestamp(end - 1, zone).date()
        span = (last - first).days + 1
        if start < 0 or not 1 <= span <= MAX_DAYS:
            raise ValueError(T.ARCHIVE_WEB_INVALID_QUERY)
        previous_start, _ = date_bounds(
            owner, (first - timedelta(days=span)).isoformat(), (first - timedelta(days=1)).isoformat()
        )
    else:
        end = time.time()
        start = end - days * 86400
        previous_start = start - days * 86400
    scope = ReportScope.from_owner(owner_id, chat_id, owner)
    data = repository.reports.dashboard(scope, ReportPeriod(start, end, previous_start), hourly=group == "hour")
    date_format = "%Y-%m-%dT%H:00" if group == "hour" else "%Y-%m-%d"

    def bucket(value: str) -> str:
        if group != "week":
            return value
        day = datetime.fromisoformat(value).date()
        return (day - timedelta(days=day.weekday())).isoformat()

    trend = {}
    calendar = Counter()
    for slot, (total, outgoing) in data.message_slots.items():
        trend.setdefault(bucket(slot), Counter()).update(incoming=total - outgoing, outgoing=outgoing)
        calendar[slot[:10]] += total
    event_trend = Counter()
    for slot, total in data.events.current_slots.items():
        event_trend[bucket(slot)] += total

    first = datetime.fromtimestamp(start, zone).replace(tzinfo=None)
    last = datetime.fromtimestamp(end - 1e-6, zone).replace(tzinfo=None)
    if group == "hour":
        position = first.replace(minute=0, second=0, microsecond=0)
        step = timedelta(hours=1)
    else:
        position = first.replace(hour=0, minute=0, second=0, microsecond=0)
        position = datetime.fromisoformat(bucket(position.date().isoformat()))
        step = timedelta(weeks=1) if group == "week" else timedelta(days=1)
    series = []
    while position <= last:
        slot = position.strftime(date_format)
        # A fully skipped wall hour has no bucket. Partial and repeated hours keep one label.
        last_minute = position + timedelta(minutes=59)
        if (
            group != "hour"
            or slot in trend
            or slot in event_trend
            or datetime.fromtimestamp(position.replace(tzinfo=zone).timestamp(), zone).replace(tzinfo=None) == position
            or datetime.fromtimestamp(last_minute.replace(tzinfo=zone).timestamp(), zone).replace(tzinfo=None)
            == last_minute
        ):
            counts = trend.get(slot, Counter())
            series.append([slot, counts["incoming"], counts["outgoing"], event_trend[slot]])
        position += step
    return {
        "group": group,
        "period": {
            "start": start,
            "end": end,
            "previous_start": previous_start,
            "first_day": first.date().isoformat(),
            "last_day": last.date().isoformat(),
        },
        "messages": {"previous": data.previous, "current": data.current},
        "archive": {
            "counts": [
                {
                    "kind": kind,
                    "current": data.events.current.get(kind, 0),
                    "previous": data.events.previous.get(kind, 0),
                }
                for kind in ARCHIVE_EVENT_KINDS
            ],
            "total": sum(data.events.current.values()),
            "previous_total": sum(data.events.previous.values()),
        },
        "series": series,
        "calendar": dict(calendar),
        "chats": data.chats,
    }
