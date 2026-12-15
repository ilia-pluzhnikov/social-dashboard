"""Custom metric: dashboard collector for one number from any of your services, without writing code.

A self-contained file, standard library only (urllib, subprocess): the metric works even where
requests is not installed. It imports none of its neighbours; scrub_error, emit and redact are
verbatim copies from collectors/common_snippet.md.

    python collectors/metric.py --key newsletter --url https://api.example.com/v1/stats --path data.subscribers
    python collectors/metric.py --key newsletter --url https://… --header Authorization --creds secrets/newsletter.txt
    SOCIALDASH_METRIC_URL=https://… python collectors/metric.py --key newsletter --url-from-env --path data.subscribers
    python collectors/metric.py --key stars --command '["python", "count.py"]' --cwd .

    -> source "metric-<key>", data = {"value": number}; errors is always empty: there is one part, so
    either the number is there or the run failed.

Where the number comes from:
- --url: GET, the response is JSON. --path is a dot-separated path to the number ("data.subscribers",
  "items.0.count"): a part of digits is an index in an array and a plain key in an object; an empty
  path means the response itself is the number. http:// only for localhost and 127.0.0.1: a key never
  crosses the network in plain text. Limits: SOCKET_TIMEOUT per socket operation and REQUEST_BUDGET
  for the whole request with redirects; a response over MAX_BYTES is not read.
- --url-from-env: the same, but the address comes from the environment variable URL_ENV
  (SOCIALDASH_METRIC_URL), with the same check. This is how the runner passes it: any user of the
  machine sees a process's command line (ps, /proc/<pid>/cmdline), only its owner sees the
  environment. --url stays for manual runs.
- --header NAME --creds FILE: the header value is the file's content (one line), e.g. "Bearer <key>"
  for Authorization. The header goes no further than the original address: a redirect to another host,
  port or scheme stops the request (urllib itself would forward the header anywhere); on the same one
  the header is added again.
- --command: a JSON list of arguments; run without a shell, in the --cwd folder (the runner passes the
  config's folder), within COMMAND_TIMEOUT. stdout is the number (spaces and newlines around it are
  fine). The command's stderr is not read at all: anything may be there, and only the exit code goes
  into an error. On Windows the command runs without a console window (NO_WINDOW): under Task Scheduler
  the runner works through pythonw.exe, without a console, and a console program (python.exe,
  curl.exe) would otherwise open its own window on every run.

The number is an int or a float, finite; a string with a number is fine ("42", "3.5"); "1 234" and
"1,5" are not: they do not tell which is the thousands separator and which the decimal mark.

Errors are the exception type, the HTTP code and the reason in our own words. Never the URL (your
address may hold a key: …?api_key=…), the host, the response body (the service may quote the key),
the command's stderr or the secret's value: every text goes through redact by the secret's start once
more.

Exit: 0, the snapshot is printed; 1, no number, the reason is the last line of stderr; 2, wrong arguments.
"""
import argparse
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from urllib.parse import urlsplit

SOURCE_PREFIX = "metric-"
URL_ENV = "SOCIALDASH_METRIC_URL"   # address for --url-from-env; same as METRIC_URL_ENV in socialdash/jobs.py
KEY_RE = re.compile(r"[a-z0-9_]{1,30}")                           # same as METRIC_KEY in socialdash/config.py
HEADER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9!#$%&'*+.^_`|~-]*")  # HTTP header name
# ASCII digits only: Python's \d also matches "١٢٣" and full-width digits, and the number on the
# page must not depend on the script the service printed it in
NUMBER_RE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
INT_RE = re.compile(r"[+-]?[0-9]+")
INDEX_RE = re.compile(r"[0-9]+")
LOCAL_HOSTS = ("localhost", "127.0.0.1")
SOCKET_TIMEOUT = 20             # seconds for the connection and for every socket read
REQUEST_BUDGET = 30             # seconds for the whole request: a server sending a byte at a time does not hold the run
COMMAND_TIMEOUT = 40            # seconds for the command; under the job limit (60 s) with time to name the reason
# Windows: the command without a console window (stdout still goes to the pipe); other OSes have no flags: 0
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
MAX_BYTES = 1024 * 1024         # 1 MiB: a larger response or output is not a number but a wrong address or command
CHUNK = 64 * 1024
MAX_REDIRECTS = 5
SECRET_MAX = 8192               # characters in the secret file: a header value, not something else
HEADERS = {"User-Agent": "social-dashboard/0.1", "Accept": "application/json"}   # a neutral client name
TOO_BIG = "the response is larger than 1 MiB"
URL_RULE = "expected an https://… address (http:// only for localhost and 127.0.0.1)"
KINDS = {dict: "an object", list: "an array", str: "a string", bool: "true/false", type(None): "null",
         int: "a number", float: "a number"}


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


class Reported(Exception):
    """Our own failure with a safe text (no key in the response, the command failed): it may be printed."""


def error_text(problem, secret: str | None) -> str:
    """Text for stderr. HTTPError: only the code, the response body may quote the key. URLError: only the
    reason's type, its text may hold the host. Anything else: scrub_error (the type). The secret is
    cleaned out in every case."""
    if isinstance(problem, Reported):
        text = str(problem)
    elif isinstance(problem, urllib.error.HTTPError):
        text = f"{type(problem).__name__} HTTP {problem.code}"
    elif isinstance(problem, urllib.error.URLError):
        reason = problem.reason
        text = f"{type(problem).__name__}: {type(reason).__name__}" if isinstance(reason, BaseException) \
            else type(problem).__name__
    else:
        text = scrub_error(problem)
    return redact(text, secret or "")


def _kind(value) -> str:
    """The type of a response value in words, for the reason of a refusal: the value itself stays out."""
    return KINDS.get(type(value), "a value of another type")


def to_number(value) -> int | float:
    """The number of a response or output: a finite int/float or a string with one. Otherwise Reported
    with the reason, without the value itself (a service's response may hold anything)."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise Reported(f"expected a number, got {_kind(value)}")
    if isinstance(value, str):
        text = value.strip()
        if not NUMBER_RE.fullmatch(text):
            raise Reported('a string without a number (allowed: "42" or "3.5", no spaces or commas inside)')
        try:
            value = int(text) if INT_RE.fullmatch(text) else float(text)
        except ValueError:          # over 4300 digits: the int() limit of Python 3.11+
            raise Reported("the number is too long") from None
    if isinstance(value, float) and not math.isfinite(value):
        raise Reported("not a finite number")
    try:
        float(value)                # an integer over 1e308 would become Infinity in the page's JSON
    except OverflowError:
        raise Reported("the number is out of range") from None
    return value


def dig(payload, path: str):
    """The value at a dot-separated path; an empty path is the whole response. A break -> Reported with
    the place of the break: the path parts come from your config, nothing from the response goes in."""
    value = payload
    walked: list[str] = []
    for part in path.split(".") if path else []:
        where = ".".join(walked) or "the response root"
        if isinstance(value, list):
            if not INDEX_RE.fullmatch(part):
                raise Reported(f'at {where}: an array, and "{part}" is not an element index')
            if int(part) >= len(value):
                raise Reported(f"at {where}: no element {part}, the array has {len(value)}")
            value = value[int(part)]
        elif isinstance(value, dict):
            if part not in value:
                raise Reported(f'at {where}: no key "{part}"')
            value = value[part]
        else:
            raise Reported(f"at {where}: {_kind(value)}, not an object or an array")
        walked.append(part)
    return value


def pick(payload, path: str) -> int | float:
    """The number at the path of parsed JSON."""
    value = dig(payload, path)
    try:
        return to_number(value)
    except Reported as e:
        raise Reported(f"{'at path ' + path if path else 'the response'}: {e}") from None


def url_allowed(url: str) -> bool:
    """https with a host; http only for localhost and 127.0.0.1 (same as url_allowed in socialdash/config.py)."""
    if not url or any(ch.isspace() for ch in url):
        return False
    try:
        parts = urlsplit(url)
        parts.port
    except ValueError:
        return False
    if not parts.hostname:
        return False
    return parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in LOCAL_HOSTS)


def _origin(url: str) -> tuple[str, str | None, int | None]:
    parts = urlsplit(url)
    return parts.scheme, parts.hostname, parts.port or {"http": 80, "https": 443}.get(parts.scheme)


def check_redirect(old: str, new: str, guarded: bool) -> None:
    """A redirect is allowed when the address passes the same rules as the original; with a secret header,
    also the same host, port and scheme. Otherwise Reported, before any request to the new address."""
    if not url_allowed(new):
        raise Reported("redirect to a non-https address: not followed")
    if guarded and _origin(new) != _origin(old):
        raise Reported("redirect to another host: the key header was not sent there, the request is stopped")


def read_secret(path: str) -> str:
    """The header value from a file: one line, stripped. An error names the file and the reason, never
    the value or the exception text."""
    name = os.path.basename(path)
    try:
        with open(path, encoding="utf-8-sig") as fh:     # -sig: Windows Notepad writes a BOM
            text = fh.read(SECRET_MAX + 1)
    except Exception as e:
        raise Reported(f"{name}: {type(e).__name__}") from None
    value = text.strip()
    if not value:
        raise Reported(f"{name}: the file is empty")
    if len(text) > SECRET_MAX or "\n" in value or "\r" in value:
        raise Reported(f"{name}: expected one line, the header value")
    try:
        value.encode("latin-1")
    except UnicodeEncodeError:
        raise Reported(f"{name}: the value has non-Latin characters") from None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise Reported(f"{name}: the value has control characters")
    return value


def fetch(url: str, header: str | None = None, secret: str | None = None) -> bytes:
    """The body of the GET url response (at most MAX_BYTES). The secret header is "unredirected" (urllib
    does not copy it on a redirect); it is added again for the same host, and for another one there is
    no request at all. REQUEST_BUDGET is checked before every redirect and after every chunk of the response."""
    guarded = header is not None
    deadline = time.monotonic() + REQUEST_BUDGET
    late = f"the response took longer than {REQUEST_BUDGET:g} s"

    class Redirects(urllib.request.HTTPRedirectHandler):
        max_redirections = MAX_REDIRECTS

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            try:
                check_redirect(req.full_url, newurl, guarded)
                if time.monotonic() > deadline:
                    raise Reported(late)
            except Reported:
                fp.close()          # urllib closes the redirect response itself only when it follows it
                raise
            new = super().redirect_request(req, fp, code, msg, headers, newurl)
            if new is not None and guarded:
                new.add_unredirected_header(header, secret)
            return new

    handlers: list = [Redirects]
    if urlsplit(url).hostname in LOCAL_HOSTS:
        handlers.append(urllib.request.ProxyHandler({}))   # a proxy from the environment is not for this machine
    request = urllib.request.Request(url, headers=dict(HEADERS), method="GET")
    if guarded:
        request.add_unredirected_header(header, secret)
    try:
        resp = urllib.request.build_opener(*handlers).open(request, timeout=SOCKET_TIMEOUT)
    except urllib.error.HTTPError as e:
        e.close()                   # an HTTPError holds an open response with its socket
        raise
    with resp:
        length = resp.headers.get("Content-Length")
        if length and length.strip().isdigit() and int(length) > MAX_BYTES:
            raise Reported(TOO_BIG)
        read = getattr(resp, "read1", resp.read)      # read1: at most one socket read at a time
        body = bytearray()
        while chunk := read(CHUNK):
            body += chunk
            if len(body) > MAX_BYTES:
                raise Reported(TOO_BIG)
            if time.monotonic() > deadline:
                raise Reported(late)
    return bytes(body)


def from_url(url: str, path: str, header: str | None = None, secret: str | None = None) -> int | float:
    body = fetch(url, header, secret)
    try:
        payload = json.loads(body)
    except ValueError:              # UnicodeDecodeError too: the body is not text
        raise Reported("the response is not JSON") from None
    return pick(payload, path)


def run_command(argv: list[str], cwd: str | None = None) -> bytes:
    """The command's stdout (at most MAX_BYTES). No shell, empty stdin, stderr discarded, on Windows no
    console window. A separate thread reads the output: so both the time limit and the size limit work
    on any OS (Windows has no select on pipes)."""
    try:
        proc = subprocess.Popen(argv, cwd=cwd or None, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
    except (OSError, ValueError) as e:
        raise Reported(f"the command did not start: {type(e).__name__}") from None
    out = bytearray()
    too_big = threading.Event()

    def pump() -> None:
        while chunk := proc.stdout.read1(CHUNK):
            out.extend(chunk)
            if len(out) > MAX_BYTES:
                too_big.set()
                proc.kill()
                return

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    try:
        code = proc.wait(timeout=COMMAND_TIMEOUT)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise Reported(f"the command took longer than {COMMAND_TIMEOUT:g} s") from None
    finally:
        reader.join(timeout=5)
        if not reader.is_alive():   # closing the pipe under the reading thread would mean waiting for its read
            proc.stdout.close()
    if too_big.is_set():
        raise Reported("the command's output is larger than 1 MiB")
    if reader.is_alive():           # the command exited, but its child process keeps the output open
        raise Reported("the command exited, but its output is still open: a child process is still writing")
    if code != 0:
        raise Reported(f"the command exited with code {code}")
    return bytes(out)


def from_command(argv: list[str], cwd: str | None = None) -> int | float:
    text = run_command(argv, cwd).decode("utf-8-sig", errors="replace")
    try:
        return to_number(text)
    except Reported:
        raise Reported("the command did not print a number: print only the number, e.g. 42") from None


def _type_error(text: str) -> argparse.ArgumentTypeError:
    """ArgumentTypeError, not ValueError: with it argparse prints our text, not the argument's value;
    your URL and command may hold a key."""
    return argparse.ArgumentTypeError(text)


def _key(value: str) -> str:
    if not KEY_RE.fullmatch(value):
        raise _type_error("expected lowercase Latin letters, digits and _, up to 30 characters")
    return value


def _url(value: str) -> str:
    if not url_allowed(value):
        raise _type_error(URL_RULE)
    return value


def _path(value: str) -> str:
    if value and not all(part and part.strip() == part for part in value.split(".")):
        raise _type_error("expected a dot-separated path without empty parts, e.g. data.subscribers")
    return value


def _header(value: str) -> str:
    if not HEADER_RE.fullmatch(value):
        raise _type_error("expected an HTTP header name, e.g. Authorization")
    return value


def _command(value: str) -> list[str]:
    try:
        argv = json.loads(value)
    except ValueError:
        argv = None
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv) or not argv[0].strip():
        raise _type_error('expected a JSON list of strings, e.g. ["python", "count.py"]')
    return argv


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="metric.py", description="Custom metric: one number from a URL or a command.")
    parser.add_argument("--key", required=True, type=_key, help="metric name: the snapshot is written as metric-<key>")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--url", type=_url, help="GET, the response is JSON")
    source.add_argument("--url-from-env", action="store_true",
                        help=f"the same, the address from the environment variable {URL_ENV}: not shown in the "
                             "process list")
    source.add_argument("--command", type=_command, help='JSON list of arguments: ["python", "count.py"]')
    parser.add_argument("--path", type=_path, default="",
                        help="dot-separated path to the number in the response; empty: the response is the number")
    parser.add_argument("--header", type=_header, help="name of the header with the key")
    parser.add_argument("--creds", help="file with that header's value (one line)")
    parser.add_argument("--cwd", help="working folder of the command; the runner passes the config's folder")
    args = parser.parse_args(argv)
    if args.url_from_env:
        # the same check as for --url; the address stays out of the error text, it may hold a key
        value = os.environ.get(URL_ENV, "")
        if not value:
            parser.error(f"--url-from-env: the environment variable {URL_ENV} is not set")
        if not url_allowed(value):
            parser.error(f"--url-from-env: the environment variable {URL_ENV}: {URL_RULE}")
        args.url = value
    if (args.header is None) != (args.creds is None):
        parser.error("--header and --creds go together: the header name and the file with its value")
    if args.command is not None and (args.path or args.header is not None):
        parser.error("--path, --header and --creds only work with --url")
    if args.url is not None and args.cwd is not None:
        parser.error("--cwd only works with --command")
    return args


def _utf8_output() -> None:
    """Reasons hold non-ASCII ("…"): without this, print fails on redirected output on Windows."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    _utf8_output()
    try:
        args = parse_args(argv)
    except SystemExit as e:   # argparse: --help -> 0, wrong arguments -> 2 (usage already on stderr)
        return e.code if isinstance(e.code, int) else 2
    secret = None
    try:
        if args.url is not None:
            secret = read_secret(args.creds) if args.creds else None
            value = from_url(args.url, args.path, args.header, secret)
        else:
            value = from_command(args.command, args.cwd)
    except Exception as e:
        print(error_text(e, secret), file=sys.stderr)
        return 1
    emit(SOURCE_PREFIX + args.key, {"value": value}, {})
    return 0


if __name__ == "__main__":
    sys.exit(main())
