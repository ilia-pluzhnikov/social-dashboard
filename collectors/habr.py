"""Хабр — сборщик дашборда: открытый JSON сайта, без ключей и входа.

Самодостаточный файл: соседей не импортирует и несёт дословную копию scrub_error/emit из
common_snippet.md. Секрета нет, поэтому redact не нужен. Источник — неофициальный API, которым
ходит фронт самого Хабра (/kek/v2): формат меняли и могут поменять снова, поэтому каждое
ожидаемое поле проверяется, а пропажа идёт в errors, а не молчаливым None.

    python collectors/habr.py --login ЛОГИН     логин из адреса профиля habr.com/ru/users/ЛОГИН/

Части снимка (каждая в своём try: отказ -> errors[часть], остальное отдаётся):
    profile       users/<логин>/card -> followers, karma, karma_votes, rating, rating_pos, counts
                  (articles, posts, news — публикации; comments — написанные автором комментарии)
    publications  articles/?queryType=users&user=<логин> -> [{id, published_at, title, views, comments,
                  favorites, score}] — все публикации автора одним списком; без заголовка title из превью
    lists_at      время перед запросом списка: граница «вышла после снимка» для блока (captured_at ставится
                  уже после всех запросов — пост, вышедший во время прогона, иначе терял бы первые сутки)

Глубина истории. Прошлых дней этот JSON не отдаёт: readingCount и commentsCount публикации — накопленные
итоги, поля профиля — значения на момент запроса, параметров периода нет. Поэтому окон у сборщика нет:
дневные ряды (подписчики, карма, просмотры и комментарии за сутки) блок строит из своих суточных снимков,
и окно в N суток наполняется за N суток. Список же — все публикации автора без ограничения по дате, так что
число публикаций за любое окно страницы верно с первого снимка: запрашивать глубже нечего.

Список один: Хабр перевёл посты и новости в статьи (в карточке postCount и newsCount — 0,
/ru/posts/<id>/ отдаёт 301 на /ru/articles/<id>/), список автора без queryType=users отвечает 400
«Bad Request Url», а фильтры posts=true / news=true не применяет.
Упавший список — ключа нет в data (а не []): «не знаем» ≠ «публикаций нет»; блок считает просмотры за
сутки только по снимкам со списком. Смена формата не должна давать «0 просмотров»: публикация без
цифрового id, без ref, с чужим автором (API перестал фильтровать по user) или без числового readingCount —
отказ всего списка. Список, разошедшийся по длине с суммой счётчиков профиля (статьи + посты + новости),
отдаётся, но расхождение пишется в errors["publications"] — строка здоровья покажет частичный отказ.

Сроки: бюджет 60 с на все запросы, timeout запроса 15 с, но не больше остатка бюджета. Скалярный timeout
requests задаёт connect и read по отдельности: худший случай — запрос, начатый на 45-й секунде, идёт
до ≈ 75 с, что с запасом укладывается в срок задания habr (socialdash/jobs.py). Исчерпан ->
errors[часть] = «нет времени (бюджет 60 с)».

HTTP 403 — защита сайта от ботов временно не пускает запросы с этого адреса (например, после нескольких
прогонов подряд); тело ответа пустое, поэтому в errors и stderr идёт своё пояснение BLOCKED.

Выход: 0 — снимок напечатан (возможно, с частичными отказами в errors); 1 — не собралось ни одной
части, причина последней строкой stderr; 2 — неверные аргументы.
"""
import argparse
import html
import json
import re
import sys
import time
from datetime import datetime, timezone

API = "https://habr.com/kek/v2"
LANG = {"fl": "ru", "hl": "ru"}   # как у сайта; на список автора fl не влияет
HEADERS = {"User-Agent": "social-dashboard/0.1", "Accept": "application/json"}   # нейтральное имя клиента
TIMEOUT = 15                    # секунд на connect и отдельно на read, не больше остатка бюджета
BUDGET = 60                     # секунд на все запросы; BUDGET + 2 × TIMEOUT — с запасом меньше срока задания
NO_TIME = f"нет времени (бюджет {BUDGET} с)"
PER_PAGE = 100
PAGES_MAX = 5                   # больше — отказ списка, а не обрезанная лента: просмотры за сутки врали бы
TOO_MANY = (f"больше {PAGES_MAX * PER_PAGE} публикаций ({PAGES_MAX} страниц) — список не собирается, "
            "поднимите PAGES_MAX в collectors/habr.py")
# 403 у открытого JSON — защита сайта от ботов: тело пустое, и scrub_error дал бы голое «HTTPError HTTP 403: »
BLOCKED = ("HTTP 403: Хабр временно ограничил запросы с этого адреса (защита от ботов) — "
           "повторите через несколько часов")
TITLE_MAX = 80
LOGIN_RE = re.compile(r"[A-Za-z0-9_-]{1,40}")
PUB_ID = re.compile(r"\d{1,12}")
LIST = "publications"
LIST_QUERY = {"queryType": "users"}   # как у сайта; без него — 400 «Bad Request Url»
KINDS = ("articles", "posts", "news")   # счётчики профиля, сумма которых — длина списка
# поле снимка -> путь в карточке профиля; followers и karma обязательны, остальное — как придёт
PROFILE = (("followers", ("followStats", "followersCount")), ("karma", ("scoreStats", "score")),
           ("karma_votes", ("scoreStats", "votesCount")), ("rating", ("rating",)), ("rating_pos", ("ratingPos",)))
REQUIRED = ("followers", "karma")
COUNTS = (("articles", ("counterStats", "publicationStats", "articleCount")),
          ("posts", ("counterStats", "publicationStats", "postCount")),
          ("news", ("counterStats", "publicationStats", "newsCount")),
          ("comments", ("counterStats", "commentCount")))
STATS = (("views", "readingCount"), ("comments", "commentsCount"), ("favorites", "favoritesCount"), ("score", "score"))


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
    """Наш отказ с безопасным текстом (нет поля, нет времени, чужой автор) — его можно печатать."""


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


def error_text(problem) -> str:
    """Текст для errors и stderr: строка и Reported — как есть, HTTP 403 — своё пояснение (BLOCKED), прочее
    исключение — scrub_error."""
    if isinstance(problem, (str, Reported)):
        return str(problem)
    if getattr(getattr(problem, "response", None), "status_code", None) == 403:
        return BLOCKED
    return scrub_error(problem)


def _number(value) -> int | float | None:
    """Число как есть; bool, строка, null -> None."""
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _dig(payload, path: tuple[str, ...]):
    for part in path:
        payload = payload.get(part) if isinstance(payload, dict) else None
    return payload


def _text(value) -> str:
    """HTML заголовка или превью -> обычный текст ≤ TITLE_MAX: без тегов и сущностей, пробелы схлопнуты."""
    if not isinstance(value, str):
        return ""
    plain = html.unescape(re.sub(r"<[^>]+>", " ", value))
    return " ".join(plain.split())[:TITLE_MAX].rstrip()


def parse_card(payload) -> tuple[dict, list[str]]:
    """Карточка профиля -> (поля снимка, имена пропавших обязательных полей). Не объект -> Reported."""
    if not isinstance(payload, dict):
        raise Reported("карточка профиля не объект")
    values = {key: _number(_dig(payload, path)) for key, path in PROFILE}
    values["counts"] = {key: _number(_dig(payload, path)) for key, path in COUNTS}
    missing = [".".join(path) for key, path in PROFILE if key in REQUIRED and values[key] is None]
    return values, missing


def parse_page(payload, login: str) -> tuple[list[dict], int]:
    """Страница списка -> (публикации, pagesCount). Публикация: id (только цифры), published_at (как
    отдаёт API), title (заголовок, у бывшего поста — превью), views, comments, favorites, score. Без
    publicationIds/publicationRefs/pagesCount, с публикацией без цифрового id или ref, с чужим автором или
    без числового readingCount -> Reported: смена формата — отказ списка, а не молчаливый ноль."""
    if not isinstance(payload, dict):
        raise Reported("список не объект")
    ids, refs, pages = payload.get("publicationIds"), payload.get("publicationRefs"), payload.get("pagesCount")
    if not isinstance(ids, list) or not isinstance(refs, dict) or _number(pages) is None:
        raise Reported("нет полей publicationIds/publicationRefs/pagesCount")
    rows = []
    for pid in ids:
        ref = refs.get(pid) if isinstance(pid, str) else None
        if not isinstance(ref, dict) or not PUB_ID.fullmatch(pid):
            raise Reported("публикация без цифрового id или без publicationRefs")
        author = _dig(ref, ("author", "alias"))
        if not isinstance(author, str) or author.lower() != login.lower():
            raise Reported("в списке чужая публикация")
        stats = ref.get("statistics")
        if _number(_dig(stats, ("readingCount",))) is None:
            raise Reported("нет поля statistics.readingCount")
        rows.append({"id": pid,
                     "published_at": ref.get("timePublished") if isinstance(ref.get("timePublished"), str) else None,
                     "title": _text(ref.get("titleHtml")) or _text(ref.get("previewHtml")),
                     **{key: _number(_dig(stats, (field,))) for key, field in STATS}})
    return rows, int(pages)


def collect(get, login: str) -> tuple[dict, dict]:
    """Части снимка и errors. get(url, params) держит заголовки, timeout и бюджет."""
    data = {"login": login, **{key: None for key, _ in PROFILE}, "counts": {}}
    errors: dict[str, str] = {}

    try:
        values, missing = parse_card(get(f"{API}/users/{login}/card", dict(LANG)))
        data.update(values)
        if missing:
            errors["profile"] = (f"нет поля {missing[0]}" if len(missing) == 1
                                 else f"нет полей: {', '.join(missing)}")
    except Exception as e:
        errors["profile"] = f"HTTP 404: нет пользователя {login}" if _no_such_user(e) else error_text(e)

    data["lists_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        rows: dict[str, dict] = {}
        page = 1
        while True:
            found, pages = parse_page(get(f"{API}/articles/", {**LIST_QUERY, "user": login, "perPage": PER_PAGE,
                                                               "page": page, **LANG}), login)
            for row in found:
                rows.setdefault(row["id"], row)   # сдвиг ленты между страницами не даёт дублей
            if pages > PAGES_MAX:
                raise Reported(TOO_MANY)
            if page >= pages:
                break
            page += 1
        data[LIST] = list(rows.values())
    except Exception as e:
        errors[LIST] = error_text(e)
        return data, errors
    known = [n for kind in KINDS if (n := data["counts"].get(kind)) is not None]
    if known and sum(known) != len(data[LIST]):
        errors[LIST] = f"в списке {len(data[LIST])} из {sum(known):g} по профилю"
    return data, errors


def _no_such_user(e) -> bool:
    """404 карточки с errorCode NOT_FOUND — Хабр не знает логина (опечатка или сменился ник). Другой 404
    (переехал /kek/v2) — обычная ошибка: подсказка «нет пользователя» вела бы к ложному диагнозу."""
    resp = getattr(e, "response", None)
    if getattr(resp, "status_code", None) != 404:
        return False
    try:
        body = resp.json()
    except Exception:
        return False
    return isinstance(body, dict) and body.get("errorCode") == "NOT_FOUND"


def _nothing(errors: dict) -> bool:
    """Не собралось ни одной части."""
    return all(part in errors for part in ("profile", LIST))


def _login(value: str) -> str:
    """Логин из адреса профиля; ведущая @ допустима — так логин пишут в тексте."""
    login = value.strip().removeprefix("@")
    if not LOGIN_RE.fullmatch(login):
        raise argparse.ArgumentTypeError("нужен логин из адреса профиля habr.com/ru/users/ЛОГИН/: "
                                         "латиница, цифры, _ и -")
    return login


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="habr.py", description="Снимок профиля и публикаций автора Хабра.")
    parser.add_argument("--login", required=True, type=_login, help="логин автора: habr.com/ru/users/ЛОГИН/")
    return parser.parse_args(argv)


def _utf8_output() -> None:
    """Заголовки публикаций — кириллица: в перенаправленный вывод Windows без этого print падает."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    _utf8_output()
    try:
        args = parse_args(argv)
    except SystemExit as e:   # argparse: --help -> 0, неверные аргументы -> 2 (usage уже в stderr)
        return e.code if isinstance(e.code, int) else 2
    import requests   # здесь, а не наверху: тесты грузят модуль без сети и без requests

    budget = Budget(BUDGET)

    def get(url: str, params: dict) -> dict:
        budget.check()
        resp = requests.get(url, headers=HEADERS, params=params, timeout=budget.timeout(TIMEOUT))
        resp.raise_for_status()
        return resp.json()

    data, errors = collect(get, args.login)
    if _nothing(errors):
        print("; ".join(f"{part}: {text}" for part, text in errors.items()), file=sys.stderr)
        return 1
    emit("habr", data, errors)
    return 0


if __name__ == "__main__":
    sys.exit(main())
