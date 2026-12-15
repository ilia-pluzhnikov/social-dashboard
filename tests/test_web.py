# tests/test_web.py
import json
import os
import re
import shutil
import subprocess
from datetime import date, timedelta

import pytest

from conftest import FIXTURES, ROOT

WEB = ROOT / "web"


def test_no_external_requests():
    for f in WEB.iterdir():
        s = f.read_text(encoding="utf-8").replace("http://www.w3.org/2000/svg", "")   # the createElementNS namespace is not a request
        assert "http://" not in s and "https://" not in s, f.name


def test_dark_only_and_noindex():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert 'name="robots" content="noindex"' in html and "prefers-color-scheme: light" not in css


def test_index_loads_only_files_that_exist():
    """One page: index.html loads only files from web/, and every script of web/ is loaded by it:
    a removed tab leaves neither a dangling link nor a forgotten file."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    refs = {r for r in re.findall(r'(?:src|href)="([^"]+)"', html) if not r.startswith("data:")}
    assert refs and all((WEB / r).is_file() for r in refs), refs
    assert {f.name for f in WEB.glob("*.js")} == {r for r in refs if r.endswith(".js")}
    assert [f.name for f in WEB.glob("*.html")] == ["index.html"]


def test_platform_fallback_matches_render():
    """The fallback list of platforms and colors in app.js equals that of the config and the render: the page
    uses it when data.json has no order or colors. A new platform added to the render only fails the test."""
    import render
    from socialdash.config import PLATFORMS
    js = (WEB / "app.js").read_text(encoding="utf-8")
    platforms = json.loads(re.search(r"const PLATFORMS = (\[.*?\]);", js).group(1))
    colors = dict(re.findall(r'(\w+): "(#[0-9a-f]{6})"', re.search(r"const COLORS = \{(.*?)\};", js).group(1)))
    names = re.search(r"const NAMES = \{(.*?)\};", js).group(1)
    assert platforms == list(PLATFORMS) and colors == render.COLORS
    for p in PLATFORMS:
        assert f"{p}:" in names, p


def test_default_windows_match_render():
    """The fallback windows of app.js (data.json without ui) equal blocks.WINDOWS: a window added only to the
    render fails the test instead of vanishing from a page with an old data.json."""
    from socialdash import blocks
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert json.loads(re.search(r"const DEFAULT_WINDOWS = (\[.*?\]);", js).group(1)) == list(blocks.WINDOWS)


def test_threads_views_label_is_not_reach():
    """Threads counts views of the account, not the reach of posts."""
    assert "post reach" not in (WEB / "app.js").read_text(encoding="utf-8").lower()


def test_data_goes_to_dom_only_as_text():
    """Post texts, labels and error reasons come from data.json: they reach the DOM only through
    textContent / createElement / setAttribute, never the HTML parser; links go without a referrer."""
    js = (WEB / "app.js").read_text(encoding="utf-8")
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert sink not in js, sink
    assert "noopener noreferrer" in js


def _js_table(js: str, name: str) -> dict:
    """{id: English text} of a const table of app.js whose values are N_("...")."""
    body = re.search(r"const " + name + r" = \{(.*?)\};", js, flags=re.S).group(1)
    return {k: json.loads(v) for k, v in re.findall(r'"?([\w-]+)"?: N_\(("[^"]*")\)', body)}


def test_index_static_texts_match_app_js():
    """index.html is English until data.json arrives; then app.js sets its static texts by id from the
    tables STATIC_TEXT and STATIC_LABEL. Every id exists in index.html and holds the same English text, so the
    page reads the same before and after data.json; the mode buttons match MODE_LABEL."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    texts, labels, modes = (_js_table(js, n) for n in ("STATIC_TEXT", "STATIC_LABEL", "MODE_LABEL"))
    assert len(texts) == 7 and len(labels) == 5 and len(modes) == 3, (texts, labels, modes)
    for key, text in texts.items():
        assert f' id="{key}">{text}</' in html, (key, text)
    for key, label in labels.items():
        assert re.search(rf'id="{key}"[^>]*aria-label="{re.escape(label)}"', html), (key, label)
    for mode, text in modes.items():
        assert f'data-mode="{mode}">{text}</button>' in html, (mode, text)
    assert '<html lang="en">' in html and "<title>My dashboard</title>" in html


# app.js runs whole in node on a minimal DOM stub: exactly the API the page uses.
# It prints JSON: console.error, the status line, the tab title (docTitle), the page language (lang) and, per
# container, the <text> and <title> texts of its SVG and the whole text of the container (content) as a person
# sees it, without markup; panels has the same (text, content) for each direct child of the container, that
# is for each panel of a section (cls is its class): a check of one panel does not depend on its neighbours. hidden says if the
# container is hidden, pressed lists the texts of pressed buttons (aria-pressed).
# Broken after an app.js change with "X is not a function": the stub needs a new DOM method.
# attrTitles are the title attributes of a section; textAt are the same <text> with their x and anchor; pale
# counts elements with fill-opacity (the pale bar of a week still in progress), open lists whether each <details>
# is unfolded; copied is what went to the clipboard.
# Flags (environment variables):
#   WIDTH: the width of containers and charts in px (320 by default: a phone);
#   STORE: what localStorage holds (a JSON string of the state); without it the storage is empty;
#   CLICK: click the button with this text in the container CLICK_IN (cards by default);
#   HOVER: move the mouse over the chart in HOVER_IN (x values, comma-separated), HOVER_OUT: then leave;
#   DROP_ID: this container is missing (a cached old index.html);
#   FETCH_FAIL: data.json did not load, PROTOCOL: the protocol of the page (http: by default);
#   NOW: the page clock (an ISO moment) from the start, without it the real time;
#   TICK_AT: after rendering, set the clock to this moment and run the page's setInterval timers.
DOM_STUB = r"""
const fs = require("fs"), vm = require("vm");
const WIDTH = Number(process.env.WIDTH || 320);
class El {
  constructor(tag) {
    this.tagName = tag; this.children = []; this.attrs = {}; this.dataset = {}; this._text = "";
    this.hidden = false; this.className = ""; this.listeners = {};
    this.style = {setProperty() {}};
    this.classList = {add() {}, remove() {}, toggle() {}};
  }
  get clientWidth() { return WIDTH; }
  getBoundingClientRect() { return {left: 0, top: 0, width: WIDTH, height: 80}; }
  get firstChild() { return this.children[0] || null; }
  get lastChild() { return this.children[this.children.length - 1] || null; }
  appendChild(c) { this.children.push(c); return c; }
  replaceChildren(...kids) { this.children = []; this._text = ""; kids.forEach((k) => this.appendChild(k)); }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  set textContent(v) { this.children = []; this._text = String(v); }
  get textContent() { return this._text + this.children.map((c) => c.textContent).join(""); }
  *walk() { yield this; for (const c of this.children) yield* c.walk(); }
}
const ids = {};
for (const id of ["title", "updated", "period", "chips", "status", "summary", "cards", "site-block", "site",
                  "followers-block", "followers", "charts-block", "charts", "posts-block", "posts", "apify-block", "apify",
                  "health", "mode", "site-title", "followers-title", "charts-title", "posts-title", "apify-title",
                  "health-title", "health-block", "connect-top-block", "connect-top-title", "connect-top", "connect-block",
                  "connect"]) {
  if (id !== process.env.DROP_ID) ids[id] = new El("div");   // DROP_ID: no such container (an old index.html)
}
ids.status.hidden = true;   // as in index.html: <p id="status" hidden>, the site and Apify sections
if (ids["site-block"]) ids["site-block"].hidden = true;
if (ids["apify-block"]) ids["apify-block"].hidden = true;
for (const id of ["connect-top-block", "connect-block"]) if (ids[id]) ids[id].hidden = true;
// the mode buttons of the shared chart, with the English texts of index.html
const modeButtons = [["day", "daily growth"], ["cumulative", "cumulative"], ["total", "total"]].map(([m, text]) => {
  const b = new El("button");
  b.dataset.mode = m;
  b.textContent = text;
  if (ids.mode) ids.mode.appendChild(b);
  return b;
});
const errors = [], stored = [], hovered = [], intervals = [], copied = [];
const ctx = {
  document: {
    documentElement: {clientWidth: 360},
    getElementById: (id) => ids[id] || null,
    createElement: (t) => new El(t),
    createElementNS: (ns, t) => new El(t),
    querySelectorAll: (sel) => (sel === "[data-mode]" ? modeButtons : []),
  },
  window: {localStorage: {getItem: () => process.env.STORE || null, setItem: (k, v) => stored.push([k, v])},
           location: {protocol: process.env.PROTOCOL || "http:"},
           addEventListener() {}},
  console: {error: (...a) => errors.push(a.map(String).join(" ")), log() {}},
  fetch: () => (process.env.FETCH_FAIL ? Promise.reject(new TypeError("Failed to fetch"))
    : Promise.resolve({ok: true, json: () => Promise.resolve(JSON.parse(process.env.DATA_JSON))})),
  setInterval: (fn) => { intervals.push(fn); }, setTimeout() {}, clearTimeout() {},
  URL, navigator: {clipboard: {writeText: (s) => { copied.push(s); return {then(ok) { ok(); }}; }}},
};
vm.createContext(ctx);
// the context has its own Date: the page clock is set there, node keeps the real one
const setNow = (iso) => vm.runInContext("Date.now = () => " + Date.parse(iso) + ";", ctx);
if (process.env.NOW) setNow(process.env.NOW);
vm.runInContext(fs.readFileSync(process.env.APP_JS, "utf8"), ctx, {filename: "app.js"});
setImmediate(() => {
  if (process.env.CLICK) {
    const host = ids[process.env.CLICK_IN || "cards"];
    const b = Array.from(host.walk()).find((e) => e.tagName === "button" && e.textContent === process.env.CLICK);
    if (!b) errors.push("click: no button " + process.env.CLICK);
    else try { (b.listeners.click || []).forEach((fn) => fn()); } catch (err) { errors.push("click: " + err); }
  }
  if (process.env.HOVER) {
    const host = ids[process.env.HOVER_IN || "cards"];
    const svg = Array.from(host.walk()).find((e) => e.tagName === "svg" && e.listeners.pointermove);
    const labels = () => Array.from(svg.walk()).filter((e) => e.attrs.class === "hover-label")
      .map((e) => ({text: e._text, anchor: e.attrs["text-anchor"]}));
    if (!svg) errors.push("hover: no chart with hover");
    else {
      for (const cx of process.env.HOVER.split(",")) {
        svg.listeners.pointermove.forEach((fn) => fn({clientX: Number(cx), pointerType: "mouse"}));
        hovered.push(labels());
      }
      if (process.env.HOVER_OUT) {
        svg.listeners.pointerleave.forEach((fn) => fn({pointerType: "mouse"}));
        hovered.push(labels());
      }
    }
  }
  if (process.env.TICK_AT) {
    setNow(process.env.TICK_AT);
    try { intervals.forEach((fn) => fn()); } catch (err) { errors.push("tick: " + err); }
  }
  setImmediate(() => {
    const out = {errors, stored, hovered, copied, statusLine: ids.status.hidden ? null : ids.status.textContent,
                 docTitle: ctx.document.title === undefined ? null : ctx.document.title,
                 lang: ctx.document.documentElement.lang === undefined ? null : ctx.document.documentElement.lang};
    for (const id of Object.keys(ids)) {
      const text = [], textAt = [], titles = [], attrTitles = [], ariaLabels = [], links = [], pressed = [];
      let pale = 0;
      for (const e of ids[id].walk()) {
        if (e.attrs["fill-opacity"] !== undefined) pale++;
        if (e.tagName === "text") {
          text.push(e._text);
          textAt.push({text: e._text, x: Number(e.attrs.x), anchor: e.attrs["text-anchor"]});
        }
        if (e.tagName === "title") titles.push(e._text);
        if (e.attrs.title !== undefined) attrTitles.push(e.attrs.title);
        if (e.attrs["aria-label"] !== undefined) ariaLabels.push(e.attrs["aria-label"]);
        if (e.tagName === "a") links.push({href: e.attrs.href, text: e.textContent});
        if (e.tagName === "button" && e.attrs["aria-pressed"] === "true") pressed.push(e.textContent);
      }
      const panels = ids[id].children.map((c) => {
        const own = [];
        for (const e of c.walk()) if (e.tagName === "text") own.push(e._text);
        return {text: own, content: c.textContent, cls: c.className};
      });
      const open = Array.from(ids[id].walk()).filter((e) => e.tagName === "details").map((e) => Boolean(e.open));
      out[id] = {text, textAt, titles, attrTitles, ariaLabels, links, pressed, pale, open, hidden: Boolean(ids[id].hidden),
                 content: ids[id].textContent, panels};
    }
    process.stdout.write(JSON.stringify(out));
  });
});
"""
NODE = shutil.which("node")
FLAGS = ("CLICK", "CLICK_IN", "STORE", "HOVER", "HOVER_OUT", "HOVER_IN", "DROP_ID", "FETCH_FAIL", "PROTOCOL", "WIDTH",
         "NOW", "TICK_AT")
needs_node = pytest.mark.skipif(NODE is None, reason="no node: the page cannot be run")


def _render_in_node(data: dict, **flags: str) -> dict:
    base = {k: v for k, v in os.environ.items() if k not in FLAGS}
    env = dict(base, APP_JS=str(WEB / "app.js"), DATA_JSON=json.dumps(data), **flags)
    r = subprocess.run([NODE, "-"], input=DOM_STUB.encode("utf-8"), capture_output=True, env=env, timeout=60)
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")
    return json.loads(r.stdout.decode("utf-8"))


UI = {"title": "My dashboard", "utc_offset_hours": 7, "windows": ["7", "30", "90"], "language": "en",
      "strings": {}, "plurals": {}}


def _page(order, **over) -> dict:
    """A minimal data.json: the header, ui and the order of platforms; the other keys come in over."""
    data = {"generated_at": "2026-10-20T00:00:00+00:00", "today": "2026-10-20", "ui": dict(UI), "order": order}
    data.update(over)
    return data


@needs_node
def test_axis_minus_on_lines_magnitude_on_joined_left():
    """Daily growth [-3, +2]: the ticks of the shared chart carry the English minus, the hover label too;
    the joined/left axis goes down by the size of "left", its labels are magnitudes without a sign."""
    dates = [f"2026-10-{d}" for d in range(13, 21)]
    data = {"generated_at": "2026-10-20T00:00:00+00:00", "today": "2026-10-20", "order": ["telegram"],
            "charts": {"followers_daily": {"telegram": [[d, v] for d, v in zip(dates, [100] * 6 + [97, 99])]},
                       "telegram_joined_left": [[d, 5, 3] for d in dates[1:]]}}
    # by default: 7 days, "daily growth" mode; hover on 19 Oct: x(5) = 40 + 5 · 270 / 6 = 265
    out = _render_in_node(data, HOVER_IN="followers", HOVER="265")
    assert out["errors"] == [] and out["statusLine"] is None, out
    ticks = out["followers"]["text"]
    assert "-4" in ticks and "-2" in ticks, ticks
    assert not any(t.startswith("−") for t in ticks), ticks                 # U+2212 is the Russian minus
    assert [l["text"] for l in out["hovered"][0]] == ["19 Oct", "Telegram: -3"], out["hovered"]   # the hover label too
    joined_left = out["charts"]["text"]
    assert joined_left.count("5") == 2, joined_left
    assert not any(t.startswith(("−", "-")) for t in joined_left), joined_left


def _card() -> dict:
    """A minimal live Card for the page."""
    return {"title": "Telegram", "handle": "@example_channel", "audience": 818, "delta": {"7": 7, "30": 30, "90": 90},
            "today": 1, "yesterday": 1, "spark": [], "period": {"7": [], "30": [], "90": []}, "pulse": None,
            "days_since_post": 1, "captured_at": "2027-01-05T00:00:00+00:00", "notes": []}


@needs_node
def test_unknown_posts_are_no_data_and_empty_list_is_no_posts():
    """An {"error"} tile for posts is "no data: …", a live empty list is "no posts"."""
    data = {"generated_at": "2026-10-20T00:00:00+00:00", "today": "2026-10-20", "order": ["telegram", "youtube"],
            "posts": {"telegram": {"error": "no snapshot with posts"}, "youtube": []}}
    out = _render_in_node(data)
    assert out["errors"] == [] and out["statusLine"] is None, out
    content = out["posts"]["content"]
    assert "Telegramno data: no snapshot with posts" in content and "YouTubeno posts" in content, content


@needs_node
def test_health_row_shows_partial_errors():
    """A non-empty partial gives a row "partial: part — text; …"; an empty one gives no row."""
    row = {"key": "instagram-daily", "title": "Instagram — reach and posts", "captured_at": "2026-10-20T00:00:00+00:00",
           "age_h": 1.0, "threshold_h": 26, "status": "ok", "last_error": None, "token_days_left": None,
           "partial": {"stories": "too few viewers", "totals.7": "timed out"}}
    clean = dict(row, key="telegram", title="Telegram — subscribers", partial=None)
    data = {"generated_at": "2026-10-20T00:00:00+00:00", "today": "2026-10-20", "order": [], "health": [row, clean]}
    out = _render_in_node(data)
    assert out["errors"] == [] and out["statusLine"] is None, out
    content = out["health"]["content"]
    assert "partial: stories — too few viewers; totals.7 — timed out" in content, content
    assert content.count("partial") == 1, content


def _health_row(**over) -> dict:
    row = {"key": "telegram", "title": "Telegram — subscribers", "captured_at": "2026-10-19T09:30:00+00:00",
           "age_h": 0.5, "threshold_h": 26, "status": "ok", "last_error": None, "token_days_left": None, "partial": None}
    row.update(over)
    return row


@needs_node
def test_health_status_goes_stale_while_page_stays_open():
    """The page is open, the snapshot is 24.5 h old with a 26 h threshold: "ok". Two hours later the page timer
    redraws the section: the snapshot is 26.5 h old, "stale", the age in the row is new too; no reload needed."""
    data = _page([], health=[_health_row()])
    fresh = _render_in_node(data, NOW="2026-10-20T10:00:00+00:00")
    assert fresh["errors"] == [], fresh
    assert fresh["health"]["content"].startswith("okTelegram — subscriberssnapshot 24 h ago"), fresh["health"]
    later = _render_in_node(data, NOW="2026-10-20T10:00:00+00:00", TICK_AT="2026-10-20T12:00:00+00:00")
    assert later["errors"] == [], later
    assert later["health"]["content"].startswith("staleTelegram — subscriberssnapshot 26 h ago"), later["health"]
    assert later["health"]["content"].count("Telegram") == 1, later["health"]   # the section is replaced, not appended


@needs_node
@pytest.mark.parametrize("left, shown", [(-3, " · token expired"), (0, " · token expires today"),
                                         (5, " · token: 5 days"), (40, " · token: 40 days")])
def test_health_token_days_left_text(left, shown):
    """The token term in the health row: an expired one is "token expired", not "token: -3 days"; the last day
    is "expires today"; otherwise the days left."""
    out = _render_in_node(_page([], health=[_health_row(token_days_left=left)]), NOW="2026-10-20T10:00:00+00:00")
    content = out["health"]["content"]
    assert out["errors"] == [] and content.endswith(shown), content
    assert not re.search(r"[-−]\d", content), content


# --- data.ui: title, local day, period windows ---

def _post(date="2026-10-16T03:00:00+00:00") -> dict:
    return {"date": date, "text": "Example post 1", "url": "https://t.me/example_channel/42",
            "metrics": [{"label": "views", "value": 640}]}


def _ui_page(ui=None) -> dict:
    """Telegram with a post and posting activity; ui=None is a data.json of an old render, without ui."""
    data = _page(["telegram"], cards={"telegram": _card()}, posts={"telegram": [_post()]},
                 overview={"content_weeks": {"weeks": ["2026-W42"], "series": {"telegram": [1]}}})
    if ui is None:
        del data["ui"]
    else:
        data["ui"] = ui
    return data


@needs_node
def test_old_data_without_ui_uses_fallbacks():
    """data.json without ui (an old render) keeps the page whole: the title "My dashboard", the windows 7, 30
    and 90, the page in English, the local day is UTC (post time as in data.json, the week caption says "UTC")."""
    out = _render_in_node(_ui_page(None))
    assert out["errors"] == [] and out["statusLine"] is None, out
    assert out["docTitle"] == "My dashboard" and out["title"]["content"] == "My dashboard", out["docTitle"]
    assert out["period"]["content"] == "7 days30 days90 days" and out["period"]["pressed"] == ["7 days"], out["period"]
    assert out["lang"] == "en", out["lang"]
    assert "16 Oct 03:00 · views 640" in out["posts"]["content"], out["posts"]["content"]
    assert "ISO weeks Mon–Sun, local days (UTC);" in out["charts"]["content"], out["charts"]["content"]
    assert "last 7 days" in out["cards"]["content"], out["cards"]["content"]


@needs_node
@pytest.mark.parametrize("offset, shown, tz", [
    (7, "16 Oct 10:00", "UTC+7"),
    (5.5, "16 Oct 08:30", "UTC+5:30"),
    (-5, "15 Oct 22:00", "UTC-5"),
    (0, "16 Oct 03:00", "UTC"),
])
def test_ui_title_and_own_day_offset(offset, shown, tz):
    """The tab and page title is ui.title; the post time and the week captions follow ui.utc_offset_hours,
    not the browser time zone."""
    out = _render_in_node(_ui_page(dict(UI, title="Social stats", utc_offset_hours=offset)))
    assert out["errors"] == [], out
    assert out["docTitle"] == "Social stats" and out["title"]["content"] == "Social stats", out
    assert shown + " · views 640" in out["posts"]["content"], out["posts"]["content"]
    assert f"local days ({tz});" in out["charts"]["content"], out["charts"]["content"]


@needs_node
def test_ui_junk_falls_back_per_field():
    """Junk in ui: a fallback for each field on its own; a good field stays."""
    out = _render_in_node(_ui_page({"title": "  ", "utc_offset_hours": "7", "windows": "7,30"}))
    assert out["errors"] == [] and out["docTitle"] == "My dashboard", out
    assert out["period"]["content"] == "7 days30 days90 days" and "16 Oct 03:00" in out["posts"]["content"], out
    out = _render_in_node(_ui_page({"utc_offset_hours": 99, "windows": [30, "30", "abc", None, "7"]}))
    assert out["errors"] == [] and out["period"]["content"] == "30 days7 days", out["period"]   # numbers are windows too
    assert "16 Oct 03:00" in out["posts"]["content"], out["posts"]["content"]                   # 99 h is not a time zone


@needs_node
def test_period_buttons_follow_ui_windows_and_first_is_default():
    """The period buttons come from ui.windows in their order; without a saved choice the first window is
    pressed, and so it is when the saved window is no longer in ui."""
    data = _ui_page(dict(UI, windows=["30", "7"]))
    out = _render_in_node(data)
    assert out["errors"] == [], out
    assert out["period"]["content"] == "30 days7 days" and out["period"]["pressed"] == ["30 days"], out["period"]
    assert "last 30 days" in out["cards"]["content"], out["cards"]["content"]
    # 90 is saved, but the render does not know the window 90: the first window, not "90 days" over empty data
    out = _render_in_node(data, STORE=json.dumps({"period": "90"}))
    assert out["errors"] == [] and out["period"]["pressed"] == ["30 days"], out["period"]
    assert "last 30 days" in out["cards"]["content"] and "90" not in out["cards"]["content"], out["cards"]["content"]
    out = _render_in_node(_ui_page(dict(UI)), STORE=json.dumps({"period": "90"}))
    assert out["errors"] == [] and out["period"]["pressed"] == ["90 days"], out["period"]
    assert "818+90 in the last 90 days" in out["cards"]["content"], out["cards"]["content"]


@needs_node
def test_period_click_saves_choice_and_redraws():
    out = _render_in_node(_ui_page(dict(UI)), CLICK="30 days", CLICK_IN="period")
    assert out["errors"] == [], out
    key, value = out["stored"][-1]
    assert key == "social-dashboard:v1" and json.loads(value)["period"] == "30", out["stored"]
    assert out["period"]["pressed"] == ["30 days"] and "818+30 in the last 30 days" in out["cards"]["content"], out


def _without(obj, window: str):
    """obj without the window key in every dict: a data.json of a render that did not know this window yet."""
    if isinstance(obj, dict):
        return {k: _without(v, window) for k, v in obj.items() if k != window}
    if isinstance(obj, list):
        return [_without(v, window) for v in obj]
    return obj


def _three_windows_data() -> dict:
    """ui with the windows 7, 30 and 90, but the per-window dicts of the data hold only 7 and 30: snapshots and a
    render from before the window 90. The series are shorter than 90 days: 11 days of joined and left,
    8 weeks of posting activity."""
    weeks = [f"2026-W{w}" for w in range(36, 44)]
    data = _modes_data()
    data["ui"] = dict(UI)
    data["overview"] = {"audience": {"total": 2808, "delta": {"7": 35, "30": 150, "90": 400},
                                     "skipped": {"7": [], "30": [], "90": []}, "skipped_total": []},
                        "content_weeks": {"weeks": weeks, "series": {"telegram": [1] * 8}}}
    data["site"] = _site_data()["site"]
    data["charts"] = {"telegram_joined_left": [[f"2026-10-{d}", 5, 3] for d in range(10, 21)]}
    return _without(data, "90")


@needs_node
def test_window_missing_in_data_is_no_data_not_exception():
    """An old data.json without the 90-day parts on a page with three windows: the "90 days" button is there,
    the numbers of the window are "—" and "no data", the page is whole. Posting activity goes by the weeks of
    the window, but no more than the series has; joined and left over 90 days covers the 11 days there are,
    and the caption says so."""
    data = _three_windows_data()
    out = _render_in_node(data, STORE=json.dumps({"period": "90"}))
    assert out["errors"] == [] and out["statusLine"] is None, out
    assert out["period"]["content"] == "7 days30 days90 days" and out["period"]["pressed"] == ["90 days"], out["period"]
    threads, telegram = _card_text(out, 0), _card_text(out, 1)
    assert "views—— vs previous 90 days" in threads and "last 90 daysno data for the period" in threads, threads
    assert "818— in the last 90 days" in telegram, telegram
    summary = out["summary"]["content"]
    assert "— in the last 90 days" in summary and "Posting activity · last 8 weeks8" in summary, summary
    site = out["site"]["content"]
    assert "no data: no totals for the last 90 days in the snapshots" in site, site
    assert "Traffic sourcesno data: no traffic sources received" in site, site
    charts = out["charts"]["content"]
    assert "last 90 days (data for 11 of 90 days): joined 55, left 33" in charts, charts   # a series shorter than the window

    month = _render_in_node(data, STORE=json.dumps({"period": "30"}))
    assert month["errors"] == [] and "818+30 in the last 30 days" in _card_text(month, 1), _card_text(month, 1)
    assert "Posting activity · last 4 weeks4" in month["summary"]["content"], month["summary"]["content"]
    week = _render_in_node(data)
    assert "Posting activity · this week1" in week["summary"]["content"], week["summary"]["content"]


# --- the 90-day window: long series are summed by weeks, series longer and shorter than the window ---

TODAY = "2026-10-20"
DAY_RE = r"\d{1,2} [A-Z][a-z]{2}"          # "5 Sep", "20 Oct": an English day of an axis


def _days_back(n: int, end: str = TODAY) -> list[str]:
    """n dates through end inclusive, ascending."""
    last = date.fromisoformat(end)
    return [(last - timedelta(days=n - 1 - i)).isoformat() for i in range(n)]


def _axis_dates(texts: list) -> list:
    return [t for t in texts if re.fullmatch(DAY_RE, t)]


@needs_node
def test_followers_chart_90_days_goes_by_weeks():
    """Growth over 90 days is 13 points of 7 days (the sum of daily growth), counted back from the last day:
    the first span is shorter (90 = 6 + 12 · 7) and the hover label names its dates. The axis labels are the
    edges and the middle, a span is dated by its last day. On 30 days it goes by day again."""
    days = _days_back(91)                                               # the window + the day before it
    data = _page(["telegram"], charts={"followers_daily": {"telegram": [[d, 500 + i] for i, d in enumerate(days)]}})
    # 320 px, margins 40 and 10: x(i) = 40 + i · 270 / 12 -> 40 = the first span, 310 = the last
    out = _render_in_node(data, STORE=json.dumps({"period": "90"}), HOVER_IN="followers", HOVER="40,310")
    assert out["errors"] == [], out
    assert [[l["text"] for l in h] for h in out["hovered"]] == [["23 Jul – 28 Jul", "Telegram: 6"],
                                                               ["14 Oct – 20 Oct", "Telegram: 7"]], out["hovered"]
    content = out["followers"]["content"]
    assert "growth over 7 days: the sum of the known daily growth" in content and "last 90 days" in content, content
    plain = _render_in_node(data, STORE=json.dumps({"period": "90"}))
    assert _axis_dates(plain["followers"]["text"]) == ["28 Jul", "15 Sep", "20 Oct"], plain["followers"]["text"]
    month = _render_in_node(data, STORE=json.dumps({"period": "30"}), HOVER_IN="followers", HOVER="310")
    assert [l["text"] for l in month["hovered"][0]] == ["20 Oct", "Telegram: 1"], month["hovered"]
    assert "daily growth: the difference from the previous day" in month["followers"]["content"], month["followers"]


@needs_node
def test_followers_week_with_gaps_says_how_many_days_are_known():
    """A 7-day span with a hole: the sum goes by the known daily growth, and the hover label says for how many of
    the seven days it is known, so a week with a hole does not look full. A full span has no mark; the second
    platform has its own cover."""
    days = _days_back(91)
    telegram = [[d, 500 + i] for i, d in enumerate(days) if d != "2026-10-18"]   # no 18 Oct: two growths unknown
    threads = [[d, 200 + 2 * i] for i, d in enumerate(days)]
    data = _page(["threads", "telegram"], charts={"followers_daily": {"threads": threads, "telegram": telegram}})
    out = _render_in_node(data, STORE=json.dumps({"period": "90"}), HOVER_IN="followers", HOVER="40,310")
    assert out["errors"] == [], out
    assert [[l["text"] for l in h] for h in out["hovered"]] == [
        ["23 Jul – 28 Jul", "Threads: 12", "Telegram: 6"],
        ["14 Oct – 20 Oct", "Threads: 14", "Telegram: 5 (5 of 7 days)"]], out["hovered"]
    assert ("\"5 of 7 days\" in the tooltip means the growth is known for only some of the days"
            in out["followers"]["content"]), out["followers"]


@needs_node
def test_line_axis_labels_follow_width():
    """Date labels on lines follow the width: three on a phone (the edges and one between them, its step
    counted from the last day), more on a wide screen but no closer than 50 px; the first and the last date of
    the window are always labelled. The "total" level over 90 days goes by day."""
    days = _days_back(91)
    data = _page(["telegram"], charts={"followers_daily": {"telegram": [[d, 500 + i] for i, d in enumerate(days)]}})
    store = json.dumps({"period": "90", "followersMode": "total"})
    phone = _render_in_node(data, STORE=store)
    assert _axis_dates(phone["followers"]["text"]) == ["23 Jul", "13 Sep", "20 Oct"], phone["followers"]["text"]
    wide = _render_in_node(data, STORE=store, WIDTH="1200")
    assert wide["errors"] == [], wide
    ticks = [t for t in wide["followers"]["textAt"] if re.fullmatch(DAY_RE, t["text"])]
    assert 8 <= len(ticks) <= 12 and ticks[0]["text"] == "23 Jul" and ticks[-1]["text"] == "20 Oct", ticks
    assert all(b["x"] - a["x"] >= 50 for a, b in zip(ticks, ticks[1:])), ticks


@needs_node
def test_telegram_joined_left_90_days_weekly_and_longer_series_cut():
    """Joined and left: a series longer than the window is cut to it; on 90 days there are 13 bars of 7 days
    (the first has 6), the window total goes by its days; on 30 days a bar is a day."""
    rows = [[d, 2, 1] for d in _days_back(120)]
    data = _page(["telegram"], charts={"telegram_joined_left": rows})
    out = _render_in_node(data, STORE=json.dumps({"period": "90"}))
    assert out["errors"] == [], out
    bars = [t for t in out["charts"]["titles"] if "joined" in t]
    assert (len(bars) == 13 and bars[0] == "23 Jul – 28 Jul: joined 12, left 6"
            and bars[-1] == "14 Oct – 20 Oct: joined 14, left 7"), bars
    content = out["charts"]["content"]
    assert "last 90 days: joined 180, left 90 · a bar is 7 days up to the date under it" in content, content
    month = _render_in_node(data, STORE=json.dumps({"period": "30"}))
    assert len([t for t in month["charts"]["titles"] if "joined" in t]) == 30, month["charts"]["titles"]
    assert "last 30 days: joined 60, left 30" in month["charts"]["content"] and "a bar is" not in month["charts"]["content"]


@needs_node
def test_instagram_reach_shorter_than_window_says_how_many_days():
    """Reach shorter than the window (history still building): the axis is the whole window, the caption says
    for how many of the 90 days there is data."""
    rows = [[d, 100 + i] for i, d in enumerate(_days_back(40))]
    out = _render_in_node(_page(["instagram"], charts={"instagram_reach": rows}), STORE=json.dumps({"period": "90"}))
    assert out["errors"] == [], out
    assert "daily, last 90 days (data for 40 of 90 days)" in out["charts"]["content"], out["charts"]["content"]
    assert _axis_dates(out["charts"]["text"])[0] == "23 Jul", out["charts"]["text"]   # the window start, not the series start


@needs_node
@pytest.mark.parametrize("period, shown", [("90", ["23 Jul", "5 Sep", "20 Oct"]), ("30", ["21 Sep", "5 Oct", "20 Oct"]),
                                           ("7", ["14 Oct", "17 Oct", "20 Oct"])])
def test_card_spark_90_days_cut_to_window(period, shown):
    """The card line from a 90-day series is exactly the chosen window: the dates under the line are its start,
    middle and end."""
    card = dict(_card(), spark=[[d, 500 + i] for i, d in enumerate(_days_back(90))])
    out = _render_in_node(_page(["telegram"], cards={"telegram": card}), STORE=json.dumps({"period": period}))
    assert out["errors"] == [], out
    assert _axis_dates(out["cards"]["text"]) == shown, out["cards"]["text"]
    assert f"subscribers, last {period} days" in out["cards"]["ariaLabels"], out["cards"]["ariaLabels"]


@needs_node
def test_card_spark_shorter_than_window():
    """A series shorter than the window. History still building (a 90-day series, points in the last 10): the
    axis is the whole window, no growth, "—" and the start date of the series. An old data.json (a 30-day
    series) on the window 90: what came before the start is unknown, "—" without a start date, a line over the
    days there are."""
    days = _days_back(90)
    young = dict(_card(), delta={"7": 7, "30": None, "90": None},
                 spark=[[d, 800 + i if i >= 80 else None] for i, d in enumerate(days)])
    out = _render_in_node(_page(["telegram"], cards={"telegram": young}), STORE=json.dumps({"period": "30"}))
    assert out["errors"] == [], out
    text = _card_text(out, 0)
    assert "818— in the last 30 days · data since 11 Oct" in text and "no points" not in text, text
    assert _axis_dates(out["cards"]["text"]) == ["21 Sep", "5 Oct", "20 Oct"], out["cards"]["text"]
    week = _card_text(_render_in_node(_page(["telegram"], cards={"telegram": young})), 0)
    assert "818+7 in the last 7 days" in week and "data since" not in week, week
    old = dict(_card(), delta={"7": 7, "30": 30}, spark=[[d, 800 + i] for i, d in enumerate(days[-30:])])
    out = _render_in_node(_page(["telegram"], cards={"telegram": old}), STORE=json.dumps({"period": "90"}))
    text = _card_text(out, 0)
    assert (out["errors"] == [] and "818— in the last 90 days" in text and "data since" not in text
            and "no points" not in text), text
    assert _axis_dates(out["cards"]["text"]) == ["23 Jul", "5 Sep", "20 Oct"], out["cards"]["text"]


@needs_node
def test_card_gap_on_first_window_day_is_not_series_start():
    """The series runs from the start of spark, but the first days of the window 30 (21 and 22 Sep) have no
    snapshots: no growth over the window, and "data since 23 Sep" would lie: the series is older than the
    window, and the hint of the block names the reason. A series that really started on 23 Sep gets the label.
    The window 90 with a 90-day spark: the first window point is the first spark day, the day before is
    unseen, so no label; a series started on the second spark day gets it."""
    days = _days_back(90)                                                # 21 Sep is index 60, 23 Sep is 62
    delta = {"7": 7, "30": None, "90": None}
    gap = dict(_card(), delta=delta, spark=[[d, None if i in (60, 61) else 700 + i] for i, d in enumerate(days)])
    young = dict(_card(), delta=delta, spark=[[d, None if i < 62 else 700 + i] for i, d in enumerate(days)])
    store = json.dumps({"period": "30"})
    out = _render_in_node(_page(["telegram"], cards={"telegram": gap}), STORE=store)
    text = _card_text(out, 0)
    assert out["errors"] == [] and "818— in the last 30 days" in text and "data since" not in text, text
    text = _card_text(_render_in_node(_page(["telegram"], cards={"telegram": young}), STORE=store), 0)
    assert "818— in the last 30 days · data since 23 Sep" in text, text
    quarter = json.dumps({"period": "90"})
    full = dict(_card(), delta=delta, spark=[[d, 700 + i] for i, d in enumerate(days)])          # from 23 Jul
    text = _card_text(_render_in_node(_page(["telegram"], cards={"telegram": full}), STORE=quarter), 0)
    assert "818— in the last 90 days" in text and "data since" not in text, text
    second = dict(_card(), delta=delta, spark=[[d, None if i < 1 else 700 + i] for i, d in enumerate(days)])
    text = _card_text(_render_in_node(_page(["telegram"], cards={"telegram": second}), STORE=quarter), 0)
    assert "818— in the last 90 days · data since 24 Jul" in text, text


DAILY_HINT = ("this source is collected once a day: \"last day\" is the difference between the two latest daily "
              "snapshots{}, \"day before\" is the same difference a day earlier")


@needs_node
@pytest.mark.parametrize("step_end, last", [("2026-10-20", " (latest: 20 Oct)"), (None, ""), ("20.10", ""),
                                            ("2026-13-45", ""), (5, ""), ("absent", "")])
def test_daily_source_day_row_names_daily_steps(step_end, last):
    """A daily source (cadence "daily") is taken once a day, at the start of the local day: its today and
    yesterday are differences of neighbouring daily snapshots, not the growth of today and yesterday. The labels
    are "day before" and "last day" in place of "yesterday" and "today", the hover hint says where the numbers
    come from and the date of the latest snapshot (step_end), if it is there and is a date. A custom metric
    (daily by default) works the same."""
    card = dict(_card(), cadence="daily", step_end=step_end, yesterday=4, today=-2)
    if step_end == "absent":
        del card["step_end"]
    out = _render_in_node(_page(["telegram"], cards={"telegram": card}))
    text = _card_text(out, 0)
    assert out["errors"] == [], out
    assert "818+7 in the last 7 daysday before +4last day -2" in text, text
    assert "yesterday" not in text and "today" not in text, text
    assert out["cards"]["attrTitles"] == [DAILY_HINT.format(last)], out["cards"]["attrTitles"]
    metric = _metric_card(cadence="daily", step_end="2026-10-20", yesterday=3, today=1)
    out = _render_in_node(_metric_page(metric))
    assert ("365newsletter subscribers+5 in the last 7 daysday before +3last day +1"
            in _card_text(out, 1)), _card_text(out, 1)
    assert DAILY_HINT.format(" (latest: 20 Oct)") in out["cards"]["attrTitles"], out["cards"]["attrTitles"]


@needs_node
@pytest.mark.parametrize("cadence", ["hourly", "absent", "weekly", None])
def test_hourly_source_day_row_is_yesterday_and_today(cadence):
    """An hourly source, a card without cadence (a data.json of an earlier render) or junk in the field:
    "yesterday" and "today" as before, without a hover hint."""
    card = dict(_card(), cadence=cadence, step_end="2026-10-19")
    if cadence == "absent":
        del card["cadence"]
    out = _render_in_node(_page(["telegram"], cards={"telegram": card}))
    assert out["errors"] == [] and "818+7 in the last 7 daysyesterday +1today +1" in _card_text(out, 0), _card_text(out, 0)
    assert out["cards"]["attrTitles"] == [], out["cards"]["attrTitles"]


@needs_node
def test_daily_source_views_mode_keeps_its_own_two_days():
    """The "views" mode of a daily source is left alone: the two latest days of the views series with their
    dates, without "last day" and the hint. The same cards in the "subscribers" mode get the daily labels."""
    yt = dict(_card(), title="YouTube", handle="@example_channel", audience=24, cadence="daily", step_end="2026-10-20",
              views=_views(end="2026-10-16", days=(("2026-10-15", 20), ("2026-10-16", 30))))
    out = _render_in_node(_modes_data(youtube=yt))
    youtube = _card_text(out, 3)
    assert out["errors"] == [] and "15 Oct 2016 Oct 30" in youtube, youtube
    assert "last day" not in youtube and "day before" not in youtube, youtube
    assert not any(t.startswith("this source is collected") for t in out["cards"]["attrTitles"]), out["cards"]["attrTitles"]
    followers = _render_in_node(_modes_data(youtube=yt), STORE=json.dumps({"cardModes": {"youtube": "followers"}}))
    assert "24+7 in the last 7 daysday before +1last day +1" in _card_text(followers, 3), _card_text(followers, 3)


@needs_node
def test_bar_axis_labels_fit_left_margin():
    """Bar tick labels are not cut at the edge: "10K" fits left of the axis (about 6 px per character)."""
    rows = [{"week": "2026-W42", "posts": 3, "views": 9000}, {"week": "2026-W43", "posts": 1, "views": 4000}]
    out = _render_in_node(_page(["threads"], charts={"threads_weekly": rows}))
    assert out["errors"] == [], out
    labels = [t for t in out["charts"]["textAt"] if t["anchor"] == "end" and re.fullmatch(r"[\d,]+K?", t["text"])]
    assert "10K" in [t["text"] for t in labels] and "5,000" in [t["text"] for t in labels], labels
    assert all(t["x"] >= 6 * len(t["text"]) for t in labels), labels


@needs_node
def test_real_build_every_window(ctx_all):
    """The real data.json on every window of the render: no exceptions, every card and the shared chart say
    "last N days" of the chosen window; on the longest window growth and joined/left go by 7-day spans."""
    import render
    from socialdash import blocks
    data = json.loads(json.dumps(render.build(ctx_all), ensure_ascii=False))
    assert data["ui"]["windows"] == list(blocks.WINDOWS)
    for w in blocks.WINDOWS:
        out = _render_in_node(data, STORE=json.dumps({"period": w}))
        assert out["errors"] == [] and out["statusLine"] is None, (w, out["errors"])
        assert out["period"]["pressed"] == [f"{w} days"], out["period"]
        assert all(f"last {w} days" in p["content"] for p in out["cards"]["panels"]), (w, out["cards"]["content"])
        assert f"· last {w} days" in out["followers"]["content"], out["followers"]["content"]
    longest = _render_in_node(data, STORE=json.dumps({"period": blocks.WINDOWS[-1]}))
    assert "growth over 7 days" in longest["followers"]["content"], longest["followers"]["content"]
    assert "a bar is 7 days" in longest["charts"]["content"], longest["charts"]["content"]
    assert longest["mode"]["content"] == "7-day growthcumulativetotal", longest["mode"]


# --- disabled sources: a page with one platform, site and apify = null ---

@needs_node
def test_single_platform_page():
    """One platform is on: the filter, the card, the shared chart, the platform charts, posting activity and the
    posts are its own only; no Threads or Instagram panels, no stories and no target (ig_stories and
    threads_target are null)."""
    dates = [f"2026-10-{d}" for d in range(14, 21)]
    data = _page(["telegram"], colors={"telegram": "#4aa3ff"}, cards={"telegram": _card()},
                 overview={"audience": {"total": 818, "delta": {"7": 7, "30": 30, "90": 90},
                                        "skipped": {"7": [], "30": [], "90": []}, "skipped_total": []},
                           "content_weeks": {"weeks": ["2026-W42", "2026-W43"], "series": {"telegram": [2, 3]},
                                             "ig_stories": None, "threads_target": None}},
                 charts={"followers_daily": {"telegram": [[d, 810 + i] for i, d in enumerate(dates)]},
                         "telegram_joined_left": [[d, 2, 1] for d in dates]},
                 posts={"telegram": [_post()]}, site=None, apify=None, health=[])
    out = _render_in_node(data)
    assert out["errors"] == [] and out["statusLine"] is None, out
    assert out["chips"]["content"] == "Telegram" and len(out["cards"]["panels"]) == 1, out["chips"]
    panels = [p["content"] for p in out["charts"]["panels"]]
    assert len(panels) == 2 and panels[0].startswith("Telegram: joined and left"), panels
    assert panels[1].startswith("Posting activity by week"), panels
    charts = out["charts"]["content"]
    assert "target" not in charts and "stories" not in charts and "Threads" not in charts, charts
    assert out["summary"]["content"].endswith("Telegram 3"), out["summary"]["content"]
    assert [p["content"].split("Example")[0] for p in out["posts"]["panels"]] == ["Telegram"], out["posts"]
    assert out["site-block"]["hidden"] and out["apify-block"]["hidden"], out


@needs_node
@pytest.mark.parametrize("value", [None, "absent"])
def test_site_and_apify_null_sections_hidden_with_heading(value):
    """site and apify = null (the source is off) or no key at all: no sections, headings included;
    the rest of the page is drawn."""
    data = _page(["telegram"], cards={"telegram": _card()}, site=None, apify=None)
    if value == "absent":
        del data["site"], data["apify"]
    out = _render_in_node(data)
    assert out["errors"] == [] and out["statusLine"] is None, out
    for section in ("site", "apify"):
        assert out[section + "-block"]["hidden"] and out[section]["content"] == "", (section, out[section])
    assert "818" in out["cards"]["content"], out["cards"]


@needs_node
def test_site_and_apify_error_tiles_keep_sections_visible():
    """An error tile: the source is on but broken; the section is visible and says what is wrong."""
    out = _render_in_node(_page([], site={"error": "no ga4 snapshot"}, apify={"error": "no apify snapshot"}))
    assert out["errors"] == [], out
    assert not out["site-block"]["hidden"] and out["site"]["content"] == "no data: no ga4 snapshot", out["site"]
    assert not out["apify-block"]["hidden"] and out["apify"]["content"] == "no data: no apify snapshot", out["apify"]


@needs_node
@pytest.mark.parametrize("protocol, hint", [("file:", True), ("http:", False)])
def test_failed_load_explains_file_protocol(protocol, hint):
    """data.json did not load: a status line with the reason; opened from disk (file://), also a hint about an
    HTTP server, because fetch does not read files from disk."""
    out = _render_in_node({}, FETCH_FAIL="1", PROTOCOL=protocol)
    assert out["statusLine"].startswith("Could not load data.json: Failed to fetch"), out["statusLine"]
    assert ("python -m http.server" in out["statusLine"]) is hint, out["statusLine"]


# --- Threads: views and posts by week ---

def _threads_rows() -> list:
    """charts.threads_weekly out of order: a week without data, broken rows, a repeated week (the first wins)."""
    return [{"week": "2026-W43", "posts": 0, "views": 410}, {"week": "2026-W41", "posts": 3, "views": 640},
            {"week": "2026-W42", "posts": None, "views": None}, "broken", None, ["2026-W40", 5],
            {"views": 5}, {"week": 40, "views": 5}, {"week": "2026-W41", "posts": 9, "views": 9}]


def _threads_panel(out) -> dict:
    [box] = [p for p in out["charts"]["panels"] if p["content"].startswith("Threads: views by week")]
    return box


@needs_node
def test_threads_panel_views_and_posts_by_week():
    """Two bar charts by week: the account views and the posts per week with the target from
    overview.content_weeks.threads_target. Weeks go up, broken rows are skipped, null is "—", a real 0 is not
    a gap. Today, 20 Oct 2026, is the Tuesday of W43: the week is still in progress, the tooltip and the
    caption say so, the bars of the week are pale."""
    data = _page(["threads"], charts={"threads_weekly": _threads_rows()},
                 overview={"content_weeks": {"weeks": [], "series": {}, "threads_target": 10}})
    out = _render_in_node(data)
    assert out["errors"] == [] and out["statusLine"] is None, out
    assert [t for t in out["charts"]["titles"] if t.startswith("W")] == [
        "W41: views 640", "W42: no data", "W43 (in progress, day 2 of 7): views 410",
        "W41: posts 3", "W42: no data", "W43 (in progress, day 2 of 7): posts 0"], out["charts"]["titles"]
    panel = _threads_panel(out)
    assert [t for t in panel["text"] if t.startswith("W")] == ["W41", "W42", "W43"] * 2, panel["text"]
    assert panel["text"].count("—") == 2, panel["text"]        # a gap per chart; zero posts is a flat line
    assert "target 10" in panel["text"], panel["text"]
    content = panel["content"]
    assert "Posts per week" in content and "local days (UTC+7)" in content, content
    assert "W43 in progress: pale bar, total for 2 days of 7" in content, content
    assert out["charts"]["pale"] == 2, out["charts"]["pale"]   # the W43 views and the zero line of W43 posts
    for gone in ("median", "× followers", "≥ 100"):
        assert gone not in out["charts"]["content"], gone


@needs_node
def test_threads_panel_without_target_has_no_line():
    data = _page(["threads"], charts={"threads_weekly": _threads_rows()},
                 overview={"content_weeks": {"weeks": [], "series": {}, "threads_target": None}})
    out = _render_in_node(data)
    assert out["errors"] == [], out
    assert not any(t.startswith("target") for t in out["charts"]["text"]), out["charts"]["text"]
    assert "target" not in out["charts"]["content"], out["charts"]["content"]


@needs_node
@pytest.mark.parametrize("today, weeks, running", [
    ("2026-10-20", ["2026-W42", "2026-W43"], "W43 (in progress, day 2 of 7)"),     # a Tuesday
    ("2026-12-14", ["2026-W50", "2026-W51"], "W51 (in progress, day 1 of 7)"),     # a Monday: one day has passed
    ("2027-01-01", ["2026-W52", "2026-W53"], "W53 (in progress, day 5 of 7)"),     # a Friday: still a 2026 week
    ("2027-01-04", ["2026-W53", "2027-W01"], "W01 (in progress, day 1 of 7)"),
    ("2026-10-26", ["2026-W42", "2026-W43"], None),                                # no week of today in the series
])
def test_content_weeks_running_week_is_marked(today, weeks, running):
    """Posting activity: the last week of the series is the week of today (ISO, as in the render), its sum is
    partial. The bar tooltip says which day of the week it is, the caption that the bar is pale and why."""
    data = _page(["telegram"], today=today, overview={"content_weeks": {"weeks": weeks, "series": {"telegram": [4, 1]}}})
    out = _render_in_node(data)
    assert out["errors"] == [], out
    [panel] = [p for p in out["charts"]["panels"] if p["content"].startswith("Posting activity")]
    titles = [t for t in out["charts"]["titles"] if t.startswith("W")]
    if running is None:
        assert titles == [w[-3:] + ": Telegram " + str(v) for w, v in zip(weeks, (4, 1))], titles
        assert "in progress" not in panel["content"] and out["charts"]["pale"] == 0, panel["content"]
    else:
        assert titles == [weeks[0][-3:] + ": Telegram 4", running + ": Telegram 1"], titles
        assert f"{running.split()[0]} in progress: pale bar, total for " in panel["content"], panel["content"]
        assert out["charts"]["pale"] == 1, out["charts"]["pale"]


def _content_page() -> dict:
    """13 weeks through W43 (20 Oct 2026): Telegram knows all of them, Instagram has null in the first 5 weeks
    (the list of posts is cut), the stories in the first 3 (the snapshot history is shorter)."""
    weeks = [f"2026-W{w}" for w in range(31, 44)]
    cw = {"weeks": weeks, "series": {"telegram": [1] * 13, "instagram": [None] * 5 + [2] * 8},
          "ig_stories": [None] * 3 + [1] * 10, "threads_target": None}
    audience = {"total": 1768, "delta": {"7": 7, "30": 30, "90": 90}, "skipped": {"7": [], "30": [], "90": []},
                "skipped_total": []}
    return _page(["telegram", "instagram"], overview={"audience": audience, "content_weeks": cw})


@needs_node
def test_content_tile_sums_only_fully_known_weeks():
    """Posting activity over 13 weeks: Instagram's early weeks are unknown, so its sum is "—" with the number of
    known weeks, not a sum of 8 weeks under the label of 13; the total covers the platforms known for every week,
    the others are named. The stories go the same way. Over 4 weeks everything is known: plain sums."""
    out = _render_in_node(_content_page(), STORE=json.dumps({"period": "90"}))
    assert out["errors"] == [], out
    summary = out["summary"]["content"]
    assert ("Posting activity · last 13 weeks13Telegram 13Instagram — (8 of 13 weeks)"
            "Instagram stories — (10 of 13 weeks)excluding Instagram") in summary, summary
    month = _render_in_node(_content_page(), STORE=json.dumps({"period": "30"}))["summary"]["content"]
    assert "Posting activity · last 4 weeks12Telegram 4Instagram 8Instagram stories 4" in month, month
    assert "excluding" not in month and "weeks)" not in month, month


@needs_node
def test_content_chart_week_with_unknown_instagram_is_a_gap():
    """The posting activity chart: a week where Instagram has null has no Instagram segment, the tooltip says
    "Instagram —", not "Instagram 0"; a known week has its number."""
    out = _render_in_node(_content_page())
    assert out["errors"] == [], out
    titles = [t for t in out["charts"]["titles"] if t.startswith("W")]
    assert titles[0] == "W31: Telegram 1, Instagram —, Instagram stories —", titles
    assert titles[5] == "W36: Telegram 1, Instagram 2, Instagram stories 1", titles


@needs_node
def test_threads_panel_error_tile_hidden_filter_and_missing_chart():
    """An error tile is "no data" without charts; a platform hidden by the filter or a chart missing from charts
    (the platform is off) means no panel."""
    out = _render_in_node(_page(["threads"], charts={"threads_weekly": {"error": "no snapshot"}}))
    content = out["charts"]["content"]
    assert out["errors"] == [] and "Threads: views by weekno data: no snapshot" in content, content
    assert "Posts per week" not in content, content
    hidden = _render_in_node(_page(["threads"], charts={"threads_weekly": _threads_rows()}),
                             STORE=json.dumps({"hidden": ["threads"]}))
    assert hidden["errors"] == [] and "Threads:" not in hidden["charts"]["content"], hidden["charts"]
    assert "all cards are hidden by the filter" in hidden["cards"]["content"], hidden["cards"]
    missing = _render_in_node(_page(["threads"], charts={"followers_daily": {}}))
    assert missing["errors"] == [] and "Threads:" not in missing["charts"]["content"], missing["charts"]


@needs_node
def test_threads_card_without_pulse_and_post_metrics():
    """Threads has no pulse (pulse = null): a card without the pulse row is the same card, without an empty
    plate. The post metrics come as ready labels from data.json."""
    period = {"7": [{"label": "views", "value": 640}], "30": [], "90": []}
    card = dict(_card(), title="Threads", handle="@example_user", period=period, captured_at=None)
    metrics = [{"label": "views", "value": 640}, {"label": "interactions", "value": 30},
               {"label": "per 1,000 views", "value": 46.9}]
    post = {"date": "2026-10-16T03:00:00+00:00", "text": "Example post 1",
            "url": "https://www.threads.com/@example_user/post/abc", "metrics": metrics}
    out = _render_in_node(_page(["threads"], cards={"threads": card}, posts={"threads": [post]}))
    assert out["errors"] == [] and out["statusLine"] is None, out
    assert out["cards"]["content"] == ("Threads@example_user818+7 in the last 7 daysyesterday +1today +1"
                                       "no points in the last 7 dayslast 7 daysviews640updated —"), out["cards"]["content"]
    posts = out["posts"]["content"]
    assert "16 Oct 10:00 · views 640 · interactions 30 · per 1,000 views 46.9" in posts, posts
    with_pulse = dict(card, pulse={"label": "karma", "value": 23, "hint": "61 votes"})
    out = _render_in_node(_page(["threads"], cards={"threads": with_pulse}))
    assert "views640karma: 23 · 61 votesupdated —" in out["cards"]["content"], out["cards"]["content"]


# --- the "followers | views" toggle on a card ---

def _views(label="views", end="2026-10-19", total7=640, change7=0.35, days=(("2026-10-18", 300), ("2026-10-19", 340))):
    """The "views" mode of a card (blocks.views_part); numbers < 1000: the group separator depends on ICU."""
    return {"label": label, "end": end, "total": {"7": total7, "30": 900, "90": 960},
            "change": {"7": change7, "30": None, "90": None},
            "days": [list(d) for d in days], "spark": [[d, v] for d, v in days]}


def _modes_data(**over) -> dict:
    cards = {"threads": dict(_card(), title="Threads", handle="@example_user", audience=204, views=_views()),
             "telegram": dict(_card(), views=_views(change7=-0.125)),
             "youtube": dict(_card(), title="YouTube", handle="@example_channel", audience=24,
                             views=_views(end="2026-10-16", change7=None, days=(("2026-10-15", 20), ("2026-10-16", 30)))),
             "instagram": dict(_card(), title="Instagram", handle="@example_user", audience=950,
                               views=_views(label="reach", change7=0.0)),
             "linkedin": dict(_card(), title="LinkedIn", handle="in/example-person", audience=812, views=None)}
    cards.update(over)
    return {"generated_at": "2026-10-20T05:00:00+00:00", "today": "2026-10-20",
            "order": ["threads", "telegram", "instagram", "youtube", "linkedin"], "cards": cards}


def _card_text(out: dict, i: int) -> str:
    return out["cards"]["panels"][i]["content"]


@needs_node
def test_card_modes_default_per_platform_and_no_toggle_without_views():
    """By default Threads, Instagram and YouTube show views (reach), Telegram subscribers; LinkedIn
    (views = null) has no toggle. The views mode: the sum over the period, % vs the previous days, two days of
    the series. Telegram and YouTube call their audience subscribers, the others followers."""
    out = _render_in_node(_modes_data())
    assert out["errors"] == [] and out["statusLine"] is None, out
    threads, telegram, instagram, youtube, linkedin = (_card_text(out, i) for i in range(5))
    assert "Threads@example_userfollowersviews640+35% vs previous 7 days" in threads, threads
    assert "views, last 7 days" in threads and "day before yesterday" not in threads, threads
    assert "18 Oct 300" in threads and "yesterday 340" in threads, threads      # 19 Oct is yesterday from 20 Oct
    assert "subscribersviews818+7 in the last 7 days" in telegram and "yesterday +1" in telegram, telegram
    assert "followersreach640" in instagram and "0% vs previous 7 days" in instagram, instagram
    assert "reach, last 7 days" in instagram, instagram
    assert "— vs previous 7 days" in youtube and "views, last 7 days" in youtube, youtube
    assert "subscribersviews" in youtube, youtube
    assert "15 Oct 20" in youtube and "16 Oct 30" in youtube and "yesterday" not in youtube, youtube   # Analytics lags
    assert "followers" not in linkedin and "812+7 in the last 7 days" in linkedin, linkedin


@needs_node
def test_card_modes_restored_from_storage_and_junk_ignored():
    """The choice from localStorage beats the default; an unknown mode and a foreign key are skipped, the rest
    of the state (the period) is read as before. Saved "views" on a card without views gives followers."""
    store = json.dumps({"period": "7", "cardModes": {"threads": "followers", "telegram": "views",
                                                     "youtube": "bogus", "linkedin": "views", "x": "views"}})
    out = _render_in_node(_modes_data(), STORE=store)
    assert out["errors"] == [], out
    threads, telegram, _, youtube, linkedin = (_card_text(out, i) for i in range(5))
    assert "followersviews204+7 in the last 7 days" in threads, threads
    assert "subscribersviews640-13% vs previous 7 days" in telegram, telegram          # -0.125 -> -13%
    assert "views, last 7 days" in youtube and "16 Oct 30" in youtube, youtube        # bogus -> the default
    assert "812+7 in the last 7 days" in linkedin, linkedin


@needs_node
def test_card_views_broken_or_error_falls_back_to_followers():
    data = _modes_data(threads=dict(_card(), title="Threads", audience=204, views={"error": "KeyError: x"}),
                       youtube=dict(_card(), title="YouTube", audience=24, views=["junk"]))
    out = _render_in_node(data)
    assert out["errors"] == [], out
    assert "followers" not in _card_text(out, 0) and "204+7 in the last 7 days" in _card_text(out, 0)
    assert "subscribers" not in _card_text(out, 3) and "24+7 in the last 7 days" in _card_text(out, 3)


@needs_node
def test_card_mode_click_saves_choice_and_redraws():
    """A click on "followers" on the Threads card (views by default): the choice goes to localStorage with the
    rest of the state, the card is redrawn in followers, the neighbours are untouched."""
    out = _render_in_node(_modes_data(), CLICK="followers")
    assert out["errors"] == [], out
    key, value = out["stored"][-1]
    saved = json.loads(value)
    assert key == "social-dashboard:v1" and saved == {"period": "7", "followersMode": "day", "hidden": [],
                                                      "cardModes": {"threads": "followers"}}, saved
    assert "followersviews204+7 in the last 7 days" in _card_text(out, 0), _card_text(out, 0)
    assert "followersreach640" in _card_text(out, 2)


@needs_node
def test_card_views_change_never_minus_zero_or_infinite():
    data = _modes_data(threads=dict(_card(), title="Threads", audience=204, views=_views(change7=-0.004)),
                       youtube=dict(_card(), title="YouTube", audience=24, views=_views(change7=1e308)))
    out = _render_in_node(data)
    assert out["errors"] == [], out
    threads = _card_text(out, 0)
    assert "6400% vs previous 7 days" in threads and "-0" not in threads and "−0" not in threads, threads
    assert "640— vs previous 7 days" in _card_text(out, 3) and "Infinity" not in _card_text(out, 3), _card_text(out, 3)


@needs_node
@pytest.mark.parametrize("change, shown", [
    (20.289, "21 times more than the previous 7 days"),     # a viral week: 21 times the previous one
    (542.1667, "543 times more than the previous 7 days"),  # an almost empty previous week
    (9.0, "10 times more than the previous 7 days"),        # the threshold is exactly 10 times
    (8.6, "+860% vs previous 7 days"),                      # below the threshold: percent
    (-0.95, "-95% vs previous 7 days"),                     # a fall is always percent
])
def test_card_views_big_growth_shown_as_times(change, shown):
    out = _render_in_node(_modes_data(threads=dict(_card(), title="Threads", audience=204, views=_views(change7=change))))
    assert out["errors"] == [], out
    assert "640" + shown in _card_text(out, 0), _card_text(out, 0)


@needs_node
def test_card_spark_has_three_dates_start_middle_end():
    """Three dates of the window under the card line: start, middle, end (in both the views and the followers
    mode). The line covers the chosen period: all 30 spark points on 30 days, the last 7 on 7, and the label for
    screen readers names the same period: the toggle changes both the numbers and the line."""
    days = [f"2026-09-{d}" for d in range(21, 31)] + [f"2026-10-{d:02d}" for d in range(1, 21)]   # 30 days
    views = dict(_views(), spark=[[d, i] for i, d in enumerate(days)])
    data = _modes_data(threads=dict(_card(), title="Threads", audience=204, views=views),
                       telegram=dict(_card(), spark=[[d, 500 + i] for i, d in enumerate(days)]))
    for period, shown in (("30", ["21 Sep", "5 Oct", "20 Oct"]), ("7", ["14 Oct", "17 Oct", "20 Oct"])):
        out = _render_in_node(data, STORE=json.dumps({"period": period}))
        assert out["errors"] == [], out
        threads, telegram = out["cards"]["panels"][0]["text"], out["cards"]["panels"][1]["text"]
        assert _axis_dates(threads) == shown, (period, threads)
        assert _axis_dates(telegram) == shown, (period, telegram)
        labels = out["cards"]["ariaLabels"]
        assert f"views, last {period} days" in labels and f"subscribers, last {period} days" in labels, labels


@needs_node
def test_card_spark_week_without_points_says_seven_days():
    """The last 7 days of spark have no point (the month had some, the week is empty) -> a placeholder
    "in the last 7 days", not a line over older days and not "30 days"."""
    days = [f"2026-09-{d}" for d in range(21, 31)] + [f"2026-10-{d:02d}" for d in range(1, 21)]   # 30 days
    views = dict(_views(), spark=[[d, 100 if i < 23 else None] for i, d in enumerate(days)])
    data = _modes_data(threads=dict(_card(), title="Threads", audience=204, views=views))
    week = _render_in_node(data)                                          # 7 days by default
    assert week["errors"] == [] and "no points in the last 7 days" in _card_text(week, 0), _card_text(week, 0)
    month = _render_in_node(data, STORE=json.dumps({"period": "30"}))
    assert "no points" not in _card_text(month, 0), _card_text(month, 0)


@needs_node
def test_card_spark_hover_shows_nearest_known_day():
    """Hover over the card line: a "date: value" label at the nearest known day (holes are skipped), at the
    right edge the label goes left of the rule; the mouse leaves, the label hides."""
    days = [f"2026-09-{d}" for d in range(21, 31)] + [f"2026-10-{d:02d}" for d in range(1, 21)]   # 30 days
    spark = [[d, None if 10 <= i <= 19 else 100 + i] for i, d in enumerate(days)]           # hole 1-10 Oct
    views = dict(_views(), spark=spark)
    # 320 px, margins of 6: x(i) = 6 + i · 308 / 29 -> 6 = 21 Sep, 314 = 20 Oct, 160 ≈ i 14.5 (in the hole) -> 19 is closer
    out = _render_in_node(_modes_data(threads=dict(_card(), title="Threads", audience=204, views=views)),
                          HOVER="6,314,170", HOVER_OUT="1", STORE=json.dumps({"period": "30"}))
    assert out["errors"] == [], out
    h = out["hovered"]
    assert h[0] == [{"text": "21 Sep: 100", "anchor": "start"}], h
    assert h[1] == [{"text": "20 Oct: 129", "anchor": "end"}], h
    assert h[2] == [{"text": "11 Oct: 120", "anchor": "end"}], h                          # the nearest known
    assert h[3] == [], h                                                                     # the mouse left
    assert not any(t.endswith(": 129") for t in out["cards"]["titles"]), out["cards"]["titles"]   # no <title> on the dots


@needs_node
def test_card_spark_gap_stays_a_gap_and_hover_shows_only_known_days():
    """A hole in the series (days the collection failed) stays a hole: the line goes through known days only,
    nothing is filled in; a hover over the hole shows the nearest known day, without "≈" or an "estimate"."""
    days = [f"2026-09-{d}" for d in range(21, 31)] + [f"2026-10-{d:02d}" for d in range(1, 21)]   # 30 days
    spark = [[d, None if 10 <= i <= 19 else 100 + i] for i, d in enumerate(days)]           # hole 1-10 Oct
    views = dict(_views(), spark=spark)
    # x(i) = 6 + i · 308 / 29: 59 ≈ i 5 (known), 170 ≈ i 15.4 is in the hole: the nearest known is i 20 (11 Oct)
    out = _render_in_node(_modes_data(threads=dict(_card(), title="Threads", audience=204, views=views)),
                          HOVER="59,170", STORE=json.dumps({"period": "30"}))
    assert out["errors"] == [], out
    texts = [[l["text"] for l in h] for h in out["hovered"]]
    assert texts == [["26 Sep: 105"], ["11 Oct: 120"]], texts
    assert "estimate" not in out["cards"]["content"] and "≈" not in out["cards"]["content"], out["cards"]["content"]


@needs_node
def test_followers_chart_hover_lists_every_platform_with_a_point():
    """"Followers, day by day" in the "total" mode: the hover shows the date and a line for every platform with
    a point on that day; a platform without a point that day is not in the label."""
    dates = [f"2026-10-{d}" for d in range(14, 21)]                     # 7 days: x = 0..6
    store = json.dumps({"followersMode": "total"})
    data = {"generated_at": "2026-10-20T00:00:00+00:00", "today": "2026-10-20", "order": ["threads", "telegram"],
            "charts": {"followers_daily": {
                "threads": [[d, 200 + i] for i, d in enumerate(dates)],
                "telegram": [[d, None if i == 6 else 590 + i] for i, d in enumerate(dates)]}}}
    # 320 px: x(i) = 40 + i · 270 / 6 -> 40 = 14 Oct, 310 = 20 Oct (Telegram has no point)
    out = _render_in_node(data, STORE=store, HOVER_IN="followers", HOVER="40,310")
    assert out["errors"] == [], out
    first, last = ([l["text"] for l in h] for h in out["hovered"])
    assert first == ["14 Oct", "Threads: 200", "Telegram: 590"], first
    assert last == ["20 Oct", "Threads: 206"], last
    assert out["followers"]["titles"] == [], out["followers"]["titles"]     # no native tooltips on the dots


# --- card density: "over the period" in columns, the 🔥 streak ---

@needs_node
def test_card_period_metrics_in_a_row_link_on_value_and_text_hint_below():
    """"Last 7 days": columns of "label, number" in a row. A link hint (the best post) is a link on the number
    itself, without the address as text; a text hint is a note under the row."""
    period = [{"label": "growth", "value": 7}, {"label": "channel views", "value": 640},
              {"label": "best post of the week", "value": 312, "hint": "https://t.me/example_channel/42"},
              {"label": "posts", "value": 3, "hint": "at least: the post history is incomplete"}]
    data = _page(["telegram"], cards={"telegram": dict(_card(), period={"7": period, "30": [], "90": []})})
    out = _render_in_node(data)
    assert out["errors"] == [], out
    content = out["cards"]["content"]
    assert "last 7 daysgrowth7channel views640best post of the week312posts3posts: at least" in content, content
    assert out["cards"]["links"] == [{"href": "https://t.me/example_channel/42", "text": "312"}], out["cards"]["links"]
    assert "t.me/example_channel/42" not in content, content


@needs_node
def test_period_window_longer_than_history_is_dash_with_reason():
    """A window longer than the history (Habr: views and comments, Instagram: stories): "—" in "over the period"
    and a note with the reason, not a number for a shorter span; at the top in the views mode "—" for both the
    sum and the change."""
    note = "history starts 10 Oct, the 30-day window fills up on 8 Nov"
    period = [{"label": "views", "value": None, "hint": note}, {"label": "posts", "value": 2, "hint": None},
              {"label": "comments", "value": None, "hint": note}]
    habr = dict(_card(), title="Habr", handle="@example_user", period={"7": [], "30": period, "90": []},
                views=_views(total7=700, change7=None))
    habr["views"]["total"]["30"] = None
    stories = [{"label": "stories", "value": None, "hint": "counted since 12 Oct, the window is longer"}]
    insta = dict(_card(), title="Instagram", handle="@example_user", period={"7": [], "30": stories, "90": []})
    out = _render_in_node(_page(["habr", "instagram"], cards={"habr": habr, "instagram": insta}),
                          STORE=json.dumps({"period": "30"}))
    assert out["errors"] == [], out
    text = _card_text(out, 0)
    assert "followersviews—— vs previous 30 days" in text, text
    assert (f"last 30 daysviews—posts2comments—views: {note}comments: {note}") in text, text
    assert ("last 30 daysstories—stories: counted since 12 Oct, the window is longer"
            in _card_text(out, 1)), _card_text(out, 1)


@needs_node
def test_card_streak_badge_or_days_without_post():
    """The 🔥 streak next to the name instead of a "days since a post" row: a running streak is "🔥 N" (no post
    yet today: the hint says so); no streak is "N days without a post"; nothing known is nothing."""
    cards = {"threads": dict(_card(), title="Threads", handle="@a", streak=5, days_since_post=0),
             "telegram": dict(_card(), handle="@b", streak=3, days_since_post=1),
             "youtube": dict(_card(), title="YouTube", handle="@c", streak=0, days_since_post=4),
             "linkedin": dict(_card(), title="LinkedIn", handle="@d", streak=None, days_since_post=None)}
    data = {"generated_at": "2026-10-20T05:00:00+00:00", "today": "2026-10-20",
            "order": ["threads", "telegram", "youtube", "linkedin"], "cards": cards}
    out = _render_in_node(data)
    assert out["errors"] == [], out
    threads, telegram, youtube, linkedin = (_card_text(out, i) for i in range(4))
    assert "Threads@a🔥 5" in threads and "Telegram@b🔥 3" in telegram, (threads, telegram)
    assert "YouTube@c4 days without a post" in youtube and "🔥" not in youtube, youtube
    assert "🔥" not in linkedin and "without a post" not in linkedin, linkedin
    assert "5 days in a row with a post" in out["cards"]["attrTitles"], out["cards"]["attrTitles"]
    assert "3 days in a row with a post · no post yet today" in out["cards"]["attrTitles"], out["cards"]["attrTitles"]
    assert "days since a post" not in out["cards"]["content"], out["cards"]["content"]


# --- a custom metric: the m_<name> card after the platforms ---

def _metric_card(**over) -> dict:
    """A custom metric card (blocks.metrics.card): card_base plus kind, audience_label, link; growth is in period."""
    delta = {"7": 5, "30": 20, "90": None}
    card = dict(_card(), title="Newsletter", handle="", audience=365, delta=delta, kind="metric",
                audience_label="newsletter subscribers", link="https://example.com/newsletter",
                period={w: [{"label": "growth", "value": v, "hint": None}] for w, v in delta.items()},
                views=None, streak=None, days_since_post=None,
                notes=["snapshots start 25 Jul 2026: growth over 90 days appears once the history covers the window"])
    card.update(over)
    return card


def _metric_page(metric=None, **over) -> dict:
    """Telegram and the custom metric m_newsletter: posts, summary and charts belong to the platform only."""
    days = _days_back(7)
    data = _page(["telegram", "m_newsletter"], colors={"telegram": "#4aa3ff", "m_newsletter": "#7dd3fc"},
                 cards={"telegram": _card(), "m_newsletter": metric or _metric_card()},
                 overview={"audience": {"total": 818, "delta": {"7": 7, "30": 30, "90": 90},
                                        "skipped": {"7": [], "30": [], "90": []}, "skipped_total": []},
                           "content_weeks": {"weeks": ["2026-W42", "2026-W43"], "series": {"telegram": [2, 3]},
                                             "ig_stories": None, "threads_target": None}},
                 charts={"followers_daily": {"telegram": [[d, 810 + i] for i, d in enumerate(days)]},
                         "telegram_joined_left": [[d, 2, 1] for d in days]},
                 posts={"telegram": [_post()]}, site=None, apify=None, health=[])
    data.update(over)
    return data


@needs_node
def test_metric_card_drawn_from_data_without_posts():
    """A custom metric is a card after the platforms: name, link, number label and growth come from data.json;
    no "views" toggle; it is not in the posts, the shared followers chart, the summary or posting activity."""
    out = _render_in_node(_metric_page())
    assert out["errors"] == [] and out["statusLine"] is None, out
    assert out["chips"]["content"] == "TelegramNewsletter", out["chips"]
    metric = _card_text(out, 1)
    assert metric.startswith("Newsletterexample.com/newsletter365newsletter subscribers+5 in the last 7 days"
                             "yesterday +1today +1"), metric
    assert "last 7 daysgrowth5" in metric and "snapshots start 25 Jul 2026" in metric, metric
    assert {"href": "https://example.com/newsletter", "text": "example.com/newsletter"} in out["cards"]["links"]
    assert out["cards"]["pressed"] == [], out["cards"]["pressed"]                     # no toggle
    assert [p["content"].split("Example")[0] for p in out["posts"]["panels"]] == ["Telegram"], out["posts"]
    for section in ("posts", "followers", "summary", "charts"):
        assert "Newsletter" not in out[section]["content"], (section, out[section]["content"])
    quarter = _card_text(_render_in_node(_metric_page(), STORE=json.dumps({"period": "90"})), 1)
    assert "365newsletter subscribers— in the last 90 days" in quarter and "last 90 daysgrowth—" in quarter, quarter


@needs_node
@pytest.mark.parametrize("link", ["http://example.com/x", "javascript:alert(1)", "https://", None, 5])
def test_metric_link_only_https(link):
    """The metric link is https only: anything else is neither a link nor text (the address may be junk)."""
    out = _render_in_node(_metric_page(_metric_card(link=link)))
    assert out["errors"] == [] and out["cards"]["links"] == [], out["cards"]["links"]
    assert _card_text(out, 1).startswith("Newsletter365"), _card_text(out, 1)


@needs_node
@pytest.mark.parametrize("label", [None, "  ", 5, "absent"])
def test_metric_label_fallback(label):
    """The data has no number label or junk there: "value"; the page does not know the metric's name."""
    card = _metric_card(audience_label=label, spark=[[d, 360 + i] for i, d in enumerate(_days_back(7))])
    if label == "absent":
        del card["audience_label"]
    out = _render_in_node(_metric_page(card))
    assert out["errors"] == [] and "365value+5 in the last 7 days" in _card_text(out, 1), _card_text(out, 1)
    assert "value, last 7 days" in out["cards"]["ariaLabels"], out["cards"]["ariaLabels"]


@needs_node
def test_fractional_metric_keeps_significant_digits():
    """A fractional custom metric (docs/metrics.md: "whole or fractional") prints as it is: below 1 with up to
    three significant digits, from 1 up with up to two decimals; the floating-point tail is cut, and what rounds
    to zero is "0" without a sign. A share of 0.034 used to print as "0", growth as "+0", "yesterday -0"."""
    noisy = 0.034 - 0.03                                                   # 0.0040000000000000036 from a subtraction
    share = _metric_card(audience=0.034, audience_label="share", delta={"7": noisy, "30": None, "90": None},
                         yesterday=-0.003, today=1e-25,
                         period={"7": [{"label": "growth", "value": noisy, "hint": None}], "30": [], "90": []})
    text = _card_text(_render_in_node(_metric_page(share)), 1)
    assert "0.034share+0.004 in the last 7 daysyesterday -0.003today 0no points" in text, text
    assert "last 7 daysgrowth0.004" in text, text
    money = _metric_card(audience=4.85, audience_label="rating", delta={"7": 1234.56, "30": -0.25, "90": None},
                         yesterday=46.9, today=-2)
    out = _render_in_node(_metric_page(money))
    assert out["errors"] == [], out
    assert re.search(r"4\.85rating\+1,234\.56 in the last 7 daysyesterday \+46\.9today -2", _card_text(out, 1)), _card_text(out, 1)
    month = _card_text(_render_in_node(_metric_page(money), STORE=json.dumps({"period": "30"})), 1)
    assert "4.85rating-0.25 in the last 30 days" in month, month


@needs_node
def test_fractional_daily_metric_steps_and_line_hover():
    """A fractional custom metric with the daily plan (the default): "day before" and "last day" keep their
    fraction, a tiny step does not print as "0"; a hover over its line shows the fractional value of the day,
    without a floating-point tail."""
    spark = [[d, round(0.028 + 0.001 * i, 3)] for i, d in enumerate(_days_back(7))]       # 0.028 … 0.034
    share = _metric_card(audience=0.034, audience_label="share", delta={"7": 0.006, "30": None, "90": None},
                         cadence="daily", step_end="2026-10-20", yesterday=0.012, today=-0.0005, spark=spark)
    # 320 px, margins of 6: the last point is at the right edge
    out = _render_in_node(_metric_page(share), HOVER="314")
    assert out["errors"] == [], out
    text = _card_text(out, 1)
    assert "0.034share+0.006 in the last 7 daysday before +0.012last day -0.0005" in text, text
    assert [l["text"] for l in out["hovered"][0]] == ["20 Oct: 0.034"], out["hovered"]


@needs_node
def test_metric_key_in_filter_and_saved_state():
    """The filter accepts a metric key: a saved hide hides the card, its chip is released; a click on the chip
    brings the card back and saves the state without the key."""
    store = json.dumps({"hidden": ["m_newsletter"]})
    out = _render_in_node(_metric_page(), STORE=store)
    assert out["errors"] == [] and len(out["cards"]["panels"]) == 1, out["cards"]
    assert out["chips"]["pressed"] == ["Telegram"], out["chips"]
    out = _render_in_node(_metric_page(), STORE=store, CLICK="Newsletter", CLICK_IN="chips")
    assert out["errors"] == [] and json.loads(out["stored"][-1][1])["hidden"] == [], out["stored"]
    assert len(out["cards"]["panels"]) == 2 and "newsletter subscribers" in _card_text(out, 1), out["cards"]


@needs_node
def test_page_with_only_a_metric():
    """order holds only a custom metric: the card and the health are there, but the summary, the shared chart,
    the platform charts and the posts are gone, headings included: they have nothing to say."""
    health = [{"key": "metric-newsletter", "title": "Newsletter", "captured_at": "2026-10-20T00:00:00+00:00",
               "age_h": 1.0, "threshold_h": 26, "status": "ok", "last_error": None, "token_days_left": None,
               "partial": None}]
    data = _page(["m_newsletter"], colors={"m_newsletter": "#7dd3fc"}, cards={"m_newsletter": _metric_card()},
                 overview={"audience": {"total": 0, "delta": {"7": None, "30": None, "90": None},
                                        "skipped": {"7": [], "30": [], "90": []}, "skipped_total": []},
                           "content_weeks": {"weeks": ["2026-W42", "2026-W43"], "series": {},
                                             "ig_stories": None, "threads_target": None}},
                 charts={"followers_daily": {}}, posts={}, site=None, apify=None, health=health)
    out = _render_in_node(data)
    assert out["errors"] == [] and out["statusLine"] is None, out
    assert out["chips"]["content"] == "Newsletter" and len(out["cards"]["panels"]) == 1, out["cards"]
    assert "newsletter subscribers" in out["cards"]["content"], out["cards"]["content"]
    for block, box in (("summary", "summary"), ("followers-block", "followers"), ("charts-block", "charts"),
                       ("posts-block", "posts")):
        assert out[block]["hidden"] and out[box]["content"] == "", (block, out[box]["content"])
    assert "Newsletter" in out["health"]["content"], out["health"]["content"]
    # the same page with a platform: the sections are visible again
    both = _render_in_node(_metric_page())
    assert not any(both[b]["hidden"] for b in ("summary", "followers-block", "charts-block", "posts-block")), both


@needs_node
def test_page_without_any_source_says_what_to_do():
    """Nothing is on: instead of empty sections, a hint in the cards and in the health."""
    out = _render_in_node(_page([], site=None, apify=None, health=[]))
    assert out["errors"] == [] and out["statusLine"] is None, out
    assert out["cards"]["content"] == "no platforms or custom metrics: enable a source in config.toml", out["cards"]
    assert not out["cards"]["hidden"], out["cards"]
    assert out["health"]["content"] == "no source is enabled", out["health"]
    assert out["posts-block"]["hidden"] and out["followers-block"]["hidden"], out


@needs_node
def test_page_with_only_the_site_does_not_ask_to_enable_a_source():
    """Only the site is on: no cards, and the card row is hidden, without a request to "enable a source" that
    would send the person to fix what works. The "Site" section and the health are drawn as usual."""
    health = [_health_row(key="ga4", title="Site — Google Analytics 4")]
    data = dict(_site_data(), order=[], health=health)
    out = _render_in_node(data)
    assert out["errors"] == [] and out["statusLine"] is None, out
    assert out["cards"]["hidden"] and out["cards"]["content"] == "", out["cards"]
    assert "enable a source" not in json.dumps(out, ensure_ascii=False), out
    assert not out["site-block"]["hidden"] and "visitors120" in out["site"]["content"], out["site"]
    assert "Site — Google Analytics 4" in out["health"]["content"], out["health"]


# --- what can be connected ---

def _offer(key="telegram", title="Telegram", **over) -> dict:
    return {"key": key, "title": title, "state": "off", "missing": None, "level": 1, "level_text": "easy",
            "via": "official API", "cost": "free", "gives": "Channel subscribers.", "needs": "keys",
            "guide": "https://github.com/example/repo/blob/main/docs/sources/telegram.md",
            "prompt": f"Connect {title} to my dashboard.", **over}


def _connect(*items, connected=0) -> dict:
    return {"connected": connected, "total": connected + len(items), "items": list(items)}


@needs_node
def test_first_visit_offers_sources_instead_of_an_empty_page():
    """Nothing is connected: the offers are the page; no period to switch, no empty health and no second hint."""
    out = _render_in_node(_page([], site=None, apify=None, health=[],
                                connect=_connect(_offer(), _offer("site", "Site", level=2, level_text="medium"))))
    assert out["errors"] == [] and out["statusLine"] is None, out
    assert not out["connect-top-block"]["hidden"] and out["connect-block"]["hidden"]
    assert out["connect-top-title"]["content"] == "Connect your first source" and out["cards"]["content"] == ""
    text = out["connect-top"]["content"]
    assert "Telegram●○○easyChannel subscribers.you need: keysofficial API · free" in text and "Site●●○medium" in text, text
    assert out["connect-top"]["links"][0] == {"href": _offer()["guide"], "text": "guide"}
    assert all(out[b]["hidden"] for b in ("cards", "period", "health-block", "summary", "posts-block")), out


@needs_node
def test_copy_button_takes_the_phrase_for_the_agent():
    out = _render_in_node(_page([], health=[], connect=_connect(_offer())), CLICK="copy for the agent", CLICK_IN="connect-top")
    assert out["errors"] == [] and out["copied"] == ["Connect Telegram to my dashboard."], out
    assert "copied" in out["connect-top"]["content"]


def _cards_page(n: int, *offers, connected=None, **over) -> dict:
    """n live cards and the offers; connected is the number of working sources (n by default)."""
    order = ["habr", "youtube", "threads", "linkedin"][:n]
    return _page(order, cards={p: dict(_card(), title=p.title()) for p in order},
                 connect=_connect(*offers, connected=n if connected is None else connected), **over)


OFFERS = (_offer(), _offer("site", "Site"), _offer("instagram", "Instagram"), _offer("linkedin", "LinkedIn"))


@needs_node
@pytest.mark.parametrize("cards, classes", [
    (1, ["card connect-card offer", "card connect-card offer from-wide"]),      # two columns hold one offer, three hold two
    (2, ["card connect-card offer from-wide"]),                                 # two columns are already full
    (3, []), (4, []),
])
def test_first_offers_fill_the_card_row_and_the_list_is_folded(cards, classes):
    out = _render_in_node(_cards_page(cards, *OFFERS))
    assert out["errors"] == [] and out["connect-top-block"]["hidden"], out
    row = [p for p in out["cards"]["panels"] if "connect-card" in p["cls"]]
    assert [p["cls"] for p in row] == classes and len(out["cards"]["panels"]) == cards + len(classes)
    assert not out["connect-block"]["hidden"] and out["connect"]["open"] == [False]
    assert "What else you can connect: 4 sources" in out["connect"]["content"]


@needs_node
def test_only_the_site_connected_gets_a_row_of_offers():
    out = _render_in_node(dict(_site_data(), order=[], health=[], connect=_connect(*OFFERS, connected=1)))
    assert out["errors"] == [] and out["connect-top-block"]["hidden"] and not out["site-block"]["hidden"], out
    assert [p["cls"].split("offer")[1] for p in out["cards"]["panels"]] == ["", " from-medium", " from-wide"]
    assert "enable a source" not in out["cards"]["content"] and not out["period"]["hidden"]


@needs_node
def test_hiding_cards_by_the_filter_keeps_the_offers_in_place():
    out = _render_in_node(_cards_page(1, *OFFERS), STORE=json.dumps({"hidden": ["habr"]}))
    assert out["errors"] == [] and "all cards are hidden by the filter" in out["cards"]["content"], out
    assert len([p for p in out["cards"]["panels"] if "offer" in p["cls"]]) == 2


@needs_node
def test_everything_connected_leaves_no_offers_and_old_data_json_too():
    for over in ({"connect": _connect(connected=8)}, {}, {"connect": {"error": "KeyError"}}, {"connect": {"items": [None, 7, {}]}}):
        out = _render_in_node(_page(["habr"], cards={"habr": dict(_card(), title="Habr")}, **over))
        assert out["errors"] == [] and out["connect-top-block"]["hidden"] and out["connect-block"]["hidden"], (over, out)


@needs_node
def test_unfinished_source_is_an_offer_not_a_card_of_dashes():
    """On in the config, no key file yet: what is missing is said in the offer; the card, the chip, the posts and
    the "excluding" line of the same source are not drawn."""
    left = _offer(state="unfinished", missing="missing in the secrets folder: telegram.json")
    data = _page(["telegram", "habr"], cards={"telegram": dict(_card(), setup="x"), "habr": dict(_card(), title="Habr")},
                 posts={"telegram": {"error": "no snapshot with posts"}, "habr": []},
                 overview={"audience": {"total": 10, "delta": {}, "skipped": {}, "skipped_total": ["telegram"]},
                           "content_weeks": {"weeks": [], "series": {}}},
                 connect=_connect(left, connected=1))
    out = _render_in_node(data)
    assert out["errors"] == [], out
    offer = out["cards"]["panels"][1]
    assert "⚠ set up is not finished: missing in the secrets folder: telegram.json" in offer["content"]
    assert offer["cls"] == "card connect-card unfinished offer" and len(out["cards"]["panels"]) == 2     # on any screen
    for part in ("chips", "posts", "summary"):
        assert "Telegram" not in out[part]["content"], (part, out[part]["content"])
    assert out["connect"]["open"] == [False]          # it already stands in the row
    # with many sources connected there is no offer in the row: the folded list opens by itself
    assert _render_in_node(dict(data, connect=_connect(left, connected=5)))["connect"]["open"] == [True]


# --- the real build: render.build on the fixture all -> data.json -> the page ---

MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def _day_label(d: str) -> str:
    """"2026-10-18" -> "18 Oct", like dayLabel of app.js on an English page."""
    return f"{int(d[8:10])} {MONTHS[int(d[5:7]) - 1]}"


@needs_node
def test_real_build_renders_without_errors(ctx_all):
    """Everything the render builds, the page draws without exceptions: the title from ui, buttons by the
    windows of the render, a card, a chip and a posts panel for every platform of order."""
    import render
    data = json.loads(json.dumps(render.build(ctx_all), ensure_ascii=False))
    out = _render_in_node(data)
    assert out["errors"] == [] and out["statusLine"] is None, out
    assert out["docTitle"] == data["ui"]["title"], out["docTitle"]
    assert out["period"]["content"] == "".join(f"{w} days" for w in data["ui"]["windows"]), out["period"]
    assert len(out["cards"]["panels"]) == len(data["order"]) == len(out["posts"]["panels"]), data["order"]
    assert len(out["chips"]["panels"]) == len(data["order"]), out["chips"]


@needs_node
def test_habr_card_and_posts_from_real_build(ctx_all):
    """Block -> data.json -> page: the Habr card with its account, "views" by default, the profile notes; the
    Habr publications are links in "Latest posts". The Habr snapshots come from its own fixture
    (data.publications): they are in the format the block reads."""
    import render
    shutil.copyfile(FIXTURES / "habr" / "habr.jsonl", ctx_all.data_dir / "habr.jsonl")
    data = json.loads(json.dumps(render.build(ctx_all), ensure_ascii=False))
    card = data["cards"]["habr"]
    out = _render_in_node(data)
    assert out["errors"] == [], out
    habr = _card_text(out, data["order"].index("habr"))
    assert habr.startswith("Habr" + card["handle"]), habr
    assert "followers" + card["views"]["label"] in habr, habr                 # the toggle, views mode
    assert card["notes"] and all(note in habr for note in card["notes"]), (card["notes"], habr)
    pulse = card.get("pulse")
    assert (pulse["label"] + ": " in habr) if pulse else ("pulse" not in habr), (pulse, habr)
    posts = [p for p in data["posts"]["habr"] if isinstance(p, dict)]
    assert posts, data["posts"]["habr"]
    links = {link["href"] for link in out["posts"]["links"]}
    assert {p["url"] for p in posts} <= links, links
    assert all((p["text"] or "post without text") in out["posts"]["content"] for p in posts), out["posts"]["content"]


@needs_node
def test_site_from_real_build_is_not_a_platform(ctx_all):
    """Block -> data.json -> page on the fixture all: tiles, chart, lists; the site is not among the chips,
    the cards, the shared chart or posting activity."""
    import render
    data = json.loads(json.dumps(render.build(ctx_all), ensure_ascii=False))
    site = data["site"]
    out = _render_in_node(data, HOVER_IN="site", HOVER="310")      # 310 = the right edge: the last day of the series
    assert out["errors"] == [] and out["statusLine"] is None, out
    assert not out["site-block"]["hidden"], out["site-block"]
    content = out["site"]["content"]
    assert content.startswith(site["host"] + "· data through " + _day_label(site["end"])), content
    assert all(k["label"] in content for k in site["kpi"]["7"]), content
    assert all(r["label"] in content for r in site["sources"]["7"]), content
    assert all(r["path"] in content for r in site["pages"]["7"] if r["path"] != "/"), content
    assert {"href": site["url"], "text": site["host"]} in out["site"]["links"], out["site"]["links"]
    hover = [l["text"] for l in out["hovered"][0]]
    assert hover[0] == _day_label(site["series"]["users"][-1][0]), hover
    assert hover[1].startswith("visitors: ") and hover[2].startswith("sessions: "), hover
    for section in ("chips", "cards", "followers", "summary"):
        assert "Site" not in out[section]["content"] and site["host"] not in out[section]["content"], section


# --- the "Site" section (Google Analytics 4): not a platform, follows the shared period toggle ---

def _css_section(marker: str) -> str:
    """The piece of style.css from the heading comment of a section to the next "/* ──"."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    start = css.index(marker)
    end = css.find("/* ──", start + len(marker))
    return css[start:end if end != -1 else len(css)]


def test_site_section_after_cards_before_followers():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert '<h2 id="site-title">Site</h2>' in html
    assert html.index('id="cards"') < html.index('id="site"') < html.index('<h2 id="followers-title">Followers, day by day</h2>')


def test_site_css_long_kpi_label_wraps_and_list_caption_keeps_margin():
    """A raw event name (with "_", up to 40 characters) wraps inside its tile instead of pushing it off the
    page; the margin of the list caption is not overridden by .caption, declared later in the file."""
    css = _css_section("/* ── site (Google Analytics 4)")
    assert re.search(r"^\.kpi \{[^}]*grid-template-columns: minmax\(0, 1fr\)", css, flags=re.M)
    assert re.search(r"^\.kpi \.label \{[^}]*overflow-wrap: anywhere", css, flags=re.M)
    assert re.search(r"^\.caption\.site-cap \{[^}]*margin: 0 0 8px", css, flags=re.M)


def _contrast(fg: str, bg: str) -> float:
    """The contrast of two "#rrggbb" colors by the WCAG 2.x formula."""
    def lum(h: str) -> float:
        c = [int(h[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        c = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in c]
        return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]
    hi, lo = sorted((lum(fg), lum(bg)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_text_colors_contrast_on_every_surface():
    """Every text color of the page on each of its backgrounds is at least 4.5:1 (WCAG 1.4.3, normal text):
    muted text also sits on --surface-2 (the pulse hint, the "no snapshot" badge). The body uses the same --bg."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    root = re.search(r":root \{(.*?)\}", css, flags=re.S).group(1)
    var = dict(re.findall(r"--([\w-]+): (#[0-9a-fA-F]{6});", root))
    assert re.search(r"^body \{[^}]*background: " + var["bg"], css, flags=re.M | re.I)
    for fg in ("text", "text-2", "muted", "up", "down", "site"):
        for bg in ("bg", "surface", "surface-2"):
            assert _contrast(var[fg], var[bg]) >= 4.5, (fg, bg, round(_contrast(var[fg], var[bg]), 2))


def test_site_color_matches_css_and_is_not_a_platform_color():
    """The site color is one in app.js and style.css (--site) and equals no platform color."""
    import render
    from socialdash.config import PLATFORMS
    js = (WEB / "app.js").read_text(encoding="utf-8")
    css = (WEB / "style.css").read_text(encoding="utf-8")
    site, sessions = re.search(r'const SITE = "(#[0-9a-f]{6})", SITE_SESSIONS = "(#[0-9a-f]{6})";', js).groups()
    assert f"--site: {site};" in css
    assert not {site, sessions} & set(render.COLORS.values())
    assert "site" not in PLATFORMS and "site" not in render.COLORS


def _k(key, label, value, prev=None, change=None, unit="count", hint=None) -> dict:
    return {"key": key, "label": label, "unit": unit, "value": value, "prev": prev, "change": change, "hint": hint}


def _site_data(**over) -> dict:
    """A data.json with one "Site" section; numbers < 1000: the group separator depends on ICU."""
    days = [f"2026-10-{d:02d}" for d in range(1, 20)]
    site = {"title": "Site", "host": "example.com", "url": "https://example.com/", "end": "2026-10-19",
            "kpi": {"7": [_k("users", "visitors", 120, 100, 0.2),
                          _k("sessions", "sessions", 640, 30, 20.289),
                          _k("engagement", "engagement", 0.6234, 0.6574, -0.034, "share", "108 of 180 sessions"),
                          _k("page_views", "page views", 400, 457, -0.125),
                          _k("event:sign_up", "sign-ups", 12, 0, None)],
                    "30": [_k("users", "visitors", 420, 0, None),
                           _k("engagement", "engagement", 0.55, None, None, "share")],
                    "90": [_k("users", "visitors", 900, 600, 0.5),
                           _k("engagement", "engagement", 0.58, 0.5, 0.08, "share")]},
            "series": {"users": [[d, 10 + i] for i, d in enumerate(days)],
                       "sessions": [[d, None if i == 5 else 14 + i] for i, d in enumerate(days)]},
            "sources": {"7": [{"label": "example.org / referral", "sessions": 40, "share": 0.2222},
                              {"label": "search.example / organic", "sessions": 1, "share": 0.004}],
                        "30": [{"label": "(direct) / (none)", "sessions": 260, "share": 0.4062}],
                        "90": [{"label": "(direct) / (none)", "sessions": 700, "share": 0.5}]},
            "pages": {"7": [{"path": "/example-page/", "url": "https://example.com/example-page/", "views": 80, "users": 40},
                            {"path": "//evil.example/x", "url": None, "views": 3, "users": 1},
                            {"path": "/x", "url": "javascript:alert(1)", "views": 2, "users": 1},
                            {"path": "/y", "url": "http://example.com/y", "views": 1, "users": None}],
                      "30": [], "90": []},
            "captured_at": "2026-10-19T17:46:00+00:00", "notes": []}
    site.update(over)
    return {"generated_at": "2026-10-20T00:00:00+00:00", "today": "2026-10-20", "order": ["telegram"], "site": site}


@needs_node
def test_site_kpi_tiles_change_formats():
    """A count gets % vs the previous window, growth of 10 times or more a multiple; a share is in percent and its
    change in "pp"; an unknown or zero prev gives "—". "vs the previous N days" is one caption under the tiles
    (in a narrow tile the phrase broke apart), the previous window is in the tooltip of the change line."""
    out = _render_in_node(_site_data())
    assert out["errors"] == [] and out["statusLine"] is None, out
    assert not out["site-block"]["hidden"], out["site-block"]
    content = out["site"]["content"]
    assert "example.com· data through 19 Oct· updated" in content, content
    assert "visitors120+20%sessions64021 times more" in content, content
    assert "engagement62%-3 pp108 of 180 sessions" in content, content
    assert "page views400-13%" in content, content
    assert ("sign-ups12—last 7 days through 19 Oct · change vs the previous 7 days, in percentage points "
            "for engagement") in content, content
    assert content.count("vs the previous") == 1, content
    titles = out["site"]["attrTitles"]
    assert ("previous 7 days: 100" in titles and "previous 7 days: 66%" in titles
            and "previous 7 days: 0" in titles), titles
    month = _render_in_node(_site_data(), STORE=json.dumps({"period": "30"}))["site"]["content"]
    assert ("visitors420—engagement55%—last 30 days through 19 Oct · change vs the previous 30 days"
            in month), month
    assert "sessions640" not in month, month
    quarter = _render_in_node(_site_data(), STORE=json.dumps({"period": "90"}))["site"]["content"]
    assert ("visitors900+50%engagement58%+8 pplast 90 days through 19 Oct · change vs the previous "
            "90 days") in quarter, quarter


@needs_node
def test_site_lists_and_chart():
    """The lists follow the period: a source is sessions · share (under 1% is "<1%"), a page is its path as a
    link, https from the render only; an empty list for the period is "nothing for the period". The chart has
    two lines with a legend and hover, over the chosen window through the last day of the series; a series
    shorter than the window: the caption says for how many days there is data."""
    out = _render_in_node(_site_data(), HOVER_IN="site", HOVER="310")
    assert out["errors"] == [], out
    content = out["site"]["content"]
    assert ("Traffic sourcessessions · share of all sessions, last 7 daysexample.org / referral40 · 22%"
            "search.example / organic1 · <1%") in content, content
    assert ("Top pagesviews · visitors, last 7 days/example-page/80 · 40//evil.example/x3 · 1"
            "/x2 · 1/y1 · —") in content, content
    assert out["site"]["links"] == [{"href": "https://example.com/", "text": "example.com"},
                                    {"href": "https://example.com/example-page/", "text": "/example-page/"}], out["site"]["links"]
    assert "visitorssessions7 days through 19 Oct · daily visitors" in content, content
    assert [l["text"] for l in out["hovered"][0]] == ["19 Oct", "visitors: 28", "sessions: 32"], out["hovered"]
    axis = _axis_dates(_render_in_node(_site_data())["site"]["text"])
    assert axis == ["13 Oct", "16 Oct", "19 Oct"], axis   # the window edges and the middle; without hover, the axis labels only
    month = _render_in_node(_site_data(), STORE=json.dumps({"period": "30"}))["site"]["content"]
    assert "(direct) / (none)260 · 41%" in month and "Top pagesnothing for the period" in month, month
    assert "30 days through 19 Oct (data for 19 of 30 days) · daily visitors" in month, month


@needs_node
def test_site_window_before_first_day_is_dash_with_hint_and_gap_on_line():
    """A GA4 property younger than the window 90: the tiles of the window are "—", not "no data" without a
    reason; the block hint is the same for every tile, so it is one line under the tiles and the reason for the
    empty lists of the window (not "no traffic sources received"). The days before the first data day (null)
    are a gap on the chart, not zeros: the caption says for how many days there is data, and a hover at the
    axis start shows the first data day. The window 7 of the same snapshot is as usual."""
    hint = "GA4 data starts 1 Oct, the window is longer"
    kpi = dict(_site_data()["site"]["kpi"])
    kpi["90"] = [_k("users", "visitors", None, hint=hint), _k("engagement", "engagement", None, unit="share", hint=hint)]
    days = _days_back(90, "2026-10-19")
    rows = lambda v: [[d, None if d < "2026-10-01" else v] for d in days]
    base = _site_data()["site"]
    data = _site_data(kpi=kpi, series={"users": rows(10), "sessions": rows(12)},
                      sources=dict(base["sources"], **{"90": None}), pages=dict(base["pages"], **{"90": None}))
    out = _render_in_node(data, STORE=json.dumps({"period": "90"}), HOVER_IN="site", HOVER="40")
    assert out["errors"] == [], out
    content = out["site"]["content"]
    assert f"visitors——engagement——{hint}last 90 days through 19 Oct" in content, content
    assert f"Traffic sourcesno data: {hint}" in content and f"Top pagesno data: {hint}" in content, content
    assert content.count(hint) == 3 and "no data: no totals" not in content and "received" not in content, content
    assert "90 days through 19 Oct (data for 19 of 90 days)" in content, content
    assert [l["text"] for l in out["hovered"][0]] == ["1 Oct", "visitors: 10", "sessions: 12"], out["hovered"]
    week = _render_in_node(data)["site"]["content"]
    assert "engagement62%-3 pp108 of 180 sessions" in week and hint not in week, week


@needs_node
@pytest.mark.parametrize("site, expected", [
    ({"error": "no ga4 snapshot"}, "no data: no ga4 snapshot"),
    (["oops"], "no data: the section is broken"),
    ("junk", "no data: the section is broken"),
])
def test_site_error_tile(site, expected):
    data = dict(_site_data(), site=site)
    out = _render_in_node(data)
    assert out["errors"] == [] and out["statusLine"] is None, out
    assert out["site"]["content"] == expected and not out["site-block"]["hidden"], out["site"]


@needs_node
def test_site_missing_or_broken_parts_do_not_break_section():
    """No windows (every number null), the sources did not arrive, the series and the pages are junk, the notes
    hold junk: every part says "no data" in its place, the header and the notes are drawn, the page is whole."""
    kpi = {"7": [_k("users", "visitors", None), _k("engagement", "engagement", None, unit="share")],
           "30": None, "90": None}
    data = _site_data(kpi=kpi, series="oops", sources={"7": None, "30": None, "90": None}, pages={"7": [None, "x", 5]},
                      end=None, notes=["the latest snapshot lacks: sources", 5, None])
    out = _render_in_node(data)
    assert out["errors"] == [] and out["statusLine"] is None, out
    content = out["site"]["content"]
    for part in ("example.com· data through —", "no data: no totals for the last 7 days in the snapshots",
                 "Visitors and sessions by dayno data: no daily series in data.json",
                 "Traffic sourcesno data: no traffic sources received", "Top pagesno data: the list is broken",
                 "the latest snapshot lacks: sources"):
        assert part in content, (part, content)
    month = _render_in_node(data, STORE=json.dumps({"period": "30"}))
    assert (month["errors"] == []
            and "no data: no totals for the last 30 days in the snapshots" in month["site"]["content"]), month
    empty = _render_in_node(_site_data(series={"users": [], "sessions": []}))
    assert empty["errors"] == [] and "no points in the last 7 days" in empty["site"]["content"], empty


@needs_node
def test_cached_old_index_without_site_box_still_renders():
    """The browser keeps an old index.html (without #site) with a new app.js: the other sections are drawn."""
    data = dict(_site_data(), health={"error": "check"})
    out = _render_in_node(data, DROP_ID="site")
    assert out["errors"] == [] and out["statusLine"] is None and "site" not in out, out
    assert "no data: check" in out["health"]["content"]


# --- the Apify limit: the spending of the LinkedIn collector ---

APIFY_TOKEN = {"key": "main", "title": "Apify", "used_usd": 0.4449, "limit_usd": 5, "share": 0.089,
               "resets_on": "2026-11-27", "warn": None}
APIFY = {"accounts": [APIFY_TOKEN], "captured_at": "2026-10-19T11:30:12+00:00"}


def _apify_page(apify, **flags) -> dict:
    return _render_in_node({"generated_at": "2026-10-20T00:00:00+00:00", "today": "2026-10-20", "order": [],
                            "apify": apify}, **flags)


@needs_node
def test_apify_shows_spent_limit_share_and_reset():
    """Spent, limit, share, reset date, and nothing else: the page has no spending forecast, even if a
    forecast_usd field came in data.json from an old render."""
    out = _apify_page({**APIFY, "accounts": [{**APIFY_TOKEN, "forecast_usd": 3.5}]})
    text = out["apify"]["content"]
    assert out["errors"] == [] and not out["apify-block"]["hidden"], out
    assert text.startswith("Apify$0.44of $59%resets 27 Nov"), text
    assert text.count("snapshot ") == 1 and "⚠" not in text and "pace" not in text, text
    assert "$3.50" not in text and "forecast" not in text, text


@needs_node
def test_apify_reset_in_another_year_shows_year():
    out = _apify_page({**APIFY, "accounts": [{**APIFY_TOKEN, "resets_on": "2027-01-05"}]})
    assert out["errors"] == [] and "resets 5 Jan 2027" in out["apify"]["content"], out["apify"]


@needs_node
def test_apify_warning_is_text_with_icon_and_money_has_two_digits():
    warn = {**APIFY_TOKEN, "used_usd": 2.4, "warn": "over 80% of the limit spent"}
    out = _apify_page({**APIFY, "accounts": [warn]})
    assert out["errors"] == [] and "⚠ over 80% of the limit spent" in out["apify"]["content"]
    assert "$2.40" in out["apify"]["content"]


@needs_node
def test_apify_without_reset_keeps_the_rest():
    out = _apify_page({**APIFY, "accounts": [{**APIFY_TOKEN, "resets_on": None}]})
    text = out["apify"]["content"]
    assert out["errors"] == [] and "$0.44" in text and "resets" not in text


@needs_node
def test_apify_failed_token_is_no_data():
    failed = {"key": "main", "title": "Apify", "error": "the latest snapshot did not read the token"}
    out = _apify_page({**APIFY, "accounts": [failed]})
    assert out["errors"] == [] and "Apifyno data: the latest snapshot did not read the token" in out["apify"]["content"]


@needs_node
@pytest.mark.parametrize("apify, text", [({"error": "no apify snapshot"}, "no data: no apify snapshot"),
                                         ("junk", "no data: the section is broken"),
                                         ({"accounts": []}, "no data: the section is broken"),
                                         ({"accounts": ["junk", None]}, "no data: the section is broken")])
def test_apify_error_tile(apify, text):
    out = _apify_page(apify)
    assert out["errors"] == [] and out["apify"]["content"] == text and not out["apify-block"]["hidden"], out["apify"]


@needs_node
def test_apify_survives_old_index_html_without_container():
    assert _apify_page(APIFY, DROP_ID="apify")["errors"] == []


def test_apify_container_stands_before_health():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert '<div id="apify"></div>' in html and html.index('id="apify"') < html.index('id="health"')


# --- the page language: ui.language with its catalog in ui.strings and ui.plurals ---
#
# The Russian page: these tests pass a small Russian catalog in data.json (the entries the checks need,
# verbatim from locales/ru.json) and check the Russian texts. Numbers and dates follow the language: "1 234,56", "−3", "19.10", "−13 %".

RU_STRINGS = {
    "Site": "Сайт", "Followers, day by day": "Подписчики, день ко дню", "Platform charts": "Графики площадок",
    "Latest posts": "Последние посты", "Apify limit": "Лимит Apify", "Source health": "Здоровье источников",
    "Period": "Период", "Card filter": "Карточки", "Summary": "Сводка", "Cards": "Карточки",
    "Chart mode": "Режим графика", "daily growth": "прирост за день", "7-day growth": "прирост за 7 дней",
    "cumulative": "накопленный", "total": "всего", "Updated {ago}": "Обновлено {ago}",
    "updated {ago}": "обновлено {ago}", "snapshot {ago}": "снимок {ago}", "just now": "только что",
    "{n} min ago": "{n} мин назад", "{n} h ago": "{n} ч назад",
    "followers": "подписчики", "subscribers": "подписчики", "yesterday": "вчера", "today": "сегодня",
    "day before": "сутками раньше", "last day": "за сутки", "no data for the period": "нет данных за период",
    "What to show: {name}": "Что показывать: {name}", "no data: {reason}": "нет данных: {reason}",
    "{n}K": "{n} тыс.", "no post yet today": "сегодня поста ещё нет", "Instagram stories": "сторис Instagram",
    "Posting activity · {weeks}": "Выход контента · {weeks}", "this week": "эта неделя",
    "({known} of {total} weeks)": "({known} из {total} нед.)", "excluding {names}": "без: {names}",
    "(in progress, day {day} of 7)": "(идёт, день {day} из 7)",
    "ISO weeks Mon–Sun, local days ({tz}); \"—\" means the source is unknown, not zero":
        "ISO-недели пн–вс по своим суткам ({tz}); «—» — источник неизвестен, это не ноль",
    "data through {day}": "данные по {day}", "more": "больше", "{value} pp": "{value} п.п.",
    "Traffic sources": "Откуда пришли", "Top pages": "Популярные страницы",
    "visitors": "посетители", "sessions": "сессии",
    "daily visitors are unique per day; the tile counts unique visitors over the whole window, not a sum of days":
        "посетители дня — уникальные за сутки; в плитке — уникальные за всё окно, это не сумма дней",
    "of {limit}": "из {limit}", "resets {day}": "сброс {day}", "ok": "в норме", "stale": "устарело",
    "threshold {n} h": "порог {n} ч", "token expired": "токен истёк", "partial: {parts}": "частично: {parts}",
    "no platforms or custom metrics: enable a source in config.toml":
        "ни одной площадки и своей метрики: включите источник в config.toml",
    "no source is enabled": "ни один источник не включён", "the section is broken": "раздел пришёл битым",
    "My dashboard": "Мой дашборд", "Habr": "Хабр",
}
RU_PLURALS = {
    "{n} day": ["{n} день", "{n} дня", "{n} дней"],
    "{n} time": ["в {n} раз", "в {n} раза", "в {n} раз"],
    "last {n} day": ["за {n} день", "за {n} дня", "за {n} дней"],
    "in the last {n} day": ["за {n} день", "за {n} дня", "за {n} дней"],
    "{what}, last {n} day": ["{what} за {n} день", "{what} за {n} дня", "{what} за {n} дней"],
    "no points in the last {n} day": ["нет точек за {n} день", "нет точек за {n} дня", "нет точек за {n} дней"],
    "({known} of {n} day)": ["({known} из {n} дн.)", "({known} из {n} дн.)", "({known} из {n} дн.)"],
    "{week} in progress: pale bar, total for {n} day of 7": ["{week} ещё идёт — бледный столбик, сумма за {n} день из 7",
                                                            "{week} ещё идёт — бледный столбик, сумма за {n} дня из 7",
                                                            "{week} ещё идёт — бледный столбик, сумма за {n} дней из 7"],
    "last {n} week": ["{n} последняя неделя", "{n} последние недели", "{n} последних недель"],
    "more than the previous {n} day": ["больше, чем за прошлые {n} день", "больше, чем за прошлые {n} дня",
                                       "больше, чем за прошлые {n} дней"],
    "vs previous {n} day": ["к прошлым {n} дню", "к прошлым {n} дням", "к прошлым {n} дням"],
    "{n} day in a row with a post": ["{n} день подряд с постом", "{n} дня подряд с постом", "{n} дней подряд с постом"],
    "{n} day without a post": ["{n} день без поста", "{n} дня без поста", "{n} дней без поста"],
    "previous {n} day: {value}": ["прошлые {n} день: {value}", "прошлые {n} дня: {value}", "прошлые {n} дней: {value}"],
    "last {n} day through {day} · change vs the previous {n} day, in percentage points for engagement": [
        "за {n} день по {day} · изменение — к таким же прошлым {n} дню, у вовлечённости — в процентных пунктах",
        "за {n} дня по {day} · изменение — к таким же прошлым {n} дням, у вовлечённости — в процентных пунктах",
        "за {n} дней по {day} · изменение — к таким же прошлым {n} дням, у вовлечённости — в процентных пунктах"],
    "{n} day through {day}": ["{n} день по {day}", "{n} дня по {day}", "{n} дней по {day}"],
    "sessions · share of all sessions, last {n} day": ["сессии · доля всех сессий за {n} день",
                                                       "сессии · доля всех сессий за {n} дня",
                                                       "сессии · доля всех сессий за {n} дней"],
    "token: {n} day": ["токен: {n} дн.", "токен: {n} дн.", "токен: {n} дн."],
}


def _ru(data: dict, **ui) -> dict:
    """data with the page in Russian: ui.language "ru" and the test catalog; ui overrides fields of ui."""
    data = json.loads(json.dumps(data))
    data["ui"] = dict(data.get("ui") or UI, language="ru", strings=RU_STRINGS, plurals=RU_PLURALS, **ui)
    return data


def test_russian_catalog_of_these_tests_matches_locales():
    """The catalog of these tests is a copy: every entry that locales/ru.json already holds says the same."""
    real = json.loads((ROOT / "locales" / "ru.json").read_text(encoding="utf-8"))
    differ = {k: v for k, v in RU_STRINGS.items() if k in real["strings"] and real["strings"][k] != v}
    differ.update({k: v for k, v in RU_PLURALS.items() if k in real["plurals"] and real["plurals"][k] != v})
    assert differ == {}


@needs_node
@pytest.mark.parametrize("language, texts, labels, lang", [
    ("en", ["Site", "Followers, day by day", "Platform charts", "Latest posts", "Apify limit", "Source health"],
     ["Period", "Card filter", "Summary", "Cards", "Chart mode"], "en"),
    ("ru", ["Сайт", "Подписчики, день ко дню", "Графики площадок", "Последние посты", "Лимит Apify",
            "Здоровье источников"], ["Период", "Карточки", "Сводка", "Карточки", "Режим графика"], "ru"),
])
def test_static_texts_follow_the_language(language, texts, labels, lang):
    """Once data.json arrives, the page takes its language: <html lang>, the headings and the labels of
    index.html, the header line and the period and mode buttons."""
    data = _page(["telegram"], cards={"telegram": _card()})
    data = _ru(data) if language == "ru" else data
    out = _render_in_node(data, NOW="2026-10-20T00:10:00+00:00", STORE=json.dumps({"period": "90"}))
    assert out["errors"] == [] and out["lang"] == lang, out
    ids = ("site-title", "followers-title", "charts-title", "posts-title", "apify-title", "health-title")
    assert [out[i]["content"] for i in ids] == texts, [out[i]["content"] for i in ids]
    assert [out[i]["ariaLabels"][0] for i in ("period", "chips", "summary", "cards", "mode")] == labels
    period, mode, updated = out["period"]["content"], out["mode"]["content"], out["updated"]["content"]
    if language == "ru":
        assert period == "7 дней30 дней90 дней" and updated == "Обновлено 10 мин назад", (period, updated)
        assert mode == "прирост за 7 днейнакопленныйвсего" and out["mode"]["pressed"] == ["прирост за 7 дней"], mode
    else:
        assert period == "7 days30 days90 days" and updated == "Updated 10 min ago", (period, updated)
        assert mode == "7-day growthcumulativetotal" and out["mode"]["pressed"] == ["7-day growth"], mode


@needs_node
def test_russian_cards_text():
    """The Russian page: card texts and the view labels from the data."""
    data = _modes_data()
    for card in data["cards"].values():
        if card.get("views"):
            card["views"]["label"] = {"views": "просмотры", "reach": "охват"}[card["views"]["label"]]
    out = _render_in_node(_ru(data))
    assert out["errors"] == [] and out["lang"] == "ru", out
    threads, telegram, instagram, youtube, linkedin = (_card_text(out, i) for i in range(5))
    assert "Threads@example_userподписчикипросмотры640+35 % к прошлым 7 дням" in threads, threads
    assert "просмотры за 7 дней" in threads and "18.10 300" in threads and "вчера 340" in threads, threads
    assert "подписчикипросмотры818+7 за 7 днейвчера +1сегодня +1нет точек за 7 днейза 7 днейнет данных за период" \
        in telegram, telegram
    assert telegram.endswith("обновлено только что"), telegram
    assert "подписчикиохват640" in instagram and "0 % к прошлым 7 дням" in instagram, instagram
    assert "— к прошлым 7 дням" in youtube and "15.10 20" in youtube and "16.10 30" in youtube, youtube
    assert "812+7 за 7 дней" in linkedin, linkedin
    assert "Что показывать: Threads" in out["cards"]["ariaLabels"], out["cards"]["ariaLabels"]


@needs_node
@pytest.mark.parametrize("change, shown", [
    (20.289, "в 21 раз больше, чем за прошлые 7 дней"),
    (542.1667, "в 543 раза больше, чем за прошлые 7 дней"),
    (-0.125, "−13 % к прошлым 7 дням"),
])
def test_russian_change_text(change, shown):
    out = _render_in_node(_ru(_modes_data(threads=dict(_card(), title="Threads", audience=204,
                                                       views=_views(label="просмотры", change7=change)))))
    assert out["errors"] == [], out
    assert "640" + shown in _card_text(out, 0), _card_text(out, 0)


@needs_node
def test_russian_numbers_dates_and_minus():
    """Russian numbers and dates: the typographic minus U+2212 on the axis and in the hover label,
    "19.10" dates, a decimal comma and a no-break space between thousands, "10 тыс." fitting the left margin."""
    dates = [f"2026-10-{d}" for d in range(13, 21)]
    data = {"generated_at": "2026-10-20T00:00:00+00:00", "today": "2026-10-20", "order": ["telegram"],
            "charts": {"followers_daily": {"telegram": [[d, v] for d, v in zip(dates, [100] * 6 + [97, 99])]}}}
    out = _render_in_node(_ru(data), HOVER_IN="followers", HOVER="265")
    ticks = out["followers"]["text"]
    assert out["errors"] == [] and "−4" in ticks and "−2" in ticks, ticks
    assert not any(t.startswith("-") for t in ticks), ticks
    assert [l["text"] for l in out["hovered"][0]] == ["19.10", "Telegram: −3"], out["hovered"]
    money = _metric_card(audience=4.85, audience_label="рейтинг", delta={"7": 1234.56, "30": -0.25, "90": None},
                         yesterday=46.9, today=-2)
    text = _card_text(_render_in_node(_ru(_metric_page(money))), 1)
    assert re.search(r"4,85рейтинг\+1\s?234,56 за 7 днейвчера \+46,9сегодня −2", text), text
    noisy = 0.034 - 0.03
    share = _metric_card(audience=0.034, audience_label="доля", delta={"7": noisy, "30": None, "90": None},
                         yesterday=-0.003, today=1e-25)
    text = _card_text(_render_in_node(_ru(_metric_page(share))), 1)
    assert "0,034доля+0,004 за 7 днейвчера −0,003сегодня 0нет точек" in text, text
    rows = [{"week": "2026-W42", "posts": 3, "views": 9000}, {"week": "2026-W43", "posts": 1, "views": 4000}]
    out = _render_in_node(_ru(_page(["threads"], charts={"threads_weekly": rows})))
    labels = [t for t in out["charts"]["textAt"] if t["anchor"] == "end" and re.fullmatch(r"[\d\s]+( тыс\.)?", t["text"])]
    assert "10 тыс." in [t["text"] for t in labels], labels
    assert all(t["x"] >= 6 * len(t["text"]) for t in labels), labels


@needs_node
def test_russian_plural_forms():
    """The Russian forms for one, few and many: the streak, posting activity, the week in progress, the cover
    of a 7-day span with its "23.07–28.07" range, the token days."""
    cards = {"threads": dict(_card(), title="Threads", handle="@a", streak=5, days_since_post=0),
             "telegram": dict(_card(), handle="@b", streak=3, days_since_post=1),
             "youtube": dict(_card(), title="YouTube", handle="@c", streak=0, days_since_post=4),
             "linkedin": dict(_card(), title="LinkedIn", handle="@d", streak=0, days_since_post=21),
             "instagram": dict(_card(), title="Instagram", handle="@e", streak=1, days_since_post=0)}
    data = {"generated_at": "2026-10-20T05:00:00+00:00", "today": "2026-10-20",
            "order": ["threads", "telegram", "youtube", "linkedin", "instagram"], "cards": cards}
    out = _render_in_node(_ru(data))
    titles = out["cards"]["attrTitles"]
    assert out["errors"] == [] and "5 дней подряд с постом" in titles and "1 день подряд с постом" in titles, titles
    assert "3 дня подряд с постом · сегодня поста ещё нет" in titles, titles
    assert "YouTube@c4 дня без поста" in _card_text(out, 2) and "21 день без поста" in _card_text(out, 3), out["cards"]
    summary = _render_in_node(_ru(_content_page()), STORE=json.dumps({"period": "90"}))["summary"]["content"]
    assert ("Выход контента · 13 последних недель13Telegram 13Instagram — (8 из 13 нед.)"
            "сторис Instagram — (10 из 13 нед.)без: Instagram") in summary, summary
    month = _render_in_node(_ru(_content_page()), STORE=json.dumps({"period": "30"}))["summary"]["content"]
    assert "Выход контента · 4 последние недели12Telegram 4Instagram 8сторис Instagram 4" in month, month
    for today, weeks, tip, total in (("2026-10-20", ["2026-W42", "2026-W43"], "W43 (идёт, день 2 из 7)", "2 дня"),
                                     ("2026-12-14", ["2026-W50", "2026-W51"], "W51 (идёт, день 1 из 7)", "1 день"),
                                     ("2027-01-01", ["2026-W52", "2026-W53"], "W53 (идёт, день 5 из 7)", "5 дней")):
        week = _render_in_node(_ru(_page(["telegram"], today=today,
                                         overview={"content_weeks": {"weeks": weeks, "series": {"telegram": [4, 1]}}})))
        assert tip + ": Telegram 1" in week["charts"]["titles"], week["charts"]["titles"]
        assert (f"{tip.split()[0]} ещё идёт — бледный столбик, сумма за {total} из 7"
                in week["charts"]["content"]), week["charts"]["content"]
        assert "Выход контента · эта неделя" in week["summary"]["content"], week["summary"]["content"]
    days = _days_back(91)
    telegram = [[d, 500 + i] for i, d in enumerate(days) if d != "2026-10-18"]
    gaps = _page(["telegram"], charts={"followers_daily": {"telegram": telegram}})
    hover = _render_in_node(_ru(gaps), STORE=json.dumps({"period": "90"}), HOVER_IN="followers", HOVER="310")
    assert [l["text"] for l in hover["hovered"][0]] == ["14.10–20.10", "Telegram: 5 (5 из 7 дн.)"], hover["hovered"]
    for left in (1, 5):
        health = _render_in_node(_ru(_page([], health=[_health_row(token_days_left=left)])), NOW="2026-10-20T10:00:00+00:00")
        assert health["health"]["content"].endswith(f" · токен: {left} дн."), health["health"]["content"]


@needs_node
def test_russian_site_and_apify_text():
    """The Russian "Site" and Apify sections: percent with a space, "п.п.", "в 21 раз", the caption under the
    tiles, the lists and the chart caption; dollars with a decimal comma, reset dates with the year."""
    site = _site_data()
    labels = {"visitors": "посетители", "sessions": "сессии", "engagement": "вовлечённость",
              "page views": "просмотры страниц", "sign-ups": "регистрации"}
    for tiles in site["site"]["kpi"].values():
        for k in tiles:
            k["label"] = labels[k["label"]]
            k["hint"] = "108 из 180 сессий" if k["hint"] else None
    out = _render_in_node(_ru(site), HOVER_IN="site", HOVER="310")
    content = out["site"]["content"]
    assert out["errors"] == [] and "example.com· данные по 19.10· обновлено" in content, content
    assert "посетители120+20 %сессии640в 21 раз больше" in content, content
    assert "вовлечённость62 %−3 п.п.108 из 180 сессий" in content and "просмотры страниц400−13 %" in content, content
    assert ("регистрации12—за 7 дней по 19.10 · изменение — к таким же прошлым 7 дням, у вовлечённости — "
            "в процентных пунктах") in content, content
    assert "прошлые 7 дней: 66 %" in out["site"]["attrTitles"], out["site"]["attrTitles"]
    assert ("Откуда пришлисессии · доля всех сессий за 7 днейexample.org / referral40 · 22 %"
            "search.example / organic1 · <1 %") in content, content
    assert "Популярные страницы" in content and "посетителисессии7 дней по 19.10 · посетители дня" in content, content
    assert [l["text"] for l in out["hovered"][0]] == ["19.10", "посетители: 28", "сессии: 32"], out["hovered"]
    page = lambda apify: _render_in_node(_ru({"generated_at": "2026-10-20T00:00:00+00:00", "today": "2026-10-20",
                                              "order": [], "apify": apify}))["apify"]["content"]
    assert page(APIFY).startswith("Apify$0,44из $59 %сброс 27.11"), page(APIFY)
    assert "сброс 05.01.2027" in page({**APIFY, "accounts": [{**APIFY_TOKEN, "resets_on": "2027-01-05"}]})
    assert "$2,40" in page({**APIFY, "accounts": [{**APIFY_TOKEN, "used_usd": 2.4}]})
    assert page("junk") == "нет данных: раздел пришёл битым"


@needs_node
def test_russian_health_posts_and_captions():
    """The Russian health rows, post dates, week captions and the empty page."""
    row = _health_row(title="Telegram — подписчики", token_days_left=-3, partial={"stories": "мало зрителей"})
    fresh = _render_in_node(_ru(_page([], health=[row])), NOW="2026-10-20T10:00:00+00:00")
    content = fresh["health"]["content"]
    assert fresh["errors"] == [] and content.startswith("в нормеTelegram — подписчикиснимок 24 ч назад"), content
    assert " · порог 26 ч · токен истёк" in content and content.endswith("частично: stories — мало зрителей"), content
    later = _render_in_node(_ru(_page([], health=[row])), NOW="2026-10-20T10:00:00+00:00", TICK_AT="2026-10-20T12:00:00+00:00")
    assert later["health"]["content"].startswith("устарелоTelegram — подписчикиснимок 26 ч назад"), later["health"]
    post = dict(_post(), metrics=[{"label": "просмотры", "value": 640}])
    for offset, shown, tz in ((7, "16.10 10:00", "UTC+7"), (-5, "15.10 22:00", "UTC−5")):
        data = _ru(_page(["telegram"], cards={"telegram": _card()}, posts={"telegram": [post]},
                         overview={"content_weeks": {"weeks": ["2026-W42"], "series": {"telegram": [1]}}}),
                   utc_offset_hours=offset)
        out = _render_in_node(data)
        assert shown + " · просмотры 640" in out["posts"]["content"], out["posts"]["content"]
        assert f"ISO-недели пн–вс по своим суткам ({tz}); «—» — источник неизвестен" in out["charts"]["content"], out["charts"]
    empty = _render_in_node(_ru(_page([], site=None, apify=None, health=[])))
    assert empty["cards"]["content"] == "ни одной площадки и своей метрики: включите источник в config.toml", empty
    assert empty["health"]["content"] == "ни один источник не включён", empty["health"]


@needs_node
def test_page_catalog_falls_back_to_english():
    """Like socialdash/i18n.py: a key without a translation, a translation that lacks a value of its key and plural
    forms of the wrong count give the English text; a language without its own rule and formats uses the
    English ones; junk in ui.language, ui.strings or ui.plurals keeps the page in English."""
    data = _page(["telegram"], cards={"telegram": _card()}, site={"error": "no ga4 snapshot"})
    partial = _ru(data)
    partial["ui"]["strings"] = {"no data: {reason}": "нет данных: {why}", "Site": "Сайт"}
    partial["ui"]["plurals"] = {"{n} day": ["{n} день", "{n} дня"]}
    out = _render_in_node(partial)
    assert out["errors"] == [] and out["lang"] == "ru", out
    assert out["site-title"]["content"] == "Сайт" and out["site"]["content"] == "no data: no ga4 snapshot", out["site"]
    assert out["period"]["content"] == "7 days30 days90 days", out["period"]
    assert out["followers-title"]["content"] == "Followers, day by day", out["followers-title"]
    other = json.loads(json.dumps(data))
    other["ui"] = dict(UI, language="xx", strings={"Source health": "Santé des sources"},
                       plurals={"{n} day": ["{n} jour", "{n} jours"], "last {n} day": ["x"]})
    other["cards"]["telegram"]["audience"] = 17081
    out = _render_in_node(other)
    assert out["errors"] == [] and out["lang"] == "xx", out
    assert out["health-title"]["content"] == "Santé des sources", out["health-title"]
    assert out["period"]["content"] == "7 jours30 jours90 jours", out["period"]          # the English rule
    text = _card_text(out, 0)
    assert "17,081+7 in the last 7 days" in text, text                                  # English formats
    assert "no points in the last 7 dayslast 7 daysno data" in text, text               # ["x"]: a wrong count
    for junk in ({"language": "../ru", "strings": RU_STRINGS, "plurals": RU_PLURALS},
                 {"language": "ru", "strings": ["Сайт"], "plurals": "день"},
                 {"language": 5, "strings": None, "plurals": None}):
        out = _render_in_node(dict(data, ui=dict(UI, **junk)))
        assert out["errors"] == [] and out["site-title"]["content"] == "Site", (junk, out["site-title"])
        assert out["period"]["content"] == "7 days30 days90 days", (junk, out["period"])
        assert out["lang"] == ("ru" if junk["language"] == "ru" else "en"), (junk, out["lang"])
