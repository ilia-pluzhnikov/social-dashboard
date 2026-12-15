"""LinkedIn: свои снимки `linkedin` (профиль, раз в сутки) и `linkedin-posts` (посты) — скрейп Apify.

- linkedin — data.followers и data.connections на момент снимка: истории нет, ряд копится
  своими снимками;
- linkedin-posts — последние свои посты (date, text ≤ 80, reactions, comments): обычно 10,
  разовая затравка — больше; собирается раз в сутки (socialdash/jobs.py).

Настройки — таблица [sources.linkedin] конфига: profile_url (адрес своего профиля) и
необязательная handle — подпись под названием карточки; без неё подпись — in/<slug> из адреса.

Аудитория — подписчики. Если их нет ни в одном снимке (скрейп не отдаёт), весь ряд аудитории
карточки — число, дельты, сегодня/вчера, спарклайн — строится по контактам, с пометкой; в
«аудиторию всего» контакты не идут: followers_daily без подписчиков пуст.
Снимок отдаёт лишь последние посты (10 — это неделя-другая), поэтому посты копятся по всем
снимкам linkedin-posts: один пост на метку времени, поздний снимок перекрывает текст и счётчики
(но не известное — неизвестным). Пропуск снимков дольше их охвата — дыра в истории: у счёта
постов окна, куда она заходит, подсказка «не меньше».
Копилка открыта, только пока есть свежий список: последний снимок любой давности, а если в нём
списка нет — более ранний, но не старше 48 ч (blocks.latest_part); иначе посты неизвестны.
Строка с неразборчивой меткой времени пропускается, а не роняет блок; ни одного датированного
поста — счётчики неизвестны (None).
Скрейп может сломаться в любой момент — пометка всегда.

Окна «за период» — blocks.WINDOWS. Истории в API нет, поэтому окно, которое начинается раньше
накопленной истории, числа не получает: прирост — None, пока ряд аудитории не дотянется до начала
окна (series.delta), посты, реакции и комментарии — None, пока до него не дотянется самый ранний
снимок постов. У такого окна подсказка «история копится с ДД.ММ — окно длиннее»: счёт за меньший
срок под подписью «90 дней» был бы подменой. Прирост — ровно за w суток: нет снимка на первый день
окна или ряд устарел — тоже None, с подсказкой «нет снимка за ДД.ММ» или «последний снимок — ДД.ММ»
(blocks.delta_gap). Дыра внутри уже накопленной истории постов — другое дело: посты по обе её
стороны известны, и счёт остаётся нижней границей с подсказкой «не меньше».
Окно 90 наполняется само: через 90 суток суточных снимков профиля — прирост, а посты — как только
снимок (или затравка `--max-posts`, см. collectors/linkedin.py) накроет 90 суток.
"""
from collections import Counter
from datetime import datetime, timezone
from typing import NamedTuple
from urllib.parse import unquote, urlsplit

from .. import series
from ..ctx import Ctx
from ..timeutil import iso_week, local_date, tz
from . import (WINDOWS, captured_at, card_base, days_since_post, delta_gap, is_day, post_streak, latest_part, metric,
               no_posts, num, parse_time, posts_in_window, safe_part)

SOURCE, TITLE = "linkedin", "LinkedIn"
PROFILE, POSTS_KEY = "linkedin", "linkedin-posts"
FOLLOWERS, CONNECTIONS = "followers", "connections"
SCRAPE_NOTE = "скрейп Apify — может сломаться"
CONTACTS_NOTE = "подписчиков скрейп не отдаёт — показаны контакты"
GROWTH, POSTS, REACTIONS, COMMENTS = "прирост", "постов", "реакции", "комментарии"
PULSE = "реакции, 7 дней"
BLANK_POST = "пост без текста"
TEXT_MAX = 80
POSTS_MAX = 10                  # = MAX_POSTS сборщика: max_posts снимка, где поля нет
POSTS_HINT = "не меньше: история постов неполная"
SHORT_HINT = "история копится с {} — окно длиннее"      # окно начинается раньше накопленной истории
ALL_HISTORY = datetime.min.replace(tzinfo=timezone.utc)   # начало отрезка необрезанного снимка: он видит всё


class History(NamedTuple):
    """Копилка постов и её покрытие (_history)."""
    posts: list[tuple[datetime, dict]]   # посты всех снимков, по одному на метку, новые первыми
    since: datetime | None               # с какого момента покрытие сплошное до самого свежего снимка
    first: datetime | None               # самый ранний момент, который видел хоть один снимок


def _slug(profile_url) -> str | None:
    """Публичный идентификатор из адреса профиля (…/in/<slug>/; схема и хост не обязательны),
    %-коды раскрыты; не строка или сегмента in нет -> None."""
    if not isinstance(profile_url, str):
        return None
    parts = [part for part in (unquote(p).strip() for p in urlsplit(profile_url.strip()).path.split("/")) if part]
    at = parts.index("in") + 1 if "in" in parts else len(parts)
    return parts[at] if at < len(parts) else None


def handle(ctx: Ctx) -> str:
    """Подпись карточки: настройка handle, иначе in/<slug> из profile_url, иначе пусто (страница её не рисует)."""
    settings = ctx.settings(SOURCE)
    own = settings.get("handle")
    if isinstance(own, str) and own.strip():
        return own.strip()
    slug = _slug(settings.get("profile_url"))
    return f"in/{slug}" if slug else ""


def _daily(ctx: Ctx, field: str) -> dict[str, float]:
    """Счётчик профиля (followers | connections) на закрытие своих суток — снимки linkedin."""
    points = []
    for snap in ctx.snapshots(PROFILE):
        data = snap.get("data")
        value = num(data.get(field)) if isinstance(data, dict) else None
        ts = parse_time(snap.get("captured_at"))
        if value is not None and ts:
            points.append((ts, value))
    return series.daily_close(points)


def followers_daily(ctx: Ctx) -> dict[str, float]:
    """Подписчики по дням; скрейп не отдал их ни разу -> {}."""
    return _daily(ctx, FOLLOWERS)


def _post_list(data: dict) -> list | None:
    return data.get("posts") if isinstance(data.get("posts"), list) else None


def _merge(old: dict | None, new: dict) -> dict:
    """Поля позднего снимка перекрывают ранние, но известное значение неизвестным (None) — нет."""
    return {**(old or {}), **{key: value for key, value in new.items() if value is not None}}


def _continuous_since(spans: list[tuple[datetime, datetime]]) -> datetime | None:
    """С какого момента покрытие (отрезки снимков) сплошное вплоть до самого свежего снимка;
    отрезков нет -> None. Сшивка назад от позднего конца: отрезок, не дотянувшийся до уже
    сшитого начала, — дыра, раньше неё сплошного покрытия нет."""
    since = None
    for start, end in sorted(spans, key=lambda span: span[1], reverse=True):
        if since is not None and end < since:
            break
        since = start if since is None else min(since, start)
    return since


def _history(ctx: Ctx) -> History | None:
    """History: копилка постов, начало сплошной истории и самое раннее покрытие; свежего списка
    нет (blocks.latest_part) -> None.

    Копилка — посты всех снимков с разобранной датой, по одному на метку (_merge), новые
    первыми. В свежем списке посты есть, но ни один не датирован -> None: счётчики неизвестны,
    а не 0, и датированные посты прошлых снимков этого не отменяют. Пустые списки — «постов
    нет», накопленное ими не стирается.

    Покрытие. Снимок видит все посты от своего самого старого до момента съёмки; необрезанный
    (data.truncated false; поля нет — постов меньше его max_posts) отдал всё, что было, и видит
    всю историю. Обрезанный без датированных постов видит лишь момент съёмки, пустой — ничего:
    у профиля с постами пустой ответ — скорее сбой скрейпа. Отрезки сшиваются (_continuous_since): пропуск
    снимков дольше их охвата (скрейп лежал, кончились кредиты Apify) — дыра, и история сплошная
    лишь после неё; отрезков нет — None. Самый свежий снимок пустой, а раньше посты были —
    не покрыт уже правый край: история сплошная лишь с этого снимка, подсказка у всех окон.
    first — начало самого раннего отрезка: раньше него постов не видел ни один снимок, и окно,
    которое начинается раньше, счёта не получает (_period); отрезков нет — None."""
    fresh = latest_part(ctx, POSTS_KEY, _post_list)
    if fresh is None:
        return None
    rows = [post for post in fresh if isinstance(post, dict)]
    if rows and not any(parse_time(post.get("date")) for post in rows):
        return None
    by_time, spans, last_at = {}, [], None
    for snap in ctx.snapshots(POSTS_KEY):            # по порядку файла: поздний снимок — последним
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
    """Копилка постов _history без границ покрытия."""
    history = _history(ctx)
    return None if history is None else history.posts


def post_times(ctx: Ctx) -> list[datetime] | None:
    """Время публикаций копилки, новые первыми; копилки нет -> None (неизвестно, а не «не постил»).
    Голые метки не знают, где кончается сплошная история, поэтому «выход контента» берёт
    у LinkedIn posts_by_week."""
    posts = _posts(ctx)
    return None if posts is None else [ts for ts, _ in posts]


def posts_by_week(ctx: Ctx, weeks: list[str]) -> list[int | None]:
    """Посты копилки по ISO-неделям своих суток (выход контента). Неделя, в которой или раньше которой началась
    сплошная история (_history: since), — None: постов в ней могло быть больше, а «не знаем» ≠ 0.
    Копилки нет или покрытие неизвестно (since None) — None на каждую неделю."""
    history = _history(ctx)
    if history is None or history.since is None:
        return [None] * len(weeks)
    first = None if history.since == ALL_HISTORY else iso_week(history.since)   # ALL_HISTORY — снимок отдал все посты
    counts = Counter(iso_week(ts) for ts, _ in history.posts)
    return [counts[week] if first is None or week > first else None for week in weeks]


def _sum(window: list[dict] | None, field: str) -> int | float | None:
    """Сумма счётчика по постам окна: постов в окне нет -> 0; у постов окна счётчик неизвестен -> None."""
    if window is None:
        return None
    known = [value for post in window if (value := num(post.get(field))) is not None]
    return None if window and not known else sum(known)


def _ddmm(day: str) -> str:
    """"2026-10-18" -> "18.10" — как подписи дней на странице."""
    return f"{day[8:10]}.{day[5:7]}"


def _growth(daily: dict[str, float], delta, today: str, w: str) -> dict:
    """Метрика «прирост» окна w: дельта карточки (series.delta — ровно w суток по последний день окон).
    Дельта неизвестна — подсказка с причиной:
    - ряд аудитории начинается позже первого дня окна — история ещё копится: подсказка с её началом.
      Первый день считается от последнего дня окон (series.delta_end): пока сегодняшнего снимка нет,
      окна кончаются вчера, и сравнение с today − w оставило бы «—» без объяснения;
    - иначе — blocks.delta_gap: ряд устарел («последний снимок — ДД.ММ») или на первый день окна
      снимка нет («нет снимка за ДД.ММ»).
    Ряда нет вовсе (снимков профиля нет, проверка упала) — без подсказки: объяснять нечем."""
    if delta is not None:
        return metric(GROWTH, delta)
    days = [day for day in daily if is_day(day)]
    end = series.delta_end(daily, today)
    if days and end is not None and min(days) > series.date_add(end, -int(w)):
        return metric(GROWTH, None, SHORT_HINT.format(_ddmm(min(days))))
    return metric(GROWTH, None, delta_gap(daily, today, int(w)))


def _period(history: History | None, growth: dict, today: str, w: str) -> list[dict]:
    """«За период» w суток: прирост аудитории (готовая метрика _growth), посты с датой своих суток
    в окне, их реакции и комментарии.
    - Окно начинается раньше самого раннего покрытия (History.first): посты до него не видел ни
      один снимок, и сумма была бы числом за меньший срок — посты, реакции и комментарии None,
      у счёта подсказка с началом истории.
    - Окно начинается раньше сплошной истории (дыра между снимками или непокрытый правый край) —
      постов могло быть больше: счёт — нижняя граница, подсказка у счёта.
    Покрытия нет вовсе (одни пустые снимки) — постов нет, без подсказки."""
    posts, since, first = history if history is not None else (None, None, None)
    start = datetime.fromisoformat(series.date_range(today, int(w))[0]).replace(tzinfo=tz())
    if posts is not None and first is not None and first > start:
        return [growth, metric(POSTS, None, SHORT_HINT.format(_ddmm(local_date(first)))),
                metric(REACTIONS, None), metric(COMMENTS, None)]
    window = None if posts is None else posts_in_window(posts, today, int(w))
    short = window is not None and since is not None and since > start
    return [growth,
            metric(POSTS, None if window is None else len(window), POSTS_HINT if short else None),
            metric(REACTIONS, _sum(window, "reactions")),
            metric(COMMENTS, _sum(window, "comments"))]


def _empty_period(growth: dict) -> list[dict]:
    return [growth, metric(POSTS, None), metric(REACTIONS, None), metric(COMMENTS, None)]


def _pulse(posts: list[tuple[datetime, dict]] | None, today: str) -> dict:
    """Реакции на посты с датой в последних 7 сутках."""
    return metric(PULSE, _sum(None if posts is None else posts_in_window(posts, today, 7), "reactions"))


def _text(post: dict) -> str:
    text = post.get("text")
    return (text.strip() if isinstance(text, str) else "")[:TEXT_MAX] or BLANK_POST


def recent_posts(ctx: Ctx, n: int = 5) -> list[dict] | dict:
    """Последние n постов (Post): свой текст ≤ 80, реакции, комментарии. Ссылки нет: в снимке её
    не хранят. Постов нет ни в одном снимке (или ни один не датирован) -> плитка no_posts():
    неизвестно, а не «постов нет»."""
    posts = _posts(ctx)
    if posts is None:
        return no_posts()
    return [{"date": ts.isoformat(timespec="seconds"),       # Z -> +00:00: Safari не разбирает иное
             "text": _text(post),
             "url": None,
             "metrics": [metric(REACTIONS, num(post.get("reactions"))),
                         metric(COMMENTS, num(post.get("comments")))]}
            for ts, post in posts[:n]]


def card(ctx: Ctx, daily: dict[str, float]) -> dict:
    """Card LinkedIn: аудитория (подписчики, иначе контакты с пометкой), «за период» (прирост,
    постов, реакции, комментарии), пульс (реакции за 7 дней), дни с поста, свежесть, пометка о
    скрейпе. Второстепенные части — через safe_part: сбой одной не делает плитку ошибки.
    «За период» — на каждое окно WINDOWS; окно длиннее накопленной истории — None с подсказкой
    (_growth, _period), а не число за меньший срок; прирост, неизвестный по другой причине, — тоже
    с подсказкой (_growth).

    Пустой daily ещё не значит «подписчиков нет»: render передаёт {} и при сбое своего
    followers_daily. Поэтому карточка проверяет снимки сама; контакты — только если подписчиков
    нет ни в одном снимке, а упавшая проверка (None) — «неизвестно», без контактов и пометки."""
    followers = daily or safe_part(followers_daily, ctx)
    no_followers = isinstance(followers, dict) and not followers
    contacts = (safe_part(_daily, ctx, CONNECTIONS) or {}) if no_followers else {}
    audience = followers or contacts
    c = card_base(TITLE, safe_part(handle, ctx) or "", audience, ctx.today)
    if contacts:
        c["notes"].append(CONTACTS_NOTE)
    history = safe_part(_history, ctx)
    posts = None if history is None else history.posts
    for w in WINDOWS:
        growth = safe_part(_growth, audience, c["delta"][w], ctx.today, w) or metric(GROWTH, c["delta"][w])
        c["period"][w] = safe_part(_period, history, growth, ctx.today, w) or _empty_period(growth)
    c["pulse"] = safe_part(_pulse, posts, ctx.today) or metric(PULSE, None)
    c["notes"].append(SCRAPE_NOTE)
    c["days_since_post"] = safe_part(days_since_post, posts, ctx.today)
    c["streak"] = safe_part(post_streak, posts, ctx.today)
    c["captured_at"] = safe_part(captured_at, ctx, PROFILE, POSTS_KEY)
    return c
