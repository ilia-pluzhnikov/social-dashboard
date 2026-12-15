"""Collection jobs: one list for the runner (what to run and how) and for health (what to expect, how often).

A job is one run of a collector from collectors/ that appends a snapshot to data/<key>.jsonl.
A collector is a self-contained file: the runner passes everything it needs as command-line
arguments, built here from the config. The exception is a custom metric's address: it may carry a
key, and any user of the machine can see a process's command line (ps), so the address reaches the
collector through an environment variable (Job.env, METRIC_URL_ENV). One flag convention for all
collectors:

    --creds PATH          JSON file with the source's keys (in the secrets folder)
    --utc-offset HOURS    "local day": offset from UTC, a number (may be fractional)
    other flags           the source's settings from its config table

A new source is a line in JOBS, a file in collectors/ and a block in socialdash/blocks/ (docs/new-source.md).

Custom metrics ([[metrics]] tables of the config) are jobs that JOBS does not hold: there are as many
as the person has metrics, so they are built from the config (metric_jobs). The runner and health get
jobs only through enabled(config) and find(config, key), which return static and dynamic jobs together.

Job titles are page labels: English, marked with N_, shown through page_title(); a bare platform
name needs no translation.
"""
import json
from dataclasses import dataclass, field

from .config import Config, Metric
from .i18n import N_, t

PLANS = ("hourly", "daily", "site")
METRIC_PREFIX = "metric-"       # job and snapshot file of a custom metric: data/metric-<key>.jsonl
METRIC_SOURCE = "metrics"       # "source" of [[metrics]] jobs: on while the table is in the config
METRIC_SCRIPT = "metric.py"
# environment variable with a custom metric's address (collector flag --url-from-env; URL_ENV in collectors/metric.py)
METRIC_URL_ENV = "SOCIALDASH_METRIC_URL"
# seconds per run: the collector itself fits a request into 30 s and a command into 40 s, and still reports why
METRIC_TIMEOUT = 60


@dataclass(frozen=True)
class Job:
    key: str                                    # data/<key>.jsonl and the health row
    source: str                                 # the config table [sources.<source>]
    script: str                                 # file in collectors/
    plan: str                                   # hourly | daily | site
    timeout: int                                # seconds per run: longer and the runner kills the collector
    title: str                                  # label of the health row; on the page — page_title()
    stale_h: int = 26                           # a snapshot older than this makes the health row "stale"
    mode: tuple[str, ...] = ()                  # positional arguments of the collector
    files: tuple[tuple[str, str], ...] = ()     # (flag, name in the secrets folder): the path goes in the flag
    needs: tuple[str, ...] = ()                 # secret files without which running is pointless
    settings: tuple[tuple[str, str], ...] = ()  # (source setting, flag), required
    optional: tuple[tuple[str, str], ...] = ()  # the same, optional: no setting, no flag
    utc_offset: bool = False                    # pass --utc-offset
    # ready arguments not from the source table (custom metric); not in repr: the person's command is there
    argv: tuple[str, ...] = field(default=(), repr=False)
    # collector environment on top of the runner's: (name, value). A custom metric's address goes here,
    # not into argv: every user of the machine sees the command line. Not in repr: the person's url
    env: tuple[tuple[str, str], ...] = field(default=(), repr=False)


def _files(name: str) -> dict:
    return {"files": (("--creds", name),), "needs": (name,)}


_TELEGRAM = {"files": (("--creds", "telegram.json"), ("--session", "telegram")),   # Telethon appends .session
             "needs": ("telegram.json", "telegram.session"),
             "settings": (("channel", "--channel"),)}
_LINKEDIN = {**_files("apify.json"), "settings": (("profile_url", "--profile-url"),),
             "optional": (("max_usd", "--max-usd"),)}

JOBS: tuple[Job, ...] = (
    Job("threads", "threads", "threads_insights.py", "daily", 120, N_("Threads — followers and reactions"),
        utc_offset=True, **_files("threads.json")),
    # daily, not hourly: a snapshot carries every post of 90 days, an hourly history would grow
    # by hundreds of megabytes a year, and daily freshness is enough for the page windows
    Job("threads-posts", "threads", "threads_posts.py", "daily", 180, N_("Threads — posts"),
        **_files("threads.json")),
    Job("telegram", "telegram", "telegram.py", "hourly", 120, N_("Telegram — subscribers"),
        mode=("count",), **_TELEGRAM),
    Job("telegram-stats", "telegram", "telegram.py", "daily", 300, N_("Telegram — statistics"),
        mode=("stats",), **_TELEGRAM),
    Job("linkedin", "linkedin", "linkedin.py", "daily", 360, "LinkedIn", mode=("profile",), **_LINKEDIN),
    Job("linkedin-posts", "linkedin", "linkedin.py", "daily", 360, N_("LinkedIn — posts"),
        mode=("posts",), **_LINKEDIN),
    Job("apify", "linkedin", "apify.py", "hourly", 90, N_("Apify — usage"), **_files("apify.json")),
    Job("instagram", "instagram", "instagram.py", "hourly", 120, N_("Instagram — profile"),
        mode=("profile",), utc_offset=True, **_files("instagram.json")),
    Job("instagram-daily", "instagram", "instagram.py", "daily", 300, N_("Instagram — reach and posts"),
        mode=("daily",), utc_offset=True, **_files("instagram.json")),
    Job("youtube", "youtube", "youtube.py", "daily", 180, "YouTube", **_files("youtube.json")),
    Job("bluesky", "bluesky", "bluesky.py", "daily", 150, "Bluesky", settings=(("handle", "--handle"),)),
    Job("habr", "habr", "habr.py", "daily", 120, N_("Habr"), settings=(("login", "--login"),)),
    Job("ga4", "site", "ga4.py", "site", 180, N_("Site — Google Analytics"), utc_offset=True,
        settings=(("property", "--property"),), optional=(("events", "--events"),),
        **_files("ga4.json")),
)

BY_KEY: dict[str, Job] = {job.key: job for job in JOBS}


def metric_key(metric: Metric) -> str:
    """Key of a custom metric's job, snapshot file and health row: metric-<key>."""
    return METRIC_PREFIX + metric.key


def metric_job(metric: Metric, config: Config) -> Job:
    """Job of a custom metric: plan from the config, METRIC_TIMEOUT, the card title as the label, the
    health threshold of daily platforms (26 h). The secret file goes through files/needs: check and run_job
    see whether it exists, as for platforms. The address goes into env (METRIC_URL_ENV) and the collector
    gets --url-from-env: the command line has no address."""
    argv = ["--key", metric.key]
    env: tuple[tuple[str, str], ...] = ()
    if metric.url is not None:
        # --path=…: otherwise argparse would take a path starting with "-" for a flag
        argv += ["--url-from-env", f"--path={metric.path}"]
        env = ((METRIC_URL_ENV, metric.url),)
        if metric.header is not None:
            argv += ["--header", metric.header]
    else:
        # the config's folder is the command's working folder: the person's relative paths start at config.toml
        argv += ["--command", json.dumps(list(metric.command or ())), "--cwd", str(config.base_dir)]
    files = (("--creds", metric.secret),) if metric.secret else ()
    return Job(metric_key(metric), METRIC_SOURCE, METRIC_SCRIPT, metric.plan, METRIC_TIMEOUT, metric.title,
               files=files, needs=tuple(name for _, name in files), argv=tuple(argv), env=env)


def page_title(job: Job) -> str:
    """The job's label on the page: a static job's title in the page language, a custom metric's title
    (the person's own text) as is."""
    return job.title if job.source == METRIC_SOURCE else t(job.title)


def metric_jobs(config: Config) -> list[Job]:
    """One job per custom metric, in config order."""
    return [metric_job(metric, config) for metric in config.metrics]


def is_enabled(job: Job, config: Config) -> bool:
    """A job is on when its source is on; a custom metric while its table is in the config."""
    return job.source == METRIC_SOURCE or config.enabled(job.source)


def enabled(config: Config, plan: str | None = None) -> list[Job]:
    """Jobs of enabled sources in JOBS order, then custom metrics in config order; plan — only that plan."""
    return [job for job in [*JOBS, *metric_jobs(config)]
            if is_enabled(job, config) and (plan is None or job.plan == plan)]


def find(config: Config, key: str) -> Job | None:
    """Job by key: static (a disabled source's too) or a custom metric's; none -> None."""
    return BY_KEY.get(key) or next((job for job in metric_jobs(config) if job.key == key), None)


def _text(value) -> str | None:
    """A setting's value for the command line: a string, a number or a list of strings joined by commas."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (list, tuple)):
        parts = [str(v).strip() for v in value if not isinstance(v, bool) and str(v).strip()]
        return ",".join(parts) or None
    return str(value).strip() or None


def missing_settings(job: Job, config: Config) -> list[str]:
    """Required settings of the job missing from the config, like sources.telegram.channel."""
    table = config.source(job.source)
    return [f"sources.{job.source}.{name}" for name, _ in job.settings if _text(table.get(name)) is None]


def missing_files(job: Job, config: Config) -> list[str]:
    """Names of the job's secret files missing from the secrets folder (the files are not read)."""
    return [name for name in job.needs if not config.secret(name).is_file()]


def blocker(job: Job, config: Config) -> str | None:
    """Why the job will not run: a required setting or key file is missing; nothing missing -> None.
    The runner writes this text to status.json instead of a run, and the page shows it until snapshots
    appear. A diagnostic: English in every page language."""
    lacking = missing_settings(job, config)
    if lacking:
        return f"not set in the config: {', '.join(lacking)}"
    absent = missing_files(job, config)
    if absent:
        return f"missing in the secrets folder: {', '.join(absent)}"
    return None


def args(job: Job, config: Config) -> list[str]:
    """Collector arguments: mode, secret paths, source settings, the job's ready arguments, day offset."""
    table = config.source(job.source)
    out = list(job.mode)
    for flag, name in job.files:
        out += [flag, str(config.secret(name))]
    for name, flag in job.settings + job.optional:
        value = _text(table.get(name))
        if value is not None:
            out += [flag, value]
    out += job.argv
    if job.utc_offset:
        out += ["--utc-offset", f"{config.utc_offset_hours:g}"]
    return out
