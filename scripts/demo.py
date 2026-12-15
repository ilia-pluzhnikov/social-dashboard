#!/usr/bin/env python3
"""Демо дашборда: выдуманная история всех источников и готовая страница — без сети и без ключей.

    python scripts/demo.py [--days N] [--out ПАПКА]

В ПАПКА/data — снимки за N суток (по умолчанию 200: окно 90 дней и «к прошлым 90 дням» заполнены)
в тех же форматах, что пишут сборщики collectors/*.py, и status.json раннера; в ПАПКА/out — страница,
собранная обычным рендером (render.render). Папка по умолчанию — demo/ в корне репозитория (она в
.gitignore). В конце команда печатает, как открыть страницу.

Конфиг собран в коде: все источники включены, заголовок «Демо», свои сутки — UTC+3, одна своя
метрика. Имена, тексты и числа выдуманы. Случайность — с фиксированным зерном: при тех же N и том же
«сейчас» история та же.

Как получаются снимки. Сначала выдумывается «мир»: подписчики, просмотры и публикации каждой площадки
по дням — с запасом в BACK суток до первого снимка, потому что часть API отдаёт прошлое сразу
(просмотры Threads за 182 суток, графики Telegram, отчёт YouTube на 186 суток, GA4, охват Instagram
за 90). Потом по расписанию run.py — суточные задания в 00:45 своих суток, сайт в 12:45, почасовые
раз в HOURLY_EVERY часа и в последний час — из мира собирается снимок, какой в этот момент вернул бы
сборщик. Сборщики не запускаются. Последние снимки свежие, поэтому строки здоровья — ok.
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

import render  # noqa: E402  (после sys.path)
from socialdash import jobs  # noqa: E402
from socialdash.config import Config, from_dict  # noqa: E402

SEED = 20261215
DAYS = 200                    # суток своих снимков по умолчанию
DAYS_MIN = 2
DAYS_MAX = 730
BACK = 220                    # суток «мира» до первого снимка: GA4 смотрит на 210 суток назад
OFFSET_H = 3                  # свои сутки демо: UTC+3
TZ = timezone(timedelta(hours=OFFSET_H))
HOURLY_EVERY = 3              # почасовые задания в демо — раз в 3 часа (и в последний час): файлы меньше
DAILY_AT, SITE_AT, HOURLY_MINUTE = time(0, 45), time(12, 45), 30
MARKER = ".demo"              # метка папки демо: в чужую непустую папку демо не пишет
DEFAULT_OUT = ROOT / "demo"
PORT = 8765
VENV_PYTHON = r".venv\Scripts\python.exe" if os.name == "nt" else ".venv/bin/python"   # как в подсказках сборщиков
VENV_EXE = ROOT / VENV_PYTHON
SYSTEM_PYTHON = "py -3" if os.name == "nt" else "python3"          # как в быстром старте README

RAW_CONFIG = {
    "title": "Демо",
    "utc_offset_hours": OFFSET_H,
    "paths": {"data": "data", "out": "out", "secrets": "secrets"},
    "sources": {
        "threads": {"posts_per_week_target": 4},
        "telegram": {"channel": "example_channel"},
        "linkedin": {"profile_url": "https://www.linkedin.com/in/example-person/"},
        "instagram": {},
        "youtube": {},
        "habr": {"login": "example_user"},
        "site": {"property": "123456789", "url": "https://example.com", "events": ["sign_up"],
                 "event_labels": {"sign_up": "регистрации"}},
    },
    "metrics": [{"key": "newsletter", "title": "Рассылка", "url": "https://api.example.com/v1/stats",
                 "path": "data.subscribers", "label": "подписчики", "link": "https://example.com"}],
}

TITLES = (
    "Как я веду заметки по проектам", "Пять ошибок в первом лендинге", "Разбор недели: что сработало",
    "Почему я перестал постить каждый день", "Чек-лист перед запуском рассылки", "Что почитать про аналитику",
    "Мой рабочий стол: что изменилось за год", "Как считать охват и не обманывать себя", "Короткая заметка про утро",
    "Итоги месяца в цифрах", "Вопрос к читателям: о чём написать дальше", "Три инструмента для таблиц",
    "Заметка о дедлайнах и выходных", "Как я выбираю темы для постов", "Ответы на вопросы из комментариев",
    "Первый опыт с видео: что пошло не так", "Что изменилось за квартал", "Маленький совет про заголовки",
    "История одного неудачного запуска", "Как не забросить блог через месяц", "Сравнил три сервиса рассылок",
    "Черновики, которые так и не вышли", "Почему короткие посты читают лучше", "Неделя без соцсетей: итог",
    "Как я отвечаю на сообщения", "Про редактуру своих текстов", "Что я понял за сто публикаций",
)
SOURCES_GA = (("(direct)", "(none)", 0.34), ("google", "organic", 0.27), ("example.org", "referral", 0.11),
              ("news.example.net", "referral", 0.08), ("newsletter", "email", 0.07),
              ("forum.example.net", "referral", 0.05), ("bing", "organic", 0.04), ("duckduckgo", "organic", 0.02),
              ("video.example.com", "referral", 0.015), ("blog.example.org", "referral", 0.005))
PAGES_GA = (("/", 0.31), ("/blog/", 0.17), ("/blog/kak-vesti-zametki", 0.13), ("/pricing", 0.11),
            ("/blog/itogi-mesyaca", 0.09), ("/about", 0.07), ("/blog/tri-instrumenta", 0.05), ("/contacts", 0.04),
            ("/docs/start", 0.02), ("/404", 0.01))


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def local_day(dt: datetime) -> date:
    return dt.astimezone(TZ).date()


def at_local(day: date, clock: time) -> datetime:
    return datetime.combine(day, clock, TZ).astimezone(timezone.utc)


def walk(rng: random.Random, n: int, start: float, drift: float, noise: float) -> list[int]:
    """Ряд на закрытие суток: рост с дрейфом и шумом, иногда всплеск (удачный пост), не ниже нуля."""
    out, value = [], start
    for _ in range(n):
        value += drift + rng.gauss(0, noise) + (drift * rng.uniform(4, 9) if rng.random() < 0.03 else 0)
        value = max(value, 0)
        out.append(round(value))
    return out


def noisy(rng: random.Random, first: date, n: int, base: float, spread: float, weekly: float = 0.15) -> list[int]:
    """Дневное значение около base с first: шум и недельный ритм — в субботу и воскресенье на долю weekly
    меньше (отрицательная доля — больше)."""
    return [max(0, round(base * (1 - weekly * ((first.weekday() + i) % 7 >= 5)) * rng.uniform(1 - spread, 1 + spread)))
            for i in range(n)]


class Post:
    """Публикация выдуманного мира: время выхода и охват. Просмотры к моменту t набираются к reach за
    τ часов, плюс медленный хвост — доля tail от охвата в сутки."""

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
    """Выдуманная история: ряды по своим суткам от first − BACK до суток now и публикации площадок."""

    def __init__(self, rng: random.Random, first: date, now: datetime):
        self.rng = rng
        last = local_day(now)
        self.token_expires = now + timedelta(days=75)     # Instagram: без заметки «токен: осталось N дн.»
        self.start = first - timedelta(days=BACK)
        n = (last - self.start).days + 1
        self.days = [self.start + timedelta(days=i) for i in range(n)]
        self.followers = {
            "threads": walk(rng, n, 640, 2.4, 2.0), "telegram": walk(rng, n, 2150, 3.0, 2.5),
            "linkedin": walk(rng, n, 2900, 1.8, 1.4), "instagram": walk(rng, n, 4700, 4.0, 3.5),
            "youtube": walk(rng, n, 380, 0.9, 0.7), "habr": walk(rng, n, 260, 0.55, 0.6),
            "newsletter": walk(rng, n, 1200, 2.1, 1.8),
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
            # площадка: публикаций в сутки, охват, τ набора в часах, хвост — доля охвата в сутки
            "threads": self._posts(counter, 0.55, 1500, 16, 0.002, last),
            "telegram": self._posts(counter, 0.45, 900, 30, 0.0, last),
            "instagram": self._posts(counter, 0.3, 1100, 20, 0.0, last),
            "linkedin": self._posts(counter, 0.22, 600, 30, 0.0, last),
            "youtube": self._posts(counter, 0.07, 700, 60, 0.004, last, recent=3),
            "habr": self._posts(counter, 0.05, 2600, 30, 0.003, last, recent=4),
        }
        self.stories = [ts for day in self.days if rng.random() < 0.55
                        for ts in sorted(at_local(day, time(rng.randint(9, 21), rng.randint(0, 59)))
                                         for _ in range(rng.randint(1, 3)))]

    def _posts(self, counter, per_day: float, reach: float, tau_h: float, tail: float, last: date,
               recent: int = 1) -> list[Post]:
        """Публикации мира, по времени. Свежая гарантирована (recent суток назад): у каждого окна есть посты.
        Заголовки идут по кругу перемешанного списка: соседние публикации не повторяются."""
        rng, posts = self.rng, []
        titles = rng.sample(TITLES, len(TITLES))
        for day in self.days:
            forced = day == last - timedelta(days=recent)
            if forced or rng.random() < per_day:
                ts = at_local(day, time(rng.randint(8, 21), rng.randint(0, 59)))
                posts.append(Post(next(counter), ts, titles[len(posts) % len(titles)],
                                  reach * rng.lognormvariate(0, 0.45), tau_h, tail))
        return posts

    # --- значения на момент t ---

    def index(self, day: date) -> int:
        return (day - self.start).days

    def value(self, series: list[int], t: datetime) -> int:
        """Значение ряда в момент t: от закрытия вчера к закрытию сегодня по доле прошедших суток."""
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
        """Публикации, вышедшие к моменту t, новые первыми."""
        return [p for p in reversed(self.posts[platform]) if p.ts <= t]


# --- снимки сборщиков: data на момент t ---

def threads_data(w: World, t: datetime) -> dict:
    today = local_day(t)
    views = w.per_day(w.threads_views, today - timedelta(days=181), today)
    elapsed = (t.astimezone(TZ) - datetime.combine(today, time(0), TZ)).total_seconds() / 86400
    views[today.isoformat()] = round(views[today.isoformat()] * elapsed)        # сегодняшний день неполный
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
    last = t.astimezone(timezone.utc).date()                            # графики Telegram — по UTC-датам
    days = w.span(last - timedelta(days=91), last)                      # 92 дня — столько обычно отдаёт Telegram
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
    used = 0.026 * ((utc - start).total_seconds() / 86400)            # ≈ профиль и посты LinkedIn в сутки
    return {"main": {"used_usd": round(used, 4), "limit_usd": 5,
                     "cycle_start": start.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                     "cycle_end": end.isoformat(timespec="milliseconds").replace("+00:00", "Z")}}


def instagram_data(w: World, t: datetime) -> dict:
    return {"followers": w.value(w.followers["instagram"], t),
            "media_count": 180 + len(w.published("instagram", t)), "username": "example_user"}


def _ig_time(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")    # как отдаёт Meta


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
               for ts in w.stories if t - timedelta(days=1) < ts <= t]                # сторис живут сутки
    return {"reach_daily": reach, "totals": totals, "follows": {"follows": follows, "unfollows": unfollows},
            "media": media, "latest_insights": insights, "stories": stories,
            "token": {"data_access_expires_at": iso(w.token_expires), "expires_at": None}}


def youtube_data(w: World, t: datetime) -> dict:
    end = t.astimezone(timezone.utc).date()
    start, through = end - timedelta(days=185), end - timedelta(days=3)    # Analytics отстаёт на 2–3 дня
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
    return {"title": "Пример канала", "custom_url": "@example_channel",
            "subscribers": w.value(w.followers["youtube"], t),
            "views_total": 52000 + w.total(w.yt_views, local_day(t), w.index(local_day(t)) + 1),
            "videos": videos, "daily": daily, "data_from": start.isoformat(), "data_through": through.isoformat()}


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


# задание (socialdash/jobs.py) -> data его снимка на момент t; расписание — план задания
SNAPSHOTS = {
    "threads": threads_data, "threads-posts": threads_posts_data,
    "telegram": telegram_data, "telegram-stats": telegram_stats_data,
    "linkedin": linkedin_data, "linkedin-posts": linkedin_posts_data, "apify": apify_data,
    "instagram": instagram_data, "instagram-daily": instagram_daily_data,
    "youtube": youtube_data, "habr": habr_data, "ga4": ga4_data,
    "metric-newsletter": metric_data,
}


class DemoError(Exception):
    """Демо не собрать: текст — для человека."""


def run_times(plan: str, first: date, now: datetime) -> list[datetime]:
    """Моменты прогонов плана с первых суток по now: суточные — в своё время, почасовые — раз в
    HOURLY_EVERY часа и в последний час перед now."""
    days = World.span(first, local_day(now))
    if plan in ("daily", "site"):
        clock = DAILY_AT if plan == "daily" else SITE_AT
        return [t for d in days if (t := at_local(d, clock)) <= now]
    times = [at_local(d, time(h, HOURLY_MINUTE)) for d in days for h in range(0, 24, HOURLY_EVERY)]
    last = now.astimezone(TZ).replace(minute=HOURLY_MINUTE, second=0, microsecond=0)
    if last > now:
        last -= timedelta(hours=1)
    return sorted({t for t in times if t <= now} | {last.astimezone(timezone.utc)})


def config_for(folder: Path) -> Config:
    """Конфиг демо: все источники и одна своя метрика; папки data, out и secrets — внутри folder."""
    return from_dict(json.loads(json.dumps(RAW_CONFIG)), base=Path(folder))


def _check_folder(folder: Path) -> None:
    """Демо пишет только в пустую папку или в свою прежнюю (с меткой MARKER): --out, по ошибке
    направленный на папку с настоящими снимками, их не затрёт."""
    if folder.exists() and (not folder.is_dir() or (any(folder.iterdir()) and not (folder / MARKER).is_file())):
        raise DemoError(f"папка {folder} не пуста и не похожа на папку демо — укажите в --out пустую или новую")


def build(folder: Path, days: int = DAYS, now: datetime | None = None, seed: int = SEED) -> dict:
    """Снимки за days суток в folder/data и страница в folder/out; возвращает data.json."""
    folder = Path(folder).resolve()
    _check_folder(folder)
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    config = config_for(folder)
    planned = {job.key: job.plan for job in jobs.enabled(config)}
    if set(planned) != set(SNAPSHOTS):   # демо и список заданий разошлись — страница вышла бы со строками missing
        raise DemoError(f"демо и задания socialdash/jobs.py расходятся: "
                        f"{', '.join(sorted(set(planned) ^ set(SNAPSHOTS)))}")
    first = local_day(now) - timedelta(days=days - 1)
    world = World(random.Random(seed), first, now)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / MARKER).write_text("папка демо: python scripts/demo.py\n", encoding="utf-8")
    config.data_dir.mkdir(parents=True, exist_ok=True)
    status = {}
    for key, make in SNAPSHOTS.items():
        lines = []
        for i, run in enumerate(run_times(planned[key], first, now)):
            captured = min(now, run + timedelta(seconds=4 + i % 40))     # сборщику нужно несколько секунд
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
        raise argparse.ArgumentTypeError(f"нужно целое число суток, а не {text!r}") from None
    if not DAYS_MIN <= value <= DAYS_MAX:
        raise argparse.ArgumentTypeError(f"нужно от {DAYS_MIN} до {DAYS_MAX} суток")
    return value


def _shown(path: Path) -> str:
    """Путь для подсказки: относительно текущей папки, если он внутри неё, иначе полный."""
    try:
        return Path(os.path.relpath(path)).as_posix() if not os.path.relpath(path).startswith("..") else str(path)
    except ValueError:            # другой диск в Windows
        return str(path)


def _python() -> str:
    """Python для подсказки «откройте страницу»: из .venv, как в остальных подсказках проекта (путь — от текущей
    папки, иначе полный); .venv ещё нет — демо запущено до установки, как в быстром старте README, — системный."""
    if not VENV_EXE.is_file():
        return SYSTEM_PYTHON
    try:
        shown = os.path.relpath(VENV_EXE)
    except ValueError:            # другой диск в Windows
        return str(VENV_EXE)
    return str(VENV_EXE) if shown.startswith("..") else shown


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):   # русский текст в перенаправленный вывод Windows
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(prog="demo.py", description="Демо-страница на выдуманных данных: "
                                     "без сети и без ключей.")
    parser.add_argument("--days", type=_days, default=DAYS, metavar="N",
                        help=f"сколько суток истории выдумать, {DAYS_MIN}..{DAYS_MAX}, по умолчанию {DAYS}")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, metavar="ПАПКА",
                        help="куда положить data/ и out/, по умолчанию demo/ в корне репозитория")
    args = parser.parse_args(argv)
    try:
        data = build(args.out, args.days)
    except DemoError as e:
        print(f"demo.py: {e}", file=sys.stderr)
        return 2
    page = Path(args.out).resolve() / "out"
    print(f"Демо готово: {len(data['order'])} карточек, история за {args.days} суток.")
    print(f"Снимки: {_shown(page.parent / 'data')}; страница: {_shown(page)}")
    print("Откройте страницу:")
    print(f"  {_python()} -m http.server -d {_shown(page)} {PORT} --bind 127.0.0.1")
    print(f"  http://127.0.0.1:{PORT}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
