"""Instagram: snapshots `instagram` and `instagram-daily` (collectors/instagram.py).

- instagram (hourly): data.followers and data.username; the API has no follower history, so the
  series builds up from our own snapshots from day one;
- instagram-daily (daily): 90 days of daily reach, total_value per window of WINDOWS,
  follows/unfollows for 30 days, the last posts with insights of the first, active stories,
  token expiry.

instagram-daily parts (totals, follows, media, latest_insights, token) come from the last
snapshot; a part missing there comes from an earlier one no older than 48 h
(blocks.latest_part). Daily reach and stories are history: they add up from all snapshots.
Reach is labelled "organic + paid": as Meta describes it, account reach includes ad
impressions, and this API cannot separate the organic part.
The card's "views" mode is reach here: the API gives no daily views (only a window's
total_value), while reach exists both per day and per window.

Windows longer than 30 days (META_MAX_DAYS, Meta's limit on since..until):
- views and interactions are the collector's sum of 30-day pieces (event counters add up);
  a snapshot taken before the 90-day window existed does not carry it: None until the next daily one;
- reach counts unique accounts: pieces do not add up, there is none for the window at all: None
  and a "reach" row with the reason under the period;
- growth comes only from our own follower series (Instagram gives follows for 30 days only).
In any window:
- growth of our series covers exactly the window (series.delta); without it, None and a hint with the
  reason: for a series shorter than the window, when history starts and when the window fills up;
  otherwise no snapshot on the window's first day or a stale series (blocks.delta_gap);
- stories are counted from our snapshots (a story lives one day and cannot be fetched later): a window
  that starts before stories are known gets None with the hint "counted since …, the window is longer",
  not a figure for a shorter period;
- daily reach (the line of the "reach" mode, charts.instagram_reach) covers SPARK_DAYS calendar days:
  by default the collector fetches 90 days at once, as much as Meta keeps, then snapshots extend it.
A snapshot holds at most MEDIA_LIMIT posts, the latest ones the collector takes. A list that long is
cut: posting activity in the week of the oldest post and before is unknown (posts_since).
A row with an unparsable timestamp is skipped instead of breaking the whole block.
"""
from collections import Counter
from datetime import date, datetime, timedelta

from .. import series
from ..ctx import Ctx
from ..i18n import N_, day_short, t, tn
from ..timeutil import local_date, iso_week
from . import (FALLBACK_MAX_AGE, SPARK_DAYS, WINDOWS, captured_at, card_base, days_since_post, delta_gap,
               is_day, latest_part, metric, no_posts, num, parse_time, post_streak, safe_part,
               token_expiry, views_part, views_total)

TITLE = "Instagram"
SOURCE, PROFILE, DAILY = "instagram", "instagram", "instagram-daily"
REACH_NOTE = N_("reach (organic + paid)")
PULSE_WINDOW = min(WINDOWS, key=int)        # the pulse is the reach of the shortest window
PULSE_HINT = N_("organic + paid")
META_MAX_DAYS = 30                          # Meta: since..until of account insights is at most 30 days
FOLLOWS_DAYS = META_MAX_DAYS                # the collector takes follows_and_unfollows for exactly this many days
FOLLOWS_HINT = N_("according to Instagram")
REACH = N_("reach")                         # label of the Instagram card's "views" mode
STORIES = N_("stories")
GROWTH, VIEWS, INTERACTIONS = N_("growth"), N_("views"), N_("interactions")
LIKES, COMMENTS = N_("likes"), N_("comments")
STORY_LIFE = timedelta(days=1)              # a story lives one day: the first snapshot also sees yesterday's
PAIR_TOLERANCE = timedelta(hours=12)       # the previous window's snapshot: N days before the current one ± 12 h
# A snapshot holds at most this many posts, the latest ones the collector takes (MEDIA_LIMIT in
# collectors/instagram.py). The collector is self-contained and not imported, so this is a copy; a test compares them
MEDIA_LIMIT = 50
TOKEN_WARN_DAYS = 21
TEXT_MAX = 80
# insight metrics of the first post -> label, in display order
INSIGHT_LABELS = {"reach": REACH, "views": VIEWS, "likes": LIKES, "comments": COMMENTS,
                  "shares": N_("reposts"), "saved": N_("saves")}


def _pulse_label() -> str:
    """"reach, 7 days": the pulse label for the shortest window."""
    return tn(int(PULSE_WINDOW), "reach, {n} day", "reach, {n} days")


def _reach_long_hint() -> str:
    """Why the period block of a window longer than META_MAX_DAYS has no reach."""
    return tn(META_MAX_DAYS, "Meta reports it for windows of up to {n} day, and unique accounts cannot be added up "
              "across pieces", "Meta reports it for windows of up to {n} days, and unique accounts cannot be "
              "added up across pieces")


def _dict_part(ctx: Ctx, name: str) -> dict | None:
    """A dict part of instagram-daily with a fallback no older than 48 h; none -> None."""
    return latest_part(ctx, DAILY, lambda data: data.get(name) if isinstance(data.get(name), dict) else None)


def _at(name) -> str:
    """"@name" from a string with or without "@"; not a string or empty -> ""."""
    name = name.strip().lstrip("@").strip() if isinstance(name, str) else ""
    return f"@{name}" if name else ""


def _handle(ctx: Ctx) -> str:
    """The card's handle: username of the newest profile snapshot that has one, so it follows a renamed
    account by itself; else the handle setting of [sources.instagram]; else "" and the page draws no
    handle line."""
    for snap in reversed(ctx.snapshots(PROFILE)):
        data = snap.get("data")
        if isinstance(data, dict) and (name := _at(data.get("username"))):
            return name
    return _at(ctx.settings(SOURCE).get("handle"))


def followers_daily(ctx: Ctx) -> dict[str, float]:
    """Followers at the close of each local day: data.followers of the instagram snapshots."""
    points = []
    for snap in ctx.snapshots(PROFILE):
        data = snap.get("data")
        value = num(data.get("followers")) if isinstance(data, dict) else None
        ts = parse_time(snap.get("captured_at"))
        if value is not None and ts:
            points.append((ts, value))
    return series.daily_close(points)


def reach_daily(ctx: Ctx) -> dict[str, float]:
    """Daily reach: reach_daily of all snapshots (a later one overrides)."""
    daily = {}
    for snap in ctx.snapshots(DAILY):
        data = snap.get("data")
        reach = data.get("reach_daily") if isinstance(data, dict) else None
        if isinstance(reach, dict):
            daily.update({day: value for day, value in reach.items() if is_day(day) and num(value) is not None})
    return daily


def reach_series(ctx: Ctx) -> list[list]:
    """charts.instagram_reach: [[date, reach]], the known days of reach_daily over SPARK_DAYS calendar
    days up to today. Calendar days, not "the last N dates": after a gap in collection the chart does
    not stretch beyond the page's longest window."""
    daily = reach_daily(ctx)
    return [[day, daily[day]] for day in series.date_range(ctx.today, SPARK_DAYS) if day in daily]


def _media(ctx: Ctx) -> list | None:
    """The media list of the newest snapshot (fallback no older than 48 h, blocks.latest_part); in none -> None."""
    return latest_part(ctx, DAILY, lambda data: data.get("media") if isinstance(data.get("media"), list) else None)


def _posts(ctx: Ctx) -> list[tuple[datetime, dict]] | None:
    """Posts of the newest snapshot with a parsed date, newest first; media in no snapshot -> None."""
    rows = _media(ctx)
    if rows is None:
        return None
    dated = [(ts, item) for item in rows if isinstance(item, dict) and (ts := parse_time(item.get("timestamp")))]
    return sorted(dated, key=lambda pair: pair[0], reverse=True)


def post_times(ctx: Ctx) -> list[datetime] | None:
    """Post times of the newest snapshot (weekly posting activity); media in no snapshot -> None.
    The list may be cut: posts_since says where the known part ends."""
    return None if (posts := _posts(ctx)) is None else [ts for ts, _ in posts]


def posts_since(ctx: Ctx) -> str | None:
    """Local ISO week of the oldest post when the list is cut (it holds MEDIA_LIMIT posts): posting activity
    before it is unknown, and its own week may have had more posts. A shorter list is complete: None.
    media in no snapshot or no parsable date -> None."""
    rows = _media(ctx)
    if rows is None or len(rows) < MEDIA_LIMIT:
        return None
    posts = _posts(ctx)
    return iso_week(posts[-1][0]) if posts else None


def _counts(item: dict) -> list[dict]:
    return [metric(t(LIKES), num(item.get("like_count"))), metric(t(COMMENTS), num(item.get("comments_count")))]


def recent_posts(ctx: Ctx, n: int = 5) -> list[dict] | dict:
    """The last n posts (Post): likes and comments; the first one gets latest_insights (reach, views,
    likes, comments, reposts, saves; whatever is missing is skipped) if they are about the same post.
    Failing insights do not break the list: the first post then has the same counters.
    media in no snapshot -> the no_posts() tile: unknown, not "no posts"."""
    media = _posts(ctx)
    if media is None:
        return no_posts()
    insights = safe_part(_dict_part, ctx, "latest_insights") or {}
    posts = []
    for i, (ts, item) in enumerate(media[:n]):
        metrics = _counts(item)
        if i == 0 and insights.get("id") is not None and insights.get("id") == item.get("id"):
            metrics = [metric(t(label), value) for name, label in INSIGHT_LABELS.items()
                       if (value := num(insights.get(name))) is not None] or metrics
        caption, url = item.get("caption"), item.get("permalink")
        posts.append({"date": ts.isoformat(timespec="seconds"),       # +0000 -> +00:00: Safari cannot parse +0000
                      "text": (caption.strip() if isinstance(caption, str) else "")[:TEXT_MAX],
                      "url": url if isinstance(url, str) and url else None,
                      "metrics": metrics})
    return posts


def _story_lists(ctx: Ctx) -> list[tuple[dict, list]]:
    """(snapshot, its stories list) for the instagram-daily snapshots where stories is a list."""
    return [(snap, data["stories"]) for snap in ctx.snapshots(DAILY)
            if isinstance(data := snap.get("data"), dict) and isinstance(data.get("stories"), list)]


def _story_stamps(ctx: Ctx) -> list[datetime] | None:
    """Publication time of every story, unique by id, from all snapshots (the first one seen);
    no snapshot has a stories list -> None."""
    lists = _story_lists(ctx)
    if not lists:
        return None
    seen: dict[str, datetime] = {}
    for _, stories in lists:
        for story in stories:
            sid = story.get("id") if isinstance(story, dict) else None
            if sid is None or str(sid) in seen:
                continue
            if ts := parse_time(story.get("timestamp")):
                seen[str(sid)] = ts
    return list(seen.values())


def _first_story_snapshot(ctx: Ctx) -> datetime | None:
    """Time of the first snapshot with a stories list (a parsed timestamp); none -> None."""
    stamps = [ts for snap, _ in _story_lists(ctx) if (ts := parse_time(snap.get("captured_at")))]
    return min(stamps) if stamps else None


def stories_since(ctx: Ctx) -> str | None:
    """Local ISO week of the first snapshot with a stories list: stories before it are unknown, they
    live one day and cannot be fetched later. No such snapshot -> None."""
    first = _first_story_snapshot(ctx)
    return iso_week(first) if first else None


def stories_by_week(ctx: Ctx) -> dict[str, int]:
    """{local ISO week: number of unique stories} over all snapshots."""
    return dict(sorted(Counter(iso_week(ts) for ts in _story_stamps(ctx) or []).items()))


def _in_window(stamps: list[datetime] | None, now: datetime, days: int) -> int | None:
    """How many stamps fall in the rolling window (now − days days, now]; no data (None) -> None."""
    if stamps is None:
        return None
    start = now - timedelta(days=days)
    return sum(start < ts <= now for ts in stamps)


def _stories_hint(ctx: Ctx, days: int) -> str | None:
    """The window starts before stories are known: "counted since {day}, the window is longer; the N-day
    window fills up on {day}". The first snapshot sees the stories of the past day (their lifetime) and
    nothing earlier; the window fills up when its start reaches that boundary. The window is covered or no
    snapshot has stories -> None."""
    first = _first_story_snapshot(ctx)
    if first is None:
        return None
    since = first - STORY_LIFE
    if since <= ctx.now - timedelta(days=days):
        return None
    ready = since + timedelta(days=days)
    return tn(days, "counted since {since}, the window is longer; the {n}-day window fills up on {ready}",
              "counted since {since}, the window is longer; the {n}-day window fills up on {ready}",
              since=day_short(local_date(since)), ready=day_short(local_date(ready)))


def _stories(ctx: Ctx, stamps: list[datetime] | None, days: int) -> dict:
    """The "stories" row of window days: unique stories of the rolling window (_in_window). A window that starts
    before stories are known gets None with the _stories_hint hint: a figure for a shorter period under the
    window's label would mislead."""
    hint = _stories_hint(ctx, days)
    return metric(t(STORIES), None if hint else _in_window(stamps, ctx.now, days), hint)


def _growth_hint(daily: dict[str, float], today: str, days: int) -> str | None:
    """Why there is no own growth over days days. Growth covers exactly the window (series.delta): it ends at
    delta_end (today, or yesterday without today's snapshot) and starts days days earlier.
    - The follower series starts after the window's start: "history starts {day}, the N-day window fills up
      on {day}"; on that day the series' first point becomes the window's start.
    - The series is longer than the window: the reason comes from blocks.delta_gap, no snapshot on the window's
      first day or a stale series.
    A window longer than FOLLOWS_DAYS is prefixed with why Instagram has no data: it gives follows only for
    FOLLOWS_DAYS days. No series at all: only that, and for a window of up to FOLLOWS_DAYS, None."""
    known = sorted(d for d in daily if is_day(d) and d <= today)
    end = series.delta_end(daily, today)
    if known and end is not None and known[0] > series.date_add(end, -days):
        reason = tn(days, "history starts {start}, the {n}-day window fills up on {ready}",
                    "history starts {start}, the {n}-day window fills up on {ready}",
                    start=day_short(known[0]), ready=day_short(series.date_add(known[0], days)))
    else:
        reason = delta_gap(daily, today, days)
    if days <= FOLLOWS_DAYS:
        return reason
    head = tn(FOLLOWS_DAYS, "Instagram reports follows for the last {n} day only",
              "Instagram reports follows for the last {n} days only")
    return f"{head}; {reason}" if reason else head


def _window_totals(ctx: Ctx, w: str) -> dict:
    """Totals of window w: views, total_interactions, profile_views, accounts_engaged, reach;
    a window fails on its own, so the fallback is per window. None -> {}."""
    def pick(data):
        totals = data.get("totals")
        window = totals.get(w) if isinstance(totals, dict) else None
        return window if isinstance(window, dict) else None
    return latest_part(ctx, DAILY, pick) or {}


def _reach_of(data: dict, w: str) -> int | float | None:
    totals = data.get("totals")
    window = totals.get(w) if isinstance(totals, dict) else None
    return num(window.get("reach")) if isinstance(window, dict) else None


def _reach_totals(ctx: Ctx) -> dict[str, tuple]:
    """Reach over a window (unique accounts of the window) and the same for the previous window:
    {w: (now, previous)}.

    Now is chosen exactly as for the pulse (blocks.latest_part): the file's last row of any age, or
    without a value an earlier one no older than 48 h; one label "reach, 7 days" means one figure on the card.
    Previous is the snapshot taken w days before the current one (± 12 h): its window ends where the
    current one starts. No such snapshot or an unparsable current timestamp -> previous None."""
    snaps = [snap for snap in ctx.snapshots(DAILY) if isinstance(snap.get("data"), dict)]
    rows = [(ts, snap["data"]) for snap in snaps if (ts := parse_time(snap.get("captured_at")))]
    out = {}
    for w in WINDOWS:
        cur = cur_ts = prev = None
        for i, snap in enumerate(reversed(snaps)):
            ts = parse_time(snap.get("captured_at"))
            if i > 0 and (ts is None or ctx.now - ts > FALLBACK_MAX_AGE):
                continue
            if (value := _reach_of(snap["data"], w)) is not None:
                cur, cur_ts = value, ts
                break
        if cur_ts is not None:
            target = cur_ts - timedelta(days=int(w))
            near = [(abs(ts - target), value) for ts, data in rows
                    if abs(ts - target) <= PAIR_TOLERANCE and (value := _reach_of(data, w)) is not None]
            prev = min(near, key=lambda pair: pair[0])[1] if near else None
        out[w] = (cur, prev)
    return out


def _views(ctx: Ctx) -> dict | None:
    """The "reach" mode: windows show unique reach (as the pulse), days and the sparkline show daily reach."""
    return views_part(t(REACH), reach_daily(ctx), ctx.today, totals=_reach_totals(ctx))


def _follows_growth(ctx: Ctx) -> int | None:
    """Instagram's follows − unfollows over 30 days; either missing -> None."""
    follows = _dict_part(ctx, "follows") or {}
    came, left = num(follows.get("follows")), num(follows.get("unfollows"))
    return None if came is None or left is None else came - left


def _pulse(ctx: Ctx) -> dict:
    """Reach of the shortest window (total_value), organic and paid together."""
    return metric(_pulse_label(), num(_window_totals(ctx, PULSE_WINDOW).get("reach")), t(PULSE_HINT))


def _token_note(ctx: Ctx) -> str | None:
    """"token: N days left" when the token expires in less than 21 local days. The expiry is the earlier of two
    (blocks.token_expiry, as in health): expires_at is the token itself (about 60 days for a user token; for a
    page token Meta gives 0, "never", null in the snapshot) and data_access_expires_at is data access. Both null
    ("never") -> None. The collector does not renew the token: the note is the prompt to issue a new one."""
    token = _dict_part(ctx, "token") or {}
    expires = token_expiry(ctx.latest("instagram-daily"), token.get("expires_at"), token.get("data_access_expires_at"))
    if expires is None:
        return None
    left = (date.fromisoformat(local_date(expires)) - date.fromisoformat(ctx.today)).days
    if left >= TOKEN_WARN_DAYS:
        return None
    return t("token expired") if left < 0 else tn(left, "token: {n} day left", "token: {n} days left")


def card(ctx: Ctx, daily: dict[str, float]) -> dict:
    """The Instagram card: audience, the "reach" mode, the period block (growth, views, interactions, stories;
    a window longer than META_MAX_DAYS also gets "reach: —" with the reason), the pulse (reach of the
    shortest window), notes, freshness.
    Secondary parts go through safe_part: one failing part does not turn the card into an error tile."""
    c = card_base(TITLE, safe_part(_handle, ctx) or "", daily, ctx.today)
    c["views"] = safe_part(_views, ctx)
    follows = safe_part(_follows_growth, ctx)
    stories = safe_part(_story_stamps, ctx)
    for w in WINDOWS:
        days = int(w)
        totals = safe_part(_window_totals, ctx, w) or {}
        growth, hint = c["delta"][w], None
        if growth is None and days == FOLLOWS_DAYS and follows is not None:   # no own growth: Instagram's follows
            growth, hint = follows, t(FOLLOWS_HINT)
        elif growth is None:                              # neither own nor Instagram's data for the window: why
            hint = safe_part(_growth_hint, daily, ctx.today, days)
        rows = [
            metric(t(GROWTH), growth, hint),
            metric(t(VIEWS), num(totals.get("views"))),
            metric(t(INTERACTIONS), num(totals.get("total_interactions"))),
            safe_part(_stories, ctx, stories, days) or metric(t(STORIES), None),
        ]
        # Meta gives no reach for a window over 30 days: the row under the window explains the "—" on top
        # in the "reach" mode. If the snapshot does have the figure, there is no row, so the card does not
        # contradict itself
        if days > META_MAX_DAYS and views_total(c, w) is None:
            rows.append(metric(t(REACH), None, _reach_long_hint()))
        c["period"][w] = rows
    c["pulse"] = safe_part(_pulse, ctx) or metric(_pulse_label(), None, t(PULSE_HINT))
    c["notes"].append(t(REACH_NOTE))
    note = safe_part(_token_note, ctx)
    if note:
        c["notes"].append(note)
    posts = safe_part(_posts, ctx)
    c["days_since_post"] = safe_part(days_since_post, posts, ctx.today)
    c["streak"] = safe_part(post_streak, posts, ctx.today)
    c["captured_at"] = safe_part(captured_at, ctx, PROFILE, DAILY)
    return c
