"""The "Site" section (Google Analytics 4): the `ga4` snapshot once a day, in its own plan site around local noon.

The site is not a platform: it is not in order and colors, in "total audience" or in posting activity.

Settings of [sources.site] (ctx.settings("site")), all optional for the section itself:
- url — the site address: the header label and links to pages. No scheme means https. Missing or
  unparsable — the section has no host and no links. Links are https only: the page would open no others;
- event_labels — {event name: tile label}; an event without a label gets a tile with its own name;
- timezone — what the GA4 property time zone should be (an IANA name such as Europe/Berlin). Set — it is
  compared with metadata.timeZone of the snapshot, and a mismatch gives a note: GA4 report days do not match
  the dashboard's days. Not set — no comparison: an IANA name cannot be matched with utc_offset_hours without
  tzdata, and Windows has none.

The snapshot (collectors/ga4.py): each collector part is in its own try, a failed one is absent from data
(its text is in errors):
- data.end — yesterday by the local day at run time (around noon GA4's daily processing is done; late GA4
  corrections are fixed by gluing the daily of later snapshots);
- data.windows — totals of the WINDOWS windows up to end and of the same previous windows (cur/prev).
  Visitors there are unique over the window, not a sum of days; event counters (data.events) are inside;
- data.sources / data.pages — top 10 sources (source / medium) and pages (pagePath) per window;
- data.daily — every day of [end − days + 1, end] (95 days by default); a day without a GA4 row — zeros;
- data.first_day — the earliest day GA4 returned any row for (the collector looks at least 210 days
  back); null — no rows at all.

GA4 gives every window, 90 too, at once from the first snapshot: history is requested, not built up (90 days
of the window and 90 more of the previous one, GA4 allows that). What GA4 cannot give:
- a window longer than the property's life: the window starts before first_day, the tag did not exist on
  its first days, and its total would cover a shorter span under the full window's label. Then all tiles of
  the window have value, prev and change None (the page shows "—") and the hint "GA4 data starts {day}, the
  window is longer"; the window's sources and pages are None (their sessions and views cover a shorter span
  too); a note names such windows and parts. Each part is checked against the end of its own snapshot: a
  part from an earlier snapshot (≤ 48 h) is counted for a window a day earlier and may be incomplete while
  the same window of the tiles is already full. Days of the series before first_day are None (a gap on the
  line), not the collector's zeros: there was no tag on those days, a zero was not measured;
- the previous window of a young property: the window itself is full, but the previous one starts before
  first_day, GA4 has no data for its first days, the sum is too low and the change would be inflated. Then
  prev and change of the window are None, with a note from which day the data starts; the window's number
  (cur) stays as is;
- a window missing from a snapshot of an older collector (before the 90-day window): None on that window,
  not an exception, and a note that it comes with the next snapshot; the other windows of the snapshot show
  as they are. No first_day (an older snapshot or the daily part failed) or null (GA4 returned no rows) —
  no check for an incomplete window: numbers, series and change as in the snapshot, nothing is guessed.

windows, sources and pages come from the latest snapshot that has the part; otherwise from an earlier one
at most 48 h old (blocks.latest_part). Daily series glue the daily of all snapshots, the later one wins: GA4
refines recent days; the series is SPARK_DAYS days long up to end, the page cuts it to the window. Garbage
instead of an object or a number (a broken snapshot line) is skipped instead of taking the section down;
only the listed fields go to data.json, extras from the snapshot do not pass.
"""
import math
import re
from urllib.parse import urlsplit

from .. import series
from ..ctx import Ctx
from ..i18n import N_, day_list, day_short, join_and, number, t, tn
from . import SPARK_DAYS, WINDOWS, _change, captured_at, is_day, latest_part, num, safe_part

TITLE = N_("Site")
SOURCE = "site"               # the [sources.site] config table
KEY = "ga4"
NO_SNAPSHOT = N_("no ga4 snapshot")
TOP = 7                       # rows in the "where they came from" and "popular pages" lists
TEXT_MAX, PATH_MAX, LABEL_MAX = 80, 200, 40
MAX_EVENTS = 10
# Counter tiles before "engagement" and after it; events are separate tiles at the end.
HEAD = (("users", N_("visitors")), ("new_users", N_("new visitors")), ("sessions", N_("sessions")))
TAIL = (("page_views", N_("page views")),)
ENGAGEMENT = ("engagement", N_("engagement"))
EVENT_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,39}")     # GA4 event name: a letter, then letters, digits, _

# Collector parts -> words of the "not collected" note ({days} — the page windows); the error text does not go
# into the section (it is in the health row).
PARTS = {"windows": N_("totals for {days}"), "events_windows": N_("events for {days}"), "sources": N_("sources"),
         "pages": N_("pages"), "daily": N_("visitors by day"), "events_daily": N_("events by day")}
# Section parts by window -> words of the note on a window that starts before first_day (short_cur), page order.
CUT_PARTS = (("kpi", N_("totals")), ("sources", N_("sources")), ("pages", N_("pages")))
PART_KEY = re.compile(r"[a-z0-9_.]{1,40}")
TZ_NAME = re.compile(r"[A-Za-z0-9_+\-/]{1,64}")
# A host after IDNA: labels of letters, digits and hyphens separated by dots.
HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*")
# A page link: only a path from the root made of URL characters (RFC 3986 pchar and "/", %XX): not "//host",
# no spaces, control characters, backslashes or non-ASCII. Anything else is text without a link.
URL_PATH = re.compile(r"/(?!/)(?:[A-Za-z0-9\-._~!$&'()*+,;=:@/]|%[0-9A-Fa-f]{2})*")


def _n(value) -> int | float | None:
    """A finite number; bool, NaN, infinity (json.loads lets NaN through) and the rest -> None."""
    v = num(value)
    return v if v is not None and math.isfinite(v) else None


def _finite(value: float | None) -> float | None:
    """A computed share or change; division by a tiny (subnormal) number gives inf -> None: Infinity in
    data.json is invalid JSON, and the whole page would fail to load."""
    return value if value is not None and math.isfinite(value) else None


def _obj(value) -> dict:
    return value if isinstance(value, dict) else {}


# --- settings ---

def site_address(settings: dict) -> tuple[str | None, str | None, str | None]:
    """(host for the header, header link, start of page links) from the url setting.

    "example.com" reads as https://example.com. Not set, not http(s) or a host that does not parse ->
    (None, None, None). A site on http gets a host but no links: the page opens only https.
    A login and password in the address, the query and the #fragment are dropped: host and links are rebuilt."""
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
    """Event tile labels from the event_labels setting {name: label}; not a table — {}, an empty label is skipped."""
    raw = settings.get("event_labels")
    if not isinstance(raw, dict):
        return {}
    return {name: label.strip()[:LABEL_MAX] for name, label in raw.items()
            if isinstance(name, str) and isinstance(label, str) and label.strip()}


def expected_zone(settings: dict) -> str | None:
    """The GA4 property time zone from the timezone setting; not set or not like an IANA name -> None (no check)."""
    zone = settings.get("timezone")
    zone = zone.strip() if isinstance(zone, str) else ""
    return zone if TZ_NAME.fullmatch(zone) else None


# --- snapshots ---

def _data(ctx: Ctx) -> list[dict]:
    """data of ga4 snapshots where it is an object, in file order (appended by time)."""
    return [snap["data"] for snap in ctx.snapshots(KEY) if isinstance(snap.get("data"), dict)]


def _end(data: dict | None) -> str | None:
    end = data.get("end") if data else None
    return end if is_day(end) else None


def _metrics(windows, w: str, side: str) -> dict:
    """M of window w (cur or prev); missing or garbage -> {}."""
    return _obj(_obj(_obj(windows).get(w)).get(side))


def _event(m: dict, name: str) -> int | float | None:
    return _n(_obj(m.get("events")).get(name))


def _windows_data(ctx: Ctx) -> dict | None:
    """data of the snapshot with windows (fallback ≤ 48 h): windows, end and the event list come from one snapshot."""
    return latest_part(ctx, KEY, lambda data: data if isinstance(data.get("windows"), dict) else None)


def _event_names(data: dict | None) -> list[str]:
    """Events of the snapshot (data.events); no list — the events keys of the first window. Bad names are skipped."""
    raw = data.get("events") if data else None
    if not isinstance(raw, list):
        raw = list(_obj(_metrics(data.get("windows") if data else None, WINDOWS[0], "cur").get("events")))
    names: list[str] = []
    for name in raw:
        if isinstance(name, str) and EVENT_NAME.fullmatch(name) and name not in names:
            names.append(name)
    return names[:MAX_EVENTS]


def _count_k(key: str, label: str, value, prev) -> dict:
    """K counter: change = cur / prev − 1 (prev ≤ 0 or unknown -> None)."""
    return {"key": key, "label": label, "unit": "count", "value": value, "prev": prev,
            "change": _finite(_change(value, prev)), "hint": None}


def _share(m: dict) -> float | None:
    """Engagement of a window: engaged_sessions / sessions; no sessions or unknown numbers -> None."""
    engaged, sessions = _n(m.get("engaged_sessions")), _n(m.get("sessions"))
    if engaged is None or sessions is None or sessions <= 0:
        return None
    return _finite(round(engaged / sessions, 4))


def _engagement_k(cur: dict, prev: dict) -> dict:
    """K share: change = value − prev in shares (0.05 = +5 pp); hint "N of M sessions"."""
    value, before = _share(cur), _share(prev)
    hint = None
    if value is not None:
        engaged, sessions = cur["engaged_sessions"], cur["sessions"]
        hint = tn(sessions, "{engaged} of {n} session", "{engaged} of {n} sessions", engaged=number(engaged))
    return {"key": ENGAGEMENT[0], "label": t(ENGAGEMENT[1]), "unit": "share", "value": value, "prev": before,
            "change": _finite(round(value - before, 4)) if value is not None and before is not None else None,
            "hint": hint}


def _first_day(ctx: Ctx) -> str | None:
    """The day GA4 has data from (data.first_day, fallback ≤ 48 h). The property's first day of data does not
    change from run to run, so a snapshot with another end will do. Not in any -> None."""
    return latest_part(ctx, KEY, lambda data: data["first_day"] if is_day(data.get("first_day")) else None)


def short_prev(end: str | None, first: str | None) -> list[str]:
    """WINDOWS whose previous window [end − 2w + 1, end − w] starts before first_day: GA4 has no data for its
    first days. end or first unknown -> [] (nothing to check with)."""
    if end is None or first is None:
        return []
    return [w for w in WINDOWS if first > series.date_add(end, -(2 * int(w) - 1))]


def short_cur(end: str | None, first: str | None) -> list[str]:
    """WINDOWS that themselves [end − w + 1, end] start before first_day: the total of such a window covers a
    shorter span than its label. end or first unknown -> [] (nothing to check with)."""
    if end is None or first is None:
        return []
    return [w for w in WINDOWS if first > series.date_add(end, -(int(w) - 1))]


def _cut_hint(first: str) -> str:
    """Hint of a tile of a window that starts before first_day (short_cur)."""
    return t("GA4 data starts {day}, the window is longer", day=day_short(first))


def _kpi(data: dict | None, names: list[str], labels: dict[str, str], w: str,
         short: bool = False, cut: str | None = None) -> list[dict] | None:
    """Tiles of window w: visitors, new visitors, sessions, engagement, page views, then events.
    No windows — the same tiles with None: the page writes "—", not 0. Window w missing from a snapshot that has
    the other windows (taken by an older collector, before the 90-day window) -> None: the snapshot had no totals
    for this window at all.
    short — the previous window is incomplete (short_prev): prev and change of all tiles of the window are None,
    not inflated growth.
    cut — hint of a window that starts before first_day (short_cur): value, prev and change of all tiles are
    None, not a total for a shorter span; every tile gets the hint cut."""
    windows = data.get("windows") if data else None
    if isinstance(windows, dict) and w not in windows:
        return None
    if cut:
        windows = None
    cur, prev = _metrics(windows, w, "cur"), {} if short else _metrics(windows, w, "prev")
    out = [_count_k(key, t(label), _n(cur.get(key)), _n(prev.get(key))) for key, label in HEAD]
    out.append(_engagement_k(cur, prev))
    out += [_count_k(key, t(label), _n(cur.get(key)), _n(prev.get(key))) for key, label in TAIL]
    out += [_count_k(f"event:{name}", labels.get(name, name), _event(cur, name), _event(prev, name))
            for name in names]
    if cut:
        for tile in out:
            tile["hint"] = cut
    return out


def daily(ctx: Ctx, field: str) -> dict[str, float]:
    """Daily series of a field (users, sessions, …): the daily of all snapshots, the later one wins. Not a date,
    a row that is not an object or a value that is not a number is skipped: the earlier snapshot keeps that day."""
    out: dict[str, float] = {}
    for data in _data(ctx):
        for day, row in _obj(data.get("daily")).items():
            if is_day(day) and isinstance(row, dict) and (value := _n(row.get(field))) is not None:
                out[day] = value
    return out


def _series(ctx: Ctx, end: str | None, first: str | None = None) -> dict[str, list]:
    """Visitors and sessions over SPARK_DAYS days up to end (the page cuts the series to the window); end
    unknown — up to the last glued day. A day missing from every snapshot -> None: a break in the line, not a
    zero. A day before first (first_day) -> None, though the collector put zeros there: there was no GA4 tag
    on that day, a zero was not measured. first unknown — days as in the snapshots."""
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
    """Top 7 sources of window w: "source / medium", sessions, share of the window's sessions. The denominator is
    the windows of the same snapshot; without them the tiles' windows (win), but only with the same end: a
    window a day older would give a share over other days, up to > 100%. Otherwise the share is unknown. The
    part is in no snapshot within 48 h -> None."""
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
    """Link to a page of the site: base (https://host) + pagePath. No site address, a path not from the root,
    "//host" or with non-URL characters -> None."""
    if not base or not isinstance(path, str) or not URL_PATH.fullmatch(path):
        return None
    return base + path


def _pages(data: dict | None, base: str | None, w: str) -> list[dict] | None:
    """Top 7 pages of window w by views: path, link (only for a safe path), views, visitors."""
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
    """WINDOWS missing from a snapshot part (data, part key) although the part itself is there: the snapshot was
    taken by an older collector, when there were fewer windows. A failed part is not here: the "not collected"
    note covers it."""
    out = []
    for w in WINDOWS:
        for data, key in parts:
            part = data.get(key) if data else None
            if isinstance(part, dict) and w not in part:
                out.append(w)
                break
    return out


def _notes(latest: dict, errors, expected: str | None, old: list[str] | None = None,
           short: list[str] | None = None, first: str | None = None,
           cut: dict[str, list[str]] | None = None) -> list[str]:
    """The GA4 property time zone differs from the timezone setting: report days are shifted (no setting — no
    check); failed parts of the latest snapshot, without the error text (the health row shows it); windows old
    missing from a snapshot of an older collector; windows that themselves start before first, the first day of
    GA4 data, by parts cut {CUT_PARTS part: windows}, windows with the same parts in one note; windows short
    where only the tiles' previous window starts before first (windows of cut["kpi"] have no change anyway)."""
    notes = []
    zone = latest.get("time_zone")
    if expected and isinstance(zone, str) and zone != expected:
        if TZ_NAME.fullmatch(zone):
            notes.append(t("the GA4 property time zone is {zone}, but the timezone setting expects {expected}: "
                           "GA4 report days do not match the dashboard's days", zone=zone, expected=expected))
        else:
            notes.append(t("the GA4 property time zone differs from {expected} in the timezone setting: "
                           "GA4 report days do not match the dashboard's days", expected=expected))
    days = day_list(WINDOWS)
    failed = [t(PARTS[part], days=days) if part in PARTS else part for part, text in _obj(errors).items()
              if isinstance(part, str) and text and (part in PARTS or PART_KEY.fullmatch(part))]
    if failed:
        notes.append(t("not collected in the latest snapshot: {parts}; where possible, the previous snapshot is used "
                       "(at most 48 h old)", parts=", ".join(failed)))
    old, cut = old or [], cut or {}
    if old:
        notes.append(tn(len(old), "no data for {days} yet: the ga4 snapshot was taken by an older collector, "
                                  "without this window; it comes with the next snapshot",
                        "no data for {days} yet: the ga4 snapshot was taken by an older collector, "
                        "without these windows; they come with the next snapshot", days=day_list(old)))
    groups: list[tuple[list[str], list[str]]] = []          # (parts, windows); old windows are in the note above
    for w in WINDOWS if first else []:
        parts = [label for part, label in CUT_PARTS if w in cut.get(part, [])]
        if not parts or w in old:
            continue
        if groups and groups[-1][0] == parts:
            groups[-1][1].append(w)
        else:
            groups.append((parts, [w]))
    for parts, windows in groups:
        notes.append(tn(len(windows), "no {parts} for {days}: GA4 data starts {day}, the window is longer",
                        "no {parts} for {days}: GA4 data starts {day}, the windows are longer",
                        parts=join_and([t(label) for label in parts]), days=day_list(windows), day=day_short(first)))
    short = [w for w in short or [] if w not in old and w not in cut.get("kpi", [])]
    if short and first:
        notes.append(tn(len(short), "no change for {days}: GA4 data starts {day}, the previous window is incomplete",
                        "no change for {days}: GA4 data starts {day}, the previous windows are incomplete",
                        days=day_list(short), day=day_short(first)))
    return notes


def section(ctx: Ctx) -> dict:
    """The "Site" section (the data.site contract): header, tiles per window, SPARK_DAYS-day series, sources,
    pages, freshness, notes. Not a single ga4 snapshot with a data object -> an {"error"} tile. Secondary parts
    go through safe_part: a failure of one does not turn the whole section into an error tile."""
    snap = ctx.latest(KEY)
    if snap is None:
        return {"error": t(NO_SNAPSHOT)}
    latest = snap["data"]
    settings = ctx.settings(SOURCE)
    host, url, base = safe_part(site_address, settings) or (None, None, None)
    labels = safe_part(event_labels, settings) or {}
    win = safe_part(_windows_data, ctx)
    end = _end(win) if win is not None else _end(latest)
    names = _event_names(win if win is not None else latest)
    src = safe_part(latest_part, ctx, KEY, lambda data: data if isinstance(data.get("sources"), dict) else None)
    pages = safe_part(latest_part, ctx, KEY, lambda data: data if isinstance(data.get("pages"), dict) else None)
    # an incomplete previous window — only by the end of the snapshot with windows: cur and prev came with it
    first = safe_part(_first_day, ctx)
    short = safe_part(short_prev, _end(win) if win is not None else None, first) or []
    # a window that starts before first_day — each part by the end of its own snapshot: a part from an earlier
    # snapshot is counted for a window a day earlier and may be incomplete while the tiles' window is full
    cut = {part: safe_part(short_cur, _end(data), first) or []
           for part, data in (("kpi", win), ("sources", src), ("pages", pages))}
    hint = safe_part(_cut_hint, first) if cut["kpi"] else None
    return {
        "title": t(TITLE),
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
