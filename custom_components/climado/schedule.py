"""Daily wall-clock rules. Compare instants and measure durations in UTC."""

from datetime import UTC, datetime, timedelta
from functools import lru_cache


def instant(value):
    """Rate calculations also support timezone-naive test inputs."""
    return value.astimezone(UTC) if value.tzinfo else value


@lru_cache(maxsize=512)
def wall_time(day, boundary, zone):
    """Use the first occurrence in a fold and first valid minute after a gap."""
    wall = datetime.combine(day, boundary).replace(tzinfo=None, fold=0)
    if zone is None:
        return wall
    for _ in range(24 * 60 + 1):
        point = wall.replace(tzinfo=zone, fold=0).astimezone(UTC)
        if point.astimezone(zone).replace(tzinfo=None) == wall:
            return point
        wall = wall.replace(second=0, microsecond=0) + timedelta(minutes=1)
    raise ValueError("No valid local time for daily boundary")


def next_wall(now, boundary):
    today = wall_time(now.date(), boundary, now.tzinfo)
    if today > instant(now):
        return today
    return wall_time(now.date() + timedelta(days=1), boundary, now.tzinfo)


def window_start(now, start, end):
    """Find the current night interval without replaying a repeated hour."""
    if start == end:
        return None
    day = now.date()
    point = instant(now)
    if wall_time(day, start, now.tzinfo) > point:
        day -= timedelta(days=1)
    begin = wall_time(day, start, now.tzinfo)
    finish = wall_time(day + timedelta(days=int(start > end)), end, now.tzinfo)
    return begin if begin <= point < finish else None
