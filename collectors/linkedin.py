"""LinkedIn (свой профиль) через Apify — сборщик дашборда, режимы profile | posts.

LinkedIn не даёт официального API к счётчикам и постам личного профиля, поэтому их снимает
платный скрейпер на Apify: один POST к Apify на прогон, только чтение. Источник
экспериментальный: актор чужой, формат его ответа может поменяться в любой день.

    python collectors/linkedin.py profile --creds secrets/apify.json --profile-url URL [--max-usd X]
    python collectors/linkedin.py posts [--max-posts N] --creds secrets/apify.json --profile-url URL [--max-usd X]

Файл --creds — JSON {"api_token": "<токен Apify>"}. Нет файла или поля -> exit 1, в stderr
только имя файла и поля (или тип исключения) — ни значения, ни текста исключения. Токен уходит
только заголовком `Authorization: Bearer`, никогда параметром URL.

--max-usd — потолок расхода на один запуск актора (параметр запуска maxTotalChargeUsd, по
умолчанию 0.10 $): ошибка в настройках или подорожавший актор не съедят месячный лимит за один
прогон. Дальше потолка Apify актору тратить не даёт, и оборванный снимок постов выглядел бы
полной лентой. Поэтому потолок ниже ожидаемой цены запуска (PRICE_USD, цены — у режимов ниже)
сборщик не принимает: ошибка аргументов ещё до запроса. Для затравки больше 50 постов потолок
нужно поднять.

    profile   актор harvestapi~linkedin-profile-scraper -> source "linkedin",
              data = {"followers", "connections"} — только эти два счётчика: имя, emails,
              позиции, about и прочее из ответа отбрасываются. Около 0,004 $ за запуск.
    posts     актор harvestapi~linkedin-profile-posts: 10 последних постов, без репостов, без
              списков отреагировавших и комментаторов -> source "linkedin-posts",
              data.posts = [{"date" (ISO UTC), "text" (≤ 80), "reactions", "comments"}],
              data.max_posts — запрошенный maxPosts, data.truncated — актор отдал не меньше
              maxPosts элементов (до фильтра чужих), значит, лента длиннее снимка;
              пустой ответ — запись в errors: у профиля с постами пустота — скорее сбой скрейпа.
              Около 0,02 $ за 10 постов.
    posts --max-posts N
              то же, но N последних постов (1…100) — разовая затравка истории, которую блок
              дальше копит суточными снимками; цена растёт с N (~0,08 $ за 40).

Истории по датам здесь нет ни у одного режима: актор отдаёт текущие счётчики и N последних постов,
а не «за 90 суток». Поэтому окна страницы (до 90 суток) наполняются снимками: прирост — через
столько суток суточных снимков профиля, посты — как только самый ранний снимок (или затравка,
ушедшая глубже начала окна) его накроет; до того у окна «—» с подсказкой (socialdash/blocks/linkedin.py).
Суточный запуск ради этого не меняется: те же 10 постов и та же цена.

Текст поста — только свой: верхнее поле content (у quote-поста — собственный комментарий
автора), вложенный цитируемый пост не читается никогда. Пост другого автора (репост,
проскочивший includeReposts=false: author.publicIdentifier не совпадает со slug из
--profile-url; обе стороны — unquote, strip, lower) в снимок не идёт, его счёт — в errors.
Защита сама по себе режим не роняет никогда: не совпал ни один пост — значит, неверен slug,
а не посты чужие (свой targetUrls, репосты выключены): посты остаются, фильтр в этом прогоне
отключён, запись в errors; slug не извлечён — фильтра нет, запись в errors.

Запрос — run-sync-get-dataset-items?timeout=300: Apify держит соединение до 300 с, пока
работает актор. Таймаут requests = (10, 320): connect 10 с, read 320 с — сборщик сдаётся
раньше, чем раннер убьёт его по сроку задания (socialdash/jobs.py), и успевает напечатать
причину. Часть на режим одна, поэтому её отказ (HTTP 408 — актор не уложился, 402 — кончились
деньги на аккаунте Apify, сеть) — exit 1 с текстом scrub_error в stderr: снимка без
единственной части нет. Ответ без ожидаемого поля — запись в errors, а не молчаливый None;
не пришло ни одного счётчика профиля — exit 1.

Тексты ошибок проходят scrub_error, затем из них вычищается токен — по его началу:
scrub_error обрезает текст до 200 символов, и полного токена в строке может уже не быть.
"""
import argparse
import json
import math
import os
import sys
from datetime import datetime, timezone
from urllib.parse import unquote, urlsplit

API = "https://api.apify.com/v2"
WAIT = 300                      # ?timeout=: столько Apify держит соединение, пока работает актор
TIMEOUT = (10, 320)             # connect, read: сборщик сдаётся раньше срока задания в раннере
PROFILE_ACTOR = "harvestapi~linkedin-profile-scraper"
POSTS_ACTOR = "harvestapi~linkedin-profile-posts"
PROFILE_MODE = "Profile details no email ($4 per 1k)"
MAX_POSTS = 10
MAX_POSTS_CAP = 100             # потолок --max-posts: затравка, а не выгрузка всей ленты
MAX_USD = 0.10                  # потолок расхода на запуск по умолчанию: впятеро выше цены 10 постов
MAX_USD_CAP = 5.0               # опечатка в конфиге не должна разрешить запуск дороже месячного бесплатного плана
PRICE_USD = {"profile": 0.004, "posts": 0.002}   # за профиль / за пост, по пробному прогону; актор может подорожать
TEXT_MAX = 80
SOURCES = {"profile": "linkedin", "posts": "linkedin-posts"}
PROFILE_FIELDS = (("followerCount", "followers"), ("connectionsCount", "connections"))   # поле ответа -> ключ
POST_FIELDS = (("postedAt", "date"), ("engagement.likes", "reactions"), ("engagement.comments", "comments"))
NO_MATCH = "author.publicIdentifier ≠ slug из --profile-url у всех {} постов — фильтр отключён, проверьте адрес профиля"
NO_SLUG = "slug не извлечён из --profile-url — фильтр по автору не применён"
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
    """Наш отказ с безопасным текстом (нет поля, пустой ответ) — его можно печатать."""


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


def _count(value) -> int | None:
    """Счётчик ответа: целое как есть; bool, строка, null -> None."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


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


def _max_posts(text: str) -> int:
    """--max-posts: ASCII-цифры в 1…MAX_POSTS_CAP (int() принял бы и «４０»)."""
    if text.isascii() and text.isdigit() and 1 <= int(text) <= MAX_POSTS_CAP:
        return int(text)
    raise argparse.ArgumentTypeError(f"нужно целое от 1 до {MAX_POSTS_CAP}")


def _max_usd(text: str) -> float:
    """--max-usd: доллары, больше 0 и не больше MAX_USD_CAP (nan и inf не проходят)."""
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if math.isfinite(value) and 0 < value <= MAX_USD_CAP:
        return value
    raise argparse.ArgumentTypeError(f"нужна сумма в долларах больше 0 и не больше {MAX_USD_CAP:g}")


def _profile_url(text: str) -> str:
    """--profile-url без пробелов по краям: из конфига он приходит как есть."""
    if not text.strip():
        raise argparse.ArgumentTypeError("пустой адрес")
    return text.strip()


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Аргументы запуска; неверные -> SystemExit(2) с подсказкой usage (argparse)."""
    parser = argparse.ArgumentParser(
        prog="linkedin.py", description="LinkedIn через Apify: счётчики профиля или последние посты.")
    parser.add_argument("mode", choices=tuple(SOURCES), help="profile — подписчики и контакты; posts — посты")
    parser.add_argument("--creds", required=True, help='JSON-файл {"api_token": "<токен Apify>"}')
    parser.add_argument("--profile-url", required=True, type=_profile_url,
                        help="адрес своего профиля: https://www.linkedin.com/in/<slug>/")
    parser.add_argument("--max-posts", type=_max_posts,
                        help=f"только posts: сколько последних постов снять, 1…{MAX_POSTS_CAP} (по умолчанию {MAX_POSTS})")
    parser.add_argument("--max-usd", type=_max_usd, default=MAX_USD,
                        help=f"потолок расхода на запуск, $ (по умолчанию {MAX_USD:.2f})")
    args = parser.parse_args(argv)
    if args.max_posts is not None and args.mode != "posts":
        parser.error("--max-posts — только в режиме posts")
    if args.max_posts is None:
        args.max_posts = MAX_POSTS
    price = expected_price(args.mode, args.max_posts)
    if args.max_usd < price:
        parser.error(f"--max-usd {args.max_usd:g} ниже ожидаемой цены запуска (~{price:g} $): "
                     "Apify оборвал бы снимок — поднимите потолок")
    return args


def expected_price(mode: str, max_posts: int = MAX_POSTS) -> float:
    """Ожидаемая цена запуска режима, $: профиль — одна штука, посты — за каждый."""
    return PRICE_USD["profile"] if mode == "profile" else round(PRICE_USD["posts"] * max_posts, 4)


def actor_input(mode: str, profile_url: str, max_posts: int = MAX_POSTS) -> tuple[str, dict]:
    """(актор, вход) режима: только счётчики профиля / свои посты без людей вокруг них."""
    if mode == "profile":
        return PROFILE_ACTOR, {"queries": [profile_url], "profileScraperMode": PROFILE_MODE}
    return POSTS_ACTOR, {"targetUrls": [profile_url], "maxPosts": max_posts, "includeQuotePosts": True,
                         "includeReposts": False, "scrapeReactions": False, "scrapeComments": False}


def run_params(max_usd: float) -> dict:
    """Параметры запуска в строке запроса: ожидание и потолок расхода. maxTotalChargeUsd Apify
    читает только оттуда — в теле запроса он ушёл бы актору частью входа и ничего не ограничил."""
    return {"timeout": WAIT, "maxTotalChargeUsd": max_usd}


def _norm(ident: str) -> str:
    """Одна нормализация публичного идентификатора для обеих сторон сравнения."""
    return unquote(ident).strip().lower()


def own_slug(profile_url: str) -> str | None:
    """Идентификатор после сегмента in (…/in/<slug>/; схема и хост не обязательны), через _norm;
    сегмента нет -> None."""
    parts = [part for part in urlsplit(profile_url.strip()).path.split("/") if part.strip()]
    at = parts.index("in") + 1 if "in" in parts else len(parts)
    return (_norm(parts[at]) or None) if at < len(parts) else None


def pick_profile(item: dict) -> dict:
    """Элемент актора профиля -> ровно {"followers", "connections"}; всё остальное отбрасывается."""
    return {key: _count(item.get(field)) for field, key in PROFILE_FIELDS}


def _posted_at(value) -> str | None:
    """postedAt актора -> ISO UTC: date (ISO), иначе timestamp (ms epoch); нет -> None.
    Строка без пояса считается UTC."""
    posted = value if isinstance(value, dict) else {"date": value}
    text, stamp = posted.get("date"), posted.get("timestamp")
    if isinstance(text, str):
        try:
            dt = datetime.fromisoformat(text)
            return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(
                timezone.utc).isoformat(timespec="seconds")
        except (ValueError, OverflowError):
            pass
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
        try:
            return datetime.fromtimestamp(stamp / 1000, tz=timezone.utc).isoformat(timespec="seconds")
        except (ValueError, OverflowError, OSError):
            pass
    return None


def _reactions(engagement: dict) -> int | None:
    """Сумма engagement.reactions[].count; разбивки по типам нет — engagement.likes."""
    rows = engagement.get("reactions")
    counts = [count for row in (rows if isinstance(rows, list) else [])
              if isinstance(row, dict) and (count := _count(row.get("count"))) is not None]
    return sum(counts) if counts else _count(engagement.get("likes"))


def pick_post(item: dict) -> dict:
    """Элемент актора постов -> ровно {"date", "text", "reactions", "comments"}.

    text — верхнее поле content (свой текст; у quote-поста — свой комментарий), ≤ 80 символов.
    Вложенный цитируемый пост, автор, ссылки и картинки не читаются."""
    engagement, content = _dict(item.get("engagement")), item.get("content")
    return {"date": _posted_at(item.get("postedAt")),
            "text": content.strip()[:TEXT_MAX] if isinstance(content, str) else "",
            "reactions": _reactions(engagement),
            "comments": _count(engagement.get("comments"))}


def _author(item: dict) -> str | None:
    """author.publicIdentifier элемента через _norm; нет в ответе -> None (проверить нечем)."""
    ident = _dict(item.get("author")).get("publicIdentifier")
    return (_norm(ident) or None) if isinstance(ident, str) else None


def _items(payload) -> list[dict]:
    """Ответ run-sync-get-dataset-items — JSON-массив элементов датасета; не словари пропускаются."""
    if not isinstance(payload, list):
        raise Reported("ответ не список")
    return [item for item in payload if isinstance(item, dict)]


def collect_profile(items: list[dict]) -> tuple[dict, dict]:
    """Первый элемент -> (data, errors); нет элемента или ни одного счётчика -> Reported."""
    if not items:
        raise Reported("пустой ответ")
    data = pick_profile(items[0])
    missing = [field for field, key in PROFILE_FIELDS if data[key] is None]
    if len(missing) == len(PROFILE_FIELDS):
        raise Reported(_missing(missing))
    return data, ({"profile": _missing(missing)} if missing else {})


def collect_posts(items: list[dict], slug: str | None) -> tuple[dict, dict]:
    """Свои посты -> (data, errors); Reported не бросает никогда.

    Фильтр по автору действует, только если slug есть и хоть один пост с ним совпал: тогда
    несовпавшие выкидываются со счётом в errors. Не совпал ни один -> фильтр несостоятелен
    (неверный slug), посты остаются, NO_MATCH; slug нет -> посты остаются, NO_SLUG.
    Посты без автора в ответе остаются всегда."""
    authors = [_author(item) for item in items]
    mismatched = sum(1 for author in authors if author is not None and author != slug) if slug else 0
    filtering = slug is not None and slug in authors
    posts, dropped, missing = [], 0, set()
    for item, author in zip(items, authors):
        if filtering and author is not None and author != slug:
            dropped += 1
            continue
        post = pick_post(item)
        missing.update(field for field, key in POST_FIELDS if post[key] is None)
        posts.append(post)
    problems = [] if items else ["пустой ответ"]
    if missing:
        problems.append(_missing([field for field, _ in POST_FIELDS if field in missing]))
    if slug is None:
        problems.append(NO_SLUG)
    elif dropped:
        problems.append(f"пропущено постов другого автора: {dropped}")
    elif mismatched:
        problems.append(NO_MATCH.format(mismatched))
    return {"posts": posts}, ({"posts": "; ".join(problems)} if problems else {})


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
    mode, token = args.mode, None
    try:
        token = load_field(args.creds, "api_token")
        requests = _requests()
        actor, body = actor_input(mode, args.profile_url, args.max_posts)
        resp = requests.post(f"{API}/acts/{actor}/run-sync-get-dataset-items", params=run_params(args.max_usd),
                             headers={"Authorization": f"Bearer {token}"}, json=body, timeout=TIMEOUT)
        resp.raise_for_status()
        items = _items(resp.json())
        if mode == "profile":
            data, errors = collect_profile(items)
        else:
            data, errors = collect_posts(items, own_slug(args.profile_url))
            data["max_posts"], data["truncated"] = args.max_posts, len(items) >= args.max_posts
    except Exception as e:
        print(f"{mode}: {error_text(e, token)}", file=sys.stderr)
        return 1
    emit(SOURCES[mode], data, errors)
    return 0


if __name__ == "__main__":
    sys.exit(main())
