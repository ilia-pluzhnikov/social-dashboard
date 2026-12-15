"""YouTube sign-in (scripts/youtube_login.py): the link, state, the code exchange and the key file.
The tests never go online: the exchange uses a replaced post, the browser is replaced, the server runs on 127.0.0.1."""
import http.client
import importlib.util
import json
import os
import stat
import threading
import urllib.parse

import pytest

from conftest import ROOT, load_collector

spec = importlib.util.spec_from_file_location("youtube_login", ROOT / "scripts" / "youtube_login.py")
login = importlib.util.module_from_spec(spec)
spec.loader.exec_module(login)
yt = load_collector("youtube")

CLIENT_ID = "1234-fake.apps.googleusercontent.com"
CLIENT_SECRET = "fake-login-pass"
REFRESH = "1//fake-login-refresh"
ACCESS = "ya29.fake-login-access"
AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"
SECRETS = (CLIENT_SECRET, REFRESH, ACCESS)
INSTALLED = {"client_id": CLIENT_ID, "project_id": "example-project", "auth_uri": AUTH_URI,
             "token_uri": TOKEN_URI, "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
             "client_secret": CLIENT_SECRET, "redirect_uris": ["http://localhost"]}
CLIENT = {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, "auth_uri": AUTH_URI, "token_uri": TOKEN_URI}
BOTH_SCOPES = " ".join(login.SCOPES)
TOKENS = {"access_token": ACCESS, "expires_in": 3599, "refresh_token": REFRESH, "scope": BOTH_SCOPES,
          "token_type": "Bearer"}
REDIRECT = "http://127.0.0.1:53682/"


@pytest.fixture(autouse=True)
def _no_internet(monkeypatch):
    """The code exchange is always replaced in tests: a real urlopen fails the test at once."""
    def refuse(*_, **__):
        raise AssertionError("the test went online")
    monkeypatch.setattr(login.urllib.request, "urlopen", refuse)


def _client_file(tmp_path, payload) -> str:
    path = tmp_path / "client_secret.json"
    path.write_text(payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8")
    return str(path)


def _no_secrets(text: str) -> None:
    for secret in SECRETS:
        assert secret not in text, secret


# --- the client file ---

def test_load_client_takes_desktop_client_fields(tmp_path):
    assert login.load_client(_client_file(tmp_path, {"installed": INSTALLED})) == CLIENT


@pytest.mark.parametrize("payload, problem", [
    ({"web": INSTALLED}, 'the client type is "Web application"'),
    ({"other": 1}, "the client type is unknown"),
    ([INSTALLED], "not a JSON object"),
    ({"installed": {**INSTALLED, "client_secret": ""}}, "missing in the client file: client_secret"),
    ({"installed": {k: v for k, v in INSTALLED.items() if k not in ("client_id", "token_uri")}},
     "missing in the client file: client_id, token_uri"),
    ({"installed": {**INSTALLED, "token_uri": "http://oauth2.example.com/token"}},
     "token_uri in the client file is not an https"),
    ('{"installed": {"client_secret": "' + CLIENT_SECRET + '"', "JSONDecodeError"),
])
def test_load_client_rejects_wrong_files_without_quoting_secret(tmp_path, payload, problem):
    with pytest.raises(login.LoginError) as e:
        login.load_client(_client_file(tmp_path, payload))
    assert problem in str(e.value)
    _no_secrets(str(e.value))


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])
def test_load_client_saved_by_notepad_or_powershell(tmp_path, encoding):
    """A client JSON re-saved by Notepad (BOM) or PowerShell 5.1 (UTF-16) is read, as the collectors read
    key files."""
    path = tmp_path / "client_secret.json"
    path.write_text(json.dumps({"installed": INSTALLED}), encoding=encoding)
    assert login.load_client(path) == CLIENT


def test_load_client_missing_file(tmp_path):
    with pytest.raises(login.LoginError, match="no client file"):
        login.load_client(tmp_path / "missing.json")


# --- the link and PKCE ---

def test_code_challenge_matches_rfc7636_example():
    # the example from appendix B of RFC 7636
    assert login.code_challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk") == \
        "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_verifier_is_long_random_and_url_safe():
    first, second = login.new_verifier(), login.new_verifier()
    assert first != second and 43 <= len(first) <= 128
    assert set(first) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")


def test_auth_url_asks_offline_readonly_access_with_pkce():
    url = login.auth_url(CLIENT, REDIRECT, "state-1", "challenge-1")
    parts = urllib.parse.urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == AUTH_URI
    query = {k: v for k, [v] in urllib.parse.parse_qs(parts.query).items()}
    assert query == {"client_id": CLIENT_ID, "redirect_uri": REDIRECT, "response_type": "code",
                     "scope": "https://www.googleapis.com/auth/youtube.readonly "
                              "https://www.googleapis.com/auth/yt-analytics.readonly",
                     "state": "state-1", "code_challenge": "challenge-1", "code_challenge_method": "S256",
                     "access_type": "offline", "prompt": "consent"}
    assert CLIENT_SECRET not in url                          # the client secret never goes into the link


def test_auth_uri_with_own_query_keeps_it():
    url = login.auth_url({**CLIENT, "auth_uri": AUTH_URI + "?hl=ru"}, REDIRECT, "s", "c")
    assert url.startswith(AUTH_URI + "?hl=ru&client_id=")


def test_scopes_cover_every_collector_request():
    # the collector only reads: channel, playlist and videos from the Data API, the daily report from Analytics
    assert set(login.SCOPES) == {"https://www.googleapis.com/auth/youtube.readonly",
                                 "https://www.googleapis.com/auth/yt-analytics.readonly"}
    assert yt.DATA_API.startswith("https://www.googleapis.com/youtube/") and "youtubeanalytics" in yt.ANALYTICS


# --- the return from the browser ---

def test_callback_with_matching_state_gives_code():
    assert login.parse_callback("/?state=s-1&code=4/abc&scope=x", "s-1") == "4/abc"


@pytest.mark.parametrize("target, problem", [
    ("/?state=other&code=4/abc", "state mismatch"),
    ("/?code=4/abc", "state mismatch"),
    ("/?state=%D1%91&code=4/abc", "state mismatch"),           # not ASCII: a refusal, not a crash
    ("/?state=s-1", "no code in the Google response"),
    ("/?error=access_denied&state=s-1", "access_denied"),
    ("/?error=Something+long+with+" + CLIENT_SECRET + "&state=s-1", "error without a code"),
])
def test_callback_rejects_foreign_or_failed_answers(target, problem):
    with pytest.raises(login.LoginError) as e:
        login.parse_callback(target, "s-1")
    assert problem in str(e.value)
    _no_secrets(str(e.value))


def _get(port: int, path: str) -> tuple[int, str]:
    """GET to 127.0.0.1 bypassing proxies (http.client does not read the system proxy settings)."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, resp.read().decode("utf-8")
    finally:
        conn.close()


def test_server_waits_for_redirect_ignores_other_paths_and_logs_nothing(capsys):
    answers = []
    with login.CallbackServer("s-1") as server:
        port = server.server_address[1]
        assert server.redirect_uri == f"http://127.0.0.1:{port}/"

        def browser():
            answers.append(_get(port, "/favicon.ico"))
            answers.append(_get(port, "/?state=s-1&code=4/secret-code"))

        thread = threading.Thread(target=browser)
        thread.start()
        code = server.wait(10)
        thread.join(10)
    assert code == "4/secret-code"
    assert answers[0][0] == 404 and answers[1][0] == 200 and "you are signed in" in answers[1][1]
    out, err = capsys.readouterr()
    assert "secret-code" not in out + err                    # the request line with the code is not logged


def test_server_reports_foreign_state_and_times_out():
    with login.CallbackServer("s-1") as server:
        port = server.server_address[1]
        thread = threading.Thread(target=lambda: _get(port, "/?state=evil&code=x"))
        thread.start()
        with pytest.raises(login.LoginError, match="state mismatch"):
            server.wait(10)
        thread.join(10)
    with login.CallbackServer("s-1") as server, pytest.raises(login.LoginError,
                                                              match="the browser did not come back"):
        server.wait(0.2)


# --- exchanging the code for tokens ---

class FakePost:
    def __init__(self, status=200, payload=None):
        self.status, self.payload, self.calls = status, TOKENS if payload is None else payload, []

    def __call__(self, url, form):
        self.calls.append((url, dict(form)))
        return self.status, self.payload


def test_exchange_sends_code_verifier_and_redirect():
    post = FakePost()
    assert login.exchange(CLIENT, "4/abc", "verifier-1", REDIRECT, post=post) == TOKENS
    [(url, form)] = post.calls
    assert url == TOKEN_URI and form == {"grant_type": "authorization_code", "code": "4/abc",
                                         "redirect_uri": REDIRECT, "client_id": CLIENT_ID,
                                         "client_secret": CLIENT_SECRET, "code_verifier": "verifier-1"}


def test_exchange_without_refresh_token_explains_offline_and_consent():
    payload = {k: v for k, v in TOKENS.items() if k != "refresh_token"}
    with pytest.raises(login.LoginError) as e:
        login.exchange(CLIENT, "4/abc", "v", REDIRECT, post=FakePost(payload=payload))
    assert "no refresh_token" in str(e.value) and "access_type=offline" in str(e.value)
    assert "prompt=consent" in str(e.value)
    _no_secrets(str(e.value))


@pytest.mark.parametrize("status, payload, expected", [
    (400, {"error": "invalid_grant", "error_description": "Bad Request " + CLIENT_SECRET},
     "HTTP 400: invalid_grant — the code is stale"),
    (401, {"error": "invalid_client", "error_description": "Unauthorized"}, "HTTP 401: invalid_client — the client"),
    (400, {"error": {"message": CLIENT_SECRET}}, "HTTP 400"),
    (502, None, "HTTP 502"),
    (200, ["not an object"], "not a JSON object"),
])
def test_exchange_failure_names_status_and_short_code_only(status, payload, expected):
    with pytest.raises(login.LoginError) as e:
        login.exchange(CLIENT, "4/abc", "v", REDIRECT, post=FakePost(status, payload))
    assert expected in str(e.value) and "Bad Request" not in str(e.value)
    _no_secrets(str(e.value))


def test_exchange_rejects_partial_consent():
    payload = {**TOKENS, "scope": "https://www.googleapis.com/auth/youtube.readonly"}
    with pytest.raises(login.LoginError) as e:
        login.exchange(CLIENT, "4/abc", "v", REDIRECT, post=FakePost(payload=payload))
    assert "yt-analytics.readonly" in str(e.value) and "youtube.readonly," not in str(e.value)
    _no_secrets(str(e.value))


def test_post_form_network_failure_is_login_error(monkeypatch):
    def offline(*_, **__):
        raise login.urllib.error.URLError(f"no route to {TOKEN_URI}?client_secret={CLIENT_SECRET}")
    monkeypatch.setattr(login.urllib.request, "urlopen", offline)
    with pytest.raises(login.LoginError) as e:
        login.post_form(TOKEN_URI, {"client_secret": CLIENT_SECRET})
    assert str(e.value) == "exchanging the code for tokens failed: URLError"


# --- the key file ---

def test_written_file_is_what_collector_reads(tmp_path):
    path = tmp_path / "secrets" / "youtube.json"
    login.write_creds(path, login.creds_for(CLIENT, TOKENS))
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "refresh_token": REFRESH, "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, "token_uri": TOKEN_URI}
    assert yt.load_creds(str(path))["refresh_token"] == REFRESH          # the collector takes the file as is
    assert set(login.CREDS_FIELDS) == set(yt.REQUIRED)
    assert [p.name for p in path.parent.iterdir()] == ["youtube.json"]     # no temporary file left behind


def test_relogin_overwrites_file(tmp_path):
    path = tmp_path / "youtube.json"
    path.write_text('{"refresh_token": "old"}', encoding="utf-8")
    login.write_creds(path, login.creds_for(CLIENT, TOKENS))
    assert json.loads(path.read_text(encoding="utf-8"))["refresh_token"] == REFRESH


@pytest.mark.skipif(os.name != "posix", reason="mode 0600 exists only on POSIX")
def test_written_file_is_owner_only(tmp_path):
    path = tmp_path / "youtube.json"
    path.write_text("{}", encoding="utf-8")
    path.chmod(0o644)                                     # an old file with wide permissions
    login.write_creds(path, login.creds_for(CLIENT, TOKENS))
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


# --- main as a whole: the browser is replaced, the server is real on 127.0.0.1 ---

def _browser_that_returns(code="4/abc", state=None, calls=None):
    """Replaces webbrowser.open: the "browser" comes right back to the link's redirect_uri with code and state."""
    def open_(url):
        query = {k: v for k, [v] in urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).items()}
        if calls is not None:
            calls.append(query)
        port = urllib.parse.urlsplit(query["redirect_uri"]).port
        back = urllib.parse.urlencode({"state": state or query["state"], "code": code})
        threading.Thread(target=lambda: _get(port, f"/?{back}"), daemon=True).start()
        return True
    return open_


def test_main_logs_in_and_writes_creds(tmp_path, monkeypatch, capsys):
    calls, post = [], FakePost()
    monkeypatch.setattr(login.webbrowser, "open", _browser_that_returns(calls=calls))
    monkeypatch.setattr(login, "post_form", post)
    out_path = tmp_path / "secrets" / "youtube.json"
    code = login.main(["--client", _client_file(tmp_path, {"installed": INSTALLED}), "--out", str(out_path)])
    out, err = capsys.readouterr()
    assert (code, err) == (0, "")
    assert json.loads(out_path.read_text(encoding="utf-8"))["refresh_token"] == REFRESH
    _no_secrets(out)
    assert "Testing" in out and "In production" in out and str(out_path) in out
    # the check uses the Python from .venv (the collector needs requests), as the collectors' hints do
    assert f'Check: {yt.VENV_PYTHON} collectors/youtube.py --creds "{out_path}"' in out
    assert login.VENV_PYTHON == yt.VENV_PYTHON
    [query] = calls
    [(_, form)] = post.calls
    # the exchange uses the same redirect address as the link and the verifier whose hash went into the link
    assert form["redirect_uri"] == query["redirect_uri"] and form["code"] == "4/abc"
    assert login.code_challenge(form["code_verifier"]) == query["code_challenge"]


def test_main_warns_when_google_limits_token_lifetime(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(login.webbrowser, "open", _browser_that_returns())
    monkeypatch.setattr(login, "post_form", FakePost(payload={**TOKENS, "refresh_token_expires_in": 604799}))
    login.main(["--client", _client_file(tmp_path, {"installed": INSTALLED}), "--out", str(tmp_path / "y.json")])
    assert "for 6 days" in capsys.readouterr().out


def test_main_without_refresh_token_writes_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(login.webbrowser, "open", _browser_that_returns())
    monkeypatch.setattr(login, "post_form", FakePost(payload={k: v for k, v in TOKENS.items() if k != "refresh_token"}))
    out_path = tmp_path / "youtube.json"
    code = login.main(["--client", _client_file(tmp_path, {"installed": INSTALLED}), "--out", str(out_path)])
    out, err = capsys.readouterr()
    assert code == 1 and "no refresh_token" in err and not out_path.exists()
    _no_secrets(out + err)


def test_main_rejects_foreign_state_before_exchange(tmp_path, monkeypatch, capsys):
    post = FakePost()
    monkeypatch.setattr(login.webbrowser, "open", _browser_that_returns(state="evil"))
    monkeypatch.setattr(login, "post_form", post)
    code = login.main(["--client", _client_file(tmp_path, {"installed": INSTALLED}), "--out", str(tmp_path / "y.json")])
    assert code == 1 and "state mismatch" in capsys.readouterr().err and post.calls == []


def test_main_no_browser_only_prints_link(tmp_path, monkeypatch, capsys):
    def no_open(url):
        raise AssertionError("the browser must not be opened")

    def gave_up(self, seconds):
        raise login.LoginError("the browser did not come back")
    monkeypatch.setattr(login.webbrowser, "open", no_open)
    monkeypatch.setattr(login.CallbackServer, "wait", gave_up)
    code = login.main(["--client", _client_file(tmp_path, {"installed": INSTALLED}), "--no-browser",
                       "--out", str(tmp_path / "y.json")])
    out, err = capsys.readouterr()
    assert code == 1 and AUTH_URI in out and "the browser did not come back" in err


@pytest.mark.parametrize("argv", [[], ["--client"], ["--out", "x.json"], ["--client", "c.json", "--port", "1"]])
def test_main_bad_arguments_exit_2(argv, capsys):
    assert login.main(argv) == 2 and "usage" in capsys.readouterr().err


def test_default_out_is_secrets_in_repo_root():
    assert login.DEFAULT_OUT == ROOT / "secrets" / "youtube.json"
