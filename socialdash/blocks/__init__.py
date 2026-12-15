"""Общее для блоков: fail-open обёртки, разбор значений снимков и общая часть карточки площадки."""
import sys
import traceback
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any

from .. import series
from ..ctx import Ctx
from ..timeutil import local_date, parse_ts

WINDOWS = ("7", "30", "90")              # окна страницы в сутках: единственное место, где они перечислены
SPARK_DAYS = max(int(w) for w in WINDOWS)   # длина дневных рядов для линий: страница режет ряд по выбранному окну
FALLBACK_MAX_AGE = timedelta(hours=48)   # давность снимка, из которого ещё можно взять часть
NO_POSTS_SNAPSHOT = "нет снимка с постами"


def num(value) -> int | float | None:
    """Число как есть; bool, строка, null и прочее -> None."""
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def is_day(value) -> bool:
    """Ключ дневного ряда: строка YYYY-MM-DD."""
    try:
        return len(value) == 10 and bool(date.fromisoformat(value))
    except (TypeError, ValueError):
        return False


def parse_time(value) -> datetime | None:
    """Метка времени из снимка -> aware UTC; не строка или не разобрать -> None.

    parse_ts бросает ValueError, OverflowError (год за 9999 после сдвига в UTC) и OSError:
    строка с такой меткой пропускается, а не роняет блок.
    """
    if not isinstance(value, str):
        return None
    try:
        return parse_ts(value)
    except (ValueError, OverflowError, OSError):
        return None


def earliest_time(*values) -> datetime | None:
    """Самая ранняя из разборчивых меток values (parse_time); ни одной -> None.

    Срок токена Meta — два поля: expires_at (сам токен; null — бессрочный, как у токена страницы) и
    data_access_expires_at (доступ к данным). Токен перестаёт работать по первому из них: у пользовательского
    токена expires_at — около 60 суток, а доступ к данным — около 90."""
    times = [ts for ts in map(parse_time, values) if ts is not None]
    return min(times) if times else None


def no_posts() -> dict:
    """Плитка recent_posts, когда снимка с постами нет: страница пишет «нет данных: …».
    Пустой список [] оставлен живому снимку без постов — «постов нет» там правда."""
    return {"error": NO_POSTS_SNAPSHOT}


def metric(label: str, value, hint: str | None = None) -> dict:
    """Metric карточки и поста: {"label", "value", "hint"}."""
    return {"label": label, "value": value, "hint": hint}


def plural(n: int, one: str, few: str, many: str) -> str:
    """Русское склонение при числе — как plural() в web/app.js: 1 голос, 2 голоса, 5 голосов, 11 голосов."""
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    return few if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else many


def window_sum(daily: dict[str, float], today: str, days: int) -> int | float | None:
    """Сумма дневного ряда за days суток по today включительно; ни одной точки -> None."""
    values = [daily[d] for d in series.date_range(today, days) if d in daily]
    return sum(values) if values else None


def latest_part(ctx: Ctx, key: str, pick: Callable[[dict], Any]) -> Any:
    """pick(data) последнего снимка key; там None — из более раннего снимка, но не старше
    FALLBACK_MAX_AGE от ctx.now.

    Мост через один упавший суточный прогон: без предела часть, падающая каждые сутки,
    неделями висела бы замороженной при зелёном health. Сам последний снимок берётся
    любой давности: его устаревание и так видно в health (порог 26 ч).
    """
    snaps = [snap for snap in ctx.snapshots(key) if isinstance(snap.get("data"), dict)]
    for i, snap in enumerate(reversed(snaps)):
        if i > 0:
            ts = parse_time(snap.get("captured_at"))
            if ts is None or ctx.now - ts > FALLBACK_MAX_AGE:
                continue
        value = pick(snap["data"])
        if value is not None:
            return value
    return None


def days_since_post(posts: list[tuple[datetime, dict]] | None, today: str) -> int | None:
    """Календарных своих суток с первого (самого нового) поста списка; постов нет -> None."""
    if not posts:
        return None
    return (date.fromisoformat(today) - date.fromisoformat(local_date(posts[0][0]))).days


def post_streak(posts: list[tuple[datetime, dict]] | None, today: str) -> int | None:
    """🔥 серия: сколько своих суток подряд выходил хотя бы один пост, считая от сегодня. Сегодня поста ещё
    нет — от вчера: день не кончился, серия не прервана. Последний пост раньше вчера -> 0; постов нет -> None
    (как у days_since_post). Серия не длиннее списка постов: у Telegram он за 90 суток, у Instagram — 50 медиа."""
    if not posts:
        return None
    days = {local_date(ts) for ts, _ in posts}
    day = today if today in days else series.date_add(today, -1)
    n = 0
    while day in days:
        n += 1
        day = series.date_add(day, -1)
    return n


def posts_in_window(posts: list[tuple[datetime, dict]], today: str, days: int) -> list[dict]:
    """Посты списка (время, пост), чья дата своих суток — в days сутках по today включительно."""
    window = set(series.date_range(today, days))
    return [post for ts, post in posts if local_date(ts) in window]


def captured_at(ctx: Ctx, *keys: str) -> str | None:
    """Самый свежий captured_at среди последних снимков keys (ISO UTC); нет ни одного -> None."""
    stamps = [ts for key in keys
              if (snap := ctx.latest(key)) and (ts := parse_time(snap.get("captured_at")))]
    return max(stamps).isoformat(timespec="seconds") if stamps else None


def safe(fn: Callable[..., Any], *args: Any) -> Any:
    """Результат fn(*args); исключение -> плитка {"error": ...}, трейсбек в stderr."""
    try:
        return fn(*args)
    except Exception as e:
        traceback.print_exc(file=sys.stderr)
        return {"error": f"{type(e).__name__}: {e}"[:200]}


def safe_part(fn: Callable[..., Any], *args: Any) -> Any:
    """Второстепенная часть карточки: исключение -> None, трейсбек в stderr.

    Сбой пульса, заметки или «дней с поста» не превращает всю карточку в плитку ошибки.
    """
    try:
        return fn(*args)
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return None


def _dm(day: str) -> str:
    """YYYY-MM-DD -> ДД.ММ, как даты под линиями страницы."""
    return f"{day[8:10]}.{day[5:7]}"


def delta_gap(daily: dict[str, float], today: str, days: int) -> str | None:
    """Подсказка к приросту за days суток, которого нет не из-за короткой истории (series.delta):
    - ряд устарел — ни сегодняшней, ни вчерашней точки: «последний снимок — ДД.ММ»;
    - на первый день окна точки нет, хотя ряд начался раньше (машина в тот день не собирала):
      «нет снимка за ДД.ММ».
    Прирост известен, ряда нет или он моложе окна -> None: короткую историю блок объясняет своей
    подсказкой («история копится с ДД.ММ»)."""
    known = sorted(d for d in daily if is_day(d) and d <= today)
    if not known:
        return None
    end = series.delta_end(daily, today)
    if end is None:
        return f"последний снимок — {_dm(known[-1])}"
    start = series.date_add(end, -days)
    if start in daily or known[0] > start:
        return None
    return f"нет снимка за {_dm(start)}"


def _diff(daily: dict[str, float], day: str, prev: str) -> float | None:
    if day not in daily or prev not in daily:
        return None
    return daily[day] - daily[prev]


def card_base(title: str, handle: str, daily: dict[str, float], today: str) -> dict:
    """Card без площадочных полей: аудитория, дельты по окнам WINDOWS, сегодня/вчера, ряд на SPARK_DAYS дней.
    Дельта окна — ровно за его сутки (series.delta): пропуск на границе окна или устаревший ряд дают None,
    причину для подсказки отдаёт delta_gap.
    today и yesterday здесь — прирост за сегодняшние и вчерашние свои сутки: close(сегодня) − close(вчера) и
    close(вчера) − close(позавчера). Так честно только у ряда, который снимается каждый час. render.py после
    сборки карточки зовёт set_cadence: она ставит cadence (план задания ряда) и step_end, а у суточного ряда
    (снимок раз в сутки, по умолчанию в 00:45 своих суток) переписывает today и yesterday на два последних
    суточных шага.
    views — режим «просмотры» (views_part); None — у площадки ряда просмотров нет, переключателя нет."""
    yesterday = series.date_add(today, -1)
    return {
        "title": title,
        "handle": handle,
        "audience": series.value_on_or_before(daily, today),
        "delta": {w: series.delta(daily, today, int(w)) for w in WINDOWS},
        "today": _diff(daily, today, yesterday),
        "yesterday": _diff(daily, yesterday, series.date_add(today, -2)),
        "spark": [[d, daily.get(d)] for d in series.date_range(today, SPARK_DAYS)],
        "views": None,
        "period": {w: [] for w in WINDOWS},
        "pulse": None,
        "days_since_post": None,
        "streak": None,
        "captured_at": None,
        "notes": [],
    }


def set_cadence(card, plan: str, today: str) -> None:
    """Дописывает карточке площадки или своей метрики cadence и step_end; плитку ошибки и не словарь не трогает.

    plan — план задания, которое собирает ряд аудитории карточки (jobs: у площадки — задание с ключом, равным её
    имени, у метрики — её plan). cadence — "hourly" для плана hourly, иначе "daily".
    - "hourly": today и yesterday — как их посчитал card_base (прирост за сегодняшние и вчерашние свои сутки),
      step_end — None.
    - "daily": снимок раз в сутки (по умолчанию в 00:45 своих суток), поэтому разница close(сегодня) −
      close(вчера) — рост за прошлые сутки, а не за сегодняшние. today и yesterday — два последних суточных шага
      ряда card["spark"]:
      конец — последний день с точкой из (сегодня, вчера), как series.delta_end; today = точка(конец) −
      точка(конец − 1), yesterday = точка(конец − 1) − точка(конец − 2); нет любой из точек — None.
      step_end — дата конца (YYYY-MM-DD); ни сегодняшней, ни вчерашней точки (ряд устарел) — None."""
    if not isinstance(card, dict) or "error" in card:
        return
    cadence = "hourly" if plan == "hourly" else "daily"
    if cadence == "hourly":
        card.update(cadence=cadence, step_end=None)
        return
    spark = card.get("spark")
    daily = {p[0]: p[1] for p in spark if isinstance(p, (list, tuple)) and len(p) == 2
             and is_day(p[0]) and num(p[1]) is not None} if isinstance(spark, list) else {}
    end = series.delta_end(daily, today)
    prev = series.date_add(end, -1) if end else None
    card.update(cadence=cadence, step_end=end,
                today=_diff(daily, end, prev) if end else None,
                yesterday=_diff(daily, prev, series.date_add(prev, -1)) if prev else None)


def views_total(card: dict, w: str) -> int | float | None:
    """«Просмотры» в блоке «за период» — то же число, что сверху в режиме «просмотры»: одна подпись —
    одно значение на карточке. Режима нет (ряда нет или views_part упал) -> None."""
    views = card.get("views")
    return views["total"].get(w) if isinstance(views, dict) else None


def _full_sum(daily: dict[str, float], end: str, days: int) -> int | float | None:
    """Сумма за days суток по end включительно — только когда известен каждый день, иначе None."""
    window = series.date_range(end, days)
    return sum(daily[d] for d in window) if all(d in daily for d in window) else None


def _change(cur, prev) -> float | None:
    """Доля изменения к прошлому окну (0.35 = +35 %); неизвестно или прошлое не больше 0 -> None."""
    if num(cur) is None or num(prev) is None or prev <= 0:
        return None
    return round(cur / prev - 1, 4)


def views_part(label: str, daily: dict[str, float], today: str, end: str | None = None,
               totals: dict[str, tuple] | None = None) -> dict | None:
    """Режим «просмотры» карточки по дневному ряду daily (дата -> просмотры за день).

    end — последний день окон. По умолчанию — день перед последним днём ряда, но не позже вчера:
    последний день источника почти всегда неполный (снимок снят посреди суток), сегодня — тем более.
    Источник с полными днями (YouTube: data_through) передаёт end сам.
    - total — сумма за окно (WINDOWS) по end (как window_sum: известные дни);
    - change — доля к такому же прошлому окну, только если оба окна известны целиком;
    - days — [[end − 1, v], [end, v]]; spark — SPARK_DAYS суток по end; v неизвестен -> None.
    totals {окно: (сейчас, прошлое окно)} заменяет total и change, когда сумма дней не годится
    (Instagram: охват за окно — уникальные аккаунты, он не складывается из дневного).
    Ни ряда, ни totals -> None: у карточки нет режима «просмотры»."""
    known = {d: v for d, v in daily.items() if is_day(d) and num(v) is not None}
    has_totals = any(num((totals.get(w) or (None, None))[0]) is not None for w in WINDOWS) if totals else False
    if not known and not has_totals:
        return None
    if end is None:
        end = min(series.date_add(max(known), -1) if known else today, series.date_add(today, -1))
    total, change = {}, {}
    for w in WINDOWS:
        days = int(w)
        if totals is not None:
            cur, prev = totals.get(w) or (None, None)
            total[w], change[w] = num(cur), _change(cur, prev)
        else:
            total[w] = window_sum(known, end, days)
            change[w] = _change(_full_sum(known, end, days), _full_sum(known, series.date_add(end, -days), days))
    return {
        "label": label,
        "end": end,
        "total": total,
        "change": change,
        "days": [[d, known.get(d)] for d in series.date_range(end, 2)],
        "spark": [[d, known.get(d)] for d in series.date_range(end, SPARK_DAYS)],
    }
