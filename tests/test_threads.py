"""Threads: the block (threads and threads-posts snapshots) and the threads_insights.py collector.

The fixture tests/fixtures/threads (ctx_threads, local day UTC+7, NOW is Mon 19 Oct 2026 19:30):
- threads.jsonl: four daily snapshots of the older collector (17:45 UTC = 00:45 of the next local
  day): only the w7 and w30 windows, short views by day. Followers 150 (19 Sep), 190 (12 Oct),
  200 (18 Oct), 204 (19 Oct); views by day: 18 Oct first 5, then 7; the second snapshot has no
  username;
- threads-posts.jsonl: three post snapshots: July's with post 1 (no longer in the fresh ones: older
  than 13 weeks), 18 Oct and 19 Oct. Post 3 has no metrics in the fresh snapshot (a failure), post 4
  lacks only quotes there; post 5 came out on 18 Oct at 17:20 UTC, already 19 Oct local time.

The tests of window 90 append a snapshot of the current collector (window w90 and views by day over
182 days) themselves: new_snapshot().
"""
import json
import os
import re
import subprocess
import sys
import time
import types
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

import render
from conftest import COLLECTORS, NOW, ROOT, append_snapshot, load_collector, make_config, make_ctx
from socialdash import jobs
from socialdash.blocks import SPARK_DAYS, WINDOWS, no_posts, threads
from socialdash.timeutil import parse_ts

POST = "https://www.threads.com/@example_user/post/ExamplePost0"
TOTALS_7 = {"likes": 10, "replies": 4, "reposts": 1, "quotes": 0, "clicks": 3}
TOTALS_30 = {"likes": 60, "replies": 20, "reposts": 5, "quotes": 2, "clicks": 9}
TOTALS_90 = {"likes": 120, "replies": 30, "reposts": 6, "quotes": 4, "clicks": 15}
GROWTH_SOON = "follower history builds up from snapshots, the API does not return it — growth appears "


def views_182() -> dict[str, int]:
    """Views by day in a snapshot of the current collector at 00:45 on 19 Oct, local: 182 days to 19 Oct.
    Window 90 up to yesterday (21 Jul - 18 Oct) at 50 a day, the previous 90 days (22 Apr - 20 Jul) and
    earlier at 25, the partial today 1."""
    end = date(2026, 10, 19)
    return {(end - timedelta(days=i)).isoformat(): 1 if i == 0 else 50 if i <= 90 else 25 for i in range(182)}


def new_snapshot(ctx, captured_at="2026-10-18T17:45:10+00:00", followers=204, w90=None, errors=None):
    """A threads snapshot of the current collector: windows w7, w30, w90 and views by day over 182 days."""
    append_snapshot(ctx, "threads", captured_at, {
        "followers": followers, "w7": TOTALS_7, "w30": TOTALS_30, "w90": TOTALS_90 if w90 is None else w90,
        "views_daily": views_182(), "token_expires_at": "2026-12-17T17:45:10+00:00", "username": "example_user"},
        errors)


def _fresh(tmp_path):
    """Ctx over an empty data folder, only Threads on."""
    (tmp_path / "data").mkdir()
    return make_ctx(tmp_path / "data", sources={"threads": {}})


def _period(c, w):
    return {m["label"]: m["value"] for m in c["period"][w]}


def _hints(c, w):
    return {m["label"]: m["hint"] for m in c["period"][w]}


def _ctx(ctx_threads, *, drop=(), **kw):
    """A new Ctx over the same folder (Ctx caches snapshots): drop removes these snapshot files."""
    for name in drop:
        (ctx_threads.data_dir / name).unlink()
    return make_ctx(ctx_threads.data_dir, **kw)


# --- block: series ---

def test_followers_close_own_days(ctx_threads):
    assert threads.followers_daily(ctx_threads) == {
        "2026-09-19": 150, "2026-10-12": 190, "2026-10-18": 200, "2026-10-19": 204}


def test_views_take_max_per_day_across_snapshots(ctx_threads):
    assert threads.views_daily(ctx_threads) == {
        "2026-09-17": 40, "2026-09-18": 12, "2026-10-10": 9, "2026-10-11": 3, "2026-10-15": 4,
        "2026-10-16": 30, "2026-10-17": 26, "2026-10-18": 7, "2026-10-19": 15}


def test_series_skip_crooked_rows(ctx_threads):
    append_snapshot(ctx_threads, "threads", "9999-12-31T23:59:59-23:59", {"followers": 1})   # in UTC, year 10000
    append_snapshot(ctx_threads, "threads", "2026-10-19T12:00:00+00:00",
                    {"followers": "many", "views_daily": ["2026-10-19", 99]})
    append_snapshot(ctx_threads, "threads", "2026-10-19T12:10:00+00:00",
                    {"followers": None, "views_daily": {"yesterday": 5, "2026-10-19": None}})
    assert threads.followers_daily(ctx_threads)["2026-10-19"] == 204
    assert threads.views_daily(ctx_threads)["2026-10-19"] == 15 and "yesterday" not in threads.views_daily(ctx_threads)


# --- block: posts ---

def test_posts_merge_all_snapshots_by_id(ctx_threads):
    posts = threads.recent_posts(ctx_threads, n=10)
    assert [p["url"] for p in posts] == [POST + n for n in "654321"]
    assert [p["date"] for p in posts] == ["2026-10-19T09:10:00+00:00", "2026-10-18T17:20:00+00:00",
                                          "2026-10-18T02:00:00+00:00", "2026-10-12T03:00:00+00:00",
                                          "2026-09-08T05:10:00+00:00", "2026-07-01T09:00:00+00:00"]
    values = {p["url"][-1]: [m["value"] for m in p["metrics"]] for p in posts}
    assert values["6"] == [34, 3, 88.2]
    assert values["4"] == [64, 4, 62.5]        # views from the fresh snapshot, quotes from the previous one
    assert values["3"] == [140, 8, 57.1]       # no metrics in the fresh snapshot: the last known ones
    assert values["2"] == [None, None, None]   # older than 30 days since the first snapshot: never had metrics
    assert values["1"] == [300, 13, 43.3]      # only in the July snapshot: history outlived 90 days
    assert [m["label"] for m in posts[0]["metrics"]] == ["views", "interactions", "per 1,000 views"]
    assert posts[2]["text"] == "" and posts[0]["text"] == "Example post 6"


def test_recent_posts_default_is_five_newest(ctx_threads):
    posts = threads.recent_posts(ctx_threads)
    assert len(posts) == 5 and posts[-1]["url"] == POST + "2"


def test_interactions_unknown_when_any_reaction_unknown(ctx_threads):
    append_snapshot(ctx_threads, "threads-posts", "2026-10-19T12:30:00+00:00", {"username": None, "posts": [
        {"id": "7", "timestamp": "2026-10-19T12:20:00+00:00", "permalink": None, "text": "é" * 120,
         "media_type": "TEXT_POST", "views": 0, "likes": 1, "replies": None, "reposts": 0, "quotes": 0}]})
    [post] = threads.recent_posts(ctx_threads, n=1)
    assert [m["value"] for m in post["metrics"]] == [0, None, None]   # zero views: no division
    assert post["text"] == "é" * 80 and post["url"] is None


def test_crooked_posts_are_skipped_not_fatal(ctx_threads):
    append_snapshot(ctx_threads, "threads-posts", "2026-10-19T12:30:00+00:00", {"username": "example_user", "posts": [
        "not an object", {"timestamp": "2026-10-19T12:00:00+00:00"},                # no id
        {"id": "8", "timestamp": "9999-12-31T23:59:59-23:59", "text": "broken"},
        {"id": "9", "timestamp": "2026-10-19T12:20:00+00:00", "text": "valid", "views": "many"}]})
    posts = threads.recent_posts(ctx_threads, n=10)
    assert posts[0]["text"] == "valid" and posts[0]["metrics"][0]["value"] is None
    assert "broken" not in [p["text"] for p in posts] and len(posts) == 7


def test_post_times_are_all_own_posts(ctx_threads):
    times = threads.post_times(ctx_threads)
    assert len(times) == 6 and times[0] == datetime(2026, 10, 19, 9, 10, tzinfo=timezone.utc)


def test_without_post_snapshots_posts_are_unknown(ctx_threads):
    ctx = _ctx(ctx_threads, drop=["threads-posts.jsonl"])
    assert threads.recent_posts(ctx) == no_posts()
    assert threads.post_times(ctx) is None                 # "unknown", not "there were no posts"
    assert all(row["posts"] is None for row in threads.weekly(ctx))
    c = threads.card(ctx, threads.followers_daily(ctx))
    assert c["days_since_post"] is None and c["streak"] is None
    assert c["handle"] == "@example_user"                  # the name comes from the daily snapshot
    assert c["captured_at"] == "2026-10-18T17:45:10+00:00"


def test_snapshot_with_empty_post_list_means_no_posts(tmp_path):
    (tmp_path / "data").mkdir()
    ctx = make_ctx(tmp_path / "data")
    append_snapshot(ctx, "threads-posts", "2026-10-19T12:00:00+00:00", {"username": "example_user", "posts": []})
    assert threads.recent_posts(ctx) == [] and threads.post_times(ctx) == []
    assert {row["posts"] for row in threads.weekly(ctx)} == {0}


# --- block: weeks ---

def test_weekly_counts_own_posts_and_sums_views(ctx_threads):
    rows = threads.weekly(ctx_threads)
    # 13 weeks, as overview.content_weeks: they cover the page's longest window, 90 days
    assert [r["week"] for r in rows] == [f"2026-W{n}" for n in range(31, 44)]
    by_week = {r["week"]: (r["posts"], r["views"]) for r in rows}
    assert by_week["2026-W37"] == (1, None)
    # the older collector's series has holes: a week with unknown days has no views,
    # a sum of 17-18 Sep or 15-18 Oct would pose as a week
    assert by_week["2026-W38"] == (0, None)
    assert by_week["2026-W41"] == (0, None)
    assert by_week["2026-W42"] == (2, None)              # posts of 12 and 18 Oct; no views for 12-14 Oct
    assert by_week["2026-W43"] == (2, 15)                # running: only today; post at 17:20 UTC 18 Oct is 19 Oct
    assert by_week["2026-W31"] == (0, None)              # no posts: 0, views unknown: None
    assert set(rows[0]) == {"week", "posts", "views"}


def test_weekly_views_need_every_day_of_the_week(tmp_path):
    # the current collector, but the series lacks 14 Oct (a piece failed): week 12-18 Oct is None, its neighbours sums
    ctx = _fresh(tmp_path)
    days = views_182()
    del days["2026-10-14"]
    append_snapshot(ctx, "threads", "2026-10-18T17:45:10+00:00", {"followers": 204, "views_daily": days})
    by_week = {r["week"]: r["views"] for r in threads.weekly(ctx)}
    assert by_week["2026-W42"] is None and by_week["2026-W41"] == 7 * 50 and by_week["2026-W43"] == 1
    # the current week: days up to yesterday are required, today (still running) if it is already there
    later = make_ctx(ctx.data_dir, now=NOW + timedelta(days=2), sources={"threads": {}})   # Wed 21 Oct
    assert {r["week"]: r["views"] for r in threads.weekly(later)}["2026-W43"] is None   # 20 Oct not in the series


def test_weekly_views_cover_all_weeks_with_current_collector(tmp_path):
    # the current collector brings views by day over 182 days: all 13 weeks are known from the first snapshot
    ctx = _fresh(tmp_path)
    new_snapshot(ctx)
    rows = threads.weekly(ctx)
    assert len(rows) == 13 and all(r["views"] is not None for r in rows)
    assert rows[0] == {"week": "2026-W31", "posts": None, "views": 7 * 50}    # 27 Jul - 2 Aug, no post snapshots
    assert rows[-1]["views"] == 1                                             # 19 Oct, the partial today


def test_weekly_follows_now(ctx_threads):
    later = _ctx(ctx_threads, now=NOW + timedelta(weeks=3))
    rows = threads.weekly(later)
    assert rows[-1] == {"week": "2026-W46", "posts": 0, "views": None} and rows[0]["week"] == "2026-W34"


# --- block: card ---

def test_card_values(ctx_threads):
    c = threads.card(ctx_threads, threads.followers_daily(ctx_threads))
    assert (c["title"], c["handle"], c["audience"]) == ("Threads", "@example_user", 204)
    assert c["delta"] == {"7": 14, "30": 54, "90": None}     # followers build up from 19 Sep: no 90 days yet
    assert (c["today"], c["yesterday"]) == (4, None)
    period = {w: _period(c, w) for w in WINDOWS}
    # views: the sum of the "views" mode up to 18 Oct (the partial today is out), only over a full window:
    # the older collector's series lacks 12-14 Oct, and the 15-18 Oct sum does not pose as 7 days
    assert period["7"] == {"growth": 14, "views": None, "reactions": 15, "link clicks": 3}
    assert period["30"] == {"growth": 54, "views": None, "reactions": 87, "link clicks": None}
    assert period["7"]["views"] == c["views"]["total"]["7"]
    assert _hints(c, "7") == {"growth": None, "views": "no data for 12 Oct and 2 more days",
                              "reactions": None, "link clicks": None}
    assert _hints(c, "30")["views"] == "no data for 19 Sep and 23 more days"   # known: 10, 11 and 15-18 Oct
    assert c["pulse"] is None and "goal" not in c
    assert (c["days_since_post"], c["streak"]) == (0, 2)
    assert c["captured_at"] == "2026-10-19T12:00:05+00:00"   # the fresher of the two keys: posts


def test_card_window_90_from_old_snapshots_is_none_with_reasons(ctx_threads):
    # every fixture snapshot is from the older collector: no w90 and no views by day before 17 Sep
    c = threads.card(ctx_threads, threads.followers_daily(ctx_threads))
    assert _period(c, "90") == {"growth": None, "views": None, "reactions": None, "link clicks": None}
    hints = _hints(c, "90")
    assert hints["growth"] == ("follower history builds up from snapshots, the API does not return it — growth "
                               "appears in 60 days")                     # first point 19 Sep + 90 days
    assert hints["views"] == threads.SHORT_VIEWS                         # a 30-day sum does not pass for 90
    assert c["views"]["total"] == {w: None for w in WINDOWS}             # 7 and 30 have holes in the series
    assert c["notes"] == ["the last Threads snapshot was taken by an older collector and has no reactions and "
                          "clicks for 90 days; they come with the next daily run"]
    assert all(h is None for w in ("7", "30") for label, h in _hints(c, w).items() if label != "views")


def test_card_window_90_right_after_connecting(tmp_path):
    # one snapshot of the current collector: w90 and views over 182 days at once, followers a single point
    ctx = _fresh(tmp_path)
    new_snapshot(ctx)
    c = threads.card(ctx, threads.followers_daily(ctx))
    assert _period(c, "90") == {"growth": None, "views": 90 * 50, "reactions": 120 + 30 + 6 + 4,
                                "link clicks": 15}
    assert _period(c, "30")["views"] == 30 * 50 and _period(c, "7")["reactions"] == 15
    assert c["views"]["change"] == {"7": 0.0, "30": 0.0, "90": 1.0}      # 50 a day vs 25 in the previous 90 days
    assert all(_hints(c, w)["growth"].endswith(f"growth appears in {w} days") for w in WINDOWS)
    assert _hints(c, "90")["views"] is None and c["notes"] == []
    assert c["delta"] == {w: None for w in WINDOWS}


def test_card_window_90_growth_once_followers_history_is_long_enough(tmp_path):
    ctx = _fresh(tmp_path)
    new_snapshot(ctx, captured_at="2026-07-20T17:45:10+00:00", followers=120)   # 21 Jul, local
    new_snapshot(ctx, captured_at="2026-10-18T17:45:10+00:00", followers=204)   # 19 Oct: exactly 90 days later
    c = threads.card(ctx, threads.followers_daily(ctx))
    assert c["delta"]["90"] == 84 and _period(c, "90")["growth"] == 84 and _hints(c, "90")["growth"] is None


def test_card_window_90_failed_in_fresh_snapshot(tmp_path):
    # the current collector, but the w90 request failed: sums of null are None, no note about the older collector
    ctx = _fresh(tmp_path)
    new_snapshot(ctx, w90={key: None for key in TOTALS_90}, errors={"w90": "ReadTimeout"})
    c = threads.card(ctx, threads.followers_daily(ctx))
    period = _period(c, "90")
    assert (period["reactions"], period["link clicks"]) == (None, None) and period["views"] == 90 * 50
    assert c["notes"] == []


def test_card_views_with_a_gap_inside_the_window_are_none_with_the_days(tmp_path):
    # the current collector, but two days are missing (a piece failed): windows 7 and 30 are full, while for 90
    # an 88-day sum does not pose as 90: None and a hint naming the missing days; no change vs the previous 90 either
    ctx = _fresh(tmp_path)
    days = views_182()
    del days["2026-08-01"], days["2026-08-05"]
    append_snapshot(ctx, "threads", "2026-10-18T17:45:10+00:00", {
        "followers": 204, "w7": TOTALS_7, "w30": TOTALS_30, "w90": TOTALS_90, "views_daily": days})
    c = threads.card(ctx, threads.followers_daily(ctx))
    assert c["views"]["total"] == {"7": 7 * 50, "30": 30 * 50, "90": None}
    assert c["views"]["change"]["90"] is None
    assert _period(c, "90")["views"] is None and _period(c, "90")["reactions"] == 160
    assert _hints(c, "90")["views"] == "no data for 1 Aug and 1 more day"
    assert _hints(c, "7")["views"] is None and _hints(c, "30")["views"] is None


@pytest.mark.parametrize("local_days, hints", [
    # no snapshot on the first day of window 7 (12 Oct): no growth over 7, the reason is the gap, not history
    (("2026-09-19", "2026-10-11", "2026-10-19"),
     {"7": "no snapshot on 12 Oct", "30": None, "90": GROWTH_SOON + "in 60 days"}),
    # a stale series, last snapshot 15 Oct: one reason for every window, and not a word about short history
    (("2026-09-19", "2026-10-12", "2026-10-15"), {w: "last snapshot: 15 Oct" for w in WINDOWS}),
    # no snapshot today yet, windows count up to yesterday (18 Oct): window 7 from 12 Oct lacks one day,
    # today's snapshot fills it; without this "—" would stay unexplained
    (("2026-10-12", "2026-10-18"),
     {"7": GROWTH_SOON + "after today's snapshot", "30": GROWTH_SOON + "in 23 days",
      "90": GROWTH_SOON + "in 83 days"}),
])
def test_card_growth_hint_names_why_the_window_has_no_growth(tmp_path, local_days, hints):
    ctx = _fresh(tmp_path)
    for n, day in enumerate(local_days):       # a daily snapshot at 00:45 local, 17:45 UTC the day before
        captured = f"{date.fromisoformat(day) - timedelta(days=1)}T17:45:10+00:00"
        new_snapshot(ctx, captured_at=captured, followers=100 + n)
    c = threads.card(ctx, threads.followers_daily(ctx))
    assert {w: _hints(c, w)["growth"] for w in WINDOWS} == hints
    assert all((_period(c, w)["growth"] is None) == (hints[w] is not None) for w in WINDOWS)


def test_card_window_90_views_from_90_day_series(tmp_path):
    # the 182-day series did not arrive, the collector gave the w90 window's views: a sum, no change,
    # the series has no previous 90 days, rather than "−100%"
    ctx = _fresh(tmp_path)
    days = {d: v for d, v in views_182().items() if d >= "2026-07-21"}
    append_snapshot(ctx, "threads", "2026-10-18T17:45:10+00:00", {
        "followers": 204, "w7": TOTALS_7, "w30": TOTALS_30, "w90": TOTALS_90, "views_daily": days})
    c = threads.card(ctx, threads.followers_daily(ctx))
    assert c["views"]["total"]["90"] == 90 * 50 and c["views"]["change"]["90"] is None
    assert _hints(c, "90")["views"] is None


def test_card_old_then_new_snapshot_drops_the_note(ctx_threads):
    new_snapshot(ctx_threads, captured_at="2026-10-19T12:10:00+00:00")
    ctx = _ctx(ctx_threads)
    c = threads.card(ctx, threads.followers_daily(ctx))
    assert c["notes"] == [] and _period(c, "90")["reactions"] == 160 and _period(c, "90")["views"] == 90 * 50


def test_card_window_dicts_have_exactly_page_windows(ctx_threads, tmp_path):
    # the data.json contract: a "by window" dict has exactly the WINDOWS keys, in old and new snapshots
    (tmp_path / "fresh" / "data").mkdir(parents=True)
    ctx = make_ctx(tmp_path / "fresh" / "data", sources={"threads": {}})
    new_snapshot(ctx)
    for c in (threads.card(ctx_threads, threads.followers_daily(ctx_threads)),
              threads.card(ctx, threads.followers_daily(ctx))):
        assert list(c["delta"]) == list(c["period"]) == list(WINDOWS)
        assert list(c["views"]["total"]) == list(c["views"]["change"]) == list(WINDOWS)
        assert len(c["spark"]) == len(c["views"]["spark"]) == SPARK_DAYS
        json.dumps(c)


def test_card_views_mode_is_all_posts_views(ctx_threads):
    v = threads.card(ctx_threads, threads.followers_daily(ctx_threads))["views"]
    assert v["label"] == "views" and v["end"] == "2026-10-18"          # 19 Oct is today, a partial day
    assert v["days"] == [["2026-10-17", 26], ["2026-10-18", 7]]
    assert v["change"] == {w: None for w in WINDOWS}                    # the fixture has holes in previous windows


def test_streak_counts_from_yesterday_until_today_has_post(ctx_threads):
    later = _ctx(ctx_threads, now=NOW + timedelta(days=1))
    c = threads.card(later, threads.followers_daily(later))
    assert (c["days_since_post"], c["streak"]) == (1, 2)
    gone = _ctx(ctx_threads, now=NOW + timedelta(days=3))
    assert threads.card(gone, {})["streak"] == 0


def test_handle_from_snapshot_then_setting_then_empty(ctx_threads):
    ctx = _ctx(ctx_threads, sources={"threads": {"handle": "@example_handle"}})
    assert threads.card(ctx, {})["handle"] == "@example_user"          # the snapshot's name beats the setting
    append_snapshot(ctx, "threads", "2026-10-19T12:20:00+00:00", {"username": " "})       # no name in either
    append_snapshot(ctx, "threads-posts", "2026-10-19T12:20:00+00:00", {"username": None, "posts": []})
    ctx = _ctx(ctx_threads, sources={"threads": {"handle": "@example_handle"}})
    assert threads.card(ctx, {})["handle"] == "@example_handle"
    ctx = _ctx(ctx_threads, sources={"threads": {"handle": "example_handle "}})
    assert threads.card(ctx, {})["handle"] == "@example_handle"
    ctx = _ctx(ctx_threads, sources={"threads": {}})
    assert threads.card(ctx, {})["handle"] == ""


def test_block_survives_empty_data_dir(tmp_path):
    (tmp_path / "data").mkdir()
    ctx = make_ctx(tmp_path / "data", sources={"threads": {}})
    assert threads.followers_daily(ctx) == {} and threads.views_daily(ctx) == {}
    assert threads.recent_posts(ctx) == no_posts() and threads.post_times(ctx) is None
    assert all(r["posts"] is None and r["views"] is None for r in threads.weekly(ctx))
    c = threads.card(ctx, {})
    assert c["audience"] is None and c["views"] is None and c["handle"] == ""
    assert c["days_since_post"] is None and c["streak"] is None and c["captured_at"] is None
    assert all(m["value"] is None for w in WINDOWS for m in c["period"][w])   # null ≠ 0
    assert list(c["period"]) == list(WINDOWS) and c["notes"] == []
    assert list((tmp_path / "data").iterdir()) == []                         # read only


def test_render_builds_threads_only_page(ctx_threads):
    ctx = _ctx(ctx_threads, sources={"threads": {"posts_per_week_target": 3}})
    data = render.build(ctx)
    assert data["order"] == ["threads"] and data["cards"]["threads"]["audience"] == 204
    assert list(data["cards"]["threads"]["period"]) == list(WINDOWS)
    weekly = data["charts"]["threads_weekly"]
    assert weekly[-1]["posts"] == 2 and len(data["posts"]["threads"]) == 5
    weeks = data["overview"]["content_weeks"]
    assert [row["week"] for row in weekly] == weeks["weeks"]                # the same 13 weeks as posting activity
    assert weeks["series"]["threads"][-2:] == [2, 2] and weeks["threads_target"] == 3
    json.dumps(data)                                                        # data.json serializes


# --- the threads_insights.py collector ---

OLD = "THAAfake-old-token-0001"
NEW = "THAAfake-new-token-0002"
WINDOW_METRICS = "views,likes,replies,reposts,quotes,clicks"
NO_TOTALS = {"likes": None, "replies": None, "reposts": None, "quotes": None, "clicks": None}
DAY = 86400


@pytest.fixture
def m():
    return load_collector("threads_insights")


class ReadTimeout(Exception):
    pass


class HTTPError(Exception):
    """As in requests: str(e) is the URL with the token, the answer is in e.response."""

    def __init__(self, status, message, token):
        super().__init__(f"{status} Client Error for url: https://graph.threads.net/x?access_token={token}")
        self.response = types.SimpleNamespace(status_code=status, json=lambda: {"error": {"message": message}})


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now


# views by Pacific day; in UTC and west of UTC+4.5 the snapshot key is the same date, east of it the next one
VIEWS_7_30_90 = {"2026-10-17": 4, "2026-10-18": 6}               # in a window's answer
VIEWS_HISTORY = {"2026-10-16": 3, "2026-10-17": 4, "2026-10-18": 6}  # in the answer of each 182-day series piece


def _next(days: dict[str, int], n: int = 1) -> dict[str, int]:
    """The same values with dates n days later."""
    return {(date.fromisoformat(d) + timedelta(days=n)).isoformat(): v for d, v in days.items()}


def _views_answer(days: dict[str, int]) -> dict:
    """views in the API shape: the value of Pacific day d has end_time at its end, 07:00 UTC
    of the next date (PT summer time)."""
    return {"values": [{"value": v, "end_time": f"{d}T07:00:00+0000"} for d, v in _next(days).items()]}


class Api:
    """requests.get without network. Parts: refresh, followers, w7, w30, w90, views (the 182-day series),
    username; parts in fail fail with a timeout (or the exception from the dict), missing: metrics absent
    from a 200 answer. A window's likes are 7, 30 or 90: they show whose answer went into the snapshot."""

    def __init__(self, monkeypatch, fail=(), missing=(), refresh=None, clock=None, tick=0.0):
        self.fail, self.missing, self.clock, self.tick, self.calls = fail, set(missing), clock, tick, []
        self.refresh = refresh if refresh is not None else {"access_token": NEW, "token_type": "bearer",
                                                            "expires_in": 5183944}
        monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(get=self.get))

    @staticmethod
    def part(url, params):
        if url.endswith("/refresh_access_token"):
            return "refresh"
        if url.endswith("/me"):
            return "username"
        if "since" not in params:
            return "followers"
        return "views" if params["metric"] == "views" else f"w{(params['until'] - params['since']) // DAY}"

    def get(self, url, params=None, headers=None, timeout=None):
        part = self.part(url, params)
        self.calls.append({"part": part, "url": url, "params": dict(params), "headers": headers, "timeout": timeout})
        if self.clock is not None:
            self.clock.now += self.tick
        if part in self.fail:
            fail = self.fail[part] if isinstance(self.fail, dict) else ReadTimeout()
            raise fail
        if part == "refresh":
            return Resp(self.refresh)
        if part == "username":
            return Resp({"id": "1", "username": "example_user"} if "username" not in self.missing else {"id": "1"})
        metrics = {
            "views": _views_answer(VIEWS_HISTORY if part == "views" else VIEWS_7_30_90),
            "likes": {"total_value": {"value": int(part[1:]) if part.startswith("w") else 0}},
            "replies": {"total_value": {"value": 1}},
            "reposts": {"total_value": {"value": 0}},
            "quotes": {"total_value": {"value": 0}},
            "clicks": {"link_total_values": [{"value": 2, "link_url": "https://example.com/a"}]},
            "followers_count": {"total_value": {"value": 203}},
        }
        return Resp({"data": [{"name": name, **metrics[name]} for name in params["metric"].split(",")
                              if name not in self.missing]})

    def parts(self):
        return [c["part"] for c in self.calls]


class Resp:
    status_code = 200

    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self.payload


def _creds(tmp_path, days_left=55, **fields) -> str:
    """The key file: a 60-day token obtained 60 − days_left days ago; fields on top."""
    path = tmp_path / "secrets" / "threads.json"
    path.parent.mkdir(exist_ok=True)
    creds = {"access_token": OLD, "user_id": "1", "obtained_at": int(time.time()) - (60 - days_left) * DAY,
             "expires_in": 60 * DAY, **fields}
    path.write_text(json.dumps({k: v for k, v in creds.items() if v is not None}), encoding="utf-8")
    return str(path)


def _run(m, capsys, path, *extra) -> tuple[int, dict | None, str]:
    code = m.main(["--creds", path, *extra])
    out, err = capsys.readouterr()
    for token in (OLD, NEW):
        assert token[:m.SECRET_MIN + 4] not in out + err
    return code, (json.loads(out) if out else None), err


def test_parse_insights_sums_clicks_and_days_in_own_tz(m):
    resp = {"data": [
        {"name": "views", "values": [{"value": 5, "end_time": "2026-10-18T07:00:00+0000"}, "junk",
                                     {"value": 6, "end_time": "broken"}]},
        {"name": "likes", "total_value": {"value": 3}},
        {"name": "clicks", "link_total_values": [{"value": 2, "link_url": "a"}, {"value": 4, "link_url": "b"}]},
        {"name": "followers_count", "total_value": {"value": 203}}]}
    p = m.parse_insights(resp)
    assert p["clicks"] == 6 and p["likes"] == 3 and p["followers"] == 203 and p["replies"] is None
    assert p["views_daily"] == {"2026-10-17": 5}                               # PT day 17 Oct is 17 Oct in UTC
    plus7 = timezone(timedelta(hours=7))
    assert m.parse_insights(resp, plus7)["views_daily"] == {"2026-10-18": 5}   # in UTC+7 most of it is 18 Oct


@pytest.mark.parametrize("hours, expected", [
    (-8, "2026-10-17"),    # PT day 17 Oct in UTC−8: 23:00 16 Oct - 23:00 17 Oct
    (-5, "2026-10-17"),    # 02:00 17 Oct - 02:00 18 Oct
    (0, "2026-10-17"),     # 07:00 17 Oct - 07:00 18 Oct: 17 hours of 24 are 17 Oct, not the end_time date
    (3, "2026-10-17"),     # 10:00 17 Oct - 10:00 18 Oct
    (4, "2026-10-17"),
    (5, "2026-10-18"),     # 12:00 17 Oct - 12:00 18 Oct: the threshold is halfway between +4 and +5
    (7, "2026-10-18"),     # 14:00 17 Oct - 14:00 18 Oct: most of it is 18 Oct
    (14, "2026-10-18"),
])
def test_meta_day_is_own_date_holding_most_of_pacific_day(m, hours, expected):
    # a Meta value with end_time 18 Oct 07:00 UTC covers Pacific day 17 Oct (PT summer time)
    tz = timezone(timedelta(hours=hours))
    assert m.meta_day("2026-10-18T07:00:00+0000", tz) == expected
    assert m.meta_day("2026-12-18T08:00:00+0000", tz) == str(date.fromisoformat(expected) + timedelta(days=61))   # winter: 08:00


@pytest.mark.parametrize("hours", [-12, -8, 0, 4, 4.5, 5, 7, 14])
def test_meta_day_never_merges_or_skips_days_across_dst_switch(m, hours):
    # PT switches in 2026: 8 Mar (a 23-hour day) and 1 Nov (25 hours): the end of the day moves by an hour
    tz = timezone(timedelta(hours=hours))
    for ends in (["2026-03-07T08:00:00+0000", "2026-03-08T08:00:00+0000", "2026-03-09T07:00:00+0000",
                  "2026-03-10T07:00:00+0000"],
                 ["2026-10-31T07:00:00+0000", "2026-11-01T07:00:00+0000", "2026-11-02T08:00:00+0000",
                  "2026-11-03T08:00:00+0000"]):
        days = [date.fromisoformat(m.meta_day(end, tz)) for end in ends]
        assert [(b - a).days for a, b in zip(days, days[1:])] == [1, 1, 1], ends


def test_meta_day_without_offset_is_utc(m):
    assert m.meta_day("2026-10-18T07:00:00", timezone.utc) == "2026-10-17"
    with pytest.raises(ValueError):
        m.meta_day("broken", timezone.utc)


def test_scrub_error_never_contains_url_or_token(m):
    s = m.scrub_error(HTTPError(400, "Invalid parameter", OLD))
    assert OLD not in s and "access_token" not in s and s == "HTTPError HTTP 400: Invalid parameter"


def test_windows_are_unix_seconds_back_from_now(m):
    until = int(NOW.timestamp())
    assert m.windows(NOW) == {"w7": (until - 7 * DAY, until), "w30": (until - 30 * DAY, until),
                              "w90": (until - 90 * DAY, until)}


def test_collector_windows_match_page_windows(m):
    # the collector imports no package and has its own windows: if they diverge, a page window has no data
    assert tuple(str(days) for days in m.WINDOW_DAYS) == WINDOWS
    assert set(m.windows(NOW)) == {f"w{w}" for w in WINDOWS}


def test_history_covers_change_of_longest_window(m):
    # change of window 90 vs the previous 90 days: 180 complete days up to yesterday, plus a partial first day
    since, until = m.history_range(NOW)
    assert until == int(NOW.timestamp()) and until - since == m.HISTORY_DAYS * DAY
    assert m.HISTORY_DAYS >= 2 * int(WINDOWS[-1]) + 2


def test_history_goes_in_stitched_spans_of_at_most_90_days(m):
    # Graph API Insights allows since..until of at most 90 days; Threads names no limit: no request exceeds
    # it, and the pieces cover the whole series without holes or overlaps
    spans = m.history_spans(NOW)
    since, until = m.history_range(NOW)
    assert spans[0][1] == until and spans[-1][0] == since
    assert all(b == a for (a, _), (_, b) in zip(spans, spans[1:]))            # since of a newer is until of an older
    assert all(0 < u - s <= m.MAX_SPAN_DAYS * DAY for s, u in spans)
    assert m.MAX_SPAN_DAYS == 90 and len(spans) == 3
    assert max(days for days in m.WINDOW_DAYS) <= m.MAX_SPAN_DAYS               # a window in one request
    early = datetime(2024, 6, 1, tzinfo=timezone.utc)                         # series clamped to EARLIEST_SINCE
    assert m.history_spans(early) == [(m.EARLIEST_SINCE, int(early.timestamp()))]


def test_history_and_windows_respect_earliest_since(m):
    # the API rejects since before 13 Apr 2024: the daily series is clamped (each of its days is honest),
    # the window is not: a sum over a shortened range would pose as the window's sum
    early = datetime(2024, 6, 1, tzinfo=timezone.utc)
    since, until = m.history_range(early)
    assert since == m.EARLIEST_SINCE == 1712991600 and until == int(early.timestamp())
    assert m.windows(early)["w90"][0] == int(early.timestamp()) - 90 * DAY < m.EARLIEST_SINCE


@pytest.mark.parametrize("creds, expected", [
    ({"obtained_at": 1790000000, "expires_in": 5184000}, "2026-11-20T14:13:20+00:00"),     # epoch int
    ({"obtained_at": 1790000000.5, "expires_in": 5184000}, "2026-11-20T14:13:20+00:00"),   # epoch float
    ({"obtained_at": "2026-10-03T04:00:00+00:00", "expires_in": 5184000}, "2026-12-02T04:00:00+00:00"),
    ({"obtained_at": "2026-10-03T04:00:00+0000", "expires_in": 5184000}, "2026-12-02T04:00:00+00:00"),
    ({"obtained_at": "2026-10-03T04:00:00Z", "expires_in": 5184000}, "2026-12-02T04:00:00+00:00"),
    ({"obtained_at": "2026-10-03T04:00:00", "expires_in": 5184000}, "2026-12-02T04:00:00+00:00"),  # no offset = UTC
    ({"obtained_at": 1790000000}, None),
    ({"expires_in": 5184000}, None),
    ({"obtained_at": "yesterday", "expires_in": 5184000}, None),
    ({"obtained_at": True, "expires_in": 5184000}, None),
    ({"obtained_at": 1790000000, "expires_in": "soon"}, None),
])
def test_token_expires_at_accepts_epoch_or_iso(m, creds, expected):
    got = m.token_expires_at(creds)
    assert got == expected
    if got:
        parse_ts(got)                     # the health row reads the expiry through parse_ts


@pytest.mark.parametrize("days_left, expected", [(31, False), (29, True), (-1, True)])
def test_needs_refresh_inside_30_days_or_unknown(m, days_left, expected):
    creds = {"obtained_at": int(NOW.timestamp()) - (60 - days_left) * DAY, "expires_in": 60 * DAY}
    assert m.needs_refresh(creds, NOW) is expected
    assert m.needs_refresh({"access_token": OLD}, NOW) is True


def test_collector_snapshot_when_token_is_fresh(m, tmp_path, monkeypatch, capsys):
    path = _creds(tmp_path, days_left=55)
    before = Path(path).read_bytes()
    api = Api(monkeypatch)
    code, snap, _ = _run(m, capsys, path, "--utc-offset", "7")
    assert code == 0 and snap["v"] == 1 and snap["source"] == "threads" and snap["errors"] == {}
    assert snap["data"] == {
        "followers": 203,
        "w7": {"likes": 7, "replies": 1, "reposts": 0, "quotes": 0, "clicks": 2},
        "w30": {"likes": 30, "replies": 1, "reposts": 0, "quotes": 0, "clicks": 2},
        "w90": {"likes": 90, "replies": 1, "reposts": 0, "quotes": 0, "clicks": 2},
        "views_daily": _next(VIEWS_HISTORY),                                   # UTC+7: the PT day's date + 1
        "token_expires_at": m.token_expires_at(json.loads(before)),
        "username": "example_user"}
    parse_ts(snap["captured_at"])
    # too early to renew: no renewal; followers first: they cannot be requested retroactively
    assert api.parts() == ["followers", "w7", "w30", "w90", "views", "views", "views", "username"]
    assert Path(path).read_bytes() == before                                   # the key file is untouched
    assert api.calls[0]["params"] == {"metric": "followers_count"}             # without since/until
    windows = [c for c in api.calls if c["part"] in ("w7", "w30", "w90")]
    assert all(c["params"]["metric"] == WINDOW_METRICS for c in windows)       # without followers_count
    history = [c["params"] for c in api.calls if c["part"] == "views"]
    assert all(h["metric"] == "views" and h["until"] - h["since"] <= 90 * DAY for h in history)
    assert (history[0]["until"] - history[-1]["since"]) // DAY == 182          # 182 days in pieces ≤ 90
    assert abs(history[0]["until"] - time.time()) < 60                         # windows and series end "now"
    assert all(c["params"]["until"] == history[0]["until"] for c in windows)
    assert api.calls[-1]["url"] == "https://graph.threads.net/v1.0/me" and api.calls[-1]["params"] == {"fields": "id,username"}
    for c in api.calls:
        assert c["headers"] == {"Authorization": f"Bearer {OLD}"}
        assert OLD not in json.dumps(c["params"])
        if c["part"] != "username":
            assert c["url"] == "https://graph.threads.net/v1.0/1/threads_insights"


@pytest.mark.parametrize("offset, shift", [("-8", 0), (None, 0), ("3", 0), ("7", 1)])
def test_utc_offset_moves_view_days(m, tmp_path, monkeypatch, capsys, offset, shift):
    # the day key is the local date that holds most of the Pacific day: in Europe and the Americas
    # the same date, east of UTC+4.5 the next one; without the flag, UTC
    path = _creds(tmp_path)
    Api(monkeypatch)
    _, snap, _ = _run(m, capsys, path, *(["--utc-offset", offset] if offset else []))
    assert snap["data"]["views_daily"] == _next(VIEWS_HISTORY, shift)


def test_refresh_rewrites_creds_atomically_and_keeps_other_fields(m, tmp_path, monkeypatch, capsys):
    path = _creds(tmp_path, days_left=20, note="my account")
    replaced = []
    real_replace = os.replace
    monkeypatch.setattr(m.os, "replace", lambda src, dst: replaced.append((src, dst)) or real_replace(src, dst))
    api = Api(monkeypatch)
    started = int(time.time())
    code, snap, _ = _run(m, capsys, path)
    assert code == 0 and snap["errors"] == {}
    refresh = api.calls[0]
    assert api.parts() == ["refresh", "followers", "w7", "w30", "w90", "views", "views", "views", "username"]
    assert refresh["url"] == "https://graph.threads.net/refresh_access_token"
    assert refresh["params"] == {"grant_type": "th_refresh_token", "access_token": OLD}
    assert not refresh["headers"]                                              # the token only as a parameter
    assert all(c["headers"] == {"Authorization": f"Bearer {NEW}"} for c in api.calls[1:])
    saved = json.loads(Path(path).read_text(encoding="utf-8"))
    assert saved["access_token"] == NEW and saved["expires_in"] == 5183944
    assert saved["user_id"] == "1" and saved["note"] == "my account"
    assert isinstance(saved["obtained_at"], int) and started <= saved["obtained_at"] <= int(time.time())
    assert snap["data"]["token_expires_at"] == m.token_expires_at(saved)
    [(src, dst)] = replaced                                                    # tmp next to it and os.replace
    assert os.path.dirname(src) == os.path.dirname(os.path.abspath(path)) and dst == path
    assert os.listdir(os.path.dirname(path)) == ["threads.json"]               # no tmp left


def test_refresh_when_expiry_unknown(m, tmp_path, monkeypatch, capsys):
    path = _creds(tmp_path, obtained_at=None, expires_in=None)
    api = Api(monkeypatch)
    code, snap, _ = _run(m, capsys, path)
    assert code == 0 and api.parts()[0] == "refresh" and snap["errors"] == {}
    assert json.loads(Path(path).read_text(encoding="utf-8"))["access_token"] == NEW


def test_refresh_failure_keeps_old_token_and_hides_it(m, tmp_path, monkeypatch, capsys):
    path = _creds(tmp_path, days_left=10)
    before = Path(path).read_bytes()
    api = Api(monkeypatch, fail={"refresh": HTTPError(400, f"Cannot parse access token: {OLD}", OLD)})
    code, snap, err = _run(m, capsys, path)
    assert code == 0 and snap["errors"] == {"token": "HTTPError HTTP 400: Cannot parse access token: ***"}
    assert all(c["headers"] == {"Authorization": f"Bearer {OLD}"} for c in api.calls[1:])
    assert Path(path).read_bytes() == before                                   # the key file is intact
    assert snap["data"]["followers"] == 203 and snap["data"]["token_expires_at"] == m.token_expires_at(json.loads(before))


def test_refresh_answer_without_fields_is_an_error(m, tmp_path, monkeypatch, capsys):
    path = _creds(tmp_path, days_left=10)
    before = Path(path).read_bytes()
    Api(monkeypatch, refresh={"access_token": NEW, "token_type": "bearer"})     # without expires_in
    code, snap, _ = _run(m, capsys, path)
    assert code == 0 and snap["errors"] == {"token": "no access_token or expires_in in the response"}
    assert Path(path).read_bytes() == before


def test_refresh_write_failure_leaves_old_file_and_no_tmp(m, tmp_path, monkeypatch, capsys):
    path = _creds(tmp_path, days_left=10)
    before = Path(path).read_bytes()

    def broken_replace(src, dst):
        raise PermissionError("file busy")

    monkeypatch.setattr(m.os, "replace", broken_replace)
    api = Api(monkeypatch)
    code, snap, _ = _run(m, capsys, path)
    assert code == 0 and snap["errors"] == {
        "token": "renewed token not saved to the key file (needs write access to the keys folder): PermissionError"}
    assert Path(path).read_bytes() == before and os.listdir(os.path.dirname(path)) == ["threads.json"]
    assert api.calls[-1]["headers"] == {"Authorization": f"Bearer {NEW}"}      # the run uses the new token
    # the expiry is the one of the token left in the file (10 days), not the new one: the next run uses the old
    assert snap["data"]["token_expires_at"] == m.token_expires_at(json.loads(before))


def test_refresh_mkstemp_failure_in_read_only_folder_reports_old_expiry(m, tmp_path, monkeypatch, capsys):
    # the key file is writable, the folder is not: no tmp can be created next to it
    path = _creds(tmp_path, days_left=10)
    before = Path(path).read_bytes()

    def no_folder_write(*args, **kwargs):
        raise PermissionError("read-only folder")

    monkeypatch.setattr(m.tempfile, "mkstemp", no_folder_write)
    Api(monkeypatch)
    code, snap, _ = _run(m, capsys, path)
    assert code == 0 and snap["errors"]["token"].endswith("(needs write access to the keys folder): PermissionError")
    assert snap["data"]["token_expires_at"] == m.token_expires_at(json.loads(before))
    assert Path(path).read_bytes() == before


def test_renew_token_returns_run_and_file_creds(m, tmp_path):
    path = _creds(tmp_path, days_left=10)
    creds = json.loads(Path(path).read_text(encoding="utf-8"))
    answer = {"access_token": NEW, "expires_in": 5183944}
    now = datetime.now(timezone.utc)                                          # _creds counts from the machine clock
    run, saved, error = m.renew_token(path, creds, lambda url, params, token: answer, now)
    assert error is None and run == saved and run["access_token"] == NEW
    assert json.loads(Path(path).read_text(encoding="utf-8")) == saved
    early = {**creds, "obtained_at": int(now.timestamp())}                    # too early to renew
    assert m.renew_token(path, early, lambda *a: pytest.fail("no request"), now) == (early, early, None)


def test_token_pasted_with_newline_is_trimmed(m, tmp_path, monkeypatch, capsys):
    path = _creds(tmp_path, access_token=f" {OLD}\n")
    api = Api(monkeypatch)
    code, _, _ = _run(m, capsys, path)
    assert code == 0 and {c["headers"]["Authorization"] for c in api.calls} == {f"Bearer {OLD}"}


def test_collector_ships_other_parts_when_one_fails(m, tmp_path, monkeypatch, capsys):
    path = _creds(tmp_path)
    Api(monkeypatch, fail={"w7": ReadTimeout(), "username": ReadTimeout()})
    code, snap, _ = _run(m, capsys, path)
    assert code == 0 and snap["errors"] == {"w7": "ReadTimeout", "username": "ReadTimeout"}
    assert snap["data"]["w7"] == NO_TOTALS and snap["data"]["w30"]["likes"] == 30 and snap["data"]["w90"]["likes"] == 90
    assert snap["data"]["username"] is None and snap["data"]["views_daily"] == VIEWS_HISTORY


def test_window_90_failure_is_its_own_error(m, tmp_path, monkeypatch, capsys):
    # only window 90 failed: sums of null (the page shows "—"), not a 30-day number
    path = _creds(tmp_path)
    Api(monkeypatch, fail={"w90": HTTPError(400, "Invalid parameter", OLD)})
    code, snap, _ = _run(m, capsys, path)
    assert code == 0 and snap["errors"] == {"w90": "HTTPError HTTP 400: Invalid parameter"}
    assert snap["data"]["w90"] == NO_TOTALS and snap["data"]["w30"]["likes"] == 30
    assert snap["data"]["views_daily"] == VIEWS_HISTORY


@pytest.mark.parametrize("failed, source", [
    (("views",), "w90"),                       # the 182-day series did not arrive: views of the windows
    (("views", "w90"), "w30"),
    (("views", "w90", "w30"), "w7"),
])
def test_views_fall_back_to_windows(m, tmp_path, monkeypatch, capsys, failed, source):
    path = _creds(tmp_path)
    Api(monkeypatch, fail={part: ReadTimeout() for part in failed})
    _, snap, _ = _run(m, capsys, path)
    assert snap["errors"] == {part: "ReadTimeout" for part in failed}
    assert snap["data"]["views_daily"] == VIEWS_7_30_90 and snap["data"][source]["likes"] == int(source[1:])


class ChunkedApi(Api):
    """Views of windows and series pieces depend on the range: a point for each Pacific day whose end
    (07:00 UTC) falls into (since, until], the value is the day of the month. cut: return at most the first
    cut days of the range, as an API limit would cut it; history_ends: the series (not the windows) ends at
    this timestamp; fail_older: series pieces ending more than this many days ago fail."""

    def __init__(self, monkeypatch, cut=None, fail_older=None, history_ends=None, **kw):
        super().__init__(monkeypatch, **kw)
        self.cut, self.fail_older, self.history_ends = cut, fail_older, history_ends

    def get(self, url, params=None, headers=None, timeout=None):
        history = bool(params) and params.get("metric") == "views"
        if history and self.fail_older is not None and params["until"] < time.time() - self.fail_older * DAY:
            self.calls.append({"part": "views", "url": url, "params": dict(params), "headers": headers})
            raise ReadTimeout()
        resp = super().get(url, params, headers, timeout)
        ranged = bool(params) and "since" in params                         # a window or a series piece
        for row in (resp.payload.get("data") or []) if ranged else []:
            if row.get("name") == "views":
                row["values"] = self.points(params, history)
        return resp

    def points(self, params, history):
        t = params["since"] // DAY * DAY + 7 * 3600
        t += DAY if t <= params["since"] else 0
        until = params["until"] if self.cut is None else min(params["until"], params["since"] + self.cut * DAY)
        if history and self.history_ends is not None:
            until = min(until, self.history_ends)
        out = []
        while t <= until:
            end = datetime.fromtimestamp(t, timezone.utc)
            out.append({"value": end.day, "end_time": end.strftime("%Y-%m-%dT%H:%M:%S+0000")})
            t += DAY
        return out


def _days_back(n: int) -> list[str]:
    """Dates of the Pacific days that ended within the last n days (the same dates in UTC)."""
    now = time.time()
    first = (now - n * DAY) // DAY * DAY + 7 * 3600
    first += DAY if first <= now - n * DAY else 0
    return [datetime.fromtimestamp(t - DAY, timezone.utc).date().isoformat()
            for t in range(int(first), int(now) + 1, DAY)]


def test_history_series_covers_182_days_even_if_api_cuts_at_90(m, tmp_path, monkeypatch, capsys):
    # if the API silently returns at most 90 days per request, pieces ≤ 90 days still give the whole series
    path = _creds(tmp_path)
    ChunkedApi(monkeypatch, cut=90)
    code, snap, _ = _run(m, capsys, path)
    days = snap["data"]["views_daily"]
    assert code == 0 and snap["errors"] == {}
    assert list(days) == _days_back(182)                                     # in a row, no holes, up to today


def test_failed_history_chunk_keeps_the_others(m, tmp_path, monkeypatch, capsys):
    # the oldest piece failed: the fresh 90 days of the series stay, errors get a views entry
    path = _creds(tmp_path)
    ChunkedApi(monkeypatch, fail_older=1)
    code, snap, _ = _run(m, capsys, path)
    assert code == 0 and snap["errors"] == {"views": "ReadTimeout"}
    assert list(snap["data"]["views_daily"]) == _days_back(90)


def test_history_cut_short_does_not_hide_fresh_days_of_windows(m, tmp_path, monkeypatch, capsys):
    # the series is cut 100 days before today, the windows are not: the snapshot has old series and fresh window days
    path = _creds(tmp_path)
    ChunkedApi(monkeypatch, history_ends=int(time.time()) - 100 * DAY)
    code, snap, _ = _run(m, capsys, path)
    gap = set(_days_back(100)) - set(_days_back(90))                         # neither in the series nor in the windows
    assert code == 0 and snap["errors"] == {}
    assert list(snap["data"]["views_daily"]) == [d for d in _days_back(182) if d not in gap]


def test_snapshot_merges_days_of_all_parts_by_max(m):
    parsed = {"views": {"views_daily": {"2026-07-01": 5, "2026-10-17": 3}},
              "w7": {"views_daily": {"2026-10-17": 4, "2026-10-18": 6}},
              "w30": {"views_daily": {"2026-10-18": 2}}}
    data = m.snapshot_data(parsed, 1, {}, None)
    assert data["views_daily"] == {"2026-07-01": 5, "2026-10-17": 4, "2026-10-18": 6}
    assert data["w90"] == NO_TOTALS and data["token_expires_at"] is None


def test_200_without_views_is_recorded(m, tmp_path, monkeypatch, capsys):
    path = _creds(tmp_path)
    Api(monkeypatch, missing={"views"})
    code, snap, _ = _run(m, capsys, path)
    assert code == 0 and snap["errors"] == {"views": "no views in the response"}
    assert snap["data"]["views_daily"] == {} and snap["data"]["w90"]["likes"] == 90


def test_collector_ships_followers_when_all_windows_fail(m, tmp_path, monkeypatch, capsys):
    path = _creds(tmp_path)
    ranged = ("w7", "w30", "w90", "views")
    Api(monkeypatch, fail={part: ReadTimeout() for part in ranged})
    code, snap, _ = _run(m, capsys, path)
    assert code == 0 and snap["errors"] == {part: "ReadTimeout" for part in ranged}
    assert snap["data"]["followers"] == 203 and snap["data"]["views_daily"] == {}
    assert all(snap["data"][f"w{w}"] == NO_TOTALS for w in WINDOWS)


@pytest.mark.parametrize("missing", [(), ("followers_count",)])
def test_collector_exits_1_when_windows_and_followers_fail(m, tmp_path, monkeypatch, capsys, missing):
    path = _creds(tmp_path)
    fail = {part: ReadTimeout() for part in ("w7", "w30", "w90", "views")}
    if not missing:
        fail["followers"] = ReadTimeout()
    Api(monkeypatch, fail=fail, missing=missing)
    code, snap, err = _run(m, capsys, path)
    assert code == 1 and snap is None
    assert all(f"{part}: ReadTimeout" in err for part in ("w7", "w30", "w90", "views"))
    assert ("followers: no followers_count in the response" if missing else "followers: ReadTimeout") in err


def test_200_without_followers_or_username_is_recorded(m, tmp_path, monkeypatch, capsys):
    path = _creds(tmp_path)
    Api(monkeypatch, missing={"followers_count", "username"})
    code, snap, _ = _run(m, capsys, path)
    assert code == 0 and snap["errors"] == {"followers": "no followers_count in the response",
                                            "username": "no username in the response"}
    assert snap["data"]["followers"] is None and snap["data"]["w7"]["likes"] == 7


@pytest.mark.parametrize("content, message", [
    (None, "FileNotFoundError"),
    ("{not json", "JSONDecodeError"),
    (json.dumps({"user_id": "1"}), "no access_token"),
    (json.dumps({"access_token": OLD}), "no user_id"),
])
def test_collector_exits_1_on_bad_creds_without_quoting_them(m, tmp_path, monkeypatch, capsys, content, message):
    path = tmp_path / "threads.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    api = Api(monkeypatch)
    code, snap, err = _run(m, capsys, str(path))
    assert code == 1 and snap is None and api.calls == []
    assert err.strip().endswith(message) and OLD not in err
    # the line goes to status.json and to the page: only the file name, no folders with the OS user name
    assert err.strip() == f"key file threads.json: {message}" and str(tmp_path) not in err


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])   # Notepad "UTF-8 with BOM", PowerShell 5.1
def test_creds_saved_with_bom_or_utf16_are_read(m, tmp_path, monkeypatch, capsys, encoding):
    path = Path(_creds(tmp_path))
    path.write_text(path.read_text(encoding="utf-8"), encoding=encoding)
    Api(monkeypatch)
    code, snap, err = _run(m, capsys, str(path))
    assert code == 0 and snap["errors"] == {} and err == ""


@pytest.mark.parametrize("argv", [[], ["--creds"], ["--creds", "x.json", "--utc-offset", "morning"],
                                  ["--creds", "x.json", "--utc-offset", "15"]])
def test_bad_arguments_exit_2_with_usage(m, capsys, argv):
    assert m.main(argv) == 2
    assert "usage: threads_insights.py" in capsys.readouterr().err


def test_runs_as_script_and_explains_usage():
    proc = subprocess.run([sys.executable, str(COLLECTORS / "threads_insights.py")], capture_output=True,
                          env={**os.environ, "PYTHONIOENCODING": "utf-8"}, stdin=subprocess.DEVNULL, timeout=60)
    assert proc.returncode == 2 and proc.stdout == b""
    assert "--creds" in proc.stderr.decode("utf-8", errors="replace")


LONG_TOKEN = "THQV" + "q" * 196          # ≥ 200 characters, matches no secret_scan pattern


@pytest.mark.parametrize("pad", [0, 150, 170, 176])   # after the cut to 200, 180, 30, 10 or 4 token characters stay
def test_long_token_quoted_in_error_is_cut_by_prefix(m, tmp_path, monkeypatch, capsys, pad):
    path = _creds(tmp_path, access_token=LONG_TOKEN)
    Api(monkeypatch, fail={"w7": HTTPError(400, "a" * pad + LONG_TOKEN, LONG_TOKEN)})
    code = m.main(["--creds", path])
    out, err = capsys.readouterr()
    assert code == 0 and json.loads(out)["errors"] == {"w7": "HTTPError HTTP 400: " + "a" * pad + "***"}
    assert "qqqq" not in out + err and LONG_TOKEN[:4] not in out + err


def test_request_timeout_shrinks_and_tail_gets_no_time(m, tmp_path, monkeypatch, capsys):
    # requests start at 0 and 45 s: the second gets 15 s of 60; by the third (90 s) the budget is spent.
    # Followers go first: windows can be requested tomorrow, today's follower count cannot
    path = _creds(tmp_path)
    clock = Clock()
    monkeypatch.setattr(m, "time", clock)
    api = Api(monkeypatch, clock=clock, tick=45)
    code, snap, _ = _run(m, capsys, path)
    assert code == 0 and api.parts() == ["followers", "w7"] and [c["timeout"] for c in api.calls] == [20, 15]
    assert snap["errors"] == {part: m.NO_TIME for part in ("w30", "w90", "views", "username")}
    assert m.NO_TIME == "out of time (budget 60 s)"
    assert snap["data"]["followers"] == 203 and snap["data"]["w7"]["likes"] == 7
    assert snap["data"]["w90"] == NO_TOTALS and snap["data"]["views_daily"] == VIEWS_7_30_90
    budget = m.Budget(60)                                    # the same fake clock
    clock.now += 59.5
    assert budget.timeout(m.TIMEOUT) == 1                    # never less than a second


def test_budget_exhausted_by_refresh_exits_1(m, tmp_path, monkeypatch, capsys):
    path = _creds(tmp_path, days_left=5)
    clock = Clock()
    monkeypatch.setattr(m, "time", clock)
    api = Api(monkeypatch, fail={"refresh": ReadTimeout()}, clock=clock, tick=61)
    code, snap, err = _run(m, capsys, path)
    assert code == 1 and snap is None and api.parts() == ["refresh"]
    assert "token: ReadTimeout" in err and "followers: out of time (budget 60 s)" in err


def test_budget_fits_runner_timeouts():
    # a request started in the budget's last second runs up to ≈ 2 × TIMEOUT (connect and read
    # separately); plus 20 s for startup, no longer than the job timeout after which the runner kills it
    for key, name in (("threads", "threads_insights"), ("threads-posts", "threads_posts")):
        col = load_collector(name)
        assert jobs.BY_KEY[key].script == f"{name}.py"
        assert col.BUDGET + 2 * col.TIMEOUT + 20 <= jobs.BY_KEY[key].timeout, key


def test_collectors_accept_exactly_job_args(tmp_path):
    config = make_config(tmp_path)
    insights = load_collector("threads_insights").parse_args(jobs.args(jobs.BY_KEY["threads"], config))
    assert insights.creds == str(config.secret("threads.json")) and insights.utc_offset == 7
    posts = load_collector("threads_posts").parse_args(jobs.args(jobs.BY_KEY["threads-posts"], config))
    assert posts.creds == str(config.secret("threads.json"))


@pytest.mark.parametrize("name", ["threads_insights", "threads_posts"])
def test_collector_carries_reference_snippet_verbatim(name):
    snippet = (ROOT / "collectors" / "common_snippet.md").read_text(encoding="utf-8")
    [code] = re.findall(r"```python\n(.*?)```", snippet, flags=re.S)
    source = (ROOT / "collectors" / f"{name}.py").read_text(encoding="utf-8")
    assert "def scrub_error" in code and "def emit" in code and code in source
    [redact] = re.findall(r"```python redact\n(.*?)```", snippet, flags=re.S)
    assert "def redact" in redact and "SECRET_HEAD = " in redact and redact in source
    assert source.count("def redact") == 1 and source.count("SECRET_HEAD = ") == 1
