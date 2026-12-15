import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

import run
from conftest import NOW, make_config
from socialdash import jobs


def _script(tmp_path, body):
    p = tmp_path / "c.py"
    p.write_text(body, encoding="utf-8")
    return p


def _status(tmp_path):
    return json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))


def test_runner_appends_one_line_and_marks_ok(tmp_path):
    s = _script(tmp_path, 'import json;print(json.dumps({"v":1,"source":"x","captured_at":"2026-10-19T12:30:00+00:00","data":{"n":1},"errors":{}}))')
    assert run.run_collector("x", s, [], tmp_path, timeout=30, now=NOW)
    lines = (tmp_path / "x.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["data"] == {"n": 1}
    assert _status(tmp_path)["x"]["last_ok"] and _status(tmp_path)["x"]["last_error"] is None


def test_runner_passes_args_and_keeps_non_ascii(tmp_path):
    """The arguments reach the collector, and non-ASCII snapshot text reaches the file on any OS: the runner
    turns on UTF-8 for the collector, otherwise on Windows stdout would use the system code page."""
    s = _script(tmp_path, 'import json,sys;print(json.dumps({"data":{"args":sys.argv[1:],"text":"こんにちは — é"}}, ensure_ascii=False))')
    assert run.run_collector("a", s, ["count", "--channel", "x"], tmp_path, timeout=30, now=NOW)
    data = json.loads((tmp_path / "a.jsonl").read_text(encoding="utf-8"))["data"]
    assert data == {"args": ["count", "--channel", "x"], "text": "こんにちは — é"}


def test_runner_rejects_non_json_and_nonzero(tmp_path):
    for body in ['print("hello")', 'import sys;print("{}");sys.exit(3)', 'print("[1, 2]")']:
        assert not run.run_collector("y", _script(tmp_path, body), [], tmp_path, timeout=30, now=NOW)
    assert not (tmp_path / "y.jsonl").exists()
    assert _status(tmp_path)["y"]["last_error"]


def test_runner_failure_keeps_last_ok(tmp_path):
    ok = _script(tmp_path, 'print("{}")')
    assert run.run_collector("k", ok, [], tmp_path, timeout=30, now=NOW)
    later = datetime(2026, 10, 19, 13, 30, tzinfo=timezone.utc)
    assert not run.run_collector("k", _script(tmp_path, 'import sys;sys.exit(1)'), [], tmp_path, timeout=30, now=later)
    entry = _status(tmp_path)["k"]
    assert entry == {"last_ok": "2026-10-19T12:30:00+00:00", "last_error": "exit 1",
                     "last_error_at": "2026-10-19T13:30:00+00:00"}


def test_runner_status_truncates_and_scrubs(tmp_path):
    s = _script(tmp_path, 'import sys;sys.stderr.write("x"*5000+" https://graph.facebook.com/v26.0/me?access_token=EAAB123secret\\nBoom\\n");sys.exit(1)')
    run.run_collector("z", s, [], tmp_path, timeout=30, now=NOW)
    err = _status(tmp_path)["z"]["last_error"]
    assert len(err) <= 300 and "EAAB123secret" not in err and "access_token" not in err


def test_scrub_hides_url_and_secrets_on_last_line():
    url_line = "HTTPError 400 for url: https://graph.facebook.com/v26.0/me?access_token=EAAB123secret"
    assert run.scrub(("noise\n" + url_line + "\n\n").encode()) == "HTTPError 400 for url: <url>"
    assert run.scrub(b"fail token=abc123 KEY=k-1 hash=h-2") == "fail token=<hidden> KEY=<hidden> hash=<hidden>"
    assert run.scrub(("y" * 1000 + "\n").encode()) == "y" * 300
    assert run.scrub(b"") == ""


@pytest.mark.parametrize("line, expected", [
    # an OSError repr string: Windows folders with a space in the user name go, the file name and quotes stay
    (r"FileNotFoundError: [Errno 2] No such file or directory: 'C:\\Users\\José Núñez\\sd\\secrets\\x.json'",
     "FileNotFoundError: [Errno 2] No such file or directory: 'x.json'"),
    (r"no file C:\Users\José Núñez\sd\a.json — copy docs/setup.md",
     "no file a.json — copy docs/setup.md"),
    ("PermissionError: [Errno 13] Permission denied: '/home/someone/sd/data/status.json'",
     "PermissionError: [Errno 13] Permission denied: 'status.json'"),
    ("can't open file /Users/someone/sd/collectors/x.py: [Errno 2]", "can't open file x.py: [Errno 2]"),
    ("error C:/Program Files (x86)/Python/python.exe; retry", "error python.exe; retry"),
    (r"no access to \\server\share\dir\file.txt", "no access to file.txt"),
    ("folder /tmp/abc/ is empty, see /var/log/x.log", "folder <path> is empty, see x.log"),
    # an API path in a service response and a relative document path are not places on the disk
    ("HTTPError HTTP 404: /v1/stats; docs/sources/habr.md", "HTTPError HTTP 404: /v1/stats; docs/sources/habr.md"),
    ("time 12:30, file c:/x.json", "time 12:30, file x.json"),
])
def test_scrub_keeps_only_file_name_of_absolute_paths(line, expected):
    """The second guard after collectors writing only the file name: the folders of a path hold the user name."""
    assert run.scrub(line.encode("utf-8")) == expected


def test_runner_status_has_no_folders_of_paths_from_stderr(tmp_path):
    s = _script(tmp_path, r'import sys;sys.stderr.write("open C:\\Users\\José Núñez\\keys\\k.json failed\n");sys.exit(1)')
    assert not run.run_collector("p", s, [], tmp_path, timeout=30, now=NOW)
    assert _status(tmp_path)["p"]["last_error"] == "open k.json failed"


def test_runner_passes_env_to_collector_not_its_command_line(tmp_path):
    """A custom metric's address (it may hold a key) reaches the collector through the environment: any user of
    the machine sees a process command line (ps). The runner's own environment does not change."""
    s = _script(tmp_path, 'import json,os,sys;print(json.dumps({"data":{"argv":sys.argv[1:],'
                          '"url":os.environ.get("SOCIALDASH_METRIC_URL")}}))')
    url = "https://api.example.com/v1/stats?api_key=ENV-SECRET-1"
    assert run.run_collector("m", s, ["--url-from-env"], tmp_path, timeout=30, now=NOW,
                             env={"SOCIALDASH_METRIC_URL": url})
    data = json.loads((tmp_path / "m.jsonl").read_text(encoding="utf-8"))["data"]
    assert data == {"argv": ["--url-from-env"], "url": url}
    assert "SOCIALDASH_METRIC_URL" not in os.environ


def test_run_job_gives_job_env_to_collector(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(run, "run_collector", lambda key, script, args, data_dir, **kw: calls.append((args, kw["env"])) or True)
    job = jobs.Job("metric-x", "metrics", "metric.py", "daily", 60, "X", argv=("--url-from-env",),
                   env=(("SOCIALDASH_METRIC_URL", "https://api.example.com/x"),))
    assert run.run_job(job, _config(tmp_path, {}))
    assert calls == [(["--url-from-env"], {"SOCIALDASH_METRIC_URL": "https://api.example.com/x"})]


def test_runner_timeout_is_failure(tmp_path):
    s = _script(tmp_path, 'import time;time.sleep(5)')
    assert not run.run_collector("t", s, [], tmp_path, timeout=1, now=NOW)
    assert _status(tmp_path)["t"]["last_error"] == "timeout 1s"


# --- jobs from the config ---

def _config(tmp_path, sources):
    return make_config(tmp_path, sources, paths={"data": "data", "secrets": "secrets", "out": "out"})


def test_job_without_setting_or_secret_is_not_launched(tmp_path, monkeypatch):
    """A required setting or key file is missing: the collector does not start, and the reason
    sits in status.json, where both `check` and the health row on the page show it."""
    launched = []
    monkeypatch.setattr(run, "run_collector", lambda *a, **kw: launched.append(a) or True)
    config = _config(tmp_path, {"habr": {}, "youtube": {}})
    assert not run.run_job(jobs.BY_KEY["habr"], config)
    assert not run.run_job(jobs.BY_KEY["youtube"], config)
    status = _status(config.data_dir)
    assert status["habr"]["last_error"] == "not set in the config: sources.habr.login"
    assert status["youtube"]["last_error"] == "missing in the secrets folder: youtube.json"
    assert launched == []


def test_job_launches_collector_with_config_args_and_extra(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(run, "run_collector",
                        lambda key, script, args, data_dir, **kw: calls.append((key, script.name, args, data_dir, kw["timeout"])) or True)
    config = _config(tmp_path, {"habr": {"login": "example_user"}})
    assert run.run_job(jobs.BY_KEY["habr"], config, ["--verbose"])
    assert calls == [("habr", "habr.py", ["--login", "example_user", "--verbose"], config.data_dir, 120 + run.GRACE)]


def test_one_runs_single_job_without_render(tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_text('[sources.habr]\nlogin = "example_user"\n', encoding="utf-8")
    calls = []
    monkeypatch.setattr(run, "run_job", lambda job, config, extra=None: calls.append((job.key, extra)) or True)
    monkeypatch.setattr(run, "render", lambda config: pytest.fail("one does not render"))
    cfg = ["--config", str(tmp_path / "config.toml")]
    assert run.main(cfg + ["one", "habr"]) == 0
    assert run.main(cfg + ["one", "habr", "--days", "3"]) == 0
    assert calls == [("habr", []), ("habr", ["--days", "3"])]
    assert run.main(cfg + ["one", "telegram"]) == 2          # the source is disabled in the config
    assert run.main(cfg + ["one", "nope"]) == 2              # no such job
    assert run.main(cfg + ["bogus"]) == 2
    assert run.main(["--config", str(tmp_path / "missing.toml"), "check"]) == 2


def test_plan_runs_enabled_jobs_in_order_then_renders(tmp_path, monkeypatch):
    order = []
    monkeypatch.setattr(run, "run_job", lambda job, config, extra=None: order.append(job.key) or job.key != "telegram-stats")
    monkeypatch.setattr(run, "render", lambda config: order.append("render") or True)
    config = _config(tmp_path, {"telegram": {"channel": "x"}, "habr": {"login": "y"}, "site": {"property": "1"}})
    assert run.run_plans(config, ["daily"]) == 1             # one job failed: exit 1, but render ran
    assert order == ["telegram-stats", "habr", "render"]
    order.clear()
    assert run.run_plans(config, ["hourly", "site"]) == 0
    assert order == ["telegram", "ga4", "render"]
    assert not (config.data_dir / run.LOCK_NAME).exists()    # the lock is released


def test_plan_survives_crashing_job(tmp_path, monkeypatch):
    def boom(job, config, extra=None):
        if job.key == "telegram":
            raise RuntimeError("broken")
        return True
    rendered = []
    monkeypatch.setattr(run, "run_job", boom)
    monkeypatch.setattr(run, "render", lambda config: rendered.append(1) or True)
    config = _config(tmp_path, {"telegram": {"channel": "x"}, "linkedin": {"profile_url": "u"}})
    assert run.run_plans(config, ["hourly"]) == 1 and rendered == [1]


def test_plan_skips_when_another_run_holds_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(run, "run_job", lambda *a, **kw: pytest.fail("no jobs under someone else's lock"))
    monkeypatch.setattr(run, "render", lambda config: pytest.fail("and no render"))
    config = _config(tmp_path, {"habr": {"login": "y"}})
    config.data_dir.mkdir(parents=True)
    lock = config.data_dir / run.LOCK_NAME
    lock.write_text("1\n")
    assert run.run_plans(config, ["daily"]) == 0 and lock.exists()


def test_one_takes_the_same_lock_as_plans(tmp_path, monkeypatch):
    """A manual run does not go in the middle of a scheduled one: both would open the same Telegram session."""
    (tmp_path / "config.toml").write_text('[sources.habr]\nlogin = "y"\n', encoding="utf-8")
    cfg = ["--config", str(tmp_path / "config.toml")]
    seen = []
    lock = tmp_path / "data" / run.LOCK_NAME
    monkeypatch.setattr(run, "run_job", lambda job, config, extra=None: seen.append(lock.exists()) or True)
    assert run.main(cfg + ["one", "habr"]) == 0
    assert seen == [True] and not lock.exists()              # the lock was held during the run and released
    lock.write_text("1\n")
    assert run.main(cfg + ["one", "habr"]) == 3 and seen == [True] and lock.exists()


def test_stale_lock_is_taken_over(tmp_path):
    lock = tmp_path / run.LOCK_NAME
    lock.write_text("1\n")
    assert run.acquire_lock(lock) is None
    old = time.time() - run.LOCK_STALE_S - 60
    os.utime(lock, (old, old))
    token = run.acquire_lock(lock)
    assert token and lock.read_text().strip() == token and token.split()[0] == str(os.getpid())
    assert [p.name for p in tmp_path.iterdir()] == [run.LOCK_NAME]     # the abandoned lock left no traces


def _stale(lock, text):
    lock.write_text(text + "\n", encoding="utf-8")
    old = time.time() - run.LOCK_STALE_S - 60
    os.utime(lock, (old, old))


def test_lock_is_released_only_by_its_owner(tmp_path):
    """Run A slept in the middle of its work longer than LOCK_STALE_S, and B took over its lock. A wakes up,
    does not release B's lock and knows the lock is no longer its own."""
    lock = tmp_path / run.LOCK_NAME
    a = run.acquire_lock(lock)
    old = time.time() - run.LOCK_STALE_S - 60
    os.utime(lock, (old, old))
    b = run.acquire_lock(lock)
    assert a and b and a != b
    assert not run.holds_lock(lock, a) and run.holds_lock(lock, b)
    run.release_lock(lock, a)
    assert lock.read_text().strip() == b                     # B's lock is in place
    run.release_lock(lock, b)
    assert not lock.exists()


def test_holds_lock_refreshes_its_time(tmp_path):
    """A long run refreshes the lock before every job, so nobody takes it as abandoned."""
    lock = tmp_path / run.LOCK_NAME
    token = run.acquire_lock(lock)
    old = time.time() - run.LOCK_STALE_S - 60
    os.utime(lock, (old, old))
    assert run.holds_lock(lock, token) and run.acquire_lock(lock) is None


def test_stale_takeover_puts_back_a_lock_set_meanwhile(tmp_path, monkeypatch):
    """Between the "lock is abandoned" check and moving it away, a neighbour set its own lock: the moved
    lock goes back, and the run skips its turn instead of removing a live lock."""
    lock = tmp_path / run.LOCK_NAME
    _stale(lock, "1 dead")
    real_rename = os.rename

    def neighbour_first(src, dst):
        lock.write_text("2 alive\n", encoding="utf-8")      # the neighbour took the lock first
        real_rename(src, dst)

    monkeypatch.setattr(run.os, "rename", neighbour_first)
    assert run.acquire_lock(lock) is None
    assert lock.read_text(encoding="utf-8").strip() == "2 alive"
    assert [p.name for p in tmp_path.iterdir()] == [run.LOCK_NAME]


def test_run_stops_when_its_lock_is_taken_over(tmp_path, monkeypatch):
    """The lock is taken over in the middle of the run: no further jobs, no mark and no render, and the other
    run's lock stays."""
    config = _config(tmp_path, {"telegram": {"channel": "x"}, "habr": {"login": "y"}})
    lock = config.data_dir / run.LOCK_NAME
    ran = []

    def job_then_takeover(job, config, extra=None):
        ran.append(job.key)
        lock.write_text("2 other\n", encoding="utf-8")
        return True

    monkeypatch.setattr(run, "run_job", job_then_takeover)
    monkeypatch.setattr(run, "render", lambda config: pytest.fail("the run that holds the lock renders"))
    assert run.run_plans(config, ["daily"]) == 1
    assert ran == ["telegram-stats"] and lock.read_text(encoding="utf-8").strip() == "2 other"
    assert not (config.data_dir / run.SCHEDULE_NAME).exists()


# --- the `auto` schedule ---

def _at(clock: str, offset: float = 7, day: int = 19) -> datetime:
    """The UTC moment when the local clock (UTC+offset) shows `clock` on day.10.2026."""
    hours, minutes = map(int, clock.split(":"))
    return datetime(2026, 10, day, hours, minutes, tzinfo=timezone(timedelta(hours=offset))).astimezone(timezone.utc)


def _full(*plans):
    return {plan: None for plan in ("hourly", *plans)}


def test_due_daily_and_site_once_a_day_after_their_time(tmp_path):
    config = _config(tmp_path, {"habr": {"login": "y"}})      # daily_at 00:45, site_at 12:45, UTC+7
    yesterday = {"daily": "2026-10-18", "site": "2026-10-18"}
    assert run.due(config, _at("00:30"), yesterday) == _full()
    assert run.due(config, _at("00:45"), yesterday) == _full("daily")
    assert run.due(config, _at("09:10"), yesterday) == _full("daily")       # the laptop was opened in the morning
    assert run.due(config, _at("13:00"), yesterday) == _full("daily", "site")
    assert run.due(config, _at("13:00"), {"daily": "2026-10-19", "site": "2026-10-18"}) == _full("site")
    assert run.due(config, _at("13:00"), {"daily": "2026-10-19", "site": "2026-10-19"}) == _full()
    # never marked (the first run) or a broken mark: the time is missed, the plan goes at once
    assert run.due(config, _at("00:30"), {}) == _full("daily", "site")
    assert run.due(config, _at("13:00"), {"daily": "2026-W43-1", "site": 7}) == _full("daily", "site")


def test_missed_yesterday_slot_is_caught_up_before_todays_time(tmp_path):
    """The machine did not run after site_at yesterday: the site for yesterday's time goes on the first
    morning run, today's after site_at."""
    config = _config(tmp_path, {"habr": {"login": "y"}})
    done = {"daily": "2026-10-19", "site": "2026-10-17"}
    assert run.due(config, _at("09:00"), done) == _full("site")
    assert run.plan_day(config, _at("09:00"), "site") == "2026-10-18"
    assert run.due(config, _at("10:00"), {**done, "site": "2026-10-18"}) == _full()
    assert run.due(config, _at("13:00"), {**done, "site": "2026-10-18"}) == _full("site")


def _auto_week(tmp_path, monkeypatch, hours: list[str], fail=lambda key, when: False):
    """`auto` at every hour of `hours` for 7 days in a row (from 13 Oct); -> {job: number of runs}."""
    config = _config(tmp_path, {"habr": {"login": "y"}, "site": {"property": "1"}})
    runs: dict[str, int] = {}
    clock = {}
    monkeypatch.setattr(run, "render", lambda config: True)

    def job(job, config, extra=None):
        runs[job.key] = runs.get(job.key, 0) + 1
        return not fail(job.key, clock["now"])

    monkeypatch.setattr(run, "run_job", job)
    for day in range(13, 20):
        for hour in hours:
            clock["now"] = _at(hour, day=day)
            run.run_auto(config, clock["now"])
    return runs, config


def test_laptop_on_only_in_the_morning_still_collects_site_daily(tmp_path, monkeypatch):
    runs, _ = _auto_week(tmp_path, monkeypatch, ["08:50", "09:50", "10:50", "11:50"])
    assert runs == {"habr": 7, "ga4": 7}


def test_always_on_machine_runs_each_daily_plan_once_a_day(tmp_path, monkeypatch):
    runs, config = _auto_week(tmp_path, monkeypatch, [f"{h:02}:50" for h in range(24)])
    # the first turn on 13 Oct at 00:50 also catches up the site for 12 Oct (never marked), then once a day
    assert runs == {"habr": 7, "ga4": 8}
    done = json.loads((config.data_dir / run.SCHEDULE_NAME).read_text(encoding="utf-8"))
    assert done == {"daily": "2026-10-19", "site": "2026-10-19"}


def test_failed_daily_job_is_retried_in_next_runs_of_the_same_day(tmp_path, monkeypatch):
    """The laptop woke up before the network: the daily jobs failed. The next turn of the same day repeats
    only the failed ones, MAX_TRIES runs at most."""
    config = _config(tmp_path, {"habr": {"login": "y"}, "youtube": {}})
    ran = []
    broken = {"habr", "youtube"}
    monkeypatch.setattr(run, "render", lambda config: True)
    monkeypatch.setattr(run, "run_job", lambda job, config, extra=None: ran.append(job.key) or job.key not in broken)
    schedule = config.data_dir / run.SCHEDULE_NAME
    assert run.run_auto(config, _at("08:50")) == 1
    assert sorted(ran) == ["habr", "youtube"]
    retry = json.loads(schedule.read_text(encoding="utf-8"))["retry"]["daily"]
    assert retry == {"day": "2026-10-19", "keys": ["youtube", "habr"], "tries": 1}
    broken = {"youtube"}                                      # the network is up, YouTube still fails
    ran.clear()
    assert run.run_auto(config, _at("09:50")) == 1 and sorted(ran) == ["habr", "youtube"]
    ran.clear()
    assert run.run_auto(config, _at("10:50")) == 1 and ran == ["youtube"]   # the third and last run
    ran.clear()
    assert run.run_auto(config, _at("11:50")) == 0 and ran == []
    done = json.loads(schedule.read_text(encoding="utf-8"))
    assert done == {"daily": "2026-10-19", "site": "2026-10-18"} and run.MAX_TRIES == 3
    # the next day the whole plan goes (and the site for yesterday's time: the machine was off after 12:45)
    assert run.due(config, _at("08:50", day=20), done) == _full("daily", "site")


def test_successful_retry_clears_it(tmp_path, monkeypatch):
    config = _config(tmp_path, {"habr": {"login": "y"}})
    outcome = {"habr": False}
    monkeypatch.setattr(run, "render", lambda config: True)
    monkeypatch.setattr(run, "run_job", lambda job, config, extra=None: outcome.get(job.key, True))
    run.run_auto(config, _at("08:50"))
    outcome["habr"] = True
    assert run.run_auto(config, _at("09:50")) == 0
    done = json.loads((config.data_dir / run.SCHEDULE_NAME).read_text(encoding="utf-8"))
    assert "retry" not in done and run.due(config, _at("10:50"), done) == _full()


def test_run_crossing_midnight_marks_the_day_it_started(tmp_path, monkeypatch):
    """A run started at 23:58 and ended after midnight: the day of the start is marked, so the next day
    gets its own daily and site."""
    config = _config(tmp_path, {"habr": {"login": "y"}, "site": {"property": "1"}})
    monkeypatch.setattr(run, "render", lambda config: True)
    monkeypatch.setattr(run, "run_job", lambda job, config, extra=None: True)
    assert run.run_auto(config, _at("23:58")) == 0
    done = json.loads((config.data_dir / run.SCHEDULE_NAME).read_text(encoding="utf-8"))
    assert done == {"daily": "2026-10-19", "site": "2026-10-19"}
    assert run.due(config, _at("00:50", day=20), done) == _full("daily")
    assert run.due(config, _at("13:50", day=20), done) == _full("daily", "site")


@pytest.mark.parametrize("offset, clock, day, plan_days", [
    (-5, "00:40", 19, ("2026-10-18", "2026-10-18")),
    (-5, "00:50", 19, ("2026-10-19", "2026-10-18")),
    (-5, "23:30", 19, ("2026-10-19", "2026-10-19")),
    (5.5, "00:44", 19, ("2026-10-18", "2026-10-18")),
    (5.5, "12:45", 19, ("2026-10-19", "2026-10-19")),
    (-9.5, "13:00", 19, ("2026-10-19", "2026-10-19")),
])
def test_plan_day_follows_negative_and_fractional_offsets(tmp_path, offset, clock, day, plan_days):
    config = make_config(tmp_path, {"habr": {"login": "y"}}, utc_offset_hours=offset)
    now = _at(clock, offset, day)
    assert (run.plan_day(config, now, "daily"), run.plan_day(config, now, "site")) == plan_days
    assert run.own_day(config, now) == f"2026-10-{day}"


def test_explicit_plan_marks_today_even_before_its_time(tmp_path, monkeypatch):
    """`run.py site` at 10:00 marks the site for today, and `auto` does not repeat it that day."""
    config = _config(tmp_path, {"site": {"property": "1"}})
    monkeypatch.setattr(run, "render", lambda config: True)
    monkeypatch.setattr(run, "run_job", lambda job, config, extra=None: True)
    assert run.run_plans(config, ["site"], _at("10:00")) == 0
    done = json.loads((config.data_dir / run.SCHEDULE_NAME).read_text(encoding="utf-8"))
    assert done == {"site": "2026-10-19"}
    assert "site" not in run.due(config, _at("13:00"), done)


def test_auto_marks_daily_plans_done_for_own_day(tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_text('utc_offset_hours = 7\n[sources.habr]\nlogin = "y"\n', encoding="utf-8")
    ran = []
    monkeypatch.setattr(run, "run_job", lambda job, config, extra=None: ran.append(job.key) or True)
    monkeypatch.setattr(run, "render", lambda config: True)
    assert run.main(["--config", str(tmp_path / "config.toml"), "auto"]) == 0
    done = json.loads((tmp_path / "data" / run.SCHEDULE_NAME).read_text(encoding="utf-8"))
    assert set(done) == {"daily", "site"} and all(len(day) == 10 for day in done.values())
    assert ran == ["habr"]                                   # the first run: the daily plan goes at once


# --- check ---

def test_check_reports_gaps_without_reading_secrets(tmp_path, capsys):
    config = _config(tmp_path, {"habr": {"login": "y"}, "youtube": {}})
    assert run.check(config) == 1
    out = capsys.readouterr().out
    assert "file youtube.json" in out and "habr" in out and "disabled: threads" in out
    # for a newcomer: where the key folder is and where to read how to connect a source that lacks keys
    assert f"secrets: {config.secrets_dir}" in out and f"how to connect youtube: {run._howto('youtube')}" in out
    assert "how to connect habr" not in out
    config.secrets_dir.mkdir()
    (config.secrets_dir / "youtube.json").write_text('{"refresh_token": "SECRET-VALUE"}', encoding="utf-8")
    assert run.check(config) == 0
    assert "SECRET-VALUE" not in capsys.readouterr().out
    assert run.check(_config(tmp_path, {})) == 1             # nothing enabled


def test_gitignored_dirs_are_the_folders_gitignore_closes():
    """check says nothing about GITIGNORED_DIRS folders: each must be covered by a /<name>/ line in .gitignore."""
    lines = (run.HERE / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert all(f"/{name}/" in lines for name in run.GITIGNORED_DIRS)
    assert {"data", "out", "secrets"} <= set(run.GITIGNORED_DIRS)


def test_unignored_dirs_are_folders_inside_repo_outside_gitignore(tmp_path):
    repo = tmp_path / "repo"
    paths = {"data": str(repo / "data" / "sub"), "out": str(repo / "site"), "secrets": str(tmp_path / "keys")}
    config = make_config(tmp_path, {}, paths=paths)
    assert run.unignored_dirs(config, repo) == [("out", config.out_dir)]
    paths = {"data": str(repo), "out": str(repo / "out"), "secrets": str(repo / "my-keys")}
    config = make_config(tmp_path, {}, paths=paths)
    assert run.unignored_dirs(config, repo) == [("data", config.data_dir), ("secrets", config.secrets_dir)]
    assert run.unignored_dirs(make_config(repo, {}), repo) == []       # default names at the root


def test_check_warns_about_folder_git_would_commit_without_changing_code(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(run, "HERE", tmp_path)
    config = make_config(tmp_path, {"habr": {"login": "y"}}, paths={"secrets": "keys"})
    assert run.check(config) == 0
    out = capsys.readouterr().out
    assert run.GIT_WARNING.format(key="secrets", path=config.secrets_dir) in out
    assert "paths.data" not in out and "paths.out" not in out
    assert run.check(_config(tmp_path, {"habr": {"login": "y"}})) == 0
    assert "warning" not in capsys.readouterr().out
