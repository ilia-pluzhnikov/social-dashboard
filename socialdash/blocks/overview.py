"""Сквозные блоки: аудитория всего, выход контента по неделям, общий график подписчиков.

Аудитория складывается только из подписчиков (дневные ряды followers_daily площадок).
Площадка без ряда — LinkedIn при фолбэке на контакты, упавший сборщик — в сумму не входит
и перечислена в skipped_total: контакты с подписчиками не складываются, это разные величины.
Дельта окна — сумма дельт площадок, у которых она известна; остальные — в skipped[окно].

Выход контента — публикации по ISO-неделям своих суток. Источник площадки неизвестен (нет файла
или снимка, сбой разбора) — у её ряда None на каждую неделю, а не 0: «не знаем» ≠ «не постил».
LinkedIn — копилка постов скрейпа (linkedin.posts_by_week): недели до начала сплошной истории — None.
Instagram — последние публикации снимка, их сборщик берёт не больше MEDIA_LIMIT: список такой длины обрезан,
и неделя самой старой публикации и раньше — None (instagram.posts_since).
"""
from collections import Counter
from datetime import datetime, timedelta

from .. import series
from ..ctx import Ctx
from ..timeutil import iso_week
from . import SPARK_DAYS, WINDOWS, habr, instagram, linkedin, num, safe_part, telegram, threads, youtube

# недель выхода контента: покрыть самое длинное окно страницы (90 суток -> 13) — то же правило, что у
# threads.WEEKS, поэтому недели графика Threads и выхода контента не расходятся
CONTENT_WEEKS = -(-SPARK_DAYS // 7)

# ряды выхода контента: площадка -> функция ctx -> время её публикаций (None — неизвестно).
# post_times берётся из модуля при вызове, а не при импорте: подмена блока доходит до ряда.
CONTENT = {
    "threads": lambda ctx: threads.post_times(ctx),
    "instagram": lambda ctx: instagram.post_times(ctx),
    "telegram": lambda ctx: telegram.post_times(ctx),
    "youtube": lambda ctx: youtube.post_times(ctx),
    "habr": lambda ctx: habr.post_times(ctx),
}


def audience(daily_by_platform: dict[str, dict[str, float]], today: str) -> dict:
    """Audience: total — сумма последних значений площадок с рядом; delta[w] — сумма известных
    дельт; skipped[w] — площадки без дельты окна, skipped_total — без ряда (вне total)."""
    current = {p: series.value_on_or_before(daily, today) for p, daily in daily_by_platform.items()}
    out = {"total": sum(v for v in current.values() if v is not None),
           "delta": {}, "skipped": {},
           "skipped_total": [p for p, v in current.items() if v is None]}
    for w in WINDOWS:
        deltas = {p: series.delta(daily, today, int(w)) for p, daily in daily_by_platform.items()}
        known = [d for d in deltas.values() if d is not None]
        out["delta"][w] = sum(known) if known else None
        out["skipped"][w] = [p for p, d in deltas.items() if d is None]
    return out


def _weeks(now: datetime, n: int) -> list[str]:
    """n последних ISO-недель своих суток по неделю now включительно, по возрастанию."""
    return [iso_week(now - timedelta(weeks=i)) for i in range(n - 1, -1, -1)]


def _per_week(stamps: list[datetime] | None, weeks: list[str]) -> list[int | None]:
    """Число меток в каждой неделе; меток нет (источник неизвестен) -> None на каждую неделю."""
    if stamps is None:
        return [None] * len(weeks)
    counts = Counter(iso_week(ts) for ts in stamps)
    return [counts[week] for week in weeks]


def _ig_stories(ctx: Ctx, weeks: list[str]) -> list[int | None]:
    """Сторис по неделям; неделя раньше первого снимка со сторис (instagram.stories_since) — None."""
    since = instagram.stories_since(ctx)
    by_week = instagram.stories_by_week(ctx)
    return [None if since is None or week < since else by_week.get(week, 0) for week in weeks]


def _ig_cut(ctx: Ctx, row: list[int | None], weeks: list[str]) -> list[int | None]:
    """Ряд публикаций Instagram с границей обрезанного списка: в снимке не больше MEDIA_LIMIT последних
    публикаций, и если список полон (instagram.posts_since), неделя самой старой из них и раньше — None, а не 0:
    там публикаций могло быть больше. Список короче — он полный, ряд как есть."""
    since = instagram.posts_since(ctx)
    return [None if since is not None and week <= since else count for week, count in zip(weeks, row)]


def content_weeks(ctx: Ctx, n: int = CONTENT_WEEKS) -> dict:
    """ContentWeeks: публикации за n последних ISO-недель по включённым площадкам, сторис
    Instagram и ориентир Threads (настройка posts_per_week_target; не задана -> None, линии нет).
    Сбой одного ряда — None в этом ряду, остальные строятся."""
    weeks = _weeks(ctx.now, n)
    on = ctx.config.platforms()
    rows = {p: _per_week(safe_part(post_times, ctx), weeks) for p, post_times in CONTENT.items() if p in on}
    if "instagram" in rows:
        # список публикаций сборщик обрезает: неделя его начала и раньше неизвестны; границу не узнать — весь ряд
        rows["instagram"] = safe_part(_ig_cut, ctx, rows["instagram"], weeks) or [None] * n
    if "linkedin" in on:
        # LinkedIn — по неделям сразу: ему нужна граница сплошной истории, голых меток мало
        rows["linkedin"] = safe_part(lambda c: linkedin.posts_by_week(c, weeks), ctx) or [None] * n
    return {
        "weeks": weeks,
        "series": rows,
        "ig_stories": (safe_part(_ig_stories, ctx, weeks) or [None] * n) if "instagram" in on else None,
        "threads_target": num(ctx.settings("threads").get("posts_per_week_target")),
    }


def followers_chart(daily_by_platform: dict[str, dict[str, float]], today: str, n: int = SPARK_DAYS) -> dict:
    """charts.followers_daily: на каждую площадку [[дата, подписчики | None]] по общему ряду
    из n дат по today включительно."""
    dates = series.date_range(today, n)
    return {p: [[d, daily.get(d)] for d in dates] for p, daily in daily_by_platform.items()}
