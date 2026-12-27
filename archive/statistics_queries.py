"""Read report data from the existing owner-scoped SQLite views."""

from collections import Counter
from typing import cast

from archive.categories import category_sql
from archive.reporting import (
    ActiveDay,
    AggregateRow,
    DashboardEvents,
    DashboardPeriod,
    DashboardRows,
    InsightRows,
    MessageSample,
    MessageTotals,
    OverviewRows,
    ReportPeriod,
    ReportScope,
    SlotMessages,
)

SAMPLE_LIMIT = 20_000
DELETION_DELAY_BOUNDS = (60, 3600, 86400, 604800)


def _local_clock(scope: ReportScope, column: str) -> tuple[str, str | int]:
    if scope.timezone_name:
        return f"archive_local_time({column},?)", scope.timezone_name
    return f"{column}+?", scope.utc_offset * 60


class StatisticsQueries:
    def __init__(self, connection):
        self._db = connection

    def _rows(self, sql: str, values: tuple[object, ...]) -> list[AggregateRow]:
        return [dict(row) for row in self._db.execute(sql, values)]

    def overview(self, scope: ReportScope, period: ReportPeriod) -> OverviewRows:
        start, end = period.start, period.end
        route = "owner_id=? AND (?=0 OR chat_id=?)"
        selected = (scope.owner_id, scope.chat_id, scope.chat_id)
        window = (*selected, start, end)
        local_time, adjustment = _local_clock(scope, "sent_at")

        def totals(low: float, high: float) -> MessageTotals:
            row = self._db.execute(
                f"""SELECT count(*) AS messages,count(DISTINCT chat_id) AS chats,
                coalesce(sum(deleted_at IS NOT NULL),0) AS deleted,coalesce(sum(edited),0) AS edited,
                count(*)-coalesce(sum(outgoing),0) AS incoming,coalesce(sum(outgoing),0) AS outgoing,
                coalesce(sum(favorite),0) AS favorites
                FROM archive_message_statistics WHERE {route} AND sent_at>=? AND sent_at<?""",
                (*selected, low, high),
            ).fetchone()
            return cast(MessageTotals, dict(row))

        current = totals(start, end)
        previous = totals(period.previous_start, start)
        activity = self._rows(
            f"""SELECT strftime('%Y-%m-%d',{local_time},'unixepoch') AS day,
            count(*) AS messages,sum(deleted_at IS NOT NULL) AS deleted FROM archive_message_statistics
            WHERE {route} AND sent_at>=? AND sent_at<? GROUP BY day ORDER BY day""",
            (adjustment, *window),
        )
        heatmap = [[0] * 24 for _ in range(7)]
        for row in self._db.execute(
            f"""SELECT strftime('%w',{local_time},'unixepoch') AS weekday,
            strftime('%H',{local_time},'unixepoch') AS hour,count(*) AS n FROM archive_message_statistics
            WHERE {route} AND sent_at>=? AND sent_at<? GROUP BY weekday,hour""",
            (adjustment, adjustment, *window),
        ):
            heatmap[(int(row["weekday"]) + 6) % 7][int(row["hour"])] = row["n"]
        delays = [0] * (len(DELETION_DELAY_BOUNDS) + 1)
        for (elapsed,) in self._db.execute(
            f"""SELECT deleted_at-sent_at FROM archive_message_statistics
            WHERE {route} AND deleted_at IS NOT NULL AND deleted_at>=? AND deleted_at<?""",
            window,
        ):
            value = max(0, elapsed)
            index = next(
                (i for i, border in enumerate(DELETION_DELAY_BOUNDS) if value < border), len(DELETION_DELAY_BOUNDS)
            )
            delays[index] += 1
        sample = [
            MessageSample(*row)
            for row in self._db.execute(
                f"""SELECT chat_id,sent_at,outgoing,body,deleted_at FROM archive_message_statistics
                WHERE {route} AND sent_at>=? AND sent_at<? ORDER BY sent_at,chat_id,telegram_id LIMIT ?""",
                (*window, SAMPLE_LIMIT),
            )
        ]
        largest = self._db.execute(
            f"""SELECT chat_id,count(*) AS n FROM archive_message_statistics WHERE {route}
            AND sent_at>=? AND sent_at<? GROUP BY chat_id ORDER BY n DESC LIMIT 1""",
            window,
        ).fetchone()
        return OverviewRows(
            current,
            previous,
            activity,
            heatmap,
            delays,
            sample,
            dict(largest) if largest else None,
            self._insight_rows(scope, window),
        )

    def _insight_rows(self, scope: ReportScope, window: tuple[int, int, int, float, float]) -> InsightRows:
        local_time, adjustment = _local_clock(scope, "m.sent_at")
        where = "m.owner_id=? AND (?=0 OR m.chat_id=?) AND m.sent_at>=? AND m.sent_at<?"
        zoned_window = (adjustment, *window)
        content = self._rows(
            f"""SELECT coalesce(sum(m.characters),0) AS characters,
            coalesce(avg(m.characters),0) AS mean_characters,
            coalesce(max(m.characters),0) AS longest_characters,
            sum(m.has_link) AS messages_with_links,
            sum(m.has_reply) AS replies,
            sum(m.without_text) AS without_text,
            count(DISTINCT date({local_time},'unixepoch')) AS active_days
            FROM archive_message_statistics m WHERE {where}""",
            zoned_window,
        )[0]
        hourly = self._rows(
            f"""SELECT cast(strftime('%H',{local_time},'unixepoch') AS INTEGER) AS hour,
            count(*) AS messages,sum(m.outgoing) AS outgoing FROM archive_message_statistics m
            WHERE {where} GROUP BY hour ORDER BY hour""",
            zoned_window,
        )
        weekdays = self._rows(
            f"""SELECT (cast(strftime('%w',{local_time},'unixepoch') AS INTEGER)+6)%7 AS weekday,
            count(*) AS messages FROM archive_message_statistics m WHERE {where} GROUP BY weekday ORDER BY weekday""",
            zoned_window,
        )
        chats = self._rows(
            f"""SELECT m.chat_id,c.title,c.username,count(*) AS messages,sum(m.outgoing) AS outgoing,
            sum(m.deleted_at IS NOT NULL) AS deleted,sum(m.edited) AS edited,
            min(m.sent_at) AS first_at,max(m.sent_at) AS last_at
            FROM archive_message_statistics m JOIN archive_chats c ON c.id=m.chat_id AND c.owner_id=m.owner_id
            WHERE {where} GROUP BY m.chat_id ORDER BY messages DESC,m.chat_id LIMIT 30""",
            window,
        )
        media = self._rows(
            f"""SELECT m.kind,sum(m.files) AS files,sum(m.declared_bytes) AS declared_bytes,
            sum(m.saved_files) AS saved_files,sum(m.saved_bytes) AS saved_bytes
            FROM archive_media_statistics m WHERE {where} GROUP BY m.kind ORDER BY files DESC""",
            window,
        )
        events = [
            {"kind": row["category"], "count": row["count"]}
            for row in self._db.execute(
                f"""SELECT {category_sql("e.kind")} AS category,count(*) AS count FROM archive_event_statistics e
                WHERE e.owner_id=? AND (?=0 OR e.chat_id=?) AND e.occurred_at>=? AND e.occurred_at<?
                AND e.kind!='new' GROUP BY category ORDER BY count DESC,category""",
                window,
            )
        ]
        daily = cast(
            list[ActiveDay],
            self._rows(
                f"""SELECT date({local_time},'unixepoch') AS day,count(*) AS messages
                FROM archive_message_statistics m WHERE {where} GROUP BY day ORDER BY day""",
                zoned_window,
            ),
        )
        return InsightRows(content, hourly, weekdays, chats, media, events, daily)

    def dashboard(self, scope: ReportScope, period: ReportPeriod, *, hourly: bool) -> DashboardRows:
        start, end = period.start, period.end
        owner_id, chat_id = scope.owner_id, scope.chat_id
        bounds = (owner_id, period.previous_start, end, chat_id, chat_id)
        sent_local, sent_zone = _local_clock(scope, "sent_at")
        event_local, event_zone = _local_clock(scope, "occurred_at")
        date_format = "%Y-%m-%dT%H:00" if hourly else "%Y-%m-%d"
        message_slots: dict[str, SlotMessages] = {}
        message_counts = [Counter(), Counter()]
        for current, slot, total, outgoing in self._db.execute(
            f"""SELECT sent_at>=? AS current, strftime('{date_format}',{sent_local},'unixepoch') AS slot,
            count(*) AS total, coalesce(sum(outgoing),0) AS outgoing
            FROM archive_message_statistics
            WHERE owner_id=? AND sent_at>=? AND sent_at<? AND (?=0 OR chat_id=?)
            GROUP BY current,slot ORDER BY slot""",
            (start, sent_zone, *bounds),
        ):
            message_counts[current]["total"] += total
            message_counts[current]["outgoing"] += outgoing
            if current:
                message_slots[slot] = SlotMessages(total, outgoing)
        chats = self._rows(
            """SELECT m.chat_id,c.title,c.username,count(*) AS total,
            count(*)-sum(m.outgoing) AS incoming,sum(m.outgoing) AS outgoing
            FROM archive_message_statistics m JOIN archive_chats c ON c.id=m.chat_id AND c.owner_id=m.owner_id
            WHERE m.owner_id=? AND m.sent_at>=? AND m.sent_at<? AND (?=0 OR m.chat_id=?)
            GROUP BY m.chat_id ORDER BY total DESC,m.chat_id LIMIT 30""",
            (owner_id, start, end, chat_id, chat_id),
        )
        for current, count in self._db.execute(
            """SELECT sent_at>=? AS current,count(DISTINCT chat_id) AS chats
            FROM archive_message_statistics WHERE owner_id=? AND sent_at>=? AND sent_at<? AND (?=0 OR chat_id=?)
            GROUP BY current""",
            (start, *bounds),
        ):
            message_counts[current]["chats"] = count

        def totals(counts: Counter[str]) -> DashboardPeriod:
            total, outgoing = counts["total"], counts["outgoing"]
            return {"total": total, "incoming": total - outgoing, "outgoing": outgoing, "chats": counts["chats"]}

        # Keep period totals and current slots, not the full slot/category cross product.
        event_counts = [Counter(), Counter()]
        event_slots = Counter()
        for current, slot, category, total in self._db.execute(
            f"""SELECT occurred_at>=? AS current, strftime('{date_format}',{event_local},'unixepoch') AS slot,
            {category_sql("kind")} AS category,count(*) AS total FROM archive_event_statistics
            WHERE owner_id=? AND occurred_at>=? AND occurred_at<? AND (?=0 OR chat_id=?)
            GROUP BY current,slot,category ORDER BY slot""",
            (start, event_zone, *bounds),
        ):
            event_counts[current][category] += total
            if current:
                event_slots[slot] += total
        return DashboardRows(
            message_slots,
            totals(message_counts[0]),
            totals(message_counts[1]),
            DashboardEvents(event_counts[0], event_counts[1], event_slots),
            chats,
        )
