"""YouTube: the collectors/youtube.py collector (no network, a fake requests) and the card block."""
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
from socialdash import blocks, i18n, jobs, series
from socialdash.blocks import youtube
from socialdash.ctx import Ctx

yt = load_collector("youtube")


def _young(since: str, windows: str = "7, 30 and 90") -> str:
    """Card note: our snapshots cover less than the subscriber change window."""
    return f"subscriber change over {windows} days is unknown (history starts {since})"


def test_parse_report_and_lag():
    resp = {"columnHeaders": [{"name": "day"}, {"name": "views"}, {"name": "estimatedMinutesWatched"},
                              {"name": "subscribersGained"}, {"name": "subscribersLost"}],
            "rows": [["2026-10-15", 12, 30, 1, 0], ["2026-10-16", 8, 20, 0, 1]]}
    daily, through = yt.parse_report(resp)
    assert through == "2026-10-16" and daily["2026-10-15"]["gained"] == 1


def test_card_marks_data_date(ctx_yt):
    c = youtube.card(ctx_yt, youtube.followers_daily(ctx_yt))
    assert "data through 16 Oct" in c["notes"]


def test_collector_never_writes_creds():
    src = (COLLECTORS / "youtube.py").read_text(encoding="utf-8")
    for w in ("write_text", ".write(", "json.dump(", '"w"', "'w'"):
        assert w not in src, w


# --- block ---

def _m(label, value, hint=None):
    return {"label": label, "value": value, "hint": hint}


def _empty_ctx(tmp_path, sources=None) -> Ctx:
    (tmp_path / "data").mkdir()
    return make_ctx(tmp_path / "data", sources=sources)


def _fixture_data() -> dict:
    """data of the newest youtube snapshot of the fixture (every part in place)."""
    lines = (FIXTURES / "youtube" / "youtube.jsonl").read_text(encoding="utf-8").splitlines()
    return json.loads(lines[-1])["data"]


NO_PARTS = {"title": None, "custom_url": None, "subscribers": None, "views_total": None, "videos": None,
            "daily": {}, "data_from": None, "data_through": None}
# the period block: Analytics gained minus lost, not "growth" (that is on top of the card, from our snapshots)
NET = "subscribers gained − lost (Analytics)"


def _net(value, through="16 Oct"):
    """Gained minus lost over a window: a known figure comes with a hint naming the last day of data."""
    return _m(NET, value, None if value is None else f"data through {through}")


EMPTY_PERIOD = [_net(None), _m("views", None), _m("minutes watched", None)]
ALL_EMPTY = {w: EMPTY_PERIOD for w in blocks.WINDOWS}
# the fixture holds snapshots of the older collector: 35 days of Analytics without data_from, merged from 11 Sep
OLD_REPORT_NOTE = ("no data for 90 days, nothing to compare with the previous 30 days: the snapshots hold the "
                   "Analytics report only from 11 Sep — the full report comes with the next run")


def test_card_values(ctx_yt):
    c = youtube.card(ctx_yt, youtube.followers_daily(ctx_yt))
    assert (c["title"], c["handle"], c["audience"]) == ("YouTube", "@example_channel", 24)
    # two subscriber snapshots in a row: the change over any window is still unknown, the series is building up
    assert c["today"] == 1 and c["delta"] == {w: None for w in blocks.WINDOWS}
    # windows end at data_through (16 Oct), not today: 16 Sep (1000 views, +50) is already beyond 30 days
    assert c["period"]["7"] == [_net(2), _m("views", 140), _m("minutes watched", 280)]
    assert c["period"]["30"] == [_net(5), _m("views", 370), _m("minutes watched", 740)]
    assert c["period"]["90"] == EMPTY_PERIOD          # 35 report days are not 90: "—", not a 36-day sum
    assert c["pulse"] == _m("views, 7 days", 140)
    assert c["notes"] == ["data through 16 Oct", OLD_REPORT_NOTE, _young("18 Oct")]
    assert c["days_since_post"] == 2 and c["captured_at"] == "2026-10-18T17:45:30+00:00"


def test_card_windows_are_the_page_windows(ctx_yt):
    c = youtube.card(ctx_yt, youtube.followers_daily(ctx_yt))
    windows = list(blocks.WINDOWS)
    assert list(c["period"]) == windows and list(c["delta"]) == windows
    assert list(c["views"]["total"]) == windows and list(c["views"]["change"]) == windows
    assert len(c["views"]["spark"]) == blocks.SPARK_DAYS and len(c["spark"]) == blocks.SPARK_DAYS


def test_collector_windows_are_the_page_windows():
    # the collector does not import the package: it has its own copy of the windows to choose the report depth
    assert yt.WINDOWS == blocks.WINDOWS


def test_handle_comes_from_snapshot_before_setting(tmp_path):
    ctx = _empty_ctx(tmp_path, sources={"youtube": {"handle": "@from_config"}})
    append_snapshot(ctx, "youtube", (NOW - timedelta(days=9)).isoformat(),
                    {**NO_PARTS, "custom_url": "@example_channel"})
    # a fresh snapshot without the channel (the channel part failed): the handle comes from an older one, age aside
    append_snapshot(ctx, "youtube", NOW.isoformat(), {**NO_PARTS, "subscribers": 25},
                    errors={"channel": "ReadTimeout"})
    assert youtube.card(ctx, {})["handle"] == "@example_channel"


@pytest.mark.parametrize("setting, expected", [
    ("@example_channel", "@example_channel"),
    ("  example_channel ", "@example_channel"),     # the setting may omit "@"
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
    assert first["metrics"] == [_m("views", 31)]
    assert posts[1] == {"date": "2026-10-10T09:00:00+00:00", "text": "Second video",
                        "url": "https://www.youtube.com/watch?v=fixtureVid2", "metrics": [_m("views", 120)]}
    assert len(youtube.recent_posts(ctx_yt, n=5)) == 4


def test_recent_posts_skip_unparsable_dates_and_odd_ids(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "youtube", NOW.isoformat(), {**NO_PARTS, "videos": [
        {"id": "a", "published_at": "9999-12-31T23:59:59-23:59", "title": "garbled date", "views": 1},
        {"id": "b", "title": "no date", "views": 2}, "not a video",
        {"id": "javascript:alert(1)", "published_at": "2026-10-18T10:00:00Z", "title": "  " + "é" * 100,
         "views": None}]})
    [post] = youtube.recent_posts(ctx)
    assert post["text"] == "é" * 80 and post["url"] is None and post["metrics"] == [_m("views", None)]


def test_parts_fall_back_to_snapshot_up_to_48h(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "youtube", (NOW - timedelta(hours=30)).isoformat(), _fixture_data())
    append_snapshot(ctx, "youtube", (NOW - timedelta(hours=1)).isoformat(), {**NO_PARTS, "subscribers": 25},
                    errors={"analytics": "HTTPError HTTP 403: Forbidden", "videos": "ReadTimeout"})
    c = youtube.card(ctx, youtube.followers_daily(ctx))
    assert c["audience"] == 25 and c["pulse"]["value"] == 140 and c["notes"][0] == "data through 16 Oct"
    assert c["period"]["30"][1] == _m("views", 370)
    assert c["days_since_post"] == 2 and len(youtube.recent_posts(ctx)) == 3


def test_fallback_ignores_snapshots_older_than_48h(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "youtube", (NOW - timedelta(hours=49)).isoformat(), _fixture_data())
    append_snapshot(ctx, "youtube", (NOW - timedelta(hours=1)).isoformat(), {**NO_PARTS, "subscribers": 25})
    c = youtube.card(ctx, youtube.followers_daily(ctx))
    assert c["audience"] == 25 and c["pulse"] == _m("views, 7 days", None)
    assert c["notes"] == [_young("17 Oct")]
    assert c["period"] == ALL_EMPTY and c["days_since_post"] is None
    assert youtube.recent_posts(ctx) == {"error": "no snapshot with posts"}       # unknown, not "no videos"


def test_latest_snapshot_is_used_whatever_its_age(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "youtube", (NOW - timedelta(days=5)).isoformat(), _fixture_data())
    assert youtube.card(ctx, {})["pulse"]["value"] == 140 and len(youtube.recent_posts(ctx)) == 3


def test_empty_video_list_is_data_not_a_gap(tmp_path):
    # [] means "no videos" (the collector said so), not a failure: no fallback to an earlier snapshot
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "youtube", (NOW - timedelta(hours=30)).isoformat(), _fixture_data())
    append_snapshot(ctx, "youtube", (NOW - timedelta(hours=1)).isoformat(), {**_fixture_data(), "videos": []})
    assert youtube.recent_posts(ctx) == [] and youtube.card(ctx, {})["days_since_post"] is None


def test_report_skips_bad_days_and_values(tmp_path):
    ctx = _empty_ctx(tmp_path)
    # the report was requested from 17 Sep, exactly 30 days up to 16 Oct: days inside without a row have no data
    append_snapshot(ctx, "youtube", NOW.isoformat(), {**NO_PARTS, "data_from": "2026-09-17",
                                                      "data_through": "2026-10-16", "daily": {
        "2026-10-16": {"views": 5, "minutes": None, "gained": 2, "lost": None},
        "2026-10-15": {"views": True, "minutes": 7, "gained": 1, "lost": 0},
        "2026-10-01": {"views": 100, "minutes": 100, "gained": 10, "lost": 0},     # outside window 7, inside window 30
        "yesterday": {"views": 1000}, "2026-10-14": "a string"}})
    c = youtube.card(ctx, {})
    assert c["period"]["7"] == [_net(1), _m("views", 5), _m("minutes watched", 7)]
    assert c["period"]["30"] == [_net(11), _m("views", 105), _m("minutes watched", 107)]
    assert c["period"]["90"] == EMPTY_PERIOD                 # the report does not cover 90 days: not a 30-day sum


@pytest.mark.parametrize("through", [None, "garbled", "2026-10-16T00:00:00Z", 20261016])
def test_report_without_valid_data_through_is_no_report(tmp_path, through):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "youtube", NOW.isoformat(), {**_fixture_data(), "data_through": through})
    c = youtube.card(ctx, {})
    assert c["period"]["7"] == EMPTY_PERIOD and c["pulse"]["value"] is None and c["notes"] == []


def test_card_survives_failing_secondary_parts(ctx_yt, monkeypatch, capsys):
    def boom(*_):
        raise KeyError("broken")
    for name in ("handle", "_report", "_short_report", "history", "_period", "_pulse", "_note", "_gap_note",
                 "_delta_notes", "_videos"):
        monkeypatch.setattr(youtube, name, boom)
    c = youtube.card(ctx_yt, youtube.followers_daily(ctx_yt))
    assert "error" not in c and c["audience"] == 24 and c["handle"] == ""
    assert c["pulse"] == _m("views, 7 days", None) and c["notes"] == [] and c["days_since_post"] is None
    assert c["period"] == ALL_EMPTY and c["views"] is None
    assert c["captured_at"] == "2026-10-18T17:45:30+00:00"
    assert "KeyError" in capsys.readouterr().err                    # the traceback goes to stderr, not to the page


def test_two_subscriber_counts_on_one_card_are_labelled_apart(tmp_path):
    """On top of the card, the change of the subscriber counter from our snapshots over exactly 7 days up to
    today (+15); in the period block, Analytics gained minus lost over 7 days up to data_through (+7): a
    different count over different days. Under one label "growth" two different "last 7 days" figures would
    read as a mistake."""
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "youtube", "2026-10-11T17:45:00+00:00", {**NO_PARTS, "subscribers": 100})   # 12 Oct local time
    append_snapshot(ctx, "youtube", NOW.isoformat(), {**_collected(Analytics()), "subscribers": 115})
    c = youtube.card(ctx, youtube.followers_daily(ctx))
    assert c["delta"]["7"] == 15 and c["period"]["7"][0] == _net(7)       # Analytics: +1 a day, data through 16 Oct
    assert c["period"]["7"][0]["hint"] == "data through 16 Oct"
    assert c["notes"] == ["data through 16 Oct", _young("12 Oct", "30 and 90")]
    assert all(m["label"] != "growth" for w in blocks.WINDOWS for m in c["period"][w])


@pytest.mark.parametrize("captured, delta, notes", [
    # the series is older than windows 7 and 30, but there is no snapshot on their first days (12 Oct and
    # 19 Sep); there is one on 21 Jul: window 90 is known
    ({"07-01": 10, "07-20": 12, "10-18": 24}, {"7": None, "30": None, "90": 12},
     ["subscriber change over 7 days is unknown (no snapshot on 12 Oct)",
      "subscriber change over 30 days is unknown (no snapshot on 19 Sep)"]),
    # a stale series: the last snapshot is 10 Oct, none today or yesterday: one reason for every window
    ({"10-09": 20}, {w: None for w in blocks.WINDOWS},
     ["subscriber change over 7, 30 and 90 days is unknown (last snapshot: 10 Oct)"]),
    # no snapshot today yet, the windows end yesterday (18 Oct): the series from 12 Oct is shorter than window 7
    # (from 11 Oct); that is short history, not a gap at the window's edge
    ({"10-11": 20, "10-17": 22}, {w: None for w in blocks.WINDOWS},
     ["subscriber change over 7, 30 and 90 days is unknown (history starts 12 Oct)"]),
    # the full 90-day window (from 21 Jul) lacks one day: the series starts on the line's first day, and
    # without a note the "—" would have no reason
    ({"07-21": 10, "09-18": 15, "10-11": 20, "10-18": 22}, {"7": 2, "30": 7, "90": None},
     ["subscriber change over 90 days is unknown (history starts 22 Jul)"]),
])
def test_unknown_subscriber_change_is_explained_in_notes(tmp_path, captured, delta, notes):
    # snapshots at 17:45 UTC are 00:45 of the next local day (UTC+7)
    ctx = _empty_ctx(tmp_path)
    for day, subscribers in captured.items():
        append_snapshot(ctx, "youtube", f"2026-{day}T17:45:00+00:00", {**NO_PARTS, "subscribers": subscribers})
    c = youtube.card(ctx, youtube.followers_daily(ctx))
    assert c["delta"] == delta and c["notes"] == notes


def test_block_survives_no_snapshots(tmp_path):
    ctx = _empty_ctx(tmp_path)
    assert youtube.followers_daily(ctx) == {} and youtube.recent_posts(ctx) == {"error": "no snapshot with posts"}
    c = youtube.card(ctx, {})
    assert c["audience"] is None and c["pulse"] == _m("views, 7 days", None) and c["notes"] == []
    assert c["period"] == ALL_EMPTY and c["handle"] == "" and c["views"] is None
    assert c["days_since_post"] is None and c["captured_at"] is None


def test_followers_daily_closes_own_day_and_skips_bad_rows(ctx_yt):
    append_snapshot(ctx_yt, "youtube", "garbled", {"subscribers": 1})
    append_snapshot(ctx_yt, "youtube", "2026-10-19T10:00:00+00:00", {"subscribers": None})
    append_snapshot(ctx_yt, "youtube", "2026-10-19T17:31:00+00:00", {"subscribers": 26})    # 00:31 local time on 20 Oct
    assert youtube.followers_daily(dataclasses.replace(ctx_yt)) == {
        "2026-10-18": 23, "2026-10-19": 24, "2026-10-20": 26}


def test_block_uses_shared_helpers():
    for name in ("WINDOWS", "num", "parse_time", "metric", "window_sum", "safe_part", "card_base", "latest_part",
                 "captured_at", "is_day", "days_since_post", "post_streak", "views_part", "delta_gap"):
        assert getattr(youtube, name) is getattr(blocks, name)
    for name in ("t", "tn", "day_short", "day_list", "join_and"):    # dates, plurals and lists: no local copies
        assert getattr(youtube, name) is getattr(i18n, name)


def _youtube_only(ctx: Ctx) -> Ctx:
    """The same data_dir, but only YouTube is on: the page does not depend on other platforms' blocks."""
    return make_ctx(ctx.data_dir, sources={"youtube": {}})


def test_build_wires_youtube_block(ctx_yt):
    data = render.build(_youtube_only(ctx_yt))
    assert data["order"] == ["youtube"]
    card = data["cards"]["youtube"]
    assert card["audience"] == 24 and card["handle"] == "@example_channel" and "goal" not in card
    assert card["notes"] == ["data through 16 Oct", OLD_REPORT_NOTE, _young("18 Oct")]
    assert list(card["period"]) == list(blocks.WINDOWS) and card["period"]["90"] == EMPTY_PERIOD
    assert data["posts"]["youtube"][0]["url"] == "https://www.youtube.com/watch?v=fixtureVid3"


def test_build_youtube_series_failure_keeps_card(ctx_yt, monkeypatch):
    monkeypatch.setattr(youtube, "followers_daily", lambda c: 1 / 0)
    data = render.build(_youtube_only(ctx_yt))
    assert data["cards"]["youtube"]["audience"] is None
    assert data["cards"]["youtube"]["pulse"]["value"] == 140 and isinstance(data["posts"]["youtube"], list)


# --- pure functions of the collector ---

HEADERS = [{"name": "day", "columnType": "DIMENSION", "dataType": "STRING"},
           {"name": "views", "columnType": "METRIC", "dataType": "INTEGER"},
           {"name": "estimatedMinutesWatched", "columnType": "METRIC", "dataType": "INTEGER"},
           {"name": "subscribersGained", "columnType": "METRIC", "dataType": "INTEGER"},
           {"name": "subscribersLost", "columnType": "METRIC", "dataType": "INTEGER"}]


def test_parse_report_without_rows_is_no_data():
    # Analytics sends no rows at all when the period has no data
    assert yt.parse_report({"kind": "youtubeAnalytics#resultTable", "columnHeaders": HEADERS}) == ({}, None)
    assert yt.parse_report({"columnHeaders": HEADERS, "rows": []}) == ({}, None)


def test_parse_report_maps_columns_by_name_and_skips_bad_rows():
    headers = [HEADERS[3], HEADERS[0], HEADERS[4], HEADERS[1], HEADERS[2]]     # any column order
    daily, through = yt.parse_report({"columnHeaders": headers, "rows": [
        [0, "2026-10-16", 1, 8, 20.5],
        [1, "garbled", 0, 1, 1], [1, "2026-10-14"], "a string", None,
        [True, "2026-10-15", 0, "12", 30]]})
    assert daily == {"2026-10-16": {"views": 8, "minutes": 20.5, "gained": 0, "lost": 1},
                     "2026-10-15": {"views": None, "minutes": 30, "gained": None, "lost": 0}}
    assert through == "2026-10-16"


def test_parse_report_without_headers_or_columns_raises():
    with pytest.raises(yt.Reported, match="missing field columnHeaders"):
        yt.parse_report({"rows": []})
    with pytest.raises(yt.Reported, match="^missing column subscribersLost$"):
        yt.parse_report({"columnHeaders": HEADERS[:4], "rows": []})
    with pytest.raises(yt.Reported, match="^missing columns: day, views$"):
        yt.parse_report({"columnHeaders": HEADERS[2:], "rows": []})
    with pytest.raises(yt.Reported, match="missing field rows"):
        yt.parse_report({"columnHeaders": HEADERS, "rows": {"2026-10-16": 1}})


# --- the collector without network: a fake requests ---

REFRESH = "1//fake-refresh-token"           # short: they match no secret_scan pattern
CLIENT_SECRET = "fake-client-pass"
CLIENT_ID = "1234-fake.apps.googleusercontent.com"
ACCESS = "ya29.fake-access"
STALE = "ya29.stale-access"                 # an access token in the file: the collector does not use it
TOKEN_URI = "https://oauth2.googleapis.com/token"
# extra fields (google-auth's authorized_user format) do not bother the collector
CREDS = {"token": STALE, "refresh_token": REFRESH, "token_uri": TOKEN_URI, "client_id": CLIENT_ID,
         "client_secret": CLIENT_SECRET, "scopes": ["https://www.googleapis.com/auth/youtube.readonly"],
         "universe_domain": "googleapis.com", "account": "", "expiry": "2026-10-01T00:00:00Z"}
SECRETS = (REFRESH, CLIENT_SECRET, ACCESS, STALE, CLIENT_ID)
DATA_API = "https://www.googleapis.com/youtube/v3"
ANALYTICS = "https://youtubeanalytics.googleapis.com/v2/reports"
UPLOADS = "UUfixtureUploads"
NO_TIME = "out of time (budget 120 s)"
CHANNEL_TITLE, CUSTOM_URL = "Example channel", "@example_channel"


def _status(privacy, **extra) -> dict:
    return {"uploadStatus": "processed", "privacyStatus": privacy, "license": "youtube", **extra}


PUBLIC = _status("public")
VIDEO_ITEMS = [
    {"id": "fixtureVid1", "snippet": {"publishedAt": "2026-09-01T09:00:00Z", "title": "First video",
                                      "description": "SECRET_DESCRIPTION", "tags": ["SECRET_TAG"]},
     "statistics": {"viewCount": "400", "likeCount": "9", "commentCount": "1"}, "status": PUBLIC},
    {"id": "fixtureVid3", "snippet": {"publishedAt": "2026-10-17T09:00:00Z", "title": "  " + "é" * 120,
                                      "channelTitle": CHANNEL_TITLE},
     "statistics": {"viewCount": "31"}, "status": PUBLIC},
    {"id": "fixtureVid2", "snippet": {"publishedAt": "2026-10-10T09:00:00Z", "title": "Second video"},
     "statistics": {"viewCount": "120"}, "status": PUBLIC},
]
PLAYLIST_IDS = ["fixtureVid3", "fixtureVid2", "fixtureVid1"]      # the uploads playlist: newest first
VIDEOS = [{"id": "fixtureVid3", "published_at": "2026-10-17T09:00:00Z", "title": "é" * 80, "views": 31},
          {"id": "fixtureVid2", "published_at": "2026-10-10T09:00:00Z", "title": "Second video", "views": 120},
          {"id": "fixtureVid1", "published_at": "2026-09-01T09:00:00Z", "title": "First video", "views": 400}]
DAILY = {"2026-10-15": {"views": 12, "minutes": 30, "gained": 1, "lost": 0},
         "2026-10-16": {"views": 8, "minutes": 20, "gained": 0, "lost": 1}}


class Resp:
    def __init__(self, payload, status=200):
        self.payload, self.status_code = payload, status

    def raise_for_status(self):
        pass

    def json(self):
        if isinstance(self.payload, Exception):
            raise self.payload                   # the body is not JSON (an HTML 502 page)
        return self.payload


class HTTPError(Exception):
    """Like requests.HTTPError: the request URL in the text, the code and Google's error.message in response."""
    def __init__(self, url, status=403, message="Forbidden"):
        super().__init__(f"{status} Client Error: Forbidden for url: {url}")
        self.response = types.SimpleNamespace(
            status_code=status, json=lambda: {"error": {"code": status, "message": message, "status": "X"}})


class ConnectionError(Exception):   # noqa: A001 — named as in requests: this name goes into errors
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
    """requests without network: post is the token endpoint, get is the Data API and Analytics.
    fail: part -> exception; answers: part -> payload (a Resp for token); tick: "seconds"
    per request on the fake clock."""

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
    """main with --creds of the file from _setup (or with argv) -> (code, stdout, stderr); no secrets in the output."""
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
    assert data["subscribers"] == 24 and data["views_total"] == 1540          # the Data API gives counters as strings
    assert data["videos"] == VIDEOS                                           # playlist order, 4 fields only
    assert data["daily"] == DAILY and data["data_through"] == "2026-10-16"
    # the first requested day, not the first received: the block uses it to tell "no row" from "not requested"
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
    assert token["url"] == TOKEN_URI and token["timeout"] == 20                 # refresh happens in memory only
    assert token["data"] == {"grant_type": "refresh_token", "refresh_token": REFRESH,
                             "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET}
    assert token["headers"] is None and token["params"] is None               # secrets only in the form body
    for call in google.calls[1:]:
        assert call["headers"] == {"Authorization": f"Bearer {ACCESS}"} and call["timeout"] == 20
        assert not any(s in call["url"] + json.dumps(call["params"]) for s in SECRETS), call["part"]
    # the channel title and handle come with the same request as the counters: the quota does not grow
    assert google.of("channel")["params"] == {"part": "snippet,statistics,contentDetails", "mine": "true"}
    assert google.of("playlist")["params"] == {"part": "contentDetails", "playlistId": UPLOADS, "maxResults": 50}
    assert google.of("videos")["params"] == {"part": "snippet,statistics,status", "id": ",".join(PLAYLIST_IDS)}
    a = google.of("analytics")["params"]
    assert {k: a[k] for k in ("ids", "metrics", "dimensions", "sort")} == {
        "ids": "channel==MINE", "metrics": "views,estimatedMinutesWatched,subscribersGained,subscribersLost",
        "dimensions": "day", "sort": "day"}
    assert date.fromisoformat(a["endDate"]) in (before, after)
    # 186 days up to today: window 90 and the same previous window up to data_through, plus 6 days for the
    # Analytics lag; one request, a row per day
    assert date.fromisoformat(a["endDate"]) - date.fromisoformat(a["startDate"]) == timedelta(days=185)
    assert "maxResults" not in a                 # the daily report is not split into pages


def test_creds_file_is_left_untouched(tmp_path, monkeypatch, capsys):
    _setup(tmp_path, monkeypatch, FakeGoogle())
    path = tmp_path / "youtube.json"
    raw, mtime = path.read_bytes(), path.stat().st_mtime_ns
    _snap(tmp_path, capsys)
    assert path.read_bytes() == raw and path.stat().st_mtime_ns == mtime and list(tmp_path.iterdir()) == [path]


def test_collector_accepts_exactly_the_runner_arguments(tmp_path, monkeypatch, capsys):
    """The collector accepts as is the arguments the runner builds from the config (socialdash/jobs.py)."""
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
    # macOS and Linux often have no bare python, and on Windows it is the global Python without requests
    venv = r".venv\Scripts\python.exe" if os.name == "nt" else ".venv/bin/python"
    assert yt.VENV_PYTHON == venv and f"{venv} -m pip install -r requirements.txt" in err


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])   # Notepad's "UTF-8 with BOM", PowerShell 5.1
def test_creds_saved_with_bom_or_utf16_are_read(tmp_path, encoding):
    path = tmp_path / "youtube.json"
    path.write_text(json.dumps(CREDS), encoding=encoding)
    assert yt.load_creds(str(path)) == CREDS


@pytest.mark.parametrize("field", ["refresh_token", "client_id", "client_secret", "token_uri"])
def test_missing_cred_field_exits_1_naming_only_the_field(tmp_path, monkeypatch, capsys, field):
    google = _setup(tmp_path, monkeypatch, FakeGoogle(), creds={k: v for k, v in CREDS.items() if k != field})
    code, out, err = _run(tmp_path, capsys)
    assert (code, out, err.strip()) == (1, "", f"youtube.json: missing field {field}") and google.calls == []


def test_empty_or_non_string_cred_fields_count_as_missing(tmp_path, monkeypatch, capsys):
    google = _setup(tmp_path, monkeypatch, FakeGoogle(), creds={**CREDS, "refresh_token": "", "client_secret": 7})
    code, out, err = _run(tmp_path, capsys)
    assert (code, out, err.strip()) == (1, "", "youtube.json: missing fields: refresh_token, client_secret")
    assert google.calls == []


@pytest.mark.parametrize("content, problem", [
    (None, "FileNotFoundError — scripts/youtube_login.py creates this file"),
    ('{"client_secret": "' + CLIENT_SECRET + '", ', "JSONDecodeError"),     # the error text would quote the key
    ("[]", "not a JSON object"),
])
def test_missing_or_broken_creds_file_exits_1(tmp_path, monkeypatch, capsys, content, problem):
    google = _setup(tmp_path, monkeypatch, FakeGoogle())
    path = tmp_path / "private" / "broken.json"
    path.parent.mkdir()
    if content is not None:
        path.write_text(content, encoding="utf-8")
    code, out, err = _run(tmp_path, capsys, argv=["--creds", str(path)])
    # only the file name: the full path would show the user name in status.json and on the page
    assert (code, out, err.strip()) == (1, "", f"broken.json: {problem}") and google.calls == []


def test_refresh_failure_exits_1_with_short_error_code_and_relogin_hint(tmp_path, monkeypatch, capsys):
    google = _setup(tmp_path, monkeypatch, FakeGoogle(answers={"token": Resp(
        {"error": "invalid_grant", "error_description": "Token has been expired or revoked."}, 400)}))
    code, out, err = _run(tmp_path, capsys)
    assert (code, out) == (1, "") and err.startswith("token: refresh HTTP 400: invalid_grant")
    assert f"{yt.VENV_PYTHON} scripts/youtube_login.py --client" in err and "Token has been" not in err
    assert run.scrub(err.encode("utf-8")) == err.strip()                   # the hint reaches status.json intact
    assert [c["part"] for c in google.calls] == ["token"]                    # no access token, no further requests


@pytest.mark.parametrize("payload", [
    {"error": f"bad {CLIENT_SECRET}", "error_description": REFRESH},          # not a short code: not printed
    {"error": {"message": REFRESH}},
    {"error": "x" * 41},
    {"error_description": CLIENT_SECRET},
    ValueError("not JSON"),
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


@pytest.mark.parametrize("payload", [{"token_type": "Bearer"}, {"access_token": ""}, ["x"], ValueError("not JSON")])
def test_refresh_without_access_token_exits_1(tmp_path, monkeypatch, capsys, payload):
    _setup(tmp_path, monkeypatch, FakeGoogle(answers={"token": Resp(payload)}))
    code, out, err = _run(tmp_path, capsys)
    assert (code, out, err.strip()) == (1, "", "token: missing field access_token")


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
    assert snap["errors"] == {"channel": "ReadTimeout", "videos": "missing uploads playlist"}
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
    assert err.strip() == "channel: ReadTimeout; videos: missing uploads playlist; analytics: ReadTimeout"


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
    assert snap["errors"] == {"channel": "missing fields: title, subscriberCount",
                              "videos": "missing fields: publishedAt, viewCount; videos missing from the response: 1 of 3",
                              "analytics": "missing field columnHeaders"}
    assert snap["data"] == {**NO_PARTS, "views_total": 1540, "videos": [
        {"id": "fixtureVid3", "published_at": "2026-10-17T09:00:00Z", "title": "t", "views": None},
        {"id": "fixtureVid2", "published_at": None, "title": "t2", "views": 5}]}


@pytest.mark.parametrize("snippet, title, custom_url", [
    ({"title": "  " + "é" * 120 + " "}, "é" * 100, None),        # no handle is not an error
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
    ({"items": []}, {"channel": "the account has no channel", "videos": "missing uploads playlist"}, None),
    ({"error": "no items"}, {"channel": "missing field items", "videos": "missing uploads playlist"}, None),
    ({"items": [{"snippet": {"title": CHANNEL_TITLE}, "statistics": {"subscriberCount": "24", "viewCount": "1540"}}]},
     {"videos": "missing uploads playlist"}, 24),
])
def test_channel_without_items_or_uploads(tmp_path, monkeypatch, capsys, channel, errors, subscribers):
    _setup(tmp_path, monkeypatch, FakeGoogle(answers={"channel": channel}))
    snap = _snap(tmp_path, capsys)
    assert snap["errors"] == errors and snap["data"]["subscribers"] == subscribers
    assert snap["data"]["videos"] is None and snap["data"]["daily"] == DAILY


# under the owner's OAuth the uploads playlist also returns private, scheduled and unlisted videos
MIXED_IDS = ["fixtureVid6", "fixtureVid5", "fixtureVid4", "fixtureVid3", "fixtureVid2"]
MIXED_ITEMS = [
    {"id": "fixtureVid6", "snippet": {"publishedAt": "2026-10-19T08:00:00Z", "title": "Private video"},
     "statistics": {"viewCount": "0"}, "status": _status("private")},
    {"id": "fixtureVid5", "snippet": {"publishedAt": "2026-10-18T08:00:00Z", "title": "Scheduled"},
     "statistics": {"viewCount": "0"}, "status": _status("private", publishAt="2026-10-25T09:00:00Z")},
    {"id": "fixtureVid4", "snippet": {"publishedAt": "2026-10-18T07:00:00Z", "title": "Unlisted"},
     "statistics": {"viewCount": "3"}, "status": _status("unlisted")},
    VIDEO_ITEMS[1], VIDEO_ITEMS[2],
]
MIXED = {"playlist": {"items": [{"contentDetails": {"videoId": vid}} for vid in MIXED_IDS]},
         "videos": {"items": MIXED_ITEMS}}


def test_only_public_videos_reach_snapshot(tmp_path, monkeypatch, capsys):
    google = _setup(tmp_path, monkeypatch, FakeGoogle(answers=MIXED))
    snap = _snap(tmp_path, capsys)
    assert snap["errors"] == {} and snap["data"]["videos"] == VIDEOS[:2]       # no private, scheduled or unlisted
    assert all(set(row) == {"id", "published_at", "title", "views"} for row in snap["data"]["videos"])
    assert "privacyStatus" not in json.dumps(snap)                            # status is not written to the snapshot
    assert google.of("videos")["params"]["part"].split(",") == ["snippet", "statistics", "status"]


def test_no_public_videos_is_an_empty_list(tmp_path, monkeypatch, capsys):
    _setup(tmp_path, monkeypatch, FakeGoogle(answers={**MIXED, "videos": {"items": MIXED_ITEMS[:3]}}))
    snap = _snap(tmp_path, capsys)
    assert snap["data"]["videos"] == [] and snap["errors"] == {"videos": "videos missing from the response: 2 of 5"}


@pytest.mark.parametrize("status", ["absent", {}, {"uploadStatus": "processed"}, {"privacyStatus": ""},
                                    {"privacyStatus": 1}, "public"])
def test_video_without_privacy_status_goes_to_errors_and_is_left_out(tmp_path, monkeypatch, capsys, status):
    first = {k: v for k, v in VIDEO_ITEMS[1].items() if k != "status"}
    if status != "absent":
        first["status"] = status
    _setup(tmp_path, monkeypatch, FakeGoogle(answers={"videos": {"items": [first, VIDEO_ITEMS[2], VIDEO_ITEMS[0]]}}))
    snap = _snap(tmp_path, capsys)
    assert snap["data"]["videos"] == VIDEOS[1:]
    assert snap["errors"] == {"videos": "videos without status.privacyStatus: 1"}


def test_video_problems_join_into_one_errors_entry(tmp_path, monkeypatch, capsys):
    items = [{**VIDEO_ITEMS[1], "statistics": {}}, {k: v for k, v in VIDEO_ITEMS[2].items() if k != "status"}]
    _setup(tmp_path, monkeypatch, FakeGoogle(answers={"videos": {"items": items}}))
    snap = _snap(tmp_path, capsys)
    assert snap["errors"] == {"videos": "missing field viewCount; videos missing from the response: 1 of 3; "
                                        "videos without status.privacyStatus: 1"}
    assert snap["data"]["videos"] == [{**VIDEOS[0], "views": None}]


def test_days_since_post_counts_last_public_not_fresher_private(tmp_path, monkeypatch, capsys):
    _setup(tmp_path, monkeypatch, FakeGoogle(answers=MIXED))
    data = _snap(tmp_path, capsys)["data"]
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "youtube", NOW.isoformat(), data)
    c = youtube.card(ctx, youtube.followers_daily(ctx))
    assert c["days_since_post"] == 2                     # public 17 Oct; the private video of 19 Oct would give 0
    assert c["handle"] == CUSTOM_URL                     # the collector's snapshot reaches the card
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
    assert snap["errors"] == {"videos": "missing field items"} and snap["data"]["videos"] is None
    assert "videos" not in [c["part"] for c in google.calls]


LONG = {"refresh_token": "1//R" + "q" * 200, "client_secret": "cs-S" + "q" * 200,   # ≥ 200 characters,
        "access_token": "tok-A" + "q" * 200}                                         # matching no secret_scan pattern


def _long_creds_google(fail) -> tuple[dict, FakeGoogle]:
    creds = {**CREDS, "refresh_token": LONG["refresh_token"], "client_secret": LONG["client_secret"]}
    return creds, FakeGoogle(fail=fail, answers={"token": {"access_token": LONG["access_token"]}})


@pytest.mark.parametrize("which", list(LONG))
@pytest.mark.parametrize("pad", [0, 150, 170, 176])     # after the cut at 200, 180, 30, 10, 4 characters of the secret remain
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
    assert err.strip() == ("channel: HTTPError HTTP 400: bad ***; videos: missing uploads playlist; "
                           "analytics: HTTPError HTTP 401: bad ***")


def test_request_timeout_shrinks_to_what_is_left_of_budget(tmp_path, monkeypatch, capsys):
    # requests start at 0, 37, 74 and 111 s: the fourth has 9 s of 120 left; by Analytics (148 s) the budget is spent
    google = _setup(tmp_path, monkeypatch, FakeGoogle(clock=Clock(), tick=37))
    snap = _snap(tmp_path, capsys)
    assert [c["timeout"] for c in google.calls] == [20, 20, 20, 9]
    assert snap["errors"] == {"analytics": NO_TIME} and snap["data"]["videos"] == VIDEOS
    assert snap["data"]["daily"] == {} and snap["data"]["data_through"] is None and snap["data"]["data_from"] is None
    budget = yt.Budget(120)                                  # the same fake clock
    google.clock.now += 119.5
    assert budget.timeout(yt.TIMEOUT) == 1                   # never less than a second


def test_budget_cuts_the_tail_and_still_ships_snapshot(tmp_path, monkeypatch, capsys):
    # every request "takes" 60 s: after the second the 120 s budget is spent, no more requests
    google = _setup(tmp_path, monkeypatch, FakeGoogle(clock=Clock(), tick=60))
    snap = _snap(tmp_path, capsys)
    assert [c["part"] for c in google.calls] == ["token", "channel"]
    assert snap["errors"] == {"videos": NO_TIME, "analytics": NO_TIME} and snap["data"]["subscribers"] == 24


def test_budget_and_request_timeout_fit_runner_limit():
    # a request started in the budget's last second runs up to ≈ 2 × TIMEOUT: a scalar requests timeout applies
    # to connect and read separately. The runner's margin over the job timeout covers interpreter start-up
    job = jobs.BY_KEY["youtube"]
    assert yt.BUDGET + 2 * yt.TIMEOUT <= job.timeout and run.GRACE > 0
    assert yt.NO_TIME == NO_TIME and job.script == "youtube.py"


def test_collector_carries_reference_snippet_verbatim():
    snippet = (COLLECTORS / "common_snippet.md").read_text(encoding="utf-8")
    [code] = re.findall(r"```python\n(.*?)```", snippet, flags=re.S)
    source = (COLLECTORS / "youtube.py").read_text(encoding="utf-8")
    assert "def scrub_error" in code and "def emit" in code and code in source
    # redact and its constants are verbatim copies of the reference too (the second block, "python redact")
    [redact] = re.findall(r"```python redact\n(.*?)```", snippet, flags=re.S)
    assert "def redact" in redact and "SECRET_HEAD = " in redact and redact in source
    assert source.count("def redact") == 1 and source.count("SECRET_HEAD = ") == 1
    assert "googleapiclient" not in source and "google.oauth2" not in source


def test_public_video_behind_ten_private_uploads_is_found(tmp_path, monkeypatch, capsys):
    """The last ten uploads are private, the public video is the eleventh: a page of 50 (the same quota
    unit) sees it, and the card has "days since the last video"."""
    ids = [f"private{i:02d}" for i in range(10)] + ["fixtureVid3"]
    hidden = [{"id": vid, "snippet": {"publishedAt": "2026-10-18T09:00:00Z", "title": "private"},
               "statistics": {"viewCount": "0"}, "status": _status("private")} for vid in ids[:10]]

    class Uploads(FakeGoogle):
        def get(self, url, params=None, headers=None, timeout=None):
            resp = super().get(url, params=params, headers=headers, timeout=timeout)
            if PARTS[url] == "playlist":                     # as the API: at most maxResults items
                resp = Resp({"items": [{"contentDetails": {"videoId": vid}} for vid in ids[:params["maxResults"]]]})
            return resp

    _setup(tmp_path, monkeypatch, Uploads(answers={"videos": {"items": hidden + [VIDEO_ITEMS[1]]}}))
    snap = _snap(tmp_path, capsys)
    assert [v["id"] for v in snap["data"]["videos"]] == ["fixtureVid3"] and snap["errors"] == {}


def test_card_views_mode_ends_at_data_through_and_merges_snapshots(ctx_yt):
    v = youtube.card(ctx_yt, youtube.followers_daily(ctx_yt))["views"]
    assert v["end"] == "2026-10-16" and v["days"] == [["2026-10-15", 20], ["2026-10-16", 20]]   # Analytics days are complete
    assert v["total"]["7"] == 140 and v["change"]["7"] == 1.0        # 10–16 Oct at 20 vs 3–9 Oct at 10
    assert min(youtube.views_daily(ctx_yt)) == "2026-09-11"          # 11 Sep is only in the earlier snapshot


def test_card_views_mode_without_report_ends_at_last_merged_day(ctx_yt):
    (ctx_yt.data_dir / "youtube.jsonl").unlink()
    week = {f"2026-10-{day:02d}": {"views": 1} for day in range(9, 16)}
    append_snapshot(ctx_yt, "youtube", "2026-10-18T17:45:30+00:00",
                    {"subscribers": 24, "daily": week})                     # no data_through: no report
    v = youtube.card(ctx_yt, {})["views"]
    assert v["end"] == "2026-10-15" and v["total"]["7"] == 7
    assert v["total"]["30"] is None and v["total"]["90"] is None           # a one-week series: not a week's sum


# --- window 90: collector -> snapshot -> card ---

QUARTER = date(2026, 7, 19)     # window 90 up to data_through 16 Oct: 19 Jul–16 Oct; the previous one 20 Apr–18 Jul


class Analytics(FakeGoogle):
    """Analytics like the real one: a row for every requested day except the last lag days (the report's
    lag). A day's views are views(day), minutes twice that, +1 subscriber a day."""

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
    """(data, errors) of the snapshot the collector would take at now: collect, without the process clock."""
    return yt.collect(lambda url, params: google.get(url, params=params).json(), [], now)


def _collected(google: FakeGoogle, now: datetime = NOW) -> dict:
    data, errors = _collect(google, now)
    assert errors == {}
    return data


def _old_report(through: str) -> dict:
    """data of an older collector's snapshot: 35 days of Analytics up to through, 10 views a day, no data_from."""
    daily = {day: {"views": 10, "minutes": 20, "gained": 1, "lost": 0} for day in series.date_range(through, 35)}
    return {**{k: v for k, v in NO_PARTS.items() if k != "data_from"}, "daily": daily, "data_through": through}


def test_window_90_from_the_first_full_report(tmp_path):
    """The very first snapshot gives window 90 and "vs previous 90 days": 186 days up to 19 Oct, from 17 Apr;
    Analytics lags 3 days, data through 16 Oct."""
    ctx = _empty_ctx(tmp_path)
    data = _collected(Analytics(views=lambda day: 20 if day >= QUARTER else 10))
    assert (data["data_from"], data["data_through"]) == ("2026-04-17", "2026-10-16")
    append_snapshot(ctx, "youtube", NOW.isoformat(), data)
    c = youtube.card(ctx, youtube.followers_daily(ctx))
    assert c["period"]["90"] == [_net(90), _m("views", 1800), _m("minutes watched", 3600)]
    v = c["views"]
    assert (v["total"]["90"], v["change"]["90"]) == (1800, 1.0)                # 90 × 20 vs 90 × 10
    assert (v["total"]["30"], v["change"]["30"]) == (600, 0.0)
    assert v["spark"][0] == ["2026-07-19", 20] and all(value is not None for _, value in v["spark"])
    assert c["notes"] == ["data through 16 Oct", _young("19 Oct")]   # the Analytics report covered everything: no note on it
    # subscribers come from our only snapshot: the 90-day change appears when it is 90 days old
    assert c["delta"]["90"] is None and c["audience"] == 24


def test_window_90_change_is_none_when_analytics_lags_past_the_margin(tmp_path):
    # data through 10 Oct: the previous 90-day window would start 14 Apr, before the requested 17 Apr
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "youtube", NOW.isoformat(), _collected(Analytics(lag=9)))
    c = youtube.card(ctx, {})
    v = c["views"]
    assert v["total"]["90"] == 900 and v["change"]["90"] is None and v["change"]["30"] == 0.0
    assert c["period"]["90"][1] == _m("views", 900)
    # gained minus lost (+1 a day) runs to the same day as the Analytics windows, not to today
    assert c["period"]["7"][0] == _net(7, "10 Oct") and c["period"]["90"][0] == _net(90, "10 Oct")
    # a snapshot of the current collector: no full report to promise with the next run
    assert c["notes"] == ["data through 10 Oct",
                          "nothing to compare with the previous 90 days: the snapshots hold the Analytics report "
                          "only from 17 Apr"]


def test_old_snapshots_give_none_for_90_until_the_next_collection(ctx_yt):
    c = youtube.card(ctx_yt, youtube.followers_daily(ctx_yt))
    v = c["views"]
    assert c["period"]["90"] == EMPTY_PERIOD and v["total"]["90"] is None
    assert v["change"]["90"] is None and v["change"]["30"] is None and v["change"]["7"] == 1.0
    assert v["spark"][0] == ["2026-07-19", None]              # snapshots have no days before 11 Sep: empty, not 0
    assert OLD_REPORT_NOTE in c["notes"]
    # the next daily run brings 186 days: window 90 is there, no note on the windows
    append_snapshot(ctx_yt, "youtube", NOW.isoformat(), _collected(Analytics()))
    c = youtube.card(dataclasses.replace(ctx_yt), {})            # replace: a Ctx without the snapshot cache
    assert c["views"]["total"]["90"] == 900 and c["period"]["90"][1] == _m("views", 900)
    assert c["notes"] == ["data through 16 Oct"]


@pytest.mark.parametrize("throughs, total", [
    (("2026-08-07", "2026-09-11", "2026-10-16"), 900),     # 4 Jul–16 Oct in a row: window 90 adds up from old ones
    (("2026-08-01", "2026-09-11", "2026-10-16"), None),    # 28 Jun–1 Aug and a hole on 2–7 Aug: no sum with a gap
])
def test_old_snapshots_in_a_row_add_up_to_window_90(tmp_path, throughs, total):
    ctx = _empty_ctx(tmp_path)
    for n, through in enumerate(throughs):
        append_snapshot(ctx, "youtube", (NOW - timedelta(days=len(throughs) - n)).isoformat(), _old_report(through))
    c = youtube.card(ctx, {})
    assert c["views"]["total"]["90"] == total and c["period"]["90"][1] == _m("views", total)
    assert c["views"]["change"]["90"] is None                   # old snapshots have no previous 90 days
    assert c["notes"][-1].endswith("— the full report comes with the next run")


def test_report_without_rows_still_names_the_requested_start(tmp_path, monkeypatch, capsys):
    # no data for the period: Analytics sends no rows; there is no report, but the requested day is known
    google = _setup(tmp_path, monkeypatch, FakeGoogle(answers={"analytics": {"columnHeaders": HEADERS}}))
    snap = _snap(tmp_path, capsys)
    assert snap["errors"] == {} and snap["data"]["daily"] == {} and snap["data"]["data_through"] is None
    assert snap["data"]["data_from"] == google.of("analytics")["params"]["startDate"]
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "youtube", NOW.isoformat(), snap["data"])
    c = youtube.card(ctx, {})
    assert c["period"] == ALL_EMPTY and c["views"] is None and c["notes"] == []


def test_daily_snapshot_with_full_report_stays_small(tmp_path, monkeypatch, capsys):
    # a snapshot is written once a day: 183 report days with six-digit views stay under 16 KB, so
    # data/youtube.jsonl grows by at most ≈ 6 MB a year
    _setup(tmp_path, monkeypatch, Analytics(views=lambda day: 123456))
    snap = _snap(tmp_path, capsys)
    assert len(snap["data"]["daily"]) == 183
    assert len(json.dumps(snap, ensure_ascii=False).encode("utf-8")) < 16_000


# --- uploads for the 13 weeks of the posting activity chart ---

class LongUploads(FakeGoogle):
    """A long uploads playlist: pages of maxResults with nextPageToken, videos for the requested ids.
    uploads: [(id, publishedAt)], newest first; fail_at: {"playlist" | "videos": the zero-based number of
    this part's request on which the network fails}."""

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
        return Resp({"items": [{"id": vid, "snippet": {"publishedAt": published[vid], "title": "Example video"},
                                "statistics": {"viewCount": "1"}, "status": PUBLIC}
                               for vid in params["id"].split(",")]})

    def pages(self, part: str, key: str) -> list:
        return [c["params"].get(key) for c in self.calls if c["part"] == part]


def _uploads(n: int, every: timedelta) -> list[tuple[str, str]]:
    """n uploads: the first an hour before NOW, each next one every earlier."""
    return [(f"upload{i:03d}", (NOW - timedelta(hours=1) - i * every).strftime("%Y-%m-%dT%H:%M:%SZ"))
            for i in range(n)]


def test_uploads_are_paged_back_past_the_content_window(tmp_path):
    # an upload a day: the last 50 are younger than 97 days, so the second page is fetched; the boundary is on
    # it (upload096 is 96 days back, upload097 already older), no third page needed
    google = LongUploads(_uploads(150, timedelta(days=1)))
    data = _collected(google)
    assert [v["id"] for v in data["videos"]] == [f"upload{i:03d}" for i in range(97)]
    assert google.pages("playlist", "pageToken") == [None, "1"]
    assert [len(ids.split(",")) for ids in google.pages("videos", "id")] == [50, 47]
    # the posting activity chart (13 weeks, from 27 Jul) sees the early weeks too
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "youtube", NOW.isoformat(), data)
    assert min(youtube.post_times(ctx)) < datetime(2026, 7, 27, tzinfo=timezone.utc)


def test_first_page_of_old_uploads_is_enough():
    # an upload every 30 days: the first page has a video older than 97 days, so no more pages,
    # but the first page stays whole: the card knows the last video, even an old one
    google = LongUploads(_uploads(80, timedelta(days=30)))
    data = _collected(google)
    assert len(data["videos"]) == 50 and google.pages("playlist", "pageToken") == [None]


def test_uploads_paging_stops_at_the_cap_and_says_so():
    # three uploads a day: the last 200 are younger than 97 days, the chart's early weeks are incomplete
    google = LongUploads(_uploads(300, timedelta(hours=8)))
    data, errors = _collect(google)
    assert len(data["videos"]) == 200 and google.pages("playlist", "pageToken") == [None, "1", "2", "3"]
    assert errors == {"videos": "over 200 uploads in 97 days: the early weeks of video posting activity are incomplete"}


@pytest.mark.parametrize("fail_at, problem", [
    ({"playlist": 1}, "uploads after the first 50: ReadTimeout"),
    ({"videos": 1}, "videos missing from the response: 47 of 97; ReadTimeout"),
])
def test_later_upload_page_failure_keeps_the_first(fail_at, problem):
    data, errors = _collect(LongUploads(_uploads(150, timedelta(days=1)), fail_at=fail_at))
    assert [v["id"] for v in data["videos"]] == [f"upload{i:03d}" for i in range(50)]
    assert errors == {"videos": problem}
