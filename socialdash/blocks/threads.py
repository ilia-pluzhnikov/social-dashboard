"""Threads: the card, posts and the weekly chart of one account.

Two own snapshots:
- `threads` (collectors/threads_insights.py, daily): followers, views by day over 182 days,
  reactions and clicks over the page windows ("w7", "w30", "w90"), username and the token expiry;
- `threads-posts` (collectors/threads_posts.py, daily): own posts of 13 weeks, with metrics for
  the 10 latest posts and the others not older than 30 days.

Period windows (WINDOWS: 7, 30, 90 days):
- reactions and clicks are the window sums of the latest snapshot; the API returns them for 90 days
  at once. A snapshot of the older collector without "w90" gives None and a card note, not an exception;
- views are the sum of the daily series, only when every day of the window is known. The collector takes
  182 days of the series, so the sum and the change vs the previous 90 days exist from the first snapshot.
  While the series does not reach the start of the window (the older collector's snapshots held 30 days)
  or the window has days without data (a piece of the series failed), the sum is None with a hint
  (SHORT_VIEWS, or "no data for {day}"): a sum of the known days would pass 30 days off as 90;
- growth comes only from own snapshots: the API returns followers_count without history. A window fills
  up once the snapshots are that many days old; until then None with a hint saying when. Growth covers
  exactly the window's days (series.delta): no snapshot on the window's first day or a stale series
  also gives None, and the hint then comes from blocks.delta_gap.

Weeks of the views chart work the same way: a week's sum only over all of its days (the current week up to
yesterday), otherwise None, not a sum of two days under a week's label.

Post history is stitched from all threads-posts snapshots by id: a snapshot sees only 13 weeks, and older
posts stay in past snapshots. A post metric comes from the freshest snapshot where it is not null: the
collector stops asking about posts older than 30 days (but for the 10 latest), and the last known value stays. A deleted post does
not disappear from history: the API will not say anything more about it.

Account views are the `views` metric of the Threads API. Meta's documentation calls it "profile views",
but the series matches the Views chart of the built-in Threads insights: these are views of all posts.

Any metric may be null; a post or a snapshot with an unparsable timestamp is skipped instead of taking the
whole block down.
"""
from collections import Counter
from datetime import date, datetime, timedelta

from .. import series
from ..ctx import Ctx
from ..i18n import N_, day_list, day_short, t, tn
from ..timeutil import iso_week
from . import (SPARK_DAYS, WINDOWS, captured_at, card_base, days_since_post, delta_gap, is_day, metric,
               no_posts, num, parse_time, post_streak, safe_part, views_part, views_total)

SOURCE = "threads"            # the [sources.threads] table of the config
KEY = "threads"               # threads_insights.py snapshots
POSTS_KEY = "threads-posts"   # threads_posts.py snapshots
TITLE = "Threads"
REACTIONS = ("likes", "replies", "reposts", "quotes")
POST_METRICS = ("views",) + REACTIONS
VIEWS = N_("views")           # the account's views metric: all posts, not the profile
# weeks on the charts.threads_weekly chart: cover the page's longest window (90 days -> 13),
# as many as overview.content_weeks
WEEKS = -(-SPARK_DAYS // 7)
TEXT_MAX = 80
SHORT_VIEWS = N_("the daily series does not reach the start of the window yet")


def _sum_all(values) -> int | float | None:
    """The sum if every term is known; any null -> None (no undercounting)."""
    values = [num(v) for v in values]
    return None if None in values else sum(values)


def _own_data(ctx: Ctx) -> dict:
    snap = ctx.latest(KEY)
    return snap["data"] if snap else {}


def followers_daily(ctx: Ctx) -> dict[str, float]:
    """Followers at the close of each local day: data.followers of the threads snapshots."""
    points = []
    for snap in ctx.snapshots(KEY):
        data = snap.get("data")
        value = num(data.get("followers")) if isinstance(data, dict) else None
        ts = parse_time(snap.get("captured_at"))
        if value is not None and ts:
            points.append((ts, value))
    return series.daily_close(points)


def views_daily(ctx: Ctx) -> dict[str, int | float]:
    """Post views by day: the day's maximum over all threads snapshots. A snapshot's last day is
    partial; the next snapshot has the same day in full, which is larger."""
    daily: dict[str, int | float] = {}
    for snap in ctx.snapshots(KEY):
        data = snap.get("data")
        views = data.get("views_daily") if isinstance(data, dict) else None
        if not isinstance(views, dict):
            continue
        for day, value in views.items():
            if is_day(day) and num(value) is not None:
                daily[day] = max(daily.get(day, value), value)
    return dict(sorted(daily.items()))


def _posts(ctx: Ctx) -> list[tuple[datetime, dict]] | None:
    """Posts of all threads-posts snapshots merged by id, newest first; no snapshot with a post
    list -> None: unknown, not "there were no posts".

    Snapshots come in file order (the runner appends them in time order): post fields come from the
    later snapshot, a metric from the latest one where it is not null."""
    merged: dict[str, dict] = {}
    seen = False
    for snap in ctx.snapshots(POSTS_KEY):
        data = snap.get("data")
        posts = data.get("posts") if isinstance(data, dict) else None
        if not isinstance(posts, list):
            continue
        seen = True
        for post in posts:
            if not isinstance(post, dict) or post.get("id") is None:
                continue
            into = merged.setdefault(str(post["id"]), {})
            for field, value in post.items():
                if field not in POST_METRICS or num(value) is not None:
                    into[field] = value
    if not seen:
        return None
    dated = [(ts, post) for post in merged.values() if (ts := parse_time(post.get("timestamp")))]
    return sorted(dated, key=lambda pair: pair[0], reverse=True)


def post_times(ctx: Ctx) -> list[datetime] | None:
    """Times of own posts (posting activity by week); no post snapshots -> None."""
    posts = _posts(ctx)
    return None if posts is None else [ts for ts, _ in posts]


def _weeks(now: datetime, n: int) -> list[str]:
    """The last n local ISO weeks up to the week of now inclusive, ascending."""
    return [iso_week(now - timedelta(weeks=i)) for i in range(n - 1, -1, -1)]


def _week_views(daily: dict[str, int | float], week: str, today: str) -> int | float | None:
    """Views of the ISO week week ("2026-W43") from the series daily, only when every one of its days up to
    yesterday inclusive is known: all seven for a past week, Monday to yesterday for the current one, and
    today (the day is still running) if the series already has it. Any day missing -> None: a sum of two
    days under a week's label would be a substitution. No known day at all -> None."""
    year, number = week.split("-W")
    monday = date.fromisocalendar(int(year), int(number), 1).isoformat()
    days = [day for day in series.date_range(series.date_add(monday, 6), 7) if day <= today]
    if any(day not in daily for day in days if day < today):
        return None
    known = [daily[day] for day in days if day in daily]
    return sum(known) if known else None


def weekly(ctx: Ctx) -> list[dict]:
    """charts.threads_weekly: the last WEEKS (13) ISO weeks ascending, a row is
    {"week", "posts", "views"}.

    posts: own posts of the week; no post snapshots -> None in every week (unknown), while with
    snapshots a week without posts is an honest 0. views: the sum of account views over the week, only
    when every one of its days is known (_week_views); otherwise None. The current week is still running
    and its sum is partial: the page marks it itself."""
    posts = _posts(ctx)
    per_week = Counter(iso_week(ts) for ts, _ in posts) if posts is not None else None
    daily = views_daily(ctx)
    return [{"week": week,
             "posts": per_week[week] if per_week is not None else None,
             "views": _week_views(daily, week, ctx.today)}
            for week in _weeks(ctx.now, WEEKS)]


def _name(value) -> str | None:
    """The account name without @ and spaces; not a string or empty -> None."""
    if not isinstance(value, str):
        return None
    return value.strip().lstrip("@").strip() or None


def _handle(ctx: Ctx) -> str:
    """The "@name" handle: the username of the latest snapshot (the posts snapshot first), else the
    handle setting, else empty."""
    for key in (POSTS_KEY, KEY):
        snap = ctx.latest(key)
        if snap and (name := _name(snap["data"].get("username"))):
            return "@" + name
    name = _name(ctx.settings(SOURCE).get("handle"))
    return "@" + name if name else ""


def _post_metrics(post: dict) -> list[dict]:
    """Current metrics of a post: views, interactions (all reactions; any unknown -> None) and
    interactions per 1,000 views."""
    views = num(post.get("views"))
    interactions = _sum_all(post.get(key) for key in REACTIONS)
    per_1000 = round(interactions / views * 1000, 1) if interactions is not None and views else None
    return [metric(t("views"), views),
            metric(t("interactions"), interactions),
            metric(t("per 1,000 views"), per_1000)]


def recent_posts(ctx: Ctx, n: int = 5) -> list[dict] | dict:
    """The last n own posts (Post); no post snapshots -> the no_posts() tile: unknown, not
    "no posts"."""
    posts = _posts(ctx)
    if posts is None:
        return no_posts()
    out = []
    for ts, post in posts[:n]:
        text, link = post.get("text"), post.get("permalink")
        out.append({"date": ts.isoformat(timespec="seconds"),
                    "text": text[:TEXT_MAX] if isinstance(text, str) else "",
                    "url": link if isinstance(link, str) and link else None,
                    "metrics": _post_metrics(post)})
    return out


def _window_hint(daily: dict[str, int | float], end: str, days: int) -> str | None:
    """Why there is no views sum for the days-long window ending on end: the series daily does not reach the
    window's first day (SHORT_VIEWS), or the window has days without data ("no data for {day}", the first such
    day and how many more: a piece of the series failed, older collector snapshots with gaps). The whole
    window is known -> None."""
    window = series.date_range(end, days)
    if min(daily) > window[0]:
        return t(SHORT_VIEWS)
    missing = [day for day in window if day not in daily]
    if not missing:
        return None
    more = len(missing) - 1
    if more:
        return tn(more, "no data for {day} and {n} more day", "no data for {day} and {n} more days",
                  day=day_short(missing[0]))
    return t("no data for {day}", day=day_short(missing[0]))


def _views(daily: dict[str, int | float], today: str) -> tuple[dict | None, dict[str, str]]:
    """The "views" mode from the series daily, and hints {window: why} for the windows whose sum is set to None.

    views_part sums the known days of a window, and from the older collector's snapshots (30 days by day)
    "views over 90" would be a sum over 30, and with a gap inside the series a sum over less time under the
    window's label. So the sum stays only when every day of the window is known (_window_hint). views_part
    does not compute change for such a window anyway: it needs every day of both windows."""
    views = views_part(t(VIEWS), daily, today)
    if views is None:
        return None, {}
    hints = {}
    for w in WINDOWS:
        hint = _window_hint(daily, views["end"], int(w))
        if hint:
            views["total"][w] = None
            hints[w] = hint
    return views, hints


def _growth_hint(daily: dict[str, float], today: str, days: int) -> str | None:
    """Why there is no growth for the window when the follower series is younger than the window: the API
    returns only the current number (followers_count, without since/until), snapshots build the history,
    and the window fills up in that many days.

    Younger by the last day of the windows (series.delta_end: today, or yesterday while there is no
    snapshot for today), as growth itself is counted. The time is counted from today: the window is filled
    by the snapshot of day min(daily) + days; if that is today (today's snapshot is not there yet), "after
    today's snapshot". No series, a stale one or one old enough (growth is missing for another reason) ->
    None: blocks.delta_gap then names the reason."""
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


def _old_snapshot_note(own: dict) -> str | None:
    """Card note when the latest threads snapshot lacks a page window: the snapshot was taken by a collector
    from before that window existed (the current collector writes every window, a failed one as null sums)."""
    missing = [w for w in WINDOWS if f"w{w}" not in own]
    if not own or not missing:
        return None
    return t("the last Threads snapshot was taken by an older collector and has no reactions and clicks for "
             "{days}; they come with the next daily run", days=day_list(missing))


def card(ctx: Ctx, daily: dict[str, float]) -> dict:
    """The Threads card: audience, the "views" mode, the period block (growth, views, reactions, link clicks),
    the streak and days since the last post from own posts, freshness from both snapshots.
    A missing window value is None; where the reason is known, a hint: for growth, history shorter than the
    window (_growth_hint), otherwise a gap at the window edge or a stale series (blocks.delta_gap); for
    views, _window_hint."""
    c = card_base(TITLE, _handle(ctx), daily, ctx.today)
    own = _own_data(ctx)
    c["views"], view_hints = safe_part(_views, safe_part(views_daily, ctx) or {}, ctx.today) or (None, {})
    for w in WINDOWS:
        totals = own.get(f"w{w}")
        totals = totals if isinstance(totals, dict) else {}
        growth = c["delta"][w]
        why = (safe_part(_growth_hint, daily, ctx.today, int(w)) or safe_part(delta_gap, daily, ctx.today, int(w))
               if growth is None else None)
        c["period"][w] = [
            metric(t("growth"), growth, why),
            metric(t(VIEWS), views_total(c, w), view_hints.get(w)),
            metric(t("reactions"), _sum_all(totals.get(key) for key in REACTIONS)),
            metric(t("link clicks"), num(totals.get("clicks"))),
        ]
    note = safe_part(_old_snapshot_note, own)
    if note:
        c["notes"].append(note)
    posts = safe_part(_posts, ctx)
    c["days_since_post"] = safe_part(days_since_post, posts, ctx.today)
    c["streak"] = safe_part(post_streak, posts, ctx.today)
    c["captured_at"] = captured_at(ctx, KEY, POSTS_KEY)
    return c
