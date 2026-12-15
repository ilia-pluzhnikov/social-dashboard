"""YouTube sign-in: get a refresh_token for the collectors/youtube.py collector, once.

    python scripts/youtube_login.py --client PATH [--out PATH] [--no-browser]

--client is the JSON of a "Desktop app" OAuth client from Google Cloud Console (Credentials → Create
credentials → OAuth client ID → Desktop app → Download JSON): {"installed": {"client_id",
"client_secret", "auth_uri", "token_uri", …}}. --out is where to write the collector's keys;
by default secrets/youtube.json in the repository root.

How sign-in goes (OAuth 2.0 for desktop apps with a loopback redirect to 127.0.0.1 and PKCE):
1. the script starts an HTTP server on 127.0.0.1 on a free port, where the browser comes back;
2. prints the link and tries to open it in the browser;
3. you sign in to the Google account that owns the channel and allow read access;
4. the browser comes back to 127.0.0.1 with a one-time code; the script checks state (the answer
   must belong to this sign-in attempt) and exchanges the code for tokens with code_verifier:
   without it an intercepted code is useless;
5. --out gets {"refresh_token", "client_id", "client_secret", "token_uri"}, the collector's format,
   with mode 0600 where it exists (on Windows the user folder's permissions protect the file).

Read-only scopes: youtube.readonly (channel, videos) and yt-analytics.readonly (the daily report),
exactly what the collector requests. Tokens and the client secret are never printed. Signing in
again overwrites the file: that is how a revoked or expired token is replaced.

Standard library only: sign-in works on any Python 3.11+, before the dependencies are installed.
"""
import argparse
import base64
import hashlib
import http.server
import json
import os
import re
import secrets
import socketserver
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "secrets" / "youtube.json"
# the collector needs requests: the hint names the Python from .venv, as the collectors' hints do
VENV_PYTHON = r".venv\Scripts\python.exe" if os.name == "nt" else ".venv/bin/python"
SCOPES = ("https://www.googleapis.com/auth/youtube.readonly",
          "https://www.googleapis.com/auth/yt-analytics.readonly")
CLIENT_FIELDS = ("client_id", "client_secret", "auth_uri", "token_uri")
CREDS_FIELDS = ("refresh_token", "client_id", "client_secret", "token_uri")   # what the collector reads
WAIT_S = 300            # how long to wait for the browser to come back
TIMEOUT = 30            # seconds for exchanging the code for tokens
OAUTH_ERROR = re.compile(r"[a-z_]{1,40}")    # OAuth error code: invalid_grant, access_denied…
HINTS = {
    "access_denied": "access was not allowed on the consent screen; if the app is in Testing, "
                     "add your Google address to Test users",
    "invalid_client": "the client was not found or was deleted — download the client JSON again",
    "invalid_grant": "the code is stale or already used — run the sign-in again",
    "redirect_uri_mismatch": "you need a \"Desktop app\" client, not a \"Web application\" one",
}
RELOGIN_TESTING = ("If the app on the consent screen is in Testing, Google revokes this token "
                   "in 7 days: switch it to In production (Audience → Publish app).")
PAGE = ("<!doctype html><html lang=en><meta charset=utf-8><title>YouTube sign-in</title>"
        "<p style='font:16px sans-serif;margin:3em'>{}</p>")
PAGE_OK = "Done: you are signed in. You can close this tab and go back to the terminal."
PAGE_FAIL = "Sign-in failed: the reason is printed in the terminal."


class LoginError(Exception):
    """A failure with a text for a person: it holds no tokens and no client secret."""


def _hint(code: str) -> str:
    return f" — {HINTS[code]}" if code in HINTS else ""


def _oauth_code(value) -> str:
    """A short OAuth error code as is; anything else (description, body) -> empty: it may hold extras."""
    return value if isinstance(value, str) and OAUTH_ERROR.fullmatch(value) else ""


def load_client(path: Path) -> dict:
    """JSON of a "Desktop app" client -> {client_id, client_secret, auth_uri, token_uri}. Values never
    reach the error text, only field names and the exception type. The file is read as bytes, as the
    collectors read key files: json itself recognizes UTF-8 with and without BOM, UTF-16 and UTF-32,
    as Notepad and PowerShell 5.1 write."""
    try:
        raw = json.loads(Path(path).read_bytes())
    except FileNotFoundError:
        raise LoginError(f"no client file: {path}") from None
    except (OSError, ValueError) as e:
        raise LoginError(f"cannot read the client file: {type(e).__name__}") from None
    if not isinstance(raw, dict):
        raise LoginError("the client file is not a JSON object")
    if not isinstance(raw.get("installed"), dict):
        kind = "\"Web application\"" if "web" in raw else "unknown"
        raise LoginError(f"the client type is {kind}: you need the JSON of a \"Desktop app\" client "
                         "(it has an \"installed\" key)")
    client = raw["installed"]
    missing = [name for name in CLIENT_FIELDS if not isinstance(client.get(name), str) or not client[name]]
    if missing:
        raise LoginError(f"missing in the client file: {', '.join(missing)}")
    for name in ("auth_uri", "token_uri"):
        if not client[name].startswith("https://"):     # the client secret goes to token_uri: https only
            raise LoginError(f"{name} in the client file is not an https address")
    return {name: client[name] for name in CLIENT_FIELDS}


def code_challenge(verifier: str) -> str:
    """PKCE S256: base64url(sha256(verifier)) without the trailing "="."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def new_verifier() -> str:
    """code_verifier: 86 characters of A–Z, a–z, 0–9, "-", "_" (43–128 allowed)."""
    return secrets.token_urlsafe(64)


def auth_url(client: dict, redirect_uri: str, state: str, challenge: str) -> str:
    """Link to the Google consent screen."""
    query = urllib.parse.urlencode({
        "client_id": client["client_id"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "access_type": "offline",     # without it Google gives no refresh_token
        "prompt": "consent",          # without it a repeated sign-in gets no refresh_token
    })
    return client["auth_uri"] + ("&" if "?" in client["auth_uri"] else "?") + query


def parse_callback(target: str, state: str) -> str:
    """Path of the browser's request to the redirect address -> code. Google's refusal, a foreign state
    or no code -> LoginError."""
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(target).query)

    def first(name: str) -> str:
        return (query.get(name) or [""])[0]

    if first("error"):
        code = _oauth_code(first("error"))
        raise LoginError(f"Google returned error {code}{_hint(code)}" if code
                         else "Google returned an error without a code")
    if not secrets.compare_digest(first("state").encode("utf-8"), state.encode("utf-8")):
        raise LoginError("state mismatch: the answer is not for this sign-in attempt — run the sign-in again")
    if not first("code"):
        raise LoginError("no code in the Google response")
    return first("code")


class _Callback(http.server.BaseHTTPRequestHandler):
    """Takes the browser's return on the "/" path; other paths (favicon.ico) get a harmless 404."""

    timeout = 10        # seconds to read a request: a hung connection does not hold up sign-in

    def do_GET(self):
        if urllib.parse.urlsplit(self.path).path != "/":
            self.send_error(404)
            return
        try:
            self.server.result = parse_callback(self.path, self.server.state)
            status, text = 200, PAGE_OK
        except LoginError as e:
            self.server.result = e
            status, text = 400, PAGE_FAIL
        body = PAGE.format(text).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        """Stay silent: the default log prints the request line, and it holds the code."""


class CallbackServer(http.server.HTTPServer):
    """HTTP server on 127.0.0.1 on a free port; wait() waits for one return from the browser."""

    allow_reuse_address = False     # on Windows SO_REUSEADDR would let another program take the same port

    def __init__(self, state: str):
        super().__init__(("127.0.0.1", 0), _Callback)
        self.state = state
        self.result: str | LoginError | None = None

    def server_bind(self):
        # HTTPServer.server_bind calls socket.getfqdn: on some Windows networks that is seconds of waiting for DNS
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    @property
    def redirect_uri(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/"

    def wait(self, seconds: float) -> str:
        """code from the browser's return; a refusal in it or time is up -> LoginError."""
        deadline = time.monotonic() + seconds
        while self.result is None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise LoginError(f"the browser did not come back within {int(seconds)} s — run the sign-in again")
            self.timeout = min(1.0, left)
            self.handle_request()
        if isinstance(self.result, LoginError):
            raise self.result
        return self.result


def post_form(url: str, form: dict) -> tuple[int, object]:
    """POST of a form -> (HTTP code, JSON body | None). An error response body is read too: it holds the OAuth code."""
    request = urllib.request.Request(url, data=urllib.parse.urlencode(form).encode("ascii"),
                                     headers={"Content-Type": "application/x-www-form-urlencoded",
                                              "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except OSError as e:            # no network, DNS, timeout; URLError is an OSError too
        raise LoginError(f"exchanging the code for tokens failed: {type(e).__name__}") from None
    try:
        return status, json.loads(raw.decode("utf-8"))
    except ValueError:
        return status, None


def exchange(client: dict, code: str, verifier: str, redirect_uri: str, post=None) -> dict:
    """code -> the token endpoint response with refresh_token. No refresh_token or not all access granted ->
    LoginError. post defaults to post_form, taken at call time: that is how tests replace it."""
    status, payload = (post or post_form)(client["token_uri"], {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,          # the same as in the link: Google compares them
        "client_id": client["client_id"],
        "client_secret": client["client_secret"],
        "code_verifier": verifier,
    })
    if status != 200:
        error = _oauth_code(payload.get("error") if isinstance(payload, dict) else None)
        raise LoginError(f"exchanging the code for tokens: HTTP {status}" + (f": {error}" if error else "")
                         + _hint(error))
    if not isinstance(payload, dict):
        raise LoginError("exchanging the code for tokens: the response is not a JSON object")
    refresh = payload.get("refresh_token")
    if not isinstance(refresh, str) or not refresh:
        raise LoginError("no refresh_token in the Google response. Google gives it only with access_type=offline "
                         "and prompt=consent, and the script sends both; if that did not help, revoke the app's "
                         "access at https://myaccount.google.com/permissions and sign in again")
    granted = payload.get("scope")
    if isinstance(granted, str):
        # Google lets you untick boxes on the consent screen: without Analytics the card has no daily views
        lacking = [scope.rsplit("/", 1)[-1] for scope in SCOPES if scope not in granted.split()]
        if lacking:
            raise LoginError(f"not all access was granted, missing: {', '.join(lacking)} — sign in again "
                             "and tick every box on the consent screen")
    return payload


def creds_for(client: dict, tokens: dict) -> dict:
    """The collector's key file: refresh_token and the client that exchanges it for an access token."""
    return {"refresh_token": tokens["refresh_token"], "client_id": client["client_id"],
            "client_secret": client["client_secret"], "token_uri": client["token_uri"]}


def write_creds(path: Path, creds: dict) -> None:
    """The key file, atomically: a tmp file next to it (mkstemp creates it with mode 0600) and os.replace,
    so an interrupted write never leaves half a file in place of a working token."""
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(creds, fh, ensure_ascii=False, indent=1)
            fh.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def open_browser(url: str) -> bool:
    try:
        return bool(webbrowser.open(url))
    except webbrowser.Error:
        return False


def _utf8_output() -> None:
    """Non-ASCII text (paths, the user's folder name) in redirected Windows output: without this the
    console encoding breaks print."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="youtube_login.py",
        description="YouTube sign-in: a read-only refresh_token for collectors/youtube.py.")
    parser.add_argument("--client", required=True, metavar="PATH",
                        help="JSON of a \"Desktop app\" client from Google Cloud Console")
    parser.add_argument("--out", default=str(DEFAULT_OUT), metavar="PATH",
                        help="where to write the collector's keys (default: secrets/youtube.json "
                             "in the repository root)")
    parser.add_argument("--no-browser", action="store_true",
                        help="do not open the browser, only print the link")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    _utf8_output()
    try:
        args = parse_args(argv)
    except SystemExit as e:             # argparse: bad arguments -> 2 and usage on stderr, --help -> 0
        return e.code if isinstance(e.code, int) else 2
    out = Path(args.out)
    try:
        client = load_client(Path(args.client))
        state, verifier = secrets.token_urlsafe(32), new_verifier()
        with CallbackServer(state) as server:
            redirect_uri = server.redirect_uri
            url = auth_url(client, redirect_uri, state, code_challenge(verifier))
            print("Open the link, sign in to the Google account that owns the channel "
                  "and allow read access:", flush=True)
            print(url, flush=True)
            if not args.no_browser and not open_browser(url):
                print("The browser did not open: open the link by hand on this computer.", flush=True)
            print(f"Waiting for the browser to come back (up to {WAIT_S // 60} min)…", flush=True)
            code = server.wait(WAIT_S)
        tokens = exchange(client, code, verifier, redirect_uri)
        write_creds(out, creds_for(client, tokens))
    except LoginError as e:
        print(f"youtube_login: {e}", file=sys.stderr)
        return 1
    except OSError as e:                # the port did not open, the file was not written
        print(f"youtube_login: {type(e).__name__}: {e.strerror or 'I/O error'}", file=sys.stderr)
        return 1
    print(f"Done: keys written to {out}")
    lifetime = tokens.get("refresh_token_expires_in")
    if isinstance(lifetime, int) and not isinstance(lifetime, bool) and lifetime > 0:
        days = max(1, lifetime // 86400)
        print(f"Warning: Google issued the refresh_token for {days} day{'' if days == 1 else 's'}; after that "
              "the collector gets invalid_grant and you have to sign in again.")
    print(RELOGIN_TESTING)
    print(f"Check: {VENV_PYTHON} collectors/youtube.py --creds \"{out}\"")
    return 0


if __name__ == "__main__":
    sys.exit(main())
