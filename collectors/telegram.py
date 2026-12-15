"""Telegram channel collector: subscribers (count mode) and channel statistics (stats mode).

    python collectors/telegram.py count --creds secrets/telegram.json --session secrets/telegram --channel channel_name
    python collectors/telegram.py stats --creds secrets/telegram.json --session secrets/telegram --channel channel_name

The collector talks to Telegram as your account through Telethon: Telegram gives channel statistics
to an admin account, not to a bot.
  --creds    JSON {"api_id": number, "api_hash": string}: the app keys from my.telegram.org;
  --session  path of the session file without the extension: Telethon adds .session itself. The file
             is created by collectors/tg_login.py, a one-time sign-in with your number and a Telegram code;
  --channel  the channel's public name (@name or a t.me/… link work too).
api_id and api_hash are never printed to stdout or stderr.

    count   GetFullChannelRequest -> data {"participants"}, source "telegram"
    stats   stats.GetBroadcastStats (+ LoadAsyncGraph for async graphs) and posts of the last
            POSTS_DAYS days -> data {"graphs", "views_per_post", "posts"}, source "telegram-stats"

Telegram decides how far back the graphs go: stats.getBroadcastStats has no date range parameter (only
channel and dark, core.telegram.org/method/stats.getBroadcastStats), so you cannot ask for more. That is
why every daily snapshot carries the whole graphs: the page block (socialdash/blocks/telegram.py) extends
the fresh graph into the past with days from earlier snapshots, and history outlives the API window.
This is how the 180 days needed to compare the 90-day window with the previous 90 build up.

Partial failures go to errors, and the snapshot is still printed (exit 0):
- a failed graph, views_per_post or posts -> errors[part];
- statistics not available to the account (can_view_stats = false: it is not an admin with access to
  statistics, or Telegram does not give them to this channel) -> errors["stats"], no graphs, but posts
  are collected: public posts are visible to any account, and the page still shows the latest posts,
  days since the last post and the streak.
Exit 1: not signed in, no key file or session file, channel not found, no participants_count, or
GetFullChannel / GetBroadcastStats itself failed: that is the core of the mode, and the failure shows in
status and health.

Time limits. The Telethon client's `timeout` covers only the connection, so every call is also limited by
asyncio.wait_for, and all of them together by the overall BUDGET[mode]: the collector exits before the
runner kills it at the job's timeout (socialdash/jobs.py) and still prints a partial snapshot. Telethon
waits out a FloodWait of up to FLOOD_SLEEP seconds itself (BUDGET still bounds the time); a longer one goes
straight to errors with its seconds.

The session file is SQLite: two processes on one session get in each other's way (database is locked).
Run the collector by hand with `run.py one telegram-stats` (Python from .venv): it takes the same lock as
the plans. Run this file directly, or tg_login.py, only while `run.py` is not running.

Error texts go to status.json and to the page, so they name the key and session files without folders:
the full path would show the OS user name.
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
# The environment's Python from the repo root, for hints: bare python is often missing on macOS and Linux,
# and on Windows it is the global Python without telethon
VENV_PYTHON = r".venv\Scripts\python.exe" if os.name == "nt" else ".venv/bin/python"
LOGIN_HINT = f"{VENV_PYTHON} collectors/tg_login.py --creds … --session …"
NO_TELETHON = ("telethon is not installed: run Python from .venv; to install it there: "
               f"{VENV_PYTHON} -m pip install -r requirements.txt")
NOT_AUTHORIZED = f"the Telegram session is not authorized; sign in with {LOGIN_HINT}"
SESSION_LOCKED = "the session file is in use by another process (database is locked); try again when it finishes"
STATS_UNAVAILABLE = ("statistics unavailable (can_view_stats = false): needs an admin with stats access, "
                     "and not every channel gets them")
CREDS_FORMAT = 'the key file needs "api_id" (a number) and "api_hash" (a string) from my.telegram.org'
# snapshot key -> stats.BroadcastStats field
GRAPHS = {"growth": "growth_graph", "followers": "followers_graph",
          "interactions": "interactions_graph", "sources": "new_followers_by_source_graph"}
POST_KEYS = ("id", "date", "views", "forwards", "reactions", "text")
WINDOWS = ("7", "30", "90")  # page windows, a copy of socialdash.blocks.WINDOWS: the collector imports no package
# Posts: one day longer than the longest window. The 90-day local window starts at midnight 89 days ago
# and is covered anyway, but posting activity over 13 ISO weeks (91 days) starts more than 90 days ago:
# without the extra day its first week would lose posts published before the time of the daily snapshot.
POSTS_DAYS = max(int(w) for w in WINDOWS) + 1
TEXT_MAX = 80               # the page shows 80 characters; posts repeat in every snapshot
CLIENT_TIMEOUT = 20         # Telethon: time limit for the connection
CONNECT_TIMEOUT = 60        # the whole connect: up to three attempts of CLIENT_TIMEOUT
REQUEST_TIMEOUT = 30        # one request
POSTS_TIMEOUT = 60          # walking the posts of POSTS_DAYS days: several GetHistory calls
BUDGET = {"count": 80, "stats": 240}   # seconds for all network calls; the job timeout is longer (socialdash/jobs.py)
FLOOD_SLEEP = 5             # wait out a FloodWait of up to 5 s: otherwise a short flood fails the whole hour


def scrub_error(e) -> str:
    """Type + HTTP code + error.message from the JSON response. Never str(e): it holds the URL."""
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
    """Our own failure with a safe text (a field name, the StatsGraphError text): safe to print."""


def tg_error(e) -> str:
    """Error text for errors/stderr: the type and FloodWait seconds, never the Telethon exception text."""
    if isinstance(e, Reported):
        return str(e)[:200]
    if isinstance(e, sqlite3.OperationalError) and "locked" in str(e):
        return SESSION_LOCKED
    seconds = getattr(e, "seconds", None)
    return scrub_error(e) + (f" (wait {seconds} s)" if seconds else "")


def _int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _num(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def load_creds(path: str) -> tuple[int, str]:
    """Key file -> (api_id, api_hash). The refusal text never quotes the file and names it without
    folders. The file is read as bytes: json itself recognizes UTF-8 with and without BOM, UTF-16 and
    UTF-32, which is what Notepad and PowerShell 5.1 write."""
    try:
        with open(path, "rb") as fh:
            creds = json.load(fh)
    except FileNotFoundError:
        raise Reported(f"key file {os.path.basename(path)} not found") from None
    except (OSError, ValueError) as e:      # ValueError: not JSON or not Unicode
        raise Reported(f"cannot read the key file: {type(e).__name__}") from None
    if not isinstance(creds, dict):
        raise Reported(CREDS_FORMAT)
    api_id, api_hash = creds.get("api_id"), creds.get("api_hash")
    if isinstance(api_id, str) and api_id.strip().isascii() and api_id.strip().isdecimal():
        api_id = int(api_id)                # the number from my.telegram.org is often pasted in quotes
    if _int(api_id) is None or api_id <= 0 or not isinstance(api_hash, str) or not api_hash.strip():
        raise Reported(CREDS_FORMAT)
    return api_id, api_hash.strip()


def parse_graph(raw: str) -> dict[str, dict[str, float]]:
    """StatsGraph.json.data (Telegram charts format) -> {series name: {UTC date of x/1000: value}}.

    The series name comes from names (none -> the column key); null points are skipped. No x column -> ValueError.
    """
    obj = json.loads(raw)
    columns = [col for col in obj.get("columns") or [] if isinstance(col, list) and col]
    names = obj.get("names") or {}
    xs = next((col[1:] for col in columns if col[0] == "x"), None)
    if xs is None:
        raise ValueError("the graph has no x column")
    days = [datetime.fromtimestamp(x / 1000, timezone.utc).strftime("%Y-%m-%d") for x in xs]
    return {names.get(col[0], col[0]): {day: value for day, value in zip(days, col[1:]) if _num(value) is not None}
            for col in columns if col[0] != "x"}


def post_row(m) -> dict:
    """Message -> a post row before albums are merged; a service message (MessageService) is marked service.

    Fields through getattr: a service message may lack some of them.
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
    """Drops service messages; an album (a shared grouped_id) is one post; ascending id.

    id and date come from the first item; views/forwards/reactions are the max over the items (one post,
    not a sum); text is the first non-empty one. Rows keep only POST_KEYS.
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
    """Overall time limit for network work: a call waits no longer than cap (REQUEST_TIMEOUT by default,
    read at call time) and no longer than the time left."""

    def __init__(self, seconds: float):
        self.end = time.monotonic() + seconds

    async def __call__(self, aw, cap: float | None = None):
        left = min(REQUEST_TIMEOUT if cap is None else cap, self.end - time.monotonic())
        if left <= 0:
            if asyncio.iscoroutine(aw):
                aw.close()          # never started: close it to avoid "never awaited"
            raise TimeoutError
        return await asyncio.wait_for(aw, left)


def stats_caller(client, errors, budget: Budget):
    """Calls a statistics request within budget.

    Channel statistics may live in another DC: then Telegram answers StatsMigrateError, and that
    request and all the following ones (LoadAsyncGraph) go through the exported sender of that DC.
    This is Telethon's private API (its client.get_stats does the same), so the Telethon version
    in requirements.txt is pinned.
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
    """BroadcastStats field -> parse_graph; an async graph is loaded with LoadAsyncGraphRequest."""
    if graph is None:
        raise Reported(f"no {field} field")
    if isinstance(graph, tl.types.StatsGraphAsync):
        graph = await call(tl.functions.stats.LoadAsyncGraphRequest(graph.token))
    if isinstance(graph, tl.types.StatsGraphError):
        raise Reported(f"StatsGraphError: {graph.error}")
    if not isinstance(graph, tl.types.StatsGraph):
        raise Reported(f"{field}: unexpected type {type(graph).__name__}")
    return parse_graph(graph.json.data)


def views_per_post(stats) -> dict:
    """StatsAbsValueAndPrev of post reach -> {"current", "previous"}; no numbers -> Reported."""
    vpp = getattr(stats, "views_per_post", None)
    current, previous = _num(getattr(vpp, "current", None)), _num(getattr(vpp, "previous", None))
    if current is None or previous is None:
        raise Reported("no views_per_post field")
    return {"current": current, "previous": previous}


async def resolve(client, budget: Budget, channel: str):
    """Channel name -> input entity; no such channel -> Reported with a hint where to fix the name."""
    try:
        return await budget(client.get_input_entity(channel))
    except Exception as e:
        # ValueError: Telethon found no entity; Username*Error: Telegram knows no such name
        if isinstance(e, ValueError) or type(e).__name__ in ("UsernameNotOccupiedError", "UsernameInvalidError"):
            raise Reported(f'channel "{channel[:64]}" not found; check sources.telegram.channel') from None
        raise


async def fetch_posts(client, channel, now: datetime) -> list[dict]:
    """Posts of the last POSTS_DAYS days (newest first, the walk stops at the first older one), merged."""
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
        raise Reported("no full_chat.participants_count field")
    return {"participants": count}, {}


async def collect_stats(client, tl, budget: Budget, channel: str, now: datetime) -> tuple[dict, dict]:
    entity = await resolve(client, budget, channel)
    full = await budget(client(tl.functions.channels.GetFullChannelRequest(entity)))
    data: dict = {"graphs": {name: None for name in GRAPHS}, "views_per_post": None, "posts": None}
    errors: dict = {}
    # Telegram sets the flag itself; no field (not a channel): let GetBroadcastStats answer
    if getattr(getattr(full, "full_chat", None), "can_view_stats", None) is False:
        errors["stats"] = STATS_UNAVAILABLE
    else:
        call = stats_caller(client, tl.errors, budget)
        stats = await call(tl.functions.stats.GetBroadcastStatsRequest(entity, dark=True))   # failure -> exit 1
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
    """One run on an open client; the session is always closed."""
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
    """The path Telethon opens: it appends .session if it is missing."""
    return session if session.endswith(SESSION_EXT) else session + SESSION_EXT


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Arguments; a missing required flag or an empty channel name -> SystemExit(2) and usage on stderr."""
    p = argparse.ArgumentParser(prog="telegram.py", description="Telegram channel collector for the dashboard")
    p.add_argument("mode", choices=tuple(SOURCES), help="count: subscribers; stats: statistics and posts")
    p.add_argument("--creds", required=True, help='JSON file {"api_id": …, "api_hash": …} from my.telegram.org')
    p.add_argument("--session", required=True,
                   help="session file without the .session extension (tg_login.py creates it)")
    p.add_argument("--channel", required=True, help="the channel's public name")
    args = p.parse_args(argv)
    args.channel = args.channel.strip()
    if not args.channel:
        p.error("--channel: empty channel name")
    return args


def _utf8_output() -> None:
    """Non-ASCII text (post texts, channel names) in redirected Windows output: without this the code
    page breaks print."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    _utf8_output()
    try:
        args = parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as e:          # argparse has already printed usage to stderr
        return e.code if isinstance(e.code, int) else 2
    try:
        api_id, api_hash = load_creds(args.creds)
    except Reported as e:
        print(f"creds: {e}", file=sys.stderr)
        return 1
    path = session_file(args.session)
    name = os.path.basename(path)    # only the name in errors: the full path would show the OS user name
    if not os.path.isfile(path):     # otherwise Telethon silently creates an empty, signed-out session
        print(f"session file {name} not found; sign in first: {LOGIN_HINT}", file=sys.stderr)
        return 1
    try:
        import telethon as tl        # here, not at the top: tests load the module without telethon
    except ImportError:
        print(NO_TELETHON, file=sys.stderr)
        return 1
    try:
        client = tl.TelegramClient(args.session, api_id, api_hash, receive_updates=False,
                                   timeout=CLIENT_TIMEOUT, request_retries=2, connection_retries=2,
                                   flood_sleep_threshold=FLOOD_SLEEP)
    except Exception as e:           # the session opens at once: in use by another process or corrupt
        print(f"session {name}: {tg_error(e)}", file=sys.stderr)
        return 1
    return asyncio.run(run(args.mode, client, tl, args.channel))


if __name__ == "__main__":
    sys.exit(main())
