"""Time: the "local day" is a fixed offset from UTC from the config (utc_offset_hours).

The offset is fixed, with no daylight saving time and no zoneinfo/tzdata: days are counted the
same way on any machine with only the stdlib (Windows has no tzdata).
UTC by default. The entry point (render.py) sets the offset once per process.
"""
import re
from datetime import datetime, timedelta, timezone

_tz = timezone.utc

_OFFSET_NO_COLON = re.compile(r"([+-]\d{2})(\d{2})$")


def set_utc_offset(hours: float) -> None:
    """Time zone of the local day for the whole process: hours from UTC, may be fractional (5.5)."""
    global _tz
    _tz = timezone(timedelta(hours=hours))


def tz() -> timezone:
    """The current time zone of the local day."""
    return _tz


def utc_offset_hours() -> float:
    return _tz.utcoffset(None).total_seconds() / 3600


def parse_ts(s: str) -> datetime:
    """ISO string (Z, +00:00, +0000) -> aware datetime in UTC."""
    s = s.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    s = _OFFSET_NO_COLON.sub(r"\1:\2", s)
    return datetime.fromisoformat(s).astimezone(timezone.utc)


def local_date(dt: datetime) -> str:
    """The local-day date of the moment dt, YYYY-MM-DD."""
    return dt.astimezone(_tz).strftime("%Y-%m-%d")


def iso_week(dt: datetime) -> str:
    """ISO week (Mon-Sun) of the local-day date, like 2026-W42."""
    year, week, _ = dt.astimezone(_tz).isocalendar()
    return f"{year}-W{week:02d}"
