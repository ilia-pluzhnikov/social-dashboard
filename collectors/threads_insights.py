"""Threads: followers, views by day, reactions and clicks over 7, 30 and 90 days: a dashboard collector.

    python collectors/threads_insights.py --creds secrets/threads.json [--utc-offset 3]

The `threads` job, once a day. The key file is JSON:

    {"access_token": "...", "user_id": "...", "obtained_at": 1790000000, "expires_in": 5184000}

obtained_at (epoch seconds or ISO) and expires_in (seconds) are optional: they give the token's expiry.
Without them the expiry is unknown, and the very first run renews the token.

Requests to the Threads API, in order:
- token renewal (GET /refresh_access_token) if fewer than REFRESH_BEFORE_DAYS days are left or the
  expiry is unknown. A long-lived token lives 60 days; a token older than a day can be renewed. The
  renewed token is written to the same key file atomically (tmp in the keys folder and os.replace,
  other fields kept), so the token never expires while the dashboard runs at least once in 60 days.
  A failed renewal -> errors["token"], the run goes on with the old token. A failed write (no right to
  write to the keys folder) -> errors["token"] too: this run uses the new token, and the snapshot
  carries the expiry of the token in the file, otherwise health would show the expiry of a token kept
  nowhere;
- GET /{user_id}/threads_insights?metric=followers_count without since/until: the API does not accept
  them for this metric, follower history is not returned retroactively and builds up only from
  snapshots. It goes first among the data requests: windows can be requested again, a missed follower
  count cannot;
- GET threads_insights with since/until for each window of WINDOW_DAYS (7, 30, 90 days up to now):
  sums of reactions and clicks over the window, and views by day;
- GET threads_insights?metric=views over HISTORY_DAYS days: views by day, since the change of the
  90-day window vs the previous 90 days needs 180 complete days. The series comes in pieces of at most
  MAX_SPAN_DAYS, end to end (history_spans);
- GET /me?fields=id,username: the account name for the card.

The Threads Insights API documentation names no upper limit for since..until, while Graph API Insights
has 90 days. So no request is longer than MAX_SPAN_DAYS: the 90-day window in one, the HISTORY_DAYS
series in pieces. The lower bound is EARLIEST_SINCE, 13 Apr 2024: the API rejects earlier timestamps.
Views by day in the snapshot are all days of all successful requests (windows and series pieces), each
day with the largest value received: so the series reaches today even if some answer is cut short.

Days of views. Meta's daily value covers the Pacific day that ended at end_time (07:00 UTC in summer,
08:00 in winter); the day key is the local date that holds most of that day (meta_day).

The token goes in the `Authorization: Bearer` header. Only renewal takes the token as a URL parameter,
so an error text is never taken from str(e) (it holds the URL), and the token is also scrubbed from
every error text by its start (redact). A failed part goes to
errors["token"|"followers"|"w7"|"w30"|"w90"|"views"|"username"], the rest is printed. A 200 answer
without followers_count or views is a failed part too, not a silent None. Exit 1 if no window, no
views series and no follower count arrived, or the key file could not be read; exit 2 for invalid
arguments. Error texts go to status.json and to the page, so they name the key file without folders:
the full path would show the OS user name.

Time limits: all requests share a budget of BUDGET seconds from the start; a request's timeout is
TIMEOUT, but no more than what is left of the budget. A scalar requests timeout applies to connect and
read separately, so a hung request runs up to ≈ 2 × TIMEOUT: BUDGET + 2 × TIMEOUT + 20 s for startup fit
into the timeout of the `threads` job (socialdash/jobs.py), after which the runner kills the collector
and the snapshot is lost entirely. The budget runs out -> errors[part] = NO_TIME, and the snapshot is
still printed.
"""
import argparse
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

API = "https://graph.threads.net/v1.0"
INSIGHTS_URL = API + "/{user_id}/threads_insights"
ME_URL = API + "/me"
REFRESH_URL = "https://graph.threads.net/refresh_access_token"   # no API version: so in the documentation
WINDOW_METRICS = "views,likes,replies,reposts,quotes,clicks"
FOLLOWERS_METRIC = "followers_count"   # without since/until: the API does not accept them for this metric
HISTORY_METRIC = "views"   # a separate request: only the views series by day, but over HISTORY_DAYS
TOTALS = ("likes", "replies", "reposts", "quotes", "clicks")
# page windows in days, a copy of socialdash.blocks.WINDOWS: the collector imports no package (a test compares)
WINDOW_DAYS = (7, 30, 90)
# views by day: the change of the 90-day window vs the previous 90 days needs 180 complete days up to
# yesterday; +2 covers the partial first day of the range and the shift of API days against local ones
HISTORY_DAYS = 2 * max(WINDOW_DAYS) + 2
EARLIEST_SINCE = 1712991600   # 13 Apr 2024: the API rejects since/until before this (documentation)
# since..until of one request: at most 90 days in Graph API Insights; Threads names no limit
MAX_SPAN_DAYS = 90
# UTC offset in hours from which most of a Pacific day falls on the next local date (meta_day):
# halfway between +4 (PT winter time) and +5 (summer time)
NEXT_DAY_FROM = 4.5
REFRESH_BEFORE_DAYS = 30   # renew when fewer days than this are left of the 60-day term
TIMEOUT = 20   # seconds for connect and separately for read, no more than the budget left
BUDGET = 60    # seconds for all requests; + 2 × TIMEOUT + 20 for startup ≤ the threads job timeout
NO_TIME = f"out of time (budget {BUDGET} s)"
NO_FOLLOWERS = "no followers_count in the response"
NO_VIEWS = "no views in the response"
NO_USERNAME = "no username in the response"
NO_TOKEN = "no access_token or expires_in in the response"
NOT_SAVED = "renewed token not saved to the key file (needs write access to the keys folder)"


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


def meta_day(end_time: str, tz: timezone) -> str:
    """The local date of a Meta daily value, YYYY-MM-DD.

    The value covers the Pacific day that ended at end_time (07:00 UTC in summer, 08:00 in winter); its
    date is the UTC date of end_time − 12 h. The key is the local date that holds most of that day: from
    a tz offset of NEXT_DAY_FROM hours, the date after the Pacific one; west of that, the same date.
    The threshold does not depend on PT summer time, so two days never get one date and no date is
    lost. end_time without an offset is UTC. Unparsable -> ValueError, TypeError or OverflowError."""
    end = datetime.fromisoformat(end_time)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    day = (end.astimezone(timezone.utc) - timedelta(hours=12)).date()
    if tz.utcoffset(None) >= timedelta(hours=NEXT_DAY_FROM):
        day += timedelta(days=1)
    return day.isoformat()


def parse_insights(resp_json: dict, tz: timezone = timezone.utc) -> dict:
    """threads_insights answer -> {likes, replies, reposts, quotes, clicks, followers, views_daily}.

    No metric -> None. clicks is the sum of link_total_values[].value. views_daily is {local date
    (meta_day in tz): views of the day}; these are views of all posts, although Meta says
    "profile" (socialdash/blocks/threads.py).
    """
    by_name = {m.get("name"): m for m in resp_json.get("data") or [] if isinstance(m, dict)}

    def total(name: str):
        return _int(((by_name.get(name) or {}).get("total_value") or {}).get("value"))

    links = (by_name.get("clicks") or {}).get("link_total_values")
    views_daily = {}
    for point in (by_name.get("views") or {}).get("values") or []:
        if not isinstance(point, dict):
            continue
        value, end = _int(point.get("value")), point.get("end_time")
        if value is None or not isinstance(end, str):
            continue
        try:
            day = meta_day(end, tz)
        except (ValueError, OverflowError):
            continue
        views_daily[day] = value
    return {
        "likes": total("likes"),
        "replies": total("replies"),
        "reposts": total("reposts"),
        "quotes": total("quotes"),
        "clicks": (sum(_int(link.get("value")) or 0 for link in links if isinstance(link, dict))
                   if isinstance(links, list) else None),
        "followers": total("followers_count"),
        "views_daily": views_daily,
    }


def parse_username(resp_json) -> str:
    """GET /me answer -> username without @; no field -> BadAnswer."""
    name = resp_json.get("username") if isinstance(resp_json, dict) else None
    if not isinstance(name, str) or not name.strip().lstrip("@"):
        raise BadAnswer(NO_USERNAME)
    return name.strip().lstrip("@")


def windows(now: datetime) -> dict[str, tuple[int, int]]:
    """{"w7": (since, until), "w30": …, "w90": …} in UNIX seconds; the windows end at now.

    A window's since is not clamped to EARLIEST_SINCE: a sum over a shortened range would pose as
    the window's sum. The API rejects such a window, and errors get its answer."""
    until = int(now.timestamp())
    return {f"w{days}": (until - days * 86400, until) for days in WINDOW_DAYS}


def history_range(now: datetime) -> tuple[int, int]:
    """(since, until) of the views series by day: HISTORY_DAYS days up to now, but not before
    EARLIEST_SINCE: the series is just shorter, and each of its days stays honest."""
    until = int(now.timestamp())
    return max(until - HISTORY_DAYS * 86400, EARLIEST_SINCE), until


def history_spans(now: datetime) -> list[tuple[int, int]]:
    """history_range in pieces of at most MAX_SPAN_DAYS days, newest to oldest, end to end:
    since of a newer piece is until of the next one."""
    since, until = history_range(now)
    step = MAX_SPAN_DAYS * 86400
    return [(max(since, end - step), end) for end in range(until, since, -step)]


def token_expiry(creds: dict) -> datetime | None:
    """obtained_at (epoch seconds or ISO) + expires_in (seconds) -> aware UTC; unparsable -> None.

    The obtained_at format is not enforced: the keys may have been written by hand or by another program.
    """
    obtained, expires_in = creds.get("obtained_at"), creds.get("expires_in")
    if isinstance(obtained, bool) or isinstance(expires_in, bool):
        return None
    try:
        if isinstance(obtained, (int, float)):
            start = datetime.fromtimestamp(obtained, timezone.utc)
        else:
            start = datetime.fromisoformat(obtained.strip().replace("Z", "+00:00"))
            if start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
        end = start + timedelta(seconds=float(expires_in))
    except (AttributeError, TypeError, ValueError, OverflowError, OSError):
        return None
    return end.astimezone(timezone.utc)


def token_expires_at(creds: dict) -> str | None:
    """Token expiry, ISO UTC, for the health row; no fields or unparsable -> None (the snapshot is fine)."""
    end = token_expiry(creds)
    return end.isoformat(timespec="seconds") if end else None


def needs_refresh(creds: dict, now: datetime) -> bool:
    """Renew: the expiry is unknown or fewer than REFRESH_BEFORE_DAYS days are left."""
    end = token_expiry(creds)
    return end is None or end - now < timedelta(days=REFRESH_BEFORE_DAYS)


def parse_refresh(resp_json) -> tuple[str, int]:
    """refresh_access_token answer -> (new token, seconds until it expires); no fields -> BadAnswer."""
    body = resp_json if isinstance(resp_json, dict) else {}
    token, expires_in = body.get("access_token"), _int(body.get("expires_in"))
    if not isinstance(token, str) or not token or expires_in is None or expires_in <= 0:
        raise BadAnswer(NO_TOKEN)
    return token, expires_in


def save_creds(path: str, creds: dict) -> None:
    """Writes the key file atomically: a tmp file in the same folder and os.replace. An interrupted write
    leaves no half-empty file, which would leave the next run without a token."""
    folder = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=f".{os.path.basename(path)}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(creds, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def renew_token(path: str, creds: dict, get, now: datetime) -> tuple[dict, dict, str | None]:
    """Token renewal before the requests. -> (creds for this run's requests, creds that are in the
    key file, error text or None).

    Too early (more than REFRESH_BEFORE_DAYS days left): creds as they are. Success: the new token,
    obtained_at = now (epoch seconds) and expires_in from the answer, the file rewritten, other fields
    kept. A failed request: the old creds and the error; the old token still works, the run uses it.
    A failed write: the run uses the new token while the file keeps the old one, so the snapshot's
    expiry comes from the old one; otherwise health would show "60 days" while the token in the file
    expires.
    """
    if not needs_refresh(creds, now):
        return creds, creds, None
    old = creds["access_token"]
    try:
        token, expires_in = parse_refresh(
            get(REFRESH_URL, {"grant_type": "th_refresh_token", "access_token": old}, None))
    except Exception as e:
        return creds, creds, error_text(e, old)
    fresh = {**creds, "access_token": token, "obtained_at": int(now.timestamp()), "expires_in": expires_in}
    try:
        save_creds(path, fresh)
    except OSError as e:   # token received but not saved: this run uses it, the next one renews again
        return fresh, creds, f"{NOT_SAVED}: {type(e).__name__}"
    return fresh, fresh, None


def _totals(window: dict | None) -> dict:
    return {key: (window or {}).get(key) for key in TOTALS}


def merge_days(into: dict, days: dict) -> dict:
    """Merges days into into: a day that came more than once keeps the largest value (a running day
    grows, and a day cut at the range edge is smaller than a whole one). Nothing is added up. -> into."""
    for day, value in days.items():
        into[day] = max(into.get(day, value), value)
    return into


def snapshot_data(parsed: dict, followers: int | None, creds: dict, username: str | None) -> dict:
    """Snapshot data from the successful requests parsed ({part: {"views_daily", …}}), the followers,
    the creds from the key file (they give the token expiry) and the name.

    A window is "w7", "w30", "w90": sums of reactions and clicks; a failed window is sums of None. Views
    by day are all days of all successful parts: the "views" series (HISTORY_DAYS days in pieces) and
    the 7, 30, 90 windows (merge_days). The series is not picked by name: a cut-short series answer does
    not cut off the windows' fresh days, and a failed series still leaves the windows' days. Days missing
    from every part the block shows as unknown."""
    views: dict = {}
    for name in ["views"] + [f"w{days}" for days in WINDOW_DAYS]:
        merge_days(views, (parsed.get(name) or {}).get("views_daily") or {})
    return {
        "followers": followers,
        **{f"w{days}": _totals(parsed.get(f"w{days}")) for days in WINDOW_DAYS},
        "views_daily": dict(sorted(views.items())),
        "token_expires_at": token_expires_at(creds),
        "username": username,
    }


def fetch_history(get, url: str, token: str, now: datetime, tz: timezone) -> tuple[dict, str | None]:
    """Views by day over HISTORY_DAYS days in history_spans pieces -> (days, error text or None).

    A failed piece does not wipe the others: the days of successful pieces are returned, the error is
    the first failure. Every piece answered but no day came: NO_VIEWS (a 200 without views is a failure,
    not an empty series)."""
    days: dict = {}
    problem = None
    for since, until in history_spans(now):
        try:
            answer = get(url, {"metric": HISTORY_METRIC, "since": since, "until": until}, token)
            merge_days(days, parse_insights(answer, tz)["views_daily"])
        except Exception as e:
            problem = problem or error_text(e, token)
    if problem is None and not days:
        problem = NO_VIEWS
    return days, problem


class BadCreds(Exception):
    """A key file without a needed field; text names the field, without values."""

    def __init__(self, text: str):
        super().__init__(text)
        self.text = text


def read_creds(path: str) -> dict:
    """Keys from the JSON file: access_token is a non-empty string, user_id a string or a number.
    The token loses spaces at the ends: pasted with a line break, it would break the header.
    The file is read as bytes: json itself recognizes UTF-8 with and without BOM, UTF-16 and UTF-32,
    which is what Notepad and PowerShell 5.1 write."""
    with open(path, "rb") as fh:
        creds = json.load(fh)
    if not isinstance(creds, dict):
        raise BadCreds("not a JSON object")
    if not isinstance(creds.get("access_token"), str) or not creds["access_token"].strip():
        raise BadCreds("no access_token")
    user_id = creds.get("user_id")
    if isinstance(user_id, bool) or not isinstance(user_id, (str, int)) or not str(user_id).strip():
        raise BadCreds("no user_id")
    return {**creds, "access_token": creds["access_token"].strip()}


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="threads_insights.py",
        description="Threads: followers, views by day, reactions and clicks over 7, 30 and 90 days.")
    parser.add_argument("--creds", required=True, metavar="PATH",
                        help="JSON key file: access_token, user_id (the renewed token is written back to it)")
    parser.add_argument("--utc-offset", type=float, default=0.0, metavar="HOURS",
                        help="local day: offset from UTC in hours, 0 by default")
    args = parser.parse_args(argv)
    if not -12 <= args.utc_offset <= 14:
        parser.error("--utc-offset: expected a number from -12 to 14")
    return args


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
        creds = read_creds(args.creds)
    except BadCreds as e:
        print(f"key file {name}: {e.text}", file=sys.stderr)
        return 1
    except Exception as e:   # only the type: a parse exception text may quote the content
        print(f"key file {name}: {type(e).__name__}", file=sys.stderr)
        return 1
    tz = timezone(timedelta(hours=args.utc_offset))
    now = datetime.now(timezone.utc)
    budget = Budget(BUDGET)

    def get(url: str, params: dict, token: str | None) -> dict:
        """GET with a budget check; token -> the Bearer header (renewal has the token in params)."""
        budget.check()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        resp = requests.get(url, headers=headers, params=params, timeout=budget.timeout(TIMEOUT))
        resp.raise_for_status()
        return resp.json()

    errors = {}
    creds, saved, token_error = renew_token(args.creds, creds, get, now)
    if token_error:
        errors["token"] = token_error
    token = creds["access_token"]
    url = INSIGHTS_URL.format(user_id=str(creds["user_id"]).strip())

    parsed, followers, username = {}, None, None
    try:
        followers = parse_insights(get(url, {"metric": FOLLOWERS_METRIC}, token), tz)["followers"]
        if followers is None:
            errors["followers"] = NO_FOLLOWERS
    except Exception as e:
        errors["followers"] = error_text(e, token)
    for part, (since, until) in windows(now).items():
        try:
            parsed[part] = parse_insights(get(url, {"metric": WINDOW_METRICS, "since": since, "until": until}, token), tz)
        except Exception as e:
            errors[part] = error_text(e, token)
    history, history_error = fetch_history(get, url, token, now, tz)
    if history:
        parsed["views"] = {"views_daily": history}
    if history_error:
        errors["views"] = history_error
    try:
        username = parse_username(get(ME_URL, {"fields": "id,username"}, token))
    except Exception as e:
        errors["username"] = error_text(e, token)
    if not parsed and "followers" in errors:
        print("; ".join(f"{part}: {error}" for part, error in errors.items()), file=sys.stderr)
        return 1
    emit("threads", snapshot_data(parsed, followers, saved, username), errors)
    return 0


if __name__ == "__main__":
    sys.exit(main())
