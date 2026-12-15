# tests/test_habr.py
import copy
import json
import os
import re
import shutil
import subprocess
import sys
import types

import pytest

import render
from conftest import COLLECTORS, FIXTURES, NOW, append_snapshot, load_collector, make_config, make_ctx
from socialdash import blocks, i18n, jobs, series
from socialdash.blocks import habr
from socialdash.timeutil import parse_ts

hb = load_collector("habr")

LOGIN = "example_user"
ARGV = ["--login", LOGIN]
API = "https://habr.com/kek/v2"
CARD_URL = f"{API}/users/{LOGIN}/card"
LIST_URL = f"{API}/articles/"
NO_TIME = "out of time (budget 60 s)"
TOO_MANY = "more than 500 publications (5 pages): the list is not collected; raise PAGES_MAX in collectors/habr.py"


def _fixture(name: str) -> dict:
    """A Habr answer in the live API format with invented data: card is the profile card (counters match the
    list: 3 articles, Habr has no posts and news any more); publications is the author's list
    (queryType=users), three publications, newest first."""
    return json.loads((FIXTURES / "habr" / f"{name}.json").read_text(encoding="utf-8"))


BAD_URL = {"httpCode": 400, "message": "Bad Request Url", "data": None, "errorCode": None}   # list without queryType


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
        super().__init__(f"{resp.status_code} Client Error: for url: https://habr.com/kek/v2/...")
        self.response = resp


class ConnectionError(Exception):   # noqa: A001 — named as in requests: this name goes into errors
    pass


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now


def _part(url: str, params: dict) -> str:
    if url == CARD_URL:
        return "profile"
    assert url == LIST_URL, url
    return "publications"


class FakeHabr:
    """requests without a network. fail: part -> exception; answers: part -> payload or Resp
    (or a function page -> payload for paged answers); tick — "seconds" per request. The list without
    queryType=users gets 400, as on live Habr."""

    def __init__(self, fail=None, answers=None, clock=None, tick=0.0):
        self.fail, self.answers = fail or {}, answers or {}
        self.clock, self.tick, self.calls = clock, tick, []

    def get(self, url, params=None, headers=None, timeout=None):
        params = dict(params or {})
        part = _part(url, params)
        self.calls.append({"part": part, "url": url, "params": params, "headers": headers, "timeout": timeout})
        if self.clock:
            self.clock.now += self.tick
        if part in self.fail:
            raise self.fail[part]
        if part == "publications" and params.get("queryType") != "users":
            return Resp(BAD_URL, 400)
        answer = self.answers.get(part, _fixture("card" if part == "profile" else part))
        if callable(answer):
            answer = answer(params["page"])
        return answer if isinstance(answer, Resp) else Resp(answer)


def _setup(monkeypatch, habr):
    monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(get=habr.get))
    if habr.clock:
        monkeypatch.setattr(hb, "time", habr.clock)
    return habr


def _run(argv, capsys) -> tuple[int, str, str]:
    code = hb.main(argv)
    out, err = capsys.readouterr()
    return code, out, err


def _snap(capsys, argv=ARGV) -> dict:
    code, out, _ = _run(list(argv), capsys)
    assert code == 0 and out.count("\n") == 1
    return json.loads(out)


def test_snapshot(monkeypatch, capsys):
    _setup(monkeypatch, FakeHabr())
    snap = _snap(capsys)
    assert snap["v"] == 1 and snap["source"] == "habr" and snap["errors"] == {}
    data = snap["data"]
    assert list(data) == ["login", "followers", "karma", "karma_votes", "rating", "rating_pos", "counts",
                          "lists_at", "publications"]
    assert (data["login"], data["followers"], data["karma"], data["karma_votes"]) == (LOGIN, 310, 42, 71)
    assert data["rating"] == 0 and data["rating_pos"] is None
    assert data["counts"] == {"articles": 3, "posts": 0, "news": 0, "comments": 120}
    assert parse_ts(data["lists_at"]) <= parse_ts(snap["captured_at"])     # the boundary is before the list request
    assert [r["id"] for r in data["publications"]] == ["900003", "900002", "900001"]
    # a long title is cut to 80 characters
    assert data["publications"][1] == {
        "id": "900002", "published_at": "2026-08-10T12:00:00+00:00",
        "title": "Example post 2: the long title of an article that does not fit into eighty chara",
        "views": 1420, "comments": 8, "favorites": 12, "score": 7}
    # a former post: Habr made the title from the start of the text; the trailing space after the cut is removed
    assert data["publications"][0]["title"] == ("Example post 3 — a title Habr built from the start of a former"
                                                " post's text, and")
    assert data["publications"][0]["views"] == 5210
    assert "BODY_NOT_STORED" not in json.dumps(snap, ensure_ascii=False)     # the publication body is not stored


def test_title_falls_back_to_preview(monkeypatch, capsys):
    pubs = _fixture("publications")
    ref = pubs["publicationRefs"]["900003"]
    del ref["titleHtml"]
    ref["previewHtml"] = " Example post 3 — the start of the text..."
    _setup(monkeypatch, FakeHabr(answers={"publications": pubs}))
    # no title — title from the preview, without the leading space
    assert _snap(capsys)["data"]["publications"][0]["title"] == "Example post 3 — the start of the text..."


def test_requests_shape(monkeypatch, capsys):
    habr = _setup(monkeypatch, FakeHabr())
    _snap(capsys)
    assert [c["part"] for c in habr.calls] == ["profile", "publications"]
    assert habr.calls[0]["params"] == {"fl": "ru", "hl": "ru"}
    # queryType=users: without it Habr answers 400; there are no posts/news filters any more
    assert habr.calls[1]["params"] == {"queryType": "users", "user": LOGIN, "perPage": 100, "page": 1,
                                       "fl": "ru", "hl": "ru"}
    for call in habr.calls:
        assert call["timeout"] == 15
        assert call["headers"] == {"User-Agent": "social-dashboard/0.1", "Accept": "application/json"}


def test_login_goes_into_both_requests(monkeypatch, capsys):
    habr = FakeHabr()

    def get(url, params=None, headers=None, timeout=None):
        return habr.get(url.replace("/users/other_user/", f"/users/{LOGIN}/"), params, headers, timeout)

    monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(get=get))
    # the fixtures' author is example_user: for another login the list honestly fails, the profile comes
    snap = _snap(capsys, ["--login", "other_user"])
    assert snap["data"]["login"] == "other_user" and snap["data"]["followers"] == 310
    assert {c["params"].get("user") for c in habr.calls[1:]} == {"other_user"}
    assert snap["errors"] == {"publications": "the list has a publication by another author"}


def test_login_with_at_sign_is_accepted(monkeypatch, capsys):
    habr = _setup(monkeypatch, FakeHabr())
    snap = _snap(capsys, ["--login", f" @{LOGIN} "])
    assert snap["data"]["login"] == LOGIN and snap["errors"] == {}
    assert habr.calls[0]["url"] == CARD_URL


@pytest.mark.parametrize("argv", [[], ["--login"], [LOGIN], ["--login", "bad login"], ["--login", "../x"],
                                  ["--login", ""], ["--login", "@"], ["--login", LOGIN, "extra"]])
def test_bad_arguments_exit_2_with_usage_without_requests(monkeypatch, capsys, argv):
    habr = _setup(monkeypatch, FakeHabr())
    code, out, err = _run(argv, capsys)
    assert (code, out) == (2, "") and habr.calls == [] and err.startswith("usage")


def test_unknown_login_exits_1_naming_it(monkeypatch, capsys):
    # as live Habr: for an unknown login both the card and the list answer 404
    gone = Resp({"httpCode": 404, "message": f"Account with login `{LOGIN}` not found", "errorCode": "NOT_FOUND"},
                404)
    _setup(monkeypatch, FakeHabr(answers={p: gone for p in ("profile", "publications")}))
    code, out, err = _run(ARGV, capsys)
    assert (code, out) == (1, "")
    # strip ate the trailing space
    assert err.strip() == f"profile: HTTP 404: no such user {LOGIN}; publications: HTTPError HTTP 404:"


def test_other_404_of_profile_is_not_called_unknown_user(monkeypatch, capsys):
    moved = Resp({"httpCode": 404, "message": "Not Found"}, 404)       # /kek/v2 moved, not the login
    _setup(monkeypatch, FakeHabr(answers={"profile": moved}))
    snap = _snap(capsys)
    assert snap["errors"] == {"profile": "HTTPError HTTP 404: "} and snap["data"]["counts"] == {}
    assert len(snap["data"]["publications"]) == 3                       # no counters, nothing to compare with


def test_profile_without_required_fields_goes_to_errors(monkeypatch, capsys):
    card = _fixture("card")
    del card["followStats"], card["scoreStats"]["score"]
    _setup(monkeypatch, FakeHabr(answers={"profile": card}))
    snap = _snap(capsys)
    assert snap["errors"] == {"profile": "missing fields: followStats.followersCount, scoreStats.score"}
    assert snap["data"]["followers"] is None and snap["data"]["karma_votes"] == 71


def test_list_failure_keeps_profile(monkeypatch, capsys):
    _setup(monkeypatch, FakeHabr(fail={"publications": ConnectionError("https://habr.com/secret-url")}))
    snap = _snap(capsys)
    assert snap["errors"] == {"publications": "ConnectionError"}     # str(e) with the URL is not printed
    assert "publications" not in snap["data"] and snap["data"]["followers"] == 310


def test_http_error_text_is_type_and_code_only(monkeypatch, capsys):
    _setup(monkeypatch, FakeHabr(answers={"publications": Resp({"message": "x"}, 503)}))
    assert _snap(capsys)["errors"] == {"publications": "HTTPError HTTP 503: "}


BLOCKED = ("HTTP 403: Habr is temporarily limiting requests from this address (bot protection) — "
           "try again in a few hours")


def test_http_403_says_why_instead_of_an_empty_message(monkeypatch, capsys):
    """Habr's bot protection answers 403 with an empty body: instead of a bare "HTTPError HTTP 403: ", what
    happened and what to do. The request address is not in the text."""
    blocked = Resp(None, 403)
    _setup(monkeypatch, FakeHabr(answers={"publications": blocked}))
    snap = _snap(capsys)
    assert snap["errors"] == {"publications": BLOCKED} and snap["data"]["followers"] == 310
    _setup(monkeypatch, FakeHabr(answers={"profile": blocked, "publications": blocked}))
    code, out, err = _run(ARGV, capsys)
    assert (code, out) == (1, "")
    assert err.strip() == f"profile: {BLOCKED}; publications: {BLOCKED}"
    assert "habr.com" not in err


def test_list_without_expected_fields_goes_to_errors(monkeypatch, capsys):
    _setup(monkeypatch, FakeHabr(answers={"publications": {"publicationIds": []}}))
    snap = _snap(capsys)
    assert snap["errors"] == {"publications": "missing fields publicationIds/publicationRefs/pagesCount"}
    assert "publications" not in snap["data"]


def test_foreign_author_fails_whole_list(monkeypatch, capsys):
    pubs = _fixture("publications")
    pubs["publicationRefs"]["900002"]["author"]["alias"] = "someone_else"
    _setup(monkeypatch, FakeHabr(answers={"publications": pubs}))
    snap = _snap(capsys)
    assert snap["errors"] == {"publications": "the list has a publication by another author"}
    assert "publications" not in snap["data"]


def test_empty_list_is_data_not_a_gap(monkeypatch, capsys):
    card = _fixture("card")
    card["counterStats"]["publicationStats"]["articleCount"] = 0
    _setup(monkeypatch, FakeHabr(answers={"profile": card,
                                          "publications": {"pagesCount": 0, "publicationIds": [], "publicationRefs": {}}}))
    snap = _snap(capsys)
    assert snap["data"]["publications"] == [] and snap["errors"] == {}


def test_list_is_checked_against_sum_of_profile_counters(monkeypatch, capsys):
    card = _fixture("card")
    card["counterStats"]["publicationStats"]["postCount"] = 46        # Habr counted posts the list did not give
    _setup(monkeypatch, FakeHabr(answers={"profile": card}))
    snap = _snap(capsys)
    assert snap["errors"] == {"publications": "the list has 3 publications, the profile counts 49"}
    assert len(snap["data"]["publications"]) == 3                       # the list is emitted anyway


@pytest.mark.parametrize("breakage, problem", [
    (lambda p: p["publicationIds"].append(5), "publication without a numeric id or without publicationRefs"),
    (lambda p: p["publicationIds"].append("999"), "publication without a numeric id or without publicationRefs"),
    (lambda p: (p["publicationIds"].append("abc"),
                p["publicationRefs"].__setitem__("abc", copy.deepcopy(p["publicationRefs"]["900003"]))),
     "publication without a numeric id or without publicationRefs"),
    (lambda p: p["publicationRefs"]["900003"]["statistics"].pop("readingCount"),
     "missing field statistics.readingCount"),
    (lambda p: p["publicationRefs"]["900003"]["statistics"].__setitem__("readingCount", "5210"),
     "missing field statistics.readingCount"),
])
def test_format_change_fails_list_instead_of_silent_zero(monkeypatch, capsys, breakage, problem):
    """A format change (id as a number, no ref, views as a string or gone) fails the list: otherwise views per
    day would show 0 and the health row would be green."""
    pubs = _fixture("publications")
    breakage(pubs)
    _setup(monkeypatch, FakeHabr(answers={"publications": pubs}))
    snap = _snap(capsys)
    assert snap["errors"] == {"publications": problem} and "publications" not in snap["data"]


def test_bad_publication_date_or_secondary_stats_become_none(monkeypatch, capsys):
    pubs = _fixture("publications")
    first = pubs["publicationRefs"]["900003"]
    first["timePublished"] = 1700000000
    del first["statistics"]["commentsCount"]
    _setup(monkeypatch, FakeHabr(answers={"publications": pubs}))
    rows = _snap(capsys)["data"]["publications"]
    assert rows[0]["published_at"] is None and rows[0]["comments"] is None and rows[0]["views"] == 5210


def _paged(pages: dict[int, list[str]]):
    """page -> a fixture page with the given ids and pagesCount = the number of pages."""
    refs = _fixture("publications")["publicationRefs"]
    return lambda n: {"pagesCount": len(pages), "publicationIds": pages[n], "publicationRefs": refs}


def test_pages_are_merged_without_duplicates(monkeypatch, capsys):
    one, two, three = _fixture("publications")["publicationIds"]
    # the feed shifted: two came on the second page too
    habr = _setup(monkeypatch, FakeHabr(answers={"publications": _paged({1: [one, two], 2: [two, three]})}))
    snap = _snap(capsys)
    assert [r["id"] for r in snap["data"]["publications"]] == [one, two, three] and snap["errors"] == {}
    assert [c["params"]["page"] for c in habr.calls if c["part"] == "publications"] == [1, 2]


def test_too_many_pages_fails_list_instead_of_cutting_it(monkeypatch, capsys):
    pubs = _fixture("publications")
    pubs["pagesCount"] = 6
    habr = _setup(monkeypatch, FakeHabr(answers={"publications": pubs}))
    snap = _snap(capsys)
    assert snap["errors"] == {"publications": TOO_MANY}
    assert "publications" not in snap["data"]
    assert [c["params"]["page"] for c in habr.calls if c["part"] == "publications"] == [1]


def test_exit_1_when_every_part_fails(monkeypatch, capsys):
    fail = {p: ConnectionError("https://habr.com/x") for p in ("profile", "publications")}
    _setup(monkeypatch, FakeHabr(fail=fail))
    code, out, err = _run(ARGV, capsys)
    assert (code, out) == (1, "")
    assert err.strip() == "profile: ConnectionError; publications: ConnectionError"


def test_budget_cuts_the_tail_and_still_ships_snapshot(monkeypatch, capsys):
    # each request "takes" 25 s: the third starts at second 50 with 10 left, the 60 s budget has none for a fourth
    one, two, three = _fixture("publications")["publicationIds"]
    habr = _setup(monkeypatch, FakeHabr(clock=Clock(), tick=25,
                                        answers={"publications": _paged({1: [one], 2: [two], 3: [three]})}))
    snap = _snap(capsys)
    assert [c["part"] for c in habr.calls] == ["profile", "publications", "publications"]
    assert [c["timeout"] for c in habr.calls] == [15, 15, 10]
    # a cut feed is not emitted: the whole list fails, the profile ships
    assert snap["errors"] == {"publications": NO_TIME} and "publications" not in snap["data"]
    assert snap["data"]["followers"] == 310


def test_job_passes_exactly_the_flags_the_collector_takes(monkeypatch, capsys):
    """The runner builds the arguments from [sources.habr]: the collector takes exactly them, and its worst run
    fits the job limit (the runner adds GRACE on top for the interpreter start)."""
    job = jobs.BY_KEY["habr"]
    assert (job.script, job.plan, job.needs) == ("habr.py", "daily", ())
    assert hb.BUDGET + 2 * hb.TIMEOUT <= job.timeout and hb.NO_TIME == NO_TIME
    argv = jobs.args(job, make_config(sources={"habr": {"login": LOGIN}}))
    assert argv == ARGV
    _setup(monkeypatch, FakeHabr())
    assert _snap(capsys, argv)["errors"] == {}


def _fake_requests(folder) -> None:
    """requests.py without a network in folder: it returns the card and publications fixtures."""
    (folder / "requests.py").write_text(
        "import json, pathlib\n"
        f"FIX = pathlib.Path({str(FIXTURES / 'habr')!r})\n"
        "class _Resp:\n"
        "    status_code = 200\n"
        "    def __init__(self, payload): self.payload = payload\n"
        "    def json(self): return self.payload\n"
        "    def raise_for_status(self): pass\n"
        "def get(url, params=None, headers=None, timeout=None):\n"
        "    name = 'card' if url.endswith('/card') else 'publications'\n"
        "    return _Resp(json.loads((FIX / (name + '.json')).read_text(encoding='utf-8')))\n",
        encoding="utf-8")


def _direct(args, tmp_path, **env) -> subprocess.CompletedProcess:
    """The collector run by a person from another folder, without the runner: python collectors/habr.py …"""
    return subprocess.run([sys.executable, str(COLLECTORS / "habr.py"), *args], cwd=tmp_path, capture_output=True,
                          timeout=60, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", **env})


def test_direct_run_prints_one_utf8_line_even_on_a_legacy_console(tmp_path):
    """Without the runner (it sets PYTHONIOENCODING=utf-8) Windows writes to a file or a pipe in the system
    code page: a title character outside it (λ here; on Habr, Cyrillic) would crash print. The collector
    switches its output to UTF-8 itself."""
    _fake_requests(tmp_path)
    proc = _direct(ARGV, tmp_path, PYTHONPATH=str(tmp_path), PYTHONUTF8="0", PYTHONIOENCODING="cp1252")
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    lines = proc.stdout.decode("utf-8").splitlines()
    assert len(lines) == 1
    snap = json.loads(lines[0])
    assert snap["errors"] == {} and snap["data"]["publications"][2]["title"] == "Example post 1: λ-calculus in practice"


def test_direct_run_without_login_shows_usage(tmp_path):
    proc = _direct([], tmp_path)
    assert proc.returncode == 2 and proc.stdout == b""
    assert b"usage: habr.py" in proc.stderr and b"--login" in proc.stderr


def test_text_strips_tags_entities_and_trims():
    assert hb._text("<b>Code &amp; &quot;AI&quot;</b>&nbsp;—  ok ") == 'Code & "AI" — ok'
    assert hb._text(None) == "" and hb._text("x" * 90) == "x" * 80


def test_collector_carries_reference_snippet_verbatim():
    snippet = (COLLECTORS / "common_snippet.md").read_text(encoding="utf-8")
    [code] = re.findall(r"```python\n(.*?)```", snippet, flags=re.S)
    source = (COLLECTORS / "habr.py").read_text(encoding="utf-8")
    assert "def scrub_error" in code and "def emit" in code and code in source
    assert "def redact" not in source            # no secret, no need for the second block
    for w in ("write_text", ".write(", "json.dump(", "open("):  # the collector only prints the snapshot
        assert w not in source, w


# --- block ---

B_TS = "2026-10-18T17:45:50+00:00"   # the fixture's second snapshot: 00:45 local time on 19 Oct
# the fixture's first snapshot: 00:45 local time on 18 Oct; the 90-day window lies in history whole from 16 Jan 2027
HISTORY_NOTE = "Habr does not provide past days: history starts 18 Oct, the 90-day window fills up on 16 Jan"
# period hints of the fixture: history from 18 Oct, the 7 / 30 / 90-day window full on 25 Oct / 17 Nov / 16 Jan
SHORT = {"7": "history starts 18 Oct, the window fills up on 25 Oct",
         "30": "history starts 18 Oct, the window fills up on 17 Nov",
         "90": "history starts 18 Oct, the window fills up on 16 Jan"}


def _m(label, value, hint=None):
    return {"label": label, "value": value, "hint": hint}


@pytest.fixture
def ctx_hb(tmp_path):
    """Habr snapshots, a copy of fixtures/habr/habr.jsonl: two daily snapshots (00:45 local time on 18 and
    19 Oct), followers 300 -> 310; publication 1001 +100 views, 1002 +40, 1003 published on 18 Oct (60 whole),
    1004 recounted down (0)."""
    (tmp_path / "data").mkdir()
    shutil.copyfile(FIXTURES / "habr" / "habr.jsonl", tmp_path / "data" / "habr.jsonl")
    return make_ctx(tmp_path / "data")


def _empty_ctx(tmp_path, sources=None):
    (tmp_path / "data").mkdir(parents=True)
    return make_ctx(tmp_path / "data", sources=sources)


def _lines() -> list[dict]:
    return [json.loads(ln) for ln in (FIXTURES / "habr" / "habr.jsonl").read_text(encoding="utf-8").splitlines()]


def _pub(pid, published, views, comments=0):
    return {"id": pid, "published_at": published, "title": f"t{pid}", "views": views, "comments": comments,
            "favorites": 0, "score": 0}


def _new(pubs=(), **profile) -> dict:
    """A snapshot in the collector format: one publications list."""
    return {"followers": 1, "karma": 1, **profile, "publications": list(pubs)}


def test_card_values(ctx_hb):
    c = habr.card(ctx_hb, habr.followers_daily(ctx_hb))
    assert (c["title"], c["handle"], c["audience"]) == ("Habr", "@example_user", 310)
    assert c["today"] == 10 and c["delta"] == {"7": None, "30": None, "90": None}   # no week of history yet
    # one day is known (18 Oct): no window has views, comments or karma growth yet — "—" with a hint;
    # it is one hint for three metrics, so it sits on the first
    assert c["period"]["7"] == [_m("views", None, SHORT["7"]), _m("publications", 2), _m("comments", None),
                                _m("karma growth", None)]
    assert c["period"]["30"] == [_m("views", None, SHORT["30"]), _m("publications", 3), _m("comments", None),
                                 _m("karma growth", None)]
    # the article of 20 Aug is in the 90-day window, not in the 30-day one: the list is full from the first snapshot
    assert c["period"]["90"] == [_m("views", None, SHORT["90"]), _m("publications", 4), _m("comments", None),
                                 _m("karma growth", None)]
    assert c["pulse"] == _m("karma", 42, "71 votes · rating 0")
    assert c["notes"] == ["4 articles · 120 comments", HISTORY_NOTE]
    assert c["days_since_post"] == 1 and c["streak"] == 1                    # a post on 18 Oct, none yet today, 19 Oct
    assert c["captured_at"] == B_TS


def test_card_windows_are_the_page_windows(ctx_hb):
    c = habr.card(ctx_hb, habr.followers_daily(ctx_hb))
    assert list(c["period"]) == list(blocks.WINDOWS)
    assert list(c["views"]["total"]) == list(c["views"]["change"]) == list(blocks.WINDOWS)


@pytest.mark.parametrize("login, expected", [("example_user", "@example_user"), ("@other-user", "@other-user"),
                                             ("  spaced  ", "@spaced"), ("bad login", None), ("", None),
                                             (42, None), (None, None)])
def test_handle_comes_from_login_setting(tmp_path, login, expected):
    ctx = _empty_ctx(tmp_path, sources={"habr": {} if login is None else {"login": login}})
    assert habr.handle(ctx) == expected
    assert habr.card(ctx, {})["handle"] == expected                         # without a login the card is built anyway


def test_views_day_is_increment_between_first_snapshots_of_two_dates(ctx_hb):
    assert habr.views_daily(ctx_hb) == {"2026-10-18": 200}                   # 100 + 40 + 60 whole + 0 (down)
    assert habr.increments(ctx_hb, "comments") == {"2026-10-18": 3}
    v = habr.card(ctx_hb, {})["views"]
    assert v["label"] == "views" and v["end"] == "2026-10-18"            # the day is full: the windows end on it
    # one day is not a week: a sum for a shorter span under the window label would be a substitution
    assert v["total"] == {"7": None, "30": None, "90": None}
    assert v["change"] == {"7": None, "30": None, "90": None}
    assert v["days"] == [["2026-10-17", None], ["2026-10-18", 200]]


def test_manual_rerun_later_in_the_day_does_not_move_the_boundary(ctx_hb):
    late = _lines()[1]["data"]
    next(p for p in late["publications"] if p["id"] == "1001")["views"] = 5000   # day views leave 18 Oct alone
    append_snapshot(ctx_hb, "habr", "2026-10-19T05:00:00+00:00", late)
    assert habr.views_daily(ctx_hb) == {"2026-10-18": 200}


def test_pair_further_than_28h_or_closer_than_20h_is_not_a_day(tmp_path):
    ctx = _empty_ctx(tmp_path / "a")
    append_snapshot(ctx, "habr", "2026-10-16T17:45:00+00:00", _new([_pub("1", "2026-10-01T00:00:00Z", 10)]))
    append_snapshot(ctx, "habr", "2026-10-17T23:00:00+00:00", _new([_pub("1", "2026-10-01T00:00:00Z", 30)]))
    assert habr.views_daily(ctx) == {}                                        # 29 h 15 min is not a day
    ctx = _empty_ctx(tmp_path / "b")
    append_snapshot(ctx, "habr", "2026-10-17T16:30:00+00:00", _new([_pub("1", "2026-10-01T00:00:00Z", 10)]))
    append_snapshot(ctx, "habr", "2026-10-17T17:45:00+00:00", _new([_pub("1", "2026-10-01T00:00:00Z", 30)]))
    assert habr.views_daily(ctx) == {}                                        # 23:30 -> 00:45 local time: install, not a day


def test_gap_day_stays_unknown_instead_of_doubling(tmp_path):
    ctx = _empty_ctx(tmp_path)
    for ts, v in (("2026-10-15T17:45:00+00:00", 10), ("2026-10-17T17:45:00+00:00", 50)):   # the 17 Oct run failed
        append_snapshot(ctx, "habr", ts, _new([_pub("1", "2026-10-01T00:00:00Z", v)]))
    assert habr.views_daily(ctx) == {}
    assert habr.gaps(ctx, "views") == [("2026-10-16", "2026-10-17", 40)]     # the two-day sum is exact


def _opens_every(ctx, views: dict[str, int], comments: dict[str, int] | None = None) -> None:
    """Daily snapshots at 00:45 local time of the dates of views (date -> running views of one article)."""
    for day, v in views.items():
        utc = series.date_add(day, -1)
        append_snapshot(ctx, "habr", f"{utc}T17:45:00+00:00",
                        _new([_pub("1", "2026-09-01T00:00:00Z", v, (comments or {}).get(day, 0))]))


def test_gap_counts_in_window_only_when_whole(tmp_path):
    """Snapshots 10 Sep – 18 Oct, collection failed 7–13 Oct: the snapshots of 6 and 14 Oct give the exact sum
    of the gap 6–13 Oct (200 views, 8 comments), but not the days. The 30-day window up to 17 Oct (18 Sep –
    17 Oct) holds the gap whole: it counts, the window is full; the 7-day one (11–17 Oct) only its tail: 11–13
    Oct are unknown, splitting the sum would be dishonest, and there is no window — "—" with a hint which days
    are missing and when the window fills up."""
    ctx = _empty_ctx(tmp_path)
    days = [series.date_add("2026-09-10", i) for i in range(39)]                 # 10.09..18.10
    lost = set(series.date_range("2026-10-13", 7))                               # 7..13 Oct: no snapshots
    # +10 views and +1 comment a day, +200 and +8 over the gap
    views = {day: 10 * i + (120 if i > 26 else 0) for i, day in enumerate(days) if day not in lost}
    comments = {day: i for i, day in enumerate(days) if day not in lost}
    _opens_every(ctx, views, comments)
    assert habr.views_daily(ctx) == {day: 10 for day in days[:26] + days[34:38]}   # 10.09–05.10, 14–17.10
    assert habr.gaps(ctx, "views") == [("2026-10-06", "2026-10-13", 200)]
    assert habr.gaps(ctx, "comments") == [("2026-10-06", "2026-10-13", 8)]
    c = habr.card(ctx, {})
    v = c["views"]
    assert v["end"] == "2026-10-17" and v["total"] == {"7": None, "30": 420, "90": None}   # 18 × 10 + 200 + 4 × 10
    assert v["change"] == {"7": None, "30": None, "90": None}                  # previous windows are incomplete
    assert v["days"] == [["2026-10-16", 10], ["2026-10-17", 10]]
    # gap days on the line are gaps, not 200/8: the gap sum is not split by days or filled in
    assert all(dict(v["spark"])[series.date_add("2026-10-06", i)] is None for i in range(8))
    assert "estimate" not in v
    # the 7 and 90-day windows are incomplete: views get a hint, comments the same one, so it is not repeated;
    # karma growth has its own reason: no snapshot on 11 Oct (none today either, the window ends yesterday, 18 Oct)
    assert c["period"]["7"] == [_m("views", None, "no data for 11 Oct and 2 more days, the window fills up on 21 Oct"),
                                _m("publications", 0), _m("comments", None),
                                _m("karma growth", None, "no snapshot on 11 Oct")]
    assert c["period"]["30"] == [_m("views", 420), _m("publications", 0), _m("comments", 30),
                                 _m("karma growth", 0)]
    assert c["period"]["90"] == [_m("views", None, "history starts 10 Sep, the window fills up on 9 Dec"),
                                 _m("publications", 1), _m("comments", None), _m("karma growth", None)]


def test_window_hint_names_the_last_unknown_day():
    """A window becomes full when its start passes the last unknown day: the gap 6–12 Oct touches the window
    12–18 Oct with one day, so the hint has no "more days", and the window is full on 20 Oct (13–19 Oct)."""
    daily = {series.date_add("2026-10-13", i): 10 for i in range(6)}             # 13..18 Oct
    daily.update({series.date_add("2026-09-01", i): 10 for i in range(35)})     # 1 Sep..5 Oct
    spans = [("2026-10-06", "2026-10-12", 70)]
    assert habr._window(daily, spans, "2026-10-18", 7) == (None, ["2026-10-12"])
    assert habr._window_hint(daily, spans, 7) == "no data for 12 Oct, the window fills up on 20 Oct"
    assert habr._window(daily, spans, "2026-10-18", 30) == (300, [])            # 19 Sep – 5 Oct, the gap, 13–18 Oct
    assert habr._window_hint(daily, spans, 30) is None
    assert habr._window_hint({}, [], 7) is None                                  # nothing known, no hint


def test_whole_gap_inside_both_windows_keeps_change(tmp_path):
    """The gap 7–8 Oct lies whole in the previous week: it is full, and "vs previous" is counted."""
    ctx = _empty_ctx(tmp_path)
    # 4..18 Oct without 8 Oct, +10 every calendar day
    _opens_every(ctx, {series.date_add("2026-10-04", i): 10 * i for i in range(15) if i != 4})
    assert habr.gaps(ctx, "views") == [("2026-10-07", "2026-10-08", 20)]
    v = habr.card(ctx, {})["views"]
    assert v["total"] == {"7": 70, "30": None, "90": None} and v["change"]["7"] == 0.0   # 4–10 Oct: 30 + 20 + 20
    assert v["change"]["30"] is None and v["change"]["90"] is None             # no 30 or 90 days of history yet


def test_gap_with_new_post_is_one_exact_sum_not_split_by_days(tmp_path):
    """A gap in which a new post came out: the growth over the gap is one exact sum (the old article +80, the new
    post whole), it is not split by days: the block has no model of how views accumulate."""
    ctx = _empty_ctx(tmp_path)
    old = lambda v: _pub("1", "2026-09-01T00:00:00Z", v)                       # noqa: E731
    append_snapshot(ctx, "habr", "2026-10-05T17:45:00+00:00", _new([old(100)]))              # 00:45 local time, 6 Oct
    append_snapshot(ctx, "habr", "2026-10-13T17:45:00+00:00",                                  # 00:45 local, 14 Oct
                    _new([old(180), _pub("2", "2026-10-08T05:00:00Z", 1000)]))              # post on 8 Oct, 12:00 local
    assert habr.gaps(ctx, "views") == [("2026-10-06", "2026-10-13", 1080)]
    assert habr.views_daily(ctx) == {}
    assert not hasattr(habr, "gap_estimate")


def test_gap_with_odd_time_is_not_a_gap(tmp_path):
    """The night runs of 7 and 8 Oct failed, a manual one ran on 8 Oct at noon (12:00 local time): 2 days 11 h
    is neither a day nor a gap."""
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "habr", "2026-10-05T17:45:00+00:00", _new([_pub("1", "2026-09-01T00:00:00Z", 10)]))
    append_snapshot(ctx, "habr", "2026-10-08T05:00:00+00:00", _new([_pub("1", "2026-09-01T00:00:00Z", 50)]))
    assert habr.gaps(ctx, "views") == [] and habr.views_daily(ctx) == {} and habr.card(ctx, {})["views"] is None


def test_snapshot_without_list_is_not_used_for_days(tmp_path):
    """The list failed in the collector, there is no publications key: the snapshot is not full, days are not
    counted by it, and publications come from the previous full snapshot (at most 48 h old)."""
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "habr", "2026-10-17T17:45:00+00:00", _new([_pub("1", "2026-10-01T00:00:00Z", 10)]))
    broken = _new()
    del broken["publications"]
    append_snapshot(ctx, "habr", "2026-10-18T17:45:00+00:00", broken, errors={"publications": "ConnectionError"})
    assert habr.views_daily(ctx) == {}
    assert habr.recent_posts(ctx)[0]["metrics"][0] == _m("views", 10)


def test_snapshot_of_other_format_is_survived(tmp_path):
    """A snapshot without the publications list (here, three lists articles / posts / news instead of one) is not
    full: no publications or days from it, but no exception either: the profile is read, the windows are empty
    (None)."""
    other = {"followers": 5, "karma": 2, "articles": [_pub("1", "2026-10-01T00:00:00Z", 10)], "posts": [], "news": []}
    ctx = _empty_ctx(tmp_path / "a")
    append_snapshot(ctx, "habr", "2026-10-17T17:45:00+00:00", other)
    c = habr.card(ctx, habr.followers_daily(ctx))
    assert "error" not in c and c["audience"] == 5 and c["pulse"] == _m("karma", 2) and c["views"] is None
    for w in blocks.WINDOWS:
        assert c["period"][w] == [_m("views", None), _m("publications", None), _m("comments", None),
                                  _m("karma growth", None, SHORT[w])], w   # karma since 18 Oct
    assert habr.recent_posts(ctx) == blocks.no_posts() and habr.post_times(ctx) is None
    # a full snapshot the next day: no pair with the incomplete one, publications come from the full one
    ctx = _empty_ctx(tmp_path / "b")
    append_snapshot(ctx, "habr", "2026-10-17T17:45:00+00:00", other)
    append_snapshot(ctx, "habr", "2026-10-18T17:45:00+00:00", _new([_pub("1", "2026-10-01T00:00:00Z", 30)]))
    assert habr.views_daily(ctx) == {} and habr.card(ctx, {})["views"] is None
    assert [p["url"] for p in habr.recent_posts(ctx)] == ["https://habr.com/ru/articles/1/"]


def test_publication_back_dated_before_first_snapshot_is_skipped(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "habr", "2026-10-16T17:45:00+00:00", _new())
    # passed moderation back-dated: published before the first snapshot, but not in it
    append_snapshot(ctx, "habr", "2026-10-17T17:45:00+00:00",
                    _new([_pub("7", "2026-10-16T10:00:00Z", 900), _pub("8", "2026-10-17T09:00:00Z", 30)]))
    assert habr.views_daily(ctx) == {"2026-10-17": 30}


def test_karma_period_is_delta_of_daily_series(tmp_path):
    ctx = _empty_ctx(tmp_path)
    for day, karma in (("2026-10-11", 20), ("2026-10-18", 23)):
        append_snapshot(ctx, "habr", f"{day}T17:45:00+00:00", _new(karma=karma, karma_votes=5, rating=12.5,
                                                                    rating_pos=40))
    c = habr.card(ctx, habr.followers_daily(ctx))
    # the period block has the change of karma, labelled as growth; karma itself is the pulse
    assert c["period"]["7"][3] == _m("karma growth", 3)
    assert c["pulse"] == _m("karma", 23, "5 votes · rating 12.5, rank 40")
    big = _empty_ctx(tmp_path / "big")                     # thousands are grouped, like the page's numbers
    append_snapshot(big, "habr", "2026-10-18T17:45:00+00:00", _new(karma=1444, karma_votes=1898, rating=0.1,
                                                                    rating_pos=3532))
    assert habr.card(big, {})["pulse"]["hint"] == "1,898 votes · rating 0.1, rank 3,532"


@pytest.mark.parametrize("karma, expected", [
    ({"2026-10-12": 1, "2026-10-19": 4}, _m("karma growth", 3)),
    # no snapshot today: the window ends yesterday (18 Oct) and starts on 11 Oct, before the history
    ({"2026-10-12": 1, "2026-10-18": 4},
     _m("karma growth", None, "history starts 12 Oct, the window fills up on 19 Oct")),
    ({"2026-10-09": 1, "2026-10-13": 2, "2026-10-19": 4}, _m("karma growth", None, "no snapshot on 12 Oct")),
    ({"2026-10-01": 1, "2026-10-08": 2}, _m("karma growth", None, "last snapshot: 8 Oct")),
    ({}, _m("karma growth", None)),                                          # no series, nothing to explain
])
def test_karma_growth_names_why_it_is_missing(karma, expected):
    """Karma growth covers exactly the window (series.delta); without it, a hint with the reason: history shorter
    than the window (compared with the windows' end series.delta_end, not today), a gap at the window's edge, a
    stale series."""
    assert habr._karma_growth(karma, "2026-10-19", 7) == expected


def test_recent_posts_newest_first_with_article_links(ctx_hb):
    # former posts and news live under /ru/articles/ (/ru/posts/<id>/ answers 301 there)
    posts = habr.recent_posts(ctx_hb)
    assert [p["url"] for p in posts] == ["https://habr.com/ru/articles/1003/", "https://habr.com/ru/articles/1002/",
                                         "https://habr.com/ru/articles/1001/"]
    assert posts[0] == {"date": "2026-10-18T03:00:00+00:00", "text": "Example post 3",
                        "url": "https://habr.com/ru/articles/1003/",
                        "metrics": [_m("views", 60), _m("comments", 1)]}
    assert habr.recent_posts(ctx_hb, n=4)[3]["url"] == "https://habr.com/ru/articles/1004/"


def test_odd_ids_get_no_link_and_bad_dates_are_skipped(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "habr", B_TS, _new([_pub("12a", "2026-10-18T00:00:00Z", 1),
                                             _pub("5", "not a date", 1), _pub("6", "2026-10-10T00:00:00Z", 1)]))
    posts = habr.recent_posts(ctx)
    assert [(p["url"], p["text"]) for p in posts] == [(None, "t12a"), ("https://habr.com/ru/articles/6/", "t6")]


def test_note_skips_zero_counters(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "habr", B_TS, _new(counts={"articles": 71, "posts": 0, "news": 0, "comments": 195}))
    assert habr.card(ctx, {})["notes"][0] == "71 articles · 195 comments"


def test_no_snapshots_means_unknown_not_zero(tmp_path):
    ctx = _empty_ctx(tmp_path)
    c = habr.card(ctx, habr.followers_daily(ctx))
    assert c["audience"] is None and c["views"] is None and c["pulse"] == _m("karma", None)
    assert c["delta"] == {w: None for w in blocks.WINDOWS}
    for w in blocks.WINDOWS:
        assert c["period"][w] == [_m("views", None), _m("publications", None), _m("comments", None),
                                  _m("karma growth", None)], w                # nothing to explain, no hints
    assert c["notes"] == [] and c["days_since_post"] is None and c["streak"] is None and c["captured_at"] is None
    assert habr.recent_posts(ctx) == blocks.no_posts() and habr.post_times(ctx) is None


def test_window_90_right_after_connection(ctx_hb):
    """Two daily snapshots, right after connecting. Publications over 90 days are a real number: the list is
    full from the first snapshot. Growth of followers and karma, views and comments over 90 days and "vs
    previous 90" are not in history yet: None (the page shows "—"), not a number for one day; the period hint
    and the note say from which day history builds up and when the window fills up."""
    c = habr.card(ctx_hb, habr.followers_daily(ctx_hb))
    assert c["delta"]["90"] is None and c["period"]["90"][3] == _m("karma growth", None)
    assert c["views"]["change"]["90"] is None and c["views"]["total"]["90"] is None
    assert c["period"]["90"][0] == _m("views", None, SHORT["90"])
    assert c["period"]["90"][2] == _m("comments", None)                       # the same hint sits on the first
    assert c["period"]["90"][1] == _m("publications", 4) and c["period"]["30"][1] == _m("publications", 3)
    assert HISTORY_NOTE in c["notes"]


def test_views_and_comments_need_the_whole_window(tmp_path):
    """10 days of history (snapshots 9–19 Oct, +100 views and +1 comment a day): the 7-day window is a real sum,
    the 30 and 90-day ones are None with a hint from which day history builds up and when the window fills up:
    a 10-day sum under a 30-day label would be a substitution. One hint covers views, comments and karma
    growth: it sits on the first metric."""
    ctx = _empty_ctx(tmp_path)
    days = series.date_range(ctx.today, 11)
    _opens_every(ctx, {day: 100 * i for i, day in enumerate(days)}, {day: i for i, day in enumerate(days)})
    c = habr.card(ctx, habr.followers_daily(ctx))
    v = c["views"]
    assert v["end"] == "2026-10-18" and v["total"] == {"7": 700, "30": None, "90": None}
    assert v["change"] == {"7": None, "30": None, "90": None}                    # no previous week in history
    assert c["period"]["7"] == [_m("views", 700), _m("publications", 0), _m("comments", 7),
                                _m("karma growth", 0)]
    assert c["period"]["30"] == [_m("views", None, "history starts 9 Oct, the window fills up on 8 Nov"),
                                 _m("publications", 0), _m("comments", None), _m("karma growth", None)]
    assert c["period"]["90"] == [_m("views", None, "history starts 9 Oct, the window fills up on 7 Jan"),
                                 _m("publications", 1), _m("comments", None), _m("karma growth", None)]


def test_window_90_after_half_a_year_of_history(tmp_path):
    """182 daily snapshots (half a year, without lists_at and counts, as early collector versions wrote): the
    90-day window is real everywhere — followers and karma growth, views and comments over 90 days, "vs previous
    90" (needs 180 days of history), publications; no history note any more."""
    ctx = _empty_ctx(tmp_path)
    days = series.date_range(ctx.today, 182)
    views = 1000
    for i, day in enumerate(days):
        pubs = [_pub("1", "2026-01-15T00:00:00Z", views, i)]                      # +1 comment a day
        if i > 121:
            pubs.append(_pub("2", f"{days[121]}T05:00:00Z", 0))                   # published 60 days ago
        append_snapshot(ctx, "habr", f"{series.date_add(day, -1)}T17:45:00+00:00",   # 00:45 local time of day
                        _new(pubs, followers=500 + i, karma=10 + i // 3))
        views += 20 if i >= 91 else 10        # views of day days[i]: the last 90 days twice the previous ones
    c = habr.card(ctx, habr.followers_daily(ctx))
    v = c["views"]
    assert v["end"] == days[-2]                                                   # yesterday is the last full day
    assert v["total"] == {"7": 140, "30": 600, "90": 1800}
    assert v["change"] == {"7": 0.0, "30": 0.0, "90": 1.0}
    assert len(v["spark"]) == blocks.SPARK_DAYS and {val for _, val in v["spark"]} == {20}
    assert c["delta"] == {"7": 7, "30": 30, "90": 90}
    assert c["period"]["90"] == [_m("views", 1800), _m("publications", 1), _m("comments", 90),
                                 _m("karma growth", (10 + 181 // 3) - (10 + 91 // 3))]
    assert c["period"]["30"][1] == _m("publications", 0) and c["days_since_post"] == 60
    assert c["notes"] == []


def test_history_note_until_longest_window_fills(tmp_path):
    """The note stays until the SPARK_DAYS-day window lies in history whole; on the day it names, 90-day growth
    is already real, and the day before it is None. The window ends where growth's does (series.delta_end):
    yesterday while there is no snapshot today, and the note stays, otherwise the 90-day "—" would be
    unexplained."""
    def card_since(age: int, last: int = 0) -> dict:
        """A card from two snapshots: the first age days ago (100 followers), the second last days ago (130)."""
        ctx = _empty_ctx(tmp_path / f"{age}-{last}")
        for day, followers in ((series.date_add(ctx.today, -age), 100), (series.date_add(ctx.today, -last), 130)):
            append_snapshot(ctx, "habr", f"{series.date_add(day, -1)}T17:45:00+00:00", _new(followers=followers))
        return habr.card(ctx, habr.followers_daily(ctx))

    c = card_since(89)                                                            # since 22 Jul: full tomorrow
    assert c["notes"] == ["Habr does not provide past days: history starts 22 Jul, the 90-day window fills up on 20 Oct"]
    # snapshots 89 days apart give no 30-day growth: there is no snapshot on 19 Sep
    assert c["delta"]["90"] is None and c["delta"]["30"] is None
    assert c["period"]["30"][3] == _m("karma growth", None, "no snapshot on 19 Sep")
    c = card_since(90)                                                            # since 21 Jul: full today
    assert c["notes"] == [] and c["delta"]["90"] == 30
    c = card_since(90, last=1)                         # no snapshot today yet: the window ends yesterday, 18 Oct
    assert c["notes"] == ["Habr does not provide past days: history starts 21 Jul, the 90-day window fills up on 19 Oct"]
    assert c["delta"]["90"] is None and c["period"]["90"][3]["value"] is None
    assert c["period"]["90"][0]["hint"] == "history starts 21 Jul, the window fills up on 19 Oct"


def test_card_survives_failing_secondary_parts(ctx_hb, monkeypatch, capsys):
    monkeypatch.setattr(habr, "increments", lambda *a: 1 / 0)
    monkeypatch.setattr(habr, "_profile", lambda *a: 1 / 0)
    monkeypatch.setattr(habr, "_history_note", lambda *a: 1 / 0)
    c = habr.card(ctx_hb, habr.followers_daily(ctx_hb))
    assert "error" not in c and c["audience"] == 310 and c["views"] is None
    assert c["period"]["7"][0] == _m("views", None) and c["pulse"] == _m("karma", None) and c["notes"] == []
    assert c["streak"] == 1 and "ZeroDivisionError" in capsys.readouterr().err


def test_build_wires_habr_card_posts_health_and_content(ctx_all):
    # Habr snapshots of its own (fixtures/habr): wiring through render.build does not depend on the shared fixture
    shutil.copyfile(FIXTURES / "habr" / "habr.jsonl", ctx_all.data_dir / "habr.jsonl")
    data = render.build(ctx_all)
    assert data["order"][-1] == "habr" and data["colors"]["habr"] == "#e3e35a"
    card = data["cards"]["habr"]
    assert card["audience"] == 310 and card["handle"] == "@example_user"
    assert list(card["period"]) == list(card["delta"]) == list(card["views"]["total"]) == list(blocks.WINDOWS)
    assert data["posts"]["habr"][0]["url"].endswith("/articles/1003/")
    row = next(r for r in data["health"] if r["key"] == "habr")
    assert (row["title"], row["status"], row["threshold_h"]) == ("Habr", "ok", 26)
    assert data["overview"]["content_weeks"]["series"]["habr"][-2] == 2          # 15 and 18 Oct
    assert data["charts"]["followers_daily"]["habr"][-1] == ["2026-10-19", 310]


def test_plural_matches_frontend_rules():
    """The Russian page picks the form of "{n} votes" by the same rule as web/app.js: one, few, many."""
    rule = i18n.PLURAL_RULES["ru"][1]
    forms = ("one", "few", "many")
    assert [forms[rule(n)] for n in (0, 1, 2, 4, 5, 11, 12, 14, 21, 22, 61, 111, 1001)] == [
        "many", "one", "few", "few", "many", "many", "many", "many", "one", "few",
        "one", "many", "one"]


def test_post_published_during_the_run_counts_whole_from_lists_at(tmp_path):
    """captured_at is set after all requests. A post published between the list request and emit is missing from
    the earlier snapshot, though it came out "before" its captured_at: the lists_at boundary counts it."""
    ctx = _empty_ctx(tmp_path)
    early = _new([_pub("1", "2026-10-01T00:00:00Z", 10)])
    early["lists_at"] = "2026-10-16T17:45:00+00:00"
    append_snapshot(ctx, "habr", "2026-10-16T17:46:10+00:00", early)          # emit 70 s after the lists
    append_snapshot(ctx, "habr", "2026-10-17T17:46:10+00:00",
                    _new([_pub("1", "2026-10-01T00:00:00Z", 15), _pub("2", "2026-10-16T17:45:30Z", 80)]))
    assert habr.views_daily(ctx) == {"2026-10-17": 85}                         # 5 + 80 whole


def test_day_without_a_single_number_is_unknown_not_zero(tmp_path):
    """The field is gone from every publication (the format changed): no day; no publications at all: an honest 0."""
    ctx = _empty_ctx(tmp_path / "a")
    append_snapshot(ctx, "habr", "2026-10-16T17:45:00+00:00", _new([_pub("1", "2026-10-01T00:00:00Z", 10)]))
    append_snapshot(ctx, "habr", "2026-10-17T17:45:00+00:00", _new([_pub("1", "2026-10-01T00:00:00Z", None)]))
    assert habr.views_daily(ctx) == {} and habr.card(ctx, {})["views"] is None
    ctx = _empty_ctx(tmp_path / "b")
    append_snapshot(ctx, "habr", "2026-10-16T17:45:00+00:00", _new())
    append_snapshot(ctx, "habr", "2026-10-17T17:45:00+00:00", _new())
    assert habr.views_daily(ctx) == {"2026-10-17": 0}
