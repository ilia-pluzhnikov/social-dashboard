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
UTC_OFFSET = 7                                              # local day of the tests: UTC+7
NOW = datetime(2026, 10, 19, 12, 30, tzinfo=timezone.utc)   # 19:30 local time

from socialdash import i18n, timeutil  # noqa: E402  (after sys.path.insert)
from socialdash.config import Config, from_dict  # noqa: E402
from socialdash.ctx import Ctx  # noqa: E402

# Every source is on; names, addresses and ids are invented.
SOURCES = {
    "threads": {"posts_per_week_target": 10},
    "telegram": {"channel": "example_channel"},
    "linkedin": {"profile_url": "https://www.linkedin.com/in/example-person/"},
    "instagram": {},
    "youtube": {},
    "bluesky": {"handle": "you.example.org"},
    "habr": {"login": "example_user"},
    "site": {"property": "123456789", "url": "https://example.com"},
}


@pytest.fixture(autouse=True)
def _own_day():
    """The tests' local day is UTC+7: fixture snapshots are dated by it. The offset is process
    state (timeutil.set_utc_offset), so UTC comes back after the test."""
    timeutil.set_utc_offset(UTC_OFFSET)
    yield
    timeutil.set_utc_offset(0)


@pytest.fixture(autouse=True)
def _english():
    """Every test starts and ends with the page in English: the language is process state
    (i18n.set_language), and a test that switches it must not leak it into the next one."""
    i18n.set_language("en")
    yield
    i18n.set_language("en")


@pytest.fixture
def lang_ru():
    """The page in Russian (locales/ru.json) for one test; _english switches back afterwards."""
    assert i18n.set_language("ru") == "ru"


def make_config(base: Path | None = None, sources: dict | None = None, **top) -> Config:
    """Config of the tests: UTC+7 and every source from SOURCES. sources replaces the whole set of sources
    (an empty dict turns everything off), top holds the other config keys (title, order, paths...)."""
    raw = {"utc_offset_hours": UTC_OFFSET, "sources": SOURCES if sources is None else sources, **top}
    return from_dict(copy.deepcopy(raw), base=Path(base) if base else ROOT)


def make_ctx(data_dir: Path, now: datetime = NOW, sources: dict | None = None, **top) -> Ctx:
    """Ctx over data_dir with a make_config config; the secrets and page folders sit next to data_dir."""
    data_dir = Path(data_dir)
    return Ctx(data_dir=data_dir, now=now, config=make_config(data_dir.parent, sources, **top))


def load_collector(name: str):
    """A collector from collectors/ as a module (importlib: it is a self-contained script, not a package)."""
    spec = importlib.util.spec_from_file_location(f"collector_{name}", COLLECTORS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def append_snapshot(ctx: Ctx, key: str, captured_at: str, data, errors=None) -> None:
    with open(ctx.data_dir / f"{key}.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"v": 1, "source": key, "captured_at": captured_at, "data": data,
                            "errors": errors or {}}, ensure_ascii=False) + "\n")


def _ctx_from_fixtures(tmp_path: Path, folder: str) -> Ctx:
    """Ctx over a copy of the snapshots tests/fixtures/<folder>/*.jsonl (a test may append and break them)."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    for src in sorted((FIXTURES / folder).glob("*.jsonl")):
        shutil.copyfile(src, data_dir / src.name)
    return make_ctx(data_dir)


# Posts of a telegram-stats snapshot (already merged by the collector); the texts are invented.
TG_POSTS = [
    {"id": 231, "date": "2026-10-18T05:00:00+00:00", "views": 410, "forwards": 3, "reactions": 12,
     "text": "Fresh post: how the dashboard is built"},
    {"id": 229, "date": "2026-10-15T09:00:00+00:00", "views": 520, "forwards": 7, "reactions": 20,
     "text": ""},
    {"id": 220, "date": "2026-10-01T09:00:00+00:00", "views": 800, "forwards": 9, "reactions": 30,
     "text": "An older post"},
    {"id": 200, "date": "2026-09-01T09:00:00+00:00", "views": 900, "forwards": 1, "reactions": 1,
     "text": "A very old post"},
]


def tg_stats_data() -> dict:
    """data of a telegram-stats snapshot: fixture graphs through the collector's parse_graph + TG_POSTS."""
    parse = load_collector("telegram").parse_graph
    graphs = {name: parse((FIXTURES / "telegram" / f"{name}_graph.json").read_text(encoding="utf-8"))
              for name in ("growth", "followers", "interactions", "sources")}
    return {"graphs": graphs, "views_per_post": {"current": 312.4, "previous": 280.0},
            "posts": [dict(p) for p in TG_POSTS]}


@pytest.fixture
def ctx_threads(tmp_path):
    """Threads snapshots, copies of tests/fixtures/threads/*.jsonl: `threads` (followers, reactions,
    views by day) and `threads-posts` (posts with metrics)."""
    return _ctx_from_fixtures(tmp_path, "threads")


@pytest.fixture
def ctx_tg(tmp_path):
    """Telegram snapshots: telegram-stats from the fixture graphs (one post without text)
    and telegram with participants=596 at NOW."""
    (tmp_path / "data").mkdir()
    ctx = make_ctx(tmp_path / "data")
    append_snapshot(ctx, "telegram-stats", "2026-10-18T17:45:20+00:00", tg_stats_data())
    append_snapshot(ctx, "telegram", NOW.isoformat(timespec="seconds"), {"participants": 596})
    return ctx


@pytest.fixture
def ctx_ig(tmp_path):
    """Instagram snapshots, copies of tests/fixtures/instagram. Profile: 1234 followers, today
    only; instagram-daily: two snapshots on 18 Oct (their stories overlap)."""
    return _ctx_from_fixtures(tmp_path, "instagram")


@pytest.fixture
def ctx_yt(tmp_path):
    """YouTube snapshots, a copy of tests/fixtures/youtube: two daily snapshots for 17 and 18 Oct
    (00:45 of the next local day), subscribers 23 -> 24, Analytics through 16 Oct (the newer one
    has 35 days from 12 Sep), four videos."""
    return _ctx_from_fixtures(tmp_path, "youtube")


@pytest.fixture
def ctx_li(tmp_path):
    """LinkedIn snapshots, copies of tests/fixtures/linkedin: profile, two daily snapshots for 17 and
    18 Oct (00:45 of the next local day), followers 810 -> 812, connections 498 -> 500; posts, one
    snapshot on 18 Oct with four posts (an old pinned one first, one without text)."""
    return _ctx_from_fixtures(tmp_path, "linkedin")


@pytest.fixture
def ctx_li_no_followers(ctx_li):
    """Like ctx_li, but the scrape returns no followers: followers = null in both profile snapshots
    (the collector says so in errors), connections 498 -> 500."""
    (ctx_li.data_dir / "linkedin.jsonl").unlink()
    for captured, connections in (("2026-10-17T17:45:40+00:00", 498), ("2026-10-18T17:45:40+00:00", 500)):
        append_snapshot(ctx_li, "linkedin", captured, {"followers": None, "connections": connections},
                        errors={"profile": "missing field followerCount"})
    return ctx_li


@pytest.fixture
def ctx_all(tmp_path):
    """Every source at once, tests/fixtures/all/data: snapshots of every job in the collectors'
    current formats (invented data: example_user, example_channel, numbered example posts), status.json
    by job keys. A copy in tmp: a test may break it.

    Daily snapshots are taken at 00:45 local time (17:45 UTC the day before), hourly ones near NOW, so
    every health row is ok. The depth is that of the real collectors: Threads views by day for 182
    days, Telegram graphs for 92 days, Instagram reach and the 90 window, a YouTube report for 186 days
    (data_from), GA4 with the 90 window and first_day; follower history from own snapshots: one week.

    The raw snapshots carry other people's data that must not reach data.json and health.json:
    SECRET_FOLLOWER_NAME (author of a comment or reply in an extra field), x@y.z, the keys user_id,
    access_token (in a paging link), api_hash, client_email, admins."""
    shutil.copytree(FIXTURES / "all" / "data", tmp_path / "data")
    return make_ctx(tmp_path / "data")
