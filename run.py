"""Collector runner (Python 3.11+, stdlib only).

A collector is a self-contained file in collectors/: the runner starts it with the same interpreter,
passes the settings as arguments (socialdash/jobs.py; a custom metric's address goes in the environment,
Job.env, so the process list does not show it) and expects one JSON snapshot line on stdout.
Exit 0 and a JSON object: the snapshot is appended to data/<key>.jsonl. Anything else fails the run:
nothing is appended, and the error goes to data/status.json.

status.json and the log get only the last non-empty line of stderr, cleaned of URLs, `token=...` and
the folders of absolute paths (the file name stays), at most 300 characters.

    python run.py auto                   everything that is due by the schedule (and a retry of
                                         failed daily jobs), then render: one line in the
                                         scheduler, once an hour
    python run.py hourly|daily|site      one whole plan, then render
    python run.py one <key> [args...]    one collector without render; args are appended
                                         to the job's arguments; exit 3: another run is going;
                                         a custom metric is metric-<key> from [[metrics]]
    python run.py check                  what is enabled (custom metrics too), which keys and
                                         settings are missing, when the last snapshot was

`--config PATH` may come before the command; without it, config.toml next to this file.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from socialdash import jobs
from socialdash.config import SOURCES, Config, ConfigError, load
from socialdash.jobs import Job

HERE = Path(__file__).resolve().parent
COLLECTORS = HERE / "collectors"

ERROR_MAX = 300
GRACE = 20                # seconds on top of the job's timeout: interpreter start and library imports
LOCK_NAME = ".run.lock"
LOCK_STALE_S = 2 * 3600   # a lock older than this: the run that set it is taken as dead
SCHEDULE_NAME = "schedule.json"
DAILY_PLANS = ("daily", "site")   # once per local day, from the time in [schedule]
RETRY = "retry"           # in schedule.json: plan -> {day, keys, tries}: failed jobs of a daily plan
MAX_TRIES = 3             # runs of a failed daily-plan job per its day: the first one and two retries
# folders at the repository root that .gitignore covers (/data/, /out/, /secrets/, /demo/; a test checks)
GITIGNORED_DIRS = ("data", "out", "secrets", "demo")
GIT_WARNING = ("warning: paths.{key} = {path} is inside the repository, and .gitignore covers only data, out, "
               "secrets and demo at its root: `git add .` would put this folder into a commit. Use a folder "
               "outside the repository or the default name")
USAGE = ("usage: run.py [--config PATH] auto | hourly | daily | site | check | one <key> [args...]\n"
         f"keys: {', '.join(jobs.BY_KEY)}, {jobs.METRIC_PREFIX}<key> (a custom metric from [[metrics]])")


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _utf8_output() -> None:
    """Non-ASCII text in redirected output on Windows: without this, cp1252 breaks print."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


# Folders of an absolute path: a Windows drive (C:\…, C:/…; in a repr string C:\\…), UNC (\\server\…) or the
# POSIX roots that hold homes and temp files (/home, /Users, /root, /tmp, …). Folders run to the last separator; a
# folder name may hold a space ("C:\Users\John Smith\…"), but not a quote, ":", ";", "," or "—": the path ends
# there and the error text goes on. The file name after the folders stays. "/v1/stats" (an API path in a service
# response) and the relative docs/setup.md are left alone: they are not places on the machine's disk.
_PATH_DIRS = re.compile(r"(?:(?<![A-Za-z])[A-Za-z]:[\\/]|(?<![^\s\"'(\[=])\\\\"
                        r"|(?<![\w.~/\\-])/(?:home|Users|root|tmp|var|private|opt|mnt|media|srv)/)"
                        r"(?:[^\\/\r\n\"'<>|:;,?*—]*[\\/])*")
_PATH_NAME = re.compile(r"[^\\/\s\"'<>|:;,?*—]*")


def _strip_dirs(text: str) -> str:
    """Absolute paths of a line -> the file name: the folders of a path give away the user name and the machine."""
    def dirs(m: re.Match) -> str:
        # the file name after the folders stays; a path without a name (a folder ending in "\") becomes a marker
        return "" if _PATH_NAME.match(text, m.end()).group() else "<path>"
    return _PATH_DIRS.sub(dirs, text)


def scrub(stderr: bytes) -> str:
    """The last non-empty line of stderr without URLs, token/key/hash values and absolute path folders, ≤300 chars.
    Collectors already write only the file name: this is the second guard."""
    lines = [ln.strip() for ln in stderr.decode("utf-8", errors="replace").splitlines()]
    last = next((ln for ln in reversed(lines) if ln), "")
    last = re.sub(r"https?://\S+", "<url>", last)
    last = _strip_dirs(last)
    last = re.sub(r"(?i)(access_token|token|key|hash)=\S+", r"\1=<hidden>", last)
    return last[:ERROR_MAX]


def _collect(key: str, script: Path, args: list[str], data_dir: Path, *,
             timeout: int, python: str, env: dict[str, str] | None = None) -> str | None:
    """One collector run. None: the snapshot is appended; otherwise the error text. env: variables on top of
    the runner's environment (a custom metric's address): the command line does not show them."""
    full_env = {**os.environ, **(env or {}),
                "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}   # collector stdout is UTF-8 on Windows too
    try:
        proc = subprocess.run([python, str(script)] + args, capture_output=True,
                              timeout=timeout, env=full_env, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return f"timeout {timeout}s"
    except OSError as e:
        return f"failed to start: {type(e).__name__}"
    if proc.returncode != 0:
        return scrub(proc.stderr) or f"exit {proc.returncode}"
    try:
        snapshot = json.loads(proc.stdout.decode("utf-8", errors="replace"))
    except ValueError:
        snapshot = None
    if not isinstance(snapshot, dict):
        return "stdout is not a JSON object"
    with (data_dir / f"{key}.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(snapshot, ensure_ascii=False) + "\n")
    return None


def _write_json(path: Path, payload: dict) -> None:
    """JSON, atomically: a tmp file alongside and os.replace."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=1, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _read_json(path: Path) -> dict:
    """The object from a JSON file; no file, a broken one or not an object -> {}."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _update_status(data_dir: Path, key: str, now: datetime, error: str | None) -> None:
    path = data_dir / "status.json"
    status = _read_json(path)
    entry = status.get(key) if isinstance(status.get(key), dict) else {}
    if error is None:
        status[key] = {"last_ok": _iso(now), "last_error": None, "last_error_at": None}
    else:
        status[key] = {"last_ok": entry.get("last_ok"), "last_error": error,
                       "last_error_at": _iso(now)}
    _write_json(path, status)


def record(key: str, data_dir: Path, now: datetime, error: str | None) -> bool:
    """The run result into status.json and as a log line; True: success."""
    data_dir.mkdir(parents=True, exist_ok=True)
    _update_status(data_dir, key, now, error)
    print(f"{_iso(now)} {key}: {'ok' if error is None else error}", flush=True)
    return error is None


def run_collector(key: str, script: Path, args: list[str], data_dir: Path, *,
                  timeout: int, now: datetime, python: str = sys.executable,
                  env: dict[str, str] | None = None) -> bool:
    """Runs `python script args`; env: the collector's environment variables on top of the runner's.

    Success: one line in data_dir/<key>.jsonl, last_ok=now in status.json and
    the error cleared. Failure: the JSONL is untouched, status.json gets last_error
    and last_error_at=now, last_ok stays.
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    return record(key, data_dir, now, _collect(key, script, args, data_dir, timeout=timeout, python=python,
                                               env=env))


def run_job(job: Job, config: Config, extra: list[str] | None = None) -> bool:
    """A job from jobs.JOBS or a custom metric. A required setting or key file is missing: the collector does
    not start, and the reason goes to status.json, where both `check` and the page show it. job.env (a custom
    metric's address) goes into the collector's environment, not its command line, and is never printed."""
    now = datetime.now(timezone.utc)
    blocked = jobs.blocker(job, config)
    if blocked:
        return record(job.key, config.data_dir, now, blocked)
    return run_collector(job.key, COLLECTORS / job.script, jobs.args(job, config) + (extra or []),
                         config.data_dir, timeout=job.timeout + GRACE, now=now, env=dict(job.env))


def own_day(config: Config, now: datetime) -> str:
    """The local day of the moment now."""
    return now.astimezone(timezone(timedelta(hours=config.utc_offset_hours))).date().isoformat()


def plan_day(config: Config, now: datetime, plan: str) -> str:
    """The local day a daily plan is due for at the moment now: today if the plan's time from [schedule]
    has come, otherwise yesterday."""
    local = now.astimezone(timezone(timedelta(hours=config.utc_offset_hours)))
    at = {"daily": config.daily_at, "site": config.site_at}[plan]
    day = local.date() if local.strftime("%H:%M") >= at else local.date() - timedelta(days=1)
    return day.isoformat()


def _day(value) -> str | None:
    """A YYYY-MM-DD date from schedule.json; not a date -> None."""
    try:
        return value if isinstance(value, str) and date.fromisoformat(value).isoformat() == value else None
    except ValueError:
        return None


def _tries(value) -> int:
    """A run count from schedule.json; not a positive integer -> MAX_TRIES: no more retries."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else MAX_TRIES


def due(config: Config, now: datetime, done: dict) -> dict[str, frozenset[str] | None]:
    """What is due in `auto`: plan -> None (the whole plan) or job keys (a retry of the failed ones).

    hourly: every time. daily and site: once per local day plan_day: the plan goes if schedule.json marks
    it for an earlier day or not at all. So a missed time is caught up by the very next run: today's after
    the plan's time, and yesterday's if the machine did not run after it yesterday (a laptop that is only
    switched on in the morning collects the site for yesterday's time). If the plan already went for that
    day and some jobs failed (the network was not up yet after wake-up), only they are retried, while they
    have fewer than MAX_TRIES runs for that day."""
    out: dict[str, frozenset[str] | None] = {"hourly": None}
    retry = done.get(RETRY) if isinstance(done.get(RETRY), dict) else {}
    for plan in DAILY_PLANS:
        day, last = plan_day(config, now, plan), _day(done.get(plan))
        if last is None or last < day:
            out[plan] = None
            continue
        entry = retry.get(plan)
        if not isinstance(entry, dict) or entry.get("day") != day or _tries(entry.get("tries")) >= MAX_TRIES:
            continue
        keys = entry.get("keys")
        keys = frozenset(k for k in keys if isinstance(k, str)) if isinstance(keys, list) else frozenset()
        if keys:
            out[plan] = keys
    return out


def _mark_done(config: Config, days: dict[str, str], failed: dict[str, list[str]], retried: set[str]) -> None:
    """Marks daily plans done for their local days `days` (a mark never moves back); failed jobs go to
    retry: `auto` repeats them in later turns of the same day, MAX_TRIES runs at most."""
    if not days:
        return
    path = config.data_dir / SCHEDULE_NAME
    done = _read_json(path)
    retry = done.get(RETRY) if isinstance(done.get(RETRY), dict) else {}
    for plan, day in days.items():
        last = _day(done.get(plan))
        done[plan] = max(day, last) if last else day
        prev = retry.get(plan) if isinstance(retry.get(plan), dict) else {}
        tries = _tries(prev.get("tries")) + 1 if plan in retried and prev.get("day") == day else 1
        if failed.get(plan) and tries < MAX_TRIES:
            retry[plan] = {"day": day, "keys": failed[plan], "tries": tries}
        else:
            retry.pop(plan, None)
    if retry:
        done[RETRY] = retry
    else:
        done.pop(RETRY, None)
    _write_json(path, done)


def acquire_lock(path: Path, stale_s: float = LOCK_STALE_S) -> str | None:
    """A lock file: two runs at once would break the Telegram session and the API limits. Returns the owner
    token (its text in the lock file) or None: the lock is taken. A lock older than stale_s is taken as
    abandoned (the run was killed or the machine slept in the middle of it) and _drop_stale moves it away."""
    token = f"{os.getpid()} {uuid.uuid4().hex}"
    for _ in range(3):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if not _drop_stale(path, stale_s):
                return None
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(f"{token}\n")
        return token
    return None


def _drop_stale(path: Path, stale_s: float) -> bool:
    """Removes an abandoned lock; False: the lock is alive. An abandoned lock is renamed to a unique name,
    not deleted: of two runs that find it at the same time, only one manages to move it. If the moved lock
    is no longer the one judged abandoned (a neighbour has just set its own), it goes back."""
    try:
        owner = path.read_text(encoding="utf-8")
        fresh = time.time() - path.stat().st_mtime <= stale_s
    except OSError:
        return True                           # the lock was just released: try again
    if fresh:
        return False
    moved = path.with_name(f"{path.name}.{uuid.uuid4().hex}.stale")
    try:
        os.rename(path, moved)
    except OSError:
        return True                           # another run moved it away
    try:
        if moved.read_text(encoding="utf-8") != owner:
            os.replace(moved, path)
            return False
    except OSError:
        pass
    moved.unlink(missing_ok=True)
    return True


def holds_lock(path: Path, token: str) -> bool:
    """The lock is still ours; also refreshes its time, so a long run is not taken as abandoned. Someone
    else's (taken over while the machine slept in the middle of the run) or no lock -> False."""
    try:
        if path.read_text(encoding="utf-8").strip() != token:
            return False
        os.utime(path)
    except OSError:
        return False
    return True


def release_lock(path: Path, token: str) -> None:
    """Releases the lock only if it is ours: a lock taken over belongs to another run."""
    try:
        if path.read_text(encoding="utf-8").strip() == token:
            path.unlink()
    except OSError:
        pass


def render(config: Config) -> bool:
    cmd = [sys.executable, str(HERE / "render.py")]
    if config.path is not None:
        cmd += ["--config", str(config.path)]
    return subprocess.run(cmd).returncode == 0


def _taken_over(lock: Path) -> int:
    print(f"{_iso(datetime.now(timezone.utc))} stopped: another run took over the lock ({lock})",
          file=sys.stderr, flush=True)
    return 1


def _run_locked(config: Config, select: Callable[[], tuple[dict, dict]]) -> int:
    """Under the lock: select() -> (plan -> None | job keys, plan -> local day of the mark); jobs in the
    order of jobs.enabled (platforms, then custom metrics), the mark of daily plans, render. The lock is
    taken: the turn is skipped, exit 0. The lock is taken over in the middle of the run: no further jobs,
    no mark and no render: the run that now holds the lock does them."""
    config.data_dir.mkdir(parents=True, exist_ok=True)
    lock = config.data_dir / LOCK_NAME
    token = acquire_lock(lock)
    if token is None:
        print(f"{_iso(datetime.now(timezone.utc))} skipped: another run is in progress ({lock})", flush=True)
        return 0
    try:
        todo, days = select()       # read under the lock: a neighbouring run has already updated it
        ok = True
        failed: dict[str, list[str]] = {plan: [] for plan in days}
        for job in jobs.enabled(config):
            if job.plan not in todo or (todo[job.plan] is not None and job.key not in todo[job.plan]):
                continue
            if not holds_lock(lock, token):
                return _taken_over(lock)
            try:
                passed = run_job(job, config)
            except Exception as e:  # one collector failing does not stop the others
                print(f"{_iso(datetime.now(timezone.utc))} {job.key}: {type(e).__name__}", file=sys.stderr, flush=True)
                passed = False
            if not passed and job.plan in failed:
                failed[job.plan].append(job.key)
            ok = ok and passed
        if not holds_lock(lock, token):
            return _taken_over(lock)
        _mark_done(config, days, failed, {plan for plan, keys in todo.items() if keys is not None})
        return 0 if render(config) and ok else 1
    finally:
        release_lock(lock, token)


def run_plans(config: Config, plans: list[str], now: datetime | None = None) -> int:
    """Whole plans (`run.py daily` …), then render; daily and site are marked done for the day of the start
    (not the end: a run across midnight does not close the next day). 0: everything collected and the page
    updated."""
    today = own_day(config, now or datetime.now(timezone.utc))
    return _run_locked(config, lambda: ({plan: None for plan in plans},
                                        {plan: today for plan in plans if plan in DAILY_PLANS}))


def run_auto(config: Config, now: datetime | None = None) -> int:
    """`auto`: what `due` says is due, then render. A daily plan is marked for its local day plan_day at
    the start."""
    now = now or datetime.now(timezone.utc)

    def select() -> tuple[dict, dict]:
        todo = due(config, now, _read_json(config.data_dir / SCHEDULE_NAME))
        return todo, {plan: plan_day(config, now, plan) for plan in todo if plan in DAILY_PLANS}

    return _run_locked(config, select)


def run_one(job: Job, config: Config, extra: list[str]) -> int:
    """One collector under the same lock as the plans: a manual run in the middle of the hourly one would
    open the same Telegram session ("database is locked"). The lock is taken: exit 3, no collector."""
    config.data_dir.mkdir(parents=True, exist_ok=True)
    lock = config.data_dir / LOCK_NAME
    token = acquire_lock(lock)
    if token is None:
        print(f"run.py: another run is in progress ({lock}) — try again in a minute", file=sys.stderr)
        return 3
    try:
        return 0 if run_job(job, config, extra) else 1
    finally:
        release_lock(lock, token)


def _inside(path: Path, folder: Path) -> bool:
    """path is folder itself or lies inside it; on Windows letter case does not matter, as for git there."""
    try:
        Path(os.path.normcase(path)).relative_to(os.path.normcase(folder))
    except ValueError:
        return False
    return True


def unignored_dirs(config: Config, root: Path | None = None) -> list[tuple[str, Path]]:
    """[paths] folders (data, out, secrets) inside the repository root (by default the folder of run.py) that
    .gitignore does not cover: not a GITIGNORED_DIRS folder at its root and not inside one. `git add .` would
    put such a folder into a commit: the snapshots, the page, or the key folder with the keys."""
    root = Path(root or HERE).resolve()          # config folders are already absolute: config.load resolves them
    return [(key, path) for key, path in (("data", config.data_dir), ("out", config.out_dir),
                                          ("secrets", config.secrets_dir))
            if _inside(path, root) and not any(_inside(path, root / name) for name in GITIGNORED_DIRS)]


def check(config: Config) -> int:
    """A summary for setup: sources, jobs, what is missing, the last snapshot. Secret files are
    not read, only checked to exist. 0: the enabled sources have everything; 1: something is
    missing or no source is enabled. A [paths] folder inside the repository that .gitignore
    does not cover gives a warning (GIT_WARNING); it does not change the exit code."""
    status = _read_json(config.data_dir / "status.json")
    print(f"config: {config.path or 'built in code'}")
    print(f"local day: UTC{config.utc_offset_hours:+g}; data: {config.data_dir}; page: {config.out_dir}")
    print(f"secrets: {config.secrets_dir}")
    for key, path in unignored_dirs(config):
        print(GIT_WARNING.format(key=key, path=path))
    active = jobs.enabled(config)
    if not active:
        print("no sources enabled — set enabled = true in the right [sources.<name>] table "
              "or add [[metrics]] to config.toml")
        return 1
    if config.metrics:
        # the job key metric-<key> is what `one` takes; the title helps to recognize the metric
        named = ", ".join(f'{jobs.metric_key(m)} "{m.title}"' for m in config.metrics)
        print(f"custom metrics: {named}")
    lacking: list[str] = []          # sources that lack something, in job order
    for job in active:
        gaps = jobs.missing_settings(job, config) + [f"file {name}" for name in jobs.missing_files(job, config)]
        entry = status.get(job.key) if isinstance(status.get(job.key), dict) else {}
        last = entry.get("last_ok") or "no snapshots"
        line = f"{job.key:16} {job.plan:7} last snapshot: {last}"
        if gaps:
            if job.source not in lacking:
                lacking.append(job.source)
            line += f"; missing: {', '.join(gaps)}"
        if entry.get("last_error"):
            line += f"; last error: {entry['last_error']}"
        print(line)
    for source in lacking:
        print(f"how to connect {source}: {_howto(source)}")
    off = [name for name in SOURCES if not config.enabled(name)]
    if off:
        print(f"disabled: {', '.join(off)}")
    return 1 if lacking else 0


def _howto(source: str) -> str:
    """Where to read how to connect a source: its page in docs, if there is one."""
    for doc in (f"docs/sources/{source}.md", f"docs/{source}.md"):
        if (HERE / doc).is_file():
            return doc
    return "config.example.toml"


def main(argv: list[str]) -> int:
    _utf8_output()
    config_path = None
    if len(argv) >= 2 and argv[0] == "--config":
        config_path, argv = argv[1], argv[2:]
    if not argv or argv[0] not in ("auto", "check", "one", *jobs.PLANS):
        print(USAGE, file=sys.stderr)
        return 2
    try:
        config = load(config_path)
    except ConfigError as e:
        print(f"run.py: {e}", file=sys.stderr)
        return 2
    command, rest = argv[0], argv[1:]
    if command == "check" and not rest:
        return check(config)
    if command == "one" and rest:
        job = jobs.find(config, rest[0])
        if job is None:
            print(USAGE, file=sys.stderr)
            return 2
        if not jobs.is_enabled(job, config):
            print(f"run.py: source {job.source} is disabled — set enabled = true in [sources.{job.source}] "
                  "of the config", file=sys.stderr)
            return 2
        return run_one(job, config, rest[1:])
    if command == "auto" and not rest:
        return run_auto(config)
    if command in jobs.PLANS and not rest:
        return run_plans(config, [command])
    print(USAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
