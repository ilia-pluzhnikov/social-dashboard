"""Свои метрики: карточка на каждую таблицу [[metrics]] конфига.

Снимки — data/metric-<key>.jsonl (collectors/metric.py), data = {"value": число}. Идентификатор
карточки в data.json — "m_" + key: в order, colors и cards метрики идут после площадок, в порядке
конфига. Это другие величины, чем подписчики (выручка, звёзды, участники чата), поэтому в «аудиторию
всего», в графики подписчиков, в выход контента и в посты метрика не входит.

Карточка — card_base, как у площадок: значение на закрытие своих суток (series.daily_close), прирост
по окнам WINDOWS, линия на SPARK_DAYS суток. Сервис человека отдаёт только «сейчас», истории в нём
нет: ряд копится своими снимками с первого прогона. Поэтому прирост за окно появляется, когда история
его покроет — за 7 дней через 7 суток после подключения, за 90 — через 90; до того он None (на
странице «—»), а заметка карточки говорит, с какого дня идут снимки. Прирост — ровно за сутки окна
(series.delta): нет снимка на первый день окна (машина в тот день не собирала) или ряд устарел — тоже
None, и подсказка у прироста называет причину (blocks.delta_gap). Ничего не достраивается.

Модуль назван metrics, а не metric: подмодуль socialdash.blocks.metric затёр бы при импорте функцию
blocks.metric, которую блоки площадок берут через `from . import metric`.
"""
import math
from collections.abc import Sequence

from .. import series
from ..config import Metric
from ..ctx import Ctx
from ..jobs import metric_key
from . import WINDOWS, captured_at, card_base, delta_gap, metric, num, parse_time, plural

KIND = "metric"                 # отличает карточку метрики от карточки площадки на странице
ID_PREFIX = "m_"
DEFAULT_LABEL = "значение"
GROWTH = "прирост"
# запасные цвета по номеру метрики в конфиге: далеко от цветов площадок в render.COLORS
PALETTE = ("#7dd3fc", "#34d399", "#f0abfc", "#fcd34d", "#94a3b8", "#5eead4")


def card_id(m: Metric) -> str:
    return ID_PREFIX + m.key


def colors(metrics: Sequence[Metric]) -> dict[str, str]:
    """Цвет карточки: свой из конфига, иначе PALETTE по номеру метрики в конфиге — цвет одной метрики
    не сдвигается, когда другой задали свой."""
    return {card_id(m): m.color or PALETTE[i % len(PALETTE)] for i, m in enumerate(metrics)}


def _value(raw) -> int | float | None:
    """Число снимка; не число, NaN, бесконечность и целое больше 1e308 -> None: в data.json им не место
    (страница прочла бы такое целое как Infinity), а math.isfinite на нём бросает OverflowError."""
    value = num(raw)
    if value is None:
        return None
    try:
        return value if math.isfinite(value) else None
    except OverflowError:
        return None


def daily(ctx: Ctx, m: Metric) -> dict[str, float]:
    """Значение на закрытие своих суток. Снимок без числа или с кривой меткой пропускается: один
    испорченный прогон — дыра в ряду, а не плитка ошибки."""
    points = [(ts, value) for snap in ctx.snapshots(metric_key(m))
              if isinstance(snap.get("data"), dict)
              and (ts := parse_time(snap.get("captured_at"))) is not None
              and (value := _value(snap["data"].get("value"))) is not None]
    return series.daily_close(points)


def _dmy(day: str) -> str:
    return f"{day[8:10]}.{day[5:7]}.{day[:4]}"


def history_note(d: dict[str, float], today: str) -> str | None:
    """Заметка, когда история короче каких-то окон: прирост там None не потому, что роста нет, а потому
    что снимков столько суток ещё нет. Короче — по последнему дню окон (series.delta_end: сегодня, а пока
    сегодняшнего снимка нет — вчера), как считает сам прирост: иначе до сегодняшнего снимка окно, которому
    не хватает одного дня, осталось бы «—» без объяснения. Истории нет вовсе — None: это видно по пустой
    карточке и здоровью. Ряд устарел (ни сегодняшней, ни вчерашней точки) — тоже None: причина «—» не
    в короткой истории, её называет подсказка у прироста (blocks.delta_gap)."""
    if not d:
        return None
    end = series.delta_end(d, today)
    if end is None:
        return None
    first = min(d)
    short = [w for w in WINDOWS if first > series.date_add(end, -int(w))]
    if not short:
        return None
    days = short[0] if len(short) == 1 else f"{', '.join(short[:-1])} и {short[-1]}"
    word = plural(int(short[-1]), "день", "дня", "дней")
    return f"снимки идут с {_dmy(first)}: прирост за {days} {word} появится, когда история покроет окно"


def card(ctx: Ctx, m: Metric) -> dict:
    """Карточка метрики: card_base плюс kind, audience_label (подпись числа), link, прирост по окнам
    в period и captured_at последнего снимка. Прироста за окно нет не из-за короткой истории (о ней —
    заметка history_note) — у него подсказка blocks.delta_gap: «нет снимка за ДД.ММ» или «последний
    снимок — ДД.ММ»."""
    d = daily(ctx, m)
    c = card_base(m.title, "", d, ctx.today)
    c["kind"] = KIND
    c["audience_label"] = m.label or DEFAULT_LABEL
    # конфиг уже проверил https; повтор — на случай Config, собранного в коде
    c["link"] = m.link if isinstance(m.link, str) and m.link.startswith("https://") else None
    # у известного прироста delta_gap подсказки не даёт
    c["period"] = {w: [metric(GROWTH, c["delta"][w], delta_gap(d, ctx.today, int(w)))] for w in WINDOWS}
    c["captured_at"] = captured_at(ctx, metric_key(m))
    note = history_note(d, ctx.today)
    if note:
        c["notes"].append(note)
    return c
