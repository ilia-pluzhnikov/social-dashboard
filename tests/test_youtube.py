"""YouTube: сборщик collectors/youtube.py (без сети — подставной requests) и блок карточки."""
import dataclasses
import json
import os
import re
import sys
import types
from datetime import date, datetime, timedelta, timezone

import pytest

import render
import run
from conftest import COLLECTORS, FIXTURES, NOW, append_snapshot, load_collector, make_config, make_ctx
from socialdash import blocks, jobs, series
from socialdash.blocks import youtube
from socialdash.ctx import Ctx

yt = load_collector("youtube")


def _young(since: str, windows: str = "7, 30 и 90") -> str:
    """Заметка карточки: своих снимков меньше, чем окно изменения подписчиков."""
    return f"изменение подписчиков за {windows} дней неизвестно: история копится с {since}"


def test_parse_report_and_lag():
    resp = {"columnHeaders": [{"name": "day"}, {"name": "views"}, {"name": "estimatedMinutesWatched"},
                              {"name": "subscribersGained"}, {"name": "subscribersLost"}],
            "rows": [["2026-10-15", 12, 30, 1, 0], ["2026-10-16", 8, 20, 0, 1]]}
    daily, through = yt.parse_report(resp)
    assert through == "2026-10-16" and daily["2026-10-15"]["gained"] == 1


def test_card_marks_data_date(ctx_yt):
    c = youtube.card(ctx_yt, youtube.followers_daily(ctx_yt))
    assert "данные по 16.10" in c["notes"]


def test_collector_never_writes_creds():
    src = (COLLECTORS / "youtube.py").read_text(encoding="utf-8")
    for w in ("write_text", ".write(", "json.dump(", '"w"', "'w'"):
        assert w not in src, w


# --- блок ---

def _m(label, value, hint=None):
    return {"label": label, "value": value, "hint": hint}


def _empty_ctx(tmp_path, sources=None) -> Ctx:
    (tmp_path / "data").mkdir()
    return make_ctx(tmp_path / "data", sources=sources)


def _fixture_data() -> dict:
    """data свежего снимка youtube из фикстуры (все части на месте)."""
    lines = (FIXTURES / "youtube" / "youtube.jsonl").read_text(encoding="utf-8").splitlines()
    return json.loads(lines[-1])["data"]


NO_PARTS = {"title": None, "custom_url": None, "subscribers": None, "views_total": None, "videos": None,
            "daily": {}, "data_from": None, "data_through": None}
# «за период»: подписки минус отписки по Analytics — не «прирост» (тот вверху карточки, по своим снимкам)
NET = "подписки − отписки (Analytics)"


def _net(value, through="16.10"):
    """Подписки минус отписки за окно: известное число — с подсказкой, по какой день данные."""
    return _m(NET, value, None if value is None else f"данные по {through}")


EMPTY_PERIOD = [_net(None), _m("просмотры", None), _m("минуты просмотра", None)]
ALL_EMPTY = {w: EMPTY_PERIOD for w in blocks.WINDOWS}
# фикстура — снимки прежнего сборщика: 35 суток Analytics без data_from, в склейке — с 11.09
OLD_REPORT_NOTE = ("за 90 дней нет данных, к прошлым 30 дням не с чем сравнить: в снимках отчёт Analytics "
                   "только с 11.09 — полный придёт со следующим сбором")


def test_card_values(ctx_yt):
    c = youtube.card(ctx_yt, youtube.followers_daily(ctx_yt))
    assert (c["title"], c["handle"], c["audience"]) == ("YouTube", "@example_channel", 24)
    # подписчиков два снимка подряд: изменение ни за одно окно ещё не известно — ряд копится
    assert c["today"] == 1 and c["delta"] == {w: None for w in blocks.WINDOWS}
    # окна — по data_through (16.10), а не по сегодня: 16.09 (1000 просмотров, +50) уже за границей 30 суток
    assert c["period"]["7"] == [_net(2), _m("просмотры", 140), _m("минуты просмотра", 280)]
    assert c["period"]["30"] == [_net(5), _m("просмотры", 370), _m("минуты просмотра", 740)]
    assert c["period"]["90"] == EMPTY_PERIOD          # 35 суток отчёта — не 90: «—», а не сумма за 36 дней
    assert c["pulse"] == _m("просмотры, 7 дней", 140)
    assert c["notes"] == ["данные по 16.10", OLD_REPORT_NOTE, _young("18.10")]
    assert c["days_since_post"] == 2 and c["captured_at"] == "2026-10-18T17:45:30+00:00"


def test_card_windows_are_the_page_windows(ctx_yt):
    c = youtube.card(ctx_yt, youtube.followers_daily(ctx_yt))
    windows = list(blocks.WINDOWS)
    assert list(c["period"]) == windows and list(c["delta"]) == windows
    assert list(c["views"]["total"]) == windows and list(c["views"]["change"]) == windows
    assert len(c["views"]["spark"]) == blocks.SPARK_DAYS and len(c["spark"]) == blocks.SPARK_DAYS


def test_collector_windows_are_the_page_windows():
    # сборщик пакет не импортирует — у него своя копия окон, по ней он выбирает глубину отчёта
    assert yt.WINDOWS == blocks.WINDOWS


def test_handle_comes_from_snapshot_before_setting(tmp_path):
    ctx = _empty_ctx(tmp_path, sources={"youtube": {"handle": "@from_config"}})
    append_snapshot(ctx, "youtube", (NOW - timedelta(days=9)).isoformat(),
                    {**NO_PARTS, "custom_url": "@example_channel"})
    # свежий снимок без канала (часть channel упала): хендл — из прошлого, давность не важна
    append_snapshot(ctx, "youtube", NOW.isoformat(), {**NO_PARTS, "subscribers": 25},
                    errors={"channel": "ReadTimeout"})
    assert youtube.card(ctx, {})["handle"] == "@example_channel"


@pytest.mark.parametrize("setting, expected", [
    ("@example_channel", "@example_channel"),
    ("  example_channel ", "@example_channel"),     # «@» в настройке можно не писать
    ("", ""), (None, ""), (42, ""),
])
def test_handle_falls_back_to_setting_then_empty(tmp_path, setting, expected):
    ctx = _empty_ctx(tmp_path, sources={"youtube": {} if setting is None else {"handle": setting}})
    append_snapshot(ctx, "youtube", NOW.isoformat(), {**NO_PARTS, "subscribers": 25, "custom_url": None})
    assert youtube.card(ctx, {})["handle"] == expected


def test_recent_posts_newest_three_with_views(ctx_yt):
    posts = youtube.recent_posts(ctx_yt)
    assert [p["date"] for p in posts] == ["2026-10-17T09:00:00+00:00", "2026-10-10T09:00:00+00:00",
                                          "2026-09-01T09:00:00+00:00"]           # Z -> +00:00 (Safari)
    first = posts[0]
    assert first["url"] == "https://www.youtube.com/watch?v=fixtureVid3" and len(first["text"]) == 80
    assert first["metrics"] == [_m("просмотры", 31)]
    assert posts[1] == {"date": "2026-10-10T09:00:00+00:00", "text": "Второе видео",
                        "url": "https://www.youtube.com/watch?v=fixtureVid2", "metrics": [_m("просмотры", 120)]}
    assert len(youtube.recent_posts(ctx_yt, n=5)) == 4


def test_recent_posts_skip_unparsable_dates_and_odd_ids(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "youtube", NOW.isoformat(), {**NO_PARTS, "videos": [
        {"id": "a", "published_at": "9999-12-31T23:59:59-23:59", "title": "кривая дата", "views": 1},
        {"id": "b", "title": "без даты", "views": 2}, "не видео",
        {"id": "javascript:alert(1)", "published_at": "2026-10-18T10:00:00Z", "title": "  " + "я" * 100,
         "views": None}]})
    [post] = youtube.recent_posts(ctx)
    assert post["text"] == "я" * 80 and post["url"] is None and post["metrics"] == [_m("просмотры", None)]


def test_parts_fall_back_to_snapshot_up_to_48h(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "youtube", (NOW - timedelta(hours=30)).isoformat(), _fixture_data())
    append_snapshot(ctx, "youtube", (NOW - timedelta(hours=1)).isoformat(), {**NO_PARTS, "subscribers": 25},
                    errors={"analytics": "HTTPError HTTP 403: Forbidden", "videos": "ReadTimeout"})
    c = youtube.card(ctx, youtube.followers_daily(ctx))
    assert c["audience"] == 25 and c["pulse"]["value"] == 140 and c["notes"][0] == "данные по 16.10"
    assert c["period"]["30"][1] == _m("просмотры", 370)
    assert c["days_since_post"] == 2 and len(youtube.recent_posts(ctx)) == 3


def test_fallback_ignores_snapshots_older_than_48h(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "youtube", (NOW - timedelta(hours=49)).isoformat(), _fixture_data())
    append_snapshot(ctx, "youtube", (NOW - timedelta(hours=1)).isoformat(), {**NO_PARTS, "subscribers": 25})
    c = youtube.card(ctx, youtube.followers_daily(ctx))
    assert c["audience"] == 25 and c["pulse"] == _m("просмотры, 7 дней", None)
    assert c["notes"] == [_young("17.10")]
    assert c["period"] == ALL_EMPTY and c["days_since_post"] is None
    assert youtube.recent_posts(ctx) == {"error": "нет снимка с постами"}       # неизвестно — не «видео нет»


def test_latest_snapshot_is_used_whatever_its_age(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "youtube", (NOW - timedelta(days=5)).isoformat(), _fixture_data())
    assert youtube.card(ctx, {})["pulse"]["value"] == 140 and len(youtube.recent_posts(ctx)) == 3


def test_empty_video_list_is_data_not_a_gap(tmp_path):
    # [] — «видео нет» (сборщик так и сказал), а не сбой: фолбэка на прошлый снимок нет
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "youtube", (NOW - timedelta(hours=30)).isoformat(), _fixture_data())
    append_snapshot(ctx, "youtube", (NOW - timedelta(hours=1)).isoformat(), {**_fixture_data(), "videos": []})
    assert youtube.recent_posts(ctx) == [] and youtube.card(ctx, {})["days_since_post"] is None


def test_report_skips_bad_days_and_values(tmp_path):
    ctx = _empty_ctx(tmp_path)
    # отчёт запрошен с 17.09 — ровно 30 суток по 16.10: дни без строки внутри — дни без данных
    append_snapshot(ctx, "youtube", NOW.isoformat(), {**NO_PARTS, "data_from": "2026-09-17",
                                                      "data_through": "2026-10-16", "daily": {
        "2026-10-16": {"views": 5, "minutes": None, "gained": 2, "lost": None},
        "2026-10-15": {"views": True, "minutes": 7, "gained": 1, "lost": 0},
        "2026-10-01": {"views": 100, "minutes": 100, "gained": 10, "lost": 0},     # вне окна 7, в окне 30
        "вчера": {"views": 1000}, "2026-10-14": "строка"}})
    c = youtube.card(ctx, {})
    assert c["period"]["7"] == [_net(1), _m("просмотры", 5), _m("минуты просмотра", 7)]
    assert c["period"]["30"] == [_net(11), _m("просмотры", 105), _m("минуты просмотра", 107)]
    assert c["period"]["90"] == EMPTY_PERIOD                 # 90 суток отчёт не покрывает — не сумма за 30


@pytest.mark.parametrize("through", [None, "кривая", "2026-10-16T00:00:00Z", 20261016])
def test_report_without_valid_data_through_is_no_report(tmp_path, through):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "youtube", NOW.isoformat(), {**_fixture_data(), "data_through": through})
    c = youtube.card(ctx, {})
    assert c["period"]["7"] == EMPTY_PERIOD and c["pulse"]["value"] is None and c["notes"] == []


def test_card_survives_failing_secondary_parts(ctx_yt, monkeypatch, capsys):
    def boom(*_):
        raise KeyError("сломано")
    for name in ("handle", "_report", "_short_report", "history", "_period", "_pulse", "_note", "_gap_note",
                 "_delta_notes", "_videos"):
        monkeypatch.setattr(youtube, name, boom)
    c = youtube.card(ctx_yt, youtube.followers_daily(ctx_yt))
    assert "error" not in c and c["audience"] == 24 and c["handle"] == ""
    assert c["pulse"] == _m("просмотры, 7 дней", None) and c["notes"] == [] and c["days_since_post"] is None
    assert c["period"] == ALL_EMPTY and c["views"] is None
    assert c["captured_at"] == "2026-10-18T17:45:30+00:00"
    assert "KeyError" in capsys.readouterr().err                    # трейсбек в stderr, не на страницу


def test_two_subscriber_counts_on_one_card_are_labelled_apart(tmp_path):
    """Вверху карточки — изменение счётчика подписчиков по своим снимкам ровно за 7 суток по сегодня (+15),
    в «за период» — подписки минус отписки по Analytics за 7 суток по data_through (+7): другой счёт за
    другие дни. Под одной подписью «прирост» два разных числа «за 7 дней» читались бы как ошибка."""
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "youtube", "2026-10-11T17:45:00+00:00", {**NO_PARTS, "subscribers": 100})   # 12.10 своих суток
    append_snapshot(ctx, "youtube", NOW.isoformat(), {**_collected(Analytics()), "subscribers": 115})
    c = youtube.card(ctx, youtube.followers_daily(ctx))
    assert c["delta"]["7"] == 15 and c["period"]["7"][0] == _net(7)       # Analytics: +1 в день, данные по 16.10
    assert c["period"]["7"][0]["hint"] == "данные по 16.10"
    assert c["notes"] == ["данные по 16.10", _young("12.10", "30 и 90")]
    assert all(m["label"] != "прирост" for w in blocks.WINDOWS for m in c["period"][w])


@pytest.mark.parametrize("captured, delta, notes", [
    # ряд старше окон 7 и 30, но на их первый день (12.10 и 19.09) снимка нет; на 21.07 — есть: окно 90 известно
    ({"07-01": 10, "07-20": 12, "10-18": 24}, {"7": None, "30": None, "90": 12},
     ["изменение подписчиков за 7 дней неизвестно: нет снимка за 12.10",
      "изменение подписчиков за 30 дней неизвестно: нет снимка за 19.09"]),
    # ряд устарел: последний снимок — 10.10, ни сегодняшнего, ни вчерашнего нет — причина одна на все окна
    ({"10-09": 20}, {w: None for w in blocks.WINDOWS},
     ["изменение подписчиков за 7, 30 и 90 дней неизвестно: последний снимок — 10.10"]),
    # сегодняшнего снимка ещё нет, окна кончаются вчера (18.10): ряд с 12.10 короче окна 7 (с 11.10) —
    # это короткая история, а не пропуск на границе окна
    ({"10-11": 20, "10-17": 22}, {w: None for w in blocks.WINDOWS},
     ["изменение подписчиков за 7, 30 и 90 дней неизвестно: история копится с 12.10"]),
    # до полного окна 90 (с 21.07) не хватает одних суток: начало ряда — первый день линии, и без заметки
    # «—» остался бы без причины
    ({"07-21": 10, "09-18": 15, "10-11": 20, "10-18": 22}, {"7": 2, "30": 7, "90": None},
     ["изменение подписчиков за 90 дней неизвестно: история копится с 22.07"]),
])
def test_unknown_subscriber_change_is_explained_in_notes(tmp_path, captured, delta, notes):
    # снимки в 17:45 UTC — 00:45 следующих своих суток (UTC+7)
    ctx = _empty_ctx(tmp_path)
    for day, subscribers in captured.items():
        append_snapshot(ctx, "youtube", f"2026-{day}T17:45:00+00:00", {**NO_PARTS, "subscribers": subscribers})
    c = youtube.card(ctx, youtube.followers_daily(ctx))
    assert c["delta"] == delta and c["notes"] == notes


def test_block_survives_no_snapshots(tmp_path):
    ctx = _empty_ctx(tmp_path)
    assert youtube.followers_daily(ctx) == {} and youtube.recent_posts(ctx) == {"error": "нет снимка с постами"}
    c = youtube.card(ctx, {})
    assert c["audience"] is None and c["pulse"] == _m("просмотры, 7 дней", None) and c["notes"] == []
    assert c["period"] == ALL_EMPTY and c["handle"] == "" and c["views"] is None
    assert c["days_since_post"] is None and c["captured_at"] is None


def test_followers_daily_closes_own_day_and_skips_bad_rows(ctx_yt):
    append_snapshot(ctx_yt, "youtube", "кривая", {"subscribers": 1})
    append_snapshot(ctx_yt, "youtube", "2026-10-19T10:00:00+00:00", {"subscribers": None})
    append_snapshot(ctx_yt, "youtube", "2026-10-19T17:31:00+00:00", {"subscribers": 26})    # 00:31 своих суток 20.10
    assert youtube.followers_daily(dataclasses.replace(ctx_yt)) == {
        "2026-10-18": 23, "2026-10-19": 24, "2026-10-20": 26}


def test_block_uses_shared_helpers():
    for name in ("WINDOWS", "num", "parse_time", "metric", "window_sum", "safe_part", "card_base", "latest_part",
                 "captured_at", "is_day", "days_since_post", "post_streak", "views_part", "plural", "delta_gap"):
        assert getattr(youtube, name) is getattr(blocks, name)


def _youtube_only(ctx: Ctx) -> Ctx:
    """Тот же data_dir, но включён только YouTube: страница не зависит от блоков других площадок."""
    return make_ctx(ctx.data_dir, sources={"youtube": {}})


def test_build_wires_youtube_block(ctx_yt):
    data = render.build(_youtube_only(ctx_yt))
    assert data["order"] == ["youtube"]
    card = data["cards"]["youtube"]
    assert card["audience"] == 24 and card["handle"] == "@example_channel" and "goal" not in card
    assert card["notes"] == ["данные по 16.10", OLD_REPORT_NOTE, _young("18.10")]
    assert list(card["period"]) == list(blocks.WINDOWS) and card["period"]["90"] == EMPTY_PERIOD
    assert data["posts"]["youtube"][0]["url"] == "https://www.youtube.com/watch?v=fixtureVid3"


def test_build_youtube_series_failure_keeps_card(ctx_yt, monkeypatch):
    monkeypatch.setattr(youtube, "followers_daily", lambda c: 1 / 0)
    data = render.build(_youtube_only(ctx_yt))
    assert data["cards"]["youtube"]["audience"] is None
    assert data["cards"]["youtube"]["pulse"]["value"] == 140 and isinstance(data["posts"]["youtube"], list)


# --- чистые функции сборщика ---

HEADERS = [{"name": "day", "columnType": "DIMENSION", "dataType": "STRING"},
           {"name": "views", "columnType": "METRIC", "dataType": "INTEGER"},
           {"name": "estimatedMinutesWatched", "columnType": "METRIC", "dataType": "INTEGER"},
           {"name": "subscribersGained", "columnType": "METRIC", "dataType": "INTEGER"},
           {"name": "subscribersLost", "columnType": "METRIC", "dataType": "INTEGER"}]


def test_parse_report_without_rows_is_no_data():
    # rows Analytics не присылает вовсе, когда за период нет данных
    assert yt.parse_report({"kind": "youtubeAnalytics#resultTable", "columnHeaders": HEADERS}) == ({}, None)
    assert yt.parse_report({"columnHeaders": HEADERS, "rows": []}) == ({}, None)


def test_parse_report_maps_columns_by_name_and_skips_bad_rows():
    headers = [HEADERS[3], HEADERS[0], HEADERS[4], HEADERS[1], HEADERS[2]]     # порядок столбцов — любой
    daily, through = yt.parse_report({"columnHeaders": headers, "rows": [
        [0, "2026-10-16", 1, 8, 20.5],
        [1, "кривая", 0, 1, 1], [1, "2026-10-14"], "строка", None,
        [True, "2026-10-15", 0, "12", 30]]})
    assert daily == {"2026-10-16": {"views": 8, "minutes": 20.5, "gained": 0, "lost": 1},
                     "2026-10-15": {"views": None, "minutes": 30, "gained": None, "lost": 0}}
    assert through == "2026-10-16"


def test_parse_report_without_headers_or_columns_raises():
    with pytest.raises(yt.Reported, match="нет поля columnHeaders"):
        yt.parse_report({"rows": []})
    with pytest.raises(yt.Reported, match="^нет столбца subscribersLost$"):
        yt.parse_report({"columnHeaders": HEADERS[:4], "rows": []})
    with pytest.raises(yt.Reported, match="^нет столбцов: day, views$"):
        yt.parse_report({"columnHeaders": HEADERS[2:], "rows": []})
    with pytest.raises(yt.Reported, match="нет поля rows"):
        yt.parse_report({"columnHeaders": HEADERS, "rows": {"2026-10-16": 1}})


# --- сборщик без сети: подставной requests ---

REFRESH = "1//fake-refresh-token"           # короткие: не похожи на шаблоны secret_scan
CLIENT_SECRET = "fake-client-pass"
CLIENT_ID = "1234-fake.apps.googleusercontent.com"
ACCESS = "ya29.fake-access"
STALE = "ya29.stale-access"                 # access-токен из файла: сборщик его не берёт
TOKEN_URI = "https://oauth2.googleapis.com/token"
# лишние поля (формат authorized_user от google-auth) сборщику не мешают
CREDS = {"token": STALE, "refresh_token": REFRESH, "token_uri": TOKEN_URI, "client_id": CLIENT_ID,
         "client_secret": CLIENT_SECRET, "scopes": ["https://www.googleapis.com/auth/youtube.readonly"],
         "universe_domain": "googleapis.com", "account": "", "expiry": "2026-10-01T00:00:00Z"}
SECRETS = (REFRESH, CLIENT_SECRET, ACCESS, STALE, CLIENT_ID)
DATA_API = "https://www.googleapis.com/youtube/v3"
ANALYTICS = "https://youtubeanalytics.googleapis.com/v2/reports"
UPLOADS = "UUfixtureUploads"
NO_TIME = "нет времени (бюджет 120 с)"
CHANNEL_TITLE, CUSTOM_URL = "Пример канала", "@example_channel"


def _status(privacy, **extra) -> dict:
    return {"uploadStatus": "processed", "privacyStatus": privacy, "license": "youtube", **extra}


PUBLIC = _status("public")
VIDEO_ITEMS = [
    {"id": "fixtureVid1", "snippet": {"publishedAt": "2026-09-01T09:00:00Z", "title": "Первое видео",
                                      "description": "SECRET_DESCRIPTION", "tags": ["SECRET_TAG"]},
     "statistics": {"viewCount": "400", "likeCount": "9", "commentCount": "1"}, "status": PUBLIC},
    {"id": "fixtureVid3", "snippet": {"publishedAt": "2026-10-17T09:00:00Z", "title": "  " + "я" * 120,
                                      "channelTitle": CHANNEL_TITLE},
     "statistics": {"viewCount": "31"}, "status": PUBLIC},
    {"id": "fixtureVid2", "snippet": {"publishedAt": "2026-10-10T09:00:00Z", "title": "Второе видео"},
     "statistics": {"viewCount": "120"}, "status": PUBLIC},
]
PLAYLIST_IDS = ["fixtureVid3", "fixtureVid2", "fixtureVid1"]      # uploads-плейлист: новые первыми
VIDEOS = [{"id": "fixtureVid3", "published_at": "2026-10-17T09:00:00Z", "title": "я" * 80, "views": 31},
          {"id": "fixtureVid2", "published_at": "2026-10-10T09:00:00Z", "title": "Второе видео", "views": 120},
          {"id": "fixtureVid1", "published_at": "2026-09-01T09:00:00Z", "title": "Первое видео", "views": 400}]
DAILY = {"2026-10-15": {"views": 12, "minutes": 30, "gained": 1, "lost": 0},
         "2026-10-16": {"views": 8, "minutes": 20, "gained": 0, "lost": 1}}


class Resp:
    def __init__(self, payload, status=200):
        self.payload, self.status_code = payload, status

    def raise_for_status(self):
        pass

    def json(self):
        if isinstance(self.payload, Exception):
            raise self.payload                   # тело не JSON (HTML-страница 502)
        return self.payload


class HTTPError(Exception):
    """Как requests.HTTPError: в тексте URL запроса, в response — код и error.message Google."""
    def __init__(self, url, status=403, message="Forbidden"):
        super().__init__(f"{status} Client Error: Forbidden for url: {url}")
        self.response = types.SimpleNamespace(
            status_code=status, json=lambda: {"error": {"code": status, "message": message, "status": "X"}})


class ConnectionError(Exception):   # noqa: A001 — имя как у requests: оно и попадёт в errors
    pass


class ReadTimeout(Exception):
    pass


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now


PARTS = {TOKEN_URI: "token", f"{DATA_API}/channels": "channel", f"{DATA_API}/playlistItems": "playlist",
         f"{DATA_API}/videos": "videos", ANALYTICS: "analytics"}


class FakeGoogle:
    """requests без сети: post — token-эндпоинт, get — Data API и Analytics.
    fail: часть -> исключение; answers: часть -> payload (у token — Resp); tick — «секунды»
    на запрос по подставным часам clock."""

    def __init__(self, fail=None, answers=None, clock=None, tick=0.0):
        self.fail, self.answers = fail or {}, answers or {}
        self.clock, self.tick, self.calls = clock, tick, []

    def _call(self, url, **kwargs):
        part = PARTS[url]
        self.calls.append({"part": part, "url": url, **kwargs})
        if self.clock:
            self.clock.now += self.tick
        if part in self.fail:
            raise self.fail[part]
        return self.answers.get(part, self.default(part))

    def post(self, url, data=None, headers=None, params=None, timeout=None):
        answer = self._call(url, data=data, headers=headers, params=params, timeout=timeout)
        return answer if isinstance(answer, Resp) else Resp(answer)

    def get(self, url, params=None, headers=None, timeout=None):
        return Resp(self._call(url, params=dict(params or {}), headers=headers, timeout=timeout))

    @staticmethod
    def default(part):
        if part == "token":
            return {"access_token": ACCESS, "expires_in": 3599, "scope": "x", "token_type": "Bearer"}
        if part == "channel":
            return {"kind": "youtube#channelListResponse", "items": [{
                "id": "UCfixture",
                "snippet": {"title": CHANNEL_TITLE, "customUrl": CUSTOM_URL, "description": "SECRET_DESCRIPTION",
                            "publishedAt": "2020-01-01T00:00:00Z", "country": "XX",
                            "thumbnails": {"default": {"url": "https://example.com/avatar.jpg"}}},
                "statistics": {"viewCount": "1540", "subscriberCount": "24",
                               "hiddenSubscriberCount": False, "videoCount": "3"},
                "contentDetails": {"relatedPlaylists": {"likes": "", "uploads": UPLOADS}}}]}
        if part == "playlist":
            return {"items": [{"contentDetails": {"videoId": vid}} for vid in PLAYLIST_IDS]}
        if part == "videos":
            return {"items": VIDEO_ITEMS}
        return {"kind": "youtubeAnalytics#resultTable", "columnHeaders": HEADERS,
                "rows": [["2026-10-15", 12, 30, 1, 0], ["2026-10-16", 8, 20, 0, 1]]}

    def of(self, part):
        [call] = [c for c in self.calls if c["part"] == part]
        return call


def _setup(tmp_path, monkeypatch, google, creds=None):
    path = tmp_path / "youtube.json"
    path.write_text(json.dumps(CREDS if creds is None else creds), encoding="utf-8")
    monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(get=google.get, post=google.post))
    if google.clock:
        monkeypatch.setattr(yt, "time", google.clock)
    return google


def _run(tmp_path, capsys, argv=None, secrets=SECRETS) -> tuple[int, str, str]:
    """main с --creds на файл из _setup (или с argv) -> (код, stdout, stderr); секретов в выводе нет."""
    code = yt.main(["--creds", str(tmp_path / "youtube.json")] if argv is None else argv)
    out, err = capsys.readouterr()
    for secret in secrets:
        assert secret[:16] not in out + err
    return code, out, err


def _snap(tmp_path, capsys) -> dict:
    code, out, _ = _run(tmp_path, capsys)
    assert code == 0 and out.count("\n") == 1
    return json.loads(out)


def test_snapshot(tmp_path, monkeypatch, capsys):
    google = _setup(tmp_path, monkeypatch, FakeGoogle())
    snap = _snap(tmp_path, capsys)
    assert snap["v"] == 1 and snap["source"] == "youtube" and snap["errors"] == {}
    data = snap["data"]
    assert list(data) == ["title", "custom_url", "subscribers", "views_total", "videos", "daily", "data_from",
                          "data_through"]
    assert (data["title"], data["custom_url"]) == (CHANNEL_TITLE, CUSTOM_URL)
    assert data["subscribers"] == 24 and data["views_total"] == 1540          # Data API отдаёт счётчики строкой
    assert data["videos"] == VIDEOS                                           # порядок плейлиста, только 4 поля
    assert data["daily"] == DAILY and data["data_through"] == "2026-10-16"
    # первый запрошенный день, а не первый пришедший: по нему блок отличает «нет строки» от «не просили»
    assert data["data_from"] == google.of("analytics")["params"]["startDate"]
    for leftover in ("SECRET_DESCRIPTION", "SECRET_TAG", "avatar.jpg", "UCfixture"):
        assert leftover not in json.dumps(snap), leftover


def test_requests_shape(tmp_path, monkeypatch, capsys):
    google = _setup(tmp_path, monkeypatch, FakeGoogle())
    before = datetime.now(timezone.utc).date()
    _snap(tmp_path, capsys)
    after = datetime.now(timezone.utc).date()
    assert [c["part"] for c in google.calls] == ["token", "channel", "playlist", "videos", "analytics"]
    token = google.of("token")
    assert token["url"] == TOKEN_URI and token["timeout"] == 20                 # refresh — только в памяти
    assert token["data"] == {"grant_type": "refresh_token", "refresh_token": REFRESH,
                             "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET}
    assert token["headers"] is None and token["params"] is None               # секреты — только в теле формы
    for call in google.calls[1:]:
        assert call["headers"] == {"Authorization": f"Bearer {ACCESS}"} and call["timeout"] == 20
        assert not any(s in call["url"] + json.dumps(call["params"]) for s in SECRETS), call["part"]
    # название и хендл канала — тем же запросом, что и счётчики: квота не растёт
    assert google.of("channel")["params"] == {"part": "snippet,statistics,contentDetails", "mine": "true"}
    assert google.of("playlist")["params"] == {"part": "contentDetails", "playlistId": UPLOADS, "maxResults": 50}
    assert google.of("videos")["params"] == {"part": "snippet,statistics,status", "id": ",".join(PLAYLIST_IDS)}
    a = google.of("analytics")["params"]
    assert {k: a[k] for k in ("ids", "metrics", "dimensions", "sort")} == {
        "ids": "channel==MINE", "metrics": "views,estimatedMinutesWatched,subscribersGained,subscribersLost",
        "dimensions": "day", "sort": "day"}
    assert date.fromisoformat(a["endDate"]) in (before, after)
    # 186 суток по сегодня: окно 90 и такое же прошлое окно по data_through, плюс 6 суток на отставание
    # Analytics — один запрос, строка на день
    assert date.fromisoformat(a["endDate"]) - date.fromisoformat(a["startDate"]) == timedelta(days=185)
    assert "maxResults" not in a                 # отчёт по дням не режется на страницы


def test_creds_file_is_left_untouched(tmp_path, monkeypatch, capsys):
    _setup(tmp_path, monkeypatch, FakeGoogle())
    path = tmp_path / "youtube.json"
    raw, mtime = path.read_bytes(), path.stat().st_mtime_ns
    _snap(tmp_path, capsys)
    assert path.read_bytes() == raw and path.stat().st_mtime_ns == mtime and list(tmp_path.iterdir()) == [path]


def test_collector_accepts_exactly_the_runner_arguments(tmp_path, monkeypatch, capsys):
    """Аргументы, которые раннер собирает из конфига (socialdash/jobs.py), сборщик принимает как есть."""
    config = make_config(tmp_path, sources={"youtube": {"handle": "@example_channel"}})
    job = jobs.BY_KEY["youtube"]
    google = _setup(tmp_path, monkeypatch, FakeGoogle())
    config.secrets_dir.mkdir()
    (tmp_path / "youtube.json").replace(config.secret("youtube.json"))
    code, out, err = _run(tmp_path, capsys, argv=jobs.args(job, config))
    assert (code, err) == (0, "") and json.loads(out)["data"]["subscribers"] == 24
    assert google.calls and job.needs == ("youtube.json",)


@pytest.mark.parametrize("argv", [[], ["--creds"], ["daily", "--creds", "x.json"], ["--creds", "x.json", "--days", "35"]])
def test_bad_arguments_exit_2_with_usage_and_without_requests(tmp_path, monkeypatch, capsys, argv):
    google = _setup(tmp_path, monkeypatch, FakeGoogle())
    code, out, err = _run(tmp_path, capsys, argv=argv)
    assert (code, out) == (2, "") and "usage" in err and "--creds" in err and google.calls == []


def test_without_requests_library_exits_1_with_hint(tmp_path, monkeypatch, capsys):
    _setup(tmp_path, monkeypatch, FakeGoogle())
    monkeypatch.setitem(sys.modules, "requests", None)          # import requests -> ImportError
    code, out, err = _run(tmp_path, capsys)
    assert (code, out) == (1, "") and err.strip() == yt.NO_REQUESTS
    # голого python в macOS и Linux часто нет, а в Windows это глобальный Python без requests
    venv = r".venv\Scripts\python.exe" if os.name == "nt" else ".venv/bin/python"
    assert yt.VENV_PYTHON == venv and f"{venv} -m pip install -r requirements.txt" in err


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])   # Блокнот «UTF-8 с BOM», PowerShell 5.1
def test_creds_saved_with_bom_or_utf16_are_read(tmp_path, encoding):
    path = tmp_path / "youtube.json"
    path.write_text(json.dumps(CREDS), encoding=encoding)
    assert yt.load_creds(str(path)) == CREDS


@pytest.mark.parametrize("field", ["refresh_token", "client_id", "client_secret", "token_uri"])
def test_missing_cred_field_exits_1_naming_only_the_field(tmp_path, monkeypatch, capsys, field):
    google = _setup(tmp_path, monkeypatch, FakeGoogle(), creds={k: v for k, v in CREDS.items() if k != field})
    code, out, err = _run(tmp_path, capsys)
    assert (code, out, err.strip()) == (1, "", f"youtube.json: нет поля {field}") and google.calls == []


def test_empty_or_non_string_cred_fields_count_as_missing(tmp_path, monkeypatch, capsys):
    google = _setup(tmp_path, monkeypatch, FakeGoogle(), creds={**CREDS, "refresh_token": "", "client_secret": 7})
    code, out, err = _run(tmp_path, capsys)
    assert (code, out, err.strip()) == (1, "", "youtube.json: нет полей: refresh_token, client_secret")
    assert google.calls == []


@pytest.mark.parametrize("content, problem", [
    (None, "FileNotFoundError — файл создаёт scripts/youtube_login.py"),
    ('{"client_secret": "' + CLIENT_SECRET + '", ', "JSONDecodeError"),     # текст ошибки цитировал бы ключ
    ("[]", "не объект"),
])
def test_missing_or_broken_creds_file_exits_1(tmp_path, monkeypatch, capsys, content, problem):
    google = _setup(tmp_path, monkeypatch, FakeGoogle())
    path = tmp_path / "private" / "broken.json"
    path.parent.mkdir()
    if content is not None:
        path.write_text(content, encoding="utf-8")
    code, out, err = _run(tmp_path, capsys, argv=["--creds", str(path)])
    # только имя файла: полный путь показал бы имя пользователя в status.json и на странице
    assert (code, out, err.strip()) == (1, "", f"broken.json: {problem}") and google.calls == []


def test_refresh_failure_exits_1_with_short_error_code_and_relogin_hint(tmp_path, monkeypatch, capsys):
    google = _setup(tmp_path, monkeypatch, FakeGoogle(answers={"token": Resp(
        {"error": "invalid_grant", "error_description": "Token has been expired or revoked."}, 400)}))
    code, out, err = _run(tmp_path, capsys)
    assert (code, out) == (1, "") and err.startswith("token: refresh HTTP 400: invalid_grant")
    assert f"{yt.VENV_PYTHON} scripts/youtube_login.py --client" in err and "expired" not in err
    assert run.scrub(err.encode("utf-8")) == err.strip()                   # подсказка доходит до status.json целой
    assert [c["part"] for c in google.calls] == ["token"]                    # без access-токена дальше не идём


@pytest.mark.parametrize("payload", [
    {"error": f"bad {CLIENT_SECRET}", "error_description": REFRESH},          # не короткий код — не печатаем
    {"error": {"message": REFRESH}},
    {"error": "x" * 41},
    {"error_description": CLIENT_SECRET},
    ValueError("не JSON"),
])
def test_refresh_error_body_never_leaks(tmp_path, monkeypatch, capsys, payload):
    _setup(tmp_path, monkeypatch, FakeGoogle(answers={"token": Resp(payload, 401)}))
    code, out, err = _run(tmp_path, capsys)
    assert (code, out, err.strip()) == (1, "", "token: refresh HTTP 401")


def test_refresh_network_failure_exits_1_scrubbed(tmp_path, monkeypatch, capsys):
    failure = ConnectionError(f"Max retries exceeded with url: {TOKEN_URI}?refresh_token={REFRESH}")
    _setup(tmp_path, monkeypatch, FakeGoogle(fail={"token": failure}))
    code, out, err = _run(tmp_path, capsys)
    assert (code, out, err.strip()) == (1, "", "token: ConnectionError")


@pytest.mark.parametrize("payload", [{"token_type": "Bearer"}, {"access_token": ""}, ["x"], ValueError("не JSON")])
def test_refresh_without_access_token_exits_1(tmp_path, monkeypatch, capsys, payload):
    _setup(tmp_path, monkeypatch, FakeGoogle(answers={"token": Resp(payload)}))
    code, out, err = _run(tmp_path, capsys)
    assert (code, out, err.strip()) == (1, "", "token: нет поля access_token")


def test_analytics_failure_keeps_data_api(tmp_path, monkeypatch, capsys):
    url = f"{ANALYTICS}?ids=channel==MINE&metrics=views"
    _setup(tmp_path, monkeypatch, FakeGoogle(fail={"analytics": HTTPError(url, 403, "Forbidden")}))
    snap = _snap(tmp_path, capsys)
    assert snap["errors"] == {"analytics": "HTTPError HTTP 403: Forbidden"}
    assert snap["data"] == {"title": CHANNEL_TITLE, "custom_url": CUSTOM_URL, "subscribers": 24,
                            "views_total": 1540, "videos": VIDEOS, "daily": {}, "data_from": None,
                            "data_through": None}


def test_channel_failure_keeps_analytics(tmp_path, monkeypatch, capsys):
    google = _setup(tmp_path, monkeypatch, FakeGoogle(fail={"channel": ReadTimeout()}))
    snap = _snap(tmp_path, capsys)
    assert snap["errors"] == {"channel": "ReadTimeout", "videos": "нет uploads-плейлиста"}
    assert snap["data"] == {**NO_PARTS, "daily": DAILY, "data_through": "2026-10-16",
                            "data_from": google.of("analytics")["params"]["startDate"]}
    assert [c["part"] for c in google.calls] == ["token", "channel", "analytics"]


@pytest.mark.parametrize("part", ["playlist", "videos"])
def test_videos_failure_keeps_channel_and_analytics(tmp_path, monkeypatch, capsys, part):
    _setup(tmp_path, monkeypatch, FakeGoogle(fail={part: ReadTimeout()}))
    snap = _snap(tmp_path, capsys)
    assert snap["errors"] == {"videos": "ReadTimeout"}
    assert snap["data"]["videos"] is None and snap["data"]["subscribers"] == 24 and snap["data"]["daily"] == DAILY


def test_exit_1_when_every_part_fails(tmp_path, monkeypatch, capsys):
    _setup(tmp_path, monkeypatch, FakeGoogle(fail={"channel": ReadTimeout(), "analytics": ReadTimeout()}))
    code, out, err = _run(tmp_path, capsys)
    assert (code, out) == (1, "")
    assert err.strip() == "channel: ReadTimeout; videos: нет uploads-плейлиста; analytics: ReadTimeout"


def test_answers_without_expected_fields_go_to_errors(tmp_path, monkeypatch, capsys):
    channel = {"items": [{"statistics": {"viewCount": "1540", "hiddenSubscriberCount": True},
                          "contentDetails": {"relatedPlaylists": {"uploads": UPLOADS}}}]}
    videos = {"items": [{"id": "fixtureVid3", "snippet": {"publishedAt": "2026-10-17T09:00:00Z", "title": "t"},
                         "statistics": {}, "status": PUBLIC},
                        {"id": "fixtureVid2", "snippet": {"title": "t2"}, "statistics": {"viewCount": "5"},
                         "status": PUBLIC}]}
    _setup(tmp_path, monkeypatch, FakeGoogle(answers={"channel": channel, "videos": videos,
                                                      "analytics": {"kind": "youtubeAnalytics#resultTable"}}))
    snap = _snap(tmp_path, capsys)
    assert snap["errors"] == {"channel": "нет полей: title, subscriberCount",
                              "videos": "нет полей: publishedAt, viewCount; нет 1 из 3 видео",
                              "analytics": "нет поля columnHeaders"}
    assert snap["data"] == {**NO_PARTS, "views_total": 1540, "videos": [
        {"id": "fixtureVid3", "published_at": "2026-10-17T09:00:00Z", "title": "t", "views": None},
        {"id": "fixtureVid2", "published_at": None, "title": "t2", "views": 5}]}


@pytest.mark.parametrize("snippet, title, custom_url", [
    ({"title": "  " + "к" * 120 + " "}, "к" * 100, None),        # хендла нет — не ошибка
    ({"title": CHANNEL_TITLE, "customUrl": "  "}, CHANNEL_TITLE, None),
    ({"title": CHANNEL_TITLE, "customUrl": 7}, CHANNEL_TITLE, None),
])
def test_channel_without_handle_is_not_an_error(tmp_path, monkeypatch, capsys, snippet, title, custom_url):
    channel = FakeGoogle.default("channel")
    channel["items"][0]["snippet"] = snippet
    _setup(tmp_path, monkeypatch, FakeGoogle(answers={"channel": channel}))
    snap = _snap(tmp_path, capsys)
    assert snap["errors"] == {} and (snap["data"]["title"], snap["data"]["custom_url"]) == (title, custom_url)


@pytest.mark.parametrize("channel, errors, subscribers", [
    ({"items": []}, {"channel": "нет канала", "videos": "нет uploads-плейлиста"}, None),
    ({"error": "нет items"}, {"channel": "нет поля items", "videos": "нет uploads-плейлиста"}, None),
    ({"items": [{"snippet": {"title": CHANNEL_TITLE}, "statistics": {"subscriberCount": "24", "viewCount": "1540"}}]},
     {"videos": "нет uploads-плейлиста"}, 24),
])
def test_channel_without_items_or_uploads(tmp_path, monkeypatch, capsys, channel, errors, subscribers):
    _setup(tmp_path, monkeypatch, FakeGoogle(answers={"channel": channel}))
    snap = _snap(tmp_path, capsys)
    assert snap["errors"] == errors and snap["data"]["subscribers"] == subscribers
    assert snap["data"]["videos"] is None and snap["data"]["daily"] == DAILY


# под OAuth владельца uploads-плейлист отдаёт и приватные, и запланированные, и видео по ссылке
MIXED_IDS = ["fixtureVid6", "fixtureVid5", "fixtureVid4", "fixtureVid3", "fixtureVid2"]
MIXED_ITEMS = [
    {"id": "fixtureVid6", "snippet": {"publishedAt": "2026-10-19T08:00:00Z", "title": "Приватное видео"},
     "statistics": {"viewCount": "0"}, "status": _status("private")},
    {"id": "fixtureVid5", "snippet": {"publishedAt": "2026-10-18T08:00:00Z", "title": "Запланированное"},
     "statistics": {"viewCount": "0"}, "status": _status("private", publishAt="2026-10-25T09:00:00Z")},
    {"id": "fixtureVid4", "snippet": {"publishedAt": "2026-10-18T07:00:00Z", "title": "По ссылке"},
     "statistics": {"viewCount": "3"}, "status": _status("unlisted")},
    VIDEO_ITEMS[1], VIDEO_ITEMS[2],
]
MIXED = {"playlist": {"items": [{"contentDetails": {"videoId": vid}} for vid in MIXED_IDS]},
         "videos": {"items": MIXED_ITEMS}}


def test_only_public_videos_reach_snapshot(tmp_path, monkeypatch, capsys):
    google = _setup(tmp_path, monkeypatch, FakeGoogle(answers=MIXED))
    snap = _snap(tmp_path, capsys)
    assert snap["errors"] == {} and snap["data"]["videos"] == VIDEOS[:2]       # private, scheduled, unlisted — нет
    assert all(set(row) == {"id", "published_at", "title", "views"} for row in snap["data"]["videos"])
    assert "privacyStatus" not in json.dumps(snap)                            # status в снимок не пишется
    assert google.of("videos")["params"]["part"].split(",") == ["snippet", "statistics", "status"]


def test_no_public_videos_is_an_empty_list(tmp_path, monkeypatch, capsys):
    _setup(tmp_path, monkeypatch, FakeGoogle(answers={**MIXED, "videos": {"items": MIXED_ITEMS[:3]}}))
    snap = _snap(tmp_path, capsys)
    assert snap["data"]["videos"] == [] and snap["errors"] == {"videos": "нет 2 из 5 видео"}


@pytest.mark.parametrize("status", ["нет", {}, {"uploadStatus": "processed"}, {"privacyStatus": ""},
                                    {"privacyStatus": 1}, "public"])
def test_video_without_privacy_status_goes_to_errors_and_is_left_out(tmp_path, monkeypatch, capsys, status):
    first = {k: v for k, v in VIDEO_ITEMS[1].items() if k != "status"}
    if status != "нет":
        first["status"] = status
    _setup(tmp_path, monkeypatch, FakeGoogle(answers={"videos": {"items": [first, VIDEO_ITEMS[2], VIDEO_ITEMS[0]]}}))
    snap = _snap(tmp_path, capsys)
    assert snap["data"]["videos"] == VIDEOS[1:]
    assert snap["errors"] == {"videos": "у 1 видео нет status.privacyStatus"}


def test_video_problems_join_into_one_errors_entry(tmp_path, monkeypatch, capsys):
    items = [{**VIDEO_ITEMS[1], "statistics": {}}, {k: v for k, v in VIDEO_ITEMS[2].items() if k != "status"}]
    _setup(tmp_path, monkeypatch, FakeGoogle(answers={"videos": {"items": items}}))
    snap = _snap(tmp_path, capsys)
    assert snap["errors"] == {"videos": "нет поля viewCount; нет 1 из 3 видео; у 1 видео нет status.privacyStatus"}
    assert snap["data"]["videos"] == [{**VIDEOS[0], "views": None}]


def test_days_since_post_counts_last_public_not_fresher_private(tmp_path, monkeypatch, capsys):
    _setup(tmp_path, monkeypatch, FakeGoogle(answers=MIXED))
    data = _snap(tmp_path, capsys)["data"]
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "youtube", NOW.isoformat(), data)
    c = youtube.card(ctx, youtube.followers_daily(ctx))
    assert c["days_since_post"] == 2                     # public 17.10; приватное видео 19.10 дало бы 0
    assert c["handle"] == CUSTOM_URL                     # снимок сборщика доходит до карточки
    assert [p["url"] for p in youtube.recent_posts(ctx)] == ["https://www.youtube.com/watch?v=fixtureVid3",
                                                             "https://www.youtube.com/watch?v=fixtureVid2"]


def test_no_videos_yet(tmp_path, monkeypatch, capsys):
    google = _setup(tmp_path, monkeypatch, FakeGoogle(answers={"playlist": {"items": []}}))
    snap = _snap(tmp_path, capsys)
    assert snap["errors"] == {} and snap["data"]["videos"] == []
    assert [c["part"] for c in google.calls] == ["token", "channel", "playlist", "analytics"]


def test_playlist_without_items_goes_to_errors(tmp_path, monkeypatch, capsys):
    google = _setup(tmp_path, monkeypatch, FakeGoogle(answers={"playlist": {"kind": "x"}}))
    snap = _snap(tmp_path, capsys)
    assert snap["errors"] == {"videos": "нет поля items"} and snap["data"]["videos"] is None
    assert "videos" not in [c["part"] for c in google.calls]


LONG = {"refresh_token": "1//R" + "q" * 200, "client_secret": "cs-S" + "q" * 200,   # ≥ 200 символов,
        "access_token": "tok-A" + "q" * 200}                                         # шаблонам secret_scan не отвечают


def _long_creds_google(fail) -> tuple[dict, FakeGoogle]:
    creds = {**CREDS, "refresh_token": LONG["refresh_token"], "client_secret": LONG["client_secret"]}
    return creds, FakeGoogle(fail=fail, answers={"token": {"access_token": LONG["access_token"]}})


@pytest.mark.parametrize("which", list(LONG))
@pytest.mark.parametrize("pad", [0, 150, 170, 176])     # от секрета после обрезки до 200 остаётся 180, 30, 10, 4
def test_long_secret_quoted_in_error_is_cut_by_prefix(tmp_path, monkeypatch, capsys, which, pad):
    creds, google = _long_creds_google({"analytics": HTTPError(ANALYTICS, 403, "a" * pad + LONG[which])})
    _setup(tmp_path, monkeypatch, google, creds=creds)
    code, out, err = _run(tmp_path, capsys, secrets=SECRETS + tuple(LONG.values()))
    assert code == 0 and json.loads(out)["errors"]["analytics"] == "HTTPError HTTP 403: " + "a" * pad + "***"
    assert LONG[which][:4] not in out + err and "qqqq" not in out + err


def test_long_secret_never_reaches_stderr(tmp_path, monkeypatch, capsys):
    creds, google = _long_creds_google({"channel": HTTPError(DATA_API, 400, f"bad {LONG['client_secret']} x"),
                                        "analytics": HTTPError(ANALYTICS, 401, f"bad {LONG['access_token']}")})
    _setup(tmp_path, monkeypatch, google, creds=creds)
    code, out, err = _run(tmp_path, capsys, secrets=SECRETS + tuple(LONG.values()))
    assert (code, out) == (1, "") and "qqqq" not in err
    assert err.strip() == ("channel: HTTPError HTTP 400: bad ***; videos: нет uploads-плейлиста; "
                           "analytics: HTTPError HTTP 401: bad ***")


def test_request_timeout_shrinks_to_what_is_left_of_budget(tmp_path, monkeypatch, capsys):
    # запросы стартуют на 0, 37, 74 и 111 с: четвёртому остаётся 9 с из 120; к Analytics (148 с) бюджет исчерпан
    google = _setup(tmp_path, monkeypatch, FakeGoogle(clock=Clock(), tick=37))
    snap = _snap(tmp_path, capsys)
    assert [c["timeout"] for c in google.calls] == [20, 20, 20, 9]
    assert snap["errors"] == {"analytics": NO_TIME} and snap["data"]["videos"] == VIDEOS
    assert snap["data"]["daily"] == {} and snap["data"]["data_through"] is None and snap["data"]["data_from"] is None
    budget = yt.Budget(120)                                  # те же подставные часы
    google.clock.now += 119.5
    assert budget.timeout(yt.TIMEOUT) == 1                   # меньше секунды не даём


def test_budget_cuts_the_tail_and_still_ships_snapshot(tmp_path, monkeypatch, capsys):
    # каждый запрос «идёт» 60 с: после второго бюджет 120 с исчерпан — дальше ни одного запроса
    google = _setup(tmp_path, monkeypatch, FakeGoogle(clock=Clock(), tick=60))
    snap = _snap(tmp_path, capsys)
    assert [c["part"] for c in google.calls] == ["token", "channel"]
    assert snap["errors"] == {"videos": NO_TIME, "analytics": NO_TIME} and snap["data"]["subscribers"] == 24


def test_budget_and_request_timeout_fit_runner_limit():
    # запрос, начатый на последней секунде бюджета, идёт до ≈ 2 × TIMEOUT: скалярный timeout requests
    # задаёт connect и read по отдельности. Старт интерпретатора покрывает запас раннера сверх срока задания
    job = jobs.BY_KEY["youtube"]
    assert yt.BUDGET + 2 * yt.TIMEOUT <= job.timeout and run.GRACE > 0
    assert yt.NO_TIME == NO_TIME and job.script == "youtube.py"


def test_collector_carries_reference_snippet_verbatim():
    snippet = (COLLECTORS / "common_snippet.md").read_text(encoding="utf-8")
    [code] = re.findall(r"```python\n(.*?)```", snippet, flags=re.S)
    source = (COLLECTORS / "youtube.py").read_text(encoding="utf-8")
    assert "def scrub_error" in code and "def emit" in code and code in source
    # redact и его константы — тоже дословно по эталону (второй блок, «python redact»)
    [redact] = re.findall(r"```python redact\n(.*?)```", snippet, flags=re.S)
    assert "def redact" in redact and "SECRET_HEAD = " in redact and redact in source
    assert source.count("def redact") == 1 and source.count("SECRET_HEAD = ") == 1
    assert "googleapiclient" not in source and "google.oauth2" not in source


def test_public_video_behind_ten_private_uploads_is_found(tmp_path, monkeypatch, capsys):
    """Десять последних загрузок — приватные, публичное видео одиннадцатое: выборка 50 (та же
    единица квоты) его видит, и у карточки есть «дней с последнего видео»."""
    ids = [f"private{i:02d}" for i in range(10)] + ["fixtureVid3"]
    hidden = [{"id": vid, "snippet": {"publishedAt": "2026-10-18T09:00:00Z", "title": "приватное"},
               "statistics": {"viewCount": "0"}, "status": _status("private")} for vid in ids[:10]]

    class Uploads(FakeGoogle):
        def get(self, url, params=None, headers=None, timeout=None):
            resp = super().get(url, params=params, headers=headers, timeout=timeout)
            if PARTS[url] == "playlist":                     # как API: не больше maxResults элементов
                resp = Resp({"items": [{"contentDetails": {"videoId": vid}} for vid in ids[:params["maxResults"]]]})
            return resp

    _setup(tmp_path, monkeypatch, Uploads(answers={"videos": {"items": hidden + [VIDEO_ITEMS[1]]}}))
    snap = _snap(tmp_path, capsys)
    assert [v["id"] for v in snap["data"]["videos"]] == ["fixtureVid3"] and snap["errors"] == {}


def test_card_views_mode_ends_at_data_through_and_merges_snapshots(ctx_yt):
    v = youtube.card(ctx_yt, youtube.followers_daily(ctx_yt))["views"]
    assert v["end"] == "2026-10-16" and v["days"] == [["2026-10-15", 20], ["2026-10-16", 20]]   # дни Analytics полные
    assert v["total"]["7"] == 140 and v["change"]["7"] == 1.0        # 10–16.10 по 20 к 03–09.10 по 10
    assert min(youtube.views_daily(ctx_yt)) == "2026-09-11"          # 11.09 есть только в раннем снимке


def test_card_views_mode_without_report_ends_at_last_merged_day(ctx_yt):
    (ctx_yt.data_dir / "youtube.jsonl").unlink()
    week = {f"2026-10-{day:02d}": {"views": 1} for day in range(9, 16)}
    append_snapshot(ctx_yt, "youtube", "2026-10-18T17:45:30+00:00",
                    {"subscribers": 24, "daily": week})                     # нет data_through — отчёта нет
    v = youtube.card(ctx_yt, {})["views"]
    assert v["end"] == "2026-10-15" and v["total"]["7"] == 7
    assert v["total"]["30"] is None and v["total"]["90"] is None           # ряд — неделя: не сумма за неделю


# --- окно 90: сборщик -> снимок -> карточка ---

QUARTER = date(2026, 7, 19)     # окно 90 по data_through 16.10 — 19.07–16.10; прошлое окно — 20.04–18.07


class Analytics(FakeGoogle):
    """Analytics как настоящий: строка на каждый запрошенный день, кроме последних lag — отставание
    отчёта. Просмотры дня — views(день), минуты — вдвое больше, +1 подписчик в день."""

    def __init__(self, lag=3, views=lambda day: 10, **kwargs):
        super().__init__(**kwargs)
        self.lag, self.views = lag, views

    def get(self, url, params=None, headers=None, timeout=None):
        resp = super().get(url, params=params, headers=headers, timeout=timeout)
        if PARTS[url] == "analytics":
            start, end = date.fromisoformat(params["startDate"]), date.fromisoformat(params["endDate"])
            days = [start + timedelta(days=i) for i in range((end - start).days + 1 - self.lag)]
            resp = Resp({"columnHeaders": HEADERS,
                         "rows": [[d.isoformat(), self.views(d), 2 * self.views(d), 1, 0] for d in days]})
        return resp


def _collect(google: FakeGoogle, now: datetime = NOW) -> tuple[dict, dict]:
    """(data, errors) снимка, который сборщик снял бы в now: collect, без часов процесса."""
    return yt.collect(lambda url, params: google.get(url, params=params).json(), [], now)


def _collected(google: FakeGoogle, now: datetime = NOW) -> dict:
    data, errors = _collect(google, now)
    assert errors == {}
    return data


def _old_report(through: str) -> dict:
    """data снимка прежнего сборщика: 35 суток Analytics по through, по 10 просмотров в день, без data_from."""
    daily = {day: {"views": 10, "minutes": 20, "gained": 1, "lost": 0} for day in series.date_range(through, 35)}
    return {**{k: v for k, v in NO_PARTS.items() if k != "data_from"}, "daily": daily, "data_through": through}


def test_window_90_from_the_first_full_report(tmp_path):
    """Первый же снимок даёт окно 90 и «к прошлым 90 дням»: 186 суток по 19.10 — с 17.04, Analytics
    отстаёт на 3 дня, данные по 16.10."""
    ctx = _empty_ctx(tmp_path)
    data = _collected(Analytics(views=lambda day: 20 if day >= QUARTER else 10))
    assert (data["data_from"], data["data_through"]) == ("2026-04-17", "2026-10-16")
    append_snapshot(ctx, "youtube", NOW.isoformat(), data)
    c = youtube.card(ctx, youtube.followers_daily(ctx))
    assert c["period"]["90"] == [_net(90), _m("просмотры", 1800), _m("минуты просмотра", 3600)]
    v = c["views"]
    assert (v["total"]["90"], v["change"]["90"]) == (1800, 1.0)                # 90 × 20 к 90 × 10
    assert (v["total"]["30"], v["change"]["30"]) == (600, 0.0)
    assert v["spark"][0] == ["2026-07-19", 20] and all(value is not None for _, value in v["spark"])
    assert c["notes"] == ["данные по 16.10", _young("19.10")]   # отчёт Analytics покрыл всё — заметки о нём нет
    # подписчики — свой единственный снимок: изменение за 90 дней появится, когда ему исполнится 90 суток
    assert c["delta"]["90"] is None and c["audience"] == 24


def test_window_90_change_is_none_when_analytics_lags_past_the_margin(tmp_path):
    # данные по 10.10: прошлое окно 90 начиналось бы 14.04 — раньше запрошенного 17.04
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "youtube", NOW.isoformat(), _collected(Analytics(lag=9)))
    c = youtube.card(ctx, {})
    v = c["views"]
    assert v["total"]["90"] == 900 and v["change"]["90"] is None and v["change"]["30"] == 0.0
    assert c["period"]["90"][1] == _m("просмотры", 900)
    # подписки минус отписки (+1 в день) — по тот же день, что и окна Analytics, а не по сегодня
    assert c["period"]["7"][0] == _net(7, "10.10") and c["period"]["90"][0] == _net(90, "10.10")
    # снимок нового сборщика: обещать полный отчёт со следующим сбором нечего
    assert c["notes"] == ["данные по 10.10",
                          "к прошлым 90 дням не с чем сравнить: в снимках отчёт Analytics только с 17.04"]


def test_old_snapshots_give_none_for_90_until_the_next_collection(ctx_yt):
    c = youtube.card(ctx_yt, youtube.followers_daily(ctx_yt))
    v = c["views"]
    assert c["period"]["90"] == EMPTY_PERIOD and v["total"]["90"] is None
    assert v["change"]["90"] is None and v["change"]["30"] is None and v["change"]["7"] == 1.0
    assert v["spark"][0] == ["2026-07-19", None]              # дней до 11.09 в снимках нет: пусто, а не 0
    assert OLD_REPORT_NOTE in c["notes"]
    # следующий суточный сбор — уже 186 суток: окно 90 есть, заметки об окнах нет
    append_snapshot(ctx_yt, "youtube", NOW.isoformat(), _collected(Analytics()))
    c = youtube.card(dataclasses.replace(ctx_yt), {})            # replace: Ctx без кэша снимков
    assert c["views"]["total"]["90"] == 900 and c["period"]["90"][1] == _m("просмотры", 900)
    assert c["notes"] == ["данные по 16.10"]


@pytest.mark.parametrize("throughs, total", [
    (("2026-08-07", "2026-09-11", "2026-10-16"), 900),     # 04.07–16.10 подряд: окно 90 сложилось из старых
    (("2026-08-01", "2026-09-11", "2026-10-16"), None),    # 28.06–01.08 и дыра 02–07.08: не сумма с пропуском
])
def test_old_snapshots_in_a_row_add_up_to_window_90(tmp_path, throughs, total):
    ctx = _empty_ctx(tmp_path)
    for n, through in enumerate(throughs):
        append_snapshot(ctx, "youtube", (NOW - timedelta(days=len(throughs) - n)).isoformat(), _old_report(through))
    c = youtube.card(ctx, {})
    assert c["views"]["total"]["90"] == total and c["period"]["90"][1] == _m("просмотры", total)
    assert c["views"]["change"]["90"] is None                   # прошлых 90 дней в старых снимках нет
    assert c["notes"][-1].endswith("— полный придёт со следующим сбором")


def test_report_without_rows_still_names_the_requested_start(tmp_path, monkeypatch, capsys):
    # за период нет данных — rows Analytics не присылает; отчёта нет, но запрошенный день известен
    google = _setup(tmp_path, monkeypatch, FakeGoogle(answers={"analytics": {"columnHeaders": HEADERS}}))
    snap = _snap(tmp_path, capsys)
    assert snap["errors"] == {} and snap["data"]["daily"] == {} and snap["data"]["data_through"] is None
    assert snap["data"]["data_from"] == google.of("analytics")["params"]["startDate"]
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "youtube", NOW.isoformat(), snap["data"])
    c = youtube.card(ctx, {})
    assert c["period"] == ALL_EMPTY and c["views"] is None and c["notes"] == []


def test_daily_snapshot_with_full_report_stays_small(tmp_path, monkeypatch, capsys):
    # снимок пишется раз в сутки: 183 дня отчёта с шестизначными просмотрами — меньше 16 КБ, то есть
    # data/youtube.jsonl растёт не больше чем на ≈ 6 МБ в год
    _setup(tmp_path, monkeypatch, Analytics(views=lambda day: 123456))
    snap = _snap(tmp_path, capsys)
    assert len(snap["data"]["daily"]) == 183
    assert len(json.dumps(snap, ensure_ascii=False).encode("utf-8")) < 16_000


# --- загрузки за 13 недель графика выхода контента ---

class LongUploads(FakeGoogle):
    """Длинный uploads-плейлист: страницы по maxResults с nextPageToken, videos — по запрошенным id.
    uploads — [(id, publishedAt)], новые первыми; fail_at — {"playlist" | "videos": номер запроса
    этой части с нуля, на котором сеть падает}."""

    def __init__(self, uploads, fail_at=None, **kwargs):
        super().__init__(**kwargs)
        self.uploads, self.fail_at, self.seen = uploads, fail_at or {}, {"playlist": 0, "videos": 0}

    def get(self, url, params=None, headers=None, timeout=None):
        resp = super().get(url, params=params, headers=headers, timeout=timeout)
        part = PARTS[url]
        if part not in self.seen:
            return resp
        n, self.seen[part] = self.seen[part], self.seen[part] + 1
        if self.fail_at.get(part) == n:
            raise ReadTimeout()
        if part == "playlist":
            size, page = params["maxResults"], int(params.get("pageToken", "0"))
            chunk = self.uploads[page * size:(page + 1) * size]
            payload = {"items": [{"contentDetails": {"videoId": vid, "videoPublishedAt": at}} for vid, at in chunk]}
            if (page + 1) * size < len(self.uploads):
                payload["nextPageToken"] = str(page + 1)
            return Resp(payload)
        published = dict(self.uploads)
        return Resp({"items": [{"id": vid, "snippet": {"publishedAt": published[vid], "title": "Пример видео"},
                                "statistics": {"viewCount": "1"}, "status": PUBLIC}
                               for vid in params["id"].split(",")]})

    def pages(self, part: str, key: str) -> list:
        return [c["params"].get(key) for c in self.calls if c["part"] == part]


def _uploads(n: int, every: timedelta) -> list[tuple[str, str]]:
    """n загрузок: первая — за час до NOW, каждая следующая — на every раньше."""
    return [(f"upload{i:03d}", (NOW - timedelta(hours=1) - i * every).strftime("%Y-%m-%dT%H:%M:%SZ"))
            for i in range(n)]


def test_uploads_are_paged_back_past_the_content_window(tmp_path):
    # загрузка в сутки: 50 последних — моложе 97 суток, поэтому листается вторая страница; на ней граница
    # (upload096 — 96 суток назад, upload097 — уже старше), третья не нужна
    google = LongUploads(_uploads(150, timedelta(days=1)))
    data = _collected(google)
    assert [v["id"] for v in data["videos"]] == [f"upload{i:03d}" for i in range(97)]
    assert google.pages("playlist", "pageToken") == [None, "1"]
    assert [len(ids.split(",")) for ids in google.pages("videos", "id")] == [50, 47]
    # график выхода контента (13 недель, с 27.07) видит и ранние недели
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "youtube", NOW.isoformat(), data)
    assert min(youtube.post_times(ctx)) < datetime(2026, 7, 27, tzinfo=timezone.utc)


def test_first_page_of_old_uploads_is_enough():
    # загрузка раз в 30 суток: на первой странице есть видео старше 97 суток — дальше не листаем,
    # но первая страница остаётся целиком: последнее видео карточка знает, даже давнее
    google = LongUploads(_uploads(80, timedelta(days=30)))
    data = _collected(google)
    assert len(data["videos"]) == 50 and google.pages("playlist", "pageToken") == [None]


def test_uploads_paging_stops_at_the_cap_and_says_so():
    # три загрузки в сутки: 200 последних — моложе 97 суток, ранние недели графика неполные
    google = LongUploads(_uploads(300, timedelta(hours=8)))
    data, errors = _collect(google)
    assert len(data["videos"]) == 200 and google.pages("playlist", "pageToken") == [None, "1", "2", "3"]
    assert errors == {"videos": "загрузок за 97 суток больше 200: ранние недели выхода видео неполные"}


@pytest.mark.parametrize("fail_at, problem", [
    ({"playlist": 1}, "загрузки после 50-й: ReadTimeout"),
    ({"videos": 1}, "нет 47 из 97 видео; ReadTimeout"),
])
def test_later_upload_page_failure_keeps_the_first(fail_at, problem):
    data, errors = _collect(LongUploads(_uploads(150, timedelta(days=1)), fail_at=fail_at))
    assert [v["id"] for v in data["videos"]] == [f"upload{i:03d}" for i in range(50)]
    assert errors == {"videos": problem}
