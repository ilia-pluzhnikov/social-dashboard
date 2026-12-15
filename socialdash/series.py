"""Daily series: the close of each day and deltas."""
from datetime import date, datetime, timedelta

from .timeutil import local_date


def _d(s: str) -> date:
    return date.fromisoformat(s)


def date_add(d: str, days: int) -> str:
    return (_d(d) + timedelta(days=days)).isoformat()


def date_range(end: str, n: int) -> list[str]:
    """n dates up to and including end, ascending."""
    return [date_add(end, -i) for i in range(n - 1, -1, -1)]


def daily_close(points: list[tuple[datetime, float]]) -> dict[str, float]:
    """The latest (by time) value of each local day."""
    last: dict[str, tuple[datetime, float]] = {}
    for ts, v in points:
        k = local_date(ts)
        if k not in last or ts >= last[k][0]:
            last[k] = (ts, v)
    return {k: last[k][1] for k in sorted(last)}


def _key_on_or_before(daily: dict[str, float], d: str) -> str | None:
    keys = [k for k in daily if k <= d]
    return max(keys) if keys else None


def value_on_or_before(daily: dict[str, float], d: str) -> float | None:
    key = _key_on_or_before(daily, d)
    return daily[key] if key is not None else None


def delta_end(daily: dict[str, float], today: str) -> str | None:
    """The last day of the growth windows: today, or yesterday while there is no snapshot for today yet
    (the daily run has not happened). No point for today or yesterday (the series is stale) -> None."""
    for day in (today, date_add(today, -1)):
        if day in daily:
            return day
    return None


def delta(daily: dict[str, float], today: str, days: int) -> float | None:
    """Growth over exactly `days` days: the point of the last day (delta_end: today or yesterday) minus the
    point `days` days before it. Either point missing -> None: the series is stale, the window edge has a gap
    (the machine did not collect that day) or the history is shorter than the window. The nearest point is
    never used instead: growth over 10 or 100 days would then sit under the label "last 7 days"."""
    end = delta_end(daily, today)
    if end is None or days <= 0:
        return None
    start = date_add(end, -days)
    if start not in daily:
        return None
    return daily[end] - daily[start]
