"""Здоровье источников: возраст последнего снимка, порог, ошибка, срок токена, частичные отказы.

Строка — на каждое задание включённых источников и своих метрик (socialdash/jobs.py, enabled):
подпись и порог «устарело» берутся оттуда же, откуда раннер берёт, что запускать. У метрики
подпись — её заголовок, порог — 26 ч и при плане hourly: сбой одного прогона не красит строку.

partial — errors последнего снимка источника ({часть: текст ≤ 120}; нет — null): одна метрика
не пришла, а снимок годен. Статус от них не меняется — он по возрасту снимка.

last_error — ошибка последнего прогона из status.json. Снимков ещё нет, а прогон не жаловался (задание
не запускалось) — чего ему не хватает для запуска: настройки или файла ключей (jobs.blocker; файлы
секретов только проверяются на наличие). Так строка «нет снимка» сразу говорит, что сделать.

Каждая строка собирается отдельно: кривая метка времени в одном источнике даёт этой строке
status missing и причину в last_error, а не роняет весь блок — иначе health.json не обновится
и все источники разом будут выглядеть замершими.
"""
import json
import sys
import traceback
from datetime import date, datetime

from ..ctx import Ctx
from ..timeutil import local_date, parse_ts
from .. import jobs
from . import earliest_time

PARTIAL_MAX = 120      # символов текста частичного отказа в строке здоровья

# Где в data последнего снимка источника лежат ISO-сроки его токена (путь по вложенным полям). Сроков
# несколько — токен умирает по самому раннему: у Instagram сам токен (expires_at, пользовательский —
# около 60 суток; null — бессрочный) и доступ к данным (data_access_expires_at, около 90 суток).
TOKEN_EXPIRY: dict[str, tuple[tuple[str, ...], ...]] = {
    "instagram-daily": (("token", "expires_at"), ("token", "data_access_expires_at")),
    "threads": (("token_expires_at",),),
}

def _status(ctx: Ctx) -> dict:
    """data_dir/status.json от run.py; нет файла или он битый -> {}."""
    try:
        status = json.loads((ctx.data_dir / "status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return status if isinstance(status, dict) else {}


def _captured_at(ctx: Ctx, key: str) -> str | None:
    snap = ctx.latest(key)
    return snap.get("captured_at") if snap else None


def _field(data, path: tuple[str, ...]):
    """Значение по пути вложенных полей; на пути не словарь -> None."""
    for part in path:
        data = data.get(part) if isinstance(data, dict) else None
    return data


def _token_days_left(ctx: Ctx, key: str) -> int | None:
    """Календарных своих суток до самого раннего из сроков токена (TOKEN_EXPIRY); ни одного разборчивого
    срока -> None."""
    if key not in TOKEN_EXPIRY:
        return None
    snap = ctx.latest(key)
    data = snap["data"] if snap else None
    expires = earliest_time(*(_field(data, path) for path in TOKEN_EXPIRY[key]))
    if expires is None:
        return None
    return (date.fromisoformat(local_date(expires)) - date.fromisoformat(ctx.today)).days


def _partial(ctx: Ctx, key: str) -> dict | None:
    """{часть: текст ≤ PARTIAL_MAX} из errors последнего снимка key; нет снимка, errors пуст
    или не объект -> None."""
    snap = ctx.latest(key)
    errors = snap.get("errors") if snap else None
    if not isinstance(errors, dict):
        return None
    partial = {str(part): text[:PARTIAL_MAX] for part, text in errors.items() if isinstance(text, str) and text}
    return partial or None


def _parse_captured(raw) -> datetime | None:
    """Метка последнего снимка -> aware UTC; метки нет -> None («снимков нет»).
    Не строка или не разобрать -> исключение: строка станет missing с причиной, а не молча."""
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        raise TypeError("метка снимка не строка")
    return parse_ts(raw)


def _row(ctx: Ctx, status: dict, job: jobs.Job) -> dict:
    key = job.key
    captured = _parse_captured(_captured_at(ctx, key))
    age_h = round((ctx.now - captured).total_seconds() / 3600, 1) if captured else None
    entry = status.get(key)
    last_error = entry.get("last_error") if isinstance(entry, dict) else None
    if age_h is None and not last_error:
        # снимков нет и прогон ещё не жаловался: чего не хватает для запуска (настройки, файла ключей) —
        # тот же текст, что раннер запишет в status.json; файлы секретов только проверяются на наличие
        last_error = jobs.blocker(job, ctx.config)
    return {
        "key": key,
        "title": job.title,
        "captured_at": captured.isoformat(timespec="seconds") if captured else None,
        "age_h": age_h,
        "threshold_h": job.stale_h,
        "status": "missing" if age_h is None else "ok" if age_h <= job.stale_h else "stale",
        "last_error": last_error,
        "token_days_left": _token_days_left(ctx, key),
        "partial": _partial(ctx, key),
    }


def _broken_row(key: str, title: str, threshold_h: int, e: Exception) -> dict:
    """Строка источника, которую не удалось собрать: missing, в last_error — только тип
    исключения (текст может цитировать саму метку)."""
    return {
        "key": key,
        "title": title,
        "captured_at": None,
        "age_h": None,
        "threshold_h": threshold_h,
        "status": "missing",
        "last_error": f"не разобрать снимок: {type(e).__name__}",
        "token_days_left": None,
        "partial": None,
    }


def rows(ctx: Ctx) -> list[dict]:
    """HealthRow на каждое задание jobs.enabled (площадки, затем свои метрики), в их порядке; сбой
    строки — только эта строка."""
    status = _status(ctx)
    out = []
    for job in jobs.enabled(ctx.config):
        try:
            out.append(_row(ctx, status, job))
        except Exception as e:
            traceback.print_exc(file=sys.stderr)
            out.append(_broken_row(job.key, job.title, job.stale_h, e))
    return out
