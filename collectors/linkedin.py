"""LinkedIn (your own profile) via Apify: dashboard collector, modes profile | posts.

LinkedIn's official API for a personal profile's counters and posts is part of its Community
Management API, which it grants only to registered organizations, so a paid scraper on Apify reads
them: one POST to Apify per run, read only. The source is experimental: the actor is a third party's,
and its response format may change any day.

    python collectors/linkedin.py profile --creds secrets/apify.json --profile-url URL [--max-usd X]
    python collectors/linkedin.py posts [--max-posts N] --creds secrets/apify.json --profile-url URL [--max-usd X]

The --creds file is JSON {"api_token": "<Apify token>"}. No file or field -> exit 1, stderr holds
only the file and field names (or the exception type): never the value or the exception text. The
token goes only in the `Authorization: Bearer` header, never as a URL parameter.

--max-usd caps the spend of one actor run (the run parameter maxTotalChargeUsd, $0.10 by default):
a config mistake or a pricier actor cannot eat the monthly limit in one run. Apify stops the actor
at the cap, and a cut-off posts snapshot would look like the full feed. So the collector refuses a
cap below the expected run price (PRICE_USD; the prices are with the modes below): an argument error
before any request. A seed of more than 50 posts needs a higher cap.

    profile   actor harvestapi~linkedin-profile-scraper -> source "linkedin",
              data = {"followers", "connections"}: only these two counters; name, emails,
              positions, about and the rest of the response are dropped. About $0.004 a run.
    posts     actor harvestapi~linkedin-profile-posts: the 10 latest posts, no reposts, no
              lists of reactors or commenters -> source "linkedin-posts",
              data.posts = [{"date" (ISO UTC), "text" (≤ 80), "reactions", "comments"}],
              data.max_posts is the requested maxPosts, data.truncated: the actor returned at
              least maxPosts items (before other authors are dropped), so the feed is longer than
              the snapshot; an empty response goes to errors: for a profile with posts, emptiness
              is more likely a scrape failure. About $0.02 for 10 posts.
    posts --max-posts N
              the same, but the N latest posts (1…100): a one-off seed of the history, which the
              block then extends with daily snapshots; the price grows with N (~$0.08 for 40).

No mode has history by date: the actor returns the current counters and the N latest posts, not
"the last 90 days". So the page windows (up to 90 days) fill up with snapshots: growth after that
many days of daily profile snapshots, posts once the earliest snapshot (or a seed that went deeper
than the window start) covers the window; until then the window shows "—" with a hint
(socialdash/blocks/linkedin.py). The daily run stays the same: the same 10 posts, the same price.

Post text is only your own: the top-level content field (for a quote post, the author's own
comment); the nested quoted post is never read. A post by another author (a repost that slipped
through includeReposts=false: author.publicIdentifier differs from the slug of --profile-url; both
sides go through unquote, strip, lower) stays out of the snapshot, and its count goes to errors.
The guard alone never fails the mode: if no post matches, the slug is wrong, not the posts foreign
(own targetUrls, reposts off): the posts stay, the filter is off for this run, an entry in errors;
no slug extracted -> no filter, an entry in errors.

The request is run-sync-get-dataset-items?timeout=300: Apify holds the connection up to 300 s while
the actor runs. The requests timeout is (10, 320): connect 10 s, read 320 s; the collector gives up
before the runner kills it at the job's limit (socialdash/jobs.py) and has time to print the reason.
A mode has one part, so its failure (HTTP 408: the actor ran out of time, 402: the Apify account ran
out of money, the network) is exit 1 with the scrub_error text on stderr: no snapshot without its
only part. A response without an expected field goes to errors, not a silent None; no profile
counter at all -> exit 1.

Error texts go through scrub_error, then the token is cleaned out by its start: scrub_error cuts
the text at 200 characters, so the full token may no longer be in the line.
"""
import argparse
import json
import math
import os
import sys
from datetime import datetime, timezone
from urllib.parse import unquote, urlsplit

API = "https://api.apify.com/v2"
WAIT = 300                      # ?timeout=: how long Apify holds the connection while the actor runs
TIMEOUT = (10, 320)             # connect, read: the collector gives up before the runner's job limit
PROFILE_ACTOR = "harvestapi~linkedin-profile-scraper"
POSTS_ACTOR = "harvestapi~linkedin-profile-posts"
PROFILE_MODE = "Profile details no email ($4 per 1k)"
MAX_POSTS = 10
MAX_POSTS_CAP = 100             # --max-posts cap: a seed, not a dump of the whole feed
MAX_USD = 0.10                  # default spend cap per run: five times the price of 10 posts
MAX_USD_CAP = 5.0               # a config typo must not allow a run pricier than the monthly free plan
PRICE_USD = {"profile": 0.004, "posts": 0.002}   # per profile / per post, from a trial run; the actor may get pricier
TEXT_MAX = 80
SOURCES = {"profile": "linkedin", "posts": "linkedin-posts"}
PROFILE_FIELDS = (("followerCount", "followers"), ("connectionsCount", "connections"))   # response field -> key
POST_FIELDS = (("postedAt", "date"), ("engagement.likes", "reactions"), ("engagement.comments", "comments"))
NO_MATCH = ("author.publicIdentifier differs from the --profile-url slug in all {} posts: author filter off, "
            "check the profile URL")
NO_SLUG = "no slug in --profile-url: author filter not applied"
# Python of the environment in the repository root, for hints: macOS and Linux often have no bare
# python, and on Windows it is the global Python without the dependencies
VENV_PYTHON = r".venv\Scripts\python.exe" if os.name == "nt" else ".venv/bin/python"
NO_REQUESTS = ("requests is not installed: run Python from .venv; to install it there: "
               f"{VENV_PYTHON} -m pip install -r requirements.txt")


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
    """Our own failure with a safe text (missing field, empty response): it may be printed."""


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


def error_text(problem, secret: str | None) -> str:
    """Text for stderr: Reported as is, any other exception through scrub_error; the token is cleaned out."""
    text = str(problem) if isinstance(problem, Reported) else scrub_error(problem)
    return redact(text, secret or "")


def _missing(names: list[str]) -> str:
    """"missing field x" / "missing fields: x, y": the text of an errors entry."""
    return f"missing field {names[0]}" if len(names) == 1 else f"missing fields: {', '.join(names)}"


def _count(value) -> int | None:
    """A counter of the response: an integer as is; bool, string, null -> None."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def load_field(path: str, field: str) -> str:
    """The string field of the JSON file path, stripped; missing or empty -> Reported with the file and
    field names or the exception type: never the value or the exception text (it could quote the cred).
    The file is read as bytes: json itself detects UTF-8 with and without BOM, UTF-16 and UTF-32, as
    Notepad and PowerShell 5.1 write them."""
    name = os.path.basename(path)
    try:
        with open(path, "rb") as fh:
            creds = json.load(fh)
    except Exception as e:
        raise Reported(f"{name}: {type(e).__name__}") from None
    if not isinstance(creds, dict):
        raise Reported(f"{name}: not a JSON object")
    value = creds.get(field)
    value = value.strip() if isinstance(value, str) else ""
    if not value:
        raise Reported(f"{name}: missing field {field}")
    return value


def _max_posts(text: str) -> int:
    """--max-posts: ASCII digits within 1…MAX_POSTS_CAP (int() would accept "４０" too)."""
    if text.isascii() and text.isdigit() and 1 <= int(text) <= MAX_POSTS_CAP:
        return int(text)
    raise argparse.ArgumentTypeError(f"expected a whole number from 1 to {MAX_POSTS_CAP}")


def _max_usd(text: str) -> float:
    """--max-usd: dollars, above 0 and at most MAX_USD_CAP (nan and inf do not pass)."""
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if math.isfinite(value) and 0 < value <= MAX_USD_CAP:
        return value
    raise argparse.ArgumentTypeError(f"expected an amount in dollars above 0 and at most {MAX_USD_CAP:g}")


def _profile_url(text: str) -> str:
    """--profile-url, stripped: it comes from the config as is."""
    if not text.strip():
        raise argparse.ArgumentTypeError("empty URL")
    return text.strip()


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Run arguments; wrong ones -> SystemExit(2) with the usage hint (argparse)."""
    parser = argparse.ArgumentParser(
        prog="linkedin.py", description="LinkedIn via Apify: profile counters or the latest posts.")
    parser.add_argument("mode", choices=tuple(SOURCES),
                        help="profile: followers and connections; posts: your latest posts")
    parser.add_argument("--creds", required=True, help='JSON file {"api_token": "<Apify token>"}')
    parser.add_argument("--profile-url", required=True, type=_profile_url,
                        help="your profile URL: https://www.linkedin.com/in/<slug>/")
    parser.add_argument("--max-posts", type=_max_posts,
                        help=f"posts only: how many latest posts to fetch, 1…{MAX_POSTS_CAP} (default {MAX_POSTS})")
    parser.add_argument("--max-usd", type=_max_usd, default=MAX_USD,
                        help=f"spend cap per run, $ (default {MAX_USD:.2f})")
    args = parser.parse_args(argv)
    if args.max_posts is not None and args.mode != "posts":
        parser.error("--max-posts only works in posts mode")
    if args.max_posts is None:
        args.max_posts = MAX_POSTS
    price = expected_price(args.mode, args.max_posts)
    if args.max_usd < price:
        parser.error(f"--max-usd {args.max_usd:g} is below the expected run price (~${price:g}): "
                     "Apify would cut the snapshot short; raise the cap")
    return args


def expected_price(mode: str, max_posts: int = MAX_POSTS) -> float:
    """Expected price of a mode's run, $: the profile is one item, posts are paid per post."""
    return PRICE_USD["profile"] if mode == "profile" else round(PRICE_USD["posts"] * max_posts, 4)


def actor_input(mode: str, profile_url: str, max_posts: int = MAX_POSTS) -> tuple[str, dict]:
    """(actor, input) of a mode: only the profile counters / your own posts without the people around them."""
    if mode == "profile":
        return PROFILE_ACTOR, {"queries": [profile_url], "profileScraperMode": PROFILE_MODE}
    return POSTS_ACTOR, {"targetUrls": [profile_url], "maxPosts": max_posts, "includeQuotePosts": True,
                         "includeReposts": False, "scrapeReactions": False, "scrapeComments": False}


def run_params(max_usd: float) -> dict:
    """Run parameters in the query string: the wait and the spend cap. Apify reads maxTotalChargeUsd
    only there: in the request body it would go to the actor as part of its input and limit nothing."""
    return {"timeout": WAIT, "maxTotalChargeUsd": max_usd}


def _norm(ident: str) -> str:
    """One normalization of the public identifier for both sides of the comparison."""
    return unquote(ident).strip().lower()


def own_slug(profile_url: str) -> str | None:
    """The identifier after the in segment (…/in/<slug>/; scheme and host optional), through _norm;
    no such segment -> None."""
    parts = [part for part in urlsplit(profile_url.strip()).path.split("/") if part.strip()]
    at = parts.index("in") + 1 if "in" in parts else len(parts)
    return (_norm(parts[at]) or None) if at < len(parts) else None


def pick_profile(item: dict) -> dict:
    """An item of the profile actor -> exactly {"followers", "connections"}; everything else is dropped."""
    return {key: _count(item.get(field)) for field, key in PROFILE_FIELDS}


def _posted_at(value) -> str | None:
    """The actor's postedAt -> ISO UTC: date (ISO), else timestamp (ms epoch); neither -> None.
    A string without a time zone is taken as UTC."""
    posted = value if isinstance(value, dict) else {"date": value}
    text, stamp = posted.get("date"), posted.get("timestamp")
    if isinstance(text, str):
        try:
            dt = datetime.fromisoformat(text)
            return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(
                timezone.utc).isoformat(timespec="seconds")
        except (ValueError, OverflowError):
            pass
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
        try:
            return datetime.fromtimestamp(stamp / 1000, tz=timezone.utc).isoformat(timespec="seconds")
        except (ValueError, OverflowError, OSError):
            pass
    return None


def _reactions(engagement: dict) -> int | None:
    """Sum of engagement.reactions[].count; no breakdown by type -> engagement.likes."""
    rows = engagement.get("reactions")
    counts = [count for row in (rows if isinstance(rows, list) else [])
              if isinstance(row, dict) and (count := _count(row.get("count"))) is not None]
    return sum(counts) if counts else _count(engagement.get("likes"))


def pick_post(item: dict) -> dict:
    """An item of the posts actor -> exactly {"date", "text", "reactions", "comments"}.

    text is the top-level content field (your own text; for a quote post, your own comment), ≤ 80
    characters. The nested quoted post, the author, links and images are not read."""
    engagement, content = _dict(item.get("engagement")), item.get("content")
    return {"date": _posted_at(item.get("postedAt")),
            "text": content.strip()[:TEXT_MAX] if isinstance(content, str) else "",
            "reactions": _reactions(engagement),
            "comments": _count(engagement.get("comments"))}


def _author(item: dict) -> str | None:
    """The item's author.publicIdentifier through _norm; not in the response -> None (nothing to check)."""
    ident = _dict(item.get("author")).get("publicIdentifier")
    return (_norm(ident) or None) if isinstance(ident, str) else None


def _items(payload) -> list[dict]:
    """The run-sync-get-dataset-items response is a JSON array of dataset items; non-dicts are skipped."""
    if not isinstance(payload, list):
        raise Reported("the response is not a list")
    return [item for item in payload if isinstance(item, dict)]


def collect_profile(items: list[dict]) -> tuple[dict, dict]:
    """The first item -> (data, errors); no item or no counter at all -> Reported."""
    if not items:
        raise Reported("empty response")
    data = pick_profile(items[0])
    missing = [field for field, key in PROFILE_FIELDS if data[key] is None]
    if len(missing) == len(PROFILE_FIELDS):
        raise Reported(_missing(missing))
    return data, ({"profile": _missing(missing)} if missing else {})


def collect_posts(items: list[dict], slug: str | None) -> tuple[dict, dict]:
    """Your own posts -> (data, errors); never raises Reported.

    The author filter works only when there is a slug and at least one post matches it: then the
    others are dropped and counted in errors. None matches -> the filter cannot be trusted (wrong
    slug), the posts stay, NO_MATCH; no slug -> the posts stay, NO_SLUG.
    Posts without an author in the response always stay."""
    authors = [_author(item) for item in items]
    mismatched = sum(1 for author in authors if author is not None and author != slug) if slug else 0
    filtering = slug is not None and slug in authors
    posts, dropped, missing = [], 0, set()
    for item, author in zip(items, authors):
        if filtering and author is not None and author != slug:
            dropped += 1
            continue
        post = pick_post(item)
        missing.update(field for field, key in POST_FIELDS if post[key] is None)
        posts.append(post)
    problems = [] if items else ["empty response"]
    if missing:
        problems.append(_missing([field for field, _ in POST_FIELDS if field in missing]))
    if slug is None:
        problems.append(NO_SLUG)
    elif dropped:
        problems.append(f"posts by another author skipped: {dropped}")
    elif mismatched:
        problems.append(NO_MATCH.format(mismatched))
    return {"posts": posts}, ({"posts": "; ".join(problems)} if problems else {})


def _requests():
    """requests is imported here, not at the top: tests load the module without network and without it,
    and a person without the dependencies installed gets a hint instead of a traceback."""
    try:
        import requests
    except ImportError:
        raise Reported(NO_REQUESTS) from None
    return requests


def _utf8_output() -> None:
    """Non-ASCII text in redirected Windows output: without this the old code page garbles it or breaks print."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    _utf8_output()
    try:
        args = parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as e:          # argparse: wrong arguments -> 2, --help -> 0
        return e.code if isinstance(e.code, int) else 2
    mode, token = args.mode, None
    try:
        token = load_field(args.creds, "api_token")
        requests = _requests()
        actor, body = actor_input(mode, args.profile_url, args.max_posts)
        resp = requests.post(f"{API}/acts/{actor}/run-sync-get-dataset-items", params=run_params(args.max_usd),
                             headers={"Authorization": f"Bearer {token}"}, json=body, timeout=TIMEOUT)
        resp.raise_for_status()
        items = _items(resp.json())
        if mode == "profile":
            data, errors = collect_profile(items)
        else:
            data, errors = collect_posts(items, own_slug(args.profile_url))
            data["max_posts"], data["truncated"] = args.max_posts, len(items) >= args.max_posts
    except Exception as e:
        print(f"{mode}: {error_text(e, token)}", file=sys.stderr)
        return 1
    emit(SOURCES[mode], data, errors)
    return 0


if __name__ == "__main__":
    sys.exit(main())
