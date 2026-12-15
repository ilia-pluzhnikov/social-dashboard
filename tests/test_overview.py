# tests/test_overview.py
import dataclasses
import math
from datetime import timedelta

import render
from conftest import NOW, append_snapshot, make_ctx
from socialdash.blocks import SPARK_DAYS, WINDOWS, instagram, linkedin, overview, telegram, threads

# 13 ISO-недель своих суток (UTC+7) по неделю NOW (понедельник 19.10.2026) включительно
WEEKS = [f"2026-W{n}" for n in range(31, 44)]
N = len(WEEKS)
# выход контента на фикстуре all, по ISO-неделям своих суток W31…W43
SERIES = {
    "threads": [0, 0, 0, 1, 0, 0, 1, 0, 0, 1, 1, 3, 1],     # 18.10 17:20 UTC — уже 19.10 своих суток (W43)
    "instagram": [0, 0, 1, 0, 0, 0, 0, 0, 0, 1, 0, 2, 0],   # media последнего instagram-daily
    "telegram": [0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 2, 0],    # posts последнего telegram-stats (91 сутки)
    "youtube": [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 1, 0],     # видео 01.08 — суббота W31
    "habr": [0, 0, 0, 1, 0, 0, 0, 0, 0, 1, 0, 2, 0],        # публикации 20.08, 01.10, 15.10 и 18.10
    "linkedin": [0, 0, 0, 0, 0, 1, 0, 0, 0, 1, 0, 2, 0],    # снимок не обрезан (truncated false) — вся история
}
TOTAL = 204 + 596 + 812 + 1234 + 24 + 124       # threads, telegram, linkedin, instagram, youtube, habr


def test_content_weeks_cover_the_longest_window():
    """Число недель выхода контента выведено из SPARK_DAYS, как у графика Threads: окна и недели не разойдутся."""
    assert overview.CONTENT_WEEKS == threads.WEEKS == math.ceil(SPARK_DAYS / 7) == N
    assert overview.CONTENT_WEEKS * 7 >= max(int(w) for w in WINDOWS)


def test_audience_total_skips_platforms_without_history():
    d = {"telegram": {"2026-10-12": 590, "2026-10-19": 595},
         "instagram": {"2026-10-19": 1234}}
    a = overview.audience(d, "2026-10-19")
    assert a["total"] == 1829 and a["delta"]["7"] == 5 and a["skipped"]["7"] == ["instagram"]


def test_content_weeks_shape(ctx_all):
    cw = overview.content_weeks(ctx_all)
    assert len(cw["weeks"]) == N and cw["threads_target"] == 10
    assert all(len(v) == N for v in cw["series"].values()) and len(cw["ig_stories"]) == N


def test_audience_platform_without_series_is_out_of_total_and_listed():
    """Площадка без ряда (LinkedIn при фолбэке на контакты, упавший followers_daily) не входит
    в total — и это видно в skipped_total, а не только в skipped по дельтам."""
    d = {"telegram": {"2026-10-12": 590, "2026-10-19": 595}, "linkedin": {}}
    a = overview.audience(d, "2026-10-19")
    assert a["total"] == 595 and a["skipped_total"] == ["linkedin"]
    assert a["delta"] == {"7": 5, "30": None, "90": None}
    assert a["skipped"] == {"7": ["linkedin"], "30": ["telegram", "linkedin"], "90": ["telegram", "linkedin"]}


def test_audience_without_any_delta_is_none_not_zero():
    a = overview.audience({"instagram": {"2026-10-19": 1234}}, "2026-10-19")
    assert a["delta"] == {w: None for w in WINDOWS} and a["skipped_total"] == []


def test_audience_90_window_from_a_long_series():
    d = {"telegram": {"2026-07-21": 500, "2026-09-19": 560, "2026-10-12": 590, "2026-10-19": 596}}
    a = overview.audience(d, "2026-10-19")
    assert a["delta"] == {"7": 6, "30": 36, "90": 96} and a["skipped"] == {w: [] for w in WINDOWS}


def test_audience_on_all_fixtures(ctx_all):
    a = render.build(ctx_all)["overview"]["audience"]
    assert a["total"] == TOTAL and a["skipped_total"] == []
    # 7: threads +14, telegram +8, linkedin +7, instagram +24; 30 и 90 — только telegram (график роста на 92 дня)
    assert a["delta"] == {"7": 53, "30": 31, "90": 91}
    assert a["skipped"] == {"7": ["youtube", "habr"],
                            "30": ["threads", "linkedin", "instagram", "youtube", "habr"],
                            "90": ["threads", "linkedin", "instagram", "youtube", "habr"]}


def test_linkedin_connections_never_summed_with_followers(ctx_all):
    (ctx_all.data_dir / "linkedin.jsonl").unlink()
    for captured, connections in (("2026-10-17T17:45:40+00:00", 498), ("2026-10-18T17:45:40+00:00", 500)):
        append_snapshot(ctx_all, "linkedin", captured, {"followers": None, "connections": connections},
                        errors={"profile": "нет поля followerCount"})
    data = render.build(ctx_all)
    a = data["overview"]["audience"]
    assert data["cards"]["linkedin"]["audience"] == 500                     # карточка — контакты
    assert a["total"] == TOTAL - 812 and a["skipped_total"] == ["linkedin"]  # в total их нет
    assert all("linkedin" in a["skipped"][w] for w in WINDOWS)


def test_failed_followers_daily_is_listed_as_skipped(ctx_all, monkeypatch):
    monkeypatch.setattr(telegram, "followers_daily", lambda c: 1 / 0)
    data = render.build(ctx_all)
    a = data["overview"]["audience"]
    assert a["total"] == TOTAL - 596 and a["skipped_total"] == ["telegram"]
    assert data["charts"]["followers_daily"]["telegram"] == [[d, None] for d, _ in
                                                             data["charts"]["followers_daily"]["threads"]]


def test_content_weeks_values_on_fixtures(ctx_all):
    cw = overview.content_weeks(ctx_all)
    assert cw["weeks"] == WEEKS
    assert cw["series"] == SERIES
    # первый снимок instagram-daily со сторис — 18.10 (W42): раньше — неизвестно, а не 0
    assert cw["ig_stories"] == [None] * (N - 2) + [2, 1]


def test_content_weeks_follow_iso_weeks_of_own_day(ctx_all):
    """Неделя — по своим суткам (UTC+7): воскресенье 23:30 — ещё прошлая неделя, понедельник 00:30 — уже новая."""
    later = dataclasses.replace(ctx_all, now=NOW + timedelta(days=6, hours=4))   # вс 25.10 23:30 своих суток
    assert overview.content_weeks(later)["weeks"][-1] == "2026-W43"
    later = dataclasses.replace(ctx_all, now=NOW + timedelta(days=6, hours=5))   # пн 26.10 00:30 своих суток
    assert overview.content_weeks(later)["weeks"] == WEEKS[1:] + ["2026-W44"]


def test_content_weeks_unknown_source_is_none_not_zero(ctx_all):
    (ctx_all.data_dir / "telegram-stats.jsonl").unlink()
    (ctx_all.data_dir / "instagram-daily.jsonl").unlink()
    cw = overview.content_weeks(ctx_all)
    assert cw["series"]["telegram"] == [None] * N and cw["series"]["instagram"] == [None] * N
    assert cw["ig_stories"] == [None] * N
    assert cw["series"]["threads"] == SERIES["threads"]


def test_content_weeks_survive_broken_part(ctx_all, monkeypatch, capsys):
    monkeypatch.setattr(threads, "post_times", lambda c: 1 / 0)
    monkeypatch.setattr(instagram, "stories_by_week", lambda c: 1 / 0)
    cw = overview.content_weeks(ctx_all)
    assert cw["series"]["threads"] == [None] * N and cw["ig_stories"] == [None] * N
    assert cw["series"]["youtube"] == SERIES["youtube"]
    err = capsys.readouterr().err
    assert "ZeroDivisionError" in err and "TypeError" not in err


def _ig_media(n: int) -> list[dict]:
    """n публикаций Instagram раз в сутки, самая новая — 00:30 пн 19.10 своих суток (W43), новые первыми."""
    newest = NOW - timedelta(hours=19)
    return [{"id": str(i), "timestamp": (newest - timedelta(days=i)).strftime("%Y-%m-%dT%H:%M:%S+0000"),
             "like_count": 1, "comments_count": 0} for i in range(n)]


def test_instagram_weeks_before_cut_list_are_unknown(ctx_all):
    """Сборщик берёт не больше 50 последних публикаций: список из 50 обрезан — неделя самой старой (пн 31.08,
    W36) и раньше None, а не 0 («постов могло быть больше»); позже — счёт."""
    append_snapshot(ctx_all, "instagram-daily", NOW.isoformat(), {"media": _ig_media(50)})
    assert overview.content_weeks(ctx_all)["series"]["instagram"] == [None] * 6 + [7] * 6 + [1]


def test_instagram_short_media_list_is_complete(ctx_all):
    # 49 публикаций — список полный: недели до самой старой (вт 01.09) — честные нули
    append_snapshot(ctx_all, "instagram-daily", NOW.isoformat(), {"media": _ig_media(49)})
    assert overview.content_weeks(ctx_all)["series"]["instagram"] == [0] * 5 + [6] + [7] * 6 + [1]


def test_instagram_cut_failure_makes_its_row_unknown(ctx_all, monkeypatch, capsys):
    # границу обрезанного списка узнать не удалось — ряд Instagram неизвестен целиком, остальные строятся
    monkeypatch.setattr(instagram, "posts_since", lambda c: 1 / 0)
    cw = overview.content_weeks(ctx_all)
    assert cw["series"]["instagram"] == [None] * N and cw["series"]["threads"] == SERIES["threads"]
    assert "ZeroDivisionError" in capsys.readouterr().err


def test_threads_without_posts_snapshot_is_unknown_not_zero(ctx_all):
    (ctx_all.data_dir / "threads-posts.jsonl").unlink()
    assert overview.content_weeks(ctx_all)["series"]["threads"] == [None] * N


def test_content_weeks_only_for_enabled_platforms(ctx_all):
    """Выключенной площадки в выходе контента нет; сторис и ориентир Threads — только при их площадке."""
    ctx = make_ctx(ctx_all.data_dir, sources={"telegram": {"channel": "example_channel"}})
    cw = overview.content_weeks(ctx)
    assert cw["series"] == {"telegram": SERIES["telegram"]}
    assert cw["ig_stories"] is None and cw["threads_target"] is None
    ctx = make_ctx(ctx_all.data_dir, sources={"threads": {}})
    assert overview.content_weeks(ctx)["threads_target"] is None          # ориентир не задан — линии нет


def test_followers_chart_common_dates():
    d = {"telegram": {"2026-10-17": 593, "2026-10-19": 596}, "linkedin": {}}
    chart = overview.followers_chart(d, "2026-10-19", n=3)
    assert chart == {"telegram": [["2026-10-17", 593], ["2026-10-18", None], ["2026-10-19", 596]],
                     "linkedin": [["2026-10-17", None], ["2026-10-18", None], ["2026-10-19", None]]}


def test_followers_chart_in_build_has_shared_dates_for_the_longest_window(ctx_all):
    data = render.build(ctx_all)
    chart = data["charts"]["followers_daily"]
    assert list(chart) == data["order"]
    dates = [[d for d, _ in rows] for rows in chart.values()]
    assert all(len(ds) == SPARK_DAYS and ds == dates[0] for ds in dates) and dates[0][-1] == "2026-10-19"
    assert chart["threads"][-1] == ["2026-10-19", 204] and chart["instagram"][-2] == ["2026-10-18", None]
    assert chart["telegram"][0] == ["2026-07-22", 506]                  # 90 дней графика роста Telegram


def test_platform_with_gap_at_window_start_is_skipped_not_summed():
    """Telegram снимал каждый день, а у YouTube нет снимка за 12.10 (машина спала) и самый ранний —
    01.10: его рост за 18 суток не входит в «аудиторию всего» за 7 дней, площадка — в skipped["7"]."""
    d = {"telegram": {"2026-10-12": 590, "2026-10-19": 595},
         "youtube": {"2026-10-01": 20, "2026-10-18": 23, "2026-10-19": 24}}
    a = overview.audience(d, "2026-10-19")
    assert a["total"] == 619 and a["delta"]["7"] == 5 and a["skipped"]["7"] == ["youtube"]


def test_stale_platform_has_no_delta_and_is_listed_as_skipped():
    """Последний снимок YouTube 10 суток назад — его дельта 7 дней неизвестна (не 0):
    в сумму дельт не входит, площадка — в skipped["7"]."""
    d = {"telegram": {"2026-10-12": 590, "2026-10-19": 595},
         "youtube": {"2026-10-01": 20, "2026-10-09": 24}}
    a = overview.audience(d, "2026-10-19")
    assert a["total"] == 619 and a["delta"]["7"] == 5 and a["skipped"]["7"] == ["youtube"]


# --- LinkedIn в «выходе контента» ---

def _li_posts(*dates):
    return [{"date": d, "text": "пост", "reactions": 1, "comments": 0} for d in dates]


def test_linkedin_weeks_before_continuous_history_are_unknown(ctx_all):
    """Обрезанный снимок (10 из 10) видит посты лишь с самого старого: неделя, где история началась, и
    раньше — None («постов могло быть больше»), позже — счёт."""
    (ctx_all.data_dir / "linkedin-posts.jsonl").unlink()
    dates = [f"2026-10-{d:02d}T09:00:00+00:00" for d in (18, 17, 16, 15, 14, 13, 12, 11, 10, 9)]   # 09.10 — W41
    append_snapshot(ctx_all, "linkedin-posts", "2026-10-18T17:46:10+00:00",
                    {"posts": _li_posts(*dates), "max_posts": 10, "truncated": True})
    cw = overview.content_weeks(ctx_all)
    assert cw["series"]["linkedin"] == [None] * (N - 2) + [7, 0]          # W31–W41 неизвестны; 12–18.10 — W42


def test_linkedin_without_posts_snapshot_is_unknown_not_zero(ctx_all):
    (ctx_all.data_dir / "linkedin-posts.jsonl").unlink()
    assert overview.content_weeks(ctx_all)["series"]["linkedin"] == [None] * N


def test_linkedin_weeks_failure_keeps_other_rows(ctx_all, monkeypatch):
    monkeypatch.setattr(linkedin, "posts_by_week", lambda *a: 1 / 0)
    cw = overview.content_weeks(ctx_all)
    assert cw["series"]["linkedin"] == [None] * N and cw["series"]["telegram"] == SERIES["telegram"]
