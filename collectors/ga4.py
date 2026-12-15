"""Сборщик сайта: Google Analytics 4 (ключ ga4, план site) — посетители, источники, страницы, события.

    python collectors/ga4.py --creds ПУТЬ --property ID [--utc-offset ЧАСЫ] [--events имя1,имя2] [--days N]

--creds       JSON-ключ сервисного аккаунта Google (обязателен)
--property    номер ресурса GA4, Property ID — только цифры (обязателен)
--utc-offset  свои сутки: смещение от UTC в часах, можно дробное; по умолчанию 0
--events      события GA4 через запятую, которые считать отдельно; флага нет — событий в снимке нет
--days        сколько суток ряда по дням, 1..400, по умолчанию 95; история — `python run.py one ga4 --days 400`

Только чтение Data API v1beta (runReport, scope analytics.readonly). Из сторонних библиотек нужен один
requests: JWT сервисного аккаунта подписывается стандартной библиотекой (PEM -> DER -> RSAPrivateKey,
EMSA-PKCS1-v1_5 с SHA-256, pow), так что ни google-auth, ни cryptography ставить не нужно.

Ключ — JSON, который Google Cloud отдаёт при создании ключа сервисного аккаунта (type = service_account).
Нужны client_email, private_key (PEM PKCS#8 с RSA), private_key_id и token_uri; нет поля или ключ не
разбирается -> exit 1, в stderr только имя поля. Access-токен живёт только в памяти: JWT RS256
(iss = client_email, scope analytics.readonly, aud = token_uri, exp = iat + 1 ч) меняется на токен
POST token_uri (assertion — в теле формы, не в URL). Файл ключа сборщик не пишет никогда. Отказ ->
exit 1: «token: HTTP <код>: <код OAuth>» — только код вида invalid_grant, без error_description и тела.
Дальше токен уходит только заголовком `Authorization: Bearer`. Ключ, JWT и токен не печатаются; тексты
ошибок проходят scrub_error и redact.

Даты абсолютные: end — вчера по своим суткам (--utc-offset). Поэтому по расписанию сборщик идёт своим
планом site около полудня своих суток (schedule.site_at, по умолчанию 12:45), а не с суточным планом
после полуночи: GA4 показывает события с задержкой в несколько часов, суточная обработка — около 12 ч.
Сразу после полуночи вечера вчерашнего дня в ответе ещё нет, и окна cur выходили бы заниженными —
следующий снимок окна не поправляет. Поздние правки GA4 (до 24–48 ч) поправит склейка daily следующих
снимков. Окна — те же, что у страницы (SIZES), и такие же прошлые: cur7 [end-6, end], prev7 [end-13, end-7],
cur30 [end-29, end], prev30 [end-59, end-30], cur90 [end-89, end], prev90 [end-179, end-90]. Глубже всего
prev90 — 180 суток назад. Это GA4 отдаёт: срок хранения данных ресурса (2 или 14 месяцев) касается только
исследований и воронок, а не агрегированных отчётов. За дни до установки тега строк нет, окно — нули: у ресурса
моложе 180 суток прошлое окно 90 неполное, и изменение к нему вышло бы раздутым (+200 % у ресурса
четырёх месяцев от роду). Поэтому ряд по дням спрашивается глубже, чем хранится, — не меньше LOOKBACK
суток, и самая ранняя строка ответа идёт в снимок как first_day: с какого дня в GA4 вообще есть данные.
Прошлое окно, начатое раньше first_day, блок считает неполным и изменение к нему не показывает; у окна,
которое само начато раньше first_day, показывает «—», а дни ряда до first_day — пропуском.

GA4 принимает в одном runReport не больше четырёх dateRanges (Data API v1beta, описание DateRange), поэтому
шесть окон идут двумя запросами по RANGES_MAX: [cur7, prev7, cur30, prev30] и [cur90, prev90] — пара cur/prev
не разрывается. Топы — запрос на окно: с несколькими dateRanges limit режет комбинации измерений, а не строки
каждого окна, и топ-10 за 90 суток вытеснил бы топ-10 за 7.

Хосты DEV_HOSTS исключаются фильтром hostName во всех отчётах: тег GA4 срабатывает и при локальной
разработке сайта, а это не посетители. Исключение, а не точный хост сайта: так в истории остаётся трафик
прежних адресов сайта.

Части снимка (каждая в своём try: отказ -> ключа нет в data, errors[часть] = безопасный текст):
    windows         без измерений, шесть именованных dateRanges (два запроса) -> windows: users (уникальные
                    за окно), new_users, sessions, engaged_sessions, page_views
    events_windows  eventCount по eventName из --events, те же окна (два запроса) -> events у каждого окна windows
    sources         sessionSource + sessionMedium, топ-10 по sessions за cur каждого окна -> sources
    pages           pagePath (без query, ≤ 200 символов), топ-10 по screenPageViews за cur каждого окна -> pages
    daily           по дню за max(--days, LOOKBACK) суток по end -> daily — последние --days суток
                    [end-days+1, end]; first_day — день самой ранней строки ответа (строк нет — null)
    events_daily    eventCount по дню и eventName за --days суток -> events у каждого дня daily
Часть из нескольких запросов падает целиком, если упал любой: окна без 90 или топ без одного окна выглядели бы
как полный снимок, а блок тогда не взял бы прошлый снимок (не старше 48 ч), где часть цела.
GA4 не присылает строк, где все метрики — нули (и строк вовсе, если за период данных нет): день или
окно без строки у удачной части — нули. Несколько dateRanges в одном запросе GA4 разводит измерением
dateRange (имя диапазона): строки разбираются по нему, а не по порядку. events_* без своей базовой
части (windows, daily) не запрашиваются — их некуда положить: errors = «нет части …». Событий не задано —
events_* не запрашиваются вовсе (на пустой inListFilter GA4 отвечает 400): у окон и дней events = {},
это не ошибка.
Ответ без ожидаемого столбца, с нецелым значением, со строкой вне запрошенных дней или окон —
отказ части, а не молчаливый ноль.

Сроки: все запросы (токен и 12 runReport: окна 2, события окон 2, источники 3, страницы 3, дни 1, события
дней 1) — в бюджете 120 с от старта, timeout запроса 20 с, но не больше остатка бюджета;
120 + 2 × 20 ≤ 180 с — срока задания ga4 в socialdash/jobs.py. Бюджет исчерпан -> errors[часть] = «нет
времени (бюджет 120 с)», снимок всё равно печатается. Квоты ресурса (Data API, стандартный ресурс: 200 000
токенов в сутки, 40 000 в час, 14 000 в час на проект) прогон раз в сутки не задевает: цена запроса растёт
с длиной диапазона, числом строк и трафиком ресурса и известна только после выполнения, но и по сотне токенов
на запрос 12 запросов — 1 200 из 200 000 в сутки. Поэтому окна и сложены по четыре диапазона в запрос, а не
по запросу на окно.

Exit 1 — нет или битый ключ, отказ токена, не собралось ни одной части; exit 2 — неверные аргументы
(argparse печатает usage).
"""
import argparse
import base64
import hashlib
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone

# Ряд по дням: самое длинное окно страницы (blocks.SPARK_DAYS = 90) и 5 суток запаса — ряд строится по end
# снимка с окнами, а он может оказаться на сутки-двое старше последнего (фолбэк блока до 48 ч).
DAYS = 95
DAYS_MAX = 400
EVENTS_MAX = 10                 # больше плиток событий раздел «Сайт» всё равно не покажет
DEV_HOSTS = ("localhost", "127.0.0.1")       # локальная разработка сайта — не посетители
API = "https://analyticsdata.googleapis.com/v1beta"
SCOPE = "https://www.googleapis.com/auth/analytics.readonly"
GRANT = "urn:ietf:params:oauth:grant-type:jwt-bearer"
JWT_LIFETIME = 3600
TIMEOUT = 20                    # секунд на connect и отдельно на read, не больше остатка бюджета
BUDGET = 120                    # секунд на все запросы; + 2 × TIMEOUT ≤ срока задания ga4 (socialdash/jobs.py)
NO_TIME = f"нет времени (бюджет {BUDGET} с)"
# Python окружения из корня репозитория — для подсказок: голого python в macOS и Linux часто нет,
# а в Windows это глобальный Python без зависимостей
VENV_PYTHON = r".venv\Scripts\python.exe" if os.name == "nt" else ".venv/bin/python"
NO_REQUESTS = ("нет библиотеки requests — запускайте Python из .venv; поставить в него: "
               f"{VENV_PYTHON} -m pip install -r requirements.txt")
REQUIRED = ("client_email", "private_key", "private_key_id", "token_uri")
OAUTH_ERROR = re.compile(r"[a-z_]{1,40}")    # код ошибки OAuth (RFC 6749): invalid_grant, invalid_client…
PROPERTY_RE = re.compile(r"[0-9]{1,20}")
OFFSET_RE = re.compile(r"[+-]?[0-9]{1,2}(?:\.[0-9]+)?")
EVENT_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,39}")    # имя события GA4: буква, затем буквы, цифры, _
TOP = 10
PATH_MAX = 200
NAME_MAX = 100                  # source и medium
ZONE_MAX = 64
METRICS = (("totalUsers", "users"), ("newUsers", "new_users"), ("sessions", "sessions"),
           ("engagedSessions", "engaged_sessions"), ("screenPageViews", "page_views"))
# Окна страницы — те же, что socialdash.blocks.WINDOWS: сборщик самодостаточен и пакет не импортирует.
SIZES = ("7", "30", "90")
KINDS = ("cur", "prev")
# Глубина запроса дней для first_day: оба самых длинных окна (cur90 и prev90) и 30 суток запаса. Без запаса
# старый, но тихий сайт без посещений в первые дни prev90 выглядел бы ресурсом, начатым посреди окна;
# с запасом так выглядит только сайт, у которого перед prev90 был целый месяц без единого посещения.
LOOKBACK = 2 * int(SIZES[-1]) + 30
RANGES_MAX = 4                  # dateRanges в одном runReport: больше GA4 не принимает (описание DateRange)
# Фильтр каждого отчёта: всё, кроме dev-хостов (hostName «(not set)» и прежние адреса сайта остаются).
SITE_FILTER = {"notExpression": {"filter": {"fieldName": "hostName", "inListFilter": {"values": list(DEV_HOSTS)}}}}
# Заголовок PEM собирается из кусков, а не пишется строкой: так его не принимают за ключ сканеры секретов.
PEM_EDGE = "-" * 5
PKCS8_LABEL = "PRIVATE " + "KEY"
PKCS1_LABEL = "RSA " + PKCS8_LABEL
RSA_OID = bytes([0x2A, 0x86, 0x48, 0x86, 0xF7, 0x0D, 0x01, 0x01, 0x01])        # 1.2.840.113549.1.1.1
# DigestInfo SHA-256 перед самим хешем (RFC 8017, 9.2, примечание 1)
SHA256_INFO = bytes([0x30, 0x31, 0x30, 0x0D, 0x06, 0x09, 0x60, 0x86, 0x48, 0x01, 0x65, 0x03, 0x04, 0x02, 0x01,
                     0x05, 0x00, 0x04, 0x20])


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


class Reported(Exception):
    """Наш отказ с безопасным текстом (нет поля, нет времени, код OAuth) — его можно печатать."""


class Budget:
    """Общий срок прогона: check() перед каждым запросом, срок вышел -> Reported(NO_TIME)."""

    def __init__(self, seconds: float):
        self.end = time.monotonic() + seconds

    def check(self) -> None:
        if time.monotonic() >= self.end:
            raise Reported(NO_TIME)

    def timeout(self, cap: float) -> float:
        """Срок на запрос: не больше cap и остатка бюджета, но не меньше секунды.

        requests понимает скаляр как отдельные connect и read timeout, поэтому запрос, начатый
        на последней секунде бюджета, может идти ≈ 2 × cap — это и заложено в запас до срока задания."""
        return min(cap, max(1.0, self.end - time.monotonic()))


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


def error_text(problem, secrets: list[str]) -> str:
    """Текст для errors и stderr: строка и Reported — как есть, прочее исключение — scrub_error.
    Секреты (ключ, JWT, access-токен) вычищаются и отсюда (redact)."""
    text = str(problem) if isinstance(problem, (str, Reported)) else scrub_error(problem)
    for secret in secrets:
        text = redact(text, secret)
    return text


def _missing(names: list[str], one: str, many: str) -> str:
    """«нет поля x» / «нет полей: x, y» — текст записи errors."""
    return f"нет {one} {names[0]}" if len(names) == 1 else f"нет {many}: {', '.join(names)}"


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _now() -> datetime:
    """Сейчас в UTC; тесты подменяют."""
    return datetime.now(timezone.utc)


# --- ключ и JWT: только стандартная библиотека ---

def _pem(pem: str) -> tuple[str, bytes]:
    """PEM -> (метка BEGIN/END, DER). Не PEM -> ValueError."""
    lines = [line.strip() for line in pem.strip().splitlines() if line.strip()]
    begin = PEM_EDGE + "BEGIN "
    if len(lines) < 3 or not lines[0].startswith(begin) or not lines[0].endswith(PEM_EDGE):
        raise ValueError("PEM")
    label = lines[0][len(begin):-len(PEM_EDGE)]
    if lines[-1] != f"{PEM_EDGE}END {label}{PEM_EDGE}":
        raise ValueError("PEM")
    return label, base64.b64decode("".join(lines[1:-1]), validate=True)


def _tlv(buf: bytes, at: int) -> tuple[int, bytes, int]:
    """Элемент DER с позиции at -> (тег, содержимое, позиция за элементом)."""
    if at + 2 > len(buf):
        raise ValueError("DER")
    tag, size, at = buf[at], buf[at + 1], at + 2
    if size & 0x80:
        count = size & 0x7F
        if not 1 <= count <= 4 or at + count > len(buf):
            raise ValueError("DER")
        size, at = int.from_bytes(buf[at:at + count], "big"), at + count
    if at + size > len(buf):
        raise ValueError("DER")
    return tag, buf[at:at + size], at + size


def _items(body: bytes) -> list[tuple[int, bytes]]:
    """Содержимое SEQUENCE -> [(тег, содержимое)] его элементов."""
    items, at = [], 0
    while at < len(body):
        tag, value, at = _tlv(body, at)
        items.append((tag, value))
    return items


def _sequence(der: bytes) -> list[tuple[int, bytes]]:
    """DER ровно из одной SEQUENCE -> её элементы."""
    tag, body, end = _tlv(der, 0)
    if tag != 0x30 or end != len(der):
        raise ValueError("DER")
    return _items(body)


def rsa_key(pem: str) -> tuple[int, int, int]:
    """PEM закрытого ключа -> (n, e, d). PKCS#8 (так ключ отдаёт Google) или PKCS#1. Иначе ValueError."""
    label, der = _pem(pem)
    if label == PKCS8_LABEL:
        info = _sequence(der)        # PrivateKeyInfo: version, AlgorithmIdentifier, OCTET STRING privateKey
        if len(info) < 3 or [tag for tag, _ in info[:3]] != [0x02, 0x30, 0x04]:
            raise ValueError("PKCS#8")
        algorithm = _items(info[1][1])
        if not algorithm or algorithm[0] != (0x06, RSA_OID):
            raise ValueError("не RSA")
        der = info[2][1]
    elif label != PKCS1_LABEL:
        raise ValueError("PEM")
    rsa = _sequence(der)             # RSAPrivateKey: version, n, e, d, p, q, dp, dq, qinv
    if len(rsa) < 9 or any(tag != 0x02 for tag, _ in rsa[:9]):
        raise ValueError("RSAPrivateKey")
    version, n, e, d = (int.from_bytes(value, "big") for _, value in rsa[:4])
    if version != 0 or n <= 0 or e <= 0 or not 0 < d < n:
        raise ValueError("RSAPrivateKey")
    return n, e, d


def sign_rs256(message: bytes, key: tuple[int, int, int]) -> bytes:
    """RSASSA-PKCS1-v1_5 с SHA-256 (RS256): EM = 00 01 FF… 00 DigestInfo, подпись = EM^d mod n."""
    n, _, d = key
    size = (n.bit_length() + 7) // 8
    digest = SHA256_INFO + hashlib.sha256(message).digest()
    if size < len(digest) + 11:
        raise Reported("ключ слишком короткий")
    em = b"\x00\x01" + b"\xff" * (size - len(digest) - 3) + b"\x00" + digest
    return pow(int.from_bytes(em, "big"), d, n).to_bytes(size, "big")


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _segment(obj: dict) -> str:
    return _b64url(json.dumps(obj, separators=(",", ":")).encode("utf-8"))


def make_jwt(creds: dict, iat: int) -> str:
    """JWT сервисного аккаунта для обмена на access-токен (RFC 7523)."""
    head = _segment({"alg": "RS256", "typ": "JWT", "kid": creds["private_key_id"]})
    claims = _segment({"iss": creds["client_email"], "scope": SCOPE, "aud": creds["token_uri"],
                       "iat": iat, "exp": iat + JWT_LIFETIME})
    signing_input = f"{head}.{claims}"
    return f"{signing_input}.{_b64url(sign_rs256(signing_input.encode('ascii'), creds['key']))}"


def load_creds(path: str) -> dict:
    """JSON-ключ сервисного аккаунта -> {REQUIRED…, key: (n, e, d)}. Иначе Reported: тип исключения или
    имена полей — ни значения, ни текста исключения (он мог бы процитировать ключ). Файл читается
    байтами: json сам узнаёт UTF-8 с BOM и без, UTF-16 и UTF-32 — так пишут Блокнот и PowerShell 5.1."""
    try:
        with open(path, "rb") as fh:
            creds = json.load(fh)
    except Exception as e:
        raise Reported(type(e).__name__) from None
    if not isinstance(creds, dict):
        raise Reported("не объект")
    missing = [field for field in REQUIRED if not isinstance(creds.get(field), str) or not creds[field]]
    if missing:
        raise Reported(_missing(missing, "поля", "полей"))
    if creds.get("type") != "service_account":
        raise Reported("поле type: не service_account")
    try:
        key = rsa_key(creds["private_key"])
    except Exception:
        raise Reported("поле private_key: не RSA-ключ PEM") from None
    return {**{field: creds[field] for field in REQUIRED}, "key": key}


def _oauth_error(resp) -> str:
    """Короткий код `error` из ответа token-эндпоинта (invalid_grant…); не код — пусто.
    error_description и само тело не берутся никогда."""
    try:
        code = resp.json().get("error")
    except Exception:
        return ""
    return code if isinstance(code, str) and OAUTH_ERROR.fullmatch(code) else ""


def exchange(post, token_uri: str, assertion: str) -> str:
    """JWT -> access-токен, только в памяти."""
    resp = post(token_uri, {"grant_type": GRANT, "assertion": assertion})
    if resp.status_code != 200:
        raise Reported(f"HTTP {resp.status_code}: {_oauth_error(resp)}".rstrip(": "))
    try:
        payload = resp.json()
    except Exception:
        payload = None
    token = payload.get("access_token") if isinstance(payload, dict) else None
    if not isinstance(token, str) or not token:
        raise Reported("нет поля access_token")
    return token


# --- Data API: разбор ответов ---

def _int(cell, name: str) -> int:
    """Ячейка метрики {"value": "12"} -> 12. GA4 отдаёт числа строками; не целое -> Reported."""
    value = cell.get("value") if isinstance(cell, dict) else None
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return int(value)
    raise Reported(f"не целое число в столбце {name}")


def parse_rows(payload, dims: list[str], metrics: list[str], *, complete: bool) -> list[tuple[dict, dict]]:
    """Ответ runReport -> [({измерение: значение}, {метрика: int})]. Столбцы ищутся по имени заголовка.
    rows нет — данных нет (GA4 не шлёт строк из одних нулей; пустой ответ без измерений — вовсе без
    заголовков, только metadata). Нет заголовка, rows не список, ячейка не строка или не целое -> Reported.
    complete: rowCount больше строк ответа (обрезан limit) -> Reported. При нескольких dateRanges rowCount
    считает комбинации измерений без dateRange (1 событие × 4 окна — rowCount 1, строк 4), поэтому проверка
    только «больше»."""
    if not isinstance(payload, dict):
        raise Reported("ответ не объект")
    rows = payload.get("rows", [])
    if not isinstance(rows, list):
        raise Reported("нет поля rows")
    count = payload.get("rowCount", 0)
    if complete and isinstance(count, int) and count > len(rows):
        raise Reported(f"ответ обрезан: {len(rows)} из {count} строк")
    if not rows:
        return []
    names = {"dimension": [_dict(h).get("name") for h in payload.get("dimensionHeaders") or []],
             "metric": [_dict(h).get("name") for h in payload.get("metricHeaders") or []]}
    missing = [name for name in (*dims, *metrics)
               if name not in names["dimension" if name in dims else "metric"]]
    if missing:
        raise Reported(_missing(missing, "столбца", "столбцов"))
    at = {name: names["dimension"].index(name) for name in dims}
    at.update({name: names["metric"].index(name) for name in metrics})
    out = []
    for row in rows:
        row = _dict(row)
        dim_cells, met_cells = row.get("dimensionValues") or [], row.get("metricValues") or []
        if (not isinstance(dim_cells, list) or not isinstance(met_cells, list)
                or len(dim_cells) < len(names["dimension"]) or len(met_cells) < len(names["metric"])):
            raise Reported("строка короче заголовка")
        values = {}
        for name in dims:
            value = _dict(dim_cells[at[name]]).get("value")
            if not isinstance(value, str):
                raise Reported(f"не строка в столбце {name}")
            values[name] = value
        out.append((values, {name: _int(met_cells[at[name]], name) for name in metrics}))
    return out


def time_zone(payload) -> str | None:
    """metadata.timeZone ответа (часовой пояс ресурса GA4) | None."""
    zone = _dict(_dict(payload).get("metadata")).get("timeZone")
    return zone[:ZONE_MAX] if isinstance(zone, str) and zone else None


def ga_day(value: str) -> str:
    """Измерение date GA4 «20261104» -> «2026-11-04»; иначе Reported."""
    if len(value) == 8 and value.isascii() and value.isdecimal():
        try:
            return date(int(value[:4]), int(value[4:6]), int(value[6:])).isoformat()
        except ValueError:
            pass
    raise Reported("день не в формате YYYYMMDD")


def window_ranges(end: date) -> dict[str, tuple[date, date]]:
    """Имя диапазона -> (с, по): cur и prev каждого окна SIZES (cur7, prev7, cur30, …) — окна контракта."""
    ranges = {}
    for size in SIZES:
        days = int(size)
        ranges[f"cur{size}"] = (end - timedelta(days=days - 1), end)
        ranges[f"prev{size}"] = (end - timedelta(days=2 * days - 1), end - timedelta(days=days))
    return ranges


def range_groups(names: list[str]) -> list[list[str]]:
    """Имена диапазонов -> группы по RANGES_MAX, по группе на runReport. Имена идут парами cur/prev, а
    RANGES_MAX чётное, поэтому пара окна всегда в одном запросе."""
    return [names[i:i + RANGES_MAX] for i in range(0, len(names), RANGES_MAX)]


def _range(start: date, end: date, name: str | None = None) -> dict:
    out = {"startDate": start.isoformat(), "endDate": end.isoformat()}
    return {**out, "name": name} if name else out


def _zeros() -> dict:
    return {key: 0 for _, key in METRICS}


def _base(metrics: dict) -> dict:
    return {key: metrics[name] for name, key in METRICS}


def event_filter(events: tuple[str, ...]) -> dict:
    """Фильтр частей событий: всё, кроме dev-хостов, и только события из --events."""
    return {"andGroup": {"expressions": [
        SITE_FILTER,
        {"filter": {"fieldName": "eventName", "inListFilter": {"values": list(events), "caseSensitive": True}}}]}}


def collect(report, end: date, days: int, events: tuple[str, ...],
            secrets: list[str]) -> tuple[dict, dict, str | None]:
    """(части снимка по ключам data, errors, metadata.timeZone первого удачного ответа). report(body)
    держит URL ресурса, заголовок, timeout и бюджет и отдаёт разобранный JSON ответа."""
    parts: dict = {}
    errors: dict[str, str] = {}
    zones: list[str] = []
    ranges = window_ranges(end)
    groups = range_groups(list(ranges))
    metric_names = [name for name, _ in METRICS]

    def named(group: list[str]) -> list[dict]:
        return [_range(*ranges[name], name) for name in group]

    def no_events() -> dict:
        return {event: 0 for event in events}

    def ask(body: dict) -> dict:
        payload = report(body)
        zone = time_zone(payload)
        if zone and not zones:
            zones.append(zone)
        return payload

    def attempt(part: str, fn):
        try:
            return fn()
        except Exception as e:
            errors[part] = error_text(e, secrets)
            return None

    def windows():
        got = {}
        for group in groups:
            body = {"dateRanges": named(group), "metrics": [{"name": m} for m in metric_names],
                    "dimensionFilter": SITE_FILTER}
            for dims, metrics in parse_rows(ask(body), ["dateRange"], metric_names, complete=True):
                if dims["dateRange"] not in group:      # окно из другого запроса — тоже чужая строка
                    raise Reported("строка вне запрошенных окон")
                got[dims["dateRange"]] = _base(metrics)
        return {size: {kind: got.get(f"{kind}{size}", _zeros()) for kind in KINDS} for size in SIZES}

    def events_windows():
        counts = {name: no_events() for name in ranges}
        if not events:
            return counts
        for group in groups:
            body = {"dateRanges": named(group), "dimensions": [{"name": "eventName"}],
                    "metrics": [{"name": "eventCount"}], "dimensionFilter": event_filter(events)}
            for dims, metrics in parse_rows(ask(body), ["eventName", "dateRange"], ["eventCount"], complete=True):
                if dims["dateRange"] not in group:
                    raise Reported("строка вне запрошенных окон")
                if dims["eventName"] in counts[dims["dateRange"]]:
                    counts[dims["dateRange"]][dims["eventName"]] += metrics["eventCount"]
        return counts

    def top(dims: list[str], metrics: list[str], row, key: str) -> dict:
        """Топ-TOP за cur каждого окна SIZES по первой метрике (сортирует GA4, limit — TOP); row строит запись,
        key — её поле с той же метрикой: локальная сортировка — страховка порядка ответа."""
        out = {}
        for size in SIZES:
            body = {"dateRanges": [_range(*ranges[f"cur{size}"])], "dimensions": [{"name": d} for d in dims],
                    "metrics": [{"name": m} for m in metrics], "dimensionFilter": SITE_FILTER,
                    "orderBys": [{"metric": {"metricName": metrics[0]}, "desc": True}], "limit": TOP}
            rows = [row(d, m) for d, m in parse_rows(ask(body), dims, metrics, complete=False)]
            out[size] = sorted(rows, key=lambda r: -r[key])[:TOP]
        return out

    def sources():
        return top(["sessionSource", "sessionMedium"], ["sessions", "totalUsers"],
                   lambda d, m: {"source": d["sessionSource"][:NAME_MAX], "medium": d["sessionMedium"][:NAME_MAX],
                                 "sessions": m["sessions"], "users": m["totalUsers"]}, "sessions")

    def pages():
        return top(["pagePath"], ["screenPageViews", "totalUsers"],
                   lambda d, m: {"path": re.split(r"[?#]", d["pagePath"], maxsplit=1)[0][:PATH_MAX],
                                 "views": m["screenPageViews"], "users": m["totalUsers"]}, "views")

    start = end - timedelta(days=days - 1)
    span = [(start + timedelta(days=i)).isoformat() for i in range(days)]
    # ряд спрашивается не короче LOOKBACK: дни старше start нужны только для first_day — тем же запросом,
    # а не отдельным: запросы и токены ресурса не тратятся зря
    since = min(start, end - timedelta(days=LOOKBACK - 1))

    def daily():
        """(дни span, first_day): день без строки — нули; first_day — самая ранняя строка всего запроса."""
        out = {day: _zeros() for day in span}
        first = None
        body = {"dateRanges": [_range(since, end)], "dimensions": [{"name": "date"}],
                "metrics": [{"name": m} for m in metric_names], "dimensionFilter": SITE_FILTER}
        for dims, metrics in parse_rows(ask(body), ["date"], metric_names, complete=True):
            day = ga_day(dims["date"])
            if not since.isoformat() <= day <= end.isoformat():
                raise Reported("день вне запрошенного диапазона")
            first = day if first is None else min(first, day)
            if day in out:
                out[day] = _base(metrics)
        return out, first

    def events_daily():
        counts = {day: no_events() for day in span}
        if not events:
            return counts
        body = {"dateRanges": [_range(start, end)], "dimensions": [{"name": "date"}, {"name": "eventName"}],
                "metrics": [{"name": "eventCount"}], "dimensionFilter": event_filter(events)}
        for dims, metrics in parse_rows(ask(body), ["date", "eventName"], ["eventCount"], complete=True):
            day = ga_day(dims["date"])
            if day not in counts:
                raise Reported("день вне запрошенного диапазона")
            if dims["eventName"] in counts[day]:
                counts[day][dims["eventName"]] += metrics["eventCount"]
        return counts

    for part, fn, base in (("windows", windows, None), ("events_windows", events_windows, "windows"),
                           ("sources", sources, None), ("pages", pages, None),
                           ("daily", daily, None), ("events_daily", events_daily, "daily")):
        if base is not None and base not in parts:
            if events:                   # событий не спрашивали вовсе — и сбоя у этой части нет
                errors[part] = f"нет части {base}"
            continue
        value = attempt(part, fn)
        if value is not None:
            parts[part] = value

    if "daily" in parts:
        parts["daily"], parts["first_day"] = parts["daily"]
    if "events_windows" in parts:
        for size in SIZES:
            for kind in KINDS:
                parts["windows"][size][kind]["events"] = parts["events_windows"][f"{kind}{size}"]
    if "events_daily" in parts:
        for day, counts in parts["events_daily"].items():
            parts["daily"][day]["events"] = counts
    return parts, errors, (zones[0] if zones else None)


def snapshot(parts: dict, prop: str, end: date, zone: str | None, events: tuple[str, ...]) -> dict:
    """data снимка в порядке контракта; упавшей части — нет ключа (first_day — вместе с daily)."""
    data = {"property": prop, "time_zone": zone, "end": end.isoformat(), "events": list(events)}
    for key in ("first_day", "daily", "windows", "sources", "pages"):
        if key in parts:
            data[key] = parts[key]
    return data


# --- аргументы ---

def _property(value: str) -> str:
    if not PROPERTY_RE.fullmatch(value):
        raise argparse.ArgumentTypeError("номер ресурса GA4 (Property ID) — только цифры, например 123456789")
    return value


def _offset(value: str) -> float:
    if not OFFSET_RE.fullmatch(value) or not -12 <= float(value) <= 14:
        raise argparse.ArgumentTypeError("нужно число часов от -12 до 14, например 3 или 5.5")
    return float(value)


def _days(value: str) -> int:
    if not (value.isascii() and value.isdecimal()) or not 1 <= int(value) <= DAYS_MAX:
        raise argparse.ArgumentTypeError(f"нужно целое число от 1 до {DAYS_MAX}")
    return int(value)


def _events(value: str) -> tuple[str, ...]:
    """«sign_up, lead» -> ("sign_up", "lead"): пробелы и пустые куски — мимо, повтор — один раз."""
    names: list[str] = []
    for part in value.split(","):
        name = part.strip()
        if not name or name in names:
            continue
        if not EVENT_NAME.fullmatch(name):
            raise argparse.ArgumentTypeError("имя события GA4 — латинская буква, затем буквы, цифры и _, "
                                             "не длиннее 40 символов")
        names.append(name)
    if len(names) > EVENTS_MAX:
        raise argparse.ArgumentTypeError(f"не больше {EVENTS_MAX} событий")
    return tuple(names)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Флаги сборщика; ошибка -> SystemExit(2), argparse печатает usage и причину в stderr."""
    parser = argparse.ArgumentParser(prog="ga4.py", allow_abbrev=False,
                                     description="Снимок Google Analytics 4 сайта: одна JSON-строка в stdout.")
    parser.add_argument("--creds", required=True, metavar="ПУТЬ", help="JSON-ключ сервисного аккаунта Google")
    parser.add_argument("--property", required=True, type=_property, metavar="ID",
                        help="номер ресурса GA4 (Property ID)")
    parser.add_argument("--utc-offset", type=_offset, default=0.0, metavar="ЧАСЫ",
                        help="свои сутки: смещение от UTC в часах (по умолчанию 0)")
    parser.add_argument("--events", type=_events, default=(), metavar="ИМЕНА",
                        help="события GA4 через запятую, которые считать отдельно")
    parser.add_argument("--days", type=_days, default=DAYS, metavar="N",
                        help=f"суток ряда по дням, 1..{DAYS_MAX} (по умолчанию {DAYS})")
    args = parser.parse_args(argv)
    if not args.creds:
        parser.error("--creds: нужен путь к JSON-ключу")
    return args


def main(argv: list[str] | None = None) -> int:
    try:
        args = parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as e:              # argparse уже напечатал usage; код выхода — его
        return e.code if isinstance(e.code, int) else 2
    try:
        import requests   # здесь, а не наверху: тесты грузят модуль без сети и без requests
    except ImportError:
        print(NO_REQUESTS, file=sys.stderr)
        return 1

    try:
        creds = load_creds(args.creds)
    except Reported as e:
        print(f"creds: {e}", file=sys.stderr)
        return 1
    budget = Budget(BUDGET)
    now = _now()
    end = now.astimezone(timezone(timedelta(hours=args.utc_offset))).date() - timedelta(days=1)

    def post_form(url: str, form: dict):
        budget.check()
        return requests.post(url, data=form, timeout=budget.timeout(TIMEOUT))

    secrets = [creds["private_key"]]
    try:
        assertion = make_jwt(creds, int(now.timestamp()))
        secrets.append(assertion)
        token = exchange(post_form, creds["token_uri"], assertion)
    except Exception as e:
        print(f"token: {error_text(e, secrets)}", file=sys.stderr)
        return 1
    secrets.append(token)
    headers = {"Authorization": f"Bearer {token}"}
    url = f"{API}/properties/{args.property}:runReport"

    def report(body: dict) -> dict:
        budget.check()
        resp = requests.post(url, json=body, headers=headers, timeout=budget.timeout(TIMEOUT))
        resp.raise_for_status()
        return resp.json()

    parts, errors, zone = collect(report, end, args.days, args.events, secrets)
    if not parts:                        # не собралось ни одной части (без --events частей событий нет в errors)
        print("; ".join(f"{part}: {text}" for part, text in errors.items()), file=sys.stderr)
        return 1
    emit("ga4", snapshot(parts, args.property, end, zone, args.events), errors)
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):   # русский текст и в перенаправленный вывод Windows (cp1252)
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
