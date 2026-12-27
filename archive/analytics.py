"""Overview statistics with exact counters and a bounded message sample."""

import re
import statistics
import time
from collections import Counter, defaultdict
from typing import cast

from archive.insights import insights
from archive.reporting import MessageSample, ReportingSource, ReportPeriod, ReportScope
from core import texts as T


def statistics_for(
    repository: ReportingSource,
    owner_id: int,
    *,
    days: int = 30,
    chat_id: int = 0,
    start: float | None = None,
    end: float | None = None,
) -> dict:
    if not 1 <= days <= 3660:
        raise ValueError(T.ARCHIVE_ANALYTICS_PERIOD_DAYS_RANGE)
    end = time.time() if end is None else end
    start = end - days * 86400 if start is None else start
    if not 0 <= start < end or end - start > 3660 * 86400:
        raise ValueError(T.ARCHIVE_ANALYTICS_INVALID_PERIOD)
    chat_id = repository.chat_id_for(owner_id, chat_id)
    if chat_id and not repository.chat(owner_id, chat_id):
        raise LookupError("Chat not found")
    # Both entry points resolve an existing archive owner before rendering.
    owner = cast(dict, repository.owner(owner_id))
    scope = ReportScope.from_owner(owner_id, chat_id, owner)
    data = repository.reports.overview(scope, ReportPeriod(start, end, start - (end - start)))

    last: dict[int, MessageSample] = {}
    replies: dict[str, list[float]] = {"incoming": [], "outgoing": []}
    deleted_words: Counter[str] = Counter()
    bursts: defaultdict[tuple[int, int], int] = defaultdict(int)
    for message in data.sample:
        old = last.get(message.chat_id)
        if old is not None and old.outgoing != message.outgoing:
            delay = message.sent_at - old.sent_at
            if 0 < delay < 86400:
                replies["outgoing" if message.outgoing else "incoming"].append(delay)
        last[message.chat_id] = message
        if message.deleted_at:
            deleted_words.update(
                word.casefold() for word in re.findall(r"[^\W\d_]{4,}", message.body or "", re.UNICODE)
            )
            bursts[(message.chat_id, int(message.deleted_at // 60))] += 1
    reply_times = replies["incoming"] + replies["outgoing"]
    return {
        "insights": insights(data.insights, replies),
        "totals": data.current,
        "previous": data.previous,
        "activity": data.activity,
        "heatmap": data.heatmap,
        "deletion_delays": data.deletion_delays,
        "period": {"start": start, "end": end},
        "reply_median_seconds": statistics.median(reply_times) if reply_times else None,
        "reply_sample": len(reply_times),
        "sampled_messages": len(data.sample),
        "sample_is_partial": data.current["messages"] > len(data.sample),
        "frequent_deleted_words": [{"word": word, "count": count} for word, count in deleted_words.most_common(16)],
        "bursts": [
            {"chat_id": chat, "at": minute * 60, "count": count}
            for (chat, minute), count in sorted(bursts.items(), key=lambda item: item[0][1], reverse=True)
            if count >= 5
        ][:30],
        "largest_chat": data.largest_chat,
    }
