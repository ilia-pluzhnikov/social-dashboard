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
        s = f.read_text(encoding="utf-8").replace("http://www.w3.org/2000/svg", "")   # namespace для createElementNS — не запрос
        assert "http://" not in s and "https://" not in s, f.name


def test_dark_only_and_noindex():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    css = (WEB / "style.css").read_text(encoding="utf-8")
    assert 'name="robots" content="noindex"' in html and "prefers-color-scheme: light" not in css


def test_index_loads_only_files_that_exist():
    """Страница одна: index.html подключает только файлы из web/, и каждый скрипт web/ кем-то подключён —
    удалённая вкладка не оставляет ни висячей ссылки, ни забытого файла."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    refs = {r for r in re.findall(r'(?:src|href)="([^"]+)"', html) if not r.startswith("data:")}
    assert refs and all((WEB / r).is_file() for r in refs), refs
    assert {f.name for f in WEB.glob("*.js")} == {r for r in refs if r.endswith(".js")}
    assert [f.name for f in WEB.glob("*.html")] == ["index.html"]


def test_platform_fallback_matches_render():
    """Запасной список площадок и цветов в app.js — тот же, что у конфига и рендера: им пользуется
    страница, когда в data.json нет order или colors. Новая площадка только в рендере роняет тест."""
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
    """Запасные окна app.js (data.json без ui) — те же, что blocks.WINDOWS: окно, добавленное только
    в рендер, роняет тест, а не пропадает со страницы старого data.json."""
    from socialdash import blocks
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert json.loads(re.search(r"const DEFAULT_WINDOWS = (\[.*?\]);", js).group(1)) == list(blocks.WINDOWS)


def test_threads_views_label_is_not_reach():
    assert "охват постов" not in (WEB / "app.js").read_text(encoding="utf-8")


def test_data_goes_to_dom_only_as_text():
    """Тексты постов, подписи и причины ошибок приходят из data.json: в DOM — только через
    textContent / createElement / setAttribute, HTML-парсер не участвует; ссылки — без referrer."""
    js = (WEB / "app.js").read_text(encoding="utf-8")
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert sink not in js, sink
    assert "noopener noreferrer" in js


# app.js целиком в node на минимальной заглушке DOM — ровно то API, которым пользуется страница.
# Печатает JSON: console.error, строку статуса, заголовок вкладки (docTitle) и, по контейнерам, тексты <text>
# и <title> из SVG и весь текст контейнера (content) — как его увидит человек, без разметки; panels — то же
# (text, content) по каждому прямому потомку контейнера, то есть по панели раздела: проверка одной панели
# не зависит от соседних. hidden — спрятан ли контейнер, pressed — тексты нажатых кнопок (aria-pressed).
# Сломалось после правки app.js на «X is not a function» — в заглушку нужен новый метод DOM.
# attrTitles — атрибуты title раздела; textAt — те же <text> с координатой x и выравниванием; pale — сколько
# элементов с fill-opacity (бледный столбик недели, которая ещё идёт).
# Флаги (переменные окружения):
#   WIDTH — ширина контейнеров и графиков в px (по умолчанию 320 — телефон);
#   STORE — что лежит в localStorage (JSON-строка состояния), без него хранилище пустое;
#   CLICK — нажать кнопку с этим текстом в контейнере CLICK_IN (по умолчанию cards);
#   HOVER — провести мышь по графику в HOVER_IN (x через запятую), HOVER_OUT — потом увести;
#   DROP_ID — контейнера нет (закэшированный старый index.html);
#   FETCH_FAIL — data.json не загрузился, PROTOCOL — протокол страницы (по умолчанию http:);
#   NOW — часы страницы (ISO-момент) с самого начала, без него — настоящее время;
#   TICK_AT — после отрисовки перевести часы на этот момент и выполнить таймеры setInterval страницы.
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
                  "health"]) {
  if (id !== process.env.DROP_ID) ids[id] = new El("div");   // DROP_ID — контейнера нет (старый index.html)
}
ids.status.hidden = true;   // как в index.html: <p id="status" hidden>, разделы сайта и Apify
if (ids["site-block"]) ids["site-block"].hidden = true;
if (ids["apify-block"]) ids["apify-block"].hidden = true;
const errors = [], stored = [], hovered = [], intervals = [];
const ctx = {
  document: {
    documentElement: {clientWidth: 360},
    getElementById: (id) => ids[id] || null,
    createElement: (t) => new El(t),
    createElementNS: (ns, t) => new El(t),
    querySelectorAll: () => [],
  },
  window: {localStorage: {getItem: () => process.env.STORE || null, setItem: (k, v) => stored.push([k, v])},
           location: {protocol: process.env.PROTOCOL || "http:"},
           addEventListener() {}},
  console: {error: (...a) => errors.push(a.map(String).join(" ")), log() {}},
  fetch: () => (process.env.FETCH_FAIL ? Promise.reject(new TypeError("Failed to fetch"))
    : Promise.resolve({ok: true, json: () => Promise.resolve(JSON.parse(process.env.DATA_JSON))})),
  setInterval: (fn) => { intervals.push(fn); }, setTimeout() {}, clearTimeout() {},
  URL,
};
vm.createContext(ctx);
// у контекста свой Date: часы страницы переводятся в нём, у node они настоящие
const setNow = (iso) => vm.runInContext("Date.now = () => " + Date.parse(iso) + ";", ctx);
if (process.env.NOW) setNow(process.env.NOW);
vm.runInContext(fs.readFileSync(process.env.APP_JS, "utf8"), ctx, {filename: "app.js"});
setImmediate(() => {
  if (process.env.CLICK) {
    const host = ids[process.env.CLICK_IN || "cards"];
    const b = Array.from(host.walk()).find((e) => e.tagName === "button" && e.textContent === process.env.CLICK);
    if (!b) errors.push("click: нет кнопки " + process.env.CLICK);
    else try { (b.listeners.click || []).forEach((fn) => fn()); } catch (err) { errors.push("click: " + err); }
  }
  if (process.env.HOVER) {
    const host = ids[process.env.HOVER_IN || "cards"];
    const svg = Array.from(host.walk()).find((e) => e.tagName === "svg" && e.listeners.pointermove);
    const labels = () => Array.from(svg.walk()).filter((e) => e.attrs.class === "hover-label")
      .map((e) => ({text: e._text, anchor: e.attrs["text-anchor"]}));
    if (!svg) errors.push("hover: нет графика с наведением");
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
    const out = {errors, stored, hovered, statusLine: ids.status.hidden ? null : ids.status.textContent,
                 docTitle: ctx.document.title === undefined ? null : ctx.document.title};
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
        return {text: own, content: c.textContent};
      });
      out[id] = {text, textAt, titles, attrTitles, ariaLabels, links, pressed, pale, hidden: Boolean(ids[id].hidden),
                 content: ids[id].textContent, panels};
    }
    process.stdout.write(JSON.stringify(out));
  });
});
"""
NODE = shutil.which("node")
FLAGS = ("CLICK", "CLICK_IN", "STORE", "HOVER", "HOVER_OUT", "HOVER_IN", "DROP_ID", "FETCH_FAIL", "PROTOCOL", "WIDTH",
         "NOW", "TICK_AT")
needs_node = pytest.mark.skipif(NODE is None, reason="нет node — страницу не исполнить")


def _render_in_node(data: dict, **flags: str) -> dict:
    base = {k: v for k, v in os.environ.items() if k not in FLAGS}
    env = dict(base, APP_JS=str(WEB / "app.js"), DATA_JSON=json.dumps(data), **flags)
    r = subprocess.run([NODE, "-"], input=DOM_STUB.encode("utf-8"), capture_output=True, env=env, timeout=60)
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")
    return json.loads(r.stdout.decode("utf-8"))


UI = {"title": "Мой дашборд", "utc_offset_hours": 7, "windows": ["7", "30", "90"]}


def _page(order, **over) -> dict:
    """Минимальный data.json: шапка, ui и порядок площадок; остальные ключи — over."""
    data = {"generated_at": "2026-10-20T00:00:00+00:00", "today": "2026-10-20", "ui": dict(UI), "order": order}
    data.update(over)
    return data


@needs_node
def test_axis_minus_on_lines_magnitude_on_joined_left():
    """Прирост за день [−3, +2]: деления общего графика со знаком «−» (U+2212), подсказки тоже;
    у «пришли/ушли» ось вниз — величина «ушли», подписи по модулю."""
    dates = [f"2026-10-{d}" for d in range(13, 21)]
    data = {"generated_at": "2026-10-20T00:00:00+00:00", "today": "2026-10-20", "order": ["telegram"],
            "charts": {"followers_daily": {"telegram": [[d, v] for d, v in zip(dates, [100] * 6 + [97, 99])]},
                       "telegram_joined_left": [[d, 5, 3] for d in dates[1:]]}}
    # по умолчанию: 7 дней, режим «прирост за день»; наведение на 19.10: x(5) = 40 + 5 · 270 / 6 = 265
    out = _render_in_node(data, HOVER_IN="followers", HOVER="265")
    assert out["errors"] == [] and out["statusLine"] is None, out
    ticks = out["followers"]["text"]
    assert "−4" in ticks and "−2" in ticks, ticks
    assert not any(t.startswith("-") for t in ticks), ticks
    assert [l["text"] for l in out["hovered"][0]] == ["19.10", "Telegram: −3"], out["hovered"]   # подсказка тоже с «−»
    joined_left = out["charts"]["text"]
    assert joined_left.count("5") == 2, joined_left
    assert not any(t.startswith(("−", "-")) for t in joined_left), joined_left


def _card() -> dict:
    """Минимальная живая карточка Card для страницы."""
    return {"title": "Telegram", "handle": "@example_channel", "audience": 818, "delta": {"7": 7, "30": 30, "90": 90},
            "today": 1, "yesterday": 1, "spark": [], "period": {"7": [], "30": [], "90": []}, "pulse": None,
            "days_since_post": 1, "captured_at": "2027-01-05T00:00:00+00:00", "notes": []}


@needs_node
def test_unknown_posts_are_no_data_and_empty_list_is_no_posts():
    """Плитка {"error"} у постов — «нет данных: …», живой пустой список — «постов нет»."""
    data = {"generated_at": "2026-10-20T00:00:00+00:00", "today": "2026-10-20", "order": ["telegram", "youtube"],
            "posts": {"telegram": {"error": "нет снимка с постами"}, "youtube": []}}
    out = _render_in_node(data)
    assert out["errors"] == [] and out["statusLine"] is None, out
    content = out["posts"]["content"]
    assert "Telegramнет данных: нет снимка с постами" in content and "YouTubeпостов нет" in content, content


@needs_node
def test_health_row_shows_partial_errors():
    """Непустой partial — строка «частично: часть — текст; …»; пустой — строки нет."""
    row = {"key": "instagram-daily", "title": "Instagram — охват и посты", "captured_at": "2026-10-20T00:00:00+00:00",
           "age_h": 1.0, "threshold_h": 26, "status": "ok", "last_error": None, "token_days_left": None,
           "partial": {"stories": "мало зрителей", "totals.7": "нет времени"}}
    clean = dict(row, key="telegram", title="Telegram — подписчики", partial=None)
    data = {"generated_at": "2026-10-20T00:00:00+00:00", "today": "2026-10-20", "order": [], "health": [row, clean]}
    out = _render_in_node(data)
    assert out["errors"] == [] and out["statusLine"] is None, out
    content = out["health"]["content"]
    assert "частично: stories — мало зрителей; totals.7 — нет времени" in content, content
    assert content.count("частично") == 1, content


def _health_row(**over) -> dict:
    row = {"key": "telegram", "title": "Telegram — подписчики", "captured_at": "2026-10-19T09:30:00+00:00",
           "age_h": 0.5, "threshold_h": 26, "status": "ok", "last_error": None, "token_days_left": None, "partial": None}
    row.update(over)
    return row


@needs_node
def test_health_status_goes_stale_while_page_stays_open():
    """Страница открыта, снимку 24,5 ч при пороге 26 ч — «в норме». Через 2 ч таймер страницы пересчитывает
    раздел: снимку 26,5 ч — «устарело», возраст в строке тоже новый; перезагрузка не нужна."""
    data = _page([], health=[_health_row()])
    fresh = _render_in_node(data, NOW="2026-10-20T10:00:00+00:00")
    assert fresh["errors"] == [], fresh
    assert fresh["health"]["content"].startswith("в нормеTelegram — подписчикиснимок 24 ч назад"), fresh["health"]
    later = _render_in_node(data, NOW="2026-10-20T10:00:00+00:00", TICK_AT="2026-10-20T12:00:00+00:00")
    assert later["errors"] == [], later
    assert later["health"]["content"].startswith("устарелоTelegram — подписчикиснимок 26 ч назад"), later["health"]
    assert later["health"]["content"].count("Telegram") == 1, later["health"]   # раздел заменён, а не дописан


@needs_node
@pytest.mark.parametrize("left, shown", [(-3, " · токен истёк"), (0, " · токен истекает сегодня"),
                                         (5, " · токен: 5 дн."), (40, " · токен: 40 дн.")])
def test_health_token_days_left_text(left, shown):
    """Срок токена в строке здоровья: истёк — «токен истёк», а не «токен: −3 дн.»; последний день —
    «истекает сегодня»; иначе — сколько дней осталось."""
    out = _render_in_node(_page([], health=[_health_row(token_days_left=left)]), NOW="2026-10-20T10:00:00+00:00")
    content = out["health"]["content"]
    assert out["errors"] == [] and content.endswith(shown), content
    assert "−" not in content, content


# --- data.ui: заголовок, свои сутки, окна периода ---

def _post(date="2026-10-16T03:00:00+00:00") -> dict:
    return {"date": date, "text": "Пример поста 1", "url": "https://t.me/example_channel/42",
            "metrics": [{"label": "просмотры", "value": 640}]}


def _ui_page(ui=None) -> dict:
    """Telegram с постом и выходом контента; ui=None — data.json старого рендера, без ключа ui."""
    data = _page(["telegram"], cards={"telegram": _card()}, posts={"telegram": [_post()]},
                 overview={"content_weeks": {"weeks": ["2026-W42"], "series": {"telegram": [1]}}})
    if ui is None:
        del data["ui"]
    else:
        data["ui"] = ui
    return data


@needs_node
def test_old_data_without_ui_uses_fallbacks():
    """data.json без ui (старый рендер) — страница цела: заголовок «Мой дашборд», окна 7, 30 и 90,
    сутки — UTC (время поста как в data.json, подпись недель «UTC»)."""
    out = _render_in_node(_ui_page(None))
    assert out["errors"] == [] and out["statusLine"] is None, out
    assert out["docTitle"] == "Мой дашборд" and out["title"]["content"] == "Мой дашборд", out["docTitle"]
    assert out["period"]["content"] == "7 дней30 дней90 дней" and out["period"]["pressed"] == ["7 дней"], out["period"]
    assert "16.10 03:00 · просмотры 640" in out["posts"]["content"], out["posts"]["content"]
    assert "ISO-недели пн–вс по своим суткам (UTC);" in out["charts"]["content"], out["charts"]["content"]
    assert "за 7 дней" in out["cards"]["content"], out["cards"]["content"]


@needs_node
@pytest.mark.parametrize("offset, shown, tz", [
    (7, "16.10 10:00", "UTC+7"),
    (5.5, "16.10 08:30", "UTC+5:30"),
    (-5, "15.10 22:00", "UTC−5"),
    (0, "16.10 03:00", "UTC"),
])
def test_ui_title_and_own_day_offset(offset, shown, tz):
    """Заголовок вкладки и страницы — ui.title; время поста и подписи недель — по ui.utc_offset_hours,
    а не по поясу браузера."""
    out = _render_in_node(_ui_page(dict(UI, title="Мои соцсети", utc_offset_hours=offset)))
    assert out["errors"] == [], out
    assert out["docTitle"] == "Мои соцсети" and out["title"]["content"] == "Мои соцсети", out
    assert shown + " · просмотры 640" in out["posts"]["content"], out["posts"]["content"]
    assert f"по своим суткам ({tz});" in out["charts"]["content"], out["charts"]["content"]


@needs_node
def test_ui_junk_falls_back_per_field():
    """Мусор в ui — запасное значение у каждого поля отдельно; годное поле остаётся."""
    out = _render_in_node(_ui_page({"title": "  ", "utc_offset_hours": "7", "windows": "7,30"}))
    assert out["errors"] == [] and out["docTitle"] == "Мой дашборд", out
    assert out["period"]["content"] == "7 дней30 дней90 дней" and "16.10 03:00" in out["posts"]["content"], out
    out = _render_in_node(_ui_page({"utc_offset_hours": 99, "windows": [30, "30", "abc", None, "7"]}))
    assert out["errors"] == [] and out["period"]["content"] == "30 дней7 дней", out["period"]   # числа — тоже окна
    assert "16.10 03:00" in out["posts"]["content"], out["posts"]["content"]                    # 99 ч — не пояс


@needs_node
def test_period_buttons_follow_ui_windows_and_first_is_default():
    """Кнопки периода — из ui.windows в их порядке; без сохранённого выбора нажато первое окно,
    сохранённое окно, которого больше нет в ui, — тоже первое."""
    data = _ui_page(dict(UI, windows=["30", "7"]))
    out = _render_in_node(data)
    assert out["errors"] == [], out
    assert out["period"]["content"] == "30 дней7 дней" and out["period"]["pressed"] == ["30 дней"], out["period"]
    assert "за 30 дней" in out["cards"]["content"], out["cards"]["content"]
    # сохранённое 90, а рендер окна 90 не знает — первое окно, а не «за 90 дней» над пустыми данными
    out = _render_in_node(data, STORE=json.dumps({"period": "90"}))
    assert out["errors"] == [] and out["period"]["pressed"] == ["30 дней"], out["period"]
    assert "за 30 дней" in out["cards"]["content"] and "90" not in out["cards"]["content"], out["cards"]["content"]
    out = _render_in_node(_ui_page(dict(UI)), STORE=json.dumps({"period": "90"}))
    assert out["errors"] == [] and out["period"]["pressed"] == ["90 дней"], out["period"]
    assert "818+90 за 90 дней" in out["cards"]["content"], out["cards"]["content"]


@needs_node
def test_period_click_saves_choice_and_redraws():
    out = _render_in_node(_ui_page(dict(UI)), CLICK="30 дней", CLICK_IN="period")
    assert out["errors"] == [], out
    key, value = out["stored"][-1]
    assert key == "social-dashboard:v1" and json.loads(value)["period"] == "30", out["stored"]
    assert out["period"]["pressed"] == ["30 дней"] and "818+30 за 30 дней" in out["cards"]["content"], out


def _without(obj, window: str):
    """obj без ключа окна window во всех словарях — data.json рендера, который этого окна ещё не знал."""
    if isinstance(obj, dict):
        return {k: _without(v, window) for k, v in obj.items() if k != window}
    if isinstance(obj, list):
        return [_without(v, window) for v in obj]
    return obj


def _three_windows_data() -> dict:
    """ui с окнами 7, 30 и 90, а словари по окнам в данных — только 7 и 30: снимки и рендер до окна 90.
    Ряды короче 90 дней: 11 дней «пришли и ушли», 8 недель выхода контента."""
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
    """Старый data.json без 90-дневных частей на странице с тремя окнами: кнопка «90 дней» есть, на месте
    чисел окна — «—» и «нет данных», страница цела. Выход контента — по числу недель окна, но не больше
    недель в ряду; «пришли и ушли» за 90 дней — по тем 11 дням, что есть, и подпись это говорит."""
    data = _three_windows_data()
    out = _render_in_node(data, STORE=json.dumps({"period": "90"}))
    assert out["errors"] == [] and out["statusLine"] is None, out
    assert out["period"]["content"] == "7 дней30 дней90 дней" and out["period"]["pressed"] == ["90 дней"], out["period"]
    threads, telegram = _card_text(out, 0), _card_text(out, 1)
    assert "просмотры—— к прошлым 90 дням" in threads and "за 90 днейнет данных за период" in threads, threads
    assert "818— за 90 дней" in telegram, telegram
    summary = out["summary"]["content"]
    assert "— за 90 дней" in summary and "Выход контента · 8 последних недель8" in summary, summary
    site = out["site"]["content"]
    assert "нет данных: итогов за 90 дней нет в снимках" in site, site
    assert "Откуда пришлинет данных: источники не пришли" in site, site
    charts = out["charts"]["content"]
    assert "за 90 дней (данные за 11 из 90 дней): пришли 55, ушли 33" in charts, charts   # ряд короче окна

    month = _render_in_node(data, STORE=json.dumps({"period": "30"}))
    assert month["errors"] == [] and "818+30 за 30 дней" in _card_text(month, 1), _card_text(month, 1)
    assert "Выход контента · 4 последние недели4" in month["summary"]["content"], month["summary"]["content"]
    week = _render_in_node(data)
    assert "Выход контента · эта неделя1" in week["summary"]["content"], week["summary"]["content"]


# --- окно 90 дней: длинные ряды складываются по неделям, ряды длиннее и короче окна ---

TODAY = "2026-10-20"


def _days_back(n: int, end: str = TODAY) -> list[str]:
    """n дат по end включительно, по возрастанию."""
    last = date.fromisoformat(end)
    return [(last - timedelta(days=n - 1 - i)).isoformat() for i in range(n)]


def _axis_dates(texts: list) -> list:
    return [t for t in texts if re.fullmatch(r"\d\d\.\d\d", t)]


@needs_node
def test_followers_chart_90_days_goes_by_weeks():
    """Прирост за 90 дней — 13 точек по 7 дней (сумма дневных приростов), считая назад от последнего дня:
    первая семидневка короче (90 = 6 + 12 · 7) и подсказка называет её даты. Подписи оси — края и середина,
    дата семидневки — её последний день. На 30 днях — снова по дням."""
    days = _days_back(91)                                               # окно + день перед ним
    data = _page(["telegram"], charts={"followers_daily": {"telegram": [[d, 500 + i] for i, d in enumerate(days)]}})
    # 320 px, поля 40 и 10: x(i) = 40 + i · 270 / 12 -> 40 = первая семидневка, 310 = последняя
    out = _render_in_node(data, STORE=json.dumps({"period": "90"}), HOVER_IN="followers", HOVER="40,310")
    assert out["errors"] == [], out
    assert [[l["text"] for l in h] for h in out["hovered"]] == [["23.07–28.07", "Telegram: 6"],
                                                               ["14.10–20.10", "Telegram: 7"]], out["hovered"]
    content = out["followers"]["content"]
    assert "прирост за 7 дней — сумма известных дневных приростов" in content and "последние 90 дней" in content, content
    plain = _render_in_node(data, STORE=json.dumps({"period": "90"}))
    assert _axis_dates(plain["followers"]["text"]) == ["28.07", "15.09", "20.10"], plain["followers"]["text"]
    month = _render_in_node(data, STORE=json.dumps({"period": "30"}), HOVER_IN="followers", HOVER="310")
    assert [l["text"] for l in month["hovered"][0]] == ["20.10", "Telegram: 1"], month["hovered"]
    assert "прирост за день — разница с предыдущим днём" in month["followers"]["content"], month["followers"]


@needs_node
def test_followers_week_with_gaps_says_how_many_days_are_known():
    """Семидневка с дырой: сумма — по известным дневным приростам, и подсказка говорит, за сколько дней
    из семи они известны, — неделя с дырой не выглядит полной. У полной семидневки пометки нет; у второй
    площадки — своё покрытие."""
    days = _days_back(91)
    telegram = [[d, 500 + i] for i, d in enumerate(days) if d != "2026-10-18"]   # нет 18.10: два прироста неизвестны
    threads = [[d, 200 + 2 * i] for i, d in enumerate(days)]
    data = _page(["threads", "telegram"], charts={"followers_daily": {"threads": threads, "telegram": telegram}})
    out = _render_in_node(data, STORE=json.dumps({"period": "90"}), HOVER_IN="followers", HOVER="40,310")
    assert out["errors"] == [], out
    assert [[l["text"] for l in h] for h in out["hovered"]] == [
        ["23.07–28.07", "Threads: 12", "Telegram: 6"],
        ["14.10–20.10", "Threads: 14", "Telegram: 5 (5 из 7 дн.)"]], out["hovered"]
    assert "«5 из 7 дн.» в подсказке — прирост известен не за все дни" in out["followers"]["content"], out["followers"]


@needs_node
def test_line_axis_labels_follow_width():
    """Подписи дат на линиях — по ширине: на телефоне три (края и одна между ними — шаг отсчитан от последнего
    дня), на широком экране — чаще, но не теснее 50 px; первая и последняя даты окна подписаны всегда.
    Уровень «всего» за 90 дней — по дням."""
    days = _days_back(91)
    data = _page(["telegram"], charts={"followers_daily": {"telegram": [[d, 500 + i] for i, d in enumerate(days)]}})
    store = json.dumps({"period": "90", "followersMode": "total"})
    phone = _render_in_node(data, STORE=store)
    assert _axis_dates(phone["followers"]["text"]) == ["23.07", "13.09", "20.10"], phone["followers"]["text"]
    wide = _render_in_node(data, STORE=store, WIDTH="1200")
    assert wide["errors"] == [], wide
    ticks = [t for t in wide["followers"]["textAt"] if re.fullmatch(r"\d\d\.\d\d", t["text"])]
    assert 8 <= len(ticks) <= 12 and ticks[0]["text"] == "23.07" and ticks[-1]["text"] == "20.10", ticks
    assert all(b["x"] - a["x"] >= 50 for a, b in zip(ticks, ticks[1:])), ticks


@needs_node
def test_telegram_joined_left_90_days_weekly_and_longer_series_cut():
    """«Пришли и ушли»: ряд длиннее окна обрезается по окну; на 90 днях — 13 столбиков по 7 дней (первый — 6),
    итог за окно — по его дням; на 30 днях — столбик на день."""
    rows = [[d, 2, 1] for d in _days_back(120)]
    data = _page(["telegram"], charts={"telegram_joined_left": rows})
    out = _render_in_node(data, STORE=json.dumps({"period": "90"}))
    assert out["errors"] == [], out
    bars = [t for t in out["charts"]["titles"] if "пришли" in t]
    assert len(bars) == 13 and bars[0] == "23.07–28.07: пришли 12, ушли 6" and bars[-1] == "14.10–20.10: пришли 14, ушли 7", bars
    content = out["charts"]["content"]
    assert "за 90 дней: пришли 180, ушли 90 · столбик — 7 дней по подписанную дату" in content, content
    month = _render_in_node(data, STORE=json.dumps({"period": "30"}))
    assert len([t for t in month["charts"]["titles"] if "пришли" in t]) == 30, month["charts"]["titles"]
    assert "за 30 дней: пришли 60, ушли 30" in month["charts"]["content"] and "столбик" not in month["charts"]["content"]


@needs_node
def test_instagram_reach_shorter_than_window_says_how_many_days():
    """Охват короче окна (история копится): ось — всё окно, подпись — за сколько дней из 90 данные есть."""
    rows = [[d, 100 + i] for i, d in enumerate(_days_back(40))]
    out = _render_in_node(_page(["instagram"], charts={"instagram_reach": rows}), STORE=json.dumps({"period": "90"}))
    assert out["errors"] == [], out
    assert "по дням за 90 дней (данные за 40 из 90 дней)" in out["charts"]["content"], out["charts"]["content"]
    assert _axis_dates(out["charts"]["text"])[0] == "23.07", out["charts"]["text"]   # начало окна, а не ряда


@needs_node
@pytest.mark.parametrize("period, shown", [("90", ["23.07", "05.09", "20.10"]), ("30", ["21.09", "05.10", "20.10"]),
                                           ("7", ["14.10", "17.10", "20.10"])])
def test_card_spark_90_days_cut_to_window(period, shown):
    """Линия карточки из ряда на 90 дней — ровно выбранное окно: даты под линией — его начало, середина, конец."""
    card = dict(_card(), spark=[[d, 500 + i] for i, d in enumerate(_days_back(90))])
    out = _render_in_node(_page(["telegram"], cards={"telegram": card}), STORE=json.dumps({"period": period}))
    assert out["errors"] == [], out
    assert _axis_dates(out["cards"]["text"]) == shown, out["cards"]["text"]
    assert f"подписчики за {period} дней" in out["cards"]["ariaLabels"], out["cards"]["ariaLabels"]


@needs_node
def test_card_spark_shorter_than_window():
    """Ряд короче окна. История копится (ряд на 90 дней, точки — последние 10): ось — всё окно, прироста нет —
    «—» и дата начала ряда. Старый data.json (ряд на 30 дней) на окне 90: что было до начала ряда, неизвестно —
    «—» без даты начала, линия по тем дням, что есть."""
    days = _days_back(90)
    young = dict(_card(), delta={"7": 7, "30": None, "90": None},
                 spark=[[d, 800 + i if i >= 80 else None] for i, d in enumerate(days)])
    out = _render_in_node(_page(["telegram"], cards={"telegram": young}), STORE=json.dumps({"period": "30"}))
    assert out["errors"] == [], out
    text = _card_text(out, 0)
    assert "818— за 30 дней · ряд с 11.10" in text and "нет точек" not in text, text
    assert _axis_dates(out["cards"]["text"]) == ["21.09", "05.10", "20.10"], out["cards"]["text"]
    week = _card_text(_render_in_node(_page(["telegram"], cards={"telegram": young})), 0)
    assert "818+7 за 7 дней" in week and "ряд с" not in week, week
    old = dict(_card(), delta={"7": 7, "30": 30}, spark=[[d, 800 + i] for i, d in enumerate(days[-30:])])
    out = _render_in_node(_page(["telegram"], cards={"telegram": old}), STORE=json.dumps({"period": "90"}))
    text = _card_text(out, 0)
    assert out["errors"] == [] and "818— за 90 дней" in text and "ряд с" not in text and "нет точек" not in text, text
    assert _axis_dates(out["cards"]["text"]) == ["23.07", "05.09", "20.10"], out["cards"]["text"]


@needs_node
def test_card_gap_on_first_window_day_is_not_series_start():
    """Ряд идёт с начала spark, но за первые дни окна 30 (21.09 и 22.09) снимков нет: прироста за окно нет, а
    подпись «ряд с 23.09» соврала бы — ряд старше окна, причину называет подсказка блока. Ряд, который правда
    начался 23.09, подпись получает. Окно 90 при spark на 90 дней: первая точка окна — первый день spark, что
    было днём раньше, не видно, — подписи нет; ряд, начатый на второй день spark, её получает."""
    days = _days_back(90)                                                # 21.09 — индекс 60, 23.09 — 62
    delta = {"7": 7, "30": None, "90": None}
    gap = dict(_card(), delta=delta, spark=[[d, None if i in (60, 61) else 700 + i] for i, d in enumerate(days)])
    young = dict(_card(), delta=delta, spark=[[d, None if i < 62 else 700 + i] for i, d in enumerate(days)])
    store = json.dumps({"period": "30"})
    out = _render_in_node(_page(["telegram"], cards={"telegram": gap}), STORE=store)
    text = _card_text(out, 0)
    assert out["errors"] == [] and "818— за 30 дней" in text and "ряд с" not in text, text
    text = _card_text(_render_in_node(_page(["telegram"], cards={"telegram": young}), STORE=store), 0)
    assert "818— за 30 дней · ряд с 23.09" in text, text
    quarter = json.dumps({"period": "90"})
    full = dict(_card(), delta=delta, spark=[[d, 700 + i] for i, d in enumerate(days)])          # с 23.07
    text = _card_text(_render_in_node(_page(["telegram"], cards={"telegram": full}), STORE=quarter), 0)
    assert "818— за 90 дней" in text and "ряд с" not in text, text
    second = dict(_card(), delta=delta, spark=[[d, None if i < 1 else 700 + i] for i, d in enumerate(days)])
    text = _card_text(_render_in_node(_page(["telegram"], cards={"telegram": second}), STORE=quarter), 0)
    assert "818— за 90 дней · ряд с 24.07" in text, text


DAILY_HINT = ("источник собирается раз в сутки: «за сутки» — разница двух последних суточных снимков{}, "
              "«сутками раньше» — такая же разница на сутки раньше")


@needs_node
@pytest.mark.parametrize("step_end, last", [("2026-10-20", " (последний — 20.10)"), (None, ""), ("20.10", ""),
                                            ("2026-13-45", ""), (5, ""), ("absent", "")])
def test_daily_source_day_row_names_daily_steps(step_end, last):
    """Суточный источник (cadence "daily") снимается раз в сутки, в начале своих суток: его today и yesterday —
    разницы соседних суточных снимков, а не прирост за сегодня и вчера. Подписи — «сутками раньше» и «за сутки»
    на месте «вчера» и «сегодня», подсказка наведения — откуда числа и дата последнего снимка (step_end), если
    она есть и это дата. Своя метрика (по умолчанию суточная) — так же."""
    card = dict(_card(), cadence="daily", step_end=step_end, yesterday=4, today=-2)
    if step_end == "absent":
        del card["step_end"]
    out = _render_in_node(_page(["telegram"], cards={"telegram": card}))
    text = _card_text(out, 0)
    assert out["errors"] == [], out
    assert "818+7 за 7 днейсутками раньше +4за сутки −2" in text, text
    assert "вчера" not in text and "сегодня" not in text, text
    assert out["cards"]["attrTitles"] == [DAILY_HINT.format(last)], out["cards"]["attrTitles"]
    metric = _metric_card(cadence="daily", step_end="2026-10-20", yesterday=3, today=1)
    out = _render_in_node(_metric_page(metric))
    assert "365подписчики рассылки+5 за 7 днейсутками раньше +3за сутки +1" in _card_text(out, 1), _card_text(out, 1)
    assert DAILY_HINT.format(" (последний — 20.10)") in out["cards"]["attrTitles"], out["cards"]["attrTitles"]


@needs_node
@pytest.mark.parametrize("cadence", ["hourly", "absent", "weekly", None])
def test_hourly_source_day_row_is_yesterday_and_today(cadence):
    """Почасовой источник, карточка без cadence (data.json прежнего рендера) или мусор в поле — «вчера» и
    «сегодня», как раньше, без подсказки наведения."""
    card = dict(_card(), cadence=cadence, step_end="2026-10-19")
    if cadence == "absent":
        del card["cadence"]
    out = _render_in_node(_page(["telegram"], cards={"telegram": card}))
    assert out["errors"] == [] and "818+7 за 7 днейвчера +1сегодня +1" in _card_text(out, 0), _card_text(out, 0)
    assert out["cards"]["attrTitles"] == [], out["cards"]["attrTitles"]


@needs_node
def test_daily_source_views_mode_keeps_its_own_two_days():
    """Режим «просмотры» у суточного источника не трогается: два последних дня ряда просмотров с датами, без
    «за сутки» и подсказки. Те же карточки в режиме «подписчики» — суточные подписи."""
    yt = dict(_card(), title="YouTube", handle="@example_channel", audience=24, cadence="daily", step_end="2026-10-20",
              views=_views(end="2026-10-16", days=(("2026-10-15", 20), ("2026-10-16", 30))))
    out = _render_in_node(_modes_data(youtube=yt))
    youtube = _card_text(out, 3)
    assert out["errors"] == [] and "15.10 2016.10 30" in youtube, youtube
    assert "за сутки" not in youtube and "сутками раньше" not in youtube, youtube
    assert not any(t.startswith("источник собирается") for t in out["cards"]["attrTitles"]), out["cards"]["attrTitles"]
    followers = _render_in_node(_modes_data(youtube=yt), STORE=json.dumps({"cardModes": {"youtube": "followers"}}))
    assert "24+7 за 7 днейсутками раньше +1за сутки +1" in _card_text(followers, 3), _card_text(followers, 3)


@needs_node
def test_bar_axis_labels_fit_left_margin():
    """Подписи делений столбиков не режутся краем: «10 тыс.» влезает левее оси (около 6 px на знак)."""
    rows = [{"week": "2026-W42", "posts": 3, "views": 9000}, {"week": "2026-W43", "posts": 1, "views": 4000}]
    out = _render_in_node(_page(["threads"], charts={"threads_weekly": rows}))
    assert out["errors"] == [], out
    labels = [t for t in out["charts"]["textAt"]
              if t["anchor"] == "end" and re.fullmatch(r"[\d  ]+( тыс\.)?", t["text"])]
    assert "10 тыс." in [t["text"] for t in labels], labels
    assert all(t["x"] >= 6 * len(t["text"]) for t in labels), labels


@needs_node
def test_real_build_every_window(ctx_all):
    """Настоящий data.json на каждом окне рендера: без исключений, у каждой карточки и общего графика —
    «за N дней» выбранного окна; на самом длинном окне прирост и «пришли и ушли» идут семидневками."""
    import render
    from socialdash import blocks
    data = json.loads(json.dumps(render.build(ctx_all), ensure_ascii=False))
    assert data["ui"]["windows"] == list(blocks.WINDOWS)
    for w in blocks.WINDOWS:
        out = _render_in_node(data, STORE=json.dumps({"period": w}))
        assert out["errors"] == [] and out["statusLine"] is None, (w, out["errors"])
        assert out["period"]["pressed"] == [f"{w} дней"], out["period"]
        assert all(f"за {w} дней" in p["content"] for p in out["cards"]["panels"]), (w, out["cards"]["content"])
        assert f"последние {w} дней" in out["followers"]["content"], out["followers"]["content"]
    longest = _render_in_node(data, STORE=json.dumps({"period": blocks.WINDOWS[-1]}))
    assert "прирост за 7 дней" in longest["followers"]["content"], longest["followers"]["content"]
    assert "столбик — 7 дней" in longest["charts"]["content"], longest["charts"]["content"]


# --- выключенные источники: страница с одной площадкой, site и apify = null ---

@needs_node
def test_single_platform_page():
    """Включена одна площадка: фильтр, карточка, общий график, графики площадок, выход контента и посты —
    только её; панелей Threads и Instagram нет, сторис и ориентира нет (ig_stories и threads_target — null)."""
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
    assert len(panels) == 2 and panels[0].startswith("Telegram: пришли и ушли"), panels
    assert panels[1].startswith("Выход контента по неделям"), panels
    charts = out["charts"]["content"]
    assert "ориентир" not in charts and "сторис" not in charts and "Threads" not in charts, charts
    assert out["summary"]["content"].endswith("Telegram 3"), out["summary"]["content"]
    assert [p["content"].split("Пример")[0] for p in out["posts"]["panels"]] == ["Telegram"], out["posts"]
    assert out["site-block"]["hidden"] and out["apify-block"]["hidden"], out


@needs_node
@pytest.mark.parametrize("value", [None, "absent"])
def test_site_and_apify_null_sections_hidden_with_heading(value):
    """site и apify = null (источник выключен) или ключа нет — разделов нет вовсе, вместе с заголовками;
    остальная страница рисуется."""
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
    """Плитка ошибки — источник включён, но сломан: раздел виден и говорит, что не так."""
    out = _render_in_node(_page([], site={"error": "нет снимка ga4"}, apify={"error": "нет снимка apify"}))
    assert out["errors"] == [], out
    assert not out["site-block"]["hidden"] and out["site"]["content"] == "нет данных: нет снимка ga4", out["site"]
    assert not out["apify-block"]["hidden"] and out["apify"]["content"] == "нет данных: нет снимка apify", out["apify"]


@needs_node
@pytest.mark.parametrize("protocol, hint", [("file:", True), ("http:", False)])
def test_failed_load_explains_file_protocol(protocol, hint):
    """data.json не загрузился: строка статуса с причиной; открыто с диска (file://) — ещё и подсказка
    про HTTP-сервер, потому что fetch файлы с диска не читает."""
    out = _render_in_node({}, FETCH_FAIL="1", PROTOCOL=protocol)
    assert out["statusLine"].startswith("Не удалось загрузить data.json: Failed to fetch"), out["statusLine"]
    assert ("python -m http.server" in out["statusLine"]) is hint, out["statusLine"]


# --- Threads: просмотры и посты по неделям ---

def _threads_rows() -> list:
    """charts.threads_weekly вперемешку: неделя без данных, битые строки, повтор недели (берётся первая)."""
    return [{"week": "2026-W43", "posts": 0, "views": 410}, {"week": "2026-W41", "posts": 3, "views": 640},
            {"week": "2026-W42", "posts": None, "views": None}, "битая", None, ["2026-W40", 5],
            {"views": 5}, {"week": 40, "views": 5}, {"week": "2026-W41", "posts": 9, "views": 9}]


def _threads_panel(out) -> dict:
    [box] = [p for p in out["charts"]["panels"] if p["content"].startswith("Threads: просмотры по неделям")]
    return box


@needs_node
def test_threads_panel_views_and_posts_by_week():
    """Две гистограммы по неделям: просмотры аккаунта и постов в неделю с ориентиром из
    overview.content_weeks.threads_target. Недели — по возрастанию, битые строки пропущены, null — «—»,
    настоящий 0 — не пропуск. Сегодня 20.10.2026 — вторник W43: неделя ещё идёт, это сказано в подсказке
    и подписи, столбики недели бледные."""
    data = _page(["threads"], charts={"threads_weekly": _threads_rows()},
                 overview={"content_weeks": {"weeks": [], "series": {}, "threads_target": 10}})
    out = _render_in_node(data)
    assert out["errors"] == [] and out["statusLine"] is None, out
    assert [t for t in out["charts"]["titles"] if t.startswith("W")] == [
        "W41: просмотры 640", "W42: нет данных", "W43 (идёт, день 2 из 7): просмотры 410",
        "W41: постов 3", "W42: нет данных", "W43 (идёт, день 2 из 7): постов 0"], out["charts"]["titles"]
    panel = _threads_panel(out)
    assert [t for t in panel["text"] if t.startswith("W")] == ["W41", "W42", "W43"] * 2, panel["text"]
    assert panel["text"].count("—") == 2, panel["text"]        # по пропуску на график; ноль постов — черта
    assert "ориентир 10" in panel["text"], panel["text"]
    content = panel["content"]
    assert "Постов в неделю" in content and "по своим суткам (UTC+7)" in content, content
    assert "W43 ещё идёт — бледный столбик, сумма за 2 дня из 7" in content, content
    assert out["charts"]["pale"] == 2, out["charts"]["pale"]   # просмотры W43 и черта нуля постов W43
    for gone in ("медиана", "× подписчиков", "≥ 100"):
        assert gone not in out["charts"]["content"], gone


@needs_node
def test_threads_panel_without_target_has_no_line():
    data = _page(["threads"], charts={"threads_weekly": _threads_rows()},
                 overview={"content_weeks": {"weeks": [], "series": {}, "threads_target": None}})
    out = _render_in_node(data)
    assert out["errors"] == [], out
    assert not any(t.startswith("ориентир") for t in out["charts"]["text"]), out["charts"]["text"]
    assert "ориентир" not in out["charts"]["content"], out["charts"]["content"]


@needs_node
@pytest.mark.parametrize("today, weeks, running", [
    ("2026-10-20", ["2026-W42", "2026-W43"], "W43 (идёт, день 2 из 7)"),     # вторник
    ("2026-12-14", ["2026-W50", "2026-W51"], "W51 (идёт, день 1 из 7)"),     # понедельник: прошёл один день
    ("2027-01-01", ["2026-W52", "2026-W53"], "W53 (идёт, день 5 из 7)"),     # пятница: неделя ещё 2026 года
    ("2027-01-04", ["2026-W53", "2027-W01"], "W01 (идёт, день 1 из 7)"),
    ("2026-10-26", ["2026-W42", "2026-W43"], None),                          # недели сегодня в ряду нет
])
def test_content_weeks_running_week_is_marked(today, weeks, running):
    """Выход контента: последняя неделя ряда — неделя сегодняшнего дня (ISO, как у рендера), её сумма неполная.
    Подсказка столбика говорит, какой день недели идёт, подпись — что столбик бледный и почему."""
    data = _page(["telegram"], today=today, overview={"content_weeks": {"weeks": weeks, "series": {"telegram": [4, 1]}}})
    out = _render_in_node(data)
    assert out["errors"] == [], out
    [panel] = [p for p in out["charts"]["panels"] if p["content"].startswith("Выход контента")]
    titles = [t for t in out["charts"]["titles"] if t.startswith("W")]
    if running is None:
        assert titles == [w[-3:] + ": Telegram " + str(v) for w, v in zip(weeks, (4, 1))], titles
        assert "ещё идёт" not in panel["content"] and out["charts"]["pale"] == 0, panel["content"]
    else:
        assert titles == [weeks[0][-3:] + ": Telegram 4", running + ": Telegram 1"], titles
        assert f"{running.split()[0]} ещё идёт — бледный столбик, сумма за " in panel["content"], panel["content"]
        assert out["charts"]["pale"] == 1, out["charts"]["pale"]


def _content_page() -> dict:
    """13 недель по W43 (20.10.2026): у Telegram известны все, у Instagram первые 5 недель — null (список
    публикаций обрезан), у сторис — первые 3 (история снимков короче)."""
    weeks = [f"2026-W{w}" for w in range(31, 44)]
    cw = {"weeks": weeks, "series": {"telegram": [1] * 13, "instagram": [None] * 5 + [2] * 8},
          "ig_stories": [None] * 3 + [1] * 10, "threads_target": None}
    audience = {"total": 1768, "delta": {"7": 7, "30": 30, "90": 90}, "skipped": {"7": [], "30": [], "90": []},
                "skipped_total": []}
    return _page(["telegram", "instagram"], overview={"audience": audience, "content_weeks": cw})


@needs_node
def test_content_tile_sums_only_fully_known_weeks():
    """«Выход контента» за 13 недель: у Instagram ранние недели неизвестны — его сумма «—» с числом известных
    недель, а не сумма 8 недель под подписью 13; итог — по площадкам, известным за все недели, остальные названы.
    Сторис — так же. За 4 недели всё известно — обычные суммы."""
    out = _render_in_node(_content_page(), STORE=json.dumps({"period": "90"}))
    assert out["errors"] == [], out
    summary = out["summary"]["content"]
    assert ("Выход контента · 13 последних недель13Telegram 13Instagram — (8 из 13 нед.)"
            "сторис Instagram — (10 из 13 нед.)без: Instagram") in summary, summary
    month = _render_in_node(_content_page(), STORE=json.dumps({"period": "30"}))["summary"]["content"]
    assert "Выход контента · 4 последние недели12Telegram 4Instagram 8сторис Instagram 4" in month, month
    assert "без:" not in month and "нед.)" not in month, month


@needs_node
def test_content_chart_week_with_unknown_instagram_is_a_gap():
    """График выхода контента: неделя, где у Instagram null, — без его сегмента, в подсказке «Instagram —», а не
    «Instagram 0»; известная неделя — с числом."""
    out = _render_in_node(_content_page())
    assert out["errors"] == [], out
    titles = [t for t in out["charts"]["titles"] if t.startswith("W")]
    assert titles[0] == "W31: Telegram 1, Instagram —, сторис Instagram —", titles
    assert titles[5] == "W36: Telegram 1, Instagram 2, сторис Instagram 1", titles


@needs_node
def test_threads_panel_error_tile_hidden_filter_and_missing_chart():
    """Плитка ошибки — «нет данных» без графиков; площадка скрыта фильтром или графика нет в charts
    (площадка выключена) — панели нет."""
    out = _render_in_node(_page(["threads"], charts={"threads_weekly": {"error": "нет снимка"}}))
    content = out["charts"]["content"]
    assert out["errors"] == [] and "Threads: просмотры по неделямнет данных: нет снимка" in content, content
    assert "Постов в неделю" not in content, content
    hidden = _render_in_node(_page(["threads"], charts={"threads_weekly": _threads_rows()}),
                             STORE=json.dumps({"hidden": ["threads"]}))
    assert hidden["errors"] == [] and "Threads:" not in hidden["charts"]["content"], hidden["charts"]
    assert "все карточки скрыты фильтром" in hidden["cards"]["content"], hidden["cards"]
    missing = _render_in_node(_page(["threads"], charts={"followers_daily": {}}))
    assert missing["errors"] == [] and "Threads:" not in missing["charts"]["content"], missing["charts"]


@needs_node
def test_threads_card_without_pulse_and_post_metrics():
    """У Threads пульса нет (pulse = null): карточки без строки пульса — та же карточка, без пустой плашки.
    Метрики поста — готовыми подписями из data.json."""
    period = {"7": [{"label": "просмотры", "value": 640}], "30": [], "90": []}
    card = dict(_card(), title="Threads", handle="@example_user", period=period, captured_at=None)
    metrics = [{"label": "просмотры", "value": 640}, {"label": "взаимодействия", "value": 30},
               {"label": "на 1000 просмотров", "value": 46.9}]
    post = {"date": "2026-10-16T03:00:00+00:00", "text": "Пример поста 1",
            "url": "https://www.threads.com/@example_user/post/abc", "metrics": metrics}
    out = _render_in_node(_page(["threads"], cards={"threads": card}, posts={"threads": [post]}))
    assert out["errors"] == [] and out["statusLine"] is None, out
    assert out["cards"]["content"] == ("Threads@example_user818+7 за 7 днейвчера +1сегодня +1нет точек за 7 дней"
                                       "за 7 днейпросмотры640обновлено —"), out["cards"]["content"]
    posts = out["posts"]["content"]
    assert "16.10 10:00 · просмотры 640 · взаимодействия 30 · на 1000 просмотров 46,9" in posts, posts
    with_pulse = dict(card, pulse={"label": "карма", "value": 23, "hint": "61 голос"})
    out = _render_in_node(_page(["threads"], cards={"threads": with_pulse}))
    assert "просмотры640карма: 23 · 61 голособновлено —" in out["cards"]["content"], out["cards"]["content"]


# --- переключатель «подписчики | просмотры» на карточке ---

def _views(label="просмотры", end="2026-10-19", total7=640, change7=0.35, days=(("2026-10-18", 300), ("2026-10-19", 340))):
    """Режим «просмотры» карточки (blocks.views_part); числа < 1000 — разделитель групп зависит от ICU."""
    return {"label": label, "end": end, "total": {"7": total7, "30": 900, "90": 960},
            "change": {"7": change7, "30": None, "90": None},
            "days": [list(d) for d in days], "spark": [[d, v] for d, v in days]}


def _modes_data(**over) -> dict:
    cards = {"threads": dict(_card(), title="Threads", handle="@example_user", audience=204, views=_views()),
             "telegram": dict(_card(), views=_views(change7=-0.125)),
             "youtube": dict(_card(), title="YouTube", handle="@example_channel", audience=24,
                             views=_views(end="2026-10-16", change7=None, days=(("2026-10-15", 20), ("2026-10-16", 30)))),
             "instagram": dict(_card(), title="Instagram", handle="@example_user", audience=950,
                               views=_views(label="охват", change7=0.0)),
             "linkedin": dict(_card(), title="LinkedIn", handle="in/example-person", audience=812, views=None)}
    cards.update(over)
    return {"generated_at": "2026-10-20T05:00:00+00:00", "today": "2026-10-20",
            "order": ["threads", "telegram", "instagram", "youtube", "linkedin"], "cards": cards}


def _card_text(out: dict, i: int) -> str:
    return out["cards"]["panels"][i]["content"]


@needs_node
def test_card_modes_default_per_platform_and_no_toggle_without_views():
    """По умолчанию: Threads, Instagram, YouTube — просмотры (охват), Telegram — подписчики; у LinkedIn
    (views = null) переключателя нет. Режим просмотров: сумма за период, % к прошлым дням, два дня ряда."""
    out = _render_in_node(_modes_data())
    assert out["errors"] == [] and out["statusLine"] is None, out
    threads, telegram, instagram, youtube, linkedin = (_card_text(out, i) for i in range(5))
    assert "Threads@example_userподписчикипросмотры640+35 % к прошлым 7 дням" in threads, threads
    assert "просмотры за 7 дней" in threads and "позавчера" not in threads, threads
    assert "18.10 300" in threads and "вчера 340" in threads, threads          # 19.10 = вчера от 20.10
    assert "подписчикипросмотры818+7 за 7 дней" in telegram and "вчера +1" in telegram, telegram
    assert "подписчикиохват640" in instagram and "0 % к прошлым 7 дням" in instagram, instagram
    assert "охват за 7 дней" in instagram, instagram
    assert "— к прошлым 7 дням" in youtube and "просмотры за 7 дней" in youtube, youtube
    assert "15.10 20" in youtube and "16.10 30" in youtube and "вчера" not in youtube, youtube   # Analytics отстаёт
    assert "подписчики" not in linkedin and "812+7 за 7 дней" in linkedin, linkedin


@needs_node
def test_card_modes_restored_from_storage_and_junk_ignored():
    """Выбор из localStorage побеждает умолчание; неизвестный режим и чужой ключ — мимо, остальное
    состояние (период) читается как раньше. Сохранённые «просмотры» у карточки без views — подписчики."""
    store = json.dumps({"period": "7", "cardModes": {"threads": "followers", "telegram": "views",
                                                     "youtube": "bogus", "linkedin": "views", "x": "views"}})
    out = _render_in_node(_modes_data(), STORE=store)
    assert out["errors"] == [], out
    threads, telegram, _, youtube, linkedin = (_card_text(out, i) for i in range(5))
    assert "подписчикипросмотры204+7 за 7 дней" in threads, threads
    assert "подписчикипросмотры640−13 % к прошлым 7 дням" in telegram, telegram        # −0,125 -> −13 %
    assert "просмотры за 7 дней" in youtube and "16.10 30" in youtube, youtube        # bogus -> по умолчанию
    assert "812+7 за 7 дней" in linkedin, linkedin


@needs_node
def test_card_views_broken_or_error_falls_back_to_followers():
    data = _modes_data(threads=dict(_card(), title="Threads", audience=204, views={"error": "KeyError: x"}),
                       youtube=dict(_card(), title="YouTube", audience=24, views=["мусор"]))
    out = _render_in_node(data)
    assert out["errors"] == [], out
    assert "подписчики" not in _card_text(out, 0) and "204+7 за 7 дней" in _card_text(out, 0)
    assert "подписчики" not in _card_text(out, 3) and "24+7 за 7 дней" in _card_text(out, 3)


@needs_node
def test_card_mode_click_saves_choice_and_redraws():
    """Клик «подписчики» на карточке Threads (по умолчанию — просмотры): выбор уходит в localStorage
    вместе с остальным состоянием, карточка перерисована в подписчиках, соседние не тронуты."""
    out = _render_in_node(_modes_data(), CLICK="подписчики")
    assert out["errors"] == [], out
    key, value = out["stored"][-1]
    saved = json.loads(value)
    assert key == "social-dashboard:v1" and saved == {"period": "7", "followersMode": "day", "hidden": [],
                                                      "cardModes": {"threads": "followers"}}, saved
    assert "подписчикипросмотры204+7 за 7 дней" in _card_text(out, 0), _card_text(out, 0)
    assert "подписчикиохват640" in _card_text(out, 2)


@needs_node
def test_card_views_change_never_minus_zero_or_infinite():
    data = _modes_data(threads=dict(_card(), title="Threads", audience=204, views=_views(change7=-0.004)),
                       youtube=dict(_card(), title="YouTube", audience=24, views=_views(change7=1e308)))
    out = _render_in_node(data)
    assert out["errors"] == [], out
    assert "6400 % к прошлым 7 дням" in _card_text(out, 0) and "−0" not in _card_text(out, 0), _card_text(out, 0)
    assert "640— к прошлым 7 дням" in _card_text(out, 3) and "Infinity" not in _card_text(out, 3), _card_text(out, 3)


@needs_node
@pytest.mark.parametrize("change, shown", [
    (20.289, "в 21 раз больше, чем за прошлые 7 дней"),     # вирусная неделя: в 21 раз больше прошлой
    (542.1667, "в 543 раза больше, чем за прошлые 7 дней"),  # почти пустая прошлая неделя
    (9.0, "в 10 раз больше, чем за прошлые 7 дней"),         # порог — ровно в 10 раз
    (8.6, "+860 % к прошлым 7 дням"),                        # ниже порога — проценты
    (-0.95, "−95 % к прошлым 7 дням"),                       # падение — всегда проценты
])
def test_card_views_big_growth_shown_as_times(change, shown):
    out = _render_in_node(_modes_data(threads=dict(_card(), title="Threads", audience=204, views=_views(change7=change))))
    assert out["errors"] == [], out
    assert "640" + shown in _card_text(out, 0), _card_text(out, 0)


@needs_node
def test_card_spark_has_three_dates_start_middle_end():
    """Под линией карточки — три даты окна: начало, середина, конец (и в режиме просмотров, и подписчиков).
    Линия — за выбранный период: на 30 днях все 30 точек spark, на 7 — последние 7, подпись для диктора
    с тем же периодом: переключатель меняет и цифры, и линию."""
    days = [f"2026-09-{d}" for d in range(21, 31)] + [f"2026-10-{d:02d}" for d in range(1, 21)]   # 30 дней
    views = dict(_views(), spark=[[d, i] for i, d in enumerate(days)])
    data = _modes_data(threads=dict(_card(), title="Threads", audience=204, views=views),
                       telegram=dict(_card(), spark=[[d, 500 + i] for i, d in enumerate(days)]))
    dates = lambda texts: [t for t in texts if re.fullmatch(r"\d\d\.\d\d", t)]
    for period, shown in (("30", ["21.09", "05.10", "20.10"]), ("7", ["14.10", "17.10", "20.10"])):
        out = _render_in_node(data, STORE=json.dumps({"period": period}))
        assert out["errors"] == [], out
        threads, telegram = out["cards"]["panels"][0]["text"], out["cards"]["panels"][1]["text"]
        assert dates(threads) == shown, (period, threads)
        assert dates(telegram) == shown, (period, telegram)
        labels = out["cards"]["ariaLabels"]
        assert f"просмотры за {period} дней" in labels and f"подписчики за {period} дней" in labels, labels


@needs_node
def test_card_spark_week_without_points_says_seven_days():
    """В последних 7 днях spark нет ни одной точки (месяц был, неделя пустая) -> заглушка «за 7 дней»,
    а не линия по старым дням и не «за 30 дней»."""
    days = [f"2026-09-{d}" for d in range(21, 31)] + [f"2026-10-{d:02d}" for d in range(1, 21)]   # 30 дней
    views = dict(_views(), spark=[[d, 100 if i < 23 else None] for i, d in enumerate(days)])
    data = _modes_data(threads=dict(_card(), title="Threads", audience=204, views=views))
    week = _render_in_node(data)                                          # по умолчанию — 7 дней
    assert week["errors"] == [] and "нет точек за 7 дней" in _card_text(week, 0), _card_text(week, 0)
    month = _render_in_node(data, STORE=json.dumps({"period": "30"}))
    assert "нет точек" not in _card_text(month, 0), _card_text(month, 0)


@needs_node
def test_card_spark_hover_shows_nearest_known_day():
    """Наведение на линию карточки: подпись «дата: значение» у ближайшего известного дня (дыры
    пропускаются), у правого края подпись — влево от черты; увели мышь — подпись скрыта."""
    days = [f"2026-09-{d}" for d in range(21, 31)] + [f"2026-10-{d:02d}" for d in range(1, 21)]   # 30 дней
    spark = [[d, None if 10 <= i <= 19 else 100 + i] for i, d in enumerate(days)]           # дыра 01–10.10
    views = dict(_views(), spark=spark)
    # 320 px, поля по 6: x(i) = 6 + i · 308 / 29 -> 6 = 21.09, 314 = 20.10, 160 ≈ i 14.5 (в дыре) -> 19 ближе
    out = _render_in_node(_modes_data(threads=dict(_card(), title="Threads", audience=204, views=views)),
                          HOVER="6,314,170", HOVER_OUT="1", STORE=json.dumps({"period": "30"}))
    assert out["errors"] == [], out
    h = out["hovered"]
    assert h[0] == [{"text": "21.09: 100", "anchor": "start"}], h
    assert h[1] == [{"text": "20.10: 129", "anchor": "end"}], h
    assert h[2] == [{"text": "11.10: 120", "anchor": "end"}], h                           # ближайший известный
    assert h[3] == [], h                                                                     # увели мышь
    assert not any(t.endswith(": 129") for t in out["cards"]["titles"]), out["cards"]["titles"]   # без <title> у точек


@needs_node
def test_card_spark_gap_stays_a_gap_and_hover_shows_only_known_days():
    """Дыра в ряду (дни сбоя сбора) остаётся дырой: линия идёт только через известные дни, ничего не
    достраивается; наведение на дыру показывает ближайший известный день, без «≈» и «оценки»."""
    days = [f"2026-09-{d}" for d in range(21, 31)] + [f"2026-10-{d:02d}" for d in range(1, 21)]   # 30 дней
    spark = [[d, None if 10 <= i <= 19 else 100 + i] for i, d in enumerate(days)]           # дыра 01–10.10
    views = dict(_views(), spark=spark)
    # x(i) = 6 + i · 308 / 29: 59 ≈ i 5 (известный), 170 ≈ i 15.4 — в дыре: ближайший известный — i 20 (11.10)
    out = _render_in_node(_modes_data(threads=dict(_card(), title="Threads", audience=204, views=views)),
                          HOVER="59,170", STORE=json.dumps({"period": "30"}))
    assert out["errors"] == [], out
    texts = [[l["text"] for l in h] for h in out["hovered"]]
    assert texts == [["26.09: 105"], ["11.10: 120"]], texts
    assert "оценка" not in out["cards"]["content"] and "≈" not in out["cards"]["content"], out["cards"]["content"]


@needs_node
def test_followers_chart_hover_lists_every_platform_with_a_point():
    """«Подписчики, день ко дню», режим «всего»: наведение — дата и строка на каждую площадку, у которой
    в этот день есть точка; площадка без точки в этот день в подписи не появляется."""
    dates = [f"2026-10-{d}" for d in range(14, 21)]                     # 7 дней: x = 0..6
    store = json.dumps({"followersMode": "total"})
    data = {"generated_at": "2026-10-20T00:00:00+00:00", "today": "2026-10-20", "order": ["threads", "telegram"],
            "charts": {"followers_daily": {
                "threads": [[d, 200 + i] for i, d in enumerate(dates)],
                "telegram": [[d, None if i == 6 else 590 + i] for i, d in enumerate(dates)]}}}
    # 320 px: x(i) = 40 + i · 270 / 6 -> 40 = 14.10, 310 = 20.10 (у Telegram точки нет)
    out = _render_in_node(data, STORE=store, HOVER_IN="followers", HOVER="40,310")
    assert out["errors"] == [], out
    first, last = ([l["text"] for l in h] for h in out["hovered"])
    assert first == ["14.10", "Threads: 200", "Telegram: 590"], first
    assert last == ["20.10", "Threads: 206"], last
    assert out["followers"]["titles"] == [], out["followers"]["titles"]     # родных подсказок у точек нет


# --- плотность карточки: «за период» колонками, 🔥 серия ---

@needs_node
def test_card_period_metrics_in_a_row_link_on_value_and_text_hint_below():
    """«За 7 дней» — колонки «подпись, число» в строку. Подсказка-ссылка (лучший пост) — ссылка на самом
    числе, без адреса текстом; текстовая подсказка — сноской под строкой."""
    period = [{"label": "прирост", "value": 7}, {"label": "просмотры канала", "value": 640},
              {"label": "лучший пост недели", "value": 312, "hint": "https://t.me/example_channel/42"},
              {"label": "постов", "value": 3, "hint": "не меньше: история постов неполная"}]
    data = _page(["telegram"], cards={"telegram": dict(_card(), period={"7": period, "30": [], "90": []})})
    out = _render_in_node(data)
    assert out["errors"] == [], out
    content = out["cards"]["content"]
    assert "за 7 днейприрост7просмотры канала640лучший пост недели312постов3постов: не меньше" in content, content
    assert out["cards"]["links"] == [{"href": "https://t.me/example_channel/42", "text": "312"}], out["cards"]["links"]
    assert "t.me/example_channel/42" not in content, content


@needs_node
def test_period_window_longer_than_history_is_dash_with_reason():
    """Окно длиннее истории (Хабр: просмотры и комментарии, Instagram: сторис): в «за период» — «—» и сноска с
    причиной, а не число за меньший срок; сверху в режиме «просмотры» — «—» и у суммы, и у изменения."""
    note = "история копится с 10.10 — окно 30 дней заполнится к 08.11"
    period = [{"label": "просмотры", "value": None, "hint": note}, {"label": "публикаций", "value": 2, "hint": None},
              {"label": "комментарии", "value": None, "hint": note}]
    habr = dict(_card(), title="Хабр", handle="@example_user", period={"7": [], "30": period, "90": []},
                views=_views(total7=700, change7=None))
    habr["views"]["total"]["30"] = None
    stories = [{"label": "сторис", "value": None, "hint": "считаются с 12.10 — окно длиннее"}]
    insta = dict(_card(), title="Instagram", handle="@example_user", period={"7": [], "30": stories, "90": []})
    out = _render_in_node(_page(["habr", "instagram"], cards={"habr": habr, "instagram": insta}),
                          STORE=json.dumps({"period": "30"}))
    assert out["errors"] == [], out
    text = _card_text(out, 0)
    assert "подписчикипросмотры—— к прошлым 30 дням" in text, text
    assert (f"за 30 днейпросмотры—публикаций2комментарии—просмотры: {note}комментарии: {note}") in text, text
    assert "за 30 днейсторис—сторис: считаются с 12.10 — окно длиннее" in _card_text(out, 1), _card_text(out, 1)


@needs_node
def test_card_streak_badge_or_days_without_post():
    """🔥 серия у названия вместо строки «дней с поста»: серия идёт — «🔥 N» (сегодня поста ещё нет —
    подсказка об этом); серии нет — «N дня без поста»; ничего не известно — ничего."""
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
    assert "YouTube@c4 дня без поста" in youtube and "🔥" not in youtube, youtube
    assert "🔥" not in linkedin and "без поста" not in linkedin, linkedin
    assert "5 дней подряд с постом" in out["cards"]["attrTitles"], out["cards"]["attrTitles"]
    assert "3 дня подряд с постом · сегодня поста ещё нет" in out["cards"]["attrTitles"], out["cards"]["attrTitles"]
    assert "дней с поста" not in out["cards"]["content"], out["cards"]["content"]


# --- своя метрика: карточка m_<имя> после площадок ---

def _metric_card(**over) -> dict:
    """Карточка своей метрики (blocks.metrics.card): card_base плюс kind, audience_label, link; прирост — в period."""
    delta = {"7": 5, "30": 20, "90": None}
    card = dict(_card(), title="Рассылка", handle="", audience=365, delta=delta, kind="metric",
                audience_label="подписчики рассылки", link="https://example.com/newsletter",
                period={w: [{"label": "прирост", "value": v, "hint": None}] for w, v in delta.items()},
                views=None, streak=None, days_since_post=None,
                notes=["снимки идут с 25.07.2026: прирост за 90 дней появится, когда история покроет окно"])
    card.update(over)
    return card


def _metric_page(metric=None, **over) -> dict:
    """Telegram и своя метрика m_newsletter: посты, сводка и графики — только у площадки."""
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
    """Своя метрика — карточка после площадок: название, ссылка, подпись числа и прирост — из data.json;
    переключателя «просмотры» нет, в постах, общем графике подписчиков, сводке и выходе контента её нет."""
    out = _render_in_node(_metric_page())
    assert out["errors"] == [] and out["statusLine"] is None, out
    assert out["chips"]["content"] == "TelegramРассылка", out["chips"]
    metric = _card_text(out, 1)
    assert metric.startswith("Рассылкаexample.com/newsletter365подписчики рассылки+5 за 7 днейвчера +1сегодня +1"), metric
    assert "за 7 днейприрост5" in metric and "снимки идут с 25.07.2026" in metric, metric
    assert {"href": "https://example.com/newsletter", "text": "example.com/newsletter"} in out["cards"]["links"]
    assert out["cards"]["pressed"] == [], out["cards"]["pressed"]                     # переключателя нет
    assert [p["content"].split("Пример")[0] for p in out["posts"]["panels"]] == ["Telegram"], out["posts"]
    for section in ("posts", "followers", "summary", "charts"):
        assert "Рассылка" not in out[section]["content"], (section, out[section]["content"])
    quarter = _card_text(_render_in_node(_metric_page(), STORE=json.dumps({"period": "90"})), 1)
    assert "365подписчики рассылки— за 90 дней" in quarter and "за 90 днейприрост—" in quarter, quarter


@needs_node
@pytest.mark.parametrize("link", ["http://example.com/x", "javascript:alert(1)", "https://", None, 5])
def test_metric_link_only_https(link):
    """Ссылка метрики — только https: остальное не ссылка и не текст (адрес мог прийти мусором)."""
    out = _render_in_node(_metric_page(_metric_card(link=link)))
    assert out["errors"] == [] and out["cards"]["links"] == [], out["cards"]["links"]
    assert _card_text(out, 1).startswith("Рассылка365"), _card_text(out, 1)


@needs_node
@pytest.mark.parametrize("label", [None, "  ", 5, "absent"])
def test_metric_label_fallback(label):
    """Подписи числа в данных нет или она мусор — «значение»: имени метрики страница не знает."""
    card = _metric_card(audience_label=label, spark=[[d, 360 + i] for i, d in enumerate(_days_back(7))])
    if label == "absent":
        del card["audience_label"]
    out = _render_in_node(_metric_page(card))
    assert out["errors"] == [] and "365значение+5 за 7 дней" in _card_text(out, 1), _card_text(out, 1)
    assert "значение за 7 дней" in out["cards"]["ariaLabels"], out["cards"]["ariaLabels"]


@needs_node
def test_fractional_metric_keeps_significant_digits():
    """Дробная своя метрика (docs/metrics.md: «целое или дробное») печатается как есть: меньше 1 — до трёх
    значащих цифр, от 1 — до двух знаков после запятой; хвост плавающей запятой отрезан, что округлилось
    до нуля, — «0» без знака. Раньше доля 0,034 печаталась «0», прирост — «+0», «вчера −0»."""
    noisy = 0.034 - 0.03                                                   # 0.0040000000000000036 из вычитания
    share = _metric_card(audience=0.034, audience_label="доля", delta={"7": noisy, "30": None, "90": None},
                         yesterday=-0.003, today=1e-25,
                         period={"7": [{"label": "прирост", "value": noisy, "hint": None}], "30": [], "90": []})
    text = _card_text(_render_in_node(_metric_page(share)), 1)
    assert "0,034доля+0,004 за 7 днейвчера −0,003сегодня 0нет точек" in text, text
    assert "за 7 днейприрост0,004" in text, text
    money = _metric_card(audience=4.85, audience_label="рейтинг", delta={"7": 1234.56, "30": -0.25, "90": None},
                         yesterday=46.9, today=-2)
    out = _render_in_node(_metric_page(money))
    assert out["errors"] == [], out
    assert re.search(r"4,85рейтинг\+1\s?234,56 за 7 днейвчера \+46,9сегодня −2", _card_text(out, 1)), _card_text(out, 1)
    month = _card_text(_render_in_node(_metric_page(money), STORE=json.dumps({"period": "30"})), 1)
    assert "4,85рейтинг−0,25 за 30 дней" in month, month


@needs_node
def test_fractional_daily_metric_steps_and_line_hover():
    """Дробная своя метрика с планом daily (по умолчанию): «сутками раньше» и «за сутки» — с дробной частью,
    крошечный шаг не печатается «0»; наведение на её линию — дробное значение дня, без хвоста плавающей запятой."""
    spark = [[d, round(0.028 + 0.001 * i, 3)] for i, d in enumerate(_days_back(7))]       # 0,028 … 0,034
    share = _metric_card(audience=0.034, audience_label="доля", delta={"7": 0.006, "30": None, "90": None},
                         cadence="daily", step_end="2026-10-20", yesterday=0.012, today=-0.0005, spark=spark)
    # 320 px, поля 6: последняя точка — у правого края
    out = _render_in_node(_metric_page(share), HOVER="314")
    assert out["errors"] == [], out
    text = _card_text(out, 1)
    assert "0,034доля+0,006 за 7 днейсутками раньше +0,012за сутки −0,0005" in text, text
    assert [l["text"] for l in out["hovered"][0]] == ["20.10: 0,034"], out["hovered"]


@needs_node
def test_metric_key_in_filter_and_saved_state():
    """Фильтр принимает ключ метрики: сохранённое скрытие прячет карточку, чип отжат; клик по чипу
    возвращает карточку и сохраняет состояние без ключа."""
    store = json.dumps({"hidden": ["m_newsletter"]})
    out = _render_in_node(_metric_page(), STORE=store)
    assert out["errors"] == [] and len(out["cards"]["panels"]) == 1, out["cards"]
    assert out["chips"]["pressed"] == ["Telegram"], out["chips"]
    out = _render_in_node(_metric_page(), STORE=store, CLICK="Рассылка", CLICK_IN="chips")
    assert out["errors"] == [] and json.loads(out["stored"][-1][1])["hidden"] == [], out["stored"]
    assert len(out["cards"]["panels"]) == 2 and "подписчики рассылки" in _card_text(out, 1), out["cards"]


@needs_node
def test_page_with_only_a_metric():
    """В order только своя метрика: карточка и здоровье есть, а сводки, общего графика, графиков площадок
    и постов нет вовсе — вместе с заголовками: им не о чем говорить."""
    health = [{"key": "metric-newsletter", "title": "Рассылка", "captured_at": "2026-10-20T00:00:00+00:00",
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
    assert out["chips"]["content"] == "Рассылка" and len(out["cards"]["panels"]) == 1, out["cards"]
    assert "подписчики рассылки" in out["cards"]["content"], out["cards"]["content"]
    for block, box in (("summary", "summary"), ("followers-block", "followers"), ("charts-block", "charts"),
                       ("posts-block", "posts")):
        assert out[block]["hidden"] and out[box]["content"] == "", (block, out[box]["content"])
    assert "Рассылка" in out["health"]["content"], out["health"]["content"]
    # та же страница с площадкой — разделы снова видны
    both = _render_in_node(_metric_page())
    assert not any(both[b]["hidden"] for b in ("summary", "followers-block", "charts-block", "posts-block")), both


@needs_node
def test_page_without_any_source_says_what_to_do():
    """Ничего не включено: вместо пустых разделов — подсказка в карточках и в здоровье."""
    out = _render_in_node(_page([], site=None, apify=None, health=[]))
    assert out["errors"] == [] and out["statusLine"] is None, out
    assert out["cards"]["content"] == "ни одной площадки и своей метрики: включите источник в config.toml", out["cards"]
    assert not out["cards"]["hidden"], out["cards"]
    assert out["health"]["content"] == "ни один источник не включён", out["health"]
    assert out["posts-block"]["hidden"] and out["followers-block"]["hidden"], out


@needs_node
def test_page_with_only_the_site_does_not_ask_to_enable_a_source():
    """Включён только сайт: карточек нет, и ряд карточек скрыт — без просьбы «включите источник», которая
    отправила бы человека чинить то, что работает. Раздел «Сайт» и здоровье рисуются как обычно."""
    health = [_health_row(key="ga4", title="Сайт — Google Analytics 4")]
    data = dict(_site_data(), order=[], health=health)
    out = _render_in_node(data)
    assert out["errors"] == [] and out["statusLine"] is None, out
    assert out["cards"]["hidden"] and out["cards"]["content"] == "", out["cards"]
    assert "включите источник" not in json.dumps(out, ensure_ascii=False), out
    assert not out["site-block"]["hidden"] and "посетители120" in out["site"]["content"], out["site"]
    assert "Сайт — Google Analytics 4" in out["health"]["content"], out["health"]


# --- настоящая сборка: render.build на фикстуре all -> data.json -> страница ---

def _day_label(d: str) -> str:
    """"2026-10-18" -> "18.10", как dayLabel в app.js."""
    return f"{d[8:10]}.{d[5:7]}"


@needs_node
def test_real_build_renders_without_errors(ctx_all):
    """Всё, что собирает рендер, страница рисует без исключений: заголовок из ui, кнопки по окнам рендера,
    по карточке, чипу и панели постов на каждую площадку order."""
    import render
    data = json.loads(json.dumps(render.build(ctx_all), ensure_ascii=False))
    out = _render_in_node(data)
    assert out["errors"] == [] and out["statusLine"] is None, out
    assert out["docTitle"] == data["ui"]["title"], out["docTitle"]
    assert out["period"]["content"] == "".join(f"{w} дней" for w in data["ui"]["windows"]), out["period"]
    assert len(out["cards"]["panels"]) == len(data["order"]) == len(out["posts"]["panels"]), data["order"]
    assert len(out["chips"]["panels"]) == len(data["order"]), out["chips"]


@needs_node
def test_habr_card_and_posts_from_real_build(ctx_all):
    """Блок -> data.json -> страница: карточка Хабра с аккаунтом, по умолчанию «просмотры», сноски профиля;
    в «Последних постах» — публикации Хабра ссылками. Снимки Хабра — из его собственной фикстуры
    (data.publications): они в том формате, который читает блок."""
    import render
    shutil.copyfile(FIXTURES / "habr" / "habr.jsonl", ctx_all.data_dir / "habr.jsonl")
    data = json.loads(json.dumps(render.build(ctx_all), ensure_ascii=False))
    card = data["cards"]["habr"]
    out = _render_in_node(data)
    assert out["errors"] == [], out
    habr = _card_text(out, data["order"].index("habr"))
    assert habr.startswith("Хабр" + card["handle"]), habr
    assert "подписчики" + card["views"]["label"] in habr, habr                 # переключатель, режим просмотров
    assert card["notes"] and all(note in habr for note in card["notes"]), (card["notes"], habr)
    pulse = card.get("pulse")
    assert (pulse["label"] + ": " in habr) if pulse else ("пульс" not in habr), (pulse, habr)
    posts = [p for p in data["posts"]["habr"] if isinstance(p, dict)]
    assert posts, data["posts"]["habr"]
    links = {link["href"] for link in out["posts"]["links"]}
    assert {p["url"] for p in posts} <= links, links
    assert all((p["text"] or "пост без текста") in out["posts"]["content"] for p in posts), out["posts"]["content"]


@needs_node
def test_site_from_real_build_is_not_a_platform(ctx_all):
    """Блок -> data.json -> страница на фикстуре all: плитки, график, списки; сайта нет среди чипов,
    карточек, общего графика и выхода контента."""
    import render
    data = json.loads(json.dumps(render.build(ctx_all), ensure_ascii=False))
    site = data["site"]
    out = _render_in_node(data, HOVER_IN="site", HOVER="310")      # 310 = правый край: последний день ряда
    assert out["errors"] == [] and out["statusLine"] is None, out
    assert not out["site-block"]["hidden"], out["site-block"]
    content = out["site"]["content"]
    assert content.startswith(site["host"] + "· данные по " + _day_label(site["end"])), content
    assert all(k["label"] in content for k in site["kpi"]["7"]), content
    assert all(r["label"] in content for r in site["sources"]["7"]), content
    assert all(r["path"] in content for r in site["pages"]["7"] if r["path"] != "/"), content
    assert {"href": site["url"], "text": site["host"]} in out["site"]["links"], out["site"]["links"]
    hover = [l["text"] for l in out["hovered"][0]]
    assert hover[0] == _day_label(site["series"]["users"][-1][0]), hover
    assert hover[1].startswith("посетители: ") and hover[2].startswith("сессии: "), hover
    for section in ("chips", "cards", "followers", "summary"):
        assert "Сайт" not in out[section]["content"] and site["host"] not in out[section]["content"], section


# --- раздел «Сайт» (Google Analytics 4): не площадка, по общему переключателю периода ---

def _css_section(marker: str) -> str:
    """Кусок style.css от комментария-заголовка раздела до следующего «/* ──»."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    start = css.index(marker)
    end = css.find("/* ──", start + len(marker))
    return css[start:end if end != -1 else len(css)]


def test_site_section_after_cards_before_followers():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert "<h2>Сайт</h2>" in html
    assert html.index('id="cards"') < html.index('id="site"') < html.index("<h2>Подписчики, день ко дню</h2>")


def test_site_css_long_kpi_label_wraps_and_list_caption_keeps_margin():
    """Сырое имя события (через «_», до 40 символов) переносится внутри плитки, а не выталкивает её за край
    страницы; отступ подписи списков не перебивает .caption, объявленный ниже по файлу."""
    css = _css_section("/* ── сайт (Google Analytics 4)")
    assert re.search(r"^\.kpi \{[^}]*grid-template-columns: minmax\(0, 1fr\)", css, flags=re.M)
    assert re.search(r"^\.kpi \.label \{[^}]*overflow-wrap: anywhere", css, flags=re.M)
    assert re.search(r"^\.caption\.site-cap \{[^}]*margin: 0 0 8px", css, flags=re.M)


def _contrast(fg: str, bg: str) -> float:
    """Контраст двух цветов «#rrggbb» по формуле WCAG 2.x."""
    def lum(h: str) -> float:
        c = [int(h[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        c = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in c]
        return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]
    hi, lo = sorted((lum(fg), lum(bg)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_text_colors_contrast_on_every_surface():
    """Каждый цвет текста страницы на каждом её фоне — не ниже 4,5:1 (WCAG 1.4.3, обычный текст): приглушённый
    текст стоит и на --surface-2 (подсказка пульса, бейдж «нет снимка»). Body красится тем же --bg."""
    css = (WEB / "style.css").read_text(encoding="utf-8")
    root = re.search(r":root \{(.*?)\}", css, flags=re.S).group(1)
    var = dict(re.findall(r"--([\w-]+): (#[0-9a-fA-F]{6});", root))
    assert re.search(r"^body \{[^}]*background: " + var["bg"], css, flags=re.M | re.I)
    for fg in ("text", "text-2", "muted", "up", "down", "site"):
        for bg in ("bg", "surface", "surface-2"):
            assert _contrast(var[fg], var[bg]) >= 4.5, (fg, bg, round(_contrast(var[fg], var[bg]), 2))


def test_site_color_matches_css_and_is_not_a_platform_color():
    """Цвет сайта — один в app.js и style.css (--site) и не совпадает ни с одной площадкой."""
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
    """data.json с одним разделом «Сайт»; числа < 1000 — разделитель групп зависит от ICU."""
    days = [f"2026-10-{d:02d}" for d in range(1, 20)]
    site = {"title": "Сайт", "host": "example.com", "url": "https://example.com/", "end": "2026-10-19",
            "kpi": {"7": [_k("users", "посетители", 120, 100, 0.2),
                          _k("sessions", "сессии", 640, 30, 20.289),
                          _k("engagement", "вовлечённость", 0.6234, 0.6574, -0.034, "share", "108 из 180 сессий"),
                          _k("page_views", "просмотры страниц", 400, 457, -0.125),
                          _k("event:sign_up", "регистрации", 12, 0, None)],
                    "30": [_k("users", "посетители", 420, 0, None),
                           _k("engagement", "вовлечённость", 0.55, None, None, "share")],
                    "90": [_k("users", "посетители", 900, 600, 0.5),
                           _k("engagement", "вовлечённость", 0.58, 0.5, 0.08, "share")]},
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
    """Счётчик — % к прошлому окну, рост от 10 раз — кратностью; доля — в процентах, изменение — «п.п.»;
    prev неизвестен или 0 — «—». «К прошлым N дням» — одной подписью под плитками (в узкой плитке фраза рвалась),
    прошлое окно — в подсказке строки изменения."""
    out = _render_in_node(_site_data())
    assert out["errors"] == [] and out["statusLine"] is None, out
    assert not out["site-block"]["hidden"], out["site-block"]
    content = out["site"]["content"]
    assert "example.com· данные по 19.10· обновлено" in content, content
    assert "посетители120+20 %сессии640в 21 раз больше" in content, content
    assert "вовлечённость62 %−3 п.п.108 из 180 сессий" in content, content
    assert "просмотры страниц400−13 %" in content, content
    assert ("регистрации12—за 7 дней по 19.10 · изменение — к таким же прошлым 7 дням, у вовлечённости — "
            "в процентных пунктах") in content, content
    assert content.count("к таким же прошлым") == 1, content
    titles = out["site"]["attrTitles"]
    assert "прошлые 7 дней: 100" in titles and "прошлые 7 дней: 66 %" in titles and "прошлые 7 дней: 0" in titles, titles
    month = _render_in_node(_site_data(), STORE=json.dumps({"period": "30"}))["site"]["content"]
    assert "посетители420—вовлечённость55 %—за 30 дней по 19.10 · изменение — к таким же прошлым 30 дням" in month, month
    assert "сессии640" not in month, month
    quarter = _render_in_node(_site_data(), STORE=json.dumps({"period": "90"}))["site"]["content"]
    assert ("посетители900+50 %вовлечённость58 %+8 п.п.за 90 дней по 19.10 · изменение — к таким же прошлым "
            "90 дням") in quarter, quarter


@needs_node
def test_site_lists_and_chart():
    """Списки по периоду: источник — сессии · доля (меньше 1 % — «<1 %»), страница — путь ссылкой только с
    https от рендера; пустой список за период — «за период пусто». График — две линии с легендой и наведением,
    за выбранное окно по последний день ряда; ряд короче окна — подпись говорит, за сколько дней данные есть."""
    out = _render_in_node(_site_data(), HOVER_IN="site", HOVER="310")
    assert out["errors"] == [], out
    content = out["site"]["content"]
    assert ("Откуда пришлисессии · доля всех сессий за 7 днейexample.org / referral40 · 22 %"
            "search.example / organic1 · <1 %") in content, content
    assert ("Популярные страницыпросмотры · посетители за 7 дней/example-page/80 · 40//evil.example/x3 · 1"
            "/x2 · 1/y1 · —") in content, content
    assert out["site"]["links"] == [{"href": "https://example.com/", "text": "example.com"},
                                    {"href": "https://example.com/example-page/", "text": "/example-page/"}], out["site"]["links"]
    assert "посетителисессии7 дней по 19.10 · посетители дня" in content, content
    assert [l["text"] for l in out["hovered"][0]] == ["19.10", "посетители: 28", "сессии: 32"], out["hovered"]
    axis = [t for t in _render_in_node(_site_data())["site"]["text"] if re.fullmatch(r"\d\d\.\d\d", t)]
    assert axis == ["13.10", "16.10", "19.10"], axis   # края окна и середина; без наведения — подписи оси одни
    month = _render_in_node(_site_data(), STORE=json.dumps({"period": "30"}))["site"]["content"]
    assert "(direct) / (none)260 · 41 %" in month and "Популярные страницыза период пусто" in month, month
    assert "30 дней по 19.10 (данные за 19 из 30 дней) · посетители дня" in month, month


@needs_node
def test_site_window_before_first_day_is_dash_with_hint_and_gap_on_line():
    """Ресурс GA4 моложе окна 90: плитки окна — «—», а не «нет данных» без причины; подсказка блока у всех плиток
    одна — она одной строкой под плитками и она же причина пустых списков окна (а не «источники не пришли»).
    Дни до первого дня данных (null) на графике — пропуск, а не нули: подпись говорит, за сколько дней данные
    есть, наведение на начало оси показывает первый день данных. Окно 7 того же снимка — как обычно."""
    hint = "данные в GA4 начинаются 01.10 — окно длиннее"
    kpi = dict(_site_data()["site"]["kpi"])
    kpi["90"] = [_k("users", "посетители", None, hint=hint), _k("engagement", "вовлечённость", None, unit="share", hint=hint)]
    days = _days_back(90, "2026-10-19")
    rows = lambda v: [[d, None if d < "2026-10-01" else v] for d in days]
    base = _site_data()["site"]
    data = _site_data(kpi=kpi, series={"users": rows(10), "sessions": rows(12)},
                      sources=dict(base["sources"], **{"90": None}), pages=dict(base["pages"], **{"90": None}))
    out = _render_in_node(data, STORE=json.dumps({"period": "90"}), HOVER_IN="site", HOVER="40")
    assert out["errors"] == [], out
    content = out["site"]["content"]
    assert f"посетители——вовлечённость——{hint}за 90 дней по 19.10" in content, content
    assert f"Откуда пришлинет данных: {hint}" in content and f"Популярные страницынет данных: {hint}" in content, content
    assert content.count(hint) == 3 and "нет данных: итогов" not in content and "не пришли" not in content, content
    assert "90 дней по 19.10 (данные за 19 из 90 дней)" in content, content
    assert [l["text"] for l in out["hovered"][0]] == ["01.10", "посетители: 10", "сессии: 12"], out["hovered"]
    week = _render_in_node(data)["site"]["content"]
    assert "вовлечённость62 %−3 п.п.108 из 180 сессий" in week and hint not in week, week


@needs_node
@pytest.mark.parametrize("site, expected", [
    ({"error": "нет снимка ga4"}, "нет данных: нет снимка ga4"),
    (["oops"], "нет данных: раздел пришёл битым"),
    ("мусор", "нет данных: раздел пришёл битым"),
])
def test_site_error_tile(site, expected):
    data = dict(_site_data(), site=site)
    out = _render_in_node(data)
    assert out["errors"] == [] and out["statusLine"] is None, out
    assert out["site"]["content"] == expected and not out["site-block"]["hidden"], out["site"]


@needs_node
def test_site_missing_or_broken_parts_do_not_break_section():
    """Окон нет (все числа null), источники не пришли, ряд и страницы — мусор, заметки — с мусором: каждая
    часть пишет «нет данных» на своём месте, шапка и заметки рисуются, страница цела."""
    kpi = {"7": [_k("users", "посетители", None), _k("engagement", "вовлечённость", None, unit="share")],
           "30": None, "90": None}
    data = _site_data(kpi=kpi, series="oops", sources={"7": None, "30": None, "90": None}, pages={"7": [None, "x", 5]},
                      end=None, notes=["в последнем снимке не собрались: источники", 5, None])
    out = _render_in_node(data)
    assert out["errors"] == [] and out["statusLine"] is None, out
    content = out["site"]["content"]
    for part in ("example.com· данные по —", "нет данных: итогов за 7 дней нет в снимках",
                 "Посетители и сессии по днямнет данных: ряда по дням нет в data.json",
                 "Откуда пришлинет данных: источники не пришли", "Популярные страницынет данных: список пришёл битым",
                 "в последнем снимке не собрались: источники"):
        assert part in content, (part, content)
    month = _render_in_node(data, STORE=json.dumps({"period": "30"}))
    assert month["errors"] == [] and "нет данных: итогов за 30 дней нет в снимках" in month["site"]["content"], month
    empty = _render_in_node(_site_data(series={"users": [], "sessions": []}))
    assert empty["errors"] == [] and "нет точек за 7 дней" in empty["site"]["content"], empty


@needs_node
def test_cached_old_index_without_site_box_still_renders():
    """Браузер держит старый index.html (без #site) при новом app.js — остальные разделы рисуются."""
    data = dict(_site_data(), health={"error": "проверка"})
    out = _render_in_node(data, DROP_ID="site")
    assert out["errors"] == [] and out["statusLine"] is None and "site" not in out, out
    assert "нет данных: проверка" in out["health"]["content"]


# --- лимит Apify: расход сборщика LinkedIn ---

APIFY_TOKEN = {"key": "main", "title": "Apify", "used_usd": 0.4449, "limit_usd": 5, "share": 0.089,
               "resets_on": "2026-11-27", "warn": None}
APIFY = {"accounts": [APIFY_TOKEN], "captured_at": "2026-10-19T11:30:12+00:00"}


def _apify_page(apify, **flags) -> dict:
    return _render_in_node({"generated_at": "2026-10-20T00:00:00+00:00", "today": "2026-10-20", "order": [],
                            "apify": apify}, **flags)


@needs_node
def test_apify_shows_spent_limit_share_and_reset():
    """Потрачено, лимит, доля, дата сброса — и только: прогноза расхода на странице нет, даже если поле
    forecast_usd пришло в data.json от старого рендера."""
    out = _apify_page({**APIFY, "accounts": [{**APIFY_TOKEN, "forecast_usd": 3.5}]})
    text = out["apify"]["content"]
    assert out["errors"] == [] and not out["apify-block"]["hidden"], out
    assert text.startswith("Apify$0,44из $59 %сброс 27.11"), text
    assert text.count("снимок ") == 1 and "⚠" not in text and "темпе" not in text, text
    assert "$3,50" not in text and "прогноз" not in text, text


@needs_node
def test_apify_reset_in_another_year_shows_year():
    out = _apify_page({**APIFY, "accounts": [{**APIFY_TOKEN, "resets_on": "2027-01-05"}]})
    assert out["errors"] == [] and "сброс 05.01.2027" in out["apify"]["content"], out["apify"]


@needs_node
def test_apify_warning_is_text_with_icon_and_money_has_two_digits():
    warn = {**APIFY_TOKEN, "used_usd": 2.4, "warn": "потрачено больше 80 % лимита"}
    out = _apify_page({**APIFY, "accounts": [warn]})
    assert out["errors"] == [] and "⚠ потрачено больше 80 % лимита" in out["apify"]["content"]
    assert "$2,40" in out["apify"]["content"]


@needs_node
def test_apify_without_reset_keeps_the_rest():
    out = _apify_page({**APIFY, "accounts": [{**APIFY_TOKEN, "resets_on": None}]})
    text = out["apify"]["content"]
    assert out["errors"] == [] and "$0,44" in text and "сброс" not in text


@needs_node
def test_apify_failed_token_is_no_data():
    failed = {"key": "main", "title": "Apify", "error": "последний снимок токен не прочитал"}
    out = _apify_page({**APIFY, "accounts": [failed]})
    assert out["errors"] == [] and "Apifyнет данных: последний снимок токен не прочитал" in out["apify"]["content"]


@needs_node
@pytest.mark.parametrize("apify, text", [({"error": "нет снимка apify"}, "нет данных: нет снимка apify"),
                                         ("мусор", "нет данных: раздел пришёл битым"),
                                         ({"accounts": []}, "нет данных: раздел пришёл битым"),
                                         ({"accounts": ["мусор", None]}, "нет данных: раздел пришёл битым")])
def test_apify_error_tile(apify, text):
    out = _apify_page(apify)
    assert out["errors"] == [] and out["apify"]["content"] == text and not out["apify-block"]["hidden"], out["apify"]


@needs_node
def test_apify_survives_old_index_html_without_container():
    assert _apify_page(APIFY, DROP_ID="apify")["errors"] == []


def test_apify_container_stands_before_health():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert '<div id="apify"></div>' in html and html.index('id="apify"') < html.index('id="health"')
