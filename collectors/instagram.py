"""Instagram — сборщик дашборда: профиль и суточная статистика аккаунта через Instagram Graph API.

    python collectors/instagram.py profile --creds secrets/instagram.json
    python collectors/instagram.py daily --creds secrets/instagram.json [--backfill-days N] [--utc-offset ЧАСЫ]

Файл ключей — JSON {"access_token": "…", "ig_user_id": "1784…"}: токен пользователя Meta с доступом
к профессиональному аккаунту Instagram и числовой id этого аккаунта в Graph API. Сборщик только
читает: одни GET к graph.facebook.com.

    profile   GET /{ig}?fields=username,followers_count,media_count -> снимок "instagram"
    daily     снимок "instagram-daily", части:
              reach_daily      охват по дням за N суток (по умолчанию 90), кусками ≤ 30 суток
              totals           total_value по окнам WINDOWS (7, 30, 90 суток), см. ниже
              follows          follows_and_unfollows за 30 суток, breakdown follow_type
              media            последние 50 публикаций, подпись — первые 80 символов
              latest_insights  инсайты первой из них (у Reels ещё views)
              stories          активные сторис и охват каждой (инсайты сторис живут сутки)
              token            срок токена: unix-секунды -> ISO, 0 («никогда») -> null

Окна totals. Meta отдаёт total_value за since..until не длиннее 30 суток и хранит метрики аккаунта
до 90 суток. Окно до 30 суток — один запрос со всеми метриками TOTAL_VALUE. Окно 90 — три запроса
по 30 суток стык в стык, и в снимок идут только суммы SUMMABLE: views («сколько раз показан
контент») и total_interactions («сколько взаимодействий») — счётчики событий, они складываются.
reach и accounts_engaged — уникальные аккаунты, profile_views по описанию Meta — число
пользователей: сумма кусков посчитала бы одного человека до трёх раз, поэтому в окне 90 их нет
(страница покажет «—»). Не хватило хоть одного куска — суммы нет. Прошлого окна 90 (180 суток
назад) Meta уже не хранит.

Токен уходит только заголовком `Authorization: Bearer` и не печатается. Одно исключение —
debug_token: проверяемый токен Graph API принимает лишь параметром input_token. Ошибка этого
запроса, как любая, проходит scrub_error, а из текста ошибок вычищается и сам токен (redact):
Meta может процитировать его в error.message.

Каждая часть daily — в своём try: отказ -> errors[часть] (окна totals — "totals.7",
"totals.30", "totals.90"), остальное отдаётся. Ответ без ожидаемого поля — тоже запись в errors,
а не молчаливый None. Код выхода 1 — файл ключей не прочитан или в нём не те поля, не удался
profile или daily не собрал ни одной части; 2 — неверные аргументы.

Сроки: все запросы идут в бюджете 240 с от старта. Timeout запроса — 20 с, но не больше остатка
бюджета; скалярный timeout requests задаёт connect и read по отдельности, поэтому зависший запрос
идёт до 2 × 20 с. 240 + 40 укладываются в 300 с, после которых раннер убивает сборщик
(socialdash/jobs.py), и тогда снимка нет вовсе. daily делает 13+K запросов (K — сторис за сутки):
окно 90 — три запроса, охват по дням за 90 суток — ещё три.
Перед каждым запросом проверяется остаток; исчерпан -> errors[часть] = "нет времени (бюджет 240 с)",
а снимок всё равно печатается. Порядок частей — от того, что потом не добрать (сторис), к тому,
что Meta хранит долго (охват по дням).
"""
import argparse
import json
import math
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone

BASE = "https://graph.facebook.com/v26.0"
TIMEOUT = 20                    # секунд на connect и отдельно на read, не больше остатка бюджета
BUDGET = 240                    # секунд на все запросы; + 2 × TIMEOUT ≤ срока задания instagram-daily
NO_TIME = f"нет времени (бюджет {BUDGET} с)"
MODES = ("profile", "daily")
PROFILE_FIELDS = ("followers_count", "media_count")
WINDOWS = (7, 30, 90)           # окна страницы в сутках — те же, что socialdash.blocks.WINDOWS (пакет сюда не импортируется)
# охват по дням сразу на самое длинное окно: Meta хранит метрики аккаунта до 90 суток, глубже не достать
DEFAULT_BACKFILL = max(WINDOWS)
MAX_CHUNK_DAYS = 30             # лимит Meta на since..until у insights аккаунта
TOTAL_VALUE = ("views", "total_interactions", "profile_views", "accounts_engaged", "reach")
SUMMABLE = ("views", "total_interactions")   # счётчики событий: окно длиннее 30 суток — сумма кусков
FOLLOWS_DAYS = 30
FOLLOW_TYPES = {"FOLLOWER": "follows", "NON_FOLLOWER": "unfollows"}
MEDIA_FIELDS = "id,timestamp,media_product_type,like_count,comments_count,caption,permalink"
MEDIA_LIMIT = 50
MEDIA_PAGES = 3                 # если Meta отдаст меньше limit — дальше по курсору after
CAPTION_MAX = 80
REELS_METRICS = ("reach", "likes", "comments", "shares", "saved", "views")
POST_METRICS = ("reach", "likes", "comments", "shares", "saved")
TOKEN_FIELDS = ("data_access_expires_at", "expires_at")
CREDS_FIELDS = ("access_token", "ig_user_id")
# смещение от UTC в часах, с которого бо́льшая часть тихоокеанских суток приходится на следующую
# свою дату (meta_day): посередине между +4 (зимнее время PT) и +5 (летнее)
NEXT_DAY_FROM = 4.5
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
    """Наш отказ с безопасным текстом (нет поля, нет времени) — его можно печатать."""


class Budget:
    """Общий срок прогона: check() перед каждым запросом, срок вышел -> Reported(NO_TIME)."""

    def __init__(self, seconds: float):
        self.end = time.monotonic() + seconds

    def check(self) -> None:
        if time.monotonic() >= self.end:
            raise Reported(NO_TIME)

    def timeout(self, cap: float) -> float:
        """Срок на запрос: не больше cap и остатка бюджета, но не меньше секунды."""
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


def error_text(problem, secret: str) -> str:
    """Текст для errors и stderr: строка и Reported — как есть, прочее исключение — scrub_error.
    Сам токен вычищается и отсюда (redact)."""
    if isinstance(problem, str):
        text = problem
    elif isinstance(problem, Reported):
        text = str(problem)
    else:
        text = scrub_error(problem)
    return redact(text, secret)


def _int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _missing(names: list[str], one: str, many: str) -> str:
    """«нет поля x» / «нет полей: x, y» — текст записи errors."""
    return f"нет {one} {names[0]}" if len(names) == 1 else f"нет {many}: {', '.join(names)}"


def chunks(since: date, until: date, max_days: int = MAX_CHUNK_DAYS) -> list[tuple[int, int]]:
    """[since, until) кусками в UNIX-секундах (границы — полночь UTC), каждый ≤ max_days суток."""
    def ts(day: date) -> int:
        return int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp())

    start, end, step = ts(since), ts(until), max_days * 86400
    return [(a, min(a + step, end)) for a in range(start, end, step)]


def reach_windows(now: datetime, days: int) -> list[tuple[int, int]]:
    """Окна охвата по дням: days UTC-суток по сегодняшние включительно, кусками chunks;
    конец последнего — now, не в будущем."""
    until = now.astimezone(timezone.utc).date() + timedelta(days=1)
    stop = int(now.timestamp())
    return [(a, min(b, stop)) for a, b in chunks(until - timedelta(days=days), until)]


def _span(now: datetime, days: int) -> dict:
    """since/until окна из days суток, кончающегося в now (UNIX-секунды)."""
    until = int(now.timestamp())
    return {"since": until - days * 86400, "until": until}


def window_spans(now: datetime, days: int, max_days: int = MAX_CHUNK_DAYS) -> list[dict]:
    """Окно _span(now, days) кусками ≤ max_days суток, от свежего к старому, стык в стык:
    since свежего куска — until следующего. Окно не длиннее max_days — один кусок.
    Как Meta округляет since/until до своих суток, документация не говорит (только «inclusive»):
    сверить сумму кусков с цифрой приложения Instagram можно лишь на живом аккаунте."""
    whole = _span(now, days)
    step = max_days * 86400
    return [{"since": max(whole["since"], end - step), "until": end}
            for end in range(whole["until"], whole["since"], -step)]


def _rows(payload) -> list[dict]:
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise Reported("нет поля data")
    return [row for row in rows if isinstance(row, dict)]


def _metric_value(row: dict):
    """Число метрики: values[0].value (period=lifetime|day) или total_value.value."""
    values, total = row.get("values"), row.get("total_value")
    if isinstance(values, list) and values and isinstance(values[0], dict):
        return _int(values[0].get("value"))
    return _int(total.get("value")) if isinstance(total, dict) else None


def parse_metrics(payload, names: tuple[str, ...]) -> tuple[dict, list[str]]:
    """Ответ insights -> ({метрика: число|None}, [метрики без числа]); нет ни одной -> Reported."""
    by_name = {row.get("name"): row for row in _rows(payload)}
    values = {name: _metric_value(by_name[name]) if name in by_name else None for name in names}
    missing = [name for name, value in values.items() if value is None]
    if len(missing) == len(names):
        raise Reported(_missing(missing, "метрики", "метрик"))
    return values, missing


def meta_day(end_time: str, tz: timezone) -> str:
    """Своя дата дневного значения Meta, YYYY-MM-DD.

    Значение — за тихоокеанские сутки, кончившиеся в end_time (07:00 UTC летом, 08:00 зимой); их
    дата — UTC-дата end_time − 12 ч. Ключ — своя дата, на которую приходится бо́льшая часть этих
    суток: при смещении tz от NEXT_DAY_FROM часов — следующая за тихоокеанской, западнее — она же.
    Порог не зависит от летнего времени PT, поэтому двое суток не получают одну дату, и дата не
    пропадает. end_time без смещения считается UTC. Не разобрать -> ValueError, TypeError или
    OverflowError."""
    end = datetime.fromisoformat(end_time)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    day = (end.astimezone(timezone.utc) - timedelta(hours=12)).date()
    if tz.utcoffset(None) >= timedelta(hours=NEXT_DAY_FROM):
        day += timedelta(days=1)
    return day.isoformat()


def parse_reach(payload, tz: timezone = timezone.utc) -> dict[str, int]:
    """insights reach period=day -> {своя дата (meta_day в поясе tz): охват}.

    Та же конвенция, что у Threads. Сутки Meta — тихоокеанские и ни в каком поясе со своими
    не совпадают: значение точки — охват тихоокеанских суток, кончившихся в end_time, а ключ —
    своя дата, на которую приходится бо́льшая часть этих суток. Точка без числа или с неразборчивым
    end_time пропускается.
    """
    reach = next((row for row in _rows(payload) if row.get("name") == "reach"), None)
    if reach is None:
        raise Reported("нет метрики reach")
    daily = {}
    for point in reach.get("values") or []:
        value = _int(point.get("value")) if isinstance(point, dict) else None
        if value is None:
            continue
        try:
            day = meta_day(point.get("end_time"), tz)
        except (TypeError, ValueError, OverflowError):
            continue
        daily[day] = value
    return daily


def parse_follows(payload) -> tuple[dict, list[str]]:
    """follows_and_unfollows с breakdown follow_type -> ({"follows", "unfollows"}, [типы без числа]).

    FOLLOWER — подписались, NON_FOLLOWER — отписались; нет ни одного -> Reported.
    """
    row = next((row for row in _rows(payload) if row.get("name") == "follows_and_unfollows"), None)
    if row is None:
        raise Reported("нет метрики follows_and_unfollows")
    total = row.get("total_value")
    breakdowns = total.get("breakdowns") if isinstance(total, dict) else None
    if not isinstance(breakdowns, list) or not breakdowns or not isinstance(breakdowns[0], dict):
        raise Reported("нет разбивки follow_type")
    counts = dict.fromkeys(FOLLOW_TYPES.values())
    for result in breakdowns[0].get("results") or []:
        dims = result.get("dimension_values") if isinstance(result, dict) else None
        key = FOLLOW_TYPES.get(dims[0]) if isinstance(dims, list) and dims else None
        if key:
            counts[key] = _int(result.get("value"))
    missing = [kind for kind, key in FOLLOW_TYPES.items() if counts[key] is None]
    if len(missing) == len(FOLLOW_TYPES):
        raise Reported(f"нет {', '.join(missing)} в разбивке follow_type")
    return counts, missing


def media_row(item: dict) -> dict:
    """Публикация -> только поля контракта (лишнее из ответа в снимок не идёт), подпись ≤ 80."""
    caption = item.get("caption")
    return {"id": item.get("id"), "timestamp": item.get("timestamp"),
            "media_product_type": item.get("media_product_type"),
            "like_count": _int(item.get("like_count")), "comments_count": _int(item.get("comments_count")),
            "caption": (caption.strip() if isinstance(caption, str) else "")[:CAPTION_MAX],
            "permalink": item.get("permalink")}


def unix_iso(value: int) -> str | None:
    """unix-секунды debug_token -> ISO UTC; 0 у Meta — «никогда» -> None."""
    return None if value == 0 else datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds")


def parse_token(payload) -> tuple[dict, list[str]]:
    """debug_token -> ({data_access_expires_at, expires_at: ISO|None}, [поля без числа])."""
    info = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(info, dict):
        raise Reported("нет поля data")
    raw = {key: _int(info.get(key)) for key in TOKEN_FIELDS}
    missing = [key for key, value in raw.items() if value is None]
    if len(missing) == len(TOKEN_FIELDS):
        raise Reported(_missing(missing, "поля", "полей"))
    return {key: None if value is None else unix_iso(value) for key, value in raw.items()}, missing


def _username(value) -> str | None:
    """Имя аккаунта из ответа: непустая строка без «@» и пробелов по краям; иначе None."""
    name = value.strip().lstrip("@") if isinstance(value, str) else ""
    return name or None


def collect_profile(get, ig: str) -> tuple[dict, dict]:
    """Снимок instagram: подписчики, число публикаций и имя аккаунта (из него — хендл карточки).
    Без обоих чисел снимок бесполезен -> Reported; нет только имени — запись в errors."""
    payload = get(ig, {"fields": ",".join(("username",) + PROFILE_FIELDS)})
    data = {"followers": _int(payload.get("followers_count")), "media_count": _int(payload.get("media_count")),
            "username": _username(payload.get("username"))}
    missing = [field for field, value in zip(PROFILE_FIELDS, (data["followers"], data["media_count"]))
               if value is None]
    if len(missing) == len(PROFILE_FIELDS):
        raise Reported(_missing(missing, "поля", "полей"))
    if data["username"] is None:
        missing.append("username")
    return data, ({"profile": _missing(missing, "поля", "полей")} if missing else {})


def collect_daily(get, ig: str, token: str, days: int, now: datetime,
                  tz: timezone = timezone.utc) -> tuple[dict, dict]:
    """Части instagram-daily и errors (тексты уже вычищены). get(path, params) держит заголовок,
    timeout и бюджет. Часть отдаёт (значение, проблема|None): проблема при значении — частичный отказ.
    tz — пояс своих суток: по нему даты охвата по дням."""
    data = {"reach_daily": None, "totals": {str(d): None for d in WINDOWS}, "follows": None,
            "media": None, "latest_insights": None, "stories": None, "token": None}
    errors: dict[str, str] = {}

    def attempt(part: str, fn, *args):
        try:
            value, problem = fn(*args)
        except Exception as e:
            value, problem = None, e
        if problem is not None:
            errors[part] = error_text(problem, token)
        return value

    def insights(path: str, params: dict) -> dict:
        return get(f"{path}/insights", params)

    def stories():
        out, problem = [], None
        for row in _rows(get(f"{ig}/stories", {"fields": "id,timestamp"})):
            story = {"id": row.get("id"), "timestamp": row.get("timestamp"), "reach": None}
            try:
                story["reach"] = parse_metrics(insights(story["id"], {"metric": "reach"}), ("reach",))[0]["reach"]
            except Exception as e:      # охват одной сторис (у Meta бывает «мало зрителей») — не повод терять список
                problem = e
            out.append(story)
        return out, problem

    def token_part():
        info, missing = parse_token(get("debug_token", {"input_token": token}))   # единственный запрос с токеном в параметре
        return info, (_missing(missing, "поля", "полей") if missing else None)

    def total_value(names: tuple[str, ...], span: dict) -> tuple[dict, list[str]]:
        return parse_metrics(insights(ig, {"metric": ",".join(names), "period": "day",
                                           "metric_type": "total_value", **span}), names)

    def totals(window_days: int):
        spans = window_spans(now, window_days)
        if len(spans) == 1:
            values, missing = total_value(TOTAL_VALUE, spans[0])
            return values, (_missing(missing, "метрики", "метрик") if missing else None)
        # Окно длиннее лимита Meta: сумма кусков, только счётчики событий (SUMMABLE). Упавший кусок
        # роняет всё окно: неполная сумма выглядела бы как настоящая, а дорисовывать нечем.
        sums = dict.fromkeys(SUMMABLE, 0)
        for span in spans:
            values, _ = total_value(SUMMABLE, span)
            sums = {name: None if total is None or values[name] is None else total + values[name]
                    for name, total in sums.items()}
        missing = [name for name, value in sums.items() if value is None]
        if len(missing) == len(SUMMABLE):
            raise Reported(_missing(missing, "метрики", "метрик"))
        return sums, (_missing(missing, "метрики", "метрик") if missing else None)

    def follows():
        counts, missing = parse_follows(insights(ig, {"metric": "follows_and_unfollows", "period": "day",
                                                      "metric_type": "total_value", "breakdown": "follow_type",
                                                      **_span(now, FOLLOWS_DAYS)}))
        return counts, (f"нет {', '.join(missing)} в разбивке follow_type" if missing else None)

    def media():
        items, after = [], None
        for _ in range(MEDIA_PAGES):
            params = {"fields": MEDIA_FIELDS, "limit": MEDIA_LIMIT - len(items)}
            if after:
                params["after"] = after
            try:
                payload = get(f"{ig}/media", params)
                rows = _rows(payload)
            except Exception as e:
                if not items:
                    raise
                return items, e             # первые страницы уже есть — отдаём их
            items += [media_row(row) for row in rows]
            paging = payload.get("paging") or {}
            after = (paging.get("cursors") or {}).get("after")
            if len(items) >= MEDIA_LIMIT or not after or not paging.get("next"):
                break
        return items[:MEDIA_LIMIT], None

    def latest_insights(items):
        if items is None:
            raise Reported("нет media")
        if not items:
            return None, None
        first = items[0]
        names = REELS_METRICS if first.get("media_product_type") == "REELS" else POST_METRICS
        values, missing = parse_metrics(insights(first["id"], {"metric": ",".join(names)}), names)
        return {"id": first["id"], **values}, (_missing(missing, "метрики", "метрик") if missing else None)

    def reach_daily():
        merged, problem = {}, None
        for since, until in reach_windows(now, days):
            try:
                merged.update(parse_reach(insights(ig, {"metric": "reach", "period": "day",
                                                        "since": since, "until": until}), tz))
            except Exception as e:          # упавший кусок не стирает соседние
                problem = e
        return (None if problem is not None and not merged else merged), problem

    data["stories"] = attempt("stories", stories)
    data["token"] = attempt("token", token_part)
    for window_days in WINDOWS:
        data["totals"][str(window_days)] = attempt(f"totals.{window_days}", totals, window_days)
    data["follows"] = attempt("follows", follows)
    data["media"] = attempt("media", media)
    data["latest_insights"] = attempt("latest_insights", latest_insights, data["media"])
    data["reach_daily"] = attempt("reach_daily", reach_daily)
    return data, errors


def _nothing(data: dict) -> bool:
    """daily не собрал ни одной части: всё None, у totals — все окна."""
    parts = [value for key, value in data.items() if key != "totals"] + list(data["totals"].values())
    return all(value is None for value in parts)


def _days(text: str) -> int:
    if not text.isdecimal() or int(text) <= 0:
        raise argparse.ArgumentTypeError("нужно целое число суток больше нуля")
    return int(text)


def _offset(text: str) -> float:
    try:
        hours = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("нужно число часов от UTC, например 3 или -5.5") from None
    if not math.isfinite(hours) or not -12 <= hours <= 14:
        raise argparse.ArgumentTypeError("смещение вне диапазона -12..14")
    return hours


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Аргументы командной строки; неверные -> SystemExit(2) и подсказка usage в stderr."""
    p = argparse.ArgumentParser(prog="instagram.py",
                                description="Снимок Instagram: profile — подписчики, daily — охват, публикации, сторис.")
    p.add_argument("mode", choices=MODES, help="profile — раз в час, daily — раз в сутки")
    p.add_argument("--creds", required=True, metavar="ПУТЬ",
                   help='JSON-файл ключей: {"access_token": …, "ig_user_id": …}')
    p.add_argument("--backfill-days", type=_days, metavar="N",
                   help=f"только daily: охват по дням за N суток (по умолчанию {DEFAULT_BACKFILL}; "
                        "Meta хранит метрики аккаунта до 90 суток)")
    p.add_argument("--utc-offset", type=_offset, default=0.0, metavar="ЧАСЫ",
                   help="свои сутки: смещение от UTC, по нему даты охвата по дням (по умолчанию 0)")
    args = p.parse_args(argv)
    if args.mode == "profile" and args.backfill_days is not None:
        p.error("--backfill-days — только для режима daily")
    if args.backfill_days is None:
        args.backfill_days = DEFAULT_BACKFILL
    return args


def read_creds(path: str) -> tuple[str, str]:
    """(access_token, ig_user_id) из файла ключей. Что не так -> Reported: в тексте имена полей
    и тип ошибки, но не значения — их нельзя печатать. Файл читается байтами: json сам узнаёт
    UTF-8 с BOM и без, UTF-16 и UTF-32 — так пишут Блокнот и PowerShell 5.1."""
    try:
        with open(path, "rb") as fh:
            creds = json.load(fh)
    except Exception as e:   # только тип: текст исключения мог бы процитировать содержимое файла
        raise Reported(f"не прочитан ({type(e).__name__})") from None
    if not isinstance(creds, dict):
        raise Reported("нужен JSON-объект с полями " + ", ".join(CREDS_FIELDS))
    token, ig = creds.get("access_token"), creds.get("ig_user_id")
    token = token.strip() if isinstance(token, str) else ""
    ig = "" if isinstance(ig, bool) or not isinstance(ig, (str, int)) else str(ig).strip()
    missing = [name for name, value in zip(CREDS_FIELDS, (token, ig)) if not value]
    if missing:
        raise Reported(_missing(missing, "поля", "полей"))
    if not ig.isdecimal():   # частая ошибка — имя аккаунта вместо id; к тому же id идёт в путь запроса
        raise Reported("ig_user_id — числовой id аккаунта в Graph API, а не имя пользователя")
    return token, ig


def _utf8_output() -> None:
    """Подписи с эмодзи в перенаправленный вывод Windows: без этого cp1252 роняет print."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    _utf8_output()
    try:
        args = parse_args(argv)
    except SystemExit as e:        # argparse уже напечатал usage; --help -> 0
        return e.code if isinstance(e.code, int) else 2
    try:
        import requests   # здесь, а не наверху: тесты грузят модуль без сети и без requests
    except ImportError:
        print(NO_REQUESTS, file=sys.stderr)
        return 1
    try:
        token, ig = read_creds(args.creds)
    except Reported as e:   # только имя файла: путь целиком показал бы имя пользователя ОС на странице
        print(f"файл ключей {os.path.basename(args.creds) or 'creds'}: {e}", file=sys.stderr)
        return 1
    headers = {"Authorization": f"Bearer {token}"}
    budget = Budget(BUDGET)

    def get(path: str, params: dict) -> dict:
        budget.check()
        resp = requests.get(f"{BASE}/{path}", headers=headers, params=params, timeout=budget.timeout(TIMEOUT))
        resp.raise_for_status()
        return resp.json()

    if args.mode == "profile":
        try:
            data, errors = collect_profile(get, ig)
        except Exception as e:
            print(f"profile: {error_text(e, token)}", file=sys.stderr)
            return 1
        emit("instagram", data, errors)
        return 0
    tz = timezone(timedelta(hours=args.utc_offset))
    data, errors = collect_daily(get, ig, token, args.backfill_days, datetime.now(timezone.utc), tz)
    if _nothing(data):
        print("; ".join(f"{part}: {text}" for part, text in errors.items()), file=sys.stderr)
        return 1
    emit("instagram-daily", data, errors)
    return 0


if __name__ == "__main__":
    sys.exit(main())
