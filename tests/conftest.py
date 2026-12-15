import copy
import importlib.util
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
FIXTURES = ROOT / "tests" / "fixtures"
COLLECTORS = ROOT / "collectors"
UTC_OFFSET = 7                                              # свои сутки тестов: UTC+7
NOW = datetime(2026, 10, 19, 12, 30, tzinfo=timezone.utc)   # 19:30 своих суток

from socialdash import timeutil  # noqa: E402  (после sys.path.insert)
from socialdash.config import Config, from_dict  # noqa: E402
from socialdash.ctx import Ctx  # noqa: E402

# Все источники включены; имена, адреса и идентификаторы выдуманы.
SOURCES = {
    "threads": {"posts_per_week_target": 10},
    "telegram": {"channel": "example_channel"},
    "linkedin": {"profile_url": "https://www.linkedin.com/in/example-person/"},
    "instagram": {},
    "youtube": {},
    "habr": {"login": "example_user"},
    "site": {"property": "123456789", "url": "https://example.com"},
}


@pytest.fixture(autouse=True)
def _own_day():
    """Сутки тестов — UTC+7: по ним разложены даты снимков-фикстур. Смещение — состояние
    процесса (timeutil.set_utc_offset), поэтому после теста возвращается UTC."""
    timeutil.set_utc_offset(UTC_OFFSET)
    yield
    timeutil.set_utc_offset(0)


def make_config(base: Path | None = None, sources: dict | None = None, **top) -> Config:
    """Config тестов: UTC+7 и все источники из SOURCES. sources заменяет набор источников целиком
    (пустой словарь — ничего не включено), top — остальные ключи конфига (title, order, paths…)."""
    raw = {"utc_offset_hours": UTC_OFFSET, "sources": SOURCES if sources is None else sources, **top}
    return from_dict(copy.deepcopy(raw), base=Path(base) if base else ROOT)


def make_ctx(data_dir: Path, now: datetime = NOW, sources: dict | None = None, **top) -> Ctx:
    """Ctx над data_dir с конфигом make_config; папки секретов и страницы — рядом с data_dir."""
    data_dir = Path(data_dir)
    return Ctx(data_dir=data_dir, now=now, config=make_config(data_dir.parent, sources, **top))


def load_collector(name: str):
    """Сборщик из collectors/ как модуль (importlib: это самодостаточный скрипт, не пакет)."""
    spec = importlib.util.spec_from_file_location(f"collector_{name}", COLLECTORS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def append_snapshot(ctx: Ctx, key: str, captured_at: str, data, errors=None) -> None:
    with open(ctx.data_dir / f"{key}.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"v": 1, "source": key, "captured_at": captured_at, "data": data,
                            "errors": errors or {}}, ensure_ascii=False) + "\n")


def _ctx_from_fixtures(tmp_path: Path, folder: str) -> Ctx:
    """Ctx над копией снимков tests/fixtures/<folder>/*.jsonl (тест может дописывать и портить)."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    for src in sorted((FIXTURES / folder).glob("*.jsonl")):
        shutil.copyfile(src, data_dir / src.name)
    return make_ctx(data_dir)


# Посты снимка telegram-stats (уже склеенные сборщиком); тексты выдуманы.
TG_POSTS = [
    {"id": 231, "date": "2026-10-18T05:00:00+00:00", "views": 410, "forwards": 3, "reactions": 12,
     "text": "Свежий пост: как собирается панель"},
    {"id": 229, "date": "2026-10-15T09:00:00+00:00", "views": 520, "forwards": 7, "reactions": 20,
     "text": ""},
    {"id": 220, "date": "2026-10-01T09:00:00+00:00", "views": 800, "forwards": 9, "reactions": 30,
     "text": "Пост постарше"},
    {"id": 200, "date": "2026-09-01T09:00:00+00:00", "views": 900, "forwards": 1, "reactions": 1,
     "text": "Совсем старый пост"},
]


def tg_stats_data() -> dict:
    """data снимка telegram-stats: графики-фикстуры через parse_graph сборщика + посты TG_POSTS."""
    parse = load_collector("telegram").parse_graph
    graphs = {name: parse((FIXTURES / "telegram" / f"{name}_graph.json").read_text(encoding="utf-8"))
              for name in ("growth", "followers", "interactions", "sources")}
    return {"graphs": graphs, "views_per_post": {"current": 312.4, "previous": 280.0},
            "posts": [dict(p) for p in TG_POSTS]}


@pytest.fixture
def ctx_threads(tmp_path):
    """Снимки Threads — копии tests/fixtures/threads/*.jsonl: `threads` (подписчики, реакции,
    просмотры по дням) и `threads-posts` (посты с метриками)."""
    return _ctx_from_fixtures(tmp_path, "threads")


@pytest.fixture
def ctx_tg(tmp_path):
    """Снимки Telegram: telegram-stats из графиков-фикстур (один пост без текста)
    и telegram с participants=596 на NOW."""
    (tmp_path / "data").mkdir()
    ctx = make_ctx(tmp_path / "data")
    append_snapshot(ctx, "telegram-stats", "2026-10-18T17:45:20+00:00", tg_stats_data())
    append_snapshot(ctx, "telegram", NOW.isoformat(timespec="seconds"), {"participants": 596})
    return ctx


@pytest.fixture
def ctx_ig(tmp_path):
    """Снимки Instagram — копии tests/fixtures/instagram. Профиль: 1234 подписчика, только
    сегодня; instagram-daily: два снимка 18.10 (сторис пересекаются)."""
    return _ctx_from_fixtures(tmp_path, "instagram")


@pytest.fixture
def ctx_yt(tmp_path):
    """Снимки YouTube — копия tests/fixtures/youtube: два суточных снимка 17.10 и 18.10
    (00:45 следующих своих суток), подписчики 23 -> 24, Analytics по 16.10 (в свежем — 35 суток
    с 12.09), четыре видео."""
    return _ctx_from_fixtures(tmp_path, "youtube")


@pytest.fixture
def ctx_li(tmp_path):
    """Снимки LinkedIn — копии tests/fixtures/linkedin: профиль — два суточных снимка 17.10 и
    18.10 (00:45 следующих своих суток), подписчики 810 -> 812, контакты 498 -> 500; посты —
    один снимок 18.10, четыре поста (закреплённый старый первым, один без текста)."""
    return _ctx_from_fixtures(tmp_path, "linkedin")


@pytest.fixture
def ctx_li_no_followers(ctx_li):
    """Как ctx_li, но скрейп не отдаёт подписчиков: в обоих снимках профиля followers = null
    (сборщик пишет об этом в errors), контакты 498 -> 500."""
    (ctx_li.data_dir / "linkedin.jsonl").unlink()
    for captured, connections in (("2026-10-17T17:45:40+00:00", 498), ("2026-10-18T17:45:40+00:00", 500)):
        append_snapshot(ctx_li, "linkedin", captured, {"followers": None, "connections": connections},
                        errors={"profile": "нет поля followerCount"})
    return ctx_li


@pytest.fixture
def ctx_all(tmp_path):
    """Все источники сразу — tests/fixtures/all/data: снимки каждого задания в нынешних форматах
    сборщиков (выдуманные данные: example_user, example_channel, «Пример поста N»), status.json по
    ключам заданий. Копия в tmp — тест может её портить.

    Суточные снимки сняты в 00:45 своих суток (17:45 UTC накануне), почасовые — около NOW, поэтому
    все строки здоровья ok. Глубина — как у настоящих сборщиков: просмотры Threads по дням на 182
    суток, графики Telegram на 92 дня, охват Instagram и окно 90, отчёт YouTube на 186 суток
    (data_from), GA4 с окном 90 и first_day; своя история подписчиков — неделя.

    В сырые снимки подложены чужие данные, которых не должно быть в data.json и health.json:
    SECRET_FOLLOWER_NAME (автор комментария или ответа в лишнем поле), x@y.z, ключи user_id,
    access_token (в ссылке paging), api_hash, client_email, admins."""
    shutil.copytree(FIXTURES / "all" / "data", tmp_path / "data")
    return make_ctx(tmp_path / "data")
