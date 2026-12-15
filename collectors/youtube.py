"""YouTube collector: your channel through the YouTube Data API v3 and the YouTube Analytics API.

    python collectors/youtube.py --creds secrets/youtube.json

The key file (written by scripts/youtube_login.py): JSON with non-empty strings refresh_token,
client_id, client_secret and token_uri; extra fields do no harm. A missing field -> exit 1, stderr
names only the field. The access token is obtained in memory: POST token_uri with
grant_type=refresh_token (secrets in the form body, not in the URL). The collector never rewrites the
key file: the fresh token lives only in this process. A refresh failure -> exit 1:
"token: refresh HTTP <code>: <short error>", only a code like invalid_grant, without
error_description or the body. After that the access token goes only in the `Authorization: Bearer`
header. Requests only read: the youtube.readonly and yt-analytics.readonly scopes are enough.

Snapshot parts (each has its own try: a failure -> errors[part], the rest is still returned):
    channel    channels?part=snippet,statistics,contentDetails&mine=true -> title, custom_url
               (the channel handle like @name; a channel without a handle has None, not an error),
               subscribers, views_total
    videos     the uploads playlist: playlistItems (the last 50; if all are younger than VIDEOS_DAYS,
               paging goes on, up to UPLOAD_PAGES pages, see upload_ids) + videos?part=snippet,statistics,status
               in batches of 50 -> public only: [{id, published_at (ISO as the API gives it), title (≤ 80),
               views}], without status, descriptions and tags. Under the owner's OAuth the playlist also
               returns private (scheduled ones included) and unlisted videos: they are not published
    analytics  youtubeAnalytics v2 reports, dimensions=day, ANALYTICS_DAYS days up to today (UTC) ->
               daily, data_from (the first requested day) and data_through (the last day with data:
               Analytics lags 2–3 days). The block needs data_from to tell "the day is not in the
               report: Analytics has no data for it" from "the day was not requested": a sum over the
               latter would be a figure for a shorter period under the label of a longer window
A response without the expected field is an errors entry too, not a silent None. Exit 1: no creds,
refresh failed or no part was collected; exit 2: bad arguments.

Report depth: the longest page window (WINDOWS) and the same previous window for "vs previous
90 days", 2 × 90 days up to data_through, plus LAG_DAYS for the Analytics lag: 186 days.
If Analytics lags more than LAG_DAYS, the 90-day sum stays, and the block shows "—" with a note
for "vs previous 90 days": the report does not cover the previous window, it is not partly counted.
The reports.query docs do not limit the range (startDate and endDate are YYYY-MM-DD dates,
maxResults is optional), give no row limit for a channel's daily report (only top-N reports have
one), and the response has no next page token: the report comes in one response, a row per day.
So there is still one request, and neither the time budget nor the quota depends on the depth.
Snapshot size: ≈ 70–80 bytes per report day, 12–15 KB per snapshot at 186 days; data/youtube.jsonl
grows by 4.5–5.5 MB a year (one snapshot a day); plus video rows, up to ≈ 10 KB per uploads page.

Timing: all requests share a budget of 120 s from the start; a request timeout is 20 s, but no more
than what is left of the budget. A scalar requests timeout applies to connect and read separately,
so a hung request runs up to ≈ 2 × 20 s: 120 + 40 fits into the job timeout (socialdash/jobs.py),
and the runner's margin covers interpreter start-up. Budget spent -> errors[part] =
"out of time (budget 120 s)", the snapshot is still printed. Order: from point values
(subscribers, current video views) to the Analytics history, which the next run will fetch.

Error texts go through scrub_error, and then secrets are removed from them by their start:
scrub_error cuts the text at 200 characters, so the whole secret may no longer be in the line.
"""
import argparse
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone

DATA_API = "https://www.googleapis.com/youtube/v3"
ANALYTICS = "https://youtubeanalytics.googleapis.com/v2/reports"
TIMEOUT = 20                    # seconds for connect and again for read, no more than the budget left
BUDGET = 120                    # seconds for all requests; + 2 × TIMEOUT ≤ the youtube job timeout
NO_TIME = f"out of time (budget {BUDGET} s)"
REQUIRED = ("refresh_token", "client_id", "client_secret", "token_uri")
OAUTH_ERROR = re.compile(r"[a-z_]{1,40}")    # OAuth error code (RFC 6749): invalid_grant, invalid_client…
# The environment's Python from the repository root, for hints: macOS and Linux often have no bare
# python, and on Windows it is the global Python without dependencies
VENV_PYTHON = r".venv\Scripts\python.exe" if os.name == "nt" else ".venv/bin/python"
RELOGIN = f"the token was revoked or has expired — sign in again: {VENV_PYTHON} scripts/youtube_login.py --client …"
NO_REQUESTS = ("requests is not installed: run Python from .venv; to install it there: "
               f"{VENV_PYTHON} -m pip install -r requirements.txt")
# Uploads per page: the same quota unit as 10, and private uploads do not hide
# public videos; videos?id= takes up to 50 ids per request.
VIDEOS_MAX = 50
TITLE_MAX = 80
CHANNEL_TITLE_MAX = 100         # a YouTube channel title is at most 100 characters
# Page windows in days, the same as socialdash.blocks.WINDOWS (a test compares them): the collector is
# a self-contained file and does not import the package.
WINDOWS = ("7", "30", "90")
LAG_DAYS = 6                    # margin for the Analytics lag: usually 2–3 days, sometimes more
# the longest window and the same previous window before it, up to data_through, plus the lag
ANALYTICS_DAYS = 2 * max(int(w) for w in WINDOWS) + LAG_DAYS
# Uploads are paged by VIDEOS_MAX until a video older than VIDEOS_DAYS: the posting activity chart
# covers 13 weeks, its first week starts up to 90 days back, one more week is a margin.
VIDEOS_DAYS = max(int(w) for w in WINDOWS) + 7
# Over 200 uploads in VIDEOS_DAYS: the early weeks are incomplete (an errors entry); the snapshot is daily,
# and every page costs two more requests from the shared budget and ≈ 10 KB of video rows.
UPLOAD_PAGES = 4
ANALYTICS_METRICS = "views,estimatedMinutesWatched,subscribersGained,subscribersLost"
COLUMNS = {"views": "views", "estimatedMinutesWatched": "minutes",      # report column -> daily key
           "subscribersGained": "gained", "subscribersLost": "lost"}
VIDEO_FIELDS = (("publishedAt", "published_at"), ("title", "title"), ("viewCount", "views"))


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
    """Our own failure with a safe text (no field, out of time, refresh code): it may be printed."""


class Budget:
    """Time limit of the run: check() before each request; time is up -> Reported(NO_TIME)."""

    def __init__(self, seconds: float):
        self.end = time.monotonic() + seconds

    def check(self) -> None:
        if time.monotonic() >= self.end:
            raise Reported(NO_TIME)

    def timeout(self, cap: float) -> float:
        """Timeout of a request: no more than cap and the budget left, but at least a second.

        requests reads a scalar as separate connect and read timeouts, so a request started in the
        last second of the budget may run ≈ 2 × cap: the margin up to the job timeout allows for it."""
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


def error_text(problem, secrets: list[str]) -> str:
    """Text for errors and stderr: a string or Reported as is, any other exception through scrub_error.
    Secrets (refresh_token, client_secret, the access token) are removed here too (redact)."""
    text = str(problem) if isinstance(problem, (str, Reported)) else scrub_error(problem)
    for secret in secrets:
        text = redact(text, secret)
    return text


def _missing(names: list[str], one: str, many: str) -> str:
    """"missing field x" / "missing fields: x, y": the text of an errors entry."""
    return f"missing {one} {names[0]}" if len(names) == 1 else f"missing {many}: {', '.join(names)}"


def _count(value) -> int | None:
    """A Data API counter -> int: the API gives it as a string ("24"); not a number -> None."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return int(value)
    return None


def _number(value) -> int | float | None:
    """An Analytics report cell: a number as is; bool, string, null -> None."""
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _text(value, limit: int) -> str | None:
    """A non-empty string without surrounding spaces, at most limit long; else None."""
    if not isinstance(value, str):
        return None
    return value.strip()[:limit] or None


def _is_day(value) -> bool:
    try:
        return isinstance(value, str) and len(value) == 10 and bool(date.fromisoformat(value))
    except ValueError:
        return False


def _moment(value) -> datetime | None:
    """A Data API timestamp ("2026-10-17T09:00:00Z") -> aware datetime; unparsable -> None."""
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def _items(payload) -> list[dict]:
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise Reported("missing field items")
    return [item for item in items if isinstance(item, dict)]


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def load_creds(path: str) -> dict:
    """Key file -> dict with non-empty REQUIRED strings. Otherwise Reported: the exception type or
    the field names, neither values nor the exception text (it could quote a key). The file is read as
    bytes: json itself recognizes UTF-8 with and without BOM, UTF-16 and UTF-32, as Notepad and
    PowerShell 5.1 write them."""
    try:
        with open(path, "rb") as fh:
            creds = json.load(fh)
    except FileNotFoundError:
        raise Reported("FileNotFoundError — scripts/youtube_login.py creates this file") from None
    except Exception as e:
        raise Reported(type(e).__name__) from None
    if not isinstance(creds, dict):
        raise Reported("not a JSON object")
    missing = [field for field in REQUIRED if not isinstance(creds.get(field), str) or not creds[field]]
    if missing:
        raise Reported(_missing(missing, "field", "fields"))
    return creds


def _oauth_error(resp) -> str:
    """The short `error` code from the token endpoint response (invalid_grant…); not a code -> empty.
    error_description and the body itself are never taken."""
    try:
        code = resp.json().get("error")
    except Exception:
        return ""
    return code if isinstance(code, str) and OAUTH_ERROR.fullmatch(code) else ""


def refresh(post, creds: dict) -> str:
    """Access token from refresh_token, in memory only: the key file is left alone."""
    resp = post(creds["token_uri"], {"grant_type": "refresh_token", "refresh_token": creds["refresh_token"],
                                     "client_id": creds["client_id"], "client_secret": creds["client_secret"]})
    if resp.status_code != 200:
        code = _oauth_error(resp)
        hint = f" ({RELOGIN})" if code == "invalid_grant" else ""
        raise Reported(f"refresh HTTP {resp.status_code}: {code}".rstrip(": ") + hint)
    try:
        payload = resp.json()
    except Exception:
        payload = None
    token = payload.get("access_token") if isinstance(payload, dict) else None
    if not isinstance(token, str) or not token:
        raise Reported("missing field access_token")
    return token


def parse_channel(payload) -> tuple[dict, str | None, list[str]]:
    """channels mine=true -> ({title, custom_url, subscribers, views_total}, uploads playlist id | None,
    [missing fields]). customUrl is not among missing fields: a channel may have no handle."""
    items = _items(payload)
    if not items:
        raise Reported("the account has no channel")
    snippet, stats = _dict(items[0].get("snippet")), _dict(items[0].get("statistics"))
    details = _dict(items[0].get("contentDetails"))
    values = {"title": _text(snippet.get("title"), CHANNEL_TITLE_MAX),
              "custom_url": _text(snippet.get("customUrl"), CHANNEL_TITLE_MAX),
              "subscribers": _count(stats.get("subscriberCount")), "views_total": _count(stats.get("viewCount"))}
    missing = [name for name, key in (("title", "title"), ("subscriberCount", "subscribers"),
                                      ("viewCount", "views_total"))
               if values[key] is None]
    uploads = _dict(details.get("relatedPlaylists")).get("uploads")
    return values, (uploads if isinstance(uploads, str) and uploads else None), missing


def playlist_page(payload) -> tuple[list[tuple[str, datetime | None]], str | None]:
    """A playlistItems page -> ([(video id, videoPublishedAt | None)] in playlist order (uploads:
    newest first), nextPageToken | None). No date or unparsable -> None: it only decides whether to
    page further, and the snapshot gets publishedAt from videos."""
    rows = []
    for item in _items(payload):
        details = _dict(item.get("contentDetails"))
        vid = details.get("videoId")
        if isinstance(vid, str) and vid:
            rows.append((vid, _moment(details.get("videoPublishedAt"))))
    token = payload.get("nextPageToken")
    return rows, (token if isinstance(token, str) and token else None)


def video_rows(ids: list[str], payload) -> tuple[list[dict], str | None]:
    """videos?part=snippet,statistics,status -> contract rows in ids order and a problem text | None.

    Published means status.privacyStatus == "public" only: under the owner's OAuth the uploads playlist
    also returns private (scheduled ones with publishAt are private too) and unlisted videos; they
    stay out of the snapshot. No privacyStatus -> the video is skipped, "videos without …: k".
    Only id, published_at, title (≤ 80) and views: status, description, tags and the rest stay out.
    A field without a value -> None and "missing field …"; a video absent from the response -> "… k of n".
    """
    by_id = {item.get("id"): item for item in _items(payload)}
    rows, missing, absent, unknown = [], set(), 0, 0
    for vid in ids:
        item = by_id.get(vid)
        if item is None:
            absent += 1
            continue
        privacy = _dict(item.get("status")).get("privacyStatus")
        if not isinstance(privacy, str) or not privacy:
            unknown += 1
            continue
        if privacy != "public":
            continue
        snippet, stats = _dict(item.get("snippet")), _dict(item.get("statistics"))
        published, title = snippet.get("publishedAt"), snippet.get("title")
        row = {"id": vid,
               "published_at": published if isinstance(published, str) and published else None,
               "title": title.strip()[:TITLE_MAX] if isinstance(title, str) else None,
               "views": _count(stats.get("viewCount"))}
        missing.update(name for name, key in VIDEO_FIELDS if row[key] is None)
        rows.append(row)
    problems = []
    if missing:
        problems.append(_missing([name for name, _ in VIDEO_FIELDS if name in missing], "field", "fields"))
    if absent:
        problems.append(f"videos missing from the response: {absent} of {len(ids)}")
    if unknown:
        problems.append(f"videos without status.privacyStatus: {unknown}")
    return rows, "; ".join(problems) or None


def parse_report(resp) -> tuple[dict, str | None]:
    """reports response (dimensions=day) -> ({day: {views, minutes, gained, lost}}, last day | None).

    A day is the channel's calendar date as Analytics gives it: the key as is.
    Analytics sends no rows when the period has no data -> ({}, None). A row with an unparsable day
    or shorter than the header is skipped; a cell that is not a number -> None. Columns are found by
    name. No columnHeaders or a requested column, or rows not a list -> Reported.
    """
    headers = resp.get("columnHeaders") if isinstance(resp, dict) else None
    if not isinstance(headers, list):
        raise Reported("missing field columnHeaders")
    names = [_dict(header).get("name") for header in headers]
    missing = [name for name in ("day", *COLUMNS) if name not in names]
    if missing:
        raise Reported(_missing(missing, "column", "columns"))
    rows = resp.get("rows", [])
    if not isinstance(rows, list):
        raise Reported("missing field rows")
    at = {name: names.index(name) for name in ("day", *COLUMNS)}
    daily = {}
    for row in rows:
        if not isinstance(row, list) or len(row) < len(names) or not _is_day(row[at["day"]]):
            continue
        daily[row[at["day"]]] = {key: _number(row[at[name]]) for name, key in COLUMNS.items()}
    return daily, (max(daily) if daily else None)


def upload_ids(get, uploads: str, since: datetime, secrets: list[str]) -> tuple[list[str], list[str]]:
    """Upload ids for videos and the problems (texts already scrubbed).

    The first page (the last VIDEOS_MAX uploads) is taken whole: from it the card knows the last
    video, even an old one. If it has no upload older than since, paging goes on, up to UPLOAD_PAGES
    pages, and those pages give only uploads not older than since: the 13-week posting activity
    chart must not lose its early weeks. A failure on the first page fails the part; later on,
    what was collected stays and the reason goes to the problems."""
    ids, problems, token = [], [], None
    for page in range(UPLOAD_PAGES):
        params = {"part": "contentDetails", "playlistId": uploads, "maxResults": VIDEOS_MAX}
        if token is not None:
            params["pageToken"] = token
        try:
            items, token = playlist_page(get(f"{DATA_API}/playlistItems", params))
        except Exception as e:
            if page == 0:
                raise
            problems.append(f"uploads after the first {len(ids)}: {error_text(e, secrets)}")
            break
        ids += [vid for vid, when in items if page == 0 or when is None or when >= since]
        dates = [when for _, when in items if when is not None]
        if token is None or (dates and min(dates) < since):
            break
    else:
        problems.append(f"over {UPLOAD_PAGES * VIDEOS_MAX} uploads in {VIDEOS_DAYS} days: "
                        "the early weeks of video posting activity are incomplete")
    return ids, problems


def collect(get, secrets: list[str], now: datetime) -> tuple[dict, dict]:
    """Snapshot parts and errors (texts already scrubbed). get(url, params) adds the header, timeout
    and budget. A part returns (value, problem|None): a problem with a value is a partial failure."""
    data = {"title": None, "custom_url": None, "subscribers": None, "views_total": None, "videos": None,
            "daily": {}, "data_from": None, "data_through": None}
    errors: dict[str, str] = {}

    def attempt(part: str, fn, *args):
        try:
            value, problem = fn(*args)
        except Exception as e:
            value, problem = None, e
        if problem is not None:
            errors[part] = error_text(problem, secrets)
        return value

    def channel():
        values, uploads, missing = parse_channel(get(f"{DATA_API}/channels",
                                                     {"part": "snippet,statistics,contentDetails",
                                                      "mine": "true"}))
        return (values, uploads), (_missing(missing, "field", "fields") if missing else None)

    def videos(uploads):
        if uploads is None:
            raise Reported("missing uploads playlist")
        ids, problems = upload_ids(get, uploads, now - timedelta(days=VIDEOS_DAYS), secrets)
        if not ids:
            return [], "; ".join(problems) or None
        items = []
        for start in range(0, len(ids), VIDEOS_MAX):            # videos?id= takes up to 50 ids per request
            try:
                items += _items(get(f"{DATA_API}/videos", {"part": "snippet,statistics,status",
                                                           "id": ",".join(ids[start:start + VIDEOS_MAX])}))
            except Exception as e:
                if start == 0:
                    raise
                # the first batches are here: video_rows counts the videos that did not arrive as missing
                problems.append(error_text(e, secrets))
                break
        rows, problem = video_rows(ids, {"items": items})
        return rows, "; ".join(([problem] if problem else []) + problems) or None

    def analytics():
        end = now.astimezone(timezone.utc).date()
        start = end - timedelta(days=ANALYTICS_DAYS - 1)
        daily, through = parse_report(get(ANALYTICS, {"ids": "channel==MINE", "startDate": start.isoformat(),
                                                      "endDate": end.isoformat(), "metrics": ANALYTICS_METRICS,
                                                      "dimensions": "day", "sort": "day"}))
        return (daily, start.isoformat(), through), None

    values, uploads = attempt("channel", channel) or ({}, None)
    for key in ("title", "custom_url", "subscribers", "views_total"):
        data[key] = values.get(key)
    data["videos"] = attempt("videos", videos, uploads)
    report = attempt("analytics", analytics)
    if report is not None:
        data["daily"], data["data_from"], data["data_through"] = report
    return data, errors


def _nothing(data: dict, errors: dict) -> bool:
    """No part was collected: the Data API gave nothing, Analytics failed. A channel title without numbers
    is no snapshot."""
    return "analytics" in errors and all(data[key] is None for key in ("subscribers", "views_total", "videos"))


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="youtube.py", description="Snapshot of your YouTube channel: one JSON line on stdout.")
    parser.add_argument("--creds", required=True, metavar="PATH",
                        help="JSON with refresh_token, client_id, client_secret, token_uri "
                             "(written by scripts/youtube_login.py)")
    return parser.parse_args(argv)


def _utf8_output() -> None:
    """Non-ASCII text (video titles) in redirected output: on Windows the console encoding breaks print
    without this when the collector is run by hand or from another program, not from the runner."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_output()
    try:
        args = parse_args(argv)
    except SystemExit as e:             # argparse: bad arguments -> 2 and usage on stderr, --help -> 0
        return e.code if isinstance(e.code, int) else 2
    try:
        import requests   # here, not at the top: tests load the module without network and without requests
    except ImportError:
        print(NO_REQUESTS, file=sys.stderr)
        return 1

    name = os.path.basename(args.creds) or "creds"     # the full path could show the user name
    try:
        creds = load_creds(args.creds)
    except Reported as e:
        print(f"{name}: {e}", file=sys.stderr)
        return 1
    secrets = [creds["refresh_token"], creds["client_secret"]]
    budget = Budget(BUDGET)

    def post(url: str, form: dict):
        budget.check()
        return requests.post(url, data=form, timeout=budget.timeout(TIMEOUT))

    try:
        token = refresh(post, creds)
    except Exception as e:
        print(f"token: {error_text(e, secrets)}", file=sys.stderr)
        return 1
    secrets.append(token)
    headers = {"Authorization": f"Bearer {token}"}

    def get(url: str, params: dict) -> dict:
        budget.check()
        resp = requests.get(url, headers=headers, params=params, timeout=budget.timeout(TIMEOUT))
        resp.raise_for_status()
        return resp.json()

    data, errors = collect(get, secrets, datetime.now(timezone.utc))
    if _nothing(data, errors):
        print("; ".join(f"{part}: {text}" for part, text in errors.items()), file=sys.stderr)
        return 1
    emit("youtube", data, errors)
    return 0


if __name__ == "__main__":
    sys.exit(main())
