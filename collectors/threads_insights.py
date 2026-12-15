"""Threads: подписчики, просмотры по дням, реакции и клики за 7, 30 и 90 суток — сборщик дашборда.

    python collectors/threads_insights.py --creds secrets/threads.json [--utc-offset 3]

Задание `threads`, раз в сутки. Файл ключей — JSON:

    {"access_token": "...", "user_id": "...", "obtained_at": 1790000000, "expires_in": 5184000}

obtained_at (epoch-секунды или ISO) и expires_in (секунды) необязательны: по ним считается срок
токена. Без них срок неизвестен, и токен продлевается первым же прогоном.

Запросы к Threads API по порядку:
- продление токена (GET /refresh_access_token), если до конца срока меньше REFRESH_BEFORE_DAYS
  суток или срок неизвестен. Долгоживущий токен живёт 60 суток; продлить можно токен старше суток.
  Продлённый токен записывается в тот же файл ключей атомарно (tmp в папке ключей и os.replace,
  прочие поля целы), поэтому токен не истекает, пока дашборд запускается хотя бы раз в 60 суток.
  Сбой продления — errors["token"], работа идёт на прежнем токене. Сбой записи (нет права писать
  в папку ключей) — тоже errors["token"]: этот прогон идёт на новом токене, а срок в снимке — у
  токена, который лежит в файле, иначе здоровье показало бы срок токена, которого нигде нет;
- GET /{user_id}/threads_insights?metric=followers_count — без since/until: для этой метрики API
  их не принимает, история подписчиков задним числом не отдаётся и копится только снимками. Идёт
  первым из запросов данных: окна можно запросить снова, а пропущенное число подписчиков — нет;
- по GET threads_insights с since/until на каждое окно WINDOW_DAYS (7, 30, 90 суток до текущего
  момента): суммы реакций и кликов за окно и просмотры по дням;
- GET threads_insights?metric=views за HISTORY_DAYS суток — просмотры по дням: изменение
  окна 90 к прошлым 90 суткам требует 180 полных суток. Ряд идёт кусками не длиннее MAX_SPAN_DAYS
  стык в стык (history_spans);
- GET /me?fields=id,username — имя аккаунта для карточки.

Верхний предел since..until документация Threads Insights API не называет, а у Graph API Insights
он 90 суток. Поэтому ни один запрос не длиннее MAX_SPAN_DAYS: окно 90 — одним, ряд за HISTORY_DAYS —
кусками. Снизу — EARLIEST_SINCE, 13.04.2024: более ранние метки API отвергает. Просмотры по дням в
снимке — все дни из всех удачных запросов (окон и кусков ряда), у дня — наибольшее из пришедших
значений: так ряд доходит до сегодня, даже если какой-то ответ оборван.

Дни просмотров. Значение дня у Meta — за тихоокеанские сутки, кончившиеся в end_time (07:00 UTC
летом, 08:00 зимой); ключ дня — своя дата, на которую приходится бо́льшая часть этих суток
(meta_day).

Токен уходит заголовком `Authorization: Bearer`. Только продление API принимает с токеном в
параметре URL, поэтому текст ошибки никогда не берётся из str(e) (там URL), а из всех текстов
ошибок токен ещё и вычищается по его началу (redact). Упавшая часть — в
errors["token"|"followers"|"w7"|"w30"|"w90"|"views"|"username"], остальные отдаются. Ответ 200
без followers_count или без views — тоже провал части, а не молчаливый None. Exit 1 — если не
пришло ни одно окно, ни ряд просмотров, ни подписчики, или файл ключей не прочитан; exit 2 —
неверные аргументы. Тексты ошибок уходят в status.json и на страницу, поэтому файл ключей в них
назван только именем: путь целиком показал бы имя пользователя ОС.

Сроки: все запросы идут в бюджете BUDGET секунд от старта, timeout запроса — TIMEOUT, но не
больше остатка бюджета. Скалярный timeout requests задаёт connect и read по отдельности, так что
зависший запрос идёт до ≈ 2 × TIMEOUT: BUDGET + 2 × TIMEOUT + 20 с на старт укладываются в срок
задания `threads` (socialdash/jobs.py), после которого раннер убивает сборщик и снимок теряется
целиком. Бюджет исчерпан — errors[часть] = NO_TIME, а снимок всё равно печатается.
"""
import argparse
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

API = "https://graph.threads.net/v1.0"
INSIGHTS_URL = API + "/{user_id}/threads_insights"
ME_URL = API + "/me"
REFRESH_URL = "https://graph.threads.net/refresh_access_token"   # без версии API — так в документации
WINDOW_METRICS = "views,likes,replies,reposts,quotes,clicks"
FOLLOWERS_METRIC = "followers_count"   # без since/until — API их для этой метрики не принимает
HISTORY_METRIC = "views"   # отдельный запрос: только ряд просмотров по дням, но за HISTORY_DAYS
TOTALS = ("likes", "replies", "reposts", "quotes", "clicks")
# окна страницы в сутках — копия socialdash.blocks.WINDOWS: сборщик пакет не импортирует (тест сверяет)
WINDOW_DAYS = (7, 30, 90)
# просмотры по дням: изменение окна 90 к прошлым 90 суткам требует 180 полных суток по вчера;
# +2 — запас на неполный первый день диапазона и на сдвиг суток API против своих
HISTORY_DAYS = 2 * max(WINDOW_DAYS) + 2
EARLIEST_SINCE = 1712991600   # 13.04.2024: since/until раньше этой метки API отвергает (документация)
# since..until одного запроса: у Graph API Insights не длиннее 90 суток, у Threads предел не назван
MAX_SPAN_DAYS = 90
# смещение от UTC в часах, с которого бо́льшая часть тихоокеанских суток приходится на следующую
# свою дату (meta_day): посередине между +4 (зимнее время PT) и +5 (летнее)
NEXT_DAY_FROM = 4.5
REFRESH_BEFORE_DAYS = 30   # продлевать, когда до конца 60-суточного срока осталось меньше
TIMEOUT = 20   # секунд на connect и отдельно на read, не больше остатка бюджета
BUDGET = 60    # секунд на все запросы; + 2 × TIMEOUT + 20 на старт ≤ сроку задания threads
NO_TIME = f"нет времени (бюджет {BUDGET} с)"
NO_FOLLOWERS = "нет followers_count в ответе"
NO_VIEWS = "нет views в ответе"
NO_USERNAME = "нет username в ответе"
NO_TOKEN = "нет access_token или expires_in в ответе"
NOT_SAVED = "продлённый токен не записан в файл ключей (нужна запись в папку ключей)"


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


class OutOfTime(Exception):
    """Бюджет прогона исчерпан до запроса: в errors идёт NO_TIME, а не имя исключения."""


class BadAnswer(Exception):
    """Ответ 200 без нужного поля. text — готовый текст для errors: в нём нет ничего из ответа."""

    def __init__(self, text: str):
        super().__init__(text)
        self.text = text


class Budget:
    """Общий срок прогона: check() перед каждым запросом, срок вышел -> OutOfTime."""

    def __init__(self, seconds: float):
        self.end = time.monotonic() + seconds

    def check(self) -> None:
        if time.monotonic() >= self.end:
            raise OutOfTime()

    def timeout(self, cap: float) -> float:
        """Срок на запрос: не больше cap и остатка бюджета, но не меньше секунды."""
        return min(cap, max(1.0, self.end - time.monotonic()))


def error_text(e: Exception, secret: str) -> str:
    """Текст для errors и stderr: нет времени -> NO_TIME, ответ без поля -> его текст,
    прочее — scrub_error; токен вычищается."""
    if isinstance(e, OutOfTime):
        return NO_TIME
    if isinstance(e, BadAnswer):
        return e.text
    return redact(scrub_error(e), secret)


def _int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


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


def parse_insights(resp_json: dict, tz: timezone = timezone.utc) -> dict:
    """Ответ threads_insights -> {likes, replies, reposts, quotes, clicks, followers, views_daily}.

    Нет метрики -> None. clicks — сумма link_total_values[].value. views_daily — {своя дата
    (meta_day в поясе tz): просмотры за сутки}; это просмотры всех публикаций, хоть Meta и пишет
    «профиля» (socialdash/blocks/threads.py).
    """
    by_name = {m.get("name"): m for m in resp_json.get("data") or [] if isinstance(m, dict)}

    def total(name: str):
        return _int(((by_name.get(name) or {}).get("total_value") or {}).get("value"))

    links = (by_name.get("clicks") or {}).get("link_total_values")
    views_daily = {}
    for point in (by_name.get("views") or {}).get("values") or []:
        if not isinstance(point, dict):
            continue
        value, end = _int(point.get("value")), point.get("end_time")
        if value is None or not isinstance(end, str):
            continue
        try:
            day = meta_day(end, tz)
        except (ValueError, OverflowError):
            continue
        views_daily[day] = value
    return {
        "likes": total("likes"),
        "replies": total("replies"),
        "reposts": total("reposts"),
        "quotes": total("quotes"),
        "clicks": (sum(_int(link.get("value")) or 0 for link in links if isinstance(link, dict))
                   if isinstance(links, list) else None),
        "followers": total("followers_count"),
        "views_daily": views_daily,
    }


def parse_username(resp_json) -> str:
    """Ответ GET /me -> username без @; поля нет -> BadAnswer."""
    name = resp_json.get("username") if isinstance(resp_json, dict) else None
    if not isinstance(name, str) or not name.strip().lstrip("@"):
        raise BadAnswer(NO_USERNAME)
    return name.strip().lstrip("@")


def windows(now: datetime) -> dict[str, tuple[int, int]]:
    """{"w7": (since, until), "w30": …, "w90": …} в UNIX-секундах; окна кончаются в now.

    since окна не поджимается к EARLIEST_SINCE: сумма за укороченный диапазон выдавала бы себя
    за сумму окна. Такое окно API отвергнет, и в errors будет его ответ."""
    until = int(now.timestamp())
    return {f"w{days}": (until - days * 86400, until) for days in WINDOW_DAYS}


def history_range(now: datetime) -> tuple[int, int]:
    """(since, until) ряда просмотров по дням: HISTORY_DAYS суток до now, но не раньше
    EARLIEST_SINCE — ряд просто короче, каждый его день остаётся честным."""
    until = int(now.timestamp())
    return max(until - HISTORY_DAYS * 86400, EARLIEST_SINCE), until


def history_spans(now: datetime) -> list[tuple[int, int]]:
    """history_range кусками не длиннее MAX_SPAN_DAYS суток, от свежего к старому, стык в стык:
    since свежего куска — until следующего."""
    since, until = history_range(now)
    step = MAX_SPAN_DAYS * 86400
    return [(max(since, end - step), end) for end in range(until, since, -step)]


def token_expiry(creds: dict) -> datetime | None:
    """obtained_at (epoch-секунды или ISO) + expires_in (секунды) -> aware UTC; не разобрать -> None.

    Формат obtained_at не навязывается: ключи могли записать руками или другой программой.
    """
    obtained, expires_in = creds.get("obtained_at"), creds.get("expires_in")
    if isinstance(obtained, bool) or isinstance(expires_in, bool):
        return None
    try:
        if isinstance(obtained, (int, float)):
            start = datetime.fromtimestamp(obtained, timezone.utc)
        else:
            start = datetime.fromisoformat(obtained.strip().replace("Z", "+00:00"))
            if start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
        end = start + timedelta(seconds=float(expires_in))
    except (AttributeError, TypeError, ValueError, OverflowError, OSError):
        return None
    return end.astimezone(timezone.utc)


def token_expires_at(creds: dict) -> str | None:
    """Срок токена ISO UTC для строки здоровья; нет полей или не разобрать -> None (снимок годен)."""
    end = token_expiry(creds)
    return end.isoformat(timespec="seconds") if end else None


def needs_refresh(creds: dict, now: datetime) -> bool:
    """Продлевать: срок неизвестен или до конца меньше REFRESH_BEFORE_DAYS суток."""
    end = token_expiry(creds)
    return end is None or end - now < timedelta(days=REFRESH_BEFORE_DAYS)


def parse_refresh(resp_json) -> tuple[str, int]:
    """Ответ refresh_access_token -> (новый токен, секунд до его конца); нет полей -> BadAnswer."""
    body = resp_json if isinstance(resp_json, dict) else {}
    token, expires_in = body.get("access_token"), _int(body.get("expires_in"))
    if not isinstance(token, str) or not token or expires_in is None or expires_in <= 0:
        raise BadAnswer(NO_TOKEN)
    return token, expires_in


def save_creds(path: str, creds: dict) -> None:
    """Файл ключей атомарно: tmp-файл в той же папке и os.replace. Оборванная запись не оставит
    полупустой файл — иначе следующий прогон остался бы без токена."""
    folder = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=f".{os.path.basename(path)}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(creds, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def renew_token(path: str, creds: dict, get, now: datetime) -> tuple[dict, dict, str | None]:
    """Продление токена перед запросами. -> (креды для запросов этого прогона, креды, которые
    лежат в файле ключей, текст ошибки или None).

    Рано (до конца больше REFRESH_BEFORE_DAYS суток) — креды как есть. Успех — новый токен,
    obtained_at = now (epoch-секунды) и expires_in из ответа, файл переписан, прочие поля целы.
    Сбой запроса — прежние креды и ошибка: старый токен ещё жив, прогон идёт на нём. Сбой записи —
    прогон идёт на новом токене, а в файле остался прежний: срок для снимка берётся у него, иначе
    здоровье показывало бы «60 дн.», пока токен в файле истекает.
    """
    if not needs_refresh(creds, now):
        return creds, creds, None
    old = creds["access_token"]
    try:
        token, expires_in = parse_refresh(
            get(REFRESH_URL, {"grant_type": "th_refresh_token", "access_token": old}, None))
    except Exception as e:
        return creds, creds, error_text(e, old)
    fresh = {**creds, "access_token": token, "obtained_at": int(now.timestamp()), "expires_in": expires_in}
    try:
        save_creds(path, fresh)
    except OSError as e:   # токен получен, но не сохранён: этот прогон идёт на нём, следующий продлит снова
        return fresh, creds, f"{NOT_SAVED}: {type(e).__name__}"
    return fresh, fresh, None


def _totals(window: dict | None) -> dict:
    return {key: (window or {}).get(key) for key in TOTALS}


def merge_days(into: dict, days: dict) -> dict:
    """Дни days в into: у дня, пришедшего не раз, — наибольшее значение (идущие сутки растут,
    а оборванный на краю диапазона день меньше целого). Ничего не досчитывается. -> into."""
    for day, value in days.items():
        into[day] = max(into.get(day, value), value)
    return into


def snapshot_data(parsed: dict, followers: int | None, creds: dict, username: str | None) -> dict:
    """data снимка из удачных запросов parsed ({часть: {"views_daily", …}}), подписчиков, кредов из
    файла ключей (по ним срок токена) и имени.

    Окно — "w7", "w30", "w90": суммы реакций и кликов; упавшее окно — суммы из None. Просмотры по
    дням — все дни всех удачных частей: ряда "views" (HISTORY_DAYS суток кусками) и окон 7, 30, 90
    (merge_days). Ряд не выбирается по имени: оборванный ответ ряда не отрежет свежие дни окон, а
    упавший ряд оставит хотя бы дни окон. Дни, которых нет ни в одной части, блок покажет
    неизвестными."""
    views: dict = {}
    for name in ["views"] + [f"w{days}" for days in WINDOW_DAYS]:
        merge_days(views, (parsed.get(name) or {}).get("views_daily") or {})
    return {
        "followers": followers,
        **{f"w{days}": _totals(parsed.get(f"w{days}")) for days in WINDOW_DAYS},
        "views_daily": dict(sorted(views.items())),
        "token_expires_at": token_expires_at(creds),
        "username": username,
    }


def fetch_history(get, url: str, token: str, now: datetime, tz: timezone) -> tuple[dict, str | None]:
    """Просмотры по дням за HISTORY_DAYS суток кусками history_spans -> (дни, текст ошибки или None).

    Упавший кусок не стирает соседние: дни удачных кусков отдаются, в ошибке — первый отказ.
    Все куски ответили, но ни одного дня — NO_VIEWS (ответ 200 без views — провал, а не пустой ряд)."""
    days: dict = {}
    problem = None
    for since, until in history_spans(now):
        try:
            answer = get(url, {"metric": HISTORY_METRIC, "since": since, "until": until}, token)
            merge_days(days, parse_insights(answer, tz)["views_daily"])
        except Exception as e:
            problem = problem or error_text(e, token)
    if problem is None and not days:
        problem = NO_VIEWS
    return days, problem


class BadCreds(Exception):
    """Файл ключей без нужного поля; text — имя поля, без значений."""

    def __init__(self, text: str):
        super().__init__(text)
        self.text = text


def read_creds(path: str) -> dict:
    """Ключи из JSON-файла: access_token — непустая строка, user_id — строка или число.
    Токен — без пробелов по краям: вставленный с переводом строки, он сломал бы заголовок.
    Файл читается байтами: json сам узнаёт UTF-8 с BOM и без, UTF-16 и UTF-32 — так пишут
    Блокнот и PowerShell 5.1."""
    with open(path, "rb") as fh:
        creds = json.load(fh)
    if not isinstance(creds, dict):
        raise BadCreds("не JSON-объект")
    if not isinstance(creds.get("access_token"), str) or not creds["access_token"].strip():
        raise BadCreds("нет access_token")
    user_id = creds.get("user_id")
    if isinstance(user_id, bool) or not isinstance(user_id, (str, int)) or not str(user_id).strip():
        raise BadCreds("нет user_id")
    return {**creds, "access_token": creds["access_token"].strip()}


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="threads_insights.py",
        description="Threads: подписчики, просмотры по дням, реакции и клики за 7, 30 и 90 суток.")
    parser.add_argument("--creds", required=True, metavar="ПУТЬ",
                        help="JSON-файл ключей: access_token, user_id (продлённый токен пишется туда же)")
    parser.add_argument("--utc-offset", type=float, default=0.0, metavar="ЧАСЫ",
                        help="свои сутки: смещение от UTC в часах, по умолчанию 0")
    args = parser.parse_args(argv)
    if not -12 <= args.utc_offset <= 14:
        parser.error("--utc-offset: нужно число от -12 до 14")
    return args


def main(argv: list[str] | None = None) -> int:
    try:
        args = parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as e:   # argparse уже напечатал usage и причину
        return e.code if isinstance(e.code, int) else 2
    import requests   # здесь, а не наверху: тесты грузят модуль без сети и без requests

    name = os.path.basename(args.creds) or "creds"   # путь целиком показал бы имя пользователя ОС на странице
    try:
        creds = read_creds(args.creds)
    except BadCreds as e:
        print(f"файл ключей {name}: {e.text}", file=sys.stderr)
        return 1
    except Exception as e:   # только тип: текст исключения разбора может цитировать содержимое
        print(f"файл ключей {name}: {type(e).__name__}", file=sys.stderr)
        return 1
    tz = timezone(timedelta(hours=args.utc_offset))
    now = datetime.now(timezone.utc)
    budget = Budget(BUDGET)

    def get(url: str, params: dict, token: str | None) -> dict:
        """GET с проверкой бюджета; token -> заголовок Bearer (у продления токен — в params)."""
        budget.check()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        resp = requests.get(url, headers=headers, params=params, timeout=budget.timeout(TIMEOUT))
        resp.raise_for_status()
        return resp.json()

    errors = {}
    creds, saved, token_error = renew_token(args.creds, creds, get, now)
    if token_error:
        errors["token"] = token_error
    token = creds["access_token"]
    url = INSIGHTS_URL.format(user_id=str(creds["user_id"]).strip())

    parsed, followers, username = {}, None, None
    try:
        followers = parse_insights(get(url, {"metric": FOLLOWERS_METRIC}, token), tz)["followers"]
        if followers is None:
            errors["followers"] = NO_FOLLOWERS
    except Exception as e:
        errors["followers"] = error_text(e, token)
    for part, (since, until) in windows(now).items():
        try:
            parsed[part] = parse_insights(get(url, {"metric": WINDOW_METRICS, "since": since, "until": until}, token), tz)
        except Exception as e:
            errors[part] = error_text(e, token)
    history, history_error = fetch_history(get, url, token, now, tz)
    if history:
        parsed["views"] = {"views_daily": history}
    if history_error:
        errors["views"] = history_error
    try:
        username = parse_username(get(ME_URL, {"fields": "id,username"}, token))
    except Exception as e:
        errors["username"] = error_text(e, token)
    if not parsed and "followers" in errors:
        print("; ".join(f"{part}: {error}" for part, error in errors.items()), file=sys.stderr)
        return 1
    emit("threads", snapshot_data(parsed, followers, saved, username), errors)
    return 0


if __name__ == "__main__":
    sys.exit(main())
