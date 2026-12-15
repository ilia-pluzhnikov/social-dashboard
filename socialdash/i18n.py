"""Page language: English texts in code, other languages from locales/<code>.json.

The key of a translation is the English text itself, a template with named placeholders:

    t("no snapshot on {day}", day=day_short(start))
    tn(n, "{n} day", "{n} days")

A missing translation falls back to English, so a partial catalog still gives a readable page. Keys are
literals at the call site: tests/test_i18n.py collects them from the code and checks the catalog. A
module-level label holds the English text, is marked with N_("...") and goes through t() where the data
is built. Diagnostics (collector errors, run.py, config errors, jobs.blocker) are English and never go
through t(): people search for them and paste them.

A catalog is one file per language, shared with web/app.js through data.json (ui.strings, ui.plurals):

    {"language": "<code>", "name": "<the language's own name>",
     "strings": {"<English template>": "<translation>"},
     "plurals": {"<English singular template>": ["<form>", ...]}}

Plural forms follow the language's rule (PLURAL_RULES: en — one, other; ru — one, few, many); a language
without a rule there uses the English one. Numbers and dates follow the language too (FORMATS); a language
without an entry there uses the English formats.

The language is process state, like timeutil.set_utc_offset: render.render() sets it once. Stdlib only.
"""
import json
import re
import string
import sys
from pathlib import Path

LOCALES = Path(__file__).resolve().parent.parent / "locales"
DEFAULT = "en"
CODE = re.compile(r"[a-z]{2,3}(-[A-Za-z0-9]{2,8})?")   # the file name: no folders, no dots
_DAY = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _plural_en(n) -> int:
    """one (1), other (0, 2, 1.5)."""
    return 0 if abs(n) == 1 else 1


def _plural_ru(n) -> int:
    """one (1, 21, 101), few (2-4, 22-24), many (0, 5-20, 25-30, 111-114); fractions by the whole part."""
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return 0
    return 1 if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else 2


# language -> (number of forms, rule: n -> index of the form)
PLURAL_RULES = {"en": (2, _plural_en), "ru": (3, _plural_ru)}
# language -> short day, day with year, thousands separator, decimal mark.
# Day placeholders: {d} 5, {dd} 05, {mm} 01, {mon} Jan, {y} 2027. The Russian separator is a no-break
# space, as toLocaleString("ru-RU") writes it on the page.
FORMATS = {
    "en": ("{d} {mon}", "{d} {mon} {y}", ",", "."),
    "ru": ("{dd}.{mm}", "{dd}.{mm}.{y}", "\u00a0", ","),
}

_ENGLISH = {"language": DEFAULT, "name": "English", "strings": {}, "plurals": {}}
_lang = DEFAULT
_catalog = _ENGLISH


class CatalogError(ValueError):
    """A catalog file is missing or broken; the text names the file and the reason."""


def N_(text: str) -> str:
    """Marks a module-level label for the catalog; the label goes through t() where it is shown."""
    return text


def placeholders(template: str) -> set[str]:
    """Names of the {placeholders} of a template; broken braces -> ValueError."""
    return {name for _, name, _, _ in string.Formatter().parse(template) if name is not None}


def _format(text: str, english: str, values: dict) -> str:
    """text with values; a translation that does not fit the values falls back to the English template."""
    if not values:
        return text
    try:
        return text.format(**values)
    except (KeyError, IndexError, ValueError, AttributeError):
        return english.format(**values)


def t(key: str, /, **values) -> str:
    """The translation of an English template, with values: t("last snapshot: {day}", day="14 Dec").
    No translation -> the English template. A text without values is returned as is."""
    return _format(_catalog["strings"].get(key, key), key, values)


def tn(n, one: str, other: str, /, **values) -> str:
    """The plural form for n: tn(5, "{n} day", "{n} days") -> "5 days". The key is the singular template;
    the catalog gives the language's forms. {n} is n written by number(), unless values give n."""
    values.setdefault("n", number(n))
    english = one if _plural_en(n) == 0 else other
    forms = _catalog["plurals"].get(one)
    if not forms:
        return _format(english, english, values)
    return _format(forms[_rule()[1](n)], english, values)


def _rule():
    return PLURAL_RULES.get(_lang, PLURAL_RULES[DEFAULT])


def _formats():
    return FORMATS.get(_lang, FORMATS[DEFAULT])


def number(value, digits: int | None = None) -> str:
    """A number in the page language: 17081 -> "17,081" / "17 081", 0.034 -> "0.034" / "0,034".
    digits fixes the decimals; without it a whole number has none and a fraction keeps its own."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return str(value)
    if digits is not None:
        text = f"{value:,.{digits}f}"
    elif isinstance(value, int) or value.is_integer():
        text = f"{value:,.0f}"
    else:
        text = f"{value:,}"
    group, point = _formats()[2:]
    return text.translate({ord(","): group, ord("."): point})


def _day(day, pattern: str) -> str:
    m = _DAY.match(str(day))
    if not m:
        return str(day)
    y, mm, dd = m.groups()
    if not 1 <= int(mm) <= 12:
        return str(day)
    return pattern.format(d=int(dd), dd=dd, mm=mm, mon=MONTHS[int(mm) - 1], y=y)


def day_short(day) -> str:
    """A day without the year: "2026-12-14" or a date -> "14 Dec" / "14.12"; not a date -> as text."""
    return _day(day, _formats()[0])


def day_full(day) -> str:
    """A day with the year: "2026-12-14" or a date -> "14 Dec 2026" / "14.12.2026"; not a date -> as text."""
    return _day(day, _formats()[1])


def join_and(items) -> str:
    """["7", "30", "90"] -> "7, 30 and 90" ("and" in the page language); one item -> itself; none -> ""."""
    items = [str(item) for item in items]
    if len(items) < 2:
        return items[0] if items else ""
    return t("{head} and {last}", head=", ".join(items[:-1]), last=items[-1])


def day_list(windows) -> str:
    """Window lengths with the word for days, in the form for the last one: ["30", "90"] -> "30 and 90 days",
    ["1"] -> "1 day"."""
    windows = [str(w) for w in windows]
    if not windows:
        return ""
    return join_and([*windows[:-1], tn(int(windows[-1]), "{n} day", "{n} days")])


def languages() -> list[str]:
    """Languages the config may name: English and every locales/<code>.json."""
    found = sorted(p.stem for p in LOCALES.glob("*.json") if CODE.fullmatch(p.stem)) if LOCALES.is_dir() else []
    return [DEFAULT, *(code for code in found if code != DEFAULT)]


def load_catalog(code: str) -> dict:
    """locales/<code>.json, checked: the shape, the number of plural forms and the placeholders of every
    translation. Anything wrong -> CatalogError."""
    if not isinstance(code, str) or not CODE.fullmatch(code):
        raise CatalogError(f"bad language code {code!r}")
    path = LOCALES / f"{code}.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise CatalogError(f"no catalog {path.name} in {LOCALES.name}/") from None
    except (OSError, ValueError) as e:      # UnicodeDecodeError and JSONDecodeError are ValueError
        raise CatalogError(f"{path.name}: {type(e).__name__}") from None
    if not isinstance(raw, dict):
        raise CatalogError(f"{path.name}: expected a JSON object")
    if raw.get("language") != code:
        raise CatalogError(f"{path.name}: \"language\" must be {code!r}")
    if not isinstance(raw.get("name"), str) or not raw["name"].strip():
        raise CatalogError(f"{path.name}: \"name\" must be a non-empty string")
    strings, plurals = raw.get("strings", {}), raw.get("plurals", {})
    if not isinstance(strings, dict) or not isinstance(plurals, dict):
        raise CatalogError(f"{path.name}: \"strings\" and \"plurals\" must be objects")
    for key, text in strings.items():
        if not isinstance(text, str) or not text:
            raise CatalogError(f"{path.name}: strings[{key!r}] must be a non-empty string")
        try:
            same = placeholders(text) == placeholders(key)
        except ValueError:
            same = False
        if not same:
            raise CatalogError(f"{path.name}: strings[{key!r}]: placeholders differ from the key")
    count = PLURAL_RULES.get(code, PLURAL_RULES[DEFAULT])[0]
    for key, forms in plurals.items():
        if (not isinstance(forms, list) or len(forms) != count
                or not all(isinstance(form, str) and form for form in forms)):
            raise CatalogError(f"{path.name}: plurals[{key!r}] must be {count} non-empty strings")
        try:
            allowed = placeholders(key) | {"n"}
            fits = all(placeholders(form) <= allowed for form in forms)
        except ValueError:
            fits = False
        if not fits:
            raise CatalogError(f"{path.name}: plurals[{key!r}]: a form has a placeholder the key does not")
    return {"language": code, "name": raw["name"].strip(), "strings": dict(strings),
            "plurals": {key: list(forms) for key, forms in plurals.items()}}


def set_language(code: str | None) -> str:
    """The page language for the whole process; returns the language actually set. English needs no file.
    A missing or broken catalog must not take the page down: the page stays in English and the reason goes
    to stderr."""
    global _lang, _catalog
    code = code or DEFAULT
    if code == DEFAULT:
        _lang, _catalog = DEFAULT, _ENGLISH
        return _lang
    try:
        catalog = load_catalog(code)
    except CatalogError as e:
        print(f"i18n: {e}; the page stays in English", file=sys.stderr)
        _lang, _catalog = DEFAULT, _ENGLISH
        return _lang
    _lang, _catalog = code, catalog
    return _lang


def language() -> str:
    """The current page language."""
    return _lang


def ui() -> dict:
    """The language part of data.json "ui": language, strings and plurals (empty for English)."""
    return {"language": _lang, "strings": dict(_catalog["strings"]),
            "plurals": {key: list(forms) for key, forms in _catalog["plurals"].items()}}
