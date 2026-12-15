"""Apify: how much of the account's monthly limit is spent; the "Apify limit" section.

Apify is not a platform but the paid scraper LinkedIn runs on: the section exists only while LinkedIn
is enabled (render.py). It is not in order and colors, the "total audience" or the platform filter.

Snapshot `apify` (collectors/apify.py, every hour): data.main holds used_usd, limit_usd and the
billing cycle bounds. The account row of the section:
- share: the share of the limit; a limit of zero or less -> None;
- resets_on: the cycle end date in local days: the cycle is not a calendar month;
- warn: the warning text once WARN_SHARE of the limit is spent; otherwise None.

The row is always there while there is a snapshot: no part, or no numbers in it -> a row with error;
the reason for the failure is in the health row (partial), and the page says "no data".
"""
from ..ctx import Ctx
from ..i18n import N_, number, t
from ..timeutil import local_date
from . import num, parse_time

KEY = "apify"
ACCOUNT, TITLE = "main", "Apify"
NO_SNAPSHOT = N_("no apify snapshot")
NO_NUMBERS = N_("the snapshot has no amount or limit")
NOT_READ = N_("the last snapshot did not read the usage")
WARN_SHARE = 0.8


def _warn(share: float | None) -> str | None:
    if share is not None and share >= WARN_SHARE:
        return t("over {percent}% of the limit spent", percent=number(round(WARN_SHARE * 100)))
    return None


def _account(part: dict) -> dict:
    """The account row; no numbers in the snapshot part -> a row with error."""
    used, limit = num(part.get("used_usd")), num(part.get("limit_usd"))
    if used is None or limit is None:
        return {"key": ACCOUNT, "title": TITLE, "error": t(NO_NUMBERS)}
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
    """The data.json section: {"accounts": [account row], "captured_at"}; no snapshot -> tile {"error": ...}."""
    snap = ctx.latest(KEY)
    if snap is None:
        return {"error": t(NO_SNAPSHOT)}
    part = snap["data"].get(ACCOUNT)
    row = _account(part) if isinstance(part, dict) else {"key": ACCOUNT, "title": TITLE, "error": t(NOT_READ)}
    captured = parse_time(snap.get("captured_at"))
    return {"accounts": [row], "captured_at": captured.isoformat(timespec="seconds") if captured else None}
