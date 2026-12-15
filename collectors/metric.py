"""Своя метрика — сборщик дашборда: одно число из любого сервиса человека, без написания кода.

Самодостаточный файл и только стандартная библиотека (urllib, subprocess): метрика работает и там,
где requests не установлен. Соседей не импортирует; scrub_error, emit и redact — дословные копии из
collectors/common_snippet.md.

    python collectors/metric.py --key newsletter --url https://api.example.com/v1/stats --path data.subscribers
    python collectors/metric.py --key newsletter --url https://… --header Authorization --creds secrets/newsletter.txt
    SOCIALDASH_METRIC_URL=https://… python collectors/metric.py --key newsletter --url-from-env --path data.subscribers
    python collectors/metric.py --key stars --command '["python", "count.py"]' --cwd .

    -> source "metric-<key>", data = {"value": число}; errors всегда пуст: часть одна — число либо есть, либо
    прогона нет.

Откуда число:
- --url: GET, ответ — JSON. --path — путь к числу через точку ("data.subscribers", "items.0.count"): часть
  из цифр в массиве — индекс, в объекте — обычный ключ; пустой путь — ответ сам число. http:// — только
  для localhost и 127.0.0.1: ключ по сети открытым текстом не идёт. Срок — SOCKET_TIMEOUT на каждую
  операцию сокета и REQUEST_BUDGET на весь запрос с перенаправлениями; ответ больше MAX_BYTES не читается.
- --url-from-env: то же, но адрес — из переменной окружения URL_ENV (SOCIALDASH_METRIC_URL) с той же
  проверкой. Так его передаёт раннер: командную строку процесса видит любой пользователь машины (ps,
  /proc/<pid>/cmdline), а окружение — только владелец процесса. --url оставлен для ручного запуска.
- --header ИМЯ --creds ФАЙЛ: значение заголовка — содержимое файла (одна строка), например «Bearer <ключ>»
  для Authorization. Заголовок не уходит дальше исходного адреса: перенаправление на другой хост, порт или
  схему обрывает запрос (urllib сам переслал бы заголовок куда угодно), на тот же — заголовок добавляется заново.
- --command: JSON-список аргументов; запускается без shell, в папке --cwd (раннер передаёт папку конфига),
  со сроком COMMAND_TIMEOUT. stdout — число (пробелы и перевод строки по краям допустимы). stderr команды не
  читается вовсе: там может быть что угодно, в ошибку идёт только код выхода. В Windows команда идёт без
  окна консоли (NO_WINDOW): под Планировщиком раннер работает через pythonw.exe, без консоли, и консольная
  программа (python.exe, curl.exe) иначе открывала бы своё окно на каждый прогон.

Число — int или float, конечное; строка с числом допустима ("42", "3.5"); «1 234» и «1,5» — нет: по ним не
понять, где разделитель тысяч, а где дробной части.

Ошибки — тип исключения, HTTP-код и причина своими словами. Ни URL (в адресе человека может лежать ключ:
…?api_key=…), ни хоста, ни тела ответа (сервис может процитировать ключ), ни stderr команды, ни значения
секрета: каждый текст ещё раз проходит redact по началу секрета.

Выход: 0 — снимок напечатан; 1 — числа нет, причина последней строкой stderr; 2 — неверные аргументы.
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
URL_ENV = "SOCIALDASH_METRIC_URL"   # адрес для --url-from-env; как METRIC_URL_ENV в socialdash/jobs.py
KEY_RE = re.compile(r"[a-z0-9_]{1,30}")                           # как METRIC_KEY в socialdash/config.py
HEADER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9!#$%&'*+.^_`|~-]*")  # имя HTTP-заголовка
# только ASCII-цифры: \d в Python понимает и «١٢٣», и полноширинные цифры — число на странице
# не должно зависеть от того, какой письменностью сервис его напечатал
NUMBER_RE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
INT_RE = re.compile(r"[+-]?[0-9]+")
INDEX_RE = re.compile(r"[0-9]+")
LOCAL_HOSTS = ("localhost", "127.0.0.1")
SOCKET_TIMEOUT = 20             # секунд на соединение и на каждое чтение сокета
REQUEST_BUDGET = 30             # секунд на весь запрос: сервер, отдающий по байту, не держит прогон
COMMAND_TIMEOUT = 40            # секунд команде; с запасом меньше срока задания (60 с), чтобы успеть назвать причину
# Windows: команда без окна консоли (stdout всё равно идёт в трубу); в других ОС флагов нет — 0
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
MAX_BYTES = 1024 * 1024         # 1 МиБ: ответ или вывод больше — не число, а ошибка в адресе или команде
CHUNK = 64 * 1024
MAX_REDIRECTS = 5
SECRET_MAX = 8192               # символов в файле секрета: значение заголовка, а не что-то иное
HEADERS = {"User-Agent": "social-dashboard/0.1", "Accept": "application/json"}   # нейтральное имя клиента
TOO_BIG = "ответ больше 1 МиБ"
URL_RULE = "нужен адрес https://… (http:// — только для localhost и 127.0.0.1)"
KINDS = {dict: "объект", list: "массив", str: "строка", bool: "true/false", type(None): "null",
         int: "число", float: "число"}


def scrub_error(e) -> str:
    """Тип + HTTP-код + error.message из JSON-ответа. Никогда str(e): там URL."""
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


SECRET_HEAD = 16                # по стольким первым символам секрета узнаётся его цитата в ошибке
SECRET_MIN = 4                  # обрывок короче не считается секретом: «EAA» в начале у всех токенов Meta


def redact(text: str, secret: str) -> str:
    """text без секрета. scrub_error обрезает строку до 200 символов, а токен бывает длиннее
    остатка строки: ищется начало секрета — первые SECRET_HEAD символов где угодно (с них до
    конца строки -> ***) или более короткое, не меньше SECRET_MIN, начало, на котором строка
    оборвана."""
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
    """Наш отказ с безопасным текстом (нет ключа в ответе, команда упала) — его можно печатать."""


def error_text(problem, secret: str | None) -> str:
    """Текст для stderr. HTTPError — только код: тело ответа может цитировать ключ. URLError — только тип
    причины: в её тексте бывает хост. Прочее — scrub_error (тип). Секрет вычищается в любом случае."""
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
    """Тип значения ответа словом — для причины отказа: самого значения в тексте нет."""
    return KINDS.get(type(value), "значение другого типа")


def to_number(value) -> int | float:
    """Число ответа или вывода: int/float конечное или строка с таким числом. Иначе Reported с причиной,
    без самого значения (в ответе сервиса может быть что угодно)."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise Reported(f"не число, а {_kind(value)}")
    if isinstance(value, str):
        text = value.strip()
        if not NUMBER_RE.fullmatch(text):
            raise Reported("строка без числа (допустимо «42» или «3.5», без пробелов и запятых внутри)")
        try:
            value = int(text) if INT_RE.fullmatch(text) else float(text)
        except ValueError:          # больше 4300 цифр: предел int() в Python 3.11+
            raise Reported("слишком длинное число") from None
    if isinstance(value, float) and not math.isfinite(value):
        raise Reported("не конечное число")
    try:
        float(value)                # целое больше 1e308: в JSON страницы оно стало бы Infinity
    except OverflowError:
        raise Reported("число вне диапазона") from None
    return value


def dig(payload, path: str):
    """Значение по пути через точку; пустой путь — весь ответ. Обрыв -> Reported с местом обрыва: части
    пути — из конфига человека, из ответа в текст не идёт ничего."""
    value = payload
    walked: list[str] = []
    for part in path.split(".") if path else []:
        where = ".".join(walked) or "корне ответа"
        if isinstance(value, list):
            if not INDEX_RE.fullmatch(part):
                raise Reported(f"в {where} массив, а «{part}» не номер элемента")
            if int(part) >= len(value):
                raise Reported(f"в {where} нет элемента {part}: в массиве {len(value)}")
            value = value[int(part)]
        elif isinstance(value, dict):
            if part not in value:
                raise Reported(f"в {where} нет ключа «{part}»")
            value = value[part]
        else:
            raise Reported(f"в {where} {_kind(value)}, а не объект или массив")
        walked.append(part)
    return value


def pick(payload, path: str) -> int | float:
    """Число по пути из разобранного JSON."""
    value = dig(payload, path)
    try:
        return to_number(value)
    except Reported as e:
        raise Reported(f"{'по пути ' + path if path else 'ответ'}: {e}") from None


def url_allowed(url: str) -> bool:
    """https с хостом; http — только localhost и 127.0.0.1 (как url_allowed в socialdash/config.py)."""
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
    """Перенаправление допустимо: адрес по тем же правилам, что исходный; с заголовком-секретом — ещё и
    тот же хост, порт и схема. Иначе Reported — до запроса по новому адресу."""
    if not url_allowed(new):
        raise Reported("перенаправление на адрес не https — не идём")
    if guarded and _origin(new) != _origin(old):
        raise Reported("перенаправление на другой хост — заголовок с ключом туда не отправлен, запрос оборван")


def read_secret(path: str) -> str:
    """Значение заголовка из файла: одна строка, без пробелов по краям. Ошибка называет файл и причину,
    но не значение и не текст исключения."""
    name = os.path.basename(path)
    try:
        with open(path, encoding="utf-8-sig") as fh:     # -sig: Блокнот Windows пишет BOM
            text = fh.read(SECRET_MAX + 1)
    except Exception as e:
        raise Reported(f"{name}: {type(e).__name__}") from None
    value = text.strip()
    if not value:
        raise Reported(f"{name}: файл пуст")
    if len(text) > SECRET_MAX or "\n" in value or "\r" in value:
        raise Reported(f"{name}: нужна одна строка — значение заголовка")
    try:
        value.encode("latin-1")
    except UnicodeEncodeError:
        raise Reported(f"{name}: в значении не латиница") from None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise Reported(f"{name}: в значении управляющие символы")
    return value


def fetch(url: str, header: str | None = None, secret: str | None = None) -> bytes:
    """Тело ответа GET url (не больше MAX_BYTES). Заголовок-секрет — «непересылаемый» (urllib не копирует
    его при перенаправлении); на тот же хост он добавляется заново, на другой запрос не идёт вовсе.
    REQUEST_BUDGET проверяется перед каждым перенаправлением и после каждой порции ответа."""
    guarded = header is not None
    deadline = time.monotonic() + REQUEST_BUDGET
    late = f"ответ не уложился в {REQUEST_BUDGET:g} с"

    class Redirects(urllib.request.HTTPRedirectHandler):
        max_redirections = MAX_REDIRECTS

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            try:
                check_redirect(req.full_url, newurl, guarded)
                if time.monotonic() > deadline:
                    raise Reported(late)
            except Reported:
                fp.close()          # urllib закрывает ответ-перенаправление сам, только когда идёт дальше
                raise
            new = super().redirect_request(req, fp, code, msg, headers, newurl)
            if new is not None and guarded:
                new.add_unredirected_header(header, secret)
            return new

    handlers: list = [Redirects]
    if urlsplit(url).hostname in LOCAL_HOSTS:
        handlers.append(urllib.request.ProxyHandler({}))   # прокси из окружения не для своей машины
    request = urllib.request.Request(url, headers=dict(HEADERS), method="GET")
    if guarded:
        request.add_unredirected_header(header, secret)
    try:
        resp = urllib.request.build_opener(*handlers).open(request, timeout=SOCKET_TIMEOUT)
    except urllib.error.HTTPError as e:
        e.close()                   # в HTTPError — открытый ответ с сокетом
        raise
    with resp:
        length = resp.headers.get("Content-Length")
        if length and length.strip().isdigit() and int(length) > MAX_BYTES:
            raise Reported(TOO_BIG)
        read = getattr(resp, "read1", resp.read)      # read1 — не больше одного чтения сокета за раз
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
    except ValueError:              # и UnicodeDecodeError: тело не текст
        raise Reported("ответ не JSON") from None
    return pick(payload, path)


def run_command(argv: list[str], cwd: str | None = None) -> bytes:
    """stdout команды (не больше MAX_BYTES). Без shell, stdin пуст, stderr — в никуда, в Windows — без
    окна консоли. Вывод читает отдельный поток: так и срок, и предел размера работают на любой ОС
    (select на трубах Windows нет)."""
    try:
        proc = subprocess.Popen(argv, cwd=cwd or None, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
    except (OSError, ValueError) as e:
        raise Reported(f"команда не запустилась: {type(e).__name__}") from None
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
        raise Reported(f"команда не уложилась в {COMMAND_TIMEOUT:g} с") from None
    finally:
        reader.join(timeout=5)
        if not reader.is_alive():   # закрыть трубу под читающим потоком значило бы ждать его чтения
            proc.stdout.close()
    if too_big.is_set():
        raise Reported("вывод команды больше 1 МиБ")
    if reader.is_alive():           # команда вышла, а её дочерний процесс держит вывод открытым
        raise Reported("команда завершилась, но вывод не закрыт — дочерний процесс ещё пишет")
    if code != 0:
        raise Reported(f"команда завершилась с кодом {code}")
    return bytes(out)


def from_command(argv: list[str], cwd: str | None = None) -> int | float:
    text = run_command(argv, cwd).decode("utf-8-sig", errors="replace")
    try:
        return to_number(text)
    except Reported:
        raise Reported("команда напечатала не число: нужен только он, например 42") from None


def _type_error(text: str) -> argparse.ArgumentTypeError:
    """ArgumentTypeError, а не ValueError: с ним argparse печатает наш текст, а не значение аргумента —
    в URL и команде человека может лежать ключ."""
    return argparse.ArgumentTypeError(text)


def _key(value: str) -> str:
    if not KEY_RE.fullmatch(value):
        raise _type_error("нужно имя из латиницы в нижнем регистре, цифр и _, до 30 символов")
    return value


def _url(value: str) -> str:
    if not url_allowed(value):
        raise _type_error(URL_RULE)
    return value


def _path(value: str) -> str:
    if value and not all(part and part.strip() == part for part in value.split(".")):
        raise _type_error("нужен путь через точку без пустых частей, например data.subscribers")
    return value


def _header(value: str) -> str:
    if not HEADER_RE.fullmatch(value):
        raise _type_error("нужно имя HTTP-заголовка, например Authorization")
    return value


def _command(value: str) -> list[str]:
    try:
        argv = json.loads(value)
    except ValueError:
        argv = None
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv) or not argv[0].strip():
        raise _type_error('нужен JSON-список строк, например ["python", "count.py"]')
    return argv


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="metric.py", description="Своя метрика: одно число по URL или из команды.")
    parser.add_argument("--key", required=True, type=_key, help="имя метрики: снимок пишется как metric-<key>")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--url", type=_url, help="GET, ответ — JSON")
    source.add_argument("--url-from-env", action="store_true",
                        help=f"то же, адрес — из переменной окружения {URL_ENV}: так его не видно в списке процессов")
    source.add_argument("--command", type=_command, help='JSON-список аргументов: ["python", "count.py"]')
    parser.add_argument("--path", type=_path, default="", help="путь к числу в ответе через точку; пусто — ответ сам число")
    parser.add_argument("--header", type=_header, help="имя заголовка с ключом")
    parser.add_argument("--creds", help="файл со значением этого заголовка (одна строка)")
    parser.add_argument("--cwd", help="рабочая папка команды; раннер передаёт папку конфига")
    args = parser.parse_args(argv)
    if args.url_from_env:
        # та же проверка, что у --url; в текст ошибки адрес не идёт — в нём может лежать ключ
        value = os.environ.get(URL_ENV, "")
        if not value:
            parser.error(f"--url-from-env: переменная окружения {URL_ENV} не задана")
        if not url_allowed(value):
            parser.error(f"--url-from-env: в переменной окружения {URL_ENV} {URL_RULE}")
        args.url = value
    if (args.header is None) != (args.creds is None):
        parser.error("--header и --creds задаются вместе: имя заголовка и файл с его значением")
    if args.command is not None and (args.path or args.header is not None):
        parser.error("--path, --header и --creds — только вместе с --url")
    if args.url is not None and args.cwd is not None:
        parser.error("--cwd — только вместе с --command")
    return args


def _utf8_output() -> None:
    """Причины по-русски: в перенаправленный вывод Windows без этого print падает."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    _utf8_output()
    try:
        args = parse_args(argv)
    except SystemExit as e:   # argparse: --help -> 0, неверные аргументы -> 2 (usage уже в stderr)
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
