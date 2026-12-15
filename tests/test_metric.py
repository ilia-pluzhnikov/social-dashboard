"""Custom metric: the collector collectors/metric.py, the config's [[metrics]] tables, dynamic jobs, the
card in data.json and the health row. No network: HTTP is a local server on 127.0.0.1."""
import ast
import http.server
import json
import os
import re
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
from datetime import timedelta

import pytest

import render
import run
from conftest import COLLECTORS, NOW, ROOT, append_snapshot, load_collector, make_config, make_ctx
from socialdash import blocks, config, jobs, series
from socialdash.blocks import health, metrics
from socialdash.config import ConfigError, Metric

mt = load_collector("metric")

TOKEN = "Bearer example-token-not-real-0042"     # an invented value of the key header
URL_METRIC = {"key": "newsletter", "title": "Newsletter", "url": "https://api.example.com/v1/stats",
              "path": "data.subscribers", "header": "Authorization", "secret": "newsletter.txt",
              "label": "subscribers", "link": "https://example.com", "color": "#A3E635", "plan": "hourly"}
CMD_METRIC = {"key": "stars", "title": "Stars", "command": ["python", "my/count.py"]}


def _run(capsys, argv):
    code = mt.main(argv)
    out, err = capsys.readouterr()
    return code, out, err.strip()


def _cmd(code: str) -> str:
    """--command: this same interpreter with code in -c."""
    return json.dumps([sys.executable, "-c", code])


# --- the number at a path ---

PAYLOAD = {"data": {"subscribers": 1234, "items": [{"count": 5}, {"count": "7.5"}], "2026": {"total": -3}},
           "title": "Example post 1"}


@pytest.mark.parametrize("path, value", [
    ("data.subscribers", 1234),
    ("data.items.0.count", 5),
    ("data.items.1.count", 7.5),      # a string with a number in the response is fine
    ("data.2026.total", -3),          # digits in an object are a plain key, not an element index
])
def test_pick_walks_nested_objects_and_array_indexes(path, value):
    got = mt.pick(PAYLOAD, path)
    assert got == value and type(got) is type(value)


def test_empty_path_means_the_answer_itself_is_the_number():
    assert mt.pick(42, "") == 42 and mt.pick("3.5", "") == 3.5 and mt.pick(" 17\n", "") == 17


@pytest.mark.parametrize("path, reason", [
    ("data.followers", 'at data: no key "followers"'),
    ("missing", 'at the response root: no key "missing"'),
    ("data.items.5.count", "at data.items: no element 5, the array has 2"),
    ("data.items.first", 'at data.items: an array, and "first" is not an element index'),
    ("data.subscribers.value", "at data.subscribers: a number, not an object or an array"),
    ("title.0", "at title: a string, not an object or an array"),     # the response string itself is not in the text
])
def test_pick_says_where_the_path_breaks(path, reason):
    with pytest.raises(mt.Reported) as e:
        mt.pick(PAYLOAD, path)
    assert str(e.value) == reason


@pytest.mark.parametrize("value", ["1 234", "1,5", "12 subscribers", "", "0x1F", "١٢٣", "４２", "NaN", "inf",
                                   True, None, [1], {"n": 1}, float("nan"), float("inf"), 10 ** 400])
def test_not_a_number_is_refused_without_quoting_the_value(value):
    with pytest.raises(mt.Reported) as e:
        mt.pick({"n": value}, "n")
    text = str(e.value)
    assert text.startswith("at path n: ")
    if isinstance(value, str) and value:
        assert value not in text


@pytest.mark.parametrize("text, value", [("42", 42), ("-3", -3), ("+5", 5), ("3.5", 3.5), (".5", 0.5),
                                         ("1e3", 1000.0), (" 7\n", 7), (10 ** 30, 10 ** 30)])
def test_number_is_int_or_float(text, value):
    got = mt.to_number(text)
    assert got == value and type(got) is type(value)


# --- HTTP: a local server ---

class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):       # the server log is not needed in the test output
        pass

    def do_GET(self):
        self.server.hits.append({"path": self.path, "host": self.headers.get("Host"),
                                 "auth": self.headers.get("Authorization")})
        route = self.server.routes.get(self.path.split("?")[0])
        if route is None:
            self.reply(404, {"error": {"message": "not found"}})
        else:
            route(self)

    def reply(self, status, payload=None, body=None, headers=()):
        body = json.dumps(payload).encode() if body is None else body
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def server():
    """HTTP server on 127.0.0.1: routes {path: function(handler)}, hits: what came in (path, Host, key)."""
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.routes, srv.hits = {}, []
    srv.handle_error = lambda request, address: None    # the client cut the response off, as the test intends
    srv.url = lambda path: f"http://127.0.0.1:{srv.server_address[1]}{path}"
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _private(h):
    """An answer only with the right key; the service quotes a wrong one in the error body."""
    sent = h.headers.get("Authorization")
    if sent != TOKEN:
        h.reply(401, {"error": {"message": f"bad key {sent}"}})
    else:
        h.reply(200, {"count": 77})


def _stream(chunks, pause=0.0):
    """An answer without Content-Length (until the connection closes), in chunks with a pause."""
    def route(h):
        h.send_response(200)
        h.end_headers()
        try:
            for chunk in chunks:
                h.wfile.write(chunk)
                time.sleep(pause)
        except OSError:
            pass                        # the client stopped reading, which is what the test waits for
    return route


def _secret(tmp_path, value=TOKEN, encoding="utf-8"):
    path = tmp_path / "newsletter.txt"
    path.write_text(value + "\n", encoding=encoding)
    return path


def _private_argv(server, path, secret_file, route="/private"):
    return ["--key", "members", "--url", server.url(route), "--path", path,
            "--header", "Authorization", "--creds", str(secret_file)]


def test_url_metric_prints_one_snapshot_line(server, capsys):
    server.routes["/v1/stats"] = lambda h: h.reply(200, {"data": {"subscribers": 1234}})
    code, out, err = _run(capsys, ["--key", "newsletter", "--url", server.url("/v1/stats"),
                                   "--path", "data.subscribers"])
    assert (code, err) == (0, "")
    [line] = out.splitlines()
    snap = json.loads(line)
    assert (snap["v"], snap["source"], snap["data"], snap["errors"]) == (1, "metric-newsletter", {"value": 1234}, {})
    assert blocks.parse_time(snap["captured_at"]) is not None
    assert server.hits[0]["auth"] is None                  # no header -> no key is sent


def test_secret_header_is_sent_and_never_printed(server, tmp_path, capsys):
    server.routes["/private"] = _private
    code, out, err = _run(capsys, _private_argv(server, "count", _secret(tmp_path)))
    assert (code, err) == (0, "") and json.loads(out)["data"] == {"value": 77}
    assert server.hits[0]["auth"] == TOKEN and TOKEN not in out


def test_secret_file_written_by_notepad_with_bom_works(server, tmp_path, capsys):
    server.routes["/private"] = _private
    code, out, _ = _run(capsys, _private_argv(server, "count", _secret(tmp_path, encoding="utf-8-sig")))
    assert code == 0 and json.loads(out)["data"] == {"value": 77}


def test_rejected_key_error_is_code_only_no_url_no_body_no_secret(server, tmp_path, capsys):
    """The service quotes the key in the body, and the key is also in the address: neither goes into the error."""
    server.routes["/private"] = _private
    wrong = _secret(tmp_path, "Bearer wrong-key-for-example-99")
    argv = _private_argv(server, "count", wrong, route="/private?api_key=QUERY-SECRET-1")
    code, out, err = _run(capsys, argv)
    assert (code, out, err) == (1, "", "HTTPError HTTP 401")


def test_http_error_text_is_type_and_code_only(server, capsys):
    server.routes["/v1/stats"] = lambda h: h.reply(403, {"error": {"message": "key QUERY-SECRET-1 revoked"}})
    code, out, err = _run(capsys, ["--key", "x", "--url", server.url("/v1/stats?api_key=QUERY-SECRET-1")])
    assert (code, out, err) == (1, "", "HTTPError HTTP 403")


@pytest.mark.parametrize("content, reason", [
    ("", "newsletter.txt: the file is empty"),
    ("Bearer one\nBearer two", "newsletter.txt: expected one line, the header value"),
    ("Bearer κλειδί-not-latin", "newsletter.txt: the value has non-Latin characters"),   # Greek: not latin-1
])
def test_bad_secret_file_is_explained_and_nothing_is_sent(server, tmp_path, capsys, content, reason):
    server.routes["/private"] = _private
    code, out, err = _run(capsys, _private_argv(server, "count", _secret(tmp_path, content)))
    assert (code, out, err) == (1, "", reason)
    assert server.hits == []


def test_missing_secret_file_names_the_file_only(server, tmp_path, capsys):
    # a non-ASCII file name: the reason prints it as is
    code, out, err = _run(capsys, _private_argv(server, "count", tmp_path / "café.txt"))
    assert (code, out, err) == (1, "", "café.txt: FileNotFoundError") and server.hits == []


def test_redirect_to_another_host_with_secret_header_is_refused(server, tmp_path, capsys):
    """The same server under the name localhost is another host for urllib: the key does not go there, no request."""
    other = f"http://localhost:{server.server_address[1]}/private"
    server.routes["/moved"] = lambda h: h.reply(302, body=b"", headers=[("Location", other)])
    server.routes["/private"] = _private
    code, out, err = _run(capsys, _private_argv(server, "count", _secret(tmp_path), route="/moved"))
    assert (code, out) == (1, "")
    assert err == "redirect to another host: the key header was not sent there, the request is stopped"
    assert [hit["path"] for hit in server.hits] == ["/moved"]


def test_redirect_on_the_same_host_keeps_the_secret_header(server, tmp_path, capsys):
    server.routes["/moved"] = lambda h: h.reply(301, body=b"", headers=[("Location", "/private")])
    server.routes["/private"] = _private
    code, out, _ = _run(capsys, _private_argv(server, "count", _secret(tmp_path), route="/moved"))
    assert code == 0 and json.loads(out)["data"] == {"value": 77}
    assert [(hit["path"], hit["auth"]) for hit in server.hits] == [("/moved", TOKEN), ("/private", TOKEN)]


def test_redirect_to_plain_http_elsewhere_is_refused_before_any_request(server, capsys):
    server.routes["/moved"] = lambda h: h.reply(302, body=b"", headers=[("Location", "http://example.com/stats")])
    code, out, err = _run(capsys, ["--key", "x", "--url", server.url("/moved")])
    assert (code, out, err) == (1, "", "redirect to a non-https address: not followed")


def test_redirect_rules():
    start = "https://api.example.com/v1/stats"
    mt.check_redirect(start, "https://api.example.com/v2/stats", guarded=True)    # the same host: with the key
    mt.check_redirect(start, "https://cdn.example.com/stats", guarded=False)      # without a key: anywhere over https
    for other in ("https://cdn.example.com/stats", "https://api.example.com:8443/stats", "http://localhost/stats"):
        with pytest.raises(mt.Reported):
            mt.check_redirect(start, other, guarded=True)
    with pytest.raises(mt.Reported):
        mt.check_redirect(start, "http://example.com/stats", guarded=False)


def test_answer_that_is_not_json(server, capsys):
    server.routes["/v1/stats"] = lambda h: h.reply(200, body="<html>Example</html>".encode())
    assert _run(capsys, ["--key", "x", "--url", server.url("/v1/stats")]) == (1, "", "the response is not JSON")


def test_value_at_path_that_is_not_a_number(server, capsys):
    server.routes["/v1/stats"] = lambda h: h.reply(200, {"data": {"subscribers": "1 234"}})
    code, out, err = _run(capsys, ["--key", "x", "--url", server.url("/v1/stats"), "--path", "data.subscribers"])
    assert (code, out) == (1, "") and err.startswith("at path data.subscribers: a string without a number")


def test_too_big_answer_is_refused_by_length_and_while_reading(server, capsys, monkeypatch):
    monkeypatch.setattr(mt, "MAX_BYTES", 100)
    server.routes["/declared"] = lambda h: h.reply(200, body=b"1" * 101)
    server.routes["/streamed"] = _stream([b"1" * 60] * 4)
    for route in ("/declared", "/streamed"):
        assert _run(capsys, ["--key", "x", "--url", server.url(route)]) == (1, "", mt.TOO_BIG)


def test_slow_server_hits_the_socket_timeout(server, capsys, monkeypatch):
    monkeypatch.setattr(mt, "SOCKET_TIMEOUT", 0.3)
    server.routes["/slow"] = lambda h: (time.sleep(1.0), h.reply(200, 1))
    code, out, err = _run(capsys, ["--key", "x", "--url", server.url("/slow")])
    assert (code, out) == (1, "") and err in ("TimeoutError", "URLError: TimeoutError")


def test_trickling_answer_hits_the_request_budget(server, capsys, monkeypatch):
    monkeypatch.setattr(mt, "REQUEST_BUDGET", 0.3)
    server.routes["/trickle"] = _stream([b"1"] * 20, pause=0.1)
    code, out, err = _run(capsys, ["--key", "x", "--url", server.url("/trickle")])
    assert (code, out) == (1, "") and err.startswith("the response took longer than 0.3 s")


def test_error_text_hides_secret_and_host():
    assert mt.error_text(mt.Reported(f"odd: {TOKEN}"), TOKEN) == "odd: ***"
    assert mt.error_text(urllib.error.URLError("api.example.com: Name or service not known"), None) == "URLError"
    refused = urllib.error.URLError(ConnectionRefusedError(111, "refused by api.example.com"))
    assert mt.error_text(refused, None) == "URLError: ConnectionRefusedError"
    assert mt.error_text(ValueError("https://api.example.com/?api_key=X"), None) == "ValueError"


# --- command ---

def test_command_metric_runs_in_the_config_folder(tmp_path, capsys):
    (tmp_path / "my").mkdir()
    (tmp_path / "my" / "count.txt").write_text("41\n", encoding="utf-8")
    argv = ["--key", "stars", "--command", _cmd("print(int(open('my/count.txt').read()) + 1)"),
            "--cwd", str(tmp_path)]
    code, out, err = _run(capsys, argv)
    assert (code, err) == (0, "")
    snap = json.loads(out)
    assert (snap["source"], snap["data"], snap["errors"]) == ("metric-stars", {"value": 42}, {})


def test_command_failure_reports_exit_code_not_its_stderr(capsys):
    noisy = "import sys; print('Traceback: token=STDERR-SECRET-7', file=sys.stderr); print(5); sys.exit(3)"
    code, out, err = _run(capsys, ["--key", "stars", "--command", _cmd(noisy)])
    assert (code, out, err) == (1, "", "the command exited with code 3")


@pytest.mark.parametrize("printed", ["hello", "1 234", "42\n43", ""])
def test_command_output_that_is_not_a_number(capsys, printed):
    code, out, err = _run(capsys, ["--key", "stars", "--command", _cmd(f"import sys; sys.stdout.write({printed!r})")])
    assert (code, out, err) == (1, "", "the command did not print a number: print only the number, e.g. 42")


def test_command_over_its_time_is_killed(capsys, monkeypatch):
    monkeypatch.setattr(mt, "COMMAND_TIMEOUT", 0.5)
    started = time.monotonic()
    code, out, err = _run(capsys, ["--key", "stars", "--command", _cmd("import time; time.sleep(30)")])
    assert (code, out, err) == (1, "", "the command took longer than 0.5 s")
    assert time.monotonic() - started < 15


def test_command_that_cannot_start(capsys, tmp_path):
    argv = ["--key", "stars", "--command", json.dumps([str(tmp_path / "no-such-program")])]
    assert _run(capsys, argv) == (1, "", "the command did not start: FileNotFoundError")


def test_command_with_huge_output_is_stopped(capsys, monkeypatch):
    monkeypatch.setattr(mt, "MAX_BYTES", 1000)
    code, out, err = _run(capsys, ["--key", "stars", "--command", _cmd("print('7' * 100000)")])
    assert (code, out, err) == (1, "", "the command's output is larger than 1 MiB")


def test_command_runs_without_console_window_flag(capsys, monkeypatch):
    # on Windows CREATE_NO_WINDOW, other OSes have no flags (Popen accepts only 0 there)
    seen = []
    real = subprocess.Popen
    monkeypatch.setattr(mt.subprocess, "Popen", lambda *a, **kw: seen.append(kw) or real(*a, **kw))
    assert _run(capsys, ["--key", "stars", "--command", _cmd("print(5)")])[0] == 0
    assert [kw["creationflags"] for kw in seen] == [mt.NO_WINDOW]
    assert mt.NO_WINDOW == (0x08000000 if sys.platform == "win32" else 0)


@pytest.mark.skipif(sys.platform != "win32", reason="a console window exists only on Windows")
def test_command_from_console_less_runner_opens_no_window(tmp_path):
    # the runner under Task Scheduler is pythonw.exe without a console: a console command without
    # CREATE_NO_WINDOW would get its own visible window on every run. The command prints 1 if it has one
    probe = ("import ctypes; h = ctypes.windll.kernel32.GetConsoleWindow(); "
             "print(int(bool(h) and bool(ctypes.windll.user32.IsWindowVisible(h))))")
    out = tmp_path / "snapshot.json"
    with out.open("wb") as fh:
        subprocess.run([sys.executable, str(COLLECTORS / "metric.py"), "--key", "probe",
                        "--command", json.dumps([sys.executable, "-c", probe])],
                       stdout=fh, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                       creationflags=subprocess.DETACHED_PROCESS, timeout=60)
    assert json.loads(out.read_text(encoding="utf-8"))["data"] == {"value": 0}


# --- arguments and the file itself ---

HTTPS = "https://api.example.com/v1/stats"


@pytest.mark.parametrize("argv", [
    [],
    ["--key", "x"],
    ["--key", "Bad-Key", "--url", HTTPS],
    ["--key", "x", "--url", HTTPS, "--command", '["python"]'],
    ["--key", "x", "--url", "http://api.example.com/?api_key=ARG-SECRET-1"],
    ["--key", "x", "--url", HTTPS, "--header", "Authorization"],
    ["--key", "x", "--url", HTTPS, "--creds", "k.txt"],
    ["--key", "x", "--url", HTTPS, "--header", "Bad Header", "--creds", "k.txt"],
    ["--key", "x", "--url", HTTPS, "--path", "data..subscribers"],
    ["--key", "x", "--url", HTTPS, "--cwd", "."],
    ["--key", "x", "--command", '["python", "c.py"]', "--path", "a.b"],
    ["--key", "x", "--command", "python c.py"],
    ["--key", "x", "--command", "[]"],
])
def test_bad_arguments_are_usage_exit_2(capsys, argv):
    code, out, err = _run(capsys, argv)
    assert (code, out) == (2, "") and err.startswith("usage: metric.py") and "ARG-SECRET-1" not in err


def test_runs_as_a_script_on_its_own():
    proc = subprocess.run([sys.executable, str(COLLECTORS / "metric.py"), "--key", "stars", "--command", _cmd("print(5)")],
                          capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert (proc.returncode, proc.stderr) == (0, "") and json.loads(proc.stdout)["data"] == {"value": 5}


def test_collector_carries_reference_snippet_verbatim():
    snippet = (COLLECTORS / "common_snippet.md").read_text(encoding="utf-8")
    [code] = re.findall(r"```python\n(.*?)```", snippet, flags=re.S)
    [redact] = re.findall(r"```python redact\n(.*?)```", snippet, flags=re.S)
    source = (COLLECTORS / "metric.py").read_text(encoding="utf-8")
    assert code in source and redact in source
    assert source.count("def redact") == 1 and source.count("SECRET_HEAD = ") == 1


def test_collector_is_stdlib_only_and_never_formats_an_exception():
    """The metric works without requests; an exception text (str(e), f"{e}") may carry a URL with a key."""
    tree = ast.parse((COLLECTORS / "metric.py").read_text(encoding="utf-8"))
    imported = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
                for alias in node.names}
    imported |= {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert imported <= set(sys.stdlib_module_names)
    # Reported is our own failure with a safe text; no other caught exception goes into a text
    caught = [node for node in ast.walk(tree) if isinstance(node, ast.ExceptHandler) and node.name
              and not (isinstance(node.type, ast.Name) and node.type.id == "Reported")]
    assert caught
    for handler in caught:
        for node in ast.walk(ast.Module(body=handler.body, type_ignores=[])):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) in ("str", "repr", "format"):
                assert not any(isinstance(arg, ast.Name) and arg.id == handler.name for arg in node.args)
            if isinstance(node, ast.FormattedValue):
                assert not (isinstance(node.value, ast.Name) and node.value.id == handler.name)


# --- config ---

def _table(base: dict, drop=(), **changes) -> dict:
    table = {k: v for k, v in base.items() if k not in drop}
    table.update(changes)
    return table


def test_metric_tables_are_parsed_in_config_order():
    news, stars = config.from_dict({"metrics": [URL_METRIC, CMD_METRIC]}).metrics
    assert (news.key, news.title, news.url, news.path, news.header, news.secret, news.label, news.link,
            news.color, news.plan) == ("newsletter", "Newsletter", "https://api.example.com/v1/stats",
                                       "data.subscribers", "Authorization", "newsletter.txt", "subscribers",
                                       "https://example.com", "#a3e635", "hourly")
    assert (stars.command, stars.url, stars.path, stars.header, stars.secret, stars.label, stars.link,
            stars.color, stars.plan) == (("python", "my/count.py"), None, "", None, None, None, None, None, "daily")
    # tracebacks print repr: your addresses and commands (they may hold a key) are not there
    assert "api.example.com" not in repr(news) and "count.py" not in repr(stars)


def test_local_http_and_empty_path_are_allowed():
    for url in ("http://127.0.0.1:8080/stats", "http://localhost/stats"):
        [m] = config.from_dict({"metrics": [{"key": "local", "title": "Local", "url": url, "path": ""}]}).metrics
        assert m.url == url and m.path == ""


@pytest.mark.parametrize("table, text", [
    (_table(URL_METRIC, units="pcs"), "metrics[1]: unknown keys: units"),
    (_table(URL_METRIC, key="News"), "metrics[1].key"),
    (_table(URL_METRIC, key="news-letter"), "metrics[1].key"),
    (_table(URL_METRIC, key="a" * 31), "up to 30 characters"),
    (_table(URL_METRIC, drop=("key",)), "metrics[1].key"),
    (_table(URL_METRIC, drop=("title",)), "metrics.newsletter.title"),
    (_table(URL_METRIC, title="  "), "metrics.newsletter.title"),
    (_table(URL_METRIC, command=["python", "c.py"]), "exactly one of url and command"),
    (_table(URL_METRIC, drop=("url", "path", "header", "secret")), "exactly one of url and command"),
    (_table(URL_METRIC, url="http://api.example.com/stats?api_key=CFG-SECRET-1"), "metrics.newsletter.url"),
    (_table(URL_METRIC, url="ftp://api.example.com/stats"), "metrics.newsletter.url"),
    (_table(URL_METRIC, url="https://api.example.com/a b"), "metrics.newsletter.url"),
    (_table(URL_METRIC, path="data..subscribers"), "metrics.newsletter.path"),
    (_table(URL_METRIC, drop=("secret",)), "header without secret"),
    (_table(URL_METRIC, drop=("header",)), "secret without header"),
    (_table(URL_METRIC, secret="../keys/newsletter.txt"), "metrics.newsletter.secret"),
    (_table(URL_METRIC, header="Bad Header"), "metrics.newsletter.header"),
    (_table(URL_METRIC, color="#fff"), "metrics.newsletter.color"),
    (_table(URL_METRIC, color="red"), "metrics.newsletter.color"),
    (_table(URL_METRIC, plan="weekly"), "metrics.newsletter.plan"),
    (_table(URL_METRIC, plan="site"), "metrics.newsletter.plan"),
    (_table(URL_METRIC, link="http://example.com"), "metrics.newsletter.link"),
    (_table(CMD_METRIC, command=[]), "metrics.stars.command"),
    (_table(CMD_METRIC, command="python my/count.py"), "metrics.stars.command"),
    (_table(CMD_METRIC, command=["python", 1]), "metrics.stars.command"),
    (_table(CMD_METRIC, path="a.b"), "only work with url"),
])
def test_bad_metric_table_is_explained(table, text):
    with pytest.raises(ConfigError) as e:
        config.from_dict({"metrics": [table]})
    assert text in str(e.value)
    assert "CFG-SECRET-1" not in str(e.value) and "my/count.py" not in str(e.value)


def test_duplicate_key_and_non_array_metrics_are_explained():
    with pytest.raises(ConfigError, match="metrics.newsletter: duplicate key"):
        config.from_dict({"metrics": [URL_METRIC, _table(CMD_METRIC, key="newsletter")]})
    with pytest.raises(ConfigError, match="metrics: expected an array of tables"):
        config.from_dict({"metrics": {"key": "x"}})


def test_metrics_load_from_toml_with_the_config_folder_as_base(tmp_path):
    path = tmp_path / "cfg" / "config.toml"
    path.parent.mkdir()
    path.write_text('[[metrics]]\nkey = "stars"\ntitle = "Stars"\ncommand = ["python", "my/count.py"]\n\n'
                    '[[metrics]]\nkey = "chat"\ntitle = "Chat"\nurl = "https://api.example.com/chat"\n'
                    'path = "result.members"\nplan = "hourly"\n', encoding="utf-8")
    cfg = config.load(path)
    assert [(m.key, m.plan) for m in cfg.metrics] == [("stars", "daily"), ("chat", "hourly")]
    assert cfg.base_dir == path.parent.resolve()


def test_example_metrics_parse_once_uncommented():
    """The example in config.example.toml is what a person uncomments: it must parse."""
    text = (ROOT / "config.example.toml").read_text(encoding="utf-8")
    tail = text[text.index("# [[metrics]]"):].splitlines()
    block = "\n".join(line[2:] if line.startswith("# ") else "" for line in tail)
    news, stars = config.from_dict(tomllib.loads(block)).metrics
    assert (news.key, news.header, news.secret, news.plan) == ("newsletter", "Authorization", "newsletter.txt", "daily")
    assert stars.command is not None and stars.url is None


# --- jobs ---

def test_metric_jobs_are_dynamic_and_follow_config(tmp_path):
    cfg = make_config(tmp_path, {"habr": {"login": "example_user"}}, metrics=[URL_METRIC, CMD_METRIC])
    assert [job.key for job in jobs.enabled(cfg)] == ["habr", "metric-newsletter", "metric-stars"]
    assert [job.key for job in jobs.enabled(cfg, "hourly")] == ["metric-newsletter"]
    assert [job.key for job in jobs.enabled(cfg, "daily")] == ["habr", "metric-stars"]
    news = jobs.find(cfg, "metric-newsletter")
    assert (news.source, news.script, news.plan, news.timeout, news.title, news.stale_h) == (
        "metrics", "metric.py", "hourly", 60, "Newsletter", 26)
    assert jobs.find(cfg, "metric-stars").plan == "daily"
    assert jobs.find(cfg, "metric-nope") is None and jobs.find(cfg, "habr") is jobs.BY_KEY["habr"]
    assert "api.example.com" not in repr(news)
    assert [job.key for job in jobs.enabled(make_config(tmp_path, {}, metrics=[CMD_METRIC]))] == ["metric-stars"]
    assert "metric-newsletter" not in jobs.BY_KEY            # the static list knows no metrics


def test_metric_job_args_are_accepted_by_the_collector(tmp_path, monkeypatch):
    """The address is not in the arguments but in the job's env (any user of the machine sees a process's
    command line): the collector takes it from the environment variable with --url-from-env."""
    odd = _table(URL_METRIC, key="odd", path="-1.count", drop=("header", "secret"))   # a path with "-" is not a flag
    cfg = make_config(tmp_path, {}, metrics=[URL_METRIC, CMD_METRIC, odd])
    news, stars, odd_job = jobs.metric_jobs(cfg)
    assert jobs.args(news, cfg) == ["--creds", str(cfg.secrets_dir / "newsletter.txt"), "--key", "newsletter",
                                    "--url-from-env", "--path=data.subscribers", "--header", "Authorization"]
    assert news.env == ((jobs.METRIC_URL_ENV, "https://api.example.com/v1/stats"),)
    assert jobs.args(stars, cfg) == ["--key", "stars", "--command", '["python", "my/count.py"]',
                                     "--cwd", str(tmp_path.resolve())]
    assert stars.env == ()
    assert jobs.missing_files(news, cfg) == ["newsletter.txt"] and jobs.missing_files(stars, cfg) == []
    assert jobs.METRIC_URL_ENV == mt.URL_ENV
    monkeypatch.setenv(*news.env[0])
    parsed = mt.parse_args(jobs.args(news, cfg))
    assert (parsed.url, parsed.creds) == ("https://api.example.com/v1/stats", str(cfg.secrets_dir / "newsletter.txt"))
    assert mt.parse_args(jobs.args(stars, cfg)).command == ["python", "my/count.py"]
    monkeypatch.setenv(*odd_job.env[0])
    assert mt.parse_args(jobs.args(odd_job, cfg)).path == "-1.count"


def test_url_from_env_reads_the_address_from_environment(server, capsys, monkeypatch):
    server.routes["/v1/stats"] = lambda h: h.reply(200, {"data": {"subscribers": 1234}})
    monkeypatch.setenv(mt.URL_ENV, server.url("/v1/stats?api_key=ENV-SECRET-1"))
    code, out, err = _run(capsys, ["--key", "newsletter", "--url-from-env", "--path", "data.subscribers"])
    assert (code, err) == (0, "") and json.loads(out)["data"] == {"value": 1234}
    assert server.hits[0]["path"] == "/v1/stats?api_key=ENV-SECRET-1"


@pytest.mark.parametrize("value, problem", [
    (None, f"the environment variable {mt.URL_ENV} is not set"),
    ("", f"the environment variable {mt.URL_ENV} is not set"),
    ("http://api.example.com/?api_key=ENV-SECRET-1", f"the environment variable {mt.URL_ENV}: expected an https://"),
    ("ftp://api.example.com/?api_key=ENV-SECRET-1", f"the environment variable {mt.URL_ENV}: expected an https://"),
])
def test_url_from_env_checks_the_address_like_url_and_never_prints_it(capsys, monkeypatch, value, problem):
    if value is None:
        monkeypatch.delenv(mt.URL_ENV, raising=False)
    else:
        monkeypatch.setenv(mt.URL_ENV, value)
    code, out, err = _run(capsys, ["--key", "x", "--url-from-env"])
    assert (code, out) == (2, "") and err.startswith("usage: metric.py") and problem in err
    assert "ENV-SECRET-1" not in err and "api.example.com" not in err


@pytest.mark.parametrize("extra", [["--url", HTTPS], ["--command", '["python"]'], ["--cwd", "."]])
def test_url_from_env_goes_alone_like_url(capsys, monkeypatch, extra):
    monkeypatch.setenv(mt.URL_ENV, HTTPS)
    code, out, err = _run(capsys, ["--key", "x", "--url-from-env", *extra])
    assert (code, out) == (2, "") and err.startswith("usage: metric.py")


# --- runner ---

def _config_file(tmp_path, body: str) -> list[str]:
    path = tmp_path / "config.toml"
    path.write_text(body, encoding="utf-8")
    return ["--config", str(path)]


def test_run_one_collects_a_command_metric_end_to_end(tmp_path):
    (tmp_path / "my").mkdir()
    (tmp_path / "my" / "count.py").write_text("print(42)\n", encoding="utf-8")
    argv = _config_file(tmp_path, f'[[metrics]]\nkey = "stars"\ntitle = "Stars"\n'
                                  f'command = [{json.dumps(sys.executable)}, "my/count.py"]\n')
    assert run.main(argv + ["one", "metric-stars"]) == 0
    [line] = (tmp_path / "data" / "metric-stars.jsonl").read_text(encoding="utf-8").splitlines()
    snap = json.loads(line)
    assert (snap["source"], snap["data"]) == ("metric-stars", {"value": 42})
    status = json.loads((tmp_path / "data" / "status.json").read_text(encoding="utf-8"))
    assert status["metric-stars"]["last_ok"] and status["metric-stars"]["last_error"] is None
    assert not (tmp_path / "data" / run.LOCK_NAME).exists()


def test_run_one_url_metric_keeps_its_address_out_of_command_line_log_and_status(tmp_path, server, monkeypatch,
                                                                              capsys):
    """The address with a key reaches the collector through the environment: it is not in the process's
    command line (ps), the run log or status.json, neither on success nor on failure."""
    server.routes["/v1/stats"] = lambda h: h.reply(200, {"data": {"subscribers": 1234}})
    server.routes["/v1/broken"] = lambda h: h.reply(500, {"error": {"message": "down"}})
    launched = []
    real_run = run.subprocess.run

    def spy(cmd, **kw):
        launched.append((cmd, kw["env"]))
        return real_run(cmd, **kw)

    monkeypatch.setattr(run.subprocess, "run", spy)
    monkeypatch.delenv(jobs.METRIC_URL_ENV, raising=False)
    for key, route, code in (("news", "/v1/stats", 0), ("broken", "/v1/broken", 1)):
        url = server.url(f"{route}?api_key=ENV-SECRET-1")
        argv = _config_file(tmp_path, f'[[metrics]]\nkey = "{key}"\ntitle = "Newsletter"\nurl = "{url}"\n'
                                      'path = "data.subscribers"\n')
        assert run.main(argv + ["one", f"metric-{key}"]) == code
        cmd, env = launched[-1]
        assert env[jobs.METRIC_URL_ENV] == url and "--url-from-env" in cmd
        assert not any("ENV-SECRET-1" in part or "/v1/" in part for part in cmd)
    snap = json.loads((tmp_path / "data" / "metric-news.jsonl").read_text(encoding="utf-8"))
    assert snap["data"] == {"value": 1234}
    status = (tmp_path / "data" / "status.json").read_text(encoding="utf-8")
    assert json.loads(status)["metric-broken"]["last_error"] == "HTTPError HTTP 500"
    out, err = capsys.readouterr()
    for text in (status, out, err):
        assert "ENV-SECRET-1" not in text and "127.0.0.1" not in text
    assert jobs.METRIC_URL_ENV not in os.environ


def test_run_one_url_metric_without_its_secret_file_is_not_launched(tmp_path, monkeypatch):
    monkeypatch.setattr(run, "run_collector", lambda *a, **kw: pytest.fail("no collector run without the key file"))
    argv = _config_file(tmp_path, '[[metrics]]\nkey = "newsletter"\ntitle = "Newsletter"\n'
                                  'url = "https://api.example.com/v1/stats"\nheader = "Authorization"\n'
                                  'secret = "newsletter.txt"\n')
    assert run.main(argv + ["one", "metric-newsletter"]) == 1
    status = json.loads((tmp_path / "data" / "status.json").read_text(encoding="utf-8"))
    assert status["metric-newsletter"]["last_error"] == "missing in the secrets folder: newsletter.txt"
    assert run.main(argv + ["one", "metric-other"]) == 2


def test_plans_run_metrics_by_their_plan_after_platforms(tmp_path, monkeypatch):
    order = []
    monkeypatch.setattr(run, "run_job", lambda job, config, extra=None: order.append(job.key) or True)
    monkeypatch.setattr(run, "render", lambda config: order.append("render") or True)
    cfg = make_config(tmp_path, {"telegram": {"channel": "example_channel"}}, metrics=[URL_METRIC, CMD_METRIC])
    assert run.run_plans(cfg, ["hourly"]) == 0
    assert order == ["telegram", "metric-newsletter", "render"]
    order.clear()
    assert run.run_plans(cfg, ["daily"]) == 0
    assert order == ["telegram-stats", "metric-stars", "render"]


def test_check_lists_metrics_and_their_missing_secret_without_reading_it(tmp_path, capsys):
    cfg = make_config(tmp_path, {}, metrics=[URL_METRIC, CMD_METRIC])
    assert run.check(cfg) == 1
    out = capsys.readouterr().out
    assert 'custom metrics: metric-newsletter "Newsletter", metric-stars "Stars"' in out
    assert re.search(r"metric-newsletter +hourly .*missing: file newsletter\.txt", out)
    assert re.search(r"metric-stars +daily ", out) and "api.example.com" not in out
    cfg.secrets_dir.mkdir(parents=True)
    (cfg.secrets_dir / "newsletter.txt").write_text(TOKEN, encoding="utf-8")
    assert run.check(cfg) == 0 and TOKEN not in capsys.readouterr().out


# --- the card in data.json ---

def _ctx(tmp_path, *tables):
    """Ctx with the platform habr (no snapshots) and the metrics tables."""
    (tmp_path / "data").mkdir()
    return make_ctx(tmp_path / "data", sources={"habr": {"login": "example_user"}}, metrics=list(tables))


def _history(ctx, key: str, days: int, start: int = 1000, step: int = 10) -> None:
    """A snapshot at 17:00 local time (10:00 UTC) on each of days days up to today; +step a day.
    Today's value is start + step·(days − 1)."""
    for back in range(days - 1, -1, -1):
        day = series.date_add(ctx.today, -back)
        append_snapshot(ctx, f"metric-{key}", f"{day}T10:00:00+00:00", {"value": start + step * (days - 1 - back)})


def _period(values: dict) -> dict:
    return {w: [{"label": "growth", "value": values[w], "hint": None}] for w in blocks.WINDOWS}


def test_metric_cards_follow_platforms_in_config_order(tmp_path):
    ctx = _ctx(tmp_path, URL_METRIC, CMD_METRIC)
    _history(ctx, "newsletter", 120)
    data = render.build(ctx)
    assert data["order"] == ["habr", "m_newsletter", "m_stars"]
    assert data["colors"]["m_newsletter"] == "#a3e635" and data["colors"]["m_stars"] == metrics.PALETTE[1]
    card = data["cards"]["m_newsletter"]
    assert (card["kind"], card["title"], card["handle"], card["audience"]) == ("metric", "Newsletter", "", 2190)
    assert (card["audience_label"], card["link"]) == ("subscribers", "https://example.com")
    # 120 days of history: all three windows are real, 90 included
    assert card["delta"] == {"7": 70, "30": 300, "90": 900} and list(card["delta"]) == list(blocks.WINDOWS)
    assert card["period"] == _period({"7": 70, "30": 300, "90": 900})
    assert len(card["spark"]) == blocks.SPARK_DAYS and card["spark"][-1] == [ctx.today, 2190]
    assert card["spark"][0] == [series.date_add(ctx.today, -(blocks.SPARK_DAYS - 1)), 2190 - 10 * (blocks.SPARK_DAYS - 1)]
    assert card["captured_at"] == f"{ctx.today}T10:00:00+00:00" and card["notes"] == []
    assert data["cards"]["m_stars"]["audience_label"] == "value" and data["cards"]["m_stars"]["link"] is None
    json.dumps(data, allow_nan=False)                     # data.json without NaN and Infinity


def test_metrics_stay_out_of_audience_charts_posts_and_content(tmp_path):
    ctx = _ctx(tmp_path, URL_METRIC)
    _history(ctx, "newsletter", 10)
    data = render.build(ctx)
    assert set(data["posts"]) == {"habr"} and set(data["charts"]["followers_daily"]) == {"habr"}
    audience = data["overview"]["audience"]
    assert audience["total"] == 0 and audience["skipped_total"] == ["habr"]     # the metric's 1090 is not followers
    assert set(data["overview"]["content_weeks"]["series"]) == {"habr"}
    assert [row["key"] for row in data["health"]] == ["habr", "metric-newsletter"]


@pytest.mark.parametrize("days, known, note", [
    (91, {"7": 70, "30": 300, "90": 900}, None),          # the first snapshot exactly 90 days ago: the window is covered
    (90, {"7": 70, "30": 300, "90": None}, "snapshots since 22 Jul 2026: growth over 90 days appears once "
                                           "the history covers the window"),
    (20, {"7": 70, "30": None, "90": None}, "snapshots since 30 Sep 2026: growth over 30 and 90 days appears "
                                            "once the history covers the window"),
    (1, {"7": None, "30": None, "90": None}, "snapshots since 19 Oct 2026: growth over 7, 30 and 90 days "
                                             "appears once the history covers the window"),
])
def test_window_growth_appears_only_when_own_history_covers_it(tmp_path, days, known, note):
    """The service returns only "now": growth for a window comes from your own snapshots, nothing is filled in."""
    ctx = _ctx(tmp_path, CMD_METRIC)
    _history(ctx, "stars", days)
    card = render.build(ctx)["cards"]["m_stars"]
    assert card["delta"] == known and card["period"] == _period(known)
    assert card["notes"] == ([note] if note else [])
    assert card["audience"] == 1000 + 10 * (days - 1)


def test_metric_without_snapshots_is_an_empty_card_not_an_error(tmp_path):
    ctx = _ctx(tmp_path, CMD_METRIC)
    card = render.build(ctx)["cards"]["m_stars"]
    assert "error" not in card and card["audience"] is None and card["captured_at"] is None
    assert card["delta"] == {w: None for w in blocks.WINDOWS} and card["period"] == _period(card["delta"])
    assert all(value is None for _, value in card["spark"])
    # no snapshots, and the command lacks nothing: the note says when the first one appears (render._no_snapshots_note)
    assert card["notes"] == [render.FIRST_RUN]


def test_broken_and_foreign_snapshots_are_skipped(tmp_path):
    """A snapshot without a number (broken, of another format), with NaN, with an integer over 1e308 or a
    broken timestamp is a hole in the series, not an error tile and not Infinity on the page."""
    ctx = _ctx(tmp_path, CMD_METRIC)
    key, yesterday = "metric-stars", series.date_add(ctx.today, -1)
    append_snapshot(ctx, key, f"{yesterday}T10:00:00+00:00", {"value": 100})
    for data in ({}, {"value": "12"}, {"value": None}, {"value": True}, {"value": float("nan")},
                 {"value": 10 ** 400}, {"count": 5}, "oops"):
        append_snapshot(ctx, key, f"{ctx.today}T10:00:00+00:00", data)
    append_snapshot(ctx, key, "yesterday", {"value": 999})
    data = render.build(ctx)
    card = data["cards"]["m_stars"]
    assert card["audience"] == 100 and card["spark"][-2:] == [[yesterday, 100], [ctx.today, None]]
    json.dumps(data, allow_nan=False)


def test_own_day_close_is_the_last_snapshot_of_the_day(tmp_path):
    """An hourly metric: the day's value is the last one before local midnight (UTC+7)."""
    ctx = _ctx(tmp_path, URL_METRIC)
    key = "metric-newsletter"
    for captured, value in (("2026-10-18T01:00:00+00:00", 10), ("2026-10-18T16:00:00+00:00", 12),
                            ("2026-10-18T17:30:00+00:00", 15), ("2026-10-19T05:00:00+00:00", 16)):
        append_snapshot(ctx, key, captured, {"value": value})
    card = render.build(ctx)["cards"]["m_newsletter"]
    assert card["spark"][-2:] == [["2026-10-18", 12], ["2026-10-19", 16]]
    assert (card["audience"], card["today"]) == (16, 4)


def test_one_crashing_metric_does_not_break_the_page(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path, URL_METRIC, CMD_METRIC)
    _history(ctx, "newsletter", 3)
    real = metrics.daily

    def daily(ctx, m):
        if m.key == "stars":
            raise RuntimeError("broken")
        return real(ctx, m)

    monkeypatch.setattr(metrics, "daily", daily)
    data = render.build(ctx)
    assert data["cards"]["m_stars"] == {"error": "RuntimeError: broken"}
    assert data["cards"]["m_newsletter"]["audience"] == 1020 and "error" not in data["cards"]["habr"]
    assert data["order"] == ["habr", "m_newsletter", "m_stars"] and isinstance(data["health"], list)


def test_link_without_https_is_dropped_even_from_code_built_metric(tmp_path):
    ctx = _ctx(tmp_path)
    m = Metric(key="stars", title="Stars", command=("python",), link="http://example.com")
    assert metrics.card(ctx, m)["link"] is None


# --- health ---

def test_health_rows_for_metrics_use_title_and_26_hours(tmp_path):
    ctx = _ctx(tmp_path, URL_METRIC, CMD_METRIC, _table(CMD_METRIC, key="chat", title="Chat"))
    append_snapshot(ctx, "metric-newsletter", (NOW - timedelta(hours=2)).isoformat(), {"value": 1})
    append_snapshot(ctx, "metric-stars", (NOW - timedelta(hours=30)).isoformat(), {"value": 5})
    (ctx.data_dir / "status.json").write_text(json.dumps(
        {"metric-stars": {"last_ok": None, "last_error": "the command exited with code 3",
                          "last_error_at": NOW.isoformat()}}), encoding="utf-8")
    rows = {row["key"]: row for row in health.rows(ctx)}
    assert list(rows) == ["habr", "metric-newsletter", "metric-stars", "metric-chat"]
    pick = ("title", "threshold_h", "status", "age_h", "last_error")
    assert tuple(rows["metric-newsletter"][k] for k in pick) == ("Newsletter", 26, "ok", 2.0, None)   # hourly: 26 h too
    assert tuple(rows["metric-stars"][k] for k in pick) == ("Stars", 26, "stale", 30.0, "the command exited with code 3")
    assert tuple(rows["metric-chat"][k] for k in pick) == ("Chat", 26, "missing", None, None)
