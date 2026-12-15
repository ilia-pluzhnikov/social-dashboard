"""Bluesky: the `bluesky` snapshot once a day (plan daily).

- data.followers and data.handle: the profile at snapshot time; the API has no history, so the follower series
  and its growth build up from our own snapshots;
- data.posts: own posts of 13 weeks and the latest ones at any age, with the numbers of likes, replies, reposts
  and quotes at snapshot time. A list that failed in the collector has no key: the posts then come from an
  earlier snapshot at most 48 h old (blocks.latest_part), and without one they are unknown.

Page windows (blocks.WINDOWS): growth covers exactly the window (series.delta), and while there is none the hint
says when it appears (blocks.growth_hint) or why it is missing (blocks.delta_gap). Posts are counted by
publication date and are right for any window from the first snapshot. Likes, replies and reposts are the numbers
of the posts published in the window, not what the account got during it: Bluesky gives no reactions by day.
Reposts include quotes, as under a post in the Bluesky app.

The API gives no views, so the card has no "views" mode and no switch.
"""
from datetime import datetime

from .. import series
from ..ctx import Ctx
from ..i18n import t
from . import (WINDOWS, captured_at, card_base, days_since_post, delta_gap, growth_hint, latest_part, metric,
               no_posts, num, parse_time, post_streak, posts_in_window, safe_part)

TITLE = "Bluesky"
SOURCE = KEY = "bluesky"                    # the config table and the snapshot file have the same name
TEXT_MAX = 80

Posts = list[tuple[datetime, dict]]


def followers_daily(ctx: Ctx) -> dict[str, float]:
    """Followers at the close of each local day: data.followers of bluesky snapshots."""
    points = []
    for snap in ctx.snapshots(KEY):
        data = snap.get("data")
        value = num(data.get("followers")) if isinstance(data, dict) else None
        ts = parse_time(snap.get("captured_at"))
        if value is not None and ts:
            points.append((ts, value))
    return series.daily_close(points)


def _posts(ctx: Ctx) -> Posts | None:
    """Own posts with a parsed time, newest first; no snapshot with a list -> None: unknown, not "no posts"."""
    rows = latest_part(ctx, KEY, lambda data: data["posts"] if isinstance(data.get("posts"), list) else None)
    if rows is None:
        return None
    dated = [(ts, row) for row in rows if isinstance(row, dict) and (ts := parse_time(row.get("timestamp")))]
    return sorted(dated, key=lambda pair: pair[0], reverse=True)


def post_times(ctx: Ctx) -> list[datetime] | None:
    """Times of own posts (posting activity by week); no snapshot with a list -> None."""
    return None if (posts := _posts(ctx)) is None else [ts for ts, _ in posts]


def _sum(posts: list[dict] | None, *fields: str) -> int | float | None:
    """The sum of the fields over the posts: no posts -> 0, any number unknown -> None (no undercounting)."""
    if posts is None:
        return None
    values = [num(post.get(field)) for post in posts for field in fields]
    return None if None in values else sum(values)


def _reactions(posts: list[dict] | None) -> list[dict]:
    return [metric(t("likes"), _sum(posts, "likes")),
            metric(t("replies"), _sum(posts, "replies")),
            metric(t("reposts"), _sum(posts, "reposts", "quotes"))]


def recent_posts(ctx: Ctx, n: int = 5) -> list[dict] | dict:
    """The last n own posts (Post); no snapshot with a list -> the no_posts() tile."""
    posts = _posts(ctx)
    if posts is None:
        return no_posts()
    out = []
    for ts, post in posts[:n]:
        text, url = post.get("text"), post.get("url")
        out.append({"date": ts.isoformat(timespec="seconds"),
                    "text": text[:TEXT_MAX] if isinstance(text, str) else "",
                    "url": url if isinstance(url, str) and url.startswith("https://") else None,
                    "metrics": _reactions([post])})
    return out


def handle(ctx: Ctx) -> str:
    """"@name": the handle of the latest snapshot, else the handle setting, else empty."""
    snap = ctx.latest(KEY)
    for name in (snap["data"].get("handle") if snap else None, ctx.settings(SOURCE).get("handle")):
        if isinstance(name, str) and name.strip().lstrip("@"):
            return "@" + name.strip().lstrip("@")
    return ""


def card(ctx: Ctx, daily: dict[str, float]) -> dict:
    """The Bluesky card: followers, the period block (growth, posts, their likes, replies and reposts), the
    streak and days since the last post, freshness. Secondary parts go through safe_part."""
    c = card_base(TITLE, safe_part(handle, ctx) or "", daily, ctx.today)
    posts = safe_part(_posts, ctx)
    for w in WINDOWS:
        growth, days = c["delta"][w], int(w)
        why = (safe_part(growth_hint, daily, ctx.today, days) or safe_part(delta_gap, daily, ctx.today, days)
               if growth is None else None)
        window = None if posts is None else posts_in_window(posts, ctx.today, days)
        c["period"][w] = [metric(t("growth"), growth, why),
                          metric(t("posts"), None if window is None else len(window)),
                          *_reactions(window)]
    c["days_since_post"] = safe_part(days_since_post, posts, ctx.today)
    c["streak"] = safe_part(post_streak, posts, ctx.today)
    c["captured_at"] = safe_part(captured_at, ctx, KEY)
    return c
