# tests/test_telegram.py — сборщик collectors/telegram.py и блок socialdash/blocks/telegram.py
import asyncio
import dataclasses
import inspect
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import types
from datetime import datetime, timedelta, timezone

import pytest

import render
from conftest import (COLLECTORS, FIXTURES, NOW, TG_POSTS, append_snapshot, load_collector, make_config, make_ctx,
                      tg_stats_data)
from socialdash import blocks, jobs, series
from socialdash.blocks import SPARK_DAYS, WINDOWS, health, overview, telegram

tg = load_collector("telegram")
CHANNEL = "example_channel"          # канал из конфига тестов (conftest.SOURCES)
POST_URL = "https://t.me/example_channel/{}"


def test_parse_graph_maps_names_and_utc_dates():
    g = tg.parse_graph((FIXTURES / "telegram" / "growth_graph.json").read_text(encoding="utf-8"))
    assert g == {"Total followers": {"2026-10-15": 590, "2026-10-16": 593, "2026-10-17": 595}}

def test_collapse_albums_and_service():
    rows = [{"id": 10, "grouped_id": 7, "views": 50, "forwards": 1, "reactions": 2, "text": ""},
            {"id": 11, "grouped_id": 7, "views": 55, "forwards": 0, "reactions": 0, "text": "Подпись"},
            {"id": 12, "grouped_id": None, "views": 9, "forwards": 0, "reactions": 0, "text": ""}]
    out = tg.collapse_albums(rows)
    assert len(out) == 2 and out[0]["views"] == 55 and out[0]["text"] == "Подпись" and out[0]["id"] == 10

def test_own_count_overrides_graph_for_today(ctx_tg):
    d = telegram.followers_daily(ctx_tg)
    assert d[ctx_tg.today] == 596          # свой снимок participants=596 поверх графика

def test_blank_post_label(ctx_tg):
    assert any(p["text"] == "пост без текста" for p in telegram.recent_posts(ctx_tg))

def test_no_subscriber_names_in_snapshot_shape():
    # posts из сборщика содержат только разрешённые ключи
    assert set(tg.POST_KEYS) == {"id", "date", "views", "forwards", "reactions", "text"}


# --- чистые функции сборщика ---

def test_parse_graph_keeps_every_series_skips_nulls_and_falls_back_to_key():
    raw = json.dumps({"columns": [["x", 1792022400000, 1792108800000], ["y0", 5, None], ["y1", 2, 1]],
                      "types": {"x": "x", "y0": "line", "y1": "line"}, "names": {"y0": "Joined"}})
    assert tg.parse_graph(raw) == {"Joined": {"2026-10-15": 5}, "y1": {"2026-10-15": 2, "2026-10-16": 1}}
    two = tg.parse_graph((FIXTURES / "telegram" / "interactions_graph.json").read_text(encoding="utf-8"))
    assert set(two) == {"Views", "Shares"} and two["Views"]["2026-09-15"] == 1000


def test_parse_graph_without_x_column_raises():
    with pytest.raises(ValueError):
        tg.parse_graph(json.dumps({"columns": [["y0", 1, 2]], "names": {"y0": "Views"}}))


def test_collapse_drops_service_and_keeps_only_post_keys():
    rows = [{"id": 21, "grouped_id": 5, "date": "2026-10-17T10:00:01+00:00", "views": 40, "forwards": 2,
             "reactions": 3, "text": "  ", "service": False},
            {"id": 20, "grouped_id": 5, "date": "2026-10-17T10:00:00+00:00", "views": None, "forwards": 4,
             "reactions": 1, "text": "", "service": False},
            {"id": 19, "grouped_id": None, "date": "2026-10-16T08:00:00+00:00", "views": None, "forwards": 0,
             "reactions": 0, "text": "", "service": True},
            {"id": 18, "grouped_id": None, "date": "2026-10-15T08:00:00+00:00", "views": 7, "forwards": 0,
             "reactions": 0, "text": "Один", "service": False}]
    out = tg.collapse_albums(rows)
    assert [p["id"] for p in out] == [18, 20]                       # служебный 19 выкинут, по возрастанию id
    assert all(set(p) == set(tg.POST_KEYS) for p in out)            # ни grouped_id, ни service
    album = out[1]
    assert album == {"id": 20, "date": "2026-10-17T10:00:00+00:00", "views": 40, "forwards": 4,
                     "reactions": 3, "text": ""}                    # дата первого кадра, max без None


def _creds(tmp_path, payload) -> str:
    path = tmp_path / "telegram.json"
    path.write_text(payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8")
    return str(path)


def test_load_creds_accepts_number_or_digit_string(tmp_path):
    assert tg.load_creds(_creds(tmp_path, {"api_id": 12345, "api_hash": "placeholder"})) == (12345, "placeholder")
    assert tg.load_creds(_creds(tmp_path, {"api_id": " 12345 ", "api_hash": " placeholder "})) == (12345, "placeholder")


@pytest.mark.parametrize("payload", [{"api_id": "abc", "api_hash": "secret-hash-value"},
                                     {"api_id": 12345, "api_hash": ""},
                                     {"api_id": True, "api_hash": "secret-hash-value"},
                                     {"api_hash": "secret-hash-value"},
                                     ["secret-hash-value"],
                                     '{"api_id": 1, "api_hash": "secret-hash-value"'])   # оборванный JSON
def test_load_creds_refuses_without_quoting_the_file(tmp_path, payload):
    with pytest.raises(tg.Reported) as exc:
        tg.load_creds(_creds(tmp_path, payload))
    assert "secret-hash-value" not in str(exc.value)


# --- блок ---

def test_followers_daily_merges_growth_graph_and_own_closes(ctx_tg):
    d = telegram.followers_daily(ctx_tg)
    assert d == {"2026-10-15": 590, "2026-10-16": 593, "2026-10-17": 595, "2026-10-19": 596}
    append_snapshot(ctx_tg, "telegram", "2026-10-16T16:00:00+00:00", {"participants": 600})   # 23:00 16.10 своих суток
    later = dataclasses.replace(ctx_tg)                               # копия: Ctx кэширует снимки
    assert telegram.followers_daily(later)["2026-10-16"] == 600     # свой снимок перекрывает график


def test_followers_daily_takes_first_series_when_name_differs(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "telegram-stats", "2026-10-18T17:45:00+00:00",
                    {"graphs": {"growth": {"Подписчики": {"2026-10-17": 595, "кривой ключ": 1}}}})
    assert telegram.followers_daily(ctx) == {"2026-10-17": 595}


def test_joined_left_covers_the_longest_window(ctx_tg):
    # страница режет ряд по выбранному окну сама: блок отдаёт все SPARK_DAYS дней
    rows = telegram.joined_left(ctx_tg)
    assert len(rows) == SPARK_DAYS == 90 and rows[0][0] == "2026-07-22" and rows[-1] == ["2026-10-19", None, None]
    by_day = {r[0]: r for r in rows}
    assert by_day["2026-10-15"] == ["2026-10-15", 5, 2] and by_day["2026-10-17"] == ["2026-10-17", 3, 1]


def test_joined_left_shows_left_as_positive_count(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "telegram-stats", "2026-10-18T17:45:00+00:00",
                    {"graphs": {"followers": {"Joined": {"2026-10-17": 3}, "Left": {"2026-10-17": -2}}}})
    assert telegram.joined_left(ctx)[-3] == ["2026-10-17", 3, 2]


def test_recent_posts_shape(ctx_tg):
    posts = telegram.recent_posts(ctx_tg)
    assert [p["url"] for p in posts] == [POST_URL.format(i) for i in (231, 229, 220, 200)]
    assert posts[0] == {"date": "2026-10-18T05:00:00+00:00", "text": TG_POSTS[0]["text"],
                        "url": POST_URL.format(231),
                        "metrics": [{"label": "просмотры", "value": 410, "hint": None},
                                    {"label": "репосты", "value": 3, "hint": None},
                                    {"label": "реакции", "value": 12, "hint": None}]}
    assert posts[1]["text"] == "пост без текста" and len(telegram.recent_posts(ctx_tg, n=2)) == 2


def test_recent_posts_skip_unparsable_dates_and_cut_text(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "telegram-stats", "2026-10-18T17:45:00+00:00", {"posts": [
        {"id": 1, "date": "вчера", "views": 1, "forwards": 0, "reactions": 0, "text": "a"},          # ValueError
        {"id": 2, "date": "9999-12-31T23:59:59-23:59", "views": 1, "forwards": 0, "reactions": 0,
         "text": "b"},                                                                               # OverflowError
        {"id": 3, "date": None, "views": 1, "forwards": 0, "reactions": 0, "text": "c"},
        {"id": 4, "date": "2026-10-17T10:00:00+0000", "views": 5, "forwards": 0, "reactions": 0,
         "text": "я" * 120}]})
    [post] = telegram.recent_posts(ctx)
    assert post["date"] == "2026-10-17T10:00:00+00:00" and post["text"] == "я" * 80   # +0000 -> +00:00


def test_card_values(ctx_tg):
    # графики фикстуры короче 90 суток (просмотры — с 15.09, подписчики — с 15.10), посты — за 90 суток.
    # В графике взаимодействий дыры (дни 15.09, 25.09, 15–17.10): окна 7 и 30 ряд начинает раньше, но знает
    # в них не каждый день — суммы нет, а не сумма двух дней за неделю. Подсказка — каких дней нет и когда
    # окно заполнится: последний пропуск 14.10 + окно + 3 суток, на которые конец окон отстаёт от сегодня
    c = telegram.card(ctx_tg, telegram.followers_daily(ctx_tg))
    assert (c["title"], c["handle"], c["audience"]) == ("Telegram", "@example_channel", 596)
    assert "goal" not in c
    assert c["period"]["7"] == [
        {"label": "прирост", "value": None, "hint": None},                  # короткую историю объясняет заметка
        {"label": "просмотры канала", "value": None,                        # окно — как в режиме «просмотры»: по 16.10
         "hint": "нет данных за 10.10 и ещё 4 дн. — окно заполнится к 24.10"},
        {"label": "репосты", "value": None, "hint": None},                  # тот же график — подсказка не повторяется
        {"label": "постов", "value": 2, "hint": None},
        {"label": "лучший пост", "value": 520, "hint": POST_URL.format(229)}]
    assert c["period"]["30"] == [
        {"label": "прирост", "value": None, "hint": None},
        {"label": "просмотры канала", "value": None,
         "hint": "нет данных за 17.09 и ещё 26 дн. — окно заполнится к 16.11"},
        {"label": "репосты", "value": None, "hint": None},
        {"label": "постов", "value": 3, "hint": None},
        {"label": "лучший пост", "value": 800, "hint": POST_URL.format(220)}]
    # окно 90 (22.07–19.10): график просмотров начинается 15.09 — суммы нет, а не сумма за месяц;
    # посты снимка покрывают окно целиком — их счёт и лучший пост настоящие
    assert c["period"]["90"] == [
        {"label": "прирост", "value": None, "hint": None},
        {"label": "просмотры канала", "value": None, "hint": None},
        {"label": "репосты", "value": None, "hint": None},
        {"label": "постов", "value": 4, "hint": None},
        {"label": "лучший пост", "value": 900, "hint": POST_URL.format(200)}]
    assert list(c["period"]) == list(WINDOWS)
    assert c["pulse"] == {"label": "охват поста", "value": 312, "hint": "неделя назад: 280"}
    # сравнения с прошлым окном заметка не обещает: подряд по 16.10 в ряду только два дня
    assert c["notes"] == [
        "откуда новые с 15.10: URL 50 %, Search 30 %, Channels 20 %",          # график короче 90 дней — дата начала
        "прирост за 7, 30 и 90 дней — нет: ряд подписчиков начинается 15.10, дальше копится снимками",
        "просмотры и репосты за 90 дней — нет: график Telegram начинается 15.09, дальше копится снимками"]
    assert c["days_since_post"] == 1 and c["captured_at"] == "2026-10-19T12:30:00+00:00"


@pytest.mark.parametrize("value", ["example_channel", " @example_channel ", "https://t.me/example_channel",
                                   "t.me/example_channel/"])
def test_channel_setting_accepts_name_at_sign_or_link(tmp_path, value):
    ctx = _empty_ctx(tmp_path, {"telegram": {"channel": value}})
    append_snapshot(ctx, "telegram-stats", "2026-10-18T17:45:00+00:00", tg_stats_data())
    assert telegram.channel(ctx) == CHANNEL
    assert telegram.card(ctx, {})["handle"] == "@example_channel"
    assert telegram.recent_posts(ctx)[0]["url"] == POST_URL.format(231)


@pytest.mark.parametrize("sources", [{"telegram": {}}, {"telegram": {"channel": "https://t.me/+AbCdEf"}},
                                     {"telegram": {"channel": 12345}}, {}])
def test_without_channel_name_card_has_no_handle_and_posts_no_links(tmp_path, sources):
    # нет настройки, приглашение вместо имени или источник выключен: подписи и ссылок нет, остальное строится
    ctx = _empty_ctx(tmp_path, sources)
    append_snapshot(ctx, "telegram-stats", "2026-10-18T17:45:00+00:00", tg_stats_data())
    assert telegram.channel(ctx) is None
    c = telegram.card(ctx, telegram.followers_daily(ctx))
    assert c["handle"] == "" and c["period"]["7"][-1] == {"label": "лучший пост", "value": 520, "hint": None}
    posts = telegram.recent_posts(ctx)
    assert len(posts) == 4 and all(p["url"] is None for p in posts)


def test_card_delta_from_merged_series(ctx_tg):
    daily = {"2026-10-12": 580, **telegram.followers_daily(ctx_tg)}
    c = telegram.card(ctx_tg, daily)
    assert c["delta"]["7"] == 16 and c["period"]["7"][0] == {"label": "прирост", "value": 16, "hint": None}


def test_card_survives_failing_secondary_parts(tmp_path, monkeypatch, capsys):
    def boom(*_):
        raise KeyError("сломано")
    for name in ("_posts", "_pulse", "_sources_note", "_history_notes"):
        monkeypatch.setattr(telegram, name, boom)
    ctx = _ctx_92(tmp_path)                                         # графики на 92 суток, без дыр
    c = telegram.card(ctx, telegram.followers_daily(ctx))
    assert "error" not in c and c["audience"] == 1200
    assert c["pulse"] == {"label": "охват поста", "value": None, "hint": None}
    assert c["notes"] == [] and c["days_since_post"] is None
    period = {m["label"]: m["value"] for m in c["period"]["7"]}
    assert period == {"прирост": 1200 - 1085, "просмотры канала": 7 * 200, "репосты": 7 * 2, "постов": None,
                      "лучший пост": None}
    assert all(len(c["period"][w]) == 5 for w in WINDOWS)          # строки на месте во всех окнах
    assert "KeyError" in capsys.readouterr().err                    # трейсбек в stderr, не на страницу


def test_block_survives_no_snapshots(tmp_path):
    ctx = _empty_ctx(tmp_path)
    assert telegram.followers_daily(ctx) == {} and telegram.recent_posts(ctx) == {"error": "нет снимка с постами"}
    assert all(r[1:] == [None, None] for r in telegram.joined_left(ctx))
    c = telegram.card(ctx, {})
    assert c["audience"] is None and c["days_since_post"] is None and c["captured_at"] is None
    assert c["pulse"] == {"label": "охват поста", "value": None, "hint": None} and c["notes"] == []
    assert all(m["value"] is None for w in WINDOWS for m in c["period"][w])


def test_block_with_posts_but_without_stats(tmp_path):
    # снимок канала, которому статистика недоступна: графиков нет, посты есть
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "telegram-stats", "2026-10-18T17:45:00+00:00",
                    {"graphs": {name: None for name in tg.GRAPHS}, "views_per_post": None,
                     "posts": [dict(p) for p in TG_POSTS]}, errors={"stats": tg.STATS_UNAVAILABLE})
    append_snapshot(ctx, "telegram", NOW.isoformat(timespec="seconds"), {"participants": 596})
    assert telegram.followers_daily(ctx) == {"2026-10-19": 596}
    c = telegram.card(ctx, telegram.followers_daily(ctx))
    assert c["audience"] == 596 and c["views"] is None and c["pulse"]["value"] is None
    assert c["days_since_post"] == 1 and c["streak"] == 1
    assert {m["label"]: m["value"] for m in c["period"]["30"]}["постов"] == 3
    assert {m["label"]: m["value"] for m in c["period"]["90"]}["постов"] == 4
    # подписчики копятся своими снимками — пока их меньше окна, заметка говорит, с какого дня;
    # о просмотрах заметки нет: графиков нет совсем, причина — в строке здоровья
    assert c["notes"] == ["прирост за 7, 30 и 90 дней — нет: ряд подписчиков начинается 19.10, "
                          "дальше копится снимками"]
    assert len(telegram.recent_posts(ctx)) == 4
    assert telegram.post_times(ctx)[0] == datetime(2026, 10, 18, 5, tzinfo=timezone.utc)


def test_failed_part_of_fresh_snapshot_falls_back_to_previous(ctx_tg):
    append_snapshot(ctx_tg, "telegram-stats", "2026-10-19T17:45:00+00:00",
                    {"graphs": {"growth": None, "followers": None, "interactions": None, "sources": None},
                     "views_per_post": None, "posts": None},
                    errors={"growth": "TimeoutError", "posts": "TimeoutError"})
    assert telegram.followers_daily(ctx_tg)["2026-10-15"] == 590
    assert len(telegram.recent_posts(ctx_tg)) == 4
    c = telegram.card(ctx_tg, telegram.followers_daily(ctx_tg))
    assert c["pulse"]["value"] == 312 and c["captured_at"] == "2026-10-19T17:45:00+00:00"


def _stats_ctx(tmp_path, older_hours):
    """Свежий снимок без частей (час назад) и более ранний — older_hours назад — со всеми частями."""
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "telegram-stats", (NOW - timedelta(hours=older_hours)).isoformat(), tg_stats_data())
    append_snapshot(ctx, "telegram-stats", (NOW - timedelta(hours=1)).isoformat(),
                    {"graphs": {name: None for name in ("growth", "followers", "interactions", "sources")},
                     "views_per_post": None, "posts": None},
                    errors={"growth": "TimeoutError", "posts": "TimeoutError"})
    return ctx


def test_fallback_takes_previous_snapshot_up_to_48h(tmp_path):
    ctx = _stats_ctx(tmp_path, 30)
    assert telegram.followers_daily(ctx)["2026-10-15"] == 590 and len(telegram.recent_posts(ctx)) == 4
    assert telegram.joined_left(ctx)[-5] == ["2026-10-15", 5, 2]
    c = telegram.card(ctx, telegram.followers_daily(ctx))
    assert c["pulse"]["value"] == 312 and c["notes"] and c["days_since_post"] == 1


def test_fallback_ignores_snapshots_older_than_48h(tmp_path):
    # часть, падающая каждые сутки, не висит неделями замороженной при зелёном health
    ctx = _stats_ctx(tmp_path, 49)
    assert telegram.followers_daily(ctx) == {} and telegram.recent_posts(ctx) == {"error": "нет снимка с постами"}
    assert all(r[1:] == [None, None] for r in telegram.joined_left(ctx))
    c = telegram.card(ctx, {})
    assert c["pulse"]["value"] is None and c["notes"] == [] and c["days_since_post"] is None
    assert all(m["value"] is None for w in WINDOWS for m in c["period"][w])


def test_latest_snapshot_is_used_whatever_its_age(tmp_path):
    # предел 48 ч — только для фолбэка: устаревший последний снимок и так виден в health (порог 26 ч)
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "telegram-stats", (NOW - timedelta(days=5)).isoformat(), tg_stats_data())
    assert telegram.followers_daily(ctx)["2026-10-15"] == 590 and len(telegram.recent_posts(ctx)) == 4


def test_blocks_share_one_set_of_helpers():
    from socialdash import blocks
    from socialdash.blocks import threads
    for name in ("num", "parse_time", "metric", "views_part", "views_total"):
        assert getattr(threads, name) is getattr(blocks, name) is getattr(telegram, name)
    assert telegram.window_sum is blocks.window_sum
    assert blocks.parse_time("9999-12-31T23:59:59-23:59") is None and blocks.parse_time(None) is None


def _telegram_only_ctx(tmp_path):
    """Снимки как у ctx_tg, но в конфиге включён один Telegram: проверка рендера не зависит от чужих блоков."""
    ctx = _empty_ctx(tmp_path, {"telegram": {"channel": CHANNEL}})
    append_snapshot(ctx, "telegram-stats", "2026-10-18T17:45:20+00:00", tg_stats_data())
    append_snapshot(ctx, "telegram", NOW.isoformat(timespec="seconds"), {"participants": 596})
    return ctx


def test_build_wires_telegram_block(tmp_path):
    data = render.build(_telegram_only_ctx(tmp_path))
    assert data["order"] == ["telegram"]
    card = data["cards"]["telegram"]
    assert card["audience"] == 596 and card["handle"] == "@example_channel"
    assert data["ui"]["windows"] == list(WINDOWS)
    for by_window in (card["delta"], card["period"], card["views"]["total"], card["views"]["change"]):
        assert list(by_window) == list(WINDOWS)                     # словарь «по окнам» — ровно ключи WINDOWS
    assert len(data["charts"]["telegram_joined_left"]) == SPARK_DAYS
    assert len(card["spark"]) == len(card["views"]["spark"]) == SPARK_DAYS
    assert data["posts"]["telegram"][0]["url"] == POST_URL.format(231)
    assert [row["key"] for row in data["health"]] == ["telegram", "telegram-stats"]


def test_build_telegram_series_failure_keeps_card(tmp_path, monkeypatch):
    monkeypatch.setattr(telegram, "followers_daily", lambda c: 1 / 0)
    monkeypatch.setattr(telegram, "joined_left", lambda c: 1 / 0)
    data = render.build(_telegram_only_ctx(tmp_path))
    card = data["cards"]["telegram"]
    assert "error" not in card and card["audience"] is None         # карточка из пустого ряда, а не плитка ошибки
    assert "error" in data["charts"]["telegram_joined_left"] and isinstance(data["posts"]["telegram"], list)


def test_build_without_telegram_source_has_no_telegram_anywhere(tmp_path):
    ctx = _empty_ctx(tmp_path, {"habr": {"login": "example_user"}})
    append_snapshot(ctx, "telegram", NOW.isoformat(timespec="seconds"), {"participants": 596})
    data = render.build(ctx)
    assert "telegram" not in data["cards"] and "telegram_joined_left" not in data["charts"]
    assert not any(row["key"].startswith("telegram") for row in data["health"])


def test_partial_text_of_unavailable_stats_fits_health_row():
    # health режет текст частичного отказа: подсказка про права должна дойти целиком
    assert len(tg.STATS_UNAVAILABLE) <= health.PARTIAL_MAX


def _empty_ctx(tmp_path, sources=None):
    (tmp_path / "data").mkdir()
    return make_ctx(tmp_path / "data", sources=sources)


# --- сборщик без telethon — подставной модуль и клиент ---

class _Req:
    def __init__(self, *args, **kwargs):
        self.args, self.kwargs = args, kwargs


def _fake_telethon():
    """Модуль telethon ровно в той форме, в какой его зовёт сборщик (в CI telethon нет)."""
    tl = types.ModuleType("telethon")
    tl.functions = types.SimpleNamespace(
        channels=types.SimpleNamespace(GetFullChannelRequest=type("GetFullChannelRequest", (_Req,), {})),
        stats=types.SimpleNamespace(GetBroadcastStatsRequest=type("GetBroadcastStatsRequest", (_Req,), {}),
                                    LoadAsyncGraphRequest=type("LoadAsyncGraphRequest", (_Req,), {})))

    class StatsGraph:
        def __init__(self, data): self.json = types.SimpleNamespace(data=data)

    class StatsGraphAsync:
        def __init__(self, token): self.token = token

    class StatsGraphError:
        def __init__(self, error): self.error = error

    tl.types = types.SimpleNamespace(StatsGraph=StatsGraph, StatsGraphAsync=StatsGraphAsync,
                                     StatsGraphError=StatsGraphError)

    class RPCError(Exception):
        pass

    class StatsMigrateError(RPCError):
        def __init__(self, dc): super().__init__(f"migrate to {dc}"); self.dc = dc

    class FloodWaitError(RPCError):
        def __init__(self, seconds): super().__init__(f"wait {seconds}"); self.seconds = seconds

    class ChatAdminRequiredError(RPCError):
        pass

    class UsernameNotOccupiedError(RPCError):
        pass

    tl.errors = types.SimpleNamespace(RPCError=RPCError, StatsMigrateError=StatsMigrateError,
                                      FloodWaitError=FloodWaitError, ChatAdminRequiredError=ChatAdminRequiredError,
                                      UsernameNotOccupiedError=UsernameNotOccupiedError)
    return tl


def _graph_raw(name):
    return (FIXTURES / "telegram" / f"{name}_graph.json").read_text(encoding="utf-8")


def _msg(id, days_ago, text="", views=10, forwards=0, reactions=(), grouped_id=None, action=None):
    return types.SimpleNamespace(
        id=id, date=datetime.now(timezone.utc) - timedelta(days=days_ago), message=text, views=views,
        forwards=forwards, grouped_id=grouped_id, action=action,
        reactions=types.SimpleNamespace(results=[types.SimpleNamespace(count=c) for c in reactions])
        if reactions else None)


def _full(participants=596, can_view_stats=True):
    """ChannelFull в обёртке messages.ChatFull: то, что сборщик читает из GetFullChannelRequest."""
    return types.SimpleNamespace(full_chat=types.SimpleNamespace(participants_count=participants,
                                                                 can_view_stats=can_view_stats))


class FakeClient:
    """Клиент Telethon без сети. answers: имя класса запроса -> ответ или исключение;
    migrate_dc — основной DC отвечает на статистику StatsMigrateError(dc);
    hang — имена запросов, на которых DC молчит (ответа нет, пока вызов не отменят);
    unknown — имена каналов, которых Telegram не знает."""

    def __init__(self, tl, *, authorized=True, answers=None, migrate_dc=None, messages=(), messages_error=None,
                 hang=(), unknown=()):
        self.tl, self.authorized, self.answers, self.hang = tl, authorized, answers or {}, set(hang)
        self.migrate_dc, self.messages, self.messages_error = migrate_dc, list(messages), messages_error
        self.unknown = set(unknown)
        self.calls, self.borrowed, self.returned, self.disconnected = [], [], [], False
        self.read_messages = 0

    async def connect(self):
        self.calls.append(("connect", None))

    async def is_user_authorized(self):
        return self.authorized

    async def disconnect(self):
        self.disconnected = True

    async def get_input_entity(self, ref):
        self.calls.append(("resolve", ref))
        if ref in self.unknown:
            raise ValueError(f'Cannot find any entity corresponding to "{ref}"')
        return ("input", ref)

    async def _answer(self, request):
        if type(request).__name__ in self.hang:
            await asyncio.sleep(3600)
        answer = self.answers[type(request).__name__]
        if isinstance(answer, Exception):
            raise answer
        return answer(request) if callable(answer) else answer

    async def __call__(self, request):
        self.calls.append(("main", type(request).__name__))
        if self.migrate_dc is not None and type(request).__name__ != "GetFullChannelRequest":
            raise self.tl.errors.StatsMigrateError(self.migrate_dc)
        return await self._answer(request)

    async def _borrow_exported_sender(self, dc):
        self.borrowed.append(dc)
        return ("sender", dc)

    async def _call(self, sender, request):
        self.calls.append((sender, type(request).__name__))
        return await self._answer(request)

    async def _return_exported_sender(self, sender):
        self.returned.append(sender)

    async def iter_messages(self, entity):
        for m in self.messages:
            if self.messages_error is not None:
                raise self.messages_error
            self.read_messages += 1
            yield m


def _stats(tl, **override):
    """BroadcastStats: рост — сразу, подписчики — асинхронно, источники — StatsGraphError."""
    fields = {"growth_graph": tl.types.StatsGraph(_graph_raw("growth")),
              "followers_graph": tl.types.StatsGraphAsync("tok-followers"),
              "interactions_graph": tl.types.StatsGraph(_graph_raw("interactions")),
              "new_followers_by_source_graph": tl.types.StatsGraphError("Not enough data to display"),
              "views_per_post": types.SimpleNamespace(current=312.4, previous=280.0)}
    fields.update(override)
    return types.SimpleNamespace(**{k: v for k, v in fields.items() if v is not None})


def _stats_answers(tl, stats=None, full=None):
    def load_async(request):
        assert request.args == ("tok-followers",)
        return tl.types.StatsGraph(_graph_raw("followers"))
    return {"GetFullChannelRequest": full if full is not None else _full(),
            "GetBroadcastStatsRequest": stats if stats is not None else _stats(tl),
            "LoadAsyncGraphRequest": load_async}


MESSAGES = [
    _msg(31, 1, "Свежий пост", views=120, forwards=2, reactions=(3, 1)),
    _msg(30, 2, action="pin"),                                                   # служебное
    _msg(29, 3, "", views=80, forwards=1, grouped_id=77),
    _msg(28, 3, "Подпись альбома", views=90, forwards=0, reactions=(2,), grouped_id=77),
    _msg(27, tg.POSTS_DAYS - 1, "Старый, но в окне", views=50),
    _msg(26, tg.POSTS_DAYS + 1, "За окном постов", views=999),
    _msg(25, 120, "Совсем за окном", views=999),
]


def _run(mode, client, tl, capsys, channel=CHANNEL):
    code = asyncio.run(tg.run(mode, client, tl, channel))
    out, err = capsys.readouterr()
    return code, out, err


def test_count_snapshot(capsys):
    tl = _fake_telethon()
    seen = []
    client = FakeClient(tl, answers={"GetFullChannelRequest": lambda r: seen.append(r) or _full()})
    code, out, err = _run("count", client, tl, capsys)
    snap = json.loads(out)
    assert code == 0 and out.count("\n") == 1 and err == ""
    assert (snap["v"], snap["source"], snap["data"], snap["errors"]) == (1, "telegram", {"participants": 596}, {})
    assert seen[0].args == (("input", CHANNEL),) and client.disconnected


def test_not_authorized_exits_1_with_hint(capsys):
    tl = _fake_telethon()
    client = FakeClient(tl, authorized=False)
    code, out, err = _run("stats", client, tl, capsys)
    assert code == 1 and out == "" and err.strip() == tg.NOT_AUTHORIZED and "tg_login.py" in err
    assert client.disconnected and not any(c[0] == "main" for c in client.calls)


def test_hints_name_python_of_venv_not_bare_python():
    # голого python в macOS и Linux часто нет, а в Windows это глобальный Python без telethon:
    # подсказка, выполненная буквально, должна сработать из корня репозитория
    venv = r".venv\Scripts\python.exe" if os.name == "nt" else ".venv/bin/python"
    assert tg.VENV_PYTHON == venv
    assert tg.LOGIN_HINT.startswith(f"{venv} collectors/tg_login.py ") and tg.LOGIN_HINT in tg.NOT_AUTHORIZED
    assert f"{venv} -m pip install -r requirements.txt" in tg.NO_TELETHON
    assert not re.search(r"(^|[\s:])python[\s]", tg.LOGIN_HINT + tg.NO_TELETHON)


@pytest.mark.parametrize("mode", ["count", "stats"])
def test_unknown_channel_exits_1_and_names_the_setting(mode, capsys):
    tl = _fake_telethon()
    client = FakeClient(tl, answers=_stats_answers(tl), unknown={"no_such_channel"}, messages=MESSAGES)
    code, out, err = _run(mode, client, tl, capsys, channel="no_such_channel")
    assert code == 1 and out == "" and client.disconnected
    assert "no_such_channel" in err and "sources.telegram.channel" in err
    assert not any(c[0] == "main" for c in client.calls)


def test_count_request_failure_exits_1_with_type_and_wait(capsys):
    tl = _fake_telethon()
    client = FakeClient(tl, answers={"GetFullChannelRequest": tl.errors.FloodWaitError(42)})
    code, out, err = _run("count", client, tl, capsys)
    assert code == 1 and out == "" and err.strip() == "count: FloodWaitError (подождать 42 с)"
    assert client.disconnected


def test_count_without_participants_exits_1(capsys):
    tl = _fake_telethon()
    client = FakeClient(tl, answers={"GetFullChannelRequest": types.SimpleNamespace(full_chat=None)})
    code, out, err = _run("count", client, tl, capsys)
    assert code == 1 and out == "" and "participants_count" in err


def test_locked_session_is_named_in_error(capsys):
    tl = _fake_telethon()
    client = FakeClient(tl, answers={"GetFullChannelRequest": sqlite3.OperationalError("database is locked")})
    code, _, err = _run("count", client, tl, capsys)
    assert code == 1 and err.strip() == f"count: {tg.SESSION_LOCKED}"


def test_stats_snapshot_with_partial_graph_error(capsys):
    tl = _fake_telethon()
    client = FakeClient(tl, answers=_stats_answers(tl), messages=MESSAGES)
    code, out, err = _run("stats", client, tl, capsys)
    snap = json.loads(out)
    assert code == 0 and snap["source"] == "telegram-stats"
    data = snap["data"]
    assert data["graphs"]["growth"] == {"Total followers": {"2026-10-15": 590, "2026-10-16": 593, "2026-10-17": 595}}
    assert data["graphs"]["followers"]["Left"] == {"2026-10-15": 2, "2026-10-16": 1, "2026-10-17": 1}
    assert set(data["graphs"]["interactions"]) == {"Views", "Shares"}
    assert data["graphs"]["sources"] is None
    assert snap["errors"] == {"sources": "StatsGraphError: Not enough data to display"}
    assert data["views_per_post"] == {"current": 312.4, "previous": 280.0}
    posts = {p["id"]: p for p in data["posts"]}
    assert sorted(posts) == [27, 28, 31]                     # служебное 30 и всё старше POSTS_DAYS выкинуты
    assert posts[28]["text"] == "Подпись альбома" and posts[28]["views"] == 90 and posts[28]["forwards"] == 1
    assert posts[31]["reactions"] == 4 and all(set(p) == set(tg.POST_KEYS) for p in data["posts"])
    datetime.fromisoformat(posts[31]["date"])                 # ISO со смещением
    assert posts[31]["date"].endswith("+00:00")
    assert client.read_messages == 6                          # перебор встал на первом посте за окном
    assert ("main", "GetBroadcastStatsRequest") in client.calls and ("resolve", CHANNEL) in client.calls
    assert client.disconnected


def test_stats_request_uses_dark_and_input_channel(capsys):
    tl = _fake_telethon()
    seen = []
    answers = _stats_answers(tl)
    stats = answers["GetBroadcastStatsRequest"]
    answers["GetBroadcastStatsRequest"] = lambda r: seen.append(r) or stats
    _run("stats", FakeClient(tl, answers=answers, messages=MESSAGES), tl, capsys)
    assert seen[0].args == (("input", CHANNEL),) and seen[0].kwargs == {"dark": True}


def test_stats_without_access_still_collects_posts(capsys):
    # не админ или Telegram не даёт каналу статистику: графиков нет, причина в errors, посты есть
    tl = _fake_telethon()
    client = FakeClient(tl, answers=_stats_answers(tl, full=_full(can_view_stats=False)), messages=MESSAGES)
    code, out, err = _run("stats", client, tl, capsys)
    snap = json.loads(out)
    assert code == 0 and err == "" and snap["source"] == "telegram-stats"
    assert snap["errors"] == {"stats": tg.STATS_UNAVAILABLE}
    assert snap["data"]["graphs"] == {name: None for name in tg.GRAPHS} and snap["data"]["views_per_post"] is None
    assert sorted(p["id"] for p in snap["data"]["posts"]) == [27, 28, 31]
    assert not any(name in ("GetBroadcastStatsRequest", "LoadAsyncGraphRequest") for _, name in client.calls)


def test_stats_exits_1_when_broadcast_stats_fail(capsys):
    tl = _fake_telethon()
    answers = _stats_answers(tl)
    answers["GetBroadcastStatsRequest"] = tl.errors.ChatAdminRequiredError("нет прав")
    client = FakeClient(tl, answers=answers, messages=MESSAGES)
    code, out, err = _run("stats", client, tl, capsys)
    assert code == 1 and out == "" and err.strip() == "stats: ChatAdminRequiredError" and client.disconnected


def test_stats_migrate_goes_through_exported_sender(capsys):
    tl = _fake_telethon()
    client = FakeClient(tl, answers=_stats_answers(tl), migrate_dc=4, messages=MESSAGES)
    code, out, _ = _run("stats", client, tl, capsys)
    snap = json.loads(out)
    assert code == 0 and snap["data"]["graphs"]["followers"]["Joined"]["2026-10-15"] == 5
    assert (("sender", 4), "GetBroadcastStatsRequest") in client.calls
    assert (("sender", 4), "LoadAsyncGraphRequest") in client.calls          # DC запомнен для графиков
    assert ("main", "LoadAsyncGraphRequest") not in client.calls
    assert client.borrowed == [4, 4] and client.returned == [("sender", 4)] * 2


def test_stats_missing_fields_go_to_errors(capsys):
    tl = _fake_telethon()
    stats = _stats(tl, views_per_post=types.SimpleNamespace(current=None, previous=280.0),
                   interactions_graph=None)
    client = FakeClient(tl, answers=_stats_answers(tl, stats), messages=MESSAGES)
    code, out, _ = _run("stats", client, tl, capsys)
    snap = json.loads(out)
    assert code == 0 and snap["data"]["views_per_post"] is None and snap["data"]["graphs"]["interactions"] is None
    assert snap["errors"]["views_per_post"] == "нет поля views_per_post"
    assert snap["errors"]["interactions"] == "нет поля interactions_graph"
    assert snap["data"]["graphs"]["growth"] and snap["data"]["posts"]


def test_stats_posts_failure_keeps_graphs(capsys):
    tl = _fake_telethon()
    client = FakeClient(tl, answers=_stats_answers(tl), messages=MESSAGES,
                        messages_error=tl.errors.FloodWaitError(30))
    code, out, _ = _run("stats", client, tl, capsys)
    snap = json.loads(out)
    assert code == 0 and snap["data"]["posts"] is None
    assert snap["errors"]["posts"] == "FloodWaitError (подождать 30 с)"
    assert snap["data"]["graphs"]["growth"]


# --- main: аргументы, ключи, файл сессии ---

def _argv(mode, creds, session, channel=CHANNEL):
    return [mode, "--creds", str(creds), "--session", str(session), "--channel", channel]


def _session(tmp_path):
    """Путь сессии без расширения и уже созданный файл <путь>.session, как после tg_login.py."""
    session = tmp_path / "secrets" / "telegram"
    session.parent.mkdir(exist_ok=True)
    (tmp_path / "secrets" / "telegram.session").write_bytes(b"")
    return session


def test_main_opens_given_session_with_timeouts(tmp_path, monkeypatch, capsys):
    tl = _fake_telethon()
    made = []

    class Client(FakeClient):
        def __init__(self, session, api_id, api_hash, **kwargs):
            made.append((session, api_id, api_hash, kwargs))
            super().__init__(tl, answers={"GetFullChannelRequest": _full()})

    tl.TelegramClient = Client
    monkeypatch.setitem(sys.modules, "telethon", tl)
    creds = _creds(tmp_path, {"api_id": "12345", "api_hash": "placeholder"})
    session = _session(tmp_path)
    assert tg.main(_argv("count", creds, session)) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["data"] == {"participants": 596} and "placeholder" not in out + err
    [(opened, api_id, api_hash, kwargs)] = made
    assert opened == str(session) and api_id == 12345 and api_hash == "placeholder"
    assert kwargs["receive_updates"] is False and kwargs["timeout"] == 20
    assert kwargs["request_retries"] == 2 and kwargs["connection_retries"] == 2
    assert kwargs["flood_sleep_threshold"] == 5          # FloodWait 1–5 с переждать, длиннее — в errors


@pytest.mark.parametrize("argv", [[], ["count"], ["export", "--creds", "c", "--session", "s", "--channel", "x"],
                                  ["count", "--creds", "c", "--session", "s"],
                                  ["stats", "--creds", "c", "--channel", "x"],
                                  ["count", "--creds", "c", "--session", "s", "--channel", "  "]])
def test_main_without_required_arguments_exits_2_with_usage(argv, capsys):
    assert tg.main(argv) == 2
    out, err = capsys.readouterr()
    assert out == "" and "usage: telegram.py" in err


def test_main_without_creds_file_exits_1(tmp_path, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "telethon", _fake_telethon())
    missing = tmp_path / "missing.json"
    assert tg.main(_argv("count", missing, _session(tmp_path))) == 1
    out, err = capsys.readouterr()
    # строка уходит в status.json и на страницу: только имя файла, без папок с именем пользователя ОС
    assert out == "" and err.strip() == "creds: нет файла ключей missing.json" and str(tmp_path) not in err


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])   # Блокнот «UTF-8 с BOM», PowerShell 5.1
def test_creds_saved_with_bom_or_utf16_are_read(tmp_path, encoding):
    path = tmp_path / "telegram.json"
    path.write_text(json.dumps({"api_id": 12345, "api_hash": "placeholder"}), encoding=encoding)
    assert tg.load_creds(str(path)) == (12345, "placeholder")


def test_main_with_bad_creds_never_echoes_them(tmp_path, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "telethon", _fake_telethon())
    creds = _creds(tmp_path, {"api_id": "not-a-number", "api_hash": "secret-hash-value"})
    assert tg.main(_argv("stats", creds, _session(tmp_path))) == 1
    out, err = capsys.readouterr()
    assert out == "" and err.strip() == f"creds: {tg.CREDS_FORMAT}" and "secret-hash-value" not in err


@pytest.mark.parametrize("suffix", ["", ".session"])
def test_main_without_session_file_points_to_login_and_creates_nothing(tmp_path, monkeypatch, capsys, suffix):
    tl = _fake_telethon()
    tl.TelegramClient = lambda *a, **kw: pytest.fail("без файла сессии клиент не создаётся")
    monkeypatch.setitem(sys.modules, "telethon", tl)
    creds = _creds(tmp_path, {"api_id": 12345, "api_hash": "placeholder"})
    session = tmp_path / f"telegram{suffix}"
    assert tg.main(_argv("count", creds, session)) == 1
    out, err = capsys.readouterr()
    assert out == "" and err.strip() == f"нет файла сессии telegram.session — сначала войдите: {tg.LOGIN_HINT}"
    assert str(tmp_path) not in err                      # только имя файла: путь показал бы имя пользователя ОС
    assert sorted(p.name for p in tmp_path.iterdir()) == ["telegram.json"]


def test_main_reports_locked_session(tmp_path, monkeypatch, capsys):
    tl = _fake_telethon()

    def locked(*a, **kw):
        raise sqlite3.OperationalError("database is locked")

    tl.TelegramClient = locked
    monkeypatch.setitem(sys.modules, "telethon", tl)
    creds = _creds(tmp_path, {"api_id": 12345, "api_hash": "placeholder"})
    assert tg.main(_argv("count", creds, _session(tmp_path))) == 1
    err = capsys.readouterr().err
    assert err.strip() == f"сессия telegram.session: {tg.SESSION_LOCKED}" and str(tmp_path) not in err


def test_collector_runs_standalone_without_runner(tmp_path):
    # человек запускает файл напрямую: usage без аргументов и понятный отказ без ключей, telethon не нужен
    script = str(COLLECTORS / "telegram.py")
    bare = subprocess.run([sys.executable, script], capture_output=True, timeout=60)
    assert bare.returncode == 2 and b"usage: telegram.py" in bare.stderr and bare.stdout == b""
    no_creds = subprocess.run([sys.executable, script] + _argv("count", tmp_path / "none.json", tmp_path / "s"),
                              capture_output=True, timeout=60)
    assert no_creds.returncode == 1 and "нет файла ключей" in no_creds.stderr.decode("utf-8")


# --- сроки ---

def test_budget_cuts_slow_call_and_closes_unstarted_coroutine():
    async def slow():
        await asyncio.sleep(5)

    async def check():
        with pytest.raises(TimeoutError):
            await tg.Budget(10)(slow(), cap=0.01)          # потолок одного вызова
        spent = tg.Budget(0)
        with pytest.raises(TimeoutError):
            await spent(slow())                             # общий срок вышел: корутина закрыта без запуска
    asyncio.run(check())


def test_budget_finishes_before_runner_timeout():
    # общий срок сети + запас на старт интерпретатора и disconnect < срока задания у раннера
    assert tg.BUDGET["count"] + 30 <= jobs.BY_KEY["telegram"].timeout
    assert tg.BUDGET["stats"] + 30 <= jobs.BY_KEY["telegram-stats"].timeout
    assert max(tg.CONNECT_TIMEOUT, tg.REQUEST_TIMEOUT, tg.POSTS_TIMEOUT) < tg.BUDGET["count"]


def test_runner_passes_exactly_the_flags_the_collector_takes(tmp_path):
    cfg = make_config(tmp_path)
    for key in ("telegram", "telegram-stats"):
        args = tg.parse_args(jobs.args(jobs.BY_KEY[key], cfg))
        assert tg.SOURCES[args.mode] == key and args.channel == CHANNEL
        assert args.session == str(cfg.secret("telegram"))


@pytest.mark.parametrize("trouble", ["error", "timeout"])
def test_exported_sender_is_returned_on_failure(trouble, monkeypatch, capsys):
    tl = _fake_telethon()
    answers, hang = _stats_answers(tl), ()
    if trouble == "error":
        answers["GetBroadcastStatsRequest"] = tl.errors.ChatAdminRequiredError("нет прав")
    else:
        hang = ("GetBroadcastStatsRequest",)               # DC статистики молчит
        monkeypatch.setattr(tg, "REQUEST_TIMEOUT", 0.05)
    client = FakeClient(tl, answers=answers, migrate_dc=4, hang=hang, messages=MESSAGES)
    started = time.monotonic()
    code, out, err = _run("stats", client, tl, capsys)
    assert time.monotonic() - started < 5                  # потолок запроса читается при вызове
    expected = "ChatAdminRequiredError" if trouble == "error" else "TimeoutError"
    assert code == 1 and out == "" and err.strip() == f"stats: {expected}"   # ядро stats упало — exit 1
    assert client.borrowed == [4] and client.returned == [("sender", 4)] and client.disconnected


def test_single_async_graph_timeout_goes_to_errors(monkeypatch, capsys):
    tl = _fake_telethon()
    monkeypatch.setattr(tg, "REQUEST_TIMEOUT", 0.05)
    client = FakeClient(tl, answers=_stats_answers(tl), hang=("LoadAsyncGraphRequest",), messages=MESSAGES)
    started = time.monotonic()
    code, out, _ = _run("stats", client, tl, capsys)
    assert time.monotonic() - started < 5
    snap = json.loads(out)
    assert code == 0 and snap["errors"] == {"followers": "TimeoutError",
                                            "sources": "StatsGraphError: Not enough data to display"}
    assert snap["data"]["graphs"]["followers"] is None and snap["data"]["graphs"]["growth"]
    assert snap["data"]["posts"] and snap["data"]["views_per_post"]


def test_collector_carries_reference_snippet_verbatim():
    snippet = (COLLECTORS / "common_snippet.md").read_text(encoding="utf-8")
    [code] = re.findall(r"```python\n(.*?)```", snippet, flags=re.S)
    source = (COLLECTORS / "telegram.py").read_text(encoding="utf-8")
    assert "def scrub_error" in code and "def emit" in code and code in source


def test_card_views_mode_is_channel_views(ctx_tg):
    v = telegram.card(ctx_tg, telegram.followers_daily(ctx_tg))["views"]
    # Views графика — по 17.10; последний день графика считаем неполным (настоящий снимок снят
    # посреди суток) -> окна по 16.10
    assert v["label"] == "просмотры" and v["end"] == "2026-10-16"
    # ряд начинается 15.09: окна 7 и 30 он начинает раньше, но с дырами (из 7 дней известны 15 и 16.10),
    # 90 (19.07–16.10) — позже: сумма известных дней не выдаёт себя ни за неделю, ни за 90 дней
    assert v["total"] == {"7": None, "30": None, "90": None}
    assert v["change"] == {"7": None, "30": None, "90": None}
    assert v["days"] == [["2026-10-15", 300], ["2026-10-16", 250]]


# --- окно 90 дней ---
#
# Глубину графиков статистики выбирает Telegram (в запросе диапазона нет), на деле — около 92 суток.
# Снимок ниже — такой график: 92 UTC-дня с 19.07 по 18.10, снят в 00:45 своих суток 19.10.

FRESH_AT = "2026-10-18T17:45:00+00:00"      # суточный снимок: 00:45 19.10 своих суток (UTC+7)
FRESH_FIRST, GRAPH_DAYS = "2026-07-19", 92
OLDER_AT, OLDER_FIRST = "2026-07-20T17:45:00+00:00", "2026-04-20"   # такой же снимок на 90 суток раньше


def _chart(first: str, days: int, columns: dict) -> str:
    """График в формате Telegram charts (StatsGraph.json.data): days UTC-суток с first,
    columns — имя серии -> значение дня по его номеру i."""
    start = datetime.fromisoformat(first).replace(tzinfo=timezone.utc)
    xs = [int((start + timedelta(days=i)).timestamp()) * 1000 for i in range(days)]
    names = {f"y{k}": name for k, name in enumerate(columns)}
    cols = [["x", *xs]] + [[key, *(fn(i) for i in range(days))] for key, fn in zip(names, columns.values())]
    return json.dumps({"columns": cols, "types": {"x": "x", **{key: "line" for key in names}}, "names": names})


def _long_stats(first: str, followers_base: int, views: int, posts=(), days: int = GRAPH_DAYS) -> dict:
    """data снимка telegram-stats с графиками на days суток с first — через parse_graph сборщика,
    как в настоящем прогоне. Подписчики растут на 1 в сутки, пришли 3 и ушли 1 в сутки, просмотров views
    и репостов 2 в сутки, источники новых — URL 2 и Search 1 в сутки."""
    def graph(columns):
        return tg.parse_graph(_chart(first, days, columns))
    return {"graphs": {"growth": graph({"Total followers": lambda i: followers_base + i}),
                       "followers": graph({"Joined": lambda i: 3, "Left": lambda i: -1}),
                       "interactions": graph({"Views": lambda i: views, "Shares": lambda i: 2}),
                       "sources": graph({"URL": lambda i: 2, "Search": lambda i: 1})},
            "views_per_post": {"current": 312.4, "previous": 280.0}, "posts": [dict(p) for p in posts]}


# Посты у границы окна 90 (22.07–19.10 своих суток, UTC+7): 300 вышел в 00:10 22.07 — в окне,
# 299 — в 23:30 21.07, за окном, хоть и в списке снимка (сборщик берёт POSTS_DAYS суток от снимка).
EDGE_POSTS = [
    {"id": 310, "date": "2026-10-18T05:00:00+00:00", "views": 410, "forwards": 3, "reactions": 12,
     "text": "Пример поста 1"},
    {"id": 300, "date": "2026-07-21T17:10:00+00:00", "views": 5000, "forwards": 9, "reactions": 30,
     "text": "Пример поста 2"},
    {"id": 299, "date": "2026-07-21T16:30:00+00:00", "views": 9000, "forwards": 1, "reactions": 1,
     "text": "Пример поста 3"},
]


def _ctx_92(tmp_path, *, older=False, sources=None):
    """Свежий снимок с 92-суточными графиками (просмотров 200 в сутки, подписчики 1000 + i), свои
    participants = 1200 на NOW; older — ещё снимок OLDER_AT со своими 92 сутками (просмотров 100,
    подписчики 500 + i): так копится история глубже окна API."""
    ctx = _empty_ctx(tmp_path, sources)
    if older:
        append_snapshot(ctx, "telegram-stats", OLDER_AT, _long_stats(OLDER_FIRST, 500, 100))
    append_snapshot(ctx, "telegram-stats", FRESH_AT, _long_stats(FRESH_FIRST, 1000, 200, EDGE_POSTS))
    append_snapshot(ctx, "telegram", NOW.isoformat(timespec="seconds"), {"participants": 1200})
    return ctx


def test_collector_windows_are_the_page_windows():
    # сборщик не импортирует пакет и держит свою копию окон: разойтись им нельзя
    assert tg.WINDOWS == WINDOWS


def test_posts_reach_the_start_of_window_90_and_of_13_content_weeks():
    # суточный снимок снят в 00:45 своих суток: от него назад должны попасть и первый день окна 90
    # (22.07), и самый ранний понедельник 13 недель выхода контента — до 90 суток назад (21.07)
    tl = _fake_telethon()
    now = datetime.fromisoformat(FRESH_AT)
    earliest = datetime(2026, 7, 21, tzinfo=timezone(timedelta(hours=7)))    # полночь 21.07 своих суток

    def message(id, at):
        return types.SimpleNamespace(id=id, date=at, message=f"Пример поста {id}", views=1, forwards=0,
                                     grouped_id=None, action=None, reactions=None)

    messages = [message(3, now - timedelta(hours=1)),
                message(2, earliest + timedelta(minutes=10)),
                message(1, earliest - timedelta(days=2))]                    # старше POSTS_DAYS — перебор встаёт
    client = FakeClient(tl, messages=messages)
    posts = asyncio.run(tg.fetch_posts(client, ("input", CHANNEL), now))
    assert [p["id"] for p in posts] == [2, 3] and client.read_messages == 3


def test_window_90_right_after_connect(tmp_path):
    # ~92 суток графиков хватает окну 90 сразу: прирост, просмотры, репосты, пришли/ушли, посты
    ctx = _ctx_92(tmp_path)
    daily = telegram.followers_daily(ctx)
    c = telegram.card(ctx, daily)
    # прирост: 1200 сегодня минус график на today − окно; день i графика (с 19.07) — 1000 + i:
    # 12.10 — i = 85, 19.09 — i = 62, 21.07 — i = 2
    assert c["delta"] == {"7": 1200 - 1085, "30": 1200 - 1062, "90": 1200 - 1002}
    v = c["views"]
    # 18.10 по UTC — день снимка, неполный: окна по 17.10; окно 90 — 20.07–17.10, ряд с 19.07 его покрывает
    assert v["end"] == "2026-10-17"
    assert v["total"] == {"7": 7 * 200, "30": 30 * 200, "90": 90 * 200}
    # сравнение 90 с прошлыми 90 требует 180 суток, а их 91: None, а не число за другой срок
    assert v["change"] == {"7": 0.0, "30": 0.0, "90": None}
    assert len(v["spark"]) == SPARK_DAYS and all(value == 200 for _, value in v["spark"])
    assert c["period"]["90"] == [
        {"label": "прирост", "value": 198, "hint": None},
        {"label": "просмотры канала", "value": 18000, "hint": None},
        {"label": "репосты", "value": 90 * 2, "hint": None},
        {"label": "постов", "value": 2, "hint": None},                          # 310 и 300; 299 — до окна
        {"label": "лучший пост", "value": 5000, "hint": POST_URL.format(300)}]   # не 9000 поста за окном
    assert {m["label"]: m["value"] for m in c["period"]["30"]}["лучший пост"] == 410
    assert c["notes"] == [
        "откуда новые за 90 дней: URL 67 %, Search 33 %",
        "сравнение с прошлыми 90 днями появится ≈ 16.01: нужно 180 дней просмотров, накоплено 91"]
    rows = telegram.joined_left(ctx)
    # 90 суток по сегодня: 22.07–18.10 из графика, сегодня Telegram ещё не отдал
    assert len(rows) == SPARK_DAYS and rows[0] == ["2026-07-22", 3, 1] and rows[-2] == ["2026-10-18", 3, 1]
    assert rows[-1] == ["2026-10-19", None, None] and all(r[1:] == [3, 1] for r in rows[:-1])


def test_window_90_comparison_appears_once_snapshots_hold_180_days(tmp_path):
    # снимок 90-суточной давности продолжает свежие графики в прошлое: 181 сутки просмотров
    ctx = _ctx_92(tmp_path, older=True)
    daily = telegram.followers_daily(ctx)
    # день берётся из самого свежего снимка, где он есть: 19.07 — из свежего, 18.07 — из старого
    assert daily["2026-07-19"] == 1000 and daily["2026-07-18"] == 500 + 89 and min(daily) == OLDER_FIRST
    c = telegram.card(ctx, daily)
    # прошлое окно 21.04–19.07: 89 дней старого снимка по 100 и 19.07 свежего — 200, а не 100 старого
    assert c["views"]["change"]["90"] == round(90 * 200 / (89 * 100 + 200) - 1, 4)
    assert c["views"]["total"]["90"] == 90 * 200 and c["delta"]["90"] == 198
    assert c["notes"] == ["откуда новые за 90 дней: URL 67 %, Search 33 %"]   # «—» нигде, объяснять нечего


def test_window_90_none_with_note_when_graph_is_shorter(tmp_path):
    # Telegram отдал график короче 90 суток (молодой канал): у окна 90 — None и заметка, у 7 и 30 — числа
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "telegram-stats", FRESH_AT, _long_stats("2026-09-01", 1000, 200, days=48))  # 01.09–18.10
    c = telegram.card(ctx, telegram.followers_daily(ctx))
    assert c["delta"]["90"] is None and c["delta"]["30"] is not None
    assert c["views"]["total"]["90"] is None and c["views"]["total"]["30"] == 30 * 200
    period = {m["label"]: m["value"] for m in c["period"]["90"]}
    assert period["прирост"] is None and period["просмотры канала"] is None and period["репосты"] is None
    assert c["notes"] == [
        "откуда новые с 01.09: URL 67 %, Search 33 %",
        "прирост за 90 дней — нет: ряд подписчиков начинается 01.09, дальше копится снимками",
        "просмотры и репосты за 90 дней — нет: график Telegram начинается 01.09, дальше копится снимками",
        "сравнение с прошлыми 30 днями появится ≈ 01.11: нужно 60 дней просмотров, накоплено 47"]
    assert telegram.joined_left(ctx)[0] == ["2026-07-22", None, None]       # строки окна есть, дней нет


def test_window_90_survives_snapshot_without_new_parts(tmp_path):
    # снимок без частей, которых в нём могло не быть: ни постов, ни охвата, из графиков — только рост
    ctx = _empty_ctx(tmp_path, {"telegram": {"channel": CHANNEL}})
    append_snapshot(ctx, "telegram-stats", FRESH_AT, {"graphs": {"growth": {"Total followers": {"2026-10-17": 595}}}})
    c = telegram.card(ctx, telegram.followers_daily(ctx))
    assert c["views"] is None and c["audience"] == 595
    assert all(m["value"] is None for w in WINDOWS for m in c["period"][w])
    # ряд подписчиков устарел (ни сегодняшней, ни вчерашней точки): причину «—» называет подсказка
    # прироста, а заметки о короткой истории нет — не в ней дело
    assert [c["period"][w][0]["hint"] for w in WINDOWS] == ["последний снимок — 17.10"] * len(WINDOWS)
    assert c["notes"] == []
    data = render.build(ctx)
    card = data["cards"]["telegram"]
    assert "error" not in card and list(card["delta"]) == list(card["period"]) == list(WINDOWS)
    assert len(data["charts"]["telegram_joined_left"]) == SPARK_DAYS and data["posts"]["telegram"] == {
        "error": "нет снимка с постами"}


def test_growth_window_is_short_by_yesterday_until_todays_snapshot(tmp_path):
    # своих снимков за сегодня нет, график роста — 12–18.10: прирост считается по вчера, окну 7 (11–18.10)
    # не хватает одного дня — заметка называет и его, иначе «—» за 7 дней осталось бы без объяснения
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "telegram-stats", FRESH_AT, _long_stats("2026-10-12", 1000, 200, days=7))
    c = telegram.card(ctx, telegram.followers_daily(ctx))
    assert c["delta"] == {w: None for w in WINDOWS}
    assert all(c["period"][w][0]["hint"] is None for w in WINDOWS)
    assert "прирост за 7, 30 и 90 дней — нет: ряд подписчиков начинается 12.10, дальше копится снимками" in c["notes"]


def test_window_90_with_a_gap_between_snapshots_is_none_with_the_days(tmp_path):
    # машина не собирала с 21.07 по 31.07, дольше, чем отдаёт Telegram: склеенный ряд старше окна 90, но
    # в окне 11 дней без точки. Сумма 79 дней не выдаёт себя за 90, прирост без точки на 21.07 — тоже None
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "telegram-stats", OLDER_AT, _long_stats(OLDER_FIRST, 500, 100))           # 20.04–20.07
    append_snapshot(ctx, "telegram-stats", FRESH_AT, _long_stats("2026-08-01", 1000, 200, days=79))  # 01.08–18.10
    append_snapshot(ctx, "telegram", NOW.isoformat(timespec="seconds"), {"participants": 1200})
    c = telegram.card(ctx, telegram.followers_daily(ctx))
    assert c["views"]["total"] == {"7": 7 * 200, "30": 30 * 200, "90": None}
    assert c["delta"]["30"] == 1200 - (1000 + 49) and c["delta"]["90"] is None      # 19.09 — день 49 свежего
    # окна по 17.10; окно 90 станет полным, когда его первый день уйдёт за 31.07: конец — 29.10, сегодня — 31.10
    assert c["period"]["90"][:3] == [
        {"label": "прирост", "value": None, "hint": "нет снимка за 21.07"},
        {"label": "просмотры канала", "value": None,
         "hint": "нет данных за 21.07 и ещё 10 дн. — окно заполнится к 31.10"},
        {"label": "репосты", "value": None, "hint": None}]                         # та же подсказка — один раз
    assert all(m["hint"] is None for w in ("7", "30") for m in c["period"][w][:3])
    assert c["notes"] == ["откуда новые за 90 дней: URL 67 %, Search 33 %"]   # ряд не короче окна — заметок нет


def test_comparison_note_counts_days_in_a_row_after_a_gap(tmp_path):
    # снимок с графиками 01.04–30.06 и свежий 19.07–18.10: прошлые 90 дней (21.04–19.07) задевают разрыв
    # 01–18.07, сравнения нет. Заметка считает только дни подряд по 17.10 (91), а не 200 дней с 01.04
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "telegram-stats", "2026-06-30T17:45:00+00:00", _long_stats("2026-04-01", 500, 100, days=91))
    append_snapshot(ctx, "telegram-stats", FRESH_AT, _long_stats(FRESH_FIRST, 1000, 200))
    c = telegram.card(ctx, telegram.followers_daily(ctx))
    assert c["views"]["total"]["90"] == 90 * 200 and c["views"]["change"]["90"] is None
    assert "сравнение с прошлыми 90 днями появится ≈ 16.01: нужно 180 дней просмотров, накоплено 91" in c["notes"]


def test_build_window_90_reaches_the_page(tmp_path):
    # вся цепочка: снимок -> data.json; ряды для линий — SPARK_DAYS суток с числами в каждом дне окна 90
    data = render.build(_ctx_92(tmp_path, sources={"telegram": {"channel": CHANNEL}}))
    card = data["cards"]["telegram"]
    assert card["period"]["90"][1] == {"label": "просмотры канала", "value": 18000, "hint": None}
    assert card["views"]["total"]["90"] == 18000 and card["delta"]["90"] == 198
    followers = data["charts"]["followers_daily"]["telegram"]
    assert len(followers) == SPARK_DAYS and all(value is not None for _, value in followers)
    assert sum(1 for row in data["charts"]["telegram_joined_left"] if row[1] is not None) == SPARK_DAYS - 1
