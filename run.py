"""Раннер сборщиков (Python 3.11+, только stdlib).

Сборщик — самодостаточный файл из collectors/: раннер запускает его тем же интерпретатором,
передаёт настройки аргументами (socialdash/jobs.py; адрес своей метрики — переменной окружения
Job.env, его не видно в списке процессов) и ждёт в stdout одну JSON-строку снимка.
Exit 0 и JSON-объект — снимок дописывается в data/<key>.jsonl. Иначе прогон провален:
ничего не дописывается, ошибка уходит в data/status.json.

В status.json и в лог попадает только последняя непустая строка stderr, очищенная от URL,
`token=...` и папок абсолютных путей (остаётся имя файла), не длиннее 300 символов.

    python run.py auto                   всё, чему пора по расписанию (и повтор упавших
                                         суточных заданий), затем рендер — одна строка
                                         в планировщике, раз в час
    python run.py hourly|daily|site      один план целиком, затем рендер
    python run.py one <key> [args...]    один сборщик без рендера; args дописываются
                                         к аргументам задания; код 3 — идёт другой прогон;
                                         своя метрика — ключ metric-<key> из [[metrics]]
    python run.py check                  что включено (и свои метрики), каких ключей и
                                         настроек не хватает, когда был последний снимок

Перед командой можно дать `--config ПУТЬ`; без него — config.toml рядом с этим файлом.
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
GRACE = 20                # секунд сверх срока задания: старт интерпретатора и импорт библиотек
LOCK_NAME = ".run.lock"
LOCK_STALE_S = 2 * 3600   # замок старше — прогон, который его поставил, считается умершим
SCHEDULE_NAME = "schedule.json"
DAILY_PLANS = ("daily", "site")   # раз в свои сутки, начиная со времени из [schedule]
RETRY = "retry"           # в schedule.json: план -> {day, keys, tries} — упавшие задания суточного плана
MAX_TRIES = 3             # запусков упавшего задания суточного плана за его сутки: первый и два повтора
# папки в корне репозитория, которые закрывает .gitignore (/data/, /out/, /secrets/, /demo/; тест сверяет)
GITIGNORED_DIRS = ("data", "out", "secrets", "demo")
GIT_WARNING = ("внимание: paths.{key} = {path} — внутри репозитория, а .gitignore закрывает в его корне только "
               "data, out, secrets и demo: `git add .` унесёт эту папку в коммит. Укажите папку вне репозитория "
               "или имя по умолчанию")
USAGE = ("usage: run.py [--config ПУТЬ] auto | hourly | daily | site | check | one <key> [args...]\n"
         f"keys: {', '.join(jobs.BY_KEY)}, {jobs.METRIC_PREFIX}<key> (своя метрика из [[metrics]])")


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _utf8_output() -> None:
    """Русский текст в перенаправленный вывод Windows: без этого cp1252 роняет print."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


# Папки абсолютного пути: диск Windows (C:\…, C:/…; в repr-строке — C:\\…), UNC (\\сервер\…) или корни POSIX,
# где лежат дома и временные файлы (/home, /Users, /root, /tmp, …). Папки — до последнего разделителя; в имени
# папки бывает пробел («C:\Users\Имя Фамилия\…»), но не кавычка, «:», «;», «,» и «—» — на них путь кончается,
# дальше текст ошибки. За папками — имя файла, оно остаётся. «/v1/stats» (путь API в ответе сервиса) и
# относительный docs/setup.md не трогаются: это не место на диске машины.
_PATH_DIRS = re.compile(r"(?:(?<![A-Za-z])[A-Za-z]:[\\/]|(?<![^\s\"'(\[=])\\\\"
                        r"|(?<![\w.~/\\-])/(?:home|Users|root|tmp|var|private|opt|mnt|media|srv)/)"
                        r"(?:[^\\/\r\n\"'<>|:;,?*—]*[\\/])*")
_PATH_NAME = re.compile(r"[^\\/\s\"'<>|:;,?*—]*")


def _strip_dirs(text: str) -> str:
    """Абсолютные пути строки -> имя файла: в папках пути — имя пользователя и устройство машины."""
    def dirs(m: re.Match) -> str:
        # имя файла за папками остаётся; путь без имени (папка с «\» на конце) — пометкой
        return "" if _PATH_NAME.match(text, m.end()).group() else "<путь>"
    return _PATH_DIRS.sub(dirs, text)


def scrub(stderr: bytes) -> str:
    """Последняя непустая строка stderr без URL, значений token/key/hash и папок абсолютных путей, ≤300 символов.
    Сборщики и так пишут только имя файла — это вторая защита."""
    lines = [ln.strip() for ln in stderr.decode("utf-8", errors="replace").splitlines()]
    last = next((ln for ln in reversed(lines) if ln), "")
    last = re.sub(r"https?://\S+", "<url>", last)
    last = _strip_dirs(last)
    last = re.sub(r"(?i)(access_token|token|key|hash)=\S+", r"\1=<скрыто>", last)
    return last[:ERROR_MAX]


def _collect(key: str, script: Path, args: list[str], data_dir: Path, *,
             timeout: int, python: str, env: dict[str, str] | None = None) -> str | None:
    """Один прогон сборщика. None — снимок дописан, иначе текст ошибки. env — переменные сверх окружения
    раннера (адрес своей метрики): в командной строке их не видно."""
    full_env = {**os.environ, **(env or {}),
                "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}   # stdout сборщика — UTF-8 и в Windows
    try:
        proc = subprocess.run([python, str(script)] + args, capture_output=True,
                              timeout=timeout, env=full_env, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return f"timeout {timeout}s"
    except OSError as e:
        return f"не запустился: {type(e).__name__}"
    if proc.returncode != 0:
        return scrub(proc.stderr) or f"exit {proc.returncode}"
    try:
        snapshot = json.loads(proc.stdout.decode("utf-8", errors="replace"))
    except ValueError:
        snapshot = None
    if not isinstance(snapshot, dict):
        return "stdout не JSON-объект"
    with (data_dir / f"{key}.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(snapshot, ensure_ascii=False) + "\n")
    return None


def _write_json(path: Path, payload: dict) -> None:
    """JSON атомарно: tmp-файл рядом и os.replace."""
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
    """Объект из JSON-файла; нет файла, он битый или не объект -> {}."""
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
    """Итог прогона в status.json и строкой в лог; True — успех."""
    data_dir.mkdir(parents=True, exist_ok=True)
    _update_status(data_dir, key, now, error)
    print(f"{_iso(now)} {key}: {'ok' if error is None else error}", flush=True)
    return error is None


def run_collector(key: str, script: Path, args: list[str], data_dir: Path, *,
                  timeout: int, now: datetime, python: str = sys.executable,
                  env: dict[str, str] | None = None) -> bool:
    """Запускает `python script args`; env — переменные окружения сборщика сверх окружения раннера.

    Успех: одна строка в data_dir/<key>.jsonl, в status.json last_ok=now и
    сброс ошибки. Провал: JSONL не трогается, в status.json last_error и
    last_error_at=now, last_ok прежний.
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    return record(key, data_dir, now, _collect(key, script, args, data_dir, timeout=timeout, python=python,
                                               env=env))


def run_job(job: Job, config: Config, extra: list[str] | None = None) -> bool:
    """Задание из jobs.JOBS или своя метрика. Нет обязательной настройки или файла ключей — сборщик не
    запускается, причина пишется в status.json: её увидят и `check`, и страница. job.env (адрес своей
    метрики) идёт сборщику в окружение, а не в командную строку, и не печатается."""
    now = datetime.now(timezone.utc)
    blocked = jobs.blocker(job, config)
    if blocked:
        return record(job.key, config.data_dir, now, blocked)
    return run_collector(job.key, COLLECTORS / job.script, jobs.args(job, config) + (extra or []),
                         config.data_dir, timeout=job.timeout + GRACE, now=now, env=dict(job.env))


def own_day(config: Config, now: datetime) -> str:
    """Дата своих суток момента now."""
    return now.astimezone(timezone(timedelta(hours=config.utc_offset_hours))).date().isoformat()


def plan_day(config: Config, now: datetime, plan: str) -> str:
    """Свои сутки, за которые суточному плану пора уйти к моменту now: сегодняшние, если время плана
    из [schedule] уже наступило, иначе вчерашние."""
    local = now.astimezone(timezone(timedelta(hours=config.utc_offset_hours)))
    at = {"daily": config.daily_at, "site": config.site_at}[plan]
    day = local.date() if local.strftime("%H:%M") >= at else local.date() - timedelta(days=1)
    return day.isoformat()


def _day(value) -> str | None:
    """Дата YYYY-MM-DD из schedule.json; не дата -> None."""
    try:
        return value if isinstance(value, str) and date.fromisoformat(value).isoformat() == value else None
    except ValueError:
        return None


def _tries(value) -> int:
    """Число запусков из schedule.json; не положительное целое -> MAX_TRIES: повторов больше нет."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else MAX_TRIES


def due(config: Config, now: datetime, done: dict) -> dict[str, frozenset[str] | None]:
    """Чему пора в `auto`: план -> None (план целиком) или ключи заданий (повтор упавших).

    hourly — каждый раз. daily и site — раз за свои сутки plan_day: план уходит, если в schedule.json
    он отмечен раньше этих суток или не отмечен вовсе. Поэтому пропущенный срок догоняется первым же
    запуском — и сегодняшний после времени плана, и вчерашний, если машина вчера после него не работала
    (ноутбук, который включают только утром, собирает сайт за вчерашний срок). План за эти сутки уже
    ушёл, а часть заданий упала (сеть ещё не поднялась после пробуждения) — повторяются только они, пока
    у них меньше MAX_TRIES запусков за эти сутки."""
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
    """Суточные планы — выполненными за свои сутки days (отметка назад не сдвигается); упавшие задания —
    в retry: `auto` повторит их в следующих ходах тех же суток, всего не больше MAX_TRIES запусков."""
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
    """Файл-замок: два прогона сразу портили бы сессию Telegram и лимиты API. Возвращает метку владельца
    (её текст в файле замка) или None — замок занят. Замок старше stale_s считается брошенным (прогон
    убили или машина уснула посреди него) и уводится _drop_stale."""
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
    """Убирает брошенный замок; False — замок живой. Брошенный уводится переименованием в своё уникальное
    имя, а не удаляется: из двух прогонов, нашедших его одновременно, увести его удаётся одному. Если
    уведён оказался уже не тот замок, что был признан брошенным (сосед успел поставить свой), он
    возвращается на место."""
    try:
        owner = path.read_text(encoding="utf-8")
        fresh = time.time() - path.stat().st_mtime <= stale_s
    except OSError:
        return True                           # замок только что сняли — следующая попытка
    if fresh:
        return False
    moved = path.with_name(f"{path.name}.{uuid.uuid4().hex}.stale")
    try:
        os.rename(path, moved)
    except OSError:
        return True                           # его увёл другой прогон
    try:
        if moved.read_text(encoding="utf-8") != owner:
            os.replace(moved, path)
            return False
    except OSError:
        pass
    moved.unlink(missing_ok=True)
    return True


def holds_lock(path: Path, token: str) -> bool:
    """Замок всё ещё свой; заодно освежает его время, чтобы долгий прогон не сочли брошенным. Чужой
    (замок перехватили, пока машина спала посреди прогона) или его нет -> False."""
    try:
        if path.read_text(encoding="utf-8").strip() != token:
            return False
        os.utime(path)
    except OSError:
        return False
    return True


def release_lock(path: Path, token: str) -> None:
    """Снимает замок, только если он свой: перехваченный замок принадлежит другому прогону."""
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
    print(f"{_iso(datetime.now(timezone.utc))} остановка: замок перехватил другой прогон ({lock})",
          file=sys.stderr, flush=True)
    return 1


def _run_locked(config: Config, select: Callable[[], tuple[dict, dict]]) -> int:
    """Под замком: select() -> (план -> None | ключи заданий, план -> свои сутки отметки); задания по
    порядку jobs.enabled (площадки, затем свои метрики), отметка суточных планов, рендер. Замок занят —
    пропуск хода, код 0. Замок перехватили посреди прогона — следующие задания не запускаются, отметки
    и рендера нет: их делает прогон, который теперь держит замок."""
    config.data_dir.mkdir(parents=True, exist_ok=True)
    lock = config.data_dir / LOCK_NAME
    token = acquire_lock(lock)
    if token is None:
        print(f"{_iso(datetime.now(timezone.utc))} пропуск: идёт другой прогон ({lock})", flush=True)
        return 0
    try:
        todo, days = select()       # schedule.json читается под замком: соседний прогон его уже дописал
        ok = True
        failed: dict[str, list[str]] = {plan: [] for plan in days}
        for job in jobs.enabled(config):
            if job.plan not in todo or (todo[job.plan] is not None and job.key not in todo[job.plan]):
                continue
            if not holds_lock(lock, token):
                return _taken_over(lock)
            try:
                passed = run_job(job, config)
            except Exception as e:  # сбой одного сборщика не останавливает остальные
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
    """Планы целиком (`run.py daily` …), затем рендер; daily и site отмечаются выполненными за сутки
    старта (не конца: прогон через полночь не закрывает следующие сутки). 0 — всё собрано и страница
    обновлена."""
    today = own_day(config, now or datetime.now(timezone.utc))
    return _run_locked(config, lambda: ({plan: None for plan in plans},
                                        {plan: today for plan in plans if plan in DAILY_PLANS}))


def run_auto(config: Config, now: datetime | None = None) -> int:
    """`auto`: то, чему пора по due, затем рендер. Суточный план отмечается за свои сутки plan_day на
    момент старта."""
    now = now or datetime.now(timezone.utc)

    def select() -> tuple[dict, dict]:
        todo = due(config, now, _read_json(config.data_dir / SCHEDULE_NAME))
        return todo, {plan: plan_day(config, now, plan) for plan in todo if plan in DAILY_PLANS}

    return _run_locked(config, select)


def run_one(job: Job, config: Config, extra: list[str]) -> int:
    """Один сборщик под тем же замком, что и планы: ручной прогон посреди почасового открыл бы
    ту же сессию Telegram («database is locked»). Замок занят — код 3, сборщик не запускается."""
    config.data_dir.mkdir(parents=True, exist_ok=True)
    lock = config.data_dir / LOCK_NAME
    token = acquire_lock(lock)
    if token is None:
        print(f"run.py: идёт другой прогон ({lock}) — повторите через минуту", file=sys.stderr)
        return 3
    try:
        return 0 if run_job(job, config, extra) else 1
    finally:
        release_lock(lock, token)


def _inside(path: Path, folder: Path) -> bool:
    """path — сама folder или лежит внутри неё; в Windows регистр букв не важен, как и для git там."""
    try:
        Path(os.path.normcase(path)).relative_to(os.path.normcase(folder))
    except ValueError:
        return False
    return True


def unignored_dirs(config: Config, root: Path | None = None) -> list[tuple[str, Path]]:
    """Папки [paths] (data, out, secrets) внутри репозитория root (по умолчанию — папка run.py), которых
    .gitignore не закрывает: не папка из GITIGNORED_DIRS в его корне и не внутри неё. `git add .` унесёт такую
    папку в коммит — снимки, страницу, а папку ключей вместе с ключами."""
    root = Path(root or HERE).resolve()          # папки конфига уже полные: config.load их resolve-ит
    return [(key, path) for key, path in (("data", config.data_dir), ("out", config.out_dir),
                                          ("secrets", config.secrets_dir))
            if _inside(path, root) and not any(_inside(path, root / name) for name in GITIGNORED_DIRS)]


def check(config: Config) -> int:
    """Сводка для настройки: источники, задания, чего не хватает, последний снимок. Файлы
    секретов не читаются — проверяется только, что они есть. 0 — у включённых источников
    всё на месте; 1 — чего-то не хватает или включённых источников нет. Папка [paths] внутри
    репозитория, которую .gitignore не закрывает, — предупреждение (GIT_WARNING); код от него не меняется."""
    status = _read_json(config.data_dir / "status.json")
    print(f"конфиг: {config.path or 'собран в коде'}")
    print(f"свои сутки: UTC{config.utc_offset_hours:+g}; данные: {config.data_dir}; страница: {config.out_dir}")
    print(f"ключи: {config.secrets_dir}")
    for key, path in unignored_dirs(config):
        print(GIT_WARNING.format(key=key, path=path))
    active = jobs.enabled(config)
    if not active:
        print("включённых источников нет — поставьте enabled = true в нужной таблице [sources.<имя>] "
              "или добавьте [[metrics]] в config.toml")
        return 1
    if config.metrics:
        # ключ задания — metric-<key>: по нему `one`; заголовок — чтобы узнать метрику в списке
        print(f"свои метрики: {', '.join(f'{jobs.metric_key(m)} «{m.title}»' for m in config.metrics)}")
    lacking: list[str] = []          # источники, которым чего-то не хватает, в порядке заданий
    for job in active:
        gaps = jobs.missing_settings(job, config) + [f"файл {name}" for name in jobs.missing_files(job, config)]
        entry = status.get(job.key) if isinstance(status.get(job.key), dict) else {}
        last = entry.get("last_ok") or "снимков нет"
        line = f"{job.key:16} {job.plan:7} последний снимок: {last}"
        if gaps:
            if job.source not in lacking:
                lacking.append(job.source)
            line += f"; не хватает: {', '.join(gaps)}"
        if entry.get("last_error"):
            line += f"; последняя ошибка: {entry['last_error']}"
        print(line)
    for source in lacking:
        print(f"как подключить {source}: {_howto(source)}")
    off = [name for name in SOURCES if not config.enabled(name)]
    if off:
        print(f"выключены: {', '.join(off)}")
    return 1 if lacking else 0


def _howto(source: str) -> str:
    """Где прочитать, как подключить источник: его страница в docs, если она есть."""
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
            print(f"run.py: источник {job.source} выключен — поставьте enabled = true в [sources.{job.source}] конфига",
                  file=sys.stderr)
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
