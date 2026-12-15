# tests/test_render.py
import dataclasses
import json
import os
import stat
from datetime import datetime, timedelta, timezone

import pytest

import render
from conftest import NOW, SOURCES, append_snapshot, make_config, make_ctx
from socialdash import blocks, jobs, series
from socialdash.blocks import (SPARK_DAYS, WINDOWS, apify, bluesky, connect, habr, health, instagram, linkedin,
                               metrics, overview, site, telegram, threads, youtube)
from socialdash.config import PLATFORMS
from socialdash.ctx import Ctx

# the key order of data.json and charts follows the contract (docs/architecture.md); site and apify are not platforms
KEYS = ["generated_at", "today", "ui", "order", "colors", "cards", "overview", "charts", "posts", "site", "apify",
        "health", "connect"]
CHARTS = ["followers_daily", "threads_weekly", "telegram_joined_left", "instagram_reach"]
# jobs of all sources in the order of jobs.JOBS: health rows come in the same order
JOB_KEYS = ["threads", "threads-posts", "telegram", "telegram-stats", "linkedin", "linkedin-posts", "apify",
            "instagram", "instagram-daily", "youtube", "bluesky", "habr", "ga4"]
TOTAL = 204 + 596 + 812 + 1234 + 24 + 83 + 124       # total audience on the "all" fixture
# a custom metric for builds with [[metrics]]: the command never runs, the render reads only snapshots
METRIC = {"key": "stars", "title": "Stars", "command": ["python", "-c", "print(1)"], "label": "stars"}
WEB_FILES = {p.name for p in render.WEB.iterdir() if p.is_file()}


def _ctx(tmp_path, **kwargs) -> Ctx:
    """An empty snapshot folder, all sources enabled (or sources=…)."""
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    return make_ctx(tmp_path / "data", **kwargs)


def _snap(ctx, key, captured_at, data=None, errors=None):
    append_snapshot(ctx, key, captured_at, data or {}, errors)


def _with_metric(ctx: Ctx, sources: dict | None = None) -> Ctx:
    """The same data_dir plus the custom metric METRIC and a week of its snapshots; sources as in make_ctx."""
    ctx = make_ctx(ctx.data_dir, sources=sources, metrics=[METRIC])
    for captured, value in (("2026-10-11T17:45:00+00:00", 40), ("2026-10-18T17:45:00+00:00", 47)):
        _snap(ctx, "metric-stars", captured, {"value": value})
    return ctx


def _errors(value, path=()):
    """Paths of all {"error"} tiles in the data.json structure (depth-first)."""
    if isinstance(value, dict):
        found = [path] if "error" in value else []
        return found + [p for k, v in value.items() for p in _errors(v, path + (k,))]
    if isinstance(value, list):
        return [p for i, v in enumerate(value) for p in _errors(v, path + (i,))]
    return []


def _at(data, path):
    for part in path:
        data = data[part]
    return data


def test_safe_turns_exception_into_error_tile():
    def boom(): raise KeyError("followers_count")
    assert blocks.safe(boom)["error"].startswith("KeyError")


def test_health_statuses(tmp_path):
    ctx = _ctx(tmp_path)
    _snap(ctx, "telegram", (NOW - timedelta(hours=2)).isoformat())
    _snap(ctx, "youtube", (NOW - timedelta(hours=30)).isoformat())
    _snap(ctx, "threads", (NOW - timedelta(hours=25, minutes=54)).isoformat())
    rows = {r["key"]: r for r in health.rows(ctx)}
    assert rows["telegram"]["status"] == "ok"
    assert rows["youtube"]["status"] == "stale"
    assert rows["threads"]["status"] == "ok" and rows["threads"]["threshold_h"] == 26   # 25.9 h: within the threshold
    assert rows["linkedin"]["status"] == "missing"


def test_build_survives_broken_block(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path)
    monkeypatch.setattr(health, "rows", lambda c: 1 / 0)
    data = render.build(ctx)
    assert "error" in data["health"] and data["order"][0] == "threads"


def test_write_atomic_replaces(tmp_path):
    p = tmp_path / "data.json"
    render.write_atomic(p, "a"); render.write_atomic(p, "b")
    assert p.read_text(encoding="utf-8") == "b" and list(tmp_path.iterdir()) == [p]


def test_card_base_today_yesterday():
    d = {"2026-10-17": 590, "2026-10-18": 593, "2026-10-19": 596}
    c = blocks.card_base("Telegram", "@example_channel", d, "2026-10-19")
    assert c["audience"] == 596 and c["today"] == 3 and c["yesterday"] == 3
    assert len(c["spark"]) == SPARK_DAYS and c["spark"][-1] == ["2026-10-19", 596]
    assert c["delta"] == {w: None for w in WINDOWS} and c["period"] == {w: [] for w in WINDOWS}


@pytest.mark.parametrize("daily, step_end, today, yesterday", [
    ({"2026-10-17": 590, "2026-10-18": 593, "2026-10-19": 597}, "2026-10-19", 4, 3),
    # no daily snapshot for today yet: the last step ends yesterday, not "today: no data"
    ({"2026-10-16": 590, "2026-10-17": 593, "2026-10-18": 597}, "2026-10-18", 4, 3),
    ({"2026-10-17": 590, "2026-10-19": 597}, "2026-10-19", None, None),        # a gap: no step
    ({"2026-10-18": 593, "2026-10-19": 597}, "2026-10-19", 4, None),
    ({"2026-10-09": 580, "2026-10-10": 590}, None, None, None),                # the series is stale
    ({}, None, None, None),
])
def test_daily_cadence_today_and_yesterday_are_last_two_daily_steps(daily, step_end, today, yesterday):
    """A daily snapshot is taken at the start of the local day: close(today) − close(yesterday) is yesterday's
    growth. A daily series card gives the last two daily steps and the day the last one ends on (step_end)."""
    card = blocks.card_base("YouTube", "@h", daily, "2026-10-19")
    blocks.set_cadence(card, "daily", "2026-10-19")
    assert (card["cadence"], card["step_end"], card["today"], card["yesterday"]) == ("daily", step_end, today, yesterday)


def test_hourly_cadence_keeps_today_and_yesterday_of_own_days():
    daily = {"2026-10-16": 590, "2026-10-17": 593, "2026-10-18": 597}
    card = blocks.card_base("Telegram", "@h", daily, "2026-10-19")
    blocks.set_cadence(card, "hourly", "2026-10-19")
    assert (card["cadence"], card["step_end"], card["today"], card["yesterday"]) == ("hourly", None, None, 4)


def test_set_cadence_leaves_error_tile_alone():
    tile = {"error": "ZeroDivisionError: division by zero"}
    blocks.set_cadence(tile, "daily", "2026-10-19")
    blocks.set_cadence(None, "daily", "2026-10-19")
    assert tile == {"error": "ZeroDivisionError: division by zero"}


def test_every_platform_has_job_with_its_name():
    """A platform card's cadence comes from the plan of the job named after the platform: that job must exist."""
    for platform in render.PLATFORM_BLOCKS:
        assert jobs.BY_KEY[platform].source == platform, platform


def test_build_cadence_follows_plan_of_the_job_behind_audience(ctx_all):
    """Hourly series (Telegram, the Instagram profile, a metric with plan = "hourly"): today and yesterday of
    the local day; daily ones: the last two daily steps with the end day. Metric snapshots are at 00:45 local
    on 16–18 Oct; there is no daily snapshot for today (19 Oct) yet."""
    hourly = {**METRIC, "key": "often", "title": "Often", "plan": "hourly"}
    ctx = make_ctx(ctx_all.data_dir, metrics=[METRIC, hourly])
    for key in ("metric-stars", "metric-often"):
        for captured, value in (("2026-10-15T17:45:00+00:00", 40), ("2026-10-16T17:45:00+00:00", 43),
                                ("2026-10-17T17:45:00+00:00", 47)):
            _snap(ctx, key, captured, {"value": value})
    cards = render.build(ctx)["cards"]
    assert {key: card["cadence"] for key, card in cards.items()} == {
        "threads": "daily", "telegram": "hourly", "linkedin": "daily", "instagram": "hourly", "youtube": "daily",
        "bluesky": "daily", "habr": "daily", "m_stars": "daily", "m_often": "hourly"}
    assert all(card["step_end"] is None for card in cards.values() if card["cadence"] == "hourly")
    assert (cards["linkedin"]["step_end"], cards["linkedin"]["today"]) == ("2026-10-19", 2)
    stars, often = cards["m_stars"], cards["m_often"]
    assert (stars["step_end"], stars["today"], stars["yesterday"]) == ("2026-10-18", 4, 3)
    assert (often["step_end"], often["today"], often["yesterday"]) == (None, None, 4)


def test_build_error_tile_gets_no_cadence(ctx_all, monkeypatch):
    monkeypatch.setattr(youtube, "card", lambda c, d: 1 / 0)
    cards = render.build(ctx_all)["cards"]
    assert set(cards["youtube"]) == {"error"} and cards["habr"]["cadence"] == "daily"


def test_run_writes_data_and_health_into_page_folder(tmp_path):
    ctx = _ctx(tmp_path)
    out = tmp_path / "out"
    data = render.run(ctx, out)
    assert json.loads((out / "data.json").read_text(encoding="utf-8"))["today"] == data["today"]
    page_health = json.loads((out / "health.json").read_text(encoding="utf-8"))
    assert page_health == {"generated_at": data["generated_at"], "sources": data["health"]}


def test_render_writes_only_the_page_and_never_into_data(ctx_all, tmp_path):
    """The render writes only the page: web/*, data.json and health.json in the page folder. Snapshots,
    status.json and other files of the data folder stay untouched, and nothing appears next to them."""
    before = {p.name: p.read_bytes() for p in ctx_all.data_dir.iterdir()}
    out = tmp_path / "out"
    render.run(ctx_all, out)
    assert {p.name for p in out.iterdir()} == WEB_FILES | {"data.json", "health.json"}
    assert {p.name: p.read_bytes() for p in ctx_all.data_dir.iterdir()} == before


def test_ctx_from_config_today_by_offset_and_latest(tmp_path):
    config = make_config(tmp_path, paths={"data": "d", "out": "o"})
    assert (config.data_dir, config.out_dir) == ((tmp_path / "d").resolve(), (tmp_path / "o").resolve())
    ctx = Ctx.from_config(config, datetime(2026, 10, 19, 18, 0, tzinfo=timezone.utc))   # 01:00 local on 20 Oct
    assert ctx.data_dir == config.data_dir and ctx.today == "2026-10-20"
    ctx.data_dir.mkdir()
    _snap(ctx, "telegram", NOW.isoformat(), {"participants": 596})
    with open(ctx.data_dir / "telegram.jsonl", "a", encoding="utf-8") as f:
        f.write('{"v": 1, "source": "telegram", "captured_at": "2026-10-19T12:40:00+00:00"}\n')
    assert ctx.latest("telegram")["data"] == {"participants": 596}   # a line without data is skipped
    assert ctx.latest("youtube") is None


def test_health_last_error_and_token_days(tmp_path):
    ctx = _ctx(tmp_path)
    (ctx.data_dir / "status.json").write_text(json.dumps({"youtube": {
        "last_ok": None, "last_error": "HTTPError HTTP 403: quota", "last_error_at": NOW.isoformat()}}), encoding="utf-8")
    _snap(ctx, "instagram-daily", NOW.isoformat(),
          {"token": {"data_access_expires_at": "2026-12-05T10:00:00+00:00", "expires_at": None}})
    _snap(ctx, "threads", NOW.isoformat(), {"token_expires_at": "2026-11-02T00:00:00Z"})
    _snap(ctx, "instagram", NOW.isoformat(), {"followers": 1})
    rows = {r["key"]: r for r in health.rows(ctx)}
    assert rows["youtube"]["last_error"] == "HTTPError HTTP 403: quota"
    assert rows["instagram"]["last_error"] is None                # a snapshot exists, no complaint from a run
    assert rows["instagram-daily"]["token_days_left"] == 47     # 19 Oct → 5 Dec
    assert rows["threads"]["token_days_left"] == 14             # 19 Oct → 2 Nov
    assert rows["instagram"]["token_days_left"] is None
    assert rows["instagram"]["age_h"] == 0.0 and rows["instagram"]["threshold_h"] == 26


def test_missing_row_and_empty_card_say_what_is_lacking(tmp_path):
    """No snapshots and no complaint from a run: the health row and the card say what is missing to start
    (the same text the runner writes to status.json); a run error from status.json comes first."""
    ctx = _ctx(tmp_path, sources={"telegram": {"channel": "example_channel"}, "habr": {}})
    (ctx.data_dir / "status.json").write_text(json.dumps({"telegram": {
        "last_ok": None, "last_error": "the Telegram session is not authorized", "last_error_at": NOW.isoformat()}}),
        encoding="utf-8")
    data = render.build(ctx)
    rows = {r["key"]: r for r in data["health"]}
    assert rows["telegram"]["last_error"] == "the Telegram session is not authorized"
    assert rows["telegram-stats"]["last_error"] == "missing in the secrets folder: telegram.json, telegram.session"
    assert rows["habr"]["last_error"] == "not set in the config: sources.habr.login"
    assert all(r["status"] == "missing" for r in rows.values())
    assert data["cards"]["telegram"]["notes"] == [
        "no snapshots yet: missing in the secrets folder: telegram.json, telegram.session"]
    assert data["cards"]["habr"]["notes"] == ["no snapshots yet: not set in the config: sources.habr.login"]
    ctx.config.secrets_dir.mkdir()
    for name in ("telegram.json", "telegram.session"):
        (ctx.config.secrets_dir / name).write_text("never read", encoding="utf-8")
    data = render.build(make_ctx(ctx.data_dir, sources={"telegram": {"channel": "example_channel"}}))
    assert data["cards"]["telegram"]["notes"] == [render.FIRST_RUN]
    # not "run python run.py": a bare python is not the one in .venv, and the schedule runs it anyway
    assert "python" not in render.FIRST_RUN and "run.py" in render.FIRST_RUN
    assert {r["key"]: r["last_error"] for r in data["health"]}["telegram-stats"] is None
    _snap(ctx, "telegram", NOW.isoformat(), {"participants": 5})           # a snapshot exists: no note
    data = render.build(make_ctx(ctx.data_dir, sources={"telegram": {"channel": "example_channel"}}))
    assert not any(n.startswith(render.NO_SNAPSHOTS) for n in data["cards"]["telegram"]["notes"])


def test_run_copies_web_only_when_changed(tmp_path, monkeypatch):
    web = tmp_path / "src"; web.mkdir()
    (web / "index.html").write_text("<p>v1</p>", encoding="utf-8")
    monkeypatch.setattr(render, "WEB", web)
    ctx, out = _ctx(tmp_path), tmp_path / "out"
    render.run(ctx, out)
    assert (out / "index.html").read_text(encoding="utf-8") == "<p>v1</p>"
    os.utime(out / "index.html", ns=(10**9, 10**9))     # an old time: a rewrite would reset it
    render.run(ctx, out)
    assert (out / "index.html").stat().st_mtime_ns == 10**9
    (web / "index.html").write_text("<p>v2</p>", encoding="utf-8")
    render.run(ctx, out)
    assert (out / "index.html").read_text(encoding="utf-8") == "<p>v2</p>"


def test_run_keeps_old_health_json_when_health_block_fails(tmp_path, monkeypatch):
    ctx, out = _ctx(tmp_path), tmp_path / "out"
    render.run(ctx, out)
    before = (out / "health.json").read_bytes()
    monkeypatch.setattr(health, "rows", lambda c: 1 / 0)
    data = render.run(dataclasses.replace(ctx, now=NOW + timedelta(hours=1)), out)
    # the old generated_at shows that the dashboard stopped updating
    assert "error" in data["health"] and (out / "health.json").read_bytes() == before
    assert json.loads((out / "data.json").read_text(encoding="utf-8"))["health"] == data["health"]


def test_write_atomic_sets_mode_by_descriptor_not_path(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "chmod", lambda *a, **kw: pytest.fail("chmod by name follows a symlink"))
    p = tmp_path / "health.json"
    render.write_atomic(p, "{}")
    if os.name == "posix":
        assert stat.S_IMODE(p.stat().st_mode) == 0o644


# --- ui: the page knows nothing about its owner ---

def test_ui_comes_from_config(tmp_path):
    ctx = _ctx(tmp_path, title="My social media")
    data = render.build(ctx)
    assert data["ui"] == {"title": "My social media", "utc_offset_hours": 7.0, "windows": list(WINDOWS),
                          "language": "en", "strings": {}, "plurals": {}}
    assert data["today"] == "2026-10-19" and data["generated_at"] == "2026-10-19T12:30:00+00:00"
    assert render.build(_ctx(tmp_path / "x", sources={}))["ui"]["title"] == "My dashboard"   # the default


# --- the Threads block in the build ---

def test_build_wires_threads_block(ctx_threads):
    data = render.build(ctx_threads)
    assert list(data) == KEYS
    card = data["cards"]["threads"]
    assert (card["audience"], card["handle"], card["delta"]) == (204, "@example_user", {"7": 14, "30": 54, "90": None})
    weekly = data["charts"]["threads_weekly"]
    assert len(weekly) == threads.WEEKS and weekly[0]["week"] == "2026-W31"
    assert weekly[-1] == {"week": "2026-W43", "posts": 2, "views": 15}
    post = data["posts"]["threads"][0]
    assert post["date"] == "2026-10-19T09:10:00+00:00"
    assert [m["label"] for m in post["metrics"]] == ["views", "interactions", "per 1,000 views"]


def test_threads_followers_failure_leaves_platform_without_series(ctx_threads, monkeypatch, capsys):
    monkeypatch.setattr(threads, "followers_daily", lambda c: 1 / 0)
    data = render.build(ctx_threads)
    card = data["cards"]["threads"]
    assert "error" not in card and card["audience"] is None and card["days_since_post"] == 0
    assert "threads" in data["overview"]["audience"]["skipped_total"]
    monkeypatch.setattr(threads, "weekly", lambda c: 1 / 0)
    data = render.build(ctx_threads)
    assert "error" in data["charts"]["threads_weekly"] and isinstance(data["posts"]["threads"], list)
    err = capsys.readouterr().err
    assert "ZeroDivisionError" in err and "TypeError" not in err


# --- the full build on the "all" fixture ---

def test_full_build_on_fixtures_has_no_pii_and_no_secrets(ctx_all, tmp_path):
    """The raw snapshots carry other people's data (conftest, ctx_all): data.json and health.json do not."""
    data = render.run(ctx_all, tmp_path / "out")
    blob = json.dumps(data, ensure_ascii=False) + (tmp_path / "out" / "health.json").read_text(encoding="utf-8")
    for forbidden in ("x@y.z", "access_token", "SECRET_FOLLOWER_NAME", "api_hash", "fixture-not-a-hash", "user_id",
                      "client_email", "top_comment", "top_reply", "top_reaction_by", "admins", "paging"):
        assert forbidden not in blob, forbidden
    assert list(data["cards"]) == list(PLATFORMS)


def test_one_broken_source_keeps_other_cards(ctx_all):
    (ctx_all.data_dir / "telegram-stats.jsonl").write_text('{"v":1,"data":{"graphs":"oops"}}\n', encoding="utf-8")
    data = render.build(ctx_all)
    assert "error" not in data["cards"]["threads"] and "audience" in data["cards"]["instagram"]
    # a broken snapshot reached telegram: the platform loses parts, but its card does not become an error tile;
    # posts without a snapshot with posts are "unknown" (a tile), not "no posts" ([])
    assert data["overview"]["content_weeks"]["series"]["telegram"] == [None] * overview.CONTENT_WEEKS
    assert "error" not in data["cards"]["telegram"] and data["posts"]["telegram"] == {"error": "no snapshot with posts"}


@pytest.mark.parametrize("fn, section", [("card", "cards"), ("recent_posts", "posts")])
def test_crashing_platform_block_becomes_error_tile_only_there(ctx_all, monkeypatch, fn, section):
    """An exception in a platform block is an {"error"} tile exactly in its place; the other cards,
    posts, audience and health are built."""
    monkeypatch.setattr(telegram, fn, lambda *a: 1 / 0)
    data = render.build(ctx_all)
    assert data[section]["telegram"]["error"].startswith("ZeroDivisionError")
    assert _errors(data) == [(section, "telegram")]
    assert data["overview"]["audience"]["total"] == TOTAL and isinstance(data["health"], list)


def test_full_build_key_order_matches_contract(ctx_all):
    data = render.build(ctx_all)
    assert list(data) == KEYS and list(data["charts"]) == CHARTS
    assert list(data["overview"]) == ["audience", "content_weeks"]
    assert list(data["cards"]) == list(data["posts"]) == list(data["colors"]) == data["order"] == list(PLATFORMS)
    assert [r["key"] for r in data["health"]] == JOB_KEYS


def test_full_build_on_fixtures_has_no_error_tiles(ctx_all):
    """The "all" fixture builds in full: no error tile anywhere in data.json, everything serializes to strict JSON,
    every card has a freshness time and exactly the WINDOWS windows, every health row is ok."""
    data = json.loads(json.dumps(render.build(_with_metric(ctx_all)), ensure_ascii=False, allow_nan=False))
    assert _errors(data) == []
    for key, card in data["cards"].items():
        assert card["captured_at"], key
        assert list(card["delta"]) == list(card["period"]) == list(WINDOWS), key
        assert len(card["spark"]) == SPARK_DAYS, key
    assert all(row["status"] == "ok" for row in data["health"]), data["health"]


def test_broken_overview_part_keeps_the_rest(ctx_all, monkeypatch):
    monkeypatch.setattr(overview, "content_weeks", lambda c: 1 / 0)
    monkeypatch.setattr(overview, "followers_chart", lambda d, today: 1 / 0)
    data = render.build(ctx_all)
    assert "error" in data["overview"]["content_weeks"] and data["overview"]["audience"]["total"] == TOTAL
    assert "error" in data["charts"]["followers_daily"] and isinstance(data["charts"]["threads_weekly"], list)
    assert list(data) == KEYS and list(data["charts"]) == CHARTS


def test_run_writes_full_data_json(ctx_all, tmp_path):
    render.run(ctx_all, tmp_path / "out")
    data = json.loads((tmp_path / "out" / "data.json").read_text(encoding="utf-8"))
    assert list(data) == KEYS and data["cards"]["telegram"]["audience"] == 596


def test_card_base_stale_series_has_no_delta():
    """The last point is 10 days old: every window's delta is None, not 0 ("growth 0") or growth over another span."""
    c = blocks.card_base("YouTube", "@h", {"2026-09-01": 20, "2026-10-09": 24}, "2026-10-19")
    assert c["audience"] == 24 and c["delta"] == {"7": None, "30": None, "90": None}


def test_card_base_delta_skips_windows_whose_start_is_a_gap():
    """The laptop slept for 9 days: "+N last 7 days" does not take growth over 10 days, and a window whose
    start has a snapshot is counted."""
    daily = {"2026-07-21": 500, "2026-09-19": 560, "2026-10-09": 590, "2026-10-18": 599, "2026-10-19": 600}
    c = blocks.card_base("Telegram", "@h", daily, "2026-10-19")
    assert c["delta"] == {"7": None, "30": 40, "90": 100}


@pytest.mark.parametrize("daily, today, days, hint", [
    ({"2026-07-21": 500, "2026-10-12": 590, "2026-10-19": 600}, "2026-10-19", 7, None),       # growth is known
    ({"2026-07-21": 500, "2026-10-19": 600}, "2026-10-19", 7, "no snapshot on 12 Oct"),       # a gap at the edge
    ({"2026-10-18": 599}, "2026-10-19", 90, None),           # history shorter than the window: the block's hint
    ({"2026-09-01": 20, "2026-10-09": 24}, "2026-10-19", 30, "last snapshot: 9 Oct"),         # the series is stale
    ({"2026-10-12": 1, "2026-10-19": 2, "2026-10-25": 3}, "2026-10-19", 7, None),              # a point from the future
    ({}, "2026-10-19", 7, None),
])
def test_delta_gap_explains_unknown_growth(daily, today, days, hint):
    assert blocks.delta_gap(daily, today, days) == hint


def test_earliest_time_is_the_first_of_known_expiries():
    """A Meta token dies at the first of its expiry times; null means "never", junk is skipped."""
    first = blocks.earliest_time("2026-12-20T00:00:00+00:00", None, "2026-11-01T00:00:00+00:00", "not a date", 7)
    assert first.isoformat() == "2026-11-01T00:00:00+00:00"
    assert blocks.earliest_time(None, "") is None


# --- resilience: any failed block is an error tile in its place only ---

MODULES = {"threads": threads, "telegram": telegram, "linkedin": linkedin, "instagram": instagram,
           "youtube": youtube, "bluesky": bluesky, "habr": habr, "overview": overview, "site": site, "apify": apify,
           "health": health, "metrics": metrics, "connect": connect}
FAILURES = [
    *[(p, fn, (section, p)) for p in PLATFORMS for fn, section in (("card", "cards"), ("recent_posts", "posts"))],
    ("threads", "weekly", ("charts", "threads_weekly")),
    ("telegram", "joined_left", ("charts", "telegram_joined_left")),
    ("instagram", "reach_series", ("charts", "instagram_reach")),
    ("overview", "audience", ("overview", "audience")),
    ("overview", "content_weeks", ("overview", "content_weeks")),
    ("overview", "followers_chart", ("charts", "followers_daily")),
    ("site", "section", ("site",)),
    ("apify", "section", ("apify",)),
    ("health", "rows", ("health",)),
    ("metrics", "card", ("cards", "m_stars")),
    ("connect", "section", ("connect",)),
]


@pytest.mark.parametrize("module, fn, path", FAILURES, ids=[f"{m}.{f}" for m, f, _ in FAILURES])
def test_any_block_failure_is_an_error_tile_only_in_its_place(ctx_all, monkeypatch, module, fn, path):
    ctx = _with_metric(ctx_all)
    normal = render.build(ctx)
    monkeypatch.setattr(MODULES[module], fn, lambda *a, **k: 1 / 0)
    data = json.loads(json.dumps(render.build(ctx), ensure_ascii=False, allow_nan=False))
    assert list(data) == KEYS and _errors(data) == [path]
    tile = _at(data, path)
    assert tile["error"].startswith("ZeroDivisionError")
    _at(normal, path[:-1])[path[-1]] = tile
    assert data == json.loads(json.dumps(normal, ensure_ascii=False))     # the rest is as without the failure


@pytest.mark.parametrize("platform", PLATFORMS)
def test_failed_followers_series_keeps_card_without_audience(ctx_all, monkeypatch, platform):
    """A failed followers series is not an error tile: the card is built from an empty series ("no data"), the
    platform is out of the total audience and named in skipped_total, and its line on the shared chart is empty."""
    monkeypatch.setattr(MODULES[platform], "followers_daily", lambda c: 1 / 0)
    data = render.build(ctx_all)
    card = data["cards"][platform]
    assert "error" not in card and card["audience"] is None and _errors(data) == []
    assert data["overview"]["audience"]["skipped_total"] == [platform]
    assert all(v is None for _, v in data["charts"]["followers_daily"][platform])


# --- enabled sources only ---

def test_single_platform_page(ctx_all):
    """One platform is enabled: order, cards, posts, colors, charts and posting activity hold only it; site and
    apify are null; health rows are its jobs only."""
    ctx = make_ctx(ctx_all.data_dir, sources={"telegram": {"channel": "example_channel"}})
    data = render.build(ctx)
    assert data["order"] == list(data["cards"]) == list(data["posts"]) == list(data["colors"]) == ["telegram"]
    assert list(data["charts"]) == ["followers_daily", "telegram_joined_left"]
    assert list(data["charts"]["followers_daily"]) == ["telegram"]
    assert list(data["overview"]["content_weeks"]["series"]) == ["telegram"]
    assert data["overview"]["audience"]["total"] == 596
    assert data["site"] is None and data["apify"] is None
    assert [r["key"] for r in data["health"]] == ["telegram", "telegram-stats"]
    assert _errors(data) == []


def test_no_sources_page(tmp_path):
    """No sources at all: empty sections, not an exception and not error tiles."""
    data = render.build(_ctx(tmp_path, sources={}))
    assert list(data) == KEYS
    assert data["order"] == [] and data["cards"] == {} and data["posts"] == {} and data["colors"] == {}
    assert data["charts"] == {"followers_daily": {}}
    assert data["overview"]["audience"]["total"] == 0 and data["overview"]["content_weeks"]["series"] == {}
    assert data["site"] is None and data["apify"] is None and data["health"] == []
    assert _errors(data) == []


def test_only_metric_page(ctx_all):
    """Only a custom metric: its card is the only one in order; posts, overview and charts do not have it."""
    data = render.build(_with_metric(ctx_all, sources={}))
    assert data["order"] == list(data["cards"]) == list(data["colors"]) == ["m_stars"]
    card = data["cards"]["m_stars"]
    assert (card["kind"], card["title"], card["audience_label"], card["audience"]) == ("metric", "Stars", "stars", 47)
    assert card["delta"] == {"7": 7, "30": None, "90": None}
    assert data["posts"] == {} and data["charts"] == {"followers_daily": {}}
    assert data["overview"]["audience"]["total"] == 0 and data["overview"]["content_weeks"]["series"] == {}
    assert data["site"] is None and data["apify"] is None
    assert [(r["key"], r["title"]) for r in data["health"]] == [("metric-stars", "Stars")]


def test_metrics_go_after_platforms(ctx_all):
    data = render.build(_with_metric(ctx_all))
    assert data["order"] == [*PLATFORMS, "m_stars"]
    assert list(data["cards"]) == list(data["colors"]) == data["order"]
    assert "m_stars" not in data["posts"] and "m_stars" not in data["charts"]["followers_daily"]
    assert [r["key"] for r in data["health"]] == JOB_KEYS + ["metric-stars"]


@pytest.mark.parametrize("off", ["site", "linkedin"])
def test_site_and_apify_are_null_when_their_source_is_off(ctx_all, off):
    """site is null without [sources.site]; apify without LinkedIn (Apify is its scraper), even with snapshots."""
    sources = {name: table for name, table in SOURCES.items() if name != off}
    data = render.build(make_ctx(ctx_all.data_dir, sources=sources))
    assert data[{"site": "site", "linkedin": "apify"}[off]] is None
    assert off not in data["order"]
    other = {"site": "apify", "linkedin": "site"}[off]
    assert isinstance(data[other], dict) and "error" not in data[other]


def test_disabled_source_is_nowhere_even_with_snapshots(ctx_all):
    """A disabled platform's snapshots are in the folder, yet the page and health do not show it: only the offer
    to connect it."""
    sources = {name: table for name, table in SOURCES.items() if name != "instagram"}
    data = render.build(make_ctx(ctx_all.data_dir, sources=sources))
    assert [i["key"] for i in data["connect"]["items"] if i["key"] != "metrics"] == ["instagram"]
    blob = json.dumps({k: v for k, v in data.items() if k not in ("ui", "connect")}, ensure_ascii=False)
    assert "instagram" not in blob and "Instagram" not in blob


# --- render.main ---

def _config_file(tmp_path, body: str):
    path = tmp_path / "config.toml"
    path.write_text(body, encoding="utf-8")
    return path


def test_main_renders_page_by_config(tmp_path):
    path = _config_file(tmp_path, 'title = "Test page"\nutc_offset_hours = 3\n'
                                  '[paths]\ndata = "d"\nout = "o"\n'
                                  '[sources.telegram]\nchannel = "example_channel"\n')
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "telegram.jsonl").write_text(json.dumps(
        {"v": 1, "source": "telegram", "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
         "data": {"participants": 10}, "errors": {}}) + "\n", encoding="utf-8")
    assert render.main(["--config", str(path)]) == 0
    out = tmp_path / "o"
    assert {p.name for p in out.iterdir()} == WEB_FILES | {"data.json", "health.json"}
    data = json.loads((out / "data.json").read_text(encoding="utf-8"))
    assert data["ui"] == {"title": "Test page", "utc_offset_hours": 3.0, "windows": list(WINDOWS),
                          "language": "en", "strings": {}, "plurals": {}}
    assert data["order"] == ["telegram"] and data["cards"]["telegram"]["audience"] == 10
    rows = json.loads((out / "health.json").read_text(encoding="utf-8"))["sources"]
    assert [(r["key"], r["status"]) for r in rows] == [("telegram", "ok"), ("telegram-stats", "missing")]


def test_main_rejects_bad_arguments_and_missing_config(tmp_path, capsys):
    assert render.main(["--bad"]) == 2
    assert "usage" in capsys.readouterr().err
    assert render.main(["--config", str(tmp_path / "nope.toml")]) == 2
    assert "no config file" in capsys.readouterr().err
    path = _config_file(tmp_path, '[sources.myspace]\n')
    assert render.main(["--config", str(path)]) == 2
    assert "unknown sources: myspace" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


# --- partial failures and bad timestamps in health ---

@pytest.mark.parametrize("label, reason", [(1760875800, "TypeError"), ("yesterday", "ValueError"),
                                           ("9999-12-31T23:59:59-23:59", "OverflowError")])
def test_bad_label_breaks_only_its_row(tmp_path, label, reason):
    ctx = _ctx(tmp_path)
    for key in JOB_KEYS:
        _snap(ctx, key, (NOW - timedelta(hours=1)).isoformat())
    with open(ctx.data_dir / "telegram.jsonl", "a", encoding="utf-8") as f:
        f.write("garbage line {\n" + json.dumps({"v": 1, "captured_at": label, "data": {}}) + "\n")
    rows = health.rows(ctx)
    assert [r["key"] for r in rows] == JOB_KEYS
    bad = next(r for r in rows if r["key"] == "telegram")
    assert bad["status"] == "missing" and bad["captured_at"] is None and bad["age_h"] is None
    assert bad["last_error"] == f"cannot parse the snapshot: {reason}"     # the exception type, no values
    rest = [r for r in rows if r["key"] != "telegram"]
    assert all(r["status"] == "ok" and r["last_error"] is None for r in rest)
    assert isinstance(render.build(ctx)["health"], list)


@pytest.mark.parametrize("token, left", [
    # a user token lives ~60 days itself and its data access ~90: warn by the first expiry
    ({"expires_at": "2026-10-24T10:00:00+00:00", "data_access_expires_at": "2026-12-05T10:00:00+00:00"}, 5),
    ({"expires_at": "2026-12-05T10:00:00+00:00", "data_access_expires_at": "2026-10-24T10:00:00+00:00"}, 5),
    ({"expires_at": None, "data_access_expires_at": "2026-12-05T10:00:00+00:00"}, 47),   # a page token: never expires
    ({"expires_at": "2026-10-18T10:00:00+00:00", "data_access_expires_at": None}, -1),   # already expired
    ({"expires_at": None, "data_access_expires_at": None}, None),
])
def test_instagram_token_days_left_by_earliest_expiry(tmp_path, token, left):
    ctx = _ctx(tmp_path)
    _snap(ctx, "instagram-daily", NOW.isoformat(), {"token": token})
    rows = {r["key"]: r for r in health.rows(ctx)}
    assert rows["instagram-daily"]["token_days_left"] == left


@pytest.mark.parametrize("data, token, left", [
    # the data came after the data access date: the date did not stop access
    ({"reach_daily": {"2026-10-18": 5}}, {"expires_at": None, "data_access_expires_at": "2026-10-09T10:00:00+00:00"}, None),
    ({"totals": {"7": {"views": 1}}}, {"expires_at": None, "data_access_expires_at": "2026-10-09T10:00:00+00:00"}, None),
    # the other date is still ahead: it counts
    ({"reach_daily": {"2026-10-18": 5}}, {"expires_at": "2026-10-24T10:00:00+00:00",
                                          "data_access_expires_at": "2026-10-09T10:00:00+00:00"}, 5),
    # only the token part came: access is really over
    ({"reach_daily": None, "totals": {"7": None}}, {"expires_at": None, "data_access_expires_at": "2026-10-09T10:00:00+00:00"}, -10),
])
def test_token_expiry_disproved_by_later_data_is_skipped(tmp_path, data, token, left):
    ctx = _ctx(tmp_path)
    _snap(ctx, "instagram-daily", NOW.isoformat(), {**data, "token": token})
    rows = {r["key"]: r for r in health.rows(ctx)}
    assert rows["instagram-daily"]["token_days_left"] == left


def test_token_that_expired_after_the_last_snapshot_is_expired(tmp_path):
    ctx = _ctx(tmp_path)
    _snap(ctx, "threads", (NOW - timedelta(days=3)).isoformat(),
          {"followers": 10, "token_expires_at": (NOW - timedelta(days=1)).isoformat()})
    rows = {r["key"]: r for r in health.rows(ctx)}
    assert rows["threads"]["token_days_left"] == -1


def test_unparsable_token_expiry_is_null_not_a_crash(tmp_path):
    ctx = _ctx(tmp_path)
    _snap(ctx, "threads", NOW.isoformat(), {"token_expires_at": "soon"})
    _snap(ctx, "instagram-daily", NOW.isoformat(), {"token": {"data_access_expires_at": 1767225600}})
    rows = {r["key"]: r for r in health.rows(ctx)}
    assert rows["threads"]["token_days_left"] is None and rows["threads"]["status"] == "ok"
    assert rows["instagram-daily"]["token_days_left"] is None and rows["instagram-daily"]["status"] == "ok"


def test_health_partial_comes_from_errors_of_latest_snapshot(tmp_path):
    ctx = _ctx(tmp_path)
    with open(ctx.data_dir / "instagram-daily.jsonl", "a", encoding="utf-8") as f:
        for captured, errors in ((NOW - timedelta(hours=25), {"reach_daily": "an old error"}),
                                 (NOW - timedelta(hours=1), {"stories": "HTTPError HTTP 400: too few viewers",
                                                            "totals.7": "x" * 200, "bad": None})):
            f.write(json.dumps({"v": 1, "source": "instagram-daily", "captured_at": captured.isoformat(),
                                "data": {}, "errors": errors}, ensure_ascii=False) + "\n")
    _snap(ctx, "telegram", NOW.isoformat())                                   # errors: {} -> null
    _snap(ctx, "threads", NOW.isoformat())
    rows = {r["key"]: r for r in health.rows(ctx)}
    assert rows["instagram-daily"]["partial"] == {"stories": "HTTPError HTTP 400: too few viewers",
                                                  "totals.7": "x" * 120}
    assert rows["instagram-daily"]["status"] == "ok"                          # a partial error keeps the status
    assert rows["telegram"]["partial"] is None and rows["threads"]["partial"] is None
    assert rows["youtube"]["partial"] is None                                 # no snapshot


def test_health_rows_on_all_fixtures(ctx_all):
    rows = {r["key"]: r for r in render.build(ctx_all)["health"]}
    assert list(rows) == JOB_KEYS and all(r["status"] == "ok" for r in rows.values())
    assert rows["youtube"]["last_error"] == "HTTPError HTTP 403: quota"       # the run failed, the last snapshot is fresh
    assert rows["threads"]["token_days_left"] == 60 and rows["instagram-daily"]["token_days_left"] == 47
    assert rows["telegram"]["captured_at"] == "2026-10-19T11:30:05+00:00" and rows["telegram"]["age_h"] == 1.0


# --- the "views" mode of a card (blocks.views_part) ---

def _days(start: str, values) -> dict:
    """A daily series without gaps from the date start."""
    first = datetime.fromisoformat(start)
    return {(first + timedelta(days=i)).date().isoformat(): v for i, v in enumerate(values)}


def test_card_base_has_no_views_mode_by_default():
    assert blocks.card_base("LinkedIn", "@h", {}, "2026-10-19")["views"] is None


def _posted(*stamps: str) -> list:
    """A list of posts (time, post), newest first, as the platforms' _posts give it."""
    times = sorted((datetime.fromisoformat(s) for s in stamps), reverse=True)
    return [(t, {}) for t in times]


def test_post_streak_counts_own_days_in_a_row_from_today():
    # 17 Oct 17:30 UTC = 18 Oct 00:30 local (UTC+7): the day boundary follows the local zone, not UTC
    posts = _posted("2026-10-19T03:00:00+00:00", "2026-10-19T01:00:00+00:00",   # two posts on one day count as one
                    "2026-10-17T17:30:00+00:00", "2026-10-16T10:00:00+00:00")
    assert blocks.post_streak(posts, "2026-10-19") == 2                       # 19 and 18 Oct; 17 Oct without a post
    assert blocks.post_streak(posts, "2026-10-20") == 2                       # none today yet: yesterday's streak lives
    assert blocks.post_streak(posts, "2026-10-21") == 0                       # yesterday is empty: the streak is broken


def test_post_streak_broken_after_a_day_without_post_and_unknown_is_none():
    assert blocks.post_streak(_posted("2026-10-17T05:00:00+00:00"), "2026-10-19") == 0   # yesterday and today are empty
    assert blocks.post_streak(_posted("2026-10-21T05:00:00+00:00"), "2026-10-19") == 0   # a "future" post: not counted
    assert blocks.post_streak(None, "2026-10-19") is None and blocks.post_streak([], "2026-10-19") is None


def test_build_every_card_has_streak_next_to_days_since_post(ctx_all):
    data = render.build(ctx_all)
    for p in data["order"]:
        c = data["cards"][p]
        assert "streak" in c, p
        assert (c["streak"] is None) == (c["days_since_post"] is None), (p, c["streak"], c["days_since_post"])
        if c["days_since_post"] is not None and c["days_since_post"] > 1:
            assert c["streak"] == 0, p


def test_views_part_drops_partial_last_day_and_compares_whole_windows():
    # 5–18 Oct are whole, 19 Oct is today and partial: the windows end on 18 Oct
    v = blocks.views_part("views", _days("2026-10-05", [10] * 7 + [20] * 7 + [3]), "2026-10-19")
    assert v["label"] == "views" and v["end"] == "2026-10-18"
    assert v["total"] == {"7": 140, "30": 210, "90": 210}     # 30 and 90 days: the sum of known days, as window_sum
    assert v["change"] == {"7": 1.0, "30": None, "90": None}  # no previous 30 and 90 days in the series: no comparison
    assert v["days"] == [["2026-10-17", 20], ["2026-10-18", 20]]
    assert len(v["spark"]) == SPARK_DAYS and v["spark"][-1] == ["2026-10-18", 20]
    assert v["spark"][0] == [series.date_add("2026-10-18", 1 - SPARK_DAYS), None]


def test_views_part_end_is_day_before_last_never_today_and_explicit_end_wins():
    stale = _days("2026-10-01", [5] * 10)                     # up to 10 Oct: windows end on 9 Oct, long ago as it is
    assert blocks.views_part("views", stale, "2026-10-19")["end"] == "2026-10-09"
    ahead = _days("2026-10-01", [5] * 20)                     # a "future" day (source's zone): still yesterday
    assert blocks.views_part("views", ahead, "2026-10-19")["end"] == "2026-10-18"
    assert blocks.views_part("views", ahead, "2026-10-19", "2026-10-16")["end"] == "2026-10-16"   # YouTube


def test_views_part_change_needs_whole_windows_and_positive_past():
    gap = _days("2026-10-04", [10] * 15)                      # up to 18 Oct -> windows end on 17 Oct
    del gap["2026-10-06"]                                     # a hole in the previous window
    v = blocks.views_part("views", gap, "2026-10-19")
    assert v["total"]["7"] == 70 and v["change"]["7"] is None
    zero = _days("2026-10-04", [0] * 7 + [10] * 8)
    assert blocks.views_part("views", zero, "2026-10-19")["change"]["7"] is None   # vs zero: no percentage
    down = _days("2026-10-04", [20] * 7 + [10] * 8)
    assert blocks.views_part("views", down, "2026-10-19")["change"]["7"] == -0.5
    long = _days("2026-04-01", [10] * 90 + [20] * 110)       # 1 Apr–17 Oct: the previous 90 days are in the series
    v = blocks.views_part("views", long, "2026-10-19")
    # windows end on 16 Oct: 90 days from 19 Jul at 20; the previous 90 (20 Apr–18 Jul): 71 days at 10 and 19 at 20
    assert v["end"] == "2026-10-16" and v["total"]["90"] == 1800 and v["change"]["90"] == round(1800 / 1090 - 1, 4)


def test_views_part_totals_replace_sum_and_nothing_known_is_none():
    v = blocks.views_part("reach", _days("2026-10-12", [100] * 7), "2026-10-19",
                          totals={"7": (300, 200), "30": (900, None), "90": (None, None)})
    assert v["total"] == {"7": 300, "30": 900, "90": None} and v["change"] == {"7": 0.5, "30": None, "90": None}
    assert v["days"] == [["2026-10-16", 100], ["2026-10-17", 100]]
    assert blocks.views_part("views", {}, "2026-10-19") is None
    junk = {"yesterday": 5, "2026-10-18": None, "2026-10-17": True}
    assert blocks.views_part("reach", junk, "2026-10-19", totals={w: (None, 10) for w in WINDOWS}) is None
    only = blocks.views_part("reach", {}, "2026-10-19", totals={"7": (300, None)})
    assert only["end"] == "2026-10-18" and only["total"] == {"7": 300, "30": None, "90": None}
    assert only["days"] == [["2026-10-17", None], ["2026-10-18", None]]


def test_build_views_mode_on_every_card_but_linkedin_and_bluesky(ctx_all):
    cards = render.build(ctx_all)["cards"]
    labels = {p: (cards[p].get("views") or {}).get("label") for p in PLATFORMS}
    assert labels == {"threads": "views", "telegram": "views", "linkedin": None, "instagram": "reach",
                      "youtube": "views", "bluesky": None, "habr": "views"}, labels
    assert all(list(cards[p]["views"]["total"]) == list(WINDOWS) for p in PLATFORMS if labels[p])
