"""Habr collector for the dashboard: the site's open JSON, no keys and no login.

A self-contained file: it imports none of its neighbours and carries a verbatim copy of scrub_error/emit
from common_snippet.md. There is no secret, so redact is not needed. The source is the unofficial API that
Habr's own front end uses (/kek/v2): its format has changed before and may change again, so every
expected field is checked, and a missing one goes to errors instead of a silent None.

    python collectors/habr.py --login LOGIN     the login from the profile address habr.com/ru/users/LOGIN/

Snapshot parts (each in its own try: a failure -> errors[part], the rest is still emitted):
    profile       users/<login>/card -> followers, karma, karma_votes, rating, rating_pos, counts
                  (articles, posts, news — publications; comments — comments the author wrote)
    publications  articles/?queryType=users&user=<login> -> [{id, published_at, title, views, comments,
                  favorites, score}] — all the author's publications in one list; no title -> the preview
    lists_at      the time before the list request: the "published after the snapshot" boundary for the block
                  (captured_at is set after all requests, so a post published during the run would lose its first day)

History depth. This JSON gives no past days: a publication's readingCount and commentsCount are running
totals, the profile fields are values at request time, there are no period parameters. So the collector has
no windows: the block builds daily series (followers, karma, views and comments per day) from its own daily
snapshots, and an N-day window fills up in N days. The list holds every publication of the author with no
date limit, so the number of publications in any page window is right from the first snapshot.

One list: Habr turned posts and news into articles (postCount and newsCount on the card are 0,
/ru/posts/<id>/ answers 301 to /ru/articles/<id>/), the author's list without queryType=users answers 400
"Bad Request Url", and the posts=true / news=true filters are ignored.
A failed list has no key in data (not []): "unknown" ≠ "no publications"; the block counts views per day
only from snapshots with the list. A format change must not give "0 views": a publication without a
numeric id, without a ref, by another author (the API stopped filtering by user) or without a numeric
readingCount fails the whole list. A list whose length differs from the sum of the profile counters
(articles + posts + news) is emitted, with the mismatch in errors["publications"]: the health row shows a
partial failure.

Timing: a 60 s budget for all requests, a 15 s timeout per request, but no more than what is left of the
budget. A scalar requests timeout covers connect and read separately: in the worst case a request started at
second 45 runs until ≈ 75 s, well within the habr job limit (socialdash/jobs.py). Out of budget ->
errors[part] = "out of time (budget 60 s)".

HTTP 403: the site's bot protection temporarily blocks requests from this address (for example, after a
few runs in a row); the response body is empty, so errors and stderr get our own explanation, BLOCKED.

Exit: 0 — the snapshot is printed (maybe with partial failures in errors); 1 — no part was collected, the
reason is the last line of stderr; 2 — bad arguments.
"""
import argparse
import html
import json
import re
import sys
import time
from datetime import datetime, timezone

API = "https://habr.com/kek/v2"
LANG = {"fl": "ru", "hl": "ru"}   # as the site sends them; fl does not filter the author's list
HEADERS = {"User-Agent": "social-dashboard/0.1", "Accept": "application/json"}   # a neutral client name
TIMEOUT = 15                    # seconds for connect and separately for read, no more than the budget left
BUDGET = 60                     # seconds for all requests; BUDGET + 2 × TIMEOUT is well under the job limit
NO_TIME = f"out of time (budget {BUDGET} s)"
PER_PAGE = 100
PAGES_MAX = 5                   # more fails the list instead of cutting it: views per day would lie
TOO_MANY = (f"more than {PAGES_MAX * PER_PAGE} publications ({PAGES_MAX} pages): the list is not collected; "
            "raise PAGES_MAX in collectors/habr.py")
# 403 on the open JSON is bot protection with an empty body: scrub_error alone gives "HTTPError HTTP 403: "
BLOCKED = ("HTTP 403: Habr is temporarily limiting requests from this address (bot protection) — "
           "try again in a few hours")
TITLE_MAX = 80
LOGIN_RE = re.compile(r"[A-Za-z0-9_-]{1,40}")
PUB_ID = re.compile(r"\d{1,12}")
LIST = "publications"
LIST_QUERY = {"queryType": "users"}   # as the site sends it; without it — 400 "Bad Request Url"
KINDS = ("articles", "posts", "news")   # profile counters whose sum is the length of the list
# snapshot field -> path in the profile card; followers and karma are required, the rest as it comes
PROFILE = (("followers", ("followStats", "followersCount")), ("karma", ("scoreStats", "score")),
           ("karma_votes", ("scoreStats", "votesCount")), ("rating", ("rating",)), ("rating_pos", ("ratingPos",)))
REQUIRED = ("followers", "karma")
COUNTS = (("articles", ("counterStats", "publicationStats", "articleCount")),
          ("posts", ("counterStats", "publicationStats", "postCount")),
          ("news", ("counterStats", "publicationStats", "newsCount")),
          ("comments", ("counterStats", "commentCount")))
STATS = (("views", "readingCount"), ("comments", "commentsCount"), ("favorites", "favoritesCount"), ("score", "score"))


def scrub_error(e) -> str:
    """Type + HTTP code + error.message from the JSON response. Never str(e): it holds the URL."""
    resp = getattr(e, "response", None)
    if resp is not None:
        try:
            msg = ((resp.json() or {}).get("error") or {}).get("message") or ""
        except Exception:
            msg = ""
        return f"{type(e).__name__} HTTP {resp.status_code}: {msg}"[:200]
    return type(e).__name__

def emit(source: str, data: dict, errors: dict) -> None:
    print(json.dumps({"v": 1, "source": source,
                      "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                      "data": data, "errors": errors}, ensure_ascii=False))


class Reported(Exception):
    """Our own failure with a safe text (missing field, out of time, another author): it may be printed."""


class Budget:
    """The run's overall deadline: check() before each request, deadline passed -> Reported(NO_TIME)."""

    def __init__(self, seconds: float):
        self.end = time.monotonic() + seconds

    def check(self) -> None:
        if time.monotonic() >= self.end:
            raise Reported(NO_TIME)

    def timeout(self, cap: float) -> float:
        """Timeout of a request: no more than cap and what is left of the budget, but at least a second."""
        return min(cap, max(1.0, self.end - time.monotonic()))


def error_text(problem) -> str:
    """Text for errors and stderr: a string and Reported as they are, HTTP 403 — our explanation (BLOCKED),
    any other exception — scrub_error."""
    if isinstance(problem, (str, Reported)):
        return str(problem)
    if getattr(getattr(problem, "response", None), "status_code", None) == 403:
        return BLOCKED
    return scrub_error(problem)


def _number(value) -> int | float | None:
    """A number as is; bool, string, null -> None."""
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _dig(payload, path: tuple[str, ...]):
    for part in path:
        payload = payload.get(part) if isinstance(payload, dict) else None
    return payload


def _text(value) -> str:
    """HTML of a title or preview -> plain text ≤ TITLE_MAX: no tags or entities, spaces collapsed."""
    if not isinstance(value, str):
        return ""
    plain = html.unescape(re.sub(r"<[^>]+>", " ", value))
    return " ".join(plain.split())[:TITLE_MAX].rstrip()


def parse_card(payload) -> tuple[dict, list[str]]:
    """Profile card -> (snapshot fields, names of missing required fields). Not an object -> Reported."""
    if not isinstance(payload, dict):
        raise Reported("profile card is not an object")
    values = {key: _number(_dig(payload, path)) for key, path in PROFILE}
    values["counts"] = {key: _number(_dig(payload, path)) for key, path in COUNTS}
    missing = [".".join(path) for key, path in PROFILE if key in REQUIRED and values[key] is None]
    return values, missing


def parse_page(payload, login: str) -> tuple[list[dict], int]:
    """A list page -> (publications, pagesCount). A publication: id (digits only), published_at (as the API
    gives it), title (the title, for a former post the preview), views, comments, favorites, score. No
    publicationIds/publicationRefs/pagesCount, a publication without a numeric id or a ref, by another author
    or without a numeric readingCount -> Reported: a format change fails the list instead of a silent zero."""
    if not isinstance(payload, dict):
        raise Reported("list is not an object")
    ids, refs, pages = payload.get("publicationIds"), payload.get("publicationRefs"), payload.get("pagesCount")
    if not isinstance(ids, list) or not isinstance(refs, dict) or _number(pages) is None:
        raise Reported("missing fields publicationIds/publicationRefs/pagesCount")
    rows = []
    for pid in ids:
        ref = refs.get(pid) if isinstance(pid, str) else None
        if not isinstance(ref, dict) or not PUB_ID.fullmatch(pid):
            raise Reported("publication without a numeric id or without publicationRefs")
        author = _dig(ref, ("author", "alias"))
        if not isinstance(author, str) or author.lower() != login.lower():
            raise Reported("the list has a publication by another author")
        stats = ref.get("statistics")
        if _number(_dig(stats, ("readingCount",))) is None:
            raise Reported("missing field statistics.readingCount")
        rows.append({"id": pid,
                     "published_at": ref.get("timePublished") if isinstance(ref.get("timePublished"), str) else None,
                     "title": _text(ref.get("titleHtml")) or _text(ref.get("previewHtml")),
                     **{key: _number(_dig(stats, (field,))) for key, field in STATS}})
    return rows, int(pages)


def collect(get, login: str) -> tuple[dict, dict]:
    """Snapshot parts and errors. get(url, params) holds the headers, the timeout and the budget."""
    data = {"login": login, **{key: None for key, _ in PROFILE}, "counts": {}}
    errors: dict[str, str] = {}

    try:
        values, missing = parse_card(get(f"{API}/users/{login}/card", dict(LANG)))
        data.update(values)
        if missing:
            errors["profile"] = (f"missing field {missing[0]}" if len(missing) == 1
                                 else f"missing fields: {', '.join(missing)}")
    except Exception as e:
        errors["profile"] = f"HTTP 404: no such user {login}" if _no_such_user(e) else error_text(e)

    data["lists_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        rows: dict[str, dict] = {}
        page = 1
        while True:
            found, pages = parse_page(get(f"{API}/articles/", {**LIST_QUERY, "user": login, "perPage": PER_PAGE,
                                                               "page": page, **LANG}), login)
            for row in found:
                rows.setdefault(row["id"], row)   # a feed shift between pages gives no duplicates
            if pages > PAGES_MAX:
                raise Reported(TOO_MANY)
            if page >= pages:
                break
            page += 1
        data[LIST] = list(rows.values())
    except Exception as e:
        errors[LIST] = error_text(e)
        return data, errors
    known = [n for kind in KINDS if (n := data["counts"].get(kind)) is not None]
    if known and sum(known) != len(data[LIST]):
        errors[LIST] = f"the list has {len(data[LIST])} publications, the profile counts {sum(known):g}"
    return data, errors


def _no_such_user(e) -> bool:
    """A 404 of the card with errorCode NOT_FOUND: Habr does not know the login (a typo or a changed name).
    Any other 404 (/kek/v2 moved) is an ordinary error: "no such user" would lead to a false diagnosis."""
    resp = getattr(e, "response", None)
    if getattr(resp, "status_code", None) != 404:
        return False
    try:
        body = resp.json()
    except Exception:
        return False
    return isinstance(body, dict) and body.get("errorCode") == "NOT_FOUND"


def _nothing(errors: dict) -> bool:
    """No part was collected."""
    return all(part in errors for part in ("profile", LIST))


def _login(value: str) -> str:
    """The login from the profile address; a leading @ is fine: that is how a login is written in text."""
    login = value.strip().removeprefix("@")
    if not LOGIN_RE.fullmatch(login):
        raise argparse.ArgumentTypeError("expected the login from the profile address "
                                         "habr.com/ru/users/LOGIN/: Latin letters, digits, _ and -")
    return login


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="habr.py",
                                     description="Snapshot of a Habr author's profile and publications.")
    parser.add_argument("--login", required=True, type=_login, help="the author's login: habr.com/ru/users/LOGIN/")
    return parser.parse_args(argv)


def _utf8_output() -> None:
    """Publication titles are mostly Cyrillic: without this, print fails on redirected Windows output."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    _utf8_output()
    try:
        args = parse_args(argv)
    except SystemExit as e:   # argparse: --help -> 0, bad arguments -> 2 (usage is already on stderr)
        return e.code if isinstance(e.code, int) else 2
    import requests   # here, not at the top: tests load the module without a network and without requests

    budget = Budget(BUDGET)

    def get(url: str, params: dict) -> dict:
        budget.check()
        resp = requests.get(url, headers=HEADERS, params=params, timeout=budget.timeout(TIMEOUT))
        resp.raise_for_status()
        return resp.json()

    data, errors = collect(get, args.login)
    if _nothing(errors):
        print("; ".join(f"{part}: {text}" for part, text in errors.items()), file=sys.stderr)
        return 1
    emit("habr", data, errors)
    return 0


if __name__ == "__main__":
    sys.exit(main())
