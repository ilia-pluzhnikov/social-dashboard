"""Разовый вход в Telegram для сборщика дашборда: создаёт файл сессии.

    python collectors/tg_login.py --creds secrets/telegram.json --session secrets/telegram

Сборщик collectors/telegram.py ходит в Telegram от вашего аккаунта: статистику канала Telegram
отдаёт администратору, а не боту. Для этого нужен файл сессии `<session>.session` — его создаёт
этот скрипт после входа по номеру телефона и коду из Telegram. --creds — тот же файл ключей, что у
сборщика: {"api_id": число, "api_hash": строка} с my.telegram.org.

Сессия даёт тот же доступ к аккаунту, что приложение на телефоне: файл никому не передавать и не
класть в git. В Telegram она видна в «Настройки → Устройства»; завершили её там — сборщик напишет
«сессия не авторизована», и вход нужно повторить.

Без подкоманды — вход в терминале: номер, код и, если включён, облачный пароль (ввод не виден).
Подкоманды — тот же вход по шагам, без терминала с вводом (так его может провести агент):

    send-code --phone +…            Telegram присылает код входа
    sign-in --phone +… --code N     вход по коду; нужен облачный пароль -> выход с кодом 2
    sign-in --password-stdin        облачный пароль первой строкой stdin

Между шагами phone_code_hash лежит в <session>.login.json рядом с сессией (в Linux и macOS —
с правами 0600 с момента создания), после входа файл удаляется. --creds и --session можно дать и
до подкоманды, и после неё. Коды выхода: 0 — готово, 1 — сбой или неверные аргументы, 2 — нужен
облачный пароль.

Номер, код и пароль не печатаются и не сохраняются: вывод может попасть в лог или в переписку с
агентом. Не входите, пока идёт `run.py`: сборщик открывает тот же файл сессии (database is locked).
"""
import argparse
import asyncio
import getpass
import json
import os
import sqlite3
import sys

EXIT_OK, EXIT_FAIL, EXIT_PASSWORD = 0, 1, 2
TRIES = 3                       # попыток ввести код или пароль в терминале
SESSION_EXT = ".session"
STATE_EXT = ".login.json"
USAGE = ("tg_login.py --creds ПУТЬ --session ПУТЬ [send-code --phone … | sign-in --phone … --code … | "
         "sign-in --password-stdin]")
CREDS_FORMAT = 'в файле ключей нужны "api_id" (число) и "api_hash" (строка) с my.telegram.org'
# Python окружения из корня репозитория — для подсказок: голого python в macOS и Linux часто нет,
# а в Windows это глобальный Python без telethon
VENV_PYTHON = r".venv\Scripts\python.exe" if os.name == "nt" else ".venv/bin/python"
NO_TELETHON = ("нет библиотеки telethon — запускайте Python из .venv; поставить в него: "
               f"{VENV_PYTHON} -m pip install -r requirements.txt")
SESSION_LOCKED = "файл сессии занят другим процессом (database is locked) — дождитесь конца run.py и повторите"
# что сказать человеку на частые отказы Telegram; остальные — только тип
HINTS = {
    "PhoneNumberInvalidError": "номер не принят: нужен международный формат, +<код страны><номер>",
    "PhoneCodeInvalidError": "код не подошёл",
    "PhoneCodeExpiredError": "код устарел — запросите новый",
    "PasswordHashInvalidError": "облачный пароль не подошёл",
}


class Reported(Exception):
    """Наш отказ с безопасным текстом — его можно печатать."""


class _Parser(argparse.ArgumentParser):
    """argparse без эха аргументов: в его тексте ошибки мог бы оказаться номер.

    Выход 1, а не штатный 2 argparse: 2 здесь значит «нужен облачный пароль».
    """

    def error(self, message):
        self.exit(EXIT_FAIL, f"tg_login.py: неверные аргументы — usage: {USAGE}\n")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    # SUPPRESS: флаг, не данный подпарсеру, не затирает тот же флаг, данный до подкоманды
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--creds", default=argparse.SUPPRESS,
                        help='JSON-файл {"api_id": …, "api_hash": …} с my.telegram.org')
    common.add_argument("--session", default=argparse.SUPPRESS,
                        help="файл сессии без расширения .session — его откроет сборщик")
    p = _Parser(prog="tg_login.py", parents=[common],
                description="Вход сборщика дашборда в ваш аккаунт Telegram. Без подкоманды — вход в "
                            "терминале: номер, код из Telegram и, если включён, облачный пароль.")
    sub = p.add_subparsers(dest="cmd", metavar="[подкоманда]", title="вход по шагам, без терминала")
    send = sub.add_parser("send-code", parents=[common], help="запросить код входа")
    send.add_argument("--phone", required=True, help="номер в международном формате, +<код страны><номер>")
    sign = sub.add_parser("sign-in", parents=[common], help="войти по коду или облачному паролю")
    sign.add_argument("--phone", help="тот же номер, что в send-code")
    sign.add_argument("--code", help="код из Telegram")
    sign.add_argument("--password-stdin", action="store_true", help="облачный пароль первой строкой stdin")
    args = p.parse_args(argv)
    if not getattr(args, "creds", None) or not getattr(args, "session", None):
        p.error("нужны --creds и --session")
    args.password_stdin = getattr(args, "password_stdin", False)
    if args.cmd == "sign-in" and not args.password_stdin and not (args.phone and args.code):
        p.error("sign-in: нужны --phone и --code либо --password-stdin")
    return args


def session_file(session: str) -> str:
    """Путь, который откроет Telethon: он дописывает .session, если его нет."""
    return session if session.endswith(SESSION_EXT) else session + SESSION_EXT


def state_path(session: str) -> str:
    """<session>.login.json — рядом с сессией, чтобы шаги входа не зависели от текущей папки."""
    return session_file(session)[:-len(SESSION_EXT)] + STATE_EXT


def load_creds(path: str) -> tuple[int, str]:
    """Файл ключей -> (api_id, api_hash). Текст отказа не цитирует содержимое файла. Путь в нём
    целиком: вывод видит только человек в своём терминале. Файл читается байтами: json сам
    узнаёт UTF-8 с BOM и без, UTF-16 и UTF-32 — так пишут Блокнот и PowerShell 5.1."""
    try:
        with open(path, "rb") as fh:
            creds = json.load(fh)
    except FileNotFoundError:
        raise Reported(f"нет файла ключей {path}") from None
    except (OSError, ValueError) as e:      # ValueError — не JSON или не Юникод
        raise Reported(f"файл ключей не прочитан: {type(e).__name__}") from None
    if not isinstance(creds, dict):
        raise Reported(CREDS_FORMAT)
    api_id, api_hash = creds.get("api_id"), creds.get("api_hash")
    if isinstance(api_id, str) and api_id.strip().isascii() and api_id.strip().isdecimal():
        api_id = int(api_id)                # число с my.telegram.org часто копируют в кавычках
    if (not isinstance(api_id, int) or isinstance(api_id, bool) or api_id <= 0
            or not isinstance(api_hash, str) or not api_hash.strip()):
        raise Reported(CREDS_FORMAT)
    return api_id, api_hash.strip()


def _private_file(path: str) -> None:
    """Пустой файл с правами 0600 с момента создания; уже есть — только права.

    fchmod по fd — на случай старого файла с другими правами (O_CREAT их не меняет).
    В Windows права POSIX не действуют: файл просто создаётся.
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
    """<session>.login.json с правами 0600 с момента создания — не chmod после записи."""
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
    """Файл сессии — SQLite: второй процесс с той же сессией получает «database is locked»."""
    return isinstance(e, sqlite3.OperationalError) and "locked" in str(e)


def _refusal(e) -> str:
    """Тип, подсказка и секунды FloodWait: текст исключения может содержать номер."""
    if _locked(e):
        return SESSION_LOCKED
    name = type(e).__name__
    wait = getattr(e, "seconds", None)
    hint = f" — {HINTS[name]}" if name in HINTS else ""
    return f"Telegram отказал: {name}{hint}" + (f" (подождать {wait} с)" if wait else "")


async def _password(client, errors, ask_secret) -> int:
    for _ in range(TRIES):
        password = ask_secret("Облачный пароль Telegram (ввод не виден): ")
        try:
            await client.sign_in(password=password)
            return EXIT_OK
        except errors.PasswordHashInvalidError:
            print("пароль не подошёл — введите ещё раз")
    print(f"пароль не подошёл {TRIES} раза — запустите вход заново")
    return EXIT_FAIL


async def _interactive(client, errors, ask, ask_secret) -> int:
    """Вход в терминале: номер, код, при необходимости облачный пароль."""
    phone = ask("Номер телефона аккаунта в международном формате (+…): ").strip()
    if not phone:
        print("номер не введён")
        return EXIT_FAIL
    sent = await client.send_code_request(phone)
    print("код входа отправлен — он придёт в Telegram на другом вашем устройстве или по SMS")
    for _ in range(TRIES):
        code = ask("Код из Telegram: ").strip()
        try:
            await client.sign_in(phone=phone, code=code, phone_code_hash=sent.phone_code_hash)
            return EXIT_OK
        except errors.PhoneCodeInvalidError:
            print("код не подошёл — проверьте и введите ещё раз")
        except errors.SessionPasswordNeededError:
            return await _password(client, errors, ask_secret)
    print(f"код не подошёл {TRIES} раза — запустите вход заново")
    return EXIT_FAIL


async def _signed_in(client, session: str) -> int:
    """Вход состоялся: убрать файл шагов, закрыть права на сессию, сказать, какой аккаунт вошёл."""
    _remove(state_path(session))
    _private_file(session_file(session))
    me = await client.get_me()
    username = getattr(me, "username", None)
    print(f"вход выполнен{' как @' + username if username else ''}; сессия: {session_file(session)}")
    return EXIT_OK


async def run(args, client, password: str | None = None, ask=input, ask_secret=getpass.getpass) -> int:
    from telethon import errors   # здесь: тесты грузят модуль без telethon

    state = state_path(args.session)
    try:
        await client.connect()
        if await client.is_user_authorized():
            _remove(state)
            print("сессия уже авторизована — вход не нужен")
            return EXIT_OK
        if args.cmd is None:
            result = await _interactive(client, errors, ask, ask_secret)
        elif args.cmd == "send-code":
            sent = await client.send_code_request(args.phone)
            write_state(state, sent.phone_code_hash)
            print("код отправлен в Telegram — дальше: sign-in --phone … --code …")
            return EXIT_OK
        elif args.password_stdin:
            await client.sign_in(password=password)
            result = EXIT_OK
        else:
            try:
                with open(state, encoding="utf-8") as fh:
                    code_hash = json.load(fh)["phone_code_hash"]
            except FileNotFoundError:
                print(f"нет {state} — сначала send-code")
                return EXIT_FAIL
            try:
                await client.sign_in(phone=args.phone, code=args.code, phone_code_hash=code_hash)
            except errors.SessionPasswordNeededError:
                print("нужен облачный пароль — sign-in --password-stdin, пароль первой строкой stdin")
                return EXIT_PASSWORD
            result = EXIT_OK
        return await _signed_in(client, args.session) if result == EXIT_OK else result
    except EOFError:
        print("ввод закрыт — без терминала входите по шагам: send-code, затем sign-in")
        return EXIT_FAIL
    except Exception as e:   # RPCError и прочее: печатаем только тип, не текст
        print(_refusal(e))
        return EXIT_FAIL
    finally:
        await client.disconnect()


def _utf8_output() -> None:
    """Русский текст в перенаправленный вывод Windows: без этого кодовая страница роняет print."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    _utf8_output()
    try:
        args = parse_args(argv)
    except SystemExit as e:          # _Parser уже напечатал usage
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
            print("в stdin пустой пароль")
            return EXIT_FAIL
    try:
        from telethon import TelegramClient   # здесь: тесты грузят модуль без telethon
    except ImportError:
        print(NO_TELETHON)
        return EXIT_FAIL
    try:
        _private_file(session_file(args.session))   # папка и файл сессии с правами 0600 до первой записи ключа
        client = TelegramClient(args.session, api_id, api_hash, receive_updates=False)
    except Exception as e:           # папку не создать, сессия занята или испорчена — сети ещё не было
        print(f"сессия {session_file(args.session)}: {SESSION_LOCKED if _locked(e) else type(e).__name__}")
        return EXIT_FAIL
    try:
        return asyncio.run(run(args, client, password))
    except KeyboardInterrupt:
        print("\nвход прерван")
        return EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
