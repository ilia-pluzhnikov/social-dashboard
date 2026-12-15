"""Instagram: снимки `instagram` и `instagram-daily` (collectors/instagram.py).

- instagram (раз в час) — data.followers и data.username: истории подписчиков в API нет,
  ряд копится своими снимками с первого дня;
- instagram-daily (раз в сутки) — охват по дням за 90 суток, total_value по окнам WINDOWS,
  follows/unfollows за 30, последние публикации и инсайты первой, активные сторис,
  срок токена.

Части instagram-daily (totals, follows, media, latest_insights, token) берутся из
последнего снимка; если там части нет — из более раннего, но не старше 48 ч
(blocks.latest_part). Охват по дням и сторис — история: копятся из всех снимков.
Охват подписан «органика + реклама»: по описанию Meta, reach аккаунта включает и показы
в рекламе, а отделить органику этот API не даёт.
Режим «просмотры» карточки здесь — охват: просмотров по дням API не отдаёт (только total_value
окна), а охват есть и по дням, и за окно.

Окна длиннее 30 суток (META_MAX_DAYS — предел since..until у Meta):
- просмотры и взаимодействия — сумма сборщика по 30-дневным кускам (счётчики событий складываются);
  снимок, снятый до появления окна 90, его не несёт — там None до следующего суточного снимка;
- охват — уникальные аккаунты: из кусков не складывается, за окно его нет вовсе — None
  и строка «охват» с объяснением в «за период»;
- прирост — только из своего ряда подписчиков (follows Instagram отдаёт лишь за 30 суток).
В любом окне:
- прирост своего ряда — ровно за окно (series.delta); нет его — None и подсказка с причиной: ряд короче
  окна — с какого дня копится история и когда окно наполнится, иначе — на первый день окна снимка нет
  или ряд устарел (blocks.delta_gap);
- сторис — счёт по своим снимкам (сторис живут сутки, задним числом не собрать): окно, начатое раньше,
  чем сторис известны, — None с подсказкой «считаются с … — окно длиннее», а не число за меньший срок;
- охват по дням (линия режима «охват», charts.instagram_reach) — SPARK_DAYS календарных суток:
  сборщик по умолчанию сразу берёт 90 суток, сколько Meta хранит, дальше ряд копится снимками.
Публикаций в снимке не больше MEDIA_LIMIT — столько последних берёт сборщик. Список такой длины обрезан:
в неделе самой старой публикации и раньше выход контента неизвестен (posts_since).
Строка с неразборчивой меткой времени пропускается, а не роняет весь блок.
"""
from collections import Counter
from datetime import date, datetime, timedelta

from .. import series
from ..ctx import Ctx
from ..timeutil import local_date, iso_week
from . import (FALLBACK_MAX_AGE, SPARK_DAYS, WINDOWS, captured_at, card_base, days_since_post, delta_gap,
               earliest_time, post_streak, is_day, latest_part, metric, no_posts, num, parse_time, plural, safe_part,
               views_part, views_total)

TITLE = "Instagram"
SOURCE, PROFILE, DAILY = "instagram", "instagram", "instagram-daily"
REACH_NOTE = "охват (органика + реклама)"
PULSE_WINDOW = min(WINDOWS, key=int)        # пульс — охват самого короткого окна
PULSE = f"охват, {PULSE_WINDOW} {plural(int(PULSE_WINDOW), 'день', 'дня', 'дней')}"
PULSE_HINT = "органика + реклама"
META_MAX_DAYS = 30                          # Meta: since..until у insights аккаунта не длиннее 30 суток
FOLLOWS_DAYS = META_MAX_DAYS                # follows_and_unfollows сборщик берёт ровно за столько суток
FOLLOWS_HINT = "по данным Instagram"
REACH = "охват"                             # подпись режима «просмотры» карточки Instagram
REACH_LONG_HINT = (f"Meta отдаёт его за окно не длиннее {META_MAX_DAYS} дней, "
                   "а уникальные аккаунты из кусков не сложить")
STORIES = "сторис"
STORY_LIFE = timedelta(days=1)              # сторис живёт сутки: первый снимок видит и вчерашние
PAIR_TOLERANCE = timedelta(hours=12)       # снимок прошлого окна — на N суток раньше нынешнего ± 12 ч
# публикаций в снимке не больше: столько последних берёт сборщик (MEDIA_LIMIT в collectors/instagram.py).
# Сборщик самодостаточен и пакетом не импортируется, поэтому порог здесь — копия; тест сверяет их
MEDIA_LIMIT = 50
TOKEN_WARN_DAYS = 21
TEXT_MAX = 80
# метрики инсайтов первого поста -> подпись, в порядке показа
INSIGHT_LABELS = {"reach": "охват", "views": "просмотры", "likes": "лайки", "comments": "комментарии",
                  "shares": "репосты", "saved": "сохранения"}


def _dict_part(ctx: Ctx, name: str) -> dict | None:
    """Часть-словарь instagram-daily с фолбэком не старше 48 ч; нет -> None."""
    return latest_part(ctx, DAILY, lambda data: data.get(name) if isinstance(data.get(name), dict) else None)


def _at(name) -> str:
    """«@имя» из строки с «@» или без; не строка или пусто -> ""."""
    name = name.strip().lstrip("@").strip() if isinstance(name, str) else ""
    return f"@{name}" if name else ""


def _handle(ctx: Ctx) -> str:
    """Хендл карточки: username самого свежего снимка профиля, где он есть, — так он сам
    следует за переименованием аккаунта; иначе настройка handle из [sources.instagram];
    иначе "" — страница строку хендла не рисует."""
    for snap in reversed(ctx.snapshots(PROFILE)):
        data = snap.get("data")
        if isinstance(data, dict) and (name := _at(data.get("username"))):
            return name
    return _at(ctx.settings(SOURCE).get("handle"))


def followers_daily(ctx: Ctx) -> dict[str, float]:
    """Подписчики на закрытие своих суток — data.followers снимков instagram."""
    points = []
    for snap in ctx.snapshots(PROFILE):
        data = snap.get("data")
        value = num(data.get("followers")) if isinstance(data, dict) else None
        ts = parse_time(snap.get("captured_at"))
        if value is not None and ts:
            points.append((ts, value))
    return series.daily_close(points)


def reach_daily(ctx: Ctx) -> dict[str, float]:
    """Охват по дням — reach_daily всех снимков (более поздний перекрывает)."""
    daily = {}
    for snap in ctx.snapshots(DAILY):
        data = snap.get("data")
        reach = data.get("reach_daily") if isinstance(data, dict) else None
        if isinstance(reach, dict):
            daily.update({day: value for day, value in reach.items() if is_day(day) and num(value) is not None})
    return daily


def reach_series(ctx: Ctx) -> list[list]:
    """charts.instagram_reach: [[дата, охват]] — известные дни reach_daily за SPARK_DAYS календарных
    суток по сегодня. Календарных, а не «последних N дат»: после перерыва в сборе график не
    растягивается за самое длинное окно страницы."""
    daily = reach_daily(ctx)
    return [[day, daily[day]] for day in series.date_range(ctx.today, SPARK_DAYS) if day in daily]


def _media(ctx: Ctx) -> list | None:
    """Список media свежего снимка (фолбэк не старше 48 ч — blocks.latest_part); нет ни в одном -> None."""
    return latest_part(ctx, DAILY, lambda data: data.get("media") if isinstance(data.get("media"), list) else None)


def _posts(ctx: Ctx) -> list[tuple[datetime, dict]] | None:
    """Публикации свежего снимка с разобранной датой, новые первыми; media нет ни в одном -> None."""
    rows = _media(ctx)
    if rows is None:
        return None
    dated = [(ts, item) for item in rows if isinstance(item, dict) and (ts := parse_time(item.get("timestamp")))]
    return sorted(dated, key=lambda pair: pair[0], reverse=True)


def post_times(ctx: Ctx) -> list[datetime] | None:
    """Время публикаций свежего снимка (выход контента по неделям); media нет ни в одном -> None.
    Список бывает обрезан — где кончается известное, говорит posts_since."""
    return None if (posts := _posts(ctx)) is None else [ts for ts, _ in posts]


def posts_since(ctx: Ctx) -> str | None:
    """ISO-неделя своих суток самой старой публикации, если список обрезан — в нём MEDIA_LIMIT публикаций:
    раньше неё выход контента неизвестен, а в её неделе публикаций могло быть больше. Список короче — он
    полный: None. media нет ни в одном снимке или ни одной разборчивой даты -> None."""
    rows = _media(ctx)
    if rows is None or len(rows) < MEDIA_LIMIT:
        return None
    posts = _posts(ctx)
    return iso_week(posts[-1][0]) if posts else None


def _counts(item: dict) -> list[dict]:
    return [metric("лайки", num(item.get("like_count"))), metric("комментарии", num(item.get("comments_count")))]


def recent_posts(ctx: Ctx, n: int = 5) -> list[dict] | dict:
    """Последние n публикаций (Post): лайки и комментарии; у первой — инсайты latest_insights
    (охват, просмотры, лайки, комментарии, репосты, сохранения; чего нет — пропущено), если
    они про эту же публикацию. Сбой инсайтов не роняет список: тогда у первой — те же счётчики.
    media нет ни в одном снимке -> плитка no_posts(): неизвестно, а не «постов нет»."""
    media = _posts(ctx)
    if media is None:
        return no_posts()
    insights = safe_part(_dict_part, ctx, "latest_insights") or {}
    posts = []
    for i, (ts, item) in enumerate(media[:n]):
        metrics = _counts(item)
        if i == 0 and insights.get("id") is not None and insights.get("id") == item.get("id"):
            metrics = [metric(label, value) for name, label in INSIGHT_LABELS.items()
                       if (value := num(insights.get(name))) is not None] or metrics
        caption, url = item.get("caption"), item.get("permalink")
        posts.append({"date": ts.isoformat(timespec="seconds"),       # +0000 -> +00:00: Safari не разбирает +0000
                      "text": (caption.strip() if isinstance(caption, str) else "")[:TEXT_MAX],
                      "url": url if isinstance(url, str) and url else None,
                      "metrics": metrics})
    return posts


def _story_lists(ctx: Ctx) -> list[tuple[dict, list]]:
    """(снимок, его список stories) — по снимкам instagram-daily, где stories — список."""
    return [(snap, data["stories"]) for snap in ctx.snapshots(DAILY)
            if isinstance(data := snap.get("data"), dict) and isinstance(data.get("stories"), list)]


def _story_stamps(ctx: Ctx) -> list[datetime] | None:
    """Время публикации каждой сторис, уникальной по id, из всех снимков (первое увиденное);
    ни в одном снимке нет списка stories -> None."""
    lists = _story_lists(ctx)
    if not lists:
        return None
    seen: dict[str, datetime] = {}
    for _, stories in lists:
        for story in stories:
            sid = story.get("id") if isinstance(story, dict) else None
            if sid is None or str(sid) in seen:
                continue
            if ts := parse_time(story.get("timestamp")):
                seen[str(sid)] = ts
    return list(seen.values())


def _first_story_snapshot(ctx: Ctx) -> datetime | None:
    """Время первого снимка со списком stories (разобранная метка); таких нет -> None."""
    stamps = [ts for snap, _ in _story_lists(ctx) if (ts := parse_time(snap.get("captured_at")))]
    return min(stamps) if stamps else None


def stories_since(ctx: Ctx) -> str | None:
    """ISO-неделя своих суток первого снимка со списком stories: раньше неё сторис неизвестны —
    живут сутки, задним числом их не собрать. Таких снимков нет -> None."""
    first = _first_story_snapshot(ctx)
    return iso_week(first) if first else None


def stories_by_week(ctx: Ctx) -> dict[str, int]:
    """{ISO-неделя своих суток: число уникальных сторис} по всем снимкам."""
    return dict(sorted(Counter(iso_week(ts) for ts in _story_stamps(ctx) or []).items()))


def _in_window(stamps: list[datetime] | None, now: datetime, days: int) -> int | None:
    """Сколько меток в скользящем окне (now − days суток, now]; данных нет (None) -> None."""
    if stamps is None:
        return None
    start = now - timedelta(days=days)
    return sum(start < ts <= now for ts in stamps)


def _dm(day: str) -> str:
    """YYYY-MM-DD -> «дд.мм», как даты на странице."""
    return f"{day[8:10]}.{day[5:7]}"


def _days(n: int) -> str:
    """«7 дней», «1 день» — число суток с подписью."""
    return f"{n} {plural(n, 'день', 'дня', 'дней')}"


def _stories_hint(ctx: Ctx, days: int) -> str | None:
    """Окно начинается раньше, чем сторис известны: «считаются с дд.мм — окно длиннее, за N дней будут дд.мм».
    Первый снимок видит сторис за прошедшие сутки (столько они живут), раньше — ничего; окно наполнится, когда
    его начало дойдёт до этой границы. Окно покрыто или снимков со сторис нет -> None."""
    first = _first_story_snapshot(ctx)
    if first is None:
        return None
    since = first - STORY_LIFE
    if since <= ctx.now - timedelta(days=days):
        return None
    ready = since + timedelta(days=days)
    return f"считаются с {_dm(local_date(since))} — окно длиннее, за {_days(days)} будут {_dm(local_date(ready))}"


def _stories(ctx: Ctx, stamps: list[datetime] | None, days: int) -> dict:
    """Строка «сторис» окна days: уникальные сторис скользящего окна (_in_window). Окно начинается раньше, чем
    сторис известны, — None с подсказкой _stories_hint: число за меньший срок под подписью окна было бы подменой."""
    hint = _stories_hint(ctx, days)
    return metric(STORIES, None if hint else _in_window(stamps, ctx.now, days), hint)


def _growth_hint(daily: dict[str, float], today: str, days: int) -> str | None:
    """Почему своего прироста за days суток нет. Прирост — ровно за окно (series.delta): конец — delta_end
    (сегодня, а без сегодняшнего снимка — вчера), начало — на days суток раньше.
    - Ряд подписчиков начат позже начала окна — «история копится с дд.мм, за N дней будет дд.мм»: в тот день
      первая точка ряда станет началом окна.
    - Ряд длиннее окна — причина от blocks.delta_gap: на первый день окна снимка нет или ряд устарел.
    Окну длиннее FOLLOWS_DAYS впереди — почему нет данных Instagram: подписки он отдаёт только за FOLLOWS_DAYS
    суток. Ряда нет вовсе — только это, а у окна не длиннее FOLLOWS_DAYS — None."""
    known = sorted(d for d in daily if is_day(d) and d <= today)
    end = series.delta_end(daily, today)
    if known and end is not None and known[0] > series.date_add(end, -days):
        reason = f"история копится с {_dm(known[0])}, за {_days(days)} будет {_dm(series.date_add(known[0], days))}"
    else:
        reason = delta_gap(daily, today, days)
    if days <= FOLLOWS_DAYS:
        return reason
    head = f"Instagram отдаёт подписки только за {_days(FOLLOWS_DAYS)}"
    return f"{head}; {reason}" if reason else head


def _window_totals(ctx: Ctx, w: str) -> dict:
    """Totals окна w: views, total_interactions, profile_views, accounts_engaged, reach;
    окно падает отдельно, поэтому фолбэк — по окну. Нет -> {}."""
    def pick(data):
        totals = data.get("totals")
        window = totals.get(w) if isinstance(totals, dict) else None
        return window if isinstance(window, dict) else None
    return latest_part(ctx, DAILY, pick) or {}


def _reach_of(data: dict, w: str) -> int | float | None:
    totals = data.get("totals")
    window = totals.get(w) if isinstance(totals, dict) else None
    return num(window.get("reach")) if isinstance(window, dict) else None


def _reach_totals(ctx: Ctx) -> dict[str, tuple]:
    """Охват за окно (уникальные аккаунты окна) и он же за прошлое окно: {w: (сейчас, прошлое)}.

    Сейчас — ровно как у пульса (blocks.latest_part): последняя строка файла любой давности, без
    значения — более ранняя не старше 48 ч; одна подпись «охват, 7 дней» — одно число на карточке.
    Прошлое — снимок, снятый на w суток раньше нынешнего (± 12 ч): его окно кончается там, где
    начинается нынешнее. Такого снимка нет или у нынешнего неразборчивая метка -> прошлое None."""
    snaps = [snap for snap in ctx.snapshots(DAILY) if isinstance(snap.get("data"), dict)]
    rows = [(ts, snap["data"]) for snap in snaps if (ts := parse_time(snap.get("captured_at")))]
    out = {}
    for w in WINDOWS:
        cur = cur_ts = prev = None
        for i, snap in enumerate(reversed(snaps)):
            ts = parse_time(snap.get("captured_at"))
            if i > 0 and (ts is None or ctx.now - ts > FALLBACK_MAX_AGE):
                continue
            if (value := _reach_of(snap["data"], w)) is not None:
                cur, cur_ts = value, ts
                break
        if cur_ts is not None:
            target = cur_ts - timedelta(days=int(w))
            near = [(abs(ts - target), value) for ts, data in rows
                    if abs(ts - target) <= PAIR_TOLERANCE and (value := _reach_of(data, w)) is not None]
            prev = min(near, key=lambda pair: pair[0])[1] if near else None
        out[w] = (cur, prev)
    return out


def _views(ctx: Ctx) -> dict | None:
    """Режим «охват»: окна — уникальный охват (как пульс), дни и спарклайн — охват по дням."""
    return views_part(REACH, reach_daily(ctx), ctx.today, totals=_reach_totals(ctx))


def _follows_growth(ctx: Ctx) -> int | None:
    """follows − unfollows Instagram за 30 суток; нет любого из двух -> None."""
    follows = _dict_part(ctx, "follows") or {}
    came, left = num(follows.get("follows")), num(follows.get("unfollows"))
    return None if came is None or left is None else came - left


def _pulse(ctx: Ctx) -> dict:
    """Охват самого короткого окна (total_value) — органика и реклама вместе."""
    return metric(PULSE, num(_window_totals(ctx, PULSE_WINDOW).get("reach")), PULSE_HINT)


def _token_note(ctx: Ctx) -> str | None:
    """«токен: осталось N дн.», если до срока токена меньше 21 суток (по своим суткам). Срок — ранний из двух
    (blocks.earliest_time, как в здоровье): expires_at — сам токен (у пользовательского около 60 суток, у токена
    страницы Meta отдаёт 0 — «никогда», в снимке null) и data_access_expires_at — доступ к данным. Оба null
    («никогда») -> None. Продления в сборщике нет: заметка — повод выпустить токен заново."""
    token = _dict_part(ctx, "token") or {}
    expires = earliest_time(token.get("expires_at"), token.get("data_access_expires_at"))
    if expires is None:
        return None
    left = (date.fromisoformat(local_date(expires)) - date.fromisoformat(ctx.today)).days
    if left >= TOKEN_WARN_DAYS:
        return None
    return "токен истёк" if left < 0 else f"токен: осталось {left} дн."


def card(ctx: Ctx, daily: dict[str, float]) -> dict:
    """Card Instagram: аудитория, режим «охват», «за период» (прирост, просмотры, взаимодействия,
    сторис; в окне длиннее META_MAX_DAYS — ещё «охват: —» с причиной), пульс (охват самого
    короткого окна), заметки, свежесть.
    Второстепенные части — через safe_part: сбой одной не делает плитку ошибки."""
    c = card_base(TITLE, safe_part(_handle, ctx) or "", daily, ctx.today)
    c["views"] = safe_part(_views, ctx)
    follows = safe_part(_follows_growth, ctx)
    stories = safe_part(_story_stamps, ctx)
    for w in WINDOWS:
        days = int(w)
        totals = safe_part(_window_totals, ctx, w) or {}
        growth, hint = c["delta"][w], None
        if growth is None and days == FOLLOWS_DAYS and follows is not None:   # своего нет — подписки Instagram
            growth, hint = follows, FOLLOWS_HINT
        elif growth is None:                              # ни своего, ни данных Instagram за окно — почему
            hint = safe_part(_growth_hint, daily, ctx.today, days)
        rows = [
            metric("прирост", growth, hint),
            metric("просмотры", num(totals.get("views"))),
            metric("взаимодействия", num(totals.get("total_interactions"))),
            safe_part(_stories, ctx, stories, days) or metric(STORIES, None),
        ]
        # охвата за окно длиннее 30 суток Meta не отдаёт: «—» сверху в режиме «охват» объясняет строка
        # под окном. Число в снимке всё же есть — строки нет, чтобы карточка не спорила сама с собой
        if days > META_MAX_DAYS and views_total(c, w) is None:
            rows.append(metric(REACH, None, REACH_LONG_HINT))
        c["period"][w] = rows
    c["pulse"] = safe_part(_pulse, ctx) or metric(PULSE, None, PULSE_HINT)
    c["notes"].append(REACH_NOTE)
    note = safe_part(_token_note, ctx)
    if note:
        c["notes"].append(note)
    posts = safe_part(_posts, ctx)
    c["days_since_post"] = safe_part(days_since_post, posts, ctx.today)
    c["streak"] = safe_part(post_streak, posts, ctx.today)
    c["captured_at"] = safe_part(captured_at, ctx, PROFILE, DAILY)
    return c
