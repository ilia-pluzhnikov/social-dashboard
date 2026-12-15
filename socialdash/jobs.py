"""Задания сбора: один список на раннер (что и как запускать) и на здоровье (что и как часто ждать).

Задание — один запуск сборщика из collectors/, который дописывает снимок в data/<key>.jsonl.
Сборщик — самодостаточный файл: всё, что ему нужно, раннер передаёт аргументами командной
строки, собранными здесь из конфига. Исключение — адрес своей метрики: в нём бывает ключ, а
командную строку процесса видит любой пользователь машины (ps), поэтому адрес идёт сборщику
переменной окружения (Job.env, METRIC_URL_ENV). Соглашение о флагах одно на все сборщики:

    --creds PATH          JSON-файл с ключами источника (лежит в папке секретов)
    --utc-offset HOURS    «свои сутки»: смещение от UTC, число (можно дробное)
    остальные флаги       настройки источника из его таблицы в конфиге

Новый источник — строка в JOBS, файл в collectors/ и блок в socialdash/blocks/ (docs/new-source.md).

Свои метрики (таблицы [[metrics]] конфига) — задания, которых в JOBS нет: их столько, сколько
метрик у человека, поэтому они собираются из конфига (metric_jobs). Раннер и здоровье берут задания
только через enabled(config) и find(config, key) — там статические и динамические вместе.
"""
import json
from dataclasses import dataclass, field

from .config import Config, Metric

PLANS = ("hourly", "daily", "site")
METRIC_PREFIX = "metric-"       # задание и файл снимков своей метрики: data/metric-<key>.jsonl
METRIC_SOURCE = "metrics"       # «источник» заданий [[metrics]]: включено, пока таблица есть в конфиге
METRIC_SCRIPT = "metric.py"
# переменная окружения с адресом своей метрики (флаг --url-from-env сборщика; как URL_ENV в collectors/metric.py)
METRIC_URL_ENV = "SOCIALDASH_METRIC_URL"
# секунд на прогон: сборщик сам укладывает запрос в 30 с и команду в 40 с — и успевает сказать причину
METRIC_TIMEOUT = 60


@dataclass(frozen=True)
class Job:
    key: str                                    # data/<key>.jsonl и строка здоровья
    source: str                                 # таблица [sources.<source>] конфига
    script: str                                 # файл в collectors/
    plan: str                                   # hourly | daily | site
    timeout: int                                # секунд на прогон: дольше — раннер убивает сборщик
    title: str                                  # подпись строки здоровья
    stale_h: int = 26                           # снимок старше — строка здоровья «устарело»
    mode: tuple[str, ...] = ()                  # позиционные аргументы сборщика
    files: tuple[tuple[str, str], ...] = ()     # (флаг, имя в папке секретов): путь передаётся флагом
    needs: tuple[str, ...] = ()                 # файлы секретов, без которых запускать бессмысленно
    settings: tuple[tuple[str, str], ...] = ()  # (настройка источника, флаг) — обязательные
    optional: tuple[tuple[str, str], ...] = ()  # то же, необязательные: нет настройки — нет флага
    utc_offset: bool = False                    # передавать --utc-offset
    # готовые аргументы не из таблицы источника (своя метрика); не в repr — там команда человека
    argv: tuple[str, ...] = field(default=(), repr=False)
    # переменные окружения сборщика сверх окружения раннера: (имя, значение). Адрес своей метрики идёт
    # здесь, а не в argv: командную строку видят все пользователи машины. Не в repr — там url человека
    env: tuple[tuple[str, str], ...] = field(default=(), repr=False)


def _files(name: str) -> dict:
    return {"files": (("--creds", name),), "needs": (name,)}


_TELEGRAM = {"files": (("--creds", "telegram.json"), ("--session", "telegram")),   # Telethon допишет .session
             "needs": ("telegram.json", "telegram.session"),
             "settings": (("channel", "--channel"),)}
_LINKEDIN = {**_files("apify.json"), "settings": (("profile_url", "--profile-url"),),
             "optional": (("max_usd", "--max-usd"),)}

JOBS: tuple[Job, ...] = (
    Job("threads", "threads", "threads_insights.py", "daily", 120, "Threads — подписчики и реакции",
        utc_offset=True, **_files("threads.json")),
    # раз в сутки, а не в час: снимок несёт все посты за 90 суток, почасовая история росла бы
    # на сотни мегабайт в год, а окнам страницы хватает и суточной свежести
    Job("threads-posts", "threads", "threads_posts.py", "daily", 180, "Threads — посты",
        **_files("threads.json")),
    Job("telegram", "telegram", "telegram.py", "hourly", 120, "Telegram — подписчики",
        mode=("count",), **_TELEGRAM),
    Job("telegram-stats", "telegram", "telegram.py", "daily", 300, "Telegram — статистика",
        mode=("stats",), **_TELEGRAM),
    Job("linkedin", "linkedin", "linkedin.py", "daily", 360, "LinkedIn", mode=("profile",), **_LINKEDIN),
    Job("linkedin-posts", "linkedin", "linkedin.py", "daily", 360, "LinkedIn — посты",
        mode=("posts",), **_LINKEDIN),
    Job("apify", "linkedin", "apify.py", "hourly", 90, "Apify — расход", **_files("apify.json")),
    Job("instagram", "instagram", "instagram.py", "hourly", 120, "Instagram — профиль",
        mode=("profile",), utc_offset=True, **_files("instagram.json")),
    Job("instagram-daily", "instagram", "instagram.py", "daily", 300, "Instagram — охват и посты",
        mode=("daily",), utc_offset=True, **_files("instagram.json")),
    Job("youtube", "youtube", "youtube.py", "daily", 180, "YouTube", **_files("youtube.json")),
    Job("habr", "habr", "habr.py", "daily", 120, "Хабр", settings=(("login", "--login"),)),
    Job("ga4", "site", "ga4.py", "site", 180, "Сайт — Google Analytics", utc_offset=True,
        settings=(("property", "--property"),), optional=(("events", "--events"),),
        **_files("ga4.json")),
)

BY_KEY: dict[str, Job] = {job.key: job for job in JOBS}


def metric_key(metric: Metric) -> str:
    """Ключ задания, файла снимков и строки здоровья своей метрики: metric-<key>."""
    return METRIC_PREFIX + metric.key


def metric_job(metric: Metric, config: Config) -> Job:
    """Задание своей метрики: план из конфига, срок METRIC_TIMEOUT, подпись — заголовок карточки,
    порог здоровья — как у суточных площадок (26 ч). Файл секрета — через files/needs: его наличие
    проверяют check и run_job, как у площадок. Адрес — в env (METRIC_URL_ENV), сборщику — флаг
    --url-from-env: в командной строке адреса нет."""
    argv = ["--key", metric.key]
    env: tuple[tuple[str, str], ...] = ()
    if metric.url is not None:
        # --path=…: путь, начатый с «-», argparse иначе принял бы за флаг
        argv += ["--url-from-env", f"--path={metric.path}"]
        env = ((METRIC_URL_ENV, metric.url),)
        if metric.header is not None:
            argv += ["--header", metric.header]
    else:
        # папка конфига — рабочая папка команды: относительные пути человека считаются от config.toml
        argv += ["--command", json.dumps(list(metric.command or ())), "--cwd", str(config.base_dir)]
    files = (("--creds", metric.secret),) if metric.secret else ()
    return Job(metric_key(metric), METRIC_SOURCE, METRIC_SCRIPT, metric.plan, METRIC_TIMEOUT, metric.title,
               files=files, needs=tuple(name for _, name in files), argv=tuple(argv), env=env)


def metric_jobs(config: Config) -> list[Job]:
    """По заданию на каждую свою метрику, в порядке конфига."""
    return [metric_job(metric, config) for metric in config.metrics]


def is_enabled(job: Job, config: Config) -> bool:
    """Задание включено: его источник включён; своя метрика — пока её таблица есть в конфиге."""
    return job.source == METRIC_SOURCE or config.enabled(job.source)


def enabled(config: Config, plan: str | None = None) -> list[Job]:
    """Задания включённых источников в порядке JOBS, затем свои метрики в порядке конфига;
    plan — только этого плана."""
    return [job for job in [*JOBS, *metric_jobs(config)]
            if is_enabled(job, config) and (plan is None or job.plan == plan)]


def find(config: Config, key: str) -> Job | None:
    """Задание по ключу — статическое (в том числе выключенного источника) или своей метрики; нет -> None."""
    return BY_KEY.get(key) or next((job for job in metric_jobs(config) if job.key == key), None)


def _text(value) -> str | None:
    """Значение настройки для командной строки: строка, число или список строк через запятую."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (list, tuple)):
        parts = [str(v).strip() for v in value if not isinstance(v, bool) and str(v).strip()]
        return ",".join(parts) or None
    return str(value).strip() or None


def missing_settings(job: Job, config: Config) -> list[str]:
    """Обязательные настройки задания, которых нет в конфиге, вида sources.telegram.channel."""
    table = config.source(job.source)
    return [f"sources.{job.source}.{name}" for name, _ in job.settings if _text(table.get(name)) is None]


def missing_files(job: Job, config: Config) -> list[str]:
    """Имена файлов секретов задания, которых нет в папке секретов (сами файлы не читаются)."""
    return [name for name in job.needs if not config.secret(name).is_file()]


def blocker(job: Job, config: Config) -> str | None:
    """Почему задание не запустится: нет обязательной настройки или файла ключей; всё есть -> None.
    Этот текст раннер пишет в status.json вместо запуска, а страница показывает, пока снимков нет."""
    lacking = missing_settings(job, config)
    if lacking:
        return f"в конфиге не задано: {', '.join(lacking)}"
    absent = missing_files(job, config)
    if absent:
        return f"нет файлов в папке секретов: {', '.join(absent)}"
    return None


def args(job: Job, config: Config) -> list[str]:
    """Аргументы сборщика: режим, пути секретов, настройки источника, готовые аргументы задания,
    смещение суток."""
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
