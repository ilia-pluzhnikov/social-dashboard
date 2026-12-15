"""Site collector: Google Analytics 4 (key ga4, plan site) — visitors, sources, pages, events.

    python collectors/ga4.py --creds PATH --property ID [--utc-offset HOURS] [--events name1,name2] [--days N]

--creds       Google service account JSON key (required)
--property    GA4 property number, the Property ID — digits only (required)
--utc-offset  local day: offset from UTC in hours, may be fractional; 0 by default
--events      comma-separated GA4 events to count separately; no flag — no events in the snapshot
--days        days of the daily series, 1..400, 95 by default; history — `python run.py one ga4 --days 400`

Read-only Data API v1beta (runReport, scope analytics.readonly). The only third-party library needed is
requests: the service account JWT is signed with the standard library (PEM -> DER -> RSAPrivateKey,
EMSA-PKCS1-v1_5 with SHA-256, pow), so neither google-auth nor cryptography has to be installed.

The key is the JSON that Google Cloud gives when a service account key is created (type = service_account).
It needs client_email, private_key (PEM PKCS#8 with RSA), private_key_id and token_uri; a missing field or a
key that does not parse -> exit 1, stderr gets only the field name. The access token lives only in memory: a
JWT RS256 (iss = client_email, scope analytics.readonly, aud = token_uri, exp = iat + 1 h) is exchanged for
the token by POST token_uri (assertion in the form body, not in the URL). The collector never writes the key
file. Refusal -> exit 1: "token: HTTP <code>: <OAuth code>" — only a code like invalid_grant, no
error_description, no body. After that the token goes only in the `Authorization: Bearer` header. The key,
the JWT and the token are never printed; error texts go through scrub_error and redact.

Dates are absolute: end is yesterday by the local day (--utc-offset). So on schedule the collector runs in
its own plan site around noon local time (schedule.site_at, 12:45 by default), not with the daily plan after
midnight: GA4 shows events with a delay of a few hours, daily processing takes about 12 h. Right after
midnight yesterday evening is not in the answer yet, and the cur windows would come out too low; the next
snapshot does not fix a window. Late GA4 corrections (up to 24–48 h) are fixed by gluing the daily of later
snapshots. The windows are the page's (SIZES), with previous windows of the same size: cur7 [end-6, end],
prev7 [end-13, end-7], cur30 [end-29, end], prev30 [end-59, end-30], cur90 [end-89, end], prev90 [end-179,
end-90]. The deepest is prev90, 180 days back. GA4 gives that: the property's data retention (2 or 14 months)
applies only to explorations and funnels, not to aggregated reports. Days before the tag was installed have
no rows, the window is zeros: for a property younger than 180 days the previous 90-day window is incomplete,
and the change vs it would be inflated (+200% for a four-month-old property). So the daily series is
requested deeper than it is kept, at least LOOKBACK days, and the earliest row of the answer goes into the
snapshot as first_day: the day GA4 has any data from. The block treats a previous window that starts before
first_day as incomplete and shows no change vs it; a window that itself starts before first_day shows "—",
and days of the series before first_day are gaps.

GA4 takes at most four dateRanges in one runReport (Data API v1beta, the DateRange description), so the six
windows go in two requests of RANGES_MAX: [cur7, prev7, cur30, prev30] and [cur90, prev90]; a cur/prev pair
is never split. The tops are one request per window: with several dateRanges, limit cuts combinations of
dimensions, not the rows of each window, and the 90-day top 10 would push out the 7-day top 10.

DEV_HOSTS are excluded by a hostName filter in every report: the GA4 tag also fires during local
development of the site, and those are not visitors. An exclusion rather than the site's exact host keeps
the traffic of the site's former addresses in the history.

Snapshot parts (each in its own try: a failure -> no key in data, errors[part] = a safe text):
    windows         no dimensions, six named dateRanges (two requests) -> windows: users (unique over the
                    window), new_users, sessions, engaged_sessions, page_views
    events_windows  eventCount by eventName from --events, the same windows (two requests) -> events in each window
    sources         sessionSource + sessionMedium, top 10 by sessions for cur of each window -> sources
    pages           pagePath (no query, ≤ 200 characters), top 10 by screenPageViews for cur of each window -> pages
    daily           by day over max(--days, LOOKBACK) days up to end -> daily, the last --days days
                    [end-days+1, end]; first_day — the day of the earliest row of the answer (no rows — null)
    events_daily    eventCount by day and eventName over --days days -> events in each day of daily
A part of several requests fails whole if any of them fails: windows without 90 or a top without one window
would look like a full snapshot, and the block would not take the previous snapshot (≤ 48 h) where the part
is whole. GA4 sends no rows where every metric is zero (and no rows at all if the period has no data): a
day or window without a row in a successful part is zeros. GA4 tells several dateRanges of one request apart
by the dateRange dimension (the range name): rows are matched by it, not by order. events_* are not
requested without their base part (windows, daily): there is nowhere to put them, errors = "no … part". No
events set — events_* are not requested at all (GA4 answers 400 to an empty inListFilter): windows and days
get events = {}, and that is not an error.
An answer without an expected column, with a non-integer value, with a row outside the requested days or
windows fails the part instead of a silent zero.

Timing: all requests (the token and 12 runReport: windows 2, window events 2, sources 3, pages 3, days 1,
day events 1) share a budget of 120 s from the start, a 20 s timeout per request, but no more than what is
left of the budget; 120 + 2 × 20 ≤ 180 s, the ga4 job limit in socialdash/jobs.py. Out of budget ->
errors[part] = "out of time (budget 120 s)", the snapshot is still printed. A once-a-day run does not touch
the property quotas (Data API, standard property: 200,000 tokens a day, 40,000 an hour, 14,000 an hour per
project): a request's cost grows with the date range, the number of rows and the property's traffic and is
known only afterwards, but even at a hundred tokens a request 12 requests are 1,200 of 200,000 a day. That
is why the windows are packed four ranges to a request rather than one request per window.

Exit 1 — no key or a broken key, token refused, no part collected; exit 2 — bad arguments (argparse prints
usage).
"""
import argparse
import base64
import hashlib
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone

# Daily series: the page's longest window (blocks.SPARK_DAYS = 90) and 5 spare days: the series is built up to
# the end of the snapshot with windows, which may be a day or two older than the latest one (block fallback ≤ 48 h).
DAYS = 95
DAYS_MAX = 400
EVENTS_MAX = 10                 # the "Site" section would not show more event tiles anyway
DEV_HOSTS = ("localhost", "127.0.0.1")       # local development of the site, not visitors
API = "https://analyticsdata.googleapis.com/v1beta"
SCOPE = "https://www.googleapis.com/auth/analytics.readonly"
GRANT = "urn:ietf:params:oauth:grant-type:jwt-bearer"
JWT_LIFETIME = 3600
TIMEOUT = 20                    # seconds for connect and separately for read, no more than the budget left
BUDGET = 120                    # seconds for all requests; + 2 × TIMEOUT ≤ the ga4 job limit (socialdash/jobs.py)
NO_TIME = f"out of time (budget {BUDGET} s)"
# The environment's Python from the repository root, for hints: macOS and Linux often have no bare python,
# and on Windows it is the global Python without the dependencies
VENV_PYTHON = r".venv\Scripts\python.exe" if os.name == "nt" else ".venv/bin/python"
NO_REQUESTS = ("requests is not installed: run Python from .venv; to install it there: "
               f"{VENV_PYTHON} -m pip install -r requirements.txt")
REQUIRED = ("client_email", "private_key", "private_key_id", "token_uri")
OAUTH_ERROR = re.compile(r"[a-z_]{1,40}")    # OAuth error code (RFC 6749): invalid_grant, invalid_client…
PROPERTY_RE = re.compile(r"[0-9]{1,20}")
OFFSET_RE = re.compile(r"[+-]?[0-9]{1,2}(?:\.[0-9]+)?")
EVENT_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,39}")    # GA4 event name: a letter, then letters, digits, _
TOP = 10
PATH_MAX = 200
NAME_MAX = 100                  # source and medium
ZONE_MAX = 64
METRICS = (("totalUsers", "users"), ("newUsers", "new_users"), ("sessions", "sessions"),
           ("engagedSessions", "engaged_sessions"), ("screenPageViews", "page_views"))
# The page windows, the same as socialdash.blocks.WINDOWS: the collector is self-contained and imports no package.
SIZES = ("7", "30", "90")
KINDS = ("cur", "prev")
# How deep days are requested for first_day: both longest windows (cur90 and prev90) and 30 spare days. Without
# the spare days an old but quiet site with no visits in the first days of prev90 would look like a property
# started mid-window; with them only a site with a whole month without a single visit before prev90 does.
LOOKBACK = 2 * int(SIZES[-1]) + 30
RANGES_MAX = 4                  # dateRanges in one runReport: GA4 takes no more (the DateRange description)
# Filter of every report: everything but the dev hosts (hostName "(not set)" and former site addresses stay).
SITE_FILTER = {"notExpression": {"filter": {"fieldName": "hostName", "inListFilter": {"values": list(DEV_HOSTS)}}}}
# The PEM header is built from pieces, not written as a string, so secret scanners do not take it for a key.
PEM_EDGE = "-" * 5
PKCS8_LABEL = "PRIVATE " + "KEY"
PKCS1_LABEL = "RSA " + PKCS8_LABEL
RSA_OID = bytes([0x2A, 0x86, 0x48, 0x86, 0xF7, 0x0D, 0x01, 0x01, 0x01])        # 1.2.840.113549.1.1.1
# SHA-256 DigestInfo before the hash itself (RFC 8017, 9.2, note 1)
SHA256_INFO = bytes([0x30, 0x31, 0x30, 0x0D, 0x06, 0x09, 0x60, 0x86, 0x48, 0x01, 0x65, 0x03, 0x04, 0x02, 0x01,
                     0x05, 0x00, 0x04, 0x20])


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
    """Our own failure with a safe text (missing field, out of time, OAuth code): it may be printed."""


class Budget:
    """The run's overall deadline: check() before each request, deadline passed -> Reported(NO_TIME)."""

    def __init__(self, seconds: float):
        self.end = time.monotonic() + seconds

    def check(self) -> None:
        if time.monotonic() >= self.end:
            raise Reported(NO_TIME)

    def timeout(self, cap: float) -> float:
        """Timeout of a request: no more than cap and what is left of the budget, but at least a second.

        requests takes a scalar as separate connect and read timeouts, so a request started in the last
        second of the budget may run ≈ 2 × cap: the margin up to the job limit allows for that."""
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
    """Text for errors and stderr: a string and Reported as they are, any other exception — scrub_error.
    Secrets (the key, the JWT, the access token) are removed from it too (redact)."""
    text = str(problem) if isinstance(problem, (str, Reported)) else scrub_error(problem)
    for secret in secrets:
        text = redact(text, secret)
    return text


def _missing(names: list[str], one: str, many: str) -> str:
    """"missing field x" / "missing fields: x, y": the text of an errors entry."""
    return f"missing {one} {names[0]}" if len(names) == 1 else f"missing {many}: {', '.join(names)}"


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _now() -> datetime:
    """Now in UTC; tests replace it."""
    return datetime.now(timezone.utc)


# --- key and JWT: standard library only ---

def _pem(pem: str) -> tuple[str, bytes]:
    """PEM -> (BEGIN/END label, DER). Not PEM -> ValueError."""
    lines = [line.strip() for line in pem.strip().splitlines() if line.strip()]
    begin = PEM_EDGE + "BEGIN "
    if len(lines) < 3 or not lines[0].startswith(begin) or not lines[0].endswith(PEM_EDGE):
        raise ValueError("PEM")
    label = lines[0][len(begin):-len(PEM_EDGE)]
    if lines[-1] != f"{PEM_EDGE}END {label}{PEM_EDGE}":
        raise ValueError("PEM")
    return label, base64.b64decode("".join(lines[1:-1]), validate=True)


def _tlv(buf: bytes, at: int) -> tuple[int, bytes, int]:
    """DER element at position at -> (tag, content, position after the element)."""
    if at + 2 > len(buf):
        raise ValueError("DER")
    tag, size, at = buf[at], buf[at + 1], at + 2
    if size & 0x80:
        count = size & 0x7F
        if not 1 <= count <= 4 or at + count > len(buf):
            raise ValueError("DER")
        size, at = int.from_bytes(buf[at:at + count], "big"), at + count
    if at + size > len(buf):
        raise ValueError("DER")
    return tag, buf[at:at + size], at + size


def _items(body: bytes) -> list[tuple[int, bytes]]:
    """SEQUENCE content -> [(tag, content)] of its elements."""
    items, at = [], 0
    while at < len(body):
        tag, value, at = _tlv(body, at)
        items.append((tag, value))
    return items


def _sequence(der: bytes) -> list[tuple[int, bytes]]:
    """DER of exactly one SEQUENCE -> its elements."""
    tag, body, end = _tlv(der, 0)
    if tag != 0x30 or end != len(der):
        raise ValueError("DER")
    return _items(body)


def rsa_key(pem: str) -> tuple[int, int, int]:
    """PEM of a private key -> (n, e, d). PKCS#8 (as Google gives the key) or PKCS#1. Otherwise ValueError."""
    label, der = _pem(pem)
    if label == PKCS8_LABEL:
        info = _sequence(der)        # PrivateKeyInfo: version, AlgorithmIdentifier, OCTET STRING privateKey
        if len(info) < 3 or [tag for tag, _ in info[:3]] != [0x02, 0x30, 0x04]:
            raise ValueError("PKCS#8")
        algorithm = _items(info[1][1])
        if not algorithm or algorithm[0] != (0x06, RSA_OID):
            raise ValueError("not RSA")
        der = info[2][1]
    elif label != PKCS1_LABEL:
        raise ValueError("PEM")
    rsa = _sequence(der)             # RSAPrivateKey: version, n, e, d, p, q, dp, dq, qinv
    if len(rsa) < 9 or any(tag != 0x02 for tag, _ in rsa[:9]):
        raise ValueError("RSAPrivateKey")
    version, n, e, d = (int.from_bytes(value, "big") for _, value in rsa[:4])
    if version != 0 or n <= 0 or e <= 0 or not 0 < d < n:
        raise ValueError("RSAPrivateKey")
    return n, e, d


def sign_rs256(message: bytes, key: tuple[int, int, int]) -> bytes:
    """RSASSA-PKCS1-v1_5 with SHA-256 (RS256): EM = 00 01 FF… 00 DigestInfo, signature = EM^d mod n."""
    n, _, d = key
    size = (n.bit_length() + 7) // 8
    digest = SHA256_INFO + hashlib.sha256(message).digest()
    if size < len(digest) + 11:
        raise Reported("key too short")
    em = b"\x00\x01" + b"\xff" * (size - len(digest) - 3) + b"\x00" + digest
    return pow(int.from_bytes(em, "big"), d, n).to_bytes(size, "big")


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _segment(obj: dict) -> str:
    return _b64url(json.dumps(obj, separators=(",", ":")).encode("utf-8"))


def make_jwt(creds: dict, iat: int) -> str:
    """Service account JWT to exchange for an access token (RFC 7523)."""
    head = _segment({"alg": "RS256", "typ": "JWT", "kid": creds["private_key_id"]})
    claims = _segment({"iss": creds["client_email"], "scope": SCOPE, "aud": creds["token_uri"],
                       "iat": iat, "exp": iat + JWT_LIFETIME})
    signing_input = f"{head}.{claims}"
    return f"{signing_input}.{_b64url(sign_rs256(signing_input.encode('ascii'), creds['key']))}"


def load_creds(path: str) -> dict:
    """Service account JSON key -> {REQUIRED…, key: (n, e, d)}. Otherwise Reported: the exception type or
    field names, never a value or the exception text (it could quote the key). The file is read as bytes:
    json detects UTF-8 with or without BOM, UTF-16 and UTF-32 itself, as Notepad and PowerShell 5.1 write."""
    try:
        with open(path, "rb") as fh:
            creds = json.load(fh)
    except Exception as e:
        raise Reported(type(e).__name__) from None
    if not isinstance(creds, dict):
        raise Reported("not an object")
    missing = [field for field in REQUIRED if not isinstance(creds.get(field), str) or not creds[field]]
    if missing:
        raise Reported(_missing(missing, "field", "fields"))
    if creds.get("type") != "service_account":
        raise Reported("field type: not service_account")
    try:
        key = rsa_key(creds["private_key"])
    except Exception:
        raise Reported("field private_key: not an RSA key in PEM") from None
    return {**{field: creds[field] for field in REQUIRED}, "key": key}


def _oauth_error(resp) -> str:
    """The short `error` code from the token endpoint's answer (invalid_grant…); not a code — empty.
    error_description and the body itself are never taken."""
    try:
        code = resp.json().get("error")
    except Exception:
        return ""
    return code if isinstance(code, str) and OAUTH_ERROR.fullmatch(code) else ""


def exchange(post, token_uri: str, assertion: str) -> str:
    """JWT -> access token, in memory only."""
    resp = post(token_uri, {"grant_type": GRANT, "assertion": assertion})
    if resp.status_code != 200:
        raise Reported(f"HTTP {resp.status_code}: {_oauth_error(resp)}".rstrip(": "))
    try:
        payload = resp.json()
    except Exception:
        payload = None
    token = payload.get("access_token") if isinstance(payload, dict) else None
    if not isinstance(token, str) or not token:
        raise Reported("missing field access_token")
    return token


# --- Data API: parsing answers ---

def _int(cell, name: str) -> int:
    """Metric cell {"value": "12"} -> 12. GA4 gives numbers as strings; not an integer -> Reported."""
    value = cell.get("value") if isinstance(cell, dict) else None
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return int(value)
    raise Reported(f"not an integer in column {name}")


def parse_rows(payload, dims: list[str], metrics: list[str], *, complete: bool) -> list[tuple[dict, dict]]:
    """runReport answer -> [({dimension: value}, {metric: int})]. Columns are found by header name.
    No rows — no data (GA4 sends no rows of zeros only; an empty answer without dimensions has no headers at
    all, only metadata). No header, rows not a list, a cell not a string or not an integer -> Reported.
    complete: rowCount larger than the rows of the answer (cut by limit) -> Reported. With several dateRanges
    rowCount counts combinations of dimensions without dateRange (1 event × 4 windows: rowCount 1, 4 rows),
    so the check is only "larger"."""
    if not isinstance(payload, dict):
        raise Reported("answer is not an object")
    rows = payload.get("rows", [])
    if not isinstance(rows, list):
        raise Reported("missing field rows")
    count = payload.get("rowCount", 0)
    if complete and isinstance(count, int) and count > len(rows):
        raise Reported(f"answer cut: {len(rows)} of {count} rows")
    if not rows:
        return []
    names = {"dimension": [_dict(h).get("name") for h in payload.get("dimensionHeaders") or []],
             "metric": [_dict(h).get("name") for h in payload.get("metricHeaders") or []]}
    missing = [name for name in (*dims, *metrics)
               if name not in names["dimension" if name in dims else "metric"]]
    if missing:
        raise Reported(_missing(missing, "column", "columns"))
    at = {name: names["dimension"].index(name) for name in dims}
    at.update({name: names["metric"].index(name) for name in metrics})
    out = []
    for row in rows:
        row = _dict(row)
        dim_cells, met_cells = row.get("dimensionValues") or [], row.get("metricValues") or []
        if (not isinstance(dim_cells, list) or not isinstance(met_cells, list)
                or len(dim_cells) < len(names["dimension"]) or len(met_cells) < len(names["metric"])):
            raise Reported("row shorter than the header")
        values = {}
        for name in dims:
            value = _dict(dim_cells[at[name]]).get("value")
            if not isinstance(value, str):
                raise Reported(f"not a string in column {name}")
            values[name] = value
        out.append((values, {name: _int(met_cells[at[name]], name) for name in metrics}))
    return out


def time_zone(payload) -> str | None:
    """metadata.timeZone of the answer (the GA4 property time zone) | None."""
    zone = _dict(_dict(payload).get("metadata")).get("timeZone")
    return zone[:ZONE_MAX] if isinstance(zone, str) and zone else None


def ga_day(value: str) -> str:
    """GA4 date dimension "20261104" -> "2026-11-04"; otherwise Reported."""
    if len(value) == 8 and value.isascii() and value.isdecimal():
        try:
            return date(int(value[:4]), int(value[4:6]), int(value[6:])).isoformat()
        except ValueError:
            pass
    raise Reported("day not in YYYYMMDD format")


def window_ranges(end: date) -> dict[str, tuple[date, date]]:
    """Range name -> (from, to): cur and prev of each SIZES window (cur7, prev7, cur30, …), the contract windows."""
    ranges = {}
    for size in SIZES:
        days = int(size)
        ranges[f"cur{size}"] = (end - timedelta(days=days - 1), end)
        ranges[f"prev{size}"] = (end - timedelta(days=2 * days - 1), end - timedelta(days=days))
    return ranges


def range_groups(names: list[str]) -> list[list[str]]:
    """Range names -> groups of RANGES_MAX, one group per runReport. The names come in cur/prev pairs and
    RANGES_MAX is even, so a window's pair is always in one request."""
    return [names[i:i + RANGES_MAX] for i in range(0, len(names), RANGES_MAX)]


def _range(start: date, end: date, name: str | None = None) -> dict:
    out = {"startDate": start.isoformat(), "endDate": end.isoformat()}
    return {**out, "name": name} if name else out


def _zeros() -> dict:
    return {key: 0 for _, key in METRICS}


def _base(metrics: dict) -> dict:
    return {key: metrics[name] for name, key in METRICS}


def event_filter(events: tuple[str, ...]) -> dict:
    """Filter of the event parts: everything but the dev hosts, and only the events from --events."""
    return {"andGroup": {"expressions": [
        SITE_FILTER,
        {"filter": {"fieldName": "eventName", "inListFilter": {"values": list(events), "caseSensitive": True}}}]}}


def collect(report, end: date, days: int, events: tuple[str, ...],
            secrets: list[str]) -> tuple[dict, dict, str | None]:
    """(snapshot parts by data keys, errors, metadata.timeZone of the first successful answer). report(body)
    holds the property URL, the header, the timeout and the budget and returns the parsed JSON answer."""
    parts: dict = {}
    errors: dict[str, str] = {}
    zones: list[str] = []
    ranges = window_ranges(end)
    groups = range_groups(list(ranges))
    metric_names = [name for name, _ in METRICS]

    def named(group: list[str]) -> list[dict]:
        return [_range(*ranges[name], name) for name in group]

    def no_events() -> dict:
        return {event: 0 for event in events}

    def ask(body: dict) -> dict:
        payload = report(body)
        zone = time_zone(payload)
        if zone and not zones:
            zones.append(zone)
        return payload

    def attempt(part: str, fn):
        try:
            return fn()
        except Exception as e:
            errors[part] = error_text(e, secrets)
            return None

    def windows():
        got = {}
        for group in groups:
            body = {"dateRanges": named(group), "metrics": [{"name": m} for m in metric_names],
                    "dimensionFilter": SITE_FILTER}
            for dims, metrics in parse_rows(ask(body), ["dateRange"], metric_names, complete=True):
                if dims["dateRange"] not in group:      # a window of the other request is a stray row too
                    raise Reported("row outside the requested windows")
                got[dims["dateRange"]] = _base(metrics)
        return {size: {kind: got.get(f"{kind}{size}", _zeros()) for kind in KINDS} for size in SIZES}

    def events_windows():
        counts = {name: no_events() for name in ranges}
        if not events:
            return counts
        for group in groups:
            body = {"dateRanges": named(group), "dimensions": [{"name": "eventName"}],
                    "metrics": [{"name": "eventCount"}], "dimensionFilter": event_filter(events)}
            for dims, metrics in parse_rows(ask(body), ["eventName", "dateRange"], ["eventCount"], complete=True):
                if dims["dateRange"] not in group:
                    raise Reported("row outside the requested windows")
                if dims["eventName"] in counts[dims["dateRange"]]:
                    counts[dims["dateRange"]][dims["eventName"]] += metrics["eventCount"]
        return counts

    def top(dims: list[str], metrics: list[str], row, key: str) -> dict:
        """Top TOP for cur of each SIZES window by the first metric (GA4 sorts, limit is TOP); row builds an
        entry, key is its field with the same metric: the local sort guards the order of the answer."""
        out = {}
        for size in SIZES:
            body = {"dateRanges": [_range(*ranges[f"cur{size}"])], "dimensions": [{"name": d} for d in dims],
                    "metrics": [{"name": m} for m in metrics], "dimensionFilter": SITE_FILTER,
                    "orderBys": [{"metric": {"metricName": metrics[0]}, "desc": True}], "limit": TOP}
            rows = [row(d, m) for d, m in parse_rows(ask(body), dims, metrics, complete=False)]
            out[size] = sorted(rows, key=lambda r: -r[key])[:TOP]
        return out

    def sources():
        return top(["sessionSource", "sessionMedium"], ["sessions", "totalUsers"],
                   lambda d, m: {"source": d["sessionSource"][:NAME_MAX], "medium": d["sessionMedium"][:NAME_MAX],
                                 "sessions": m["sessions"], "users": m["totalUsers"]}, "sessions")

    def pages():
        return top(["pagePath"], ["screenPageViews", "totalUsers"],
                   lambda d, m: {"path": re.split(r"[?#]", d["pagePath"], maxsplit=1)[0][:PATH_MAX],
                                 "views": m["screenPageViews"], "users": m["totalUsers"]}, "views")

    start = end - timedelta(days=days - 1)
    span = [(start + timedelta(days=i)).isoformat() for i in range(days)]
    # the series is requested at least LOOKBACK deep: days older than start are only for first_day, in the
    # same request rather than a separate one, so requests and property tokens are not wasted
    since = min(start, end - timedelta(days=LOOKBACK - 1))

    def daily():
        """(days of span, first_day): a day without a row is zeros; first_day is the earliest row of the request."""
        out = {day: _zeros() for day in span}
        first = None
        body = {"dateRanges": [_range(since, end)], "dimensions": [{"name": "date"}],
                "metrics": [{"name": m} for m in metric_names], "dimensionFilter": SITE_FILTER}
        for dims, metrics in parse_rows(ask(body), ["date"], metric_names, complete=True):
            day = ga_day(dims["date"])
            if not since.isoformat() <= day <= end.isoformat():
                raise Reported("day outside the requested range")
            first = day if first is None else min(first, day)
            if day in out:
                out[day] = _base(metrics)
        return out, first

    def events_daily():
        counts = {day: no_events() for day in span}
        if not events:
            return counts
        body = {"dateRanges": [_range(start, end)], "dimensions": [{"name": "date"}, {"name": "eventName"}],
                "metrics": [{"name": "eventCount"}], "dimensionFilter": event_filter(events)}
        for dims, metrics in parse_rows(ask(body), ["date", "eventName"], ["eventCount"], complete=True):
            day = ga_day(dims["date"])
            if day not in counts:
                raise Reported("day outside the requested range")
            if dims["eventName"] in counts[day]:
                counts[day][dims["eventName"]] += metrics["eventCount"]
        return counts

    for part, fn, base in (("windows", windows, None), ("events_windows", events_windows, "windows"),
                           ("sources", sources, None), ("pages", pages, None),
                           ("daily", daily, None), ("events_daily", events_daily, "daily")):
        if base is not None and base not in parts:
            if events:                   # no events were asked for at all: this part has no failure either
                errors[part] = f"no {base} part"
            continue
        value = attempt(part, fn)
        if value is not None:
            parts[part] = value

    if "daily" in parts:
        parts["daily"], parts["first_day"] = parts["daily"]
    if "events_windows" in parts:
        for size in SIZES:
            for kind in KINDS:
                parts["windows"][size][kind]["events"] = parts["events_windows"][f"{kind}{size}"]
    if "events_daily" in parts:
        for day, counts in parts["events_daily"].items():
            parts["daily"][day]["events"] = counts
    return parts, errors, (zones[0] if zones else None)


def snapshot(parts: dict, prop: str, end: date, zone: str | None, events: tuple[str, ...]) -> dict:
    """Snapshot data in the contract order; a failed part has no key (first_day goes with daily)."""
    data = {"property": prop, "time_zone": zone, "end": end.isoformat(), "events": list(events)}
    for key in ("first_day", "daily", "windows", "sources", "pages"):
        if key in parts:
            data[key] = parts[key]
    return data


# --- arguments ---

def _property(value: str) -> str:
    if not PROPERTY_RE.fullmatch(value):
        raise argparse.ArgumentTypeError("the GA4 property number (Property ID) — digits only, e.g. 123456789")
    return value


def _offset(value: str) -> float:
    if not OFFSET_RE.fullmatch(value) or not -12 <= float(value) <= 14:
        raise argparse.ArgumentTypeError("expected a number of hours from -12 to 14, e.g. 3 or 5.5")
    return float(value)


def _days(value: str) -> int:
    if not (value.isascii() and value.isdecimal()) or not 1 <= int(value) <= DAYS_MAX:
        raise argparse.ArgumentTypeError(f"expected a whole number from 1 to {DAYS_MAX}")
    return int(value)


def _events(value: str) -> tuple[str, ...]:
    """"sign_up, lead" -> ("sign_up", "lead"): spaces and empty pieces are skipped, a repeat counts once."""
    names: list[str] = []
    for part in value.split(","):
        name = part.strip()
        if not name or name in names:
            continue
        if not EVENT_NAME.fullmatch(name):
            raise argparse.ArgumentTypeError("a GA4 event name is a Latin letter, then letters, digits and _, "
                                             "up to 40 characters")
        names.append(name)
    if len(names) > EVENTS_MAX:
        raise argparse.ArgumentTypeError(f"at most {EVENTS_MAX} events")
    return tuple(names)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Collector flags; an error -> SystemExit(2), argparse prints usage and the reason to stderr."""
    parser = argparse.ArgumentParser(prog="ga4.py", allow_abbrev=False,
                                     description="Google Analytics 4 snapshot of a site: one JSON line on stdout.")
    parser.add_argument("--creds", required=True, metavar="PATH", help="Google service account JSON key")
    parser.add_argument("--property", required=True, type=_property, metavar="ID",
                        help="GA4 property number (Property ID)")
    parser.add_argument("--utc-offset", type=_offset, default=0.0, metavar="HOURS",
                        help="local day: offset from UTC in hours (0 by default)")
    parser.add_argument("--events", type=_events, default=(), metavar="NAMES",
                        help="comma-separated GA4 events to count separately")
    parser.add_argument("--days", type=_days, default=DAYS, metavar="N",
                        help=f"days of the daily series, 1..{DAYS_MAX} ({DAYS} by default)")
    args = parser.parse_args(argv)
    if not args.creds:
        parser.error("--creds: expected the path to the JSON key")
    return args


def main(argv: list[str] | None = None) -> int:
    try:
        args = parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as e:              # argparse has printed usage; the exit code is its own
        return e.code if isinstance(e.code, int) else 2
    try:
        import requests   # here, not at the top: tests load the module without a network and without requests
    except ImportError:
        print(NO_REQUESTS, file=sys.stderr)
        return 1

    try:
        creds = load_creds(args.creds)
    except Reported as e:
        print(f"creds: {e}", file=sys.stderr)
        return 1
    budget = Budget(BUDGET)
    now = _now()
    end = now.astimezone(timezone(timedelta(hours=args.utc_offset))).date() - timedelta(days=1)

    def post_form(url: str, form: dict):
        budget.check()
        return requests.post(url, data=form, timeout=budget.timeout(TIMEOUT))

    secrets = [creds["private_key"]]
    try:
        assertion = make_jwt(creds, int(now.timestamp()))
        secrets.append(assertion)
        token = exchange(post_form, creds["token_uri"], assertion)
    except Exception as e:
        print(f"token: {error_text(e, secrets)}", file=sys.stderr)
        return 1
    secrets.append(token)
    headers = {"Authorization": f"Bearer {token}"}
    url = f"{API}/properties/{args.property}:runReport"

    def report(body: dict) -> dict:
        budget.check()
        resp = requests.post(url, json=body, headers=headers, timeout=budget.timeout(TIMEOUT))
        resp.raise_for_status()
        return resp.json()

    parts, errors, zone = collect(report, end, args.days, args.events, secrets)
    if not parts:                        # no part collected (without --events the event parts are not in errors)
        print("; ".join(f"{part}: {text}" for part, text in errors.items()), file=sys.stderr)
        return 1
    emit("ga4", snapshot(parts, args.property, end, zone, args.events), errors)
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):   # non-ASCII names and paths into redirected Windows output (cp1252)
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
