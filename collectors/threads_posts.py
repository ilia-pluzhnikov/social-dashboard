"""Threads: own posts of the last 13 weeks and metrics of the fresh ones: a dashboard collector.

    python collectors/threads_posts.py --creds secrets/threads.json

The `threads-posts` job, once a day. The key file is the same as for threads_insights.py, but only
access_token is needed here. threads_insights.py renews the token (once a day); this collector only
reads the key file.

Requests to the Threads API, the token only in the `Authorization: Bearer` header:
- GET /me/threads: own posts of the last POSTS_DAYS days (13 weeks of the posting activity charts,
  the page's longest window is 90 days), in pages of LIMIT, then by the after cursor, at most
  MAX_PAGES pages. Reposts of other people's posts (media_type REPOST_FACADE) are not own posts and
  do not go into the snapshot. No first page -> exit 1; a later page fails -> errors["posts"],
  the posts already received are printed;
- GET /me?fields=id,username: the account name for the card; a failure -> errors["username"];
- GET /{id}/insights: views, likes, replies, reposts and quotes of a post, for the LATEST newest posts
  of any age and for the rest not older than INSIGHTS_DAYS days, at most INSIGHTS_MAX in all. Other posts
  have null metrics: their values are already in past snapshots, and the dashboard stitches post history
  by id. Without LATEST an account with a pause of a month would show its latest posts with no numbers,
  and a new user has no past snapshots to take them from. A failure ->
  errors["insights"]: how many posts were left without metrics and the reason of the first failure.

The snapshot, newest posts first:

    {"username": str | null,
     "posts": [{"id", "timestamp" (ISO UTC), "permalink", "text" (≤ TEXT_MAX characters),
                "media_type", "is_quote_post", "views", "likes", "replies", "reposts", "quotes"}]}

An error text is only the type, the HTTP code and error.message of the answer, never str(e) (it holds
the URL); the token is also scrubbed from it by its start (redact). Exit 2 for invalid arguments.

Time limits: all requests share a budget of BUDGET seconds from the start; a request's timeout is
TIMEOUT, but no more than what is left. A hung request runs up to ≈ 2 × TIMEOUT (connect and read
separately): BUDGET + 2 × TIMEOUT + 20 s for startup fit into the timeout of the `threads-posts` job
(socialdash/jobs.py). The budget runs out -> the remaining posts stay without metrics, and the
snapshot is still printed.
"""
import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

API = "https://graph.threads.net/v1.0"
LIST_URL = API + "/me/threads"
ME_URL = API + "/me"
INSIGHTS_URL = API + "/{media_id}/insights"
POST_FIELDS = "id,permalink,timestamp,text,media_type,is_quote_post"
METRICS = ("views", "likes", "replies", "reposts", "quotes")
REPOST = "REPOST_FACADE"        # someone else's post shared by you: not an own post, it has no metrics
# window of the post list: the posting activity charts show 13 ISO weeks up to the current one, and the
# earliest of them began less than 13 × 7 = 91 days ago; with a 90-day window the first snapshot would undercount it
POSTS_DAYS = 13 * 7
INSIGHTS_DAYS = 30              # metrics for posts not older than this
LATEST = 10                     # and for this many of the newest at any age: the page lists the latest posts
INSIGHTS_MAX = 50               # at most this many of the newest in all: a request per post, once a day
LIMIT = 100                     # posts per page: the API maximum
MAX_PAGES = 10                  # page cap: 1000 posts in 13 weeks is plenty
TEXT_MAX = 80
TIMEOUT = 20    # seconds for connect and separately for read, no more than the budget left
BUDGET = 120    # seconds for all requests; + 2 × TIMEOUT + 20 for startup ≤ the threads-posts job timeout
NO_TIME = f"out of time (budget {BUDGET} s)"
NO_DATA = "no data list in the response"
NO_USERNAME = "no username in the response"
NO_METRICS = "no metrics in the response"
TOO_MANY = f"hit the cap of {MAX_PAGES} pages: older posts were not requested"
_OFFSET_NO_COLON = re.compile(r"([+-]\d{2})(\d{2})$")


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


SECRET_HEAD = 16                # a quote of the secret in an error is recognized by this many first characters
SECRET_MIN = 4                  # a shorter piece is not a secret: every Meta token starts with "EAA"


def redact(text: str, secret: str) -> str:
    """text without the secret. scrub_error cuts the line at 200 characters, and a token may be longer
    than the rest of the line: the start of the secret is searched, its first SECRET_HEAD characters
    anywhere (from there to the end of the line -> ***) or a shorter start, at least SECRET_MIN long,
    on which the line breaks off."""
    if not secret:
        return text
    head = secret[:SECRET_HEAD]
    at = text.find(head)
    if at >= 0:
        return text[:at] + "***"
    for n in range(min(len(head) - 1, len(text)), SECRET_MIN - 1, -1):
        if text.endswith(secret[:n]):
            return text[:-n] + "***"
    return text


class OutOfTime(Exception):
    """The run's budget ran out before a request: errors get NO_TIME, not the exception name."""


class BadAnswer(Exception):
    """A 200 answer without a needed field. text is the ready text for errors: nothing from the answer."""

    def __init__(self, text: str):
        super().__init__(text)
        self.text = text


class Budget:
    """The run's overall time limit: check() before each request, time is up -> OutOfTime."""

    def __init__(self, seconds: float):
        self.end = time.monotonic() + seconds

    def check(self) -> None:
        if time.monotonic() >= self.end:
            raise OutOfTime()

    def timeout(self, cap: float) -> float:
        """Timeout of a request: no more than cap and the budget left, but at least a second."""
        return min(cap, max(1.0, self.end - time.monotonic()))


def error_text(e: Exception, secret: str) -> str:
    """Text for errors and stderr: out of time -> NO_TIME, an answer without a field -> its text,
    the rest -> scrub_error; the token is scrubbed."""
    if isinstance(e, OutOfTime):
        return NO_TIME
    if isinstance(e, BadAnswer):
        return e.text
    return redact(scrub_error(e), secret)


def _int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def parse_time(value) -> datetime | None:
    """API time (2026-10-18T07:00:00+0000, …Z, …+00:00) -> aware UTC; unparsable -> None."""
    if not isinstance(value, str):
        return None
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    s = _OFFSET_NO_COLON.sub(r"\1:\2", s)
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def parse_post(raw) -> tuple[datetime, dict] | None:
    """A post of the API list -> (time, snapshot post without metrics); a repost of someone else's post,
    no id or no time -> None. The text is cut to TEXT_MAX: the page shows the start, and posts repeat
    in every snapshot."""
    if not isinstance(raw, dict) or raw.get("media_type") == REPOST:
        return None
    post_id = raw.get("id")
    if isinstance(post_id, bool) or not isinstance(post_id, (str, int)) or not str(post_id):
        return None
    ts = parse_time(raw.get("timestamp"))
    if ts is None:
        return None
    text, link, kind, quote = raw.get("text"), raw.get("permalink"), raw.get("media_type"), raw.get("is_quote_post")
    post = {
        "id": str(post_id),
        "timestamp": ts.isoformat(timespec="seconds"),
        "permalink": link if isinstance(link, str) and link else None,
        "text": text[:TEXT_MAX] if isinstance(text, str) else "",
        "media_type": kind if isinstance(kind, str) else None,
        "is_quote_post": quote if isinstance(quote, bool) else None,
    }
    return ts, {**post, **{name: None for name in METRICS}}


def list_posts(get, since: int, text) -> tuple[list[dict], str | None]:
    """Raw posts of the /me/threads pages from since on; text(e) is the error text.

    -> (posts, reason the list is incomplete, or None). The first page fails -> an exception: there
    is no snapshot without it. Pages go by the after cursor while there is one and the page is not
    empty, but no more than MAX_PAGES."""
    raw, after = [], None
    for page in range(MAX_PAGES):
        params = {"fields": POST_FIELDS, "since": since, "limit": LIMIT}
        if after:
            params["after"] = after
        try:
            body = get(LIST_URL, params)
            data = _dict(body).get("data")
            if not isinstance(data, list):
                raise BadAnswer(NO_DATA)
        except Exception as e:
            if page == 0:
                raise
            return raw, text(e)
        raw.extend(data)
        cursor = _dict(_dict(_dict(body).get("paging")).get("cursors")).get("after")
        if not data or not isinstance(cursor, str) or not cursor or cursor == after:
            return raw, None
        after = cursor
    return raw, TOO_MANY


def own_posts(raw: list, since: datetime) -> list[tuple[datetime, dict]]:
    """Own posts not earlier than since, one per id, newest first."""
    by_id = {}
    for item in raw:
        parsed = parse_post(item)
        if parsed and parsed[0] >= since:
            by_id.setdefault(parsed[1]["id"], parsed)
    return sorted(by_id.values(), key=lambda pair: pair[0], reverse=True)


def parse_post_insights(resp_json) -> dict:
    """/{id}/insights answer -> {metric: number | None}; no metric at all -> BadAnswer.
    The value is values[0].value (period lifetime); total_value.value in case of the other shape."""
    found = {}
    for item in _dict(resp_json).get("data") or []:
        if not isinstance(item, dict) or item.get("name") not in METRICS:
            continue
        values = item.get("values")
        first = values[0] if isinstance(values, list) and values else {}
        value = _int(_dict(first).get("value"))
        if value is None:
            value = _int(_dict(item.get("total_value")).get("value"))
        found[item["name"]] = value
    if not any(value is not None for value in found.values()):
        raise BadAnswer(NO_METRICS)
    return {name: found.get(name) for name in METRICS}


def add_insights(get, posts: list[tuple[datetime, dict]], now: datetime, text) -> str | None:
    """Metrics for the LATEST newest posts and the others not older than INSIGHTS_DAYS (at most INSIGHTS_MAX), in place.
    -> None or "N of M without metrics: reason of the first failure". Out of budget: no more requests."""
    chosen = [post for i, (ts, post) in enumerate(posts)
              if i < LATEST or now - ts <= timedelta(days=INSIGHTS_DAYS)][:INSIGHTS_MAX]
    failed, first = 0, None
    for i, post in enumerate(chosen):
        try:
            post.update(parse_post_insights(
                get(INSIGHTS_URL.format(media_id=post["id"]), {"metric": ",".join(METRICS)})))
        except Exception as e:
            failed += 1
            first = first or text(e)
            if isinstance(e, OutOfTime):
                failed += len(chosen) - i - 1
                break
    return f"{failed} of {len(chosen)} without metrics: {first}" if failed else None


def parse_username(resp_json) -> str:
    """GET /me answer -> username without @; no field -> BadAnswer."""
    name = _dict(resp_json).get("username")
    if not isinstance(name, str) or not name.strip().lstrip("@"):
        raise BadAnswer(NO_USERNAME)
    return name.strip().lstrip("@")


def collect(get, now: datetime, text) -> tuple[dict, dict]:
    """(data, errors) of the snapshot. The first page of the list fails -> an exception."""
    since = now - timedelta(days=POSTS_DAYS)
    errors = {}
    raw, posts_error = list_posts(get, int(since.timestamp()), text)
    if posts_error:
        errors["posts"] = posts_error
    posts = own_posts(raw, since)
    username = None
    try:
        username = parse_username(get(ME_URL, {"fields": "id,username"}))
    except Exception as e:
        errors["username"] = text(e)
    insights_error = add_insights(get, posts, now, text)
    if insights_error:
        errors["insights"] = insights_error
    return {"username": username, "posts": [post for _, post in posts]}, errors


def read_token(path: str) -> str:
    """access_token from the JSON key file without spaces at the ends (pasted with a line break, it
    would break the header); no field -> KeyError. The file is read as bytes: json itself recognizes
    UTF-8 with and without BOM, UTF-16 and UTF-32, which is what Notepad and PowerShell 5.1 write."""
    with open(path, "rb") as fh:
        creds = json.load(fh)
    token = creds.get("access_token") if isinstance(creds, dict) else None
    if not isinstance(token, str) or not token.strip():
        raise KeyError("access_token")
    return token.strip()


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="threads_posts.py", description="Threads: own posts of the last 13 weeks and metrics of the fresh ones.")
    parser.add_argument("--creds", required=True, metavar="PATH", help="JSON key file with access_token")
    return parser.parse_args(argv)


def _utf8_output() -> None:
    """Non-ASCII text in redirected Windows output: without this the old code page garbles it or breaks print."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    _utf8_output()
    try:
        args = parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as e:   # argparse has already printed usage and the reason
        return e.code if isinstance(e.code, int) else 2
    import requests   # here, not at the top: tests load the module without network and without requests

    name = os.path.basename(args.creds) or "creds"   # the full path would show the OS user name on the page
    try:
        token = read_token(args.creds)
    except KeyError:
        print(f"key file {name}: no access_token", file=sys.stderr)
        return 1
    except Exception as e:   # only the type: a parse exception text may quote the content
        print(f"key file {name}: {type(e).__name__}", file=sys.stderr)
        return 1
    headers = {"Authorization": f"Bearer {token}"}
    budget = Budget(BUDGET)

    def get(url: str, params: dict) -> dict:
        budget.check()
        resp = requests.get(url, headers=headers, params=params, timeout=budget.timeout(TIMEOUT))
        resp.raise_for_status()
        return resp.json()

    def text(e: Exception) -> str:
        return error_text(e, token)

    try:
        data, errors = collect(get, datetime.now(timezone.utc), text)
    except Exception as e:
        print(f"posts: {text(e)}", file=sys.stderr)
        return 1
    emit("threads-posts", data, errors)
    return 0


if __name__ == "__main__":
    sys.exit(main())
