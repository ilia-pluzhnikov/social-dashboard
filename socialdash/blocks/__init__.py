"""Shared by the blocks: fail-open wrappers, parsing of snapshot values and the common part of a platform card.

Page texts here go through i18n (t, tn, day_short); exception texts in error tiles are diagnostics and stay
English."""
import sys
import traceback
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any

from .. import series
from ..ctx import Ctx
from ..i18n import N_, day_short, t, tn
from ..timeutil import local_date, parse_ts

WINDOWS = ("7", "30", "90")              # page windows in days: the only place that lists them
SPARK_DAYS = max(int(w) for w in WINDOWS)   # length of daily series for the lines: the page cuts it to the window
FALLBACK_MAX_AGE = timedelta(hours=48)   # how old a snapshot may be to still lend a part
NO_POSTS_SNAPSHOT = N_("no snapshot with posts")


def num(value) -> int | float | None:
    """A number as is; bool, string, null and the rest -> None."""
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def is_day(value) -> bool:
    """Key of a daily series: a YYYY-MM-DD string."""
    try:
        return len(value) == 10 and bool(date.fromisoformat(value))
    except (TypeError, ValueError):
        return False


def parse_time(value) -> datetime | None:
    """Timestamp from a snapshot -> aware UTC; not a string or unparsable -> None.

    parse_ts raises ValueError, OverflowError (a year past 9999 after the shift to UTC) and OSError:
    a row with such a timestamp is skipped instead of taking the block down.
    """
    if not isinstance(value, str):
        return None
    try:
        return parse_ts(value)
    except (ValueError, OverflowError, OSError):
        return None


def earliest_time(*values) -> datetime | None:
    """The earliest parsable timestamp of values (parse_time); none -> None.

    A Meta token expires by two fields: expires_at (the token itself; null — never, like a page token) and
    data_access_expires_at (access to data). The token stops working at the first of them: for a user
    token expires_at is about 60 days away, data access about 90."""
    times = [ts for ts in map(parse_time, values) if ts is not None]
    return min(times) if times else None


def _has_data(value) -> bool:
    """Anything known inside: a dict counts by its values (a part with only nulls is not data)."""
    return any(map(_has_data, value.values())) if isinstance(value, dict) else value is not None


def token_expiry(snap: dict | None, *values) -> datetime | None:
    """The earliest expiry of values (earliest_time) that the snapshot snap does not disprove.

    A snapshot taken after an expiry and holding data besides the token part shows that the date did not stop
    access: Meta went on returning Instagram data after data_access_expires_at. Such a date is skipped, or the
    page would say "token expired" over fresh numbers. If only the token part came, the date stands."""
    data = snap.get("data") if snap else None
    taken = parse_time(snap.get("captured_at")) if snap else None
    alive = isinstance(data, dict) and any(_has_data(v) for k, v in data.items() if not k.startswith("token"))
    if alive and taken is not None:
        values = [v for v in values if (ts := parse_time(v)) is None or ts > taken]
    return earliest_time(*values)


def no_posts() -> dict:
    """recent_posts tile when there is no snapshot with posts: the page writes "no data: ...".
    An empty list [] is for a live snapshot without posts: "no posts" is true there."""
    return {"error": t(NO_POSTS_SNAPSHOT)}


def metric(label: str, value, hint: str | None = None) -> dict:
    """Metric of a card or a post: {"label", "value", "hint"}; label and hint are page text."""
    return {"label": label, "value": value, "hint": hint}


def window_sum(daily: dict[str, float], today: str, days: int) -> int | float | None:
    """Sum of a daily series over days days up to today inclusive; no points -> None."""
    values = [daily[d] for d in series.date_range(today, days) if d in daily]
    return sum(values) if values else None


def latest_part(ctx: Ctx, key: str, pick: Callable[[dict], Any]) -> Any:
    """pick(data) of the latest snapshot of key; None there -> from an earlier snapshot, but not older
    than FALLBACK_MAX_AGE from ctx.now.

    A bridge over one failed daily run: without the limit a part that fails every day would hang
    frozen for weeks while health is green. The latest snapshot itself is taken at any age: health
    already shows it as stale (threshold 26 h).
    """
    snaps = [snap for snap in ctx.snapshots(key) if isinstance(snap.get("data"), dict)]
    for i, snap in enumerate(reversed(snaps)):
        if i > 0:
            ts = parse_time(snap.get("captured_at"))
            if ts is None or ctx.now - ts > FALLBACK_MAX_AGE:
                continue
        value = pick(snap["data"])
        if value is not None:
            return value
    return None


def days_since_post(posts: list[tuple[datetime, dict]] | None, today: str) -> int | None:
    """Calendar local days since the first (newest) post of the list; no posts -> None."""
    if not posts:
        return None
    return (date.fromisoformat(today) - date.fromisoformat(local_date(posts[0][0]))).days


def post_streak(posts: list[tuple[datetime, dict]] | None, today: str) -> int | None:
    """🔥 streak: how many local days in a row had at least one post, counting from today. No post today
    yet -> from yesterday: the day is not over, the streak is not broken. Last post before yesterday -> 0;
    no posts -> None (as days_since_post). The streak is no longer than the post list: 90 days for Telegram,
    50 media for Instagram."""
    if not posts:
        return None
    days = {local_date(ts) for ts, _ in posts}
    day = today if today in days else series.date_add(today, -1)
    n = 0
    while day in days:
        n += 1
        day = series.date_add(day, -1)
    return n


def posts_in_window(posts: list[tuple[datetime, dict]], today: str, days: int) -> list[dict]:
    """Posts of a (time, post) list whose local date is within days days up to today inclusive."""
    window = set(series.date_range(today, days))
    return [post for ts, post in posts if local_date(ts) in window]


def captured_at(ctx: Ctx, *keys: str) -> str | None:
    """The newest captured_at among the latest snapshots of keys (ISO UTC); none -> None."""
    stamps = [ts for key in keys
              if (snap := ctx.latest(key)) and (ts := parse_time(snap.get("captured_at")))]
    return max(stamps).isoformat(timespec="seconds") if stamps else None


def safe(fn: Callable[..., Any], *args: Any) -> Any:
    """fn(*args); an exception -> tile {"error": ...} (a diagnostic, English), traceback to stderr."""
    try:
        return fn(*args)
    except Exception as e:
        traceback.print_exc(file=sys.stderr)
        return {"error": f"{type(e).__name__}: {e}"[:200]}


def safe_part(fn: Callable[..., Any], *args: Any) -> Any:
    """A secondary part of a card: an exception -> None, traceback to stderr.

    A failed pulse, note or "days since post" does not turn the whole card into an error tile.
    """
    try:
        return fn(*args)
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return None


def delta_gap(daily: dict[str, float], today: str, days: int) -> str | None:
    """Hint for growth over days days that is missing for a reason other than short history (series.delta):
    - the series is stale, no point today or yesterday: "last snapshot: {day}";
    - no point on the first day of the window although the series started earlier (the machine did not
      collect that day): "no snapshot on {day}".
    Growth known, no series or a series younger than the window -> None: the block explains short history
    with its own hint ("history starts {day}...")."""
    known = sorted(d for d in daily if is_day(d) and d <= today)
    if not known:
        return None
    end = series.delta_end(daily, today)
    if end is None:
        return t("last snapshot: {day}", day=day_short(known[-1]))
    start = series.date_add(end, -days)
    if start in daily or known[0] > start:
        return None
    return t("no snapshot on {day}", day=day_short(start))


def growth_hint(daily: dict[str, float], today: str, days: int) -> str | None:
    """Why there is no growth for the window when the follower series is younger than the window: the API
    returns only the current number, snapshots build the history, and the window fills up in that many days.

    Younger by the last day of the windows (series.delta_end: today, or yesterday while there is no
    snapshot for today), as growth itself is counted. The time is counted from today: the window is filled
    by the snapshot of day min(daily) + days; if that is today (today's snapshot is not there yet), "after
    today's snapshot". No series, a stale one or one old enough (growth is missing for another reason) ->
    None: delta_gap then names the reason."""
    end = series.delta_end(daily, today) if daily else None
    if end is None:
        return None
    first = min(daily)
    if first <= series.date_add(end, -days):
        return None
    left = (date.fromisoformat(first) - date.fromisoformat(today)).days + days
    if left > 0:
        return tn(left, "follower history builds up from snapshots, the API does not return it — growth "
                        "appears in {n} day",
                  "follower history builds up from snapshots, the API does not return it — growth "
                  "appears in {n} days")
    return t("follower history builds up from snapshots, the API does not return it — growth appears "
             "after today's snapshot")


def _diff(daily: dict[str, float], day: str, prev: str) -> float | None:
    if day not in daily or prev not in daily:
        return None
    return daily[day] - daily[prev]


def card_base(title: str, handle: str, daily: dict[str, float], today: str) -> dict:
    """Card without platform fields: audience, deltas per WINDOWS, today/yesterday, a SPARK_DAYS-day series.
    A window's delta covers exactly its days (series.delta): a gap at the window edge or a stale series gives
    None, and delta_gap gives the reason for the hint.
    today and yesterday here are growth over today's and yesterday's local days: close(today) − close(yesterday)
    and close(yesterday) − close(day before). That is honest only for a series captured every hour. After
    building the card render.py calls set_cadence: it sets cadence (the plan of the series' job) and step_end,
    and for a daily series (one snapshot a day, 00:45 local time by default) rewrites today and yesterday as
    the last two daily steps.
    views is the "views" mode (views_part); None — the platform has no views series and no switch."""
    yesterday = series.date_add(today, -1)
    return {
        "title": title,
        "handle": handle,
        "audience": series.value_on_or_before(daily, today),
        "delta": {w: series.delta(daily, today, int(w)) for w in WINDOWS},
        "today": _diff(daily, today, yesterday),
        "yesterday": _diff(daily, yesterday, series.date_add(today, -2)),
        "spark": [[d, daily.get(d)] for d in series.date_range(today, SPARK_DAYS)],
        "views": None,
        "period": {w: [] for w in WINDOWS},
        "pulse": None,
        "days_since_post": None,
        "streak": None,
        "captured_at": None,
        "notes": [],
    }


def set_cadence(card, plan: str, today: str) -> None:
    """Adds cadence and step_end to a platform or custom metric card; leaves an error tile or a non-dict alone.

    plan is the plan of the job that collects the card's audience series (jobs: for a platform the job whose
    key is its name, for a metric its plan). cadence is "hourly" for the hourly plan, otherwise "daily".
    - "hourly": today and yesterday as card_base computed them (growth over today's and yesterday's local
      days), step_end — None.
    - "daily": one snapshot a day (00:45 local time by default), so close(today) − close(yesterday) is growth
      over the previous day, not today. today and yesterday are the last two daily steps of card["spark"]:
      the end is the last day with a point among (today, yesterday), as series.delta_end; today =
      point(end) − point(end − 1), yesterday = point(end − 1) − point(end − 2); any point missing — None.
      step_end is the end date (YYYY-MM-DD); no point today or yesterday (stale series) — None."""
    if not isinstance(card, dict) or "error" in card:
        return
    cadence = "hourly" if plan == "hourly" else "daily"
    if cadence == "hourly":
        card.update(cadence=cadence, step_end=None)
        return
    spark = card.get("spark")
    daily = {p[0]: p[1] for p in spark if isinstance(p, (list, tuple)) and len(p) == 2
             and is_day(p[0]) and num(p[1]) is not None} if isinstance(spark, list) else {}
    end = series.delta_end(daily, today)
    prev = series.date_add(end, -1) if end else None
    card.update(cadence=cadence, step_end=end,
                today=_diff(daily, end, prev) if end else None,
                yesterday=_diff(daily, prev, series.date_add(prev, -1)) if prev else None)


def views_total(card: dict, w: str) -> int | float | None:
    """The "views" figure of the period block: the same number as on top in the "views" mode, so one label
    has one value on a card. No such mode (no series, or views_part failed) -> None."""
    views = card.get("views")
    return views["total"].get(w) if isinstance(views, dict) else None


def _full_sum(daily: dict[str, float], end: str, days: int) -> int | float | None:
    """Sum over days days up to end inclusive, only when every day is known; otherwise None."""
    window = series.date_range(end, days)
    return sum(daily[d] for d in window) if all(d in daily for d in window) else None


def _change(cur, prev) -> float | None:
    """Change vs the previous window as a share (0.35 = +35%); unknown, or the previous is 0 or less -> None."""
    if num(cur) is None or num(prev) is None or prev <= 0:
        return None
    return round(cur / prev - 1, 4)


def views_part(label: str, daily: dict[str, float], today: str, end: str | None = None,
               totals: dict[str, tuple] | None = None) -> dict | None:
    """The card's "views" mode from the daily series daily (date -> views that day).

    end is the last day of the windows. By default the day before the series' last day, but not later
    than yesterday: a source's last day is almost always partial (captured mid-day), today even more so.
    A source with complete days (YouTube: data_through) passes end itself.
    - total — sum over the window (WINDOWS) up to end (as window_sum: known days);
    - change — share vs the same previous window, only when both windows are fully known;
    - days — [[end − 1, v], [end, v]]; spark — SPARK_DAYS days up to end; v unknown -> None.
    totals {window: (now, previous window)} replaces total and change when a sum of days does not work
    (Instagram: reach over a window counts unique accounts, it is not a sum of daily reach).
    Neither a series nor totals -> None: the card has no "views" mode."""
    known = {d: v for d, v in daily.items() if is_day(d) and num(v) is not None}
    has_totals = any(num((totals.get(w) or (None, None))[0]) is not None for w in WINDOWS) if totals else False
    if not known and not has_totals:
        return None
    if end is None:
        end = min(series.date_add(max(known), -1) if known else today, series.date_add(today, -1))
    total, change = {}, {}
    for w in WINDOWS:
        days = int(w)
        if totals is not None:
            cur, prev = totals.get(w) or (None, None)
            total[w], change[w] = num(cur), _change(cur, prev)
        else:
            total[w] = window_sum(known, end, days)
            change[w] = _change(_full_sum(known, end, days), _full_sum(known, series.date_add(end, -days), days))
    return {
        "label": label,
        "end": end,
        "total": total,
        "change": change,
        "days": [[d, known.get(d)] for d in series.date_range(end, 2)],
        "spark": [[d, known.get(d)] for d in series.date_range(end, SPARK_DAYS)],
    }
