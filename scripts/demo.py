#!/usr/bin/env python3
"""Dashboard demo: an invented history of every source and a ready page, with no network and no keys.

    python scripts/demo.py [--days N] [--out FOLDER] [--language CODE]

FOLDER/data gets snapshots for N days (200 by default: the 90-day window and "vs previous 90 days" are full)
in the same formats the collectors/*.py write, plus the runner's status.json; FOLDER/out gets the page built
by the usual render (render.render). The default folder is demo/ at the repository root (it is in
.gitignore). At the end the command prints how to open the page.

The config is built in code: every source enabled, the title "Demo", the local day UTC+3, one custom
metric. --language sets the page language (English by default); the invented content stays English.
Names, texts and numbers are invented. Randomness has a fixed seed: the same N and the same "now" give
the same history.

How the snapshots come about. First an invented "world": followers, views and publications of every
platform by day, starting BACK days before the first snapshot, because some APIs return the past at once
(Threads views for 182 days, Telegram graphs, a YouTube report for 186 days, GA4, Instagram reach for
90). Then, on the run.py schedule (daily jobs at 00:45 local, the site at 12:45, hourly ones every
HOURLY_EVERY hours and in the last hour), each snapshot is taken from the world as the collector would
return it at that moment. No collector runs. The last snapshots are fresh, so the health rows are ok.
"""
import argparse
import json
import math
import os
import random
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import render  # noqa: E402  (after sys.path)
from socialdash import i18n, jobs  # noqa: E402
from socialdash.config import Config, from_dict  # noqa: E402

SEED = 20261215
DAYS = 200                    # days of own snapshots by default
DAYS_MIN = 2
DAYS_MAX = 730
BACK = 220                    # days of the "world" before the first snapshot: GA4 looks 210 days back
OFFSET_H = 3                  # the demo's local day: UTC+3
TZ = timezone(timedelta(hours=OFFSET_H))
HOURLY_EVERY = 3              # hourly jobs run every 3 hours in the demo (and in the last hour): smaller files
DAILY_AT, SITE_AT, HOURLY_MINUTE = time(0, 45), time(12, 45), 30
MARKER = ".demo"              # marks a demo folder: the demo never writes into someone else's non-empty one
DEFAULT_OUT = ROOT / "demo"
PORT = 8765
VENV_PYTHON = r".venv\Scripts\python.exe" if os.name == "nt" else ".venv/bin/python"   # as in the collectors' hints
VENV_EXE = ROOT / VENV_PYTHON
SYSTEM_PYTHON = "py -3" if os.name == "nt" else "python3"          # as in the README quick start

RAW_CONFIG = {
    "title": "Demo",
    "utc_offset_hours": OFFSET_H,
    "paths": {"data": "data", "out": "out", "secrets": "secrets"},
    "sources": {
        "threads": {"posts_per_week_target": 4},
        "telegram": {"channel": "example_channel"},
        "linkedin": {"profile_url": "https://www.linkedin.com/in/example-person/"},
        "instagram": {},
        "youtube": {},
        "bluesky": {"handle": "you.example.org"},
        "habr": {"login": "example_user"},
        "site": {"property": "123456789", "url": "https://example.com", "events": ["sign_up"],
                 "event_labels": {"sign_up": "sign-ups"}},
    },
    "metrics": [{"key": "newsletter", "title": "Newsletter", "url": "https://api.example.com/v1/stats",
                 "path": "data.subscribers", "label": "subscribers", "link": "https://example.com"}],
}

TITLES = (
    "How I keep project notes", "Five mistakes in my first landing page", "Week in review: what worked",
    "Why I stopped posting every day", "A checklist before launching a newsletter", "What to read about analytics",
    "My desk setup: what changed in a year", "How to count reach without fooling yourself", "A short note on mornings",
    "The month in numbers", "A question for readers: what should I write next?", "Three tools for spreadsheets",
    "On deadlines and weekends", "How I pick topics for posts", "Answering questions from the comments",
    "My first video: what went wrong", "What changed this quarter", "A small tip on headlines",
    "The story of a failed launch", "How not to abandon a blog after a month", "I compared three newsletter services",
    "Drafts that never went out", "Why short posts get read more", "A week without social media: the result",
    "How I answer messages", "On editing my own writing", "What I learned from a hundred posts",
)
SOURCES_GA = (("(direct)", "(none)", 0.34), ("google", "organic", 0.27), ("example.org", "referral", 0.11),
              ("news.example.net", "referral", 0.08), ("newsletter", "email", 0.07),
              ("forum.example.net", "referral", 0.05), ("bing", "organic", 0.04), ("duckduckgo", "organic", 0.02),
              ("video.example.com", "referral", 0.015), ("blog.example.org", "referral", 0.005))
PAGES_GA = (("/", 0.31), ("/blog/", 0.17), ("/blog/project-notes", 0.13), ("/pricing", 0.11),
            ("/blog/month-in-numbers", 0.09), ("/about", 0.07), ("/blog/three-tools", 0.05), ("/contacts", 0.04),
            ("/docs/start", 0.02), ("/404", 0.01))


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def local_day(dt: datetime) -> date:
    return dt.astimezone(TZ).date()


def at_local(day: date, clock: time) -> datetime:
    return datetime.combine(day, clock, TZ).astimezone(timezone.utc)


def walk(rng: random.Random, n: int, start: float, drift: float, noise: float) -> list[int]:
    """A series at each day's close: growth with drift and noise, sometimes a spike (a lucky post), never below 0."""
    out, value = [], start
    for _ in range(n):
        value += drift + rng.gauss(0, noise) + (drift * rng.uniform(4, 9) if rng.random() < 0.03 else 0)
        value = max(value, 0)
        out.append(round(value))
    return out


def noisy(rng: random.Random, first: date, n: int, base: float, spread: float, weekly: float = 0.15) -> list[int]:
    """A daily value around base from first: noise and a weekly rhythm, Saturday and Sunday lower by the share
    weekly (a negative share makes them higher)."""
    return [max(0, round(base * (1 - weekly * ((first.weekday() + i) % 7 >= 5)) * rng.uniform(1 - spread, 1 + spread)))
            for i in range(n)]


class Post:
    """A publication of the invented world: when it went out and its reach. By the moment t its views approach
    reach over τ hours, plus a slow tail: the share tail of reach per day."""

    def __init__(self, n: int, ts: datetime, title: str, reach: float, tau_h: float, tail: float = 0.0):
        self.n, self.ts, self.title, self.reach, self.tau_h, self.tail = n, ts, title, reach, tau_h, tail

    def age_h(self, t: datetime) -> float:
        return max(0.0, (t - self.ts).total_seconds() / 3600)

    def views(self, t: datetime) -> int:
        age = self.age_h(t)
        return round(self.reach * (1 - math.exp(-age / self.tau_h)) + self.reach * self.tail * age / 24)

    def share(self, t: datetime, rate: float) -> int:
        return round(self.views(t) * rate)


class World:
    """The invented history: series by local day from first − BACK to the day of now, and the publications."""

    def __init__(self, rng: random.Random, first: date, now: datetime):
        self.rng = rng
        last = local_day(now)
        self.token_expires = now + timedelta(days=75)     # Instagram: far enough for no "token: N days" note
        self.start = first - timedelta(days=BACK)
        n = (last - self.start).days + 1
        self.days = [self.start + timedelta(days=i) for i in range(n)]
        self.followers = {
            "threads": walk(rng, n, 640, 2.4, 2.0), "telegram": walk(rng, n, 2150, 3.0, 2.5),
            "linkedin": walk(rng, n, 2900, 1.8, 1.4), "instagram": walk(rng, n, 4700, 4.0, 3.5),
            "youtube": walk(rng, n, 380, 0.9, 0.7), "habr": walk(rng, n, 260, 0.55, 0.6),
            "newsletter": walk(rng, n, 1200, 2.1, 1.8), "bluesky": walk(rng, n, 310, 1.1, 0.9),
        }
        self.connections = walk(rng, n, 820, 0.6, 0.5)
        self.karma = walk(rng, n, 30, 0.06, 0.25)
        self.threads_views = noisy(rng, self.start, n, 1400, 0.35)
        self.tg_views = noisy(rng, self.start, n, 2600, 0.25)
        self.tg_shares = noisy(rng, self.start, n, 22, 0.5)
        self.ig_reach = noisy(rng, self.start, n, 900, 0.3)
        self.ig_views = noisy(rng, self.start, n, 2300, 0.3)
        self.ig_interactions = noisy(rng, self.start, n, 95, 0.4)
        self.ig_profile_views = noisy(rng, self.start, n, 60, 0.4)
        self.yt_views = noisy(rng, self.start, n, 210, 0.3, weekly=-0.1)
        self.ga_users = noisy(rng, self.start, n, 140, 0.25, weekly=0.3)
        self.ga_signups = [rng.choice((0, 0, 1, 1, 2, 3)) for _ in range(n)]
        counter = iter(range(1, 10**6))
        self.posts = {
            # platform: publications per day, reach, τ of the rise in hours, tail: a share of reach per day
            "threads": self._posts(counter, 0.55, 1500, 16, 0.002, last),
            "telegram": self._posts(counter, 0.45, 900, 30, 0.0, last),
            "instagram": self._posts(counter, 0.3, 1100, 20, 0.0, last),
            "linkedin": self._posts(counter, 0.22, 600, 30, 0.0, last),
            "youtube": self._posts(counter, 0.07, 700, 60, 0.004, last, recent=3),
            "habr": self._posts(counter, 0.05, 2600, 30, 0.003, last, recent=4),
            "bluesky": self._posts(counter, 0.4, 450, 14, 0.0, last),
        }
        self.stories = [ts for day in self.days if rng.random() < 0.55
                        for ts in sorted(at_local(day, time(rng.randint(9, 21), rng.randint(0, 59)))
                                         for _ in range(rng.randint(1, 3)))]

    def _posts(self, counter, per_day: float, reach: float, tau_h: float, tail: float, last: date,
               recent: int = 1) -> list[Post]:
        """The world's publications, by time. A fresh one is guaranteed (recent days ago): every window has posts.
        Titles go round a shuffled list, so neighbouring publications never repeat."""
        rng, posts = self.rng, []
        titles = rng.sample(TITLES, len(TITLES))
        for day in self.days:
            forced = day == last - timedelta(days=recent)
            if forced or rng.random() < per_day:
                ts = at_local(day, time(rng.randint(8, 21), rng.randint(0, 59)))
                posts.append(Post(next(counter), ts, titles[len(posts) % len(titles)],
                                  reach * rng.lognormvariate(0, 0.45), tau_h, tail))
        return posts

    # --- values at the moment t ---

    def index(self, day: date) -> int:
        return (day - self.start).days

    def value(self, series: list[int], t: datetime) -> int:
        """The value of a series at the moment t: from yesterday's close to today's by the share of the day passed."""
        local = t.astimezone(TZ)
        i = self.index(local.date())
        prev = series[i - 1] if i > 0 else series[i]
        frac = (local.hour * 3600 + local.minute * 60 + local.second) / 86400
        return round(prev + (series[i] - prev) * frac)

    def per_day(self, series: list[int], first: date, last: date) -> dict[str, int]:
        return {d.isoformat(): series[self.index(d)] for d in self.span(first, last)}

    @staticmethod
    def span(first: date, last: date) -> list[date]:
        return [first + timedelta(days=i) for i in range((last - first).days + 1)]

    def total(self, series: list[int], last: date, days: int) -> int:
        i = self.index(last)
        return sum(series[max(0, i - days + 1):i + 1])

    def gained(self, key: str, day: date) -> int:
        i = self.index(day)
        return self.followers[key][i] - self.followers[key][i - 1] if i > 0 else 0

    def published(self, platform: str, t: datetime) -> list[Post]:
        """Publications out by the moment t, newest first."""
        return [p for p in reversed(self.posts[platform]) if p.ts <= t]


# --- collector snapshots: data at the moment t ---

def threads_data(w: World, t: datetime) -> dict:
    today = local_day(t)
    views = w.per_day(w.threads_views, today - timedelta(days=181), today)
    elapsed = (t.astimezone(TZ) - datetime.combine(today, time(0), TZ)).total_seconds() / 86400
    views[today.isoformat()] = round(views[today.isoformat()] * elapsed)        # today is not over yet
    windows = {}
    for days in (7, 30, 90):
        total = w.total(w.threads_views, today - timedelta(days=1), days)
        windows[f"w{days}"] = {"likes": round(total * 0.031), "replies": round(total * 0.009),
                               "reposts": round(total * 0.004), "quotes": round(total * 0.0012),
                               "clicks": round(total * 0.006)}
    return {"followers": w.value(w.followers["threads"], t), **windows, "views_daily": views,
            "token_expires_at": iso(t + timedelta(days=60)), "username": "example_user"}


def threads_posts_data(w: World, t: datetime) -> dict:
    posts = []
    for p in w.published("threads", t):
        if p.ts < t - timedelta(days=91):
            break
        fresh = p.ts >= t - timedelta(days=30)
        posts.append({"id": f"1789{p.n:013d}", "timestamp": iso(p.ts),
                      "permalink": f"https://www.threads.com/@example_user/post/Demo{p.n:05d}",
                      "text": p.title[:80], "media_type": ("TEXT_POST", "IMAGE", "CAROUSEL_ALBUM")[p.n % 3],
                      "is_quote_post": p.n % 11 == 0,
                      "views": p.views(t) if fresh else None, "likes": p.share(t, 0.035) if fresh else None,
                      "replies": p.share(t, 0.008) if fresh else None, "reposts": p.share(t, 0.004) if fresh else None,
                      "quotes": p.share(t, 0.001) if fresh else None})
    return {"username": "example_user", "posts": posts}


def telegram_data(w: World, t: datetime) -> dict:
    return {"participants": w.value(w.followers["telegram"], t)}


def telegram_stats_data(w: World, t: datetime) -> dict:
    last = t.astimezone(timezone.utc).date()                            # Telegram graphs use UTC dates
    days = w.span(last - timedelta(days=91), last)                      # 92 days: what Telegram usually returns
    joined, left = {}, {}
    for d in days:
        gain = w.gained("telegram", d)
        gone = 1 + w.index(d) % 4
        joined[d.isoformat()], left[d.isoformat()] = max(0, gain) + gone, gone + max(0, -gain)
    views = w.per_day(w.tg_views, days[0], last)
    shares = w.per_day(w.tg_shares, days[0], last)
    sources = {"URL": {}, "Search": {}, "Channels": {}}
    for d, came in joined.items():
        sources["Channels"][d] = came // 3
        sources["Search"][d] = came // 4
        sources["URL"][d] = came - came // 3 - came // 4
    week = [p.views(t) for p in w.published("telegram", t) if p.ts >= t - timedelta(days=7)] or [0]
    posts = [{"id": 1000 + p.n, "date": iso(p.ts), "views": p.views(t), "forwards": p.share(t, 0.012),
              "reactions": p.share(t, 0.03), "text": p.title[:80]}
             for p in w.published("telegram", t) if p.ts >= t - timedelta(days=91)]
    current = sum(week) / len(week)
    return {"graphs": {"growth": {"Total followers": w.per_day(w.followers["telegram"], days[0], last)},
                       "followers": {"Joined": joined, "Left": left},
                       "interactions": {"Views": views, "Shares": shares},
                       "sources": sources},
            "views_per_post": {"current": round(current, 1), "previous": round(current * 0.93, 1)},
            "posts": sorted(posts, key=lambda p: p["id"])}


def linkedin_data(w: World, t: datetime) -> dict:
    return {"followers": w.value(w.followers["linkedin"], t), "connections": w.value(w.connections, t)}


def linkedin_posts_data(w: World, t: datetime) -> dict:
    published = w.published("linkedin", t)
    posts = [{"date": iso(p.ts), "text": p.title[:80], "reactions": p.share(t, 0.04), "comments": p.share(t, 0.006)}
             for p in published[:10]]
    return {"posts": posts, "max_posts": 10, "truncated": len(published) >= 10}


def apify_data(w: World, t: datetime) -> dict:
    utc = t.astimezone(timezone.utc)
    start = utc.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = (start + timedelta(days=32)).replace(day=1) - timedelta(milliseconds=1)
    used = 0.026 * ((utc - start).total_seconds() / 86400)            # ≈ the LinkedIn profile and posts per day
    return {"main": {"used_usd": round(used, 4), "limit_usd": 5,
                     "cycle_start": start.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                     "cycle_end": end.isoformat(timespec="milliseconds").replace("+00:00", "Z")}}


def instagram_data(w: World, t: datetime) -> dict:
    return {"followers": w.value(w.followers["instagram"], t),
            "media_count": 180 + len(w.published("instagram", t)), "username": "example_user"}


def _ig_time(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")    # as Meta returns it


def instagram_daily_data(w: World, t: datetime) -> dict:
    today = t.astimezone(timezone.utc).date()
    reach = w.per_day(w.ig_reach, today - timedelta(days=89), today)
    elapsed = (t.astimezone(timezone.utc) - datetime.combine(today, time(0), timezone.utc)).total_seconds() / 86400
    reach[today.isoformat()] = round(reach[today.isoformat()] * elapsed)
    yesterday = local_day(t) - timedelta(days=1)
    totals = {}
    for days, unique in ((7, 0.62), (30, 0.41)):
        totals[str(days)] = {"views": w.total(w.ig_views, yesterday, days),
                             "total_interactions": w.total(w.ig_interactions, yesterday, days),
                             "profile_views": w.total(w.ig_profile_views, yesterday, days),
                             "accounts_engaged": round(w.total(w.ig_interactions, yesterday, days) * 0.7),
                             "reach": round(w.total(w.ig_reach, yesterday, days) * unique)}
    totals["90"] = {"views": w.total(w.ig_views, yesterday, 90),
                    "total_interactions": w.total(w.ig_interactions, yesterday, 90)}
    month = w.span(yesterday - timedelta(days=29), yesterday)
    unfollows = sum(2 + w.index(d) % 3 for d in month)
    follows = sum(w.gained("instagram", d) for d in month) + unfollows
    media = [{"id": f"1800{p.n:011d}", "timestamp": _ig_time(p.ts),
              "media_product_type": ("FEED", "REELS", "CAROUSEL_ALBUM")[p.n % 3],
              "like_count": p.share(t, 0.06), "comments_count": p.share(t, 0.004), "caption": p.title[:80],
              "permalink": f"https://www.instagram.com/p/DEMO{p.n:05d}/"}
             for p in w.published("instagram", t)[:50]]
    first = w.published("instagram", t)[0]
    insights = {"id": media[0]["id"], "reach": first.views(t), "likes": media[0]["like_count"],
                "comments": media[0]["comments_count"], "shares": first.share(t, 0.008), "saved": first.share(t, 0.012)}
    if media[0]["media_product_type"] == "REELS":
        insights["views"] = round(first.views(t) * 1.6)
    stories = [{"id": f"1790{int(ts.timestamp()):011d}", "timestamp": _ig_time(ts),
                "reach": 150 + int(ts.timestamp()) % 120}
               for ts in w.stories if t - timedelta(days=1) < ts <= t]                # stories live for a day
    return {"reach_daily": reach, "totals": totals, "follows": {"follows": follows, "unfollows": unfollows},
            "media": media, "latest_insights": insights, "stories": stories,
            "token": {"data_access_expires_at": iso(w.token_expires), "expires_at": None}}


def youtube_data(w: World, t: datetime) -> dict:
    end = t.astimezone(timezone.utc).date()
    start, through = end - timedelta(days=185), end - timedelta(days=3)    # Analytics lags 2–3 days behind
    daily = {}
    for d in w.span(start, through):
        gain = w.gained("youtube", d)
        lost = w.index(d) % 3 == 0
        views = w.yt_views[w.index(d)]
        daily[d.isoformat()] = {"views": views, "minutes": round(views * 2.7), "gained": max(0, gain) + lost,
                                "lost": int(lost) + max(0, -gain)}
    videos = [{"id": f"dmo{p.n:08d}", "published_at": p.ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
               "title": p.title[:80], "views": p.views(t)}
              for i, p in enumerate(w.published("youtube", t)) if i < 50 or p.ts >= t - timedelta(days=97)]
    return {"title": "Example channel", "custom_url": "@example_channel",
            "subscribers": w.value(w.followers["youtube"], t),
            "views_total": 52000 + w.total(w.yt_views, local_day(t), w.index(local_day(t)) + 1),
            "videos": videos, "daily": daily, "data_from": start.isoformat(), "data_through": through.isoformat()}


def bluesky_data(w: World, t: datetime) -> dict:
    since = t - timedelta(days=91)
    posts = [{"id": f"3demo{p.n:08d}", "timestamp": iso(p.ts),
              "url": f"https://bsky.app/profile/you.example.org/post/3demo{p.n:08d}", "text": p.title[:80],
              "likes": p.share(t, 0.05), "replies": p.share(t, 0.01), "reposts": p.share(t, 0.012),
              "quotes": p.share(t, 0.003)}
             for i, p in enumerate(w.published("bluesky", t)) if i < 10 or p.ts >= since]
    return {"handle": "you.example.org", "followers": w.value(w.followers["bluesky"], t), "posts": posts}


def habr_data(w: World, t: datetime) -> dict:
    pubs = [{"id": str(800000 + p.n), "published_at": iso(p.ts), "title": p.title[:80], "views": p.views(t),
             "comments": round(p.reach * 0.012 * (1 - math.exp(-p.age_h(t) / 48))),
             "favorites": round(p.reach * 0.02 * (1 - math.exp(-p.age_h(t) / 72))), "score": 3 + p.n % 17}
            for p in w.published("habr", t)]
    karma = w.value(w.karma, t)
    return {"login": "example_user", "followers": w.value(w.followers["habr"], t), "karma": karma,
            "karma_votes": 40 + karma * 2, "rating": round(karma * 0.4, 1), "rating_pos": None,
            "counts": {"articles": len(pubs), "posts": 0, "news": 0,
                       "comments": 120 + sum(p["comments"] for p in pubs)},
            "lists_at": iso(t - timedelta(seconds=2)), "publications": pubs}


def _ga_day(w: World, d: date) -> dict:
    users = w.ga_users[w.index(d)]
    return {"users": users, "new_users": round(users * 0.72), "sessions": round(users * 1.3),
            "engaged_sessions": round(users * 0.74), "page_views": round(users * 2.4),
            "events": {"sign_up": w.ga_signups[w.index(d)]}}


def _ga_window(w: World, last: date, days: int, unique: float) -> dict:
    rows = [_ga_day(w, d) for d in w.span(last - timedelta(days=days - 1), last)]
    total = {key: sum(r[key] for r in rows) for key in ("users", "new_users", "sessions", "engaged_sessions",
                                                         "page_views")}
    total["users"], total["new_users"] = round(total["users"] * unique), round(total["new_users"] * unique)
    total["events"] = {"sign_up": sum(r["events"]["sign_up"] for r in rows)}
    return total


def ga4_data(w: World, t: datetime) -> dict:
    end = local_day(t) - timedelta(days=1)
    windows, sources, pages = {}, {}, {}
    for days, unique in ((7, 0.82), (30, 0.66), (90, 0.55)):
        cur = _ga_window(w, end, days, unique)
        windows[str(days)] = {"cur": cur, "prev": _ga_window(w, end - timedelta(days=days), days, unique)}
        sources[str(days)] = [{"source": s, "medium": m, "sessions": round(cur["sessions"] * share),
                               "users": round(cur["users"] * share * 0.9)} for s, m, share in SOURCES_GA]
        pages[str(days)] = [{"path": path, "views": round(cur["page_views"] * share),
                             "users": round(cur["users"] * share * 1.1)} for path, share in PAGES_GA]
    return {"property": "123456789", "time_zone": "Europe/Moscow", "end": end.isoformat(), "events": ["sign_up"],
            "first_day": max(w.start, end - timedelta(days=209)).isoformat(),
            "daily": {d.isoformat(): _ga_day(w, d) for d in w.span(end - timedelta(days=94), end)},
            "windows": windows, "sources": sources, "pages": pages}


def metric_data(w: World, t: datetime) -> dict:
    return {"value": w.value(w.followers["newsletter"], t)}


# job (socialdash/jobs.py) -> the data of its snapshot at the moment t; the schedule is the job's plan
SNAPSHOTS = {
    "threads": threads_data, "threads-posts": threads_posts_data,
    "telegram": telegram_data, "telegram-stats": telegram_stats_data,
    "linkedin": linkedin_data, "linkedin-posts": linkedin_posts_data, "apify": apify_data,
    "instagram": instagram_data, "instagram-daily": instagram_daily_data,
    "youtube": youtube_data, "bluesky": bluesky_data, "habr": habr_data, "ga4": ga4_data,
    "metric-newsletter": metric_data,
}


class DemoError(Exception):
    """The demo cannot be built; the text is for a person."""


def run_times(plan: str, first: date, now: datetime) -> list[datetime]:
    """The run moments of a plan from the first day to now: daily ones at their time, hourly ones every
    HOURLY_EVERY hours and in the last hour before now."""
    days = World.span(first, local_day(now))
    if plan in ("daily", "site"):
        clock = DAILY_AT if plan == "daily" else SITE_AT
        return [t for d in days if (t := at_local(d, clock)) <= now]
    times = [at_local(d, time(h, HOURLY_MINUTE)) for d in days for h in range(0, 24, HOURLY_EVERY)]
    last = now.astimezone(TZ).replace(minute=HOURLY_MINUTE, second=0, microsecond=0)
    if last > now:
        last -= timedelta(hours=1)
    return sorted({t for t in times if t <= now} | {last.astimezone(timezone.utc)})


def config_for(folder: Path, language: str = i18n.DEFAULT) -> Config:
    """The demo config: all sources and one custom metric, the data, out and secrets folders inside folder,
    the page in language."""
    raw = json.loads(json.dumps(RAW_CONFIG))
    raw["language"] = language
    return from_dict(raw, base=Path(folder))


def _check_folder(folder: Path) -> None:
    """The demo writes only into an empty folder or its own earlier one (with the MARKER): an --out pointed
    at a folder with real snapshots by mistake does not overwrite them."""
    if folder.exists() and (not folder.is_dir() or (any(folder.iterdir()) and not (folder / MARKER).is_file())):
        raise DemoError(f"folder {folder} is not empty and does not look like a demo folder — give --out an empty "
                        "or a new one")


def build(folder: Path, days: int = DAYS, now: datetime | None = None, seed: int = SEED,
          language: str = i18n.DEFAULT) -> dict:
    """Snapshots for `days` days in folder/data and the page in folder/out in `language`; returns data.json."""
    folder = Path(folder).resolve()
    _check_folder(folder)
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    config = config_for(folder, language)
    planned = {job.key: job.plan for job in jobs.enabled(config)}
    if set(planned) != set(SNAPSHOTS):   # the demo and the job list differ: the page would get missing rows
        raise DemoError(f"the demo and the jobs of socialdash/jobs.py differ: "
                        f"{', '.join(sorted(set(planned) ^ set(SNAPSHOTS)))}")
    first = local_day(now) - timedelta(days=days - 1)
    world = World(random.Random(seed), first, now)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / MARKER).write_text("demo folder: python scripts/demo.py\n", encoding="utf-8")
    config.data_dir.mkdir(parents=True, exist_ok=True)
    status = {}
    for key, make in SNAPSHOTS.items():
        lines = []
        for i, run in enumerate(run_times(planned[key], first, now)):
            captured = min(now, run + timedelta(seconds=4 + i % 40))     # a collector takes a few seconds
            lines.append(json.dumps({"v": 1, "source": key, "captured_at": iso(captured),
                                     "data": make(world, captured), "errors": {}}, ensure_ascii=False))
            status[key] = {"last_ok": iso(captured), "last_error": None, "last_error_at": None}
        (config.data_dir / f"{key}.jsonl").write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    (config.data_dir / "status.json").write_text(
        json.dumps(status, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return render.render(config, now)


def _days(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a whole number of days, got {text!r}") from None
    if not DAYS_MIN <= value <= DAYS_MAX:
        raise argparse.ArgumentTypeError(f"expected {DAYS_MIN} to {DAYS_MAX} days")
    return value


def _shown(path: Path) -> str:
    """A path for the hint: relative to the current folder if it is inside it, otherwise full."""
    try:
        return Path(os.path.relpath(path)).as_posix() if not os.path.relpath(path).startswith("..") else str(path)
    except ValueError:            # another drive on Windows
        return str(path)


def _python() -> str:
    """Python for the "open the page" hint: from .venv, as in the project's other hints (a path from the
    current folder, otherwise full); no .venv yet (the demo runs before setup, as in the README quick start):
    the system one."""
    if not VENV_EXE.is_file():
        return SYSTEM_PYTHON
    try:
        shown = os.path.relpath(VENV_EXE)
    except ValueError:            # another drive on Windows
        return str(VENV_EXE)
    return str(VENV_EXE) if shown.startswith("..") else shown


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):   # non-ASCII text in redirected output on Windows
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(prog="demo.py", description="A demo page on invented data: "
                                     "no network and no keys.")
    parser.add_argument("--days", type=_days, default=DAYS, metavar="N",
                        help=f"how many days of history to invent, {DAYS_MIN}..{DAYS_MAX}, default {DAYS}")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, metavar="FOLDER",
                        help="where to put data/ and out/, default demo/ at the repository root")
    parser.add_argument("--language", choices=i18n.languages(), default=i18n.DEFAULT,
                        help=f"page language, default {i18n.DEFAULT}; the invented content stays English")
    args = parser.parse_args(argv)
    try:
        data = build(args.out, args.days, language=args.language)
    except DemoError as e:
        print(f"demo.py: {e}", file=sys.stderr)
        return 2
    page = Path(args.out).resolve() / "out"
    print(f"Demo ready: {len(data['order'])} cards, {args.days} days of history.")
    print(f"Snapshots: {_shown(page.parent / 'data')}; page: {_shown(page)}")
    print("Open the page:")
    print(f"  {_python()} -m http.server -d {_shown(page)} {PORT} --bind 127.0.0.1")
    print(f"  http://127.0.0.1:{PORT}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
