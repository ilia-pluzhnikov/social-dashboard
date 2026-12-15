"""YouTube — сборщик дашборда: свой канал через YouTube Data API v3 и YouTube Analytics API.

    python collectors/youtube.py --creds secrets/youtube.json

Файл ключей (его пишет scripts/youtube_login.py): JSON с непустыми строками refresh_token,
client_id, client_secret и token_uri; лишние поля не мешают. Нет поля -> exit 1, в stderr только
имя поля. Access-токен берётся в памяти: POST token_uri с grant_type=refresh_token (секреты — в теле
формы, не в URL). Файл ключей сборщик не перезаписывает никогда: свежий токен живёт только в этом
процессе. Отказ refresh -> exit 1: «token: refresh HTTP <код>: <короткий error>» — только код вида
invalid_grant, без error_description и тела. Дальше access-токен уходит только заголовком
`Authorization: Bearer`. Запросы только на чтение: хватает прав youtube.readonly и
yt-analytics.readonly.

Части снимка (каждая в своём try: отказ -> errors[часть], остальное отдаётся):
    channel    channels?part=snippet,statistics,contentDetails&mine=true -> title, custom_url
               (хендл канала вида @name; у канала без хендла — None, это не ошибка),
               subscribers, views_total
    videos     uploads-плейлист: playlistItems (50 последних; все моложе VIDEOS_DAYS — листается дальше,
               до UPLOAD_PAGES страниц, см. upload_ids) + videos?part=snippet,statistics,status
               пачками по 50 -> только public: [{id, published_at (ISO как отдаёт API), title (≤ 80),
               views}], без status, описаний и тегов. Под OAuth владельца плейлист отдаёт и private
               (в том числе запланированные), и unlisted — это не публикации
    analytics  youtubeAnalytics v2 reports, dimensions=day, ANALYTICS_DAYS суток по сегодня (UTC) ->
               daily, data_from (первый запрошенный день) и data_through (последний день с данными:
               Analytics отстаёт на 2–3 дня). data_from нужен блоку, чтобы отличить «дня нет в
               отчёте — данных за него у Analytics нет» от «день не запрашивали»: сумма по второму
               была бы числом за меньший срок под подписью большего окна
Ответ без ожидаемого поля — тоже запись в errors, а не молчаливый None. Exit 1 — если нет
ключей, не удался refresh или не собралось ни одной части; exit 2 — неверные аргументы.

Глубина отчёта: самое длинное окно страницы (WINDOWS) и такое же прошлое окно для «к прошлым
90 дням» — 2 × 90 суток по data_through, плюс LAG_DAYS на отставание Analytics: 186 суток.
Отстанет Analytics больше чем на LAG_DAYS — сумма за 90 дней останется, а «к прошлым 90 дням»
блок покажет «—» с заметкой: прошлое окно отчётом не покрыто, а не досчитано.
Документация reports.query длину диапазона не ограничивает (startDate и endDate — даты
YYYY-MM-DD, maxResults необязателен), лимит строк для отчёта канала по дням в ней не указан (он
есть только у отчётов-топов), а в ответе нет токена следующей страницы: отчёт приходит одним
ответом, строка на день. Запрос по-прежнему
один, и бюджет времени, и квота от глубины не зависят. Размер снимка: ≈ 70–80 байт на день
отчёта — 12–15 КБ на снимок при 186 сутках, data/youtube.jsonl растёт на 4,5–5,5 МБ в год
(снимок суточный); плюс строки видео — до ≈ 10 КБ на страницу загрузок.

Сроки: все запросы идут в бюджете 120 с от старта, timeout запроса — 20 с, но не больше
остатка бюджета. Скалярный timeout requests задаёт connect и read по отдельности, так что
зависший запрос идёт до ≈ 2 × 20 с: 120 + 40 укладываются в срок задания (socialdash/jobs.py),
а запас раннера покрывает старт интерпретатора. Исчерпан -> errors[часть] =
"нет времени (бюджет 120 с)", снимок всё равно печатается. Порядок — от точечных значений
(подписчики, просмотры видео сейчас) к истории Analytics, которую следующий прогон доберёт.

Тексты ошибок проходят scrub_error, а затем из них вычищаются секреты — по их началу:
scrub_error обрезает текст до 200 символов, и полного секрета в строке может уже не быть.
"""
import argparse
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone

DATA_API = "https://www.googleapis.com/youtube/v3"
ANALYTICS = "https://youtubeanalytics.googleapis.com/v2/reports"
TIMEOUT = 20                    # секунд на connect и отдельно на read, не больше остатка бюджета
BUDGET = 120                    # секунд на все запросы; + 2 × TIMEOUT ≤ сроку задания youtube
NO_TIME = f"нет времени (бюджет {BUDGET} с)"
REQUIRED = ("refresh_token", "client_id", "client_secret", "token_uri")
OAUTH_ERROR = re.compile(r"[a-z_]{1,40}")    # код ошибки OAuth (RFC 6749): invalid_grant, invalid_client…
# Python окружения из корня репозитория — для подсказок: голого python в macOS и Linux часто нет,
# а в Windows это глобальный Python без зависимостей
VENV_PYTHON = r".venv\Scripts\python.exe" if os.name == "nt" else ".venv/bin/python"
RELOGIN = f"токен отозван или истёк — войдите заново: {VENV_PYTHON} scripts/youtube_login.py --client …"
NO_REQUESTS = ("нет библиотеки requests — запускайте Python из .venv; поставить в него: "
               f"{VENV_PYTHON} -m pip install -r requirements.txt")
# Загрузок на странице: та же единица квоты, что и 10, а приватные загрузки не заслоняют
# публичные видео; videos?id= принимает до 50 id за запрос.
VIDEOS_MAX = 50
TITLE_MAX = 80
CHANNEL_TITLE_MAX = 100         # у YouTube название канала не длиннее 100 символов
# Окна страницы в сутках — те же, что socialdash.blocks.WINDOWS (тест сверяет): сборщик — самодостаточный
# файл и пакет не импортирует.
WINDOWS = ("7", "30", "90")
LAG_DAYS = 6                    # запас на отставание Analytics: обычно 2–3 дня, бывает больше
# самое длинное окно и такое же прошлое окно перед ним, по data_through, плюс отставание
ANALYTICS_DAYS = 2 * max(int(w) for w in WINDOWS) + LAG_DAYS
# Загрузки листаются страницами по VIDEOS_MAX, пока не дойдут до видео старше VIDEOS_DAYS: график выхода
# контента — 13 недель, его первая неделя начинается до 90 суток назад, ещё неделя — запас.
VIDEOS_DAYS = max(int(w) for w in WINDOWS) + 7
# Больше 200 загрузок за VIDEOS_DAYS — ранние недели неполные (запись в errors): снимок суточный,
# каждая страница — ещё два запроса из общего бюджета и ≈ 10 КБ строк видео.
UPLOAD_PAGES = 4
ANALYTICS_METRICS = "views,estimatedMinutesWatched,subscribersGained,subscribersLost"
COLUMNS = {"views": "views", "estimatedMinutesWatched": "minutes",      # столбец отчёта -> ключ daily
           "subscribersGained": "gained", "subscribersLost": "lost"}
VIDEO_FIELDS = (("publishedAt", "published_at"), ("title", "title"), ("viewCount", "views"))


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
    """Наш отказ с безопасным текстом (нет поля, нет времени, код refresh) — его можно печатать."""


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
    Секреты (refresh_token, client_secret, access-токен) вычищаются и отсюда (redact)."""
    text = str(problem) if isinstance(problem, (str, Reported)) else scrub_error(problem)
    for secret in secrets:
        text = redact(text, secret)
    return text


def _missing(names: list[str], one: str, many: str) -> str:
    """«нет поля x» / «нет полей: x, y» — текст записи errors."""
    return f"нет {one} {names[0]}" if len(names) == 1 else f"нет {many}: {', '.join(names)}"


def _count(value) -> int | None:
    """Счётчик Data API -> int: API отдаёт его строкой («24»); не число -> None."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return int(value)
    return None


def _number(value) -> int | float | None:
    """Ячейка отчёта Analytics: число как есть; bool, строка, null -> None."""
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _text(value, limit: int) -> str | None:
    """Непустая строка без пробелов по краям, не длиннее limit; иначе None."""
    if not isinstance(value, str):
        return None
    return value.strip()[:limit] or None


def _is_day(value) -> bool:
    try:
        return isinstance(value, str) and len(value) == 10 and bool(date.fromisoformat(value))
    except ValueError:
        return False


def _moment(value) -> datetime | None:
    """Метка времени Data API («2026-10-17T09:00:00Z») -> aware datetime; не разобрать -> None."""
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def _items(payload) -> list[dict]:
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise Reported("нет поля items")
    return [item for item in items if isinstance(item, dict)]


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def load_creds(path: str) -> dict:
    """Файл ключей -> dict с непустыми строками REQUIRED. Иначе Reported: тип исключения или
    имена полей — ни значения, ни текста исключения (он мог бы процитировать ключ). Файл читается
    байтами: json сам узнаёт UTF-8 с BOM и без, UTF-16 и UTF-32 — так пишут Блокнот и PowerShell 5.1."""
    try:
        with open(path, "rb") as fh:
            creds = json.load(fh)
    except FileNotFoundError:
        raise Reported("FileNotFoundError — файл создаёт scripts/youtube_login.py") from None
    except Exception as e:
        raise Reported(type(e).__name__) from None
    if not isinstance(creds, dict):
        raise Reported("не объект")
    missing = [field for field in REQUIRED if not isinstance(creds.get(field), str) or not creds[field]]
    if missing:
        raise Reported(_missing(missing, "поля", "полей"))
    return creds


def _oauth_error(resp) -> str:
    """Короткий код `error` из ответа token-эндпоинта (invalid_grant…); не код — пусто.
    error_description и само тело не берутся никогда."""
    try:
        code = resp.json().get("error")
    except Exception:
        return ""
    return code if isinstance(code, str) and OAUTH_ERROR.fullmatch(code) else ""


def refresh(post, creds: dict) -> str:
    """Access-токен по refresh_token — только в памяти: файл ключей не трогается."""
    resp = post(creds["token_uri"], {"grant_type": "refresh_token", "refresh_token": creds["refresh_token"],
                                     "client_id": creds["client_id"], "client_secret": creds["client_secret"]})
    if resp.status_code != 200:
        code = _oauth_error(resp)
        hint = f" ({RELOGIN})" if code == "invalid_grant" else ""
        raise Reported(f"refresh HTTP {resp.status_code}: {code}".rstrip(": ") + hint)
    try:
        payload = resp.json()
    except Exception:
        payload = None
    token = payload.get("access_token") if isinstance(payload, dict) else None
    if not isinstance(token, str) or not token:
        raise Reported("нет поля access_token")
    return token


def parse_channel(payload) -> tuple[dict, str | None, list[str]]:
    """channels mine=true -> ({title, custom_url, subscribers, views_total}, id uploads-плейлиста | None,
    [нет полей]). customUrl в «нет полей» не идёт: у канала может не быть хендла."""
    items = _items(payload)
    if not items:
        raise Reported("нет канала")
    snippet, stats = _dict(items[0].get("snippet")), _dict(items[0].get("statistics"))
    details = _dict(items[0].get("contentDetails"))
    values = {"title": _text(snippet.get("title"), CHANNEL_TITLE_MAX),
              "custom_url": _text(snippet.get("customUrl"), CHANNEL_TITLE_MAX),
              "subscribers": _count(stats.get("subscriberCount")), "views_total": _count(stats.get("viewCount"))}
    missing = [name for name, key in (("title", "title"), ("subscriberCount", "subscribers"),
                                      ("viewCount", "views_total"))
               if values[key] is None]
    uploads = _dict(details.get("relatedPlaylists")).get("uploads")
    return values, (uploads if isinstance(uploads, str) and uploads else None), missing


def playlist_page(payload) -> tuple[list[tuple[str, datetime | None]], str | None]:
    """Страница playlistItems -> ([(id видео, videoPublishedAt | None)] в порядке плейлиста (uploads —
    новые первыми), nextPageToken | None). Даты нет или не разобрать -> None: по ней только решается,
    листать ли дальше, а в снимок идёт publishedAt из videos."""
    rows = []
    for item in _items(payload):
        details = _dict(item.get("contentDetails"))
        vid = details.get("videoId")
        if isinstance(vid, str) and vid:
            rows.append((vid, _moment(details.get("videoPublishedAt"))))
    token = payload.get("nextPageToken")
    return rows, (token if isinstance(token, str) and token else None)


def video_rows(ids: list[str], payload) -> tuple[list[dict], str | None]:
    """videos?part=snippet,statistics,status -> строки контракта в порядке ids и текст проблемы | None.

    Публикация — только status.privacyStatus == "public": под OAuth владельца uploads-плейлист
    отдаёт и private (запланированные с publishAt — тоже private), и unlisted — они в снимок не идут.
    Нет privacyStatus -> видео не берётся, «у k видео нет …».
    Только id, published_at, title (≤ 80) и views: status, описание, теги и прочее в снимок не идут.
    Поле без значения -> None и «нет поля …»; видео, которого нет в ответе, -> «нет k из n видео».
    """
    by_id = {item.get("id"): item for item in _items(payload)}
    rows, missing, absent, unknown = [], set(), 0, 0
    for vid in ids:
        item = by_id.get(vid)
        if item is None:
            absent += 1
            continue
        privacy = _dict(item.get("status")).get("privacyStatus")
        if not isinstance(privacy, str) or not privacy:
            unknown += 1
            continue
        if privacy != "public":
            continue
        snippet, stats = _dict(item.get("snippet")), _dict(item.get("statistics"))
        published, title = snippet.get("publishedAt"), snippet.get("title")
        row = {"id": vid,
               "published_at": published if isinstance(published, str) and published else None,
               "title": title.strip()[:TITLE_MAX] if isinstance(title, str) else None,
               "views": _count(stats.get("viewCount"))}
        missing.update(name for name, key in VIDEO_FIELDS if row[key] is None)
        rows.append(row)
    problems = []
    if missing:
        problems.append(_missing([name for name, _ in VIDEO_FIELDS if name in missing], "поля", "полей"))
    if absent:
        problems.append(f"нет {absent} из {len(ids)} видео")
    if unknown:
        problems.append(f"у {unknown} видео нет status.privacyStatus")
    return rows, "; ".join(problems) or None


def parse_report(resp) -> tuple[dict, str | None]:
    """Ответ reports (dimensions=day) -> ({день: {views, minutes, gained, lost}}, последний день | None).

    День — календарная дата канала, как её отдаёт Analytics: ключ как есть.
    rows Analytics не присылает, когда за период данных нет -> ({}, None). Строка с неразборчивым
    днём или короче заголовка пропускается; ячейка не число -> None. Столбцы ищутся по имени.
    Нет columnHeaders или запрошенного столбца, rows не список -> Reported.
    """
    headers = resp.get("columnHeaders") if isinstance(resp, dict) else None
    if not isinstance(headers, list):
        raise Reported("нет поля columnHeaders")
    names = [_dict(header).get("name") for header in headers]
    missing = [name for name in ("day", *COLUMNS) if name not in names]
    if missing:
        raise Reported(_missing(missing, "столбца", "столбцов"))
    rows = resp.get("rows", [])
    if not isinstance(rows, list):
        raise Reported("нет поля rows")
    at = {name: names.index(name) for name in ("day", *COLUMNS)}
    daily = {}
    for row in rows:
        if not isinstance(row, list) or len(row) < len(names) or not _is_day(row[at["day"]]):
            continue
        daily[row[at["day"]]] = {key: _number(row[at[name]]) for name, key in COLUMNS.items()}
    return daily, (max(daily) if daily else None)


def upload_ids(get, uploads: str, since: datetime, secrets: list[str]) -> tuple[list[str], list[str]]:
    """id загрузок для videos и проблемы (тексты уже вычищены).

    Первая страница (VIDEOS_MAX последних загрузок) берётся целиком: по ней карточка знает последнее
    видео, даже давнее. Если и на ней нет загрузки старше since, листается дальше — до UPLOAD_PAGES
    страниц, и с этих страниц берутся только загрузки не старше since: график выхода контента
    за 13 недель не должен терять ранние недели. Сбой первой страницы — сбой части; дальше —
    собранное остаётся, причина идёт в проблемы."""
    ids, problems, token = [], [], None
    for page in range(UPLOAD_PAGES):
        params = {"part": "contentDetails", "playlistId": uploads, "maxResults": VIDEOS_MAX}
        if token is not None:
            params["pageToken"] = token
        try:
            items, token = playlist_page(get(f"{DATA_API}/playlistItems", params))
        except Exception as e:
            if page == 0:
                raise
            problems.append(f"загрузки после {len(ids)}-й: {error_text(e, secrets)}")
            break
        ids += [vid for vid, when in items if page == 0 or when is None or when >= since]
        dates = [when for _, when in items if when is not None]
        if token is None or (dates and min(dates) < since):
            break
    else:
        problems.append(f"загрузок за {VIDEOS_DAYS} суток больше {UPLOAD_PAGES * VIDEOS_MAX}: "
                        "ранние недели выхода видео неполные")
    return ids, problems


def collect(get, secrets: list[str], now: datetime) -> tuple[dict, dict]:
    """Части снимка и errors (тексты уже вычищены). get(url, params) держит заголовок, timeout и
    бюджет. Часть отдаёт (значение, проблема|None): проблема при значении — частичный отказ."""
    data = {"title": None, "custom_url": None, "subscribers": None, "views_total": None, "videos": None,
            "daily": {}, "data_from": None, "data_through": None}
    errors: dict[str, str] = {}

    def attempt(part: str, fn, *args):
        try:
            value, problem = fn(*args)
        except Exception as e:
            value, problem = None, e
        if problem is not None:
            errors[part] = error_text(problem, secrets)
        return value

    def channel():
        values, uploads, missing = parse_channel(get(f"{DATA_API}/channels",
                                                     {"part": "snippet,statistics,contentDetails",
                                                      "mine": "true"}))
        return (values, uploads), (_missing(missing, "поля", "полей") if missing else None)

    def videos(uploads):
        if uploads is None:
            raise Reported("нет uploads-плейлиста")
        ids, problems = upload_ids(get, uploads, now - timedelta(days=VIDEOS_DAYS), secrets)
        if not ids:
            return [], "; ".join(problems) or None
        items = []
        for start in range(0, len(ids), VIDEOS_MAX):            # videos?id= — до 50 id за запрос
            try:
                items += _items(get(f"{DATA_API}/videos", {"part": "snippet,statistics,status",
                                                           "id": ",".join(ids[start:start + VIDEOS_MAX])}))
            except Exception as e:
                if start == 0:
                    raise
                # первые пачки уже есть: недошедшие видео video_rows посчитает в «нет k из n видео»
                problems.append(error_text(e, secrets))
                break
        rows, problem = video_rows(ids, {"items": items})
        return rows, "; ".join(([problem] if problem else []) + problems) or None

    def analytics():
        end = now.astimezone(timezone.utc).date()
        start = end - timedelta(days=ANALYTICS_DAYS - 1)
        daily, through = parse_report(get(ANALYTICS, {"ids": "channel==MINE", "startDate": start.isoformat(),
                                                      "endDate": end.isoformat(), "metrics": ANALYTICS_METRICS,
                                                      "dimensions": "day", "sort": "day"}))
        return (daily, start.isoformat(), through), None

    values, uploads = attempt("channel", channel) or ({}, None)
    for key in ("title", "custom_url", "subscribers", "views_total"):
        data[key] = values.get(key)
    data["videos"] = attempt("videos", videos, uploads)
    report = attempt("analytics", analytics)
    if report is not None:
        data["daily"], data["data_from"], data["data_through"] = report
    return data, errors


def _nothing(data: dict, errors: dict) -> bool:
    """Не собралось ни одной части: Data API пуст, Analytics упал. Название канала без цифр — не снимок."""
    return "analytics" in errors and all(data[key] is None for key in ("subscribers", "views_total", "videos"))


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="youtube.py", description="Снимок своего канала YouTube: одна JSON-строка в stdout.")
    parser.add_argument("--creds", required=True, metavar="ПУТЬ",
                        help="JSON с refresh_token, client_id, client_secret, token_uri "
                             "(его пишет scripts/youtube_login.py)")
    return parser.parse_args(argv)


def _utf8_output() -> None:
    """Русский текст в перенаправленный вывод: в Windows без этого кодировка консоли роняет print,
    когда сборщик запускают руками или из другой программы, а не из раннера."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_output()
    try:
        args = parse_args(argv)
    except SystemExit as e:             # argparse: неверные аргументы -> 2 и usage в stderr, --help -> 0
        return e.code if isinstance(e.code, int) else 2
    try:
        import requests   # здесь, а не наверху: тесты грузят модуль без сети и без requests
    except ImportError:
        print(NO_REQUESTS, file=sys.stderr)
        return 1

    name = os.path.basename(args.creds) or "creds"     # путь целиком мог бы показать имя пользователя
    try:
        creds = load_creds(args.creds)
    except Reported as e:
        print(f"{name}: {e}", file=sys.stderr)
        return 1
    secrets = [creds["refresh_token"], creds["client_secret"]]
    budget = Budget(BUDGET)

    def post(url: str, form: dict):
        budget.check()
        return requests.post(url, data=form, timeout=budget.timeout(TIMEOUT))

    try:
        token = refresh(post, creds)
    except Exception as e:
        print(f"token: {error_text(e, secrets)}", file=sys.stderr)
        return 1
    secrets.append(token)
    headers = {"Authorization": f"Bearer {token}"}

    def get(url: str, params: dict) -> dict:
        budget.check()
        resp = requests.get(url, headers=headers, params=params, timeout=budget.timeout(TIMEOUT))
        resp.raise_for_status()
        return resp.json()

    data, errors = collect(get, secrets, datetime.now(timezone.utc))
    if _nothing(data, errors):
        print("; ".join(f"{part}: {text}" for part, text in errors.items()), file=sys.stderr)
        return 1
    emit("youtube", data, errors)
    return 0


if __name__ == "__main__":
    sys.exit(main())
