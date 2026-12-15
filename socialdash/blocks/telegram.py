"""Telegram channel: the `telegram` and `telegram-stats` snapshots.

- telegram (hourly): data.participants, subscribers now;
- telegram-stats (daily): Telegram graphs, already parsed by the collector into
  {series: {UTC date: value}}, views_per_post and the posts of the collector's POSTS_DAYS (91 days).

The channel is the source's `channel` setting: it gives the card's "@channel" handle and the post links
https://t.me/<channel>/<id>. No setting: an empty handle, posts without links, the rest is built.

A graph, views_per_post and posts come from the latest snapshot; if a part is missing there
(a failed daily run), from an earlier one, but not older than 48 h: a failed part does not
vanish from the page for a day and does not freeze there for long.
A row with an unparsable timestamp is skipped instead of taking the whole block down.

History deeper than the API window. Telegram decides how many days the graphs hold: the request has no range.
So every series of the fresh graph is extended into the past with days from earlier snapshots, only with days
before its first day: older data never overrides fresh data and does not patch gaps inside the fresh series.
This is how the 180 days of views needed to compare the 90-day window with the previous 90 build up.

Windows (blocks.WINDOWS). Views and forwards over a window are summed only when the series has every day of the
window: a sum over part of the window would pose as the whole window. A series that starts after the first day of
the window gives None and a note saying which day it starts and that it builds up with snapshots; the same for
the comparison with the previous window. A series older than the window but with days missing inside it (a graph
stitched from snapshots with a gap: the machine was off longer than Telegram keeps) gives None and the hint
"no data for {day}, the window fills up on {day}". Subscriber growth covers exactly the window's days
(series.delta): a series shorter than the window gets the same note; no point on the window's first day or a
stale series gets the blocks.delta_gap hint.
"""
import re
from datetime import date, datetime

from .. import series
from ..ctx import Ctx
from ..i18n import N_, day_list, day_short, number, t, tn
from . import (SPARK_DAYS, WINDOWS, captured_at, card_base, days_since_post, delta_gap, post_streak, is_day,
               latest_part, metric, no_posts, num, parse_time, posts_in_window, safe_part, views_part,
               views_total, window_sum)

TITLE = "Telegram"
POST_URL = "https://t.me/{}/{}"
USERNAME = re.compile(r"[A-Za-z0-9_]{1,64}")   # a public name: the only thing that is safe in a link
BLANK_POST = N_("post without text")
GROWTH = "Total followers"
JOINED, LEFT = "Joined", "Left"
VIEWS, SHARES = "Views", "Shares"
VIEWS_LABEL = N_("views")       # the card's "views" mode: Views of the interactions graph
PULSE = N_("post reach")
POSTS = N_("posts")
BEST = N_("best post")
TOP_SOURCES = 3
STATS = "telegram-stats"


def channel(ctx: Ctx) -> str | None:
    """The channel's public name from the channel setting. Takes "@name" and a t.me/name link too:
    that is how it is usually copied. No setting, or not a name there (an invite, an id) -> None."""
    raw = ctx.settings("telegram").get("channel")
    if not isinstance(raw, str):
        return None
    name = raw.strip().removeprefix("https://").removeprefix("http://").removeprefix("t.me/")
    name = name.strip("/").removeprefix("@")
    return name if USERNAME.fullmatch(name) else None


def _latest_stats(ctx: Ctx, pick):
    """pick(data) of the latest telegram-stats snapshot, else of one not older than 48 h (blocks.latest_part)."""
    return latest_part(ctx, STATS, pick)


def _points(raw) -> dict[str, float]:
    """A graph series: only numeric points keyed by a date."""
    if not isinstance(raw, dict):
        return {}
    return {day: value for day, value in raw.items() if is_day(day) and num(value) is not None}


def _graph(ctx: Ctx, name: str) -> dict[str, dict[str, float]]:
    """Graph {series: {UTC date: value}}: the fresh one (blocks.latest_part), each series extended into the past
    with days of earlier snapshots that have already left the API window. No fresh graph -> {}: an old snapshot
    does not pose as the current one, however much history it holds."""
    def pick(data):
        graphs = data.get("graphs")
        graph = graphs.get(name) if isinstance(graphs, dict) else None
        return graph if isinstance(graph, dict) and graph else None
    fresh = _latest_stats(ctx, pick)
    if not fresh:
        return {}
    graph = {label: _points(raw) for label, raw in fresh.items()}
    # newest to oldest: a day comes from the freshest snapshot that still had it
    for snap in reversed(ctx.snapshots(STATS)):
        data = snap.get("data")
        older = pick(data) if isinstance(data, dict) else None
        if older is None:
            continue
        for label, points in graph.items():
            if points:
                first = min(points)
                points.update({day: v for day, v in _points(older.get(label)).items() if day < first})
    return graph


def _series(graph: dict, name: str | None) -> dict[str, float]:
    """A graph series by name; no such series -> {}."""
    return _points(graph.get(name)) if name is not None else {}


def followers_daily(ctx: Ctx) -> dict[str, float]:
    """Subscribers by day: Total followers of the growth graph (no such series: the first one), with the
    local-day closes of the participants snapshots on top (own points override the graph)."""
    growth = _graph(ctx, "growth")
    daily = _series(growth, GROWTH if GROWTH in growth else next(iter(growth), None))
    points = []
    for snap in ctx.snapshots("telegram"):
        data = snap.get("data")
        value = num(data.get("participants")) if isinstance(data, dict) else None
        ts = parse_time(snap.get("captured_at"))
        if value is not None and ts:
            points.append((ts, value))
    daily.update(series.daily_close(points))
    return dict(sorted(daily.items()))


def joined_left(ctx: Ctx) -> list[list]:
    """charts.telegram_joined_left: [[date, joined, left]] over SPARK_DAYS days (the page cuts it to the window);
    left is a non-negative number (the sign in the Telegram graph is undocumented), the page draws it downwards."""
    graph = _graph(ctx, "followers")
    joined, left = _series(graph, JOINED), _series(graph, LEFT)
    return [[day, joined.get(day), abs(left[day]) if day in left else None]
            for day in series.date_range(ctx.today, SPARK_DAYS)]


def _posts(ctx: Ctx) -> list[tuple[datetime, dict]] | None:
    """Posts of the fresh snapshot with a parsed date, newest first; no posts in any snapshot -> None."""
    rows = _latest_stats(ctx, lambda data: data.get("posts") if isinstance(data.get("posts"), list) else None)
    if rows is None:
        return None
    dated = [(ts, post) for post in rows if isinstance(post, dict) and (ts := parse_time(post.get("date")))]
    return sorted(dated, key=lambda pair: pair[0], reverse=True)


def post_times(ctx: Ctx) -> list[datetime] | None:
    """Times of the fresh snapshot's posts (posting activity by week); no posts in any snapshot -> None."""
    return None if (posts := _posts(ctx)) is None else [ts for ts, _ in posts]


def _url(post: dict, name: str | None) -> str | None:
    """https://t.me/<channel>/<id>; no channel set or the id is not a number -> None."""
    pid = post.get("id")
    return POST_URL.format(name, pid) if name and isinstance(pid, int) and not isinstance(pid, bool) else None


def _text(post: dict) -> str:
    text = post.get("text")
    return (text.strip() if isinstance(text, str) else "")[:80] or t(BLANK_POST)


def recent_posts(ctx: Ctx, n: int = 5) -> list[dict] | dict:
    """The last n posts (Post): views, forwards, reactions; empty text -> "post without text".
    No posts in any snapshot -> the no_posts() tile: unknown, not "no posts"."""
    posts = _posts(ctx)
    if posts is None:
        return no_posts()
    name = channel(ctx)
    return [{"date": ts.isoformat(timespec="seconds"),
             "text": _text(post),
             "url": _url(post, name),
             "metrics": [metric(t("views"), num(post.get("views"))),
                         metric(t("forwards"), num(post.get("forwards"))),
                         metric(t("reactions"), num(post.get("reactions")))]}
            for ts, post in posts[:n]]


def _covers(daily: dict[str, float], end: str, days: int) -> bool:
    """The series starts no later than the first day of the days-long window ending on end."""
    return bool(daily) and min(daily) <= series.date_add(end, -(days - 1))


def _missing(daily: dict[str, float], end: str, days: int) -> list[str]:
    """Days of the days-long window ending on end that the series daily lacks, ascending."""
    return [day for day in series.date_range(end, days) if day not in daily]


def _window_total(daily: dict[str, float], end: str, days: int) -> int | float | None:
    """Sum of the series over the window ending on end, only when the series has every day of the window,
    otherwise None: the series is shorter or has a gap, and a sum over less time would carry the whole
    window's label."""
    return None if _missing(daily, end, days) else window_sum(daily, end, days)


def _gap_hint(daily: dict[str, float], end: str, days: int, today: str) -> str | None:
    """Hint for the sum of the days-long window ending on end that is missing because of a gap: the series
    starts no later than the window's first day, but some days of the window have no point:
    "no data for {day} [and N more days], the window fills up on {day}" (the same text as Habr's).

    A gap in the stitched series stays forever: Telegram never returns days older than the fresh graph again.
    The window becomes complete once its first day moves past the last missing day u, that is, when the end of
    the windows reaches u + days; the end lags behind today by as many days as now, hence the date. A complete
    window or a series shorter than the window -> None: the card note explains a short series (_history_notes)."""
    if not _covers(daily, end, days):
        return None
    missing = _missing(daily, end, days)
    if not missing:
        return None
    more = len(missing) - 1
    lag = (date.fromisoformat(today) - date.fromisoformat(end)).days
    full = day_short(series.date_add(missing[-1], days + lag))
    if more:
        return tn(more, "no data for {day} and {n} more day, the window fills up on {full}",
                  "no data for {day} and {n} more days, the window fills up on {full}",
                  day=day_short(missing[0]), full=full)
    return t("no data for {day}, the window fills up on {full}", day=day_short(missing[0]), full=full)


def _views(daily: dict[str, float], today: str) -> dict | None:
    """The "views" mode (blocks.views_part), but the total of a window in which the series lacks a day is None:
    views_part sums the known days of the window."""
    v = views_part(t(VIEWS_LABEL), daily, today)
    if v is not None:
        for w in WINDOWS:
            if _missing(daily, v["end"], int(w)):
                v["total"][w] = None
    return v


def _post_count(posts, today: str, days: int) -> int | None:
    """Posts in the window. The snapshot's list reaches the collector's POSTS_DAYS (91 days) back from the
    snapshot time, before the first day of any window, so the 90-day count is complete."""
    return None if posts is None else len(posts_in_window(posts, today, days))


def _best_post(posts, today: str, days: int, name: str | None) -> dict:
    """The window's "best post": the most views among the window's posts, hint: a link to the post."""
    found = [post for post in posts_in_window(posts or [], today, days) if num(post.get("views")) is not None]
    if not found:
        return metric(t(BEST), None)
    best = max(found, key=lambda post: post["views"])
    return metric(t(BEST), best["views"], _url(best, name))


def _pulse(ctx: Ctx) -> dict:
    """Post reach: views_per_post.current, hint: previous (week over week)."""
    vpp = _latest_stats(ctx, lambda data: data.get("views_per_post")
                        if isinstance(data.get("views_per_post"), dict) else None) or {}
    current, previous = num(vpp.get("current")), num(vpp.get("previous"))
    return metric(t(PULSE), round(current) if current is not None else None,
                  t("a week ago: {value}", value=number(round(previous))) if previous is not None else None)


def _sources_note(ctx: Ctx) -> str | None:
    """The note "new subscribers by source": shares of the sources graph series, top 3, %, over the longest
    window (SPARK_DAYS). One note for all windows, so it names its period: "last 90 days", or "since {day}"
    when the graph is shorter."""
    graph = _graph(ctx, "sources")
    window = series.date_range(ctx.today, SPARK_DAYS)
    in_window = set(window)
    totals = {name: sum(v for day, v in _series(graph, name).items() if day in in_window) for name in graph}
    total = sum(totals.values())
    if total <= 0:
        return None
    first = min(day for name in graph for day in _series(graph, name))
    top = sorted(totals.items(), key=lambda kv: kv[1], reverse=True)[:TOP_SOURCES]
    shares = ", ".join(t("{name} {percent}%", name=name, percent=number(round(v / total * 100)))
                       for name, v in top if v > 0)
    if first <= window[0]:
        return t("new subscribers by source, last {days}: {sources}", days=day_list([str(SPARK_DAYS)]),
                 sources=shares)
    return t("new subscribers by source since {day}: {sources}", day=day_short(first), sources=shares)


def _history_notes(daily: dict[str, float], views: dict[str, float], end: str, today: str) -> list[str]:
    """Why a window shows "—": the series is shorter than the window. Without a note "—" for 90 days would read
    as a failure.
    - growth: the subscriber series starts after the first day of the growth window. The window ends on its last
      day (series.delta_end: today, or yesterday while there is no point for today), as growth itself is counted:
      otherwise, until today's snapshot, a window short of one day would stay "—" without explanation. A stale
      series (no point today or yesterday) gets no note: the blocks.delta_gap hint names the reason;
    - views and forwards: the interactions graph starts after the first day of the window (by end);
    - comparison with the previous window: it needs two full windows in a row, and the series is shorter; the
      note says when it will be long enough if snapshots are taken every day. Only days of the series in a row
      up to end count: days before a gap (a graph stitched from snapshots with a gap) do not help the
      comparison until the gap leaves both windows.
    No series at all (statistics unavailable to the channel): no note about it, the health row shows the reason."""
    notes = []
    growth_end = series.delta_end(daily, today)
    short = [w for w in WINDOWS if growth_end and min(daily) > series.date_add(growth_end, -int(w))]
    if short:
        notes.append(t("no growth over {days} yet: subscriber history starts {day} and builds up with snapshots",
                       days=day_list(short), day=day_short(min(daily))))
    if not views:
        return notes
    first = min(views)
    short = [w for w in WINDOWS if not _covers(views, end, int(w))]
    if short:
        notes.append(t("no views and forwards over {days} yet: the Telegram graph starts {day} and builds up "
                       "with snapshots", days=day_list(short), day=day_short(first)))
    have = 0                                   # days of the series in a row up to end inclusive
    while series.date_add(end, -have) in views:
        have += 1
    for w in WINDOWS:
        days = int(w)
        if days <= have < 2 * days:
            ready = series.date_add(today, 2 * days - have)
            notes.append(tn(days, "comparison with the previous {n} day appears around {day}: it needs {need} days "
                                  "of views, {have} so far",
                            "comparison with the previous {n} days appears around {day}: it needs {need} days "
                            "of views, {have} so far",
                            day=day_short(ready), need=number(2 * days), have=number(have)))
    return notes


def card(ctx: Ctx, daily: dict[str, float]) -> dict:
    """The Telegram card: audience, the "views" mode (channel views by day), the period block (growth, channel
    views, forwards, posts, best post for each window of WINDOWS), the pulse (post reach), where new subscribers
    come from, notes on short history, freshness. Secondary parts go through safe_part.
    A window value missing for a reason other than short history (the _history_notes cover that) gets a hint:
    growth from blocks.delta_gap, views and forwards from _gap_hint; forwards do not repeat the same hint:
    the page writes hints as lines under the numbers."""
    name = channel(ctx)
    c = card_base(TITLE, f"@{name}" if name else "", daily, ctx.today)
    interactions = safe_part(_graph, ctx, "interactions") or {}
    views, shares = _series(interactions, VIEWS), _series(interactions, SHARES)
    c["views"] = safe_part(_views, views, ctx.today)
    # forwards come from the same graph as views: the same window up to the last complete day
    graph_end = c["views"]["end"] if c["views"] else ctx.today
    posts = safe_part(_posts, ctx)
    for w in WINDOWS:
        days = int(w)
        growth, viewed = c["delta"][w], views_total(c, w)
        shared = safe_part(_window_total, shares, graph_end, days)
        view_hint = safe_part(_gap_hint, views, graph_end, days, ctx.today) if viewed is None and c["views"] else None
        share_hint = safe_part(_gap_hint, shares, graph_end, days, ctx.today) if shared is None else None
        c["period"][w] = [
            metric(t("growth"), growth, safe_part(delta_gap, daily, ctx.today, days) if growth is None else None),
            metric(t("channel views"), viewed, view_hint),
            metric(t("forwards"), shared, share_hint if share_hint != view_hint else None),
            metric(t(POSTS), safe_part(_post_count, posts, ctx.today, days)),
            safe_part(_best_post, posts, ctx.today, days, name) or metric(t(BEST), None),
        ]
    c["pulse"] = safe_part(_pulse, ctx) or metric(t(PULSE), None)
    note = safe_part(_sources_note, ctx)
    if note:
        c["notes"].append(note)
    c["notes"] += safe_part(_history_notes, daily, views, graph_end, ctx.today) or []
    c["days_since_post"] = safe_part(days_since_post, posts, ctx.today)
    c["streak"] = safe_part(post_streak, posts, ctx.today)
    c["captured_at"] = safe_part(captured_at, ctx, "telegram", STATS)
    return c
