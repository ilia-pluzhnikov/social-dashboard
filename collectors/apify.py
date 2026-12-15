"""Apify: сколько потрачено из месячного лимита аккаунта — сборщик дашборда.

    python collectors/apify.py --creds secrets/apify.json

Один GET /v2/users/me/limits: акторы не запускает и денег не тратит. Файл --creds — тот же
JSON {"api_token": "<токен Apify>"}, что у linkedin.py. Токен уходит только заголовком
`Authorization: Bearer`, никогда параметром URL.

Отдельное задание, а не часть linkedin.py: когда деньги на аккаунте кончились, скрейп падает
с 402 и снимка LinkedIn нет, а цифра расхода нужна как раз тогда.

    -> source "apify", data = {"main": {"used_usd", "limit_usd", "cycle_start", "cycle_end"}}:
    потрачено и лимит за цикл биллинга, границы цикла (ISO UTC, как отдаёт Apify; цикл идёт
    не по календарному месяцу). Остальное из ответа отбрасывается.

Нет кредов, отказ запроса или ответ без суммы и лимита -> exit 1, причина в stderr (scrub_error,
токен вычищен): снимка без единственной части нет. Нет границы цикла — запись errors["cycle"],
снимок годен. Таймаут requests (10, 20) с запасом укладывается в срок задания (socialdash/jobs.py).
"""
import argparse
import json
import os
import sys
from datetime import datetime, timezone

URL = "https://api.apify.com/v2/users/me/limits"
TIMEOUT = (10, 20)              # connect, read
PART = "main"                   # ключ data: формат снимка оставляет место для второго аккаунта
USD_FIELDS = (("current", "monthlyUsageUsd", "used_usd"), ("limits", "maxMonthlyUsageUsd", "limit_usd"))   # часть, поле -> ключ
CYCLE_FIELDS = (("startAt", "cycle_start"), ("endAt", "cycle_end"))
# Python окружения из корня репозитория — для подсказок: голого python в macOS и Linux часто нет,
# а в Windows это глобальный Python без зависимостей
VENV_PYTHON = r".venv\Scripts\python.exe" if os.name == "nt" else ".venv/bin/python"
NO_REQUESTS = ("нет библиотеки requests — запускайте Python из .venv; поставить в него: "
               f"{VENV_PYTHON} -m pip install -r requirements.txt")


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
    """Наш отказ с безопасным текстом (нет поля, нет кредов) — его можно печатать."""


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


def error_text(problem, secret: str | None) -> str:
    """Текст для stderr: Reported — как есть, прочее исключение — scrub_error; токен вычищается."""
    text = str(problem) if isinstance(problem, Reported) else scrub_error(problem)
    return redact(text, secret or "")


def _missing(names: list[str]) -> str:
    """«нет поля x» / «нет полей: x, y» — текст записи errors."""
    return f"нет поля {names[0]}" if len(names) == 1 else f"нет полей: {', '.join(names)}"


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _usd(value) -> int | float | None:
    """Сумма ответа: число как есть; bool, строка, null -> None."""
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def load_field(path: str, field: str) -> str:
    """Строка field из JSON-файла path без пробелов по краям; нет или пустая -> Reported с именем
    файла и поля или типом исключения — ни значения, ни текста исключения (он мог бы процитировать кред).
    Файл читается байтами: json сам узнаёт UTF-8 с BOM и без, UTF-16 и UTF-32 — так пишут Блокнот
    и PowerShell 5.1."""
    name = os.path.basename(path)
    try:
        with open(path, "rb") as fh:
            creds = json.load(fh)
    except Exception as e:
        raise Reported(f"{name}: {type(e).__name__}") from None
    if not isinstance(creds, dict):
        raise Reported(f"{name}: не объект")
    value = creds.get(field)
    value = value.strip() if isinstance(value, str) else ""
    if not value:
        raise Reported(f"{name}: нет поля {field}")
    return value


def collect(payload) -> tuple[dict, str | None]:
    """Ответ /users/me/limits -> (часть снимка, текст про границы цикла или None); нет суммы или лимита -> Reported."""
    body = _dict(_dict(payload).get("data"))
    data = {key: _usd(_dict(body.get(part)).get(field)) for part, field, key in USD_FIELDS}
    no_usd = [field for _, field, key in USD_FIELDS if data[key] is None]
    if no_usd:
        raise Reported(_missing(no_usd))
    cycle = _dict(body.get("monthlyUsageCycle"))
    for field, key in CYCLE_FIELDS:
        stamp = cycle.get(field)
        data[key] = stamp if isinstance(stamp, str) and stamp else None
    no_cycle = [field for field, key in CYCLE_FIELDS if data[key] is None]
    return data, (_missing(no_cycle) if no_cycle else None)


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Аргументы запуска; неверные -> SystemExit(2) с подсказкой usage (argparse)."""
    parser = argparse.ArgumentParser(prog="apify.py", description="Apify: потрачено из месячного лимита.")
    parser.add_argument("--creds", required=True, help='JSON-файл {"api_token": "<токен Apify>"}')
    return parser.parse_args(argv)


def _requests():
    """requests — здесь, а не наверху: тесты грузят модуль без сети и без него, а человек без
    установленных зависимостей получает подсказку вместо трейсбека."""
    try:
        import requests
    except ImportError:
        raise Reported(NO_REQUESTS) from None
    return requests


def main(argv: list[str] | None = None) -> int:
    try:
        args = parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as e:          # argparse: неверные аргументы — 2, --help — 0
        return e.code if isinstance(e.code, int) else 2
    token = None
    try:
        token = load_field(args.creds, "api_token")
        resp = _requests().get(URL, headers={"Authorization": f"Bearer {token}"}, timeout=TIMEOUT)
        resp.raise_for_status()
        part, no_cycle = collect(resp.json())
    except Exception as e:
        print(error_text(e, token), file=sys.stderr)
        return 1
    emit("apify", {PART: part}, {"cycle": no_cycle} if no_cycle else {})
    return 0


if __name__ == "__main__":
    sys.exit(main())
