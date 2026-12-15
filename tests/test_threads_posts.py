"""The collector collectors/threads_posts.py: own Threads posts of 13 weeks (91 days) and metrics of the fresh ones.

API answers are invented, in the shape of real ones: the /me/threads list in pages with the cursor
paging.cursors.after, /{id}/insights metrics in data[].values[0].value (period lifetime).
"""
import json
import sys
import types
from datetime import datetime, timedelta, timezone

import pytest

from conftest import NOW, load_collector

TOKEN = "THAAfake-posts-token-0003"
DAY = 86400
METRICS = "views,likes,replies,reposts,quotes"


@pytest.fixture
def m():
    return load_collector("threads_posts")


class ReadTimeout(Exception):
    pass


class HTTPError(Exception):
    """As in requests: str(e) is the URL with the token, the answer is in e.response."""

    def __init__(self, status, message):
        super().__init__(f"{status} Server Error for url: https://graph.threads.net/v1.0/me/threads?access_token={TOKEN}")
        self.response = types.SimpleNamespace(status_code=status, json=lambda: {"error": {"message": message}})


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now


def raw_post(n: int, age_days: float, now: datetime = NOW, **fields) -> dict:
    """A post of the /me/threads list: published age_days days before now; fields on top."""
    ts = now - timedelta(days=age_days)
    return {"id": f"1789000000000{n:04d}", "permalink": f"https://www.threads.com/@example_user/post/ExamplePost{n:02d}",
            "timestamp": ts.strftime("%Y-%m-%dT%H:%M:%S+0000"), "text": f"Example post {n}",
            "media_type": "TEXT_POST", "is_quote_post": False, **fields}


def insights(views=100, likes=5, replies=1, reposts=0, quotes=0, skip=()) -> dict:
    values = {"views": views, "likes": likes, "replies": replies, "reposts": reposts, "quotes": quotes}
    return {"data": [{"name": name, "period": "lifetime", "values": [{"value": value}], "title": name,
                      "description": "", "id": f"x/insights/{name}/lifetime"}
                     for name, value in values.items() if name not in skip]}


class Api:
    """Threads API without network. pages: list answers in request order: (posts, after cursor | None),
    a raw answer body (dict) or an exception; answers: the /insights answer by post id (insights() by default)
    or an exception; me: the /me answer or an exception."""

    def __init__(self, pages, answers=None, me=None, clock=None, tick=0.0):
        self.pages, self.answers, self.clock, self.tick = list(pages), answers or {}, clock, tick
        self.me = me if me is not None else {"id": "1", "username": "example_user"}
        self.calls = []

    def get(self, url, params, headers=None, timeout=None):
        self.calls.append({"url": url, "params": dict(params), "headers": headers, "timeout": timeout})
        if self.clock is not None:
            self.clock.now += self.tick
        if url.endswith("/me/threads"):
            page = self.pages[len(self.list_calls()) - 1]
            if isinstance(page, Exception):
                raise page
            if isinstance(page, dict):        # a raw answer body
                return page
            data, cursor = page
            body = {"data": data}
            if cursor:
                body["paging"] = {"cursors": {"before": "b", "after": cursor}}
            return body
        answer = self.me if url.endswith("/me") else self.answers.get(url.split("/")[-2], insights())
        if isinstance(answer, Exception):
            raise answer
        return answer

    def install(self, monkeypatch):
        """Install itself as the requests module for main()."""
        def get(url, params=None, headers=None, timeout=None):
            return Resp(self.get(url, params, headers, timeout))
        monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(get=get))
        return self

    def list_calls(self):
        return [c for c in self.calls if c["url"].endswith("/me/threads")]

    def insight_ids(self):
        return [c["url"].split("/")[-2] for c in self.calls if c["url"].endswith("/insights")]


class Resp:
    status_code = 200

    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self.payload


def _collect(m, api, now=NOW):
    return m.collect(api.get, now, lambda e: m.error_text(e, TOKEN))


def _creds(tmp_path) -> str:
    path = tmp_path / "threads.json"
    path.write_text(json.dumps({"access_token": TOKEN, "user_id": "1"}), encoding="utf-8")
    return str(path)


def _run(m, capsys, path) -> tuple[int, dict | None, str]:
    code = m.main(["--creds", path])
    out, err = capsys.readouterr()
    assert TOKEN[:8] not in out + err
    return code, (json.loads(out) if out else None), err


# --- post list ---

def test_collects_pages_skips_reposts_cuts_text(m, monkeypatch):
    monkeypatch.setattr(m, "LATEST", 2)
    api = Api([
        ([raw_post(1, 0.5, text="é" * 120), raw_post(9, 1, media_type="REPOST_FACADE", text=None),
          raw_post(2, 2, media_type="IMAGE", is_quote_post=True, text=None)], "c1"),
        ([raw_post(3, 40), raw_post(4, 89)], None),
    ])
    data, errors = _collect(m, api)
    assert errors == {} and data["username"] == "example_user"
    assert [p["id"] for p in data["posts"]] == ["17890000000000001", "17890000000000002",
                                                "17890000000000003", "17890000000000004"]   # no repost of others
    assert data["posts"][0] == {
        "id": "17890000000000001", "timestamp": (NOW - timedelta(days=0.5)).isoformat(timespec="seconds"),
        "permalink": "https://www.threads.com/@example_user/post/ExamplePost01", "text": "é" * 80,
        "media_type": "TEXT_POST", "is_quote_post": False,
        "views": 100, "likes": 5, "replies": 1, "reposts": 0, "quotes": 0}
    quote = data["posts"][1]
    assert (quote["text"], quote["media_type"], quote["is_quote_post"], quote["views"]) == ("", "IMAGE", True, 100)
    old = data["posts"][2]
    assert [old[k] for k in ("views", "likes", "replies", "reposts", "quotes")] == [None] * 5   # older than 30 days
    first, second = api.list_calls()
    since = int(NOW.timestamp()) - 91 * DAY          # 13 weeks of the posting activity charts
    assert first["params"] == {"fields": "id,permalink,timestamp,text,media_type,is_quote_post",
                               "since": since, "limit": 100}
    assert second["params"] == {**first["params"], "after": "c1"}
    assert first["url"] == "https://graph.threads.net/v1.0/me/threads"
    assert api.insight_ids() == ["17890000000000001", "17890000000000002"]
    asked = [c for c in api.calls if c["url"].endswith("/insights")]
    assert all(c["params"] == {"metric": METRICS} for c in asked)
    assert asked[0]["url"] == "https://graph.threads.net/v1.0/17890000000000001/insights"


def test_duplicates_and_posts_before_window_are_dropped(m):
    api = Api([([raw_post(1, 1), raw_post(2, 91.01), {"id": "x"}, "junk", raw_post(3, 2, timestamp="yesterday")], "c1"),
               ([raw_post(1, 1)], None)])
    data, errors = _collect(m, api)
    assert errors == {} and [p["id"] for p in data["posts"]] == ["17890000000000001"]


@pytest.mark.parametrize("offset", [-12, 0, 7, 14])
def test_first_snapshot_covers_all_13_weeks_of_the_page(m, offset):
    # the worst moment is Sunday evening, local time: the earliest of 13 ISO weeks (this one and
    # 12 past ones) began 90 days and almost a day ago. A post in the first minute of that week
    # must make it into the very first snapshot, otherwise its bar is undercounted
    tz = timezone(timedelta(hours=offset))
    now = datetime(2026, 10, 25, 23, 59, tzinfo=tz)                   # Sunday, W43
    monday = datetime(2026, 7, 27, 0, 1, tzinfo=tz)                   # Monday of W31: 43 − 12
    assert now.isocalendar()[1] - 12 == monday.isocalendar()[1] == 31
    old = {"id": "17890000000000031", "permalink": "https://www.threads.com/@example_user/post/ExamplePost31",
           "timestamp": monday.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000"),
           "text": "Example post 31", "media_type": "TEXT_POST", "is_quote_post": False}
    data, errors = _collect(m, Api([([old], None)]), now=now.astimezone(timezone.utc))
    assert errors == {} and [p["id"] for p in data["posts"]] == ["17890000000000031"]


def test_page_cap_is_reported(m):
    pages = [([raw_post(n, n / 10)], f"c{n}") for n in range(1, 20)]   # there is always a cursor
    api = Api(pages)
    data, errors = _collect(m, api)
    assert len(api.list_calls()) == m.MAX_PAGES == 10 and len(data["posts"]) == 10
    assert errors == {"posts": m.TOO_MANY}


@pytest.mark.parametrize("second", [([], "c2"), ([raw_post(2, 2)], "c1")])   # an empty page or the same cursor
def test_paging_stops_on_empty_page_or_repeated_cursor(m, second):
    api = Api([([raw_post(1, 1)], "c1"), second, ([raw_post(3, 3)], None)])
    data, errors = _collect(m, api)
    assert len(api.list_calls()) == 2 and errors == {} and "17890000000000003" not in [p["id"] for p in data["posts"]]


def test_later_page_failure_keeps_earlier_posts(m):
    api = Api([([raw_post(1, 1), raw_post(2, 2)], "c1"), ReadTimeout()])
    data, errors = _collect(m, api)
    assert errors == {"posts": "ReadTimeout"} and len(data["posts"]) == 2 and data["posts"][0]["views"] == 100


def test_first_page_failure_raises(m):
    with pytest.raises(ReadTimeout):
        _collect(m, Api([ReadTimeout()]))


# --- post metrics ---

def test_insights_partial_failures_are_counted(m):
    api = Api([([raw_post(1, 1), raw_post(2, 2), raw_post(3, 3), raw_post(4, 4)], None)], answers={
        "17890000000000001": HTTPError(500, "An unknown error has occurred."),
        "17890000000000002": insights(skip=("quotes",)),           # one metric missing: not a failure
        "17890000000000003": {"data": []},                         # no metric at all: a failure
    })
    data, errors = _collect(m, api)
    assert errors == {"insights": "2 of 4 without metrics: HTTPError HTTP 500: An unknown error has occurred."}
    posts = {p["id"][-1]: p for p in data["posts"]}
    assert posts["1"]["views"] is None and posts["3"]["views"] is None
    assert (posts["2"]["views"], posts["2"]["quotes"]) == (100, None)
    assert posts["4"]["likes"] == 5


def test_latest_posts_get_metrics_at_any_age(m):
    """An account with a pause of more than a month: the latest posts on the page still have numbers."""
    api = Api([([raw_post(n, 35 + n) for n in range(1, 13)], None)])
    data, errors = _collect(m, api)
    assert errors == {} and m.LATEST == 10
    assert [p["views"] for p in data["posts"]] == [100] * 10 + [None] * 2


def test_insights_for_latest_and_fresh_posts_without_repeats(m, monkeypatch):
    monkeypatch.setattr(m, "LATEST", 1)
    api = Api([([raw_post(1, 1), raw_post(2, 29), raw_post(3, 31)], None)])
    data, errors = _collect(m, api)
    assert errors == {} and api.insight_ids() == ["17890000000000001", "17890000000000002"]
    assert [p["views"] for p in data["posts"]] == [100, 100, None]


def test_insights_only_for_newest_fresh_posts(m, monkeypatch):
    monkeypatch.setattr(m, "INSIGHTS_MAX", 2)
    api = Api([([raw_post(1, 1), raw_post(2, 2), raw_post(3, 3), raw_post(4, 31)], None)])
    data, errors = _collect(m, api)
    assert errors == {} and api.insight_ids() == ["17890000000000001", "17890000000000002"]
    assert [p["views"] for p in data["posts"]] == [100, 100, None, None]


def test_insights_take_total_value_shape_too(m):
    answer = {"data": [{"name": "views", "total_value": {"value": 42}}, {"name": "likes", "values": []},
                       {"name": "shares", "values": [{"value": 7}]}]}
    assert m.parse_post_insights(answer) == {"views": 42, "likes": None, "replies": None, "reposts": None, "quotes": None}
    with pytest.raises(m.BadAnswer):
        m.parse_post_insights({"data": [{"name": "views", "values": [{"value": "many"}]}]})


def test_username_failure_keeps_posts(m):
    data, errors = _collect(m, Api([([raw_post(1, 1)], None)], me=ReadTimeout()))
    assert errors == {"username": "ReadTimeout"} and data["username"] is None and len(data["posts"]) == 1
    data, errors = _collect(m, Api([([], None)], me={"id": "1"}))
    assert errors == {"username": "no username in the response"} and data == {"username": None, "posts": []}


@pytest.mark.parametrize("value, expected", [
    ("2026-10-18T07:00:00+0000", "2026-10-18T07:00:00+00:00"),
    ("2026-10-18T07:00:00Z", "2026-10-18T07:00:00+00:00"),
    ("2026-10-18T14:00:00+07:00", "2026-10-18T07:00:00+00:00"),
    ("2026-10-18T07:00:00", "2026-10-18T07:00:00+00:00"),         # no offset: UTC
    ("9999-12-31T23:59:59-23:59", None),                          # in UTC already the year 10000
    ("yesterday", None),
    (1790000000, None),
])
def test_parse_time(m, value, expected):
    got = m.parse_time(value)
    assert (got.isoformat() if got else None) == expected


# --- main: arguments, keys, token, budget ---

def test_main_prints_one_snapshot_line(m, tmp_path, monkeypatch, capsys):
    now = datetime.now(timezone.utc)
    api = Api([([raw_post(1, 1, now), raw_post(2, 45, now)], None)]).install(monkeypatch)
    code, snap, err = _run(m, capsys, _creds(tmp_path))
    assert code == 0 and err == "" and snap["v"] == 1 and snap["source"] == "threads-posts" and snap["errors"] == {}
    assert [p["views"] for p in snap["data"]["posts"]] == [100, 100]     # the latest ones at any age
    for c in api.calls:
        assert c["headers"] == {"Authorization": f"Bearer {TOKEN}"}
        assert TOKEN not in json.dumps(c["params"]) and 0 < c["timeout"] <= m.TIMEOUT


def test_main_exits_1_when_first_page_fails_without_token(m, tmp_path, monkeypatch, capsys):
    Api([HTTPError(400, f"Malformed access token {TOKEN}")]).install(monkeypatch)
    code, snap, err = _run(m, capsys, _creds(tmp_path))
    assert code == 1 and snap is None and err == "posts: HTTPError HTTP 400: Malformed access token ***\n"


def test_main_exits_1_when_list_answer_has_no_data(m, tmp_path, monkeypatch, capsys):
    Api([{"paging": {}}]).install(monkeypatch)
    code, snap, err = _run(m, capsys, _creds(tmp_path))
    assert code == 1 and snap is None and err == "posts: no data list in the response\n"


def test_budget_runs_out_mid_insights(m, tmp_path, monkeypatch, capsys):
    # requests of 50 s each: list (0), name (50), metrics of the first post (100); by 150 s the 120 s budget is spent
    now = datetime.now(timezone.utc)
    clock = Clock()
    monkeypatch.setattr(m, "time", clock)
    api = Api([([raw_post(1, 1, now), raw_post(2, 2, now), raw_post(3, 3, now)], None)],
              clock=clock, tick=50).install(monkeypatch)
    code, snap, _ = _run(m, capsys, _creds(tmp_path))
    assert code == 0 and len(api.calls) == 3 and [c["timeout"] for c in api.calls] == [20, 20, 20]
    assert snap["errors"] == {"insights": "2 of 3 without metrics: out of time (budget 120 s)"}
    assert [p["views"] for p in snap["data"]["posts"]] == [100, None, None]


@pytest.mark.parametrize("content, message", [
    (None, "FileNotFoundError"),
    ("[1, 2]", "no access_token"),
    (json.dumps({"access_token": ""}), "no access_token"),
])
def test_main_exits_1_on_bad_creds(m, tmp_path, monkeypatch, capsys, content, message):
    path = tmp_path / "threads.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    api = Api([]).install(monkeypatch)
    code, snap, err = _run(m, capsys, str(path))
    assert code == 1 and snap is None and api.calls == [] and err.strip().endswith(message)
    # the line goes to status.json and to the page: only the file name, no folders with the OS user name
    assert err.strip() == f"key file threads.json: {message}" and str(tmp_path) not in err


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])   # Notepad "UTF-8 with BOM", PowerShell 5.1
def test_creds_saved_with_bom_or_utf16_are_read(m, tmp_path, monkeypatch, capsys, encoding):
    path = tmp_path / "threads.json"
    path.write_text(json.dumps({"access_token": TOKEN, "user_id": "1"}), encoding=encoding)
    Api([([], None)]).install(monkeypatch)
    code, snap, err = _run(m, capsys, str(path))
    assert code == 0 and snap["data"]["posts"] == [] and err == ""


def test_token_pasted_with_newline_is_trimmed(m, tmp_path, monkeypatch, capsys):
    path = tmp_path / "threads.json"
    path.write_text(json.dumps({"access_token": f" {TOKEN}\n"}), encoding="utf-8")
    api = Api([([], None)]).install(monkeypatch)
    code, snap, _ = _run(m, capsys, str(path))
    assert code == 0 and snap["data"]["posts"] == []
    assert {c["headers"]["Authorization"] for c in api.calls} == {f"Bearer {TOKEN}"}


@pytest.mark.parametrize("argv", [[], ["--creds"], ["--creds", "x.json", "--utc-offset", "7"]])
def test_bad_arguments_exit_2_with_usage(m, capsys, argv):
    assert m.main(argv) == 2
    assert "usage: threads_posts.py" in capsys.readouterr().err
