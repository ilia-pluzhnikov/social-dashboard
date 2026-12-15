"""YouTube: свой снимок `youtube` раз в сутки — компактная карточка.

- data.subscribers — подписчики на момент снимка: истории в Data API нет, ряд копится
  своими снимками. Изменение подписчиков за окно и их линия за 90 дней заполняются по мере
  накопления: изменение за окно в w дней — когда первому снимку исполнится w суток, и только при
  снимке ровно на первый день окна (series.delta); нет его или ряд устарел — заметка карточки с
  причиной (_delta_notes). Из прироста Analytics ряд назад не восстанавливается: его счёт не совпадает
  с публичным счётчиком (тот округлён), и линия вышла бы достроенной. Подписки минус отписки за окно
  по Analytics с первого дня есть в «за период» — под своей подписью и с датой data_through, а не
  «прирост»: это другой счёт за другие дни, чем изменение вверху карточки;
- data.title, data.custom_url — название и хендл канала (@name); хендл карточки берётся отсюда,
  нет его — из настройки handle источника;
- data.videos — публичные видео из 50 последних загрузок, а если все они моложе 97 суток — и из
  более ранних за эти 97 суток, до 200 загрузок (id, published_at, title ≤ 80, views): график выхода
  контента за 13 недель видит и ранние недели. Private, запланированные и unlisted сборщик отсеивает;
- data.daily / data.data_from / data.data_through — YouTube Analytics по дням. data_from — первый
  запрошенный день (сборщик просит 186 суток: окно 90 и такое же прошлое окно для «к прошлым
  90 дням» плюс запас на отставание), data_through — последний день с данными. Analytics отстаёт
  на 2–3 дня, поэтому окна страницы и пульс кончаются на data_through, а не на сегодня, и карточка
  пишет «данные по <дата>».

Ряды Analytics склеиваются из всех снимков, поле за полем (поздний снимок перекрывает: Analytics
уточняет свежие дни). Сумма за окно считается, только если отчёты снимков покрывают окно целиком
(History.spans): день внутри запрошенного диапазона без строки — день без данных, а день вне
диапазона — неизвестность, и сумма по нему была бы числом за меньший срок под подписью большего
окна. Снимок без data_from (снятый до 186-суточного отчёта, там 35 суток) покрывает дни с первого
дня своего ряда: окно 90 по такому снимку — None и заметка, почему; следующий суточный сбор
приносит полный отчёт, а из старых снимков подряд окно складывается само. «К прошлому окну» —
так же: только когда отчёты покрывают и прошлое окно (2 × w суток по data_through).

Конец окон (data_through) и видео берутся из последнего снимка; если там части нет — из более
раннего, но не старше 48 ч (blocks.latest_part). Строка с неразборчивой меткой времени
пропускается, а не роняет блок.
"""
import re
from datetime import datetime
from typing import NamedTuple

from .. import series
from ..ctx import Ctx
from . import (WINDOWS, captured_at, card_base, days_since_post, delta_gap, is_day, latest_part, metric, no_posts,
               num, parse_time, plural, post_streak, safe_part, views_part, window_sum)

TITLE = "YouTube"            # имя площадки на странице (легенды, сводка), а не название канала
KEY = "youtube"
VIDEO_URL = "https://www.youtube.com/watch?v={}"
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]+")     # другое в ссылку страницы не попадает
HANDLE_MAX = 100
PULSE_DAYS = 7               # пульс — всегда неделя, какое бы окно ни было выбрано
PULSE = f"просмотры, {PULSE_DAYS} дней"
# подписки минус отписки по Analytics за окно по data_through. Не «прирост»: верх карточки — изменение
# счётчика подписчиков по своим снимкам до сегодня, это другой счёт за другие дни
NET_SUBS = "подписки − отписки (Analytics)"
NET_SUBS_HINT = "данные по {}"           # по какой день (data_through) посчитано число NET_SUBS
VIEWS, MINUTES = "просмотры", "минуты просмотра"
FIELDS = ("views", "minutes", "gained", "lost")    # поля строки daily, которые пишет сборщик
TEXT_MAX = 80


class History(NamedTuple):
    """Склейка отчётов Analytics всех снимков."""
    series: dict[str, dict[str, float]]     # поле FIELDS -> {день: значение}; поздний снимок перекрывает
    spans: list[tuple[str, str]]            # [первый, последний] дни, покрытые отчётами, слитые и по порядку


def followers_daily(ctx: Ctx) -> dict[str, float]:
    """Подписчики на закрытие своих суток — data.subscribers снимков youtube."""
    points = []
    for snap in ctx.snapshots(KEY):
        data = snap.get("data")
        value = num(data.get("subscribers")) if isinstance(data, dict) else None
        ts = parse_time(snap.get("captured_at"))
        if value is not None and ts:
            points.append((ts, value))
    return series.daily_close(points)


def _as_handle(value) -> str | None:
    """Строка хендла вида @name; пусто или не строка -> None. «@» дописывается, если его нет:
    в настройке хендл пишут и так, и так."""
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()[:HANDLE_MAX]
    return value if value.startswith("@") else "@" + value


def handle(ctx: Ctx) -> str:
    """Хендл карточки: custom_url самого свежего снимка, где он есть (хендл — свойство канала, а не
    метрика: давность снимка ему не помеха), иначе настройка handle источника, иначе ""."""
    for snap in reversed(ctx.snapshots(KEY)):
        data = snap.get("data")
        found = _as_handle(data.get("custom_url")) if isinstance(data, dict) else None
        if found:
            return found
    return _as_handle(ctx.settings(KEY).get("handle")) or ""


def _has_report(data: dict) -> bool:
    """В снимке есть отчёт Analytics: data_through при daily-объекте — сборщик ставит data_through
    только при непустом daily."""
    return isinstance(data.get("daily"), dict) and is_day(data.get("data_through"))


def _report(ctx: Ctx) -> str | None:
    """data_through — последний день отчёта Analytics, на нём кончаются окна. Берётся из последнего
    снимка с отчётом, с фолбэком не старше 48 ч; отчёта нет -> None."""
    return latest_part(ctx, KEY, lambda data: data["data_through"] if _has_report(data) else None)


def _short_report(ctx: Ctx) -> bool:
    """Отчёт, из которого взят data_through, снят прежним сборщиком: в нём нет data_from (он просил
    35 суток). Тогда полный отчёт принесёт следующий сбор; у снимка с data_from нехватка дней —
    отставание Analytics, и обещать нечего. Отчёта нет -> False."""
    short = latest_part(ctx, KEY, lambda data: not is_day(data.get("data_from")) if _has_report(data) else None)
    return short is True


def _series(daily: dict, field: str) -> dict[str, float]:
    """Дневной ряд одного поля отчёта: только числа с ключом-датой."""
    return {day: value for day, row in daily.items()
            if is_day(day) and isinstance(row, dict) and (value := num(row.get(field))) is not None}


def _span(data: dict, daily: dict) -> tuple[str, str] | None:
    """Дни, которые покрывает отчёт снимка: от data_from до data_through. Снимок без data_from
    (снят до того, как сборщик стал его писать) — с первого дня ряда: раньше него отчёт ничего не
    обещал. Нет data_through — по последний день ряда. Ряда нет или границы перепутаны -> None."""
    days = [day for day in daily if is_day(day)]
    start, through = data.get("data_from"), data.get("data_through")
    if not is_day(start):
        start = min(days) if days else None
    stop = through if is_day(through) else (max(days) if days else None)
    return (start, stop) if start is not None and stop is not None and start <= stop else None


def _merge(spans: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Отрезки дней, слитые там, где пересекаются или стыкуются день в день."""
    out: list[tuple[str, str]] = []
    for start, stop in sorted(spans):
        if out and start <= series.date_add(out[-1][1], 1):
            out[-1] = (out[-1][0], max(out[-1][1], stop))
        else:
            out.append((start, stop))
    return out


def history(ctx: Ctx) -> History:
    """Ряды Analytics всех снимков и покрытые ими дни. Поле за полем: строка позднего снимка без числа
    не стирает число из раннего."""
    merged: dict[str, dict[str, float]] = {field: {} for field in FIELDS}
    spans = []
    for snap in ctx.snapshots(KEY):
        data = snap.get("data")
        daily = data.get("daily") if isinstance(data, dict) else None
        if not isinstance(daily, dict):
            continue
        for field in FIELDS:
            merged[field].update(_series(daily, field))
        if (span := _span(data, daily)) is not None:
            spans.append(span)
    return History(merged, _merge(spans))


def views_daily(ctx: Ctx) -> dict[str, float]:
    """Просмотры по дням — daily.views всех снимков (поздний перекрывает)."""
    return history(ctx).series["views"]


def _covered(hist: History, end: str, days: int) -> bool:
    """days суток по end включительно целиком внутри дней, покрытых отчётами."""
    first = series.date_add(end, 1 - days)
    return any(start <= first and end <= stop for start, stop in hist.spans)


def _sum(hist: History, values: dict[str, float], end: str, days: int) -> int | float | None:
    """Сумма ряда за days суток по end (известные дни, как window_sum) — только если отчёты покрывают
    окно целиком; иначе None, а не сумма за меньший срок."""
    return window_sum(values, end, days) if _covered(hist, end, days) else None


def _views(ctx: Ctx, through: str | None, hist: History | None) -> dict | None:
    """Режим «просмотры»: окна по data_through — дни Analytics полные, но отстают на 2–3 суток.
    Отчёта нет — по последнему дню склейки снимков. Окно, которое отчёты не покрывают целиком, — total
    None; «к прошлому окну» — только когда покрыты оба окна."""
    if hist is None:
        return None
    views = hist.series["views"]
    end = through if through is not None else (max(views) if views else None)
    part = views_part(VIEWS, views, ctx.today, end)
    if part is None:
        return None
    for w in WINDOWS:
        if not _covered(hist, part["end"], int(w)):
            part["total"][w] = None
        if not _covered(hist, part["end"], 2 * int(w)):
            part["change"][w] = None
    return part


def _net_subs(merged: dict[str, dict[str, float]]) -> dict[str, float]:
    """gained − lost по дням, где пришли оба числа."""
    gained, lost = merged["gained"], merged["lost"]
    return {day: gained[day] - lost[day] for day in gained if day in lost}


def _period(through: str | None, hist: History | None, w: str) -> list[dict]:
    """«За период» по Analytics: подписки минус отписки (gained − lost), просмотры, минуты — w суток
    по data_through включительно; отчёта нет или окно им не покрыто -> значения None.
    У известного числа подписок минус отписок — подсказка «данные по ДД.ММ»: оно кончается на
    data_through, а изменение подписчиков вверху карточки — на сегодня, и без даты два числа
    «за 7 дней» на одной карточке читались бы как одно."""
    if through is None or hist is None:
        return _empty_period()
    days = int(w)
    net = _sum(hist, _net_subs(hist.series), through, days)
    return [metric(NET_SUBS, net, NET_SUBS_HINT.format(_dm(through)) if net is not None else None),
            metric(VIEWS, _sum(hist, hist.series["views"], through, days)),
            metric(MINUTES, _sum(hist, hist.series["minutes"], through, days))]


def _empty_period() -> list[dict]:
    return [metric(NET_SUBS, None), metric(VIEWS, None), metric(MINUTES, None)]


def _pulse(through: str | None, hist: History | None) -> dict:
    """Просмотры за PULSE_DAYS суток по data_through."""
    if through is None or hist is None:
        return metric(PULSE, None)
    return metric(PULSE, _sum(hist, hist.series["views"], through, PULSE_DAYS))


def _dm(day: str) -> str:
    """YYYY-MM-DD -> ДД.ММ, как даты под линиями и в разделе «Сайт»."""
    return f"{day[8:10]}.{day[5:7]}"


def _note(through: str | None) -> str | None:
    """«данные по ДД.ММ» (data_through) — подпись отставания Analytics; отчёта нет -> None."""
    return f"данные по {_dm(through)}" if through is not None else None


def _windows_text(windows: list[str]) -> str:
    """«90», «30 и 90», «7, 30 и 90»."""
    return f"{', '.join(windows[:-1])} и {windows[-1]}" if len(windows) > 1 else windows[0]


def _gap_note(through: str | None, hist: History | None, short_report: bool = False) -> str | None:
    """Почему у окна «—»: отчёты в снимках не покрывают само окно (сумма) или прошлое окно перед ним
    («к прошлым … дням»). Так бывает со снимками прежнего сборщика (35 суток) — тогда заметка обещает
    полный отчёт со следующим сбором — и при отставании Analytics больше запаса сборщика.
    Всё покрыто или отчёта нет вовсе (это и так видно: нет «данные по …») -> None."""
    if through is None or hist is None:
        return None
    no_total = [w for w in WINDOWS if not _covered(hist, through, int(w))]
    no_change = [w for w in WINDOWS if w not in no_total and not _covered(hist, through, 2 * int(w))]
    parts = []
    if no_total:
        parts.append(f"за {_windows_text(no_total)} {plural(int(no_total[-1]), 'день', 'дня', 'дней')} нет данных")
    if no_change:
        parts.append(f"к прошлым {_windows_text(no_change)} {plural(int(no_change[-1]), 'дню', 'дням', 'дням')} "
                     "не с чем сравнить")
    if not parts:
        return None
    since = next((start for start, stop in hist.spans if start <= through <= stop), None)
    why = f": в снимках отчёт Analytics только с {_dm(since)}" if since else ""
    then = " — полный придёт со следующим сбором" if short_report else ""
    return ", ".join(parts) + why + then


def _delta_notes(daily: dict[str, float], delta: dict, today: str) -> list[str]:
    """Почему у изменения подписчиков вверху карточки (разница своих снимков ровно за окно, series.delta)
    «—»: ряд устарел («последний снимок — ДД.ММ»), на первый день окна снимка нет («нет снимка за ДД.ММ») —
    blocks.delta_gap — или история короче окна («история копится с ДД.ММ»; окно кончается там же, где у
    прироста, — series.delta_end). Отдельной метрики у этого числа в «за период» нет, поэтому причина —
    заметкой карточки; окна с одной причиной — одной заметкой. Всё известно или ряда нет -> []."""
    reasons: dict[str, list[str]] = {}
    end = series.delta_end(daily, today)
    for w in WINDOWS:
        if delta.get(w) is not None:
            continue
        gap = delta_gap(daily, today, int(w))
        if gap is None and end is not None and min(daily) > series.date_add(end, -int(w)):
            gap = f"история копится с {_dm(min(daily))}"
        if gap:
            reasons.setdefault(gap, []).append(w)
    return [f"изменение подписчиков за {_windows_text(ws)} {plural(int(ws[-1]), 'день', 'дня', 'дней')} "
            f"неизвестно: {gap}" for gap, ws in reasons.items()]


def _videos(ctx: Ctx) -> list[tuple[datetime, dict]] | None:
    """Видео свежего снимка с разобранной датой, новые первыми; videos нет ни в одном -> None.
    Пустой список — «видео нет», а не пробел: фолбэка на прошлый снимок тогда нет."""
    rows = latest_part(ctx, KEY, lambda data: data.get("videos") if isinstance(data.get("videos"), list) else None)
    if rows is None:
        return None
    dated = [(ts, row) for row in rows if isinstance(row, dict) and (ts := parse_time(row.get("published_at")))]
    return sorted(dated, key=lambda pair: pair[0], reverse=True)


def post_times(ctx: Ctx) -> list[datetime] | None:
    """Время публикации видео свежего снимка (выход контента по неделям); videos нет ни в одном -> None."""
    return None if (videos := _videos(ctx)) is None else [ts for ts, _ in videos]


def _url(video: dict) -> str | None:
    vid = video.get("id")
    return VIDEO_URL.format(vid) if isinstance(vid, str) and VIDEO_ID.fullmatch(vid) else None


def _text(video: dict) -> str:
    title = video.get("title")
    return (title.strip() if isinstance(title, str) else "")[:TEXT_MAX]


def recent_posts(ctx: Ctx, n: int = 3) -> list[dict] | dict:
    """Последние n видео (Post): название ≤ 80, ссылка, просмотры. videos нет ни в одном снимке ->
    плитка no_posts(): неизвестно, а не «видео нет»."""
    videos = _videos(ctx)
    if videos is None:
        return no_posts()
    return [{"date": ts.isoformat(timespec="seconds"),       # Z -> +00:00: Safari не разбирает иное
             "text": _text(video),
             "url": _url(video),
             "metrics": [metric(VIEWS, num(video.get("views")))]}
            for ts, video in videos[:n]]


def card(ctx: Ctx, daily: dict[str, float]) -> dict:
    """Card YouTube: аудитория и её изменение за окна по своим снимкам, режим «просмотры» (по
    data_through), «за период» по Analytics (подписки − отписки, просмотры, минуты) на каждое окно
    WINDOWS, пульс (просмотры за 7 дней), «данные по <дата>», заметки об окнах Analytics без данных и
    о неизвестном изменении подписчиков, дни с последнего видео, свежесть. Второстепенные части — через
    safe_part: сбой одной не делает плитку ошибки."""
    c = card_base(TITLE, safe_part(handle, ctx) or "", daily, ctx.today)
    through = safe_part(_report, ctx)
    hist = safe_part(history, ctx)
    c["views"] = safe_part(_views, ctx, through, hist)
    for w in WINDOWS:
        c["period"][w] = safe_part(_period, through, hist, w) or _empty_period()
    c["pulse"] = safe_part(_pulse, through, hist) or metric(PULSE, None)
    short_report = bool(safe_part(_short_report, ctx))
    for note in (safe_part(_note, through), safe_part(_gap_note, through, hist, short_report)):
        if note:
            c["notes"].append(note)
    c["notes"].extend(safe_part(_delta_notes, daily, c["delta"], ctx.today) or [])
    videos = safe_part(_videos, ctx)
    c["days_since_post"] = safe_part(days_since_post, videos, ctx.today)
    c["streak"] = safe_part(post_streak, videos, ctx.today)
    c["captured_at"] = safe_part(captured_at, ctx, KEY)
    return c
