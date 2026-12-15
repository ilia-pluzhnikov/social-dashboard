"""Bluesky collector for the dashboard: the public API, no keys and no login.

A self-contained file: it imports none of its neighbours and carries a verbatim copy of scrub_error/emit
from common_snippet.md. There is no secret, so redact is not needed.

    python collectors/bluesky.py --handle name.bsky.social     the full handle, as in bsky.app/profile/HANDLE

Requests to https://public.api.bsky.app/xrpc, the API of Bluesky for reading without a login:
- app.bsky.actor.getProfile: the number of followers and the current handle;
- app.bsky.feed.getAuthorFeed, pages of LIMIT by the cursor: the account's posts with their numbers of likes,
  replies, reposts and quotes. The filter posts_no_replies leaves out replies; reposts of other people's posts
  come in the same feed (an item with "reason") and are skipped: they are not own posts.

Snapshot parts (each in its own try: a failure -> errors[part], the rest is still emitted):
    handle, followers   the profile; no handle in the answer -> the one from the command line
    posts               own posts of the last POSTS_DAYS days (13 weeks of the posting activity charts, the page's
                        longest window is 90 days) and the LATEST newest ones at any age among the received pages:
                        an account after a long pause still shows its latest posts. Newest first:
                        [{"id", "timestamp" (ISO UTC), "url", "text" (≤ TEXT_MAX characters),
                          "likes", "replies", "reposts", "quotes"}]

History depth. The API gives no views, and followers and reactions are values at request time: no past days
and no period parameters. Follower growth builds up from our own daily snapshots; the posts of any page window
are there from the first snapshot.

The feed goes from the newest to the oldest by the time of the item: for a post the earlier of createdAt (the
author's app writes it, so it can be in the future) and indexedAt (when the server saw the post), for a repost
the time of the repost. The first item older than the window ends the paging.
A failed list has no key in data (not []): "unknown" ≠ "no posts". So a failed page, more than MAX_PAGES
pages, a post without an address, a time or one of its numbers fails the whole list: a part of it would look
like fewer posts.

Timing: a BUDGET for all requests, TIMEOUT per request, but no more than what is left of the budget. A request
started at the very end runs up to ≈ 2 × TIMEOUT (connect and read separately), within the limit of the bluesky
job (socialdash/jobs.py). Out of budget -> errors[part] = NO_TIME.

Exit: 0 — the snapshot is printed (maybe with partial failures in errors); 1 — no part was collected, the
reason is the last line of stderr; 2 — bad arguments.
"""
import argparse
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone

API = "https://public.api.bsky.app/xrpc"
PROFILE_URL = API + "/app.bsky.actor.getProfile"
FEED_URL = API + "/app.bsky.feed.getAuthorFeed"
HEADERS = {"User-Agent": "social-dashboard/0.1", "Accept": "application/json"}   # a neutral client name
FILTER = "posts_no_replies"
# window of the post list: the posting activity charts show 13 ISO weeks up to the current one, and the earliest
# of them began less than 13 × 7 = 91 days ago; with a 90-day window the first snapshot would undercount it
POSTS_DAYS = 13 * 7
LATEST = 10                     # and this many of the newest at any age: the page lists the latest posts
LIMIT = 100                     # items per page: the API maximum
MAX_PAGES = 50                  # 5000 posts and reposts in 13 weeks, about 55 a day
TOO_MANY = (f"more than {MAX_PAGES * LIMIT} posts and reposts in {POSTS_DAYS} days: the list is not collected; "
            "raise MAX_PAGES in collectors/bluesky.py")
TEXT_MAX = 80
TIMEOUT = 15    # seconds for connect and separately for read, no more than the budget left
BUDGET = 90     # seconds for all requests; + 2 × TIMEOUT + 20 for startup ≤ the bluesky job timeout
NO_TIME = f"out of time (budget {BUDGET} s)"
NOT_FOUND = "Profile not found"         # the API's answer (HTTP 400) to an unknown handle
NO_DOMAIN = "handle.invalid"            # the API's stand-in for a handle whose domain no longer confirms it
COUNTS = (("likes", "likeCount"), ("replies", "replyCount"), ("reposts", "repostCount"), ("quotes", "quoteCount"))
HANDLE_RE = re.compile(r"(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?")
POST_URI = re.compile(r"at://(did:[a-z]+:[A-Za-z0-9._:%-]+)/app\.bsky\.feed\.post/([A-Za-z0-9._~:-]+)")
POST_URL = "https://bsky.app/profile/{did}/post/{id}"     # by the account's permanent id: a new handle does not break it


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
    """Our own failure with a safe text (missing field, out of time): it may be printed."""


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


def error_text(e: Exception, handle: str) -> str:
    """Text for errors and stderr: Reported as it is, an unknown handle by name, the rest is scrub_error.
    Bluesky answers {"error": "<name>", "message": "<text>"}, not error.message: its text is added here."""
    if isinstance(e, Reported):
        return str(e)
    text = scrub_error(e)
    try:
        message = _dict(e.response.json()).get("message")
    except Exception:
        message = None
    if not isinstance(message, str):
        return text
    if message == NOT_FOUND:
        return f"no such account: {handle}"
    return f"{text}{message}"[:200]


def _int(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def parse_time(value) -> datetime | None:
    """API time (2026-10-18T07:00:00.000Z) -> aware UTC; unparsable -> None."""
    if not isinstance(value, str):
        return None
    try:
        ts = datetime.fromisoformat(value.strip())
        return (ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def parse_profile(payload, handle: str) -> dict:
    """getProfile answer -> {"handle", "followers"}; no number of followers -> Reported."""
    followers, name = _int(_dict(payload).get("followersCount")), _dict(payload).get("handle")
    if followers is None:
        raise Reported("missing field followersCount")
    known = isinstance(name, str) and name != NO_DOMAIN and HANDLE_RE.fullmatch(name.lower())
    return {"handle": name if known else handle, "followers": followers}


def parse_item(item) -> tuple[datetime, dict | None]:
    """A feed item -> (its time, the post of the snapshot); a repost -> (its time, None).
    A missing address, time or number -> Reported: a format change must not turn into zeros."""
    reason, post = _dict(item).get("reason"), _dict(_dict(item).get("post"))
    if reason is not None:
        ts = parse_time(_dict(reason).get("indexedAt"))
        if ts is None:
            raise Reported("repost without a time")
        return ts, None
    uri = POST_URI.fullmatch(post["uri"]) if isinstance(post.get("uri"), str) else None
    if uri is None:
        raise Reported("post without an address")
    record = _dict(post.get("record"))
    times = [ts for value in (record.get("createdAt"), post.get("indexedAt")) if (ts := parse_time(value))]
    if not times:
        raise Reported("post without a time")
    counts = {name: _int(post.get(field)) for name, field in COUNTS}
    missing = [field for name, field in COUNTS if counts[name] is None]
    if missing:
        raise Reported(f"missing field {missing[0]}")
    text = record.get("text")
    return min(times), {"id": uri[2], "timestamp": min(times).isoformat(timespec="seconds"),
                        "url": POST_URL.format(did=uri[1], id=uri[2]),
                        "text": " ".join(text.split())[:TEXT_MAX].rstrip() if isinstance(text, str) else "", **counts}


def list_posts(get, handle: str, since: datetime) -> list[dict]:
    """Own posts not earlier than since and the LATEST newest ones of the received pages, newest first.
    A page without own posts is normal (reposts only); the paging ends at the first item older than since or
    when there is no cursor."""
    rows: dict[str, tuple[datetime, dict]] = {}
    params = {"actor": handle, "filter": FILTER, "limit": LIMIT}
    for _ in range(MAX_PAGES):
        body = _dict(get(FEED_URL, dict(params)))
        if not isinstance(body.get("feed"), list):
            raise Reported("missing field feed")
        over = False
        for item in body["feed"]:
            ts, post = parse_item(item)
            over = over or ts < since
            if post:
                rows.setdefault(post["id"], (ts, post))   # a feed shift between pages gives no duplicates
        params["cursor"] = body.get("cursor")
        if over or not params["cursor"]:
            break
    else:
        raise Reported(TOO_MANY)
    newest = sorted(rows.values(), key=lambda row: row[0], reverse=True)
    return [post for i, (ts, post) in enumerate(newest) if i < LATEST or ts >= since]


def collect(get, handle: str, now: datetime) -> tuple[dict, dict]:
    """Snapshot parts and errors. get(url, params) holds the headers, the timeout and the budget."""
    data, errors = {"handle": handle, "followers": None}, {}
    try:
        data.update(parse_profile(get(PROFILE_URL, {"actor": handle}), handle))
    except Exception as e:
        errors["profile"] = error_text(e, handle)
    try:
        data["posts"] = list_posts(get, handle, now - timedelta(days=POSTS_DAYS))
    except Exception as e:
        errors["posts"] = error_text(e, handle)
    return data, errors


def _handle(value: str) -> str:
    """The full handle; a leading @ and the profile address are fine: that is how people copy it."""
    handle = value.strip().removeprefix("https://bsky.app/profile/").removeprefix("@").rstrip("/").lower()
    if not HANDLE_RE.fullmatch(handle):
        raise argparse.ArgumentTypeError("expected the full handle from the profile address "
                                         "bsky.app/profile/HANDLE, like name.bsky.social")
    return handle


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="bluesky.py",
                                     description="Snapshot of a Bluesky account: followers and own posts.")
    parser.add_argument("--handle", required=True, type=_handle, help="the full handle: bsky.app/profile/HANDLE")
    return parser.parse_args(argv)


def _utf8_output() -> None:
    """Non-ASCII text in redirected Windows output: without this the old code page garbles it or breaks print."""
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

    data, errors = collect(get, args.handle, datetime.now(timezone.utc))
    if len(errors) == 2:
        print("; ".join(f"{part}: {text}" for part, text in errors.items()), file=sys.stderr)
        return 1
    emit("bluesky", data, errors)
    return 0


if __name__ == "__main__":
    sys.exit(main())
