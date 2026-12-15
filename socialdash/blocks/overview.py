"""Cross-platform blocks: total audience, posting activity by week, the shared followers chart.

The audience adds up followers only (the followers_daily series of the platforms). A platform
without a series (LinkedIn falling back to connections, a failed collector) is left out of the sum
and listed in skipped_total: connections and followers are different things and are not added up.
A window's delta is the sum of the platforms' deltas that are known; the rest go to skipped[window].

Posting activity is publications by ISO week of the local day. A platform whose source is unknown (no
file or snapshot, a parse failure) has None in every week of its row, not 0: "unknown" is not "no posts".
LinkedIn is the pile of scraped posts (linkedin.posts_by_week): weeks before the continuous history are None.
Instagram is the snapshot's latest publications, at most MEDIA_LIMIT of them: a list that long is cut,
and the week of the oldest publication and earlier are None (instagram.posts_since).
"""
from collections import Counter
from datetime import datetime, timedelta

from .. import series
from ..ctx import Ctx
from ..timeutil import iso_week
from . import SPARK_DAYS, WINDOWS, bluesky, habr, instagram, linkedin, num, safe_part, telegram, threads, youtube

# weeks of posting activity: cover the longest window of the page (90 days -> 13), the same rule as
# threads.WEEKS, so the weeks of the Threads chart and of posting activity stay in step
CONTENT_WEEKS = -(-SPARK_DAYS // 7)

# posting activity rows: platform -> function ctx -> times of its publications (None: unknown).
# post_times is looked up in the module at call time, not at import, so a patched block reaches the row.
CONTENT = {
    "threads": lambda ctx: threads.post_times(ctx),
    "instagram": lambda ctx: instagram.post_times(ctx),
    "telegram": lambda ctx: telegram.post_times(ctx),
    "youtube": lambda ctx: youtube.post_times(ctx),
    "bluesky": lambda ctx: bluesky.post_times(ctx),
    "habr": lambda ctx: habr.post_times(ctx),
}


def audience(daily_by_platform: dict[str, dict[str, float]], today: str) -> dict:
    """Audience: total, the sum of the latest values of the platforms with a series; delta[w], the sum of
    the known deltas; skipped[w], platforms without the window's delta; skipped_total, without a series."""
    current = {p: series.value_on_or_before(daily, today) for p, daily in daily_by_platform.items()}
    out = {"total": sum(v for v in current.values() if v is not None),
           "delta": {}, "skipped": {},
           "skipped_total": [p for p, v in current.items() if v is None]}
    for w in WINDOWS:
        deltas = {p: series.delta(daily, today, int(w)) for p, daily in daily_by_platform.items()}
        known = [d for d in deltas.values() if d is not None]
        out["delta"][w] = sum(known) if known else None
        out["skipped"][w] = [p for p, d in deltas.items() if d is None]
    return out


def _weeks(now: datetime, n: int) -> list[str]:
    """The last n ISO weeks of the local day up to and including the week of now, ascending."""
    return [iso_week(now - timedelta(weeks=i)) for i in range(n - 1, -1, -1)]


def _per_week(stamps: list[datetime] | None, weeks: list[str]) -> list[int | None]:
    """The number of timestamps in each week; no timestamps (the source is unknown) -> None in every week."""
    if stamps is None:
        return [None] * len(weeks)
    counts = Counter(iso_week(ts) for ts in stamps)
    return [counts[week] for week in weeks]


def _ig_stories(ctx: Ctx, weeks: list[str]) -> list[int | None]:
    """Stories by week; a week before the first snapshot with stories (instagram.stories_since) is None."""
    since = instagram.stories_since(ctx)
    by_week = instagram.stories_by_week(ctx)
    return [None if since is None or week < since else by_week.get(week, 0) for week in weeks]


def _ig_cut(ctx: Ctx, row: list[int | None], weeks: list[str]) -> list[int | None]:
    """The Instagram publication row with the edge of the cut list: a snapshot holds at most MEDIA_LIMIT latest
    publications, and if the list is full (instagram.posts_since), the week of the oldest one and earlier are
    None, not 0: there may have been more. A shorter list is complete, and the row stays as is."""
    since = instagram.posts_since(ctx)
    return [None if since is not None and week <= since else count for week, count in zip(weeks, row)]


def content_weeks(ctx: Ctx, n: int = CONTENT_WEEKS) -> dict:
    """ContentWeeks: publications over the last n ISO weeks of the enabled platforms, Instagram
    stories and the Threads target (the posts_per_week_target setting; not set -> None, no line).
    One failed row is None in that row; the others are built."""
    weeks = _weeks(ctx.now, n)
    on = ctx.config.platforms()
    rows = {p: _per_week(safe_part(post_times, ctx), weeks) for p, post_times in CONTENT.items() if p in on}
    if "instagram" in rows:
        # the collector cuts the list: its first week and earlier are unknown; no edge known: the whole row
        rows["instagram"] = safe_part(_ig_cut, ctx, rows["instagram"], weeks) or [None] * n
    if "linkedin" in on:
        # LinkedIn by week at once: it needs the edge of its continuous history, bare timestamps are not enough
        rows["linkedin"] = safe_part(lambda c: linkedin.posts_by_week(c, weeks), ctx) or [None] * n
    return {
        "weeks": weeks,
        "series": rows,
        "ig_stories": (safe_part(_ig_stories, ctx, weeks) or [None] * n) if "instagram" in on else None,
        "threads_target": num(ctx.settings("threads").get("posts_per_week_target")),
    }


def followers_chart(daily_by_platform: dict[str, dict[str, float]], today: str, n: int = SPARK_DAYS) -> dict:
    """charts.followers_daily: for every platform [[date, followers | None]] over a shared row
    of n dates up to and including today."""
    dates = series.date_range(today, n)
    return {p: [[d, daily.get(d)] for d in dates] for p, daily in daily_by_platform.items()}
