# tests/test_bluesky.py
"""Bluesky: the collector on a stub of the public API (the answers have the live shape, the data is invented) and
the block on snapshots."""
import json
import re
import sys
import types
from datetime import datetime, timedelta, timezone

import pytest

import render
from conftest import COLLECTORS, FIXTURES, NOW, append_snapshot, load_collector, make_config, make_ctx
from socialdash import blocks, jobs
from socialdash.blocks import WINDOWS, bluesky

bs = load_collector("bluesky")

HANDLE = "you.example.org"
ARGV = ["--handle", HANDLE]
DID = "did:plc:examplexamplexamplexampl"
NOT_FOUND = {"error": "InvalidRequest", "message": "Profile not found"}


# --- collector ---

class Resp:
    def __init__(self, payload, status=200):
        self.payload, self.status_code = payload, status

    def json(self):
        return self.payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise HTTPError(self)


class HTTPError(Exception):
    def __init__(self, resp):
        super().__init__(f"{resp.status_code} Client Error: for url: https://public.api.bsky.app/secret-url")
        self.response = resp


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now


def _ago(days: float) -> str:
    """API time `days` days before the real now: the collector counts its window from the clock."""
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _item(n: int, days: float, text="Example post", likes=3, **post) -> dict:
    """A feed item as the live API gives it: the post with its numbers, the text and the author's time inside record."""
    at = _ago(days)
    return {"post": {"uri": f"at://{DID}/app.bsky.feed.post/3example{n:05d}", "cid": "x",
                     "author": {"did": DID, "handle": HANDLE},
                     "record": {"$type": "app.bsky.feed.post", "createdAt": at, "text": text},
                     "bookmarkCount": 9, "replyCount": 1, "repostCount": 2, "likeCount": likes, "quoteCount": 0,
                     "indexedAt": at, **post}}


def _repost(n: int, days: float) -> dict:
    """Someone else's post in the account's feed: an old post reposted `days` days ago."""
    return {**_item(n, 400, text="SOMEONE_ELSE", likes=99999),
            "reason": {"$type": "app.bsky.feed.defs#reasonRepost", "by": {"did": DID}, "indexedAt": _ago(days)}}


PROFILE = {"did": DID, "handle": HANDLE, "displayName": "Example", "followersCount": 310, "followsCount": 5,
           "postsCount": 42}


class FakeBluesky:
    """requests without a network. pages: the feed pages in order (the cursor is the number of the next one);
    profile, feed: a Resp or an exception instead of the usual answer; tick: "seconds" per request."""

    def __init__(self, pages=(), profile=None, feed=None, clock=None, tick=0.0):
        self.pages, self.profile, self.feed = list(pages) or [[]], profile, feed
        self.clock, self.tick, self.calls = clock, tick, []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append({"url": url, "params": params, "headers": headers, "timeout": timeout})
        if self.clock:
            self.clock.now += self.tick
        is_profile = url.endswith("/app.bsky.actor.getProfile")
        assert is_profile or url.endswith("/app.bsky.feed.getAuthorFeed"), url
        answer = self.profile if is_profile else self.feed
        if isinstance(answer, Exception):
            raise answer
        if answer is not None:
            return answer
        if is_profile:
            return Resp(PROFILE)
        at = int(params.get("cursor") or 0)
        return Resp({"feed": self.pages[at], **({"cursor": str(at + 1)} if at + 1 < len(self.pages) else {})})


def _run(monkeypatch, capsys, api, argv=ARGV) -> tuple[int, str, str]:
    monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(get=api.get))
    if api.clock:
        monkeypatch.setattr(bs, "time", api.clock)
    code = bs.main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def _snap(monkeypatch, capsys, api, argv=ARGV) -> dict:
    code, out, _ = _run(monkeypatch, capsys, api, argv)
    assert code == 0 and out.count("\n") == 1
    return json.loads(out)


def test_snapshot_has_own_posts_only(monkeypatch, capsys):
    api = FakeBluesky([[_item(2, 1, text="Two\nlines  here " + "x" * 90), _repost(9, 2), _item(1, 5)]])
    snap = _snap(monkeypatch, capsys, api)
    assert (snap["v"], snap["source"], snap["errors"]) == (1, "bluesky", {})
    data = snap["data"]
    assert (data["handle"], data["followers"]) == (HANDLE, 310) and [p["id"] for p in data["posts"]] == [
        "3example00002", "3example00001"]
    post = data["posts"][0]
    assert post["text"] == ("Two lines here " + "x" * 90)[:80] and "SOMEONE_ELSE" not in json.dumps(snap)
    assert post["url"] == f"https://bsky.app/profile/{DID}/post/3example00002"
    assert {k: post[k] for k in ("likes", "replies", "reposts", "quotes")} == {
        "likes": 3, "replies": 1, "reposts": 2, "quotes": 0}
    assert [c["params"] for c in api.calls] == [
        {"actor": HANDLE}, {"actor": HANDLE, "filter": "posts_no_replies", "limit": 100}]
    assert all(c["headers"] == {"User-Agent": "social-dashboard/0.1", "Accept": "application/json"}
               and c["timeout"] == 15 for c in api.calls)


def test_paging_stops_at_the_first_item_older_than_the_window(monkeypatch, capsys):
    pages = [[_item(i, i) for i in range(12)], [_repost(50, 40)], [_item(20, 90), _repost(51, 92)], [_item(30, 95)]]
    api = FakeBluesky(pages)
    posts = _snap(monkeypatch, capsys, api)["data"]["posts"]
    assert len(api.calls) == 1 + 3                        # the fourth page is never asked for
    assert len(posts) == 13 and posts[-1]["id"] == "3example00020"      # a page of reposts only is no end


def test_latest_posts_come_at_any_age(monkeypatch, capsys):
    """An account after a long pause: no posts in the window, and the page still shows the latest ones."""
    api = FakeBluesky([[_item(i, 200 + i) for i in range(30)], [_item(99, 900)]])
    posts = _snap(monkeypatch, capsys, api)["data"]["posts"]
    assert [p["id"] for p in posts] == [f"3example{i:05d}" for i in range(10)] and len(api.calls) == 2


def test_time_is_the_earlier_of_the_authors_and_the_servers(monkeypatch, capsys):
    future = _item(1, 1)
    future["post"]["record"]["createdAt"] = _ago(-300)
    imported = _item(2, 2)
    imported["post"]["record"]["createdAt"] = _ago(60)
    odd = _item(3, 3)
    odd["post"]["record"]["createdAt"] = "last week"
    posts = _snap(monkeypatch, capsys, FakeBluesky([[future, odd, imported]]))["data"]["posts"]
    days = [round((datetime.now(timezone.utc) - datetime.fromisoformat(p["timestamp"])).total_seconds() / 86400) for p in posts]
    assert days == [1, 3, 60]


@pytest.mark.parametrize("breakage, problem", [
    ({"likeCount": None}, "missing field likeCount"),
    ({"quoteCount": True}, "missing field quoteCount"),
    ({"uri": "https://example.org/post/1"}, "post without an address"),
    ({"indexedAt": None, "record": {"text": "x"}}, "post without a time"),
])
def test_format_change_fails_the_list_instead_of_silent_zeros(monkeypatch, capsys, breakage, problem):
    snap = _snap(monkeypatch, capsys, FakeBluesky([[_item(1, 1), _item(2, 2, **breakage)]]))
    assert snap["errors"] == {"posts": problem}
    assert "posts" not in snap["data"] and snap["data"]["followers"] == 310      # unknown, not "no posts"


def test_repost_without_time_and_answer_without_feed_fail_the_list(monkeypatch, capsys):
    broken = _repost(1, 1)
    del broken["reason"]["indexedAt"]
    assert _snap(monkeypatch, capsys, FakeBluesky([[broken]]))["errors"] == {"posts": "repost without a time"}
    assert _snap(monkeypatch, capsys, FakeBluesky(feed=Resp({"items": []})))["errors"] == {"posts": "missing field feed"}


def test_no_posts_is_data_not_a_gap(monkeypatch, capsys):
    snap = _snap(monkeypatch, capsys, FakeBluesky())
    assert snap["data"]["posts"] == [] and snap["errors"] == {}


def test_too_many_pages_fail_the_list_instead_of_cutting_it(monkeypatch, capsys):
    snap = _snap(monkeypatch, capsys, FakeBluesky([[_item(i, 1)] for i in range(bs.MAX_PAGES + 1)]))
    assert snap["errors"] == {"posts": bs.TOO_MANY} and "more than 5000 posts and reposts in 91 days" in bs.TOO_MANY


def test_profile_without_followers_is_an_error_and_posts_stay(monkeypatch, capsys):
    snap = _snap(monkeypatch, capsys, FakeBluesky([[_item(1, 1)]], profile=Resp({"handle": HANDLE})))
    assert snap["errors"] == {"profile": "missing field followersCount"}
    assert snap["data"]["followers"] is None and len(snap["data"]["posts"]) == 1


def test_handle_without_a_confirmed_domain_stays_as_typed(monkeypatch, capsys):
    """The API answers handle.invalid when the account's domain no longer confirms it."""
    snap = _snap(monkeypatch, capsys, FakeBluesky(profile=Resp({**PROFILE, "handle": "handle.invalid"})))
    assert snap["data"]["handle"] == HANDLE


def test_unknown_handle_exits_1_naming_it(monkeypatch, capsys):
    gone = Resp(NOT_FOUND, 400)
    code, out, err = _run(monkeypatch, capsys, FakeBluesky(profile=gone, feed=gone))
    assert (code, out) == (1, "")
    assert err.strip() == f"profile: no such account: {HANDLE}; posts: no such account: {HANDLE}"


def test_error_texts_name_the_reason_without_the_address(monkeypatch, capsys):
    """Bluesky puts its text next to the error name, not into error.message; str(e) with the URL is never printed."""
    closed = Resp({"error": "AccountDeactivated", "message": "Account is deactivated"}, 400)
    api = FakeBluesky([[_item(1, 1)]], profile=closed)
    assert _snap(monkeypatch, capsys, api)["errors"] == {"profile": "HTTPError HTTP 400: Account is deactivated"}
    for answer, text in ((Resp(None, 502), "HTTPError HTTP 502: "), (Resp(["x"], 429), "HTTPError HTTP 429: "),
                         (ConnectionError("https://public.api.bsky.app/secret-url"), "ConnectionError")):
        errors = _snap(monkeypatch, capsys, FakeBluesky(feed=answer))["errors"]
        assert errors == {"posts": text} and "secret-url" not in json.dumps(errors)


@pytest.mark.parametrize("typed", [f"@{HANDLE}", f" {HANDLE.upper()} ", f"https://bsky.app/profile/{HANDLE}/"])
def test_handle_is_accepted_the_way_people_copy_it(monkeypatch, capsys, typed):
    api = FakeBluesky()
    assert _snap(monkeypatch, capsys, api, ["--handle", typed])["data"]["handle"] == HANDLE
    assert {c["params"]["actor"] for c in api.calls} == {HANDLE}


@pytest.mark.parametrize("argv", [[], ["--handle"], ["--handle", "name"], ["--handle", "example_user.bsky.social"],
                                  ["--handle", "../x.y"], ["--handle", ""], [*ARGV, "extra"]])
def test_bad_arguments_exit_2_with_usage_without_requests(monkeypatch, capsys, argv):
    api = FakeBluesky()
    code, out, err = _run(monkeypatch, capsys, api, argv)
    assert (code, out) == (2, "") and api.calls == [] and err.startswith("usage: bluesky.py")


def test_budget_cuts_the_paging_and_still_ships_the_profile(monkeypatch, capsys):
    api = FakeBluesky([[_item(i, 1)] for i in range(9)], clock=Clock(), tick=40.0)
    snap = _snap(monkeypatch, capsys, api)
    assert snap["errors"] == {"posts": "out of time (budget 90 s)"} and snap["data"]["followers"] == 310
    assert [c["timeout"] for c in api.calls] == [15, 15, 10]      # the last one gets what is left of the budget
    assert bs.BUDGET + 2 * bs.TIMEOUT + 20 <= jobs.BY_KEY["bluesky"].timeout


def test_job_passes_the_handle(tmp_path):
    args = jobs.args(jobs.BY_KEY["bluesky"], make_config(tmp_path, {"bluesky": {"handle": "@" + HANDLE}}))
    assert bs.parse_args(args).handle == HANDLE
    assert jobs.missing_settings(jobs.BY_KEY["bluesky"], make_config(tmp_path, {"bluesky": {}})) == ["sources.bluesky.handle"]


def test_window_of_posts_covers_the_page():
    assert bs.POSTS_DAYS >= max(int(w) for w in WINDOWS)


def test_collector_carries_reference_snippet_verbatim():
    snippet = (COLLECTORS / "common_snippet.md").read_text(encoding="utf-8")
    [code] = re.findall(r"```python\n(.*?)```", snippet, flags=re.S)
    source = (COLLECTORS / "bluesky.py").read_text(encoding="utf-8")
    assert "def scrub_error" in code and code in source and "def redact" not in source
    for w in ("write_text", ".write(", "json.dump(", "open("):  # the collector only prints the snapshot
        assert w not in source, w


# --- block ---

@pytest.fixture
def ctx_bs(tmp_path):
    """tests/fixtures/bluesky: two daily snapshots (00:45 local on 18 and 19 Oct), followers 80 -> 83, posts of
    18 Oct, 14 Oct, 30 Sep (no text), 5 Sep and 1 June."""
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "bluesky.jsonl").write_bytes((FIXTURES / "bluesky" / "bluesky.jsonl").read_bytes())
    return make_ctx(tmp_path / "data")


def _empty(tmp_path, **settings):
    (tmp_path / "data").mkdir()
    return make_ctx(tmp_path / "data", sources={"bluesky": settings})


def _card(ctx) -> dict:
    return bluesky.card(ctx, bluesky.followers_daily(ctx))


def _values(card, w) -> dict:
    return {m["label"]: m["value"] for m in card["period"][w]}


def test_card_values(ctx_bs):
    c = _card(ctx_bs)
    assert (c["title"], c["handle"], c["audience"], c["views"]) == ("Bluesky", "@you.example.org", 83, None)
    assert list(c["period"]) == list(WINDOWS) and c["captured_at"] == "2026-10-18T17:45:55+00:00"
    # the numbers of the posts published in the window, from the latest snapshot; reposts with quotes
    assert _values(c, "7") == {"growth": None, "posts": 2, "likes": 17, "replies": 3, "reposts": 4}
    assert _values(c, "30") == {"growth": None, "posts": 3, "likes": 37, "replies": 8, "reposts": 8}
    assert _values(c, "90") == {"growth": None, "posts": 4, "likes": 44, "replies": 8, "reposts": 9}
    assert c["days_since_post"] == 1 and c["streak"] == 1 and c["notes"] == []
    assert [c["period"][w][0]["hint"][-17:] for w in WINDOWS] == ["appears in 6 days", "ppears in 29 days", "ppears in 89 days"]


def test_growth_covers_the_window_and_a_gap_is_named(tmp_path):
    ctx = _empty(tmp_path, handle=HANDLE)
    for day, followers in (("2026-09-18", 50), ("2026-10-11", 70), ("2026-10-18", 83)):   # local 19 Sep, 12 and 19 Oct
        append_snapshot(ctx, "bluesky", f"{day}T17:45:00+00:00", {"handle": HANDLE, "followers": followers, "posts": []})
    c = _card(ctx)
    assert c["delta"] == {"7": 13, "30": 33, "90": None}
    assert _values(c, "7") == {"growth": 13, "posts": 0, "likes": 0, "replies": 0, "reposts": 0}   # a live "no posts"
    tomorrow = {"now": NOW + timedelta(days=1), "sources": {"bluesky": {"handle": HANDLE}}}
    assert _card(make_ctx(ctx.data_dir, **tomorrow))["delta"]["7"] == 13      # no snapshot today yet: ends yesterday
    append_snapshot(ctx, "bluesky", "2026-10-19T17:45:00+00:00", {"handle": HANDLE, "followers": 84, "posts": []})
    assert _card(make_ctx(ctx.data_dir, **tomorrow))["period"]["7"][0] == {"label": "growth", "value": None, "hint": "no snapshot on 13 Oct"}


def test_failed_list_is_taken_from_a_fresh_earlier_snapshot_only(ctx_bs):
    append_snapshot(ctx_bs, "bluesky", "2026-10-19T12:00:00+00:00", {"handle": HANDLE, "followers": 90}, {"posts": "x"})
    c = _card(ctx_bs)
    assert c["audience"] == 90 and _values(c, "7")["posts"] == 2
    old = make_ctx(ctx_bs.data_dir, now=NOW + timedelta(days=3))
    assert bluesky.recent_posts(old) == blocks.no_posts() and bluesky.post_times(old) is None
    assert _values(_card(old), "7") == {"growth": None, "posts": None, "likes": None, "replies": None, "reposts": None}


def test_unknown_number_is_not_undercounted(tmp_path):
    ctx = _empty(tmp_path, handle=HANDLE)
    rows = [{"id": "1", "timestamp": "2026-10-18T05:00:00+00:00", "likes": 5, "replies": None, "reposts": 1, "quotes": 1},
            {"id": "2", "timestamp": "2026-10-17T05:00:00+00:00", "likes": 2, "replies": 4, "reposts": 0, "quotes": 0},
            {"id": "3", "timestamp": "yesterday", "likes": 100}, "junk"]
    append_snapshot(ctx, "bluesky", "2026-10-18T17:45:00+00:00", {"followers": "many", "posts": rows})
    c = _card(ctx)
    assert c["audience"] is None and _values(c, "7") == {"growth": None, "posts": 2, "likes": 7, "replies": None, "reposts": 2}


def test_recent_posts(ctx_bs):
    posts = bluesky.recent_posts(ctx_bs)
    assert [p["date"][:10] for p in posts] == ["2026-10-18", "2026-10-14", "2026-09-30", "2026-09-05", "2026-06-01"]
    assert posts[0]["text"] == "Example post 4" and posts[2]["text"] == ""
    assert posts[0]["url"] == f"https://bsky.app/profile/{DID}/post/3example00004"
    assert posts[1]["metrics"] == [{"label": "likes", "value": 12, "hint": None}, {"label": "replies", "value": 2, "hint": None},
                                   {"label": "reposts", "value": 4, "hint": None}]


def test_link_is_https_only(tmp_path):
    ctx = _empty(tmp_path, handle=HANDLE)
    append_snapshot(ctx, "bluesky", "2026-10-18T17:45:00+00:00",
                    {"posts": [{"id": "1", "timestamp": "2026-10-18T05:00:00+00:00", "url": "javascript:alert(1)"}]})
    assert bluesky.recent_posts(ctx)[0]["url"] is None


def test_no_snapshots_means_unknown_not_zero(tmp_path):
    ctx = _empty(tmp_path, handle="@" + HANDLE)
    c = _card(ctx)
    assert (c["handle"], c["audience"], c["days_since_post"], c["captured_at"]) == ("@" + HANDLE, None, None, None)
    assert set(_values(c, "90").values()) == {None} and bluesky.recent_posts(ctx) == blocks.no_posts()


def test_build_wires_bluesky_card_posts_health_and_weeks(ctx_all):
    data = render.build(ctx_all)
    assert "error" not in data["cards"]["bluesky"] and data["cards"]["bluesky"]["cadence"] == "daily"
    assert len(data["posts"]["bluesky"]) == 5 and data["colors"]["bluesky"] == render.COLORS["bluesky"]
    assert sum(data["overview"]["content_weeks"]["series"]["bluesky"]) == 4
    [row] = [r for r in data["health"] if r["key"] == "bluesky"]
    assert row["status"] == "ok" and row["title"] == "Bluesky"
