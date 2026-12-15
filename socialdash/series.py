"""Дневные ряды: закрытие дня и дельты."""
from datetime import date, datetime, timedelta

from .timeutil import local_date


def _d(s: str) -> date:
    return date.fromisoformat(s)


def date_add(d: str, days: int) -> str:
    return (_d(d) + timedelta(days=days)).isoformat()


def date_range(end: str, n: int) -> list[str]:
    """n дат по end включительно, по возрастанию."""
    return [date_add(end, -i) for i in range(n - 1, -1, -1)]


def daily_close(points: list[tuple[datetime, float]]) -> dict[str, float]:
    """Последнее (по времени) значение каждой даты своих суток."""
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
    """Последний день окон прироста: сегодня, а пока сегодняшнего снимка нет (суточный сбор ещё не
    прошёл) — вчера. Нет точки ни за сегодня, ни за вчера (ряд устарел) -> None."""
    for day in (today, date_add(today, -1)):
        if day in daily:
            return day
    return None


def delta(daily: dict[str, float], today: str, days: int) -> float | None:
    """Прирост ровно за days суток: точка последнего дня (delta_end — сегодня или вчера) минус точка
    на days суток раньше него. Нет любой из двух точек -> None: ряд устарел, на границе окна пропуск
    (машина в тот день не собирала) или история короче окна. Ближайшая точка вместо недостающей не
    подставляется — иначе рост за 10 или 100 суток лёг бы под подпись «за 7 дней»."""
    end = delta_end(daily, today)
    if end is None or days <= 0:
        return None
    start = date_add(end, -days)
    if start not in daily:
        return None
    return daily[end] - daily[start]
