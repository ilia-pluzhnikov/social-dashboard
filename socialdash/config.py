"""Конфиг дашборда: один файл config.toml рядом с кодом (stdlib tomllib, Python 3.11+).

    title = "Мой дашборд"
    utc_offset_hours = 3          # «свои сутки»: фиксированное смещение от UTC

    [paths]                       # необязательно; относительные пути — от папки конфига
    data = "data"                 # снимки data/<key>.jsonl и status.json
    out = "out"                   # готовая страница: её отдаёт любой статический сервер
    secrets = "secrets"           # ключи и токены источников
    # .gitignore закрывает только эти имена по умолчанию в корне репозитория; папку под другим
    # именем держите вне репозитория — иначе `git add .` добавит её в коммит (run.py check предупредит)

    [schedule]                    # для `run.py auto`; время — по своим суткам
    daily_at = "00:45"
    site_at = "12:45"

    [sources.telegram]            # источник включён, если его таблица есть и enabled не false
    channel = "example_channel"

    [[metrics]]                   # своя метрика: число из любого сервиса; таблиц — сколько угодно
    key = "newsletter"
    title = "Рассылка"
    url = "https://api.example.com/v1/stats"
    path = "data.subscribers"

Источник без таблицы выключен: его нет ни в планах run.py, ни на странице, ни в здоровье.
В коде настройки источника — `config.source("telegram")` (у выключенного — пустой словарь),
свои метрики — `config.metrics` (кортеж Metric в порядке конфига).
"""
import codecs
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
CONFIG_ENV = "SOCIALDASH_CONFIG"
DEFAULT_TITLE = "Мой дашборд"
# площадки с карточкой, в порядке страницы по умолчанию; site (Google Analytics) — не площадка
PLATFORMS = ("threads", "telegram", "linkedin", "instagram", "youtube", "habr")
SOURCES = PLATFORMS + ("site",)
_HHMM = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")

# своя метрика: таблица [[metrics]]
METRIC_FIELDS = ("key", "title", "url", "path", "header", "secret", "command", "label", "link", "color", "plan")
METRIC_PLANS = ("hourly", "daily")
METRIC_KEY = re.compile(r"[a-z0-9_]{1,30}")   # уходит в имя файла data/metric-<key>.jsonl и в id карточки
LOCAL_HOSTS = ("localhost", "127.0.0.1")       # единственные, куда можно по http: ключ не идёт по сети открыто
_COLOR = re.compile(r"#[0-9a-fA-F]{6}")
_HEADER = re.compile(r"[A-Za-z0-9][A-Za-z0-9!#$%&'*+.^_`|~-]*")   # имя HTTP-заголовка (token из RFC 9110)


class ConfigError(ValueError):
    """Конфиг не прочитан или в нём ошибка; текст — для человека, без трейсбека."""


@dataclass(frozen=True)
class Metric:
    """Своя метрика — одна таблица [[metrics]]: число из сервиса по url или из команды.

    url не попадает в repr: в адресе человека может лежать ключ (…?api_key=…), а repr печатают
    трейсбеки и отладка."""
    key: str
    title: str
    url: str | None = field(default=None, repr=False)
    path: str = ""                              # путь к числу в JSON-ответе через точку; "" — ответ и есть число
    header: str | None = None                   # имя заголовка с ключом
    secret: str | None = None                   # файл в папке секретов: значение этого заголовка
    command: tuple[str, ...] | None = field(default=None, repr=False)   # вместо url: печатает число
    label: str | None = None                    # подпись числа на карточке
    link: str | None = None                     # ссылка с карточки, только https
    color: str | None = None                    # #rrggbb; None — запасная палитра блока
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
    path: Path | None = None       # откуда прочитан; None — собран в коде (тесты, демо)
    metrics: tuple[Metric, ...] = ()
    base_dir: Path = ROOT          # папка конфига: от неё относительные пути, в ней идёт command метрики

    def enabled(self, name: str) -> bool:
        table = self.sources.get(name)
        return isinstance(table, dict) and table.get("enabled", True) is not False

    def source(self, name: str) -> dict:
        """Настройки включённого источника; выключен или не описан -> {}."""
        return self.sources[name] if self.enabled(name) else {}

    def platforms(self) -> list[str]:
        """Включённые площадки в порядке страницы: сначала названные в order, затем остальные."""
        on = [p for p in PLATFORMS if self.enabled(p)]
        first = [p for p in self.order if p in on]
        return first + [p for p in on if p not in first]

    def secret(self, name: str) -> Path:
        """Путь файла в папке секретов; сам файл не читается."""
        return self.secrets_dir / name


def default_path() -> Path:
    return Path(os.environ.get(CONFIG_ENV) or ROOT / "config.toml")


def _number(raw: dict, key: str, default: float) -> float:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{key}: нужно число, а не {value!r}")
    return float(value)


def _time(table: dict, key: str, default: str) -> str:
    value = table.get(key, default)
    if not isinstance(value, str) or not _HHMM.fullmatch(value):
        raise ConfigError(f"schedule.{key}: нужно время вида \"00:45\", а не {value!r}")
    return value


def url_allowed(url) -> bool:
    """Адрес, куда сборщику можно идти: https с хостом; http — только localhost и 127.0.0.1."""
    if not isinstance(url, str) or not url or any(ch.isspace() for ch in url):
        return False
    try:
        parts = urlsplit(url)
        parts.port                      # кривой порт -> ValueError
    except ValueError:
        return False
    if not parts.hostname:
        return False
    return parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in LOCAL_HOSTS)


def _path_ok(path: str) -> bool:
    """Путь к числу: пустой или части через точку, ни одной пустой ("a..b", ".a" — опечатка)."""
    return path == "" or all(part.strip() == part and part for part in path.split("."))


def _text_field(table: dict, name: str, where: str) -> str | None:
    """Необязательная непустая строка таблицы метрики; нет -> None."""
    if name not in table:
        return None
    value = table[name]
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}.{name}: нужна непустая строка")
    return value.strip()


def _metric(table, n: int) -> Metric:
    """Одна таблица [[metrics]] (n — её номер с 1). Текст ошибки не цитирует url и command: в них
    может лежать ключ человека."""
    where = f"metrics[{n}]"
    if not isinstance(table, dict):
        raise ConfigError(f"{where}: нужна таблица [[metrics]]")
    unknown = sorted(set(table) - set(METRIC_FIELDS))
    if unknown:
        raise ConfigError(f"{where}: неизвестные ключи: {', '.join(unknown)}; есть: {', '.join(METRIC_FIELDS)}")
    key = table.get("key")
    if not isinstance(key, str) or not METRIC_KEY.fullmatch(key):
        raise ConfigError(f"{where}.key: нужно имя из латиницы в нижнем регистре, цифр и _, "
                          f"до 30 символов, а не {key!r}"[:300])
    where = f"metrics.{key}"
    title = _text_field(table, "title", where)
    if title is None:
        raise ConfigError(f"{where}.title: нужен заголовок карточки")
    if ("url" in table) == ("command" in table):
        raise ConfigError(f"{where}: нужен ровно один из url и command")

    url = command = header = secret = None
    path = ""
    if "url" in table:
        url = table["url"]
        if not url_allowed(url):
            raise ConfigError(f"{where}.url: нужен адрес https://… (http:// — только для "
                              f"{' и '.join(LOCAL_HOSTS)})")
        path = table.get("path", "")
        if not isinstance(path, str) or not _path_ok(path):
            raise ConfigError(f"{where}.path: нужен путь к числу через точку, например \"data.subscribers\" "
                              "(число — индекс массива), или \"\" — ответ сам число")
        header = table.get("header")
        if header is not None and (not isinstance(header, str) or not _HEADER.fullmatch(header)):
            raise ConfigError(f"{where}.header: нужно имя HTTP-заголовка, например \"Authorization\"")
        secret = table.get("secret")
        if secret is not None and (not isinstance(secret, str) or secret in ("", ".", "..")
                                   or "/" in secret or "\\" in secret):
            raise ConfigError(f"{where}.secret: нужно имя файла в папке секретов, без папок")
        if header is not None and secret is None:
            raise ConfigError(f"{where}: header без secret — значение заголовка берётся из файла "
                              "в папке секретов, укажите его в secret")
        if secret is not None and header is None:
            raise ConfigError(f"{where}: secret без header — укажите, в каком заголовке его отправлять")
    else:
        extra = [name for name in ("path", "header", "secret") if name in table]
        if extra:
            raise ConfigError(f"{where}: {', '.join(extra)} — только вместе с url; команда сама печатает число")
        raw = table["command"]
        if (not isinstance(raw, list) or not raw or not all(isinstance(arg, str) for arg in raw)
                or not raw[0].strip()):
            raise ConfigError(f"{where}.command: нужен непустой список строк, например [\"python\", \"count.py\"]")
        command = tuple(raw)

    link = _text_field(table, "link", where)
    if link is not None and not (link.startswith("https://") and url_allowed(link)):
        raise ConfigError(f"{where}.link: нужна ссылка https://…")
    color = table.get("color")
    if color is not None and (not isinstance(color, str) or not _COLOR.fullmatch(color)):
        raise ConfigError(f"{where}.color: нужен цвет вида \"#7dd3fc\", а не {color!r}"[:300])
    plan = table.get("plan", "daily")
    if plan not in METRIC_PLANS:
        raise ConfigError(f"{where}.plan: {' или '.join(METRIC_PLANS)}, а не {plan!r}"[:300])
    return Metric(key=key, title=title, url=url, path=path, header=header, secret=secret, command=command,
                  label=_text_field(table, "label", where), link=link,
                  color=color.lower() if color else None, plan=plan)


def _metrics(raw) -> tuple[Metric, ...]:
    """Массив таблиц [[metrics]]: каждая проверена, key не повторяется."""
    if not isinstance(raw, list):
        raise ConfigError("metrics: нужен массив таблиц — каждая метрика начинается строкой [[metrics]]")
    out: list[Metric] = []
    for n, table in enumerate(raw, 1):
        metric = _metric(table, n)
        if any(m.key == metric.key for m in out):
            raise ConfigError(f"metrics.{metric.key}: key повторяется — у каждой метрики свой")
        out.append(metric)
    return tuple(out)


def from_dict(raw: dict, base: Path = ROOT, path: Path | None = None) -> Config:
    """Config из разобранного TOML; относительные пути считаются от base."""
    if not isinstance(raw, dict):
        raise ConfigError("конфиг — не таблица TOML")
    title = raw.get("title", DEFAULT_TITLE)
    if not isinstance(title, str) or not title.strip():
        raise ConfigError("title: нужна непустая строка")
    offset = _number(raw, "utc_offset_hours", 0.0)
    if not -12 <= offset <= 14:
        raise ConfigError(f"utc_offset_hours: {offset} вне диапазона -12..14")
    paths, schedule, sources = raw.get("paths", {}), raw.get("schedule", {}), raw.get("sources", {})
    if not all(isinstance(t, dict) for t in (paths, schedule, sources)):
        raise ConfigError("paths, schedule и sources должны быть таблицами")
    unknown = sorted(set(sources) - set(SOURCES))
    if unknown:
        raise ConfigError(f"неизвестные источники: {', '.join(unknown)}; есть: {', '.join(SOURCES)}")
    for name, table in sources.items():
        if not isinstance(table, dict):
            raise ConfigError(f"sources.{name}: нужна таблица")
    order = raw.get("order", [])
    if not isinstance(order, list) or not all(isinstance(p, str) for p in order):
        raise ConfigError("order: нужен список строк")
    bad = sorted(set(order) - set(PLATFORMS))
    if bad:
        raise ConfigError(f"order: неизвестные площадки: {', '.join(bad)}")

    def folder(key: str, default: str) -> Path:
        value = paths.get(key, default)
        if not isinstance(value, str) or not value:
            raise ConfigError(f"paths.{key}: нужна строка с путём")
        return (base / value).resolve()

    return Config(title=title.strip(), utc_offset_hours=offset,
                  data_dir=folder("data", "data"), out_dir=folder("out", "out"),
                  secrets_dir=folder("secrets", "secrets"),
                  daily_at=_time(schedule, "daily_at", "00:45"),
                  site_at=_time(schedule, "site_at", "12:45"),
                  sources={name: dict(table) for name, table in sources.items()},
                  order=tuple(order), path=path,
                  metrics=_metrics(raw.get("metrics", [])), base_dir=Path(base).resolve())


def _text(raw: bytes) -> str:
    """Текст конфига: UTF-8 с BOM и без (BOM пишут Блокнот и `Set-Content -Encoding UTF8` в PowerShell 5.1 —
    tomllib его не пропускает) или UTF-16 с BOM (так пишет `>` в PowerShell 5.1)."""
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return raw.decode("utf-16")
    return raw.decode("utf-8-sig")


def load(path: Path | str | None = None) -> Config:
    """Config из файла; путь не дан -> переменная SOCIALDASH_CONFIG или config.toml рядом с кодом."""
    path = Path(path) if path else default_path()
    try:
        raw = tomllib.loads(_text(path.read_bytes()))
    except FileNotFoundError:
        raise ConfigError(f"нет файла конфига: {path} — скопируйте config.example.toml в config.toml") from None
    except UnicodeDecodeError:
        raise ConfigError(f"конфиг не прочитан ({path}): UnicodeDecodeError — файл не в UTF-8, "
                          "пересохраните его в UTF-8") from None
    except OSError as e:
        raise ConfigError(f"конфиг не прочитан ({path}): {type(e).__name__}") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"ошибка TOML в {path}: {e}") from None
    return from_dict(raw, base=path.resolve().parent, path=path.resolve())
