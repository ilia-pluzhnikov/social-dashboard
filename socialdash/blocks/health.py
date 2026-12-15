"""Source health: the age of the last snapshot, the threshold, the error, the token expiry, partial failures.

One row for every job of the enabled sources and custom metrics (socialdash/jobs.py, enabled): the label
and the "stale" threshold come from the same list the runner takes its jobs from. A metric's label is
its title, and its threshold is 26 h even on the hourly plan: one failed run does not color the row.

partial: the errors of the source's last snapshot ({part: text ≤ 120}; none -> null): one metric
did not arrive, but the snapshot is good. They do not change the status: it goes by the snapshot's age.

last_error: the error of the last run from status.json. No snapshots yet and no complaint from a run (the
job has not run): what it lacks to start, a setting or a key file (jobs.blocker; secret files are only
checked to exist). So a row without snapshots says at once what to do.

Each row is built on its own: a bad timestamp in one source gives that row status missing and the
reason in last_error instead of taking down the whole block; otherwise health.json would not update
and all sources would look frozen at once.
"""
import json
import sys
import traceback
from datetime import date, datetime

from ..ctx import Ctx
from ..timeutil import local_date, parse_ts
from .. import jobs
from . import token_expiry

PARTIAL_MAX = 120      # characters of a partial failure text in a health row

# Where the ISO expiry times of the token sit in the data of the source's last snapshot (a path of nested
# fields). With several, the token dies at the earliest: for Instagram the token itself (expires_at, about
# 60 days for a user token; null: never expires) and the data access (data_access_expires_at, about 90 days).
# A date that has passed while the data still comes is skipped (blocks.token_expiry).
TOKEN_EXPIRY: dict[str, tuple[tuple[str, ...], ...]] = {
    "instagram-daily": (("token", "expires_at"), ("token", "data_access_expires_at")),
    "threads": (("token_expires_at",),),
}

def _status(ctx: Ctx) -> dict:
    """data_dir/status.json from run.py; no file or a broken one -> {}."""
    try:
        status = json.loads((ctx.data_dir / "status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return status if isinstance(status, dict) else {}


def _captured_at(ctx: Ctx, key: str) -> str | None:
    snap = ctx.latest(key)
    return snap.get("captured_at") if snap else None


def _field(data, path: tuple[str, ...]):
    """The value at a path of nested fields; a non-dict on the way -> None."""
    for part in path:
        data = data.get(part) if isinstance(data, dict) else None
    return data


def _token_days_left(ctx: Ctx, key: str) -> int | None:
    """Calendar local days until the earliest token expiry (TOKEN_EXPIRY); no readable expiry
    -> None."""
    if key not in TOKEN_EXPIRY:
        return None
    snap = ctx.latest(key)
    data = snap["data"] if snap else None
    expires = token_expiry(snap, *(_field(data, path) for path in TOKEN_EXPIRY[key]))
    if expires is None:
        return None
    return (date.fromisoformat(local_date(expires)) - date.fromisoformat(ctx.today)).days


def _partial(ctx: Ctx, key: str) -> dict | None:
    """{part: text ≤ PARTIAL_MAX} from the errors of the last snapshot of key; no snapshot, errors empty
    or not an object -> None."""
    snap = ctx.latest(key)
    errors = snap.get("errors") if snap else None
    if not isinstance(errors, dict):
        return None
    partial = {str(part): text[:PARTIAL_MAX] for part, text in errors.items() if isinstance(text, str) and text}
    return partial or None


def _parse_captured(raw) -> datetime | None:
    """The timestamp of the last snapshot -> aware UTC; no timestamp -> None ("no snapshots").
    Not a string or unreadable -> an exception: the row becomes missing with a reason, not silently."""
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        raise TypeError("snapshot timestamp is not a string")
    return parse_ts(raw)


def _row(ctx: Ctx, status: dict, job: jobs.Job) -> dict:
    key = job.key
    captured = _parse_captured(_captured_at(ctx, key))
    age_h = round((ctx.now - captured).total_seconds() / 3600, 1) if captured else None
    entry = status.get(key)
    last_error = entry.get("last_error") if isinstance(entry, dict) else None
    if age_h is None and not last_error:
        # no snapshots and no complaint from a run yet: what it lacks to start (a setting, a key file),
        # the same text the runner writes to status.json; secret files are only checked to exist
        last_error = jobs.blocker(job, ctx.config)
    return {
        "key": key,
        "title": jobs.page_title(job),
        "captured_at": captured.isoformat(timespec="seconds") if captured else None,
        "age_h": age_h,
        "threshold_h": job.stale_h,
        "status": "missing" if age_h is None else "ok" if age_h <= job.stale_h else "stale",
        "last_error": last_error,
        "token_days_left": _token_days_left(ctx, key),
        "partial": _partial(ctx, key),
    }


def _broken_row(key: str, title: str, threshold_h: int, e: Exception) -> dict:
    """A source row that could not be built: missing, and last_error holds only the exception
    type (its text may quote the timestamp itself)."""
    return {
        "key": key,
        "title": title,
        "captured_at": None,
        "age_h": None,
        "threshold_h": threshold_h,
        "status": "missing",
        "last_error": f"cannot parse the snapshot: {type(e).__name__}",
        "token_days_left": None,
        "partial": None,
    }


def rows(ctx: Ctx) -> list[dict]:
    """A HealthRow for every job of jobs.enabled (platforms, then custom metrics), in their order; a failed
    row breaks only that row."""
    status = _status(ctx)
    out = []
    for job in jobs.enabled(ctx.config):
        try:
            out.append(_row(ctx, status, job))
        except Exception as e:
            traceback.print_exc(file=sys.stderr)
            out.append(_broken_row(job.key, jobs.page_title(job), job.stale_h, e))
    return out
