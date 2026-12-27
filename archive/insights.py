"""Format the overview detail panels from report data."""

import statistics
from datetime import date

from archive.reporting import InsightRows


def insights(data: InsightRows, replies: dict[str, list[float]]) -> dict:
    longest, current, previous = 0, 0, None
    for item in data.daily:
        day = date.fromisoformat(item["day"])
        current = current + 1 if previous and (day - previous).days == 1 else 1
        longest, previous = max(longest, current), day
    response = {}
    for direction, values in replies.items():
        ordered = sorted(values)
        response[direction] = {
            "count": len(values),
            "median_seconds": statistics.median(values) if values else None,
            "p90_seconds": ordered[min(len(ordered) - 1, int(len(ordered) * 0.9))] if ordered else None,
            "within_5_minutes": sum(value <= 300 for value in values),
        }
    return {
        "content": data.content,
        "hourly": data.hourly,
        "weekdays": data.weekdays,
        "top_chats": data.chats,
        "media_types": data.media,
        "event_counts": data.events,
        "edit_events": next((item["count"] for item in data.events if item["kind"] == "edited"), 0),
        "longest_active_streak": longest,
        "busiest_day": max(data.daily, key=lambda item: item["messages"]) if data.daily else None,
        "responses": response,
        "response_method": "adjacent_direction_changes_under_24h",
        "coverage": {"source": "received_business_updates", "history_before_connection": False},
    }
