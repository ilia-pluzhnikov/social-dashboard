# tests/test_tg_login.py: the one-time sign-in collectors/tg_login.py: steps without a terminal, sign-in in the
# terminal, the 0600 steps file next to the session; the number, the code and the password are never printed
import asyncio
import json
import os
import sqlite3
import sys
import types

import pytest

from conftest import load_collector

login = load_collector("tg_login")
PHONE = "+15550000001"          # an invented number
CODE = "24680"
PASSWORD = "cloud-password-123"


def _fake_telethon():
    """The telethon module in the shape the sign-in script calls it (CI has no telethon)."""
    tl = types.ModuleType("telethon")

    class RPCError(Exception):
        pass

    class FloodWaitError(RPCError):
        def __init__(self, seconds): super().__init__(f"wait {seconds}"); self.seconds = seconds

    names = ("SessionPasswordNeededError", "PhoneCodeInvalidError", "PhoneCodeExpiredError",
             "PasswordHashInvalidError", "PhoneNumberInvalidError")
    tl.errors = types.SimpleNamespace(RPCError=RPCError, FloodWaitError=FloodWaitError,
                                      **{name: type(name, (RPCError,), {}) for name in names})
    return tl


class LoginClient:
    """A Telethon client without network. sign_in_errors: exceptions in turn, one per sign_in call."""

    def __init__(self, tl, *, authorized=False, sign_in_errors=(), code_error=None, username="example_user"):
        self.tl, self.authorized = tl, authorized
        self.sign_in_errors, self.code_error, self.username = list(sign_in_errors), code_error, username
        self.sent, self.signed, self.disconnected = [], [], False

    async def connect(self):
        pass

    async def is_user_authorized(self):
        return self.authorized

    async def send_code_request(self, phone):
        if self.code_error:
            raise self.code_error
        self.sent.append(phone)
        return types.SimpleNamespace(phone_code_hash="hash-from-telegram")

    async def sign_in(self, phone=None, code=None, *, password=None, phone_code_hash=None):
        self.signed.append({"phone": phone, "code": code, "password": password, "phone_code_hash": phone_code_hash})
        if self.sign_in_errors:
            raise self.sign_in_errors.pop(0)

    async def get_me(self):
        return types.SimpleNamespace(username=self.username, id=1)

    async def disconnect(self):
        self.disconnected = True


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A telethon stub and paths: session secrets/telegram, steps file secrets/telegram.login.json."""
    tl = _fake_telethon()
    monkeypatch.setitem(sys.modules, "telethon", tl)
    session = tmp_path / "secrets" / "telegram"
    return types.SimpleNamespace(tl=tl, session=session, state=tmp_path / "secrets" / "telegram.login.json",
                                 creds=tmp_path / "telegram.json", base=["--creds", str(tmp_path / "telegram.json"),
                                                                         "--session", str(session)])


def _no_secrets(text: str) -> None:
    for secret in (PHONE, PHONE[1:], CODE, PASSWORD):
        assert secret not in text


def _login(env, argv, client, capsys, password=None, answers=()):
    """run() with terminal answers (in order: number, code, password)."""
    queue = list(answers)
    ask = lambda prompt: queue.pop(0)          # noqa: E731
    code = asyncio.run(login.run(login.parse_args(env.base + argv), client, password, ask=ask, ask_secret=ask))
    out, err = capsys.readouterr()
    _no_secrets(out + err)
    return code, out


# --- steps without a terminal ---

def test_send_code_writes_state_next_to_session_0600_from_creation(env, capsys, monkeypatch):
    opened, real_open = [], os.open
    def spy(path, flags, mode=0o777, *a, **kw):
        opened.append((str(path), flags, mode))
        return real_open(path, flags, mode, *a, **kw)
    monkeypatch.setattr(login.os, "open", spy)
    client = LoginClient(env.tl)
    code, out = _login(env, ["send-code", "--phone", PHONE], client, capsys)
    assert code == 0 and client.sent == [PHONE] and client.disconnected and "code sent" in out
    assert json.loads(env.state.read_text(encoding="utf-8")) == {"phone_code_hash": "hash-from-telegram"}
    [(path, flags, mode)] = [o for o in opened if o[0] == str(env.state)]
    assert mode == 0o600 and flags & os.O_CREAT and flags & os.O_TRUNC and flags & os.O_WRONLY
    if os.name == "posix":
        assert env.state.stat().st_mode & 0o777 == 0o600


@pytest.mark.skipif(os.name != "posix", reason="file permissions are POSIX")
def test_send_code_tightens_leftover_state_file(env, capsys):
    env.state.parent.mkdir(parents=True)
    env.state.write_text("{}", encoding="utf-8"); env.state.chmod(0o644)
    _login(env, ["send-code", "--phone", PHONE], LoginClient(env.tl), capsys)
    assert env.state.stat().st_mode & 0o777 == 0o600


def test_already_authorized_session_needs_no_login(env, capsys):
    env.state.parent.mkdir(parents=True)
    env.state.write_text('{"phone_code_hash": "old"}', encoding="utf-8")    # an abandoned steps file
    client = LoginClient(env.tl, authorized=True)
    code, out = _login(env, ["send-code", "--phone", PHONE], client, capsys)
    assert code == 0 and client.sent == [] and not env.state.exists() and "already authorized" in out


def test_sign_in_by_code_removes_state(env, capsys):
    _login(env, ["send-code", "--phone", PHONE], LoginClient(env.tl), capsys)
    client = LoginClient(env.tl)
    code, out = _login(env, ["sign-in", "--phone", PHONE, "--code", CODE], client, capsys)
    assert code == 0 and not env.state.exists() and client.disconnected
    assert "signed in as @example_user" in out
    assert client.signed == [{"phone": PHONE, "code": CODE, "password": None,
                              "phone_code_hash": "hash-from-telegram"}]


def test_sign_in_needs_password_keeps_state(env, capsys):
    _login(env, ["send-code", "--phone", PHONE], LoginClient(env.tl), capsys)
    client = LoginClient(env.tl, sign_in_errors=[env.tl.errors.SessionPasswordNeededError(f"for {PHONE}")])
    code, out = _login(env, ["sign-in", "--phone", PHONE, "--code", CODE], client, capsys)
    assert code == 2 and env.state.exists() and "--password-stdin" in out


def test_sign_in_with_password_removes_state(env, capsys):
    _login(env, ["send-code", "--phone", PHONE], LoginClient(env.tl), capsys)
    client = LoginClient(env.tl)
    code, _ = _login(env, ["sign-in", "--password-stdin"], client, capsys, password=PASSWORD)
    assert code == 0 and not env.state.exists() and client.signed[0]["password"] == PASSWORD


def test_sign_in_without_state(env, capsys):
    code, out = _login(env, ["sign-in", "--phone", PHONE, "--code", "1"], LoginClient(env.tl), capsys)
    assert code == 1 and "send-code" in out


@pytest.mark.parametrize("error", ["rpc", "other"])
def test_errors_never_echo_the_phone(env, capsys, error):
    exc = env.tl.errors.FloodWaitError(60) if error == "rpc" else ValueError(f"bad phone {PHONE}")
    exc.args = (f"phone {PHONE} rejected",)
    client = LoginClient(env.tl, code_error=exc)
    code, out = _login(env, ["send-code", "--phone", PHONE], client, capsys)   # _login checks: no number
    assert code == 1 and client.disconnected
    expected = "FloodWaitError (wait 60 s)" if error == "rpc" else "ValueError"
    assert out.strip() == f"Telegram refused: {expected}"


def test_known_refusal_gets_a_human_hint(env, capsys):
    client = LoginClient(env.tl, code_error=env.tl.errors.PhoneNumberInvalidError(PHONE))
    code, out = _login(env, ["send-code", "--phone", PHONE], client, capsys)
    assert code == 1 and "international format" in out


# --- sign-in in the terminal ---

def test_interactive_login_with_code(env, capsys):
    client = LoginClient(env.tl)
    code, out = _login(env, [], client, capsys, answers=[f" {PHONE} ", CODE])
    assert code == 0 and client.sent == [PHONE] and client.disconnected
    assert client.signed == [{"phone": PHONE, "code": CODE, "password": None, "phone_code_hash": "hash-from-telegram"}]
    assert "signed in as @example_user" in out and not env.state.exists()


def test_interactive_login_retries_wrong_code_and_asks_cloud_password(env, capsys):
    errors = env.tl.errors
    client = LoginClient(env.tl, sign_in_errors=[errors.PhoneCodeInvalidError(), errors.SessionPasswordNeededError(),
                                                 errors.PasswordHashInvalidError()])
    code, out = _login(env, [], client, capsys, answers=[PHONE, "00000", CODE, "wrong", PASSWORD])
    assert code == 0 and [s["code"] for s in client.signed[:2]] == ["00000", CODE]
    assert [s["password"] for s in client.signed[2:]] == ["wrong", PASSWORD]
    assert "wrong code" in out and "wrong password" in out


def test_interactive_login_gives_up_after_three_wrong_codes(env, capsys):
    bad = env.tl.errors.PhoneCodeInvalidError
    client = LoginClient(env.tl, sign_in_errors=[bad(), bad(), bad()])
    code, out = _login(env, [], client, capsys, answers=[PHONE, "1", "2", "3"])
    assert code == 1 and len(client.signed) == 3 and "run the sign-in again" in out and client.disconnected


def test_interactive_login_without_terminal_points_to_steps(env, capsys):
    def closed(prompt):
        raise EOFError
    client = LoginClient(env.tl)
    code = asyncio.run(login.run(login.parse_args(env.base), client, ask=closed, ask_secret=closed))
    out = capsys.readouterr().out
    assert code == 1 and "send-code" in out and client.disconnected


def test_interactive_login_without_phone(env, capsys):
    client = LoginClient(env.tl)
    code, out = _login(env, [], client, capsys, answers=["  "])
    assert code == 1 and client.sent == [] and "no number entered" in out


# --- arguments ---

@pytest.mark.parametrize("argv", [["--phone", PHONE, "send-code"], ["send-code"], ["sign-in", "--phone", PHONE],
                                  ["send-code", "--phone", PHONE, "--code", PHONE],
                                  ["--creds", "c.json"], ["--session", "s"],
                                  ["send-code", "--phone", PHONE, "--creds", "c.json"]])
def test_bad_arguments_exit_1_without_echo(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        login.parse_args(argv)
    out, err = capsys.readouterr()
    assert exc.value.code == 1 and PHONE not in out + err and "send-code" in err


@pytest.mark.parametrize("argv", [["--creds", "c.json", "--session", "s", "send-code", "--phone", PHONE],
                                  ["send-code", "--phone", PHONE, "--creds", "c.json", "--session", "s"],
                                  ["--creds", "c.json", "send-code", "--session", "s", "--phone", PHONE]])
def test_creds_and_session_go_before_or_after_subcommand(argv):
    args = login.parse_args(argv)
    assert (args.cmd, args.creds, args.session, args.phone) == ("send-code", "c.json", "s", PHONE)


def test_state_file_sits_next_to_session_with_or_without_extension(tmp_path):
    for session in (tmp_path / "telegram", tmp_path / "telegram.session"):
        assert login.state_path(str(session)) == str(tmp_path / "telegram.login.json")


# --- main ---

def test_main_creates_private_session_where_asked(env, monkeypatch, capsys):
    made = []

    class Client(LoginClient):
        def __init__(self, session, api_id, api_hash, **kwargs):
            made.append((session, api_id, api_hash, kwargs))
            super().__init__(env.tl)

    env.tl.TelegramClient = Client
    env.creds.write_text(json.dumps({"api_id": 12345, "api_hash": "placeholder"}), encoding="utf-8")
    assert login.main(env.base + ["send-code", "--phone", PHONE]) == 0
    out, err = capsys.readouterr()
    _no_secrets(out + err)
    assert "placeholder" not in out + err and env.state.exists()
    assert made == [(str(env.session), 12345, "placeholder", {"receive_updates": False})]
    session_file = env.session.parent / "telegram.session"
    assert session_file.is_file()                       # the secrets folder exists, the session file made in advance
    if os.name == "posix":
        assert session_file.stat().st_mode & 0o777 == 0o600


def test_main_reads_password_from_stdin(env, monkeypatch, capsys):
    clients = []
    env.tl.TelegramClient = lambda *a, **kw: clients.append(LoginClient(env.tl)) or clients[-1]
    env.creds.write_text(json.dumps({"api_id": 12345, "api_hash": "placeholder"}), encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(readline=lambda: PASSWORD + "\r\n"))
    assert login.main(env.base + ["sign-in", "--password-stdin"]) == 0
    _no_secrets("".join(capsys.readouterr()))
    assert clients[0].signed[0]["password"] == PASSWORD


@pytest.mark.parametrize("payload", [None, '{"api_id": "x", "api_hash": "secret-hash-value"}', "not json"])
def test_main_with_missing_or_bad_creds_exits_1_without_echo(env, capsys, payload):
    env.tl.TelegramClient = lambda *a, **kw: pytest.fail("no client without keys")
    if payload is not None:
        env.creds.write_text(payload, encoding="utf-8")
    assert login.main(env.base) == 1
    out, err = capsys.readouterr()
    assert out.startswith("creds: ") and "secret-hash-value" not in out + err
    assert not (env.session.parent / "telegram.session").exists()


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])   # Notepad "UTF-8 with BOM", PowerShell 5.1
def test_creds_saved_with_bom_or_utf16_are_read(env, encoding):
    env.creds.write_text(json.dumps({"api_id": 12345, "api_hash": "placeholder"}), encoding=encoding)
    assert login.load_creds(str(env.creds)) == (12345, "placeholder")


def test_missing_telethon_points_to_venv_python(env, monkeypatch, capsys):
    env.creds.write_text(json.dumps({"api_id": 12345, "api_hash": "placeholder"}), encoding="utf-8")
    monkeypatch.setitem(sys.modules, "telethon", None)          # import telethon -> ImportError
    assert login.main(env.base) == 1
    venv = r".venv\Scripts\python.exe" if os.name == "nt" else ".venv/bin/python"
    assert capsys.readouterr().out.strip() == login.NO_TELETHON
    assert f"{venv} -m pip install -r requirements.txt" in login.NO_TELETHON


def test_main_reports_locked_session(env, capsys):
    def locked(*a, **kw):
        raise sqlite3.OperationalError("database is locked")
    env.tl.TelegramClient = locked
    env.creds.write_text(json.dumps({"api_id": 12345, "api_hash": "placeholder"}), encoding="utf-8")
    assert login.main(env.base) == 1
    assert login.SESSION_LOCKED in capsys.readouterr().out
