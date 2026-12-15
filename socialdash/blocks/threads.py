"""Threads: карточка, посты и недельный график одного аккаунта.

Два своих снимка:
- `threads` (collectors/threads_insights.py, раз в сутки): подписчики, просмотры по дням за 182
  сутки, реакции и клики за окна страницы ("w7", "w30", "w90"), username и срок токена;
- `threads-posts` (collectors/threads_posts.py, раз в сутки): свои посты за 13 недель, у постов
  не старше 30 суток — метрики.

Окна «за период» (WINDOWS: 7, 30, 90 дней):
- реакции и клики — суммы окна из последнего снимка, API отдаёт их за 90 суток сразу. Снимок
  прежнего сборщика без "w90" — None и заметка карточки, а не исключение;
- просмотры — сумма ряда по дням, только когда известен каждый день окна. Сборщик берёт ряд за 182
  сутки, так что сумма и изменение к прошлым 90 суткам есть с первого снимка. Пока ряд не доходит
  до начала окна (снимки прежнего сборщика несли 30 суток) или в окне есть дни без данных (упал
  кусок ряда), сумма — None с подсказкой (SHORT_VIEWS, GAP_VIEWS): сумма известных дней выдала бы
  30 суток за 90;
- прирост — только из своих снимков: followers_count API отдаёт без истории. Окно заполняется,
  когда снимкам исполнится столько суток; до того — None с подсказкой, через сколько. Прирост —
  ровно за сутки окна (series.delta): нет снимка на первый день окна или ряд устарел — тоже None,
  подсказку тогда даёт blocks.delta_gap.

Недели графика просмотров — так же: сумма недели только по всем её дням (у текущей — по вчера), иначе
None, а не сумма двух дней под подписью недели.

История постов склеивается из всех снимков threads-posts по id: снимок видит только 13 недель,
а более старые посты остаются в прошлых снимках. Метрика поста берётся из самого свежего снимка,
где она не null: пост старше 30 суток сборщик больше не спрашивает, и остаётся последнее
известное значение. Удалённый пост из истории не пропадает — API о нём больше ничего не скажет.

Просмотры аккаунта — метрика `views` Threads API. Документация Meta называет её «просмотры
профиля», но ряд совпадает с графиком Views встроенной статистики Threads: это просмотры всех
публикаций.

Любая метрика может быть null; пост или снимок с неразборчивой меткой времени пропускается,
а не роняет весь блок.
"""
from collections import Counter
from datetime import date, datetime, timedelta

from .. import series
from ..ctx import Ctx
from ..timeutil import iso_week
from . import (SPARK_DAYS, WINDOWS, captured_at, card_base, days_since_post, delta_gap, is_day, metric,
               no_posts, num, parse_time, plural, post_streak, safe_part, views_part, views_total)

SOURCE = "threads"            # таблица [sources.threads] конфига
KEY = "threads"               # снимки threads_insights.py
POSTS_KEY = "threads-posts"   # снимки threads_posts.py
TITLE = "Threads"
REACTIONS = ("likes", "replies", "reposts", "quotes")
POST_METRICS = ("views",) + REACTIONS
VIEWS = "просмотры"           # метрика аккаунта views — все публикации, не профиль
# недель на графике charts.threads_weekly: покрыть самое длинное окно страницы (90 суток -> 13),
# столько же, сколько у overview.content_weeks
WEEKS = -(-SPARK_DAYS // 7)
TEXT_MAX = 80
SHORT_VIEWS = "ряд по дням пока не доходит до начала окна"
GAP_VIEWS = "нет данных за {}"   # в окне дни без точки ряда: «нет данных за 12.10 и ещё 2 дн.», как у Хабра


def _sum_all(values) -> int | float | None:
    """Сумма, если известны все слагаемые; хоть одно null -> None (не занижаем)."""
    values = [num(v) for v in values]
    return None if None in values else sum(values)


def _own_data(ctx: Ctx) -> dict:
    snap = ctx.latest(KEY)
    return snap["data"] if snap else {}


def followers_daily(ctx: Ctx) -> dict[str, float]:
    """Подписчики на закрытие своих суток: data.followers снимков threads."""
    points = []
    for snap in ctx.snapshots(KEY):
        data = snap.get("data")
        value = num(data.get("followers")) if isinstance(data, dict) else None
        ts = parse_time(snap.get("captured_at"))
        if value is not None and ts:
            points.append((ts, value))
    return series.daily_close(points)


def views_daily(ctx: Ctx) -> dict[str, int | float]:
    """Просмотры публикаций по дням: максимум дня по всем снимкам threads. Последний день снимка
    неполный, следующий снимок даёт тот же день целиком — больше."""
    daily: dict[str, int | float] = {}
    for snap in ctx.snapshots(KEY):
        data = snap.get("data")
        views = data.get("views_daily") if isinstance(data, dict) else None
        if not isinstance(views, dict):
            continue
        for day, value in views.items():
            if is_day(day) and num(value) is not None:
                daily[day] = max(daily.get(day, value), value)
    return dict(sorted(daily.items()))


def _posts(ctx: Ctx) -> list[tuple[datetime, dict]] | None:
    """Посты всех снимков threads-posts, склеенные по id, новые первыми; ни одного снимка
    со списком постов -> None: неизвестно, а не «постов не было».

    Снимки — в порядке файла (раннер дописывает их по времени): поля поста берутся из более
    позднего снимка, метрика — из самого позднего, где она не null."""
    merged: dict[str, dict] = {}
    seen = False
    for snap in ctx.snapshots(POSTS_KEY):
        data = snap.get("data")
        posts = data.get("posts") if isinstance(data, dict) else None
        if not isinstance(posts, list):
            continue
        seen = True
        for post in posts:
            if not isinstance(post, dict) or post.get("id") is None:
                continue
            into = merged.setdefault(str(post["id"]), {})
            for field, value in post.items():
                if field not in POST_METRICS or num(value) is not None:
                    into[field] = value
    if not seen:
        return None
    dated = [(ts, post) for post in merged.values() if (ts := parse_time(post.get("timestamp")))]
    return sorted(dated, key=lambda pair: pair[0], reverse=True)


def post_times(ctx: Ctx) -> list[datetime] | None:
    """Время своих публикаций (выход контента по неделям); снимков постов нет -> None."""
    posts = _posts(ctx)
    return None if posts is None else [ts for ts, _ in posts]


def _weeks(now: datetime, n: int) -> list[str]:
    """n последних ISO-недель своих суток по неделю now включительно, по возрастанию."""
    return [iso_week(now - timedelta(weeks=i)) for i in range(n - 1, -1, -1)]


def _week_views(daily: dict[str, int | float], week: str, today: str) -> int | float | None:
    """Просмотры ISO-недели week («2026-W43») по ряду daily — только когда известен каждый её день до
    вчера включительно: у прошлой недели — все семь, у текущей — с понедельника по вчера, а сегодня (день
    ещё идёт) — если он уже есть в ряду. Хоть одного дня нет -> None: сумма двух дней под подписью недели
    была бы подменой. Ни одного известного дня -> None."""
    year, number = week.split("-W")
    monday = date.fromisocalendar(int(year), int(number), 1).isoformat()
    days = [day for day in series.date_range(series.date_add(monday, 6), 7) if day <= today]
    if any(day not in daily for day in days if day < today):
        return None
    known = [daily[day] for day in days if day in daily]
    return sum(known) if known else None


def weekly(ctx: Ctx) -> list[dict]:
    """charts.threads_weekly: WEEKS (13) последних ISO-недель по возрастанию, строка —
    {"week", "posts", "views"}.

    posts — свои посты недели; снимков постов нет -> None на каждой неделе (неизвестно), а со
    снимками неделя без постов — честный 0. views — сумма просмотров аккаунта за неделю, только когда
    известен каждый её день (_week_views); иначе None. Текущая неделя ещё идёт — её сумма неполная,
    страница помечает её сама."""
    posts = _posts(ctx)
    per_week = Counter(iso_week(ts) for ts, _ in posts) if posts is not None else None
    daily = views_daily(ctx)
    return [{"week": week,
             "posts": per_week[week] if per_week is not None else None,
             "views": _week_views(daily, week, ctx.today)}
            for week in _weeks(ctx.now, WEEKS)]


def _name(value) -> str | None:
    """Имя аккаунта без @ и пробелов; не строка или пусто -> None."""
    if not isinstance(value, str):
        return None
    return value.strip().lstrip("@").strip() or None


def _handle(ctx: Ctx) -> str:
    """«@имя»: username последнего снимка (сначала снимок постов), иначе настройка handle,
    иначе пусто."""
    for key in (POSTS_KEY, KEY):
        snap = ctx.latest(key)
        if snap and (name := _name(snap["data"].get("username"))):
            return "@" + name
    name = _name(ctx.settings(SOURCE).get("handle"))
    return "@" + name if name else ""


def _post_metrics(post: dict) -> list[dict]:
    """Текущие метрики поста: просмотры, взаимодействия (все реакции; хоть одна неизвестна —
    None) и взаимодействия на 1000 просмотров."""
    views = num(post.get("views"))
    interactions = _sum_all(post.get(key) for key in REACTIONS)
    per_1000 = round(interactions / views * 1000, 1) if interactions is not None and views else None
    return [metric("просмотры", views),
            metric("взаимодействия", interactions),
            metric("на 1000 просмотров", per_1000)]


def recent_posts(ctx: Ctx, n: int = 5) -> list[dict] | dict:
    """Последние n своих постов (Post); снимков постов нет -> плитка no_posts(): неизвестно,
    а не «постов нет»."""
    posts = _posts(ctx)
    if posts is None:
        return no_posts()
    out = []
    for ts, post in posts[:n]:
        text, link = post.get("text"), post.get("permalink")
        out.append({"date": ts.isoformat(timespec="seconds"),
                    "text": text[:TEXT_MAX] if isinstance(text, str) else "",
                    "url": link if isinstance(link, str) and link else None,
                    "metrics": _post_metrics(post)})
    return out


def _dm(day: str) -> str:
    """YYYY-MM-DD -> ДД.ММ, как даты под линиями страницы."""
    return f"{day[8:10]}.{day[5:7]}"


def _window_hint(daily: dict[str, int | float], end: str, days: int) -> str | None:
    """Почему суммы просмотров за окно из days суток по end нет: ряд daily не доходит до первого дня
    окна (SHORT_VIEWS) или в окне есть дни без данных (GAP_VIEWS — первый такой день и сколько ещё: упал
    кусок ряда, снимки прежнего сборщика с разрывами). Окно известно целиком -> None."""
    window = series.date_range(end, days)
    if min(daily) > window[0]:
        return SHORT_VIEWS
    missing = [day for day in window if day not in daily]
    if not missing:
        return None
    more = len(missing) - 1
    return GAP_VIEWS.format(_dm(missing[0]) + (f" и ещё {more} дн." if more else ""))


def _views(daily: dict[str, int | float], today: str) -> tuple[dict | None, dict[str, str]]:
    """Режим «просмотры» по ряду daily и подсказки {окно: почему} к окнам, чья сумма снята в None.

    views_part складывает известные дни окна, и по снимкам прежнего сборщика (30 суток по дням)
    «просмотры за 90» вышли бы суммой за 30, а с пропуском внутри ряда — суммой за меньший срок под
    подписью окна. Поэтому сумма остаётся, только когда известен каждый день окна (_window_hint). change
    такого окна views_part и сам не считает: ему нужны все дни обоих окон."""
    views = views_part(VIEWS, daily, today)
    if views is None:
        return None, {}
    hints = {}
    for w in WINDOWS:
        hint = _window_hint(daily, views["end"], int(w))
        if hint:
            views["total"][w] = None
            hints[w] = hint
    return views, hints


def _growth_hint(daily: dict[str, float], today: str, days: int) -> str | None:
    """Почему прироста за окно нет, если ряд подписчиков моложе окна: API отдаёт только текущее
    число (followers_count — без since/until), историю копят снимки, и окно заполнится через
    столько суток.

    Моложе — по последнему дню окон (series.delta_end: сегодня, а пока сегодняшнего снимка нет — вчера),
    как считает сам прирост. Срок — от сегодня: окно заполнит снимок дня min(daily) + days; если это
    сегодня (сегодняшнего снимка ещё нет) — «после сегодняшнего снимка». Ряда нет, он устарел или
    достаточно стар (прироста нет по другой причине) -> None: причину тогда называет blocks.delta_gap."""
    end = series.delta_end(daily, today) if daily else None
    if end is None:
        return None
    first = min(daily)
    if first <= series.date_add(end, -days):
        return None
    left = (date.fromisoformat(first) - date.fromisoformat(today)).days + days
    when = f"через {left} {plural(left, 'день', 'дня', 'дней')}" if left > 0 else "после сегодняшнего снимка"
    return f"история подписчиков копится снимками, API её не отдаёт — прирост будет {when}"


def _old_snapshot_note(own: dict) -> str | None:
    """Заметка карточки, когда в последнем снимке threads нет окна страницы: снимок снят сборщиком
    до появления окна (свежий сборщик пишет все окна, упавшее — суммами из null)."""
    missing = [w for w in WINDOWS if f"w{w}" not in own]
    if not own or not missing:
        return None
    days = plural(int(missing[-1]), "день", "дня", "дней")
    return (f"последний снимок Threads снят прежним сборщиком: реакций и кликов за {', '.join(missing)} "
            f"{days} в нём нет — будут со следующего суточного прогона")


def card(ctx: Ctx, daily: dict[str, float]) -> dict:
    """Card Threads: аудитория, режим «просмотры», «за период» (прирост, просмотры, реакции,
    клики по ссылкам), серия и дни с поста по своим постам, свежесть по обоим снимкам.
    Значение окна, которого нет, — None; где причина известна — подсказка: у прироста — история
    короче окна (_growth_hint), иначе пропуск на границе окна или устаревший ряд (blocks.delta_gap),
    у просмотров — _window_hint."""
    c = card_base(TITLE, _handle(ctx), daily, ctx.today)
    own = _own_data(ctx)
    c["views"], view_hints = safe_part(_views, safe_part(views_daily, ctx) or {}, ctx.today) or (None, {})
    for w in WINDOWS:
        totals = own.get(f"w{w}")
        totals = totals if isinstance(totals, dict) else {}
        growth = c["delta"][w]
        why = (safe_part(_growth_hint, daily, ctx.today, int(w)) or safe_part(delta_gap, daily, ctx.today, int(w))
               if growth is None else None)
        c["period"][w] = [
            metric("прирост", growth, why),
            metric(VIEWS, views_total(c, w), view_hints.get(w)),
            metric("реакции", _sum_all(totals.get(key) for key in REACTIONS)),
            metric("клики по ссылкам", num(totals.get("clicks"))),
        ]
    note = safe_part(_old_snapshot_note, own)
    if note:
        c["notes"].append(note)
    posts = safe_part(_posts, ctx)
    c["days_since_post"] = safe_part(days_since_post, posts, ctx.today)
    c["streak"] = safe_part(post_streak, posts, ctx.today)
    c["captured_at"] = captured_at(ctx, KEY, POSTS_KEY)
    return c
