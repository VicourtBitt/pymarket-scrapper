"""Daily / weekly schedule arithmetic, in the schedule's own time zone."""

import os
import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Iterable, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from models.jobs import FREQUENCY_DAILY, FREQUENCY_WEEKLY

WEEKDAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def default_timezone() -> str:
    """Time zone for new schedules (``SCHEDULE_TIMEZONE``, default America/Sao_Paulo)."""
    return os.getenv("SCHEDULE_TIMEZONE", "America/Sao_Paulo")


def as_utc(value: Optional[datetime]) -> Optional[datetime]:
    """Treat naive values (SQLite) as UTC."""
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def validate(frequency: str, time_of_day: str, weekdays: Iterable[int], zone: str) -> tuple[str, list[int]]:
    """Check a schedule definition; returns the time and the weekdays to store."""
    if frequency not in (FREQUENCY_DAILY, FREQUENCY_WEEKLY):
        raise ValueError("Choose daily or weekly")
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", time_of_day or ""):
        raise ValueError("Time must be HH:MM (24-hour)")
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"Unknown time zone {zone!r}") from exc
    days = sorted({int(day) for day in weekdays if 0 <= int(day) <= 6})
    if frequency == FREQUENCY_WEEKLY and not days:
        raise ValueError("Pick at least one weekday")
    return time_of_day, (days if frequency == FREQUENCY_WEEKLY else [])


def next_run(frequency: str, time_of_day: str, weekdays: Iterable[int], zone: str,
             after: Optional[datetime] = None) -> datetime:
    """The first scheduled moment strictly after ``after`` (default: now), in UTC.

    Missed occurrences are not caught up: a worker that was down for a day
    runs the schedule once, at its next slot.
    """
    tz = ZoneInfo(zone)
    moment = as_utc(after or datetime.now(timezone.utc)).astimezone(tz)
    hour, minute = (int(part) for part in time_of_day.split(":"))
    days = set(weekdays) if frequency == FREQUENCY_WEEKLY else set(range(7))
    day: date = moment.date()
    for _ in range(8):
        candidate = datetime.combine(day, time(hour, minute), tzinfo=tz)
        # Round-trip through UTC so a non-existent DST time is normalized.
        candidate = candidate.astimezone(timezone.utc).astimezone(tz)
        if candidate.weekday() in days and candidate > moment:
            return candidate.astimezone(timezone.utc)
        day += timedelta(days=1)
    raise ValueError("No upcoming run for this schedule")


def describe(frequency: str, time_of_day: str, weekdays: Iterable[int], zone: str) -> str:
    """Plain-language schedule, e.g. ``Every Monday, Friday at 07:00 (UTC)``."""
    if frequency == FREQUENCY_DAILY:
        return f"Every day at {time_of_day} ({zone})"
    names = [WEEKDAY_NAMES[day] for day in sorted(weekdays)]
    return f"Every {', '.join(names)} at {time_of_day} ({zone})"
