"""YouTube: our own `youtube` snapshot once a day, a compact card.

- data.subscribers: subscribers at snapshot time; the Data API has no history, so the series builds
  up from our snapshots. The subscriber change over a window and the 90-day line fill in as it grows:
  the change over w days appears when the first snapshot is w days old, and only with a snapshot
  exactly on the window's first day (series.delta); without it, or with a stale series, a card note
  gives the reason (_delta_notes). The series is not rebuilt backwards from Analytics growth: that
  count does not match the public counter (which is rounded), and the line would be invented.
  Analytics gained minus lost per window is in the period block from day one, under its own label and
  with the data_through date, not as "growth": it is a different count over different days than the
  change on top of the card;
- data.title, data.custom_url: the channel title and handle (@name); the card's handle comes from
  here, or else from the source's handle setting;
- data.videos: public videos among the last 50 uploads, and if all of them are younger than 97 days,
  also earlier ones within those 97 days, up to 200 uploads (id, published_at, title ≤ 80, views):
  the 13-week posting activity chart sees its early weeks too. The collector drops private, scheduled
  and unlisted videos;
- data.daily / data.data_from / data.data_through: daily YouTube Analytics. data_from is the first
  requested day (the collector asks for 186 days: the 90-day window and the same previous window for
  "vs previous 90 days" plus a lag margin), data_through is the last day with data. Analytics lags
  2–3 days, so the page windows and the pulse end at data_through, not today, and the card says
  "data through <date>".

Analytics series are merged from all snapshots field by field (a later snapshot overrides: Analytics
refines recent days). A window sum is computed only when the snapshots' reports cover the whole
window (History.spans): a day inside the requested range without a row is a day without data, while
a day outside the range is unknown, and a sum over it would be a figure for a shorter period under
the label of a longer window. A snapshot without data_from (taken before the 186-day report, with
35 days) covers days from the first day of its series: the 90-day window from such a snapshot is None
with a note why; the next daily run brings the full report, and old snapshots in a row add up to the
window by themselves. "vs previous window" works the same: only when the reports also cover the
previous window (2 × w days up to data_through).

The end of the windows (data_through) and the videos come from the last snapshot; a part missing
there comes from an earlier one no older than 48 h (blocks.latest_part). A row with an unparsable
timestamp is skipped instead of breaking the block.
"""
import re
from datetime import datetime
from typing import NamedTuple

from .. import series
from ..ctx import Ctx
from ..i18n import N_, day_list, day_short, join_and, t, tn
from . import (WINDOWS, captured_at, card_base, days_since_post, delta_gap, is_day, latest_part, metric, no_posts,
               num, parse_time, post_streak, safe_part, views_part, window_sum)

TITLE = "YouTube"            # the platform name on the page (legends, overview), not the channel title
KEY = "youtube"
VIDEO_URL = "https://www.youtube.com/watch?v={}"
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]+")     # nothing else gets into a page link
HANDLE_MAX = 100
PULSE_DAYS = 7               # the pulse is always a week, whichever window is selected
# Analytics gained minus lost over a window up to data_through. Not "growth": the top of the card is the
# change of the subscriber counter from our snapshots up to today, a different count over different days
NET_SUBS = N_("subscribers gained − lost (Analytics)")
VIEWS, MINUTES = N_("views"), N_("minutes watched")
FIELDS = ("views", "minutes", "gained", "lost")    # fields of a daily row that the collector writes
TEXT_MAX = 80


class History(NamedTuple):
    """Analytics reports of all snapshots, merged."""
    series: dict[str, dict[str, float]]     # FIELDS field -> {day: value}; a later snapshot overrides
    spans: list[tuple[str, str]]            # [first, last] days covered by reports, merged and in order


def _pulse_label() -> str:
    """"views, 7 days": the pulse label."""
    return tn(PULSE_DAYS, "views, {n} day", "views, {n} days")


def followers_daily(ctx: Ctx) -> dict[str, float]:
    """Subscribers at the close of each local day: data.subscribers of the youtube snapshots."""
    points = []
    for snap in ctx.snapshots(KEY):
        data = snap.get("data")
        value = num(data.get("subscribers")) if isinstance(data, dict) else None
        ts = parse_time(snap.get("captured_at"))
        if value is not None and ts:
            points.append((ts, value))
    return series.daily_close(points)


def _as_handle(value) -> str | None:
    """A handle string like @name; empty or not a string -> None. "@" is added if missing:
    people write the setting both ways."""
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()[:HANDLE_MAX]
    return value if value.startswith("@") else "@" + value


def handle(ctx: Ctx) -> str:
    """The card's handle: custom_url of the newest snapshot that has one (a handle belongs to the channel,
    it is not a metric: the snapshot's age does not matter), else the source's handle setting, else ""."""
    for snap in reversed(ctx.snapshots(KEY)):
        data = snap.get("data")
        found = _as_handle(data.get("custom_url")) if isinstance(data, dict) else None
        if found:
            return found
    return _as_handle(ctx.settings(KEY).get("handle")) or ""


def _has_report(data: dict) -> bool:
    """The snapshot has an Analytics report: data_through with a daily object (the collector sets
    data_through only with a non-empty daily)."""
    return isinstance(data.get("daily"), dict) and is_day(data.get("data_through"))


def _report(ctx: Ctx) -> str | None:
    """data_through, the last day of the Analytics report, where the windows end. Taken from the last
    snapshot with a report, with a fallback no older than 48 h; no report -> None."""
    return latest_part(ctx, KEY, lambda data: data["data_through"] if _has_report(data) else None)


def _short_report(ctx: Ctx) -> bool:
    """The report that gave data_through comes from the older collector: it has no data_from (it asked
    for 35 days). Then the next run brings the full report; for a snapshot with data_from missing days
    are the Analytics lag, and there is nothing to promise. No report -> False."""
    short = latest_part(ctx, KEY, lambda data: not is_day(data.get("data_from")) if _has_report(data) else None)
    return short is True


def _series(daily: dict, field: str) -> dict[str, float]:
    """Daily series of one report field: only numbers keyed by a date."""
    return {day: value for day, row in daily.items()
            if is_day(day) and isinstance(row, dict) and (value := num(row.get(field))) is not None}


def _span(data: dict, daily: dict) -> tuple[str, str] | None:
    """Days the snapshot's report covers: from data_from to data_through. A snapshot without data_from
    (taken before the collector wrote it) covers from the first day of its series: the report promised
    nothing earlier. No data_through: up to the series' last day. No series or reversed bounds -> None."""
    days = [day for day in daily if is_day(day)]
    start, through = data.get("data_from"), data.get("data_through")
    if not is_day(start):
        start = min(days) if days else None
    stop = through if is_day(through) else (max(days) if days else None)
    return (start, stop) if start is not None and stop is not None and start <= stop else None


def _merge(spans: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Day ranges, merged where they overlap or touch day to day."""
    out: list[tuple[str, str]] = []
    for start, stop in sorted(spans):
        if out and start <= series.date_add(out[-1][1], 1):
            out[-1] = (out[-1][0], max(out[-1][1], stop))
        else:
            out.append((start, stop))
    return out


def history(ctx: Ctx) -> History:
    """Analytics series of all snapshots and the days they cover. Field by field: a later snapshot's row
    without a number does not wipe out the number from an earlier one."""
    merged: dict[str, dict[str, float]] = {field: {} for field in FIELDS}
    spans = []
    for snap in ctx.snapshots(KEY):
        data = snap.get("data")
        daily = data.get("daily") if isinstance(data, dict) else None
        if not isinstance(daily, dict):
            continue
        for field in FIELDS:
            merged[field].update(_series(daily, field))
        if (span := _span(data, daily)) is not None:
            spans.append(span)
    return History(merged, _merge(spans))


def views_daily(ctx: Ctx) -> dict[str, float]:
    """Daily views: daily.views of all snapshots (a later one overrides)."""
    return history(ctx).series["views"]


def _covered(hist: History, end: str, days: int) -> bool:
    """days days up to end inclusive lie wholly inside the days covered by reports."""
    first = series.date_add(end, 1 - days)
    return any(start <= first and end <= stop for start, stop in hist.spans)


def _sum(hist: History, values: dict[str, float], end: str, days: int) -> int | float | None:
    """Sum of a series over days days up to end (known days, as window_sum), only when the reports cover
    the whole window; otherwise None, not a sum over a shorter period."""
    return window_sum(values, end, days) if _covered(hist, end, days) else None


def _views(ctx: Ctx, through: str | None, hist: History | None) -> dict | None:
    """The "views" mode: windows up to data_through, as Analytics days are complete but 2–3 days late.
    No report: up to the last day of the merged snapshots. A window the reports do not cover wholly has
    total None; "vs previous window" only when both windows are covered."""
    if hist is None:
        return None
    views = hist.series["views"]
    end = through if through is not None else (max(views) if views else None)
    part = views_part(t(VIEWS), views, ctx.today, end)
    if part is None:
        return None
    for w in WINDOWS:
        if not _covered(hist, part["end"], int(w)):
            part["total"][w] = None
        if not _covered(hist, part["end"], 2 * int(w)):
            part["change"][w] = None
    return part


def _net_subs(merged: dict[str, dict[str, float]]) -> dict[str, float]:
    """gained − lost per day where both numbers came."""
    gained, lost = merged["gained"], merged["lost"]
    return {day: gained[day] - lost[day] for day in gained if day in lost}


def _data_through(through: str) -> str:
    """"data through 16 Oct" (data_through): the label of the Analytics lag."""
    return t("data through {day}", day=day_short(through))


def _period(through: str | None, hist: History | None, w: str) -> list[dict]:
    """The period block from Analytics: subscribers gained minus lost (gained − lost), views, minutes over
    w days up to data_through inclusive; no report or the window not covered -> values None.
    A known gained-minus-lost figure gets the hint "data through {day}": it ends at data_through, while
    the subscriber change on top of the card ends today, and without a date two "last 7 days" figures
    on one card would read as one."""
    if through is None or hist is None:
        return _empty_period()
    days = int(w)
    net = _sum(hist, _net_subs(hist.series), through, days)
    return [metric(t(NET_SUBS), net, _data_through(through) if net is not None else None),
            metric(t(VIEWS), _sum(hist, hist.series["views"], through, days)),
            metric(t(MINUTES), _sum(hist, hist.series["minutes"], through, days))]


def _empty_period() -> list[dict]:
    return [metric(t(NET_SUBS), None), metric(t(VIEWS), None), metric(t(MINUTES), None)]


def _pulse(through: str | None, hist: History | None) -> dict:
    """Views over PULSE_DAYS days up to data_through."""
    if through is None or hist is None:
        return metric(_pulse_label(), None)
    return metric(_pulse_label(), _sum(hist, hist.series["views"], through, PULSE_DAYS))


def _note(through: str | None) -> str | None:
    """"data through {day}" (data_through): the label of the Analytics lag; no report -> None."""
    return _data_through(through) if through is not None else None


def _gap_note(through: str | None, hist: History | None, short_report: bool = False) -> str | None:
    """Why a window shows "—": the snapshots' reports do not cover the window itself (the sum) or the
    previous window before it ("vs previous … days"). That happens with snapshots of the older collector
    (35 days), when the note promises the full report with the next run, and when Analytics lags more
    than the collector's margin.
    Everything covered or no report at all (visible anyway: no "data through …") -> None."""
    if through is None or hist is None:
        return None
    no_total = [w for w in WINDOWS if not _covered(hist, through, int(w))]
    no_change = [w for w in WINDOWS if w not in no_total and not _covered(hist, through, 2 * int(w))]
    parts = []
    if no_total:
        parts.append(t("no data for {days}", days=day_list(no_total)))
    if no_change:
        parts.append(tn(int(no_change[-1]), "nothing to compare with the previous {windows} day",
                        "nothing to compare with the previous {windows} days", windows=join_and(no_change)))
    if not parts:
        return None
    note = ", ".join(parts)
    since = next((start for start, stop in hist.spans if start <= through <= stop), None)
    if since:
        note = t("{reason}: the snapshots hold the Analytics report only from {day}", reason=note,
                 day=day_short(since))
    if short_report:
        note = t("{reason} — the full report comes with the next run", reason=note)
    return note


def _delta_notes(daily: dict[str, float], delta: dict, today: str) -> list[str]:
    """Why the subscriber change on top of the card (the difference of our snapshots over exactly the window,
    series.delta) is "—": a stale series ("last snapshot: {day}") or no snapshot on the window's first day
    ("no snapshot on {day}"), both from blocks.delta_gap, or history shorter than the window ("history starts
    {day}"; the window ends where growth's does, series.delta_end). This figure has no metric of its own in
    the period block, so the reason is a card note; windows with one reason share one note. Everything known
    or no series -> []."""
    reasons: dict[str, list[str]] = {}
    end = series.delta_end(daily, today)
    for w in WINDOWS:
        if delta.get(w) is not None:
            continue
        gap = delta_gap(daily, today, int(w))
        if gap is None and end is not None and min(daily) > series.date_add(end, -int(w)):
            gap = t("history starts {day}", day=day_short(min(daily)))
        if gap:
            reasons.setdefault(gap, []).append(w)
    return [t("subscriber change over {days} is unknown ({reason})", days=day_list(ws), reason=gap)
            for gap, ws in reasons.items()]


def _videos(ctx: Ctx) -> list[tuple[datetime, dict]] | None:
    """Videos of the newest snapshot with a parsed date, newest first; videos in no snapshot -> None.
    An empty list means "no videos", not a gap: then there is no fallback to an earlier snapshot."""
    rows = latest_part(ctx, KEY, lambda data: data.get("videos") if isinstance(data.get("videos"), list) else None)
    if rows is None:
        return None
    dated = [(ts, row) for row in rows if isinstance(row, dict) and (ts := parse_time(row.get("published_at")))]
    return sorted(dated, key=lambda pair: pair[0], reverse=True)


def post_times(ctx: Ctx) -> list[datetime] | None:
    """Publication times of the newest snapshot's videos (weekly posting activity); videos in no snapshot -> None."""
    return None if (videos := _videos(ctx)) is None else [ts for ts, _ in videos]


def _url(video: dict) -> str | None:
    vid = video.get("id")
    return VIDEO_URL.format(vid) if isinstance(vid, str) and VIDEO_ID.fullmatch(vid) else None


def _text(video: dict) -> str:
    title = video.get("title")
    return (title.strip() if isinstance(title, str) else "")[:TEXT_MAX]


def recent_posts(ctx: Ctx, n: int = 3) -> list[dict] | dict:
    """The last n videos (Post): title ≤ 80, link, views. videos in no snapshot -> the no_posts() tile:
    unknown, not "no videos"."""
    videos = _videos(ctx)
    if videos is None:
        return no_posts()
    return [{"date": ts.isoformat(timespec="seconds"),       # Z -> +00:00: Safari parses nothing else
             "text": _text(video),
             "url": _url(video),
             "metrics": [metric(t(VIEWS), num(video.get("views")))]}
            for ts, video in videos[:n]]


def card(ctx: Ctx, daily: dict[str, float]) -> dict:
    """The YouTube card: audience and its change over the windows from our snapshots, the "views" mode (up to
    data_through), the Analytics period block (gained − lost, views, minutes) for every window of WINDOWS,
    the pulse (views over 7 days), "data through <date>", notes on Analytics windows without data and on an
    unknown subscriber change, days since the last video, freshness. Secondary parts go through safe_part:
    one failing part does not turn the card into an error tile."""
    c = card_base(TITLE, safe_part(handle, ctx) or "", daily, ctx.today)
    through = safe_part(_report, ctx)
    hist = safe_part(history, ctx)
    c["views"] = safe_part(_views, ctx, through, hist)
    for w in WINDOWS:
        c["period"][w] = safe_part(_period, through, hist, w) or _empty_period()
    c["pulse"] = safe_part(_pulse, through, hist) or metric(_pulse_label(), None)
    short_report = bool(safe_part(_short_report, ctx))
    for note in (safe_part(_note, through), safe_part(_gap_note, through, hist, short_report)):
        if note:
            c["notes"].append(note)
    c["notes"].extend(safe_part(_delta_notes, daily, c["delta"], ctx.today) or [])
    videos = safe_part(_videos, ctx)
    c["days_since_post"] = safe_part(days_since_post, videos, ctx.today)
    c["streak"] = safe_part(post_streak, videos, ctx.today)
    c["captured_at"] = safe_part(captured_at, ctx, KEY)
    return c
