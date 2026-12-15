# tests/test_linkedin.py
import json
import os
import re
import subprocess
import sys
import types
from datetime import datetime, timedelta, timezone

import pytest

import render
from conftest import COLLECTORS, NOW, append_snapshot, load_collector, make_config, make_ctx
from socialdash import blocks, jobs
from socialdash.blocks import linkedin, telegram

li = load_collector("linkedin")


def test_pick_profile_drops_pii():
    item = {"followerCount": 812, "connectionsCount": 500, "emails": ["x@y.z"], "firstName": "A", "about": "..."}
    assert li.pick_profile(item) == {"followers": 812, "connections": 500}

def test_pick_post_flattens_reactions():
    item = {"postedAt": {"date": "2026-10-10T10:00:00Z"}, "content": "Hello " * 30,
            "engagement": {"reactions": [{"type": "LIKE", "count": 5}, {"type": "EMPATHY", "count": 2}], "comments": 3}}
    p = li.pick_post(item)
    assert p["reactions"] == 7 and p["comments"] == 3 and len(p["text"]) <= 80

def test_card_falls_back_to_connections(ctx_li_no_followers):
    c = linkedin.card(ctx_li_no_followers, {})
    assert c["audience"] == 500 and any("connections" in n for n in c["notes"])


# --- pure functions of the collector ---

def test_pick_profile_is_exactly_two_counters_even_when_missing():
    assert li.pick_profile({"followerCount": 0}) == {"followers": 0, "connections": None}
    assert li.pick_profile({"followerCount": "812", "connectionsCount": True}) == {"followers": None,
                                                                                 "connections": None}
    assert li.pick_profile({}) == {"followers": None, "connections": None}


QUOTE_ITEM = {   # a quote post: your own comment on top, the quoted post of someone else in the nested repost
    "type": "post", "id": "7000000000000000003", "linkedinUrl": "https://www.linkedin.com/posts/example-person_x",
    "content": "  My comment on someone else's post  ",
    "author": {"publicIdentifier": "example-person", "name": "SECRET_OWN_NAME",
               "linkedinUrl": "https://www.linkedin.com/in/example-person"},
    "postedAt": {"timestamp": 1791534600000, "date": "2026-10-09T08:30:00.000Z", "postedAgoShort": "10d"},
    "postImages": [{"url": "https://media.licdn.com/SECRET_IMAGE"}],
    "engagement": {"likes": 4, "comments": 1, "shares": 0, "reactions": [{"type": "LIKE", "count": 4}]},
    "repost": {"id": "6999999999999999999", "content": "SECRET_QUOTED_TEXT",
               "author": {"publicIdentifier": "someone-else", "name": "SECRET_QUOTED_AUTHOR",
                          "linkedinUrl": "https://www.linkedin.com/in/someone-else"},
               "engagement": {"likes": 900, "comments": 80}},
}


def test_pick_post_keeps_only_own_text_and_counters():
    p = li.pick_post(QUOTE_ITEM)
    assert p == {"date": "2026-10-09T08:30:00+00:00", "text": "My comment on someone else's post",
                 "reactions": 4, "comments": 1}
    assert "SECRET" not in json.dumps(p, ensure_ascii=False) and "linkedin.com" not in json.dumps(p)


@pytest.mark.parametrize("engagement, reactions", [
    ({"likes": 9, "reactions": []}, 9),                                 # no breakdown by type: likes
    ({"likes": 9}, 9),
    ({"likes": 9, "reactions": [{"type": "LIKE"}, "x", {"count": True}]}, 9),
    ({"likes": 9, "reactions": [{"type": "LIKE", "count": 2}, {"type": "PRAISE", "count": "5"}]}, 2),
    ({"reactions": [{"type": "LIKE", "actor": {"name": "SECRET_REACTOR"}, "count": 3}]}, 3),
    ({"comments": 1}, None),
    ({}, None),
])
def test_pick_post_reactions_sum_or_likes(engagement, reactions):
    p = li.pick_post({"postedAt": {"date": "2026-10-10T10:00:00Z"}, "content": "t", "engagement": engagement})
    assert p["reactions"] == reactions and "SECRET" not in json.dumps(p)


@pytest.mark.parametrize("posted_at, date", [
    ({"date": "2026-10-10T10:00:00Z"}, "2026-10-10T10:00:00+00:00"),
    ({"date": "2026-10-10T17:00:00.493+07:00"}, "2026-10-10T10:00:00+00:00"),
    ({"date": "2026-10-10T10:00:00"}, "2026-10-10T10:00:00+00:00"),       # no time zone: UTC
    ({"timestamp": 1791626400000}, "2026-10-10T10:00:00+00:00"),          # only ms epoch -> ISO
    ({"date": "yesterday", "timestamp": 1791626400000}, "2026-10-10T10:00:00+00:00"),
    ("2026-10-10T10:00:00Z", "2026-10-10T10:00:00+00:00"),
    ({"date": "yesterday"}, None),
    ({"timestamp": True}, None),
    ({"timestamp": 10 ** 20}, None),
    ({"date": "9999-12-31T23:59:59-23:59"}, None),
    (None, None),
])
def test_pick_post_date_is_iso_utc(posted_at, date):
    assert li.pick_post({"postedAt": posted_at})["date"] == date


def test_pick_post_without_content_has_empty_text():
    assert li.pick_post({"content": None})["text"] == "" and li.pick_post({})["text"] == ""


@pytest.mark.parametrize("url, slug", [
    ("https://www.linkedin.com/in/example-person", "example-person"),
    ("https://linkedin.com/in/Example-Person/?trk=x", "example-person"),
    ("https://www.linkedin.com/in/jos%C3%A9-garc%C3%ADa/", "josé-garcía"),
    ("https://www.linkedin.com/in/example-person ", "example-person"),        # a trailing space
    (" https://th.linkedin.com/in/example-person/", "example-person"),
    ("www.linkedin.com/in/example-person", "example-person"),                # no scheme
    ("linkedin.com/in/Example-Person/?trk=x", "example-person"),
    ("https://www.linkedin.com/in/ACoAAB-example", "acoaab-example"),        # not a vanity URL: the slug as is
    ("https://www.linkedin.com/company/x", None),
    ("https://lnkd.in/x", None),
    ("lnkd.in/x", None),
    ("https://www.linkedin.com/in/", None),
    ("not a link", None),
])
def test_own_slug(url, slug):
    assert li.own_slug(url) == slug


# --- the collector without network: a fake requests ---

TOKEN = "apify_api_fake-token-1"            # short: does not match the secret_scan patterns
PROFILE_URL = "https://www.linkedin.com/in/example-person"
API = "https://api.apify.com/v2/acts/{}/run-sync-get-dataset-items"
PARAMS = {"timeout": 300, "maxTotalChargeUsd": 0.10}
PROFILE_ITEM = {
    "id": "ACoAAExample", "publicIdentifier": "example-person", "linkedinUrl": PROFILE_URL,
    "firstName": "SECRET_FIRST", "lastName": "SECRET_LAST", "headline": "SECRET_HEADLINE",
    "about": "SECRET_ABOUT", "emails": ["x@y.z"], "location": {"linkedinText": "SECRET_CITY"},
    "currentPosition": [{"companyName": "SECRET_COMPANY"}], "followerCount": 812, "connectionsCount": 500,
}


def _item(day: str, content: str, likes: int, comments: int, author: str = "example-person", **extra) -> dict:
    return {"type": "post", "id": f"70000000000000{day.replace('-', '')}",
            "linkedinUrl": f"https://www.linkedin.com/posts/{author}_{day}", "content": content,
            "author": {"publicIdentifier": author, "name": "SECRET_AUTHOR_NAME"},
            "postedAt": {"date": f"{day}T09:00:00.000Z", "postedAgoShort": "1d"},
            "engagement": {"likes": likes, "comments": comments, "shares": 0}, **extra}


POST_ITEMS = [_item("2026-10-18", "Example post 1", 7, 3), QUOTE_ITEM, _item("2026-10-01", "", 20, 4)]
POSTS = [{"date": "2026-10-18T09:00:00+00:00", "text": "Example post 1", "reactions": 7, "comments": 3},
         {"date": "2026-10-09T08:30:00+00:00", "text": "My comment on someone else's post", "reactions": 4,
          "comments": 1},
         {"date": "2026-10-01T09:00:00+00:00", "text": "", "reactions": 20, "comments": 4}]
FOREIGN_ITEM = _item("2026-10-17", "SECRET_FOREIGN_TEXT", 300, 40, author="someone-else",
                     repostedBy={"publicIdentifier": "example-person"})


class HTTPError(Exception):
    """Like requests.HTTPError: the request URL in the text, the code and Apify's error.message in response."""
    def __init__(self, resp):
        super().__init__(f"{resp.status_code} Client Error for url: {API.format('x')}?timeout=300")
        self.response = resp


class Resp:
    def __init__(self, payload, status=201):
        self.payload, self.status_code = payload, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise HTTPError(self)

    def json(self):
        if isinstance(self.payload, Exception):
            raise self.payload                   # the body is not JSON
        return self.payload


class ReadTimeout(Exception):
    pass


class FakeApify:
    """requests without network: one POST per run. answer is the list of items (or a Resp), fail a network error."""

    def __init__(self, answer=None, fail=None):
        self.answer, self.fail, self.calls = answer, fail, []

    def post(self, url, headers=None, json=None, timeout=None, params=None, data=None):
        self.calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout,
                           "params": params, "data": data})
        if self.fail is not None:
            raise self.fail
        return self.answer if isinstance(self.answer, Resp) else Resp(self.answer)


def _setup(tmp_path, monkeypatch, apify, apify_creds=None) -> FakeApify:
    """The key file tmp_path/apify.json (apify_creds is its content) and requests without network."""
    (tmp_path / "apify.json").write_text(json.dumps({"api_token": TOKEN} if apify_creds is None else apify_creds),
                                         encoding="utf-8")
    monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(post=apify.post))
    return apify


def _args(tmp_path, mode, *extra, profile_url=PROFILE_URL) -> list[str]:
    """Arguments as the runner passes them: the mode, the key file, the profile URL, then extra."""
    return [mode, "--creds", str(tmp_path / "apify.json"), "--profile-url", profile_url, *extra]


def _run(argv, capsys, secrets=(TOKEN,)) -> tuple[int, str, str]:
    code = li.main(argv)
    out, err = capsys.readouterr()
    for secret in secrets:
        assert secret[:16] not in out + err
    return code, out, err


def _snap(capsys, argv) -> dict:
    code, out, _ = _run(argv, capsys)
    assert code == 0 and out.count("\n") == 1
    return json.loads(out)


def test_profile_snapshot_has_only_two_counters(tmp_path, monkeypatch, capsys):
    _setup(tmp_path, monkeypatch, FakeApify([PROFILE_ITEM]))
    code, out, _ = _run(_args(tmp_path, "profile"), capsys)
    snap = json.loads(out)
    assert code == 0 and snap["v"] == 1 and snap["source"] == "linkedin" and snap["errors"] == {}
    assert snap["data"] == {"followers": 812, "connections": 500}
    assert "SECRET" not in out and "x@y.z" not in out and "linkedin.com" not in out


def test_posts_snapshot_keeps_own_posts_only(tmp_path, monkeypatch, capsys):
    _setup(tmp_path, monkeypatch, FakeApify(POST_ITEMS))
    code, out, _ = _run(_args(tmp_path, "posts"), capsys)
    snap = json.loads(out)
    assert code == 0 and snap["source"] == "linkedin-posts" and snap["errors"] == {}
    assert snap["data"] == {"posts": POSTS, "max_posts": 10, "truncated": len(POST_ITEMS) >= 10}
    assert all(set(p) == {"date", "text", "reactions", "comments"} for p in snap["data"]["posts"])
    assert "SECRET" not in out and "linkedin.com" not in out and "licdn" not in out


@pytest.mark.parametrize("mode, actor, body", [
    ("profile", "harvestapi~linkedin-profile-scraper",
     {"queries": [PROFILE_URL], "profileScraperMode": "Profile details no email ($4 per 1k)"}),
    ("posts", "harvestapi~linkedin-profile-posts",
     {"targetUrls": [PROFILE_URL], "maxPosts": 10, "includeQuotePosts": True, "includeReposts": False,
      "scrapeReactions": False, "scrapeComments": False}),
])
def test_request_shape(tmp_path, monkeypatch, capsys, mode, actor, body):
    apify = _setup(tmp_path, monkeypatch, FakeApify([PROFILE_ITEM] if mode == "profile" else POST_ITEMS))
    _snap(capsys, _args(tmp_path, mode))
    [call] = apify.calls
    assert call["url"] == API.format(actor) and call["json"] == body
    assert call["params"] == PARAMS                                      # the spend cap is $0.10 by default
    assert call["headers"] == {"Authorization": f"Bearer {TOKEN}"}       # the token only in the header
    assert call["timeout"] == (10, 320) and call["data"] is None
    assert TOKEN not in call["url"] + json.dumps(call["json"]) + json.dumps(call["params"])


@pytest.mark.parametrize("value, cap", [("0.25", 0.25), ("1", 1.0), ("5", 5.0), ("0.02", 0.02)])
def test_max_usd_caps_the_run_in_query_not_in_actor_input(tmp_path, monkeypatch, capsys, value, cap):
    # maxTotalChargeUsd is a run parameter: in the body it would go to the actor and limit nothing
    apify = _setup(tmp_path, monkeypatch, FakeApify(POST_ITEMS))
    _snap(capsys, _args(tmp_path, "posts", "--max-usd", value))
    [call] = apify.calls
    assert call["params"] == {"timeout": 300, "maxTotalChargeUsd": cap}
    assert "maxTotalChargeUsd" not in call["json"]


@pytest.mark.parametrize("value", ["0", "-0.1", "5.01", "nan", "inf", "x", ""])
def test_bad_max_usd_is_usage_error_without_requests(tmp_path, monkeypatch, capsys, value):
    apify = _setup(tmp_path, monkeypatch, FakeApify([PROFILE_ITEM]))
    code, out, err = _run(_args(tmp_path, "profile", "--max-usd", value), capsys)
    assert (code, out) == (2, "") and "usage: linkedin.py" in err and "--max-usd" in err
    assert apify.calls == []


@pytest.mark.parametrize("argv", [
    ["profile", "--max-usd", "0.003"],                     # the profile costs ~$0.004
    ["posts", "--max-usd", "0.019"],                       # 10 posts cost ~$0.02
    ["posts", "--max-posts", "100"],                       # a seed of 100 costs ~$0.20, the default cap is $0.10
])
def test_cap_below_expected_price_is_refused_before_request(tmp_path, monkeypatch, capsys, argv):
    # Apify would stop the run at the cap, and a cut-off posts snapshot would look like the full feed
    apify = _setup(tmp_path, monkeypatch, FakeApify(POST_ITEMS))
    code, out, err = _run(_args(tmp_path, *argv), capsys)
    assert (code, out) == (2, "") and "is below the expected run price" in err and apify.calls == []


def test_foreign_post_is_left_out_and_noted(tmp_path, monkeypatch, capsys):
    # a repost that slipped through includeReposts=false: the author is not the profile owner
    _setup(tmp_path, monkeypatch, FakeApify([FOREIGN_ITEM, *POST_ITEMS]))
    code, out, _ = _run(_args(tmp_path, "posts"), capsys)
    snap = json.loads(out)
    assert code == 0 and snap["data"]["posts"] == POSTS
    assert snap["errors"] == {"posts": "posts by another author skipped: 1"}
    assert "SECRET" not in out


# the guard against other authors' posts never fails the mode by itself
NO_MATCH = ("author.publicIdentifier differs from the --profile-url slug in all {} posts: author filter off, "
            "check the profile URL")
NO_SLUG = "no slug in --profile-url: author filter not applied"


@pytest.mark.parametrize("profile_url", [
    "https://www.linkedin.com/in/example-person ",          # a trailing space: the argument is stripped
    " www.linkedin.com/in/example-person/",                 # no scheme
    "https://th.linkedin.com/in/EXAMPLE-PERSON/?trk=x",
])
def test_profile_url_variants_still_filter_foreign_posts(tmp_path, monkeypatch, capsys, profile_url):
    apify = _setup(tmp_path, monkeypatch, FakeApify([FOREIGN_ITEM, *POST_ITEMS]))
    snap = _snap(capsys, _args(tmp_path, "posts", profile_url=profile_url))
    assert snap["data"]["posts"] == POSTS and snap["errors"] == {"posts": "posts by another author skipped: 1"}
    assert apify.calls[0]["json"]["targetUrls"] == [profile_url.strip()]


@pytest.mark.parametrize("profile_url, ident", [
    ("https://www.linkedin.com/in/josé-garcía", "jos%C3%A9-garc%C3%ADa"),     # the ident is %-encoded, the slug is not
    ("https://www.linkedin.com/in/%C3%89lodie-garc%C3%ADa/", " Élodie-García "),  # and the other way round
])
def test_percent_encoded_identifier_matches_either_side(tmp_path, monkeypatch, capsys, profile_url, ident):
    own = {**_item("2026-10-18", "Example post 1", 7, 3), "author": {"publicIdentifier": ident}}
    _setup(tmp_path, monkeypatch, FakeApify([own, FOREIGN_ITEM]))
    snap = _snap(capsys, _args(tmp_path, "posts", profile_url=profile_url))
    assert snap["data"]["posts"] == POSTS[:1] and snap["errors"] == {"posts": "posts by another author skipped: 1"}


def test_no_author_match_disables_filter_and_keeps_posts(tmp_path, monkeypatch, capsys):
    # a non-vanity URL (/in/ACoAA…): no post matches, so the slug is wrong, not the posts foreign
    _setup(tmp_path, monkeypatch, FakeApify(POST_ITEMS))
    snap = _snap(capsys, _args(tmp_path, "posts", profile_url="https://www.linkedin.com/in/ACoAAB-example"))
    assert snap["data"]["posts"] == POSTS and snap["errors"] == {"posts": NO_MATCH.format(3)}


def test_only_mismatched_posts_do_not_exit_1(tmp_path, monkeypatch, capsys):
    no_author = {k: v for k, v in _item("2026-10-18", "Example post 1", 7, 3).items() if k != "author"}
    _setup(tmp_path, monkeypatch, FakeApify([FOREIGN_ITEM, no_author, FOREIGN_ITEM]))
    snap = _snap(capsys, _args(tmp_path, "posts"))
    assert len(snap["data"]["posts"]) == 3 and snap["errors"] == {"posts": NO_MATCH.format(2)}


def test_unparsable_profile_url_keeps_all_posts_and_notes_it(tmp_path, monkeypatch, capsys):
    _setup(tmp_path, monkeypatch, FakeApify([FOREIGN_ITEM, *POST_ITEMS]))
    snap = _snap(capsys, _args(tmp_path, "posts", profile_url="https://lnkd.in/x"))
    assert len(snap["data"]["posts"]) == 4 and snap["errors"] == {"posts": NO_SLUG}


def test_items_without_author_are_kept(tmp_path, monkeypatch, capsys):
    no_author = {k: v for k, v in _item("2026-10-18", "Example post 1", 7, 3).items() if k != "author"}
    _setup(tmp_path, monkeypatch, FakeApify([no_author, QUOTE_ITEM]))
    snap = _snap(capsys, _args(tmp_path, "posts"))
    assert snap["data"]["posts"] == POSTS[:2] and snap["errors"] == {}


def test_cred_and_url_values_are_stripped(tmp_path, monkeypatch, capsys):
    apify = _setup(tmp_path, monkeypatch, FakeApify([PROFILE_ITEM]), apify_creds={"api_token": f" {TOKEN}\n"})
    _snap(capsys, _args(tmp_path, "profile", profile_url=f"{PROFILE_URL}  "))
    assert apify.calls[0]["headers"] == {"Authorization": f"Bearer {TOKEN}"}
    assert apify.calls[0]["json"]["queries"] == [PROFILE_URL]


def test_no_posts_is_an_empty_list_noted_in_errors(tmp_path, monkeypatch, capsys):
    # an empty list is data ("no posts"), but for a profile with posts more likely a failure: health shows it
    _setup(tmp_path, monkeypatch, FakeApify([]))
    snap = _snap(capsys, _args(tmp_path, "posts"))
    assert snap["data"] == {"posts": [], "max_posts": 10, "truncated": False}
    assert snap["errors"] == {"posts": "empty response"}


def test_post_without_expected_fields_goes_to_errors(tmp_path, monkeypatch, capsys):
    broken = {"content": "no date and no counters", "author": {"publicIdentifier": "example-person"}}
    no_comments = _item("2026-10-18", "Example post 1", 7, 3)
    no_comments["engagement"] = {"likes": 7}
    _setup(tmp_path, monkeypatch, FakeApify([no_comments, broken, "not a post"]))
    snap = _snap(capsys, _args(tmp_path, "posts"))
    assert snap["errors"] == {"posts": "missing fields: postedAt, engagement.likes, engagement.comments"}
    assert snap["data"]["posts"] == [{**POSTS[0], "comments": None},
                                     {"date": None, "text": "no date and no counters", "reactions": None,
                                      "comments": None}]


def test_profile_without_followers_keeps_connections_and_notes_it(tmp_path, monkeypatch, capsys):
    item = {k: v for k, v in PROFILE_ITEM.items() if k != "followerCount"}
    _setup(tmp_path, monkeypatch, FakeApify([item]))
    snap = _snap(capsys, _args(tmp_path, "profile"))
    assert snap["data"] == {"followers": None, "connections": 500}
    assert snap["errors"] == {"profile": "missing field followerCount"}


@pytest.mark.parametrize("items, problem", [
    ([{"firstName": "SECRET_FIRST"}], "missing fields: followerCount, connectionsCount"),
    ([], "empty response"),
    (["a string", None], "empty response"),
    ({"error": {"message": "SECRET_BODY"}}, "the response is not a list"),
])
def test_profile_without_counters_exits_1(tmp_path, monkeypatch, capsys, items, problem):
    _setup(tmp_path, monkeypatch, FakeApify(items))
    code, out, err = _run(_args(tmp_path, "profile"), capsys)
    assert (code, out, err.strip()) == (1, "", f"profile: {problem}")


@pytest.mark.parametrize("mode", ["profile", "posts"])
@pytest.mark.parametrize("answer, fail, text", [
    (Resp({"error": {"type": "run-timeout-exceeded", "message": "Actor run exceeded the timeout of 300 seconds"}},
          408), None, "HTTPError HTTP 408: Actor run exceeded the timeout of 300 seconds"),
    (Resp({"error": {"type": "not-enough-usage-to-run-paid-actor", "message": "Not enough usage"}}, 402), None,
     "HTTPError HTTP 402: Not enough usage"),
    (Resp(ValueError("not JSON"), 502), None, "HTTPError HTTP 502: "),
    (Resp(ValueError("not JSON")), None, "ValueError"),
    (None, ReadTimeout(f"Read timed out. (read timeout=320) {API}"), "ReadTimeout"),
])
def test_request_failure_exits_1_scrubbed(tmp_path, monkeypatch, capsys, mode, answer, fail, text):
    _setup(tmp_path, monkeypatch, FakeApify(answer, fail))
    code, out, err = _run(_args(tmp_path, mode), capsys)
    assert (code, out, err.strip()) == (1, "", f"{mode}: {text}".strip())
    assert "api.apify.com" not in err


def test_token_quoted_in_error_is_redacted(tmp_path, monkeypatch, capsys):
    quoted = Resp({"error": {"type": "x", "message": f"bad token {TOKEN}"}}, 401)
    _setup(tmp_path, monkeypatch, FakeApify(quoted))
    code, out, err = _run(_args(tmp_path, "profile"), capsys)
    assert (code, out, err.strip()) == (1, "", "profile: HTTPError HTTP 401: bad token ***")


LONG_TOKEN = "apify_api_L" + "q" * 200       # ≥ 200 characters, matches no secret_scan pattern


@pytest.mark.parametrize("pad", [0, 150, 170, 176])     # the cut at 200 leaves 180, 30, 10, 4 token characters
def test_long_token_quoted_in_error_is_cut_by_prefix(tmp_path, monkeypatch, capsys, pad):
    answer = Resp({"error": {"type": "x", "message": "a" * pad + LONG_TOKEN}}, 401)
    _setup(tmp_path, monkeypatch, FakeApify(answer), apify_creds={"api_token": LONG_TOKEN})
    code, out, err = _run(_args(tmp_path, "profile"), capsys, secrets=(LONG_TOKEN,))
    assert (code, out) == (1, "") and err.strip() == "profile: HTTPError HTTP 401: " + "a" * pad + "***"
    assert "qqqq" not in err


@pytest.mark.parametrize("apify_creds, message", [
    ({}, "apify.json: missing field api_token"),
    ({"api_token": ""}, "apify.json: missing field api_token"),
    ({"api_token": 7}, "apify.json: missing field api_token"),
    ({"api_token": "  \n"}, "apify.json: missing field api_token"),
    (["x"], "apify.json: not a JSON object"),
])
def test_missing_cred_field_exits_1_naming_only_file_and_field(tmp_path, monkeypatch, capsys, apify_creds, message):
    apify = _setup(tmp_path, monkeypatch, FakeApify([PROFILE_ITEM]), apify_creds)
    code, out, err = _run(_args(tmp_path, "profile"), capsys)
    assert (code, out, err.strip()) == (1, "", f"profile: {message}") and apify.calls == []


@pytest.mark.parametrize("content, message", [
    (None, "apify.json: FileNotFoundError"),
    ('{"api_token": "' + TOKEN + '", ', "apify.json: JSONDecodeError"),   # the text would quote the cred
])
def test_missing_or_broken_creds_file_exits_1(tmp_path, monkeypatch, capsys, content, message):
    apify = _setup(tmp_path, monkeypatch, FakeApify([PROFILE_ITEM]))
    if content is None:
        (tmp_path / "apify.json").unlink()
    else:
        (tmp_path / "apify.json").write_text(content, encoding="utf-8")
    code, out, err = _run(_args(tmp_path, "posts"), capsys)
    assert (code, out, err.strip()) == (1, "", f"posts: {message}") and apify.calls == []


def test_without_requests_library_says_how_to_install(tmp_path, monkeypatch, capsys):
    (tmp_path / "apify.json").write_text(json.dumps({"api_token": TOKEN}), encoding="utf-8")
    monkeypatch.setitem(sys.modules, "requests", None)          # import requests -> ImportError
    code, out, err = _run(_args(tmp_path, "profile"), capsys)
    assert (code, out) == (1, "") and err.strip() == f"profile: {li.NO_REQUESTS}"
    # macOS and Linux often have no bare python, and on Windows it is the global Python without requests
    venv = ".venv\\Scripts\\python.exe" if sys.platform == "win32" else ".venv/bin/python"
    assert f"{venv} -m pip install -r requirements.txt" in err


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])   # Notepad "UTF-8 with BOM", PowerShell 5.1
def test_creds_saved_with_bom_or_utf16_are_read(tmp_path, encoding):
    (tmp_path / "apify.json").write_text(json.dumps({"api_token": TOKEN}), encoding=encoding)
    assert li.load_field(str(tmp_path / "apify.json"), "api_token") == TOKEN


@pytest.mark.parametrize("argv", [
    [], ["daily"], ["profile", "posts"], ["posts", "--limit", "50"],
    ["posts", "--max-posts"], ["posts", "--max-posts", "0"], ["posts", "--max-posts", "101"],
    ["posts", "--max-posts", "x"], ["posts", "--max-posts", "４０"], ["profile", "--max-posts", "40"],
])
def test_bad_arguments_exit_2_without_requests(tmp_path, monkeypatch, capsys, argv):
    apify = _setup(tmp_path, monkeypatch, FakeApify([PROFILE_ITEM]))
    code, out, err = _run(["--creds", str(tmp_path / "apify.json"), "--profile-url", PROFILE_URL, *argv], capsys)
    assert (code, out) == (2, "") and err.startswith("usage: linkedin.py")
    assert apify.calls == []


@pytest.mark.parametrize("argv", [
    ["profile", "--profile-url", PROFILE_URL],                    # no --creds
    ["profile", "--creds", "apify.json"],                         # no --profile-url
    ["profile", "--creds", "apify.json", "--profile-url", "  "],  # an empty URL
])
def test_required_flags_exit_2(monkeypatch, capsys, argv):
    apify = FakeApify([PROFILE_ITEM])
    monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(post=apify.post))
    code, out, err = _run(argv, capsys)
    assert (code, out) == (2, "") and err.startswith("usage: linkedin.py") and apify.calls == []


@pytest.mark.parametrize("n", ["1", "40", "100"])
def test_max_posts_sets_actor_limit_once(tmp_path, monkeypatch, capsys, n):
    # a one-off history seed: the same actor and input, only maxPosts changes
    apify = _setup(tmp_path, monkeypatch, FakeApify(POST_ITEMS))
    snap = _snap(capsys, _args(tmp_path, "posts", "--max-posts", n, "--max-usd", "0.2"))
    [call] = apify.calls
    assert call["json"]["maxPosts"] == int(n) and snap["source"] == "linkedin-posts"
    assert snap["data"]["max_posts"] == int(n)                         # tells the block if the snapshot is cut
    assert snap["data"]["truncated"] is (len(POST_ITEMS) >= int(n))   # before other authors' posts are dropped
    assert call["json"] | {"maxPosts": 10} == li.actor_input("posts", PROFILE_URL)[1]


def _runner_config(tmp_path, **linkedin):
    """A config with LinkedIn alone and the key file where the runner looks for it (the secrets folder)."""
    config = make_config(tmp_path, sources={"linkedin": {"profile_url": PROFILE_URL, **linkedin}})
    config.secrets_dir.mkdir()
    config.secret("apify.json").write_text(json.dumps({"api_token": TOKEN}), encoding="utf-8")
    return config


@pytest.mark.parametrize("key, answer", [("linkedin", [PROFILE_ITEM]), ("linkedin-posts", POST_ITEMS)])
@pytest.mark.parametrize("settings, cap", [({}, 0.10), ({"max_usd": 0.3}, 0.3)])
def test_collector_accepts_runner_arguments(tmp_path, monkeypatch, capsys, key, answer, settings, cap):
    # socialdash/jobs.py builds the job arguments from the config: the collector accepts exactly them
    apify = FakeApify(answer)
    monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(post=apify.post))
    snap = _snap(capsys, jobs.args(jobs.BY_KEY[key], _runner_config(tmp_path, **settings)))
    assert snap["source"] == key and apify.calls[0]["params"]["maxTotalChargeUsd"] == cap


def test_seed_run_appends_max_posts_to_runner_arguments(tmp_path, monkeypatch, capsys):
    # `run.py one linkedin-posts --max-posts 40 --max-usd 0.2` appends the flags to the job's arguments
    apify = FakeApify(POST_ITEMS)
    monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(post=apify.post))
    argv = jobs.args(jobs.BY_KEY["linkedin-posts"], _runner_config(tmp_path, max_usd=0.1))
    snap = _snap(capsys, argv + ["--max-posts", "40", "--max-usd", "0.2"])
    assert snap["data"]["max_posts"] == 40 and apify.calls[0]["params"]["maxTotalChargeUsd"] == 0.2


def test_runs_as_a_script_on_its_own(tmp_path):
    # a person runs the collector directly, without the runner: no key file -> a clear reason, exit 1.
    # A non-ASCII file name: the reason prints it as is
    proc = subprocess.run([sys.executable, str(COLLECTORS / "linkedin.py"), "profile", "--creds",
                           str(tmp_path / "café.json"), "--profile-url", PROFILE_URL],
                          capture_output=True, text=True, encoding="utf-8", timeout=60,
                          env={**os.environ, "PYTHONIOENCODING": "cp1252"})    # as in redirected Windows output
    assert (proc.returncode, proc.stdout, proc.stderr.strip()) == (1, "", "profile: café.json: FileNotFoundError")
    helped = subprocess.run([sys.executable, str(COLLECTORS / "linkedin.py"), "--help"],
                            capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert helped.returncode == 0 and "--max-usd" in helped.stdout


def test_request_timeout_fits_runner_limit():
    # Apify holds the connection up to WAIT s; the read timeout is a bit longer, and connect + read + 20 s
    # for the start fit the job limit: the collector gives up by itself and has time to print the error
    connect, read = li.TIMEOUT
    assert li.WAIT == 300 and li.WAIT < read
    for key, mode in (("linkedin", "profile"), ("linkedin-posts", "posts")):
        job = jobs.BY_KEY[key]
        assert connect + read + 20 <= job.timeout and (job.script, job.mode) == ("linkedin.py", (mode,))


def test_collector_never_writes_creds():
    src = (COLLECTORS / "linkedin.py").read_text(encoding="utf-8")
    for w in ("write_text", ".write(", "json.dump(", '"w"', "'w'"):
        assert w not in src, w


def test_collector_carries_reference_snippet_verbatim():
    snippet = (COLLECTORS / "common_snippet.md").read_text(encoding="utf-8")
    [code] = re.findall(r"```python\n(.*?)```", snippet, flags=re.S)
    source = (COLLECTORS / "linkedin.py").read_text(encoding="utf-8")
    assert "def scrub_error" in code and "def emit" in code and code in source
    # redact and its constants are verbatim from the reference too (the second block, "python redact")
    [redact] = re.findall(r"```python redact\n(.*?)```", snippet, flags=re.S)
    assert "def redact" in redact and "SECRET_HEAD = " in redact and redact in source
    assert source.count("def redact") == 1 and source.count("SECRET_HEAD = ") == 1
    assert "skills" not in source and "apify.py" not in source


# --- block ---

def _m(label, value, hint=None):
    return {"label": label, "value": value, "hint": hint}


def _empty_ctx(tmp_path, **linkedin):
    (tmp_path / "data").mkdir()
    sources = None if not linkedin else {"linkedin": linkedin}
    return make_ctx(tmp_path / "data", sources=sources)


SCRAPE = "scraped via Apify: may break"
CONTACTS = "the scrape returns no followers: showing connections"
PULSE = "reactions, 7 days"


def _short(day: str) -> str:
    """The hint of a window that starts before the accumulated history; day is its start, like "12 Oct"."""
    return f"history starts {day}, the window is longer"


GROW = _short("18 Oct")      # the fixture's audience series starts 18 Oct local time: no window's growth is known yet


def _period(growth, posts, reactions, comments, hint=None, growth_hint=None):
    return [_m("growth", growth, growth_hint), _m("posts", posts, hint), _m("reactions", reactions),
            _m("comments", comments)]


def _unknown_posts(since: str, growth=None, growth_hint=None):
    """The period of a window whose start the post history has not reached: no count, a hint with the history start."""
    return _period(growth, None, None, None, hint=_short(since), growth_hint=growth_hint)


def test_card_values(ctx_li):
    c = linkedin.card(ctx_li, linkedin.followers_daily(ctx_li))
    assert (c["title"], c["handle"], c["audience"], c["today"], c["yesterday"]) == (
        "LinkedIn", "in/example-person", 812, 2, None)
    assert c["delta"] == {w: None for w in blocks.WINDOWS}
    assert c["spark"][-2:] == [["2026-10-18", 810], ["2026-10-19", 812]] and len(c["spark"]) == blocks.SPARK_DAYS
    # windows by the post's local date: 18 and 15 Oct are within 7 days, 1 Oct within 30, 1 Sep within 90;
    # the snapshot is not truncated (4 posts of 10): the history is complete, and window 90 counts at once
    assert c["period"]["7"] == _period(None, 2, 19, 4, growth_hint=GROW)
    assert c["period"]["30"] == _period(None, 3, 39, 8, growth_hint=GROW)
    assert c["period"]["90"] == _period(None, 4, 89, 17, growth_hint=GROW)
    assert c["pulse"] == _m(PULSE, 19) and c["notes"] == [SCRAPE]
    assert c["days_since_post"] == 1 and c["captured_at"] == "2026-10-18T17:46:10+00:00"
    assert set(c["period"]) == set(c["delta"]) == set(blocks.WINDOWS)


@pytest.mark.parametrize("settings, shown", [
    ({"profile_url": "https://www.linkedin.com/in/example-person/"}, "in/example-person"),
    ({"profile_url": "https://www.linkedin.com/in/example-person/", "handle": " Example Author "}, "Example Author"),
    ({"profile_url": "www.linkedin.com/in/jos%C3%A9-garc%C3%ADa?trk=x"}, "in/josé-garcía"),
    ({"profile_url": "https://lnkd.in/x"}, ""),
    ({"handle": "  ", "profile_url": 7}, ""),
    ({}, ""),
])
def test_handle_comes_from_settings(tmp_path, settings, shown):
    # the card caption is the handle setting, else the slug of the profile URL; nothing is hard-coded
    ctx = _empty_ctx(tmp_path, enabled=True, **settings)
    assert linkedin.handle(ctx) == shown and linkedin.card(ctx, {})["handle"] == shown


def test_card_growth_is_followers_delta(ctx_li):
    # a snapshot exactly 7 days before today's: 17:45 UTC on 11 Oct is 12 Oct local time
    append_snapshot(ctx_li, "linkedin", "2026-10-11T17:45:00+00:00", {"followers": 800, "connections": 490})
    c = linkedin.card(ctx_li, linkedin.followers_daily(ctx_li))
    assert c["delta"]["7"] == 12 and c["period"]["7"][0] == _m("growth", 12)
    # the series starts 12 Oct: no point 30 and 90 days back, growth is unknown, not 12
    assert c["period"]["30"][0] == c["period"]["90"][0] == _m("growth", None, _short("12 Oct"))


def test_growth_needs_a_snapshot_on_the_first_day_of_the_window(ctx_li):
    # a snapshot on 10 Oct but none on 12 Oct: 812 − 800 is growth over 9 days, and under the label "7 days"
    # it would be a fake. No growth, and the hint names the missing day: the history is not shorter than the window
    append_snapshot(ctx_li, "linkedin", "2026-10-09T17:45:00+00:00", {"followers": 800, "connections": 490})
    c = linkedin.card(ctx_li, linkedin.followers_daily(ctx_li))
    assert c["delta"]["7"] is None and c["period"]["7"][0] == _m("growth", None, "no snapshot on 12 Oct")
    assert c["period"]["30"][0] == c["period"]["90"][0] == _m("growth", None, _short("10 Oct"))


def test_history_hint_counts_from_yesterday_until_todays_snapshot(tmp_path):
    # no snapshot today yet (the daily run did not pass): the windows end yesterday, 18 Oct, and window 7
    # starts 11 Oct. The series starts 12 Oct, shorter than the window: the history hint explains the "—"
    # (counted from today the window would start 12 Oct, and the series would look long enough)
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin", "2026-10-11T17:45:00+00:00", {"followers": 800, "connections": 490})
    append_snapshot(ctx, "linkedin", "2026-10-17T17:45:00+00:00", {"followers": 810, "connections": 498})
    c = linkedin.card(ctx, linkedin.followers_daily(ctx))
    assert c["delta"]["7"] is None and c["period"]["7"][0] == _m("growth", None, _short("12 Oct"))
    # a snapshot on 11 Oct exists, so the window from yesterday is covered: 810 − 799 over exactly 7 days
    append_snapshot(ctx, "linkedin", "2026-10-10T17:45:00+00:00", {"followers": 799, "connections": 490})
    ctx = make_ctx(ctx.data_dir)                     # Ctx reads the file once: the next render
    c = linkedin.card(ctx, linkedin.followers_daily(ctx))
    assert c["delta"]["7"] == 11 and c["period"]["7"][0] == _m("growth", 11)


def test_fallback_to_connections_covers_the_whole_audience_row(ctx_li_no_followers):
    ctx = ctx_li_no_followers
    assert linkedin.followers_daily(ctx) == {}                 # connections do not go into the "total audience"
    c = linkedin.card(ctx, linkedin.followers_daily(ctx))
    assert c["audience"] == 500 and c["today"] == 2
    assert c["spark"][-2:] == [["2026-10-18", 498], ["2026-10-19", 500]]
    assert c["notes"] == [CONTACTS, SCRAPE] and c["period"]["7"] == _period(None, 2, 19, 4, growth_hint=GROW)


def test_followers_in_any_snapshot_win_over_connections(ctx_li_no_followers):
    # followers came at least once: the audience follows them (the last known), no note about connections
    append_snapshot(ctx_li_no_followers, "linkedin", "2026-10-16T17:45:00+00:00", {"followers": 805, "connections": 1})
    daily = linkedin.followers_daily(ctx_li_no_followers)
    c = linkedin.card(ctx_li_no_followers, daily)
    assert daily == {"2026-10-17": 805} and c["audience"] == 805 and c["notes"] == [SCRAPE]


def test_block_survives_no_snapshots(tmp_path):
    ctx = _empty_ctx(tmp_path)
    assert linkedin.followers_daily(ctx) == {} and linkedin.recent_posts(ctx) == {"error": "no snapshot with posts"}
    assert linkedin.post_times(ctx) is None
    c = linkedin.card(ctx, {})
    assert c["audience"] is None and c["notes"] == [SCRAPE]           # the note about connections only when there are any
    # no snapshots at all: unknown, but not "history shorter than the window": no hints
    assert c["period"] == {w: _period(None, None, None, None) for w in blocks.WINDOWS}
    assert c["pulse"] == _m(PULSE, None) and c["days_since_post"] is None and c["captured_at"] is None


def test_recent_posts_newest_first(ctx_li):
    posts = linkedin.recent_posts(ctx_li)
    assert [p["date"] for p in posts] == ["2026-10-18T05:00:00+00:00", "2026-10-15T09:00:00+00:00",
                                          "2026-10-01T09:00:00+00:00", "2026-09-01T09:00:00+00:00"]
    assert posts[0] == {"date": "2026-10-18T05:00:00+00:00",
                        "text": "Example post 2 — how the dashboard is built: snapshots, render, page",
                        "url": None, "metrics": [_m("reactions", 7), _m("comments", 3)]}
    assert posts[1]["text"] == "post without text" and len(linkedin.recent_posts(ctx_li, n=2)) == 2


def test_post_times_are_the_accumulated_posts(ctx_li):
    assert linkedin.post_times(ctx_li) == [datetime(2026, 10, 18, 5, tzinfo=timezone.utc),
                                           datetime(2026, 10, 15, 9, tzinfo=timezone.utc),
                                           datetime(2026, 10, 1, 9, tzinfo=timezone.utc),
                                           datetime(2026, 9, 1, 9, tzinfo=timezone.utc)]


def test_recent_posts_skip_bad_rows_and_cut_text(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(), {"posts": [
        {"date": "9999-12-31T23:59:59-23:59", "text": "bad date", "reactions": 1, "comments": 1},
        {"text": "no date", "reactions": 1, "comments": 1}, "not a post",
        {"date": "2026-10-18T10:00:00Z", "text": "  " + "é" * 100, "reactions": True, "comments": None,
         "author": {"name": "SECRET_NAME"}, "url": "https://www.linkedin.com/in/someone-else"}]})
    [post] = linkedin.recent_posts(ctx)
    assert post == {"date": "2026-10-18T10:00:00+00:00", "text": "é" * 80, "url": None,
                    "metrics": [_m("reactions", None), _m("comments", None)]}


def test_posts_fall_back_to_snapshot_up_to_48h(tmp_path):
    ctx = _empty_ctx(tmp_path)
    good = {"posts": [{"date": "2026-10-18T05:00:00+00:00", "text": "t", "reactions": 7, "comments": 3}]}
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=30)).isoformat(), good)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=1)).isoformat(), {"posts": None})
    assert linkedin.card(ctx, {})["period"]["7"] == _period(None, 1, 7, 3) and len(linkedin.recent_posts(ctx)) == 1


def test_posts_fallback_ignores_snapshots_older_than_48h(tmp_path):
    ctx = _empty_ctx(tmp_path)
    good = {"posts": [{"date": "2026-10-18T05:00:00+00:00", "text": "t", "reactions": 7, "comments": 3}]}
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=49)).isoformat(), good)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=1)).isoformat(), {"posts": None})
    c = linkedin.card(ctx, {})
    assert c["period"]["7"] == _period(None, None, None, None) and c["days_since_post"] is None
    assert linkedin.recent_posts(ctx) == {"error": "no snapshot with posts"}      # unknown, not "no posts"


def test_latest_posts_snapshot_is_used_whatever_its_age(tmp_path):
    # posts may be collected once a week: the latest snapshot counts at any age
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(days=6)).isoformat(), {"posts": [
        {"date": "2026-10-13T05:00:00+00:00", "text": "t", "reactions": 7, "comments": 3}]})
    assert linkedin.card(ctx, {})["period"]["7"] == _period(None, 1, 7, 3)


def test_empty_post_list_is_data_not_a_gap(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=30)).isoformat(), {"posts": []})
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=1)).isoformat(), {"posts": []})
    c = linkedin.card(ctx, {})
    assert c["period"]["7"] == _period(None, 0, 0, 0) and c["pulse"] == _m(PULSE, 0)
    assert c["days_since_post"] is None and linkedin.recent_posts(ctx) == []


def test_empty_post_list_does_not_erase_accumulated_posts(tmp_path):
    # an empty scrape answer after posts is a failure or a deletion, and the posts were published: the
    # accumulated posts stay, but the right edge is not covered, so the latest posts are unknown: "at least"
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=30)).isoformat(), {"posts": [
        {"date": "2026-10-18T05:00:00+00:00", "text": "t", "reactions": 7, "comments": 3}]})
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=1)).isoformat(), {"posts": []})
    c = linkedin.card(ctx, {})
    assert c["period"]["7"] == _period(None, 1, 7, 3, hint=HINT) and c["days_since_post"] == 1


def test_run_of_empty_answers_is_not_a_confident_zero(tmp_path):
    # 11 days of empty answers after a normal snapshot: "0 posts in 7 days" is a lower bound
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(days=12)).isoformat(),
                    {"posts": _posts_on(["10-01", "10-04"])})
    for days in range(11, 0, -1):
        append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(days=days)).isoformat(), {"posts": []})
    c = linkedin.card(ctx, {})
    assert c["period"]["7"] == _period(None, 0, 0, 0, hint=HINT)
    assert c["period"]["30"] == _period(None, 2, 2, 0, hint=HINT)


def test_posts_accumulate_across_snapshots(tmp_path):
    # a snapshot holds only the latest posts: a month is built from daily snapshots, without duplicates;
    # a post from two snapshots is one, with the text and counters of the later one
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(days=12)).isoformat(), {"posts": [
        {"date": "2026-10-01T09:00:00+00:00", "text": "old", "reactions": 20, "comments": 5},
        {"date": "2026-10-06T09:00:00+00:00", "text": "middle", "reactions": 1, "comments": 0}]})
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=1)).isoformat(), {"posts": [
        {"date": "2026-10-18T05:00:00+00:00", "text": "fresh", "reactions": 7, "comments": 3},
        {"date": "2026-10-06T09:00:00Z", "text": "middle, edited", "reactions": 4, "comments": 2}]})
    posts = linkedin.recent_posts(ctx)
    assert [(p["date"], p["text"]) for p in posts] == [("2026-10-18T05:00:00+00:00", "fresh"),
                                                       ("2026-10-06T09:00:00+00:00", "middle, edited"),
                                                       ("2026-10-01T09:00:00+00:00", "old")]
    assert posts[1]["metrics"] == [_m("reactions", 4), _m("comments", 2)]
    assert linkedin.card(ctx, {})["period"]["30"] == _period(None, 3, 31, 10)


def test_unknown_counters_are_not_zero(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(), {"posts": [
        {"date": "2026-10-18T05:00:00+00:00", "text": "t", "reactions": None, "comments": None}]})
    assert linkedin.card(ctx, {})["period"]["7"] == _period(None, 1, None, None)


@pytest.mark.parametrize("posts, period7, pulse", [
    # there are posts, but none is dated: the counters are unknown, not a confident 0
    ([{"text": "t", "reactions": 1, "comments": 0}, "not a post",
      {"date": "garbage", "text": "t", "reactions": 2, "comments": 1}], _period(None, None, None, None), None),
    # partly undated: the dated ones count
    ([{"text": "t", "reactions": 1, "comments": 0},
      {"date": "2026-10-18T05:00:00+00:00", "text": "t", "reactions": 7, "comments": 3}], _period(None, 1, 7, 3), 7),
])
def test_undated_posts_are_unknown_not_zero(tmp_path, posts, period7, pulse):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(), {"posts": posts})
    c = linkedin.card(ctx, {})
    assert c["period"]["7"] == period7 and c["pulse"] == _m(PULSE, pulse)


def test_full_snapshot_shorter_than_window_leaves_it_unknown(tmp_path):
    # the scrape takes the 10 latest posts: all 10 are from 10 Oct on, and no snapshot saw what came before.
    # "10 posts in 30 days" would be a number for 10 days under another label: no count, a hint
    ctx = _empty_ctx(tmp_path)
    ten = [{"date": f"2026-10-{d:02d}T05:00:00+00:00", "text": "t", "reactions": 1, "comments": 0}
           for d in range(10, 20)]
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(), {"posts": ten})
    c = linkedin.card(ctx, {})
    assert c["period"]["30"] == c["period"]["90"] == _unknown_posts("10 Oct")
    assert c["period"]["7"] == _period(None, 7, 7, 0)                  # the window from 13 Oct is covered: full count
    assert linkedin.POSTS_MAX == li.MAX_POSTS


HINT = "at least: the post history has gaps"


def _posts_on(dates: list[str]) -> list[dict]:
    return [{"date": f"2026-{d}T05:00:00+00:00", "text": "t", "reactions": 1, "comments": 0} for d in dates]


def test_overlapping_snapshots_make_post_count_exact(tmp_path):
    # the oldest post of the fresh snapshot is older than the previous snapshot: a joint without a hole; the
    # first snapshot's hole (before 10 Sep) ends before the 30-day window: the count is exact, no hint
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(days=9)).isoformat(), {"posts": _posts_on(
        ["09-10", "09-13", "09-16", "09-19", "09-22", "09-25", "09-28", "10-01", "10-04", "10-07"])})
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(),
                    {"posts": _posts_on([f"10-{d:02d}" for d in range(8, 18)])})
    assert linkedin.card(ctx, {})["period"]["30"] == _period(None, 16, 16, 0)


def test_gap_between_snapshots_marks_post_count_as_lower_bound(tmp_path):
    # no snapshots for 20 days (402 from Apify): the fresh full snapshot starts 10 Oct, the previous one is
    # from 29 Sep, posts between them may be lost; the hole reaches into the 30-day window, but not the 7-day one
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(days=20)).isoformat(), {"posts": _posts_on(
        ["09-01", "09-04", "09-07", "09-10", "09-13", "09-16", "09-19", "09-22", "09-25", "09-28"])})
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(),
                    {"posts": _posts_on([f"10-{d:02d}" for d in range(10, 20)])})
    c = linkedin.card(ctx, {})
    assert c["period"]["30"] == _period(None, 13, 13, 0, hint=HINT)
    assert c["period"]["7"] == _period(None, 7, 7, 0)


@pytest.mark.parametrize("max_posts, period30", [(40, _period(None, 25, 25, 0)), (25, _unknown_posts("21 Sep"))])
def test_snapshot_is_full_by_its_own_max_posts(tmp_path, max_posts, period30):
    # a seed of 40 returned 25 posts: that is the whole feed, the history is complete; with 25 the snapshot
    # is truncated, nothing before 21 Sep is seen, and the 30-day window starts 20 Sep
    ctx = _empty_ctx(tmp_path)
    dates = [f"09-{d:02d}" for d in range(21, 31)] + [f"10-{d:02d}" for d in range(1, 16)]
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(), {"posts": _posts_on(dates), "max_posts": max_posts})
    assert linkedin.card(ctx, {})["period"]["30"] == period30


def test_seed_after_first_snapshot_closes_the_history_before_it(tmp_path):
    # the first daily snapshot, then a seed of 40: it covers the history back to 10 Sep,
    # and the 30-day hint goes away at once, not three weeks later
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=1)).isoformat(),
                    {"posts": _posts_on([f"10-{d:02d}" for d in range(10, 20)])})
    seed = [f"09-{d:02d}" for d in range(10, 31)] + [f"10-{d:02d}" for d in range(1, 20)]
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(), {"posts": _posts_on(seed), "max_posts": 40})
    assert linkedin.card(ctx, {})["period"]["30"] == _period(None, 30, 30, 0)


def test_empty_answer_does_not_paper_over_a_gap(tmp_path):
    # 20 days of 402, then an empty answer, then a full snapshot: an empty list covers nothing
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(days=20)).isoformat(), {"posts": _posts_on(
        ["09-01", "09-04", "09-07", "09-10", "09-13", "09-16", "09-19", "09-22", "09-25", "09-28"])})
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(days=1)).isoformat(), {"posts": []})
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(),
                    {"posts": _posts_on([f"10-{d:02d}" for d in range(10, 20)])})
    assert linkedin.card(ctx, {})["period"]["30"] == _period(None, 13, 13, 0, hint=HINT)


def test_truncated_flag_wins_over_post_count(tmp_path):
    # the actor returned 10, another author's repost was dropped: 9 in the snapshot, but the feed is truncated
    # and the history before 11 Oct is unknown (without the flag 9 posts of 10 would mean "the whole feed")
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(), {
        "posts": _posts_on([f"10-{d:02d}" for d in range(11, 20)]), "max_posts": 10, "truncated": True})
    assert linkedin.card(ctx, {})["period"]["30"] == _unknown_posts("11 Oct")


# --- the 90-day window: the API has no history, everything accumulates from your own snapshots ---

def _every(first: str, n: int, step: int = 3) -> list[str]:
    """n dates "MM-DD" of 2026, step days apart, starting with first."""
    start = datetime.fromisoformat(f"2026-{first}")
    return [(start + timedelta(days=step * i)).strftime("%m-%d") for i in range(n)]


def _cut(dates: list[str]) -> dict:
    """data of a posts snapshot the scrape truncated (the feed is longer than the snapshot)."""
    return {"posts": _posts_on(dates), "max_posts": 10, "truncated": True}


def test_window_90_counts_posts_accumulated_across_snapshots(tmp_path):
    # three snapshots of the 10 latest posts, rare (about a month apart), but the oldest post of each is
    # not newer than the previous snapshot: the history is continuous from 1 Jul, before the start of
    # window 90 (22 Jul), so the count is exact; a post at a joint (28 Jul, 24 Aug) counts once
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", "2026-07-29T12:30:00+00:00", _cut(_every("07-01", 10)))
    append_snapshot(ctx, "linkedin-posts", "2026-08-29T12:30:00+00:00", _cut(_every("07-28", 10)))
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(), _cut(_every("08-24", 10)))
    c = linkedin.card(ctx, {})
    assert c["period"]["90"] == _period(None, 21, 21, 0)       # 22, 25, 28 Jul + 9 + 9
    assert c["period"]["30"] == _period(None, 1, 1, 0)         # 20 Sep
    assert c["period"]["7"] == _period(None, 0, 0, 0)


def test_window_90_is_unknown_until_post_history_reaches_it(tmp_path):
    # the first snapshot sees posts from 1 Sep: the 30-day window (from 20 Sep) is covered, a number;
    # window 90 (from 22 Jul) lacks seven weeks: None with a hint, not the same three posts
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(), _cut(_every("09-01", 10)))
    c = linkedin.card(ctx, {})
    assert c["period"]["30"] == _period(None, 3, 3, 0)         # 22, 25 and 28 Sep
    assert c["period"]["90"] == _unknown_posts("1 Sep")
    assert c["days_since_post"] == 21 and c["pulse"] == _m(PULSE, 0)   # window 90 does not touch the rest of the card


def test_hole_inside_window_90_keeps_lower_bound(tmp_path):
    # 1–28 Jul and 24 Aug–20 Sep are seen, no snapshots between them (the scrape was down): the history
    # reaches the start of window 90, but with a hole, so the count is a lower bound; window 30 starts after it
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", "2026-07-29T12:30:00+00:00", _cut(_every("07-01", 10)))
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(), _cut(_every("08-24", 10)))
    c = linkedin.card(ctx, {})
    assert c["period"]["90"] == _period(None, 13, 13, 0, hint=HINT)
    assert c["period"]["30"] == _period(None, 1, 1, 0)


def test_seed_covering_90_days_fills_window_90_at_once(tmp_path):
    # the first daily snapshot starts 21 Sep: neither 30 nor 90 days are covered; a seed of 40 posts
    # (`run.py one linkedin-posts --max-posts 40`) reaches back to 23 Jun: both windows are exact at once
    ctx = _empty_ctx(tmp_path)
    feed = _every("06-23", 40)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=1)).isoformat(), _cut(feed[-10:]))
    before = linkedin.card(ctx, {})["period"]
    assert before["30"] == before["90"] == _unknown_posts("21 Sep")
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(),
                    {"posts": _posts_on(feed), "max_posts": 40, "truncated": True})
    after = linkedin.card(make_ctx(ctx.data_dir), {})["period"]        # Ctx reads the file once: the next render
    assert after["90"] == _period(None, 30, 30, 0) and after["30"] == _period(None, 10, 10, 0)


@pytest.mark.parametrize("first_day, growth90, hint", [
    ("07-21", 12, None),                     # a point 90 days back exists: growth is known
    ("07-22", None, _short("22 Jul")),        # a day shorter: growth is unknown, not 12
])
def test_window_90_growth_needs_90_days_of_profile_snapshots(tmp_path, first_day, growth90, hint):
    # the API does not return followers by day: the series grows with daily profile snapshots
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin", f"2026-{first_day}T10:00:00+00:00", {"followers": 800, "connections": 490})
    append_snapshot(ctx, "linkedin", NOW.isoformat(), {"followers": 812, "connections": 500})
    c = linkedin.card(ctx, linkedin.followers_daily(ctx))
    assert c["delta"]["90"] == growth90 and c["period"]["90"][0] == _m("growth", growth90, hint)
    # no points between the two snapshots: no snapshot on the first day of windows 7 and 30, growth is
    # unknown, not 12 over 90 days under the label "7 days"; the history is long enough, the hint names the gap
    assert c["delta"]["7"] is None and c["delta"]["30"] is None
    assert c["period"]["7"][0] == _m("growth", None, "no snapshot on 12 Oct")
    assert c["period"]["30"][0] == _m("growth", None, "no snapshot on 19 Sep")


def test_unknown_growth_for_another_reason_has_no_history_hint(tmp_path):
    # a single point 100 days ago: the series is longer than the window but stale, growth is unknown
    # not because of short history, and a hint about it would be false; the reason is the snapshot's age
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin", "2026-07-11T10:00:00+00:00", {"followers": 800, "connections": 490})
    c = linkedin.card(ctx, linkedin.followers_daily(ctx))
    assert c["delta"] == {w: None for w in blocks.WINDOWS}
    assert c["period"] == {w: _period(None, None, None, None, growth_hint="last snapshot: 11 Jul")
                           for w in blocks.WINDOWS}


def test_old_snapshots_survive_window_90(tmp_path):
    # snapshots taken before window 90 and the seed existed: posts have no max_posts and truncated, the
    # profile only followers. Truncation goes by the post count (10 = POSTS_MAX), window 90 is None, no exception
    ctx = _empty_ctx(tmp_path, profile_url="https://www.linkedin.com/in/example-person/")
    append_snapshot(ctx, "linkedin", "2026-10-18T17:45:40+00:00", {"followers": 812})
    append_snapshot(ctx, "linkedin-posts", "2026-10-18T17:46:10+00:00", {"posts": _posts_on(_every("09-01", 10))})
    data = render.build(ctx)
    card = data["cards"]["linkedin"]
    assert "error" not in card and card["audience"] == 812
    assert set(card["period"]) == set(card["delta"]) == set(blocks.WINDOWS)
    grow = _short("19 Oct")                        # 17:45 UTC on 18 Oct is already 19 Oct local time (UTC+7)
    assert card["period"]["90"] == _unknown_posts("1 Sep", growth_hint=grow)
    assert card["period"]["30"] == _period(None, 3, 3, 0, growth_hint=grow)


def test_weeks_before_continuous_history_are_unknown_over_13_weeks(tmp_path):
    # posting activity over 13 weeks (≈ window 90): weeks up to the history start (1 Sep, W36) inclusive are None
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(), _cut(_every("09-01", 10)))
    weeks = [f"2026-W{n}" for n in range(31, 44)]
    assert linkedin.posts_by_week(ctx, weeks) == [None] * 6 + [3, 2, 2, 1, 0, 0, 0]


def test_fresh_undated_posts_are_unknown_despite_older_dated_ones(tmp_path):
    # the actor stopped returning postedAt: old dated posts do not turn "unknown" into 0
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=30)).isoformat(),
                    {"posts": _posts_on(["10-05"])})
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=1)).isoformat(), {"posts": [
        {"text": "t", "reactions": 1, "comments": 0}]})
    c = linkedin.card(ctx, {})
    assert c["period"]["7"] == _period(None, None, None, None) and c["days_since_post"] is None
    assert linkedin.recent_posts(ctx) == {"error": "no snapshot with posts"}


def test_unknown_counter_in_later_snapshot_keeps_known_value(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=30)).isoformat(), {"posts": [
        {"date": "2026-10-18T05:00:00+00:00", "text": "t", "reactions": 7, "comments": 3}]})
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=1)).isoformat(), {"posts": [
        {"date": "2026-10-18T05:00:00+00:00", "text": "t, edited", "reactions": None, "comments": 4}]})
    [post] = linkedin.recent_posts(ctx)
    assert post["text"] == "t, edited" and post["metrics"] == [_m("reactions", 7), _m("comments", 4)]


def test_card_survives_failing_secondary_parts(ctx_li, monkeypatch, capsys):
    def boom(*_):
        raise KeyError("broken")
    for name in ("_history", "_growth", "_period", "_pulse", "handle"):
        monkeypatch.setattr(linkedin, name, boom)
    c = linkedin.card(ctx_li, linkedin.followers_daily(ctx_li))
    assert "error" not in c and c["audience"] == 812 and c["notes"] == [SCRAPE] and c["handle"] == ""
    assert c["period"] == {w: _period(None, None, None, None) for w in blocks.WINDOWS}
    assert c["pulse"] == _m(PULSE, None) and c["days_since_post"] is None
    assert c["captured_at"] == "2026-10-18T17:46:10+00:00"
    assert "KeyError" in capsys.readouterr().err                    # the traceback goes to stderr, not to the page


def test_connections_failure_keeps_card(ctx_li_no_followers, monkeypatch, capsys):
    daily = linkedin._daily
    monkeypatch.setattr(linkedin, "_daily", lambda ctx, field: 1 / 0 if field == "connections" else daily(ctx, field))
    c = linkedin.card(ctx_li_no_followers, {})
    assert "error" not in c and c["audience"] is None and c["notes"] == [SCRAPE]
    assert "ZeroDivisionError" in capsys.readouterr().err


def test_card_checks_followers_itself(ctx_li):
    # render passed {} (say, its followers_daily failed), while the snapshots have followers
    c = linkedin.card(ctx_li, {})
    assert c["audience"] == 812 and c["today"] == 2 and c["notes"] == [SCRAPE]


def test_followers_check_failure_does_not_claim_contacts(ctx_li_no_followers, monkeypatch, capsys):
    # whether there are followers is unknown: neither connections nor the "returns no followers" note
    monkeypatch.setattr(linkedin, "followers_daily", lambda c: 1 / 0)
    c = linkedin.card(ctx_li_no_followers, {})
    assert "error" not in c and c["audience"] is None and c["notes"] == [SCRAPE]
    assert "ZeroDivisionError" in capsys.readouterr().err


def test_followers_daily_closes_own_day_and_skips_bad_rows(ctx_li):
    append_snapshot(ctx_li, "linkedin", "garbage", {"followers": 1})
    append_snapshot(ctx_li, "linkedin", "2026-10-19T10:00:00+00:00", {"followers": None, "connections": 501})
    append_snapshot(ctx_li, "linkedin", "2026-10-19T17:31:00+00:00", {"followers": True})
    append_snapshot(ctx_li, "linkedin", "2026-10-19T17:32:00+00:00", {"followers": 815})     # 00:32 on 20 Oct local time
    assert linkedin.followers_daily(ctx_li) == {"2026-10-18": 810, "2026-10-19": 812, "2026-10-20": 815}


def test_block_uses_shared_helpers():
    for name in ("num", "parse_time", "metric", "safe_part", "card_base", "latest_part", "captured_at",
                 "days_since_post", "delta_gap"):
        assert getattr(linkedin, name) is getattr(blocks, name)
    # the posts window by local date: one implementation shared with Telegram
    assert linkedin.posts_in_window is blocks.posts_in_window is telegram.posts_in_window


def _linkedin_only(ctx_li):
    """The same data_dir, but the config enables LinkedIn alone: the page is built from it only."""
    return make_ctx(ctx_li.data_dir, sources={"linkedin": {"profile_url": "https://www.linkedin.com/in/example-person/"}})


def test_build_wires_linkedin_block(ctx_li):
    data = render.build(_linkedin_only(ctx_li))
    card = data["cards"]["linkedin"]
    assert data["order"] == ["linkedin"]
    assert (card["audience"], card["handle"], card["notes"]) == (812, "in/example-person", [SCRAPE])
    assert data["posts"]["linkedin"][0]["date"] == "2026-10-18T05:00:00+00:00"
    # the snapshot is not truncated (4 posts of 10), so the history is complete: 1 Sep (W36), 1 Oct (W40),
    # 15 and 18 Oct (W42); 13 weeks up to W43 are all known, before 1 Sep there are no posts, not "unknown"
    weeks = data["overview"]["content_weeks"]["weeks"]
    assert (weeks[0], weeks[-1]) == ("2026-W31", "2026-W43")
    assert data["overview"]["content_weeks"]["series"]["linkedin"] == [0, 0, 0, 0, 0, 1, 0, 0, 0, 1, 0, 2, 0]
    card = data["cards"]["linkedin"]
    assert set(card["delta"]) == set(card["period"]) == set(data["ui"]["windows"]) == set(blocks.WINDOWS)


def test_build_linkedin_series_failure_keeps_card(ctx_li, monkeypatch):
    monkeypatch.setattr(linkedin, "followers_daily", lambda c: 1 / 0)
    data = render.build(_linkedin_only(ctx_li))
    card = data["cards"]["linkedin"]
    assert "error" not in card
    assert card["audience"] is None and card["notes"] == [SCRAPE]          # not a false "showing connections"
    assert card["period"]["7"][1] == _m("posts", 2) and isinstance(data["posts"]["linkedin"], list)
    assert data["overview"]["audience"]["skipped_total"] == ["linkedin"]   # without a series: out of the "total audience"


def test_build_never_leaks_raw_snapshot_fields(ctx_li):
    # an old or forged snapshot with extra fields: render takes only the known counters and your own text
    append_snapshot(ctx_li, "linkedin", "2026-10-19T05:00:00+00:00",
                    {"followers": 813, "connections": 501, "emails": ["x@y.z"], "firstName": "SECRET_FIRST"})
    append_snapshot(ctx_li, "linkedin-posts", "2026-10-19T05:00:00+00:00", {"posts": [
        {"date": "2026-10-19T04:00:00+00:00", "text": "own", "reactions": 1, "comments": 0,
         "author": {"name": "SECRET_FOLLOWER_NAME"}, "url": "https://www.linkedin.com/in/someone-else",
         "commenters": ["SECRET_COMMENTER"]}]})
    blob = json.dumps(render.build(_linkedin_only(ctx_li)), ensure_ascii=False)
    for forbidden in ("x@y.z", "SECRET", "someone-else"):
        assert forbidden not in blob


def test_card_has_no_views_mode(ctx_li):
    assert linkedin.card(ctx_li, linkedin.followers_daily(ctx_li))["views"] is None   # the scrape returns no impressions
