"""One-time Telegram sign-in for the dashboard collector: creates the session file.

    python collectors/tg_login.py --creds secrets/telegram.json --session secrets/telegram

The collector collectors/telegram.py talks to Telegram as your account: Telegram gives channel
statistics to an admin, not to a bot. For that it needs the session file `<session>.session`, which
this script creates after you sign in with your phone number and a code from Telegram. --creds is the
same key file as the collector's: {"api_id": number, "api_hash": string} from my.telegram.org.

A session gives the same access to the account as the app on your phone: never share the file and
never put it in git. Telegram lists it under "Settings → Devices"; if you end it there, the collector
reports "the Telegram session is not authorized", and you need to sign in again.

Without a subcommand: sign-in in the terminal with the number, the code and, if enabled, the cloud
password (input hidden). Subcommands: the same sign-in step by step, without an interactive terminal
(so an agent can run it):

    send-code --phone +…            Telegram sends a sign-in code
    sign-in --phone +… --code N     sign in with the code; cloud password needed -> exit code 2
    sign-in --password-stdin        the cloud password as the first line of stdin

Between the steps phone_code_hash is kept in <session>.login.json next to the session (on Linux and
macOS with mode 0600 from the moment it is created); the file is removed after sign-in. --creds and
--session may come before or after the subcommand. Exit codes: 0 done, 1 failure or invalid
arguments, 2 cloud password needed.

The number, the code and the password are never printed or saved: the output may end up in a log or
in a chat with an agent. Do not sign in while `run.py` is running: the collector opens the same session
file (database is locked).
"""
import argparse
import asyncio
import getpass
import json
import os
import sqlite3
import sys

EXIT_OK, EXIT_FAIL, EXIT_PASSWORD = 0, 1, 2
TRIES = 3                       # attempts to enter the code or the password in the terminal
SESSION_EXT = ".session"
STATE_EXT = ".login.json"
USAGE = ("tg_login.py --creds PATH --session PATH [send-code --phone … | sign-in --phone … --code … | "
         "sign-in --password-stdin]")
CREDS_FORMAT = 'the key file needs "api_id" (a number) and "api_hash" (a string) from my.telegram.org'
# The environment's Python from the repo root, for hints: bare python is often missing on macOS and Linux,
# and on Windows it is the global Python without telethon
VENV_PYTHON = r".venv\Scripts\python.exe" if os.name == "nt" else ".venv/bin/python"
NO_TELETHON = ("telethon is not installed: run Python from .venv; to install it there: "
               f"{VENV_PYTHON} -m pip install -r requirements.txt")
SESSION_LOCKED = ("the session file is in use by another process (database is locked); wait for run.py "
                  "to finish and try again")
# what to tell a person on common Telegram refusals; the rest is the type only
HINTS = {
    "PhoneNumberInvalidError": "number not accepted: use the international format, +<country code><number>",
    "PhoneCodeInvalidError": "wrong code",
    "PhoneCodeExpiredError": "the code has expired; request a new one",
    "PasswordHashInvalidError": "wrong cloud password",
}


class Reported(Exception):
    """Our own failure with a safe text: safe to print."""


class _Parser(argparse.ArgumentParser):
    """argparse that does not echo arguments: its error text could contain the phone number.

    Exit 1, not argparse's usual 2: here 2 means "cloud password needed".
    """

    def error(self, message):
        self.exit(EXIT_FAIL, f"tg_login.py: invalid arguments; usage: {USAGE}\n")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    # SUPPRESS: a flag not given to the subparser does not overwrite the same flag given before the subcommand
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--creds", default=argparse.SUPPRESS,
                        help='JSON file {"api_id": …, "api_hash": …} from my.telegram.org')
    common.add_argument("--session", default=argparse.SUPPRESS,
                        help="session file without the .session extension; the collector opens it")
    p = _Parser(prog="tg_login.py", parents=[common],
                description="Signs the dashboard collector in to your Telegram account. Without a subcommand: "
                            "sign-in in the terminal with your number, the code from Telegram and, if "
                            "enabled, the cloud password.")
    sub = p.add_subparsers(dest="cmd", metavar="[subcommand]", title="step-by-step sign-in, without a terminal")
    send = sub.add_parser("send-code", parents=[common], help="request a sign-in code")
    send.add_argument("--phone", required=True, help="number in international format, +<country code><number>")
    sign = sub.add_parser("sign-in", parents=[common], help="sign in with the code or the cloud password")
    sign.add_argument("--phone", help="the same number as in send-code")
    sign.add_argument("--code", help="the code from Telegram")
    sign.add_argument("--password-stdin", action="store_true", help="the cloud password as the first line of stdin")
    args = p.parse_args(argv)
    if not getattr(args, "creds", None) or not getattr(args, "session", None):
        p.error("--creds and --session are required")
    args.password_stdin = getattr(args, "password_stdin", False)
    if args.cmd == "sign-in" and not args.password_stdin and not (args.phone and args.code):
        p.error("sign-in: needs --phone and --code, or --password-stdin")
    return args


def session_file(session: str) -> str:
    """The path Telethon opens: it appends .session if it is missing."""
    return session if session.endswith(SESSION_EXT) else session + SESSION_EXT


def state_path(session: str) -> str:
    """<session>.login.json next to the session, so that the sign-in steps do not depend on the current folder."""
    return session_file(session)[:-len(SESSION_EXT)] + STATE_EXT


def load_creds(path: str) -> tuple[int, str]:
    """Key file -> (api_id, api_hash). The refusal text never quotes the file. The path is shown in full:
    only the person in their own terminal sees the output. The file is read as bytes: json itself
    recognizes UTF-8 with and without BOM, UTF-16 and UTF-32, which is what Notepad and PowerShell 5.1 write."""
    try:
        with open(path, "rb") as fh:
            creds = json.load(fh)
    except FileNotFoundError:
        raise Reported(f"key file {path} not found") from None
    except (OSError, ValueError) as e:      # ValueError: not JSON or not Unicode
        raise Reported(f"cannot read the key file: {type(e).__name__}") from None
    if not isinstance(creds, dict):
        raise Reported(CREDS_FORMAT)
    api_id, api_hash = creds.get("api_id"), creds.get("api_hash")
    if isinstance(api_id, str) and api_id.strip().isascii() and api_id.strip().isdecimal():
        api_id = int(api_id)                # the number from my.telegram.org is often pasted in quotes
    if (not isinstance(api_id, int) or isinstance(api_id, bool) or api_id <= 0
            or not isinstance(api_hash, str) or not api_hash.strip()):
        raise Reported(CREDS_FORMAT)
    return api_id, api_hash.strip()


def _private_file(path: str) -> None:
    """An empty file with mode 0600 from the moment it is created; if it exists, only the mode.

    fchmod on the fd covers an old file with other permissions (O_CREAT does not change them).
    POSIX permissions do not apply on Windows: the file is just created.
    """
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


def write_state(path: str, phone_code_hash: str) -> None:
    """<session>.login.json with mode 0600 from the moment it is created, not chmod after writing."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        if hasattr(os, "fchmod"):
            os.fchmod(fh.fileno(), 0o600)
        json.dump({"phone_code_hash": phone_code_hash}, fh)


def _remove(path: str) -> None:
    if os.path.exists(path):
        os.remove(path)


def _locked(e) -> bool:
    """The session file is SQLite: a second process on the same session gets "database is locked"."""
    return isinstance(e, sqlite3.OperationalError) and "locked" in str(e)


def _refusal(e) -> str:
    """The type, a hint and the FloodWait seconds: the exception text may contain the phone number."""
    if _locked(e):
        return SESSION_LOCKED
    name = type(e).__name__
    wait = getattr(e, "seconds", None)
    hint = f" — {HINTS[name]}" if name in HINTS else ""
    return f"Telegram refused: {name}{hint}" + (f" (wait {wait} s)" if wait else "")


async def _password(client, errors, ask_secret) -> int:
    for _ in range(TRIES):
        password = ask_secret("Telegram cloud password (input is hidden): ")
        try:
            await client.sign_in(password=password)
            return EXIT_OK
        except errors.PasswordHashInvalidError:
            print("wrong password; try again")
    print(f"wrong password {TRIES} times; run the sign-in again")
    return EXIT_FAIL


async def _interactive(client, errors, ask, ask_secret) -> int:
    """Sign-in in the terminal: the number, the code and, if needed, the cloud password."""
    phone = ask("Account phone number in international format (+…): ").strip()
    if not phone:
        print("no number entered")
        return EXIT_FAIL
    sent = await client.send_code_request(phone)
    print("sign-in code sent: it arrives in Telegram on your other device or by SMS")
    for _ in range(TRIES):
        code = ask("Code from Telegram: ").strip()
        try:
            await client.sign_in(phone=phone, code=code, phone_code_hash=sent.phone_code_hash)
            return EXIT_OK
        except errors.PhoneCodeInvalidError:
            print("wrong code; check it and try again")
        except errors.SessionPasswordNeededError:
            return await _password(client, errors, ask_secret)
    print(f"wrong code {TRIES} times; run the sign-in again")
    return EXIT_FAIL


async def _signed_in(client, session: str) -> int:
    """Signed in: remove the steps file, close the session's permissions, say which account signed in."""
    _remove(state_path(session))
    _private_file(session_file(session))
    me = await client.get_me()
    username = getattr(me, "username", None)
    print(f"signed in{' as @' + username if username else ''}; session: {session_file(session)}")
    return EXIT_OK


async def run(args, client, password: str | None = None, ask=input, ask_secret=getpass.getpass) -> int:
    from telethon import errors   # here: tests load the module without telethon

    state = state_path(args.session)
    try:
        await client.connect()
        if await client.is_user_authorized():
            _remove(state)
            print("the session is already authorized; no sign-in needed")
            return EXIT_OK
        if args.cmd is None:
            result = await _interactive(client, errors, ask, ask_secret)
        elif args.cmd == "send-code":
            sent = await client.send_code_request(args.phone)
            write_state(state, sent.phone_code_hash)
            print("code sent to Telegram; next: sign-in --phone … --code …")
            return EXIT_OK
        elif args.password_stdin:
            await client.sign_in(password=password)
            result = EXIT_OK
        else:
            try:
                with open(state, encoding="utf-8") as fh:
                    code_hash = json.load(fh)["phone_code_hash"]
            except FileNotFoundError:
                print(f"no {state}; run send-code first")
                return EXIT_FAIL
            try:
                await client.sign_in(phone=args.phone, code=args.code, phone_code_hash=code_hash)
            except errors.SessionPasswordNeededError:
                print("cloud password needed: sign-in --password-stdin, the password as the first line of stdin")
                return EXIT_PASSWORD
            result = EXIT_OK
        return await _signed_in(client, args.session) if result == EXIT_OK else result
    except EOFError:
        print("input is closed; without a terminal, sign in step by step: send-code, then sign-in")
        return EXIT_FAIL
    except Exception as e:   # RPCError and the rest: print only the type, not the text
        print(_refusal(e))
        return EXIT_FAIL
    finally:
        await client.disconnect()


def _utf8_output() -> None:
    """Non-ASCII text (paths, account names) in redirected Windows output: without this the code page
    breaks print."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    _utf8_output()
    try:
        args = parse_args(argv)
    except SystemExit as e:          # _Parser has already printed usage
        return e.code if isinstance(e.code, int) else EXIT_FAIL
    try:
        api_id, api_hash = load_creds(args.creds)
    except Reported as e:
        print(f"creds: {e}")
        return EXIT_FAIL
    password = None
    if args.password_stdin:
        password = sys.stdin.readline().rstrip("\r\n")
        if not password:
            print("empty password on stdin")
            return EXIT_FAIL
    try:
        from telethon import TelegramClient   # here: tests load the module without telethon
    except ImportError:
        print(NO_TELETHON)
        return EXIT_FAIL
    try:
        _private_file(session_file(args.session))   # folder and session file with mode 0600 before the key is written
        client = TelegramClient(args.session, api_id, api_hash, receive_updates=False)
    except Exception as e:           # cannot create the folder, the session is busy or corrupt: no network yet
        print(f"session {session_file(args.session)}: {SESSION_LOCKED if _locked(e) else type(e).__name__}")
        return EXIT_FAIL
    try:
        return asyncio.run(run(args, client, password))
    except KeyboardInterrupt:
        print("\nsign-in interrupted")
        return EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
