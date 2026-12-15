"""Раздел «Сайт» (Google Analytics 4): снимок `ga4` раз в сутки, свой план site около полудня своих суток.

Сайт — не площадка: его нет в order и colors, в «аудитории всего» и в выходе контента.

Настройки [sources.site] (ctx.settings("site")) — все необязательные для самого раздела:
- url — адрес сайта: подпись в шапке и ссылки на страницы. Без схемы считается https. Нет или не
  разобрать — раздел без хоста и ссылок. Ссылки — только https: других страница всё равно не откроет;
- event_labels — {имя события: подпись плитки}; событие без подписи выходит плиткой со своим именем;
- timezone — каким должен быть пояс ресурса GA4 (имя IANA, например Europe/Berlin). Задан — сверяется с
  metadata.timeZone снимка, разошлись — заметка: сутки отчёта GA4 не совпадают с сутками дашборда. Не
  задан — сверки нет: сопоставить имя пояса со смещением utc_offset_hours без tzdata нельзя, а в Windows
  её нет.

Снимок (collectors/ga4.py), каждая часть сборщика — в своём try, упавшей нет в data (текст — в errors):
- data.end — вчера по своим суткам на момент прогона (около полудня суточная обработка GA4 уже прошла;
  поздние правки GA4 поправит склейка daily следующих снимков);
- data.windows — итоги окон WINDOWS по end и таких же прошлых окон (cur/prev). Посетители там
  уникальные за окно, а не сумма дней; счётчики событий (data.events) — внутри окон;
- data.sources / data.pages — топ-10 источников (source / medium) и страниц (pagePath) за окно;
- data.daily — каждый день [end − days + 1, end] (по умолчанию 95 суток); дня без строки в ответе GA4 — нули;
- data.first_day — самый ранний день, за который GA4 вернул хоть одну строку (сборщик смотрит не меньше
  210 суток назад); null — строк нет вовсе.

Все окна, 90 тоже, GA4 отдаёт сразу, с первого снимка: история не копится, а запрашивается (90 суток окна и
ещё 90 прошлого — это GA4 разрешает). Чего GA4 дать не может:
- окно у ресурса моложе окна: окно начато раньше first_day — за его первые дни тега ещё не было, итог окна
  вышел бы за меньший срок под подписью полного окна. Тогда у всех плиток окна value, prev и change — None
  (на странице «—») и подсказка «данные в GA4 с ДД.ММ — окно длиннее»; источники и страницы окна — None
  (их сессии и просмотры — тоже за меньший срок); заметка называет такие окна и части. Каждая часть
  проверяется по end своего снимка: часть из прошлого снимка (≤ 48 ч) считана по окну на сутки раньше и
  бывает неполной, когда то же окно плиток уже полное. Дни ряда раньше first_day — None (пропуск на
  линии), а не нули сборщика: тега в те дни не было, ноль не измерен;
- прошлое окно у молодого ресурса: само окно полное, а прошлое начато раньше first_day — за его первые дни
  данных в GA4 нет, сумма занижена, и изменение вышло бы раздутым. Тогда prev и change окна — None и
  заметка, с какого дня данные; число окна (cur) — как есть;
- окно в снимке прежней версии сборщика (до окна 90): на этом окне None, а не исключение, и заметка, что
  оно придёт со следующим снимком; остальные окна того же снимка показываются как есть. Нет first_day
  (снимок прежней версии или упала часть daily) или он null (GA4 не вернул ни одной строки) — проверки
  неполного окна нет: числа, ряды и изменение как в снимке, ничего не угадывается.

windows, sources и pages берутся из последнего снимка, где часть есть; нет — из более раннего, но не
старше 48 ч (blocks.latest_part). Ряды по дням — склейка daily всех снимков, поздний перекрывает: GA4
дорабатывает свежие дни; длина ряда — SPARK_DAYS суток по end, страница режет его по окну. Мусор вместо
объекта или числа (битая строка снимка) пропускается, а не роняет раздел; в data.json идут только
перечисленные поля — лишнее из снимка не проходит.
"""
import math
import re
from urllib.parse import urlsplit

from .. import series
from ..ctx import Ctx
from . import SPARK_DAYS, WINDOWS, _change, captured_at, is_day, latest_part, num, plural, safe_part

TITLE = "Сайт"
SOURCE = "site"               # таблица [sources.site] конфига
KEY = "ga4"
NO_SNAPSHOT = "нет снимка ga4"
TOP = 7                       # строк в списках «откуда пришли» и «популярные страницы»
TEXT_MAX, PATH_MAX, LABEL_MAX = 80, 200, 40
MAX_EVENTS = 10
# Счётчики плиток до «вовлечённости» и после неё; события — отдельными плитками в конце.
HEAD = (("users", "посетители"), ("new_users", "новые"), ("sessions", "сессии"))
TAIL = (("page_views", "просмотры страниц"),)
ENGAGEMENT = ("engagement", "вовлечённость")
EVENT_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,39}")     # имя события GA4: буква, затем буквы, цифры, _


def _listed(items) -> str:
    """Окна или части для подписи: «90», «30 и 90», «7, 30 и 90»; «итоги, источники и страницы»."""
    items = list(items)
    return f"{', '.join(items[:-1])} и {items[-1]}" if len(items) > 1 else items[0]


_PERIODS = _listed(WINDOWS)
# Части сборщика -> слова заметки «не собрались»; текст ошибки в раздел не идёт (он — в здоровье).
PARTS = {"windows": f"итоги за {_PERIODS} дней", "events_windows": f"события за {_PERIODS} дней",
         "sources": "источники", "pages": "страницы", "daily": "посетители по дням", "events_daily": "события по дням"}
# Части раздела по окнам -> слова заметки об окне, начатом раньше first_day (short_cur), в порядке страницы.
CUT_PARTS = (("kpi", "итоги"), ("sources", "источники"), ("pages", "страницы"))
PART_KEY = re.compile(r"[a-z0-9_.]{1,40}")
TZ_NAME = re.compile(r"[A-Za-z0-9_+\-/]{1,64}")
# Хост после IDNA: метки из букв, цифр и дефиса через точку.
HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*")
# Ссылка страницы — только путь от корня из символов URL (RFC 3986 pchar и «/», %XX): не «//хост»,
# без пробелов, управляющих, обратной косой и не-ASCII. Остальное — текст без ссылки.
URL_PATH = re.compile(r"/(?!/)(?:[A-Za-z0-9\-._~!$&'()*+,;=:@/]|%[0-9A-Fa-f]{2})*")


def _n(value) -> int | float | None:
    """Конечное число; bool, NaN, бесконечность (json.loads пропускает NaN) и прочее -> None."""
    v = num(value)
    return v if v is not None and math.isfinite(v) else None


def _finite(value: float | None) -> float | None:
    """Вычисленная доля или изменение; деление на крошечное (субнормальное) число даёт inf -> None:
    Infinity в data.json — невалидный JSON, страница не загрузилась бы целиком."""
    return value if value is not None and math.isfinite(value) else None


def _obj(value) -> dict:
    return value if isinstance(value, dict) else {}


# --- настройки ---

def site_address(settings: dict) -> tuple[str | None, str | None, str | None]:
    """(хост для шапки, ссылка шапки, начало ссылок на страницы) из настройки url.

    «example.com» читается как https://example.com. Не задан, не http(s) или хост не разобрать ->
    (None, None, None). Сайт на http — хост есть, ссылок нет: страница открывает только https.
    Логин и пароль в адресе, query и #фрагмент отбрасываются: хост и ссылки собираются заново."""
    raw = settings.get("url")
    text = raw.strip() if isinstance(raw, str) else ""
    if not text:
        return None, None, None
    if "://" not in text:
        text = "https://" + text
    try:
        parts = urlsplit(text)
        name, port = parts.hostname, parts.port
        ascii_name = name.encode("idna").decode("ascii") if name else ""
    except (ValueError, UnicodeError):
        return None, None, None
    if parts.scheme not in ("http", "https") or not HOST.fullmatch(ascii_name):
        return None, None, None
    suffix = f":{port}" if port else ""
    host = f"{name}{suffix}"
    if parts.scheme != "https":
        return host, None, None
    base = f"https://{ascii_name}{suffix}"
    path = parts.path if URL_PATH.fullmatch(parts.path) else "/"
    return host, base + path, base


def event_labels(settings: dict) -> dict[str, str]:
    """Подписи плиток событий из настройки event_labels {имя: подпись}; не таблица — {}, пустая подпись — мимо."""
    raw = settings.get("event_labels")
    if not isinstance(raw, dict):
        return {}
    return {name: label.strip()[:LABEL_MAX] for name, label in raw.items()
            if isinstance(name, str) and isinstance(label, str) and label.strip()}


def expected_zone(settings: dict) -> str | None:
    """Пояс ресурса GA4 из настройки timezone; не задан или не похож на имя IANA -> None (сверки нет)."""
    zone = settings.get("timezone")
    zone = zone.strip() if isinstance(zone, str) else ""
    return zone if TZ_NAME.fullmatch(zone) else None


# --- снимки ---

def _data(ctx: Ctx) -> list[dict]:
    """data снимков ga4, где это объект, в порядке файла (дописывается по времени)."""
    return [snap["data"] for snap in ctx.snapshots(KEY) if isinstance(snap.get("data"), dict)]


def _end(data: dict | None) -> str | None:
    end = data.get("end") if data else None
    return end if is_day(end) else None


def _metrics(windows, w: str, side: str) -> dict:
    """M окна w (cur или prev); нет или мусор -> {}."""
    return _obj(_obj(_obj(windows).get(w)).get(side))


def _event(m: dict, name: str) -> int | float | None:
    return _n(_obj(m.get("events")).get(name))


def _windows_data(ctx: Ctx) -> dict | None:
    """data снимка с окнами (фолбэк ≤ 48 ч): windows, end и список событий — из одного снимка."""
    return latest_part(ctx, KEY, lambda data: data if isinstance(data.get("windows"), dict) else None)


def _event_names(data: dict | None) -> list[str]:
    """События снимка (data.events); списка нет — ключи events первого окна. Чужие имена — мимо."""
    raw = data.get("events") if data else None
    if not isinstance(raw, list):
        raw = list(_obj(_metrics(data.get("windows") if data else None, WINDOWS[0], "cur").get("events")))
    names: list[str] = []
    for name in raw:
        if isinstance(name, str) and EVENT_NAME.fullmatch(name) and name not in names:
            names.append(name)
    return names[:MAX_EVENTS]


def _count_k(key: str, label: str, value, prev) -> dict:
    """K-счётчик: change = cur / prev − 1 (prev ≤ 0 или неизвестен -> None)."""
    return {"key": key, "label": label, "unit": "count", "value": value, "prev": prev,
            "change": _finite(_change(value, prev)), "hint": None}


def _share(m: dict) -> float | None:
    """Вовлечённость окна: engaged_sessions / sessions; сессий нет или числа неизвестны -> None."""
    engaged, sessions = _n(m.get("engaged_sessions")), _n(m.get("sessions"))
    if engaged is None or sessions is None or sessions <= 0:
        return None
    return _finite(round(engaged / sessions, 4))


def _int_text(n: int | float) -> str:
    return f"{n:,.0f}".replace(",", " ")


def _engagement_k(cur: dict, prev: dict) -> dict:
    """K-доля: change = value − prev в долях (0.05 = +5 п.п.); hint «N из M сессий»."""
    value, before = _share(cur), _share(prev)
    hint = None
    if value is not None:
        engaged, sessions = cur["engaged_sessions"], cur["sessions"]
        hint = f"{_int_text(engaged)} из {_int_text(sessions)} {plural(sessions, 'сессии', 'сессий', 'сессий')}"
    return {"key": ENGAGEMENT[0], "label": ENGAGEMENT[1], "unit": "share", "value": value, "prev": before,
            "change": _finite(round(value - before, 4)) if value is not None and before is not None else None,
            "hint": hint}


def _first_day(ctx: Ctx) -> str | None:
    """С какого дня в GA4 есть данные (data.first_day, фолбэк ≤ 48 ч). День начала данных ресурса от прогона
    к прогону не меняется, поэтому годится и снимок с другим end. Нет ни в одном -> None."""
    return latest_part(ctx, KEY, lambda data: data["first_day"] if is_day(data.get("first_day")) else None)


def short_prev(end: str | None, first: str | None) -> list[str]:
    """Окна WINDOWS, чьё прошлое окно [end − 2w + 1, end − w] начато раньше first_day: за его первые дни
    данных в GA4 нет. end или first неизвестны -> [] (проверить нечем)."""
    if end is None or first is None:
        return []
    return [w for w in WINDOWS if first > series.date_add(end, -(2 * int(w) - 1))]


def short_cur(end: str | None, first: str | None) -> list[str]:
    """Окна WINDOWS, которые сами [end − w + 1, end] начаты раньше first_day: итог такого окна — за меньший
    срок, чем в подписи. end или first неизвестны -> [] (проверить нечем)."""
    if end is None or first is None:
        return []
    return [w for w in WINDOWS if first > series.date_add(end, -(int(w) - 1))]


def _cut_hint(first: str) -> str:
    """Подсказка плитки окна, начатого раньше first_day (short_cur)."""
    return f"данные в GA4 с {_dm(first)} — окно длиннее"


def _kpi(data: dict | None, names: list[str], labels: dict[str, str], w: str,
         short: bool = False, cut: str | None = None) -> list[dict] | None:
    """Плитки окна w: посетители, новые, сессии, вовлечённость, просмотры страниц, затем события.
    Окон нет — те же плитки с None: страница пишет «—», а не 0. Окна w нет в снимке, где остальные окна
    есть (снят прежней версией сборщика, до окна 90), -> None: итогов за это окно в снимке не было вовсе.
    short — прошлое окно неполное (short_prev): prev и change всех плиток окна — None, а не раздутый рост.
    cut — подсказка окна, начатого раньше first_day (short_cur): value, prev и change всех плиток — None, а
    не итог за меньший срок; у каждой плитки подсказка cut."""
    windows = data.get("windows") if data else None
    if isinstance(windows, dict) and w not in windows:
        return None
    if cut:
        windows = None
    cur, prev = _metrics(windows, w, "cur"), {} if short else _metrics(windows, w, "prev")
    out = [_count_k(key, label, _n(cur.get(key)), _n(prev.get(key))) for key, label in HEAD]
    out.append(_engagement_k(cur, prev))
    out += [_count_k(key, label, _n(cur.get(key)), _n(prev.get(key))) for key, label in TAIL]
    out += [_count_k(f"event:{name}", labels.get(name, name), _event(cur, name), _event(prev, name))
            for name in names]
    if cut:
        for tile in out:
            tile["hint"] = cut
    return out


def daily(ctx: Ctx, field: str) -> dict[str, float]:
    """Дневной ряд поля (users, sessions, …) — daily всех снимков, поздний перекрывает. Не дата, строка
    не объект или значение не число — мимо: такой день у раннего снимка остаётся."""
    out: dict[str, float] = {}
    for data in _data(ctx):
        for day, row in _obj(data.get("daily")).items():
            if is_day(day) and isinstance(row, dict) and (value := _n(row.get(field))) is not None:
                out[day] = value
    return out


def _series(ctx: Ctx, end: str | None, first: str | None = None) -> dict[str, list]:
    """Посетители и сессии за SPARK_DAYS суток по end (страница режет ряд по окну); end неизвестен — по
    последнему дню склейки. Дня нет ни в одном снимке -> None: разрыв линии, а не ноль. День раньше first
    (first_day) -> None, хотя сборщик положил туда нули: тега GA4 в тот день не было, ноль не измерен.
    first неизвестен — дни как в снимках."""
    users, sessions = daily(ctx, "users"), daily(ctx, "sessions")
    if end is None:
        known = set(users) | set(sessions)
        end = max(known) if known else None
    days = series.date_range(end, SPARK_DAYS) if end else []

    def value(row: dict[str, float], day: str) -> float | None:
        return None if first is not None and day < first else row.get(day)

    return {"users": [[d, value(users, d)] for d in days], "sessions": [[d, value(sessions, d)] for d in days]}


def _text(value) -> str:
    text = value.strip() if isinstance(value, str) else ""
    return text[:TEXT_MAX] or "(not set)"


def _sources(data: dict | None, win: dict | None, w: str) -> list[dict] | None:
    """Топ-7 источников окна w: «source / medium», сессии, доля от сессий окна. Знаменатель — окна того же
    снимка; их нет — окна плиток (win), но только с тем же end: окно на сутки старше дало бы долю за
    другие дни, вплоть до > 100 %. Иначе доля неизвестна. Части нет ни в одном снимке за 48 ч -> None."""
    rows = _obj(data.get("sources")).get(w) if data else None
    if not isinstance(rows, list):
        return None
    windows = data.get("windows")
    if not isinstance(windows, dict):
        same_end = win is not None and _end(win) is not None and _end(win) == _end(data)
        windows = win.get("windows") if same_end else None
    total = _n(_metrics(windows, w, "cur").get("sessions"))
    out = []
    for row in rows:
        if not isinstance(row, dict) or (sessions := _n(row.get("sessions"))) is None:
            continue
        share = _finite(round(sessions / total, 4)) if total is not None and total > 0 else None
        out.append({"label": f"{_text(row.get('source'))} / {_text(row.get('medium'))}", "sessions": sessions,
                    "share": share})
    return sorted(out, key=lambda r: r["sessions"], reverse=True)[:TOP]


def page_url(base: str | None, path) -> str | None:
    """Ссылка на страницу сайта: base (https://хост) + pagePath. Адреса сайта нет, путь не от корня,
    «//хост» или с не-URL символами -> None."""
    if not base or not isinstance(path, str) or not URL_PATH.fullmatch(path):
        return None
    return base + path


def _pages(data: dict | None, base: str | None, w: str) -> list[dict] | None:
    """Топ-7 страниц окна w по просмотрам: путь, ссылка (только безопасный путь), просмотры, посетители."""
    rows = _obj(data.get("pages")).get(w) if data else None
    if not isinstance(rows, list):
        return None
    out = []
    for row in rows:
        if not isinstance(row, dict) or (views := _n(row.get("views"))) is None:
            continue
        path = row.get("path")
        if not isinstance(path, str) or not path:
            continue
        path = path[:PATH_MAX]
        out.append({"path": path, "url": page_url(base, path), "views": views, "users": _n(row.get("users"))})
    return sorted(out, key=lambda r: r["views"], reverse=True)[:TOP]


def old_windows(*parts: tuple[dict | None, str]) -> list[str]:
    """Окна WINDOWS, которых нет в части снимка (data, ключ части), хотя сама часть есть: снимок снят прежней
    версией сборщика, когда окон было меньше. Упавшей части здесь нет — о ней заметка «не собрались»."""
    out = []
    for w in WINDOWS:
        for data, key in parts:
            part = data.get(key) if data else None
            if isinstance(part, dict) and w not in part:
                out.append(w)
                break
    return out


def _dm(day: str) -> str:
    """YYYY-MM-DD -> ДД.ММ, как даты под линиями страницы."""
    return f"{day[8:10]}.{day[5:7]}"


def _notes(latest: dict, errors, expected: str | None, old: list[str] | None = None,
           short: list[str] | None = None, first: str | None = None,
           cut: dict[str, list[str]] | None = None) -> list[str]:
    """Пояс ресурса GA4 не тот, что в настройке timezone, — сутки отчёта сдвинуты (настройки нет — сверки
    нет); упавшие части последнего снимка — без текста ошибки (он виден в строке здоровья); окна old, которых
    нет в снимке прежней версии сборщика; окна, которые сами начаты раньше first — первого дня данных GA4, —
    по частям cut {часть CUT_PARTS: окна}, окна с одними и теми же частями — одной заметкой; окна short, где
    раньше first начато только прошлое окно плиток (у окон cut["kpi"] изменения нет и так)."""
    notes = []
    zone = latest.get("time_zone")
    if expected and isinstance(zone, str) and zone != expected:
        shown = zone if TZ_NAME.fullmatch(zone) else "другой"
        notes.append(f"часовой пояс ресурса GA4 — {shown}, а ожидался {expected} (настройка timezone): "
                     f"сутки отчёта не совпадают с сутками дашборда")
    failed = [PARTS.get(part, part) for part, text in _obj(errors).items()
              if isinstance(part, str) and text and (part in PARTS or PART_KEY.fullmatch(part))]
    if failed:
        notes.append(f"в последнем снимке не собрались: {', '.join(failed)} — где можно, взят прошлый снимок "
                     f"(не старше 48 ч)")
    old, cut = old or [], cut or {}
    if old:
        one = len(old) == 1
        notes.append(f"за {_listed(old)} дней данных пока нет: снимок ga4 снят прежней версией сборщика, без "
                     f"{'этого окна — оно придёт' if one else 'этих окон — они придут'} со следующим снимком")
    groups: list[tuple[list[str], list[str]]] = []          # (части, окна); окна old — уже в заметке выше
    for w in WINDOWS if first else []:
        parts = [label for part, label in CUT_PARTS if w in cut.get(part, [])]
        if not parts or w in old:
            continue
        if groups and groups[-1][0] == parts:
            groups[-1][1].append(w)
        else:
            groups.append((parts, [w]))
    for parts, windows in groups:
        notes.append(f"{_listed(parts)} за {_listed(windows)} дней — нет: данные в GA4 начинаются {_dm(first)}, "
                     f"{'окно длиннее' if len(windows) == 1 else 'окна длиннее'}")
    short = [w for w in short or [] if w not in old and w not in cut.get("kpi", [])]
    if short and first:
        one = len(short) == 1
        notes.append(f"изменение за {_listed(short)} дней — нет: данные в GA4 начинаются {_dm(first)}, "
                     f"{'прошлое окно неполное' if one else 'прошлые окна неполные'}")
    return notes


def section(ctx: Ctx) -> dict:
    """Раздел «Сайт» (контракт data.site): шапка, плитки по окнам, ряды SPARK_DAYS суток, источники, страницы,
    свежесть, заметки. Ни одного снимка ga4 с data-объектом -> плитка {"error"}. Второстепенные части —
    через safe_part: сбой одной не делает плитку ошибки из всего раздела."""
    snap = ctx.latest(KEY)
    if snap is None:
        return {"error": NO_SNAPSHOT}
    latest = snap["data"]
    settings = ctx.settings(SOURCE)
    host, url, base = safe_part(site_address, settings) or (None, None, None)
    labels = safe_part(event_labels, settings) or {}
    win = safe_part(_windows_data, ctx)
    end = _end(win) if win is not None else _end(latest)
    names = _event_names(win if win is not None else latest)
    src = safe_part(latest_part, ctx, KEY, lambda data: data if isinstance(data.get("sources"), dict) else None)
    pages = safe_part(latest_part, ctx, KEY, lambda data: data if isinstance(data.get("pages"), dict) else None)
    # неполное прошлое окно — только по end снимка с окнами: с ним считались cur и prev
    first = safe_part(_first_day, ctx)
    short = safe_part(short_prev, _end(win) if win is not None else None, first) or []
    # окно, начатое раньше first_day, — у каждой части по end её снимка: часть из прошлого снимка считана по
    # окну на сутки раньше и бывает неполной, когда то же окно плиток уже полное
    cut = {part: safe_part(short_cur, _end(data), first) or []
           for part, data in (("kpi", win), ("sources", src), ("pages", pages))}
    hint = safe_part(_cut_hint, first) if cut["kpi"] else None
    return {
        "title": TITLE,
        "host": host,
        "url": url,
        "end": end,
        "kpi": {w: safe_part(_kpi, win, names, labels, w, w in short, hint if w in cut["kpi"] else None)
                for w in WINDOWS},
        "series": safe_part(_series, ctx, end, first) or {"users": [], "sessions": []},
        "sources": {w: None if w in cut["sources"] else safe_part(_sources, src, win, w) for w in WINDOWS},
        "pages": {w: None if w in cut["pages"] else safe_part(_pages, pages, base, w) for w in WINDOWS},
        "captured_at": safe_part(captured_at, ctx, KEY),
        "notes": safe_part(_notes, latest, snap.get("errors"), safe_part(expected_zone, settings),
                           safe_part(old_windows, (win, "windows"), (src, "sources"), (pages, "pages")),
                           short, first, cut) or [],
    }
