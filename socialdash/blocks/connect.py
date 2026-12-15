"""What can be connected: the sources that are off, or on but not set up yet, with what each one takes.

The page of a person who has just installed the dashboard is nearly empty, and the list of sources sits in the
README. This section says on the page itself what is possible, how hard it is, what it costs and what to tell
the coding agent. The page is static and takes no keys, so instead of a "connect" button there is a phrase to
copy.

A source is
- connected: it is on and either has a snapshot or lacks nothing to start (the first run will bring one);
- "unfinished": it is on, has no snapshot and lacks a setting or a key file (jobs.blocker);
- "off": it is not enabled in the config (for custom metrics: there is no [[metrics]] table).

SOURCES goes from the easiest to the hardest, the paid one last; unfinished sources come first on the page.
A new source needs a line here: a test compares SOURCES with the sources of the config.
"""
from dataclasses import dataclass

from .. import jobs
from ..ctx import Ctx
from ..i18n import N_, t

EASY, MEDIUM, HARD = 1, 2, 3
LEVELS = {EASY: N_("easy"), MEDIUM: N_("medium"), HARD: N_("hard")}
# the guides are read on GitHub: the page folder has no docs, and the browser would show raw Markdown
DOCS_URL = "https://github.com/ilia-pluzhnikov/social-dashboard/blob/main/"
OFFICIAL, FREE = N_("official API"), N_("free")


@dataclass(frozen=True)
class Source:
    key: str            # a source of the config, or jobs.METRIC_SOURCE
    title: str
    level: int
    via: str            # how the data is obtained
    cost: str
    gives: str          # what appears on the page
    needs: str          # what the person has to get
    doc: str            # path of the guide in the repository


SOURCES = (
    Source("telegram", "Telegram", EASY, OFFICIAL, FREE,
           N_("Channel subscribers, views, forwards, joined and left, posts."),
           N_("keys from my.telegram.org and a sign-in with your account"), "docs/sources/telegram.md"),
    Source("bluesky", "Bluesky", EASY, N_("official API, no keys"), FREE,
           N_("Followers, posts, their likes, replies and reposts."),
           N_("only your handle"), "docs/sources/bluesky.md"),
    Source("metrics", N_("Custom metric"), EASY, N_("any service of yours"), FREE,
           N_("Any number as a card: newsletter subscribers, repository stars, revenue."),
           N_("an address that returns JSON, or a command that prints the number"), "docs/metrics.md"),
    Source("habr", N_("Habr"), EASY, N_("open data, no keys"), FREE,
           N_("Followers, karma, publications, their views and comments."),
           N_("your login on Habr, a Russian-language tech platform"), "docs/sources/habr.md"),
    Source("youtube", "YouTube", MEDIUM, OFFICIAL, FREE,
           N_("Subscribers, views and minutes watched by day, videos."),
           N_("a Google Cloud project and a sign-in in the browser"), "docs/sources/youtube.md"),
    Source("site", N_("Site"), MEDIUM, OFFICIAL, FREE,
           N_("Visitors, sessions, traffic sources and top pages from Google Analytics 4."),
           N_("a Google service account with access to your GA4 property"), "docs/sources/site.md"),
    Source("threads", "Threads", HARD, OFFICIAL, FREE,
           N_("Followers, views by day, reactions, link clicks, posts."),
           N_("your own Meta app and a Threads token"), "docs/sources/threads.md"),
    Source("instagram", "Instagram", HARD, OFFICIAL, FREE,
           N_("Followers, reach by day, views, interactions, stories, posts."),
           N_("a professional account linked to a Facebook Page, a Meta app and a token"), "docs/sources/instagram.md"),
    Source("linkedin", "LinkedIn", EASY, N_("third-party scraper, may break"), N_("about $0.72 a month"),
           N_("Followers or connections, posts with reactions and comments."),
           N_("an Apify account and its token"), "docs/sources/linkedin.md"),
)


def _missing(ctx: Ctx, source_jobs: list[jobs.Job]) -> str | None:
    """What an enabled source lacks to start: the first jobs.blocker of its jobs (a diagnostic, English).
    A source with any snapshot is past the setup: its failures are the business of source health."""
    if any(ctx.latest(job.key) for job in source_jobs):
        return None
    return next((reason for job in source_jobs if (reason := jobs.blocker(job, ctx.config))), None)


def _item(source: Source, missing: str | None) -> dict:
    title = t(source.title)
    if missing is None:
        prompt = t("Connect {source} to my dashboard: read AGENTS.md and {doc}.", source=title, doc=source.doc)
    else:
        prompt = t("Finish connecting {source} to my dashboard: read AGENTS.md and {doc}. run.py check says: {missing}.",
                   source=title, doc=source.doc, missing=missing)
    return {"key": source.key, "title": title, "state": "off" if missing is None else "unfinished",
            "missing": missing, "level": source.level, "level_text": t(LEVELS[source.level]),
            "via": t(source.via), "cost": t(source.cost), "gives": t(source.gives), "needs": t(source.needs),
            "guide": DOCS_URL + source.doc, "prompt": prompt}


def section(ctx: Ctx) -> dict:
    """{"connected", "total", "items"}: how many sources work out of all, and the rest as cards, unfinished
    ones first. Everything connected -> no items, and the page has no section."""
    enabled = jobs.enabled(ctx.config)
    unfinished, off = [], []
    for source in SOURCES:
        own = [job for job in enabled if job.source == source.key]
        if not own:
            off.append(_item(source, None))
        elif (missing := _missing(ctx, own)) is not None:
            unfinished.append(_item(source, missing))
    items = unfinished + off
    return {"connected": len(SOURCES) - len(items), "total": len(SOURCES), "items": items}
