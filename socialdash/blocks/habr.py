"""Habr: the `habr` snapshot once a day (plan daily), a compact card.

The author's login is the login setting of [sources.habr]: it gives the card handle. Publication links do
not depend on the login: /ru/articles/<id>/.

- data.followers / karma / karma_votes / rating / rating_pos / counts — the profile at snapshot time;
  the API has no history, the series build up from our own snapshots from the first run;
- data.publications — every publication of the author (id, published_at, title ≤ 80, views, comments,
  favorites, score). A list that failed in the collector has no key: such a snapshot is no good for
  publications and days, but its profile is used. The block also survives a snapshot of any other format,
  with no exception.

Page windows (blocks.WINDOWS). Habr gives no past days, so per window only what the snapshots hold is
honest, and a window that starts before its history is None (the page shows "—"), not a number for a shorter
span:
- "publications" — by publication date from the full list: right for any window from the first snapshot;
- followers and karma growth — the difference of our daily points exactly N days apart (series.delta): an
  N-day window appears N days after the first snapshot; until then, and when the snapshot on the window's
  first day is missing, None;
- views and comments — the window's sum, only when every day of it is known, otherwise None; "vs previous" —
  only when both windows are known in full, that is after 2N days of history.
A missing window gets a hint in the period block: a series younger than the window — "history starts {day},
the window fills up on {day}", days without data in the window — "no data for {day}, the window fills up
on {day}", other reasons for karma growth — blocks.delta_gap. The same hint on several metrics of a window
shows once, on the first. While the history is shorter than the longest window, the card says from which
day it builds up (_history_note).

Views per day. Habr gives only a publication's running readingCount, so the views of day D are the growth
between **the first full snapshot of date D and the first full snapshot of D+1** (the daily run after
[schedule] daily_at is the first of the date; a manual rerun later in the day does not move the boundary).
Dates follow the local day (utc_offset_hours). Rules:
- a publication in both — max(0, v₂ − v₁): Habr recounting down gives no minus;
- a new one missing from the earlier snapshot: published after it — its whole number; published before it
  (passed moderation back-dated) — skipped, it counts from the next day;
- a day is known only if the snapshots are 20–28 h apart; otherwise there is no day;
- a gap: neighbouring full snapshots of dates D and D+n (n > 1, n days ± 4 h apart: collection failed) give
  the exact sum for D..D+n−1, but not the days: the sum is not split by days. A window (blocks.WINDOWS, by
  the last known day) is full when each of its days is known itself or lies in a gap that falls inside the
  window whole; a gap the window covers only in part leaves its days in the window unknown. On the line the
  gap days are gaps: nothing is filled in.
Comments on publications follow the same rule with the comments field.

Publications for 🔥, "days without a post", the latest ones and posting activity by week come from the latest
full snapshot, or if there is none, from an earlier one at most 48 h old (blocks.latest_part).
"""
import re
from datetime import date, datetime, timedelta

from .. import series
from ..ctx import Ctx
from ..i18n import N_, day_short, number, t, tn
from ..timeutil import local_date
from . import (SPARK_DAYS, WINDOWS, captured_at, card_base, days_since_post, delta_gap, latest_part, metric,
               no_posts, num, parse_time, post_streak, posts_in_window, safe_part, views_part, views_total)

TITLE = N_("Habr")
SOURCE = KEY = "habr"                       # the config table and the snapshot file have the same name
LIST = "publications"
URL = "https://habr.com/ru/articles/{}/"    # former posts and news live here too (/ru/posts/<id>/ -> 301)
PUB_ID = re.compile(r"\d{1,12}")          # nothing else gets into a page link
LOGIN = re.compile(r"[A-Za-z0-9_-]{1,40}")   # as in the collector: nothing foreign gets into the handle
VIEWS, PUBLISHED, COMMENTS, KARMA = N_("views"), N_("publications"), N_("comments"), N_("karma")
KARMA_GROWTH = N_("karma growth")           # the period block shows the change of karma; karma is the pulse
PAIR_MIN, PAIR_MAX = timedelta(hours=20), timedelta(hours=28)   # a pair of snapshots is a day
TEXT_MAX = 80


def _snaps(ctx: Ctx) -> list[tuple[datetime, dict]]:
    """(time, data) of habr snapshots with a parsable timestamp, by time."""
    out = [(ts, snap["data"]) for snap in ctx.snapshots(KEY)
           if isinstance(snap.get("data"), dict) and (ts := parse_time(snap.get("captured_at")))]
    return sorted(out, key=lambda pair: pair[0])


def _daily(ctx: Ctx, field: str) -> dict[str, float]:
    """A profile field's value at the close of each local day."""
    return series.daily_close([(ts, value) for ts, data in _snaps(ctx) if (value := num(data.get(field))) is not None])


def followers_daily(ctx: Ctx) -> dict[str, float]:
    """Followers at the close of each local day: data.followers of habr snapshots."""
    return _daily(ctx, "followers")


def karma_daily(ctx: Ctx) -> dict[str, float]:
    return _daily(ctx, "karma")


def _complete(data: dict) -> list[dict] | None:
    """Publications of a full snapshot: the publications list; no list (failed in the collector or a snapshot
    of another format) -> None: "unknown", not "no publications"."""
    rows = data.get(LIST)
    if not isinstance(rows, list):
        return None
    return [row for row in rows if isinstance(row, dict) and isinstance(row.get("id"), str)]


def _opens(ctx: Ctx) -> list[tuple[str, datetime, dict[str, dict]]]:
    """(local date, time, {id: publication}) of the first full snapshot of each date, by date. The time is
    lists_at (the collector sets it before the list requests), without it captured_at: a publication that came
    out during the run counts as "published after the snapshot", not as back-dated."""
    out: dict[str, tuple[datetime, dict[str, dict]]] = {}
    for ts, data in _snaps(ctx):
        day = local_date(ts)
        if day not in out and (rows := _complete(data)) is not None:
            out[day] = (parse_time(data.get("lists_at")) or ts, {row["id"]: row for row in rows})
    return [(day, *out[day]) for day in sorted(out)]


def _neighbours(ctx: Ctx):
    """(day D, n days, t1, publications of D, publications of D+n): neighbouring full snapshots of dates D and
    D+n, n days ± 4 h apart (for n = 1, 20–28 h); otherwise no pair: an install or a manual rerun at the edge."""
    opens = _opens(ctx)
    for (day, t1, before), (next_day, t2, after) in zip(opens, opens[1:]):
        n = (date.fromisoformat(next_day) - date.fromisoformat(day)).days
        shift = timedelta(days=n - 1)
        if PAIR_MIN + shift <= t2 - t1 <= PAIR_MAX + shift:
            yield day, n, t1, before, after


def _growth(t1: datetime, before: dict[str, dict], after: dict[str, dict], field: str) -> list[tuple[dict, float]] | None:
    """(publication, growth of the field) between the snapshots by the module's rule. There are publications,
    but none gave a number (the field is gone from the answer) -> None: unknown, not 0."""
    out = []
    for pid, row in after.items():
        value = num(row.get(field))
        if value is None:
            continue
        if pid in before:
            if (prev := num(before[pid].get(field))) is not None:
                out.append((row, max(0, value - prev)))
        elif (published := parse_time(row.get("published_at"))) is not None and published > t1:
            out.append((row, value))
    return out if out or not after else None


def _pairs(ctx: Ctx, field: str) -> list[tuple[str, int, float]]:
    """(day D, n days, growth of the field over D..D+n−1) by neighbouring full snapshots of dates D and D+n."""
    return [(day, n, sum(inc for _, inc in grown)) for day, n, t1, before, after in _neighbours(ctx)
            if (grown := _growth(t1, before, after, field)) is not None]


def increments(ctx: Ctx, field: str) -> dict[str, float]:
    """Growth of a running publication field (views, comments) per local day: see the module docstring."""
    return {day: total for day, n, total in _pairs(ctx, field) if n == 1}


def gaps(ctx: Ctx, field: str) -> list[tuple[str, str, float]]:
    """Collection gaps: (first day, last day, growth over all their days). The sum is not split by days: a new
    publication gets almost everything on its first day; a gap counts in a window only if it lies inside whole."""
    return [(day, series.date_add(day, n - 1), total) for day, n, total in _pairs(ctx, field) if n > 1]


def views_daily(ctx: Ctx) -> dict[str, float]:
    return increments(ctx, "views")


def _last_day(daily: dict[str, float], spans: list[tuple[str, str, float]]) -> str | None:
    """The last known day: a day or the end of a gap; nothing -> None."""
    return max([*daily, *(last for _, last, _ in spans)], default=None)


def _window(daily: dict[str, float], spans: list[tuple[str, str, float]], end: str,
            days: int) -> tuple[float | None, list[str]]:
    """(sum, unknown days) of a window of days days up to end. A day is known itself or lies in a gap that
    falls inside the window whole; a gap the window covers only in part leaves its days unknown: its sum is
    not split by days. The sum exists only for a full window (no unknown days), otherwise None: a number for a
    shorter span under the window's label would be a substitution."""
    window = series.date_range(end, days)
    inside = [(first, last, total) for first, last, total in spans if window[0] <= first and last <= end]
    unknown = [d for d in window if d not in daily and not any(first <= d <= last for first, last, _ in inside)]
    if unknown:
        return None, unknown
    return sum(daily[d] for d in window if d in daily) + sum(total for _, _, total in inside), []


def _window_hint(daily: dict[str, float], spans: list[tuple[str, str, float]], days: int) -> str | None:
    """Hint for a missing window of days days (by the last known day, as in _window); a full window or nothing
    known -> None. The window becomes full when its start (on the page, today − days: the window's last day is
    yesterday) passes the last unknown day u: on u + days + 1, if collection runs every day.
    - the window starts before the first known day — "history starts {day}, the window fills up on {day}";
    - otherwise the window has days without data (collection missed a day or a pair of snapshots is not 20–28 h
      apart) — "no data for {day} [and N more days], the window fills up on {day}"."""
    end = _last_day(daily, spans)
    if end is None:
        return None
    _, unknown = _window(daily, spans, end, days)
    if not unknown:
        return None
    full = day_short(series.date_add(unknown[-1], days + 1))
    first = min([*daily, *(start for start, _, _ in spans)])
    if unknown[0] < first:
        return t("history starts {start}, the window fills up on {full}", start=day_short(first), full=full)
    more = len(unknown) - 1
    if not more:
        return t("no data for {day}, the window fills up on {full}", day=day_short(unknown[0]), full=full)
    return tn(more, "no data for {day} and {n} more day, the window fills up on {full}",
              "no data for {day} and {n} more days, the window fills up on {full}",
              day=day_short(unknown[0]), full=full)


def _views(ctx: Ctx) -> dict | None:
    """The "views" mode: full days (a pair of daily snapshots), windows by the last known day and only full ones
    (_window), "vs previous" only when both windows are full. Gap days on the line are None: the gap's sum is
    not split by days. Not a single known day and not a single full window (the first day after install or
    gaps only) -> None: no switch."""
    daily, spans = views_daily(ctx), gaps(ctx, "views")
    end = _last_day(daily, spans)
    if end is None:
        return None
    totals = {}
    for w in WINDOWS:
        days = int(w)
        cur, _ = _window(daily, spans, end, days)
        prev, _ = _window(daily, spans, series.date_add(end, -days), days)
        totals[w] = (cur, prev if cur is not None else None)
    return views_part(t(VIEWS), daily, ctx.today, end, totals)


def _publications(ctx: Ctx) -> list[tuple[datetime, dict]] | None:
    """Publications of the latest full snapshot (fallback ≤ 48 h) with a parsed date, newest first. No full
    snapshot -> None: unknown, not "no publications"."""
    rows = latest_part(ctx, KEY, _complete)
    if rows is None:
        return None
    dated = [(ts, row) for row in rows if (ts := parse_time(row.get("published_at")))]
    return sorted(dated, key=lambda pair: pair[0], reverse=True)


def post_times(ctx: Ctx) -> list[datetime] | None:
    """Publication times (posting activity by week); no full snapshot -> None."""
    return None if (pubs := _publications(ctx)) is None else [ts for ts, _ in pubs]


def _summed(daily: dict[str, float], spans: list[tuple[str, str, float]], days: int) -> float | None:
    """Sum of a full window of days days by the last known day (_window); nothing known -> None."""
    end = _last_day(daily, spans)
    return _window(daily, spans, end, days)[0] if end else None


def _karma_growth(daily: dict[str, float], today: str, days: int) -> dict:
    """"Karma growth" over days days, exactly over the window (series.delta). No growth — a hint: a series
    younger than the window (first point later than delta_end − days) — from which day history builds up and
    when the window fills up; otherwise blocks.delta_gap names the reason (no snapshot at the window's edge, a
    stale series). No series — no hint: the empty card and the health row show it."""
    value = series.delta(daily, today, days)
    if value is not None or not daily:
        return metric(t(KARMA_GROWTH), value)
    end, first = series.delta_end(daily, today), min(daily)
    if end is not None and first > series.date_add(end, -days):
        return metric(t(KARMA_GROWTH), None, t("history starts {start}, the window fills up on {full}",
                                                start=day_short(first), full=day_short(series.date_add(first, days))))
    return metric(t(KARMA_GROWTH), None, delta_gap(daily, today, days))


def _period(ctx: Ctx, card: dict, w: str) -> list[dict]:
    """The period block: views (the same number as on top), publications by publication date, comments on
    publications (days and windows as for views), karma growth. A missing window gets a hint with the reason
    (_window_hint, _karma_growth); the same hint shows once, on the first of the metrics: the page writes hints
    as lines under the numbers, and three identical lines would be noise."""
    days = int(w)
    pubs = _publications(ctx)
    views, comments = views_daily(ctx), increments(ctx, "comments")
    view_gaps, comment_gaps = gaps(ctx, "views"), gaps(ctx, "comments")
    rows = [metric(t(VIEWS), views_total(card, w), _window_hint(views, view_gaps, days)),
            metric(t(PUBLISHED), len(posts_in_window(pubs, ctx.today, days)) if pubs is not None else None),
            metric(t(COMMENTS), _summed(comments, comment_gaps, days), _window_hint(comments, comment_gaps, days)),
            _karma_growth(karma_daily(ctx), ctx.today, days)]
    seen = set()
    for row in rows:
        if row["hint"] in seen:
            row["hint"] = None
        elif row["hint"]:
            seen.add(row["hint"])
    return rows


def _empty_period() -> list[dict]:
    return [metric(t(VIEWS), None), metric(t(PUBLISHED), None), metric(t(COMMENTS), None),
            metric(t(KARMA_GROWTH), None)]


def _profile(ctx: Ctx) -> dict | None:
    """data of the latest snapshot with karma (fallback ≤ 48 h): the pulse and the note take fields of one snapshot."""
    return latest_part(ctx, KEY, lambda data: data if num(data.get("karma")) is not None else None)


def _pulse(ctx: Ctx) -> dict:
    """Karma; the hint is votes and rating (the rank, if Habr gave it)."""
    data = _profile(ctx)
    if data is None:
        return metric(t(KARMA), None)
    hint = []
    if (votes := num(data.get("karma_votes"))) is not None:
        hint.append(tn(votes, "{n} vote", "{n} votes"))
    if (rating := num(data.get("rating"))) is not None:
        pos = num(data.get("rating_pos"))
        # the rating is fractional: its decimal mark follows the page language, like the page's numbers
        hint.append(t("rating {rating}", rating=number(rating)) if pos is None
                    else t("rating {rating}, rank {rank}", rating=number(rating), rank=number(pos)))
    return metric(t(KARMA), data["karma"], " · ".join(hint) or None)


# profile counter -> its text for n
COUNT_WORDS = (("articles", lambda n: tn(n, "{n} article", "{n} articles")),
               ("posts", lambda n: tn(n, "{n} post", "{n} posts")),
               ("news", lambda n: tn(n, "{n} news item", "{n} news items")),
               ("comments", lambda n: tn(n, "{n} comment", "{n} comments")))


def _note(ctx: Ctx) -> str | None:
    """"71 articles · 195 comments" from the profile counts; zeros are skipped (Habr has no posts and news any
    more, "0 posts · 0 news items" would be noise); no counters -> None."""
    data = _profile(ctx)
    counts = data.get("counts") if data else None
    if not isinstance(counts, dict):
        return None
    parts = [words(n) for key, words in COUNT_WORDS if (n := num(counts.get(key)))]
    return " · ".join(parts) or None


def _history_note(ctx: Ctx) -> str | None:
    """While our snapshots cover less than SPARK_DAYS days (the longest window), from which day history builds
    up and when the window fills up. Without it "—" for 90-day growth and views would read as a failure. The
    window ends where growth's does (series.delta_end): today, or yesterday while there is no snapshot today;
    otherwise on the day it fills up, "—" would stay unexplained until the morning snapshot. No snapshots ->
    None: that shows without a note (health row "no snapshots")."""
    snaps = _snaps(ctx)
    if not snaps:
        return None
    dates = {local_date(ts): 1 for ts, _ in snaps}
    first = min(dates)
    full = series.date_add(first, SPARK_DAYS)   # from this day the SPARK_DAYS-day window lies in history whole
    if (series.delta_end(dates, ctx.today) or ctx.today) >= full:
        return None
    return tn(SPARK_DAYS, "Habr does not provide past days: history starts {start}, the {n}-day window fills up on {full}",
              "Habr does not provide past days: history starts {start}, the {n}-day window fills up on {full}",
              start=day_short(first), full=day_short(full))


def _url(pub: dict) -> str | None:
    pid = pub.get("id")
    return URL.format(pid) if isinstance(pid, str) and PUB_ID.fullmatch(pid) else None


def _text(pub: dict) -> str:
    title = pub.get("title")
    return (title.strip() if isinstance(title, str) else "")[:TEXT_MAX]


def recent_posts(ctx: Ctx, n: int = 3) -> list[dict] | dict:
    """The last n publications (Post): title or preview ≤ 80, link, views, comments. No full snapshot -> the
    no_posts() tile."""
    pubs = _publications(ctx)
    if pubs is None:
        return no_posts()
    return [{"date": ts.isoformat(timespec="seconds"),
             "text": _text(pub),
             "url": _url(pub),
             "metrics": [metric(t(VIEWS), num(pub.get("views"))), metric(t(COMMENTS), num(pub.get("comments")))]}
            for ts, pub in pubs[:n]]


def handle(ctx: Ctx) -> str | None:
    """"@login" from the login setting; none, or it does not look like a Habr login -> None: a card without a handle."""
    login = ctx.settings(SOURCE).get("login")
    login = login.strip().removeprefix("@") if isinstance(login, str) else ""
    return f"@{login}" if LOGIN.fullmatch(login) else None


def card(ctx: Ctx, daily: dict[str, float]) -> dict:
    """The Habr card: followers, the "views" mode (days by a pair of snapshots), the period block (views,
    publications, comments, karma growth), the pulse is karma, notes are the profile counters and (while the
    history is shorter than the longest window) from which day it builds up, 🔥 and days without a post over
    all publications, freshness. Secondary parts go through safe_part."""
    c = card_base(t(TITLE), handle(ctx), daily, ctx.today)
    c["views"] = safe_part(_views, ctx)
    for w in WINDOWS:
        c["period"][w] = safe_part(_period, ctx, c, w) or _empty_period()
    c["pulse"] = safe_part(_pulse, ctx) or metric(t(KARMA), None)
    for part in (_note, _history_note):
        note = safe_part(part, ctx)
        if note:
            c["notes"].append(note)
    pubs = safe_part(_publications, ctx)
    c["days_since_post"] = safe_part(days_since_post, pubs, ctx.today)
    c["streak"] = safe_part(post_streak, pubs, ctx.today)
    c["captured_at"] = safe_part(captured_at, ctx, KEY)
    return c
