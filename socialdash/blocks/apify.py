"""Apify: сколько потрачено из месячного лимита аккаунта — раздел «Лимит Apify».

Apify — не площадка, а платный скрейпер, на котором работает LinkedIn: раздел есть, только когда
LinkedIn включён (render.py). Его нет в order и colors, в «аудитории всего» и фильтре площадок.

Снимок `apify` (collectors/apify.py, каждый час): data.main — used_usd, limit_usd и границы цикла
биллинга. Строка аккаунта в разделе:
- share — доля лимита; лимит не больше нуля -> None;
- resets_on — дата конца цикла по своим суткам: цикл идёт не по календарному месяцу;
- warn — текст предупреждения, когда потрачено от WARN_SHARE лимита; иначе None.

Строка есть всегда, пока есть снимок: части нет или в ней нет чисел — строка с error, причина
отказа — в строке здоровья (partial), на странице — «нет данных».
"""
from ..ctx import Ctx
from ..timeutil import local_date
from . import num, parse_time

KEY = "apify"
ACCOUNT, TITLE = "main", "Apify"
NO_SNAPSHOT = "нет снимка apify"
NO_NUMBERS = "в снимке нет суммы или лимита"
NOT_READ = "последний снимок расход не прочитал"
WARN_SHARE = 0.8


def _warn(share: float | None) -> str | None:
    if share is not None and share >= WARN_SHARE:
        return f"потрачено больше {round(WARN_SHARE * 100)} % лимита"
    return None


def _account(part: dict) -> dict:
    """Строка аккаунта; в части снимка нет чисел -> строка с error."""
    used, limit = num(part.get("used_usd")), num(part.get("limit_usd"))
    if used is None or limit is None:
        return {"key": ACCOUNT, "title": TITLE, "error": NO_NUMBERS}
    end = parse_time(part.get("cycle_end"))
    share = round(used / limit, 4) if limit > 0 else None
    return {
        "key": ACCOUNT,
        "title": TITLE,
        "used_usd": round(used, 4),
        "limit_usd": limit,
        "share": share,
        "resets_on": local_date(end) if end else None,
        "warn": _warn(share),
    }


def section(ctx: Ctx) -> dict:
    """Раздел data.json: {"accounts": [строка аккаунта], "captured_at"}; снимка нет -> плитка {"error": ...}."""
    snap = ctx.latest(KEY)
    if snap is None:
        return {"error": NO_SNAPSHOT}
    part = snap["data"].get(ACCOUNT)
    row = _account(part) if isinstance(part, dict) else {"key": ACCOUNT, "title": TITLE, "error": NOT_READ}
    captured = parse_time(snap.get("captured_at"))
    return {"accounts": [row], "captured_at": captured.isoformat(timespec="seconds") if captured else None}
