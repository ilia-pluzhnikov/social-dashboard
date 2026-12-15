# tests/test_overview.py
import dataclasses
import math
from datetime import timedelta

import render
from conftest import NOW, append_snapshot, make_ctx
from socialdash.blocks import SPARK_DAYS, WINDOWS, instagram, linkedin, overview, telegram, threads

# 13 ISO weeks of the local day (UTC+7) up to and including the week of NOW (Monday 19 Oct 2026)
WEEKS = [f"2026-W{n}" for n in range(31, 44)]
N = len(WEEKS)
# posting activity on the "all" fixture, by ISO week of the local day, W31…W43
SERIES = {
    "threads": [0, 0, 0, 1, 0, 0, 1, 0, 0, 1, 1, 3, 1],     # 18 Oct 17:20 UTC is already 19 Oct locally (W43)
    "instagram": [0, 0, 1, 0, 0, 0, 0, 0, 0, 1, 0, 2, 0],   # media of the last instagram-daily
    "telegram": [0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 2, 0],    # posts of the last telegram-stats (91 days)
    "youtube": [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 1, 0],     # video on 1 Aug, a Saturday of W31
    "bluesky": [0, 0, 0, 0, 0, 1, 0, 0, 0, 1, 0, 2, 0],     # the post of 1 June is older than the 13 weeks
    "habr": [0, 0, 0, 1, 0, 0, 0, 0, 0, 1, 0, 2, 0],        # publications on 20 Aug, 1 Oct, 15 Oct and 18 Oct
    "linkedin": [0, 0, 0, 0, 0, 1, 0, 0, 0, 1, 0, 2, 0],    # not cut (truncated false): the whole history
}
TOTAL = 204 + 596 + 812 + 1234 + 24 + 83 + 124   # threads, telegram, linkedin, instagram, youtube, bluesky, habr


def test_content_weeks_cover_the_longest_window():
    """The number of posting activity weeks comes from SPARK_DAYS, as for the Threads chart: windows and weeks agree."""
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
    """A platform without a series (LinkedIn falling back to connections, a failed followers_daily) is not in
    total, and skipped_total shows it, not only skipped by deltas."""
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
    # 7: threads +14, telegram +8, linkedin +7, instagram +24; 30 and 90: telegram only (a 92-day growth chart)
    assert a["delta"] == {"7": 53, "30": 31, "90": 91}
    assert a["skipped"] == {"7": ["youtube", "bluesky", "habr"],
                            "30": ["threads", "linkedin", "instagram", "youtube", "bluesky", "habr"],
                            "90": ["threads", "linkedin", "instagram", "youtube", "bluesky", "habr"]}


def test_linkedin_connections_never_summed_with_followers(ctx_all):
    (ctx_all.data_dir / "linkedin.jsonl").unlink()
    for captured, connections in (("2026-10-17T17:45:40+00:00", 498), ("2026-10-18T17:45:40+00:00", 500)):
        append_snapshot(ctx_all, "linkedin", captured, {"followers": None, "connections": connections},
                        errors={"profile": "missing field followerCount"})
    data = render.build(ctx_all)
    a = data["overview"]["audience"]
    assert data["cards"]["linkedin"]["audience"] == 500                     # the card shows connections
    assert a["total"] == TOTAL - 812 and a["skipped_total"] == ["linkedin"]  # total does not have them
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
    # the first instagram-daily snapshot with stories is on 18 Oct (W42): earlier is unknown, not 0
    assert cw["ig_stories"] == [None] * (N - 2) + [2, 1]


def test_content_weeks_follow_iso_weeks_of_own_day(ctx_all):
    """The week follows the local day (UTC+7): Sunday 23:30 is still the old week, Monday 00:30 is a new one."""
    later = dataclasses.replace(ctx_all, now=NOW + timedelta(days=6, hours=4))   # Sun 25 Oct 23:30 local
    assert overview.content_weeks(later)["weeks"][-1] == "2026-W43"
    later = dataclasses.replace(ctx_all, now=NOW + timedelta(days=6, hours=5))   # Mon 26 Oct 00:30 local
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
    """n Instagram publications, one a day, the newest at 00:30 Mon 19 Oct local (W43), newest first."""
    newest = NOW - timedelta(hours=19)
    return [{"id": str(i), "timestamp": (newest - timedelta(days=i)).strftime("%Y-%m-%dT%H:%M:%S+0000"),
             "like_count": 1, "comments_count": 0} for i in range(n)]


def test_instagram_weeks_before_cut_list_are_unknown(ctx_all):
    """The collector takes at most the 50 latest publications: a list of 50 is cut, so the week of the oldest
    (Mon 31 Aug, W36) and earlier are None, not 0 ("there may have been more posts"); later weeks are counts."""
    append_snapshot(ctx_all, "instagram-daily", NOW.isoformat(), {"media": _ig_media(50)})
    assert overview.content_weeks(ctx_all)["series"]["instagram"] == [None] * 6 + [7] * 6 + [1]


def test_instagram_short_media_list_is_complete(ctx_all):
    # 49 publications: the list is complete, and the weeks before the oldest (Tue 1 Sep) are real zeros
    append_snapshot(ctx_all, "instagram-daily", NOW.isoformat(), {"media": _ig_media(49)})
    assert overview.content_weeks(ctx_all)["series"]["instagram"] == [0] * 5 + [6] + [7] * 6 + [1]


def test_instagram_cut_failure_makes_its_row_unknown(ctx_all, monkeypatch, capsys):
    # the edge of the cut list is unknown: the whole Instagram row is unknown, the others are built
    monkeypatch.setattr(instagram, "posts_since", lambda c: 1 / 0)
    cw = overview.content_weeks(ctx_all)
    assert cw["series"]["instagram"] == [None] * N and cw["series"]["threads"] == SERIES["threads"]
    assert "ZeroDivisionError" in capsys.readouterr().err


def test_threads_without_posts_snapshot_is_unknown_not_zero(ctx_all):
    (ctx_all.data_dir / "threads-posts.jsonl").unlink()
    assert overview.content_weeks(ctx_all)["series"]["threads"] == [None] * N


def test_content_weeks_only_for_enabled_platforms(ctx_all):
    """A disabled platform is not in posting activity; stories and the Threads target only with their platform."""
    ctx = make_ctx(ctx_all.data_dir, sources={"telegram": {"channel": "example_channel"}})
    cw = overview.content_weeks(ctx)
    assert cw["series"] == {"telegram": SERIES["telegram"]}
    assert cw["ig_stories"] is None and cw["threads_target"] is None
    ctx = make_ctx(ctx_all.data_dir, sources={"threads": {}})
    assert overview.content_weeks(ctx)["threads_target"] is None          # no target set: no line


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
    assert chart["telegram"][0] == ["2026-07-22", 506]                  # 90 days of the Telegram growth chart


def test_platform_with_gap_at_window_start_is_skipped_not_summed():
    """Telegram has a snapshot every day, but YouTube has none on 12 Oct (the machine slept) and its earliest is
    1 Oct: its growth over 18 days is not in the 7-day total audience, and the platform goes to skipped["7"]."""
    d = {"telegram": {"2026-10-12": 590, "2026-10-19": 595},
         "youtube": {"2026-10-01": 20, "2026-10-18": 23, "2026-10-19": 24}}
    a = overview.audience(d, "2026-10-19")
    assert a["total"] == 619 and a["delta"]["7"] == 5 and a["skipped"]["7"] == ["youtube"]


def test_stale_platform_has_no_delta_and_is_listed_as_skipped():
    """The last YouTube snapshot is 10 days old: its 7-day delta is unknown (not 0),
    it is not in the sum of deltas, and the platform goes to skipped["7"]."""
    d = {"telegram": {"2026-10-12": 590, "2026-10-19": 595},
         "youtube": {"2026-10-01": 20, "2026-10-09": 24}}
    a = overview.audience(d, "2026-10-19")
    assert a["total"] == 619 and a["delta"]["7"] == 5 and a["skipped"]["7"] == ["youtube"]


# --- LinkedIn in posting activity ---

def _li_posts(*dates):
    return [{"date": d, "text": "post", "reactions": 1, "comments": 0} for d in dates]


def test_linkedin_weeks_before_continuous_history_are_unknown(ctx_all):
    """A cut snapshot (10 of 10) sees posts only from the oldest one: the week where the history starts and
    earlier are None ("there may have been more posts"), later weeks are counts."""
    (ctx_all.data_dir / "linkedin-posts.jsonl").unlink()
    dates = [f"2026-10-{d:02d}T09:00:00+00:00" for d in (18, 17, 16, 15, 14, 13, 12, 11, 10, 9)]   # 9 Oct is W41
    append_snapshot(ctx_all, "linkedin-posts", "2026-10-18T17:46:10+00:00",
                    {"posts": _li_posts(*dates), "max_posts": 10, "truncated": True})
    cw = overview.content_weeks(ctx_all)
    assert cw["series"]["linkedin"] == [None] * (N - 2) + [7, 0]          # W31–W41 unknown; 12–18 Oct is W42


def test_linkedin_without_posts_snapshot_is_unknown_not_zero(ctx_all):
    (ctx_all.data_dir / "linkedin-posts.jsonl").unlink()
    assert overview.content_weeks(ctx_all)["series"]["linkedin"] == [None] * N


def test_linkedin_weeks_failure_keeps_other_rows(ctx_all, monkeypatch):
    monkeypatch.setattr(linkedin, "posts_by_week", lambda *a: 1 / 0)
    cw = overview.content_weeks(ctx_all)
    assert cw["series"]["linkedin"] == [None] * N and cw["series"]["telegram"] == SERIES["telegram"]
