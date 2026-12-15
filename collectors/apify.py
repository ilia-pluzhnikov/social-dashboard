"""Apify: how much of the account's monthly limit is spent; dashboard collector.

    python collectors/apify.py --creds secrets/apify.json

One GET /v2/users/me/limits: it starts no actors and spends no money. The --creds file is the same
JSON {"api_token": "<Apify token>"} as for linkedin.py. The token goes only in the
`Authorization: Bearer` header, never as a URL parameter.

A separate job, not part of linkedin.py: when the account runs out of money, the scrape fails
with 402 and there is no LinkedIn snapshot, and that is exactly when the usage figure is needed.

    -> source "apify", data = {"main": {"used_usd", "limit_usd", "cycle_start", "cycle_end"}}:
    spent and the limit for the billing cycle, the cycle bounds (ISO UTC, as Apify returns them; the
    cycle is not a calendar month). The rest of the response is dropped.

No creds, a failed request or a response without the amount and the limit -> exit 1, the reason on
stderr (scrub_error, token cleaned out): no snapshot without its only part. No cycle bound ->
errors["cycle"], the snapshot is valid. The requests timeout (10, 20) fits the job's limit with room
to spare (socialdash/jobs.py).
"""
import argparse
import json
import os
import sys
from datetime import datetime, timezone

URL = "https://api.apify.com/v2/users/me/limits"
TIMEOUT = (10, 20)              # connect, read
PART = "main"                   # data key: the snapshot format leaves room for a second account
USD_FIELDS = (("current", "monthlyUsageUsd", "used_usd"), ("limits", "maxMonthlyUsageUsd", "limit_usd"))   # part, field -> key
CYCLE_FIELDS = (("startAt", "cycle_start"), ("endAt", "cycle_end"))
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
    """Our own failure with a safe text (missing field, no creds): it may be printed."""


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


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _usd(value) -> int | float | None:
    """An amount of the response: a number as is; bool, string, null -> None."""
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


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


def collect(payload) -> tuple[dict, str | None]:
    """/users/me/limits response -> (snapshot part, text about the cycle bounds or None); no amount or limit -> Reported."""
    body = _dict(_dict(payload).get("data"))
    data = {key: _usd(_dict(body.get(part)).get(field)) for part, field, key in USD_FIELDS}
    no_usd = [field for _, field, key in USD_FIELDS if data[key] is None]
    if no_usd:
        raise Reported(_missing(no_usd))
    cycle = _dict(body.get("monthlyUsageCycle"))
    for field, key in CYCLE_FIELDS:
        stamp = cycle.get(field)
        data[key] = stamp if isinstance(stamp, str) and stamp else None
    no_cycle = [field for field, key in CYCLE_FIELDS if data[key] is None]
    return data, (_missing(no_cycle) if no_cycle else None)


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Run arguments; wrong ones -> SystemExit(2) with the usage hint (argparse)."""
    parser = argparse.ArgumentParser(prog="apify.py", description="Apify: how much of the monthly limit is spent.")
    parser.add_argument("--creds", required=True, help='JSON file {"api_token": "<Apify token>"}')
    return parser.parse_args(argv)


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
    token = None
    try:
        token = load_field(args.creds, "api_token")
        resp = _requests().get(URL, headers={"Authorization": f"Bearer {token}"}, timeout=TIMEOUT)
        resp.raise_for_status()
        part, no_cycle = collect(resp.json())
    except Exception as e:
        print(error_text(e, token), file=sys.stderr)
        return 1
    emit("apify", {PART: part}, {"cycle": no_cycle} if no_cycle else {})
    return 0


if __name__ == "__main__":
    sys.exit(main())
