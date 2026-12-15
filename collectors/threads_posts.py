"""Threads: свои посты за 13 недель и метрики свежих — сборщик дашборда.

    python collectors/threads_posts.py --creds secrets/threads.json

Задание `threads-posts`, раз в сутки. Файл ключей тот же, что у threads_insights.py, но отсюда
нужен только access_token. Продлевает токен threads_insights.py (раз в сутки), этот сборщик файл
ключей только читает.

Запросы к Threads API, токен — только заголовком `Authorization: Bearer`:
- GET /me/threads — свои посты за POSTS_DAYS суток (13 недель графиков выхода контента, самое
  длинное окно страницы — 90 дней), страницами по LIMIT, дальше по курсору after,
  не больше MAX_PAGES страниц. Репосты чужих постов (media_type REPOST_FACADE) своими постами не
  считаются и в снимок не идут. Не пришла первая страница — exit 1; следующая — errors["posts"],
  уже полученные посты отдаются;
- GET /me?fields=id,username — имя аккаунта для карточки; сбой — errors["username"];
- GET /{id}/insights — просмотры, лайки, ответы, репосты и цитаты поста: только постам не старше
  INSIGHTS_DAYS суток, самым новым, не больше INSIGHTS_MAX. У постов старше метрики null: их
  значения уже лежат в прошлых снимках, а дашборд склеивает историю постов по id. Сбой —
  errors["insights"]: сколько постов осталось без метрик и причина первого сбоя.

Снимок, посты новые первыми:

    {"username": str | null,
     "posts": [{"id", "timestamp" (ISO UTC), "permalink", "text" (≤ TEXT_MAX символов),
                "media_type", "is_quote_post", "views", "likes", "replies", "reposts", "quotes"}]}

Текст ошибки — только тип, HTTP-код и error.message ответа, никогда str(e) (там URL); токен
из него ещё и вычищается по началу (redact). Exit 2 — неверные аргументы.

Сроки: все запросы идут в бюджете BUDGET секунд от старта, timeout запроса — TIMEOUT, но не
больше остатка. Зависший запрос идёт до ≈ 2 × TIMEOUT (connect и read по отдельности):
BUDGET + 2 × TIMEOUT + 20 с на старт укладываются в срок задания `threads-posts`
(socialdash/jobs.py). Бюджет исчерпан — оставшиеся посты без метрик, снимок всё равно печатается.
"""
import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

API = "https://graph.threads.net/v1.0"
LIST_URL = API + "/me/threads"
ME_URL = API + "/me"
INSIGHTS_URL = API + "/{media_id}/insights"
POST_FIELDS = "id,permalink,timestamp,text,media_type,is_quote_post"
METRICS = ("views", "likes", "replies", "reposts", "quotes")
REPOST = "REPOST_FACADE"        # чужой пост, которым поделились: не свой пост, метрик у него нет
# окно списка постов: графики выхода контента — 13 ISO-недель по текущую, и самая ранняя из них
# началась меньше 13 × 7 = 91 суток назад; с окном в 90 суток первый же снимок недосчитал бы её
POSTS_DAYS = 13 * 7
INSIGHTS_DAYS = 30              # метрики — только постам не старше
INSIGHTS_MAX = 50               # и не больше стольких самых новых: запрос на пост, раз в сутки
LIMIT = 100                     # постов на страницу — максимум API
MAX_PAGES = 10                  # потолок страниц: 1000 постов за 13 недель хватит с запасом
TEXT_MAX = 80
TIMEOUT = 20    # секунд на connect и отдельно на read, не больше остатка бюджета
BUDGET = 120    # секунд на все запросы; + 2 × TIMEOUT + 20 на старт ≤ сроку задания threads-posts
NO_TIME = f"нет времени (бюджет {BUDGET} с)"
NO_DATA = "нет списка data в ответе"
NO_USERNAME = "нет username в ответе"
NO_METRICS = "нет метрик в ответе"
TOO_MANY = f"дошли до потолка в {MAX_PAGES} страниц: более старые посты не запрошены"
_OFFSET_NO_COLON = re.compile(r"([+-]\d{2})(\d{2})$")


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


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def parse_time(value) -> datetime | None:
    """Время API (2026-10-18T07:00:00+0000, …Z, …+00:00) -> aware UTC; не разобрать -> None."""
    if not isinstance(value, str):
        return None
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    s = _OFFSET_NO_COLON.sub(r"\1:\2", s)
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def parse_post(raw) -> tuple[datetime, dict] | None:
    """Пост из списка API -> (время, пост снимка без метрик); репост чужого, нет id или
    времени -> None. Текст обрезан до TEXT_MAX: страница показывает начало, а посты повторяются
    в каждом снимке."""
    if not isinstance(raw, dict) or raw.get("media_type") == REPOST:
        return None
    post_id = raw.get("id")
    if isinstance(post_id, bool) or not isinstance(post_id, (str, int)) or not str(post_id):
        return None
    ts = parse_time(raw.get("timestamp"))
    if ts is None:
        return None
    text, link, kind, quote = raw.get("text"), raw.get("permalink"), raw.get("media_type"), raw.get("is_quote_post")
    post = {
        "id": str(post_id),
        "timestamp": ts.isoformat(timespec="seconds"),
        "permalink": link if isinstance(link, str) and link else None,
        "text": text[:TEXT_MAX] if isinstance(text, str) else "",
        "media_type": kind if isinstance(kind, str) else None,
        "is_quote_post": quote if isinstance(quote, bool) else None,
    }
    return ts, {**post, **{name: None for name in METRICS}}


def list_posts(get, since: int, text) -> tuple[list[dict], str | None]:
    """Сырые посты страниц /me/threads начиная с since; text(e) — текст ошибки.

    -> (посты, причина неполного списка или None). Первая страница не пришла — исключение:
    без неё снимка нет. Страницы — по курсору after, пока он есть и страница не пуста,
    но не больше MAX_PAGES."""
    raw, after = [], None
    for page in range(MAX_PAGES):
        params = {"fields": POST_FIELDS, "since": since, "limit": LIMIT}
        if after:
            params["after"] = after
        try:
            body = get(LIST_URL, params)
            data = _dict(body).get("data")
            if not isinstance(data, list):
                raise BadAnswer(NO_DATA)
        except Exception as e:
            if page == 0:
                raise
            return raw, text(e)
        raw.extend(data)
        cursor = _dict(_dict(_dict(body).get("paging")).get("cursors")).get("after")
        if not data or not isinstance(cursor, str) or not cursor or cursor == after:
            return raw, None
        after = cursor
    return raw, TOO_MANY


def own_posts(raw: list, since: datetime) -> list[tuple[datetime, dict]]:
    """Свои посты не раньше since, по одному на id, новые первыми."""
    by_id = {}
    for item in raw:
        parsed = parse_post(item)
        if parsed and parsed[0] >= since:
            by_id.setdefault(parsed[1]["id"], parsed)
    return sorted(by_id.values(), key=lambda pair: pair[0], reverse=True)


def parse_post_insights(resp_json) -> dict:
    """Ответ /{id}/insights -> {метрика: число | None}; ни одной метрики -> BadAnswer.
    Значение — values[0].value (period lifetime); на случай другой формы — total_value.value."""
    found = {}
    for item in _dict(resp_json).get("data") or []:
        if not isinstance(item, dict) or item.get("name") not in METRICS:
            continue
        values = item.get("values")
        first = values[0] if isinstance(values, list) and values else {}
        value = _int(_dict(first).get("value"))
        if value is None:
            value = _int(_dict(item.get("total_value")).get("value"))
        found[item["name"]] = value
    if not any(value is not None for value in found.values()):
        raise BadAnswer(NO_METRICS)
    return {name: found.get(name) for name in METRICS}


def add_insights(get, posts: list[tuple[datetime, dict]], now: datetime, text) -> str | None:
    """Метрики самым новым постам не старше INSIGHTS_DAYS (не больше INSIGHTS_MAX) — на месте.
    -> None или «N из M без метрик: причина первого сбоя». Бюджет кончился — дальше не спрашиваем."""
    fresh = [post for ts, post in posts if now - ts <= timedelta(days=INSIGHTS_DAYS)][:INSIGHTS_MAX]
    failed, first = 0, None
    for i, post in enumerate(fresh):
        try:
            post.update(parse_post_insights(
                get(INSIGHTS_URL.format(media_id=post["id"]), {"metric": ",".join(METRICS)})))
        except Exception as e:
            failed += 1
            first = first or text(e)
            if isinstance(e, OutOfTime):
                failed += len(fresh) - i - 1
                break
    return f"{failed} из {len(fresh)} без метрик: {first}" if failed else None


def parse_username(resp_json) -> str:
    """Ответ GET /me -> username без @; поля нет -> BadAnswer."""
    name = _dict(resp_json).get("username")
    if not isinstance(name, str) or not name.strip().lstrip("@"):
        raise BadAnswer(NO_USERNAME)
    return name.strip().lstrip("@")


def collect(get, now: datetime, text) -> tuple[dict, dict]:
    """(data, errors) снимка. Первая страница списка не пришла — исключение."""
    since = now - timedelta(days=POSTS_DAYS)
    errors = {}
    raw, posts_error = list_posts(get, int(since.timestamp()), text)
    if posts_error:
        errors["posts"] = posts_error
    posts = own_posts(raw, since)
    username = None
    try:
        username = parse_username(get(ME_URL, {"fields": "id,username"}))
    except Exception as e:
        errors["username"] = text(e)
    insights_error = add_insights(get, posts, now, text)
    if insights_error:
        errors["insights"] = insights_error
    return {"username": username, "posts": [post for _, post in posts]}, errors


def read_token(path: str) -> str:
    """access_token из JSON-файла ключей без пробелов по краям (вставленный с переводом строки,
    он сломал бы заголовок); нет поля -> KeyError. Файл читается байтами: json сам узнаёт UTF-8
    с BOM и без, UTF-16 и UTF-32 — так пишут Блокнот и PowerShell 5.1."""
    with open(path, "rb") as fh:
        creds = json.load(fh)
    token = creds.get("access_token") if isinstance(creds, dict) else None
    if not isinstance(token, str) or not token.strip():
        raise KeyError("access_token")
    return token.strip()


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="threads_posts.py", description="Threads: свои посты за 13 недель и метрики свежих.")
    parser.add_argument("--creds", required=True, metavar="ПУТЬ", help="JSON-файл ключей с access_token")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    try:
        args = parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as e:   # argparse уже напечатал usage и причину
        return e.code if isinstance(e.code, int) else 2
    import requests   # здесь, а не наверху: тесты грузят модуль без сети и без requests

    name = os.path.basename(args.creds) or "creds"   # путь целиком показал бы имя пользователя ОС на странице
    try:
        token = read_token(args.creds)
    except KeyError:
        print(f"файл ключей {name}: нет access_token", file=sys.stderr)
        return 1
    except Exception as e:   # только тип: текст исключения разбора может цитировать содержимое
        print(f"файл ключей {name}: {type(e).__name__}", file=sys.stderr)
        return 1
    headers = {"Authorization": f"Bearer {token}"}
    budget = Budget(BUDGET)

    def get(url: str, params: dict) -> dict:
        budget.check()
        resp = requests.get(url, headers=headers, params=params, timeout=budget.timeout(TIMEOUT))
        resp.raise_for_status()
        return resp.json()

    def text(e: Exception) -> str:
        return error_text(e, token)

    try:
        data, errors = collect(get, datetime.now(timezone.utc), text)
    except Exception as e:
        print(f"posts: {text(e)}", file=sys.stderr)
        return 1
    emit("threads-posts", data, errors)
    return 0


if __name__ == "__main__":
    sys.exit(main())
