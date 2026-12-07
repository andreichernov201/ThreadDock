"""Calendar and period comparisons from the existing owner-scoped archive aggregates."""

import time
from collections import Counter
from datetime import datetime, timedelta

from archive.categories import category_sql
from archive.timezones import date_bounds, local_sql, owner_zone
from core import texts as T

GROUPS = {"hour", "day", "week"}
MAX_DAYS = 366
ARCHIVE_EVENT_KINDS = ("deleted", "edited", "view_once", "disappearing", "attachment", "profile", "keyword")


def dashboard_for(repository, owner, *, chat_id=0, days=30, dates=None, group="day"):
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
    bounds = (owner_id, previous_start, end, chat_id, chat_id)
    db = repository.db
    sent_local, sent_zone = local_sql(owner, "sent_at")
    event_local, event_zone = local_sql(owner, "occurred_at")
    date_format = "%Y-%m-%dT%H:00" if group == "hour" else "%Y-%m-%d"

    def bucket(value):
        if group != "week":
            return value
        day = datetime.fromisoformat(value).date()
        return (day - timedelta(days=day.weekday())).isoformat()

    messages = [Counter(), Counter()]
    trend = {}
    calendar = Counter()
    for row in db.execute(
        f"""SELECT sent_at>=? AS current, strftime('{date_format}',{sent_local},'unixepoch') AS slot,
        count(*) AS total, coalesce(sum(outgoing),0) AS outgoing
        FROM archive_message_statistics
        WHERE owner_id=? AND sent_at>=? AND sent_at<? AND (?=0 OR chat_id=?)
        GROUP BY current,slot ORDER BY slot""",
        (start, sent_zone, *bounds),
    ):
        total, outgoing = row["total"], row["outgoing"]
        counts = {"total": total, "incoming": total - outgoing, "outgoing": outgoing}
        messages[row["current"]].update(counts)
        if row["current"]:
            trend.setdefault(bucket(row["slot"]), Counter()).update(counts)
            calendar[row["slot"][:10]] += total
    chats = [
        dict(row)
        for row in db.execute(
            """SELECT m.chat_id,c.title,c.username,count(*) AS total,
            count(*)-sum(m.outgoing) AS incoming,sum(m.outgoing) AS outgoing
            FROM archive_message_statistics m JOIN archive_chats c ON c.id=m.chat_id AND c.owner_id=m.owner_id
            WHERE m.owner_id=? AND m.sent_at>=? AND m.sent_at<? AND (?=0 OR m.chat_id=?)
            GROUP BY m.chat_id ORDER BY total DESC,m.chat_id LIMIT 30""",
            (owner_id, start, end, chat_id, chat_id),
        )
    ]
    for row in db.execute(
        """SELECT sent_at>=? AS current,count(DISTINCT chat_id) AS chats
        FROM archive_message_statistics WHERE owner_id=? AND sent_at>=? AND sent_at<? AND (?=0 OR chat_id=?)
        GROUP BY current""",
        (start, *bounds),
    ):
        messages[row["current"]]["chats"] = row["chats"]

    events = [Counter(), Counter()]
    event_trend = Counter()
    for row in db.execute(
        f"""SELECT occurred_at>=? AS current, strftime('{date_format}',{event_local},'unixepoch') AS slot,
        {category_sql("kind")} AS category,count(*) AS total FROM archive_event_statistics
        WHERE owner_id=? AND occurred_at>=? AND occurred_at<? AND (?=0 OR chat_id=?)
        GROUP BY current,slot,category ORDER BY slot""",
        (start, event_zone, *bounds),
    ):
        events[row["current"]][row["category"]] += row["total"]
        if row["current"]:
            event_trend[bucket(row["slot"])] += row["total"]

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
    previous, current = [{key: count[key] for key in ("total", "incoming", "outgoing", "chats")} for count in messages]
    return {
        "group": group,
        "period": {
            "start": start,
            "end": end,
            "previous_start": previous_start,
            "first_day": first.date().isoformat(),
            "last_day": last.date().isoformat(),
        },
        "messages": {"previous": previous, "current": current},
        "archive": {
            "counts": [
                {"kind": kind, "current": events[1][kind], "previous": events[0][kind]} for kind in ARCHIVE_EVENT_KINDS
            ],
            "total": sum(events[1].values()),
            "previous_total": sum(events[0].values()),
        },
        "series": series,
        "calendar": dict(calendar),
        "chats": chats,
    }
