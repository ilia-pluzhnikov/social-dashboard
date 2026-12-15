"""Время: «свои сутки» — фиксированное смещение от UTC из конфига (utc_offset_hours).

Смещение фиксированное, без перехода на летнее время и без zoneinfo/tzdata: так сутки
считаются одинаково на любой машине, где есть только stdlib (в Windows tzdata нет).
По умолчанию — UTC. Смещение ставит точка входа (render.py) один раз на процесс.
"""
import re
from datetime import datetime, timedelta, timezone

_tz = timezone.utc

_OFFSET_NO_COLON = re.compile(r"([+-]\d{2})(\d{2})$")


def set_utc_offset(hours: float) -> None:
    """Пояс «своих суток» для всего процесса: часы от UTC, можно дробные (5.5)."""
    global _tz
    _tz = timezone(timedelta(hours=hours))


def tz() -> timezone:
    """Текущий пояс «своих суток»."""
    return _tz


def utc_offset_hours() -> float:
    return _tz.utcoffset(None).total_seconds() / 3600


def parse_ts(s: str) -> datetime:
    """ISO-строка (Z, +00:00, +0000) -> aware datetime в UTC."""
    s = s.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    s = _OFFSET_NO_COLON.sub(r"\1:\2", s)
    return datetime.fromisoformat(s).astimezone(timezone.utc)


def local_date(dt: datetime) -> str:
    """Дата «своих суток» момента dt, YYYY-MM-DD."""
    return dt.astimezone(_tz).strftime("%Y-%m-%d")


def iso_week(dt: datetime) -> str:
    """ISO-неделя (пн-вс) по дате в своём поясе, вида 2026-W42."""
    year, week, _ = dt.astimezone(_tz).isocalendar()
    return f"{year}-W{week:02d}"
