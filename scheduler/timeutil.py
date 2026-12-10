"""Timezone handling. The model speaks local time; the API speaks UTC.

Rules enforced here instead of in the prompt:
- naive datetimes are read in the user's timezone
- local times that do not exist (DST spring-forward gap) or happen twice
  (fall-back) are rejected with a clear message instead of guessed
- everything sent to cal.com is UTC with a trailing Z
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

UTC = timezone.utc


class TimeError(ValueError):
    """User-facing time problem (bad format, DST gap, unknown timezone)."""


def get_zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        raise TimeError(f"Unknown timezone '{name}'. Use an IANA name like 'America/New_York' or 'Europe/London'.")


def parse_iso(value: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise TimeError("Missing date/time.")
    s = value.strip().replace("Z", "+00:00").replace("z", "+00:00")
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        raise TimeError(f"Could not read '{value}' as an ISO 8601 date/time (e.g. 2026-12-17T15:00).")


def to_utc(value: str, tz: ZoneInfo) -> datetime:
    """Parse an ISO string. With an offset/Z it is used as-is; naive means local `tz`."""
    dt = parse_iso(value)
    if dt.tzinfo is not None:
        return dt.astimezone(UTC)
    # naive: check for DST gap / overlap
    first = dt.replace(tzinfo=tz, fold=0)
    second = dt.replace(tzinfo=tz, fold=1)
    rt = first.astimezone(UTC).astimezone(tz).replace(tzinfo=None)
    if rt != dt:
        raise TimeError(
            f"{dt:%Y-%m-%d %H:%M} does not exist in {tz.key} (clocks skip forward that day). Pick a different time."
        )
    if first.utcoffset() != second.utcoffset():
        raise TimeError(
            f"{dt:%Y-%m-%d %H:%M} happens twice in {tz.key} (clocks go back that day). "
            "Ask which one is meant, or give the time with an explicit UTC offset."
        )
    return first.astimezone(UTC)


def utc_z(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def local(dt_or_str: datetime | str, tz: ZoneInfo) -> datetime:
    dt = parse_iso(dt_or_str) if isinstance(dt_or_str, str) else dt_or_str
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(tz)


def human(dt_or_str: datetime | str, tz: ZoneInfo) -> str:
    """'Thu Dec 17, 3:00 PM EST'"""
    d = local(dt_or_str, tz)
    hour = d.strftime("%I").lstrip("0") or "12"
    return f"{d:%a %b} {d.day}, {hour}:{d:%M %p %Z}"


def day_bounds_utc(day: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """UTC instants of local midnight and the next local midnight (DST-safe)."""
    start = datetime.combine(day, time.min).replace(tzinfo=tz)
    nxt = datetime.combine(day + timedelta(days=1), time.min).replace(tzinfo=tz)
    return start.astimezone(UTC), nxt.astimezone(UTC)


def parse_day(value: str) -> date:
    dt = parse_iso(value if "T" in value else value + "T00:00")
    return dt.date()
