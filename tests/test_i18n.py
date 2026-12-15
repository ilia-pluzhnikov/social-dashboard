"""Page language: the catalog matches the code, fallbacks hold, plurals, numbers and dates follow the
language, and no Cyrillic sits outside the allowlist."""
import ast
import json
import re
import subprocess
from datetime import date

import pytest

import render
from conftest import NOW, ROOT, make_config
from socialdash import config, i18n
from socialdash.config import ConfigError

CATALOG = ROOT / "locales" / "ru.json"
PYTHON_FILES = [ROOT / "render.py", *sorted((ROOT / "socialdash").rglob("*.py"))]
JS_FILES = sorted((ROOT / "web").glob("*.js"))
NBSP = "\u00a0"


# --- keys in the code ---

def _call_name(func) -> str | None:
    """t, tn or N_ for a call of t(...) or i18n.t(...); anything else -> None."""
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "i18n":
        func = ast.Name(func.attr)
    return func.id if isinstance(func, ast.Name) and func.id in ("t", "tn", "N_") else None


def _python_calls():
    """(place, function, key arguments) of every t(), tn() and N_() call in socialdash/ and render.py.
    The key arguments are AST nodes: the key of t and N_; the singular and the plural of tn."""
    for path in PYTHON_FILES:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            name = _call_name(node.func) if isinstance(node, ast.Call) else None
            if name:
                args = node.args[1:3] if name == "tn" else node.args[:1]
                yield f"{path.relative_to(ROOT).as_posix()}:{node.lineno}", name, args


def _built(node) -> bool:
    """A key put together at the call site: f-string, + or %, "...".format(), ", ".join()."""
    return (isinstance(node, (ast.JoinedStr, ast.BinOp))
            or isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("format", "join"))


def _span_end(src: str, i: int) -> int:
    """Index after the JS string literal that starts at src[i] (', " or `)."""
    quote, i = src[i], i + 1
    while i < len(src) and src[i] != quote:
        i += 2 if src[i] == "\\" else 1
    return i + 1


def _js_args(src: str, i: int) -> list[str]:
    """Arguments of a JS call whose "(" is at src[i - 1], as source text, split at top-level commas."""
    args, depth, start = [], 0, i
    while i < len(src):
        ch = src[i]
        if ch in "'\"`":
            i = _span_end(src, i)
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            if depth == 0:
                args.append(src[start:i].strip())
                return args
            depth -= 1
        elif ch == "," and depth == 0:
            args.append(src[start:i].strip())
            start = i + 1
        i += 1
    return args


S, T = "\x01", "\x02"


def _js_shape(arg: str) -> str:
    """arg with every string literal replaced by S and every template with ${...} by T (S and T are
    control characters, so no identifier can look like them)."""
    out, i = [], 0
    while i < len(arg):
        if arg[i] in "'\"`":
            end = _span_end(arg, i)
            out.append(T if arg[i] == "`" and "${" in arg[i:end] else S)
            i = end
        else:
            out.append(arg[i])
            i += 1
    return "".join(out)


def _js_built(arg: str) -> bool:
    """A JS key put together at the call site: concatenation with a literal or a template with ${...}."""
    shape = _js_shape(arg)
    return T in shape or (S in shape and shape != S and (shape.startswith(S) or re.search(r"\+\s*\x01", shape)))


def _js_literal(arg: str) -> str | None:
    """The text of a single JS string literal (no ${...}); anything else -> None."""
    if _js_shape(arg) != S:
        return None
    body = arg[1:-1].replace("\\'", "'").replace("\\`", "`")
    if arg[0] != '"':
        body = re.sub(r'(?<!\\)((?:\\\\)*)"', r'\1\\"', body)
    try:
        return json.loads(f'"{body}"', strict=False)
    except ValueError:
        return body


def _in_comment(src: str, i: int) -> bool:
    """src[i] is in a // or /* */ comment (a heuristic good enough for app.js)."""
    line_start = src.rfind("\n", 0, i) + 1
    if re.search(r"(^|\s)//", src[line_start:i]):
        return True
    return src.rfind("/*", 0, i) > src.rfind("*/", 0, i)


def _js_calls():
    """(place, function, key arguments as source text) of every t(), tn() and N_() call in web/*.js."""
    for path in JS_FILES:
        src = path.read_text(encoding="utf-8")
        for m in re.finditer(r"(?<![\w$.])(tn|t|N_)\(", src):
            if _in_comment(src, m.start()):
                continue
            name, args = m.group(1), _js_args(src, m.end())
            line = src.count("\n", 0, m.start()) + 1
            yield f"{path.relative_to(ROOT).as_posix()}:{line}", name, args[1:3] if name == "tn" else args[:1]


def _keys():
    """{"strings": {key: [places]}, "plurals": {singular: {plural: [places]}}, "built": [places]} from Python
    and JS. A call whose key is a variable is skipped: its text is marked with N_ where it is defined."""
    strings, plurals, built = {}, {}, []
    for place, name, args in _python_calls():
        if any(_built(arg) for arg in args):
            built.append(place)
            continue
        if not all(isinstance(arg, ast.Constant) and isinstance(arg.value, str) for arg in args) or not args:
            continue
        texts = [arg.value for arg in args]
        _add(strings, plurals, place, name, texts)
    for place, name, args in _js_calls():
        if any(_js_built(arg) for arg in args):
            built.append(place)
            continue
        texts = [_js_literal(arg) for arg in args]
        if args and all(text is not None for text in texts):
            _add(strings, plurals, place, name, texts)
    return {"strings": strings, "plurals": plurals, "built": built}


def _add(strings, plurals, place, name, texts):
    if name == "tn":
        if len(texts) == 2:
            plurals.setdefault(texts[0], {}).setdefault(texts[1], []).append(place)
    else:
        strings.setdefault(texts[0], []).append(place)


@pytest.fixture(scope="module")
def keys():
    return _keys()


@pytest.fixture(scope="module")
def catalog():
    return json.loads(CATALOG.read_text(encoding="utf-8"))


def test_catalog_has_the_agreed_shape_and_loads(catalog):
    assert set(catalog) == {"language", "name", "strings", "plurals"}
    assert catalog["language"] == "ru" and catalog["name"]
    assert i18n.load_catalog("ru")["strings"] == catalog["strings"]   # shape, forms and placeholders checked


def test_keys_are_literals_at_the_call_site(keys):
    """A key built from pieces cannot be collected, and word order differs between languages."""
    assert keys["built"] == []


def test_every_key_of_the_code_is_in_the_catalog(keys, catalog):
    missing = {key: places[0] for key, places in keys["strings"].items() if key not in catalog["strings"]}
    missing_plurals = {key: next(iter(forms.values()))[0] for key, forms in keys["plurals"].items()
                       if key not in catalog["plurals"]}
    assert (missing, missing_plurals) == ({}, {})


def test_catalog_has_no_unused_keys(keys, catalog):
    assert sorted(set(catalog["strings"]) - set(keys["strings"])) == []
    assert sorted(set(catalog["plurals"]) - set(keys["plurals"])) == []


def test_placeholders_match(keys, catalog):
    """A translation has the placeholders of its key. The two English forms of a plural have the same
    ones, and so does each translated form; only {n} may be left out (a language may say "one" in words)."""
    bad = [key for key, text in catalog["strings"].items() if i18n.placeholders(text) != i18n.placeholders(key)]
    for one, others in keys["plurals"].items():
        if len(others) > 1:
            bad.append(f"{one}: one singular, several plurals {sorted(others)}")
        for other in others:
            names = i18n.placeholders(one) | i18n.placeholders(other)
            for form in (one, other, *catalog["plurals"].get(one, [])):
                if not names - {"n"} <= i18n.placeholders(form) <= names:
                    bad.append(f"{one}: {form}")
    assert bad == []


# --- the language and its fallbacks ---

def test_english_is_the_default_and_needs_no_catalog():
    assert i18n.language() == "en"
    assert i18n.t("no snapshot on {day}", day=i18n.day_short("2026-12-14")) == "no snapshot on 14 Dec"
    assert i18n.t("a text with {braces} and no values") == "a text with {braces} and no values"
    assert i18n.ui() == {"language": "en", "strings": {}, "plurals": {}}


def test_russian_comes_from_the_catalog(lang_ru, catalog):
    assert i18n.language() == "ru"
    assert i18n.t("no snapshot on {day}", day=i18n.day_short("2026-12-14")) == "нет снимка за 14.12"
    assert i18n.t("last snapshot: {day}", day=i18n.day_short("2026-10-08")) == "последний снимок — 08.10"
    assert i18n.ui() == {"language": "ru", "strings": catalog["strings"], "plurals": catalog["plurals"]}


def test_missing_translation_falls_back_to_english(lang_ru):
    assert i18n.t("a label nobody translated: {x}", x=5) == "a label nobody translated: 5"
    assert i18n.tn(2, "{n} widget", "{n} widgets") == "2 widgets"     # English forms by the English rule
    assert i18n.tn(1, "{n} widget", "{n} widgets") == "1 widget"


def _locales(tmp_path, monkeypatch, files: dict) -> None:
    folder = tmp_path / "locales"
    folder.mkdir()
    for name, content in files.items():
        (folder / name).write_bytes(content if isinstance(content, bytes) else json.dumps(content).encode("utf-8"))
    monkeypatch.setattr(i18n, "LOCALES", folder)


GOOD = {"language": "xx", "name": "Test", "strings": {"no snapshot on {day}": "nothing for {day}"},
        "plurals": {"{n} day": ["{n} unit", "{n} units"]}}


def test_a_catalog_of_another_language_is_one_file(tmp_path, monkeypatch):
    """A new language needs only locales/<code>.json; without its own plural rule it uses the English one,
    without its own formats the English ones."""
    _locales(tmp_path, monkeypatch, {"xx.json": GOOD, "x.y.json": GOOD, "notes.txt": b"-"})
    assert i18n.languages() == ["en", "xx"]
    assert i18n.set_language("xx") == "xx"
    assert i18n.t("no snapshot on {day}", day=i18n.day_short("2026-12-14")) == "nothing for 14 Dec"
    assert [i18n.tn(n, "{n} day", "{n} days") for n in (1, 2)] == ["1 unit", "2 units"]


def test_translation_that_does_not_fit_its_values_falls_back_to_english(tmp_path, monkeypatch):
    _locales(tmp_path, monkeypatch, {"xx.json": {**GOOD, "strings": {"{n} items": "{n:d} things"}, "plurals": {}}})
    assert i18n.set_language("xx") == "xx"
    assert i18n.t("{n} items", n="5") == "5 items"          # "{n:d}" cannot format a string
    assert i18n.t("{n} items", n=5) == "5 things"


@pytest.mark.parametrize("content, reason", [
    (b"{not json", "xx.json: JSONDecodeError"),
    ('{"language": "xx", "name": "Café"}'.encode("cp1252"), "xx.json: UnicodeDecodeError"),
    ([1, 2], "expected a JSON object"),
    ({**GOOD, "language": "en"}, "\"language\" must be 'xx'"),
    ({**GOOD, "name": ""}, "\"name\" must be a non-empty string"),
    ({**GOOD, "strings": ["a"]}, "must be objects"),
    ({**GOOD, "strings": {"a": 1}}, "strings['a'] must be a non-empty string"),
    ({**GOOD, "strings": {"no snapshot on {day}": "nothing"}}, "placeholders differ from the key"),
    ({**GOOD, "strings": {"no snapshot on {day}": "nothing for {date}"}}, "placeholders differ from the key"),
    ({**GOOD, "strings": {"no snapshot on {day}": "nothing for {day"}}, "placeholders differ from the key"),
    ({**GOOD, "plurals": {"{n} day": ["{n} unit"]}}, "must be 2 non-empty strings"),
    ({**GOOD, "plurals": {"{n} day": "{n} units"}}, "must be 2 non-empty strings"),
    ({**GOOD, "plurals": {"{n} day": ["{n} unit", "{count} units"]}}, "a form has a placeholder the key does not"),
])
def test_broken_catalog_keeps_the_page_in_english(tmp_path, monkeypatch, capsys, content, reason):
    _locales(tmp_path, monkeypatch, {"xx.json": content})
    assert i18n.set_language("xx") == "en" and i18n.language() == "en"
    assert i18n.t("no snapshot on {day}", day="14 Dec") == "no snapshot on 14 Dec"
    err = capsys.readouterr().err
    assert err.startswith("i18n: ") and reason in err and err.rstrip().endswith("the page stays in English"), err


def test_missing_catalog_and_bad_code_keep_the_page_in_english(tmp_path, monkeypatch, capsys):
    _locales(tmp_path, monkeypatch, {})
    assert i18n.set_language("de") == "en"
    assert "no catalog de.json in locales/" in capsys.readouterr().err
    assert i18n.set_language("../ru") == "en"
    assert "bad language code '../ru'" in capsys.readouterr().err


def test_broken_catalog_does_not_take_the_page_down(tmp_path, monkeypatch, capsys):
    _locales(tmp_path, monkeypatch, {"xx.json": b"{"})
    cfg = make_config(tmp_path, sources={}, language="xx")
    data = render.render(cfg, NOW)
    assert data["ui"]["language"] == "en" and data["ui"]["title"] == "My dashboard"
    assert json.loads((cfg.out_dir / "data.json").read_text(encoding="utf-8"))["ui"]["language"] == "en"
    assert "xx.json: JSONDecodeError" in capsys.readouterr().err


# --- the config ---

def test_language_setting_in_the_config(tmp_path):
    assert config.from_dict({}).language == "en"
    path = tmp_path / "config.toml"
    path.write_text('language = "ru"\n', encoding="utf-8")
    assert config.load(path).language == "ru"


@pytest.mark.parametrize("value", ["de", "RU", "", 5, None, ["ru"], "../ru"])
def test_unknown_language_in_the_config_lists_the_available_ones(value):
    with pytest.raises(ConfigError) as e:
        config.from_dict({"language": value})
    assert str(e.value) == f"language: unknown language {value!r}; available: en, ru"


# --- data.json ---

@pytest.mark.parametrize("language, title, ui_title", [
    ("en", None, "My dashboard"),
    ("ru", None, "Мой дашборд"),           # the default title is page text
    ("ru", "Panel", "Panel"),              # a title from the config is the person's own
])
def test_data_json_carries_the_language_and_its_catalog(tmp_path, catalog, language, title, ui_title):
    top = {"language": language, **({"title": title} if title else {})}
    cfg = make_config(tmp_path, sources={}, **top)
    data = render.render(cfg, NOW)
    expected = ({"strings": catalog["strings"], "plurals": catalog["plurals"]} if language == "ru"
                else {"strings": {}, "plurals": {}})
    assert {key: data["ui"][key] for key in ("language", "strings", "plurals", "title")} == \
        {"language": language, **expected, "title": ui_title}
    assert json.loads((cfg.out_dir / "data.json").read_text(encoding="utf-8"))["ui"] == data["ui"]


# --- plurals, numbers, dates, lists ---

@pytest.mark.parametrize("n, english, russian", [
    (1, "1 day", "1 день"),
    (2, "2 days", "2 дня"),
    (5, "5 days", "5 дней"),
    (11, "11 days", "11 дней"),
    (21, "21 days", "21 день"),
    (0, "0 days", "0 дней"),
    (14, "14 days", "14 дней"),
    (22, "22 days", "22 дня"),
    (111, "111 days", "111 дней"),
    (-1, "-1 day", "-1 день"),
    (17081, "17,081 days", f"17{NBSP}081 день"),
])
def test_plural_forms_follow_the_language(n, english, russian):
    assert i18n.tn(n, "{n} day", "{n} days") == english
    i18n.set_language("ru")
    assert i18n.tn(n, "{n} day", "{n} days") == russian


def test_plural_values_and_an_explicit_n():
    assert i18n.tn(3, "{n} day left on {day}", "{n} days left on {day}", day="14 Dec") == "3 days left on 14 Dec"
    assert i18n.tn(3, "{n} day", "{n} days", n="three") == "three days"
    assert i18n.t("{key} and {one}", key="a", one="b") == "a and b"      # any placeholder name is free


@pytest.mark.parametrize("value, english, russian", [
    (17081, "17,081", f"17{NBSP}081"),
    (1234567, "1,234,567", f"1{NBSP}234{NBSP}567"),
    (0.034, "0.034", "0,034"),
    (1234.5, "1,234.5", f"1{NBSP}234,5"),
    (5.0, "5", "5"),
    (-1200, "-1,200", f"-1{NBSP}200"),
    ("n/a", "n/a", "n/a"),
])
def test_numbers_follow_the_language(value, english, russian):
    assert i18n.number(value) == english
    i18n.set_language("ru")
    assert i18n.number(value) == russian


def test_number_with_fixed_decimals():
    assert i18n.number(4.856, digits=2) == "4.86" and i18n.number(1500, digits=1) == "1,500.0"
    i18n.set_language("ru")
    assert i18n.number(4.856, digits=2) == "4,86"


@pytest.mark.parametrize("day, short_en, full_en, short_ru, full_ru", [
    ("2026-12-14", "14 Dec", "14 Dec 2026", "14.12", "14.12.2026"),
    ("2027-01-05", "5 Jan", "5 Jan 2027", "05.01", "05.01.2027"),
    (date(2026, 10, 8), "8 Oct", "8 Oct 2026", "08.10", "08.10.2026"),
    ("2026-10-19T17:45:00+00:00", "19 Oct", "19 Oct 2026", "19.10", "19.10.2026"),
    ("soon", "soon", "soon", "soon", "soon"),
    ("2026-13-01", "2026-13-01", "2026-13-01", "2026-13-01", "2026-13-01"),
])
def test_dates_follow_the_language(day, short_en, full_en, short_ru, full_ru):
    assert (i18n.day_short(day), i18n.day_full(day)) == (short_en, full_en)
    i18n.set_language("ru")
    assert (i18n.day_short(day), i18n.day_full(day)) == (short_ru, full_ru)


def test_lists_follow_the_language():
    assert [i18n.join_and(items) for items in (["7", "30", "90"], ["30", "90"], ["90"], [])] == \
        ["7, 30 and 90", "30 and 90", "90", ""]
    assert [i18n.day_list(w) for w in (["7", "30", "90"], ["90"], ["1"], [])] == \
        ["7, 30 and 90 days", "90 days", "1 day", ""]
    i18n.set_language("ru")
    assert [i18n.join_and(items) for items in (["7", "30", "90"], ["30", "90"], ["90"])] == \
        ["7, 30 и 90", "30 и 90", "90"]
    assert [i18n.day_list(w) for w in (["7", "30", "90"], ["30"], ["1"], ["2"])] == \
        ["7, 30 и 90 дней", "30 дней", "1 день", "2 дня"]


# --- no Cyrillic outside the allowlist ---

CYRILLIC = re.compile(r"[\u0400-\u052f]")
# Files that may hold Cyrillic, each with the reason. Everything else in the repo is English.
CYRILLIC_ALLOWED = {
    "locales/ru.json": "the Russian catalog",
    "README.ru.md": "the short Russian README",
    "tests/test_i18n.py": "checks the Russian page language",
    "tests/test_web.py": "checks the Russian page language",
}


def _repo_files() -> list[str]:
    """Files git would commit: tracked ones and new ones that .gitignore does not cover."""
    try:
        out = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=ROOT,
                             capture_output=True, check=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        pytest.skip("git is not available here: the list of repo files is unknown")
    return sorted({name for name in out.decode("utf-8").split("\0") if name})


def test_no_cyrillic_outside_the_allowlist():
    assert all(reason.strip() for reason in CYRILLIC_ALLOWED.values())
    found = []
    for name in _repo_files():
        path = ROOT / name
        if name in CYRILLIC_ALLOWED or not path.is_file():
            continue
        raw = path.read_bytes()
        if b"\0" in raw[:8192]:
            continue                                    # binary
        lines = [n for n, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), 1)
                 if CYRILLIC.search(line)]
        if lines:
            found.append(f"{name}: {len(lines)} line(s), first at {lines[0]}")
    assert found == []
