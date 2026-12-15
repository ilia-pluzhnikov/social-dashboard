# tests/test_secret_scan.py — the secret scanner scripts/secret_scan.py and the hook .githooks/pre-commit:
# key patterns, key files by name, the git index and history (on a fake git), exit codes
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess

import pytest

from conftest import ROOT

_spec = importlib.util.spec_from_file_location("secret_scan", ROOT / "scripts" / "secret_scan.py")
scan = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scan)

EDGE = "-" * 5                                # the PEM header from pieces: as one string the scanner would find it
KEY = "PRIVATE " + "KEY"
BODY = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC"     # the start of any PKCS#8 RSA body: not a secret
APIFY = "apify_api_" + "A1b2C3" * 6           # from pieces; length and alphabet as in a real one
A = "Ab3dE5gH7jK9mN1pQ2rS4tU6vW8xY0z"         # 31 characters: invented tokens of the right shape are built from it
SQLITE = b"SQLite format 3\0" + b"\0" * 64    # the start of a Telethon session file: binary


def _pem(label: str) -> str:
    return f"{EDGE}BEGIN {label}{EDGE}\n{BODY}\n{EDGE}END {label}{EDGE}\n"


def _labels(hits: list[str]) -> list[str]:
    return [hit.split(": ")[1] for hit in hits]


@pytest.mark.parametrize("label", [KEY, "RSA " + KEY, "EC " + KEY, "DSA " + KEY, "OPENSSH " + KEY,
                                   "ENCRYPTED " + KEY])
def test_pem_private_key_is_a_hit(label):
    assert _labels(scan.scan_text("key.pem", _pem(label).encode("utf-8"))) == ["private-key"]


def test_service_account_json_with_short_key_id_is_a_hit():
    """A Google JSON key whose private_key_id is not 40 hex (as in the test fixtures): the PEM header is caught
    even though JSON writes the newline as \\n."""
    creds = {"type": "service_account", "private_key_id": "fixture-key-id-1", "private_key": _pem(KEY),
             "client_email": "fixture-reader@fixture-project.iam.gserviceaccount.com"}
    assert _labels(scan.scan_text("creds.json", json.dumps(creds).encode("utf-8"))) == ["private-key"]


def test_apify_token_is_a_hit_and_its_value_is_cut():
    hits = scan.scan_text("creds.json", json.dumps({"api_token": APIFY}).encode("utf-8"))
    assert _labels(hits) == ["apify"] and APIFY not in hits[0] and APIFY[:12] in hits[0]


# Tokens of the project's sources: invented, of the right shape, from pieces: as strings the scanner would find them
PROJECT_TOKENS = [
    ("meta-token", "instagram.json", "access_token", "EAA" + "G" + A * 5),
    ("instagram-token", "instagram.json", "access_token", "IG" + "AA" + A * 5),
    ("threads-token", "threads.json", "access_token", "TH" + "AA" + A * 5),
    ("google-client-secret", "youtube.json", "client_secret", "GOCSPX" + "-" + A[:28]),
    ("google-refresh-token", "youtube.json", "refresh_token", "1//0" + "g" + A * 3),
    ("google-access-token", "token.json", "token", "ya29" + "." + "a0A" + A * 4),
]


@pytest.mark.parametrize("label, rel, field, token", PROJECT_TOKENS, ids=[t[0] for t in PROJECT_TOKENS])
def test_project_tokens_are_hits_and_their_values_are_cut(label, rel, field, token):
    hits = scan.scan_text(rel, json.dumps({field: token, "user_id": "1234567890123456"}).encode("utf-8"))
    assert _labels(hits) == [label] and token not in hits[0] and token[:12] in hits[0]


def test_meta_token_in_paging_url_is_a_hit():
    """Meta puts the token into paging.next: a fixture from a live response would bring it along."""
    token = "EAA" + "G" + A * 5
    page = {"data": [], "paging": {"next": f"https://graph.facebook.com/v21.0/1/media?after=X&access_token={token}"}}
    assert _labels(scan.scan_text("tests/fixtures/x.json", json.dumps(page).encode("utf-8"))) == ["meta-token"]


def test_google_client_json_is_a_hit():
    client = {"installed": {"client_id": "123-abc.apps.googleusercontent.com", "client_secret": "GOCSPX" + "-" + A[:28],
                            "auth_uri": "https://accounts.google.com/o/oauth2/auth"}}
    assert _labels(scan.scan_text("notes/client.json", json.dumps(client).encode("utf-8"))) == ["google-client-secret"]


@pytest.mark.parametrize("rel", ["tests/test_apify.py", "tests/test_linkedin.py", "tests/test_instagram.py",
                                 "tests/test_threads.py", "tests/test_youtube.py", "tests/test_youtube_login.py",
                                 "tests/test_ga4.py", "docs/sources/instagram.md", "docs/sources/threads.md",
                                 "docs/sources/youtube.md"])
def test_fake_tokens_in_tests_and_docs_are_not_hits(rel):
    """Tests keep short fakes or fakes built from pieces, documents keep "<token>" placeholders."""
    assert scan.scan_text(rel, (ROOT / rel).read_bytes()) == []


def test_public_key_and_pieced_headers_are_not_hits():
    assert scan.scan_text("pub.pem", _pem("PUBLIC " + "KEY").encode("utf-8")) == []
    for rel in ("scripts/secret_scan.py", "collectors/ga4.py", "tests/test_ga4.py", "tests/test_secret_scan.py"):
        assert scan.scan_text(rel, (ROOT / rel).read_bytes()) == [], rel


@pytest.mark.parametrize("rel", ["telegram.session", "notes/Telegram.SESSION", "telegram.session-journal",
                                 "secrets2/telegram.login.json",
                                 "client_secret_123-abc.apps.googleusercontent.com.json", "client_secret.json"])
def test_secret_files_are_hits_by_name_even_when_binary(rel):
    """A Telethon session is an SQLite database with NUL bytes: its content cannot be checked, its name is."""
    assert _labels(scan.scan_text(rel, SQLITE)) == ["secret-file"]
    assert _labels(scan.scan_text(rel, b"{}")) == ["secret-file"]


@pytest.mark.parametrize("rel", ["docs/sessions.md", "collectors/tg_login.py", "session.json", "login.json",
                                 "tests/test_tg_login.py", "secret_client.json"])
def test_similar_names_are_not_secret_files(rel):
    assert scan.scan_text(rel, SQLITE) == []


def test_secret_file_masks_are_in_gitignore():
    """A key file outside the secrets folder stays out of `git add .` too: the scanner's masks are .gitignore lines."""
    lines = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert [mask for mask in scan.SECRET_FILES if mask not in lines] == []


def test_walk_without_git_skips_private_folders(tmp_path, monkeypatch):
    """A folder not under git (a downloaded archive): the scanner walks the tree itself and does not read
    what the person keeps in private folders: that is where secrets belong."""
    for rel in ("run.py", "collectors/x.py", "secrets/telegram.json", "data/status.json",
                "out/data.json", "config.toml", "tests/data/keep.json", ".venv/lib/site.py"):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(scan, "ROOT", tmp_path)
    assert scan._walk() == ["collectors/x.py", "run.py", "tests/data/keep.json"]


def _no_git(*args, **kwargs):
    raise OSError("git not found")


def test_worktree_scan_finds_secret_in_new_file_without_git(tmp_path, monkeypatch):
    (tmp_path / "notes.md").write_text("key: " + APIFY, encoding="utf-8")
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "apify.json").write_text(APIFY, encoding="utf-8")
    (tmp_path / "secrets" / "telegram.session").write_bytes(SQLITE)
    monkeypatch.setattr(scan, "ROOT", tmp_path)
    monkeypatch.setattr(scan, "_git", _no_git)
    assert _labels(scan.tracked()) == ["apify"]


def test_worktree_scan_finds_session_outside_secrets_without_git(tmp_path, monkeypatch):
    (tmp_path / "telegram.session").write_bytes(SQLITE)
    monkeypatch.setattr(scan, "ROOT", tmp_path)
    monkeypatch.setattr(scan, "_git", _no_git)
    assert scan.tracked() == ["telegram.session: secret-file: a key file by its name"]


def _sha(content: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(content) + content).hexdigest()


class FakeGit:
    """git on dicts: the index {path: content} and the history {path: content} (blobs of past commits).
    Answers in the formats of real git: ls-files --stage -z, rev-list --objects, cat-file --batch(-check)."""

    COMMIT, TREE, SUBTREE, SUBMODULE = "c" * 40, "d" * 40, "e" * 40, "f" * 40

    def __init__(self, index: dict[str, bytes] | None = None, history: dict[str, bytes] | None = None,
                 submodule: str | None = None):
        self.index, self.history, self.submodule = index or {}, history or {}, submodule
        self.objects = {_sha(c): ("blob", c) for c in [*self.index.values(), *self.history.values()]}
        self.objects.update({self.COMMIT: ("commit", b""), self.TREE: ("tree", b""), self.SUBTREE: ("tree", b"")})
        self.asked: list[str] = []   # what cat-file --batch was asked for

    def __call__(self, *args: str, data: bytes | None = None) -> bytes:
        if args[:2] == ("ls-files", "--stage"):
            records = [f"100644 {_sha(c)} 0\t{p}".encode("utf-8") for p, c in self.index.items()]
            if self.submodule:
                records.append(f"160000 {self.SUBMODULE} 0\t{self.submodule}".encode("utf-8"))
            return b"".join(r + b"\0" for r in records)
        if args[0] == "ls-files":
            return b"".join(p.encode("utf-8") + b"\0" for p in self.index)
        if args[0] == "rev-list":
            lines = [self.COMMIT, f"{self.TREE} ", f"{self.SUBTREE} docs"]
            lines += [f"{_sha(c)} {p}" for p, c in self.history.items()]
            return ("\n".join(lines) + "\n").encode("utf-8")
        if args[0] == "cat-file" and args[1].startswith("--batch-check"):
            return b"".join(f"{s} {self.objects[s][0]}\n".encode() for s in data.decode().split())
        if args == ("cat-file", "--batch"):
            out = b""
            for s in data.decode().split():
                self.asked.append(s)
                if s not in self.objects:
                    out += f"{s} missing\n".encode()
                    continue
                kind, content = self.objects[s]
                out += f"{s} {kind} {len(content)}\n".encode() + content + b"\n"
            return out
        raise AssertionError(f"unexpected git call {args}")


def test_staged_scans_index_not_worktree(tmp_path, monkeypatch):
    """`git add notes.md` with a key, then the key removed only in the editor, and another file deleted from
    disk: the commit gets the index versions. The working tree is clean, the index check finds both keys."""
    index = {"notes.md": ("key: " + APIFY).encode("utf-8"), "gone.json": json.dumps({"t": APIFY}).encode("utf-8"),
             "run.py": b"print(1)\n"}
    (tmp_path / "notes.md").write_text("key: removed", encoding="utf-8")
    (tmp_path / "run.py").write_text("print(1)\n", encoding="utf-8")
    monkeypatch.setattr(scan, "ROOT", tmp_path)
    monkeypatch.setattr(scan, "_git", FakeGit(index))
    assert scan.tracked() == []
    hits = scan.staged()
    assert sorted(hit.split(": ")[0] for hit in hits) == ["gone.json", "notes.md"] and _labels(hits) == ["apify"] * 2


def test_staged_session_is_a_hit_and_submodule_is_not_read(monkeypatch):
    fake = FakeGit({"telegram.session": SQLITE, "README.md": b"# readme\n"}, submodule="vendor/lib")
    monkeypatch.setattr(scan, "_git", fake)
    assert scan.staged() == ["telegram.session: secret-file: a key file by its name"]
    assert FakeGit.SUBMODULE not in fake.asked


def test_staged_same_content_under_two_paths_is_reported_for_each(monkeypatch):
    blob = APIFY.encode("utf-8")
    monkeypatch.setattr(scan, "_git", FakeGit({"a.txt": blob, "b/a.txt": blob}))
    assert [hit.split(": ")[0] for hit in scan.staged()] == ["a.txt", "b/a.txt"]


def test_blobs_read_in_batches_and_skip_missing(monkeypatch):
    contents = [f"ファイル {n}\n".encode("utf-8") for n in range(5)]     # multibyte: sizes are in bytes
    fake = FakeGit({f"f{n}.txt": c for n, c in enumerate(contents)})
    monkeypatch.setattr(scan, "_git", fake)
    monkeypatch.setattr(scan, "BATCH", 2)
    shas = [_sha(c) for c in contents]
    got = list(scan._blobs(shas[:2] + ["0" * 40] + shas[2:]))
    assert got == list(zip(shas, contents)) and len(fake.asked) == 6


def test_history_scans_old_blobs_only(monkeypatch):
    """A key from a past commit: the index no longer has it, the history remembers; trees and commits are not read."""
    old = json.dumps({"access_token": "EAA" + "G" + A * 5}).encode("utf-8")
    fake = FakeGit({"run.py": b"print(1)\n"}, history={"secrets.json": old, "run.py": b"print(1)\n"})
    monkeypatch.setattr(scan, "_git", fake)
    assert scan.staged() == []
    assert scan.history() == [f"secrets.json: meta-token: {'EAA' + 'G' + A[:8]}… (blob {_sha(old)[:10]})"]
    assert {FakeGit.COMMIT, FakeGit.TREE, FakeGit.SUBTREE}.isdisjoint(fake.asked)


def test_main_exit_codes(monkeypatch, capsys):
    """0 clean, 1 hits, 2 the scanner did not work: the hook tells a hit from a failure."""
    monkeypatch.setattr(scan, "_git", FakeGit({"run.py": b"print(1)\n"}))
    assert scan.main(["--staged"]) == 0 and capsys.readouterr().out == "hits: 0\n"
    monkeypatch.setattr(scan, "_git", FakeGit({"notes.md": APIFY.encode("utf-8")}))
    assert scan.main(["--staged"]) == 1
    out = capsys.readouterr().out
    assert out.endswith("hits: 1\n") and APIFY not in out


@pytest.mark.parametrize("argv", [["--staged"], ["--history"]])
def test_main_git_failure_is_exit_2_without_error_text(monkeypatch, capsys, argv):
    def broken(*args, **kwargs):
        raise subprocess.CalledProcessError(128, ["git", "--token=" + APIFY])
    monkeypatch.setattr(scan, "_git", broken)
    assert scan.main(argv) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == "secret_scan did not work: CalledProcessError\n"


@pytest.mark.parametrize("argv", [["--stagd"], ["--staged", "--history"]])
def test_main_bad_flags_are_exit_2(argv, capsys):
    with pytest.raises(SystemExit) as stop:
        scan.main(argv)
    assert stop.value.code == 2
    capsys.readouterr()


# --- the hook .githooks/pre-commit: only fake interpreters on PATH ---

HOOK = ROOT / ".githooks" / "pre-commit"
SH = shutil.which("sh")
needs_sh = pytest.mark.skipif(SH is None, reason="no sh")


def _python(name: str, rc: int, version_ok: bool = True) -> str:
    """An sh script in place of an interpreter: logs the call to calls.txt; `-c` is the version check,
    anything else is the scanner exiting with rc."""
    return (f'echo "{name} $*" >> calls.txt\n'
            '[ "$1" = -3 ] && shift\n'
            f'case "$1" in -c) exit {0 if version_ok else 1} ;; esac\n'
            f'exit {rc}')


def _hook(tmp_path, fakes: dict[str, str]) -> tuple[subprocess.CompletedProcess, list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in fakes.items():
        path = bin_dir / name
        path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8", newline="\n")
        path.chmod(0o755)
    res = subprocess.run([SH, str(HOOK)], cwd=tmp_path, env={**os.environ, "PATH": str(bin_dir)},
                         capture_output=True, encoding="utf-8")
    calls = tmp_path / "calls.txt"
    return res, calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []


@needs_sh
@pytest.mark.parametrize("rc", [0, 1, 2, 9])
def test_hook_tells_finding_from_failure(tmp_path, rc):
    res, calls = _hook(tmp_path, {"python": _python("python", rc)})
    assert calls[-1] == "python scripts/secret_scan.py --staged"
    assert res.returncode == (0 if rc == 0 else 1)
    if rc == 0:
        assert res.stderr == ""
    elif rc == 1:
        assert "found something that looks like a secret" in res.stderr and "--staged" in res.stderr
    else:
        assert f"did not work (exit {rc})" in res.stderr and "looks like a secret" not in res.stderr


@needs_sh
def test_hook_skips_store_stub_and_old_python(tmp_path):
    """python is a Microsoft Store stub (does not run), python3 is older than 3.11: py -3 is taken."""
    res, calls = _hook(tmp_path, {"python": "exit 9", "python3": _python("python3", 0, version_ok=False),
                                  "py": _python("py", 1)})
    assert calls[-1] == "py -3 scripts/secret_scan.py --staged" and not any("secret_scan" in c for c in calls[:-1])
    assert res.returncode == 1
    assert "found something that looks like a secret — details: py -3 scripts/secret_scan.py" in res.stderr


@needs_sh
def test_hook_without_python_stops_commit_and_says_why(tmp_path):
    res, calls = _hook(tmp_path, {})
    assert calls == [] and res.returncode == 1
    assert "no Python 3.11+ found" in res.stderr and "looks like a secret" not in res.stderr


@pytest.mark.skipif(not (ROOT / ".git").exists() or shutil.which("git") is None,
                    reason="not a git clone: the file mode lives only in the index")
def test_pre_commit_hook_is_executable_in_git():
    """Git on Linux and macOS silently skips a hook that is not executable, and Git for Windows adds new files
    with mode 100644. One command fixes it: git update-index --chmod=+x .githooks/pre-commit."""
    listed = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-s", "--", ".githooks/pre-commit"],
                            capture_output=True, encoding="utf-8", check=True).stdout
    assert listed.split(" ", 1)[0] == "100755", "git update-index --chmod=+x .githooks/pre-commit"
