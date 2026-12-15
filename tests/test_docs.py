"""Документы говорят только то, что есть в коде и в репозитории: тексты ошибок таблицы «Если что-то
не так» в AGENTS.md, команды для Windows, что закрывает .gitignore, куда уходят запросы, расписание,
сроки токенов и подписи карточек."""
import ast
import re
import tomllib
from pathlib import Path

import run
from socialdash import jobs
from socialdash.blocks import health
from socialdash.config import PLATFORMS

ROOT = Path(__file__).resolve().parent.parent
DOCS = [ROOT / "README.md", ROOT / "AGENTS.md", *sorted((ROOT / "docs").rglob("*.md"))]
SOURCES_DOCS = ROOT / "docs" / "sources"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _flat(text: str) -> str:
    """Текст одной строкой: переносы строк Markdown не мешают искать фразу."""
    return " ".join(text.split())


def _section(text: str, title: str) -> str:
    return text.split(f"\n{title}\n", 1)[1].split("\n## ", 1)[0]


def _code_blocks(text: str) -> list[tuple[str, list[str]]]:
    """(язык, строки) каждого блока ``` — и с отступом, как внутри нумерованных шагов."""
    blocks, lang, lines = [], None, []
    for line in text.splitlines():
        stripped = line.strip()
        if lang is None:
            opening = re.fullmatch(r"```(\w*)", stripped)
            if opening:
                lang, lines = opening.group(1), []
        elif stripped == "```":
            blocks.append((lang, lines))
            lang = None
        else:
            lines.append(stripped)
    return blocks


# --- таблица «симптом → причина» в AGENTS.md цитирует настоящие сообщения ---

def _literals(path: Path):
    """Строки Python-файла такими, какими они уйдут в вывод: соседние литералы склеены, подстановки
    f-строк — \\x00."""
    for node in ast.walk(ast.parse(_read(path))):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.value
        elif isinstance(node, ast.JoinedStr):
            yield "".join(part.value if isinstance(part, ast.Constant) else "\x00" for part in node.values)


def _corpus() -> str:
    """Всё, что может напечатать код: строки раннера, рендера, сборщиков и скриптов, текст страницы."""
    py = [ROOT / "run.py", ROOT / "render.py", *sorted((ROOT / "socialdash").rglob("*.py")),
          *sorted((ROOT / "collectors").glob("*.py")), *sorted((ROOT / "scripts").glob("*.py"))]
    return "\n".join([text for path in py for text in _literals(path)]
                     + [_read(path) for path in sorted((ROOT / "web").glob("*.js"))])


def _symptom_cells() -> list[str]:
    """Первый столбец каждой строки таблицы «Если что-то не так»."""
    cells = []
    for line in _section(_read(ROOT / "AGENTS.md"), "## Если что-то не так").splitlines():
        if line.startswith("| ") and not line.startswith("| Симптом"):
            cells.append(line[2:].split(" | ", 1)[0])
    return cells


# Тексты не из кода: их печатают Python, Windows и Debian.
EXTERNAL = {"ModuleNotFoundError: No module named 'requests'", "Python was not found…",
            "ensurepip is not available"}
# Что в цитате подставлено или напечатано не нашим кодом — многоточие, <имя>, 'значение', X, числа, имена
# исключений, префиксы argparse — и границы частей сообщения, которые код склеивает из кусков.
SPLIT = re.compile(r"…|<[^<>]*>|'[^']*'|\b[A-Z]\b|\d+(?:\.\d+)?|\b\w*Error\b|[\w.]+\.py: error: "
                   r"|argument --[\w-]+: | — |: |; |, |\(|\)")


def _pieces(quote: str) -> list[str]:
    parts = (part.strip(" .:;,/\"«»~$") for part in SPLIT.split(quote))
    return [part for part in parts if len(part) >= 4]


def _found(piece: str, corpus: str) -> bool:
    """Кусок цитаты есть в коде; путь вида sources.habr.login код собирает из частей — ищется по частям."""
    if piece in corpus:
        return True
    return bool(re.fullmatch(r"[\w.]+", piece)) and all(part in corpus for part in piece.split(".") if len(part) >= 3)


def test_symptom_table_quotes_messages_the_code_prints():
    """Агент ищет текст ошибки по таблице: цитата, которой код не печатает, ведёт мимо."""
    corpus = _corpus()
    quotes = [quote for cell in _symptom_cells() for quote in re.findall(r"`([^`]+)`", cell)]
    assert len(quotes) > 30
    missing = [(quote, piece) for quote in quotes if quote not in EXTERNAL
               for piece in _pieces(quote) if not _found(piece, corpus)]
    assert not missing, missing


def test_symptom_pieces_catch_a_paraphrase():
    """Проверка выше ловит пересказ, а не только опечатку: так было с выключенным источником."""
    corpus = _corpus()
    assert not all(_found(p, corpus) for p in _pieces("run.py: источник X выключен в конфиге — добавьте [sources.X]"))
    assert all(_found(p, corpus) for p in _pieces(
        "run.py: источник X выключен — поставьте enabled = true в [sources.X] конфига"))


def test_step_5_accepts_no_enabled_sources_yet():
    """Без Хабра check после шага 5 отвечает «включённых источников нет» — шаг 5 называет это нормой."""
    step = _flat(_read(ROOT / "AGENTS.md").split("## Шаг 5.", 1)[1].split("## Шаг 6.", 1)[0])
    assert "«включённых источников нет»" in step


def test_habr_403_is_explained():
    """Хабр — первый источник проверки, а его защита от ботов отвечает 403 с пустым телом. Сборщик печатает
    вместо него своё пояснение (BLOCKED в collectors/habr.py) — его и цитируют документ и таблица."""
    blocked = next(text for text in _literals(ROOT / "collectors" / "habr.py") if text.startswith("HTTP 403: "))
    head = blocked.split(" — ", 1)[0]     # «HTTP 403: Хабр временно ограничил запросы … (защита от ботов)»
    assert head in _flat(_read(SOURCES_DOCS / "habr.md"))
    assert any("(Хабр" in cell and head in cell for cell in _symptom_cells())


def test_docs_name_the_retry_limit_of_the_runner():
    """auto повторяет упавшие задания суточного плана в тех же сутках, всего до MAX_TRIES запусков: документы,
    которые описывают расписание, называют то же число."""
    for path in (ROOT / "AGENTS.md", ROOT / "docs" / "setup.md", ROOT / "docs" / "architecture.md",
                 SOURCES_DOCS / "habr.md", SOURCES_DOCS / "site.md"):
        assert f"до {run.MAX_TRIES} запусков" in _flat(_read(path)), path.name


def test_scheduled_task_check_explains_running_codes():
    """Сразу после Start-ScheduledTask LastTaskResult — 267009 (задача идёт), а не 0."""
    for path in DOCS:
        text = _read(path)
        if "Start-ScheduledTask" in text:
            assert "267009" in text and "LastTaskResult" in text, path.name


# --- команды для Windows и секреты в командах ---

def test_key_file_check_reads_bytes_like_collectors():
    """Сборщики читают файл ключей байтами: json сам узнаёт UTF-8 с BOM и UTF-16 (так пишут Блокнот и
    PowerShell 5.1). Проверка формата в документах читает так же — иначе отвергла бы файл, который сборщик
    примет."""
    commands = [line for path in DOCS for _, block in _code_blocks(_read(path)) for line in block
                if "json.load(open(" in line]
    assert len(commands) >= 3
    assert all("'rb'" in line and "encoding=" not in line for line in commands), commands


def _url(line: str) -> str:
    found = re.search(r"https://[^\s\"]+", line)
    return found.group(0) if found else line


def test_every_curl_command_has_a_windows_twin():
    """В PowerShell перенос `\\` не работает, а `curl` в Windows PowerShell — Invoke-WebRequest: у каждой
    команды curl есть вариант с curl.exe одной строкой."""
    for path in DOCS:
        blocks = _code_blocks(_read(path))
        lines = [line for _, block in blocks for line in block]
        windows = {_url(line) for line in lines if line.startswith("curl.exe ")}
        for line in lines:
            if line.startswith("curl "):
                assert _url(line) in windows, (path.name, line)
        for lang, block in blocks:
            if lang in ("powershell", "bat", "cmd"):
                assert not any(line.endswith("\\") for line in block), (path.name, block)


def test_commands_with_app_secret_warn_about_history():
    """Адрес с секретом приложения из браузера уходит в историю и её синхронизацию, команда — в историю
    оболочки."""
    for path in DOCS:
        text = _read(path)
        if any("client_secret=" in line for _, block in _code_blocks(text) for line in block):
            assert re.search(r"адресн\w+ строк\w* браузера", _flat(text)) and "HistorySavePath" in text, path.name
    rules = _flat(_section(_read(ROOT / "AGENTS.md"), "## Правила безопасности"))
    assert "обмен кода Threads и токена Instagram" in rules


# --- что закрывает .gitignore ---

def _gitignored_roots() -> set[str]:
    return {line.strip() for line in _read(ROOT / ".gitignore").splitlines() if line.startswith("/")}


def test_paths_promise_only_what_gitignore_covers():
    """.gitignore закрывает только имена по умолчанию в корне; папку под другим именем образец и
    setup.md велят держать вне репозитория, а не обещают «в git не попадает»."""
    text = _read(ROOT / "config.example.toml")
    block = text[text.index("[schedule]"):text.index("[sources.")]     # [paths] и комментарий над ней
    defaults = dict(re.findall(r'^# (\w+) = "([^"]+)"', block, re.M))
    assert set(defaults) == {"data", "out", "secrets"}
    assert {f"/{name}/" for name in defaults.values()} | {"/config.toml"} <= _gitignored_roots()
    assert "в git не попада" not in block and "вне репозитория" in block
    assert "Папку под другим именем держите вне репозитория" in _flat(_read(ROOT / "docs" / "setup.md"))
    assert "и только они" in _flat(_section(_read(ROOT / "AGENTS.md"), "## Правила безопасности"))


def _metric_examples() -> list[dict]:
    """Таблицы [[metrics]] из примеров: блоки toml в docs/metrics.md и раскомментированный хвост образца."""
    tables = []
    for lang, block in _code_blocks(_read(ROOT / "docs" / "metrics.md")):
        if lang == "toml":
            tables += tomllib.loads("\n".join(block)).get("metrics", [])
    text = _read(ROOT / "config.example.toml")
    tail = text[text.index("# [[metrics]]"):].splitlines()
    tables += tomllib.loads("\n".join(line[2:] if line.startswith("# ") else "" for line in tail))["metrics"]
    return tables


def _absolute(arg: str) -> bool:
    return arg.startswith("/") or re.match(r"[A-Za-z]:[/\\]", arg) is not None


def test_metric_command_examples_keep_own_files_outside_the_repo():
    """Команда метрики запускается из папки config.toml, то есть из репозитория: относительный скрипт и
    его данные лежали бы там, и `git add .` забрал бы их. Пути в примерах полные, свой скрипт — вне клона."""
    commands = [table["command"] for table in _metric_examples() if "command" in table]
    assert len(commands) >= 2
    for argv in commands:
        assert all(_absolute(arg) for arg in argv), argv
        assert not any("social-dashboard/" in arg for arg in argv[1:]), argv


def test_metric_doc_says_how_the_address_reaches_the_collector():
    """Раннер отдаёт адрес своей метрики переменной окружения, а не аргументом: его не видно в списке
    процессов. Документ называет и переменную, и флаг сборщика."""
    text = _read(ROOT / "docs" / "metrics.md")
    assert jobs.METRIC_URL_ENV in text and "--url-from-env" in text


# --- сроки токенов и подписи карточек ---

def test_instagram_doc_names_every_token_expiry_the_page_counts():
    """Здоровье и заметка карточки считают срок токена Instagram по самому раннему из полей TOKEN_EXPIRY:
    документ называет каждое — иначе человек ждёт предупреждения по одному сроку, а токен умрёт по другому."""
    text = _read(SOURCES_DOCS / "instagram.md")
    for path in health.TOKEN_EXPIRY["instagram-daily"]:
        assert f"`{path[-1]}`" in text, path


def test_day_row_labels_in_docs_follow_the_plan():
    """Под числом карточки суточного источника — «сутками раньше» и «за сутки», почасового — «вчера» и
    «сегодня» (render.py ставит cadence по плану задания с ключом площадки): документ площадки не обещает
    чужих подписей."""
    for platform in PLATFORMS:
        text = _flat(_read(SOURCES_DOCS / f"{platform}.md"))
        if "«сегодня»" in text or "«за сутки»" in text:
            daily = jobs.BY_KEY[platform].plan != "hourly"
            assert ("«за сутки»" in text) == daily and ("«сегодня»" in text) != daily, platform


# --- куда уходят запросы, что похоже на цель ---

def test_intro_names_every_place_requests_go():
    """Кроме API площадок запросы уходят в Apify (LinkedIn) и на адреса своих метрик."""
    for path in (ROOT / "README.md", ROOT / "docs" / "setup.md"):
        intro = _flat(_read(path).split("\n## ", 1)[0])
        assert "Apify" in intro and "метрик" in intro, path.name


def test_docs_own_up_to_the_posts_target():
    """«Целей нет» в README и AGENTS.md честно оговаривает единственный ориентир из конфига."""
    if "posts_per_week_target" in _read(ROOT / "config.example.toml"):
        for name in ("README.md", "AGENTS.md"):
            assert "posts_per_week_target" in _read(ROOT / name), name
