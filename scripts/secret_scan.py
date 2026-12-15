#!/usr/bin/env python3
"""Secret scanner of this repository: the working tree, the index (--staged) or the whole git history (--history).

It checks this very repository (the folder above scripts/), whatever folder it is started from.

    python scripts/secret_scan.py             # the working tree
    python scripts/secret_scan.py --staged    # the index: exactly what goes into the commit (the hook calls this)
    python scripts/secret_scan.py --history   # every blob of every commit of all branches

The working tree is the files under git plus new ones not added yet; what .gitignore covers
(config.toml, data/, out/, secrets/) is not read: that is where secrets belong. In a folder without
git the scanner walks the files itself and skips the same private folders. The index is the files as
`git add` added them: if a key was then removed only in the editor, the version with the key goes
into the commit, and --staged sees it while a working tree check does not.

Exit 0: clean; exit 1: matches (prints the file, the type, the first 12 characters); exit 2: the
scanner did not work (an unknown flag, git did not answer, a crash): the hook tells this from a hit.
Check hits by eye: add the acceptable ones (a public hash, an object id) to ALLOW one by one.

Key files (SECRET_FILES: the Telegram session, the steps of its login, a Google client JSON) are a hit
by name alone, whatever they hold: a Telethon session is a binary SQLite database. Other binary files
(a NUL byte in the first 8 KiB) are skipped: hex inside them is not a secret.

The fixtures in tests/fixtures are invented data in the format of real API responses. If you add a
fixture from a live response, clean out signed URLs (avatarUrl, a signed CDN), tokens and anything
personal: the scanner catches only what looks like a key.

Gate: pre-commit (.githooks/pre-commit, turned on with `git config core.hooksPath .githooks`)
checks the index; the CI step checks the working tree, the index and the history.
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
    # keys of this project's sources (in brackets: the file in the secrets folder)
    ("hex-token", re.compile(r"\b[0-9a-fA-F]{32,}\b")),                 # and the Telegram api_hash (telegram.json)
    ("meta-token", re.compile(r"\bEAA[A-Za-z0-9]{30,}")),               # Instagram via Facebook (instagram.json)
    # an "Instagram Login" token: the collector does not take it, but it is easy to get one by mistake
    ("instagram-token", re.compile(r"\bIG(?:AA|QV|QW)[A-Za-z0-9_-]{30,}")),
    ("threads-token", re.compile(r"\bTH[A-Za-z0-9]{40,}")),             # threads.json
    ("google-client-secret", re.compile(r"\bGOCSPX-[A-Za-z0-9_-]{20,}")),   # youtube.json, the client JSON
    ("google-refresh-token", re.compile(r"\b1//0[A-Za-z0-9_-]{30,}")),  # youtube.json
    ("google-access-token", re.compile(r"\bya29\.[A-Za-z0-9_-]{30,}")),
    ("google-key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    # a real token has 36 characters after the prefix; test fakes are shorter and do not match (apify.json)
    ("apify", re.compile(r"\bapify_api_[A-Za-z0-9]{30,}")),
    # a Google service account key (ga4.json). The header is built from pieces: as one string it would find
    # itself. Also catches a PEM inside JSON (the newline written as \n)
    ("private-key", re.compile("-" * 5 + r"BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY" + "-" * 5)),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{20,}\.")),
    # common keys of other services: they do not belong in a public repository either
    ("openai-key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("telegram-bot", re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b")),
    ("github-token", re.compile(r"\b(gho_|ghp_|ghu_|github_pat_)[A-Za-z0-9_]{20,}")),
    ("notion", re.compile(r"\b(secret_|ntn_)[A-Za-z0-9]{20,}")),
    ("groq", re.compile(r"\bgsk_[A-Za-z0-9]{20,}")),
    ("elevenlabs", re.compile(r"\bsk_[0-9a-f]{40,}")),
]
# Files that are account access as a whole: a hit by name (case-insensitive), whatever they hold.
# .gitignore has the same masks: outside the secrets folder such a file does not get into `git add .`
SECRET_FILES = ("*.session", "*.session-journal", "*.login.json", "client_secret*.json")
ALLOW: set[tuple[str, str]] = set()  # (relpath, matched_prefix12)
# without git there is nothing to read .gitignore with: private root entries and caches anywhere are skipped by name
PRIVATE_TOP = {"data", "out", "secrets", "demo", "config.toml"}
CACHE_DIRS = {".git", "__pycache__", ".pytest_cache", ".venv", "node_modules"}
BATCH = 500   # blobs per git cat-file call: memory for one batch, not for the whole history


def _git(*args: str, data: bytes | None = None) -> bytes:
    return subprocess.run(["git", "-C", str(ROOT), *args], input=data,
                          capture_output=True, check=True).stdout


def secret_file(rel: str) -> bool:
    """The file name matches SECRET_FILES: such a file is a key by itself."""
    name = PurePosixPath(rel).name.lower()
    return any(fnmatch.fnmatchcase(name, mask) for mask in SECRET_FILES)


def scan_text(rel: str, raw: bytes) -> list[str]:
    """Hits in the file rel with the content raw: a key file by name, then the patterns over the text."""
    hits = [f"{rel}: secret-file: a key file by its name"] if secret_file(rel) else []
    if b"\0" in raw[:8192]:
        return hits   # binary: see the docstring
    text = raw.decode("utf-8", errors="ignore")
    for label, rx in PATTERNS:
        for m in rx.finditer(text):
            if (rel, m.group(0)[:12]) in ALLOW:
                continue
            hits.append(f"{rel}: {label}: {m.group(0)[:12]}…")
    return hits


def _walk() -> list[str]:
    """Tree files without git: everything except private root entries (PRIVATE_TOP) and caches."""
    found = []
    for path in sorted(ROOT.rglob("*")):
        rel = path.relative_to(ROOT)
        if not path.is_file() or rel.parts[0] in PRIVATE_TOP or any(part in CACHE_DIRS for part in rel.parts):
            continue
        found.append(rel.as_posix())
    return found


def worktree_files() -> list[str]:
    """Files under git and new non-ignored ones; a folder not under git: a walk of the tree."""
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
    """(sha, content) of blobs through git cat-file --batch, BATCH at a time. The answer for each
    object: "<sha> <type> <size>\\n<content>\\n", for a missing one: "<sha> missing\\n"."""
    for start in range(0, len(shas), BATCH):
        part = shas[start:start + BATCH]
        out = _git("cat-file", "--batch", data="".join(f"{sha}\n" for sha in part).encode("ascii"))
        pos = 0
        for sha in part:
            end = out.index(b"\n", pos)
            header = out[pos:end].split()
            pos = end + 1
            if len(header) != 3:
                continue   # missing: nothing to read
            size = int(header[2])
            yield sha, out[pos:pos + size]
            pos += size + 1   # the newline after the content


def staged() -> list[str]:
    """The index: what goes into the commit, as git add added the files. In the hook git itself sets
    the right index (GIT_INDEX_FILE), for `git commit -a` and `git commit <path>` too."""
    paths: dict[str, set[str]] = {}
    for record in _git("ls-files", "--stage", "-z").split(b"\0"):
        if not record:
            continue
        meta, _, path = record.partition(b"\t")
        mode, sha, _stage = meta.decode("ascii").split(" ")
        if mode == "160000":
            continue   # a submodule: the index holds a commit, not a file
        paths.setdefault(sha, set()).add(path.decode("utf-8", errors="replace"))
    hits = []
    for sha, raw in _blobs(list(paths)):
        for rel in sorted(paths[sha]):
            hits += scan_text(rel, raw)
    return hits


def history() -> list[str]:
    """Every unique blob reachable from all refs, under each of its paths."""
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
            hits += [f"{h} (blob {sha[:10]})" for h in scan_text(rel, raw)]
    return hits


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Secret scanner: exit 0 clean, 1 hits, 2 did not work.")
    where = parser.add_mutually_exclusive_group()
    where.add_argument("--staged", action="store_true", help="the index: what goes into the commit (used by the hook)")
    where.add_argument("--history", action="store_true", help="every blob of every commit of all branches")
    args = parser.parse_args(argv)   # an unknown flag: exit 2
    try:
        hits = staged() if args.staged else history() if args.history else tracked()
    except Exception as e:   # any failure must differ from a hit; the error text is not printed
        print(f"secret_scan did not work: {type(e).__name__}", file=sys.stderr)
        return 2
    for h in hits:
        print(h)
    print("hits:", len(hits))
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main())
