#!/usr/bin/env python3
"""Сканер секретов этого репозитория: рабочее дерево, индекс (--staged) или вся история git (--history).

Проверяет именно этот репозиторий (каталог над scripts/), из какой бы папки его ни запустили.

    python scripts/secret_scan.py             # рабочее дерево
    python scripts/secret_scan.py --staged    # индекс: ровно то, что уйдёт в коммит (так зовёт хук)
    python scripts/secret_scan.py --history   # каждый блоб каждого коммита всех веток

Рабочее дерево — это файлы под git и новые, ещё не добавленные; то, что закрыто .gitignore
(config.toml, data/, out/, secrets/), не читается: там секретам и положено лежать. В папке без
git сканер обходит файлы сам и пропускает те же личные папки. Индекс — файлы в том виде, в каком
их добавил `git add`: если после него ключ убрали только в редакторе, в коммит уйдёт версия с
ключом, и --staged её увидит, а проверка рабочего дерева — нет.

Exit 0 — чисто; exit 1 — есть совпадения (печатает файл, тип, первые 12 символов); exit 2 —
сканер не отработал (неизвестный флаг, git не ответил, сбой): хук отличает это от находки. Хиты
проверять глазами: допустимые (публичный хэш, id объекта) добавлять точечно в ALLOW.

Файлы-ключи (SECRET_FILES: сессия Telegram, шаги её входа, JSON клиента Google) — находка по
одному имени, что бы в них ни лежало: сессия Telethon — бинарная база SQLite. Остальные бинарные
файлы (NUL-байт в первых 8 КиБ) пропускаются: hex внутри них — не секреты.

Фикстуры в tests/fixtures — выдуманные данные в формате настоящих ответов API. Если добавляете
фикстуру из живого ответа — вычистите подписанные URL (avatarUrl, CDN с подписью), токены и
всё личное: сканер ловит только то, что похоже на ключ.

Гейт: pre-commit (.githooks/pre-commit, включается `git config core.hooksPath .githooks`)
проверяет индекс; шаг CI — рабочее дерево, индекс и историю.
"""
import argparse
import fnmatch
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]

PATTERNS = [
    # ключи источников этого проекта (в скобках — файл в папке секретов)
    ("hex-token", re.compile(r"\b[0-9a-fA-F]{32,}\b")),                 # и api_hash Telegram (telegram.json)
    ("meta-token", re.compile(r"\bEAA[A-Za-z0-9]{30,}")),               # Instagram через Facebook (instagram.json)
    # токен «входа через Instagram»: сборщик его не принимает, но получить его по ошибке легко
    ("instagram-token", re.compile(r"\bIG(?:AA|QV|QW)[A-Za-z0-9_-]{30,}")),
    ("threads-token", re.compile(r"\bTH[A-Za-z0-9]{40,}")),             # threads.json
    ("google-client-secret", re.compile(r"\bGOCSPX-[A-Za-z0-9_-]{20,}")),   # youtube.json, JSON клиента
    ("google-refresh-token", re.compile(r"\b1//0[A-Za-z0-9_-]{30,}")),  # youtube.json
    ("google-access-token", re.compile(r"\bya29\.[A-Za-z0-9_-]{30,}")),
    ("google-key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    # у настоящего токена после префикса 36 символов; фейки тестов короче и шаблону не отвечают (apify.json)
    ("apify", re.compile(r"\bapify_api_[A-Za-z0-9]{30,}")),
    # ключ сервисного аккаунта Google (ga4.json). Заголовок собран из кусков: строкой он нашёл бы сам
    # себя. Ловит и PEM в JSON (перевод строки — \n)
    ("private-key", re.compile("-" * 5 + r"BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY" + "-" * 5)),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{20,}\.")),
    # распространённые ключи других сервисов: им тоже не место в открытом репозитории
    ("openai-key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("telegram-bot", re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b")),
    ("github-token", re.compile(r"\b(gho_|ghp_|ghu_|github_pat_)[A-Za-z0-9_]{20,}")),
    ("notion", re.compile(r"\b(secret_|ntn_)[A-Za-z0-9]{20,}")),
    ("groq", re.compile(r"\bgsk_[A-Za-z0-9]{20,}")),
    ("elevenlabs", re.compile(r"\bsk_[0-9a-f]{40,}")),
]
# Файлы, которые целиком — доступ к аккаунту: находка по имени (без учёта регистра), что бы внутри
# ни лежало. Те же маски — в .gitignore: вне папки секретов такой файл не попадёт в `git add .`
SECRET_FILES = ("*.session", "*.session-journal", "*.login.json", "client_secret*.json")
ALLOW: set[tuple[str, str]] = set()  # (relpath, matched_prefix12)
# без git .gitignore прочитать нечем: личное в корне и кэши где угодно пропускаются по именам
PRIVATE_TOP = {"data", "out", "secrets", "demo", "config.toml"}
CACHE_DIRS = {".git", "__pycache__", ".pytest_cache", ".venv", "node_modules"}
BATCH = 500   # блобов на один вызов git cat-file: память — на одну пачку, а не на всю историю


def _git(*args: str, data: bytes | None = None) -> bytes:
    return subprocess.run(["git", "-C", str(ROOT), *args], input=data,
                          capture_output=True, check=True).stdout


def secret_file(rel: str) -> bool:
    """Имя файла — из SECRET_FILES: такой файл — ключ сам по себе."""
    name = PurePosixPath(rel).name.lower()
    return any(fnmatch.fnmatchcase(name, mask) for mask in SECRET_FILES)


def scan_text(rel: str, raw: bytes) -> list[str]:
    """Находки в файле rel с содержимым raw: файл-ключ по имени, затем шаблоны по тексту."""
    hits = [f"{rel}: secret-file: файл-ключ по имени"] if secret_file(rel) else []
    if b"\0" in raw[:8192]:
        return hits   # бинарь — см. docstring
    text = raw.decode("utf-8", errors="ignore")
    for label, rx in PATTERNS:
        for m in rx.finditer(text):
            if (rel, m.group(0)[:12]) in ALLOW:
                continue
            hits.append(f"{rel}: {label}: {m.group(0)[:12]}…")
    return hits


def _walk() -> list[str]:
    """Файлы дерева без git: всё, кроме личного в корне (PRIVATE_TOP) и кэшей."""
    found = []
    for path in sorted(ROOT.rglob("*")):
        rel = path.relative_to(ROOT)
        if not path.is_file() or rel.parts[0] in PRIVATE_TOP or any(part in CACHE_DIRS for part in rel.parts):
            continue
        found.append(rel.as_posix())
    return found


def worktree_files() -> list[str]:
    """Файлы под git и новые неигнорируемые; папка не под git — обход дерева."""
    try:
        listed = _git("ls-files", "-z", "--cached", "--others", "--exclude-standard")
    except (OSError, subprocess.CalledProcessError):
        return _walk()
    return sorted(set(filter(None, listed.decode("utf-8").split("\0"))))


def tracked() -> list[str]:
    hits = []
    for rel in worktree_files():
        try:
            raw = (ROOT / rel).read_bytes()
        except OSError:
            continue
        hits += scan_text(rel, raw)
    return hits


def _blobs(shas: list[str]) -> Iterator[tuple[str, bytes]]:
    """(sha, содержимое) блобов через git cat-file --batch, пачками по BATCH. Ответ на каждый
    объект: «<sha> <тип> <размер>\\n<содержимое>\\n», на отсутствующий — «<sha> missing\\n»."""
    for start in range(0, len(shas), BATCH):
        part = shas[start:start + BATCH]
        out = _git("cat-file", "--batch", data="".join(f"{sha}\n" for sha in part).encode("ascii"))
        pos = 0
        for sha in part:
            end = out.index(b"\n", pos)
            header = out[pos:end].split()
            pos = end + 1
            if len(header) != 3:
                continue   # missing: читать нечего
            size = int(header[2])
            yield sha, out[pos:pos + size]
            pos += size + 1   # перевод строки после содержимого


def staged() -> list[str]:
    """Индекс — то, что уйдёт в коммит, в том виде, в каком файлы добавил git add. В хуке git
    сам подставляет нужный индекс (GIT_INDEX_FILE), в том числе для `git commit -a` и `git commit <путь>`."""
    paths: dict[str, set[str]] = {}
    for record in _git("ls-files", "--stage", "-z").split(b"\0"):
        if not record:
            continue
        meta, _, path = record.partition(b"\t")
        mode, sha, _stage = meta.decode("ascii").split(" ")
        if mode == "160000":
            continue   # подмодуль: в индексе коммит, а не файл
        paths.setdefault(sha, set()).add(path.decode("utf-8", errors="replace"))
    hits = []
    for sha, raw in _blobs(list(paths)):
        for rel in sorted(paths[sha]):
            hits += scan_text(rel, raw)
    return hits


def history() -> list[str]:
    """Каждый уникальный блоб, достижимый из всех ссылок, под каждым своим путём."""
    paths: dict[str, set[str]] = {}
    for line in _git("rev-list", "--objects", "--all").decode("utf-8").splitlines():
        sha, _, path = line.partition(" ")
        if path:
            paths.setdefault(sha, set()).add(path)
    if not paths:
        return []
    kinds = _git("cat-file", "--batch-check=%(objectname) %(objecttype)",
                 data="\n".join(paths).encode("ascii") + b"\n").decode("ascii").split("\n")
    blobs = [k.split()[0] for k in kinds if k.endswith(" blob")]
    hits = []
    for sha, raw in _blobs(blobs):
        for rel in sorted(paths[sha]):
            hits += [f"{h} (блоб {sha[:10]})" for h in scan_text(rel, raw)]
    return hits


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Сканер секретов: exit 0 — чисто, 1 — находки, 2 — не отработал.")
    where = parser.add_mutually_exclusive_group()
    where.add_argument("--staged", action="store_true", help="индекс: то, что уйдёт в коммит (так зовёт хук)")
    where.add_argument("--history", action="store_true", help="каждый блоб каждого коммита всех веток")
    args = parser.parse_args(argv)   # неизвестный флаг — exit 2
    try:
        hits = staged() if args.staged else history() if args.history else tracked()
    except Exception as e:   # любой сбой должен отличаться от находки; текст ошибки не печатается
        print(f"secret_scan не отработал: {type(e).__name__}", file=sys.stderr)
        return 2
    for h in hits:
        print(h)
    print("hits:", len(hits))
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main())
