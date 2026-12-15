# tests/test_ga4.py — the GA4 collector: JWT signed with the standard library, arguments, snapshot parts,
# failures, secrets, the seam with the "Site" block
import base64
import copy
import hashlib
import json
import random
import re
import subprocess
import sys
import types
from datetime import date, timedelta
from functools import lru_cache

import pytest

import run
from conftest import COLLECTORS, FIXTURES, NOW, load_collector, make_ctx
from socialdash import blocks, jobs
from socialdash.blocks import site

ga = load_collector("ga4")

PROPERTY = "123456789"
REPORT = f"https://analyticsdata.googleapis.com/v1beta/properties/{PROPERTY}:runReport"
TOKEN_URI = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/analytics.readonly"
EMAIL = "fixture-reader@fixture-project.iam.gserviceaccount.com"
KEY_ID = "fixture-key-id-1"                  # short: they match no secret_scan pattern
ACCESS = "ya29.fake-ga4-access"
EVENT = "sign_up"
ZONE = "Asia/Jakarta"                        # the fixtures' property zone, UTC+7 like the tests' local day
NO_TIME = "out of time (budget 120 s)"
END = "2026-10-18"                           # NOW = 19 Oct 19:30 local time (UTC+7) -> end is yesterday
IAT = int(NOW.timestamp())
BASE_METRICS = [{"name": m} for m in ("totalUsers", "newUsers", "sessions", "engagedSessions", "screenPageViews")]
WINDOW_RANGES = [{"startDate": "2026-10-12", "endDate": END, "name": "cur7"},
                 {"startDate": "2026-10-05", "endDate": "2026-10-11", "name": "prev7"},
                 {"startDate": "2026-09-19", "endDate": END, "name": "cur30"},
                 {"startDate": "2026-08-20", "endDate": "2026-09-18", "name": "prev30"}]
# GA4 takes no more than four dateRanges in one request: window 90 and its previous one go in a second request
WINDOW_RANGES_90 = [{"startDate": "2026-07-21", "endDate": END, "name": "cur90"},
                    {"startDate": "2026-04-22", "endDate": "2026-07-20", "name": "prev90"}]
DAILY_START = "2026-07-16"                   # 95 days up to END: the page's window 90 and 5 spare days
# the daily series is requested for 210 days (cur90, prev90 and 30 spare days): the earliest row gives first_day
DAILY_SINCE = "2026-03-23"
FIRST_DAY = "2026-03-25"                     # the earliest row of the daily fixture: before prev90 (from 22 Apr)
# dev hosts are excluded in every report; for events, together with the eventName filter
SITE_FILTER = {"notExpression": {"filter": {"fieldName": "hostName",
                                            "inListFilter": {"values": ["localhost", "127.0.0.1"]}}}}


def _event_filter(*names: str) -> dict:
    return {"andGroup": {"expressions": [
        SITE_FILTER, {"filter": {"fieldName": "eventName", "inListFilter": {"values": list(names),
                                                                          "caseSensitive": True}}}]}}


EVENT_FILTER = _event_filter(EVENT)
CALL_ORDER = ["token", "windows", "windows-90", "events_windows", "events_windows-90",
              "sources-7", "sources-30", "sources-90", "pages-7", "pages-30", "pages-90", "daily", "events_daily"]


# --- a test RSA key without cryptography: own primes, own DER (cryptography only checks the signature) ---

SMALL_PRIMES = [p for p in range(3, 1000, 2) if all(p % k for k in range(3, int(p ** 0.5) + 1, 2))]
EDGE = "-" * 5                               # the PEM header is built from pieces, as in the collector
PKCS8 = "PRIVATE " + "KEY"
RSA_OID_TEST = bytes.fromhex("2a864886f70d010101")       # 1.2.840.113549.1.1.1, independent of the collector
EC_OID = bytes.fromhex("2a8648ce3d0201")                 # 1.2.840.10045.2.1, a key that is not RSA
DIGEST_INFO = bytes.fromhex("3031300d0609608648016503040201") + bytes.fromhex("05000420")


def _probable_prime(n: int, rng: random.Random) -> bool:
    for p in SMALL_PRIMES:
        if n % p == 0:
            return n == p
    d, s = n - 1, 0
    while d % 2 == 0:
        d, s = d // 2, s + 1
    for _ in range(24):
        x = pow(rng.randrange(2, n - 1), d, n)
        if x in (1, n - 1):
            continue
        for _ in range(s - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _prime(bits: int, rng: random.Random) -> int:
    while True:
        n = rng.getrandbits(bits) | (3 << (bits - 2)) | 1      # two top bits: p·q is exactly 2·bits bits
        if (n - 1) % 65537 and _probable_prime(n, rng):
            return n


@lru_cache(maxsize=None)
def _rsa() -> tuple[int, int, int, int, int]:
    """A deterministic 1024-bit key (n, e, d, p, q)."""
    rng = random.Random(20261105)
    p, q = _prime(512, rng), _prime(512, rng)
    e = 65537
    return p * q, e, pow(e, -1, (p - 1) * (q - 1)), p, q


def _der(tag: int, body: bytes) -> bytes:
    size = len(body)
    if size < 0x80:
        return bytes([tag, size]) + body
    raw = size.to_bytes((size.bit_length() + 7) // 8, "big")
    return bytes([tag, 0x80 | len(raw)]) + raw + body


def _der_int(value: int) -> bytes:
    return _der(0x02, value.to_bytes(value.bit_length() // 8 + 1, "big"))


def _pkcs1() -> bytes:
    n, e, d, p, q = _rsa()
    return _der(0x30, b"".join(_der_int(v) for v in (0, n, e, d, p, q, d % (p - 1), d % (q - 1), pow(q, -1, p))))


def _pkcs8(rsa_der: bytes, oid: bytes = RSA_OID_TEST) -> bytes:
    return _der(0x30, _der_int(0) + _der(0x30, _der(0x06, oid) + _der(0x05, b"")) + _der(0x04, rsa_der))


def _pem(der: bytes, label: str = PKCS8) -> str:
    body = base64.b64encode(der).decode("ascii")
    lines = [body[i:i + 64] for i in range(0, len(body), 64)]
    return "\n".join([f"{EDGE}BEGIN {label}{EDGE}", *lines, f"{EDGE}END {label}{EDGE}"]) + "\n"


PEM = _pem(_pkcs8(_pkcs1()))
KEY_MARK = PEM.splitlines()[5][:16]          # a piece of the key body: every PKCS#8 starts the same, the middle differs


def _creds(**override) -> dict:
    """A service account key in Google's shape; the values are invented."""
    return {"type": "service_account", "project_id": "fixture-project", "private_key_id": KEY_ID,
            "private_key": PEM, "client_email": EMAIL, "client_id": "100000000000000000001",
            "auth_uri": "https://accounts.google.com/o/oauth2/auth", "token_uri": TOKEN_URI,
            "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
            "universe_domain": "googleapis.com", **override}


def _unb64(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


# --- signature and JWT ---

def test_rsa_key_reads_pkcs8_and_pkcs1():
    n, e, d, _, _ = _rsa()
    assert ga.rsa_key(PEM) == (n, e, d)
    assert ga.rsa_key(_pem(_pkcs1(), "RSA " + PKCS8)) == (n, e, d)
    assert ga.rsa_key(PEM.replace("\n", "\r\n")) == (n, e, d)            # CRLF and empty lines do not matter


def test_sign_rs256_is_pkcs1_v15_sha256():
    n, e, d, _, _ = _rsa()
    message = b"header.claims"
    signature = ga.sign_rs256(message, (n, e, d))
    assert len(signature) == 128                                         # 1024 bits
    em = pow(int.from_bytes(signature, "big"), e, n).to_bytes(128, "big")
    digest = DIGEST_INFO + hashlib.sha256(message).digest()
    assert em == b"\x00\x01" + b"\xff" * (128 - len(digest) - 3) + b"\x00" + digest


def test_signature_verifies_with_cryptography():
    pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    numbers = private.private_numbers()
    pem = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode("ascii")
    key = ga.rsa_key(pem)
    assert key == (numbers.public_numbers.n, numbers.public_numbers.e, numbers.d)
    pkcs1 = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                  serialization.NoEncryption()).decode("ascii")
    assert ga.rsa_key(pkcs1) == key

    creds = {"client_email": EMAIL, "private_key": pem, "private_key_id": KEY_ID, "token_uri": TOKEN_URI, "key": key}
    jwt = ga.make_jwt(creds, 1_800_000_000)
    head, claims, signature = jwt.split(".")
    assert json.loads(_unb64(head)) == {"alg": "RS256", "typ": "JWT", "kid": KEY_ID}
    assert json.loads(_unb64(claims)) == {"iss": EMAIL, "scope": SCOPE, "aud": TOKEN_URI,
                                          "iat": 1_800_000_000, "exp": 1_800_003_600}
    # verify() raises InvalidSignature if the signature does not match
    private.public_key().verify(_unb64(signature), f"{head}.{claims}".encode("ascii"), padding.PKCS1v15(),
                                hashes.SHA256())
    # PKCS#1 v1.5 is deterministic: byte for byte as cryptography signs
    message = b"any message"
    assert ga.sign_rs256(message, key) == private.sign(message, padding.PKCS1v15(), hashes.SHA256())


def test_jwt_segments_are_unpadded_base64url():
    creds = {"client_email": EMAIL, "private_key": PEM, "private_key_id": KEY_ID, "token_uri": TOKEN_URI,
             "key": ga.rsa_key(PEM)}
    jwt = ga.make_jwt(creds, IAT)
    assert jwt.count(".") == 2 and re.fullmatch(r"[A-Za-z0-9_.-]+", jwt)


# --- a fake Google: no network ---

def _fixture(name: str) -> dict:
    """The shape of a real runReport answer; numbers, paths, sources and events are invented."""
    return json.loads((FIXTURES / "ga4" / f"{name}.json").read_text(encoding="utf-8"))


def part_of(body: dict) -> str:
    """runReport body -> which part asks: tops with the window length, windows with the second request (with
    cur90) as windows-90 and events_windows-90."""
    dims = tuple(d["name"] for d in body.get("dimensions", []))
    first = body["dateRanges"][0]
    days = (date.fromisoformat(first["endDate"]) - date.fromisoformat(first["startDate"])).days + 1
    group = "" if days == 7 else f"-{days}"
    return {(): f"windows{group}", ("eventName",): f"events_windows{group}",
            ("sessionSource", "sessionMedium"): f"sources-{days}", ("pagePath",): f"pages-{days}",
            ("date",): "daily", ("date", "eventName"): "events_daily"}[dims]


class Resp:
    def __init__(self, payload, status=200):
        self.payload, self.status_code = payload, status

    def raise_for_status(self):
        pass

    def json(self):
        if isinstance(self.payload, Exception):
            raise self.payload                   # a body that is not JSON (an HTML 502 page)
        return self.payload


class HTTPError(Exception):
    """Like requests.HTTPError: the request URL in the text, the code and Google's error.message in response."""
    def __init__(self, url, status=403, message="User does not have sufficient permissions for this property."):
        super().__init__(f"{status} Client Error: Forbidden for url: {url}")
        self.response = types.SimpleNamespace(
            status_code=status, json=lambda: {"error": {"code": status, "message": message, "status": "X"}})


class ConnectionError(Exception):   # noqa: A001 — named as in requests: this name goes into errors
    pass


class ReadTimeout(Exception):
    pass


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now


class FakeGoogle:
    """requests without a network: post is the token endpoint (a form) and runReport (JSON).
    fail: part -> exception; answers: part -> payload (Resp for token); tick — "seconds" per request.
    argv — the collector flags that _setup set."""

    def __init__(self, fail=None, answers=None, clock=None, tick=0.0):
        self.fail, self.answers = fail or {}, answers or {}
        self.clock, self.tick, self.calls = clock, tick, []
        self.argv: list[str] = []

    def post(self, url, data=None, json=None, headers=None, params=None, timeout=None):
        part = "token" if url == TOKEN_URI else part_of(json)
        self.calls.append({"part": part, "url": url, "data": data, "json": copy.deepcopy(json),
                           "headers": headers, "params": params, "timeout": timeout})
        if self.clock:
            self.clock.now += self.tick
        if part in self.fail:
            raise self.fail[part]
        answer = self.answers.get(part)
        if answer is None:
            answer = {"access_token": ACCESS, "expires_in": 3599, "token_type": "Bearer"} if part == "token" \
                else _fixture(part)
        return answer if isinstance(answer, Resp) else Resp(answer)

    def of(self, part):
        [call] = [c for c in self.calls if c["part"] == part]
        return call

    def parts(self):
        return [c["part"] for c in self.calls]


def _setup(tmp_path, monkeypatch, google, creds=None, events=(EVENT,), offset="7"):
    """The key in tmp, a fake requests and "now"; google.argv — the flags as the runner gives them:
    key, property, local day UTC+7 and events (events empty — no --events flag)."""
    path = tmp_path / "service-account.json"
    path.write_text(json.dumps(_creds() if creds is None else creds), encoding="utf-8")
    monkeypatch.setattr(ga, "_now", lambda: NOW)
    monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(post=google.post))
    if google.clock:
        monkeypatch.setattr(ga, "time", google.clock)
    google.argv = ["--creds", str(path), "--property", PROPERTY]
    if offset is not None:
        google.argv += ["--utc-offset", offset]
    if events:
        google.argv += ["--events", ",".join(events)]
    return google


def _run(argv, capsys, google=None, extra=()) -> tuple[int, str, str]:
    """main(argv) -> (code, stdout, stderr); no piece of the key, no JWT and no token leaked into the output."""
    code = ga.main(list(argv))
    out, err = capsys.readouterr()
    secrets = [KEY_MARK, PEM[:16], ACCESS, *extra]
    if google is not None and any(c["part"] == "token" for c in google.calls):
        assertion = google.of("token")["data"]["assertion"]
        secrets += [assertion[-40:], assertion.split(".")[2][:16]]          # the signature: the unique part of the JWT
    for secret in secrets:
        assert secret not in out + err, secret[:6]
    return code, out, err


def _snap(capsys, google, argv=()) -> dict:
    code, out, err = _run([*google.argv, *argv], capsys, google)
    assert (code, err) == (0, "") and out.count("\n") == 1
    return json.loads(out)


def _m(users, new_users, sessions, engaged, views, ev=None) -> dict:
    out = {"users": users, "new_users": new_users, "sessions": sessions, "engaged_sessions": engaged,
           "page_views": views}
    return out if ev is None else {**out, "events": {EVENT: ev}}


def _days(start: str, count: int) -> list[str]:
    first = date.fromisoformat(start)
    return [(first + timedelta(days=i)).isoformat() for i in range(count)]


DAY_ROWS = {"2026-10-12": _m(8, 6, 9, 4, 15, 1), "2026-10-18": _m(6, 5, 7, 3, 12, 2),
            "2026-10-01": _m(5, 4, 6, 2, 8, 0), "2026-10-17": _m(4, 3, 5, 2, 9, 0),
            "2026-09-14": _m(2, 2, 2, 1, 3, 0)}
DAILY = {day: DAY_ROWS.get(day, _m(0, 0, 0, 0, 0, 0)) for day in _days(DAILY_START, 95)}
WINDOWS = {"7": {"cur": _m(33, 28, 45, 19, 81, 3), "prev": _m(30, 26, 41, 15, 70, 0)},
           "30": {"cur": _m(120, 101, 170, 70, 260, 9), "prev": _m(98, 85, 140, 61, 230, 6)},
           "90": {"cur": _m(300, 250, 420, 180, 690, 20), "prev": _m(210, 180, 300, 120, 500, 11)}}


def _src(source, medium, sessions, users):
    return {"source": source, "medium": medium, "sessions": sessions, "users": users}


SOURCES_7 = [_src("(direct)", "(none)", 25, 20), _src("google", "organic", 10, 9),
             _src("news.example.org", "referral", 6, 5), _src("newsletter", "email", 4, 4)]
PAGES_7 = [{"path": "/", "views": 40, "users": 25}, {"path": "/pricing", "views": 20, "users": 12},
           {"path": "/blog/post-1", "views": 9, "users": 7}]


def _without_events(m: dict) -> dict:
    return {k: v for k, v in m.items() if k != "events"}


# --- the whole snapshot ---

def test_snapshot(tmp_path, monkeypatch, capsys):
    google = _setup(tmp_path, monkeypatch, FakeGoogle())
    snap = _snap(capsys, google)
    assert snap["v"] == 1 and snap["source"] == "ga4" and snap["errors"] == {}
    data = snap["data"]
    assert list(data) == ["property", "time_zone", "end", "events", "first_day", "daily", "windows", "sources",
                          "pages"]
    assert (data["property"], data["time_zone"], data["end"], data["events"]) == (PROPERTY, ZONE, END, [EVENT])
    assert data["windows"] == WINDOWS                    # windows by dateRange name, not by row order
    assert data["daily"] == DAILY and list(data["daily"]) == _days(DAILY_START, 95)   # days without a row are zeros
    # a row older than the 95 days of the series is not in daily, only in first_day
    assert data["first_day"] == FIRST_DAY and FIRST_DAY not in data["daily"]
    for part in ("windows", "sources", "pages"):
        assert list(data[part]) == list(blocks.WINDOWS), part                     # exactly the page windows
    assert data["sources"]["7"] == SOURCES_7 and len(data["sources"]["30"]) == 10
    assert data["sources"]["30"][0] == _src("(direct)", "(none)", 90, 70)
    assert data["sources"]["30"][-1] == _src("(not set)", "(not set)", 1, 1)
    assert data["pages"]["7"] == PAGES_7 and len(data["pages"]["30"]) == 10
    assert data["pages"]["30"][1] == {"path": "/pricing", "views": 60, "users": 40}
    # window 90 has its own 90-day tops, not the 30-day ones
    assert len(data["sources"]["90"]) == 10 and data["sources"]["90"][0] == _src("(direct)", "(none)", 200, 150)
    assert data["pages"]["90"][0] == {"path": "/", "views": 300, "users": 200}
    assert data["pages"]["90"][7] == {"path": "/blog/old-post", "views": 12, "users": 10}


def test_requests_shape(tmp_path, monkeypatch, capsys):
    google = _setup(tmp_path, monkeypatch, FakeGoogle())
    _snap(capsys, google)
    assert google.parts() == CALL_ORDER                   # the order of parts is the contract's
    token = google.of("token")
    assert token["url"] == TOKEN_URI and token["timeout"] == 20
    assert set(token["data"]) == {"grant_type", "assertion"}                   # the JWT only in the form body
    assert token["data"]["grant_type"] == "urn:ietf:params:oauth:grant-type:jwt-bearer"
    assert token["headers"] is None and token["params"] is None and token["json"] is None
    for call in google.calls[1:]:
        assert call["url"] == REPORT and call["timeout"] == 20 and call["params"] is None and call["data"] is None
        assert call["headers"] == {"Authorization": f"Bearer {ACCESS}"}
        assert ACCESS not in call["url"] + json.dumps(call["json"]) and KEY_ID not in json.dumps(call["json"])
    # GA4 takes no more than four dateRanges in one runReport
    assert all(len(call["json"]["dateRanges"]) <= 4 for call in google.calls[1:])
    assert google.of("windows")["json"] == {"dateRanges": WINDOW_RANGES, "metrics": BASE_METRICS,
                                            "dimensionFilter": SITE_FILTER}
    assert google.of("windows-90")["json"] == {"dateRanges": WINDOW_RANGES_90, "metrics": BASE_METRICS,
                                               "dimensionFilter": SITE_FILTER}
    for part, ranges in (("events_windows", WINDOW_RANGES), ("events_windows-90", WINDOW_RANGES_90)):
        assert google.of(part)["json"] == {
            "dateRanges": ranges, "dimensions": [{"name": "eventName"}], "metrics": [{"name": "eventCount"}],
            "dimensionFilter": EVENT_FILTER}, part
    assert google.of("sources-7")["json"] == {
        "dateRanges": [{"startDate": "2026-10-12", "endDate": END}],
        "dimensions": [{"name": "sessionSource"}, {"name": "sessionMedium"}],
        "metrics": [{"name": "sessions"}, {"name": "totalUsers"}], "dimensionFilter": SITE_FILTER,
        "orderBys": [{"metric": {"metricName": "sessions"}, "desc": True}], "limit": 10}
    assert google.of("sources-30")["json"]["dateRanges"] == [{"startDate": "2026-09-19", "endDate": END}]
    assert google.of("sources-90")["json"]["dateRanges"] == [{"startDate": "2026-07-21", "endDate": END}]
    assert google.of("pages-30")["json"] == {
        "dateRanges": [{"startDate": "2026-09-19", "endDate": END}], "dimensions": [{"name": "pagePath"}],
        "metrics": [{"name": "screenPageViews"}, {"name": "totalUsers"}], "dimensionFilter": SITE_FILTER,
        "orderBys": [{"metric": {"metricName": "screenPageViews"}, "desc": True}], "limit": 10}
    assert google.of("pages-90")["json"]["dateRanges"] == [{"startDate": "2026-07-21", "endDate": END}]
    assert google.of("daily")["json"] == {"dateRanges": [{"startDate": DAILY_SINCE, "endDate": END}],
                                          "dimensions": [{"name": "date"}], "metrics": BASE_METRICS,
                                          "dimensionFilter": SITE_FILTER}
    assert google.of("events_daily")["json"] == {
        "dateRanges": [{"startDate": DAILY_START, "endDate": END}],
        "dimensions": [{"name": "date"}, {"name": "eventName"}], "metrics": [{"name": "eventCount"}],
        "dimensionFilter": EVENT_FILTER}


def test_jwt_sent_to_token_endpoint(tmp_path, monkeypatch, capsys):
    google = _setup(tmp_path, monkeypatch, FakeGoogle())
    _snap(capsys, google)
    head, claims, signature = google.of("token")["data"]["assertion"].split(".")
    assert json.loads(_unb64(head)) == {"alg": "RS256", "typ": "JWT", "kid": KEY_ID}
    assert json.loads(_unb64(claims)) == {"iss": EMAIL, "scope": SCOPE, "aud": TOKEN_URI,
                                          "iat": IAT, "exp": IAT + 3600}
    n, e, _, _, _ = _rsa()
    em = pow(int.from_bytes(_unb64(signature), "big"), e, n).to_bytes(128, "big")
    assert em.endswith(DIGEST_INFO + hashlib.sha256(f"{head}.{claims}".encode("ascii")).digest())
    assert em.startswith(b"\x00\x01\xff\xff")


@pytest.mark.parametrize("offset, utc, end", [
    ("7", (19, 16, 45), "2026-10-18"),       # 23:45 local time, 19 Oct
    ("7", (19, 17, 45), "2026-10-19"),       # 00:45 is already 20 Oct: local yesterday is today in UTC
    (None, (19, 17, 45), "2026-10-18"),      # no flag: days by UTC
    ("0", (19, 0, 5), "2026-10-18"),
    ("-5", (19, 3, 0), "2026-10-17"),        # 22:00 on 18 Oct: west of UTC, yesterday is 2 days ago in UTC
    ("-5", (19, 5, 0), "2026-10-18"),
    ("5.5", (19, 18, 29), "2026-10-18"),     # a fractional offset: 23:59 on 19 Oct
    ("5.5", (19, 18, 30), "2026-10-19"),     # 00:00 on 20 Oct
])
def test_end_is_yesterday_in_own_day(tmp_path, monkeypatch, capsys, offset, utc, end):
    google = _setup(tmp_path, monkeypatch, FakeGoogle(answers={"daily": _fixture("empty"),
                                                               "events_daily": _fixture("empty")}), offset=offset)
    day, hour, minute = utc
    monkeypatch.setattr(ga, "_now", lambda: NOW.replace(day=day, hour=hour, minute=minute))
    snap = _snap(capsys, google)
    assert snap["data"]["end"] == end and max(snap["data"]["daily"]) == end
    assert google.of("windows")["json"]["dateRanges"][0]["endDate"] == end


def test_creds_file_is_left_untouched(tmp_path, monkeypatch, capsys):
    google = _setup(tmp_path, monkeypatch, FakeGoogle())
    path = tmp_path / "service-account.json"
    raw, mtime = path.read_bytes(), path.stat().st_mtime_ns
    _snap(capsys, google)
    assert path.read_bytes() == raw and path.stat().st_mtime_ns == mtime and list(tmp_path.iterdir()) == [path]


def test_collector_never_writes_creds():
    src = (COLLECTORS / "ga4.py").read_text(encoding="utf-8")
    for w in ("write_text", ".write(", "json.dump(", '"w"', "'w'", "'a'", '"a"'):
        assert w not in src, w
    assert src.count("open(") == 1 and 'open(path, "rb")' in src           # read only, as bytes


# --- key ---

@pytest.mark.parametrize("field", ["client_email", "private_key", "private_key_id", "token_uri"])
def test_missing_cred_field_exits_1_naming_only_the_field(tmp_path, monkeypatch, capsys, field):
    google = _setup(tmp_path, monkeypatch, FakeGoogle(), creds={k: v for k, v in _creds().items() if k != field})
    assert _run(google.argv, capsys, google) == (1, "", f"creds: missing field {field}\n") and google.calls == []


def test_empty_or_non_string_cred_fields_count_as_missing(tmp_path, monkeypatch, capsys):
    google = _setup(tmp_path, monkeypatch, FakeGoogle(), creds=_creds(client_email="", token_uri=7))
    assert _run(google.argv, capsys, google) == (1, "", "creds: missing fields: client_email, token_uri\n")
    assert google.calls == []


@pytest.mark.parametrize("kind", [None, "authorized_user", ""])
def test_not_a_service_account_exits_1(tmp_path, monkeypatch, capsys, kind):
    creds = {k: v for k, v in _creds(type=kind).items() if kind is not None or k != "type"}
    google = _setup(tmp_path, monkeypatch, FakeGoogle(), creds=creds)
    assert _run(google.argv, capsys, google) == (1, "", "creds: field type: not service_account\n")
    assert google.calls == []


BROKEN_KEYS = {
    "not PEM": "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC",
    "broken base64": PEM.replace(PEM.splitlines()[3], "@@@" + PEM.splitlines()[3][3:]),
    "wrong END": PEM.replace(f"{EDGE}END {PKCS8}", f"{EDGE}END RSA {PKCS8}"),
    "encrypted": PEM.replace(PKCS8, "ENCRYPTED " + PKCS8),
    "not RSA": _pem(_pkcs8(_pkcs1(), EC_OID)),
    "cut": _pem(_pkcs8(_pkcs1())[:-40]),
    "garbage after": _pem(_pkcs8(_pkcs1()) + b"\x00"),
    "not SEQUENCE": _pem(_der(0x04, _pkcs1())),
}


@pytest.mark.parametrize("name", list(BROKEN_KEYS))
def test_broken_private_key_exits_1_without_quoting_it(tmp_path, monkeypatch, capsys, name):
    google = _setup(tmp_path, monkeypatch, FakeGoogle(), creds=_creds(private_key=BROKEN_KEYS[name]))
    code, out, err = _run(google.argv, capsys, google, extra=[BROKEN_KEYS[name][:16]])
    assert (code, out, err) == (1, "", "creds: field private_key: not an RSA key in PEM\n") and google.calls == []


@pytest.mark.parametrize("content, problem", [
    (None, "FileNotFoundError"),
    ('{"private_key": "' + PEM.replace("\n", "\\n") + '", ', "JSONDecodeError"),   # the error text would quote the key
    ("[]", "not an object"),
])
def test_missing_or_broken_creds_file_exits_1(tmp_path, monkeypatch, capsys, content, problem):
    google = _setup(tmp_path, monkeypatch, FakeGoogle())
    path = tmp_path / "broken.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    argv = [*google.argv, "--creds", str(path)]                  # a repeated flag: argparse takes the last
    assert _run(argv, capsys, google) == (1, "", f"creds: {problem}\n") and google.calls == []


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])   # Notepad "UTF-8 with BOM", PowerShell 5.1
def test_creds_saved_with_bom_or_utf16_are_read(tmp_path, encoding):
    path = tmp_path / "service-account.json"
    path.write_text(json.dumps(_creds()), encoding=encoding)
    creds = ga.load_creds(str(path))
    assert creds["client_email"] == _creds()["client_email"] and len(creds["key"]) == 3


def test_without_requests_library_points_to_venv_python(tmp_path, monkeypatch, capsys):
    google = _setup(tmp_path, monkeypatch, FakeGoogle())
    monkeypatch.setitem(sys.modules, "requests", None)          # import requests -> ImportError
    code, out, err = _run(google.argv, capsys, google)
    assert (code, out, err.strip()) == (1, "", ga.NO_REQUESTS)
    # macOS and Linux often have no bare python, and on Windows it is the global Python without requests
    venv = ".venv\\Scripts\\python.exe" if sys.platform == "win32" else ".venv/bin/python"
    assert f"{venv} -m pip install -r requirements.txt" in err


# --- token ---

def test_token_refusal_exits_1_with_short_error_code(tmp_path, monkeypatch, capsys):
    google = _setup(tmp_path, monkeypatch, FakeGoogle(answers={"token": Resp(
        {"error": "invalid_grant", "error_description": "Invalid JWT Signature."}, 400)}))
    assert _run(google.argv, capsys, google) == (1, "", "token: HTTP 400: invalid_grant\n")
    assert google.parts() == ["token"]                                       # no token, no further requests


@pytest.mark.parametrize("payload", [
    {"error": f"bad {KEY_ID}", "error_description": EMAIL},                  # not a short code: not printed
    {"error": {"message": "invalid assertion"}},
    {"error": "x" * 41},
    {"error_description": "Invalid JWT: Token must be a short-lived token"},
    ValueError("not JSON"),
])
def test_token_error_body_never_leaks(tmp_path, monkeypatch, capsys, payload):
    google = _setup(tmp_path, monkeypatch, FakeGoogle(answers={"token": Resp(payload, 401)}))
    assert _run(google.argv, capsys, google) == (1, "", "token: HTTP 401\n")


def test_token_network_failure_exits_1_scrubbed(tmp_path, monkeypatch, capsys):
    class Leaky(FakeGoogle):
        def post(self, url, **kwargs):
            if url == TOKEN_URI:
                self.calls.append({"part": "token", "data": kwargs.get("data")})
                raise ConnectionError(f"Max retries exceeded: {TOKEN_URI}?assertion={kwargs['data']['assertion']}")
            return super().post(url, **kwargs)
    google = _setup(tmp_path, monkeypatch, Leaky())
    assert _run(google.argv, capsys, google) == (1, "", "token: ConnectionError\n")


@pytest.mark.parametrize("payload", [{"token_type": "Bearer"}, {"access_token": ""}, ["x"], ValueError("not JSON")])
def test_token_without_access_token_exits_1(tmp_path, monkeypatch, capsys, payload):
    google = _setup(tmp_path, monkeypatch, FakeGoogle(answers={"token": Resp(payload)}))
    assert _run(google.argv, capsys, google) == (1, "", "token: missing field access_token\n")


# --- parts: failures and empty answers ---

def test_windows_failure_drops_key_and_skips_its_events(tmp_path, monkeypatch, capsys):
    google = _setup(tmp_path, monkeypatch, FakeGoogle(fail={"windows": HTTPError(REPORT, 403)}))
    snap = _snap(capsys, google)
    assert snap["errors"] == {"windows": "HTTPError HTTP 403: User does not have sufficient permissions for this property.",
                              "events_windows": "no windows part"}
    assert "windows" not in snap["data"] and snap["data"]["daily"] == DAILY and snap["data"]["sources"]["7"] == SOURCES_7
    assert not {"windows-90", "events_windows", "events_windows-90"} & set(google.parts())


@pytest.mark.parametrize("failing, part", [("windows-90", "windows"), ("events_windows-90", "events_windows")])
def test_window_90_request_failure_drops_whole_part(tmp_path, monkeypatch, capsys, failing, part):
    """Windows 7 and 30 without window 90 would look like a whole snapshot, and the block would not take the
    previous one where the part is whole: when the part's second request fails, the whole part fails, as tops do."""
    google = _setup(tmp_path, monkeypatch, FakeGoogle(fail={failing: ReadTimeout()}))
    snap = _snap(capsys, google)
    errors = {"windows": "ReadTimeout", "events_windows": "no windows part"} if part == "windows" \
        else {"events_windows": "ReadTimeout"}
    assert snap["errors"] == errors
    if part == "windows":
        assert "windows" not in snap["data"]
    else:
        assert snap["data"]["windows"] == {w: {k: _without_events(m) for k, m in v.items()} for w, v in WINDOWS.items()}
    assert snap["data"]["sources"]["90"][0]["sessions"] == 200 and snap["data"]["daily"] == DAILY


def test_windows_and_previous_windows_are_back_to_back():
    """Each window is exactly N days up to end, the previous one the same N days right before it: window 90
    looks 180 days back. A window's cur/prev pair is always in one request, requests hold four ranges each."""
    end = date(2026, 10, 18)
    ranges = ga.window_ranges(end)
    assert set(ranges) == {f"{kind}{w}" for w in blocks.WINDOWS for kind in ("cur", "prev")}
    for w in blocks.WINDOWS:
        (cur_start, cur_end), (prev_start, prev_end) = ranges[f"cur{w}"], ranges[f"prev{w}"]
        assert cur_end == end and (cur_end - cur_start).days + 1 == int(w) == (prev_end - prev_start).days + 1
        assert prev_end == cur_start - timedelta(days=1), w
    assert ranges["prev90"][0] == end - timedelta(days=179)
    groups = ga.range_groups(list(ranges))
    assert all(len(g) <= 4 for g in groups) and sorted(sum(groups, [])) == sorted(ranges)
    assert all(any({f"cur{w}", f"prev{w}"} <= set(g) for g in groups) for w in blocks.WINDOWS)


def test_daily_failure_drops_key_and_skips_its_events(tmp_path, monkeypatch, capsys):
    google = _setup(tmp_path, monkeypatch, FakeGoogle(fail={"daily": ReadTimeout()}))
    snap = _snap(capsys, google)
    assert snap["errors"] == {"daily": "ReadTimeout", "events_daily": "no daily part"}
    # first_day comes from the same request: it is absent, not null ("no rows at all" would be untrue)
    assert "daily" not in snap["data"] and "first_day" not in snap["data"] and snap["data"]["windows"] == WINDOWS
    assert google.parts() == CALL_ORDER[:-1]


def test_events_failure_leaves_base_without_events_key(tmp_path, monkeypatch, capsys):
    google = _setup(tmp_path, monkeypatch, FakeGoogle(fail={"events_windows": ReadTimeout(),
                                                            "events_daily": HTTPError(REPORT, 429, "quota")}))
    snap = _snap(capsys, google)
    assert snap["errors"] == {"events_windows": "ReadTimeout", "events_daily": "HTTPError HTTP 429: quota"}
    assert snap["data"]["windows"] == {size: {kind: _without_events(m) for kind, m in w.items()}
                                       for size, w in WINDOWS.items()}
    assert snap["data"]["daily"] == {day: _without_events(m) for day, m in DAILY.items()}


@pytest.mark.parametrize("failing, part", [("sources-30", "sources"), ("sources-7", "sources"),
                                           ("sources-90", "sources"), ("pages-30", "pages"), ("pages-90", "pages")])
def test_top_failure_drops_whole_part(tmp_path, monkeypatch, capsys, failing, part):
    google = _setup(tmp_path, monkeypatch, FakeGoogle(fail={failing: ConnectionError()}))
    snap = _snap(capsys, google)
    assert snap["errors"] == {part: "ConnectionError"} and part not in snap["data"]
    assert snap["data"]["windows"] == WINDOWS and snap["data"]["daily"] == DAILY


def test_exit_1_when_every_part_fails(tmp_path, monkeypatch, capsys):
    fail = {part: ReadTimeout() for part in CALL_ORDER[1:]}
    google = _setup(tmp_path, monkeypatch, FakeGoogle(fail=fail))
    code, out, err = _run(google.argv, capsys, google)
    assert (code, out) == (1, "")
    assert err.strip() == ("windows: ReadTimeout; events_windows: no windows part; sources: ReadTimeout; "
                           "pages: ReadTimeout; daily: ReadTimeout; events_daily: no daily part")


def test_empty_answers_are_zeros_not_gaps(tmp_path, monkeypatch, capsys):
    # no data for the period: GA4 sends only metadata, no headers and no rows
    empty = _fixture("empty")
    google = _setup(tmp_path, monkeypatch, FakeGoogle(answers={part: empty for part in CALL_ORDER[1:]}))
    snap = _snap(capsys, google)
    zero = _m(0, 0, 0, 0, 0, 0)
    assert snap["errors"] == {}
    assert snap["data"]["windows"] == {w: {"cur": zero, "prev": zero} for w in blocks.WINDOWS}
    assert snap["data"]["daily"] == {day: zero for day in _days(DAILY_START, 95)}
    assert snap["data"]["first_day"] is None                        # not a single row in 210 days
    assert snap["data"]["sources"] == snap["data"]["pages"] == {w: [] for w in blocks.WINDOWS}


def _daily_from(day: str) -> dict:
    """The daily answer of a property whose data starts on day (YYYYMMDD): no rows at all before it."""
    payload = _fixture("daily")
    payload["rows"] = [row for row in payload["rows"] if row["dimensionValues"][0]["value"] > day]
    payload["rows"].append({"dimensionValues": [{"value": day}],
                            "metricValues": [{"value": v} for v in ("3", "3", "3", "1", "5")]})
    payload["rowCount"] = len(payload["rows"])
    return payload


def test_young_property_prev_90_is_zeros_and_change_unknown(tmp_path, monkeypatch, capsys):
    """GA4 data exactly from the start of window 90 (21 Jul): the answer has no prev90 row for the previous 90
    days, that is zeros, not a failure. Window 90 is full, its number as is; the 90-day change is unknown
    (None), not +∞ and not the number of window 30. Windows 7 and 30 and their previous ones lie after 21 Jul
    whole, they have a change."""
    windows90 = _fixture("windows-90")
    windows90["rows"] = [row for row in windows90["rows"] if row["dimensionValues"][0]["value"] == "cur90"]
    windows90["rowCount"] = 1
    events90 = _fixture("events_windows-90")
    events90["rows"] = [row for row in events90["rows"] if row["dimensionValues"][1]["value"] == "cur90"]
    google = _setup(tmp_path, monkeypatch, FakeGoogle(answers={"windows-90": windows90, "events_windows-90": events90,
                                                               "daily": _daily_from("20260721")}))
    snap = _snap(capsys, google)
    assert snap["errors"] == {} and snap["data"]["windows"]["90"] == {"cur": WINDOWS["90"]["cur"],
                                                                      "prev": _m(0, 0, 0, 0, 0, 0)}
    assert snap["data"]["first_day"] == "2026-07-21"
    block = _site(tmp_path, snap)
    kpi = {k["key"]: k for k in block["kpi"]["90"]}
    assert (kpi["users"]["value"], kpi["users"]["prev"], kpi["users"]["change"]) == (300, None, None)
    assert (kpi["engagement"]["value"], kpi["engagement"]["prev"], kpi["engagement"]["change"]) == (
        round(180 / 420, 4), None, None)
    assert kpi[f"event:{EVENT}"]["value"] == 20 and kpi[f"event:{EVENT}"]["change"] is None
    assert {k["key"]: k for k in block["kpi"]["30"]}["users"]["change"] == round(120 / 98 - 1, 4)
    assert block["notes"] == ["no change for 90 days: GA4 data starts 21 Jul, the previous window is incomplete"]


def test_property_younger_than_window_has_no_window_numbers(tmp_path, monkeypatch, capsys):
    """GA4 data from 1 Aug: window 90 [21 Jul, 18 Oct] starts earlier, its total would cover 79 days under a
    90-day label. Every tile of window 90 is "—" (None) with a hint, the sources and pages of window 90 are
    None, days of the series before 1 Aug are gaps, not the collector's zeros. Windows 7 and 30 as they are."""
    google = _setup(tmp_path, monkeypatch, FakeGoogle(answers={"daily": _daily_from("20260801")}))
    snap = _snap(capsys, google)
    assert snap["data"]["first_day"] == "2026-08-01"
    block = _site(tmp_path, snap)
    assert all((k["value"], k["prev"], k["change"], k["hint"])
               == (None, None, None, "GA4 data starts 1 Aug, the window is longer") for k in block["kpi"]["90"])
    assert block["sources"]["90"] is None and block["pages"]["90"] is None
    assert {k["key"]: k for k in block["kpi"]["30"]}["users"]["value"] == WINDOWS["30"]["cur"]["users"]
    assert block["sources"]["30"] and block["pages"]["30"]
    assert all((v is None) == (d < "2026-08-01") for d, v in block["series"]["users"])
    assert block["notes"] == ["no totals, sources and pages for 90 days: GA4 data starts 1 Aug, the window is longer"]


@pytest.mark.parametrize("first, cut, short, notes", [
    # 120 days: prev90 [22 Apr, 20 Jul] has data only for its last 30 days
    ("20260620", [], ["90"], ["no change for 90 days: GA4 data starts 20 Jun, the previous window is incomplete"]),
    # a day after the start of prev90: already incomplete
    ("20260423", [], ["90"], ["no change for 90 days: GA4 data starts 23 Apr, the previous window is incomplete"]),
    ("20260422", [], [], []),          # exactly from the start of prev90: the window is full
    # window 90 itself [21 Jul, 18 Oct] starts before 15 Sep: no number; prev30 [20 Aug, 18 Sep] is incomplete
    ("20260915", ["90"], ["30"], ["no totals, sources and pages for 90 days: GA4 data starts 15 Sep, "
                                  "the window is longer",
                                  "no change for 30 days: GA4 data starts 15 Sep, the previous window is incomplete"]),
    ("20261010", ["30", "90"], ["7"], ["no totals, sources and pages for 30 and 90 days: GA4 data starts "
                                       "10 Oct, the windows are longer",
                                       "no change for 7 days: GA4 data starts 10 Oct, the previous window is incomplete"]),
])
def test_prev_window_started_before_data_gives_no_change(tmp_path, monkeypatch, capsys, first, cut, short, notes):
    """A property younger than 180 days: prev90 in GA4 is incomplete, the sum over its first days is zero, and
    the change would be inflated (+200% for a 120-day-old property with flat traffic). Such a window has no
    prev and change, with a note; its number (cur) stays. A window that itself starts before the data is "—"
    with a hint on every tile, without sources and pages. The other windows stay as they are."""
    google = _setup(tmp_path, monkeypatch, FakeGoogle(answers={"daily": _daily_from(first)}))
    snap = _snap(capsys, google)
    day = f"{first[:4]}-{first[4:6]}-{first[6:]}"
    assert snap["data"]["first_day"] == day
    block = _site(tmp_path, snap)
    for w in blocks.WINDOWS:
        users = {k["key"]: k for k in block["kpi"][w]}["users"]
        cur, prev = WINDOWS[w]["cur"]["users"], WINDOWS[w]["prev"]["users"]
        expected = (None, None, None) if w in cut else (cur, None, None) if w in short else (
            cur, prev, round(cur / prev - 1, 4))
        assert (users["value"], users["prev"], users["change"]) == expected, w
        assert all(k["change"] is None and k["prev"] is None for k in block["kpi"][w]) == (w in cut + short), w
        assert (block["sources"][w] is None and block["pages"][w] is None) == (w in cut), w
    assert block["notes"] == notes


def test_missing_window_row_is_zeros(tmp_path, monkeypatch, capsys):
    windows = _fixture("windows")
    windows["rows"] = [row for row in windows["rows"] if row["dimensionValues"][0]["value"] != "prev7"]
    windows["rowCount"] = 3
    google = _setup(tmp_path, monkeypatch, FakeGoogle(answers={"windows": windows}))
    snap = _snap(capsys, google)
    assert snap["data"]["windows"]["7"]["prev"] == _m(0, 0, 0, 0, 0, 0)
    assert snap["data"]["windows"]["7"]["cur"] == WINDOWS["7"]["cur"] and snap["errors"] == {}


def test_events_other_than_requested_are_ignored(tmp_path, monkeypatch, capsys):
    # the eventName filter works on GA4's side; if it fails, other events still do not get counted
    events = _fixture("events_windows")
    events["rows"].append({"dimensionValues": [{"value": "page_view"}, {"value": "cur7"}],
                           "metricValues": [{"value": "500"}]})
    daily = _fixture("events_daily")
    daily["rows"].append({"dimensionValues": [{"value": "20261018"}, {"value": "click"}],
                          "metricValues": [{"value": "7"}]})
    daily["rowCount"] = 3
    google = _setup(tmp_path, monkeypatch, FakeGoogle(answers={"events_windows": events, "events_daily": daily}))
    snap = _snap(capsys, google)
    assert snap["data"]["windows"]["7"]["cur"]["events"] == {EVENT: 3}
    assert snap["data"]["daily"]["2026-10-18"]["events"] == {EVENT: 2}


@pytest.mark.parametrize("argv", [[], ["--days", "400"]])
def test_every_report_excludes_dev_hosts(tmp_path, monkeypatch, capsys, argv):
    """The GA4 tag also fires during local development of the site: every report, history too, drops
    localhost and 127.0.0.1 with a hostName filter (an exclusion: former site addresses stay)."""
    answers = {"daily": _fixture("empty"), "events_daily": _fixture("empty")} if argv else {}
    google = _setup(tmp_path, monkeypatch, FakeGoogle(answers=answers))
    _snap(capsys, google, argv)
    reports = google.calls[1:]
    assert [c["part"] for c in reports] == CALL_ORDER[1:]
    for call in reports:
        f = call["json"]["dimensionFilter"]
        assert f == SITE_FILTER or f == EVENT_FILTER, call["part"]


def test_no_events_flag_skips_event_parts_without_errors(tmp_path, monkeypatch, capsys):
    """No --events: the event parts are not requested, GA4 answers 400 to an empty inListFilter. Windows and
    days have events = {}, errors is empty, the section has no event tiles and no note."""
    google = _setup(tmp_path, monkeypatch, FakeGoogle(), events=())
    snap = _snap(capsys, google)
    assert snap["errors"] == {} and snap["data"]["events"] == []
    assert google.parts() == [p for p in CALL_ORDER if not p.startswith("events_")]
    assert all(m["events"] == {} for w in snap["data"]["windows"].values() for m in w.values())
    assert all(day["events"] == {} for day in snap["data"]["daily"].values())
    block = _site(tmp_path, snap)
    assert [k["key"] for k in block["kpi"]["7"]] == ["users", "new_users", "sessions", "engagement", "page_views"]
    assert block["notes"] == []


def test_no_events_flag_base_failure_is_not_an_events_error(tmp_path, monkeypatch, capsys):
    google = _setup(tmp_path, monkeypatch, FakeGoogle(fail={"windows": ReadTimeout()}), events=())
    assert _snap(capsys, google)["errors"] == {"windows": "ReadTimeout"}
    # no part at all: exit 1, though the event parts are not in errors
    google = _setup(tmp_path, monkeypatch, FakeGoogle(fail={part: ReadTimeout() for part in CALL_ORDER[1:]}),
                    events=())
    code, out, err = _run(google.argv, capsys, google)
    assert (code, out) == (1, "")
    assert err.strip() == "windows: ReadTimeout; sources: ReadTimeout; pages: ReadTimeout; daily: ReadTimeout"


def test_several_events_are_counted_separately(tmp_path, monkeypatch, capsys):
    """--events "sign_up, lead,sign_up,": spaces and empty pieces are skipped, a repeat counts once; both events
    are in the GA4 filter, in the snapshot list and in the counters of windows and days (no row in the answer — 0)."""
    events = _fixture("events_windows")
    events["rows"].append({"dimensionValues": [{"value": "lead"}, {"value": "cur7"}],
                           "metricValues": [{"value": "2"}]})
    google = _setup(tmp_path, monkeypatch, FakeGoogle(answers={"events_windows": events}), events=())
    snap = _snap(capsys, google, ["--events", " sign_up, lead,sign_up,"])
    assert snap["data"]["events"] == [EVENT, "lead"]
    assert google.of("events_windows")["json"]["dimensionFilter"] == _event_filter(EVENT, "lead")
    assert google.of("events_daily")["json"]["dimensionFilter"] == _event_filter(EVENT, "lead")
    assert snap["data"]["windows"]["7"]["cur"]["events"] == {EVENT: 3, "lead": 2}
    assert snap["data"]["windows"]["7"]["prev"]["events"] == {EVENT: 0, "lead": 0}
    assert snap["data"]["windows"]["90"]["cur"]["events"] == {EVENT: 20, "lead": 0}      # no lead in the second request
    assert google.of("events_windows-90")["json"]["dimensionFilter"] == _event_filter(EVENT, "lead")
    assert snap["data"]["daily"]["2026-10-18"]["events"] == {EVENT: 2, "lead": 0}


def _break(name: str, fn) -> dict:
    payload = _fixture(name)
    fn(payload)
    return payload


@pytest.mark.parametrize("part, payload, error", [
    ("windows", _break("windows", lambda p: p["metricHeaders"].pop(3)), "missing column engagedSessions"),
    ("windows", _break("windows", lambda p: p.update(dimensionHeaders=[])), "missing column dateRange"),
    ("windows", _break("windows", lambda p: p["rows"][0]["metricValues"][2].update(value="12.5")),
     "not an integer in column sessions"),
    ("windows", _break("windows", lambda p: p["rows"][0]["metricValues"][0].pop("value")),
     "not an integer in column totalUsers"),
    ("windows", _break("windows", lambda p: p["rows"][1]["dimensionValues"][0].update(value="date_range_1")),
     "row outside the requested windows"),
    ("windows", _break("windows", lambda p: p["rows"][1]["metricValues"].pop()), "row shorter than the header"),
    ("windows", _break("windows", lambda p: p.update(rows={"cur7": 1})), "missing field rows"),
    ("windows", ["not an object"], "answer is not an object"),
    ("daily", _break("daily", lambda p: p["rows"][0]["dimensionValues"][0].update(value="2026-10-12")),
     "day not in YYYYMMDD format"),
    ("daily", _break("daily", lambda p: p["rows"][0]["dimensionValues"][0].update(value="20261019")),
     "day outside the requested range"),
    ("daily", _break("daily", lambda p: p["rows"][0]["dimensionValues"][0].update(value="20261332")),
     "day not in YYYYMMDD format"),
    ("daily", _break("daily", lambda p: p.update(rowCount=500)), "answer cut: 6 of 500 rows"),
    ("daily", _break("daily", lambda p: p["rows"][0]["dimensionValues"][0].update(value="20260322")),
     "day outside the requested range"),                                     # a day before the 210 days requested
    ("daily", _break("daily", lambda p: p["rows"][0]["dimensionValues"][0].update(value=20261012)),
     "not a string in column date"),
])
def test_unexpected_answer_fails_its_part_not_silent_zero(tmp_path, monkeypatch, capsys, part, payload, error):
    google = _setup(tmp_path, monkeypatch, FakeGoogle(answers={part: payload}))
    snap = _snap(capsys, google)
    events = f"events_{part}"
    assert snap["errors"] == {part: error, events: f"no {part} part"} and part not in snap["data"]


def test_time_zone_comes_from_first_successful_answer(tmp_path, monkeypatch, capsys):
    sources = _fixture("sources-7")
    sources["metadata"] = {"currencyCode": "USD", "timeZone": "Europe/Berlin"}
    google = _setup(tmp_path, monkeypatch, FakeGoogle(fail={"windows": ReadTimeout()}, answers={"sources-7": sources}))
    assert _snap(capsys, google)["data"]["time_zone"] == "Europe/Berlin"


def test_time_zone_is_null_without_metadata(tmp_path, monkeypatch, capsys):
    answers = {}
    for part in CALL_ORDER[1:]:
        answers[part] = _fixture(part)
        del answers[part]["metadata"]
    google = _setup(tmp_path, monkeypatch, FakeGoogle(answers=answers))
    snap = _snap(capsys, google)
    assert snap["data"]["time_zone"] is None and snap["errors"] == {}


def test_pages_drop_query_and_cap_length_sources_are_sorted(tmp_path, monkeypatch, capsys):
    pages = _fixture("pages-7")
    for row, path in zip(pages["rows"], ["/?utm_source=x&email=someone", "/pricing#plans", "/" + "a" * 300]):
        row["dimensionValues"][0]["value"] = path
    sources = _fixture("sources-7")
    sources["rows"].reverse()                                    # the answer is out of order: we sort it ourselves
    sources["rows"][0]["dimensionValues"][0]["value"] = "s" * 150
    google = _setup(tmp_path, monkeypatch, FakeGoogle(answers={"pages-7": pages, "sources-7": sources}))
    data = _snap(capsys, google)["data"]
    assert [p["path"] for p in data["pages"]["7"]] == ["/", "/pricing", "/" + "a" * 199]
    assert "someone" not in json.dumps(data)
    assert [s["sessions"] for s in data["sources"]["7"]] == [25, 10, 6, 4]
    assert data["sources"]["7"][-1]["source"] == "s" * 100


# --- secrets in error texts ---

LONG_ACCESS = "tok-A" + "q" * 200                # ≥ 200 characters, matches no secret_scan pattern


@pytest.mark.parametrize("pad", [0, 150, 170, 176])      # after the cut at 200, 180, 30, 10 or 4 secret characters stay
def test_long_token_quoted_in_error_is_cut_by_prefix(tmp_path, monkeypatch, capsys, pad):
    google = _setup(tmp_path, monkeypatch, FakeGoogle(
        answers={"token": {"access_token": LONG_ACCESS}},
        fail={"windows": HTTPError(REPORT, 401, "a" * pad + LONG_ACCESS)}))
    code, out, err = _run(google.argv, capsys, google, extra=[LONG_ACCESS[:16]])
    assert code == 0 and json.loads(out)["errors"]["windows"] == "HTTPError HTTP 401: " + "a" * pad + "***"
    assert "qqqq" not in out + err


def test_long_token_never_reaches_stderr(tmp_path, monkeypatch, capsys):
    fail = {part: HTTPError(REPORT, 401, f"bad {LONG_ACCESS}") for part in CALL_ORDER[1:]}
    google = _setup(tmp_path, monkeypatch, FakeGoogle(answers={"token": {"access_token": LONG_ACCESS}}, fail=fail))
    code, out, err = _run(google.argv, capsys, google, extra=[LONG_ACCESS[:16]])
    assert (code, out) == (1, "") and "qqqq" not in err and err.count("HTTPError HTTP 401: bad ***") == 4


def test_jwt_quoted_in_error_is_redacted(tmp_path, monkeypatch, capsys):
    class Echo(FakeGoogle):
        def post(self, url, **kwargs):
            resp = super().post(url, **kwargs)
            if url != TOKEN_URI and part_of(kwargs["json"]) == "windows":
                raise HTTPError(REPORT, 400, "bad " + self.of("token")["data"]["assertion"])
            return resp
    google = _setup(tmp_path, monkeypatch, Echo())
    code, out, _ = _run(google.argv, capsys, google)
    assert code == 0 and json.loads(out)["errors"]["windows"] == "HTTPError HTTP 400: bad ***"


# --- timing ---

def test_request_timeout_shrinks_to_what_is_left_of_budget(tmp_path, monkeypatch, capsys):
    # token, windows, windows-90 and events_windows start at 0, 37, 74 and 111 s: the fourth gets 9 s of 120;
    # by events_windows-90 (148 s) the budget is spent: window events fail whole, though their first request passed
    google = _setup(tmp_path, monkeypatch, FakeGoogle(clock=Clock(), tick=37))
    snap = _snap(capsys, google)
    assert [c["timeout"] for c in google.calls] == [20, 20, 20, 9]
    assert google.parts() == CALL_ORDER[:4]
    assert snap["errors"] == {"events_windows": NO_TIME, "sources": NO_TIME, "pages": NO_TIME, "daily": NO_TIME,
                              "events_daily": "no daily part"}
    assert snap["data"]["windows"] == {w: {k: _without_events(m) for k, m in v.items()} for w, v in WINDOWS.items()}
    budget = ga.Budget(120)                                  # the same fake clock
    google.clock.now += 119.5
    assert budget.timeout(ga.TIMEOUT) == 1                   # never less than a second


def test_budget_and_request_timeout_fit_job_limit():
    # a request started in the last second of the budget runs up to ≈ 2 × TIMEOUT (connect and read separately);
    # the runner kills the collector after the job limit plus a margin for the interpreter start
    job = jobs.BY_KEY["ga4"]
    assert ga.BUDGET + 2 * ga.TIMEOUT <= job.timeout and run.GRACE > 0
    assert ga.NO_TIME == NO_TIME and (job.script, job.source, job.plan) == ("ga4.py", "site", "site")
    assert [j.key for j in jobs.JOBS if j.plan == "site"] == ["ga4"]


def test_collector_windows_are_page_windows():
    """The collector imports no package, so it has its own windows, and they must match the page windows."""
    assert ga.SIZES == blocks.WINDOWS


# --- arguments ---

@pytest.mark.parametrize("argv", [
    [],
    ["--property", PROPERTY],
    ["--creds", "key.json"],
    ["--creds", "", "--property", PROPERTY],
])
def test_required_flags_exit_2_with_usage(tmp_path, monkeypatch, capsys, argv):
    """The key and the property have no defaults: without them, exit 2 and usage, not a single request."""
    google = _setup(tmp_path, monkeypatch, FakeGoogle())
    code, out, err = _run(argv, capsys, google)
    assert (code, out) == (2, "") and err.startswith("usage: ga4.py") and google.calls == []


@pytest.mark.parametrize("argv", [
    ["daily"], ["--days"], ["--days", "0"], ["--days", "401"], ["--days", "x"], ["--days", "-1"], ["--days="],
    ["--days", "٣٥"], ["--property", "abc"], ["--property", ""], ["--property=12345678a"], ["--property", "١٢٣"],
    ["--property", "properties/123"], ["--foo", "1"], ["--creds"], ["--prop", "123"],
    ["--utc-offset", "15"], ["--utc-offset", "-13"], ["--utc-offset", "x"], ["--utc-offset", "nan"],
    ["--utc-offset", "5,5"], ["--utc-offset", "٧"],
    ["--events", "sign-up"], ["--events", "1st_visit"], ["--events", "a" * 41], ["--events", "<b>x</b>"],
    ["--events", ",".join(f"e{i}" for i in range(11))],
])
def test_bad_arguments_exit_2_with_usage_without_requests(tmp_path, monkeypatch, capsys, argv):
    google = _setup(tmp_path, monkeypatch, FakeGoogle())
    code, out, err = _run([*google.argv, *argv], capsys, google)
    assert (code, out) == (2, "") and err.startswith("usage: ga4.py") and google.calls == []


def test_help_lists_every_flag(capsys):
    assert ga.main(["--help"]) == 0
    out = capsys.readouterr().out
    for flag in ("--creds", "--property", "--utc-offset", "--events", "--days"):
        assert flag in out, flag


def test_arguments_take_both_forms_and_change_the_request(tmp_path, monkeypatch, capsys):
    google = _setup(tmp_path, monkeypatch, FakeGoogle(answers={"daily": _fixture("empty"),
                                                               "events_daily": _fixture("empty")}))
    creds = tmp_path / "other.json"
    creds.write_text(json.dumps(_creds()), encoding="utf-8")
    code, out, err = _run([f"--creds={creds}", "--property=987", "--days", "400", "--utc-offset=7",
                           "--events=sign_up"], capsys, google)
    assert (code, err) == (0, "")
    data = json.loads(out)["data"]
    assert data["property"] == "987" and len(data["daily"]) == 400
    assert min(data["daily"]) == (date.fromisoformat(END) - timedelta(days=399)).isoformat()
    # --days deeper than 210 days: days are requested for exactly --days
    assert google.of("daily")["json"]["dateRanges"] == [{"startDate": min(data["daily"]), "endDate": END}]
    assert all(c["url"] == REPORT.replace(PROPERTY, "987") for c in google.calls[1:])
    assert google.of("windows")["json"]["dateRanges"] == WINDOW_RANGES      # windows do not depend on --days


def test_one_day(tmp_path, monkeypatch, capsys):
    google = _setup(tmp_path, monkeypatch, FakeGoogle(answers={"daily": _fixture("empty"),
                                                               "events_daily": _fixture("empty")}))
    snap = _snap(capsys, google, ["--days", "1"])
    assert snap["data"]["daily"] == {END: _m(0, 0, 0, 0, 0, 0)} and snap["data"]["first_day"] is None
    # one day is kept, but 210 days are requested for first_day; events by day only for the kept days
    assert google.of("daily")["json"]["dateRanges"] == [{"startDate": DAILY_SINCE, "endDate": END}]
    assert google.of("events_daily")["json"]["dateRanges"] == [{"startDate": END, "endDate": END}]


def test_runner_arguments_are_accepted(tmp_path, monkeypatch, capsys):
    """Exactly what the runner builds from [sources.site] (socialdash/jobs.py), plus `run.py one ga4 --days 400`."""
    from conftest import make_config
    config = make_config(tmp_path, {"site": {"property": PROPERTY, "events": [EVENT, "lead"]}})
    google = _setup(tmp_path, monkeypatch, FakeGoogle(answers={"daily": _fixture("empty"),
                                                               "events_daily": _fixture("empty")}))
    config.secrets_dir.mkdir(parents=True)
    config.secret("ga4.json").write_text(json.dumps(_creds()), encoding="utf-8")
    google.argv = jobs.args(jobs.BY_KEY["ga4"], config)
    snap = _snap(capsys, google, ["--days", "400"])
    assert (snap["data"]["property"], snap["data"]["end"], snap["data"]["events"]) == (PROPERTY, END, [EVENT, "lead"])
    assert len(snap["data"]["daily"]) == 400


def test_runs_as_a_plain_script(tmp_path):
    """A person runs the collector without the runner: no flags — usage and exit 2; no key — exit 1 and the
    reason as the last line of stderr; stdout is empty."""
    script = str(COLLECTORS / "ga4.py")
    env_run = dict(capture_output=True, text=True, encoding="utf-8", timeout=60, cwd=tmp_path)
    proc = subprocess.run([sys.executable, script], **env_run)
    assert (proc.returncode, proc.stdout) == (2, "") and proc.stderr.startswith("usage: ga4.py")
    proc = subprocess.run([sys.executable, script, "--creds", str(tmp_path / "missing.json"), "--property", "1"],
                          **env_run)
    assert (proc.returncode, proc.stdout) == (1, "")
    assert proc.stderr.strip().splitlines()[-1] in ("creds: FileNotFoundError", ga.NO_REQUESTS)


# --- the seam with the render: the collector's snapshot as is -> the "Site" section (socialdash/blocks/site.py) ---

def _site(tmp_path, snap: dict) -> dict:
    """A snapshot as one line of data/ga4.jsonl -> data.site through strict JSON, as in data.json.
    The site address comes from the test settings (https://example.com)."""
    data_dir = tmp_path / "site-data"
    data_dir.mkdir()
    (data_dir / "ga4.jsonl").write_text(json.dumps(snap, ensure_ascii=False) + "\n", encoding="utf-8")
    return json.loads(json.dumps(site.section(make_ctx(data_dir)), ensure_ascii=False, allow_nan=False))


def test_snapshot_feeds_site_block(tmp_path, monkeypatch, capsys):
    """The block reads exactly what the collector writes: tiles per window from windows, series from daily, tops
    from sources/pages."""
    snap = _snap(capsys, _setup(tmp_path, monkeypatch, FakeGoogle()))
    block = _site(tmp_path, snap)
    assert (block["end"], block["notes"]) == (END, [])
    for w in blocks.WINDOWS:
        cur, prev = WINDOWS[w]["cur"], WINDOWS[w]["prev"]
        kpi = {k["key"]: k for k in block["kpi"][w]}
        assert list(kpi) == ["users", "new_users", "sessions", "engagement", "page_views", f"event:{EVENT}"]
        for key, c, p in [*((key, cur[key], prev[key]) for key in ("users", "new_users", "sessions", "page_views")),
                          (f"event:{EVENT}", cur["events"][EVENT], prev["events"][EVENT])]:
            change = round(c / p - 1, 4) if p > 0 else None
            assert (kpi[key]["value"], kpi[key]["prev"], kpi[key]["change"]) == (c, p, change), (w, key)
        share, before = (round(m["engaged_sessions"] / m["sessions"], 4) for m in (cur, prev))
        assert (kpi["engagement"]["value"], kpi["engagement"]["prev"]) == (share, before)
        assert kpi["engagement"]["change"] == round(share - before, 4)
        top = snap["data"]["sources"][w][:7]
        assert [(s["label"], s["sessions"]) for s in block["sources"][w]] == [
            (f"{s['source']} / {s['medium']}", s["sessions"]) for s in top]
        assert [s["share"] for s in block["sources"][w]] == [round(s["sessions"] / cur["sessions"], 4) for s in top]
        assert [(p["path"], p["views"], p["users"]) for p in block["pages"][w]] == [
            (p["path"], p["views"], p["users"]) for p in snap["data"]["pages"][w][:7]]
    days = _days("2026-07-21", blocks.SPARK_DAYS)            # 90 days up to end, from the very first snapshot
    assert block["series"]["users"] == [[d, DAILY[d]["users"]] for d in days]
    assert block["series"]["sessions"] == [[d, DAILY[d]["sessions"]] for d in days]
    assert block["pages"]["7"][1]["url"] == "https://example.com/pricing"


def test_failed_parts_reach_site_block_as_gaps_not_zeros(tmp_path, monkeypatch, capsys):
    """Failed collector parts reach the section as "unknown" and a note, without the error text."""
    google = FakeGoogle(fail={"events_windows": ReadTimeout(), "pages-30": HTTPError(REPORT, 429, "quota")})
    snap = _snap(capsys, _setup(tmp_path, monkeypatch, google))
    assert set(snap["errors"]) == {"events_windows", "pages"}
    block = _site(tmp_path, snap)
    kpi = {k["key"]: k for k in block["kpi"]["7"]}
    assert kpi["users"]["value"] == WINDOWS["7"]["cur"]["users"]
    assert (kpi[f"event:{EVENT}"]["value"], kpi[f"event:{EVENT}"]["change"]) == (None, None)   # not 0
    assert block["pages"] == {w: None for w in blocks.WINDOWS} and block["sources"]["7"][0]["sessions"] == 25
    [note] = block["notes"]
    assert "events for 7, 30 and 90 days" in note and "pages" in note
    assert "quota" not in json.dumps(block, ensure_ascii=False) and "ReadTimeout" not in note


# --- reference and dependencies ---

def test_collector_carries_reference_snippet_verbatim():
    snippet = (COLLECTORS / "common_snippet.md").read_text(encoding="utf-8")
    [code] = re.findall(r"```python\n(.*?)```", snippet, flags=re.S)
    source = (COLLECTORS / "ga4.py").read_text(encoding="utf-8")
    assert "def scrub_error" in code and "def emit" in code and code in source
    # redact and its constants are verbatim from the reference too (the second block, "python redact")
    [redact] = re.findall(r"```python redact\n(.*?)```", snippet, flags=re.S)
    assert "def redact" in redact and "SECRET_HEAD = " in redact and redact in source
    assert source.count("def redact") == 1 and source.count("SECRET_HEAD = ") == 1


def test_collector_uses_stdlib_crypto_only():
    source = (COLLECTORS / "ga4.py").read_text(encoding="utf-8")
    imports = re.findall(r"^\s*(?:import|from)\s+([\w.]+)", source, flags=re.M)
    assert set(imports) == {"argparse", "base64", "hashlib", "json", "os", "re", "sys", "time", "datetime",
                            "requests"}
    assert f"{EDGE}BEGIN {PKCS8}" not in source              # the PEM header is not a literal
