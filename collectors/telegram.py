"""Сборщик Telegram-канала: подписчики (режим count) и статистика канала (режим stats).

    python collectors/telegram.py count --creds secrets/telegram.json --session secrets/telegram --channel имя_канала
    python collectors/telegram.py stats --creds secrets/telegram.json --session secrets/telegram --channel имя_канала

Сборщик ходит в Telegram от вашего аккаунта через Telethon: статистику канала Telegram отдаёт
аккаунту администратора, а не боту.
  --creds    JSON {"api_id": число, "api_hash": строка} — ключи приложения с my.telegram.org;
  --session  путь файла сессии без расширения: Telethon сам допишет .session. Файл создаёт
             collectors/tg_login.py — разовый вход по номеру и коду из Telegram;
  --channel  публичное имя канала (можно с @ или ссылкой t.me/…).
api_id и api_hash не печатаются ни в stdout, ни в stderr.

    count   GetFullChannelRequest -> data {"participants"}, source "telegram"
    stats   stats.GetBroadcastStats (+ LoadAsyncGraph для асинхронных графиков) и посты за
            POSTS_DAYS суток -> data {"graphs", "views_per_post", "posts"}, source "telegram-stats"

Глубину графиков выбирает Telegram: у stats.getBroadcastStats нет параметра диапазона дат (только
channel и dark, core.telegram.org/method/stats.getBroadcastStats), и запросить больше нельзя. Поэтому
каждый суточный снимок несёт графики целиком: блок страницы (socialdash/blocks/telegram.py) продолжает
свежий график в прошлое днями из прежних снимков, и история переживает окно API — так копятся
180 суток, нужные для сравнения окна 90 дней с прошлыми 90.

Частичные отказы — в errors, снимок отдаётся (exit 0):
- упавший график, views_per_post или посты -> errors[часть];
- статистика аккаунту недоступна (can_view_stats = false: он не администратор с доступом к
  статистике или Telegram её этому каналу не даёт) -> errors["stats"], графиков нет, а посты
  собираются: публичные посты видны любому аккаунту, и страница всё равно покажет последние
  публикации, дни с поста и серию.
Exit 1 — не вошли, нет ключей или файла сессии, канал не найден, нет participants_count или не
ответил сам GetFullChannel / GetBroadcastStats: это ядро режима, и отказ виден в status и health.

Сроки. `timeout` клиента Telethon держит только соединение, поэтому каждый вызов ещё ограничен
asyncio.wait_for, а все вместе — общим сроком BUDGET[режим]: сборщик выходит раньше, чем раннер
убьёт его по сроку задания (socialdash/jobs.py), и успевает выдать частичный снимок. FloodWait до
FLOOD_SLEEP секунд Telethon пережидает сам (время всё равно держит BUDGET), более длинный сразу
идёт в errors с секундами.

Файл сессии — SQLite: два процесса с одной сессией мешают друг другу (database is locked).
Вручную сборщик запускайте через `run.py one telegram-stats` (Python из .venv): он берёт тот же
замок, что и планы. Прямой запуск файла и tg_login.py — только пока `run.py` не идёт.

Тексты ошибок уходят в status.json и на страницу, поэтому файлы ключей и сессии в них названы
только именем, без папок: путь целиком показал бы имя пользователя ОС.
"""
import argparse
import asyncio
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone

SOURCES = {"count": "telegram", "stats": "telegram-stats"}
SESSION_EXT = ".session"
# Python окружения из корня репозитория — для подсказок: голого python в macOS и Linux часто нет,
# а в Windows это глобальный Python без telethon
VENV_PYTHON = r".venv\Scripts\python.exe" if os.name == "nt" else ".venv/bin/python"
LOGIN_HINT = f"{VENV_PYTHON} collectors/tg_login.py --creds … --session …"
NO_TELETHON = ("нет библиотеки telethon — запускайте Python из .venv; поставить в него: "
               f"{VENV_PYTHON} -m pip install -r requirements.txt")
NOT_AUTHORIZED = f"сессия Telegram не авторизована — войдите: {LOGIN_HINT}"
SESSION_LOCKED = "файл сессии занят другим процессом (database is locked) — повторите, когда он закончит"
STATS_UNAVAILABLE = ("статистика недоступна (can_view_stats = false): нужен админ с доступом "
                     "к статистике, и не всем каналам Telegram её даёт")
CREDS_FORMAT = 'в файле ключей нужны "api_id" (число) и "api_hash" (строка) с my.telegram.org'
# ключ снимка -> поле stats.BroadcastStats
GRAPHS = {"growth": "growth_graph", "followers": "followers_graph",
          "interactions": "interactions_graph", "sources": "new_followers_by_source_graph"}
POST_KEYS = ("id", "date", "views", "forwards", "reactions", "text")
WINDOWS = ("7", "30", "90")  # окна страницы — копия socialdash.blocks.WINDOWS: сборщик пакет не импортирует
# Посты — на сутки дольше самого длинного окна. Окно в 90 своих суток начинается в полночь 89 суток
# назад и покрыто и так, но выход контента по 13 ISO-неделям (91 сутки) начинается до 90 суток назад:
# без лишних суток его первая неделя теряла бы посты, вышедшие раньше времени суточного снимка.
POSTS_DAYS = max(int(w) for w in WINDOWS) + 1
TEXT_MAX = 80               # страница показывает 80 символов; посты повторяются в каждом снимке
CLIENT_TIMEOUT = 20         # Telethon: срок на соединение
CONNECT_TIMEOUT = 60        # connect целиком: до трёх попыток по CLIENT_TIMEOUT
REQUEST_TIMEOUT = 30        # один запрос
POSTS_TIMEOUT = 60          # перебор постов за POSTS_DAYS суток: несколько GetHistory
BUDGET = {"count": 80, "stats": 240}   # секунд на всю сеть; срок задания у раннера больше (socialdash/jobs.py)
FLOOD_SLEEP = 5             # FloodWait до 5 с переждать: иначе короткий флуд — отказ на весь час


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
    """Наш отказ с безопасным текстом (имя поля, текст StatsGraphError) — его можно печатать."""


def tg_error(e) -> str:
    """Текст ошибки для errors/stderr: тип и секунды FloodWait, текст исключения Telethon не берём."""
    if isinstance(e, Reported):
        return str(e)[:200]
    if isinstance(e, sqlite3.OperationalError) and "locked" in str(e):
        return SESSION_LOCKED
    seconds = getattr(e, "seconds", None)
    return scrub_error(e) + (f" (подождать {seconds} с)" if seconds else "")


def _int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _num(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def load_creds(path: str) -> tuple[int, str]:
    """Файл ключей -> (api_id, api_hash). Текст отказа не цитирует содержимое файла и называет
    файл только именем. Файл читается байтами: json сам узнаёт UTF-8 с BOM и без, UTF-16 и
    UTF-32 — так пишут Блокнот и PowerShell 5.1."""
    try:
        with open(path, "rb") as fh:
            creds = json.load(fh)
    except FileNotFoundError:
        raise Reported(f"нет файла ключей {os.path.basename(path)}") from None
    except (OSError, ValueError) as e:      # ValueError — не JSON или не Юникод
        raise Reported(f"файл ключей не прочитан: {type(e).__name__}") from None
    if not isinstance(creds, dict):
        raise Reported(CREDS_FORMAT)
    api_id, api_hash = creds.get("api_id"), creds.get("api_hash")
    if isinstance(api_id, str) and api_id.strip().isascii() and api_id.strip().isdecimal():
        api_id = int(api_id)                # число с my.telegram.org часто копируют в кавычках
    if _int(api_id) is None or api_id <= 0 or not isinstance(api_hash, str) or not api_hash.strip():
        raise Reported(CREDS_FORMAT)
    return api_id, api_hash.strip()


def parse_graph(raw: str) -> dict[str, dict[str, float]]:
    """StatsGraph.json.data (формат Telegram charts) -> {имя серии: {UTC-дата x/1000: значение}}.

    Имя серии — из names (нет — ключ столбца); null-точки пропускаются. Нет столбца x -> ValueError.
    """
    obj = json.loads(raw)
    columns = [col for col in obj.get("columns") or [] if isinstance(col, list) and col]
    names = obj.get("names") or {}
    xs = next((col[1:] for col in columns if col[0] == "x"), None)
    if xs is None:
        raise ValueError("в графике нет столбца x")
    days = [datetime.fromtimestamp(x / 1000, timezone.utc).strftime("%Y-%m-%d") for x in xs]
    return {names.get(col[0], col[0]): {day: value for day, value in zip(days, col[1:]) if _num(value) is not None}
            for col in columns if col[0] != "x"}


def post_row(m) -> dict:
    """Message -> строка поста до склейки альбомов; служебное (MessageService) помечено service.

    Поля через getattr: у служебного сообщения части полей может не быть.
    """
    results = getattr(getattr(m, "reactions", None), "results", None) or []
    return {"id": m.id, "grouped_id": getattr(m, "grouped_id", None), "date": m.date.isoformat(),
            "views": getattr(m, "views", None), "forwards": getattr(m, "forwards", None),
            "reactions": sum(_int(getattr(r, "count", None)) or 0 for r in results),
            "text": (getattr(m, "message", None) or "").strip()[:TEXT_MAX],
            "service": getattr(m, "action", None) is not None}


def _max(values):
    values = [v for v in values if _num(v) is not None]
    return max(values) if values else None


def collapse_albums(rows: list[dict]) -> list[dict]:
    """Служебные выкинуть, альбом (общий grouped_id) — одна публикация, по возрастанию id.

    id и date — первого кадра; views/forwards/reactions — max по кадрам (одна публикация,
    а не сумма); text — первый непустой. В строках остаются только POST_KEYS.
    """
    groups: dict[tuple, list[dict]] = {}
    for row in rows:
        if row.get("service"):
            continue
        key = ("album", row["grouped_id"]) if row.get("grouped_id") else ("post", row["id"])
        groups.setdefault(key, []).append(row)
    posts = []
    for children in groups.values():
        children = sorted(children, key=lambda r: r["id"])
        first = children[0]
        posts.append({
            "id": first["id"],
            "date": first.get("date"),
            "views": _max(r.get("views") for r in children),
            "forwards": _max(r.get("forwards") for r in children),
            "reactions": _max(r.get("reactions") for r in children),
            "text": next((t for r in children if (t := (r.get("text") or "").strip())), ""),
        })
    return sorted(posts, key=lambda p: p["id"])


class Budget:
    """Общий срок на работу с сетью: вызов ждёт не дольше cap (по умолчанию REQUEST_TIMEOUT,
    читается при вызове) и не дольше остатка срока."""

    def __init__(self, seconds: float):
        self.end = time.monotonic() + seconds

    async def __call__(self, aw, cap: float | None = None):
        left = min(REQUEST_TIMEOUT if cap is None else cap, self.end - time.monotonic())
        if left <= 0:
            if asyncio.iscoroutine(aw):
                aw.close()          # не запущена — закрыть, чтобы не было «never awaited»
            raise TimeoutError
        return await asyncio.wait_for(aw, left)


def stats_caller(client, errors, budget: Budget):
    """Вызов запроса статистики в срок budget.

    Статистика канала может жить в другом DC: тогда Telegram отвечает
    StatsMigrateError, и запрос, а за ним все следующие (LoadAsyncGraph), идут через
    exported sender этого DC. Это приватный API Telethon (так же делает его
    client.get_stats), поэтому версия Telethon в requirements.txt закреплена.
    """
    dc = None

    async def invoke(request):
        nonlocal dc
        if dc is None:
            try:
                return await client(request)
            except errors.StatsMigrateError as e:
                dc = e.dc
        sender = await client._borrow_exported_sender(dc)
        try:
            return await client._call(sender, request)
        finally:
            await client._return_exported_sender(sender)

    async def call(request):
        return await budget(invoke(request))

    return call


async def load_graph(call, tl, graph, field: str) -> dict:
    """Поле BroadcastStats -> parse_graph; асинхронный график догружается LoadAsyncGraphRequest."""
    if graph is None:
        raise Reported(f"нет поля {field}")
    if isinstance(graph, tl.types.StatsGraphAsync):
        graph = await call(tl.functions.stats.LoadAsyncGraphRequest(graph.token))
    if isinstance(graph, tl.types.StatsGraphError):
        raise Reported(f"StatsGraphError: {graph.error}")
    if not isinstance(graph, tl.types.StatsGraph):
        raise Reported(f"{field}: неожиданный тип {type(graph).__name__}")
    return parse_graph(graph.json.data)


def views_per_post(stats) -> dict:
    """StatsAbsValueAndPrev охвата поста -> {"current", "previous"}; нет чисел -> Reported."""
    vpp = getattr(stats, "views_per_post", None)
    current, previous = _num(getattr(vpp, "current", None)), _num(getattr(vpp, "previous", None))
    if current is None or previous is None:
        raise Reported("нет поля views_per_post")
    return {"current": current, "previous": previous}


async def resolve(client, budget: Budget, channel: str):
    """Имя канала -> input entity; такого канала нет -> Reported с подсказкой, где поправить имя."""
    try:
        return await budget(client.get_input_entity(channel))
    except Exception as e:
        # ValueError — Telethon не нашёл сущность; Username*Error — Telegram не знает такого имени
        if isinstance(e, ValueError) or type(e).__name__ in ("UsernameNotOccupiedError", "UsernameInvalidError"):
            raise Reported(f"канал «{channel[:64]}» не найден — проверьте sources.telegram.channel") from None
        raise


async def fetch_posts(client, channel, now: datetime) -> list[dict]:
    """Посты за POSTS_DAYS суток (новые первыми, перебор встаёт на первом старше окна), склеенные."""
    cutoff = now - timedelta(days=POSTS_DAYS)
    rows = []
    async for m in client.iter_messages(channel):
        if m.date < cutoff:
            break
        rows.append(post_row(m))
    return collapse_albums(rows)


async def collect_count(client, tl, budget: Budget, channel: str) -> tuple[dict, dict]:
    entity = await resolve(client, budget, channel)
    full = await budget(client(tl.functions.channels.GetFullChannelRequest(entity)))
    count = _int(getattr(getattr(full, "full_chat", None), "participants_count", None))
    if count is None:
        raise Reported("нет поля full_chat.participants_count")
    return {"participants": count}, {}


async def collect_stats(client, tl, budget: Budget, channel: str, now: datetime) -> tuple[dict, dict]:
    entity = await resolve(client, budget, channel)
    full = await budget(client(tl.functions.channels.GetFullChannelRequest(entity)))
    data: dict = {"graphs": {name: None for name in GRAPHS}, "views_per_post": None, "posts": None}
    errors: dict = {}
    # флаг ставит сам Telegram; нет поля (не канал) — пусть ответит GetBroadcastStats
    if getattr(getattr(full, "full_chat", None), "can_view_stats", None) is False:
        errors["stats"] = STATS_UNAVAILABLE
    else:
        call = stats_caller(client, tl.errors, budget)
        stats = await call(tl.functions.stats.GetBroadcastStatsRequest(entity, dark=True))   # сбой -> exit 1
        for name, field in GRAPHS.items():
            try:
                data["graphs"][name] = await load_graph(call, tl, getattr(stats, field, None), field)
            except Exception as e:
                errors[name] = tg_error(e)
        try:
            data["views_per_post"] = views_per_post(stats)
        except Exception as e:
            errors["views_per_post"] = tg_error(e)
    try:
        data["posts"] = await budget(fetch_posts(client, entity, now), cap=POSTS_TIMEOUT)
    except Exception as e:
        errors["posts"] = tg_error(e)
    return data, errors


async def run(mode: str, client, tl, channel: str) -> int:
    """Один прогон на открытом клиенте; сессия закрывается всегда."""
    budget = Budget(BUDGET[mode])
    try:
        await budget(client.connect(), cap=CONNECT_TIMEOUT)
        if not await budget(client.is_user_authorized()):
            print(NOT_AUTHORIZED, file=sys.stderr)
            return 1
        if mode == "count":
            data, errors = await collect_count(client, tl, budget, channel)
        else:
            data, errors = await collect_stats(client, tl, budget, channel, datetime.now(timezone.utc))
    except Exception as e:
        print(f"{mode}: {tg_error(e)}", file=sys.stderr)
        return 1
    finally:
        await client.disconnect()
    emit(SOURCES[mode], data, errors)
    return 0


def session_file(session: str) -> str:
    """Путь, который откроет Telethon: он дописывает .session, если его нет."""
    return session if session.endswith(SESSION_EXT) else session + SESSION_EXT


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Аргументы; без обязательного флага или с пустым именем канала -> SystemExit(2) и usage в stderr."""
    p = argparse.ArgumentParser(prog="telegram.py", description="Сборщик Telegram-канала для дашборда")
    p.add_argument("mode", choices=tuple(SOURCES), help="count — подписчики; stats — статистика и посты")
    p.add_argument("--creds", required=True, help='JSON-файл {"api_id": …, "api_hash": …} с my.telegram.org')
    p.add_argument("--session", required=True, help="файл сессии без расширения .session (создаёт tg_login.py)")
    p.add_argument("--channel", required=True, help="публичное имя канала")
    args = p.parse_args(argv)
    args.channel = args.channel.strip()
    if not args.channel:
        p.error("--channel: пустое имя канала")
    return args


def _utf8_output() -> None:
    """Русский текст в перенаправленный вывод Windows: без этого кодовая страница роняет print."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    _utf8_output()
    try:
        args = parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as e:          # argparse уже напечатал usage в stderr
        return e.code if isinstance(e.code, int) else 2
    try:
        api_id, api_hash = load_creds(args.creds)
    except Reported as e:
        print(f"creds: {e}", file=sys.stderr)
        return 1
    path = session_file(args.session)
    name = os.path.basename(path)    # в ошибке — только имя: путь целиком показал бы имя пользователя ОС
    if not os.path.isfile(path):     # иначе Telethon молча создаст пустую сессию без входа
        print(f"нет файла сессии {name} — сначала войдите: {LOGIN_HINT}", file=sys.stderr)
        return 1
    try:
        import telethon as tl        # здесь, а не наверху: тесты грузят модуль без telethon
    except ImportError:
        print(NO_TELETHON, file=sys.stderr)
        return 1
    try:
        client = tl.TelegramClient(args.session, api_id, api_hash, receive_updates=False,
                                   timeout=CLIENT_TIMEOUT, request_retries=2, connection_retries=2,
                                   flood_sleep_threshold=FLOOD_SLEEP)
    except Exception as e:           # сессия открывается сразу: занята другим процессом или испорчена
        print(f"сессия {name}: {tg_error(e)}", file=sys.stderr)
        return 1
    return asyncio.run(run(args.mode, client, tl, args.channel))


if __name__ == "__main__":
    sys.exit(main())
