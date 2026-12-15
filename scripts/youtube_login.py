"""Вход в YouTube: один раз получить refresh_token для сборщика collectors/youtube.py.

    python scripts/youtube_login.py --client ПУТЬ [--out ПУТЬ] [--no-browser]

--client — JSON OAuth-клиента типа «Desktop app» из Google Cloud Console (Credentials → Create
credentials → OAuth client ID → Desktop app → Download JSON): {"installed": {"client_id",
"client_secret", "auth_uri", "token_uri", …}}. --out — куда записать ключи сборщика; по умолчанию
secrets/youtube.json в корне репозитория.

Как идёт вход (OAuth 2.0 для настольных приложений с адресом возврата на 127.0.0.1 и PKCE):
1. скрипт поднимает HTTP-сервер на 127.0.0.1 со свободным портом — туда браузер вернётся;
2. печатает ссылку и пробует открыть её в браузере;
3. вы входите в аккаунт Google, которому принадлежит канал, и разрешаете доступ на чтение;
4. браузер возвращается на 127.0.0.1 с одноразовым code; скрипт сверяет state — ответ должен
   прийти именно на эту попытку входа — и меняет code на токены, предъявляя code_verifier: без
   него перехваченный code бесполезен;
5. в --out пишется {"refresh_token", "client_id", "client_secret", "token_uri"} — формат сборщика,
   с правами 0600 там, где они есть (в Windows файл защищают права папки пользователя).

Права — только чтение: youtube.readonly (канал, видео) и yt-analytics.readonly (отчёт по дням) —
ровно то, что запрашивает сборщик. Токены и секрет клиента не печатаются. Повторный вход
перезаписывает файл: так заменяют отозванный или истёкший токен.

Только стандартная библиотека: вход работает на любом Python 3.11+, до установки зависимостей.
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
# сборщику нужен requests — в подсказке Python из .venv, как в подсказках сборщиков
VENV_PYTHON = r".venv\Scripts\python.exe" if os.name == "nt" else ".venv/bin/python"
SCOPES = ("https://www.googleapis.com/auth/youtube.readonly",
          "https://www.googleapis.com/auth/yt-analytics.readonly")
CLIENT_FIELDS = ("client_id", "client_secret", "auth_uri", "token_uri")
CREDS_FIELDS = ("refresh_token", "client_id", "client_secret", "token_uri")   # что читает сборщик
WAIT_S = 300            # столько ждём возврата из браузера
TIMEOUT = 30            # секунд на обмен code на токены
OAUTH_ERROR = re.compile(r"[a-z_]{1,40}")    # код ошибки OAuth: invalid_grant, access_denied…
HINTS = {
    "access_denied": "доступ не разрешён на экране согласия; если приложение в статусе Testing, "
                     "добавьте свой адрес Google в Test users",
    "invalid_client": "клиент не найден или удалён — скачайте JSON клиента заново",
    "invalid_grant": "code устарел или уже использован — запустите вход ещё раз",
    "redirect_uri_mismatch": "нужен клиент типа «Desktop app», а не «Web application»",
}
RELOGIN_TESTING = ("Если приложение на экране согласия в статусе Testing, Google отзовёт этот токен "
                   "через 7 дней: переведите его в In production (Audience → Publish app).")
PAGE = ("<!doctype html><meta charset=utf-8><title>Вход в YouTube</title>"
        "<p style='font:16px sans-serif;margin:3em'>{}</p>")
PAGE_OK = "Готово: вход выполнен. Вкладку можно закрыть и вернуться в терминал."
PAGE_FAIL = "Вход не удался — причина напечатана в терминале."


class LoginError(Exception):
    """Отказ с текстом для человека: ни токенов, ни секрета клиента в нём нет."""


def _hint(code: str) -> str:
    return f" — {HINTS[code]}" if code in HINTS else ""


def _oauth_code(value) -> str:
    """Короткий код ошибки OAuth как есть; всё прочее (описание, тело) — пусто: там бывает лишнее."""
    return value if isinstance(value, str) and OAUTH_ERROR.fullmatch(value) else ""


def load_client(path: Path) -> dict:
    """JSON клиента «Desktop app» -> {client_id, client_secret, auth_uri, token_uri}. Значения в текст
    ошибки не попадают — только имена полей и тип исключения. Файл читается байтами, как файлы ключей
    сборщиками: json сам узнаёт UTF-8 с BOM и без, UTF-16 и UTF-32 — так пишут Блокнот и PowerShell 5.1."""
    try:
        raw = json.loads(Path(path).read_bytes())
    except FileNotFoundError:
        raise LoginError(f"нет файла клиента: {path}") from None
    except (OSError, ValueError) as e:
        raise LoginError(f"файл клиента не прочитан: {type(e).__name__}") from None
    if not isinstance(raw, dict):
        raise LoginError("файл клиента — не объект JSON")
    if not isinstance(raw.get("installed"), dict):
        kind = "«Web application»" if "web" in raw else "неизвестного типа"
        raise LoginError(f"клиент {kind}: нужен JSON клиента типа «Desktop app» (в нём ключ installed)")
    client = raw["installed"]
    missing = [name for name in CLIENT_FIELDS if not isinstance(client.get(name), str) or not client[name]]
    if missing:
        raise LoginError(f"в файле клиента нет полей: {', '.join(missing)}")
    for name in ("auth_uri", "token_uri"):
        if not client[name].startswith("https://"):     # секрет клиента уходит на token_uri — только https
            raise LoginError(f"{name} в файле клиента — не https-адрес")
    return {name: client[name] for name in CLIENT_FIELDS}


def code_challenge(verifier: str) -> str:
    """PKCE S256: base64url(sha256(verifier)) без «=» на конце."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def new_verifier() -> str:
    """code_verifier: 86 символов из A–Z, a–z, 0–9, «-», «_» (допустимо 43–128)."""
    return secrets.token_urlsafe(64)


def auth_url(client: dict, redirect_uri: str, state: str, challenge: str) -> str:
    """Ссылка на экран согласия Google."""
    query = urllib.parse.urlencode({
        "client_id": client["client_id"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "access_type": "offline",     # без него Google не выдаёт refresh_token
        "prompt": "consent",          # без него при повторном входе refresh_token не приходит
    })
    return client["auth_uri"] + ("&" if "?" in client["auth_uri"] else "?") + query


def parse_callback(target: str, state: str) -> str:
    """Путь запроса браузера на адрес возврата -> code. Отказ Google, чужой state или нет code -> LoginError."""
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(target).query)

    def first(name: str) -> str:
        return (query.get(name) or [""])[0]

    if first("error"):
        code = _oauth_code(first("error"))
        raise LoginError(f"Google вернул ошибку {code or 'без кода'}{_hint(code)}")
    if not secrets.compare_digest(first("state").encode("utf-8"), state.encode("utf-8")):
        raise LoginError("state не совпал: ответ пришёл не на эту попытку входа — запустите вход ещё раз")
    if not first("code"):
        raise LoginError("в ответе Google нет code")
    return first("code")


class _Callback(http.server.BaseHTTPRequestHandler):
    """Принимает возврат из браузера на путь «/»; другие пути (favicon.ico) — 404 без последствий."""

    timeout = 10        # секунд на чтение запроса: зависшее соединение не держит вход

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
        """Молчать: стандартный лог печатает строку запроса, а в ней code."""


class CallbackServer(http.server.HTTPServer):
    """HTTP-сервер на 127.0.0.1 со свободным портом; wait() ждёт один возврат из браузера."""

    allow_reuse_address = False     # в Windows SO_REUSEADDR дал бы другой программе занять тот же порт

    def __init__(self, state: str):
        super().__init__(("127.0.0.1", 0), _Callback)
        self.state = state
        self.result: str | LoginError | None = None

    def server_bind(self):
        # HTTPServer.server_bind зовёт socket.getfqdn — в некоторых сетях Windows это секунды ожидания DNS
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    @property
    def redirect_uri(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/"

    def wait(self, seconds: float) -> str:
        """code из возврата браузера; отказ в возврате или срок вышел -> LoginError."""
        deadline = time.monotonic() + seconds
        while self.result is None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise LoginError(f"за {int(seconds)} с браузер не вернулся — запустите вход ещё раз")
            self.timeout = min(1.0, left)
            self.handle_request()
        if isinstance(self.result, LoginError):
            raise self.result
        return self.result


def post_form(url: str, form: dict) -> tuple[int, object]:
    """POST формы -> (HTTP-код, JSON-тело | None). Тело ответа с ошибкой тоже читается: в нём код OAuth."""
    request = urllib.request.Request(url, data=urllib.parse.urlencode(form).encode("ascii"),
                                     headers={"Content-Type": "application/x-www-form-urlencoded",
                                              "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except OSError as e:            # нет сети, DNS, таймаут; URLError — тоже OSError
        raise LoginError(f"обмен code на токены не удался: {type(e).__name__}") from None
    try:
        return status, json.loads(raw.decode("utf-8"))
    except ValueError:
        return status, None


def exchange(client: dict, code: str, verifier: str, redirect_uri: str, post=None) -> dict:
    """code -> ответ token-эндпоинта с refresh_token. Нет refresh_token или выдан не весь доступ -> LoginError.
    post по умолчанию — post_form, взятый в момент вызова: так его подменяют тесты."""
    status, payload = (post or post_form)(client["token_uri"], {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,          # тот же, что в ссылке: Google сверяет
        "client_id": client["client_id"],
        "client_secret": client["client_secret"],
        "code_verifier": verifier,
    })
    if status != 200:
        error = _oauth_code(payload.get("error") if isinstance(payload, dict) else None)
        raise LoginError(f"обмен code на токены: HTTP {status}" + (f": {error}" if error else "") + _hint(error))
    if not isinstance(payload, dict):
        raise LoginError("обмен code на токены: ответ — не объект JSON")
    refresh = payload.get("refresh_token")
    if not isinstance(refresh, str) or not refresh:
        raise LoginError("в ответе Google нет refresh_token. Его выдают только при access_type=offline и "
                         "prompt=consent — скрипт их передаёт; если не помогло, отзовите доступ приложения "
                         "на https://myaccount.google.com/permissions и войдите снова")
    granted = payload.get("scope")
    if isinstance(granted, str):
        # на экране согласия Google даёт снять галочки: без Analytics карточка останется без просмотров по дням
        lacking = [scope.rsplit("/", 1)[-1] for scope in SCOPES if scope not in granted.split()]
        if lacking:
            raise LoginError(f"выдан не весь доступ, нет: {', '.join(lacking)} — войдите снова "
                             "и отметьте все пункты на экране согласия")
    return payload


def creds_for(client: dict, tokens: dict) -> dict:
    """Файл ключей сборщика: refresh_token и клиент, которым его меняют на access-токен."""
    return {"refresh_token": tokens["refresh_token"], "client_id": client["client_id"],
            "client_secret": client["client_secret"], "token_uri": client["token_uri"]}


def write_creds(path: Path, creds: dict) -> None:
    """Файл ключей атомарно: tmp рядом (mkstemp создаёт его с правами 0600) и os.replace —
    оборванная запись не оставит полфайла вместо рабочего токена."""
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
    """Русский текст в перенаправленный вывод Windows: без этого кодировка консоли роняет print."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="youtube_login.py",
        description="Вход в YouTube: refresh_token с правами на чтение для collectors/youtube.py.")
    parser.add_argument("--client", required=True, metavar="ПУТЬ",
                        help="JSON клиента типа «Desktop app» из Google Cloud Console")
    parser.add_argument("--out", default=str(DEFAULT_OUT), metavar="ПУТЬ",
                        help="куда записать ключи сборщика (по умолчанию secrets/youtube.json в корне репозитория)")
    parser.add_argument("--no-browser", action="store_true",
                        help="не открывать браузер, только напечатать ссылку")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    _utf8_output()
    try:
        args = parse_args(argv)
    except SystemExit as e:             # argparse: неверные аргументы -> 2 и usage в stderr, --help -> 0
        return e.code if isinstance(e.code, int) else 2
    out = Path(args.out)
    try:
        client = load_client(Path(args.client))
        state, verifier = secrets.token_urlsafe(32), new_verifier()
        with CallbackServer(state) as server:
            redirect_uri = server.redirect_uri
            url = auth_url(client, redirect_uri, state, code_challenge(verifier))
            print("Откройте ссылку, войдите в аккаунт Google, которому принадлежит канал, "
                  "и разрешите доступ на чтение:", flush=True)
            print(url, flush=True)
            if not args.no_browser and not open_browser(url):
                print("Браузер не открылся — откройте ссылку вручную на этом же компьютере.", flush=True)
            print(f"Жду возврата из браузера (до {WAIT_S // 60} мин)…", flush=True)
            code = server.wait(WAIT_S)
        tokens = exchange(client, code, verifier, redirect_uri)
        write_creds(out, creds_for(client, tokens))
    except LoginError as e:
        print(f"youtube_login: {e}", file=sys.stderr)
        return 1
    except OSError as e:                # порт не открылся, файл не записался
        print(f"youtube_login: {type(e).__name__}: {e.strerror or 'ошибка ввода-вывода'}", file=sys.stderr)
        return 1
    print(f"Готово: ключи записаны в {out}")
    lifetime = tokens.get("refresh_token_expires_in")
    if isinstance(lifetime, int) and not isinstance(lifetime, bool) and lifetime > 0:
        print(f"Внимание: Google выдал refresh_token на {max(1, lifetime // 86400)} дн.; по истечении "
              "сборщик получит invalid_grant и вход придётся повторить.")
    print(RELOGIN_TESTING)
    print(f"Проверка: {VENV_PYTHON} collectors/youtube.py --creds \"{out}\"")
    return 0


if __name__ == "__main__":
    sys.exit(main())
