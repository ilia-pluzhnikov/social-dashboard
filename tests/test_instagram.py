# tests/test_instagram.py
import dataclasses
import json
import os
import re
import subprocess
import sys
import types
from datetime import date, datetime, timedelta, timezone

import pytest

import render
from conftest import COLLECTORS, FIXTURES, NOW, append_snapshot, load_collector, make_config, make_ctx
from socialdash import blocks, jobs
from socialdash.blocks import health, instagram, telegram

ig = load_collector("instagram")


def test_chunks_respect_30_days():
    cs = ig.chunks(date(2026, 7, 21), date(2026, 10, 19))
    assert len(cs) == 3 and all(b - a <= 30 * 86400 for a, b in cs)

def test_views_requested_as_total_value():
    assert "views" in ig.TOTAL_VALUE and "reach" in ig.TOTAL_VALUE

def test_followers_without_history_gives_no_delta(ctx_ig):
    c = instagram.card(ctx_ig, instagram.followers_daily(ctx_ig))
    assert c["delta"]["7"] is None and c["audience"] == 1234

def test_reach_is_labelled_organic_plus_ads(ctx_ig):
    c = instagram.card(ctx_ig, instagram.followers_daily(ctx_ig))
    assert "охват (органика + реклама)" in c["notes"]
    assert c["pulse"]["hint"] == "органика + реклама"

def test_stories_dedup_across_snapshots(ctx_ig):
    assert sum(instagram.stories_by_week(ctx_ig).values()) == 3


# --- блок ---

def _m(label, value, hint=None):
    return {"label": label, "value": value, "hint": hint}


def _empty_ctx(tmp_path, sources=None):
    (tmp_path / "data").mkdir()
    return make_ctx(tmp_path / "data", sources=sources)


def _fixture_daily() -> dict:
    """data последнего снимка instagram-daily из фикстуры (все части на месте)."""
    lines = (FIXTURES / "instagram" / "instagram-daily.jsonl").read_text(encoding="utf-8").splitlines()
    return json.loads(lines[-1])["data"]


NO_PARTS = {"reach_daily": None, "totals": {w: None for w in blocks.WINDOWS}, "follows": None, "media": None,
            "latest_insights": None, "stories": None, "token": None}
# первый снимок со сторис — 18.10 09:00 UTC, он видит сутки назад: сторис известны с 17.10 16:00 своих суток,
# и ни одно окно ими ещё не покрыто — у каждого «—», а не 3 сторис за двое суток под подписью окна
STORIES_UNKNOWN = {w: _m("сторис", None, f"считаются с 17.10 — окно длиннее, за {w} дней будут {ready}")
                   for w, ready in (("7", "24.10"), ("30", "16.11"), ("90", "15.01"))}
REACH_90 = _m("охват", None, "Meta отдаёт его за окно не длиннее 30 дней, а уникальные аккаунты из кусков не сложить")


def test_card_values(ctx_ig):
    c = instagram.card(ctx_ig, instagram.followers_daily(ctx_ig))
    assert (c["title"], c["handle"], c["audience"]) == ("Instagram", "@example_user", 1234)
    assert c["delta"] == {"7": None, "30": None, "90": None}
    # свой ряд подписчиков — с 19.10: прирост за 7 дней будет 26.10
    assert c["period"]["7"] == [_m("прирост", None, "история копится с 19.10, за 7 дней будет 26.10"),
                                _m("просмотры", 5400), _m("взаимодействия", 210), STORIES_UNKNOWN["7"]]
    # своей истории на 30 суток нет — прирост из follows − unfollows Instagram
    assert c["period"]["30"] == [_m("прирост", 40 - 12, "по данным Instagram"), _m("просмотры", 21000),
                                 _m("взаимодействия", 900), STORIES_UNKNOWN["30"]]
    # 90: просмотры и взаимодействия — сумма сборщика по кускам; подписок за 90 Instagram не отдаёт,
    # свой ряд — с 19.10; охвата за 90 нет вовсе — строка с причиной, а не 30-дневное число
    assert c["period"]["90"] == [
        _m("прирост", None,
           "Instagram отдаёт подписки только за 30 дней; история копится с 19.10, за 90 дней будет 17.01"),
        _m("просмотры", 58000), _m("взаимодействия", 2450), STORIES_UNKNOWN["90"], REACH_90]
    assert c["pulse"] == _m("охват, 7 дней", 3100, "органика + реклама")
    assert c["notes"] == ["охват (органика + реклама)"]                  # токен до 20.12 — далеко
    assert c["days_since_post"] == 1 and c["captured_at"] == "2026-10-19T11:30:04+00:00"


def test_card_windows_are_page_windows(ctx_ig):
    c = instagram.card(ctx_ig, instagram.followers_daily(ctx_ig))
    for part in (c["delta"], c["period"], c["views"]["total"], c["views"]["change"]):
        assert tuple(part) == blocks.WINDOWS
    assert len(c["spark"]) == len(c["views"]["spark"]) == blocks.SPARK_DAYS


def test_collector_windows_mirror_page_windows():
    # сборщик пакет не импортирует — своя копия окон должна совпадать с blocks.WINDOWS
    assert tuple(str(w) for w in ig.WINDOWS) == blocks.WINDOWS


def test_block_media_limit_mirrors_collector():
    # блок не импортирует сборщик — порог обрезанного списка публикаций в нём своей копией
    assert instagram.MEDIA_LIMIT == ig.MEDIA_LIMIT


def _media(n: int, newest: datetime = datetime(2026, 10, 18, 17, 30, tzinfo=timezone.utc)) -> list[dict]:
    """n публикаций раз в сутки, самая новая — newest (по умолчанию 00:30 пн 19.10 своих суток), новые первыми."""
    return [{"id": str(i), "timestamp": (newest - timedelta(days=i)).strftime("%Y-%m-%dT%H:%M:%S+0000"),
             "like_count": 1, "comments_count": 0} for i in range(n)]


def test_posts_since_marks_list_cut_by_collector(tmp_path):
    ctx = _empty_ctx(tmp_path)
    assert instagram.posts_since(ctx) is None                                    # media нет ни в одном снимке
    append_snapshot(ctx, "instagram-daily", (NOW - timedelta(hours=2)).isoformat(), {"media": _media(49)})
    assert instagram.posts_since(dataclasses.replace(ctx)) is None               # меньше 50 — список полный
    # ровно 50 — сборщик обрезал список: самая старая — 30.08 17:30 UTC, это уже пн 31.08 своих суток (W36)
    append_snapshot(ctx, "instagram-daily", (NOW - timedelta(hours=1)).isoformat(), {"media": _media(50)})
    assert instagram.posts_since(dataclasses.replace(ctx)) == "2026-W36"
    # свежий снимок без media — граница из того же снимка, что и публикации (фолбэк не старше 48 ч)
    append_snapshot(ctx, "instagram-daily", NOW.isoformat(), NO_PARTS, errors={"media": "ReadTimeout"})
    ctx = dataclasses.replace(ctx)
    assert instagram.posts_since(ctx) == "2026-W36" and len(instagram.post_times(ctx)) == 50
    # самая новая — 00:30 вс 18.10 своих суток: самая старая — вс 30.08, это ещё W35
    sunday = datetime(2026, 10, 17, 17, 30, tzinfo=timezone.utc)
    append_snapshot(ctx, "instagram-daily", NOW.isoformat(), {"media": _media(50, sunday)})
    assert instagram.posts_since(dataclasses.replace(ctx)) == "2026-W35"
    # у самой старой неразборчивая дата: список всё равно обрезан, граница — по самой старой разборчивой (пн 31.08)
    rows = _media(50, sunday)
    rows[-1]["timestamp"] = "кривая"
    append_snapshot(ctx, "instagram-daily", NOW.isoformat(), {"media": rows})
    assert instagram.posts_since(dataclasses.replace(ctx)) == "2026-W36"


def test_own_delta_wins_over_follows(ctx_ig):
    daily = {"2026-09-19": 1200, **instagram.followers_daily(ctx_ig)}
    c = instagram.card(ctx_ig, daily)
    assert c["period"]["30"][0] == _m("прирост", 34) and c["delta"]["30"] == 34


def test_growth_90_comes_from_own_series_once_it_covers_the_window(ctx_ig):
    # ряд подписчиков начат 01.08: окно 90 наполнится 30.10 — пока подсказка с этой датой
    young = {"2026-08-01": 1100, **instagram.followers_daily(ctx_ig)}
    assert instagram.card(ctx_ig, young)["period"]["90"][0] == _m(
        "прирост", None, "Instagram отдаёт подписки только за 30 дней; история копится с 01.08, за 90 дней будет 30.10")
    # точка на 90 суток раньше сегодня есть — прирост свой, без подсказки; follows за 30 суток в окно 90 не идёт
    covered = {"2026-07-21": 1100, **instagram.followers_daily(ctx_ig)}
    c = instagram.card(ctx_ig, covered)
    assert c["delta"]["90"] == 134 and c["period"]["90"][0] == _m("прирост", 134)


NO_FOLLOWS_90 = "Instagram отдаёт подписки только за 30 дней"


@pytest.mark.parametrize("daily, hints", [
    # ряд с 01.09, а снимка за 12.10 нет (машина не собирала): прирост 7 дней неизвестен не из-за короткой истории
    ({"2026-09-01": 1000, "2026-10-11": 1100, "2026-10-13": 1110, "2026-10-19": 1234},
     {"7": "нет снимка за 12.10", "90": f"{NO_FOLLOWS_90}; история копится с 01.09, за 90 дней будет 30.11"}),
    # ряд устарел — ни сегодняшней, ни вчерашней точки; за 30 — подписки Instagram
    ({"2026-07-01": 900, "2026-10-15": 1200},
     {"7": "последний снимок — 15.10", "90": f"{NO_FOLLOWS_90}; последний снимок — 15.10"}),
    # сегодняшнего снимка ещё нет — окна кончаются вчера: первая точка ряда станет началом окна 90 сегодня,
    # а у окна 7 на его первый день, 11.10, снимка нет
    ({"2026-07-21": 1000, "2026-10-18": 1200},
     {"7": "нет снимка за 11.10", "90": f"{NO_FOLLOWS_90}; история копится с 21.07, за 90 дней будет 19.10"}),
    ({f"2026-10-{d}": 1200 + int(d) for d in ("12", "13", "14", "15", "16", "17", "18")},
     {"7": "история копится с 12.10, за 7 дней будет 19.10",
      "90": f"{NO_FOLLOWS_90}; история копится с 12.10, за 90 дней будет 10.01"}),
    ({}, {"7": None, "90": NO_FOLLOWS_90}),                     # ряда нет вовсе — причины не знаем
])
def test_unknown_growth_says_why(ctx_ig, daily, hints):
    """Прирост — ровно за окно (series.delta): нет его — подсказка с причиной. Ряд короче окна — когда окно
    наполнится (считая от последнего дня окон: без сегодняшнего снимка — вчера), иначе — пропуск на первый день
    окна или устаревший ряд (blocks.delta_gap)."""
    c = instagram.card(ctx_ig, daily)
    assert {w: c["period"][w][0] for w in ("7", "90")} == {w: _m("прирост", None, hint) for w, hint in hints.items()}
    assert c["period"]["30"][0] == _m("прирост", 28, "по данным Instagram")


def test_old_snapshot_without_window_90_gives_none(tmp_path):
    """Снимок, снятый до окна 90 (первая строка фикстуры), totals["90"] не несёт: 7 и 30 — как были,
    в 90 — None, а не исключение и не 30-дневное число."""
    ctx = _empty_ctx(tmp_path)
    first = (FIXTURES / "instagram" / "instagram-daily.jsonl").read_text(encoding="utf-8").splitlines()[0]
    (ctx.data_dir / "instagram-daily.jsonl").write_text(first + "\n", encoding="utf-8")
    c = instagram.card(ctx, {})
    assert "90" not in json.loads(first)["data"]["totals"] and "error" not in c
    values = {w: {m["label"]: m["value"] for m in c["period"][w]} for w in blocks.WINDOWS}
    assert (values["7"]["просмотры"], values["30"]["просмотры"], values["90"]["просмотры"]) == (5000, 20500, None)
    assert values["90"]["взаимодействия"] is None and values["90"]["охват"] is None
    assert c["views"]["total"] == {"7": 2900, "30": 11800, "90": None}


def test_handle_comes_from_latest_snapshot_with_username(ctx_ig):
    assert instagram.card(ctx_ig, {})["handle"] == "@example_user"
    # переименовали аккаунт — хендл следует за свежим снимком; снимок без имени его не стирает
    append_snapshot(ctx_ig, "instagram", "2026-10-19T12:00:00+00:00", {"followers": 1235, "username": "@renamed_user"})
    append_snapshot(ctx_ig, "instagram", "2026-10-19T12:10:00+00:00", {"followers": 1235, "username": None},
                    errors={"profile": "нет поля username"})
    assert instagram.card(dataclasses.replace(ctx_ig), {})["handle"] == "@renamed_user"


@pytest.mark.parametrize("setting, handle", [("example_user", "@example_user"), ("@example_user", "@example_user"),
                                             ("  ", ""), (None, ""), (42, "")])
def test_handle_falls_back_to_setting_then_empty(tmp_path, setting, handle):
    ctx = _empty_ctx(tmp_path, sources={"instagram": {} if setting is None else {"handle": setting}})
    append_snapshot(ctx, "instagram", NOW.isoformat(), {"followers": 10, "media_count": 1})   # старый снимок без имени
    assert instagram.card(ctx, instagram.followers_daily(ctx))["handle"] == handle


def test_reach_series_union_latest_wins_and_covers_90_calendar_days(ctx_ig):
    assert instagram.reach_series(ctx_ig) == [["2026-10-14", 100], ["2026-10-15", 120],
                                              ["2026-10-16", 95], ["2026-10-17", 130]]   # 16.10: последний снимок
    # снимок с охватом с 01.06 по 08.10 (так копит история или --backfill-days): в ряд идут ровно 90
    # календарных суток по сегодня — с 22.07; старше — за самым длинным окном страницы
    days = {(date(2026, 6, 1) + timedelta(days=i)).isoformat(): i for i in range(130)}
    append_snapshot(ctx_ig, "instagram-daily", "2026-10-19T12:00:00+00:00",
                    {"reach_daily": {**days, "вчера": 5, "2026-10-18": None, "2026-10-19": True}})
    s = instagram.reach_series(dataclasses.replace(ctx_ig))                 # копия: Ctx кэширует снимки
    assert s[0] == ["2026-07-22", 51] and s[-1] == ["2026-10-17", 130]
    assert len(s) == 79 + 4                                                 # 22.07–08.10 и 14.10–17.10: пропуски не дорисованы
    assert [d for d, _ in s] == sorted(d for d, _ in s)


def test_first_daily_snapshot_fills_reach_for_the_longest_window(tmp_path):
    """Подключили Instagram: первый же суточный снимок по умолчанию несёт охват по дням за 90 суток —
    линия окна 90 заполнена сразу, а не через три месяца накопления."""
    graph = FakeGraph()
    data, errors = ig.collect_daily(lambda path, params: graph.get(f"{BASE}/{path}", params).json(),
                                    IG, TOKEN, ig.parse_args(["daily", "--creds", "x"]).backfill_days, NOW, UTC7)
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "instagram-daily", NOW.isoformat(), data, errors)
    s = instagram.reach_series(ctx)
    assert errors == {} and len(s) == blocks.SPARK_DAYS
    assert (s[0][0], s[-1][0]) == ("2026-07-22", "2026-10-19")
    v = instagram.card(ctx, {})["views"]
    # линия карточки кончается вчера (сегодняшний день неполный): её первый день, 21.07, — за краем выгрузки
    assert sum(value is not None for _, value in v["spark"]) == blocks.SPARK_DAYS - 1
    assert v["total"]["90"] is None                                       # уникальный охват за 90 Meta не отдаёт


def test_recent_posts_first_post_takes_latest_insights(ctx_ig):
    posts = instagram.recent_posts(ctx_ig)
    assert [p["date"] for p in posts] == ["2026-10-18T10:00:00+00:00", "2026-10-15T08:00:00+00:00",
                                          "2026-10-02T08:00:00+00:00"]      # +0000 -> +00:00 (Safari)
    first, second = posts[0], posts[1]
    assert first["text"] == "Пример поста 3"
    assert first["url"] == "https://www.instagram.com/reel/EXAMPLE303/"
    assert first["metrics"] == [_m("охват", 900), _m("просмотры", 1500), _m("лайки", 60),
                                _m("комментарии", 4), _m("репосты", 7), _m("сохранения", 11)]
    assert second["text"] == "" and second["metrics"] == [_m("лайки", 35), _m("комментарии", 2)]
    assert len(instagram.recent_posts(ctx_ig, n=2)) == 2


def test_first_post_keeps_counts_when_insights_are_for_another_post(ctx_ig):
    # свежий снимок без инсайтов: фолбэк берёт инсайты прошлого снимка — они про другой пост
    append_snapshot(ctx_ig, "instagram-daily", "2026-10-19T12:00:00+00:00", {**_fixture_daily(), "media": [
        {"id": "18000000000000304", "timestamp": "2026-10-19T09:00:00+0000", "media_product_type": "REELS",
         "like_count": 7, "comments_count": 1, "caption": "Пример поста 4", "permalink": None}],
        "latest_insights": None}, errors={"latest_insights": "ReadTimeout"})
    [post] = instagram.recent_posts(dataclasses.replace(ctx_ig))
    assert post["metrics"] == [_m("лайки", 7), _m("комментарии", 1)] and post["url"] is None


def test_recent_posts_survive_failing_insights(ctx_ig, monkeypatch, capsys):
    def boom(*_):
        raise KeyError("сломано")
    monkeypatch.setattr(instagram, "_dict_part", boom)
    posts = instagram.recent_posts(ctx_ig)
    assert len(posts) == 3 and posts[0]["metrics"] == [_m("лайки", 60), _m("комментарии", 4)]
    assert "KeyError" in capsys.readouterr().err


def test_recent_posts_skip_unparsable_dates_and_missing_metrics(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "instagram-daily", NOW.isoformat(), {
        "media": [{"id": "1", "timestamp": "9999-12-31T23:59:59-23:59", "caption": "кривая дата"},
                  {"id": "3", "caption": "без даты"}, "не пост",
                  {"id": "2", "timestamp": "2026-10-18T10:00:00+0000", "media_product_type": "FEED",
                   "like_count": 5, "comments_count": None, "caption": "я" * 100, "permalink": None}],
        "latest_insights": {"id": "2", "reach": 50, "likes": 5, "comments": None, "shares": 0, "saved": None}})
    [post] = instagram.recent_posts(ctx)
    assert post["text"] == "я" * 80 and post["url"] is None
    assert post["metrics"] == [_m("охват", 50), _m("лайки", 5), _m("репосты", 0)]   # чего нет — пропущено


def test_stories_by_local_week_dedup_and_bad_rows(ctx_ig):
    # 18.10 17:30 UTC — воскресенье по UTC, но в своих сутках тестов (UTC+7) уже 00:30 понедельника
    assert instagram.stories_by_week(ctx_ig) == {"2026-W42": 2, "2026-W43": 1}
    append_snapshot(ctx_ig, "instagram-daily", "2026-10-19T12:00:00+00:00", {"stories": [
        {"id": "x", "timestamp": "кривая"}, {"timestamp": "2026-10-19T01:00:00+0000"}, "строка",
        {"id": "17900000000000103", "timestamp": "2026-10-26T01:00:00+0000"},     # дубль — время первого снимка
        {"id": "17900000000000104", "timestamp": "2026-10-19T01:00:00+0000", "reach": None}]})
    assert instagram.stories_by_week(dataclasses.replace(ctx_ig)) == {"2026-W42": 2, "2026-W43": 2}


def test_stories_since_is_week_of_first_snapshot_with_stories(tmp_path):
    ctx = _empty_ctx(tmp_path)
    assert instagram.stories_since(ctx) is None                                  # снимков нет
    append_snapshot(ctx, "instagram-daily", "2026-10-05T17:45:00+00:00", {"totals": {}})   # без stories: не в счёт
    append_snapshot(ctx, "instagram-daily", "кривая", {"stories": []})                      # время не разобрать
    assert instagram.stories_since(dataclasses.replace(ctx)) is None
    append_snapshot(ctx, "instagram-daily", "2026-10-11T17:45:00+00:00", {"stories": []})   # 00:45 пн 12.10 своих суток
    assert instagram.stories_since(dataclasses.replace(ctx)) == "2026-W42"


def test_stories_window_is_rolling(tmp_path):
    ctx = _empty_ctx(tmp_path)
    # сторис известны больше 90 суток: все окна покрыты
    append_snapshot(ctx, "instagram-daily", (NOW - timedelta(days=91)).isoformat(), {"stories": []})
    stamps = [NOW - timedelta(days=7),                       # граница — вне окна 7
              NOW - timedelta(days=7, seconds=-1), NOW,
              NOW + timedelta(seconds=1),                    # будущее — вне
              NOW - timedelta(days=29),
              NOW - timedelta(days=60),                      # только в окне 90
              NOW - timedelta(days=90)]                      # граница окна 90 — вне
    append_snapshot(ctx, "instagram-daily", NOW.isoformat(), {"stories": [
        {"id": str(i), "timestamp": ts.isoformat()} for i, ts in enumerate(stamps)]})
    c = instagram.card(ctx, {})
    stories = {w: [m for m in c["period"][w] if m["label"] == "сторис"][0]["value"] for w in blocks.WINDOWS}
    assert stories == {"7": 2, "30": 4, "90": 5}


def test_stories_unknown_until_own_snapshots_cover_the_window(tmp_path):
    # сторис живут сутки: первый снимок — 00:45 02.08 своих суток, он видит их с 01.08; окна 7 и 30
    # покрыты, 90 — ещё нет: там «—» и когда окно наполнится, а не 1 сторис за 79 суток под подписью «90 дней»
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "instagram-daily", "2026-08-01T17:45:00+00:00", {"stories": []})
    append_snapshot(ctx, "instagram-daily", NOW.isoformat(), {"stories": [
        {"id": "1", "timestamp": (NOW - timedelta(hours=3)).isoformat()}]})
    c = instagram.card(ctx, {})
    stories = {w: [m for m in c["period"][w] if m["label"] == "сторис"][0] for w in blocks.WINDOWS}
    assert stories == {"7": _m("сторис", 1), "30": _m("сторис", 1),
                       "90": _m("сторис", None, "считаются с 01.08 — окно длиннее, за 90 дней будут 30.10")}


@pytest.mark.parametrize("later, value", [(timedelta(0), 1), (timedelta(seconds=1), None)])
def test_stories_window_is_known_from_the_moment_it_is_covered(tmp_path, later, value):
    """Первый снимок видит сторис за сутки до себя: окно 7 покрыто, когда его начало, now − 7 суток, не раньше
    этой границы; первый снимок секундой позже — граница позже начала окна, ещё «—»."""
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "instagram-daily", (NOW - timedelta(days=6) + later).isoformat(), {"stories": [
        {"id": "1", "timestamp": (NOW - timedelta(days=6, hours=1)).isoformat()}]})
    row = [m for m in instagram.card(ctx, {})["period"]["7"] if m["label"] == "сторис"][0]
    assert row["value"] == value and (row["hint"] is None) == (value is not None)


@pytest.mark.parametrize("expires, note", [
    ("2026-11-05T00:00:00+00:00", "токен: осталось 17 дн."),
    ("2026-11-08T12:00:00+00:00", "токен: осталось 20 дн."),
    ("2026-11-09T00:00:00+00:00", None),                          # 21 день — ещё не тревога
    ("2026-10-19T00:00:00+00:00", "токен: осталось 0 дн."),
    ("2026-10-10T00:00:00+00:00", "токен истёк"),
    (None, None),                                                  # 0 у Meta = «никогда» -> null
])
def test_token_note_when_closer_than_21_days(ctx_ig, expires, note):
    append_snapshot(ctx_ig, "instagram-daily", "2026-10-19T12:00:00+00:00",
                    {**NO_PARTS, "token": {"data_access_expires_at": expires, "expires_at": None}})
    c = instagram.card(dataclasses.replace(ctx_ig), {})
    assert c["notes"] == ["охват (органика + реклама)"] + ([note] if note else [])
    assert c["pulse"]["value"] == 3100              # остальные части — из снимка 18.10 (младше 48 ч)


FAR = "2026-12-20T00:00:00+00:00"                   # доступ к данным — ещё два месяца
SOON = "2026-11-05T00:00:00+00:00"                  # через 17 суток


@pytest.mark.parametrize("token, note", [
    # пользовательский токен живёт около 60 суток, доступ к данным — дольше: срок — по самому токену
    ({"expires_at": SOON, "data_access_expires_at": FAR}, "токен: осталось 17 дн."),
    ({"expires_at": "2026-10-18T00:00:00+00:00", "data_access_expires_at": FAR}, "токен истёк"),
    ({"expires_at": FAR, "data_access_expires_at": SOON}, "токен: осталось 17 дн."),
    ({"expires_at": SOON, "data_access_expires_at": None}, "токен: осталось 17 дн."),
    # токен страницы бессрочный: Meta отдаёт 0, сборщик пишет null — срок по доступу к данным
    ({"expires_at": None, "data_access_expires_at": SOON}, "токен: осталось 17 дн."),
    ({"expires_at": 0, "data_access_expires_at": SOON}, "токен: осталось 17 дн."),
    ({"expires_at": 0, "data_access_expires_at": None}, None),
])
def test_token_note_counts_the_earliest_of_two_expiries(ctx_ig, token, note):
    append_snapshot(ctx_ig, "instagram-daily", "2026-10-19T12:00:00+00:00", {**NO_PARTS, "token": token})
    c = instagram.card(dataclasses.replace(ctx_ig), {})
    assert c["notes"] == ["охват (органика + реклама)"] + ([note] if note else [])


def test_card_survives_failing_secondary_parts(ctx_ig, monkeypatch, capsys):
    def boom(*_):
        raise KeyError("сломано")
    for name in ("_window_totals", "_follows_growth", "_story_stamps", "_pulse", "_token_note", "_posts", "_handle"):
        monkeypatch.setattr(instagram, name, boom)
    c = instagram.card(ctx_ig, instagram.followers_daily(ctx_ig))
    assert "error" not in c and c["audience"] == 1234 and c["handle"] == ""
    assert c["pulse"] == _m("охват, 7 дней", None, "органика + реклама")
    assert c["notes"] == ["охват (органика + реклама)"] and c["days_since_post"] is None
    assert all(m["value"] is None for w in blocks.WINDOWS for m in c["period"][w])
    assert c["captured_at"] == "2026-10-19T11:30:04+00:00"
    assert "KeyError" in capsys.readouterr().err                    # трейсбек в stderr, не на страницу


def test_daily_parts_fall_back_to_snapshot_up_to_48h(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "instagram-daily", (NOW - timedelta(hours=30)).isoformat(), _fixture_daily())
    append_snapshot(ctx, "instagram-daily", (NOW - timedelta(hours=1)).isoformat(), NO_PARTS,
                    errors={"media": "ReadTimeout", "stories": "нет времени (бюджет 240 с)"})
    c = instagram.card(ctx, {})
    period = {m["label"]: m["value"] for m in c["period"]["30"]}
    assert c["pulse"]["value"] == 3100 and period["прирост"] == 28 and period["просмотры"] == 21000
    assert c["days_since_post"] == 1 and len(instagram.recent_posts(ctx)) == 3
    assert instagram.recent_posts(ctx)[0]["metrics"][0] == _m("охват", 900)


def test_daily_fallback_ignores_snapshots_older_than_48h(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "instagram-daily", (NOW - timedelta(hours=49)).isoformat(),
                    {**_fixture_daily(), "token": {"data_access_expires_at": "2026-10-25T00:00:00+00:00",
                                                   "expires_at": None}})
    append_snapshot(ctx, "instagram-daily", (NOW - timedelta(hours=1)).isoformat(), NO_PARTS)
    c = instagram.card(ctx, {})
    assert c["pulse"]["value"] is None and c["days_since_post"] is None
    assert instagram.recent_posts(ctx) == {"error": "нет снимка с постами"}     # неизвестно — не «постов нет»
    assert c["notes"] == ["охват (органика + реклама)"]
    assert all(m["value"] is None for w in blocks.WINDOWS for m in c["period"][w] if m["label"] != "сторис")
    # история не «часть»: охват по дням и сторис копятся из всех снимков, сколько бы им ни было
    assert instagram.reach_series(ctx)[-1] == ["2026-10-17", 130] and sum(instagram.stories_by_week(ctx).values()) == 2


def test_latest_daily_snapshot_is_used_whatever_its_age(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "instagram-daily", (NOW - timedelta(days=5)).isoformat(), _fixture_daily())
    assert instagram.card(ctx, {})["pulse"]["value"] == 3100 and len(instagram.recent_posts(ctx)) == 3


def test_block_survives_no_snapshots(tmp_path):
    ctx = _empty_ctx(tmp_path)
    assert instagram.followers_daily(ctx) == {} and instagram.reach_series(ctx) == []
    assert instagram.recent_posts(ctx) == {"error": "нет снимка с постами"} and instagram.stories_by_week(ctx) == {}
    assert instagram.post_times(ctx) is None and instagram.stories_since(ctx) is None
    c = instagram.card(ctx, {})
    assert c["audience"] is None and c["handle"] == "" and c["pulse"] == _m("охват, 7 дней", None, "органика + реклама")
    assert c["notes"] == ["охват (органика + реклама)"]
    assert all(m["value"] is None for w in blocks.WINDOWS for m in c["period"][w])
    assert c["days_since_post"] is None and c["captured_at"] is None


def test_followers_daily_closes_local_day_and_skips_bad_rows(ctx_ig):
    append_snapshot(ctx_ig, "instagram", "кривая", {"followers": 1})
    append_snapshot(ctx_ig, "instagram", "2026-10-19T17:30:00+00:00", {"followers": None})
    append_snapshot(ctx_ig, "instagram", "2026-10-19T17:31:00+00:00", {"followers": 1240})   # 00:31 20.10 своих суток
    assert instagram.followers_daily(dataclasses.replace(ctx_ig)) == {"2026-10-19": 1234, "2026-10-20": 1240}


def test_blocks_share_one_set_of_helpers():
    shared = ("latest_part", "captured_at", "is_day", "days_since_post")
    for name in ("num", "parse_time", "metric", "safe_part", "card_base", "WINDOWS") + shared:
        assert getattr(instagram, name) is getattr(blocks, name)
    for name in shared:
        assert getattr(telegram, name) is getattr(blocks, name)       # фолбэк ≤ 48 ч — одна реализация


def test_build_wires_instagram_block(ctx_ig):
    # включён один Instagram: страница строится из его блока, без соседей
    ctx = make_ctx(ctx_ig.data_dir, sources={"instagram": {}})
    data = render.build(ctx)
    assert data["order"] == ["instagram"] and list(data["cards"]) == ["instagram"]
    card = data["cards"]["instagram"]
    assert card["audience"] == 1234 and card["handle"] == "@example_user" and "goal" not in card
    assert data["ui"]["windows"] == list(blocks.WINDOWS) and tuple(card["period"]) == blocks.WINDOWS
    assert {m["label"]: m["value"] for m in card["period"]["90"]}["просмотры"] == 58000
    assert card["views"]["total"]["90"] is None
    assert data["charts"]["instagram_reach"][-1] == ["2026-10-17", 130]
    assert data["posts"]["instagram"][0]["url"] == "https://www.instagram.com/reel/EXAMPLE303/"
    assert data["overview"]["content_weeks"]["ig_stories"][-2:] == [2, 1]          # stories_by_week дошёл до обзора
    assert [row["key"] for row in data["health"]] == ["instagram", "instagram-daily"]


def test_build_instagram_series_failure_keeps_card(ctx_ig, monkeypatch):
    monkeypatch.setattr(instagram, "followers_daily", lambda c: 1 / 0)
    monkeypatch.setattr(instagram, "reach_series", lambda c: 1 / 0)
    data = render.build(make_ctx(ctx_ig.data_dir, sources={"instagram": {}}))
    assert data["cards"]["instagram"]["audience"] is None
    assert "instagram" in data["overview"]["audience"]["skipped_total"]       # без ряда — вне «аудитории всего»
    assert data["cards"]["instagram"]["pulse"]["value"] == 3100
    assert "error" in data["charts"]["instagram_reach"] and isinstance(data["posts"]["instagram"], list)


# --- чистые функции сборщика ---

def _utc(*args) -> int:
    return int(datetime(*args, tzinfo=timezone.utc).timestamp())


UTC7 = timezone(timedelta(hours=7))


def test_chunks_cover_range_back_to_back():
    cs = ig.chunks(date(2026, 7, 21), date(2026, 10, 20))         # 91 сутки
    assert len(cs) == 4 and cs[0][0] == _utc(2026, 7, 21) and cs[-1] == (_utc(2026, 10, 19), _utc(2026, 10, 20))
    assert all(a == prev_end for (_, prev_end), (a, _) in zip(cs, cs[1:]))
    assert ig.chunks(date(2026, 10, 1), date(2026, 10, 11)) == [(_utc(2026, 10, 1), _utc(2026, 10, 11))]
    assert ig.chunks(date(2026, 10, 1), date(2026, 10, 1)) == []


def test_reach_windows_cover_n_utc_days_and_end_at_now():
    now = int(NOW.timestamp())
    assert ig.reach_windows(NOW, 30) == [(_utc(2026, 9, 20), now)]   # сегодня (UTC) включительно, не в будущее
    w = ig.reach_windows(NOW, 90)
    assert len(w) == 3 and w[0][0] == _utc(2026, 7, 22) and w[-1][1] == now
    assert all(b - a <= 30 * 86400 for a, b in w)


def _reach(*points) -> dict:
    return {"data": [{"name": "reach", "period": "day", "values": list(points)}]}


@pytest.mark.parametrize("hours, expected", [
    (-8, "2026-10-17"), (-5, "2026-10-17"), (0, "2026-10-17"), (3, "2026-10-17"), (7, "2026-10-18")])
def test_reach_day_is_own_date_holding_most_of_pacific_day(hours, expected):
    # конвенция дневных значений Meta (как у Threads): end_time 18.10 07:00 UTC кончает тихоокеанские
    # сутки 17.10; ключ — своя дата, на которую приходится бо́льшая часть этих суток. В UTC это 17.10
    # (17 часов из 24), а не дата end_time; в UTC+7 — 18.10 (14 часов из 24)
    payload = _reach({"value": 120, "end_time": "2026-10-18T07:00:00+0000"})
    assert ig.parse_reach(payload, timezone(timedelta(hours=hours))) == {expected: 120}


def test_reach_day_default_is_utc_and_same_rule_as_threads():
    payload = _reach({"value": 120, "end_time": "2026-10-18T07:00:00+0000"})
    assert ig.parse_reach(payload) == {"2026-10-17": 120}
    threads = load_collector("threads_insights")
    assert ig.NEXT_DAY_FROM == threads.NEXT_DAY_FROM
    for hours in (-12, -8, 0, 4, 4.5, 5, 7, 14):
        tz = timezone(timedelta(hours=hours))
        for end in ("2026-03-08T08:00:00+0000", "2026-03-09T07:00:00+0000", "2026-11-02T08:00:00+0000"):
            assert ig.meta_day(end, tz) == threads.meta_day(end, tz)


def test_parse_reach_skips_bad_points():
    payload = _reach(
        {"value": 95, "end_time": "2026-12-18T08:00:00+0000"},      # зимой PT — UTC−8
        {"value": 3, "end_time": "2026-10-18T17:30:00+0000"},       # 00:30 19.10 в UTC+7 — дата своих суток, не UTC
        {"value": None, "end_time": "2026-10-20T07:00:00+0000"},
        {"value": 7, "end_time": "кривая"}, "строка")
    assert ig.parse_reach(payload, UTC7) == {"2026-12-18": 95, "2026-10-19": 3}
    with pytest.raises(ig.Reported, match="нет метрики reach"):
        ig.parse_reach({"data": []})
    with pytest.raises(ig.Reported, match="нет поля data"):
        ig.parse_reach({"error": {}})


def test_unix_to_iso_never_is_null():
    assert ig.unix_iso(1797724800) == "2026-12-20T00:00:00+00:00"
    assert ig.unix_iso(0) is None


# --- сборщик без сети — подставной requests ---

TOKEN = "EAAB123fake"                        # короткий: не похож на шаблоны secret_scan
IG = "17841400000000001"
BASE = "https://graph.facebook.com/v26.0"
TOTALS = {7: {"views": 5400, "total_interactions": 210, "profile_views": 80, "accounts_engaged": 150, "reach": 3100},
          30: {"views": 21000, "total_interactions": 900, "profile_views": 310, "accounts_engaged": 600, "reach": 12000}}
# окно 90 — три куска по 30 суток, от свежего к старому; у каждого куска свои числа, чтобы сумма была видна
CHUNKS_90 = [{"views": 21000, "total_interactions": 900, "profile_views": 310, "accounts_engaged": 600, "reach": 12000},
             {"views": 18000, "total_interactions": 800, "profile_views": 290, "accounts_engaged": 550, "reach": 11000},
             {"views": 15000, "total_interactions": 700, "profile_views": 250, "accounts_engaged": 500, "reach": 9000}]
SUM_90 = {"views": 54000, "total_interactions": 2400}       # охват, вовлечённые и посещения профиля не складываются
ADDITIVE = "views,total_interactions"
INSIGHTS = {"reach": 900, "likes": 60, "comments": 4, "shares": 7, "saved": 11, "views": 1500}
MEDIA = [
    {"id": "18000000000000303", "timestamp": "2026-10-18T10:00:00+0000", "media_product_type": "REELS",
     "like_count": 60, "comments_count": 4, "caption": "  " + "я" * 120, "permalink": "https://www.instagram.com/reel/EXAMPLE303/",
     "username": "SECRET_FOLLOWER_NAME", "owner": {"id": "1"}},                  # лишние поля не должны пройти
    {"id": "18000000000000302", "timestamp": "2026-10-15T08:00:00+0000", "media_product_type": "FEED",
     "like_count": 35, "comments_count": 2, "permalink": "https://www.instagram.com/p/EXAMPLE302/"},   # без подписи
]
STORIES = [{"id": "17900000000000102", "timestamp": "2026-10-18T02:00:00+0000"},
           {"id": "17900000000000103", "timestamp": "2026-10-18T17:30:00+0000"}]
NO_TIME = "нет времени (бюджет 240 с)"


class Resp:
    status_code = 200

    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self.payload


class HTTPError(Exception):
    """Как requests.HTTPError: в тексте URL запроса, в response — код и error.message."""
    def __init__(self, url, status=400, message="Invalid parameter"):
        super().__init__(f"{status} Client Error: Bad Request for url: {url}")
        self.response = types.SimpleNamespace(status_code=status, json=lambda: {"error": {"message": message}})


class ConnectionError(Exception):   # noqa: A001 — имя как у requests: оно и попадёт в errors
    pass


class ReadTimeout(Exception):
    pass


def _part(path: str, params: dict) -> str:
    """Какую часть снимка обслуживает запрос."""
    if path == IG:
        return "profile"
    if path == f"{IG}/insights":
        if params["metric"] == "reach":
            return "reach_daily"
        if params["metric"] == "follows_and_unfollows":
            return "follows"
        if params["metric"] == ADDITIVE:      # кусок окна 90: span у него 30 суток, как у окна 30
            return "totals.90"
        return f"totals.{(params['until'] - params['since']) // 86400}"
    if path == "debug_token":
        return "token"
    if path in (f"{IG}/media", f"{IG}/stories"):
        return path.split("/")[1]
    media_id = path.removesuffix("/insights")
    return "latest_insights" if any(m["id"] == media_id for m in MEDIA) else f"story:{media_id}"


def _reach_points(params: dict) -> list[dict]:
    """Точки с end_time в (since, until] — каждые сутки в 07:00 UTC; значение — число месяца end_time."""
    points, t = [], params["since"] // 86400 * 86400 + 7 * 3600
    if t <= params["since"]:
        t += 86400
    while t <= params["until"]:
        end = datetime.fromtimestamp(t, timezone.utc)
        points.append({"value": end.day, "end_time": end.strftime("%Y-%m-%dT%H:%M:%S+0000")})
        t += 86400
    return points


def _only(asked: str, values: dict, shape) -> dict:
    """Ответ insights ровно с запрошенными метриками, которые у нас есть."""
    return {"data": [{"name": name, "period": "day", **shape(values[name])}
                     for name in asked.split(",") if name in values]}


def _total(value) -> dict:
    return {"total_value": {"value": value}}


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now


class FakeGraph:
    """requests без сети. fail: часть -> исключение; answers: часть -> payload или fn(params);
    tick — сколько «секунд» съедает запрос на подставных часах clock."""

    def __init__(self, fail=None, answers=None, media=MEDIA, clock=None, tick=0.0):
        self.fail, self.answers, self.media = fail or {}, answers or {}, media
        self.clock, self.tick, self.calls = clock, tick, []
        self.creds = None

    def get(self, url, params=None, headers=None, timeout=None):
        assert url.startswith(BASE + "/")
        params = dict(params or {})
        part = _part(url[len(BASE) + 1:], params)
        self.calls.append({"part": part, "url": url, "params": params, "headers": headers, "timeout": timeout})
        if self.clock:
            self.clock.now += self.tick
        if part in self.fail:
            raise self.fail[part]
        answer = self.answers.get(part, self.default)
        return Resp(answer(params) if callable(answer) else answer)

    def default(self, params):
        part = self.calls[-1]["part"]
        if part == "profile":
            return {"username": "example_user", "followers_count": 1234, "media_count": 211, "id": IG}
        if part == "reach_daily":
            return {"data": [{"name": "reach", "period": "day", "values": _reach_points(params)}]}
        if part == "totals.90":                # n-й кусок окна 90 (от свежего) — n-й ответ из CHUNKS_90
            return _only(params["metric"], CHUNKS_90[len(self.of(part)) - 1], _total)
        if part.startswith("totals."):
            return _only(params["metric"], TOTALS[int(part.split(".")[1])], _total)
        if part == "follows":
            return {"data": [{"name": "follows_and_unfollows", "period": "day", "total_value": {"breakdowns": [
                {"dimension_keys": ["follow_type"], "results": [{"dimension_values": ["FOLLOWER"], "value": 40},
                                                                {"dimension_values": ["NON_FOLLOWER"], "value": 12}]}]}}]}
        if part == "media":
            return {"data": self.media, "paging": {"cursors": {"before": "B", "after": "A"}}}   # без next — одна страница
        if part == "latest_insights":
            return _only(params["metric"], INSIGHTS, lambda v: {"values": [{"value": v}]})
        if part == "stories":
            return {"data": STORIES}
        if part.startswith("story:"):
            return {"data": [{"name": "reach", "period": "lifetime", "values": [{"value": 33}]}]}
        return {"data": {"app_id": "1", "type": "USER", "is_valid": True, "expires_at": 0,
                         "data_access_expires_at": 1797724800, "scopes": ["instagram_basic"], "user_id": "1"}}

    def of(self, part):
        return [c for c in self.calls if c["part"] == part]


def _setup(tmp_path, monkeypatch, graph, creds=None) -> FakeGraph:
    """Файл ключей в tmp_path и подставной requests; путь файла — graph.creds."""
    path = tmp_path / "instagram.json"
    path.write_text(json.dumps(creds or {"access_token": TOKEN, "ig_user_id": IG}), encoding="utf-8")
    graph.creds = str(path)
    monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(get=graph.get))
    if graph.clock:
        monkeypatch.setattr(ig, "time", graph.clock)
    return graph


def _run(argv, capsys) -> tuple[int, str, str]:
    code = ig.main(argv)
    out, err = capsys.readouterr()
    assert TOKEN not in out + err
    return code, out, err


def _go(graph, capsys, *args) -> tuple[int, str, str]:
    """main(режим и флаги + --creds файла из _setup)."""
    return _run([*args, "--creds", graph.creds], capsys)


def test_profile_snapshot(tmp_path, monkeypatch, capsys):
    graph = _setup(tmp_path, monkeypatch, FakeGraph())
    code, out, _ = _go(graph, capsys, "profile")
    snap = json.loads(out)
    assert code == 0 and out.count("\n") == 1 and snap["v"] == 1 and snap["source"] == "instagram"
    assert snap["data"] == {"followers": 1234, "media_count": 211, "username": "example_user"} and snap["errors"] == {}
    [call] = graph.calls
    assert call["url"] == f"{BASE}/{IG}" and call["params"] == {"fields": "username,followers_count,media_count"}
    assert call["headers"] == {"Authorization": f"Bearer {TOKEN}"} and call["timeout"] == 20


def test_profile_request_failure_exits_1_scrubbed(tmp_path, monkeypatch, capsys):
    url = f"{BASE}/{IG}?fields=followers_count&access_token={TOKEN}"
    graph = _setup(tmp_path, monkeypatch, FakeGraph(fail={"profile": HTTPError(url, 400, "Invalid OAuth access token")}))
    code, out, err = _go(graph, capsys, "profile")
    assert code == 1 and out == "" and err.strip() == "profile: HTTPError HTTP 400: Invalid OAuth access token"


@pytest.mark.parametrize("answer, data, error", [
    ({"username": "example_user", "followers_count": 1234},
     {"followers": 1234, "media_count": None, "username": "example_user"}, "нет поля media_count"),
    ({"followers_count": 1234, "media_count": 211, "username": " "},
     {"followers": 1234, "media_count": 211, "username": None}, "нет поля username"),
    ({"followers_count": 1234}, {"followers": 1234, "media_count": None, "username": None},
     "нет полей: media_count, username"),
])
def test_profile_missing_field_goes_to_errors(tmp_path, monkeypatch, capsys, answer, data, error):
    graph = _setup(tmp_path, monkeypatch, FakeGraph(answers={"profile": answer}))
    code, out, _ = _go(graph, capsys, "profile")
    snap = json.loads(out)
    assert code == 0 and snap["data"] == data and snap["errors"] == {"profile": error}


def test_profile_without_any_number_exits_1(tmp_path, monkeypatch, capsys):
    graph = _setup(tmp_path, monkeypatch, FakeGraph(answers={"profile": {"id": IG, "username": "example_user"}}))
    code, out, err = _go(graph, capsys, "profile")
    assert code == 1 and out == "" and err.strip() == "profile: нет полей: followers_count, media_count"


def test_daily_snapshot(tmp_path, monkeypatch, capsys):
    graph = _setup(tmp_path, monkeypatch, FakeGraph())
    code, out, _ = _go(graph, capsys, "daily")
    snap = json.loads(out)
    data = snap["data"]
    assert code == 0 and out.count("\n") == 1 and snap["source"] == "instagram-daily" and snap["errors"] == {}
    assert list(data) == ["reach_daily", "totals", "follows", "media", "latest_insights", "stories", "token"]
    assert len(data["reach_daily"]) >= 89 and all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) for d in data["reach_daily"])
    assert all(isinstance(v, int) for v in data["reach_daily"].values())
    # 90 — сумма трёх кусков, и только счётчики событий: уникальных аккаунтов в окне 90 нет вовсе
    assert data["totals"] == {"7": TOTALS[7], "30": TOTALS[30], "90": SUM_90}
    assert data["follows"] == {"follows": 40, "unfollows": 12}
    assert data["media"] == [
        {"id": "18000000000000303", "timestamp": "2026-10-18T10:00:00+0000", "media_product_type": "REELS",
         "like_count": 60, "comments_count": 4, "caption": "я" * 80, "permalink": "https://www.instagram.com/reel/EXAMPLE303/"},
        {"id": "18000000000000302", "timestamp": "2026-10-15T08:00:00+0000", "media_product_type": "FEED",
         "like_count": 35, "comments_count": 2, "caption": "", "permalink": "https://www.instagram.com/p/EXAMPLE302/"}]
    assert data["latest_insights"] == {"id": "18000000000000303", **INSIGHTS}          # Reels — с views
    assert data["stories"] == [{**STORIES[0], "reach": 33}, {**STORIES[1], "reach": 33}]
    assert data["token"] == {"data_access_expires_at": "2026-12-20T00:00:00+00:00", "expires_at": None}
    assert "SECRET_FOLLOWER_NAME" not in out


def test_health_counts_token_days_from_collector_snapshot(tmp_path, monkeypatch, capsys):
    """Срок токена из снимка сборщика доходит до строки здоровья: health читает
    data.token.data_access_expires_at последнего instagram-daily."""
    graph = _setup(tmp_path, monkeypatch, FakeGraph())
    out = _go(graph, capsys, "daily")[1]
    ctx = _empty_ctx(tmp_path)
    (ctx.data_dir / "instagram-daily.jsonl").write_text(out, encoding="utf-8")
    rows = {row["key"]: row for row in health.rows(ctx)}
    assert rows["instagram-daily"]["token_days_left"] == (date(2026, 12, 20) - date(2026, 10, 19)).days
    assert rows["instagram"]["token_days_left"] is None


def test_daily_reach_keys_follow_utc_offset(tmp_path, monkeypatch, capsys):
    # точки Meta — в 07:00 UTC, в конце тихоокеанских суток: в UTC−8 бо́льшая их часть — на той же
    # дате, в UTC+7 — уже на следующей
    graph = _setup(tmp_path, monkeypatch, FakeGraph())
    east = json.loads(_go(graph, capsys, "daily", "--utc-offset", "7")[1])["data"]["reach_daily"]
    west = json.loads(_go(graph, capsys, "daily", "--utc-offset", "-8")[1])["data"]["reach_daily"]
    shifted = {(date.fromisoformat(day) - timedelta(days=1)).isoformat(): value for day, value in east.items()}
    assert east and west == shifted


def test_daily_requests_shape(tmp_path, monkeypatch, capsys):
    graph = _setup(tmp_path, monkeypatch, FakeGraph())
    assert _go(graph, capsys, "daily")[0] == 0
    for call in graph.calls:
        assert call["headers"] == {"Authorization": f"Bearer {TOKEN}"} and call["timeout"] == 20
        if call["part"] != "token":                                # токен — только заголовком
            assert TOKEN not in call["url"] + json.dumps(call["params"]), call["part"]
    [token] = graph.of("token")
    assert token["url"] == f"{BASE}/debug_token" and token["params"] == {"input_token": TOKEN}
    for days in (d for d in ig.WINDOWS if d <= 30):            # окна, что Meta отдаёт одним запросом
        [t] = graph.of(f"totals.{days}")
        assert t["params"]["metric_type"] == "total_value" and t["params"]["period"] == "day"
        assert t["params"]["metric"].split(",") == list(ig.TOTAL_VALUE)                # views и reach — здесь же
        assert t["params"]["until"] - t["params"]["since"] == days * 86400
    # окно 90 — три куска по 30 суток стык в стык, от свежего к старому, свежий кончается там же, где окно 30
    pieces = [c["params"] for c in graph.of("totals.90")]
    assert len(pieces) == 3 and all(p["metric"] == ADDITIVE and p["metric_type"] == "total_value" for p in pieces)
    assert all(p["until"] - p["since"] == 30 * 86400 for p in pieces)
    assert all(newer["since"] == older["until"] for newer, older in zip(pieces, pieces[1:]))
    assert pieces[0]["until"] == graph.of("totals.30")[0]["params"]["until"]
    reach = graph.of("reach_daily")                            # по умолчанию 90 суток — три куска
    assert len(reach) == 3 and all(r["params"]["period"] == "day" and "metric_type" not in r["params"] for r in reach)
    assert all(r["params"]["until"] - r["params"]["since"] <= 30 * 86400 for r in reach)
    [follows] = graph.of("follows")
    assert follows["params"]["metric_type"] == "total_value" and follows["params"]["breakdown"] == "follow_type"
    assert follows["params"]["until"] - follows["params"]["since"] == 30 * 86400
    [media] = graph.of("media")
    assert media["params"] == {"fields": "id,timestamp,media_product_type,like_count,comments_count,caption,permalink",
                               "limit": 50}
    [insights] = graph.of("latest_insights")
    assert insights["url"] == f"{BASE}/18000000000000303/insights"
    assert insights["params"] == {"metric": "reach,likes,comments,shares,saved,views"}
    assert graph.of("stories")[0]["params"] == {"fields": "id,timestamp"}
    assert [c["params"] for c in graph.calls if c["part"].startswith("story:")] == [{"metric": "reach"}] * 2


@pytest.mark.parametrize("flags, pieces, days", [
    ([], 3, 89),                                   # по умолчанию — самое длинное окно страницы, 90 суток
    (["--backfill-days", "30"], 1, 29),
    (["--backfill-days", "45"], 2, 44),
])
def test_daily_backfill_splits_reach_into_30_day_chunks(tmp_path, monkeypatch, capsys, flags, pieces, days):
    graph = _setup(tmp_path, monkeypatch, FakeGraph())
    code, out, _ = _go(graph, capsys, "daily", *flags)
    windows = [(c["params"]["since"], c["params"]["until"]) for c in graph.of("reach_daily")]
    assert code == 0 and len(windows) == pieces and all(b - a <= 30 * 86400 for a, b in windows)
    assert all(a == prev_end for (_, prev_end), (a, _) in zip(windows, windows[1:]))
    assert len(json.loads(out)["data"]["reach_daily"]) >= days


def test_latest_insights_of_feed_post_without_views(tmp_path, monkeypatch, capsys):
    feed_first = [MEDIA[1], MEDIA[0]]
    graph = _setup(tmp_path, monkeypatch, FakeGraph(media=feed_first))
    code, out, _ = _go(graph, capsys, "daily")
    assert graph.of("latest_insights")[0]["params"] == {"metric": "reach,likes,comments,shares,saved"}
    assert json.loads(out)["data"]["latest_insights"] == {
        "id": "18000000000000302", "reach": 900, "likes": 60, "comments": 4, "shares": 7, "saved": 11}


def test_one_failed_part_keeps_the_rest(tmp_path, monkeypatch, capsys):
    graph = _setup(tmp_path, monkeypatch, FakeGraph(fail={"follows": ReadTimeout(), "totals.30": ReadTimeout()}))
    code, out, _ = _go(graph, capsys, "daily")
    snap = json.loads(out)
    assert code == 0 and snap["errors"] == {"follows": "ReadTimeout", "totals.30": "ReadTimeout"}
    assert snap["data"]["follows"] is None and snap["data"]["totals"] == {"7": TOTALS[7], "30": None, "90": SUM_90}
    assert snap["data"]["media"] and snap["data"]["stories"] and snap["data"]["token"]


def test_window_90_with_a_failed_piece_is_none_not_partial_sum(tmp_path, monkeypatch, capsys):
    # второй кусок (31–60 суток назад) упал: сумма двух остальных выглядела бы как настоящая — её нет
    def piece(params):
        if len(graph.of("totals.90")) == 2:
            raise HTTPError(f"{BASE}/{IG}/insights?access_token={TOKEN}", 400, "(#100) Invalid parameter")
        return _only(params["metric"], CHUNKS_90[0], _total)

    graph = _setup(tmp_path, monkeypatch, FakeGraph(answers={"totals.90": piece}))
    snap = json.loads(_go(graph, capsys, "daily")[1])
    assert snap["errors"] == {"totals.90": "HTTPError HTTP 400: (#100) Invalid parameter"}
    assert snap["data"]["totals"] == {"7": TOTALS[7], "30": TOTALS[30], "90": None}
    assert len(graph.of("totals.90")) == 2                        # после упавшего куска дальше не идём


def test_window_90_metric_missing_in_a_piece_drops_only_that_metric(tmp_path, monkeypatch, capsys):
    def piece(params):
        values = dict(CHUNKS_90[len(graph.of("totals.90")) - 1])
        if len(graph.of("totals.90")) == 3:
            del values["total_interactions"]                     # самый старый кусок — без взаимодействий
        return _only(params["metric"], values, _total)

    graph = _setup(tmp_path, monkeypatch, FakeGraph(answers={"totals.90": piece}))
    snap = json.loads(_go(graph, capsys, "daily")[1])
    assert snap["data"]["totals"]["90"] == {"views": 54000, "total_interactions": None}
    assert snap["errors"] == {"totals.90": "нет метрики total_interactions"}


def test_window_90_budget_runs_out_between_pieces(tmp_path, monkeypatch, capsys):
    # запрос «идёт» 30 с: восьмой (второй кусок окна 90) стартует на 210-й секунде, на третий времени нет
    graph = _setup(tmp_path, monkeypatch, FakeGraph(clock=Clock(), tick=30))
    snap = json.loads(_go(graph, capsys, "daily")[1])
    assert [c["part"] for c in graph.calls][-3:] == ["totals.30", "totals.90", "totals.90"]
    assert snap["data"]["totals"] == {"7": TOTALS[7], "30": TOTALS[30], "90": None}
    assert snap["errors"]["totals.90"] == NO_TIME


def test_answers_without_expected_fields_go_to_errors(tmp_path, monkeypatch, capsys):
    totals7 = {"data": [{"name": "views", "total_value": {"value": 5400}},
                        {"name": "total_interactions", "total_value": {"value": 210}},
                        {"name": "profile_views", "total_value": {"value": 80}},
                        {"name": "accounts_engaged", "total_value": {}}]}
    follows = {"data": [{"name": "follows_and_unfollows", "total_value": {"breakdowns": [
        {"dimension_keys": ["follow_type"], "results": [{"dimension_values": ["FOLLOWER"], "value": 40}]}]}}]}
    graph = _setup(tmp_path, monkeypatch, FakeGraph(answers={
        "totals.7": totals7, "totals.30": {"data": []}, "follows": follows, "reach_daily": {"data": []},
        "latest_insights": {"data": [{"name": "reach", "values": [{"value": 900}]}]},
        "token": {"data": {"expires_at": 0}}, "media": {"error": "нет data"}}))
    code, out, _ = _go(graph, capsys, "daily")
    snap = json.loads(out)
    assert code == 0 and snap["errors"] == {
        "totals.7": "нет метрик: accounts_engaged, reach",
        "totals.30": "нет метрик: views, total_interactions, profile_views, accounts_engaged, reach",
        "follows": "нет NON_FOLLOWER в разбивке follow_type",
        "reach_daily": "нет метрики reach",
        "media": "нет поля data",
        "latest_insights": "нет media",
        "token": "нет поля data_access_expires_at",
    }
    data = snap["data"]
    assert data["totals"]["7"] == {**TOTALS[7], "accounts_engaged": None, "reach": None}
    assert data["totals"]["30"] is None and data["reach_daily"] is None and data["media"] is None
    assert data["follows"] == {"follows": 40, "unfollows": None}
    assert data["token"] == {"data_access_expires_at": None, "expires_at": None}


def test_latest_insights_missing_metrics_go_to_errors(tmp_path, monkeypatch, capsys):
    graph = _setup(tmp_path, monkeypatch, FakeGraph(answers={
        "latest_insights": {"data": [{"name": "reach", "values": [{"value": 900}]},
                                     {"name": "likes", "total_value": {"value": 60}}]}}))   # новый вид ответа — тоже число
    snap = json.loads(_go(graph, capsys, "daily")[1])
    assert snap["errors"] == {"latest_insights": "нет метрик: comments, shares, saved, views"}
    assert snap["data"]["latest_insights"] == {"id": "18000000000000303", "reach": 900, "likes": 60,
                                               "comments": None, "shares": None, "saved": None, "views": None}


def test_story_reach_failure_keeps_the_list(tmp_path, monkeypatch, capsys):
    url = f"{BASE}/17900000000000103/insights?metric=reach"
    graph = _setup(tmp_path, monkeypatch,
                   FakeGraph(fail={"story:17900000000000103": HTTPError(url, 400, "(#10) Not enough viewers")}))
    code, out, _ = _go(graph, capsys, "daily")
    snap = json.loads(out)
    assert code == 0 and snap["errors"] == {"stories": "HTTPError HTTP 400: (#10) Not enough viewers"}
    assert snap["data"]["stories"] == [{**STORIES[0], "reach": 33}, {**STORIES[1], "reach": None}]


def test_media_paging_follows_after_cursor_with_token_in_header(tmp_path, monkeypatch, capsys):
    newer = [dict(MEDIA[0], id=f"1800000000000{n:04d}") for n in range(30)]

    def media(params):
        if "after" not in params:
            return {"data": newer, "paging": {"cursors": {"after": "CUR1"},
                                              "next": f"{BASE}/{IG}/media?after=CUR1&access_token={TOKEN}"}}
        return {"data": newer[:25], "paging": {"cursors": {"after": "CUR2"}, "next": f"{BASE}/{IG}/media?after=CUR2"}}

    graph = _setup(tmp_path, monkeypatch, FakeGraph(answers={"media": media}))
    code, out, _ = _go(graph, capsys, "daily")
    pages = graph.of("media")
    assert code == 0 and len(json.loads(out)["data"]["media"]) == 50
    assert [p["params"].get("after") for p in pages] == [None, "CUR1"] and pages[1]["params"]["limit"] == 20
    assert all(p["url"] == f"{BASE}/{IG}/media" for p in pages)


def test_media_second_page_failure_keeps_first(tmp_path, monkeypatch, capsys):
    calls = []

    def media(params):
        calls.append(params)
        if len(calls) > 1:
            raise ReadTimeout()
        return {"data": MEDIA, "paging": {"cursors": {"after": "CUR1"}, "next": "есть"}}

    graph = _setup(tmp_path, monkeypatch, FakeGraph(answers={"media": media}))
    snap = json.loads(_go(graph, capsys, "daily")[1])
    assert len(snap["data"]["media"]) == 2 and snap["errors"] == {"media": "ReadTimeout"}
    assert snap["data"]["latest_insights"]["id"] == "18000000000000303"


@pytest.mark.parametrize("failure", [
    ConnectionError(f"HTTPSConnectionPool: Max retries exceeded with url: /v26.0/debug_token?input_token={TOKEN}"),
    HTTPError(f"{BASE}/debug_token?input_token={TOKEN}", 400, f"Invalid input_token {TOKEN}"),
])
def test_token_never_leaks_when_debug_token_fails(tmp_path, monkeypatch, capsys, failure):
    graph = _setup(tmp_path, monkeypatch, FakeGraph(fail={"token": failure}))
    code, out, err = _go(graph, capsys, "daily")                   # _run: токена нет ни в stdout, ни в stderr
    snap = json.loads(out)
    assert code == 0 and snap["data"]["token"] is None and TOKEN not in json.dumps(snap)
    assert snap["errors"]["token"] in ("ConnectionError", "HTTPError HTTP 400: Invalid input_token ***")


LONG_TOKEN = "EAAB" + "x" * 196             # длина долгоживущего токена Meta; шаблонам secret_scan не отвечает
LONG_CREDS = {"access_token": LONG_TOKEN, "ig_user_id": IG}


@pytest.mark.parametrize("pad", [0, 150, 170, 176])     # от токена после обрезки остаётся 180, 30, 10 и 4 символа
def test_long_token_quoted_by_meta_is_cut_after_truncation(tmp_path, monkeypatch, capsys, pad):
    # scrub_error режет текст до 200 символов: полного токена в строке уже нет — вычищается его начало
    failure = HTTPError(f"{BASE}/debug_token", 400, "a" * pad + LONG_TOKEN)
    graph = _setup(tmp_path, monkeypatch, FakeGraph(fail={"token": failure}), creds=LONG_CREDS)
    code, out, err = _go(graph, capsys, "daily")
    assert code == 0 and json.loads(out)["errors"]["token"] == "HTTPError HTTP 400: " + "a" * pad + "***"
    assert LONG_TOKEN[:4] not in out + err and "xxxx" not in out + err


def test_long_token_never_reaches_stderr(tmp_path, monkeypatch, capsys):
    failure = HTTPError(f"{BASE}/{IG}", 400, f"Bad token {LONG_TOKEN} for this app")
    graph = _setup(tmp_path, monkeypatch, FakeGraph(fail={"profile": failure}), creds=LONG_CREDS)
    code, out, err = _go(graph, capsys, "profile")
    assert code == 1 and out == "" and err.strip() == "profile: HTTPError HTTP 400: Bad token ***"


def test_request_timeout_shrinks_to_what_is_left_of_budget(tmp_path, monkeypatch, capsys):
    # запрос «идёт» 47 с: шестой стартует на 235-й секунде из 240 — ему 5 с, а не 20
    graph = _setup(tmp_path, monkeypatch, FakeGraph(clock=Clock(), tick=47))
    assert _go(graph, capsys, "daily")[0] == 0
    assert [c["timeout"] for c in graph.calls] == [20, 20, 20, 20, 20, 5]
    budget = ig.Budget(240)                                  # те же подставные часы
    graph.clock.now += 239.5
    assert budget.timeout(ig.TIMEOUT) == 1                   # меньше секунды не даём


def test_budget_cuts_the_tail_and_still_ships_snapshot(tmp_path, monkeypatch, capsys):
    # каждый запрос «идёт» 50 с: после пятого бюджет 240 с исчерпан — дальше ни одного запроса
    graph = _setup(tmp_path, monkeypatch, FakeGraph(clock=Clock(), tick=50))
    code, out, _ = _go(graph, capsys, "daily")
    snap = json.loads(out)
    assert code == 0 and len(graph.calls) == 5
    assert [c["part"] for c in graph.calls] == ["stories", "story:17900000000000102", "story:17900000000000103",
                                                "token", "totals.7"]      # сначала то, что потом не добрать
    assert snap["errors"] == {"totals.30": NO_TIME, "totals.90": NO_TIME, "follows": NO_TIME, "media": NO_TIME,
                              "latest_insights": "нет media", "reach_daily": NO_TIME}
    assert snap["data"]["stories"][1]["reach"] == 33 and snap["data"]["token"]["expires_at"] is None
    assert snap["data"]["totals"] == {"7": TOTALS[7], "30": None, "90": None}


def test_budget_runs_out_among_stories(tmp_path, monkeypatch, capsys):
    graph = _setup(tmp_path, monkeypatch, FakeGraph(clock=Clock(), tick=100))
    code, out, _ = _go(graph, capsys, "daily")
    snap = json.loads(out)
    assert code == 0 and len(graph.calls) == 3
    assert snap["data"]["stories"] == [{**STORIES[0], "reach": 33}, {**STORIES[1], "reach": 33}]
    graph = _setup(tmp_path, monkeypatch, FakeGraph(clock=Clock(), tick=150))
    snap = json.loads(_go(graph, capsys, "daily")[1])
    assert snap["data"]["stories"] == [{**STORIES[0], "reach": 33}, {**STORIES[1], "reach": None}]
    assert snap["errors"]["stories"] == NO_TIME and set(snap["errors"]) == {
        "stories", "token", "totals.7", "totals.30", "totals.90", "follows", "media", "latest_insights", "reach_daily"}


def test_budget_and_request_timeout_fit_job_limits():
    # запрос, начатый на последней секунде бюджета, идёт до connect + read; всё — в сроке задания
    assert ig.BUDGET + 2 * ig.TIMEOUT <= jobs.BY_KEY["instagram-daily"].timeout
    assert 2 * ig.TIMEOUT <= jobs.BY_KEY["instagram"].timeout              # profile — один запрос
    assert ig.NO_TIME == NO_TIME


@pytest.mark.parametrize("key, mode", [("instagram", "profile"), ("instagram-daily", "daily")])
def test_collector_accepts_exactly_runner_arguments(key, mode):
    job = jobs.BY_KEY[key]
    assert job.script == "instagram.py"
    args = ig.parse_args(jobs.args(job, make_config()))
    assert args.mode == mode and args.creds.endswith("instagram.json") and args.utc_offset == 7
    if mode == "daily":     # run.py one instagram-daily --backfill-days 90 — хвост дописывается к аргументам задания
        assert ig.parse_args(jobs.args(job, make_config()) + ["--backfill-days", "90"]).backfill_days == 90


def test_daily_exits_1_when_every_part_fails(tmp_path, monkeypatch, capsys):
    parts = ("reach_daily", "totals.7", "totals.30", "totals.90", "follows", "media", "stories", "token")
    graph = _setup(tmp_path, monkeypatch, FakeGraph(fail={p: ReadTimeout() for p in parts}))
    code, out, err = _go(graph, capsys, "daily")
    assert code == 1 and out == ""
    assert all(f"{p}: ReadTimeout" in err for p in parts) and "latest_insights: нет media" in err


@pytest.mark.parametrize("args", [[], ["weekly"], ["profile", "x"], ["daily", "--backfill-days"],
                                  ["daily", "--backfill-days", "0"], ["daily", "--backfill-days", "много"],
                                  ["daily", "--days", "30"], ["profile", "--backfill-days", "5"],
                                  ["daily", "--utc-offset", "абв"], ["daily", "--utc-offset", "15"],
                                  ["daily", "--utc-offset", "nan"]])
def test_bad_arguments_exit_2_without_requests(tmp_path, monkeypatch, capsys, args):
    graph = _setup(tmp_path, monkeypatch, FakeGraph())
    code, out, err = _go(graph, capsys, *args)
    assert (code, out) == (2, "") and "usage:" in err and graph.calls == []


def test_creds_flag_is_required(tmp_path, monkeypatch, capsys):
    graph = _setup(tmp_path, monkeypatch, FakeGraph())
    code, out, err = _run(["daily"], capsys)
    assert (code, out) == (2, "") and "--creds" in err and graph.calls == []


@pytest.mark.parametrize("content, message", [
    (None, "не прочитан (FileNotFoundError)"),
    ("{не json", "не прочитан (JSONDecodeError)"),
    ('["EAAB123fake"]', "нужен JSON-объект с полями access_token, ig_user_id"),
    ({"access_token": TOKEN}, "нет поля ig_user_id"),
    ({"access_token": " ", "ig_user_id": IG}, "нет поля access_token"),
    ({"ig_user_id": True}, "нет полей: access_token, ig_user_id"),
    ({"access_token": TOKEN, "ig_user_id": "example_user"}, "ig_user_id — числовой id аккаунта в Graph API"),
])
def test_bad_creds_exit_1_without_requests_or_values(tmp_path, monkeypatch, capsys, content, message):
    graph = _setup(tmp_path, monkeypatch, FakeGraph())
    path = tmp_path / "instagram.json"
    if content is None:
        path.unlink()
    elif isinstance(content, str):
        path.write_text(content, encoding="utf-8")
    else:
        path.write_text(json.dumps(content), encoding="utf-8")
    code, out, err = _go(graph, capsys, "profile")               # _run: значения токена в выводе нет
    assert code == 1 and out == "" and message in err and graph.calls == []
    # строка уходит в status.json и на страницу: только имя файла, без папок с именем пользователя ОС
    assert err.strip().startswith("файл ключей instagram.json: ") and str(tmp_path) not in err


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])   # Блокнот «UTF-8 с BOM», PowerShell 5.1
def test_creds_saved_with_bom_or_utf16_are_read(tmp_path, monkeypatch, capsys, encoding):
    graph = _setup(tmp_path, monkeypatch, FakeGraph())
    path = tmp_path / "instagram.json"
    path.write_text(path.read_text(encoding="utf-8"), encoding=encoding)
    code, out, err = _go(graph, capsys, "profile")
    assert code == 0 and err == "" and json.loads(out)["data"]["followers"] == 1234


def test_missing_requests_points_to_venv_python(tmp_path, monkeypatch, capsys):
    graph = _setup(tmp_path, monkeypatch, FakeGraph())
    monkeypatch.setitem(sys.modules, "requests", None)          # import requests -> ImportError
    code, out, err = _go(graph, capsys, "profile")
    assert (code, out) == (1, "") and err.strip() == ig.NO_REQUESTS
    assert f"{ig.VENV_PYTHON} -m pip install -r requirements.txt" in err
    assert ig.VENV_PYTHON == (r".venv\Scripts\python.exe" if os.name == "nt" else ".venv/bin/python")


def test_ig_user_id_may_be_a_json_number(tmp_path, monkeypatch, capsys):
    graph = _setup(tmp_path, monkeypatch, FakeGraph(), creds={"access_token": TOKEN, "ig_user_id": int(IG)})
    assert _go(graph, capsys, "profile")[0] == 0 and graph.calls[0]["url"] == f"{BASE}/{IG}"


def test_script_runs_on_its_own_without_network():
    """Человек запускает файл напрямую: без аргументов — usage и код 2, --help — код 0; ни
    requests, ни сеть для этого не нужны."""
    script = str(COLLECTORS / "instagram.py")
    bare = subprocess.run([sys.executable, script], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert bare.returncode == 2 and bare.stdout == "" and "usage: instagram.py" in bare.stderr
    helped = subprocess.run([sys.executable, script, "--help"], capture_output=True, text=True, encoding="utf-8",
                            timeout=60)
    assert helped.returncode == 0 and "--creds" in helped.stdout and "--utc-offset" in helped.stdout


def test_collector_carries_reference_snippet_verbatim():
    snippet = (COLLECTORS / "common_snippet.md").read_text(encoding="utf-8")
    [code] = re.findall(r"```python\n(.*?)```", snippet, flags=re.S)
    source = (COLLECTORS / "instagram.py").read_text(encoding="utf-8")
    assert "def scrub_error" in code and "def emit" in code and code in source
    # redact и его константы — тоже дословно по эталону (второй блок, «python redact»)
    [redact] = re.findall(r"```python redact\n(.*?)```", snippet, flags=re.S)
    assert "def redact" in redact and "SECRET_HEAD = " in redact and redact in source
    assert source.count("def redact") == 1 and source.count("SECRET_HEAD = ") == 1


def test_card_reach_mode_windows_are_unique_reach(ctx_ig):
    v = instagram.card(ctx_ig, instagram.followers_daily(ctx_ig))["views"]
    # как пульс: total_value окна; за 90 уникального охвата Meta не отдаёт — None, а не сумма дней или 30-дневное
    assert v["label"] == "охват" and v["total"] == {"7": 3100, "30": 12000, "90": None}
    assert v["change"] == {"7": None, "30": None, "90": None}                  # снимка неделей раньше нет
    assert v["end"] == "2026-10-16" and v["days"] == [["2026-10-15", 120], ["2026-10-16", 95]]


def test_reach_change_pairs_snapshot_taken_w_days_earlier(ctx_ig):
    # новый снимок через неделю минус 45 мин после фикстурного 18.10 17:45 (охват 3100) — пара ему
    append_snapshot(ctx_ig, "instagram-daily", "2026-10-25T17:00:00+00:00",
                    {"totals": {"7": {"reach": 3720}, "30": {"reach": 15000}}})
    c = instagram.card(ctx_ig, {})
    assert c["views"]["total"] == {"7": 3720, "30": 15000, "90": None}
    assert c["views"]["change"] == {"7": 0.2, "30": None, "90": None}           # 3720 / 3100; 30 сут назад снимка нет
    assert c["pulse"]["value"] == c["views"]["total"]["7"]                       # одна подпись — одно число


def test_reach_row_under_window_90_only_while_its_number_is_unknown(ctx_ig):
    labels = lambda c: [m["label"] for m in c["period"]["90"]]          # noqa: E731
    assert labels(instagram.card(ctx_ig, {}))[-1] == "охват"
    # охват за 90 в снимке есть (если сборщик однажды его получит) — число сверху, строки «охват: —» нет
    append_snapshot(ctx_ig, "instagram-daily", "2026-10-19T12:00:00+00:00", {"totals": {"90": {"reach": 30000}}})
    c = instagram.card(dataclasses.replace(ctx_ig), {})
    assert c["views"]["total"]["90"] == 30000 and "охват" not in labels(c)


def test_reach_change_ignores_snapshot_beyond_12h(ctx_ig):
    append_snapshot(ctx_ig, "instagram-daily", "2026-10-26T06:00:00+00:00", {"totals": {"7": {"reach": 2000}}})
    assert instagram.card(ctx_ig, {})["views"]["change"]["7"] is None            # 18.10 17:45 — в 12 ч 15 мин от нужного


def test_reach_now_is_pulse_even_for_last_row_with_broken_time(ctx_ig):
    """«Сейчас» выбирается как у пульса — последняя строка файла, даже с неразборчивой меткой;
    тогда прошлого окна не найти, а не берётся другое «сейчас»."""
    append_snapshot(ctx_ig, "instagram-daily", "кривая", {"totals": {"7": {"reach": 5555}}})
    c = instagram.card(ctx_ig, {})
    assert c["pulse"]["value"] == c["views"]["total"]["7"] == 5555 and c["views"]["change"]["7"] is None


def test_reach_totals_failure_drops_mode_not_sums_daily_reach(ctx_ig, monkeypatch, capsys):
    def boom(_ctx):
        raise KeyError("сломано")
    monkeypatch.setattr(instagram, "_reach_totals", boom)
    c = instagram.card(ctx_ig, instagram.followers_daily(ctx_ig))
    assert "error" not in c and c["views"] is None                               # не сумма reach_daily за 7 дней
    assert "KeyError" in capsys.readouterr().err
