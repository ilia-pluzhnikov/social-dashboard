"""Хабр: снимок `habr` раз в сутки (план daily) — компактная карточка.

Логин автора — настройка login из [sources.habr]: из него хендл карточки. Ссылки на публикации от
логина не зависят — /ru/articles/<id>/.

- data.followers / karma / karma_votes / rating / rating_pos / counts — профиль на момент снимка;
  истории в API нет, ряды копятся своими снимками с первого прогона;
- data.publications — все публикации автора (id, published_at, title ≤ 80, views, comments, favorites,
  score). Упавший у сборщика список — ключа нет: снимок без него для публикаций и суток не годится,
  но профиль из него берётся. Так же блок переживает снимок любого другого формата — без исключения.

Окна страницы (blocks.WINDOWS). Прошлых дней Хабр не отдаёт, поэтому по окнам честно только то, что
есть в снимках, а окно, начатое раньше своей истории, — None (на странице «—»), не число за меньший срок:
- «публикаций» — по датам выхода из полного списка: верно для любого окна с первого снимка;
- прирост подписчиков и кармы — разница своих суточных точек ровно за N суток (series.delta): окно
  в N суток появится через N суток после первого снимка, до того — и при пропуске снимка на первый день
  окна — None;
- просмотры и комментарии — сумма за окно, только когда известен каждый его день, иначе None; «к прошлым» —
  только когда известны оба окна целиком, то есть через 2N суток истории.
У окна, которого нет, в «за период» — подсказка: ряд моложе окна — «история копится с ДД.ММ — окно
заполнится к ДД.ММ», в окне сутки без данных — «нет данных за ДД.ММ — окно заполнится к ДД.ММ», у прироста
кармы прочие причины — blocks.delta_gap. Одинаковая подсказка у нескольких метрик окна — одна, у первой.
Пока истории меньше самого длинного окна, карточка пишет, с какого дня она копится (_history_note).

Просмотры за сутки. Хабр отдаёт только накопленный readingCount публикации, поэтому просмотры дня D —
прирост между **первым полным снимком даты D и первым полным снимком D+1** (суточный прогон после
[schedule] daily_at — первый за дату, ручной перезапуск днём границу не двигает). Даты — по своим
суткам (utc_offset_hours). Правила:
- публикация есть в обоих — max(0, v₂ − v₁): пересчёт Хабра вниз не даёт минус;
- новой нет в раннем снимке: вышла позже него — её число целиком, вышла раньше (прошла модерацию
  задним числом) — пропуск, войдёт со следующих суток;
- сутки известны, только если между снимками 20–28 ч; иначе дня нет;
- разрыв: соседние полные снимки дат D и D+n (n > 1, между ними n суток ± 4 ч — сбор падал) дают точную
  сумму за D..D+n−1, но не дни: по дням её не делим. Окно (blocks.WINDOWS, по последнему известному дню)
  полное, когда каждый его день известен сам или лежит в разрыве, вошедшем в окно целиком; разрыв, задетый
  окном частично, оставляет свои дни окна неизвестными. На линии дни разрыва — пропуск: ничего не
  достраивается.
Комментарии к публикациям — то же правило по полю comments.

Публикации для 🔥, «дней без поста», последних и выхода по неделям — из последнего полного снимка, если
его нет — из более раннего не старше 48 ч (blocks.latest_part).
"""
import re
from datetime import date, datetime, timedelta

from .. import series
from ..ctx import Ctx
from ..timeutil import local_date
from . import (SPARK_DAYS, WINDOWS, captured_at, card_base, days_since_post, delta_gap, latest_part, metric,
               no_posts, num, parse_time, plural, post_streak, posts_in_window, safe_part, views_part, views_total)

TITLE = "Хабр"
SOURCE = KEY = "habr"                       # таблица конфига и файл снимков называются одинаково
LIST = "publications"
URL = "https://habr.com/ru/articles/{}/"    # бывшие посты и новости — тоже здесь (/ru/posts/<id>/ -> 301)
PUB_ID = re.compile(r"\d{1,12}")          # другое в ссылку страницы не попадает
LOGIN = re.compile(r"[A-Za-z0-9_-]{1,40}")   # как в сборщике: чужое в хендл не попадает
VIEWS, PUBLISHED, COMMENTS, KARMA = "просмотры", "публикаций", "комментарии", "карма"
KARMA_GROWTH = "прирост кармы"              # «за период» — изменение кармы; сама карма — в пульсе
SHORT_HINT = "история копится с {} — окно заполнится к {}"   # окно начинается раньше своей истории
GAP_HINT = "нет данных за {} — окно заполнится к {}"          # в окне сутки без пары снимков
PAIR_MIN, PAIR_MAX = timedelta(hours=20), timedelta(hours=28)   # пара снимков — это сутки
TEXT_MAX = 80


def _snaps(ctx: Ctx) -> list[tuple[datetime, dict]]:
    """(время, data) снимков habr с разобранной меткой, по времени."""
    out = [(ts, snap["data"]) for snap in ctx.snapshots(KEY)
           if isinstance(snap.get("data"), dict) and (ts := parse_time(snap.get("captured_at")))]
    return sorted(out, key=lambda pair: pair[0])


def _daily(ctx: Ctx, field: str) -> dict[str, float]:
    """Значение поля профиля на закрытие своих суток."""
    return series.daily_close([(ts, value) for ts, data in _snaps(ctx) if (value := num(data.get(field))) is not None])


def followers_daily(ctx: Ctx) -> dict[str, float]:
    """Подписчики на закрытие своих суток — data.followers снимков habr."""
    return _daily(ctx, "followers")


def karma_daily(ctx: Ctx) -> dict[str, float]:
    return _daily(ctx, "karma")


def _complete(data: dict) -> list[dict] | None:
    """Публикации полного снимка — список publications; списка нет (упал у сборщика или снимок другого
    формата) -> None: «не знаем», а не «публикаций нет»."""
    rows = data.get(LIST)
    if not isinstance(rows, list):
        return None
    return [row for row in rows if isinstance(row, dict) and isinstance(row.get("id"), str)]


def _opens(ctx: Ctx) -> list[tuple[str, datetime, dict[str, dict]]]:
    """(дата своих суток, время, {id: публикация}) первого полного снимка каждой даты, по датам. Время — lists_at
    (сборщик ставит его перед запросами списков), без него — captured_at: публикация, вышедшая во время
    прогона, попадает в «вышла после снимка», а не в «задним числом»."""
    out: dict[str, tuple[datetime, dict[str, dict]]] = {}
    for ts, data in _snaps(ctx):
        day = local_date(ts)
        if day not in out and (rows := _complete(data)) is not None:
            out[day] = (parse_time(data.get("lists_at")) or ts, {row["id"]: row for row in rows})
    return [(day, *out[day]) for day in sorted(out)]


def _neighbours(ctx: Ctx):
    """(день D, суток n, t1, публикации D, публикации D+n) — соседние полные снимки дат D и D+n,
    разделённые n суток ± 4 ч (при n = 1 — 20–28 ч); иначе пары нет: установка или ручной перезапуск у границы."""
    opens = _opens(ctx)
    for (day, t1, before), (next_day, t2, after) in zip(opens, opens[1:]):
        n = (date.fromisoformat(next_day) - date.fromisoformat(day)).days
        shift = timedelta(days=n - 1)
        if PAIR_MIN + shift <= t2 - t1 <= PAIR_MAX + shift:
            yield day, n, t1, before, after


def _growth(t1: datetime, before: dict[str, dict], after: dict[str, dict], field: str) -> list[tuple[dict, float]] | None:
    """(публикация, прирост поля) между снимками по правилу модуля. Публикации есть, а числа не дала ни
    одна (поле пропало из ответа) -> None: неизвестно, а не 0."""
    out = []
    for pid, row in after.items():
        value = num(row.get(field))
        if value is None:
            continue
        if pid in before:
            if (prev := num(before[pid].get(field))) is not None:
                out.append((row, max(0, value - prev)))
        elif (published := parse_time(row.get("published_at"))) is not None and published > t1:
            out.append((row, value))
    return out if out or not after else None


def _pairs(ctx: Ctx, field: str) -> list[tuple[str, int, float]]:
    """(день D, суток n, прирост поля за D..D+n−1) по соседним полным снимкам дат D и D+n."""
    return [(day, n, sum(inc for _, inc in grown)) for day, n, t1, before, after in _neighbours(ctx)
            if (grown := _growth(t1, before, after, field)) is not None]


def increments(ctx: Ctx, field: str) -> dict[str, float]:
    """Прирост накопленного поля публикаций (views, comments) за свои сутки — см. docstring модуля."""
    return {day: total for day, n, total in _pairs(ctx, field) if n == 1}


def gaps(ctx: Ctx, field: str) -> list[tuple[str, str, float]]:
    """Разрывы сбора: (первый день, последний день, прирост за все их сутки). По дням сумму не делим —
    новая публикация набирает почти всё в первые сутки; в окно разрыв входит, только если лежит в нём целиком."""
    return [(day, series.date_add(day, n - 1), total) for day, n, total in _pairs(ctx, field) if n > 1]


def views_daily(ctx: Ctx) -> dict[str, float]:
    return increments(ctx, "views")


def _last_day(daily: dict[str, float], spans: list[tuple[str, str, float]]) -> str | None:
    """Последний известный день: сутки или конец разрыва; ничего нет -> None."""
    return max([*daily, *(last for _, last, _ in spans)], default=None)


def _window(daily: dict[str, float], spans: list[tuple[str, str, float]], end: str,
            days: int) -> tuple[float | None, list[str]]:
    """(сумма, неизвестные дни) окна в days суток по end. День известен сам или лежит в разрыве, вошедшем
    в окно целиком; разрыв, задетый окном частично, свои дни окна не закрывает: его сумму по дням не делим.
    Сумма — только у полного окна (неизвестных дней нет), иначе None: число за меньший срок под подписью
    окна было бы подменой."""
    window = series.date_range(end, days)
    inside = [(first, last, total) for first, last, total in spans if window[0] <= first and last <= end]
    unknown = [d for d in window if d not in daily and not any(first <= d <= last for first, last, _ in inside)]
    if unknown:
        return None, unknown
    return sum(daily[d] for d in window if d in daily) + sum(total for _, _, total in inside), []


def _window_hint(daily: dict[str, float], spans: list[tuple[str, str, float]], days: int) -> str | None:
    """Подсказка к окну в days суток, которого нет (по последнему известному дню, как у _window); окно полное
    или ничего не известно -> None. Окно станет полным, когда его начало (на странице — сегодня − days, день
    окна кончается вчера) уйдёт за последний неизвестный день u: к u + days + 1, если сбор идёт каждые сутки.
    - начало окна раньше первого известного дня — «история копится с ДД.ММ — окно заполнится к ДД.ММ»;
    - иначе в окне сутки без данных (сбор пропустил сутки или пара снимков не легла в 20–28 ч) —
      «нет данных за ДД.ММ [и ещё N дн.] — окно заполнится к ДД.ММ»."""
    end = _last_day(daily, spans)
    if end is None:
        return None
    _, unknown = _window(daily, spans, end, days)
    if not unknown:
        return None
    full = _dm(series.date_add(unknown[-1], days + 1))
    first = min([*daily, *(start for start, _, _ in spans)])
    if unknown[0] < first:
        return SHORT_HINT.format(_dm(first), full)
    more = len(unknown) - 1
    return GAP_HINT.format(_dm(unknown[0]) + (f" и ещё {more} дн." if more else ""), full)


def _views(ctx: Ctx) -> dict | None:
    """Режим «просмотры»: дни полные (пара суточных снимков), окна — по последнему известному дню и только
    полные (_window), «к прошлым» — только когда оба окна полны. Дни разрыва на линии — None: сумму разрыва
    по дням не делим. Ни одних известных суток и ни одного полного окна (первый день после установки или
    одни разрывы) -> None: переключателя нет."""
    daily, spans = views_daily(ctx), gaps(ctx, "views")
    end = _last_day(daily, spans)
    if end is None:
        return None
    totals = {}
    for w in WINDOWS:
        days = int(w)
        cur, _ = _window(daily, spans, end, days)
        prev, _ = _window(daily, spans, series.date_add(end, -days), days)
        totals[w] = (cur, prev if cur is not None else None)
    return views_part(VIEWS, daily, ctx.today, end, totals)


def _publications(ctx: Ctx) -> list[tuple[datetime, dict]] | None:
    """Публикации последнего полного снимка (фолбэк ≤ 48 ч) с разобранной датой, новые первыми. Полного
    снимка нет -> None: неизвестно, а не «публикаций нет»."""
    rows = latest_part(ctx, KEY, _complete)
    if rows is None:
        return None
    dated = [(ts, row) for row in rows if (ts := parse_time(row.get("published_at")))]
    return sorted(dated, key=lambda pair: pair[0], reverse=True)


def post_times(ctx: Ctx) -> list[datetime] | None:
    """Время публикаций (выход контента по неделям); полного снимка нет -> None."""
    return None if (pubs := _publications(ctx)) is None else [ts for ts, _ in pubs]


def _summed(daily: dict[str, float], spans: list[tuple[str, str, float]], days: int) -> float | None:
    """Сумма полного окна в days суток по последнему известному дню (_window); ничего не известно -> None."""
    end = _last_day(daily, spans)
    return _window(daily, spans, end, days)[0] if end else None


def _karma_growth(daily: dict[str, float], today: str, days: int) -> dict:
    """«Прирост кармы» за days суток — ровно за окно (series.delta). Прироста нет — подсказка: ряд моложе
    окна (первая точка позже delta_end − days) — с какого дня копится история и когда окно заполнится;
    иначе причину называет blocks.delta_gap (на границе окна нет снимка, ряд устарел). Ряда нет — без
    подсказки: это видно по пустой карточке и здоровью."""
    value = series.delta(daily, today, days)
    if value is not None or not daily:
        return metric(KARMA_GROWTH, value)
    end, first = series.delta_end(daily, today), min(daily)
    if end is not None and first > series.date_add(end, -days):
        return metric(KARMA_GROWTH, None, SHORT_HINT.format(_dm(first), _dm(series.date_add(first, days))))
    return metric(KARMA_GROWTH, None, delta_gap(daily, today, days))


def _period(ctx: Ctx, card: dict, w: str) -> list[dict]:
    """«За период»: просмотры (то же число, что сверху), публикаций по дате выхода, комментарии к
    публикациям (сутки и окна — как у просмотров), прирост кармы. У окна, которого нет, — подсказка с причиной
    (_window_hint, _karma_growth); одинаковая — один раз, у первой из метрик: страница пишет подсказки строками под
    числами, и три одинаковые строки были бы шумом."""
    days = int(w)
    pubs = _publications(ctx)
    views, comments = views_daily(ctx), increments(ctx, "comments")
    view_gaps, comment_gaps = gaps(ctx, "views"), gaps(ctx, "comments")
    rows = [metric(VIEWS, views_total(card, w), _window_hint(views, view_gaps, days)),
            metric(PUBLISHED, len(posts_in_window(pubs, ctx.today, days)) if pubs is not None else None),
            metric(COMMENTS, _summed(comments, comment_gaps, days), _window_hint(comments, comment_gaps, days)),
            _karma_growth(karma_daily(ctx), ctx.today, days)]
    seen = set()
    for row in rows:
        if row["hint"] in seen:
            row["hint"] = None
        elif row["hint"]:
            seen.add(row["hint"])
    return rows


def _empty_period() -> list[dict]:
    return [metric(VIEWS, None), metric(PUBLISHED, None), metric(COMMENTS, None), metric(KARMA_GROWTH, None)]


def _profile(ctx: Ctx) -> dict | None:
    """data последнего снимка с кармой (фолбэк ≤ 48 ч): пульс и сноска берут поля одного снимка."""
    return latest_part(ctx, KEY, lambda data: data if num(data.get("karma")) is not None else None)


def _pulse(ctx: Ctx) -> dict:
    """Карма; подсказка — голоса и рейтинг (место — если Хабр его дал)."""
    data = _profile(ctx)
    if data is None:
        return metric(KARMA, None)
    hint = []
    if (votes := num(data.get("karma_votes"))) is not None:
        hint.append(f"{_count(votes)} {plural(votes, 'голос', 'голоса', 'голосов')}")
    if (rating := num(data.get("rating"))) is not None:
        pos = num(data.get("rating_pos"))
        # рейтинг дробный: десятичная запятая, как в числах страницы
        hint.append(f"рейтинг {rating:g}".replace(".", ",") + (f", место {_count(pos)}" if pos is not None else ""))
    return metric(KARMA, data["karma"], " · ".join(hint) or None)


def _count(n: int | float) -> str:
    return f"{n:,.0f}".replace(",", " ")


COUNT_WORDS = (("articles", ("статья", "статьи", "статей")), ("posts", ("пост", "поста", "постов")),
               ("news", ("новость", "новости", "новостей")),
               ("comments", ("комментарий", "комментария", "комментариев")))


def _note(ctx: Ctx) -> str | None:
    """«71 статья · 195 комментариев» из counts профиля; нули не пишутся (постов и новостей у Хабра больше
    нет — «0 постов · 0 новостей» был бы шумом); счётчиков нет -> None."""
    data = _profile(ctx)
    counts = data.get("counts") if data else None
    if not isinstance(counts, dict):
        return None
    parts = [f"{_count(n)} {plural(n, *words)}" for key, words in COUNT_WORDS if (n := num(counts.get(key)))]
    return " · ".join(parts) or None


def _dm(day: str) -> str:
    """YYYY-MM-DD -> ДД.ММ, как даты под линиями страницы."""
    return f"{day[8:10]}.{day[5:7]}"


def _history_note(ctx: Ctx) -> str | None:
    """Пока своих снимков меньше SPARK_DAYS суток (самое длинное окно) — с какого дня копится история и когда
    окно заполнится. Без неё «—» у прироста и просмотров за 90 дней читалось бы как сбой. Окно кончается
    там же, где у прироста (series.delta_end): сегодня, а пока сегодняшнего снимка нет — вчера; иначе в день
    заполнения без утреннего снимка «—» осталось бы без объяснения. Снимков нет — None: это видно и без
    заметки (строка здоровья «нет снимка»)."""
    snaps = _snaps(ctx)
    if not snaps:
        return None
    dates = {local_date(ts): 1 for ts, _ in snaps}
    first = min(dates)
    full = series.date_add(first, SPARK_DAYS)   # с этого дня окно из SPARK_DAYS суток целиком в истории
    if (series.delta_end(dates, ctx.today) or ctx.today) >= full:
        return None
    return f"Хабр не отдаёт прошлые дни — история копится с {_dm(first)}, окно {SPARK_DAYS} дней заполнится к {_dm(full)}"


def _url(pub: dict) -> str | None:
    pid = pub.get("id")
    return URL.format(pid) if isinstance(pid, str) and PUB_ID.fullmatch(pid) else None


def _text(pub: dict) -> str:
    title = pub.get("title")
    return (title.strip() if isinstance(title, str) else "")[:TEXT_MAX]


def recent_posts(ctx: Ctx, n: int = 3) -> list[dict] | dict:
    """Последние n публикаций (Post): заголовок или превью ≤ 80, ссылка, просмотры, комментарии. Полного
    снимка нет -> плитка no_posts()."""
    pubs = _publications(ctx)
    if pubs is None:
        return no_posts()
    return [{"date": ts.isoformat(timespec="seconds"),
             "text": _text(pub),
             "url": _url(pub),
             "metrics": [metric(VIEWS, num(pub.get("views"))), metric(COMMENTS, num(pub.get("comments")))]}
            for ts, pub in pubs[:n]]


def handle(ctx: Ctx) -> str | None:
    """«@логин» из настройки login; нет её или она не похожа на логин Хабра -> None: карточка без хендла."""
    login = ctx.settings(SOURCE).get("login")
    login = login.strip().removeprefix("@") if isinstance(login, str) else ""
    return f"@{login}" if LOGIN.fullmatch(login) else None


def card(ctx: Ctx, daily: dict[str, float]) -> dict:
    """Card Хабра: подписчики, режим «просмотры» (сутки по паре снимков), «за период» (просмотры,
    публикаций, комментарии, прирост кармы), пульс — карма, сноски — счётчики профиля и (пока история короче
    самого длинного окна) с какого дня она копится, 🔥 и дни без поста по всем публикациям, свежесть.
    Второстепенные части — через safe_part."""
    c = card_base(TITLE, handle(ctx), daily, ctx.today)
    c["views"] = safe_part(_views, ctx)
    for w in WINDOWS:
        c["period"][w] = safe_part(_period, ctx, c, w) or _empty_period()
    c["pulse"] = safe_part(_pulse, ctx) or metric(KARMA, None)
    for part in (_note, _history_note):
        note = safe_part(part, ctx)
        if note:
            c["notes"].append(note)
    pubs = safe_part(_publications, ctx)
    c["days_since_post"] = safe_part(days_since_post, pubs, ctx.today)
    c["streak"] = safe_part(post_streak, pubs, ctx.today)
    c["captured_at"] = safe_part(captured_at, ctx, KEY)
    return c
