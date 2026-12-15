"""Рендер дашборда (Python 3.11+, только stdlib).

Собирает из снимков data/<key>.jsonl файл data.json для статической страницы и health.json
для того, кто следит за свежестью источников. Каждый блок идёт через blocks.safe: упавший
блок превращается в плитку {"error": ...}, остальные строятся как обычно. Все файлы пишутся
атомарно (tmp рядом + os.replace). Страница — содержимое web/, скопированное в папку out.

    python render.py [--config ПУТЬ]     без пути — config.toml рядом с этим файлом
"""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from socialdash import blocks, jobs, timeutil
from socialdash.blocks import (apify, habr, health, instagram, linkedin, metrics, overview, site, telegram, threads,
                               youtube)
from socialdash.config import Config, ConfigError, load
from socialdash.ctx import Ctx
from socialdash.fsutil import write_atomic, write_bytes_atomic

HERE = Path(__file__).resolve().parent
WEB = HERE / "web"

# блок площадки: followers_daily(ctx), card(ctx, daily), recent_posts(ctx), post_times(ctx)
PLATFORM_BLOCKS = {"threads": threads, "telegram": telegram, "linkedin": linkedin,
                   "instagram": instagram, "youtube": youtube, "habr": habr}
# habr — лимонный: единственный тон, далёкий от остальных при любой цветовой слепоте
COLORS = {"threads": "#ff9f43", "telegram": "#4aa3ff", "instagram": "#ff5fa2",
          "youtube": "#ff5252", "linkedin": "#a78bfa", "habr": "#e3e35a"}
# графики площадок: ключ в charts -> (площадка, функция её блока)
PLATFORM_CHARTS = {"threads_weekly": ("threads", "weekly"),
                   "telegram_joined_left": ("telegram", "joined_left"),
                   "instagram_reach": ("instagram", "reach_series")}


NO_SNAPSHOTS = "снимков ещё нет"
FIRST_RUN = "первый появится после ближайшего прогона run.py"


def _no_snapshots_note(ctx: Ctx, keys: list[str]) -> str:
    """Заметка карточки, у которой нет ни одного снимка: чего не хватает заданиям её источника (настройки,
    файла ключей — jobs.blocker), а если всего хватает — что снимок появится после прогона."""
    reasons = list(dict.fromkeys(reason for key in keys
                                 if (job := jobs.find(ctx.config, key)) and (reason := jobs.blocker(job, ctx.config))))
    return f"{NO_SNAPSHOTS}: {'; '.join(reasons)}" if reasons else f"{NO_SNAPSHOTS} — {FIRST_RUN}"


def _mark_empty(card, ctx: Ctx, keys: list[str]) -> None:
    """Карточке без единого снимка (captured_at нет) — заметка _no_snapshots_note; плитку ошибки не трогает."""
    if isinstance(card, dict) and "error" not in card and not card.get("captured_at"):
        card.setdefault("notes", []).append(blocks.safe_part(_no_snapshots_note, ctx, keys) or NO_SNAPSHOTS)


def _platform_cadence(card, ctx: Ctx, platform: str) -> None:
    """cadence и step_end карточки площадки (blocks.set_cadence) — по плану задания, которое собирает её ряд
    аудитории: задание с ключом, равным имени площадки (тест сверяет, что оно есть у каждой)."""
    blocks.set_cadence(card, jobs.find(ctx.config, platform).plan, ctx.today)


def build(ctx: Ctx) -> dict:
    """data.json по контракту; файлов не пишет. На странице — только включённые источники:
    выключенная площадка не попадает в order, cards, posts и charts; site и apify у выключенного
    источника — null. Свои метрики ([[metrics]]) — карточки "m_<key>" после площадок в order,
    colors и cards; в posts, overview и charts их нет: с подписчиками их не складывают.

    У каждой карточки площадки и метрики (не у плитки ошибки) — cadence и step_end (blocks.set_cadence).
    cadence — план задания, которое собирает ряд аудитории карточки (у площадки — задание с ключом, равным её
    имени, у метрики — её plan): "hourly" — снимок каждый час, today и yesterday — прирост за сегодняшние и
    вчерашние свои сутки, step_end — null; "daily" — снимок раз в сутки, today и yesterday — два последних
    суточных шага ряда, step_end — день, которым кончается последний шаг (YYYY-MM-DD: сегодня, а пока
    сегодняшнего снимка нет — вчера; ряд устарел — null)."""
    order = ctx.config.platforms()
    daily_by_platform: dict[str, dict[str, float]] = {}   # дневной ряд аудитории площадки
    cards: dict[str, dict] = {}
    posts: dict[str, object] = {}
    for platform in order:
        block = PLATFORM_BLOCKS[platform]
        # сбой ряда — площадка без ряда: карточка строится из пустого и сама скажет «нет данных»
        daily = blocks.safe(block.followers_daily, ctx)
        if "error" not in daily:
            daily_by_platform[platform] = daily
        cards[platform] = blocks.safe(block.card, ctx, daily_by_platform.get(platform, {}))
        blocks.safe_part(_platform_cadence, cards[platform], ctx, platform)
        _mark_empty(cards[platform], ctx, [job.key for job in jobs.enabled(ctx.config) if job.source == platform])
        posts[platform] = blocks.safe(block.recent_posts, ctx)
    # своя метрика — своя плитка ошибки: сбой одной не трогает ни площадки, ни соседние метрики
    metric_cards = {}
    for m in ctx.config.metrics:
        metric_cards[metrics.card_id(m)] = blocks.safe(metrics.card, ctx, m)
        blocks.safe_part(blocks.set_cadence, metric_cards[metrics.card_id(m)], m.plan, ctx.today)
        _mark_empty(metric_cards[metrics.card_id(m)], ctx, [jobs.metric_key(m)])
    charts = {name: blocks.safe(getattr(PLATFORM_BLOCKS[platform], fn), ctx)
              for name, (platform, fn) in PLATFORM_CHARTS.items() if platform in order}
    # Сквозные блоки видят все включённые площадки: без ряда (сбой, LinkedIn на контактах) — пустой
    # ряд, чтобы площадка попала в skipped/skipped_total, а не пропала из «аудитории всего» молча.
    audience_daily = {platform: daily_by_platform.get(platform, {}) for platform in order}
    return {
        "generated_at": ctx.now.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "today": ctx.today,
        # страница ничего не знает о владельце: заголовок, пояс и окна приходят отсюда
        "ui": {"title": ctx.config.title, "utc_offset_hours": timeutil.utc_offset_hours(),
               "windows": list(blocks.WINDOWS)},
        "order": [*order, *metric_cards],
        "colors": {**{platform: COLORS[platform] for platform in order}, **metrics.colors(ctx.config.metrics)},
        "cards": {**cards, **metric_cards},
        "overview": {   # каждая часть через safe: сбой одной — плитка ошибки только в ней
            "audience": blocks.safe(overview.audience, audience_daily, ctx.today),
            "content_weeks": blocks.safe(overview.content_weeks, ctx),
        },
        "charts": {"followers_daily": blocks.safe(overview.followers_chart, audience_daily, ctx.today),
                   **charts},
        "posts": posts,
        # сайт (Google Analytics 4) — не площадка: вне order, colors, «аудитории всего» и выхода контента
        "site": blocks.safe(site.section, ctx) if ctx.enabled("site") else None,
        # расход Apify — спутник LinkedIn: других платных сборщиков нет
        "apify": blocks.safe(apify.section, ctx) if ctx.enabled("linkedin") else None,
        "health": blocks.safe(health.rows, ctx),
    }


def _sync_web(out_dir: Path) -> None:
    """web/* в out_dir; файл переписывается, только если содержимое изменилось."""
    if not WEB.is_dir():
        return
    for src in sorted(WEB.iterdir()):
        if not src.is_file():
            continue
        payload = src.read_bytes()
        dst = out_dir / src.name
        if not dst.is_file() or dst.read_bytes() != payload:
            write_bytes_atomic(dst, payload)


def run(ctx: Ctx, out_dir: Path) -> dict:
    """build, затем data.json, web/* и health.json в out_dir. Возвращает data.

    Если блок здоровья упал, health.json не переписывается: по устаревшему generated_at
    видно, что дашборд перестал обновляться.
    """
    data = build(ctx)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    write_atomic(out_dir / "data.json", json.dumps(data, ensure_ascii=False))
    _sync_web(out_dir)
    if isinstance(data["health"], list):
        write_atomic(out_dir / "health.json", json.dumps(
            {"generated_at": data["generated_at"], "sources": data["health"]},
            ensure_ascii=False, indent=1))
    return data


def render(config: Config, now: datetime | None = None) -> dict:
    """Страница по конфигу: ставит пояс своих суток на процесс и пишет в config.out_dir."""
    timeutil.set_utc_offset(config.utc_offset_hours)
    return run(Ctx.from_config(config, now or datetime.now(timezone.utc)), config.out_dir)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):   # русский текст в перенаправленный вывод Windows
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    argv = sys.argv[1:] if argv is None else argv
    if argv and (len(argv) != 2 or argv[0] != "--config"):
        print("usage: render.py [--config ПУТЬ]", file=sys.stderr)
        return 2
    try:
        config = load(argv[1] if argv else None)
    except ConfigError as e:
        print(f"render.py: {e}", file=sys.stderr)
        return 2
    render(config)
    return 0


if __name__ == "__main__":
    sys.exit(main())
