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
    assert "reach (organic + paid)" in c["notes"]
    assert c["pulse"]["hint"] == "organic + paid"

def test_stories_dedup_across_snapshots(ctx_ig):
    assert sum(instagram.stories_by_week(ctx_ig).values()) == 3


# --- block ---

def _m(label, value, hint=None):
    return {"label": label, "value": value, "hint": hint}


def _empty_ctx(tmp_path, sources=None):
    (tmp_path / "data").mkdir()
    return make_ctx(tmp_path / "data", sources=sources)


def _fixture_daily() -> dict:
    """data of the last instagram-daily snapshot of the fixture (every part in place)."""
    lines = (FIXTURES / "instagram" / "instagram-daily.jsonl").read_text(encoding="utf-8").splitlines()
    return json.loads(lines[-1])["data"]


NO_PARTS = {"reach_daily": None, "totals": {w: None for w in blocks.WINDOWS}, "follows": None, "media": None,
            "latest_insights": None, "stories": None, "token": None}
# the first snapshot with stories is 18 Oct 09:00 UTC and sees one day back: stories are known from 17 Oct 16:00
# local time, and no window is covered yet: each shows "—", not 3 stories of two days under the window's label
STORIES_UNKNOWN = {w: _m("stories", None,
                         f"counted since 17 Oct, the window is longer; the {w}-day window fills up on {ready}")
                   for w, ready in (("7", "24 Oct"), ("30", "16 Nov"), ("90", "15 Jan"))}
REACH_90 = _m("reach", None,
              "Meta reports it for windows of up to 30 days, and unique accounts cannot be added up across pieces")


def test_card_values(ctx_ig):
    c = instagram.card(ctx_ig, instagram.followers_daily(ctx_ig))
    assert (c["title"], c["handle"], c["audience"]) == ("Instagram", "@example_user", 1234)
    assert c["delta"] == {"7": None, "30": None, "90": None}
    # our follower series starts 19 Oct: the 7-day growth arrives on 26 Oct
    assert c["period"]["7"] == [_m("growth", None, "history starts 19 Oct, the 7-day window fills up on 26 Oct"),
                                _m("views", 5400), _m("interactions", 210), STORIES_UNKNOWN["7"]]
    # no 30 days of own history: growth from Instagram's follows − unfollows
    assert c["period"]["30"] == [_m("growth", 40 - 12, "according to Instagram"), _m("views", 21000),
                                 _m("interactions", 900), STORIES_UNKNOWN["30"]]
    # 90: views and interactions are the collector's sum of pieces; Instagram gives no follows for 90,
    # our series starts 19 Oct; no reach for 90 at all: a row with the reason, not a 30-day figure
    assert c["period"]["90"] == [
        _m("growth", None, "Instagram reports follows for the last 30 days only; "
                           "history starts 19 Oct, the 90-day window fills up on 17 Jan"),
        _m("views", 58000), _m("interactions", 2450), STORIES_UNKNOWN["90"], REACH_90]
    assert c["pulse"] == _m("reach, 7 days", 3100, "organic + paid")
    assert c["notes"] == ["reach (organic + paid)"]                  # token until 20 Dec: far away
    assert c["days_since_post"] == 1 and c["captured_at"] == "2026-10-19T11:30:04+00:00"


def test_card_windows_are_page_windows(ctx_ig):
    c = instagram.card(ctx_ig, instagram.followers_daily(ctx_ig))
    for part in (c["delta"], c["period"], c["views"]["total"], c["views"]["change"]):
        assert tuple(part) == blocks.WINDOWS
    assert len(c["spark"]) == len(c["views"]["spark"]) == blocks.SPARK_DAYS


def test_collector_windows_mirror_page_windows():
    # the collector does not import the package: its own copy of the windows must equal blocks.WINDOWS
    assert tuple(str(w) for w in ig.WINDOWS) == blocks.WINDOWS


def test_block_media_limit_mirrors_collector():
    # the block does not import the collector: it keeps its own copy of the cut-list threshold
    assert instagram.MEDIA_LIMIT == ig.MEDIA_LIMIT


def _media(n: int, newest: datetime = datetime(2026, 10, 18, 17, 30, tzinfo=timezone.utc)) -> list[dict]:
    """n posts once a day, the newest at newest (00:30 Mon 19 Oct local time by default), newest first."""
    return [{"id": str(i), "timestamp": (newest - timedelta(days=i)).strftime("%Y-%m-%dT%H:%M:%S+0000"),
             "like_count": 1, "comments_count": 0} for i in range(n)]


def test_posts_since_marks_list_cut_by_collector(tmp_path):
    ctx = _empty_ctx(tmp_path)
    assert instagram.posts_since(ctx) is None                                    # media in no snapshot
    append_snapshot(ctx, "instagram-daily", (NOW - timedelta(hours=2)).isoformat(), {"media": _media(49)})
    assert instagram.posts_since(dataclasses.replace(ctx)) is None               # under 50: the list is complete
    # exactly 50: the collector cut the list; the oldest is 30 Aug 17:30 UTC, already Mon 31 Aug local time (W36)
    append_snapshot(ctx, "instagram-daily", (NOW - timedelta(hours=1)).isoformat(), {"media": _media(50)})
    assert instagram.posts_since(dataclasses.replace(ctx)) == "2026-W36"
    # a fresh snapshot without media: the boundary comes from the same snapshot as the posts (fallback ≤ 48 h)
    append_snapshot(ctx, "instagram-daily", NOW.isoformat(), NO_PARTS, errors={"media": "ReadTimeout"})
    ctx = dataclasses.replace(ctx)
    assert instagram.posts_since(ctx) == "2026-W36" and len(instagram.post_times(ctx)) == 50
    # the newest is 00:30 Sun 18 Oct local time: the oldest is Sun 30 Aug, still W35
    sunday = datetime(2026, 10, 17, 17, 30, tzinfo=timezone.utc)
    append_snapshot(ctx, "instagram-daily", NOW.isoformat(), {"media": _media(50, sunday)})
    assert instagram.posts_since(dataclasses.replace(ctx)) == "2026-W35"
    # the oldest has an unparsable date: the list is still cut, the boundary is the oldest parsable one (Mon 31 Aug)
    rows = _media(50, sunday)
    rows[-1]["timestamp"] = "garbled"
    append_snapshot(ctx, "instagram-daily", NOW.isoformat(), {"media": rows})
    assert instagram.posts_since(dataclasses.replace(ctx)) == "2026-W36"


def test_own_delta_wins_over_follows(ctx_ig):
    daily = {"2026-09-19": 1200, **instagram.followers_daily(ctx_ig)}
    c = instagram.card(ctx_ig, daily)
    assert c["period"]["30"][0] == _m("growth", 34) and c["delta"]["30"] == 34


def test_growth_90_comes_from_own_series_once_it_covers_the_window(ctx_ig):
    # the follower series starts 1 Aug: the 90-day window fills up on 30 Oct, until then a hint with that date
    young = {"2026-08-01": 1100, **instagram.followers_daily(ctx_ig)}
    assert instagram.card(ctx_ig, young)["period"]["90"][0] == _m(
        "growth", None, "Instagram reports follows for the last 30 days only; "
                        "history starts 1 Aug, the 90-day window fills up on 30 Oct")
    # there is a point 90 days before today: own growth, no hint; 30-day follows do not go into the 90 window
    covered = {"2026-07-21": 1100, **instagram.followers_daily(ctx_ig)}
    c = instagram.card(ctx_ig, covered)
    assert c["delta"]["90"] == 134 and c["period"]["90"][0] == _m("growth", 134)


NO_FOLLOWS_90 = "Instagram reports follows for the last 30 days only"


@pytest.mark.parametrize("daily, hints", [
    # the series starts 1 Sep, but there is no snapshot on 12 Oct (the machine did not collect): the 7-day
    # growth is unknown for a reason other than short history
    ({"2026-09-01": 1000, "2026-10-11": 1100, "2026-10-13": 1110, "2026-10-19": 1234},
     {"7": "no snapshot on 12 Oct",
      "90": f"{NO_FOLLOWS_90}; history starts 1 Sep, the 90-day window fills up on 30 Nov"}),
    # a stale series: no point today or yesterday; for 30, Instagram's follows
    ({"2026-07-01": 900, "2026-10-15": 1200},
     {"7": "last snapshot: 15 Oct", "90": f"{NO_FOLLOWS_90}; last snapshot: 15 Oct"}),
    # no snapshot today yet, so the windows end yesterday: the series' first point becomes the start of the
    # 90-day window today, and the 7-day window has no snapshot on its first day, 11 Oct
    ({"2026-07-21": 1000, "2026-10-18": 1200},
     {"7": "no snapshot on 11 Oct",
      "90": f"{NO_FOLLOWS_90}; history starts 21 Jul, the 90-day window fills up on 19 Oct"}),
    ({f"2026-10-{d}": 1200 + int(d) for d in ("12", "13", "14", "15", "16", "17", "18")},
     {"7": "history starts 12 Oct, the 7-day window fills up on 19 Oct",
      "90": f"{NO_FOLLOWS_90}; history starts 12 Oct, the 90-day window fills up on 10 Jan"}),
    ({}, {"7": None, "90": NO_FOLLOWS_90}),                     # no series at all: the reason is unknown
])
def test_unknown_growth_says_why(ctx_ig, daily, hints):
    """Growth covers exactly the window (series.delta): without it, a hint with the reason. A series shorter
    than the window: when the window fills up (counted from the windows' last day: yesterday without today's
    snapshot); otherwise a gap on the window's first day or a stale series (blocks.delta_gap)."""
    c = instagram.card(ctx_ig, daily)
    assert {w: c["period"][w][0] for w in ("7", "90")} == {w: _m("growth", None, hint) for w, hint in hints.items()}
    assert c["period"]["30"][0] == _m("growth", 28, "according to Instagram")


def test_old_snapshot_without_window_90_gives_none(tmp_path):
    """A snapshot taken before the 90-day window existed (the fixture's first line) has no totals["90"]: 7 and
    30 stay as they were, 90 is None, not an exception and not a 30-day figure."""
    ctx = _empty_ctx(tmp_path)
    first = (FIXTURES / "instagram" / "instagram-daily.jsonl").read_text(encoding="utf-8").splitlines()[0]
    (ctx.data_dir / "instagram-daily.jsonl").write_text(first + "\n", encoding="utf-8")
    c = instagram.card(ctx, {})
    assert "90" not in json.loads(first)["data"]["totals"] and "error" not in c
    values = {w: {m["label"]: m["value"] for m in c["period"][w]} for w in blocks.WINDOWS}
    assert (values["7"]["views"], values["30"]["views"], values["90"]["views"]) == (5000, 20500, None)
    assert values["90"]["interactions"] is None and values["90"]["reach"] is None
    assert c["views"]["total"] == {"7": 2900, "30": 11800, "90": None}


def test_handle_comes_from_latest_snapshot_with_username(ctx_ig):
    assert instagram.card(ctx_ig, {})["handle"] == "@example_user"
    # the account was renamed: the handle follows the fresh snapshot; a snapshot without a name does not erase it
    append_snapshot(ctx_ig, "instagram", "2026-10-19T12:00:00+00:00", {"followers": 1235, "username": "@renamed_user"})
    append_snapshot(ctx_ig, "instagram", "2026-10-19T12:10:00+00:00", {"followers": 1235, "username": None},
                    errors={"profile": "missing field username"})
    assert instagram.card(dataclasses.replace(ctx_ig), {})["handle"] == "@renamed_user"


@pytest.mark.parametrize("setting, handle", [("example_user", "@example_user"), ("@example_user", "@example_user"),
                                             ("  ", ""), (None, ""), (42, "")])
def test_handle_falls_back_to_setting_then_empty(tmp_path, setting, handle):
    ctx = _empty_ctx(tmp_path, sources={"instagram": {} if setting is None else {"handle": setting}})
    append_snapshot(ctx, "instagram", NOW.isoformat(), {"followers": 10, "media_count": 1})   # an old snapshot without a name
    assert instagram.card(ctx, instagram.followers_daily(ctx))["handle"] == handle


def test_reach_series_union_latest_wins_and_covers_90_calendar_days(ctx_ig):
    assert instagram.reach_series(ctx_ig) == [["2026-10-14", 100], ["2026-10-15", 120],
                                              ["2026-10-16", 95], ["2026-10-17", 130]]   # 16 Oct: the last snapshot
    # a snapshot with reach from 1 Jun to 8 Oct (as history builds up, or --backfill-days): the series gets
    # exactly 90 calendar days up to today, from 22 Jul; older days lie beyond the page's longest window
    days = {(date(2026, 6, 1) + timedelta(days=i)).isoformat(): i for i in range(130)}
    append_snapshot(ctx_ig, "instagram-daily", "2026-10-19T12:00:00+00:00",
                    {"reach_daily": {**days, "yesterday": 5, "2026-10-18": None, "2026-10-19": True}})
    s = instagram.reach_series(dataclasses.replace(ctx_ig))                 # a copy: Ctx caches snapshots
    assert s[0] == ["2026-07-22", 51] and s[-1] == ["2026-10-17", 130]
    assert len(s) == 79 + 4                                                 # 22 Jul–8 Oct and 14–17 Oct: gaps are not filled in
    assert [d for d, _ in s] == sorted(d for d, _ in s)


def test_first_daily_snapshot_fills_reach_for_the_longest_window(tmp_path):
    """Instagram just connected: by default the very first daily snapshot carries 90 days of daily reach,
    so the 90-day line is full at once, not after three months of collecting."""
    graph = FakeGraph()
    data, errors = ig.collect_daily(lambda path, params: graph.get(f"{BASE}/{path}", params).json(),
                                    IG, TOKEN, ig.parse_args(["daily", "--creds", "x"]).backfill_days, NOW, UTC7)
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "instagram-daily", NOW.isoformat(), data, errors)
    s = instagram.reach_series(ctx)
    assert errors == {} and len(s) == blocks.SPARK_DAYS
    assert (s[0][0], s[-1][0]) == ("2026-07-22", "2026-10-19")
    v = instagram.card(ctx, {})["views"]
    # the card's line ends yesterday (today is partial): its first day, 21 Jul, lies beyond the fetched range
    assert sum(value is not None for _, value in v["spark"]) == blocks.SPARK_DAYS - 1
    assert v["total"]["90"] is None                                       # Meta gives no unique reach for 90


def test_recent_posts_first_post_takes_latest_insights(ctx_ig):
    posts = instagram.recent_posts(ctx_ig)
    assert [p["date"] for p in posts] == ["2026-10-18T10:00:00+00:00", "2026-10-15T08:00:00+00:00",
                                          "2026-10-02T08:00:00+00:00"]      # +0000 -> +00:00 (Safari)
    first, second = posts[0], posts[1]
    assert first["text"] == "Example post 3"
    assert first["url"] == "https://www.instagram.com/reel/EXAMPLE303/"
    assert first["metrics"] == [_m("reach", 900), _m("views", 1500), _m("likes", 60),
                                _m("comments", 4), _m("reposts", 7), _m("saves", 11)]
    assert second["text"] == "" and second["metrics"] == [_m("likes", 35), _m("comments", 2)]
    assert len(instagram.recent_posts(ctx_ig, n=2)) == 2


def test_first_post_keeps_counts_when_insights_are_for_another_post(ctx_ig):
    # a fresh snapshot without insights: the fallback takes the previous snapshot's insights, about another post
    append_snapshot(ctx_ig, "instagram-daily", "2026-10-19T12:00:00+00:00", {**_fixture_daily(), "media": [
        {"id": "18000000000000304", "timestamp": "2026-10-19T09:00:00+0000", "media_product_type": "REELS",
         "like_count": 7, "comments_count": 1, "caption": "Example post 4", "permalink": None}],
        "latest_insights": None}, errors={"latest_insights": "ReadTimeout"})
    [post] = instagram.recent_posts(dataclasses.replace(ctx_ig))
    assert post["metrics"] == [_m("likes", 7), _m("comments", 1)] and post["url"] is None


def test_recent_posts_survive_failing_insights(ctx_ig, monkeypatch, capsys):
    def boom(*_):
        raise KeyError("broken")
    monkeypatch.setattr(instagram, "_dict_part", boom)
    posts = instagram.recent_posts(ctx_ig)
    assert len(posts) == 3 and posts[0]["metrics"] == [_m("likes", 60), _m("comments", 4)]
    assert "KeyError" in capsys.readouterr().err


def test_recent_posts_skip_unparsable_dates_and_missing_metrics(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "instagram-daily", NOW.isoformat(), {
        "media": [{"id": "1", "timestamp": "9999-12-31T23:59:59-23:59", "caption": "garbled date"},
                  {"id": "3", "caption": "no date"}, "not a post",
                  {"id": "2", "timestamp": "2026-10-18T10:00:00+0000", "media_product_type": "FEED",
                   "like_count": 5, "comments_count": None, "caption": "é" * 100, "permalink": None}],
        "latest_insights": {"id": "2", "reach": 50, "likes": 5, "comments": None, "shares": 0, "saved": None}})
    [post] = instagram.recent_posts(ctx)
    assert post["text"] == "é" * 80 and post["url"] is None
    assert post["metrics"] == [_m("reach", 50), _m("likes", 5), _m("reposts", 0)]   # whatever is missing is skipped


def test_stories_by_local_week_dedup_and_bad_rows(ctx_ig):
    # 18 Oct 17:30 UTC is Sunday in UTC, but in the tests' local day (UTC+7) it is already 00:30 Monday
    assert instagram.stories_by_week(ctx_ig) == {"2026-W42": 2, "2026-W43": 1}
    append_snapshot(ctx_ig, "instagram-daily", "2026-10-19T12:00:00+00:00", {"stories": [
        {"id": "x", "timestamp": "garbled"}, {"timestamp": "2026-10-19T01:00:00+0000"}, "a string",
        {"id": "17900000000000103", "timestamp": "2026-10-26T01:00:00+0000"},     # a duplicate: the first snapshot's time wins
        {"id": "17900000000000104", "timestamp": "2026-10-19T01:00:00+0000", "reach": None}]})
    assert instagram.stories_by_week(dataclasses.replace(ctx_ig)) == {"2026-W42": 2, "2026-W43": 2}


def test_stories_since_is_week_of_first_snapshot_with_stories(tmp_path):
    ctx = _empty_ctx(tmp_path)
    assert instagram.stories_since(ctx) is None                                  # no snapshots
    append_snapshot(ctx, "instagram-daily", "2026-10-05T17:45:00+00:00", {"totals": {}})   # no stories: does not count
    append_snapshot(ctx, "instagram-daily", "garbled", {"stories": []})                     # unparsable time
    assert instagram.stories_since(dataclasses.replace(ctx)) is None
    append_snapshot(ctx, "instagram-daily", "2026-10-11T17:45:00+00:00", {"stories": []})   # 00:45 Mon 12 Oct local time
    assert instagram.stories_since(dataclasses.replace(ctx)) == "2026-W42"


def test_stories_window_is_rolling(tmp_path):
    ctx = _empty_ctx(tmp_path)
    # stories are known for more than 90 days: every window is covered
    append_snapshot(ctx, "instagram-daily", (NOW - timedelta(days=91)).isoformat(), {"stories": []})
    stamps = [NOW - timedelta(days=7),                       # the boundary is outside the 7-day window
              NOW - timedelta(days=7, seconds=-1), NOW,
              NOW + timedelta(seconds=1),                    # the future is outside
              NOW - timedelta(days=29),
              NOW - timedelta(days=60),                      # only in the 90-day window
              NOW - timedelta(days=90)]                      # the 90-day boundary is outside
    append_snapshot(ctx, "instagram-daily", NOW.isoformat(), {"stories": [
        {"id": str(i), "timestamp": ts.isoformat()} for i, ts in enumerate(stamps)]})
    c = instagram.card(ctx, {})
    stories = {w: [m for m in c["period"][w] if m["label"] == "stories"][0]["value"] for w in blocks.WINDOWS}
    assert stories == {"7": 2, "30": 4, "90": 5}


def test_stories_unknown_until_own_snapshots_cover_the_window(tmp_path):
    # stories live one day: the first snapshot is 00:45 2 Aug local time and sees them from 1 Aug; windows 7
    # and 30 are covered, 90 not yet: it shows "—" and when the window fills up, not 1 story of 79 days as "90 days"
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "instagram-daily", "2026-08-01T17:45:00+00:00", {"stories": []})
    append_snapshot(ctx, "instagram-daily", NOW.isoformat(), {"stories": [
        {"id": "1", "timestamp": (NOW - timedelta(hours=3)).isoformat()}]})
    c = instagram.card(ctx, {})
    stories = {w: [m for m in c["period"][w] if m["label"] == "stories"][0] for w in blocks.WINDOWS}
    assert stories == {"7": _m("stories", 1), "30": _m("stories", 1),
                       "90": _m("stories", None,
                                "counted since 1 Aug, the window is longer; the 90-day window fills up on 30 Oct")}


@pytest.mark.parametrize("later, value", [(timedelta(0), 1), (timedelta(seconds=1), None)])
def test_stories_window_is_known_from_the_moment_it_is_covered(tmp_path, later, value):
    """The first snapshot sees stories one day back: the 7-day window is covered when its start, now − 7 days,
    is not before that boundary; with the first snapshot a second later the boundary is after the start: still "—"."""
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "instagram-daily", (NOW - timedelta(days=6) + later).isoformat(), {"stories": [
        {"id": "1", "timestamp": (NOW - timedelta(days=6, hours=1)).isoformat()}]})
    row = [m for m in instagram.card(ctx, {})["period"]["7"] if m["label"] == "stories"][0]
    assert row["value"] == value and (row["hint"] is None) == (value is not None)


@pytest.mark.parametrize("expires, note", [
    ("2026-11-05T00:00:00+00:00", "token: 17 days left"),
    ("2026-11-08T12:00:00+00:00", "token: 20 days left"),
    ("2026-11-09T00:00:00+00:00", None),                          # 21 days: no alarm yet
    ("2026-10-19T00:00:00+00:00", "token: 0 days left"),
    ("2026-10-10T00:00:00+00:00", "token expired"),
    (None, None),                                                  # Meta's 0 = "never" -> null
])
def test_token_note_when_closer_than_21_days(ctx_ig, expires, note):
    append_snapshot(ctx_ig, "instagram-daily", "2026-10-19T12:00:00+00:00",
                    {**NO_PARTS, "token": {"data_access_expires_at": expires, "expires_at": None}})
    c = instagram.card(dataclasses.replace(ctx_ig), {})
    assert c["notes"] == ["reach (organic + paid)"] + ([note] if note else [])
    assert c["pulse"]["value"] == 3100              # the other parts come from the 18 Oct snapshot (under 48 h)


FAR = "2026-12-20T00:00:00+00:00"                   # data access: two more months
SOON = "2026-11-05T00:00:00+00:00"                  # in 17 days


@pytest.mark.parametrize("token, note", [
    # a user token lives about 60 days, data access longer: the expiry follows the token itself
    ({"expires_at": SOON, "data_access_expires_at": FAR}, "token: 17 days left"),
    ({"expires_at": "2026-10-18T00:00:00+00:00", "data_access_expires_at": FAR}, "token expired"),
    ({"expires_at": FAR, "data_access_expires_at": SOON}, "token: 17 days left"),
    ({"expires_at": SOON, "data_access_expires_at": None}, "token: 17 days left"),
    # a page token never expires: Meta gives 0, the collector writes null; the expiry follows data access
    ({"expires_at": None, "data_access_expires_at": SOON}, "token: 17 days left"),
    ({"expires_at": 0, "data_access_expires_at": SOON}, "token: 17 days left"),
    ({"expires_at": 0, "data_access_expires_at": None}, None),
])
def test_token_note_counts_the_earliest_of_two_expiries(ctx_ig, token, note):
    append_snapshot(ctx_ig, "instagram-daily", "2026-10-19T12:00:00+00:00", {**NO_PARTS, "token": token})
    c = instagram.card(dataclasses.replace(ctx_ig), {})
    assert c["notes"] == ["reach (organic + paid)"] + ([note] if note else [])


def test_no_token_note_while_data_comes_after_the_expiry(ctx_ig):
    """Meta may go on returning data after data_access_expires_at: no "token expired" over fresh numbers."""
    append_snapshot(ctx_ig, "instagram-daily", "2026-10-19T12:00:00+00:00",
                    {**NO_PARTS, "reach_daily": {"2026-10-18": 90},
                     "token": {"data_access_expires_at": "2026-10-10T00:00:00+00:00", "expires_at": None}})
    assert instagram.card(dataclasses.replace(ctx_ig), {})["notes"] == ["reach (organic + paid)"]


def test_card_survives_failing_secondary_parts(ctx_ig, monkeypatch, capsys):
    def boom(*_):
        raise KeyError("broken")
    for name in ("_window_totals", "_follows_growth", "_story_stamps", "_pulse", "_token_note", "_posts", "_handle"):
        monkeypatch.setattr(instagram, name, boom)
    c = instagram.card(ctx_ig, instagram.followers_daily(ctx_ig))
    assert "error" not in c and c["audience"] == 1234 and c["handle"] == ""
    assert c["pulse"] == _m("reach, 7 days", None, "organic + paid")
    assert c["notes"] == ["reach (organic + paid)"] and c["days_since_post"] is None
    assert all(m["value"] is None for w in blocks.WINDOWS for m in c["period"][w])
    assert c["captured_at"] == "2026-10-19T11:30:04+00:00"
    assert "KeyError" in capsys.readouterr().err                    # the traceback goes to stderr, not to the page


def test_daily_parts_fall_back_to_snapshot_up_to_48h(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "instagram-daily", (NOW - timedelta(hours=30)).isoformat(), _fixture_daily())
    append_snapshot(ctx, "instagram-daily", (NOW - timedelta(hours=1)).isoformat(), NO_PARTS,
                    errors={"media": "ReadTimeout", "stories": "out of time (budget 240 s)"})
    c = instagram.card(ctx, {})
    period = {m["label"]: m["value"] for m in c["period"]["30"]}
    assert c["pulse"]["value"] == 3100 and period["growth"] == 28 and period["views"] == 21000
    assert c["days_since_post"] == 1 and len(instagram.recent_posts(ctx)) == 3
    assert instagram.recent_posts(ctx)[0]["metrics"][0] == _m("reach", 900)


def test_daily_fallback_ignores_snapshots_older_than_48h(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "instagram-daily", (NOW - timedelta(hours=49)).isoformat(),
                    {**_fixture_daily(), "token": {"data_access_expires_at": "2026-10-25T00:00:00+00:00",
                                                   "expires_at": None}})
    append_snapshot(ctx, "instagram-daily", (NOW - timedelta(hours=1)).isoformat(), NO_PARTS)
    c = instagram.card(ctx, {})
    assert c["pulse"]["value"] is None and c["days_since_post"] is None
    assert instagram.recent_posts(ctx) == {"error": "no snapshot with posts"}     # unknown, not "no posts"
    assert c["notes"] == ["reach (organic + paid)"]
    assert all(m["value"] is None for w in blocks.WINDOWS for m in c["period"][w] if m["label"] != "stories")
    # history is not a "part": daily reach and stories add up from all snapshots, however old
    assert instagram.reach_series(ctx)[-1] == ["2026-10-17", 130] and sum(instagram.stories_by_week(ctx).values()) == 2


def test_latest_daily_snapshot_is_used_whatever_its_age(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "instagram-daily", (NOW - timedelta(days=5)).isoformat(), _fixture_daily())
    assert instagram.card(ctx, {})["pulse"]["value"] == 3100 and len(instagram.recent_posts(ctx)) == 3


def test_block_survives_no_snapshots(tmp_path):
    ctx = _empty_ctx(tmp_path)
    assert instagram.followers_daily(ctx) == {} and instagram.reach_series(ctx) == []
    assert instagram.recent_posts(ctx) == {"error": "no snapshot with posts"} and instagram.stories_by_week(ctx) == {}
    assert instagram.post_times(ctx) is None and instagram.stories_since(ctx) is None
    c = instagram.card(ctx, {})
    assert c["audience"] is None and c["handle"] == "" and c["pulse"] == _m("reach, 7 days", None, "organic + paid")
    assert c["notes"] == ["reach (organic + paid)"]
    assert all(m["value"] is None for w in blocks.WINDOWS for m in c["period"][w])
    assert c["days_since_post"] is None and c["captured_at"] is None


def test_followers_daily_closes_local_day_and_skips_bad_rows(ctx_ig):
    append_snapshot(ctx_ig, "instagram", "garbled", {"followers": 1})
    append_snapshot(ctx_ig, "instagram", "2026-10-19T17:30:00+00:00", {"followers": None})
    append_snapshot(ctx_ig, "instagram", "2026-10-19T17:31:00+00:00", {"followers": 1240})   # 00:31 20 Oct local time
    assert instagram.followers_daily(dataclasses.replace(ctx_ig)) == {"2026-10-19": 1234, "2026-10-20": 1240}


def test_blocks_share_one_set_of_helpers():
    shared = ("latest_part", "captured_at", "is_day", "days_since_post")
    for name in ("num", "parse_time", "metric", "safe_part", "card_base", "WINDOWS") + shared:
        assert getattr(instagram, name) is getattr(blocks, name)
    for name in shared:
        assert getattr(telegram, name) is getattr(blocks, name)       # the ≤ 48 h fallback has one implementation


def test_build_wires_instagram_block(ctx_ig):
    # only Instagram is on: the page is built from its block, without the neighbours
    ctx = make_ctx(ctx_ig.data_dir, sources={"instagram": {}})
    data = render.build(ctx)
    assert data["order"] == ["instagram"] and list(data["cards"]) == ["instagram"]
    card = data["cards"]["instagram"]
    assert card["audience"] == 1234 and card["handle"] == "@example_user" and "goal" not in card
    assert data["ui"]["windows"] == list(blocks.WINDOWS) and tuple(card["period"]) == blocks.WINDOWS
    assert {m["label"]: m["value"] for m in card["period"]["90"]}["views"] == 58000
    assert card["views"]["total"]["90"] is None
    assert data["charts"]["instagram_reach"][-1] == ["2026-10-17", 130]
    assert data["posts"]["instagram"][0]["url"] == "https://www.instagram.com/reel/EXAMPLE303/"
    assert data["overview"]["content_weeks"]["ig_stories"][-2:] == [2, 1]          # stories_by_week reached the overview
    assert [row["key"] for row in data["health"]] == ["instagram", "instagram-daily"]


def test_build_instagram_series_failure_keeps_card(ctx_ig, monkeypatch):
    monkeypatch.setattr(instagram, "followers_daily", lambda c: 1 / 0)
    monkeypatch.setattr(instagram, "reach_series", lambda c: 1 / 0)
    data = render.build(make_ctx(ctx_ig.data_dir, sources={"instagram": {}}))
    assert data["cards"]["instagram"]["audience"] is None
    assert "instagram" in data["overview"]["audience"]["skipped_total"]       # no series: left out of the total audience
    assert data["cards"]["instagram"]["pulse"]["value"] == 3100
    assert "error" in data["charts"]["instagram_reach"] and isinstance(data["posts"]["instagram"], list)


# --- pure functions of the collector ---

def _utc(*args) -> int:
    return int(datetime(*args, tzinfo=timezone.utc).timestamp())


UTC7 = timezone(timedelta(hours=7))


def test_chunks_cover_range_back_to_back():
    cs = ig.chunks(date(2026, 7, 21), date(2026, 10, 20))         # 91 days
    assert len(cs) == 4 and cs[0][0] == _utc(2026, 7, 21) and cs[-1] == (_utc(2026, 10, 19), _utc(2026, 10, 20))
    assert all(a == prev_end for (_, prev_end), (a, _) in zip(cs, cs[1:]))
    assert ig.chunks(date(2026, 10, 1), date(2026, 10, 11)) == [(_utc(2026, 10, 1), _utc(2026, 10, 11))]
    assert ig.chunks(date(2026, 10, 1), date(2026, 10, 1)) == []


def test_reach_windows_cover_n_utc_days_and_end_at_now():
    now = int(NOW.timestamp())
    assert ig.reach_windows(NOW, 30) == [(_utc(2026, 9, 20), now)]   # up to today (UTC) inclusive, not into the future
    w = ig.reach_windows(NOW, 90)
    assert len(w) == 3 and w[0][0] == _utc(2026, 7, 22) and w[-1][1] == now
    assert all(b - a <= 30 * 86400 for a, b in w)


def _reach(*points) -> dict:
    return {"data": [{"name": "reach", "period": "day", "values": list(points)}]}


@pytest.mark.parametrize("hours, expected", [
    (-8, "2026-10-17"), (-5, "2026-10-17"), (0, "2026-10-17"), (3, "2026-10-17"), (7, "2026-10-18")])
def test_reach_day_is_own_date_holding_most_of_pacific_day(hours, expected):
    # Meta's convention for daily values (as in Threads): end_time 18 Oct 07:00 UTC ends the Pacific day
    # of 17 Oct; the key is the local date holding most of that day. In UTC that is 17 Oct (17 hours of
    # 24), not the date of end_time; in UTC+7 it is 18 Oct (14 hours of 24)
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
        {"value": 95, "end_time": "2026-12-18T08:00:00+0000"},      # PT in winter is UTC−8
        {"value": 3, "end_time": "2026-10-18T17:30:00+0000"},       # 00:30 19 Oct in UTC+7: the local date, not UTC
        {"value": None, "end_time": "2026-10-20T07:00:00+0000"},
        {"value": 7, "end_time": "garbled"}, "a string")
    assert ig.parse_reach(payload, UTC7) == {"2026-12-18": 95, "2026-10-19": 3}
    with pytest.raises(ig.Reported, match="missing metric reach"):
        ig.parse_reach({"data": []})
    with pytest.raises(ig.Reported, match="missing field data"):
        ig.parse_reach({"error": {}})


def test_unix_to_iso_never_is_null():
    assert ig.unix_iso(1797724800) == "2026-12-20T00:00:00+00:00"
    assert ig.unix_iso(0) is None


# --- the collector without network: a fake requests ---

TOKEN = "EAAB123fake"                        # short: matches no secret_scan pattern
IG = "17841400000000001"
BASE = "https://graph.facebook.com/v26.0"
TOTALS = {7: {"views": 5400, "total_interactions": 210, "profile_views": 80, "accounts_engaged": 150, "reach": 3100},
          30: {"views": 21000, "total_interactions": 900, "profile_views": 310, "accounts_engaged": 600, "reach": 12000}}
# the 90-day window is three 30-day pieces, newest first; each piece has its own numbers, so the sum shows
CHUNKS_90 = [{"views": 21000, "total_interactions": 900, "profile_views": 310, "accounts_engaged": 600, "reach": 12000},
             {"views": 18000, "total_interactions": 800, "profile_views": 290, "accounts_engaged": 550, "reach": 11000},
             {"views": 15000, "total_interactions": 700, "profile_views": 250, "accounts_engaged": 500, "reach": 9000}]
SUM_90 = {"views": 54000, "total_interactions": 2400}       # reach, engaged accounts and profile visits do not add up
ADDITIVE = "views,total_interactions"
INSIGHTS = {"reach": 900, "likes": 60, "comments": 4, "shares": 7, "saved": 11, "views": 1500}
MEDIA = [
    {"id": "18000000000000303", "timestamp": "2026-10-18T10:00:00+0000", "media_product_type": "REELS",
     "like_count": 60, "comments_count": 4, "caption": "  " + "é" * 120, "permalink": "https://www.instagram.com/reel/EXAMPLE303/",
     "username": "SECRET_FOLLOWER_NAME", "owner": {"id": "1"}},                  # extra fields must not get through
    {"id": "18000000000000302", "timestamp": "2026-10-15T08:00:00+0000", "media_product_type": "FEED",
     "like_count": 35, "comments_count": 2, "permalink": "https://www.instagram.com/p/EXAMPLE302/"},   # no caption
]
STORIES = [{"id": "17900000000000102", "timestamp": "2026-10-18T02:00:00+0000"},
           {"id": "17900000000000103", "timestamp": "2026-10-18T17:30:00+0000"}]
NO_TIME = "out of time (budget 240 s)"


class Resp:
    status_code = 200

    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self.payload


class HTTPError(Exception):
    """Like requests.HTTPError: the request URL in the text, the code and error.message in response."""
    def __init__(self, url, status=400, message="Invalid parameter"):
        super().__init__(f"{status} Client Error: Bad Request for url: {url}")
        self.response = types.SimpleNamespace(status_code=status, json=lambda: {"error": {"message": message}})


class ConnectionError(Exception):   # noqa: A001 — named as in requests: this name goes into errors
    pass


class ReadTimeout(Exception):
    pass


def _part(path: str, params: dict) -> str:
    """Which part of the snapshot the request serves."""
    if path == IG:
        return "profile"
    if path == f"{IG}/insights":
        if params["metric"] == "reach":
            return "reach_daily"
        if params["metric"] == "follows_and_unfollows":
            return "follows"
        if params["metric"] == ADDITIVE:      # a piece of the 90-day window: its span is 30 days, like window 30
            return "totals.90"
        return f"totals.{(params['until'] - params['since']) // 86400}"
    if path == "debug_token":
        return "token"
    if path in (f"{IG}/media", f"{IG}/stories"):
        return path.split("/")[1]
    media_id = path.removesuffix("/insights")
    return "latest_insights" if any(m["id"] == media_id for m in MEDIA) else f"story:{media_id}"


def _reach_points(params: dict) -> list[dict]:
    """Points with end_time in (since, until], every day at 07:00 UTC; the value is end_time's day of month."""
    points, t = [], params["since"] // 86400 * 86400 + 7 * 3600
    if t <= params["since"]:
        t += 86400
    while t <= params["until"]:
        end = datetime.fromtimestamp(t, timezone.utc)
        points.append({"value": end.day, "end_time": end.strftime("%Y-%m-%dT%H:%M:%S+0000")})
        t += 86400
    return points


def _only(asked: str, values: dict, shape) -> dict:
    """An insights response with exactly the requested metrics that we have."""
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
    """requests without network. fail: part -> exception; answers: part -> payload or fn(params);
    tick: how many "seconds" a request takes on the fake clock."""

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
        if part == "totals.90":                # the n-th piece of window 90 (newest first) is the n-th of CHUNKS_90
            return _only(params["metric"], CHUNKS_90[len(self.of(part)) - 1], _total)
        if part.startswith("totals."):
            return _only(params["metric"], TOTALS[int(part.split(".")[1])], _total)
        if part == "follows":
            return {"data": [{"name": "follows_and_unfollows", "period": "day", "total_value": {"breakdowns": [
                {"dimension_keys": ["follow_type"], "results": [{"dimension_values": ["FOLLOWER"], "value": 40},
                                                                {"dimension_values": ["NON_FOLLOWER"], "value": 12}]}]}}]}
        if part == "media":
            return {"data": self.media, "paging": {"cursors": {"before": "B", "after": "A"}}}   # no next: one page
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
    """A key file in tmp_path and a fake requests; the file path is graph.creds."""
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
    """main(mode and flags + --creds of the file from _setup)."""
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
     {"followers": 1234, "media_count": None, "username": "example_user"}, "missing field media_count"),
    ({"followers_count": 1234, "media_count": 211, "username": " "},
     {"followers": 1234, "media_count": 211, "username": None}, "missing field username"),
    ({"followers_count": 1234}, {"followers": 1234, "media_count": None, "username": None},
     "missing fields: media_count, username"),
])
def test_profile_missing_field_goes_to_errors(tmp_path, monkeypatch, capsys, answer, data, error):
    graph = _setup(tmp_path, monkeypatch, FakeGraph(answers={"profile": answer}))
    code, out, _ = _go(graph, capsys, "profile")
    snap = json.loads(out)
    assert code == 0 and snap["data"] == data and snap["errors"] == {"profile": error}


def test_profile_without_any_number_exits_1(tmp_path, monkeypatch, capsys):
    graph = _setup(tmp_path, monkeypatch, FakeGraph(answers={"profile": {"id": IG, "username": "example_user"}}))
    code, out, err = _go(graph, capsys, "profile")
    assert code == 1 and out == "" and err.strip() == "profile: missing fields: followers_count, media_count"


def test_daily_snapshot(tmp_path, monkeypatch, capsys):
    graph = _setup(tmp_path, monkeypatch, FakeGraph())
    code, out, _ = _go(graph, capsys, "daily")
    snap = json.loads(out)
    data = snap["data"]
    assert code == 0 and out.count("\n") == 1 and snap["source"] == "instagram-daily" and snap["errors"] == {}
    assert list(data) == ["reach_daily", "totals", "follows", "media", "latest_insights", "stories", "token"]
    assert len(data["reach_daily"]) >= 89 and all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) for d in data["reach_daily"])
    assert all(isinstance(v, int) for v in data["reach_daily"].values())
    # 90 is the sum of three pieces, event counters only: the 90-day window has no unique accounts at all
    assert data["totals"] == {"7": TOTALS[7], "30": TOTALS[30], "90": SUM_90}
    assert data["follows"] == {"follows": 40, "unfollows": 12}
    assert data["media"] == [
        {"id": "18000000000000303", "timestamp": "2026-10-18T10:00:00+0000", "media_product_type": "REELS",
         "like_count": 60, "comments_count": 4, "caption": "é" * 80, "permalink": "https://www.instagram.com/reel/EXAMPLE303/"},
        {"id": "18000000000000302", "timestamp": "2026-10-15T08:00:00+0000", "media_product_type": "FEED",
         "like_count": 35, "comments_count": 2, "caption": "", "permalink": "https://www.instagram.com/p/EXAMPLE302/"}]
    assert data["latest_insights"] == {"id": "18000000000000303", **INSIGHTS}          # Reels come with views
    assert data["stories"] == [{**STORIES[0], "reach": 33}, {**STORIES[1], "reach": 33}]
    assert data["token"] == {"data_access_expires_at": "2026-12-20T00:00:00+00:00", "expires_at": None}
    assert "SECRET_FOLLOWER_NAME" not in out


def test_health_counts_token_days_from_collector_snapshot(tmp_path, monkeypatch, capsys):
    """The token expiry from the collector's snapshot reaches the health row: health reads
    data.token.data_access_expires_at of the last instagram-daily."""
    graph = _setup(tmp_path, monkeypatch, FakeGraph())
    out = _go(graph, capsys, "daily")[1]
    ctx = _empty_ctx(tmp_path)
    (ctx.data_dir / "instagram-daily.jsonl").write_text(out, encoding="utf-8")
    rows = {row["key"]: row for row in health.rows(ctx)}
    assert rows["instagram-daily"]["token_days_left"] == (date(2026, 12, 20) - date(2026, 10, 19)).days
    assert rows["instagram"]["token_days_left"] is None


def test_daily_reach_keys_follow_utc_offset(tmp_path, monkeypatch, capsys):
    # Meta's points are at 07:00 UTC, at the end of the Pacific day: in UTC−8 most of that day falls on the
    # same date, in UTC+7 on the next one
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
        if call["part"] != "token":                                # the token goes only in the header
            assert TOKEN not in call["url"] + json.dumps(call["params"]), call["part"]
    [token] = graph.of("token")
    assert token["url"] == f"{BASE}/debug_token" and token["params"] == {"input_token": TOKEN}
    for days in (d for d in ig.WINDOWS if d <= 30):            # windows Meta gives in one request
        [t] = graph.of(f"totals.{days}")
        assert t["params"]["metric_type"] == "total_value" and t["params"]["period"] == "day"
        assert t["params"]["metric"].split(",") == list(ig.TOTAL_VALUE)                # views and reach are here too
        assert t["params"]["until"] - t["params"]["since"] == days * 86400
    # window 90 is three back-to-back 30-day pieces, newest first; the newest ends where window 30 does
    pieces = [c["params"] for c in graph.of("totals.90")]
    assert len(pieces) == 3 and all(p["metric"] == ADDITIVE and p["metric_type"] == "total_value" for p in pieces)
    assert all(p["until"] - p["since"] == 30 * 86400 for p in pieces)
    assert all(newer["since"] == older["until"] for newer, older in zip(pieces, pieces[1:]))
    assert pieces[0]["until"] == graph.of("totals.30")[0]["params"]["until"]
    reach = graph.of("reach_daily")                            # 90 days by default: three pieces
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
    ([], 3, 89),                                   # by default the page's longest window, 90 days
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
    # the second piece (31–60 days back) failed: the sum of the other two would look real, so there is none
    def piece(params):
        if len(graph.of("totals.90")) == 2:
            raise HTTPError(f"{BASE}/{IG}/insights?access_token={TOKEN}", 400, "(#100) Invalid parameter")
        return _only(params["metric"], CHUNKS_90[0], _total)

    graph = _setup(tmp_path, monkeypatch, FakeGraph(answers={"totals.90": piece}))
    snap = json.loads(_go(graph, capsys, "daily")[1])
    assert snap["errors"] == {"totals.90": "HTTPError HTTP 400: (#100) Invalid parameter"}
    assert snap["data"]["totals"] == {"7": TOTALS[7], "30": TOTALS[30], "90": None}
    assert len(graph.of("totals.90")) == 2                        # no further requests after a failed piece


def test_window_90_metric_missing_in_a_piece_drops_only_that_metric(tmp_path, monkeypatch, capsys):
    def piece(params):
        values = dict(CHUNKS_90[len(graph.of("totals.90")) - 1])
        if len(graph.of("totals.90")) == 3:
            del values["total_interactions"]                     # the oldest piece has no interactions
        return _only(params["metric"], values, _total)

    graph = _setup(tmp_path, monkeypatch, FakeGraph(answers={"totals.90": piece}))
    snap = json.loads(_go(graph, capsys, "daily")[1])
    assert snap["data"]["totals"]["90"] == {"views": 54000, "total_interactions": None}
    assert snap["errors"] == {"totals.90": "missing metric total_interactions"}


def test_window_90_budget_runs_out_between_pieces(tmp_path, monkeypatch, capsys):
    # a request "takes" 30 s: the eighth (the second piece of window 90) starts at 210 s, no time for the third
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
        "token": {"data": {"expires_at": 0}}, "media": {"error": "no data"}}))
    code, out, _ = _go(graph, capsys, "daily")
    snap = json.loads(out)
    assert code == 0 and snap["errors"] == {
        "totals.7": "missing metrics: accounts_engaged, reach",
        "totals.30": "missing metrics: views, total_interactions, profile_views, accounts_engaged, reach",
        "follows": "missing NON_FOLLOWER in the follow_type breakdown",
        "reach_daily": "missing metric reach",
        "media": "missing field data",
        "latest_insights": "missing media",
        "token": "missing field data_access_expires_at",
    }
    data = snap["data"]
    assert data["totals"]["7"] == {**TOTALS[7], "accounts_engaged": None, "reach": None}
    assert data["totals"]["30"] is None and data["reach_daily"] is None and data["media"] is None
    assert data["follows"] == {"follows": 40, "unfollows": None}
    assert data["token"] == {"data_access_expires_at": None, "expires_at": None}


def test_latest_insights_missing_metrics_go_to_errors(tmp_path, monkeypatch, capsys):
    graph = _setup(tmp_path, monkeypatch, FakeGraph(answers={
        "latest_insights": {"data": [{"name": "reach", "values": [{"value": 900}]},
                                     {"name": "likes", "total_value": {"value": 60}}]}}))   # the newer response shape is a number too
    snap = json.loads(_go(graph, capsys, "daily")[1])
    assert snap["errors"] == {"latest_insights": "missing metrics: comments, shares, saved, views"}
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
        return {"data": MEDIA, "paging": {"cursors": {"after": "CUR1"}, "next": "present"}}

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
    code, out, err = _go(graph, capsys, "daily")                   # _run: the token is neither on stdout nor on stderr
    snap = json.loads(out)
    assert code == 0 and snap["data"]["token"] is None and TOKEN not in json.dumps(snap)
    assert snap["errors"]["token"] in ("ConnectionError", "HTTPError HTTP 400: Invalid input_token ***")


LONG_TOKEN = "EAAB" + "x" * 196             # as long as a long-lived Meta token; matches no secret_scan pattern
LONG_CREDS = {"access_token": LONG_TOKEN, "ig_user_id": IG}


@pytest.mark.parametrize("pad", [0, 150, 170, 176])     # after the cut, 180, 30, 10 and 4 characters of the token remain
def test_long_token_quoted_by_meta_is_cut_after_truncation(tmp_path, monkeypatch, capsys, pad):
    # scrub_error cuts the text at 200 characters: the whole token is no longer in the line, so its start is removed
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
    # a request "takes" 47 s: the sixth starts at 235 s of 240 and gets 5 s, not 20
    graph = _setup(tmp_path, monkeypatch, FakeGraph(clock=Clock(), tick=47))
    assert _go(graph, capsys, "daily")[0] == 0
    assert [c["timeout"] for c in graph.calls] == [20, 20, 20, 20, 20, 5]
    budget = ig.Budget(240)                                  # the same fake clock
    graph.clock.now += 239.5
    assert budget.timeout(ig.TIMEOUT) == 1                   # never less than a second


def test_budget_cuts_the_tail_and_still_ships_snapshot(tmp_path, monkeypatch, capsys):
    # every request "takes" 50 s: after the fifth the 240 s budget is spent, no more requests
    graph = _setup(tmp_path, monkeypatch, FakeGraph(clock=Clock(), tick=50))
    code, out, _ = _go(graph, capsys, "daily")
    snap = json.loads(out)
    assert code == 0 and len(graph.calls) == 5
    assert [c["part"] for c in graph.calls] == ["stories", "story:17900000000000102", "story:17900000000000103",
                                                "token", "totals.7"]      # first what cannot be fetched later
    assert snap["errors"] == {"totals.30": NO_TIME, "totals.90": NO_TIME, "follows": NO_TIME, "media": NO_TIME,
                              "latest_insights": "missing media", "reach_daily": NO_TIME}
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
    # a request started in the budget's last second runs up to connect + read; all within the job timeout
    assert ig.BUDGET + 2 * ig.TIMEOUT <= jobs.BY_KEY["instagram-daily"].timeout
    assert 2 * ig.TIMEOUT <= jobs.BY_KEY["instagram"].timeout              # profile is one request
    assert ig.NO_TIME == NO_TIME


@pytest.mark.parametrize("key, mode", [("instagram", "profile"), ("instagram-daily", "daily")])
def test_collector_accepts_exactly_runner_arguments(key, mode):
    job = jobs.BY_KEY[key]
    assert job.script == "instagram.py"
    args = ig.parse_args(jobs.args(job, make_config()))
    assert args.mode == mode and args.creds.endswith("instagram.json") and args.utc_offset == 7
    if mode == "daily":     # run.py one instagram-daily --backfill-days 90: the tail is appended to the job's arguments
        assert ig.parse_args(jobs.args(job, make_config()) + ["--backfill-days", "90"]).backfill_days == 90


def test_daily_exits_1_when_every_part_fails(tmp_path, monkeypatch, capsys):
    parts = ("reach_daily", "totals.7", "totals.30", "totals.90", "follows", "media", "stories", "token")
    graph = _setup(tmp_path, monkeypatch, FakeGraph(fail={p: ReadTimeout() for p in parts}))
    code, out, err = _go(graph, capsys, "daily")
    assert code == 1 and out == ""
    assert all(f"{p}: ReadTimeout" in err for p in parts) and "latest_insights: missing media" in err


@pytest.mark.parametrize("args", [[], ["weekly"], ["profile", "x"], ["daily", "--backfill-days"],
                                  ["daily", "--backfill-days", "0"], ["daily", "--backfill-days", "many"],
                                  ["daily", "--days", "30"], ["profile", "--backfill-days", "5"],
                                  ["daily", "--utc-offset", "abc"], ["daily", "--utc-offset", "15"],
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
    (None, "cannot be read (FileNotFoundError)"),
    ("{not json", "cannot be read (JSONDecodeError)"),
    ('["EAAB123fake"]', "expected a JSON object with fields access_token, ig_user_id"),
    ({"access_token": TOKEN}, "missing field ig_user_id"),
    ({"access_token": " ", "ig_user_id": IG}, "missing field access_token"),
    ({"ig_user_id": True}, "missing fields: access_token, ig_user_id"),
    ({"access_token": TOKEN, "ig_user_id": "example_user"}, "ig_user_id must be the numeric account id in the Graph API"),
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
    code, out, err = _go(graph, capsys, "profile")               # _run: the token value is not in the output
    assert code == 1 and out == "" and message in err and graph.calls == []
    # the line goes to status.json and the page: only the file name, no folders with the OS user name
    assert err.strip().startswith("key file instagram.json: ") and str(tmp_path) not in err


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])   # Notepad's "UTF-8 with BOM", PowerShell 5.1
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
    """A person runs the file directly: without arguments, usage and code 2; --help, code 0; neither
    requests nor the network is needed for that."""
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
    # redact and its constants are verbatim copies of the reference too (the second block, "python redact")
    [redact] = re.findall(r"```python redact\n(.*?)```", snippet, flags=re.S)
    assert "def redact" in redact and "SECRET_HEAD = " in redact and redact in source
    assert source.count("def redact") == 1 and source.count("SECRET_HEAD = ") == 1


def test_card_reach_mode_windows_are_unique_reach(ctx_ig):
    v = instagram.card(ctx_ig, instagram.followers_daily(ctx_ig))["views"]
    # as the pulse: the window's total_value; Meta gives no unique reach for 90: None, not a sum of days or a 30-day figure
    assert v["label"] == "reach" and v["total"] == {"7": 3100, "30": 12000, "90": None}
    assert v["change"] == {"7": None, "30": None, "90": None}                  # no snapshot a week earlier
    assert v["end"] == "2026-10-16" and v["days"] == [["2026-10-15", 120], ["2026-10-16", 95]]


def test_reach_change_pairs_snapshot_taken_w_days_earlier(ctx_ig):
    # a new snapshot a week minus 45 min after the fixture's 18 Oct 17:45 (reach 3100) pairs with it
    append_snapshot(ctx_ig, "instagram-daily", "2026-10-25T17:00:00+00:00",
                    {"totals": {"7": {"reach": 3720}, "30": {"reach": 15000}}})
    c = instagram.card(ctx_ig, {})
    assert c["views"]["total"] == {"7": 3720, "30": 15000, "90": None}
    assert c["views"]["change"] == {"7": 0.2, "30": None, "90": None}           # 3720 / 3100; no snapshot 30 days back
    assert c["pulse"]["value"] == c["views"]["total"]["7"]                       # one label, one figure


def test_reach_row_under_window_90_only_while_its_number_is_unknown(ctx_ig):
    labels = lambda c: [m["label"] for m in c["period"]["90"]]          # noqa: E731
    assert labels(instagram.card(ctx_ig, {}))[-1] == "reach"
    # the snapshot has reach for 90 (should the collector ever get it): a figure on top, no "reach: —" row
    append_snapshot(ctx_ig, "instagram-daily", "2026-10-19T12:00:00+00:00", {"totals": {"90": {"reach": 30000}}})
    c = instagram.card(dataclasses.replace(ctx_ig), {})
    assert c["views"]["total"]["90"] == 30000 and "reach" not in labels(c)


def test_reach_change_ignores_snapshot_beyond_12h(ctx_ig):
    append_snapshot(ctx_ig, "instagram-daily", "2026-10-26T06:00:00+00:00", {"totals": {"7": {"reach": 2000}}})
    assert instagram.card(ctx_ig, {})["views"]["change"]["7"] is None            # 18 Oct 17:45 is 12 h 15 min off


def test_reach_now_is_pulse_even_for_last_row_with_broken_time(ctx_ig):
    """"Now" is chosen as for the pulse, the file's last row, even with an unparsable timestamp;
    then the previous window cannot be found, rather than another "now" being taken."""
    append_snapshot(ctx_ig, "instagram-daily", "garbled", {"totals": {"7": {"reach": 5555}}})
    c = instagram.card(ctx_ig, {})
    assert c["pulse"]["value"] == c["views"]["total"]["7"] == 5555 and c["views"]["change"]["7"] is None


def test_reach_totals_failure_drops_mode_not_sums_daily_reach(ctx_ig, monkeypatch, capsys):
    def boom(_ctx):
        raise KeyError("broken")
    monkeypatch.setattr(instagram, "_reach_totals", boom)
    c = instagram.card(ctx_ig, instagram.followers_daily(ctx_ig))
    assert "error" not in c and c["views"] is None                               # not a 7-day sum of reach_daily
    assert "KeyError" in capsys.readouterr().err
