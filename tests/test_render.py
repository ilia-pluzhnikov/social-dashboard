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
from socialdash.blocks import (SPARK_DAYS, WINDOWS, apify, habr, health, instagram, linkedin, metrics, overview, site,
                               telegram, threads, youtube)
from socialdash.config import PLATFORMS
from socialdash.ctx import Ctx

# порядок ключей data.json и charts — по контракту (docs/architecture.md); site и apify — разделы не площадок
KEYS = ["generated_at", "today", "ui", "order", "colors", "cards", "overview", "charts", "posts", "site", "apify",
        "health"]
CHARTS = ["followers_daily", "threads_weekly", "telegram_joined_left", "instagram_reach"]
# задания всех источников в порядке jobs.JOBS — строки здоровья идут так же
JOB_KEYS = ["threads", "threads-posts", "telegram", "telegram-stats", "linkedin", "linkedin-posts", "apify",
            "instagram", "instagram-daily", "youtube", "habr", "ga4"]
TOTAL = 204 + 596 + 812 + 1234 + 24 + 124       # аудитория всего на фикстуре all
# своя метрика для сборок с [[metrics]]: команда не запускается — рендер читает только снимки
METRIC = {"key": "stars", "title": "Звёзды", "command": ["python", "-c", "print(1)"], "label": "звёзды"}
WEB_FILES = {p.name for p in render.WEB.iterdir() if p.is_file()}


def _ctx(tmp_path, **kwargs) -> Ctx:
    """Пустая папка снимков, все источники включены (или sources=…)."""
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    return make_ctx(tmp_path / "data", **kwargs)


def _snap(ctx, key, captured_at, data=None, errors=None):
    append_snapshot(ctx, key, captured_at, data or {}, errors)


def _with_metric(ctx: Ctx, sources: dict | None = None) -> Ctx:
    """Тот же data_dir плюс своя метрика METRIC и неделя её снимков; sources — как в make_ctx."""
    ctx = make_ctx(ctx.data_dir, sources=sources, metrics=[METRIC])
    for captured, value in (("2026-10-11T17:45:00+00:00", 40), ("2026-10-18T17:45:00+00:00", 47)):
        _snap(ctx, "metric-stars", captured, {"value": value})
    return ctx


def _errors(value, path=()):
    """Пути всех плиток {"error"} в структуре data.json (обход вглубь)."""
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
    assert rows["threads"]["status"] == "ok" and rows["threads"]["threshold_h"] == 26   # 25,9 ч — ещё в пороге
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
    # сегодняшнего суточного снимка ещё нет: последний шаг кончается вчера, а не «сегодня — нет данных»
    ({"2026-10-16": 590, "2026-10-17": 593, "2026-10-18": 597}, "2026-10-18", 4, 3),
    ({"2026-10-17": 590, "2026-10-19": 597}, "2026-10-19", None, None),        # пропуск — шага нет
    ({"2026-10-18": 593, "2026-10-19": 597}, "2026-10-19", 4, None),
    ({"2026-10-09": 580, "2026-10-10": 590}, None, None, None),                # ряд устарел
    ({}, None, None, None),
])
def test_daily_cadence_today_and_yesterday_are_last_two_daily_steps(daily, step_end, today, yesterday):
    """Суточный снимок снят в начале своих суток: close(сегодня) − close(вчера) — рост за вчера. Карточка
    суточного ряда отдаёт два последних суточных шага и день, которым кончается последний (step_end)."""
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
    """cadence карточки площадки берётся из плана задания с ключом, равным её имени: оно должно быть."""
    for platform in render.PLATFORM_BLOCKS:
        assert jobs.BY_KEY[platform].source == platform, platform


def test_build_cadence_follows_plan_of_the_job_behind_audience(ctx_all):
    """Почасовые ряды (Telegram, профиль Instagram, метрика с plan = "hourly") — сегодня и вчера своих суток;
    суточные — последние два суточных шага с днём конца. Снимки метрик — в 00:45 своих суток 16–18.10,
    сегодня (19.10) суточного снимка ещё нет."""
    hourly = {**METRIC, "key": "often", "title": "Часто", "plan": "hourly"}
    ctx = make_ctx(ctx_all.data_dir, metrics=[METRIC, hourly])
    for key in ("metric-stars", "metric-often"):
        for captured, value in (("2026-10-15T17:45:00+00:00", 40), ("2026-10-16T17:45:00+00:00", 43),
                                ("2026-10-17T17:45:00+00:00", 47)):
            _snap(ctx, key, captured, {"value": value})
    cards = render.build(ctx)["cards"]
    assert {key: card["cadence"] for key, card in cards.items()} == {
        "threads": "daily", "telegram": "hourly", "linkedin": "daily", "instagram": "hourly", "youtube": "daily",
        "habr": "daily", "m_stars": "daily", "m_often": "hourly"}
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
    """Рендер пишет только страницу: web/*, data.json и health.json в папке страницы. Снимки, status.json и
    прочие файлы папки данных не трогаются, рядом ничего не появляется."""
    before = {p.name: p.read_bytes() for p in ctx_all.data_dir.iterdir()}
    out = tmp_path / "out"
    render.run(ctx_all, out)
    assert {p.name for p in out.iterdir()} == WEB_FILES | {"data.json", "health.json"}
    assert {p.name: p.read_bytes() for p in ctx_all.data_dir.iterdir()} == before


def test_ctx_from_config_today_by_offset_and_latest(tmp_path):
    config = make_config(tmp_path, paths={"data": "d", "out": "o"})
    assert (config.data_dir, config.out_dir) == ((tmp_path / "d").resolve(), (tmp_path / "o").resolve())
    ctx = Ctx.from_config(config, datetime(2026, 10, 19, 18, 0, tzinfo=timezone.utc))   # 01:00 своих суток 20.10
    assert ctx.data_dir == config.data_dir and ctx.today == "2026-10-20"
    ctx.data_dir.mkdir()
    _snap(ctx, "telegram", NOW.isoformat(), {"participants": 596})
    with open(ctx.data_dir / "telegram.jsonl", "a", encoding="utf-8") as f:
        f.write('{"v": 1, "source": "telegram", "captured_at": "2026-10-19T12:40:00+00:00"}\n')
    assert ctx.latest("telegram")["data"] == {"participants": 596}   # строка без data пропущена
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
    assert rows["instagram"]["last_error"] is None                # снимок есть, прогон не жаловался
    assert rows["instagram-daily"]["token_days_left"] == 47     # 19.10 → 05.12
    assert rows["threads"]["token_days_left"] == 14             # 19.10 → 02.11
    assert rows["instagram"]["token_days_left"] is None
    assert rows["instagram"]["age_h"] == 0.0 and rows["instagram"]["threshold_h"] == 26


def test_missing_row_and_empty_card_say_what_is_lacking(tmp_path):
    """Снимков нет и прогон не жаловался — строка здоровья и карточка говорят, чего не хватает для запуска
    (тот же текст, что раннер запишет в status.json); ошибка прогона из status.json важнее."""
    ctx = _ctx(tmp_path, sources={"telegram": {"channel": "example_channel"}, "habr": {}})
    (ctx.data_dir / "status.json").write_text(json.dumps({"telegram": {
        "last_ok": None, "last_error": "сессия Telegram не авторизована", "last_error_at": NOW.isoformat()}}),
        encoding="utf-8")
    data = render.build(ctx)
    rows = {r["key"]: r for r in data["health"]}
    assert rows["telegram"]["last_error"] == "сессия Telegram не авторизована"
    assert rows["telegram-stats"]["last_error"] == "нет файлов в папке секретов: telegram.json, telegram.session"
    assert rows["habr"]["last_error"] == "в конфиге не задано: sources.habr.login"
    assert all(r["status"] == "missing" for r in rows.values())
    assert data["cards"]["telegram"]["notes"] == [
        "снимков ещё нет: нет файлов в папке секретов: telegram.json, telegram.session"]
    assert data["cards"]["habr"]["notes"] == ["снимков ещё нет: в конфиге не задано: sources.habr.login"]
    ctx.config.secrets_dir.mkdir()
    for name in ("telegram.json", "telegram.session"):
        (ctx.config.secrets_dir / name).write_text("не читается", encoding="utf-8")
    data = render.build(make_ctx(ctx.data_dir, sources={"telegram": {"channel": "example_channel"}}))
    assert data["cards"]["telegram"]["notes"] == [f"{render.NO_SNAPSHOTS} — {render.FIRST_RUN}"]
    # не «запустите python run.py»: голый python — не тот, что в .venv, а прогон идёт по расписанию сам
    assert "python" not in render.FIRST_RUN and "run.py" in render.FIRST_RUN
    assert {r["key"]: r["last_error"] for r in data["health"]}["telegram-stats"] is None
    _snap(ctx, "telegram", NOW.isoformat(), {"participants": 5})           # снимок есть — заметки нет
    data = render.build(make_ctx(ctx.data_dir, sources={"telegram": {"channel": "example_channel"}}))
    assert not any(n.startswith(render.NO_SNAPSHOTS) for n in data["cards"]["telegram"]["notes"])


def test_run_copies_web_only_when_changed(tmp_path, monkeypatch):
    web = tmp_path / "src"; web.mkdir()
    (web / "index.html").write_text("<p>v1</p>", encoding="utf-8")
    monkeypatch.setattr(render, "WEB", web)
    ctx, out = _ctx(tmp_path), tmp_path / "out"
    render.run(ctx, out)
    assert (out / "index.html").read_text(encoding="utf-8") == "<p>v1</p>"
    os.utime(out / "index.html", ns=(10**9, 10**9))     # старая метка: перезапись её сбросит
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
    # по старому generated_at видно, что дашборд перестал обновляться
    assert "error" in data["health"] and (out / "health.json").read_bytes() == before
    assert json.loads((out / "data.json").read_text(encoding="utf-8"))["health"] == data["health"]


def test_write_atomic_sets_mode_by_descriptor_not_path(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "chmod", lambda *a, **kw: pytest.fail("chmod по имени идёт за симлинком"))
    p = tmp_path / "health.json"
    render.write_atomic(p, "{}")
    if os.name == "posix":
        assert stat.S_IMODE(p.stat().st_mode) == 0o644


# --- ui: страница ничего не знает о владельце ---

def test_ui_comes_from_config(tmp_path):
    ctx = _ctx(tmp_path, title="Мои соцсети")
    data = render.build(ctx)
    assert data["ui"] == {"title": "Мои соцсети", "utc_offset_hours": 7.0, "windows": list(WINDOWS)}
    assert data["today"] == "2026-10-19" and data["generated_at"] == "2026-10-19T12:30:00+00:00"
    assert render.build(_ctx(tmp_path / "x", sources={}))["ui"]["title"] == "Мой дашборд"   # по умолчанию


# --- блок Threads в сборке ---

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
    assert [m["label"] for m in post["metrics"]] == ["просмотры", "взаимодействия", "на 1000 просмотров"]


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


# --- полная сборка на фикстуре all ---

def test_full_build_on_fixtures_has_no_pii_and_no_secrets(ctx_all, tmp_path):
    """В сырые снимки подложены чужие данные (conftest, ctx_all): в data.json и health.json их нет."""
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
    # битый снимок дошёл до telegram — площадка беднеет, но карточка плиткой ошибки не становится;
    # постов без снимка с постами — «неизвестно» (плитка), а не «постов нет» ([])
    assert data["overview"]["content_weeks"]["series"]["telegram"] == [None] * overview.CONTENT_WEEKS
    assert "error" not in data["cards"]["telegram"] and data["posts"]["telegram"] == {"error": "нет снимка с постами"}


@pytest.mark.parametrize("fn, section", [("card", "cards"), ("recent_posts", "posts")])
def test_crashing_platform_block_becomes_error_tile_only_there(ctx_all, monkeypatch, fn, section):
    """Исключение в блоке площадки — плитка {"error"} ровно на её месте; остальные карточки,
    посты, аудитория и здоровье строятся."""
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
    """Фикстура all собрана целиком: нигде в data.json нет плитки ошибки, всё сериализуется в строгий JSON,
    у каждой карточки — свежесть и ровно окна WINDOWS, у каждой строки здоровья — ok."""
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
    """Последняя точка 10 суток назад — дельты всех окон None, а не 0 («рост 0») и не рост за другой срок."""
    c = blocks.card_base("YouTube", "@h", {"2026-09-01": 20, "2026-10-09": 24}, "2026-10-19")
    assert c["audience"] == 24 and c["delta"] == {"7": None, "30": None, "90": None}


def test_card_base_delta_skips_windows_whose_start_is_a_gap():
    """Ноутбук спал 9 суток: «+N за 7 дней» не берёт рост за 10 суток, а окно, начало которого
    снято, считается."""
    daily = {"2026-07-21": 500, "2026-09-19": 560, "2026-10-09": 590, "2026-10-18": 599, "2026-10-19": 600}
    c = blocks.card_base("Telegram", "@h", daily, "2026-10-19")
    assert c["delta"] == {"7": None, "30": 40, "90": 100}


@pytest.mark.parametrize("daily, today, days, hint", [
    ({"2026-07-21": 500, "2026-10-12": 590, "2026-10-19": 600}, "2026-10-19", 7, None),       # прирост известен
    ({"2026-07-21": 500, "2026-10-19": 600}, "2026-10-19", 7, "нет снимка за 12.10"),         # пропуск на границе
    ({"2026-10-18": 599}, "2026-10-19", 90, None),           # история моложе окна — подсказка блока, не эта
    ({"2026-09-01": 20, "2026-10-09": 24}, "2026-10-19", 30, "последний снимок — 09.10"),     # ряд устарел
    ({"2026-10-12": 1, "2026-10-19": 2, "2026-10-25": 3}, "2026-10-19", 7, None),              # точка из будущего
    ({}, "2026-10-19", 7, None),
])
def test_delta_gap_explains_unknown_growth(daily, today, days, hint):
    assert blocks.delta_gap(daily, today, days) == hint


def test_earliest_time_is_the_first_of_known_expiries():
    """Токен Meta умирает по первому из сроков; null — «никогда», мусор пропускается."""
    first = blocks.earliest_time("2026-12-20T00:00:00+00:00", None, "2026-11-01T00:00:00+00:00", "не дата", 7)
    assert first.isoformat() == "2026-11-01T00:00:00+00:00"
    assert blocks.earliest_time(None, "") is None


# --- устойчивость: сбой любого блока — плитка ошибки только на его месте ---

MODULES = {"threads": threads, "telegram": telegram, "linkedin": linkedin, "instagram": instagram,
           "youtube": youtube, "habr": habr, "overview": overview, "site": site, "apify": apify, "health": health,
           "metrics": metrics}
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
    assert data == json.loads(json.dumps(normal, ensure_ascii=False))     # остальное — как без сбоя


@pytest.mark.parametrize("platform", PLATFORMS)
def test_failed_followers_series_keeps_card_without_audience(ctx_all, monkeypatch, platform):
    """Сбой ряда подписчиков — не плитка ошибки: карточка строится из пустого ряда («нет данных»), площадка —
    вне «аудитории всего» и названа в skipped_total, её линия на общем графике — пустая."""
    monkeypatch.setattr(MODULES[platform], "followers_daily", lambda c: 1 / 0)
    data = render.build(ctx_all)
    card = data["cards"][platform]
    assert "error" not in card and card["audience"] is None and _errors(data) == []
    assert data["overview"]["audience"]["skipped_total"] == [platform]
    assert all(v is None for _, v in data["charts"]["followers_daily"][platform])


# --- только включённые источники ---

def test_single_platform_page(ctx_all):
    """Включена одна площадка: в order, cards, posts, colors, графиках и выходе контента — только она; site и
    apify — null; строки здоровья — только её задания."""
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
    """Ни одного источника: пустые разделы, а не исключение и не плитки ошибки."""
    data = render.build(_ctx(tmp_path, sources={}))
    assert list(data) == KEYS
    assert data["order"] == [] and data["cards"] == {} and data["posts"] == {} and data["colors"] == {}
    assert data["charts"] == {"followers_daily": {}}
    assert data["overview"]["audience"]["total"] == 0 and data["overview"]["content_weeks"]["series"] == {}
    assert data["site"] is None and data["apify"] is None and data["health"] == []
    assert _errors(data) == []


def test_only_metric_page(ctx_all):
    """Только своя метрика: её карточка — единственная в order; в posts, overview и графиках её нет."""
    data = render.build(_with_metric(ctx_all, sources={}))
    assert data["order"] == list(data["cards"]) == list(data["colors"]) == ["m_stars"]
    card = data["cards"]["m_stars"]
    assert (card["kind"], card["title"], card["audience_label"], card["audience"]) == ("metric", "Звёзды", "звёзды", 47)
    assert card["delta"] == {"7": 7, "30": None, "90": None}
    assert data["posts"] == {} and data["charts"] == {"followers_daily": {}}
    assert data["overview"]["audience"]["total"] == 0 and data["overview"]["content_weeks"]["series"] == {}
    assert data["site"] is None and data["apify"] is None
    assert [(r["key"], r["title"]) for r in data["health"]] == [("metric-stars", "Звёзды")]


def test_metrics_go_after_platforms(ctx_all):
    data = render.build(_with_metric(ctx_all))
    assert data["order"] == [*PLATFORMS, "m_stars"]
    assert list(data["cards"]) == list(data["colors"]) == data["order"]
    assert "m_stars" not in data["posts"] and "m_stars" not in data["charts"]["followers_daily"]
    assert [r["key"] for r in data["health"]] == JOB_KEYS + ["metric-stars"]


@pytest.mark.parametrize("off", ["site", "linkedin"])
def test_site_and_apify_are_null_when_their_source_is_off(ctx_all, off):
    """site — null без [sources.site]; apify — null без LinkedIn (Apify — его скрейпер), даже если снимки лежат."""
    sources = {name: table for name, table in SOURCES.items() if name != off}
    data = render.build(make_ctx(ctx_all.data_dir, sources=sources))
    assert data[{"site": "site", "linkedin": "apify"}[off]] is None
    assert off not in data["order"]
    other = {"site": "apify", "linkedin": "site"}[off]
    assert isinstance(data[other], dict) and "error" not in data[other]


def test_disabled_source_is_nowhere_even_with_snapshots(ctx_all):
    """Снимки выключенной площадки лежат в папке — на странице и в здоровье её нет."""
    sources = {name: table for name, table in SOURCES.items() if name != "instagram"}
    data = render.build(make_ctx(ctx_all.data_dir, sources=sources))
    blob = json.dumps({k: v for k, v in data.items() if k != "ui"}, ensure_ascii=False)
    assert "instagram" not in blob and "Instagram" not in blob


# --- render.main ---

def _config_file(tmp_path, body: str):
    path = tmp_path / "config.toml"
    path.write_text(body, encoding="utf-8")
    return path


def test_main_renders_page_by_config(tmp_path):
    path = _config_file(tmp_path, 'title = "Тестовая страница"\nutc_offset_hours = 3\n'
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
    assert data["ui"] == {"title": "Тестовая страница", "utc_offset_hours": 3.0, "windows": list(WINDOWS)}
    assert data["order"] == ["telegram"] and data["cards"]["telegram"]["audience"] == 10
    rows = json.loads((out / "health.json").read_text(encoding="utf-8"))["sources"]
    assert [(r["key"], r["status"]) for r in rows] == [("telegram", "ok"), ("telegram-stats", "missing")]


def test_main_rejects_bad_arguments_and_missing_config(tmp_path, capsys):
    assert render.main(["--bad"]) == 2
    assert "usage" in capsys.readouterr().err
    assert render.main(["--config", str(tmp_path / "nope.toml")]) == 2
    assert "нет файла конфига" in capsys.readouterr().err
    path = _config_file(tmp_path, '[sources.myspace]\n')
    assert render.main(["--config", str(path)]) == 2
    assert "неизвестные источники: myspace" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


# --- частичные отказы и кривые метки в здоровье ---

@pytest.mark.parametrize("label, reason", [(1760875800, "TypeError"), ("вчера", "ValueError"),
                                           ("9999-12-31T23:59:59-23:59", "OverflowError")])
def test_bad_label_breaks_only_its_row(tmp_path, label, reason):
    ctx = _ctx(tmp_path)
    for key in JOB_KEYS:
        _snap(ctx, key, (NOW - timedelta(hours=1)).isoformat())
    with open(ctx.data_dir / "telegram.jsonl", "a", encoding="utf-8") as f:
        f.write("мусорная строка {\n" + json.dumps({"v": 1, "captured_at": label, "data": {}}) + "\n")
    rows = health.rows(ctx)
    assert [r["key"] for r in rows] == JOB_KEYS
    bad = next(r for r in rows if r["key"] == "telegram")
    assert bad["status"] == "missing" and bad["captured_at"] is None and bad["age_h"] is None
    assert bad["last_error"] == f"не разобрать снимок: {reason}"     # тип исключения, без значений
    rest = [r for r in rows if r["key"] != "telegram"]
    assert all(r["status"] == "ok" and r["last_error"] is None for r in rest)
    assert isinstance(render.build(ctx)["health"], list)


@pytest.mark.parametrize("token, left", [
    # пользовательский токен: сам живёт ~60 суток, доступ к данным ~90 — предупреждать по первому сроку
    ({"expires_at": "2026-10-24T10:00:00+00:00", "data_access_expires_at": "2026-12-05T10:00:00+00:00"}, 5),
    ({"expires_at": "2026-12-05T10:00:00+00:00", "data_access_expires_at": "2026-10-24T10:00:00+00:00"}, 5),
    ({"expires_at": None, "data_access_expires_at": "2026-12-05T10:00:00+00:00"}, 47),   # бессрочный токен страницы
    ({"expires_at": "2026-10-18T10:00:00+00:00", "data_access_expires_at": None}, -1),   # уже истёк
    ({"expires_at": None, "data_access_expires_at": None}, None),
])
def test_instagram_token_days_left_by_earliest_expiry(tmp_path, token, left):
    ctx = _ctx(tmp_path)
    _snap(ctx, "instagram-daily", NOW.isoformat(), {"token": token})
    rows = {r["key"]: r for r in health.rows(ctx)}
    assert rows["instagram-daily"]["token_days_left"] == left


def test_unparsable_token_expiry_is_null_not_a_crash(tmp_path):
    ctx = _ctx(tmp_path)
    _snap(ctx, "threads", NOW.isoformat(), {"token_expires_at": "скоро"})
    _snap(ctx, "instagram-daily", NOW.isoformat(), {"token": {"data_access_expires_at": 1767225600}})
    rows = {r["key"]: r for r in health.rows(ctx)}
    assert rows["threads"]["token_days_left"] is None and rows["threads"]["status"] == "ok"
    assert rows["instagram-daily"]["token_days_left"] is None and rows["instagram-daily"]["status"] == "ok"


def test_health_partial_comes_from_errors_of_latest_snapshot(tmp_path):
    ctx = _ctx(tmp_path)
    with open(ctx.data_dir / "instagram-daily.jsonl", "a", encoding="utf-8") as f:
        for captured, errors in ((NOW - timedelta(hours=25), {"reach_daily": "старая ошибка"}),
                                 (NOW - timedelta(hours=1), {"stories": "HTTPError HTTP 400: мало зрителей",
                                                            "totals.7": "x" * 200, "bad": None})):
            f.write(json.dumps({"v": 1, "source": "instagram-daily", "captured_at": captured.isoformat(),
                                "data": {}, "errors": errors}, ensure_ascii=False) + "\n")
    _snap(ctx, "telegram", NOW.isoformat())                                   # errors: {} -> null
    _snap(ctx, "threads", NOW.isoformat())
    rows = {r["key"]: r for r in health.rows(ctx)}
    assert rows["instagram-daily"]["partial"] == {"stories": "HTTPError HTTP 400: мало зрителей",
                                                  "totals.7": "x" * 120}
    assert rows["instagram-daily"]["status"] == "ok"                          # частичная ошибка статус не меняет
    assert rows["telegram"]["partial"] is None and rows["threads"]["partial"] is None
    assert rows["youtube"]["partial"] is None                                 # снимка нет


def test_health_rows_on_all_fixtures(ctx_all):
    rows = {r["key"]: r for r in render.build(ctx_all)["health"]}
    assert list(rows) == JOB_KEYS and all(r["status"] == "ok" for r in rows.values())
    assert rows["youtube"]["last_error"] == "HTTPError HTTP 403: quota"       # прогон упал, прошлый снимок свеж
    assert rows["threads"]["token_days_left"] == 60 and rows["instagram-daily"]["token_days_left"] == 47
    assert rows["telegram"]["captured_at"] == "2026-10-19T11:30:05+00:00" and rows["telegram"]["age_h"] == 1.0


# --- режим «просмотры» карточки (blocks.views_part) ---

def _days(start: str, values) -> dict:
    """Дневной ряд подряд с даты start."""
    first = datetime.fromisoformat(start)
    return {(first + timedelta(days=i)).date().isoformat(): v for i, v in enumerate(values)}


def test_card_base_has_no_views_mode_by_default():
    assert blocks.card_base("LinkedIn", "@h", {}, "2026-10-19")["views"] is None


def _posted(*stamps: str) -> list:
    """Список постов (время, пост), новые первыми, как у _posts площадок."""
    times = sorted((datetime.fromisoformat(s) for s in stamps), reverse=True)
    return [(t, {}) for t in times]


def test_post_streak_counts_own_days_in_a_row_from_today():
    # 17.10 17:30 UTC = 18.10 00:30 своих суток (UTC+7): граница суток — по своему поясу, не по UTC
    posts = _posted("2026-10-19T03:00:00+00:00", "2026-10-19T01:00:00+00:00",   # два поста в один день — один день
                    "2026-10-17T17:30:00+00:00", "2026-10-16T10:00:00+00:00")
    assert blocks.post_streak(posts, "2026-10-19") == 2                       # 19.10 и 18.10; 17.10 без поста
    assert blocks.post_streak(posts, "2026-10-20") == 2                       # сегодня ещё нет — серия от вчера жива
    assert blocks.post_streak(posts, "2026-10-21") == 0                       # вчера пусто — серия прервана


def test_post_streak_broken_after_a_day_without_post_and_unknown_is_none():
    assert blocks.post_streak(_posted("2026-10-17T05:00:00+00:00"), "2026-10-19") == 0   # вчера и сегодня пусто
    assert blocks.post_streak(_posted("2026-10-21T05:00:00+00:00"), "2026-10-19") == 0   # пост «из будущего» не в счёт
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
    # 05.10–18.10 полные, 19.10 = сегодня — неполный: окна по 18.10
    v = blocks.views_part("просмотры", _days("2026-10-05", [10] * 7 + [20] * 7 + [3]), "2026-10-19")
    assert v["label"] == "просмотры" and v["end"] == "2026-10-18"
    assert v["total"] == {"7": 140, "30": 210, "90": 210}     # 30 и 90 суток — сумма известных дней, как window_sum
    assert v["change"] == {"7": 1.0, "30": None, "90": None}  # прошлых 30 и 90 суток в ряду нет — не сравниваем
    assert v["days"] == [["2026-10-17", 20], ["2026-10-18", 20]]
    assert len(v["spark"]) == SPARK_DAYS and v["spark"][-1] == ["2026-10-18", 20]
    assert v["spark"][0] == [series.date_add("2026-10-18", 1 - SPARK_DAYS), None]


def test_views_part_end_is_day_before_last_never_today_and_explicit_end_wins():
    stale = _days("2026-10-01", [5] * 10)                     # по 10.10: окна по 09.10, хоть это и давно
    assert blocks.views_part("просмотры", stale, "2026-10-19")["end"] == "2026-10-09"
    ahead = _days("2026-10-01", [5] * 20)                     # день «из будущего» (пояс источника) — всё равно по вчера
    assert blocks.views_part("просмотры", ahead, "2026-10-19")["end"] == "2026-10-18"
    assert blocks.views_part("просмотры", ahead, "2026-10-19", "2026-10-16")["end"] == "2026-10-16"   # YouTube


def test_views_part_change_needs_whole_windows_and_positive_past():
    gap = _days("2026-10-04", [10] * 15)                      # по 18.10 -> окна по 17.10
    del gap["2026-10-06"]                                     # дыра в прошлом окне
    v = blocks.views_part("просмотры", gap, "2026-10-19")
    assert v["total"]["7"] == 70 and v["change"]["7"] is None
    zero = _days("2026-10-04", [0] * 7 + [10] * 8)
    assert blocks.views_part("просмотры", zero, "2026-10-19")["change"]["7"] is None   # к нулю — не процент
    down = _days("2026-10-04", [20] * 7 + [10] * 8)
    assert blocks.views_part("просмотры", down, "2026-10-19")["change"]["7"] == -0.5
    long = _days("2026-04-01", [10] * 90 + [20] * 110)       # 01.04–17.10: прошлые 90 суток в ряду есть
    v = blocks.views_part("просмотры", long, "2026-10-19")
    # окна по 16.10: 90 суток с 19.07 — по 20; прошлые 90 (20.04–18.07) — 71 день по 10 и 19 по 20
    assert v["end"] == "2026-10-16" and v["total"]["90"] == 1800 and v["change"]["90"] == round(1800 / 1090 - 1, 4)


def test_views_part_totals_replace_sum_and_nothing_known_is_none():
    v = blocks.views_part("охват", _days("2026-10-12", [100] * 7), "2026-10-19",
                          totals={"7": (300, 200), "30": (900, None), "90": (None, None)})
    assert v["total"] == {"7": 300, "30": 900, "90": None} and v["change"] == {"7": 0.5, "30": None, "90": None}
    assert v["days"] == [["2026-10-16", 100], ["2026-10-17", 100]]
    assert blocks.views_part("просмотры", {}, "2026-10-19") is None
    junk = {"вчера": 5, "2026-10-18": None, "2026-10-17": True}
    assert blocks.views_part("охват", junk, "2026-10-19", totals={w: (None, 10) for w in WINDOWS}) is None
    only = blocks.views_part("охват", {}, "2026-10-19", totals={"7": (300, None)})
    assert only["end"] == "2026-10-18" and only["total"] == {"7": 300, "30": None, "90": None}
    assert only["days"] == [["2026-10-17", None], ["2026-10-18", None]]


def test_build_views_mode_on_every_card_but_linkedin(ctx_all):
    cards = render.build(ctx_all)["cards"]
    labels = {p: (cards[p].get("views") or {}).get("label") for p in PLATFORMS}
    assert labels == {"threads": "просмотры", "telegram": "просмотры", "linkedin": None, "instagram": "охват",
                      "youtube": "просмотры", "habr": "просмотры"}, labels
    assert all(list(cards[p]["views"]["total"]) == list(WINDOWS) for p in PLATFORMS if labels[p])
