"""Instagram collector: the profile and daily account statistics through the Instagram Graph API.

    python collectors/instagram.py profile --creds secrets/instagram.json
    python collectors/instagram.py daily --creds secrets/instagram.json [--backfill-days N] [--utc-offset HOURS]

The key file is JSON {"access_token": "…", "ig_user_id": "1784…"}: a Meta user token with access to
a professional Instagram account and that account's numeric id in the Graph API. The collector only
reads: GET requests to graph.facebook.com.

    profile   GET /{ig}?fields=username,followers_count,media_count -> snapshot "instagram"
    daily     snapshot "instagram-daily", parts:
              reach_daily      daily reach for N days (90 by default), in pieces of ≤ 30 days
              totals           total_value per window of WINDOWS (7, 30, 90 days), see below
              follows          follows_and_unfollows for 30 days, breakdown follow_type
              media            the last 50 posts, caption cut to 80 characters
              latest_insights  insights of the first of them (Reels also have views)
              stories          active stories and the reach of each (story insights live one day)
              token            token expiry: unix seconds -> ISO, 0 ("never") -> null

Totals windows. Meta gives total_value for a since..until of at most 30 days and keeps account metrics
for up to 90 days. A window of up to 30 days is one request with every TOTAL_VALUE metric. The 90-day
window is three back-to-back requests of 30 days, and the snapshot gets only the SUMMABLE sums: views
("how many times content was shown") and total_interactions ("how many interactions") count events,
so they add up. reach and accounts_engaged are unique accounts, and Meta describes profile_views as a
number of users: a sum of pieces would count one person up to three times, so the 90-day window has
none of them (the page shows "—"). One missing piece means no sum. Meta no longer keeps the previous
90-day window (180 days back).

The token goes only in the `Authorization: Bearer` header and is never printed. One exception is
debug_token: the Graph API takes the token under inspection only as the input_token parameter. Its
error, like any other, goes through scrub_error, and the token itself is removed from error texts
(redact): Meta may quote it in error.message.

Each daily part has its own try: a failure -> errors[part] (totals windows are "totals.7",
"totals.30", "totals.90"), the rest is still returned. A response without the expected field is an
errors entry too, not a silent None. Exit code 1: the key file cannot be read or has the wrong
fields, profile failed, or daily collected no part at all; 2: bad arguments.

Timing: all requests share a budget of 240 s from the start. A request timeout is 20 s, but no more
than what is left of the budget; a scalar requests timeout applies to connect and read separately,
so a hung request runs up to 2 × 20 s. 240 + 40 fits into the 300 s after which the runner kills the
collector (socialdash/jobs.py) and there is no snapshot at all. daily makes 13+K requests (K: stories
of the day): three for the 90-day window and three more for 90 days of daily reach.
The remaining time is checked before each request; when it runs out, errors[part] = "out of time
(budget 240 s)", and the snapshot is still printed. Parts go from what cannot be fetched later
(stories) to what Meta keeps for long (daily reach).
"""
import argparse
import json
import math
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone

BASE = "https://graph.facebook.com/v26.0"
TIMEOUT = 20                    # seconds for connect and again for read, no more than the budget left
BUDGET = 240                    # seconds for all requests; + 2 × TIMEOUT ≤ the instagram-daily job timeout
NO_TIME = f"out of time (budget {BUDGET} s)"
MODES = ("profile", "daily")
PROFILE_FIELDS = ("followers_count", "media_count")
WINDOWS = (7, 30, 90)           # page windows in days, as socialdash.blocks.WINDOWS (the package is not imported here)
# daily reach for the longest window at once: Meta keeps account metrics for up to 90 days, no further
DEFAULT_BACKFILL = max(WINDOWS)
MAX_CHUNK_DAYS = 30             # Meta's limit on since..until for account insights
TOTAL_VALUE = ("views", "total_interactions", "profile_views", "accounts_engaged", "reach")
SUMMABLE = ("views", "total_interactions")   # event counters: a window over 30 days is a sum of pieces
FOLLOWS_DAYS = 30
FOLLOW_TYPES = {"FOLLOWER": "follows", "NON_FOLLOWER": "unfollows"}
MEDIA_FIELDS = "id,timestamp,media_product_type,like_count,comments_count,caption,permalink"
MEDIA_LIMIT = 50
MEDIA_PAGES = 3                 # if Meta returns fewer than limit, follow the after cursor
CAPTION_MAX = 80
REELS_METRICS = ("reach", "likes", "comments", "shares", "saved", "views")
POST_METRICS = ("reach", "likes", "comments", "shares", "saved")
TOKEN_FIELDS = ("data_access_expires_at", "expires_at")
CREDS_FIELDS = ("access_token", "ig_user_id")
# UTC offset in hours from which most of a Pacific day falls on the next local date (meta_day):
# halfway between +4 (PT winter time) and +5 (summer time)
NEXT_DAY_FROM = 4.5
# The environment's Python from the repository root, for hints: macOS and Linux often have no bare
# python, and on Windows it is the global Python without dependencies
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
    """Our own failure with a safe text (no field, out of time): it may be printed."""


class Budget:
    """Time limit of the run: check() before each request; time is up -> Reported(NO_TIME)."""

    def __init__(self, seconds: float):
        self.end = time.monotonic() + seconds

    def check(self) -> None:
        if time.monotonic() >= self.end:
            raise Reported(NO_TIME)

    def timeout(self, cap: float) -> float:
        """Timeout of a request: no more than cap and the budget left, but at least a second."""
        return min(cap, max(1.0, self.end - time.monotonic()))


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


def error_text(problem, secret: str) -> str:
    """Text for errors and stderr: a string or Reported as is, any other exception through scrub_error.
    The token itself is removed here too (redact)."""
    if isinstance(problem, str):
        text = problem
    elif isinstance(problem, Reported):
        text = str(problem)
    else:
        text = scrub_error(problem)
    return redact(text, secret)


def _int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _missing(names: list[str], one: str, many: str) -> str:
    """"missing field x" / "missing fields: x, y": the text of an errors entry."""
    return f"missing {one} {names[0]}" if len(names) == 1 else f"missing {many}: {', '.join(names)}"


def chunks(since: date, until: date, max_days: int = MAX_CHUNK_DAYS) -> list[tuple[int, int]]:
    """[since, until) in pieces of UNIX seconds (bounds at UTC midnight), each ≤ max_days days."""
    def ts(day: date) -> int:
        return int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp())

    start, end, step = ts(since), ts(until), max_days * 86400
    return [(a, min(a + step, end)) for a in range(start, end, step)]


def reach_windows(now: datetime, days: int) -> list[tuple[int, int]]:
    """Daily reach windows: days UTC days up to today inclusive, in chunks pieces;
    the last one ends at now, not in the future."""
    until = now.astimezone(timezone.utc).date() + timedelta(days=1)
    stop = int(now.timestamp())
    return [(a, min(b, stop)) for a, b in chunks(until - timedelta(days=days), until)]


def _span(now: datetime, days: int) -> dict:
    """since/until of a window of days days ending at now (UNIX seconds)."""
    until = int(now.timestamp())
    return {"since": until - days * 86400, "until": until}


def window_spans(now: datetime, days: int, max_days: int = MAX_CHUNK_DAYS) -> list[dict]:
    """The window _span(now, days) in pieces of ≤ max_days days, newest first, back to back:
    since of a newer piece is until of the next one. A window of up to max_days is one piece.
    The docs do not say how Meta rounds since/until to its days (only "inclusive"): the sum of
    pieces can be checked against the Instagram app's figure only on a live account."""
    whole = _span(now, days)
    step = max_days * 86400
    return [{"since": max(whole["since"], end - step), "until": end}
            for end in range(whole["until"], whole["since"], -step)]


def _rows(payload) -> list[dict]:
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise Reported("missing field data")
    return [row for row in rows if isinstance(row, dict)]


def _metric_value(row: dict):
    """The metric's number: values[0].value (period=lifetime|day) or total_value.value."""
    values, total = row.get("values"), row.get("total_value")
    if isinstance(values, list) and values and isinstance(values[0], dict):
        return _int(values[0].get("value"))
    return _int(total.get("value")) if isinstance(total, dict) else None


def parse_metrics(payload, names: tuple[str, ...]) -> tuple[dict, list[str]]:
    """insights response -> ({metric: number|None}, [metrics without a number]); none at all -> Reported."""
    by_name = {row.get("name"): row for row in _rows(payload)}
    values = {name: _metric_value(by_name[name]) if name in by_name else None for name in names}
    missing = [name for name, value in values.items() if value is None]
    if len(missing) == len(names):
        raise Reported(_missing(missing, "metric", "metrics"))
    return values, missing


def meta_day(end_time: str, tz: timezone) -> str:
    """Local date of a Meta daily value, YYYY-MM-DD.

    The value covers the Pacific day that ended at end_time (07:00 UTC in summer, 08:00 in winter);
    its date is the UTC date of end_time − 12 h. The key is the local date holding most of that day:
    with a tz offset from NEXT_DAY_FROM hours, the date after the Pacific one; further west, the same.
    The threshold does not depend on PT summer time, so two days never get one date and no date is
    lost. end_time without an offset is UTC. Unparsable -> ValueError, TypeError or
    OverflowError."""
    end = datetime.fromisoformat(end_time)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    day = (end.astimezone(timezone.utc) - timedelta(hours=12)).date()
    if tz.utcoffset(None) >= timedelta(hours=NEXT_DAY_FROM):
        day += timedelta(days=1)
    return day.isoformat()


def parse_reach(payload, tz: timezone = timezone.utc) -> dict[str, int]:
    """insights reach period=day -> {local date (meta_day in zone tz): reach}.

    The same convention as Threads. Meta days are Pacific and match local days in no zone: a point's
    value is the reach of the Pacific day that ended at end_time, and its key is the local date
    holding most of that day. A point without a number or with an unparsable end_time is skipped.
    """
    reach = next((row for row in _rows(payload) if row.get("name") == "reach"), None)
    if reach is None:
        raise Reported("missing metric reach")
    daily = {}
    for point in reach.get("values") or []:
        value = _int(point.get("value")) if isinstance(point, dict) else None
        if value is None:
            continue
        try:
            day = meta_day(point.get("end_time"), tz)
        except (TypeError, ValueError, OverflowError):
            continue
        daily[day] = value
    return daily


def parse_follows(payload) -> tuple[dict, list[str]]:
    """follows_and_unfollows with breakdown follow_type -> ({"follows", "unfollows"}, [types without a number]).

    FOLLOWER: followed, NON_FOLLOWER: unfollowed; neither -> Reported.
    """
    row = next((row for row in _rows(payload) if row.get("name") == "follows_and_unfollows"), None)
    if row is None:
        raise Reported("missing metric follows_and_unfollows")
    total = row.get("total_value")
    breakdowns = total.get("breakdowns") if isinstance(total, dict) else None
    if not isinstance(breakdowns, list) or not breakdowns or not isinstance(breakdowns[0], dict):
        raise Reported("missing follow_type breakdown")
    counts = dict.fromkeys(FOLLOW_TYPES.values())
    for result in breakdowns[0].get("results") or []:
        dims = result.get("dimension_values") if isinstance(result, dict) else None
        key = FOLLOW_TYPES.get(dims[0]) if isinstance(dims, list) and dims else None
        if key:
            counts[key] = _int(result.get("value"))
    missing = [kind for kind, key in FOLLOW_TYPES.items() if counts[key] is None]
    if len(missing) == len(FOLLOW_TYPES):
        raise Reported(f"missing {', '.join(missing)} in the follow_type breakdown")
    return counts, missing


def media_row(item: dict) -> dict:
    """A post -> only the contract fields (nothing else from the response reaches the snapshot), caption ≤ 80."""
    caption = item.get("caption")
    return {"id": item.get("id"), "timestamp": item.get("timestamp"),
            "media_product_type": item.get("media_product_type"),
            "like_count": _int(item.get("like_count")), "comments_count": _int(item.get("comments_count")),
            "caption": (caption.strip() if isinstance(caption, str) else "")[:CAPTION_MAX],
            "permalink": item.get("permalink")}


def unix_iso(value: int) -> str | None:
    """debug_token unix seconds -> ISO UTC; Meta's 0 means "never" -> None."""
    return None if value == 0 else datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds")


def parse_token(payload) -> tuple[dict, list[str]]:
    """debug_token -> ({data_access_expires_at, expires_at: ISO|None}, [fields without a number])."""
    info = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(info, dict):
        raise Reported("missing field data")
    raw = {key: _int(info.get(key)) for key in TOKEN_FIELDS}
    missing = [key for key, value in raw.items() if value is None]
    if len(missing) == len(TOKEN_FIELDS):
        raise Reported(_missing(missing, "field", "fields"))
    return {key: None if value is None else unix_iso(value) for key, value in raw.items()}, missing


def _username(value) -> str | None:
    """Account name from the response: a non-empty string without "@" and surrounding spaces; else None."""
    name = value.strip().lstrip("@") if isinstance(value, str) else ""
    return name or None


def collect_profile(get, ig: str) -> tuple[dict, dict]:
    """Snapshot instagram: followers, number of posts and the account name (the card's handle).
    Without both numbers the snapshot is useless -> Reported; only the name missing -> an errors entry."""
    payload = get(ig, {"fields": ",".join(("username",) + PROFILE_FIELDS)})
    data = {"followers": _int(payload.get("followers_count")), "media_count": _int(payload.get("media_count")),
            "username": _username(payload.get("username"))}
    missing = [field for field, value in zip(PROFILE_FIELDS, (data["followers"], data["media_count"]))
               if value is None]
    if len(missing) == len(PROFILE_FIELDS):
        raise Reported(_missing(missing, "field", "fields"))
    if data["username"] is None:
        missing.append("username")
    return data, ({"profile": _missing(missing, "field", "fields")} if missing else {})


def collect_daily(get, ig: str, token: str, days: int, now: datetime,
                  tz: timezone = timezone.utc) -> tuple[dict, dict]:
    """instagram-daily parts and errors (texts already scrubbed). get(path, params) adds the header,
    timeout and budget. A part returns (value, problem|None): a problem with a value is a partial failure.
    tz is the zone of the local day: it dates the daily reach."""
    data = {"reach_daily": None, "totals": {str(d): None for d in WINDOWS}, "follows": None,
            "media": None, "latest_insights": None, "stories": None, "token": None}
    errors: dict[str, str] = {}

    def attempt(part: str, fn, *args):
        try:
            value, problem = fn(*args)
        except Exception as e:
            value, problem = None, e
        if problem is not None:
            errors[part] = error_text(problem, token)
        return value

    def insights(path: str, params: dict) -> dict:
        return get(f"{path}/insights", params)

    def stories():
        out, problem = [], None
        for row in _rows(get(f"{ig}/stories", {"fields": "id,timestamp"})):
            story = {"id": row.get("id"), "timestamp": row.get("timestamp"), "reach": None}
            try:
                story["reach"] = parse_metrics(insights(story["id"], {"metric": "reach"}), ("reach",))[0]["reach"]
            except Exception as e:      # one story's reach (Meta may say "not enough viewers") must not cost the list
                problem = e
            out.append(story)
        return out, problem

    def token_part():
        info, missing = parse_token(get("debug_token", {"input_token": token}))   # token in params only here
        return info, (_missing(missing, "field", "fields") if missing else None)

    def total_value(names: tuple[str, ...], span: dict) -> tuple[dict, list[str]]:
        return parse_metrics(insights(ig, {"metric": ",".join(names), "period": "day",
                                           "metric_type": "total_value", **span}), names)

    def totals(window_days: int):
        spans = window_spans(now, window_days)
        if len(spans) == 1:
            values, missing = total_value(TOTAL_VALUE, spans[0])
            return values, (_missing(missing, "metric", "metrics") if missing else None)
        # A window longer than Meta's limit: a sum of pieces, event counters only (SUMMABLE). A failed piece
        # drops the whole window: an incomplete sum would look real, and there is nothing to fill it with.
        sums = dict.fromkeys(SUMMABLE, 0)
        for span in spans:
            values, _ = total_value(SUMMABLE, span)
            sums = {name: None if total is None or values[name] is None else total + values[name]
                    for name, total in sums.items()}
        missing = [name for name, value in sums.items() if value is None]
        if len(missing) == len(SUMMABLE):
            raise Reported(_missing(missing, "metric", "metrics"))
        return sums, (_missing(missing, "metric", "metrics") if missing else None)

    def follows():
        counts, missing = parse_follows(insights(ig, {"metric": "follows_and_unfollows", "period": "day",
                                                      "metric_type": "total_value", "breakdown": "follow_type",
                                                      **_span(now, FOLLOWS_DAYS)}))
        return counts, (f"missing {', '.join(missing)} in the follow_type breakdown" if missing else None)

    def media():
        items, after = [], None
        for _ in range(MEDIA_PAGES):
            params = {"fields": MEDIA_FIELDS, "limit": MEDIA_LIMIT - len(items)}
            if after:
                params["after"] = after
            try:
                payload = get(f"{ig}/media", params)
                rows = _rows(payload)
            except Exception as e:
                if not items:
                    raise
                return items, e             # the first pages are here: return them
            items += [media_row(row) for row in rows]
            paging = payload.get("paging") or {}
            after = (paging.get("cursors") or {}).get("after")
            if len(items) >= MEDIA_LIMIT or not after or not paging.get("next"):
                break
        return items[:MEDIA_LIMIT], None

    def latest_insights(items):
        if items is None:
            raise Reported("missing media")
        if not items:
            return None, None
        first = items[0]
        names = REELS_METRICS if first.get("media_product_type") == "REELS" else POST_METRICS
        values, missing = parse_metrics(insights(first["id"], {"metric": ",".join(names)}), names)
        return {"id": first["id"], **values}, (_missing(missing, "metric", "metrics") if missing else None)

    def reach_daily():
        merged, problem = {}, None
        for since, until in reach_windows(now, days):
            try:
                merged.update(parse_reach(insights(ig, {"metric": "reach", "period": "day",
                                                        "since": since, "until": until}), tz))
            except Exception as e:          # a failed piece does not wipe out its neighbours
                problem = e
        return (None if problem is not None and not merged else merged), problem

    data["stories"] = attempt("stories", stories)
    data["token"] = attempt("token", token_part)
    for window_days in WINDOWS:
        data["totals"][str(window_days)] = attempt(f"totals.{window_days}", totals, window_days)
    data["follows"] = attempt("follows", follows)
    data["media"] = attempt("media", media)
    data["latest_insights"] = attempt("latest_insights", latest_insights, data["media"])
    data["reach_daily"] = attempt("reach_daily", reach_daily)
    return data, errors


def _nothing(data: dict) -> bool:
    """daily collected no part at all: everything is None, every window of totals too."""
    parts = [value for key, value in data.items() if key != "totals"] + list(data["totals"].values())
    return all(value is None for value in parts)


def _days(text: str) -> int:
    if not text.isdecimal() or int(text) <= 0:
        raise argparse.ArgumentTypeError("expected a whole number of days above zero")
    return int(text)


def _offset(text: str) -> float:
    try:
        hours = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("expected hours from UTC, e.g. 3 or -5.5") from None
    if not math.isfinite(hours) or not -12 <= hours <= 14:
        raise argparse.ArgumentTypeError("the offset is out of range -12..14")
    return hours


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Command line arguments; bad ones -> SystemExit(2) and the usage hint on stderr."""
    p = argparse.ArgumentParser(prog="instagram.py",
                                description="Instagram snapshot: profile, followers; daily, reach, posts, stories.")
    p.add_argument("mode", choices=MODES, help="profile once an hour, daily once a day")
    p.add_argument("--creds", required=True, metavar="PATH",
                   help='JSON key file: {"access_token": …, "ig_user_id": …}')
    p.add_argument("--backfill-days", type=_days, metavar="N",
                   help=f"daily only: daily reach for N days (default {DEFAULT_BACKFILL}; "
                        "Meta keeps account metrics for up to 90 days)")
    p.add_argument("--utc-offset", type=_offset, default=0.0, metavar="HOURS",
                   help="local day: offset from UTC that dates the daily reach (default 0)")
    args = p.parse_args(argv)
    if args.mode == "profile" and args.backfill_days is not None:
        p.error("--backfill-days works only in daily mode")
    if args.backfill_days is None:
        args.backfill_days = DEFAULT_BACKFILL
    return args


def read_creds(path: str) -> tuple[str, str]:
    """(access_token, ig_user_id) from the key file. Anything wrong -> Reported: the text has field
    names and the error type, never the values: they must not be printed. The file is read as bytes:
    json itself recognizes UTF-8 with and without BOM, UTF-16 and UTF-32, as Notepad and PowerShell 5.1 write."""
    try:
        with open(path, "rb") as fh:
            creds = json.load(fh)
    except Exception as e:   # only the type: the exception text could quote the file's content
        raise Reported(f"cannot be read ({type(e).__name__})") from None
    if not isinstance(creds, dict):
        raise Reported("expected a JSON object with fields " + ", ".join(CREDS_FIELDS))
    token, ig = creds.get("access_token"), creds.get("ig_user_id")
    token = token.strip() if isinstance(token, str) else ""
    ig = "" if isinstance(ig, bool) or not isinstance(ig, (str, int)) else str(ig).strip()
    missing = [name for name, value in zip(CREDS_FIELDS, (token, ig)) if not value]
    if missing:
        raise Reported(_missing(missing, "field", "fields"))
    if not ig.isdecimal():   # a common mistake is the account name instead of the id; the id also goes into the path
        raise Reported("ig_user_id must be the numeric account id in the Graph API, not a username")
    return token, ig


def _utf8_output() -> None:
    """Captions with emoji in redirected Windows output: without this cp1252 breaks print."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    _utf8_output()
    try:
        args = parse_args(argv)
    except SystemExit as e:        # argparse has printed usage; --help -> 0
        return e.code if isinstance(e.code, int) else 2
    try:
        import requests   # here, not at the top: tests load the module without network and without requests
    except ImportError:
        print(NO_REQUESTS, file=sys.stderr)
        return 1
    try:
        token, ig = read_creds(args.creds)
    except Reported as e:   # only the file name: the full path would show the OS user name on the page
        print(f"key file {os.path.basename(args.creds) or 'creds'}: {e}", file=sys.stderr)
        return 1
    headers = {"Authorization": f"Bearer {token}"}
    budget = Budget(BUDGET)

    def get(path: str, params: dict) -> dict:
        budget.check()
        resp = requests.get(f"{BASE}/{path}", headers=headers, params=params, timeout=budget.timeout(TIMEOUT))
        resp.raise_for_status()
        return resp.json()

    if args.mode == "profile":
        try:
            data, errors = collect_profile(get, ig)
        except Exception as e:
            print(f"profile: {error_text(e, token)}", file=sys.stderr)
            return 1
        emit("instagram", data, errors)
        return 0
    tz = timezone(timedelta(hours=args.utc_offset))
    data, errors = collect_daily(get, ig, token, args.backfill_days, datetime.now(timezone.utc), tz)
    if _nothing(data):
        print("; ".join(f"{part}: {text}" for part, text in errors.items()), file=sys.stderr)
        return 1
    emit("instagram-daily", data, errors)
    return 0


if __name__ == "__main__":
    sys.exit(main())
