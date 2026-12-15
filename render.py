"""Dashboard render (Python 3.11+, stdlib only).

Builds data.json for the static page from the snapshots data/<key>.jsonl, and health.json for
whoever watches the freshness of the sources. Every block goes through blocks.safe: a failed
block becomes an {"error": ...} tile, the rest are built as usual. All files are written
atomically (tmp next to it + os.replace). The page is the content of web/ copied to the out folder.

    python render.py [--config PATH]     no path — config.toml next to this file
"""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from socialdash import blocks, i18n, jobs, timeutil
from socialdash.blocks import (apify, bluesky, connect, habr, health, instagram, linkedin, metrics, overview, site,
                               telegram, threads, youtube)
from socialdash.config import DEFAULT_TITLE, Config, ConfigError, load
from socialdash.i18n import N_, t
from socialdash.ctx import Ctx
from socialdash.fsutil import write_atomic, write_bytes_atomic

HERE = Path(__file__).resolve().parent
WEB = HERE / "web"

# platform block: followers_daily(ctx), card(ctx, daily), recent_posts(ctx), post_times(ctx)
PLATFORM_BLOCKS = {"threads": threads, "telegram": telegram, "linkedin": linkedin,
                   "instagram": instagram, "youtube": youtube, "bluesky": bluesky, "habr": habr}
# habr is lemon and bluesky a pale blue: far from the others under any color blindness (the pale blue by
# lightness: telegram has the saturated one)
COLORS = {"threads": "#ff9f43", "telegram": "#4aa3ff", "instagram": "#ff5fa2",
          "youtube": "#ff5252", "linkedin": "#a78bfa", "bluesky": "#a5c3fd", "habr": "#e3e35a"}
# platform charts: key in charts -> (platform, function of its block)
PLATFORM_CHARTS = {"threads_weekly": ("threads", "weekly"),
                   "telegram_joined_left": ("telegram", "joined_left"),
                   "instagram_reach": ("instagram", "reach_series")}


NO_SNAPSHOTS = N_("no snapshots yet")
FIRST_RUN = N_("no snapshots yet: the first one appears after the next run of run.py")


def _lacking(ctx: Ctx, keys: list[str]) -> str:
    """What the jobs of a source lack to start: a setting or a key file (jobs.blocker; the reasons are
    diagnostics and stay English); nothing -> ""."""
    return "; ".join(dict.fromkeys(reason for key in keys if (job := jobs.find(ctx.config, key))
                                   and (reason := jobs.blocker(job, ctx.config))))


def _no_snapshots_note(reasons: str) -> str:
    """Note of a card without a single snapshot: what its source lacks, and if nothing is missing, that a
    snapshot appears after a run."""
    return t("no snapshots yet: {reasons}", reasons=reasons) if reasons else t(FIRST_RUN)


def _mark_empty(card, ctx: Ctx, keys: list[str]) -> None:
    """A card without a single snapshot (no captured_at) gets the _no_snapshots_note; an error tile is left alone.
    If the source lacks something to start, setup says what: the page then draws a short card instead of dashes."""
    if isinstance(card, dict) and "error" not in card and not card.get("captured_at"):
        reasons = blocks.safe_part(_lacking, ctx, keys)
        card.setdefault("notes", []).append(t(NO_SNAPSHOTS) if reasons is None else _no_snapshots_note(reasons))
        if reasons:
            card["setup"] = reasons


def _platform_cadence(card, ctx: Ctx, platform: str) -> None:
    """cadence and step_end of a platform card (blocks.set_cadence), by the plan of the job that collects its
    audience series: the job whose key is the platform's name (a test checks every platform has one)."""
    blocks.set_cadence(card, jobs.find(ctx.config, platform).plan, ctx.today)


def build(ctx: Ctx) -> dict:
    """data.json by the contract; writes no files. The page shows only enabled sources: a disabled
    platform is absent from order, cards, posts and charts; site and apify of a disabled source are
    null. Custom metrics ([[metrics]]) are "m_<key>" cards after the platforms in order, colors and
    cards; they are not in posts, overview and charts: they are never added to followers.

    Every platform and metric card (not an error tile) has cadence and step_end (blocks.set_cadence).
    cadence is the plan of the job that collects the card's audience series (for a platform the job whose
    key is its name, for a metric its plan): "hourly" — a snapshot every hour, today and yesterday are growth
    over today's and yesterday's local days, step_end is null; "daily" — one snapshot a day, today and
    yesterday are the last two daily steps of the series, step_end is the day the last step ends on
    (YYYY-MM-DD: today, or yesterday while today's snapshot is missing; null for a stale series).

    Page texts follow the language set by i18n.set_language (render() sets it from the config); ui carries
    the language and its catalog for web/app.js."""
    order = ctx.config.platforms()
    daily_by_platform: dict[str, dict[str, float]] = {}   # daily audience series of a platform
    cards: dict[str, dict] = {}
    posts: dict[str, object] = {}
    for platform in order:
        block = PLATFORM_BLOCKS[platform]
        # a failed series leaves the platform without one: the card is built from nothing and says "no data"
        daily = blocks.safe(block.followers_daily, ctx)
        if "error" not in daily:
            daily_by_platform[platform] = daily
        cards[platform] = blocks.safe(block.card, ctx, daily_by_platform.get(platform, {}))
        blocks.safe_part(_platform_cadence, cards[platform], ctx, platform)
        _mark_empty(cards[platform], ctx, [job.key for job in jobs.enabled(ctx.config) if job.source == platform])
        posts[platform] = blocks.safe(block.recent_posts, ctx)
    # each custom metric has its own error tile: one failure touches neither platforms nor other metrics
    metric_cards = {}
    for m in ctx.config.metrics:
        metric_cards[metrics.card_id(m)] = blocks.safe(metrics.card, ctx, m)
        blocks.safe_part(blocks.set_cadence, metric_cards[metrics.card_id(m)], m.plan, ctx.today)
        _mark_empty(metric_cards[metrics.card_id(m)], ctx, [jobs.metric_key(m)])
    charts = {name: blocks.safe(getattr(PLATFORM_BLOCKS[platform], fn), ctx)
              for name, (platform, fn) in PLATFORM_CHARTS.items() if platform in order}
    # Cross-platform blocks see every enabled platform: one without a series (a failure, LinkedIn on
    # connections) gets an empty one, so it lands in skipped/skipped_total instead of silently leaving
    # the total audience.
    audience_daily = {platform: daily_by_platform.get(platform, {}) for platform in order}
    return {
        "generated_at": ctx.now.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "today": ctx.today,
        # the page knows nothing about its owner: title, time zone, windows and language come from here;
        # the default title is page text, a title from the config is the person's own
        "ui": {"title": t(DEFAULT_TITLE) if ctx.config.title == DEFAULT_TITLE else ctx.config.title,
               "utc_offset_hours": timeutil.utc_offset_hours(), "windows": list(blocks.WINDOWS),
               **i18n.ui()},
        "order": [*order, *metric_cards],
        "colors": {**{platform: COLORS[platform] for platform in order}, **metrics.colors(ctx.config.metrics)},
        "cards": {**cards, **metric_cards},
        "overview": {   # every part through safe: one failure is an error tile in that part only
            "audience": blocks.safe(overview.audience, audience_daily, ctx.today),
            "content_weeks": blocks.safe(overview.content_weeks, ctx),
        },
        "charts": {"followers_daily": blocks.safe(overview.followers_chart, audience_daily, ctx.today),
                   **charts},
        "posts": posts,
        # the site (Google Analytics 4) is not a platform: outside order, colors, total audience and posting activity
        "site": blocks.safe(site.section, ctx) if ctx.enabled("site") else None,
        # Apify usage goes with LinkedIn: there are no other paid collectors
        "apify": blocks.safe(apify.section, ctx) if ctx.enabled("linkedin") else None,
        "health": blocks.safe(health.rows, ctx),
        # what else can be connected: sources that are off or not set up yet
        "connect": blocks.safe(connect.section, ctx),
    }


def _sync_web(out_dir: Path) -> None:
    """web/* into out_dir; a file is rewritten only when its content changed."""
    if not WEB.is_dir():
        return
    for src in sorted(WEB.iterdir()):
        if not src.is_file():
            continue
        payload = src.read_bytes()
        dst = out_dir / src.name
        if not dst.is_file() or dst.read_bytes() != payload:
            write_bytes_atomic(dst, payload)


def run(ctx: Ctx, out_dir: Path) -> dict:
    """build, then data.json, web/* and health.json in out_dir. Returns data.

    If the health block failed, health.json is not rewritten: its old generated_at shows that
    the dashboard stopped updating.
    """
    data = build(ctx)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    write_atomic(out_dir / "data.json", json.dumps(data, ensure_ascii=False))
    _sync_web(out_dir)
    if isinstance(data["health"], list):
        write_atomic(out_dir / "health.json", json.dumps(
            {"generated_at": data["generated_at"], "sources": data["health"]},
            ensure_ascii=False, indent=1))
    return data


def render(config: Config, now: datetime | None = None) -> dict:
    """The page by the config: sets the local-day time zone and the page language for the process and
    writes to config.out_dir."""
    timeutil.set_utc_offset(config.utc_offset_hours)
    i18n.set_language(config.language)
    return run(Ctx.from_config(config, now or datetime.now(timezone.utc)), config.out_dir)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):   # non-ASCII text into redirected output on Windows
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    argv = sys.argv[1:] if argv is None else argv
    if argv and (len(argv) != 2 or argv[0] != "--config"):
        print("usage: render.py [--config PATH]", file=sys.stderr)
        return 2
    try:
        config = load(argv[1] if argv else None)
    except ConfigError as e:
        print(f"render.py: {e}", file=sys.stderr)
        return 2
    render(config)
    return 0


if __name__ == "__main__":
    sys.exit(main())
