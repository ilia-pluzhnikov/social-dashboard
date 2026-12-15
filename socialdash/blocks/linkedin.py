"""LinkedIn: your own snapshots `linkedin` (profile, once a day) and `linkedin-posts` (posts), scraped via Apify.

- linkedin: data.followers and data.connections at snapshot time; no history, the series grows
  with your own snapshots;
- linkedin-posts: your latest posts (date, text ≤ 80, reactions, comments): usually 10, a one-off
  seed has more; collected once a day (socialdash/jobs.py).

Settings are the config's [sources.linkedin] table: profile_url (your profile's address) and an
optional handle, the caption under the card title; without it the caption is in/<slug> from the URL.

The audience is followers. If no snapshot has them (the scrape does not return them), the card's
whole audience row (the number, deltas, today/yesterday, the sparkline) is built from connections,
with a note; connections do not go into the "total audience": followers_daily without followers is empty.
A snapshot holds only the latest posts (10 is a week or two), so posts accumulate across all
linkedin-posts snapshots: one post per timestamp, a later snapshot overrides the text and counters
(but never a known value with an unknown one). Snapshots missing for longer than they cover leave a
hole in the history: the post count of a window the hole reaches has the hint "at least".
The accumulated posts count only while there is a fresh list: the latest snapshot of any age, and if
it has no list, an earlier one but not older than 48 h (blocks.latest_part); otherwise posts are unknown.
A row with an unparsable timestamp is skipped instead of taking the block down; no dated post at
all -> the counters are unknown (None).
The scrape may break at any moment, so the note is always there.

The period windows are blocks.WINDOWS. The API has no history, so a window that starts before the
accumulated history gets no number: growth is None until the audience series reaches the window
start (series.delta), posts, reactions and comments are None until the earliest posts snapshot
reaches it. Such a window has the hint "history starts {day}, the window is longer": a count for a
shorter span under the label "90 days" would be a fake. Growth is for exactly w days: no snapshot on
the window's first day, or a stale series, is None too, with the hint "no snapshot on {day}" or
"last snapshot: {day}" (blocks.delta_gap). A hole inside the already accumulated post history is a
different case: posts on both sides of it are known, and the count stays a lower bound with the hint
"at least".
The 90-day window fills up by itself: growth after 90 days of daily profile snapshots, posts as soon
as a snapshot (or a seed with `--max-posts`, see collectors/linkedin.py) covers 90 days.
"""
from collections import Counter
from datetime import datetime, timezone
from typing import NamedTuple
from urllib.parse import unquote, urlsplit

from .. import series
from ..ctx import Ctx
from ..i18n import N_, day_short, t
from ..timeutil import iso_week, local_date, tz
from . import (WINDOWS, captured_at, card_base, days_since_post, delta_gap, is_day, post_streak, latest_part, metric,
               no_posts, num, parse_time, posts_in_window, safe_part)

SOURCE, TITLE = "linkedin", "LinkedIn"
PROFILE, POSTS_KEY = "linkedin", "linkedin-posts"
FOLLOWERS, CONNECTIONS = "followers", "connections"
SCRAPE_NOTE = N_("scraped via Apify: may break")
CONTACTS_NOTE = N_("the scrape returns no followers: showing connections")
GROWTH, POSTS, REACTIONS, COMMENTS = N_("growth"), N_("posts"), N_("reactions"), N_("comments")
PULSE = N_("reactions, 7 days")
BLANK_POST = N_("post without text")
TEXT_MAX = 80
POSTS_MAX = 10                  # = the collector's MAX_POSTS: max_posts of a snapshot without the field
POSTS_HINT = N_("at least: the post history has gaps")
SHORT_HINT = N_("history starts {day}, the window is longer")   # the window starts before the history
ALL_HISTORY = datetime.min.replace(tzinfo=timezone.utc)   # span start of an untruncated snapshot: it sees all


class History(NamedTuple):
    """Accumulated posts and their coverage (_history)."""
    posts: list[tuple[datetime, dict]]   # posts of all snapshots, one per timestamp, newest first
    since: datetime | None               # from when the coverage is continuous up to the newest snapshot
    first: datetime | None               # the earliest moment any snapshot has seen


def _slug(profile_url) -> str | None:
    """The public identifier from the profile URL (…/in/<slug>/; scheme and host optional), %-codes
    decoded; not a string or no in segment -> None."""
    if not isinstance(profile_url, str):
        return None
    parts = [part for part in (unquote(p).strip() for p in urlsplit(profile_url.strip()).path.split("/")) if part]
    at = parts.index("in") + 1 if "in" in parts else len(parts)
    return parts[at] if at < len(parts) else None


def handle(ctx: Ctx) -> str:
    """The card caption: the handle setting, else in/<slug> from profile_url, else empty (the page draws none)."""
    settings = ctx.settings(SOURCE)
    own = settings.get("handle")
    if isinstance(own, str) and own.strip():
        return own.strip()
    slug = _slug(settings.get("profile_url"))
    return f"in/{slug}" if slug else ""


def _daily(ctx: Ctx, field: str) -> dict[str, float]:
    """A profile counter (followers | connections) at the close of each local day, from linkedin snapshots."""
    points = []
    for snap in ctx.snapshots(PROFILE):
        data = snap.get("data")
        value = num(data.get(field)) if isinstance(data, dict) else None
        ts = parse_time(snap.get("captured_at"))
        if value is not None and ts:
            points.append((ts, value))
    return series.daily_close(points)


def followers_daily(ctx: Ctx) -> dict[str, float]:
    """Followers by day; the scrape never returned them -> {}."""
    return _daily(ctx, FOLLOWERS)


def _post_list(data: dict) -> list | None:
    return data.get("posts") if isinstance(data.get("posts"), list) else None


def _merge(old: dict | None, new: dict) -> dict:
    """Fields of a later snapshot override earlier ones, but never a known value with an unknown one (None)."""
    return {**(old or {}), **{key: value for key, value in new.items() if value is not None}}


def _continuous_since(spans: list[tuple[datetime, datetime]]) -> datetime | None:
    """From when the coverage (snapshot spans) is continuous up to the newest snapshot; no spans ->
    None. Stitched backwards from the latest end: a span that does not reach the start stitched so
    far is a hole, and there is no continuous coverage before it."""
    since = None
    for start, end in sorted(spans, key=lambda span: span[1], reverse=True):
        if since is not None and end < since:
            break
        since = start if since is None else min(since, start)
    return since


def _history(ctx: Ctx) -> History | None:
    """History: the accumulated posts, the start of the continuous history and the earliest coverage;
    no fresh list (blocks.latest_part) -> None.

    The accumulated posts are those of all snapshots with a parsed date, one per timestamp (_merge),
    newest first. The fresh list has posts, but none is dated -> None: the counters are unknown, not
    0, and dated posts of earlier snapshots do not change that. Empty lists mean "no posts"; they do
    not erase what has accumulated.

    Coverage. A snapshot sees all posts from its oldest one to the capture time; an untruncated one
    (data.truncated false; without the field, fewer posts than its max_posts) returned everything
    there was and sees the whole history. A truncated one without dated posts sees only the capture
    time, an empty one nothing: for a profile with posts an empty response is more likely a scrape
    failure. Spans are stitched (_continuous_since): snapshots missing for longer than they cover
    (the scrape was down, Apify credits ran out) leave a hole, and the history is continuous only
    after it; no spans -> None. The newest snapshot is empty while earlier ones had posts -> the
    right edge is not covered: the history is continuous only from that snapshot, every window gets
    the hint. first is the start of the earliest span: no snapshot saw posts before it, and a window
    that starts earlier gets no count (_period); no spans -> None."""
    fresh = latest_part(ctx, POSTS_KEY, _post_list)
    if fresh is None:
        return None
    rows = [post for post in fresh if isinstance(post, dict)]
    if rows and not any(parse_time(post.get("date")) for post in rows):
        return None
    by_time, spans, last_at = {}, [], None
    for snap in ctx.snapshots(POSTS_KEY):            # in file order: the later snapshot comes last
        data = snap.get("data")
        posts = _post_list(data) if isinstance(data, dict) else None
        if posts is None:
            continue
        stamps = []
        for post in posts:
            if isinstance(post, dict) and (ts := parse_time(post.get("date"))):
                by_time[ts] = _merge(by_time.get(ts), post)
                stamps.append(ts)
        end = parse_time(snap.get("captured_at")) or (max(stamps) if stamps else None)
        if end is None:
            continue
        last_at = end if last_at is None else max(last_at, end)
        if not posts:
            continue
        cut = data.get("truncated")
        if not isinstance(cut, bool):
            cut = len(posts) >= (num(data.get("max_posts")) or POSTS_MAX)
        spans.append((min(stamps + [end]) if cut else ALL_HISTORY, end))
    since = _continuous_since(spans)
    if spans and last_at > max(end for _, end in spans):
        since = last_at
    return History(posts=sorted(by_time.items(), key=lambda pair: pair[0], reverse=True), since=since,
                   first=min(start for start, _ in spans) if spans else None)


def _posts(ctx: Ctx) -> list[tuple[datetime, dict]] | None:
    """The accumulated posts of _history without the coverage bounds."""
    history = _history(ctx)
    return None if history is None else history.posts


def post_times(ctx: Ctx) -> list[datetime] | None:
    """Times of the accumulated posts, newest first; nothing accumulated -> None (unknown, not "did not
    post"). Bare timestamps do not know where the continuous history ends, so "posting activity" uses
    posts_by_week for LinkedIn."""
    posts = _posts(ctx)
    return None if posts is None else [ts for ts, _ in posts]


def posts_by_week(ctx: Ctx, weeks: list[str]) -> list[int | None]:
    """Accumulated posts by ISO week of local days (posting activity). The week in or before which the
    continuous history starts (_history: since) is None: it may have had more posts, and "unknown" ≠ 0.
    Nothing accumulated or unknown coverage (since None) -> None for every week."""
    history = _history(ctx)
    if history is None or history.since is None:
        return [None] * len(weeks)
    first = None if history.since == ALL_HISTORY else iso_week(history.since)   # ALL_HISTORY: all posts seen
    counts = Counter(iso_week(ts) for ts, _ in history.posts)
    return [counts[week] if first is None or week > first else None for week in weeks]


def _sum(window: list[dict] | None, field: str) -> int | float | None:
    """Sum of a counter over the window's posts: no posts in the window -> 0; the counter unknown for them -> None."""
    if window is None:
        return None
    known = [value for post in window if (value := num(post.get(field))) is not None]
    return None if window and not known else sum(known)


def _growth(daily: dict[str, float], delta, today: str, w: str) -> dict:
    """The "growth" metric of window w: the card's delta (series.delta, exactly w days up to the last day
    of the windows). Delta unknown -> a hint with the reason:
    - the audience series starts after the window's first day, the history is still growing: a hint
      with its start. The first day counts from the last day of the windows (series.delta_end): until
      today's snapshot the windows end yesterday, and comparing with today − w would leave "—" unexplained;
    - otherwise blocks.delta_gap: a stale series ("last snapshot: {day}") or no snapshot on the
      window's first day ("no snapshot on {day}").
    No series at all (no profile snapshots, the check failed) -> no hint: nothing to explain it with."""
    if delta is not None:
        return metric(t(GROWTH), delta)
    days = [day for day in daily if is_day(day)]
    end = series.delta_end(daily, today)
    if days and end is not None and min(days) > series.date_add(end, -int(w)):
        return metric(t(GROWTH), None, t(SHORT_HINT, day=day_short(min(days))))
    return metric(t(GROWTH), None, delta_gap(daily, today, int(w)))


def _period(history: History | None, growth: dict, today: str, w: str) -> list[dict]:
    """The period of w days: audience growth (the ready _growth metric), posts whose local date is in
    the window, their reactions and comments.
    - The window starts before the earliest coverage (History.first): no snapshot saw posts before
      it, and the sum would be a number for a shorter span, so posts, reactions and comments are
      None, and the count has a hint with the history start.
    - The window starts before the continuous history (a hole between snapshots or an uncovered
      right edge): there may have been more posts, so the count is a lower bound, with a hint.
    No coverage at all (only empty snapshots) -> no posts, no hint."""
    posts, since, first = history if history is not None else (None, None, None)
    start = datetime.fromisoformat(series.date_range(today, int(w))[0]).replace(tzinfo=tz())
    if posts is not None and first is not None and first > start:
        return [growth, metric(t(POSTS), None, t(SHORT_HINT, day=day_short(local_date(first)))),
                metric(t(REACTIONS), None), metric(t(COMMENTS), None)]
    window = None if posts is None else posts_in_window(posts, today, int(w))
    short = window is not None and since is not None and since > start
    return [growth,
            metric(t(POSTS), None if window is None else len(window), t(POSTS_HINT) if short else None),
            metric(t(REACTIONS), _sum(window, "reactions")),
            metric(t(COMMENTS), _sum(window, "comments"))]


def _empty_period(growth: dict) -> list[dict]:
    return [growth, metric(t(POSTS), None), metric(t(REACTIONS), None), metric(t(COMMENTS), None)]


def _pulse(posts: list[tuple[datetime, dict]] | None, today: str) -> dict:
    """Reactions to posts dated within the last 7 days."""
    return metric(t(PULSE), _sum(None if posts is None else posts_in_window(posts, today, 7), "reactions"))


def _text(post: dict) -> str:
    text = post.get("text")
    return (text.strip() if isinstance(text, str) else "")[:TEXT_MAX] or t(BLANK_POST)


def recent_posts(ctx: Ctx, n: int = 5) -> list[dict] | dict:
    """The latest n posts (Post): your own text ≤ 80, reactions, comments. No link: the snapshot does
    not keep one. No posts in any snapshot (or none dated) -> the no_posts() tile: unknown, not
    "no posts"."""
    posts = _posts(ctx)
    if posts is None:
        return no_posts()
    return [{"date": ts.isoformat(timespec="seconds"),       # Z -> +00:00: Safari parses nothing else
             "text": _text(post),
             "url": None,
             "metrics": [metric(t(REACTIONS), num(post.get("reactions"))),
                         metric(t(COMMENTS), num(post.get("comments")))]}
            for ts, post in posts[:n]]


def card(ctx: Ctx, daily: dict[str, float]) -> dict:
    """The LinkedIn card: audience (followers, else connections with a note), the period (growth,
    posts, reactions, comments), the pulse (reactions over 7 days), days since a post, freshness, the
    scrape note. Secondary parts go through safe_part: one failing does not make an error tile.
    The period is built for each window of WINDOWS; a window longer than the accumulated history is
    None with a hint (_growth, _period), not a number for a shorter span; growth unknown for another
    reason has a hint too (_growth).

    An empty daily does not yet mean "no followers": render passes {} also when its own
    followers_daily fails. So the card checks the snapshots itself; connections only if no snapshot
    has followers, and a failed check (None) means "unknown": no connections and no note."""
    followers = daily or safe_part(followers_daily, ctx)
    no_followers = isinstance(followers, dict) and not followers
    contacts = (safe_part(_daily, ctx, CONNECTIONS) or {}) if no_followers else {}
    audience = followers or contacts
    c = card_base(TITLE, safe_part(handle, ctx) or "", audience, ctx.today)
    if contacts:
        c["notes"].append(t(CONTACTS_NOTE))
    history = safe_part(_history, ctx)
    posts = None if history is None else history.posts
    for w in WINDOWS:
        growth = safe_part(_growth, audience, c["delta"][w], ctx.today, w) or metric(t(GROWTH), c["delta"][w])
        c["period"][w] = safe_part(_period, history, growth, ctx.today, w) or _empty_period(growth)
    c["pulse"] = safe_part(_pulse, posts, ctx.today) or metric(t(PULSE), None)
    c["notes"].append(t(SCRAPE_NOTE))
    c["days_since_post"] = safe_part(days_since_post, posts, ctx.today)
    c["streak"] = safe_part(post_streak, posts, ctx.today)
    c["captured_at"] = safe_part(captured_at, ctx, PROFILE, POSTS_KEY)
    return c
