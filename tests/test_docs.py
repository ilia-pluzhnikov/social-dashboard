"""The documents say only what the code and the repository have: the error texts of the "If something
goes wrong" table in AGENTS.md, the Windows commands, what .gitignore covers, where requests go, the
schedule, token expiry and card labels."""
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
    """The text as one line: Markdown line breaks do not get in the way of a phrase."""
    return " ".join(text.split())


def _section(text: str, title: str) -> str:
    return text.split(f"\n{title}\n", 1)[1].split("\n## ", 1)[0]


def _code_blocks(text: str) -> list[tuple[str, list[str]]]:
    """(language, lines) of every ``` block, indented ones too, as inside numbered steps."""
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


# --- the "symptom → cause" table in AGENTS.md quotes real messages ---

def _literals(path: Path):
    """The strings of a Python file as they reach the output: adjacent literals joined, f-string
    substitutions as \\x00."""
    for node in ast.walk(ast.parse(_read(path))):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.value
        elif isinstance(node, ast.JoinedStr):
            yield "".join(part.value if isinstance(part, ast.Constant) else "\x00" for part in node.values)


def _corpus() -> str:
    """Everything the code can print: the strings of the runner, the render, the collectors and the
    scripts, and the page text."""
    py = [ROOT / "run.py", ROOT / "render.py", *sorted((ROOT / "socialdash").rglob("*.py")),
          *sorted((ROOT / "collectors").glob("*.py")), *sorted((ROOT / "scripts").glob("*.py"))]
    return "\n".join([text for path in py for text in _literals(path)]
                     + [_read(path) for path in sorted((ROOT / "web").glob("*.js"))])


def _symptom_cells() -> list[str]:
    """The first column of every row of the "If something goes wrong" table."""
    cells = []
    for line in _section(_read(ROOT / "AGENTS.md"), "## If something goes wrong").splitlines():
        if line.startswith("| ") and not line.startswith("| Symptom"):
            cells.append(line[2:].split(" | ", 1)[0])
    return cells


# Texts not from the code: Python, Windows and Debian print them.
EXTERNAL = {"ModuleNotFoundError: No module named 'requests'", "Python was not found…",
            "ensurepip is not available"}
# What in a quote is substituted or printed by code other than ours (an ellipsis, <name>, 'value', X,
# numbers, exception names, argparse prefixes), and the borders of the parts the code glues a message from.
SPLIT = re.compile(r"…|<[^<>]*>|'[^']*'|\b[A-Z]\b|\d+(?:\.\d+)?|\b\w*Error\b|[\w.]+\.py: error: "
                   r"|argument --[\w-]+: | — |: |; |, |\(|\)")


def _pieces(quote: str) -> list[str]:
    parts = (part.strip(" .:;,/\"«»~$") for part in SPLIT.split(quote))
    return [part for part in parts if len(part) >= 4]


def _found(piece: str, corpus: str) -> bool:
    """A piece of a quote is in the code; a path like sources.habr.login the code builds from parts, so it
    is looked up by parts."""
    if piece in corpus:
        return True
    return bool(re.fullmatch(r"[\w.]+", piece)) and all(part in corpus for part in piece.split(".") if len(part) >= 3)


def test_symptom_table_quotes_messages_the_code_prints():
    """An agent looks up an error text in the table: a quote the code does not print leads it astray."""
    corpus = _corpus()
    quotes = [quote for cell in _symptom_cells() for quote in re.findall(r"`([^`]+)`", cell)]
    assert len(quotes) > 30
    missing = [(quote, piece) for quote in quotes if quote not in EXTERNAL
               for piece in _pieces(quote) if not _found(piece, corpus)]
    assert not missing, missing


def test_symptom_pieces_catch_a_paraphrase():
    """The check above catches a paraphrase, not only a typo: that happened with a disabled source."""
    corpus = _corpus()
    assert not all(_found(p, corpus) for p in _pieces("run.py: source X is disabled in the config — add [sources.X]"))
    assert all(_found(p, corpus) for p in _pieces(
        "run.py: source X is disabled — set enabled = true in [sources.X] of the config"))


def test_step_5_accepts_no_enabled_sources_yet():
    """Without Habr, check after step 5 answers "no sources enabled": step 5 calls that normal."""
    step = _flat(_read(ROOT / "AGENTS.md").split("## Step 5.", 1)[1].split("## Step 6.", 1)[0])
    assert '"no sources enabled"' in step


def test_habr_403_is_explained():
    """Habr is the first source to check, and its bot protection answers 403 with an empty body. The
    collector prints its own explanation instead (BLOCKED in collectors/habr.py), and the document and the
    table quote it."""
    blocked = next(text for text in _literals(ROOT / "collectors" / "habr.py") if text.startswith("HTTP 403: "))
    head = blocked.split(" — ", 1)[0]     # "HTTP 403: Habr is temporarily limiting requests … (bot protection)"
    assert head in _flat(_read(SOURCES_DOCS / "habr.md"))
    assert any("(Habr" in cell and head in cell for cell in _symptom_cells())


def test_docs_name_the_retry_limit_of_the_runner():
    """auto retries the failed jobs of a daily plan on the same day, up to MAX_TRIES runs in all: the
    documents that describe the schedule name the same number."""
    for path in (ROOT / "AGENTS.md", ROOT / "docs" / "setup.md", ROOT / "docs" / "architecture.md",
                 SOURCES_DOCS / "habr.md", SOURCES_DOCS / "site.md"):
        assert f"up to {run.MAX_TRIES} runs" in _flat(_read(path)), path.name


def test_scheduled_task_check_explains_running_codes():
    """Right after Start-ScheduledTask, LastTaskResult is 267009 (the task is running), not 0."""
    for path in DOCS:
        text = _read(path)
        if "Start-ScheduledTask" in text:
            assert "267009" in text and "LastTaskResult" in text, path.name


# --- Windows commands and secrets in commands ---

def test_key_file_check_reads_bytes_like_collectors():
    """The collectors read the key file as bytes: json itself recognizes UTF-8 with a BOM and UTF-16 (what
    Notepad and PowerShell 5.1 write). The format check in the documents reads it the same way, or it would
    reject a file the collector accepts."""
    commands = [line for path in DOCS for _, block in _code_blocks(_read(path)) for line in block
                if "json.load(open(" in line]
    assert len(commands) >= 3
    assert all("'rb'" in line and "encoding=" not in line for line in commands), commands


def _url(line: str) -> str:
    found = re.search(r"https://[^\s\"]+", line)
    return found.group(0) if found else line


def test_every_curl_command_has_a_windows_twin():
    """In PowerShell a `\\` line break does not work, and `curl` in Windows PowerShell is Invoke-WebRequest:
    every curl command has a one-line curl.exe twin."""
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
    """An address with the app secret goes from the browser into its history and its sync, and a command
    goes into the shell history."""
    for path in DOCS:
        text = _read(path)
        if any("client_secret=" in line for _, block in _code_blocks(text) for line in block):
            assert re.search(r"browser's address bar", _flat(text)) and "HistorySavePath" in text, path.name
    rules = _flat(_section(_read(ROOT / "AGENTS.md"), "## Safety rules"))
    assert "exchanging the Threads code and the Instagram token" in rules


# --- what .gitignore covers ---

def _gitignored_roots() -> set[str]:
    return {line.strip() for line in _read(ROOT / ".gitignore").splitlines() if line.startswith("/")}


def test_paths_promise_only_what_gitignore_covers():
    """.gitignore covers only the default names at the root; for a folder with another name, the example
    and setup.md say to keep it outside the repository, and do not promise it "does not get into git"."""
    text = _read(ROOT / "config.example.toml")
    block = text[text.index("[schedule]"):text.index("[sources.")]     # [paths] and the comment above it
    defaults = dict(re.findall(r'^# (\w+) = "([^"]+)"', block, re.M))
    assert set(defaults) == {"data", "out", "secrets"}
    assert {f"/{name}/" for name in defaults.values()} | {"/config.toml"} <= _gitignored_roots()
    assert "get into git" not in block and "outside the repository" in block
    assert "Keep a folder with any other name outside the repository" in _flat(_read(ROOT / "docs" / "setup.md"))
    assert "and only those folders" in _flat(_section(_read(ROOT / "AGENTS.md"), "## Safety rules"))


def _metric_examples() -> list[dict]:
    """The [[metrics]] tables of the examples: the toml blocks of docs/metrics.md and the uncommented tail
    of the example config."""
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
    """A metric command runs from the config.toml folder, that is, from the repository: a relative script
    and its data would sit there, and `git add .` would take them. The paths in the examples are full, and
    your own script is outside the clone."""
    commands = [table["command"] for table in _metric_examples() if "command" in table]
    assert len(commands) >= 2
    for argv in commands:
        assert all(_absolute(arg) for arg in argv), argv
        assert not any("social-dashboard/" in arg for arg in argv[1:]), argv


def test_metric_doc_says_how_the_address_reaches_the_collector():
    """The runner passes a custom metric's address in an environment variable, not as an argument: the
    process list does not show it. The document names both the variable and the collector's flag."""
    text = _read(ROOT / "docs" / "metrics.md")
    assert jobs.METRIC_URL_ENV in text and "--url-from-env" in text


# --- token expiry and card labels ---

def test_instagram_doc_names_every_token_expiry_the_page_counts():
    """Source health and the card note count the Instagram token expiry by the earliest of the TOKEN_EXPIRY
    fields: the document names each one, or the person waits for a warning about one date while the token
    dies on the other."""
    text = _read(SOURCES_DOCS / "instagram.md")
    for path in health.TOKEN_EXPIRY["instagram-daily"]:
        assert f"`{path[-1]}`" in text, path


def test_day_row_labels_in_docs_follow_the_plan():
    """Under the number of a daily source's card are "day before" and "last day", under an hourly one's
    "yesterday" and "today" (render.py sets cadence from the plan of the job keyed by the platform): a
    platform's document does not promise the labels of the other kind."""
    for platform in PLATFORMS:
        text = _flat(_read(SOURCES_DOCS / f"{platform}.md"))
        if '"today"' in text or '"last day"' in text:
            daily = jobs.BY_KEY[platform].plan != "hourly"
            assert ('"last day"' in text) == daily and ('"today"' in text) != daily, platform


# --- where requests go, what looks like a goal ---

def test_intro_names_every_place_requests_go():
    """Besides the platforms' APIs, requests go to Apify (LinkedIn) and to the addresses of custom metrics."""
    for path in (ROOT / "README.md", ROOT / "docs" / "setup.md"):
        intro = _flat(_read(path).split("\n## ", 1)[0])
        assert "Apify" in intro and "custom metrics" in intro, path.name


def test_docs_own_up_to_the_posts_target():
    """"No goals" in README and AGENTS.md honestly mentions the one target from the config."""
    if "posts_per_week_target" in _read(ROOT / "config.example.toml"):
        for name in ("README.md", "AGENTS.md"):
            assert "posts_per_week_target" in _read(ROOT / name), name
