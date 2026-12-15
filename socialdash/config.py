"""Dashboard config: one config.toml next to the code (stdlib tomllib, Python 3.11+).

    title = "My dashboard"
    language = "en"               # page language: en or a locales/<code>.json
    utc_offset_hours = 3          # "local day": a fixed offset from UTC

    [paths]                       # optional; relative paths start at the config's folder
    data = "data"                 # snapshots data/<key>.jsonl and status.json
    out = "out"                   # the finished page: any static server can serve it
    secrets = "secrets"           # keys and tokens of the sources
    # .gitignore covers only these default names at the repo root; keep a folder with another name
    # outside the repo, or `git add .` puts it into a commit (run.py check warns)

    [schedule]                    # for `run.py auto`; times are in the local day
    daily_at = "00:45"
    site_at = "12:45"

    [sources.telegram]            # a source is on if its table exists and enabled is not false
    channel = "example_channel"

    [[metrics]]                   # custom metric: a number from any service; as many tables as you like
    key = "newsletter"
    title = "Newsletter"
    url = "https://api.example.com/v1/stats"
    path = "data.subscribers"

A source without a table is off: it is absent from run.py plans, the page and source health.
In code, a source's settings are `config.source("telegram")` (an empty dict when it is off), custom
metrics are `config.metrics` (a tuple of Metric in config order).
"""
import codecs
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from . import i18n
from .i18n import N_

ROOT = Path(__file__).resolve().parent.parent
CONFIG_ENV = "SOCIALDASH_CONFIG"
DEFAULT_TITLE = N_("My dashboard")
# platforms with a card, in the page's default order; site (Google Analytics) is not a platform
PLATFORMS = ("threads", "telegram", "linkedin", "instagram", "youtube", "bluesky", "habr")
SOURCES = PLATFORMS + ("site",)
_HHMM = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")

# custom metric: a [[metrics]] table
METRIC_FIELDS = ("key", "title", "url", "path", "header", "secret", "command", "label", "link", "color", "plan")
METRIC_PLANS = ("hourly", "daily")
METRIC_KEY = re.compile(r"[a-z0-9_]{1,30}")   # goes into the file name data/metric-<key>.jsonl and the card id
LOCAL_HOSTS = ("localhost", "127.0.0.1")       # the only hosts for plain http: the key never crosses a network
_COLOR = re.compile(r"#[0-9a-fA-F]{6}")
_HEADER = re.compile(r"[A-Za-z0-9][A-Za-z0-9!#$%&'*+.^_`|~-]*")   # an HTTP header name (token from RFC 9110)


class ConfigError(ValueError):
    """The config was not read or has an error; the text is for a person, without a traceback."""


@dataclass(frozen=True)
class Metric:
    """Custom metric, one [[metrics]] table: a number from a service by url or from a command.

    url stays out of repr: a person's address may carry a key (...?api_key=...), and repr ends up in
    tracebacks and debug output."""
    key: str
    title: str
    url: str | None = field(default=None, repr=False)
    path: str = ""                              # dot path to the number in the JSON; "" — the response is the number
    header: str | None = None                   # name of the header with the key
    secret: str | None = None                   # file in the secrets folder: the value of that header
    command: tuple[str, ...] | None = field(default=None, repr=False)   # instead of url: prints the number
    label: str | None = None                    # label of the number on the card
    link: str | None = None                     # link from the card, https only
    color: str | None = None                    # #rrggbb; None — the block's fallback palette
    plan: str = "daily"                         # hourly | daily


@dataclass(frozen=True)
class Config:
    title: str = DEFAULT_TITLE
    utc_offset_hours: float = 0.0
    data_dir: Path = ROOT / "data"
    out_dir: Path = ROOT / "out"
    secrets_dir: Path = ROOT / "secrets"
    daily_at: str = "00:45"
    site_at: str = "12:45"
    sources: dict[str, dict] = field(default_factory=dict)
    order: tuple[str, ...] = ()
    path: Path | None = None       # where it was read from; None — built in code (tests, demo)
    metrics: tuple[Metric, ...] = ()
    base_dir: Path = ROOT          # the config's folder: relative paths and a metric's command start here
    language: str = i18n.DEFAULT   # page language (i18n.languages())

    def enabled(self, name: str) -> bool:
        table = self.sources.get(name)
        return isinstance(table, dict) and table.get("enabled", True) is not False

    def source(self, name: str) -> dict:
        """Settings of an enabled source; off or not described -> {}."""
        return self.sources[name] if self.enabled(name) else {}

    def platforms(self) -> list[str]:
        """Enabled platforms in page order: those named in order first, then the rest."""
        on = [p for p in PLATFORMS if self.enabled(p)]
        first = [p for p in self.order if p in on]
        return first + [p for p in on if p not in first]

    def secret(self, name: str) -> Path:
        """Path of a file in the secrets folder; the file itself is not read."""
        return self.secrets_dir / name


def default_path() -> Path:
    return Path(os.environ.get(CONFIG_ENV) or ROOT / "config.toml")


def _number(raw: dict, key: str, default: float) -> float:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{key}: expected a number, got {value!r}")
    return float(value)


def _time(table: dict, key: str, default: str) -> str:
    value = table.get(key, default)
    if not isinstance(value, str) or not _HHMM.fullmatch(value):
        raise ConfigError(f"schedule.{key}: expected a time like \"00:45\", got {value!r}")
    return value


def _language(raw: dict) -> str:
    value = raw.get("language", i18n.DEFAULT)
    available = i18n.languages()
    if value not in available:
        raise ConfigError(f"language: unknown language {value!r}; available: {', '.join(available)}"[:300])
    return value


def url_allowed(url) -> bool:
    """An address a collector may fetch: https with a host; http only for localhost and 127.0.0.1."""
    if not isinstance(url, str) or not url or any(ch.isspace() for ch in url):
        return False
    try:
        parts = urlsplit(url)
        parts.port                      # a broken port -> ValueError
    except ValueError:
        return False
    if not parts.hostname:
        return False
    return parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in LOCAL_HOSTS)


def _path_ok(path: str) -> bool:
    """Path to the number: empty or parts separated by dots, none of them empty ("a..b", ".a" are typos)."""
    return path == "" or all(part.strip() == part and part for part in path.split("."))


def _text_field(table: dict, name: str, where: str) -> str | None:
    """Optional non-empty string of a metric table; absent -> None."""
    if name not in table:
        return None
    value = table[name]
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}.{name}: expected a non-empty string")
    return value.strip()


def _metric(table, n: int) -> Metric:
    """One [[metrics]] table (n is its number from 1). Errors never quote url or command: they may carry
    the person's key."""
    where = f"metrics[{n}]"
    if not isinstance(table, dict):
        raise ConfigError(f"{where}: expected a [[metrics]] table")
    unknown = sorted(set(table) - set(METRIC_FIELDS))
    if unknown:
        raise ConfigError(f"{where}: unknown keys: {', '.join(unknown)}; allowed: {', '.join(METRIC_FIELDS)}")
    key = table.get("key")
    if not isinstance(key, str) or not METRIC_KEY.fullmatch(key):
        raise ConfigError(f"{where}.key: expected lowercase Latin letters, digits and _, "
                          f"up to 30 characters, got {key!r}"[:300])
    where = f"metrics.{key}"
    title = _text_field(table, "title", where)
    if title is None:
        raise ConfigError(f"{where}.title: the card needs a title")
    if ("url" in table) == ("command" in table):
        raise ConfigError(f"{where}: expected exactly one of url and command")

    url = command = header = secret = None
    path = ""
    if "url" in table:
        url = table["url"]
        if not url_allowed(url):
            raise ConfigError(f"{where}.url: expected an https://… address (http:// only for "
                              f"{' and '.join(LOCAL_HOSTS)})")
        path = table.get("path", "")
        if not isinstance(path, str) or not _path_ok(path):
            raise ConfigError(f"{where}.path: expected a dot-separated path to the number, e.g. \"data.subscribers\" "
                              "(a number is an array index), or \"\" if the response itself is the number")
        header = table.get("header")
        if header is not None and (not isinstance(header, str) or not _HEADER.fullmatch(header)):
            raise ConfigError(f"{where}.header: expected an HTTP header name, e.g. \"Authorization\"")
        secret = table.get("secret")
        if secret is not None and (not isinstance(secret, str) or secret in ("", ".", "..")
                                   or "/" in secret or "\\" in secret):
            raise ConfigError(f"{where}.secret: expected a file name in the secrets folder, without folders")
        if header is not None and secret is None:
            raise ConfigError(f"{where}: header without secret — the header value is read from a file "
                              "in the secrets folder; name that file in secret")
        if secret is not None and header is None:
            raise ConfigError(f"{where}: secret without header — name the header to send it in")
    else:
        extra = [name for name in ("path", "header", "secret") if name in table]
        if extra:
            raise ConfigError(f"{where}: {', '.join(extra)} only work with url; a command prints the number itself")
        raw = table["command"]
        if (not isinstance(raw, list) or not raw or not all(isinstance(arg, str) for arg in raw)
                or not raw[0].strip()):
            raise ConfigError(f"{where}.command: expected a non-empty list of strings, e.g. [\"python\", \"count.py\"]")
        command = tuple(raw)

    link = _text_field(table, "link", where)
    if link is not None and not (link.startswith("https://") and url_allowed(link)):
        raise ConfigError(f"{where}.link: expected an https://… link")
    color = table.get("color")
    if color is not None and (not isinstance(color, str) or not _COLOR.fullmatch(color)):
        raise ConfigError(f"{where}.color: expected a color like \"#7dd3fc\", got {color!r}"[:300])
    plan = table.get("plan", "daily")
    if plan not in METRIC_PLANS:
        raise ConfigError(f"{where}.plan: expected {' or '.join(METRIC_PLANS)}, got {plan!r}"[:300])
    return Metric(key=key, title=title, url=url, path=path, header=header, secret=secret, command=command,
                  label=_text_field(table, "label", where), link=link,
                  color=color.lower() if color else None, plan=plan)


def _metrics(raw) -> tuple[Metric, ...]:
    """The [[metrics]] array: every table checked, no key repeated."""
    if not isinstance(raw, list):
        raise ConfigError("metrics: expected an array of tables; each metric starts with a [[metrics]] line")
    out: list[Metric] = []
    for n, table in enumerate(raw, 1):
        metric = _metric(table, n)
        if any(m.key == metric.key for m in out):
            raise ConfigError(f"metrics.{metric.key}: duplicate key; every metric needs its own")
        out.append(metric)
    return tuple(out)


def from_dict(raw: dict, base: Path = ROOT, path: Path | None = None) -> Config:
    """Config from parsed TOML; relative paths start at base."""
    if not isinstance(raw, dict):
        raise ConfigError("the config is not a TOML table")
    title = raw.get("title", DEFAULT_TITLE)
    if not isinstance(title, str) or not title.strip():
        raise ConfigError("title: expected a non-empty string")
    offset = _number(raw, "utc_offset_hours", 0.0)
    if not -12 <= offset <= 14:
        raise ConfigError(f"utc_offset_hours: {offset} is out of range -12..14")
    paths, schedule, sources = raw.get("paths", {}), raw.get("schedule", {}), raw.get("sources", {})
    if not all(isinstance(t, dict) for t in (paths, schedule, sources)):
        raise ConfigError("paths, schedule and sources must be tables")
    unknown = sorted(set(sources) - set(SOURCES))
    if unknown:
        raise ConfigError(f"unknown sources: {', '.join(unknown)}; available: {', '.join(SOURCES)}")
    for name, table in sources.items():
        if not isinstance(table, dict):
            raise ConfigError(f"sources.{name}: expected a table")
    order = raw.get("order", [])
    if not isinstance(order, list) or not all(isinstance(p, str) for p in order):
        raise ConfigError("order: expected a list of strings")
    bad = sorted(set(order) - set(PLATFORMS))
    if bad:
        raise ConfigError(f"order: unknown platforms: {', '.join(bad)}")

    def folder(key: str, default: str) -> Path:
        value = paths.get(key, default)
        if not isinstance(value, str) or not value:
            raise ConfigError(f"paths.{key}: expected a path string")
        return (base / value).resolve()

    return Config(title=title.strip(), utc_offset_hours=offset,
                  data_dir=folder("data", "data"), out_dir=folder("out", "out"),
                  secrets_dir=folder("secrets", "secrets"),
                  daily_at=_time(schedule, "daily_at", "00:45"),
                  site_at=_time(schedule, "site_at", "12:45"),
                  sources={name: dict(table) for name, table in sources.items()},
                  order=tuple(order), path=path,
                  metrics=_metrics(raw.get("metrics", [])), base_dir=Path(base).resolve(),
                  language=_language(raw))


def _text(raw: bytes) -> str:
    """Config text: UTF-8 with or without a BOM (Notepad and `Set-Content -Encoding UTF8` in PowerShell 5.1
    write the BOM, and tomllib rejects it) or UTF-16 with a BOM (what `>` writes in PowerShell 5.1)."""
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return raw.decode("utf-16")
    return raw.decode("utf-8-sig")


def load(path: Path | str | None = None) -> Config:
    """Config from a file; no path -> the SOCIALDASH_CONFIG variable or config.toml next to the code."""
    path = Path(path) if path else default_path()
    try:
        raw = tomllib.loads(_text(path.read_bytes()))
    except FileNotFoundError:
        raise ConfigError(f"no config file: {path} — copy config.example.toml to config.toml") from None
    except UnicodeDecodeError:
        raise ConfigError(f"cannot read the config ({path}): UnicodeDecodeError — the file is not UTF-8, "
                          "save it as UTF-8") from None
    except OSError as e:
        raise ConfigError(f"cannot read the config ({path}): {type(e).__name__}") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"TOML error in {path}: {e}") from None
    return from_dict(raw, base=path.resolve().parent, path=path.resolve())
