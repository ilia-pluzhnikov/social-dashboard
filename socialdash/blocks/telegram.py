"""Telegram-канал: снимки `telegram` и `telegram-stats`.

- telegram (раз в час) — data.participants, подписчики сейчас;
- telegram-stats (раз в сутки) — графики Telegram, уже разобранные сборщиком в
  {серия: {UTC-дата: значение}}, views_per_post и посты за POSTS_DAYS сборщика (91 сутки).

Канал — настройка `channel` источника: из неё подпись карточки «@канал» и ссылки на посты
https://t.me/<канал>/<id>. Нет настройки — подпись пустая, посты без ссылок, остальное строится.

График, views_per_post и посты берутся из последнего снимка; если там части нет
(сбой в суточном прогоне), — из более раннего, но не старше 48 ч: сбой одной части
не стирает её со страницы на сутки и не замораживает её надолго.
Строка с неразборчивой меткой времени пропускается, а не роняет весь блок.

История глубже окна API. Сколько дней отдать в графиках, решает Telegram: диапазона в запросе нет.
Поэтому каждая серия свежего графика продолжается в прошлое днями из прежних снимков — только днями
раньше её первого дня: свежие данные прежние не перекрывают и дыр внутри свежего ряда не латают.
Так копятся 180 суток просмотров, нужные для сравнения окна 90 дней с прошлыми 90.

Окна (blocks.WINDOWS). Сумма просмотров и репостов за окно — только когда в ряду есть каждый день окна:
сумма части окна выдавала бы себя за всё окно. Ряд начинается позже первого дня окна — None и заметка, с какого
дня ряд и что дальше он копится снимками; так же — у сравнения с прошлым окном. Ряд старше окна, но в окне дни
без точки (график склеен из снимков с разрывом: машина не собирала дольше, чем отдаёт Telegram) — None и подсказка
«нет данных за ДД.ММ — окно заполнится к ДД.ММ». Прирост подписчиков — ровно за сутки окна (series.delta): ряд
короче окна — та же заметка, нет точки на первый день окна или ряд устарел — подсказка blocks.delta_gap.
"""
import re
from datetime import date, datetime

from .. import series
from ..ctx import Ctx
from . import (SPARK_DAYS, WINDOWS, captured_at, card_base, days_since_post, delta_gap, post_streak, is_day,
               latest_part, metric, no_posts, num, parse_time, plural, posts_in_window, safe_part, views_part,
               views_total, window_sum)

TITLE = "Telegram"
POST_URL = "https://t.me/{}/{}"
USERNAME = re.compile(r"[A-Za-z0-9_]{1,64}")   # публичное имя: только оно безопасно ложится в ссылку
BLANK_POST = "пост без текста"
GROWTH = "Total followers"
JOINED, LEFT = "Joined", "Left"
VIEWS, SHARES = "Views", "Shares"
VIEWS_LABEL = "просмотры"       # режим «просмотры» карточки — Views графика взаимодействий
PULSE = "охват поста"
POSTS = "постов"
BEST = "лучший пост"
TOP_SOURCES = 3
STATS = "telegram-stats"
GAP_HINT = "нет данных за {} — окно заполнится к {}"   # в окне дни без точки графика; текст — как у Хабра


def channel(ctx: Ctx) -> str | None:
    """Публичное имя канала из настройки channel. Принимает и «@имя», и ссылку t.me/имя: так его
    чаще всего и копируют. Нет настройки или в ней не имя (приглашение, id) -> None."""
    raw = ctx.settings("telegram").get("channel")
    if not isinstance(raw, str):
        return None
    name = raw.strip().removeprefix("https://").removeprefix("http://").removeprefix("t.me/")
    name = name.strip("/").removeprefix("@")
    return name if USERNAME.fullmatch(name) else None


def _latest_stats(ctx: Ctx, pick):
    """pick(data) последнего снимка telegram-stats с фолбэком на снимок не старше 48 ч (blocks.latest_part)."""
    return latest_part(ctx, STATS, pick)


def _points(raw) -> dict[str, float]:
    """Серия графика: только числовые точки с ключом-датой."""
    if not isinstance(raw, dict):
        return {}
    return {day: value for day, value in raw.items() if is_day(day) and num(value) is not None}


def _graph(ctx: Ctx, name: str) -> dict[str, dict[str, float]]:
    """График {серия: {UTC-дата: значение}}: свежий (blocks.latest_part), каждая серия продолжена в прошлое
    днями прежних снимков, которые уже выпали из окна API. Свежего графика нет -> {}: давний снимок
    не выдаёт себя за текущий, сколько бы истории в нём ни было."""
    def pick(data):
        graphs = data.get("graphs")
        graph = graphs.get(name) if isinstance(graphs, dict) else None
        return graph if isinstance(graph, dict) and graph else None
    fresh = _latest_stats(ctx, pick)
    if not fresh:
        return {}
    graph = {label: _points(raw) for label, raw in fresh.items()}
    # от новых к старым: день берётся из самого свежего снимка, где он ещё был
    for snap in reversed(ctx.snapshots(STATS)):
        data = snap.get("data")
        older = pick(data) if isinstance(data, dict) else None
        if older is None:
            continue
        for label, points in graph.items():
            if points:
                first = min(points)
                points.update({day: v for day, v in _points(older.get(label)).items() if day < first})
    return graph


def _series(graph: dict, name: str | None) -> dict[str, float]:
    """Серия графика по имени; нет такой -> {}."""
    return _points(graph.get(name)) if name is not None else {}


def followers_daily(ctx: Ctx) -> dict[str, float]:
    """Подписчики по дням: Total followers графика роста (нет такой серии — первая),
    поверх — закрытие своих суток по снимкам participants (свои точки перекрывают график)."""
    growth = _graph(ctx, "growth")
    daily = _series(growth, GROWTH if GROWTH in growth else next(iter(growth), None))
    points = []
    for snap in ctx.snapshots("telegram"):
        data = snap.get("data")
        value = num(data.get("participants")) if isinstance(data, dict) else None
        ts = parse_time(snap.get("captured_at"))
        if value is not None and ts:
            points.append((ts, value))
    daily.update(series.daily_close(points))
    return dict(sorted(daily.items()))


def joined_left(ctx: Ctx) -> list[list]:
    """charts.telegram_joined_left: [[дата, пришли, ушли]] за SPARK_DAYS дней (страница режет по окну);
    ушли — неотрицательное число (знак в графике Telegram не документирован), вниз его рисует страница."""
    graph = _graph(ctx, "followers")
    joined, left = _series(graph, JOINED), _series(graph, LEFT)
    return [[day, joined.get(day), abs(left[day]) if day in left else None]
            for day in series.date_range(ctx.today, SPARK_DAYS)]


def _posts(ctx: Ctx) -> list[tuple[datetime, dict]] | None:
    """Посты свежего снимка с разобранной датой, новые первыми; постов нет ни в одном снимке -> None."""
    rows = _latest_stats(ctx, lambda data: data.get("posts") if isinstance(data.get("posts"), list) else None)
    if rows is None:
        return None
    dated = [(ts, post) for post in rows if isinstance(post, dict) and (ts := parse_time(post.get("date")))]
    return sorted(dated, key=lambda pair: pair[0], reverse=True)


def post_times(ctx: Ctx) -> list[datetime] | None:
    """Время постов свежего снимка (выход контента по неделям); постов нет ни в одном снимке -> None."""
    return None if (posts := _posts(ctx)) is None else [ts for ts, _ in posts]


def _url(post: dict, name: str | None) -> str | None:
    """https://t.me/<канал>/<id>; канал не задан или id не число -> None."""
    pid = post.get("id")
    return POST_URL.format(name, pid) if name and isinstance(pid, int) and not isinstance(pid, bool) else None


def _text(post: dict) -> str:
    text = post.get("text")
    return (text.strip() if isinstance(text, str) else "")[:80] or BLANK_POST


def recent_posts(ctx: Ctx, n: int = 5) -> list[dict] | dict:
    """Последние n постов (Post): просмотры, репосты, реакции; пустой текст -> «пост без текста».
    Постов нет ни в одном снимке -> плитка no_posts(): неизвестно, а не «постов нет»."""
    posts = _posts(ctx)
    if posts is None:
        return no_posts()
    name = channel(ctx)
    return [{"date": ts.isoformat(timespec="seconds"),
             "text": _text(post),
             "url": _url(post, name),
             "metrics": [metric("просмотры", num(post.get("views"))),
                         metric("репосты", num(post.get("forwards"))),
                         metric("реакции", num(post.get("reactions")))]}
            for ts, post in posts[:n]]


def _covers(daily: dict[str, float], end: str, days: int) -> bool:
    """Ряд начинается не позже первого дня окна из days суток по end."""
    return bool(daily) and min(daily) <= series.date_add(end, -(days - 1))


def _missing(daily: dict[str, float], end: str, days: int) -> list[str]:
    """Дни окна из days суток по end, которых нет в ряду daily, по возрастанию."""
    return [day for day in series.date_range(end, days) if day not in daily]


def _window_total(daily: dict[str, float], end: str, days: int) -> int | float | None:
    """Сумма ряда за окно по end — только когда в ряду есть каждый день окна, иначе None: ряд короче окна
    или в нём разрыв, и сумма за меньший срок легла бы под подпись всего окна."""
    return None if _missing(daily, end, days) else window_sum(daily, end, days)


def _gap_hint(daily: dict[str, float], end: str, days: int, today: str) -> str | None:
    """Подсказка к сумме окна из days суток по end, которой нет из-за разрыва в ряду: ряд начался не позже первого
    дня окна, а в окне есть дни без точки — «нет данных за ДД.ММ [и ещё N дн.] — окно заполнится к ДД.ММ».

    Разрыв склеенного ряда остаётся навсегда: дни старше свежего графика Telegram больше не отдаст. Окно станет
    полным, когда его первый день уйдёт за последний пропущенный день u, то есть когда конец окон дойдёт до
    u + days; конец отстаёт от сегодня на столько же суток, что и сейчас, — отсюда дата. Окно полное или ряд
    короче окна -> None: короткий ряд объясняет заметка карточки (_history_notes)."""
    if not _covers(daily, end, days):
        return None
    missing = _missing(daily, end, days)
    if not missing:
        return None
    more = len(missing) - 1
    lag = (date.fromisoformat(today) - date.fromisoformat(end)).days
    ready = series.date_add(missing[-1], days + lag)
    return GAP_HINT.format(_dm(missing[0]) + (f" и ещё {more} дн." if more else ""), _dm(ready))


def _views(daily: dict[str, float], today: str) -> dict | None:
    """Режим «просмотры» (blocks.views_part), но total окна, в котором ряд знает не каждый день, — None:
    views_part складывает известные дни окна."""
    v = views_part(VIEWS_LABEL, daily, today)
    if v is not None:
        for w in WINDOWS:
            if _missing(daily, v["end"], int(w)):
                v["total"][w] = None
    return v


def _post_count(posts, today: str, days: int) -> int | None:
    """Постов за окно. Список снимка уходит на POSTS_DAYS сборщика (91 сутки) назад от времени снимка —
    раньше первого дня любого окна, поэтому счёт за 90 дней полный."""
    return None if posts is None else len(posts_in_window(posts, today, days))


def _best_post(posts, today: str, days: int, name: str | None) -> dict:
    """«Лучший пост» окна: max просмотров среди постов окна, hint — ссылка на пост."""
    found = [post for post in posts_in_window(posts or [], today, days) if num(post.get("views")) is not None]
    if not found:
        return metric(BEST, None)
    best = max(found, key=lambda post: post["views"])
    return metric(BEST, best["views"], _url(best, name))


def _pulse(ctx: Ctx) -> dict:
    """Охват поста: views_per_post.current, hint — previous (неделя к неделе)."""
    vpp = _latest_stats(ctx, lambda data: data.get("views_per_post")
                        if isinstance(data.get("views_per_post"), dict) else None) or {}
    current, previous = num(vpp.get("current")), num(vpp.get("previous"))
    return metric(PULSE, round(current) if current is not None else None,
                  f"неделя назад: {round(previous)}" if previous is not None else None)


def _dm(day: str) -> str:
    """YYYY-MM-DD -> ДД.ММ, как даты под линиями страницы."""
    return f"{day[8:10]}.{day[5:7]}"


def _days_text(windows: list[str]) -> str:
    """["30", "90"] -> «30 и 90 дней»."""
    head = ", ".join(windows[:-1])
    last = windows[-1]
    return f"{head + ' и ' if head else ''}{last} {plural(int(last), 'день', 'дня', 'дней')}"


def _sources_note(ctx: Ctx) -> str | None:
    """«откуда новые: …» — доли серий графика источников, топ-3, %, за самое длинное окно (SPARK_DAYS).
    Заметка одна на все окна, поэтому период назван в ней: «за 90 дней», а если график короче — «с ДД.ММ»."""
    graph = _graph(ctx, "sources")
    window = series.date_range(ctx.today, SPARK_DAYS)
    in_window = set(window)
    totals = {name: sum(v for day, v in _series(graph, name).items() if day in in_window) for name in graph}
    total = sum(totals.values())
    if total <= 0:
        return None
    first = min(day for name in graph for day in _series(graph, name))
    period = f"за {_days_text([str(SPARK_DAYS)])}" if first <= window[0] else f"с {_dm(first)}"
    top = sorted(totals.items(), key=lambda kv: kv[1], reverse=True)[:TOP_SOURCES]
    return f"откуда новые {period}: " + ", ".join(f"{name} {round(v / total * 100)} %" for name, v in top if v > 0)


def _history_notes(daily: dict[str, float], views: dict[str, float], end: str, today: str) -> list[str]:
    """Почему у окна «—»: ряд короче окна. Без заметки «—» за 90 дней читалось бы как сбой.
    - прирост: ряд подписчиков начинается позже первого дня окна прироста. Окно — по его последнему дню
      (series.delta_end: сегодня, а пока сегодняшней точки нет — вчера), как считает сам прирост: иначе до
      сегодняшнего снимка окно, которому не хватает одного дня, осталось бы «—» без объяснения. Ряд устарел
      (ни сегодняшней, ни вчерашней точки) — заметки нет: причину называет подсказка blocks.delta_gap;
    - просмотры и репосты: график взаимодействий начинается позже первого дня окна (по end);
    - сравнение с прошлым окном: нужны два полных окна подряд, а ряд короче — когда он дорастёт, если снимки
      будут сниматься каждые сутки. Считаются дни ряда подряд по end: дни до разрыва (график склеен из снимков
      с пропуском) сравнению не помогут, пока разрыв не уйдёт из двух окон.
    Ряда нет совсем (статистика каналу недоступна) — заметки о нём нет: причина видна в строке здоровья."""
    notes = []
    growth_end = series.delta_end(daily, today)
    short = [w for w in WINDOWS if growth_end and min(daily) > series.date_add(growth_end, -int(w))]
    if short:
        notes.append(f"прирост за {_days_text(short)} — нет: ряд подписчиков начинается {_dm(min(daily))}, "
                     "дальше копится снимками")
    if not views:
        return notes
    first = min(views)
    short = [w for w in WINDOWS if not _covers(views, end, int(w))]
    if short:
        notes.append(f"просмотры и репосты за {_days_text(short)} — нет: график Telegram начинается {_dm(first)}, "
                     "дальше копится снимками")
    have = 0                                   # дней ряда подряд по end включительно
    while series.date_add(end, -have) in views:
        have += 1
    for w in WINDOWS:
        days = int(w)
        if days <= have < 2 * days:
            ready = series.date_add(today, 2 * days - have)
            notes.append(f"сравнение с прошлыми {days} {plural(days, 'днём', 'днями', 'днями')} появится "
                         f"≈ {_dm(ready)}: нужно {2 * days} дней просмотров, накоплено {have}")
    return notes


def card(ctx: Ctx, daily: dict[str, float]) -> dict:
    """Карточка Telegram: аудитория, режим «просмотры» (просмотры канала по дням), «за период» (прирост,
    просмотры канала, репосты, посты, лучший пост — по каждому окну WINDOWS), пульс (охват поста),
    откуда новые, заметки о короткой истории, свежесть. Второстепенные части — через safe_part.
    Значения окна, которого нет не из-за короткой истории (о ней — заметки _history_notes), — с подсказкой:
    у прироста — blocks.delta_gap, у просмотров и репостов — _gap_hint; одинаковая подсказка у репостов
    не повторяется: страница пишет подсказки строками под числами."""
    name = channel(ctx)
    c = card_base(TITLE, f"@{name}" if name else "", daily, ctx.today)
    interactions = safe_part(_graph, ctx, "interactions") or {}
    views, shares = _series(interactions, VIEWS), _series(interactions, SHARES)
    c["views"] = safe_part(_views, views, ctx.today)
    # репосты — из того же графика, что и просмотры: то же окно по последний полный день
    graph_end = c["views"]["end"] if c["views"] else ctx.today
    posts = safe_part(_posts, ctx)
    for w in WINDOWS:
        days = int(w)
        growth, viewed = c["delta"][w], views_total(c, w)
        shared = safe_part(_window_total, shares, graph_end, days)
        view_hint = safe_part(_gap_hint, views, graph_end, days, ctx.today) if viewed is None and c["views"] else None
        share_hint = safe_part(_gap_hint, shares, graph_end, days, ctx.today) if shared is None else None
        c["period"][w] = [
            metric("прирост", growth, safe_part(delta_gap, daily, ctx.today, days) if growth is None else None),
            metric("просмотры канала", viewed, view_hint),
            metric("репосты", shared, share_hint if share_hint != view_hint else None),
            metric(POSTS, safe_part(_post_count, posts, ctx.today, days)),
            safe_part(_best_post, posts, ctx.today, days, name) or metric(BEST, None),
        ]
    c["pulse"] = safe_part(_pulse, ctx) or metric(PULSE, None)
    note = safe_part(_sources_note, ctx)
    if note:
        c["notes"].append(note)
    c["notes"] += safe_part(_history_notes, daily, views, graph_end, ctx.today) or []
    c["days_since_post"] = safe_part(days_since_post, posts, ctx.today)
    c["streak"] = safe_part(post_streak, posts, ctx.today)
    c["captured_at"] = safe_part(captured_at, ctx, "telegram", STATS)
    return c
