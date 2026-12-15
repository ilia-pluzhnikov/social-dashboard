# tests/test_linkedin.py
import json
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
    item = {"postedAt": {"date": "2026-10-10T10:00:00Z"}, "content": "Привет " * 30,
            "engagement": {"reactions": [{"type": "LIKE", "count": 5}, {"type": "EMPATHY", "count": 2}], "comments": 3}}
    p = li.pick_post(item)
    assert p["reactions"] == 7 and p["comments"] == 3 and len(p["text"]) <= 80

def test_card_falls_back_to_connections(ctx_li_no_followers):
    c = linkedin.card(ctx_li_no_followers, {})
    assert c["audience"] == 500 and any("контакты" in n for n in c["notes"])


# --- чистые функции сборщика ---

def test_pick_profile_is_exactly_two_counters_even_when_missing():
    assert li.pick_profile({"followerCount": 0}) == {"followers": 0, "connections": None}
    assert li.pick_profile({"followerCount": "812", "connectionsCount": True}) == {"followers": None,
                                                                                 "connections": None}
    assert li.pick_profile({}) == {"followers": None, "connections": None}


QUOTE_ITEM = {   # quote-пост: свой комментарий сверху, цитируемый чужой пост — во вложенном repost
    "type": "post", "id": "7000000000000000003", "linkedinUrl": "https://www.linkedin.com/posts/example-person_x",
    "content": "  Мой комментарий к чужому посту  ",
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
    assert p == {"date": "2026-10-09T08:30:00+00:00", "text": "Мой комментарий к чужому посту",
                 "reactions": 4, "comments": 1}
    assert "SECRET" not in json.dumps(p, ensure_ascii=False) and "linkedin.com" not in json.dumps(p)


@pytest.mark.parametrize("engagement, reactions", [
    ({"likes": 9, "reactions": []}, 9),                                 # без разбивки по типам — likes
    ({"likes": 9}, 9),
    ({"likes": 9, "reactions": [{"type": "LIKE"}, "x", {"count": True}]}, 9),
    ({"likes": 9, "reactions": [{"type": "LIKE", "count": 2}, {"type": "PRAISE", "count": "5"}]}, 2),
    ({"reactions": [{"type": "LIKE", "actor": {"name": "SECRET_REACTOR"}, "count": 3}]}, 3),
    ({"comments": 1}, None),
    ({}, None),
])
def test_pick_post_reactions_sum_or_likes(engagement, reactions):
    p = li.pick_post({"postedAt": {"date": "2026-10-10T10:00:00Z"}, "content": "т", "engagement": engagement})
    assert p["reactions"] == reactions and "SECRET" not in json.dumps(p)


@pytest.mark.parametrize("posted_at, date", [
    ({"date": "2026-10-10T10:00:00Z"}, "2026-10-10T10:00:00+00:00"),
    ({"date": "2026-10-10T17:00:00.493+07:00"}, "2026-10-10T10:00:00+00:00"),
    ({"date": "2026-10-10T10:00:00"}, "2026-10-10T10:00:00+00:00"),       # без пояса — UTC
    ({"timestamp": 1791626400000}, "2026-10-10T10:00:00+00:00"),          # только ms epoch -> ISO
    ({"date": "вчера", "timestamp": 1791626400000}, "2026-10-10T10:00:00+00:00"),
    ("2026-10-10T10:00:00Z", "2026-10-10T10:00:00+00:00"),
    ({"date": "вчера"}, None),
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
    ("https://www.linkedin.com/in/%D0%BF%D1%80%D0%B8%D0%BC%D0%B5%D1%80/", "пример"),
    ("https://www.linkedin.com/in/example-person ", "example-person"),        # пробел в конце
    (" https://th.linkedin.com/in/example-person/", "example-person"),
    ("www.linkedin.com/in/example-person", "example-person"),                # без схемы
    ("linkedin.com/in/Example-Person/?trk=x", "example-person"),
    ("https://www.linkedin.com/in/ACoAAB-example", "acoaab-example"),        # не vanity — slug как есть
    ("https://www.linkedin.com/company/x", None),
    ("https://lnkd.in/x", None),
    ("lnkd.in/x", None),
    ("https://www.linkedin.com/in/", None),
    ("не ссылка", None),
])
def test_own_slug(url, slug):
    assert li.own_slug(url) == slug


# --- сборщик без сети — подставной requests ---

TOKEN = "apify_api_fake-token-1"            # короткий: не похож на шаблоны secret_scan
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


POST_ITEMS = [_item("2026-10-18", "Пример поста 1", 7, 3), QUOTE_ITEM, _item("2026-10-01", "", 20, 4)]
POSTS = [{"date": "2026-10-18T09:00:00+00:00", "text": "Пример поста 1", "reactions": 7, "comments": 3},
         {"date": "2026-10-09T08:30:00+00:00", "text": "Мой комментарий к чужому посту", "reactions": 4,
          "comments": 1},
         {"date": "2026-10-01T09:00:00+00:00", "text": "", "reactions": 20, "comments": 4}]
FOREIGN_ITEM = _item("2026-10-17", "SECRET_FOREIGN_TEXT", 300, 40, author="someone-else",
                     repostedBy={"publicIdentifier": "example-person"})


class HTTPError(Exception):
    """Как requests.HTTPError: в тексте URL запроса, в response — код и error.message Apify."""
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
            raise self.payload                   # тело не JSON
        return self.payload


class ReadTimeout(Exception):
    pass


class FakeApify:
    """requests без сети: один POST на прогон. answer — список items (или Resp), fail — исключение сети."""

    def __init__(self, answer=None, fail=None):
        self.answer, self.fail, self.calls = answer, fail, []

    def post(self, url, headers=None, json=None, timeout=None, params=None, data=None):
        self.calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout,
                           "params": params, "data": data})
        if self.fail is not None:
            raise self.fail
        return self.answer if isinstance(self.answer, Resp) else Resp(self.answer)


def _setup(tmp_path, monkeypatch, apify, apify_creds=None) -> FakeApify:
    """Файл ключей tmp_path/apify.json (apify_creds — его содержимое) и requests без сети."""
    (tmp_path / "apify.json").write_text(json.dumps({"api_token": TOKEN} if apify_creds is None else apify_creds),
                                         encoding="utf-8")
    monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(post=apify.post))
    return apify


def _args(tmp_path, mode, *extra, profile_url=PROFILE_URL) -> list[str]:
    """Аргументы как у раннера: режим, файл ключей, адрес профиля, затем extra."""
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
    assert call["params"] == PARAMS                                      # потолок расхода — 0,10 $ по умолчанию
    assert call["headers"] == {"Authorization": f"Bearer {TOKEN}"}       # токен — только заголовком
    assert call["timeout"] == (10, 320) and call["data"] is None
    assert TOKEN not in call["url"] + json.dumps(call["json"]) + json.dumps(call["params"])


@pytest.mark.parametrize("value, cap", [("0.25", 0.25), ("1", 1.0), ("5", 5.0), ("0.02", 0.02)])
def test_max_usd_caps_the_run_in_query_not_in_actor_input(tmp_path, monkeypatch, capsys, value, cap):
    # maxTotalChargeUsd — параметр запуска: в теле он ушёл бы актору и ничего бы не ограничил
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
    ["profile", "--max-usd", "0.003"],                     # профиль — ~0,004 $
    ["posts", "--max-usd", "0.019"],                       # 10 постов — ~0,02 $
    ["posts", "--max-posts", "100"],                       # затравка на 100 — ~0,20 $ при потолке 0,10 по умолчанию
])
def test_cap_below_expected_price_is_refused_before_request(tmp_path, monkeypatch, capsys, argv):
    # Apify оборвал бы запуск на потолке, а оборванный снимок постов выглядел бы полной лентой
    apify = _setup(tmp_path, monkeypatch, FakeApify(POST_ITEMS))
    code, out, err = _run(_args(tmp_path, *argv), capsys)
    assert (code, out) == (2, "") and "ниже ожидаемой цены запуска" in err and apify.calls == []


def test_foreign_post_is_left_out_and_noted(tmp_path, monkeypatch, capsys):
    # репост, проскочивший includeReposts=false: автор — не владелец профиля
    _setup(tmp_path, monkeypatch, FakeApify([FOREIGN_ITEM, *POST_ITEMS]))
    code, out, _ = _run(_args(tmp_path, "posts"), capsys)
    snap = json.loads(out)
    assert code == 0 and snap["data"]["posts"] == POSTS
    assert snap["errors"] == {"posts": "пропущено постов другого автора: 1"}
    assert "SECRET" not in out


# защита от чужих постов сама по себе никогда не роняет режим
NO_MATCH = ("author.publicIdentifier ≠ slug из --profile-url у всех {} постов — фильтр отключён, "
            "проверьте адрес профиля")
NO_SLUG = "slug не извлечён из --profile-url — фильтр по автору не применён"


@pytest.mark.parametrize("profile_url", [
    "https://www.linkedin.com/in/example-person ",          # пробел в конце: аргумент обрезается
    " www.linkedin.com/in/example-person/",                 # без схемы
    "https://th.linkedin.com/in/EXAMPLE-PERSON/?trk=x",
])
def test_profile_url_variants_still_filter_foreign_posts(tmp_path, monkeypatch, capsys, profile_url):
    apify = _setup(tmp_path, monkeypatch, FakeApify([FOREIGN_ITEM, *POST_ITEMS]))
    snap = _snap(capsys, _args(tmp_path, "posts", profile_url=profile_url))
    assert snap["data"]["posts"] == POSTS and snap["errors"] == {"posts": "пропущено постов другого автора: 1"}
    assert apify.calls[0]["json"]["targetUrls"] == [profile_url.strip()]


@pytest.mark.parametrize("profile_url, ident", [
    ("https://www.linkedin.com/in/пример", "%D0%BF%D1%80%D0%B8%D0%BC%D0%B5%D1%80"),     # ident %-кодирован, slug — нет
    ("https://www.linkedin.com/in/%D0%9F%D1%80%D0%B8%D0%BC%D0%B5%D1%80/", " Пример "),  # и наоборот
])
def test_percent_encoded_identifier_matches_either_side(tmp_path, monkeypatch, capsys, profile_url, ident):
    own = {**_item("2026-10-18", "Пример поста 1", 7, 3), "author": {"publicIdentifier": ident}}
    _setup(tmp_path, monkeypatch, FakeApify([own, FOREIGN_ITEM]))
    snap = _snap(capsys, _args(tmp_path, "posts", profile_url=profile_url))
    assert snap["data"]["posts"] == POSTS[:1] and snap["errors"] == {"posts": "пропущено постов другого автора: 1"}


def test_no_author_match_disables_filter_and_keeps_posts(tmp_path, monkeypatch, capsys):
    # не-vanity адрес (/in/ACoAA…): ни один пост не совпал — это неверный slug, а не чужие посты
    _setup(tmp_path, monkeypatch, FakeApify(POST_ITEMS))
    snap = _snap(capsys, _args(tmp_path, "posts", profile_url="https://www.linkedin.com/in/ACoAAB-example"))
    assert snap["data"]["posts"] == POSTS and snap["errors"] == {"posts": NO_MATCH.format(3)}


def test_only_mismatched_posts_do_not_exit_1(tmp_path, monkeypatch, capsys):
    no_author = {k: v for k, v in _item("2026-10-18", "Пример поста 1", 7, 3).items() if k != "author"}
    _setup(tmp_path, monkeypatch, FakeApify([FOREIGN_ITEM, no_author, FOREIGN_ITEM]))
    snap = _snap(capsys, _args(tmp_path, "posts"))
    assert len(snap["data"]["posts"]) == 3 and snap["errors"] == {"posts": NO_MATCH.format(2)}


def test_unparsable_profile_url_keeps_all_posts_and_notes_it(tmp_path, monkeypatch, capsys):
    _setup(tmp_path, monkeypatch, FakeApify([FOREIGN_ITEM, *POST_ITEMS]))
    snap = _snap(capsys, _args(tmp_path, "posts", profile_url="https://lnkd.in/x"))
    assert len(snap["data"]["posts"]) == 4 and snap["errors"] == {"posts": NO_SLUG}


def test_items_without_author_are_kept(tmp_path, monkeypatch, capsys):
    no_author = {k: v for k, v in _item("2026-10-18", "Пример поста 1", 7, 3).items() if k != "author"}
    _setup(tmp_path, monkeypatch, FakeApify([no_author, QUOTE_ITEM]))
    snap = _snap(capsys, _args(tmp_path, "posts"))
    assert snap["data"]["posts"] == POSTS[:2] and snap["errors"] == {}


def test_cred_and_url_values_are_stripped(tmp_path, monkeypatch, capsys):
    apify = _setup(tmp_path, monkeypatch, FakeApify([PROFILE_ITEM]), apify_creds={"api_token": f" {TOKEN}\n"})
    _snap(capsys, _args(tmp_path, "profile", profile_url=f"{PROFILE_URL}  "))
    assert apify.calls[0]["headers"] == {"Authorization": f"Bearer {TOKEN}"}
    assert apify.calls[0]["json"]["queries"] == [PROFILE_URL]


def test_no_posts_is_an_empty_list_noted_in_errors(tmp_path, monkeypatch, capsys):
    # пустой список — данные («постов нет»), но у профиля с постами это скорее сбой: виден в здоровье
    _setup(tmp_path, monkeypatch, FakeApify([]))
    snap = _snap(capsys, _args(tmp_path, "posts"))
    assert snap["data"] == {"posts": [], "max_posts": 10, "truncated": False}
    assert snap["errors"] == {"posts": "пустой ответ"}


def test_post_without_expected_fields_goes_to_errors(tmp_path, monkeypatch, capsys):
    broken = {"content": "без даты и счётчиков", "author": {"publicIdentifier": "example-person"}}
    no_comments = _item("2026-10-18", "Пример поста 1", 7, 3)
    no_comments["engagement"] = {"likes": 7}
    _setup(tmp_path, monkeypatch, FakeApify([no_comments, broken, "не пост"]))
    snap = _snap(capsys, _args(tmp_path, "posts"))
    assert snap["errors"] == {"posts": "нет полей: postedAt, engagement.likes, engagement.comments"}
    assert snap["data"]["posts"] == [{**POSTS[0], "comments": None},
                                     {"date": None, "text": "без даты и счётчиков", "reactions": None,
                                      "comments": None}]


def test_profile_without_followers_keeps_connections_and_notes_it(tmp_path, monkeypatch, capsys):
    item = {k: v for k, v in PROFILE_ITEM.items() if k != "followerCount"}
    _setup(tmp_path, monkeypatch, FakeApify([item]))
    snap = _snap(capsys, _args(tmp_path, "profile"))
    assert snap["data"] == {"followers": None, "connections": 500}
    assert snap["errors"] == {"profile": "нет поля followerCount"}


@pytest.mark.parametrize("items, problem", [
    ([{"firstName": "SECRET_FIRST"}], "нет полей: followerCount, connectionsCount"),
    ([], "пустой ответ"),
    (["строка", None], "пустой ответ"),
    ({"error": {"message": "SECRET_BODY"}}, "ответ не список"),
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
    (Resp(ValueError("не JSON"), 502), None, "HTTPError HTTP 502: "),
    (Resp(ValueError("не JSON")), None, "ValueError"),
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


LONG_TOKEN = "apify_api_L" + "q" * 200       # ≥ 200 символов, шаблонам secret_scan не отвечает


@pytest.mark.parametrize("pad", [0, 150, 170, 176])     # от токена после обрезки до 200 остаётся 180, 30, 10, 4
def test_long_token_quoted_in_error_is_cut_by_prefix(tmp_path, monkeypatch, capsys, pad):
    answer = Resp({"error": {"type": "x", "message": "a" * pad + LONG_TOKEN}}, 401)
    _setup(tmp_path, monkeypatch, FakeApify(answer), apify_creds={"api_token": LONG_TOKEN})
    code, out, err = _run(_args(tmp_path, "profile"), capsys, secrets=(LONG_TOKEN,))
    assert (code, out) == (1, "") and err.strip() == "profile: HTTPError HTTP 401: " + "a" * pad + "***"
    assert "qqqq" not in err


@pytest.mark.parametrize("apify_creds, message", [
    ({}, "apify.json: нет поля api_token"),
    ({"api_token": ""}, "apify.json: нет поля api_token"),
    ({"api_token": 7}, "apify.json: нет поля api_token"),
    ({"api_token": "  \n"}, "apify.json: нет поля api_token"),
    (["x"], "apify.json: не объект"),
])
def test_missing_cred_field_exits_1_naming_only_file_and_field(tmp_path, monkeypatch, capsys, apify_creds, message):
    apify = _setup(tmp_path, monkeypatch, FakeApify([PROFILE_ITEM]), apify_creds)
    code, out, err = _run(_args(tmp_path, "profile"), capsys)
    assert (code, out, err.strip()) == (1, "", f"profile: {message}") and apify.calls == []


@pytest.mark.parametrize("content, message", [
    (None, "apify.json: FileNotFoundError"),
    ('{"api_token": "' + TOKEN + '", ', "apify.json: JSONDecodeError"),   # текст цитировал бы кред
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
    # голого python в macOS и Linux часто нет, а в Windows это глобальный Python без requests
    venv = ".venv\\Scripts\\python.exe" if sys.platform == "win32" else ".venv/bin/python"
    assert f"{venv} -m pip install -r requirements.txt" in err


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])   # Блокнот «UTF-8 с BOM», PowerShell 5.1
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
    ["profile", "--profile-url", PROFILE_URL],                    # нет --creds
    ["profile", "--creds", "apify.json"],                         # нет --profile-url
    ["profile", "--creds", "apify.json", "--profile-url", "  "],  # пустой адрес
])
def test_required_flags_exit_2(monkeypatch, capsys, argv):
    apify = FakeApify([PROFILE_ITEM])
    monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(post=apify.post))
    code, out, err = _run(argv, capsys)
    assert (code, out) == (2, "") and err.startswith("usage: linkedin.py") and apify.calls == []


@pytest.mark.parametrize("n", ["1", "40", "100"])
def test_max_posts_sets_actor_limit_once(tmp_path, monkeypatch, capsys, n):
    # разовая затравка истории: тот же актор и вход, меняется только maxPosts
    apify = _setup(tmp_path, monkeypatch, FakeApify(POST_ITEMS))
    snap = _snap(capsys, _args(tmp_path, "posts", "--max-posts", n, "--max-usd", "0.2"))
    [call] = apify.calls
    assert call["json"]["maxPosts"] == int(n) and snap["source"] == "linkedin-posts"
    assert snap["data"]["max_posts"] == int(n)                         # блоку — понять, обрезан ли снимок
    assert snap["data"]["truncated"] is (len(POST_ITEMS) >= int(n))   # до фильтра чужих постов
    assert call["json"] | {"maxPosts": 10} == li.actor_input("posts", PROFILE_URL)[1]


def _runner_config(tmp_path, **linkedin):
    """Конфиг с одним LinkedIn и файл ключей там, где его ищет раннер (папка секретов)."""
    config = make_config(tmp_path, sources={"linkedin": {"profile_url": PROFILE_URL, **linkedin}})
    config.secrets_dir.mkdir()
    config.secret("apify.json").write_text(json.dumps({"api_token": TOKEN}), encoding="utf-8")
    return config


@pytest.mark.parametrize("key, answer", [("linkedin", [PROFILE_ITEM]), ("linkedin-posts", POST_ITEMS)])
@pytest.mark.parametrize("settings, cap", [({}, 0.10), ({"max_usd": 0.3}, 0.3)])
def test_collector_accepts_runner_arguments(tmp_path, monkeypatch, capsys, key, answer, settings, cap):
    # аргументы задания собирает socialdash/jobs.py из конфига: сборщик принимает ровно их
    apify = FakeApify(answer)
    monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(post=apify.post))
    snap = _snap(capsys, jobs.args(jobs.BY_KEY[key], _runner_config(tmp_path, **settings)))
    assert snap["source"] == key and apify.calls[0]["params"]["maxTotalChargeUsd"] == cap


def test_seed_run_appends_max_posts_to_runner_arguments(tmp_path, monkeypatch, capsys):
    # `run.py one linkedin-posts --max-posts 40 --max-usd 0.2` дописывает флаги к аргументам задания
    apify = FakeApify(POST_ITEMS)
    monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(post=apify.post))
    argv = jobs.args(jobs.BY_KEY["linkedin-posts"], _runner_config(tmp_path, max_usd=0.1))
    snap = _snap(capsys, argv + ["--max-posts", "40", "--max-usd", "0.2"])
    assert snap["data"]["max_posts"] == 40 and apify.calls[0]["params"]["maxTotalChargeUsd"] == 0.2


def test_runs_as_a_script_on_its_own(tmp_path):
    # человек запускает сборщик напрямую, без раннера: нет файла ключей — понятная причина, exit 1
    proc = subprocess.run([sys.executable, str(COLLECTORS / "linkedin.py"), "profile", "--creds",
                           str(tmp_path / "нет.json"), "--profile-url", PROFILE_URL],
                          capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert (proc.returncode, proc.stdout, proc.stderr.strip()) == (1, "", "profile: нет.json: FileNotFoundError")
    helped = subprocess.run([sys.executable, str(COLLECTORS / "linkedin.py"), "--help"],
                            capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert helped.returncode == 0 and "--max-usd" in helped.stdout


def test_request_timeout_fits_runner_limit():
    # Apify держит соединение до WAIT с; read-timeout чуть больше, connect + read + 20 с на старт —
    # не дольше срока задания: сборщик сдаётся сам и успевает напечатать ошибку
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
    # redact и его константы — тоже дословно по эталону (второй блок, «python redact»)
    [redact] = re.findall(r"```python redact\n(.*?)```", snippet, flags=re.S)
    assert "def redact" in redact and "SECRET_HEAD = " in redact and redact in source
    assert source.count("def redact") == 1 and source.count("SECRET_HEAD = ") == 1
    assert "skills" not in source and "apify.py" not in source


# --- блок ---

def _m(label, value, hint=None):
    return {"label": label, "value": value, "hint": hint}


def _empty_ctx(tmp_path, **linkedin):
    (tmp_path / "data").mkdir()
    sources = None if not linkedin else {"linkedin": linkedin}
    return make_ctx(tmp_path / "data", sources=sources)


SCRAPE = "скрейп Apify — может сломаться"
CONTACTS = "подписчиков скрейп не отдаёт — показаны контакты"
PULSE = "реакции, 7 дней"


def _short(day: str) -> str:
    """Подсказка окна, которое начинается раньше накопленной истории; day — ДД.ММ её начала."""
    return f"история копится с {day} — окно длиннее"


GROW = _short("18.10")      # ряд аудитории фикстуры — с 18.10 своих суток: прирост ни одного окна ещё не известен


def _period(growth, posts, reactions, comments, hint=None, growth_hint=None):
    return [_m("прирост", growth, growth_hint), _m("постов", posts, hint), _m("реакции", reactions),
            _m("комментарии", comments)]


def _unknown_posts(since: str, growth=None, growth_hint=None):
    """«За период» окна, до начала которого история постов не дотянулась: счёта нет, подсказка с её началом."""
    return _period(growth, None, None, None, hint=_short(since), growth_hint=growth_hint)


def test_card_values(ctx_li):
    c = linkedin.card(ctx_li, linkedin.followers_daily(ctx_li))
    assert (c["title"], c["handle"], c["audience"], c["today"], c["yesterday"]) == (
        "LinkedIn", "in/example-person", 812, 2, None)
    assert c["delta"] == {w: None for w in blocks.WINDOWS}
    assert c["spark"][-2:] == [["2026-10-18", 810], ["2026-10-19", 812]] and len(c["spark"]) == blocks.SPARK_DAYS
    # окна по дате поста в своих сутках: 18.10 и 15.10 — в 7 сутках, 01.10 — в 30, 01.09 — в 90;
    # снимок не обрезан (4 поста из 10) — история полная, и окно 90 считается сразу
    assert c["period"]["7"] == _period(None, 2, 19, 4, growth_hint=GROW)
    assert c["period"]["30"] == _period(None, 3, 39, 8, growth_hint=GROW)
    assert c["period"]["90"] == _period(None, 4, 89, 17, growth_hint=GROW)
    assert c["pulse"] == _m(PULSE, 19) and c["notes"] == [SCRAPE]
    assert c["days_since_post"] == 1 and c["captured_at"] == "2026-10-18T17:46:10+00:00"
    assert set(c["period"]) == set(c["delta"]) == set(blocks.WINDOWS)


@pytest.mark.parametrize("settings, shown", [
    ({"profile_url": "https://www.linkedin.com/in/example-person/"}, "in/example-person"),
    ({"profile_url": "https://www.linkedin.com/in/example-person/", "handle": " Пример Автор "}, "Пример Автор"),
    ({"profile_url": "www.linkedin.com/in/%D0%BF%D1%80%D0%B8%D0%BC%D0%B5%D1%80?trk=x"}, "in/пример"),
    ({"profile_url": "https://lnkd.in/x"}, ""),
    ({"handle": "  ", "profile_url": 7}, ""),
    ({}, ""),
])
def test_handle_comes_from_settings(tmp_path, settings, shown):
    # подпись карточки — настройка handle, иначе slug из адреса профиля; ничего не зашито
    ctx = _empty_ctx(tmp_path, enabled=True, **settings)
    assert linkedin.handle(ctx) == shown and linkedin.card(ctx, {})["handle"] == shown


def test_card_growth_is_followers_delta(ctx_li):
    # снимок ровно на 7 суток раньше сегодняшнего: 17:45 UTC 11.10 — 12.10 своих суток
    append_snapshot(ctx_li, "linkedin", "2026-10-11T17:45:00+00:00", {"followers": 800, "connections": 490})
    c = linkedin.card(ctx_li, linkedin.followers_daily(ctx_li))
    assert c["delta"]["7"] == 12 and c["period"]["7"][0] == _m("прирост", 12)
    # ряд — с 12.10: на 30 и 90 суток назад точки нет, прирост неизвестен, а не 12
    assert c["period"]["30"][0] == c["period"]["90"][0] == _m("прирост", None, _short("12.10"))


def test_growth_needs_a_snapshot_on_the_first_day_of_the_window(ctx_li):
    # снимок 10.10, а за 12.10 — нет: 812 − 800 — рост за 9 суток, под подписью «за 7 дней» он был бы
    # подменой. Прироста нет, а подсказка называет пропущенный день: история не короче окна
    append_snapshot(ctx_li, "linkedin", "2026-10-09T17:45:00+00:00", {"followers": 800, "connections": 490})
    c = linkedin.card(ctx_li, linkedin.followers_daily(ctx_li))
    assert c["delta"]["7"] is None and c["period"]["7"][0] == _m("прирост", None, "нет снимка за 12.10")
    assert c["period"]["30"][0] == c["period"]["90"][0] == _m("прирост", None, _short("10.10"))


def test_history_hint_counts_from_yesterday_until_todays_snapshot(tmp_path):
    # сегодняшнего снимка ещё нет (суточный сбор не прошёл): окна кончаются вчера, 18.10, и окно 7
    # начинается 11.10. Ряд — с 12.10, он короче окна: «—» объясняет подсказка про историю, а не пустота
    # (от сегодняшнего дня окно начиналось бы 12.10, и ряд казался бы достаточным)
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin", "2026-10-11T17:45:00+00:00", {"followers": 800, "connections": 490})
    append_snapshot(ctx, "linkedin", "2026-10-17T17:45:00+00:00", {"followers": 810, "connections": 498})
    c = linkedin.card(ctx, linkedin.followers_daily(ctx))
    assert c["delta"]["7"] is None and c["period"]["7"][0] == _m("прирост", None, _short("12.10"))
    # снимок за 11.10 есть — окно от вчерашнего дня накрыто: 810 − 799 ровно за 7 суток
    append_snapshot(ctx, "linkedin", "2026-10-10T17:45:00+00:00", {"followers": 799, "connections": 490})
    ctx = make_ctx(ctx.data_dir)                     # Ctx читает файл один раз: следующий рендер
    c = linkedin.card(ctx, linkedin.followers_daily(ctx))
    assert c["delta"]["7"] == 11 and c["period"]["7"][0] == _m("прирост", 11)


def test_fallback_to_connections_covers_the_whole_audience_row(ctx_li_no_followers):
    ctx = ctx_li_no_followers
    assert linkedin.followers_daily(ctx) == {}                 # контакты в «аудиторию всего» не идут
    c = linkedin.card(ctx, linkedin.followers_daily(ctx))
    assert c["audience"] == 500 and c["today"] == 2
    assert c["spark"][-2:] == [["2026-10-18", 498], ["2026-10-19", 500]]
    assert c["notes"] == [CONTACTS, SCRAPE] and c["period"]["7"] == _period(None, 2, 19, 4, growth_hint=GROW)


def test_followers_in_any_snapshot_win_over_connections(ctx_li_no_followers):
    # подписчики пришли хоть раз — аудитория по ним (последнее известное), без пометки про контакты
    append_snapshot(ctx_li_no_followers, "linkedin", "2026-10-16T17:45:00+00:00", {"followers": 805, "connections": 1})
    daily = linkedin.followers_daily(ctx_li_no_followers)
    c = linkedin.card(ctx_li_no_followers, daily)
    assert daily == {"2026-10-17": 805} and c["audience"] == 805 and c["notes"] == [SCRAPE]


def test_block_survives_no_snapshots(tmp_path):
    ctx = _empty_ctx(tmp_path)
    assert linkedin.followers_daily(ctx) == {} and linkedin.recent_posts(ctx) == {"error": "нет снимка с постами"}
    assert linkedin.post_times(ctx) is None
    c = linkedin.card(ctx, {})
    assert c["audience"] is None and c["notes"] == [SCRAPE]           # про контакты — только когда они есть
    # снимков нет вовсе — неизвестно, но не «история короче окна»: без подсказок
    assert c["period"] == {w: _period(None, None, None, None) for w in blocks.WINDOWS}
    assert c["pulse"] == _m(PULSE, None) and c["days_since_post"] is None and c["captured_at"] is None


def test_recent_posts_newest_first(ctx_li):
    posts = linkedin.recent_posts(ctx_li)
    assert [p["date"] for p in posts] == ["2026-10-18T05:00:00+00:00", "2026-10-15T09:00:00+00:00",
                                          "2026-10-01T09:00:00+00:00", "2026-09-01T09:00:00+00:00"]
    assert posts[0] == {"date": "2026-10-18T05:00:00+00:00",
                        "text": "Пример поста 2 — как собирается дашборд: снимки, рендер, страница",
                        "url": None, "metrics": [_m("реакции", 7), _m("комментарии", 3)]}
    assert posts[1]["text"] == "пост без текста" and len(linkedin.recent_posts(ctx_li, n=2)) == 2


def test_post_times_are_the_accumulated_posts(ctx_li):
    assert linkedin.post_times(ctx_li) == [datetime(2026, 10, 18, 5, tzinfo=timezone.utc),
                                           datetime(2026, 10, 15, 9, tzinfo=timezone.utc),
                                           datetime(2026, 10, 1, 9, tzinfo=timezone.utc),
                                           datetime(2026, 9, 1, 9, tzinfo=timezone.utc)]


def test_recent_posts_skip_bad_rows_and_cut_text(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(), {"posts": [
        {"date": "9999-12-31T23:59:59-23:59", "text": "кривая дата", "reactions": 1, "comments": 1},
        {"text": "без даты", "reactions": 1, "comments": 1}, "не пост",
        {"date": "2026-10-18T10:00:00Z", "text": "  " + "я" * 100, "reactions": True, "comments": None,
         "author": {"name": "SECRET_NAME"}, "url": "https://www.linkedin.com/in/someone-else"}]})
    [post] = linkedin.recent_posts(ctx)
    assert post == {"date": "2026-10-18T10:00:00+00:00", "text": "я" * 80, "url": None,
                    "metrics": [_m("реакции", None), _m("комментарии", None)]}


def test_posts_fall_back_to_snapshot_up_to_48h(tmp_path):
    ctx = _empty_ctx(tmp_path)
    good = {"posts": [{"date": "2026-10-18T05:00:00+00:00", "text": "т", "reactions": 7, "comments": 3}]}
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=30)).isoformat(), good)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=1)).isoformat(), {"posts": None})
    assert linkedin.card(ctx, {})["period"]["7"] == _period(None, 1, 7, 3) and len(linkedin.recent_posts(ctx)) == 1


def test_posts_fallback_ignores_snapshots_older_than_48h(tmp_path):
    ctx = _empty_ctx(tmp_path)
    good = {"posts": [{"date": "2026-10-18T05:00:00+00:00", "text": "т", "reactions": 7, "comments": 3}]}
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=49)).isoformat(), good)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=1)).isoformat(), {"posts": None})
    c = linkedin.card(ctx, {})
    assert c["period"]["7"] == _period(None, None, None, None) and c["days_since_post"] is None
    assert linkedin.recent_posts(ctx) == {"error": "нет снимка с постами"}      # неизвестно — не «постов нет»


def test_latest_posts_snapshot_is_used_whatever_its_age(tmp_path):
    # посты могут собираться раз в неделю: последний снимок берётся любой давности
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(days=6)).isoformat(), {"posts": [
        {"date": "2026-10-13T05:00:00+00:00", "text": "т", "reactions": 7, "comments": 3}]})
    assert linkedin.card(ctx, {})["period"]["7"] == _period(None, 1, 7, 3)


def test_empty_post_list_is_data_not_a_gap(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=30)).isoformat(), {"posts": []})
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=1)).isoformat(), {"posts": []})
    c = linkedin.card(ctx, {})
    assert c["period"]["7"] == _period(None, 0, 0, 0) and c["pulse"] == _m(PULSE, 0)
    assert c["days_since_post"] is None and linkedin.recent_posts(ctx) == []


def test_empty_post_list_does_not_erase_accumulated_posts(tmp_path):
    # пустой ответ скрейпа после постов — сбой или удаление, а опубликованное было: копилка цела,
    # но правый край не покрыт — посты последних суток неизвестны, счёт «не меньше»
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=30)).isoformat(), {"posts": [
        {"date": "2026-10-18T05:00:00+00:00", "text": "т", "reactions": 7, "comments": 3}]})
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=1)).isoformat(), {"posts": []})
    c = linkedin.card(ctx, {})
    assert c["period"]["7"] == _period(None, 1, 7, 3, hint=HINT) and c["days_since_post"] == 1


def test_run_of_empty_answers_is_not_a_confident_zero(tmp_path):
    # 11 суток пустых ответов после нормального снимка: «0 постов за 7 дней» — нижняя граница
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(days=12)).isoformat(),
                    {"posts": _posts_on(["10-01", "10-04"])})
    for days in range(11, 0, -1):
        append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(days=days)).isoformat(), {"posts": []})
    c = linkedin.card(ctx, {})
    assert c["period"]["7"] == _period(None, 0, 0, 0, hint=HINT)
    assert c["period"]["30"] == _period(None, 2, 2, 0, hint=HINT)


def test_posts_accumulate_across_snapshots(tmp_path):
    # снимок держит лишь последние посты: месяц собирается из суточных снимков, без дублей;
    # пост из двух снимков — один, с текстом и счётчиками позднего
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(days=12)).isoformat(), {"posts": [
        {"date": "2026-10-01T09:00:00+00:00", "text": "старый", "reactions": 20, "comments": 5},
        {"date": "2026-10-06T09:00:00+00:00", "text": "середина", "reactions": 1, "comments": 0}]})
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=1)).isoformat(), {"posts": [
        {"date": "2026-10-18T05:00:00+00:00", "text": "свежий", "reactions": 7, "comments": 3},
        {"date": "2026-10-06T09:00:00Z", "text": "середина, правка", "reactions": 4, "comments": 2}]})
    posts = linkedin.recent_posts(ctx)
    assert [(p["date"], p["text"]) for p in posts] == [("2026-10-18T05:00:00+00:00", "свежий"),
                                                       ("2026-10-06T09:00:00+00:00", "середина, правка"),
                                                       ("2026-10-01T09:00:00+00:00", "старый")]
    assert posts[1]["metrics"] == [_m("реакции", 4), _m("комментарии", 2)]
    assert linkedin.card(ctx, {})["period"]["30"] == _period(None, 3, 31, 10)


def test_unknown_counters_are_not_zero(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(), {"posts": [
        {"date": "2026-10-18T05:00:00+00:00", "text": "т", "reactions": None, "comments": None}]})
    assert linkedin.card(ctx, {})["period"]["7"] == _period(None, 1, None, None)


@pytest.mark.parametrize("posts, period7, pulse", [
    # посты есть, но ни один не датирован — счётчики неизвестны, а не уверенные 0
    ([{"text": "т", "reactions": 1, "comments": 0}, "не пост",
      {"date": "кривая", "text": "т", "reactions": 2, "comments": 1}], _period(None, None, None, None), None),
    # частично недатированные — считаются датированные
    ([{"text": "т", "reactions": 1, "comments": 0},
      {"date": "2026-10-18T05:00:00+00:00", "text": "т", "reactions": 7, "comments": 3}], _period(None, 1, 7, 3), 7),
])
def test_undated_posts_are_unknown_not_zero(tmp_path, posts, period7, pulse):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(), {"posts": posts})
    c = linkedin.card(ctx, {})
    assert c["period"]["7"] == period7 and c["pulse"] == _m(PULSE, pulse)


def test_full_snapshot_shorter_than_window_leaves_it_unknown(tmp_path):
    # скрейп берёт 10 последних постов: все 10 — с 10.10, а что было раньше, не видел ни один снимок.
    # «10 постов за 30 дней» было бы числом за 10 суток под чужой подписью — счёта нет, есть подсказка
    ctx = _empty_ctx(tmp_path)
    ten = [{"date": f"2026-10-{d:02d}T05:00:00+00:00", "text": "т", "reactions": 1, "comments": 0}
           for d in range(10, 20)]
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(), {"posts": ten})
    c = linkedin.card(ctx, {})
    assert c["period"]["30"] == c["period"]["90"] == _unknown_posts("10.10")
    assert c["period"]["7"] == _period(None, 7, 7, 0)                  # окно с 13.10 история накрывает — счёт полный
    assert linkedin.POSTS_MAX == li.MAX_POSTS


HINT = "не меньше: история постов неполная"


def _posts_on(dates: list[str]) -> list[dict]:
    return [{"date": f"2026-{d}T05:00:00+00:00", "text": "т", "reactions": 1, "comments": 0} for d in dates]


def test_overlapping_snapshots_make_post_count_exact(tmp_path):
    # самый старый пост свежего снимка старше прошлого снимка — стык без дыры; дыра первого
    # снимка (до 10.09) кончается раньше окна 30 суток — счёт точный, подсказки нет
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(days=9)).isoformat(), {"posts": _posts_on(
        ["09-10", "09-13", "09-16", "09-19", "09-22", "09-25", "09-28", "10-01", "10-04", "10-07"])})
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(),
                    {"posts": _posts_on([f"10-{d:02d}" for d in range(8, 18)])})
    assert linkedin.card(ctx, {})["period"]["30"] == _period(None, 16, 16, 0)


def test_gap_between_snapshots_marks_post_count_as_lower_bound(tmp_path):
    # снимков не было 20 дней (402 от Apify): свежий полный снимок начинается 10.10, прошлый снят
    # 29.09 — посты между ними могли пропасть; дыра заходит в окно 30 суток, но не 7
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(days=20)).isoformat(), {"posts": _posts_on(
        ["09-01", "09-04", "09-07", "09-10", "09-13", "09-16", "09-19", "09-22", "09-25", "09-28"])})
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(),
                    {"posts": _posts_on([f"10-{d:02d}" for d in range(10, 20)])})
    c = linkedin.card(ctx, {})
    assert c["period"]["30"] == _period(None, 13, 13, 0, hint=HINT)
    assert c["period"]["7"] == _period(None, 7, 7, 0)


@pytest.mark.parametrize("max_posts, period30", [(40, _period(None, 25, 25, 0)), (25, _unknown_posts("21.09"))])
def test_snapshot_is_full_by_its_own_max_posts(tmp_path, max_posts, period30):
    # затравка на 40 вернула 25 постов — это вся лента, история полна; на 25 — снимок обрезан,
    # до 21.09 ничего не видно, а окно 30 суток начинается 20.09
    ctx = _empty_ctx(tmp_path)
    dates = [f"09-{d:02d}" for d in range(21, 31)] + [f"10-{d:02d}" for d in range(1, 16)]
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(), {"posts": _posts_on(dates), "max_posts": max_posts})
    assert linkedin.card(ctx, {})["period"]["30"] == period30


def test_seed_after_first_snapshot_closes_the_history_before_it(tmp_path):
    # первый суточный снимок, потом затравка на 40 — она накрывает историю до 10.09,
    # и подсказка за 30 суток снимается сразу, а не через три недели
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=1)).isoformat(),
                    {"posts": _posts_on([f"10-{d:02d}" for d in range(10, 20)])})
    seed = [f"09-{d:02d}" for d in range(10, 31)] + [f"10-{d:02d}" for d in range(1, 20)]
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(), {"posts": _posts_on(seed), "max_posts": 40})
    assert linkedin.card(ctx, {})["period"]["30"] == _period(None, 30, 30, 0)


def test_empty_answer_does_not_paper_over_a_gap(tmp_path):
    # 20 дней 402, затем пустой ответ, затем полный снимок: пустой список не покрывает ничего
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(days=20)).isoformat(), {"posts": _posts_on(
        ["09-01", "09-04", "09-07", "09-10", "09-13", "09-16", "09-19", "09-22", "09-25", "09-28"])})
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(days=1)).isoformat(), {"posts": []})
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(),
                    {"posts": _posts_on([f"10-{d:02d}" for d in range(10, 20)])})
    assert linkedin.card(ctx, {})["period"]["30"] == _period(None, 13, 13, 0, hint=HINT)


def test_truncated_flag_wins_over_post_count(tmp_path):
    # актор отдал 10, чужой репост отброшен — в снимке 9, но лента обрезана: история до 11.10 неизвестна
    # (без флага 9 постов из 10 значили бы «вся лента», и счёт за 30 суток был бы точным 9)
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(), {
        "posts": _posts_on([f"10-{d:02d}" for d in range(11, 20)]), "max_posts": 10, "truncated": True})
    assert linkedin.card(ctx, {})["period"]["30"] == _unknown_posts("11.10")


# --- окно 90 суток: истории в API нет, всё копится своими снимками ---

def _every(first: str, n: int, step: int = 3) -> list[str]:
    """n дат "MM-DD" 2026 года через step суток, начиная с first."""
    start = datetime.fromisoformat(f"2026-{first}")
    return [(start + timedelta(days=step * i)).strftime("%m-%d") for i in range(n)]


def _cut(dates: list[str]) -> dict:
    """data снимка постов, который скрейп обрезал (лента длиннее снимка)."""
    return {"posts": _posts_on(dates), "max_posts": 10, "truncated": True}


def test_window_90_counts_posts_accumulated_across_snapshots(tmp_path):
    # три снимка по 10 последних постов, редких (около месяца между ними), но самый старый пост каждого
    # не новее момента предыдущего: история сплошная с 01.07, раньше начала окна 90 (22.07) — счёт
    # точный; пост на стыке (28.07, 24.08) — один
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", "2026-07-29T12:30:00+00:00", _cut(_every("07-01", 10)))
    append_snapshot(ctx, "linkedin-posts", "2026-08-29T12:30:00+00:00", _cut(_every("07-28", 10)))
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(), _cut(_every("08-24", 10)))
    c = linkedin.card(ctx, {})
    assert c["period"]["90"] == _period(None, 21, 21, 0)       # 22, 25, 28.07 + 9 + 9
    assert c["period"]["30"] == _period(None, 1, 1, 0)         # 20.09
    assert c["period"]["7"] == _period(None, 0, 0, 0)


def test_window_90_is_unknown_until_post_history_reaches_it(tmp_path):
    # первый снимок видит посты с 01.09: окно 30 суток (с 20.09) накрыто — число есть;
    # окну 90 (с 22.07) не хватает семи недель — None с подсказкой, а не те же три поста
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(), _cut(_every("09-01", 10)))
    c = linkedin.card(ctx, {})
    assert c["period"]["30"] == _period(None, 3, 3, 0)         # 22, 25 и 28.09
    assert c["period"]["90"] == _unknown_posts("01.09")
    assert c["days_since_post"] == 21 and c["pulse"] == _m(PULSE, 0)   # остальное карточки окно 90 не трогает


def test_hole_inside_window_90_keeps_lower_bound(tmp_path):
    # 01–28.07 и 24.08–20.09 видны, между ними снимков не было (скрейп лежал): история дотянулась
    # до начала окна 90, но с дырой — счёт нижняя граница; окно 30 начинается после дыры — точный
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", "2026-07-29T12:30:00+00:00", _cut(_every("07-01", 10)))
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(), _cut(_every("08-24", 10)))
    c = linkedin.card(ctx, {})
    assert c["period"]["90"] == _period(None, 13, 13, 0, hint=HINT)
    assert c["period"]["30"] == _period(None, 1, 1, 0)


def test_seed_covering_90_days_fills_window_90_at_once(tmp_path):
    # первый суточный снимок — с 21.09: ни 30, ни 90 суток не накрыты; затравка на 40 постов
    # (`run.py one linkedin-posts --max-posts 40`) уходит к 23.06 — оба окна точные сразу
    ctx = _empty_ctx(tmp_path)
    feed = _every("06-23", 40)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=1)).isoformat(), _cut(feed[-10:]))
    before = linkedin.card(ctx, {})["period"]
    assert before["30"] == before["90"] == _unknown_posts("21.09")
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(),
                    {"posts": _posts_on(feed), "max_posts": 40, "truncated": True})
    after = linkedin.card(make_ctx(ctx.data_dir), {})["period"]        # Ctx читает файл один раз: следующий рендер
    assert after["90"] == _period(None, 30, 30, 0) and after["30"] == _period(None, 10, 10, 0)


@pytest.mark.parametrize("first_day, growth90, hint", [
    ("07-21", 12, None),                     # точка на 90 суток назад есть — прирост известен
    ("07-22", None, _short("22.07")),        # на сутки короче — прирост неизвестен, а не 12
])
def test_window_90_growth_needs_90_days_of_profile_snapshots(tmp_path, first_day, growth90, hint):
    # подписчиков по дням API не отдаёт: ряд копится суточными снимками профиля
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin", f"2026-{first_day}T10:00:00+00:00", {"followers": 800, "connections": 490})
    append_snapshot(ctx, "linkedin", NOW.isoformat(), {"followers": 812, "connections": 500})
    c = linkedin.card(ctx, linkedin.followers_daily(ctx))
    assert c["delta"]["90"] == growth90 and c["period"]["90"][0] == _m("прирост", growth90, hint)
    # между двумя снимками точек нет: на первый день окон 7 и 30 снимка нет — прирост неизвестен, а не 12
    # за 90 суток под подписью «за 7 дней»; история не короче этих окон, и подсказка называет пропуск
    assert c["delta"]["7"] is None and c["delta"]["30"] is None
    assert c["period"]["7"][0] == _m("прирост", None, "нет снимка за 12.10")
    assert c["period"]["30"][0] == _m("прирост", None, "нет снимка за 19.09")


def test_unknown_growth_for_another_reason_has_no_history_hint(tmp_path):
    # единственная точка 100 суток назад: ряд длиннее окна, но устарел — прирост неизвестен
    # не из-за короткой истории, и подсказка про неё была бы неправдой; причина — давность снимка
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin", "2026-07-11T10:00:00+00:00", {"followers": 800, "connections": 490})
    c = linkedin.card(ctx, linkedin.followers_daily(ctx))
    assert c["delta"] == {w: None for w in blocks.WINDOWS}
    assert c["period"] == {w: _period(None, None, None, None, growth_hint="последний снимок — 11.07")
                           for w in blocks.WINDOWS}


def test_old_snapshots_survive_window_90(tmp_path):
    # снимки, снятые до окна 90 и до затравки: у постов нет max_posts и truncated, у профиля —
    # одни подписчики. Обрезанность — по числу постов (10 = POSTS_MAX), окно 90 — None, а не исключение
    ctx = _empty_ctx(tmp_path, profile_url="https://www.linkedin.com/in/example-person/")
    append_snapshot(ctx, "linkedin", "2026-10-18T17:45:40+00:00", {"followers": 812})
    append_snapshot(ctx, "linkedin-posts", "2026-10-18T17:46:10+00:00", {"posts": _posts_on(_every("09-01", 10))})
    data = render.build(ctx)
    card = data["cards"]["linkedin"]
    assert "error" not in card and card["audience"] == 812
    assert set(card["period"]) == set(card["delta"]) == set(blocks.WINDOWS)
    grow = _short("19.10")                         # 17:45 UTC 18.10 — уже 19.10 своих суток (UTC+7)
    assert card["period"]["90"] == _unknown_posts("01.09", growth_hint=grow)
    assert card["period"]["30"] == _period(None, 3, 3, 0, growth_hint=grow)


def test_weeks_before_continuous_history_are_unknown_over_13_weeks(tmp_path):
    # выход контента на 13 недель (≈ окно 90): недели до начала истории (01.09, W36) включительно — None
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", NOW.isoformat(), _cut(_every("09-01", 10)))
    weeks = [f"2026-W{n}" for n in range(31, 44)]
    assert linkedin.posts_by_week(ctx, weeks) == [None] * 6 + [3, 2, 2, 1, 0, 0, 0]


def test_fresh_undated_posts_are_unknown_despite_older_dated_ones(tmp_path):
    # актор перестал отдавать postedAt: старые датированные посты не превращают «неизвестно» в 0
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=30)).isoformat(),
                    {"posts": _posts_on(["10-05"])})
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=1)).isoformat(), {"posts": [
        {"text": "т", "reactions": 1, "comments": 0}]})
    c = linkedin.card(ctx, {})
    assert c["period"]["7"] == _period(None, None, None, None) and c["days_since_post"] is None
    assert linkedin.recent_posts(ctx) == {"error": "нет снимка с постами"}


def test_unknown_counter_in_later_snapshot_keeps_known_value(tmp_path):
    ctx = _empty_ctx(tmp_path)
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=30)).isoformat(), {"posts": [
        {"date": "2026-10-18T05:00:00+00:00", "text": "т", "reactions": 7, "comments": 3}]})
    append_snapshot(ctx, "linkedin-posts", (NOW - timedelta(hours=1)).isoformat(), {"posts": [
        {"date": "2026-10-18T05:00:00+00:00", "text": "т, правка", "reactions": None, "comments": 4}]})
    [post] = linkedin.recent_posts(ctx)
    assert post["text"] == "т, правка" and post["metrics"] == [_m("реакции", 7), _m("комментарии", 4)]


def test_card_survives_failing_secondary_parts(ctx_li, monkeypatch, capsys):
    def boom(*_):
        raise KeyError("сломано")
    for name in ("_history", "_growth", "_period", "_pulse", "handle"):
        monkeypatch.setattr(linkedin, name, boom)
    c = linkedin.card(ctx_li, linkedin.followers_daily(ctx_li))
    assert "error" not in c and c["audience"] == 812 and c["notes"] == [SCRAPE] and c["handle"] == ""
    assert c["period"] == {w: _period(None, None, None, None) for w in blocks.WINDOWS}
    assert c["pulse"] == _m(PULSE, None) and c["days_since_post"] is None
    assert c["captured_at"] == "2026-10-18T17:46:10+00:00"
    assert "KeyError" in capsys.readouterr().err                    # трейсбек в stderr, не на страницу


def test_connections_failure_keeps_card(ctx_li_no_followers, monkeypatch, capsys):
    daily = linkedin._daily
    monkeypatch.setattr(linkedin, "_daily", lambda ctx, field: 1 / 0 if field == "connections" else daily(ctx, field))
    c = linkedin.card(ctx_li_no_followers, {})
    assert "error" not in c and c["audience"] is None and c["notes"] == [SCRAPE]
    assert "ZeroDivisionError" in capsys.readouterr().err


def test_card_checks_followers_itself(ctx_li):
    # render передал {} (например, его followers_daily упал), а подписчики в снимках есть
    c = linkedin.card(ctx_li, {})
    assert c["audience"] == 812 and c["today"] == 2 and c["notes"] == [SCRAPE]


def test_followers_check_failure_does_not_claim_contacts(ctx_li_no_followers, monkeypatch, capsys):
    # есть ли подписчики — неизвестно: ни контактов, ни пометки «скрейп не отдаёт»
    monkeypatch.setattr(linkedin, "followers_daily", lambda c: 1 / 0)
    c = linkedin.card(ctx_li_no_followers, {})
    assert "error" not in c and c["audience"] is None and c["notes"] == [SCRAPE]
    assert "ZeroDivisionError" in capsys.readouterr().err


def test_followers_daily_closes_own_day_and_skips_bad_rows(ctx_li):
    append_snapshot(ctx_li, "linkedin", "кривая", {"followers": 1})
    append_snapshot(ctx_li, "linkedin", "2026-10-19T10:00:00+00:00", {"followers": None, "connections": 501})
    append_snapshot(ctx_li, "linkedin", "2026-10-19T17:31:00+00:00", {"followers": True})
    append_snapshot(ctx_li, "linkedin", "2026-10-19T17:32:00+00:00", {"followers": 815})     # 00:32 20.10 своих суток
    assert linkedin.followers_daily(ctx_li) == {"2026-10-18": 810, "2026-10-19": 812, "2026-10-20": 815}


def test_block_uses_shared_helpers():
    for name in ("num", "parse_time", "metric", "safe_part", "card_base", "latest_part", "captured_at",
                 "days_since_post", "delta_gap"):
        assert getattr(linkedin, name) is getattr(blocks, name)
    # окно постов по дате своих суток — одна реализация с Telegram
    assert linkedin.posts_in_window is blocks.posts_in_window is telegram.posts_in_window


def _linkedin_only(ctx_li):
    """Тот же data_dir, но в конфиге включён один LinkedIn: страница строится только из него."""
    return make_ctx(ctx_li.data_dir, sources={"linkedin": {"profile_url": "https://www.linkedin.com/in/example-person/"}})


def test_build_wires_linkedin_block(ctx_li):
    data = render.build(_linkedin_only(ctx_li))
    card = data["cards"]["linkedin"]
    assert data["order"] == ["linkedin"]
    assert (card["audience"], card["handle"], card["notes"]) == (812, "in/example-person", [SCRAPE])
    assert data["posts"]["linkedin"][0]["date"] == "2026-10-18T05:00:00+00:00"
    # снимок не обрезан (4 поста из 10) — история полная: 01.09 (W36), 01.10 (W40), 15 и 18.10 (W42);
    # 13 недель по W43 — все известны, раньше 01.09 постов нет, а не «не знаем»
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
    assert card["audience"] is None and card["notes"] == [SCRAPE]          # не ложное «показаны контакты»
    assert card["period"]["7"][1] == _m("постов", 2) and isinstance(data["posts"]["linkedin"], list)
    assert data["overview"]["audience"]["skipped_total"] == ["linkedin"]   # без ряда — вне «аудитории всего»


def test_build_never_leaks_raw_snapshot_fields(ctx_li):
    # старый или подменённый снимок с лишними полями: рендер берёт только известные счётчики и свой текст
    append_snapshot(ctx_li, "linkedin", "2026-10-19T05:00:00+00:00",
                    {"followers": 813, "connections": 501, "emails": ["x@y.z"], "firstName": "SECRET_FIRST"})
    append_snapshot(ctx_li, "linkedin-posts", "2026-10-19T05:00:00+00:00", {"posts": [
        {"date": "2026-10-19T04:00:00+00:00", "text": "свой", "reactions": 1, "comments": 0,
         "author": {"name": "SECRET_FOLLOWER_NAME"}, "url": "https://www.linkedin.com/in/someone-else",
         "commenters": ["SECRET_COMMENTER"]}]})
    blob = json.dumps(render.build(_linkedin_only(ctx_li)), ensure_ascii=False)
    for forbidden in ("x@y.z", "SECRET", "someone-else"):
        assert forbidden not in blob


def test_card_has_no_views_mode(ctx_li):
    assert linkedin.card(ctx_li, linkedin.followers_daily(ctx_li))["views"] is None   # показы скрейп не отдаёт
