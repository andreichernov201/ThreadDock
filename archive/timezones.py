"""Use the owner's named time zone, or the saved UTC offset if no zone is set."""

from datetime import UTC, date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def zone_info(name: str) -> ZoneInfo:
    if not isinstance(name, str) or not name or len(name) > 80:
        raise ValueError
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError as error:
        raise ValueError from error


def owner_zone(owner: dict):
    name = owner.get("timezone_name")
    return zone_info(name) if name else timezone(timedelta(minutes=owner["utc_offset"]))


def local_timestamp(timestamp: float, name: str) -> float:
    return datetime.fromtimestamp(timestamp, zone_info(name)).replace(tzinfo=UTC).timestamp()


def local_sql(owner: dict, column: str) -> tuple[str, str | int]:
    name = owner.get("timezone_name")
    if name:
        return f"archive_local_time({column},?)", name
    return f"{column}+?", owner["utc_offset"] * 60


def date_bounds(owner: dict, first: str, last: str) -> tuple[float, float]:
    zone = owner_zone(owner)
    start = datetime.combine(date.fromisoformat(first), time.min, zone)
    end = datetime.combine(date.fromisoformat(last) + timedelta(days=1), time.min, zone)
    return start.timestamp(), end.timestamp()


def zoned_quiet_delay(start: int, end: int, zone: ZoneInfo, now: float) -> float:
    def is_quiet(local: datetime) -> bool:
        minute = local.hour * 60 + local.minute
        return start <= minute < end if start < end else minute >= start or minute < end

    local = datetime.fromtimestamp(now, zone)
    if not is_quiet(local):
        return 0
    remaining = (end - (local.hour * 60 + local.minute)) % 1440
    wall_end = local.replace(tzinfo=None, second=0, microsecond=0) + timedelta(minutes=remaining)
    bounds = {wall_end.replace(tzinfo=zone, fold=fold).timestamp() for fold in (0, 1)}
    limit = max(bounds)
    if len(bounds) == 1 and datetime.fromtimestamp(limit, zone).utcoffset() == local.utcoffset():
        return limit - now
    # The clock moves across this quiet window. Find the first allowed
    # clock minute, including when a transition skipped the configured end.
    minute = int(now // 60) * 60 + 60
    while minute <= limit:
        if not is_quiet(datetime.fromtimestamp(minute, zone)):
            return minute - now
        minute += 60
    return limit - now
