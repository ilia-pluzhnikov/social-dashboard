/* Dashboard: fetch("data.json") → render. No build step, no libraries, no external requests.
 * Everything from data.json (post texts, labels, error reasons) reaches the DOM only as text:
 * textContent / createElement / setAttribute; the HTML parser is never involved.
 * Any block may arrive as an {"error": "..."} tile: it shows "no data: …", the rest is drawn.
 * The page knows nothing about its owner: title, local day, period windows and language come in data.ui.
 */
(function () {
  "use strict";

  // marks a label for the catalog (tests/test_i18n.py collects it); the label goes through t() where shown
  const N_ = (s) => s;

  const NS = "http://www.w3.org/2000/svg";
  // The built-in list is only a fallback for names and colors: data.order decides which platforms are shown.
  // The colors equal render.COLORS: they are needed when data.json has no colors or junk there.
  const PLATFORMS = ["threads", "telegram", "linkedin", "instagram", "youtube", "bluesky", "habr"];
  const COLORS = {threads: "#ff9f43", telegram: "#4aa3ff", instagram: "#ff5fa2", youtube: "#ff5252", linkedin: "#a78bfa", bluesky: "#a5c3fd", habr: "#e3e35a"};
  const NAMES = {threads: "Threads", telegram: "Telegram", instagram: "Instagram", youtube: "YouTube", linkedin: "LinkedIn", bluesky: "Bluesky", habr: N_("Habr")};
  const DOWN = "#c9a26b", NEED = "#8b93a3", SURFACE = "#171a21", TEXT_2 = "#b3b9c4";
  const DAY_MS = 86400000;
  const STALE_PAGE_H = 2;                   // render runs hourly: older than 2 h means the page is not updating
  const STORE_KEY = "social-dashboard:v1";
  // fallback for data.json without ui (an old render); the windows equal blocks.WINDOWS (a test compares)
  const DEFAULT_TITLE = N_("My dashboard");
  const DEFAULT_WINDOWS = ["7", "30", "90"];
  // A card key is a platform or a custom metric "m_<name>". The page has no list of custom metrics: data.order
  // decides which cards exist, so the filter and the saved state accept any key of this shape
  const KEY_RE = /^[A-Za-z][A-Za-z0-9_]{0,63}$/;
  const METRIC_RE = /^m_[A-Za-z0-9_]{1,62}$/;
  // On a longer window the daily bars and growth are summed by 7 days: 90 bars on a 300 px phone are 3 px
  // each, and neither a bar nor a label can be read. A month by day still reads (about 8 px a day)
  const DAILY_MAX = 31;
  // date labels on lines: no closer than this many px. A phone gets three (the edges and the middle), a wide
  // screen one every few days rather than three dates across a metre of chart
  const TICK_PX = 110;
  const MODES = ["day", "cumulative", "total"];
  const MODE_CAPTION = {
    day: N_("daily growth: the difference from the previous day; a gap means no snapshot on one of the two days"),
    week: N_("growth over 7 days: the sum of the known daily growth; the 7-day spans count back from the last day, so the first may be shorter; \"5 of 7 days\" in the tooltip means the growth is known for only some of the days; a gap means no known day"),
    cumulative: N_("cumulative growth since the first known day of the period"),
    total: N_("total followers"),
  };
  // the toggle of the shared chart; on a long window "day" is summed by 7 days and says so
  const MODE_LABEL = {day: N_("daily growth"), cumulative: N_("cumulative"), total: N_("total")};
  const WEEKLY_LABEL = N_("7-day growth");
  // the top of a card: followers or views (Instagram has reach; the label comes in views.label).
  // The default is what matters more on the platform: Telegram grows by subscribers, the others by views;
  // LinkedIn and Bluesky have no views (views = null), so they have no toggle. The person's choice is kept in
  // localStorage
  const CARD_MODES = ["followers", "views"];
  const DEFAULT_CARD_MODE = {threads: "views", telegram: "followers", instagram: "views", youtube: "views", habr: "views"};
  // Telegram and YouTube call their audience subscribers, the other platforms followers
  const SUBSCRIBERS = ["telegram", "youtube"];
  // index.html is English; once data.json brings the language, its static texts are set by id
  const STATIC_TEXT = {"site-title": N_("Site"), "followers-title": N_("Followers, day by day"),
    "charts-title": N_("Platform charts"), "posts-title": N_("Latest posts"), "apify-title": N_("Apify limit"),
    "health-title": N_("Source health"), "connect-top-title": N_("Connect your first source")};
  const STATIC_LABEL = {period: N_("Period"), chips: N_("Card filter"), summary: N_("Summary"), cards: N_("Cards"),
    mode: N_("Chart mode")};

  let DATA = null;
  // period is null until data.json arrives: the windows come from data.ui, syncPeriod checks the saved one
  const state = {period: null, hidden: new Set(), followersMode: "day", cardModes: {}, connectOpen: null};
  let savedPeriod = null;
  let pending = [];                         // [container, draw(width) → svg|null, placeholder text]
  let lastWidth = 0;

  /* ── state: localStorage only inside try/catch; without it the page works the same ── */

  function loadState() {
    try {
      const saved = JSON.parse(window.localStorage.getItem(STORE_KEY) || "null");
      if (!saved || typeof saved !== "object") return;
      if (typeof saved.period === "string") savedPeriod = saved.period;
      if (MODES.includes(saved.followersMode)) state.followersMode = saved.followersMode;
      if (Array.isArray(saved.hidden)) state.hidden = new Set(saved.hidden.filter(isKey));
      const cm = saved.cardModes;
      if (cm && typeof cm === "object" && !Array.isArray(cm)) {
        for (const p of Object.keys(cm)) if (isKey(p) && CARD_MODES.includes(cm[p])) state.cardModes[p] = cm[p];
      }
    } catch (e) { /* storage unavailable or corrupted: defaults */ }
  }

  function saveState() {
    try {
      window.localStorage.setItem(STORE_KEY, JSON.stringify(
        {period: state.period, followersMode: state.followersMode, hidden: Array.from(state.hidden), cardModes: state.cardModes}));
    } catch (e) { /* private mode, storage blocked: the state lives until reload */ }
  }

  /* ── data.ui: title, local day, period windows, language; junk or no ui gives fallbacks ── */

  const uiOf = () => (DATA && DATA.ui && typeof DATA.ui === "object" && !Array.isArray(DATA.ui) ? DATA.ui : {});

  function pageTitle() {
    const title = uiOf().title;
    return typeof title === "string" && title.trim() ? title.trim() : t(DEFAULT_TITLE);
  }

  // hours from UTC: the range the config accepts; otherwise UTC
  function offsetHours() {
    const h = uiOf().utc_offset_hours;
    return isNum(h) && h >= -12 && h <= 14 ? h : 0;
  }

  // "UTC+7", "UTC-5", "UTC+5:30", "UTC": the label of the local day
  function tzText() {
    const h = offsetHours();
    if (h === 0) return "UTC";
    const m = Math.round(Math.abs(h) * 60);
    return "UTC" + (h > 0 ? "+" : formats().minus) + Math.floor(m / 60) + (m % 60 ? ":" + pad2(m % 60) : "");
  }

  // period windows: whole days as strings, in the order of data.ui.windows, without repeats
  function windows() {
    const raw = uiOf().windows;
    const out = [];
    for (const w of Array.isArray(raw) ? raw : []) {
      const s = typeof w === "number" && Number.isInteger(w) ? String(w) : w;
      if (typeof s === "string" && /^[1-9]\d{0,3}$/.test(s) && !out.includes(s)) out.push(s);
    }
    return out.length ? out : DEFAULT_WINDOWS.slice();
  }

  // the chosen period is one of the windows of data.json; a saved window that is not there gives the first one
  function syncPeriod() {
    const ws = windows();
    const want = state.period || savedPeriod;
    state.period = ws.includes(want) ? want : ws[0];
  }

  /* ── page language: data.ui.language, its catalog in ui.strings and ui.plurals ── */

  // Keys and fallbacks as in socialdash/i18n.py: the key is the English template with {name} placeholders;
  // no translation, or one that does not fit its values, gives the English text. Before data.json: English
  const LANG_RE = /^[a-z]{2,3}(-[A-Za-z0-9]{2,8})?$/;
  // language -> [number of plural forms, n -> index of the form]; a language without a rule uses English
  const PLURAL_RULES = {
    en: [2, (n) => (Math.abs(n) === 1 ? 0 : 1)],
    ru: [3, (n) => {
      const a = Math.floor(Math.abs(n)) % 100, b = a % 10;
      return a > 10 && a < 20 ? 2 : b === 1 ? 0 : b > 1 && b < 5 ? 1 : 2;
    }],
  };
  // language -> number locale, minus, percent, short day, day with year, range dash; the day placeholders
  // are those of i18n.FORMATS. A language without an entry uses the English formats
  const FORMATS = {
    en: {locale: "en-US", minus: "-", percent: "%", day: "{d} {mon}", full: "{d} {mon} {y}", range: " – "},
    ru: {locale: "ru-RU", minus: "−", percent: " %", day: "{dd}.{mm}", full: "{dd}.{mm}.{y}", range: "–"},
  };
  const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

  const lang = () => { const l = uiOf().language; return typeof l === "string" && LANG_RE.test(l) ? l : "en"; };
  const formats = () => own(FORMATS, lang()) || FORMATS.en;
  // a part of the catalog; English, or a junk language, has none
  const catalogPart = (name) => {
    const x = lang() === "en" ? null : uiOf()[name];
    return x && typeof x === "object" && !Array.isArray(x) ? x : {};
  };

  // text with its {name} placeholders filled from vars; a placeholder that vars lack sends the English text
  function fill(text, english, vars) {
    if (!vars) return text;
    let ok = true;
    const put = (s) => s.replace(/\{(\w+)\}/g, (m, name) => {
      if (Object.prototype.hasOwnProperty.call(vars, name)) return String(vars[name]);
      ok = false;
      return m;
    });
    const out = put(text);
    return ok || text === english ? out : put(english);
  }

  // the translation of an English template: t("no data: {reason}", {reason: "…"})
  function t(key, vars) {
    const text = own(catalogPart("strings"), key);
    return fill(typeof text === "string" && text ? text : key, key, vars);
  }

  // the plural form for n: tn(5, "{n} day", "{n} days") → "5 days"; the key is the singular, {n} is fmt(n)
  function tn(n, one, other, vars) {
    const values = Object.assign({n: fmt(n)}, vars);
    const english = PLURAL_RULES.en[1](n) === 0 ? one : other;
    const rule = own(PLURAL_RULES, lang()) || PLURAL_RULES.en, forms = own(catalogPart("plurals"), one);
    const form = Array.isArray(forms) && forms.length === rule[0] ? forms[rule[1](n)] : null;
    return fill(typeof form === "string" && form ? form : english, english, values);
  }

  /* ── formatting ── */

  const isNum = (v) => typeof v === "number" && Number.isFinite(v);
  const isErr = (x) => x !== null && typeof x === "object" && !Array.isArray(x) && "error" in x;
  const pad2 = (n) => String(n).padStart(2, "0");
  const isKey = (p) => typeof p === "string" && KEY_RE.test(p);
  // a value of data.json by key, own fields only: the key "constructor" does not fetch a prototype function
  const own = (o, k) => (o && typeof o === "object" && Object.prototype.hasOwnProperty.call(o, k) ? o[k] : undefined);
  // the sum of the known values; none known → null: "unknown", not 0
  const sumKnown = (vs) => { const k = vs.filter(isNum); return k.length ? k.reduce((a, b) => a + b, 0) : null; };

  // A number in the page language, with its own minus sign, not the one of toLocaleString; what rounds to
  // zero (-0, 1e-25) is "0" without a sign. Decimals: none for a whole number; from 1 up, up to two (rating
  // 4.85, revenue 1,234.56); below 1, up to three significant digits (share 0.034, growth 0.004): a custom
  // metric can be fractional, and one decimal turned 0.034 into "0". The same rounding cuts the
  // floating-point tail (0.0040000000000000036)
  function fmt(v) {
    if (!isNum(v)) return "—";
    const a = Math.abs(v), f = formats();
    const digits = Number.isInteger(a) ? 0 : a >= 1 ? 2 : Math.min(20, 2 - Math.floor(Math.log10(a)));
    const s = a.toLocaleString(f.locale, {maximumFractionDigits: digits});
    return v < 0 && s !== "0" ? f.minus + s : s;
  }

  // with a sign: "+5", "-0.003"; what prints as zero is "0" without a sign, not "+0" or "-0"
  function signed(v) {
    if (!isNum(v)) return "—";
    const s = fmt(Math.abs(v));
    return s === "0" ? "0" : (v > 0 ? "+" : formats().minus) + s;
  }

  // audience growth is green, a fall is muted, never red; the color follows what is printed
  const trend = (v) => (!isNum(v) || fmt(v) === "0" ? "flat" : v > 0 ? "up" : "down");

  // a share of change 0.35 → "+35%", whole percents; unknown → "—". Rounded by magnitude:
  // Math.round(-12.5) = -12, and a rise and a fall by the same share must look the same
  const pctRound = (v) => (isNum(v) ? Math.sign(v) * Math.round(Math.abs(v) * 100) + 0 : null);
  function pct(v) {
    const r = pctRound(v), f = formats();
    if (r === null || !Number.isFinite(r)) return "—";   // ±1e308 · 100 = ±Infinity: junk, not a percent
    return r > 0 ? "+" + fmt(r) + f.percent : r < 0 ? f.minus + fmt(-r) + f.percent : "0" + f.percent;
  }

  // growth of 10 times or more as a multiple: "21 times" reads, "+2,029%" does not; otherwise null
  const TIMES_FROM = 10;
  function timesText(v) {
    // the junk limit of pct(): a share that is Infinity in percent is "—", not "10^306 times"
    if (!isNum(v) || !Number.isFinite(v * 100) || v + 1 < TIMES_FROM) return null;
    return tn(Math.round(v + 1), "{n} time", "{n} times");
  }

  function compact(v) {
    if (!isNum(v)) return "—";
    const a = Math.abs(v);
    if (a >= 1e6) return t("{n}M", {n: fmt(Math.round(v / 1e5) / 10)});
    if (a >= 1e4) return t("{n}K", {n: fmt(Math.round(v / 1e3))});
    return fmt(Math.round(v * 10) / 10);
  }

  // a period window in labels: "7 days", "1 day"
  const daysText = (w) => tn(Number(w), "{n} day", "{n} days");
  // a heading or caption over a window: "last 7 days"
  const periodText = (w) => tn(Number(w), "last {n} day", "last {n} days");
  // after a growth number: "+7 in the last 7 days"
  const inDays = (w) => tn(Number(w), "in the last {n} day", "in the last {n} days");
  // a chart label: "views, last 7 days"
  const whatInDays = (what, w) => tn(Number(w), "{what}, last {n} day", "{what}, last {n} days", {what: what});
  // the placeholder of an empty chart
  const noPoints = (w) => tn(Number(w), "no points in the last {n} day", "no points in the last {n} days");

  const parseTs = (iso) => { const ms = Date.parse(iso); return Number.isFinite(ms) ? ms : null; };

  // "2026-10-19" in a day pattern of FORMATS; not a date → the value as text
  function dayFormat(d, pattern) {
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(d));
    if (!m || !(Number(m[2]) >= 1 && Number(m[2]) <= 12)) return String(d);
    return fill(pattern, pattern, {d: Number(m[3]), dd: m[3], mm: m[2], mon: MONTHS[Number(m[2]) - 1], y: m[1]});
  }

  // "2026-10-19" → "19 Oct": the dates in data.json are already in local days
  const dayLabel = (d) => dayFormat(d, formats().day);

  // like dayLabel, with the year if it is not the current one: "27 Nov", "5 Jan 2027"
  function dateLabel(d) {
    const year = /^(\d{4})-/.exec(String(d));
    return dayFormat(d, year && String(DATA.today || "").slice(0, 4) === year[1] ? formats().day : formats().full);
  }

  // the calendar number of a day for the X axis (a date without time, no time zone shifts)
  const dayNum = (d) => { const ms = Date.parse(String(d) + "T00:00:00Z"); return Number.isFinite(ms) ? Math.round(ms / DAY_MS) : null; };
  const isoDay = (n) => new Date(n * DAY_MS).toISOString().slice(0, 10);
  const dayFromNum = (n) => dayLabel(isoDay(n));

  // A daily series [[date, …]] → exactly n rows through the last date of the series: the chart axis is the whole
  // window. A day missing in the series (a gap, a history shorter than the window, an old data.json) is a row
  // [date] without values: short history shows as an empty start of the axis, not stretched to the full
  // width. A row without a date is skipped
  function lastDays(rows, n) {
    const byDay = new Map();
    for (const r of Array.isArray(rows) ? rows : []) {
      const d = Array.isArray(r) ? dayNum(r[0]) : null;
      if (d !== null) byDay.set(d, r);
    }
    if (!byDay.size || !(n > 0)) return [];
    const last = Math.max.apply(null, Array.from(byDay.keys())), out = [];
    for (let d = last - n + 1; d <= last; d++) out.push(byDay.has(d) ? [isoDay(d)].concat(byDay.get(d).slice(1)) : [isoDay(d)]);
    return out;
  }

  // The 7-day spans of an n-day window: [first, last] index. They count back from the last day, so the last
  // one is exactly the 7 days of the "7 days" window; the first is shorter if 7 does not divide n (90 = 6 + 12 · 7)
  function weekBuckets(n) {
    const out = [];
    for (let b = n - 1; b >= 0; b -= 7) out.unshift([Math.max(0, b - 6), b]);
    return out;
  }

  const rangeLabel = (d0, d1) => (d0 === d1 ? dayLabel(d0) : dayLabel(d0) + formats().range + dayLabel(d1));
  // " (data for 30 of 90 days)": a sum or chart over a window where not every day is known; all known → nothing
  const coverText = (known, n) => (known < n ? " " + tn(n, "(data for {known} of {n} day)", "(data for {known} of {n} days)", {known: known}) : "");
  // the same for a series line of the hover label, where every platform has its own cover: " (5 of 7 days)"
  const weekCover = (known, n) => (known < n ? " " + tn(n, "({known} of {n} day)", "({known} of {n} days)", {known: known}) : "");

  // a day relative to DATA.today: "today", "yesterday", otherwise "19 Oct"
  function dayName(d) {
    const n = dayNum(d), today = dayNum(DATA.today);
    if (n !== null && today !== null && n === today) return t("today");
    if (n !== null && today !== null && n === today - 1) return t("yesterday");
    return dayLabel(d);
  }

  // an ISO moment → "19 Oct 16:10" in local days (data.ui.utc_offset_hours), not in the browser time zone
  function dateTimeLocal(iso) {
    const ms = parseTs(iso);
    if (ms === null) return "—";
    const d = new Date(ms + offsetHours() * 3600000);
    return dayLabel(d.toISOString().slice(0, 10)) + " " + pad2(d.getUTCHours()) + ":" + pad2(d.getUTCMinutes());
  }

  function ago(iso) {
    const ms = parseTs(iso);
    if (ms === null) return "—";
    const min = Math.floor((Date.now() - ms) / 60000);
    if (min < 1) return t("just now");
    if (min < 60) return t("{n} min ago", {n: fmt(min)});
    const h = Math.floor(min / 60);
    return h < 48 ? t("{n} h ago", {n: fmt(h)}) : tn(Math.floor(h / 24), "{n} day ago", "{n} days ago");
  }

  const weekLabel = (w) => { const m = /W(\d+)$/.exec(String(w)); return m ? "W" + m[1] : String(w); };

  // The ISO week of a local date "YYYY-MM-DD", like timeutil.iso_week of the render: {week: "2026-W51",
  // day: 1..7, Monday = 1}. The year of a week is the year of its Thursday: 1 Jan 2027 (a Friday) is 2026-W53
  function isoWeek(d) {
    const n = dayNum(d);
    if (n === null) return null;
    const day = new Date(n * DAY_MS).getUTCDay() || 7, thu = n + 4 - day;
    const year = new Date(thu * DAY_MS).getUTCFullYear();
    return {week: year + "-W" + pad2(Math.floor((thu - Date.UTC(year, 0, 1) / DAY_MS) / 7) + 1), day: day};
  }

  // The week of today (DATA.today) is still in progress: its sum covers the days so far, not seven, and
  // without a mark it looks like a slump. weeks are the week keys of the series ("2026-W51"); no current week → null
  function runningWeek(weeks) {
    const cur = isoWeek(DATA.today), i = cur ? weeks.indexOf(cur.week) : -1;
    if (i < 0) return null;
    return {index: i, tip: " " + t("(in progress, day {day} of 7)", {day: cur.day}),
      caption: "; " + tn(cur.day, "{week} in progress: pale bar, total for {n} day of 7",
        "{week} in progress: pale bar, total for {n} days of 7", {week: weekLabel(cur.week)})};
  }

  // a pale fill and a dashed outline: the bar of a week still in progress; the tooltip and the caption say it in words
  const RUNNING_BAR = {"fill-opacity": 0.4, "stroke-dasharray": "3 2", "stroke-width": 1};
  const barAttrs = (base, running, color) => (running ? Object.assign({stroke: color}, RUNNING_BAR, base) : base);

  /* ── DOM: text only ── */

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = String(text);
    return e;
  }

  function add(parent) {
    for (let i = 1; i < arguments.length; i++) if (arguments[i]) parent.appendChild(arguments[i]);
    return parent;
  }

  const noData = (reason) => el("p", "nodata", t("no data: {reason}", {reason: reason ? String(reason) : t("reason unknown")}));

  // a link only with the https scheme, otherwise plain text; the other site gets neither opener nor referrer
  function safeUrl(u) {
    if (typeof u !== "string" || !/^https:\/\//.test(u)) return null;
    try { return new URL(u).protocol === "https:" ? u : null; } catch (e) { return null; }
  }

  function link(url, text) {
    const href = safeUrl(url);
    if (!href) return el("span", null, text);
    const a = el("a", null, text);
    a.setAttribute("href", href);
    a.setAttribute("target", "_blank");
    a.setAttribute("rel", "noopener noreferrer");
    return a;
  }

  const shortUrl = (u) => { const x = new URL(u); return x.host + x.pathname.replace(/\/$/, ""); };

  // "N min ago" is recounted in the browser every 30 s; tpl is a template with {ago}, marked with N_
  function agoEl(cls, tpl, iso) {
    const e = el("span", cls);
    e.dataset.ago = typeof iso === "string" ? iso : "";
    e.dataset.tpl = tpl;
    paintAgo(e);
    return e;
  }

  function paintAgo(e) {
    e.textContent = t(e.dataset.tpl, {ago: e.dataset.ago ? ago(e.dataset.ago) : "—"});
    if (e.dataset.staleH) {
      const ms = parseTs(e.dataset.ago);
      e.classList.toggle("stale-text", ms === null || Date.now() - ms > Number(e.dataset.staleH) * 3600000);
    }
  }

  const colorOf = (p) => {
    const c = DATA && own(DATA.colors, p);
    return typeof c === "string" && /^#[0-9a-fA-F]{6}$/.test(c) ? c : (own(COLORS, p) || NEED);
  };
  const cardOf = (p) => own(DATA.cards, p);
  // the name comes from the card; no card (an error tile) → the built-in platform name, for a custom metric
  // the name from its key: "m_newsletter" → "newsletter"
  const nameOf = (p) => {
    const c = cardOf(p), name = own(NAMES, p);
    return (c && !isErr(c) && typeof c.title === "string" && c.title) || (name ? t(name) : "") ||
      (METRIC_RE.test(p) ? p.slice(2).replace(/_/g, " ") : String(p));
  };
  // the audience word of a platform card: "subscribers" or "followers"
  const audienceWord = (p) => (SUBSCRIBERS.includes(p) ? t("subscribers") : t("followers"));
  // a custom metric: key m_<name> or a card with kind = "metric". It is not part of the total audience, the
  // shared followers chart, posting activity or the posts: it has neither platform followers nor posts
  const isMetric = (p) => METRIC_RE.test(p) || (cardOf(p) || {}).kind === "metric";
  // a source that is on but not set up yet (no key file, no snapshot) sits in "what you can connect" with what
  // it lacks; a card of dashes, an empty chart and "no posts" of the same source would only repeat that
  const connectItems = () => (DATA.connect && Array.isArray(DATA.connect.items) ? DATA.connect.items : [])
    .filter((i) => i && typeof i === "object" && typeof i.key === "string" && typeof i.title === "string");
  const unfinished = (key) => connectItems().some((i) => i.key === key && i.state === "unfinished");
  const isPending = (p) => unfinished(isMetric(p) ? "metrics" : p);
  const siteShown = () => DATA.site !== null && DATA.site !== undefined && !unfinished("site");
  // no card and no site, but there is something to offer: the offers are the page
  const emptyPage = () => !order().length && !siteShown() && connectItems().length > 0;
  const order = () => (Array.isArray(DATA.order) ? DATA.order.filter((p) => isKey(p) && !isPending(p)) : PLATFORMS);
  const visible = () => order().filter((p) => !state.hidden.has(p));
  // the platforms of the page: order without custom metrics; hidden ones too: the filter hides a row, not a section
  const platforms = () => order().filter((p) => !isMetric(p));

  function legend(items) {   // items: [{color, text, dashed?}]
    const box = el("div", "legend");
    for (const it of items) {
      const k = el("span", it.dashed ? "key-line dashed" : "key-line");
      k.style.setProperty("--pc", it.color);
      add(box, add(el("span"), k, el("span", null, it.text)));
    }
    return box;
  }

  function panel(title, color) {
    const box = el("div", "panel");
    if (color) box.style.setProperty("--pc", color);
    if (title) box.appendChild(el("h3", null, title));
    return box;
  }

  // a chart is drawn after it is in the DOM: viewBox = the real width, text 1:1 in pixels
  function chartBox(draw, emptyText) {
    const box = el("div", "chart");
    pending.push([box, draw, emptyText]);
    return box;
  }

  function drawInto(box, draw, emptyText) {
    let node = null;
    try { node = draw(Math.max(200, Math.floor(box.clientWidth || 300))); } catch (e) { console.error("chart:", e); }
    box.appendChild(node || el("p", "nodata", emptyText || t("no points")));
  }

  /* ── SVG: five primitives ── */

  function s(tag, attrs, parent) {
    const e = document.createElementNS(NS, tag);
    for (const k in attrs) e.setAttribute(k, String(attrs[k]));
    if (parent) parent.appendChild(e);
    return e;
  }

  function svgRoot(w, h, label) {
    const root = s("svg", {viewBox: "0 0 " + w + " " + h, width: w, height: h, role: "img"});
    if (label) root.setAttribute("aria-label", label);
    return root;
  }

  function txt(parent, x, y, str, anchor) {
    const node = s("text", {x: x, y: y, "text-anchor": anchor || "start"}, parent);
    node.textContent = str;
    return node;
  }

  // A label on bars (a number over a bar, the target label at the right edge): a halo in the card color under
  // the letters keeps the text readable where it lies on a bar or on the dashed target line
  function haloTxt(parent, x, y, str, anchor) {
    const node = txt(parent, x, y, str, anchor);
    node.setAttribute("stroke", SURFACE);
    node.setAttribute("stroke-width", "4");
    node.setAttribute("stroke-linejoin", "round");
    node.setAttribute("paint-order", "stroke");
    return node;
  }

  function tip(node, str) { s("title", {}, node).textContent = str; }

  const lin = (d0, d1, r0, r1) => (v) => (d1 === d0 ? (r0 + r1) / 2 : r0 + (v - d0) * (r1 - r0) / (d1 - d0));

  // round ticks; the step is a whole number ≥ 1 (no 2.5): the charts hold counts only (followers, posts, reach)
  function niceTicks(lo, hi, n) {
    if (!(hi > lo)) hi = lo + 1;
    const raw = (hi - lo) / (n || 3), p = Math.pow(10, Math.floor(Math.log10(raw)));
    const step = Math.max(1, [1, 2, 2.5, 5, 10].map((m) => m * p).filter((st) => Number.isInteger(st)).find((st) => st >= raw) || 1);
    const out = [];
    for (let v = Math.floor(lo / step) * step; v <= Math.ceil(hi / step) * step + step / 2; v += step) {
      out.push(Math.round(v * 1e6) / 1e6);
    }
    return out;
  }

  // The left margin for the Y tick labels: a fixed 36 px cut long labels at the edge. Text cannot be measured
  // before it is in the DOM, so the width goes by the number of characters (11 px font, about 6.2 px each) plus a gap
  const padFor = (ticks, label, min) => Math.max(min, Math.ceil(8 + 6.2 * Math.max.apply(null, ticks.map((v) => label(v).length))));

  // X ticks of a line on [lo, hi] (whole numbers: a day or point number) at a plot width of px: the last one
  // always (the latest date), then back with a step no denser than TICK_PX, and the first. lines() drops the
  // inner labels close to the edges: 90 days on a phone get three dates, on a wide screen one every 9 days
  function axisTicks(lo, hi, px) {
    const span = hi - lo, out = [lo];
    if (!(span > 0)) return out;
    const step = Math.max(1, Math.ceil(span * TICK_PX / Math.max(1, px)));
    const back = [];
    for (let v = hi; v > lo; v -= step) back.unshift(v);
    return out.concat(back);
  }

  // label is the tick label: signed by default (growth can be negative)
  function yGrid(root, ticks, y, x0, x1, label) {
    for (const v of ticks) {
      s("line", {class: "grid", x1: x0, x2: x1, y1: y(v), y2: y(v)}, root);
      txt(root, x0 - 6, y(v) + 4, (label || compact)(v), "end");
    }
  }

  // a bar: a 4px rounding at the data end, a square corner at the base
  function barPath(x, base, w, end) {
    const r = Math.min(4, w / 2, Math.abs(base - end)), dir = end < base ? 1 : -1;
    return "M" + x + "," + base + " V" + (end + dir * r) + " Q" + x + "," + end + " " + (x + r) + "," + end +
      " H" + (x + w - r) + " Q" + (x + w) + "," + end + " " + (x + w) + "," + (end + dir * r) + " V" + base + " Z";
  }

  // X axis labels: the latest always, the others with a step so that they do not overlap
  const showLabel = (i, n, slotPx) => (n - 1 - i) % Math.max(1, Math.ceil(44 / Math.max(1, slotPx))) === 0;

  const pathD = (pts, x, y) => pts.map((p, i) => (i ? "L" : "M") + x(p[0]).toFixed(1) + "," + y(p[1]).toFixed(1)).join(" ");

  // 1. Sparkline: the line goes through known days only (null does not become 0); label is for screen readers.
  //    Three dates under the line, the start, middle and end of the window: without them no day can be told.
  function spark(points, color, w, label) {
    const known = points.map((p, i) => [i, Array.isArray(p) && isNum(p[1]) ? p[1] : null, p && p[0]])
      .filter((p) => p[1] !== null);
    if (!known.length) return null;
    // the line is 64px as before (44 was too little: a views spike flattened the other days); B is the date strip
    const B = 16, h = 64 + B, pd = 6;
    let lo = Math.min.apply(null, known.map((p) => p[1])), hi = Math.max.apply(null, known.map((p) => p[1]));
    if (lo === hi) { lo -= 1; hi += 1; }
    const x = lin(0, Math.max(1, points.length - 1), pd, w - pd), y = lin(lo, hi, h - B - pd, pd);
    const root = svgRoot(w, h, label || t("followers"));
    const lastI = points.length - 1, ticks = Array.from(new Set([0, Math.floor(lastI / 2), lastI]));
    ticks.forEach((i, k) => {
      const d = Array.isArray(points[i]) ? points[i][0] : null;
      if (d) txt(root, x(i), h - 3, dayLabel(d), ticks.length > 1 && k === 0 ? "start" : k === ticks.length - 1 && k > 0 ? "end" : "middle");
    });
    if (known.length > 1) {
      s("path", {d: pathD(known, x, y), fill: "none", stroke: color, "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round"}, root);
    }
    const last = known[known.length - 1];
    s("circle", {cx: x(last[0]), cy: y(last[1]), r: 4, fill: color, stroke: SURFACE, "stroke-width": 2}, root);
    hoverable(root, {w: w, top: pd, bottom: h - B, pick: (sx) => {
      const at = (sx - pd) / Math.max(1, w - 2 * pd) * Math.max(1, points.length - 1);
      let p = known[0];
      for (const k of known) if (Math.abs(k[0] - at) < Math.abs(p[0] - at)) p = k;
      const px = x(p[0]), py = y(p[1]);
      return {px: px, dots: [[px, py, color]], lines: [dayLabel(p[2]) + ": " + fmt(p[1])], y0: py < 24 ? py + 16 : py - 8};
    }});
    return root;
  }

  // Hover over a line: a vertical rule at the nearest known day, the dots of the series and the label
  // "3 Nov: 31,063" (several series: the date and a line per series). A mouse shows it while over the
  // chart; a finger by a tap or a sideways swipe (touch-action: pan-y in the CSS leaves vertical scrolling to
  // the page), and the label stays until the next touch. Instead of <title> on the dots: the browser's own
  // tooltip waits a second and catches only the dot itself.
  //   g.pick(sx) -> {px, dots: [[cx, cy, color]], lines: [line], y0} | null; sx in viewBox units
  function hoverable(root, g) {
    root.setAttribute("class", "hoverable");
    const layer = s("g", {}, root);   // last in the svg: above the lines
    const show = (e) => {
      const rect = root.getBoundingClientRect();
      if (!rect || !rect.width || !isNum(e.clientX)) return;
      const hit = g.pick((e.clientX - rect.left) * g.w / rect.width);   // screen px -> viewBox units
      layer.replaceChildren();
      if (!hit) return;
      s("line", {x1: hit.px, x2: hit.px, y1: g.top, y2: g.bottom, stroke: TEXT_2, "stroke-width": 1, "stroke-dasharray": "3 3"}, layer);
      for (const [cx, cy, color] of hit.dots) s("circle", {cx: cx, cy: cy, r: 4, fill: color, stroke: SURFACE, "stroke-width": 2}, layer);
      const right = hit.px > g.w / 2;                                   // the label goes toward the middle, off the cursor
      hit.lines.forEach((str, i) => {
        txt(layer, right ? hit.px - 12 : hit.px + 12, hit.y0 + i * 15, str, right ? "end" : "start").setAttribute("class", "hover-label");
      });
    };
    root.addEventListener("pointermove", show);
    root.addEventListener("pointerdown", show);
    root.addEventListener("pointerleave", (e) => { if (e.pointerType === "mouse") layer.replaceChildren(); });
  }

  // 2. Bars by week; null is a gap with "—", a real 0 is a flat line; target is the dashed target line
  //    (labelled opts.targetLabel, without it "target N"); opts.running is the week still in progress:
  //    {index, tip}: its bar is pale and dashed, tip is added to its default tooltip.
  //    One series: values + opts.color/opts.titles. Several: opts.series = [{color, values, titles}]: the bars
  //    of a week stand as a group in its slot with a 2px gap, each with its own tooltip on its part of the slot
  function bars(labels, values, opts) {
    if (!labels.length) return null;   // empty input: a placeholder instead of an empty grid
    const series = opts.series || [{color: opts.color, values: values, titles: opts.titles}];
    const n = series.length, w = opts.width, h = 150, R = 8, T = 16, B = 22;
    const known = [];
    series.forEach((sr) => sr.values.forEach((v) => { if (isNum(v)) known.push(v); }));
    const ticks = niceTicks(0, Math.max(1, Math.max.apply(null, known.concat([isNum(opts.target) ? opts.target : 0]))), 3);
    const L = padFor(ticks, compact, 36);
    const y = lin(0, ticks[ticks.length - 1], h - B, T);
    const root = svgRoot(w, h, opts.label);
    yGrid(root, ticks, y, L, w - R);
    // the target line goes under the bars and the numbers over them: it does not cross a number at its height
    if (isNum(opts.target)) targetLine(root, L, w - R, y(opts.target));
    const slot = (w - L - R) / Math.max(1, labels.length), gap = n > 1 ? 2 : 0;
    // one series: 60 % of the slot as always; a group: up to 80 % of the slot; a bar no wider than 24px
    const bw = n > 1 ? Math.max(1, Math.min(24, (slot * 0.8 - gap * (n - 1)) / n)) : Math.min(24, slot * 0.6);
    const roomy = (n > 1 ? bw + gap : slot) >= 24;   // a number over a bar when it gets ≥ 24px
    labels.forEach((lab, i) => {
      const cx = L + slot * (i + 0.5);
      series.forEach((sr, k) => {
        const mid = cx + (k - (n - 1) / 2) * (bw + gap), v = sr.values[i], run = Boolean(opts.running) && i === opts.running.index;
        if (isNum(v) && v > 0) s("path", barAttrs({d: barPath(mid - bw / 2, y(0), bw, y(v)), fill: sr.color}, run, sr.color), root);
        else if (isNum(v)) s("rect", barAttrs({x: mid - bw / 2, y: y(0) - 2, width: bw, height: 2, fill: sr.color}, run, sr.color), root);
        else txt(root, mid, y(0) - 4, "—", "middle");
        if (isNum(v) && roomy) haloTxt(root, mid, y(v) - 5, fmt(v), "middle");
      });
      if (showLabel(i, labels.length, slot)) txt(root, cx, h - 6, lab, "middle");
      const tipLab = lab + (opts.running && i === opts.running.index ? opts.running.tip : "");
      series.forEach((sr, k) => {
        tip(s("rect", {x: cx - slot / 2 + k * slot / n, y: T, width: slot / n, height: h - B - T, fill: "transparent"}, root),
          (sr.titles && sr.titles[i]) || tipLab + ": " + fmt(sr.values[i]));
      });
    });
    if (isNum(opts.target)) haloTxt(root, w - R, y(opts.target) - 4, opts.targetLabel || t("target {n}", {n: fmt(opts.target)}), "end");
    return root;
  }

  // the dashed target line from x1 to x2 at height y
  function targetLine(root, x1, x2, y) {
    s("line", {x1: x1, x2: x2, y1: y, y2: y, stroke: TEXT_2, "stroke-width": 1, "stroke-dasharray": "4 4"}, root);
  }

  // 3. Joined/left: up and down from zero on one scale; null is a gap.
  //    rows = [{label — the axis label, up, down, title — the tooltip}]: a bar is a day or a 7-day span
  function upDownBars(rows, opts) {
    const w = opts.width, h = 160, R = 8, T = 10, B = 22;
    const vals = [];
    rows.forEach((r) => { if (isNum(r.up)) vals.push(r.up); if (isNum(r.down)) vals.push(r.down); });
    if (!vals.length) return null;
    const top = niceTicks(0, Math.max(1, Math.max.apply(null, vals)), 2);
    const max = top[top.length - 1], y = lin(-max, max, h - B, T);
    const magnitude = (v) => compact(Math.abs(v)), L = padFor([max], magnitude, 36);
    const root = svgRoot(w, h, opts.label);
    yGrid(root, [max, 0, -max], y, L, w - R, magnitude);   // down is the size of "left", without a minus
    // a 2px gap between neighbours; a bar no wider than 24px: 13 spans on a wide screen do not turn into slabs
    const slot = (w - L - R) / rows.length, bw = Math.max(1, Math.min(24, slot - 2));
    rows.forEach((r, i) => {
      const x0 = L + slot * i + (slot - bw) / 2;
      if (isNum(r.up) && r.up > 0) s("path", {d: barPath(x0, y(0), bw, y(r.up)), fill: opts.upColor}, root);
      if (isNum(r.down) && r.down > 0) s("path", {d: barPath(x0, y(0), bw, y(-r.down)), fill: opts.downColor}, root);
      if (showLabel(i, rows.length, slot)) txt(root, x0 + bw / 2, h - 6, r.label, "middle");
      tip(s("rect", {x: L + slot * i, y: T, width: slot, height: h - B - T, fill: "transparent"}, root), r.title);
    });
    return root;
  }

  // 4. Lines: series = [{name, color, points: [[x, y|null]], dashedFrom?, width?, note?}]; x is a whole number
  //    (a day or point number), opts.tickLabel(x) is the X tick label, opts.xLabel(x) the date in the hover
  //    label; sr.note(x) ends the series line of the hover label (the cover of a 7-day span); connectGaps:
  //    a level (followers) is joined across a gap, growth is not
  function lines(series, opts) {
    const w = opts.width, h = opts.height || 180, R = 10, T = 10, B = 22;
    const known = [];
    series.forEach((sr) => sr.points.forEach((p) => { if (isNum(p[1])) known.push(p); }));
    if (!known.length) return null;
    const xs = [];
    series.forEach((sr) => sr.points.forEach((p) => xs.push(p[0])));
    const xMin = Math.min.apply(null, xs), xMax = Math.max.apply(null, xs);
    let lo = Math.min.apply(null, known.map((p) => p[1])), hi = Math.max.apply(null, known.map((p) => p[1]));
    if (opts.yZero) { lo = Math.min(0, lo); hi = Math.max(0, hi); }
    if (lo === hi) { lo -= 1; hi += 1; }
    const ticks = niceTicks(lo, hi, 3), L = padFor(ticks, compact, 40);
    const x = lin(xMin, xMax, L, w - R), y = lin(ticks[0], ticks[ticks.length - 1], h - B, T);
    const root = svgRoot(w, h, opts.label);
    yGrid(root, ticks, y, L, w - R);
    // a dot on every day while neighbouring days are ≥ 6 px apart; 90 days on a phone are 3 px each, and
    // circles of radius 3 would merge into a strip. A lone point between gaps is always drawn: it is unseen otherwise
    const dots = opts.dots && (w - L - R) / Math.max(1, xMax - xMin) >= 6;
    const xTicks = opts.tickLabel ? axisTicks(xMin, xMax, w - L - R) : [];
    xTicks.forEach((tick, i, all) => {
      const px = x(tick), edge = i === 0 || i === all.length - 1;
      if (!edge && (px - x(all[0]) < 50 || x(all[all.length - 1]) - px < 50)) return;
      txt(root, px, h - 6, opts.tickLabel(tick), i === 0 ? "start" : i === all.length - 1 ? "end" : "middle");
    });
    for (const sr of series) {
      const runs = [];
      let cur = [];
      for (const p of sr.points) {
        if (isNum(p[1])) cur.push(p);
        else if (!opts.connectGaps && cur.length) { runs.push(cur); cur = []; }
      }
      if (cur.length) runs.push(cur);
      const df = sr.dashedFrom, style = {fill: "none", stroke: sr.color, "stroke-width": sr.width || 2, "stroke-linejoin": "round", "stroke-linecap": "round"};
      for (const run of runs) {
        const solid = isNum(df) ? run.filter((p) => p[0] <= df) : run;
        const dashed = isNum(df) ? run.filter((p) => p[0] >= df) : [];
        if (solid.length > 1) s("path", Object.assign({d: pathD(solid, x, y)}, style), root);
        if (dashed.length > 1) s("path", Object.assign({d: pathD(dashed, x, y), "stroke-dasharray": "5 4"}, style), root);
        if (dots || run.length === 1) {
          for (const p of run) s("circle", {cx: x(p[0]), cy: y(p[1]), r: 3, fill: sr.color}, root);
        }
      }
      const pts = sr.points.filter((p) => isNum(p[1]) && (!isNum(df) || p[0] <= df));
      if (sr.endDot !== false && pts.length) {
        const e = pts[pts.length - 1];
        s("circle", {cx: x(e[0]), cy: y(e[1]), r: 4, fill: sr.color, stroke: SURFACE, "stroke-width": 2}, root);
      }
    }
    const xsKnown = Array.from(new Set(known.map((p) => p[0]))).sort((a, b) => a - b);
    hoverable(root, {w: w, top: T, bottom: h - B, pick: (sx) => {
      const at = xMin + (sx - L) * (xMax - xMin) / Math.max(1, w - R - L);
      let best = xsKnown[0];
      for (const v of xsKnown) if (Math.abs(v - at) < Math.abs(best - at)) best = v;
      const rows = series.map((sr) => [sr, sr.points.find((p) => p[0] === best && isNum(p[1]))]).filter((r) => r[1]);
      return {px: x(best), dots: rows.map(([sr, p]) => [x(p[0]), y(p[1]), sr.color]), y0: T + 12,
        lines: [opts.xLabel(best)].concat(rows.map(([sr, p]) => sr.name + ": " + fmt(p[1]) + (sr.note ? sr.note(p[0]) : "")))};
    }});
    return root;
  }

  // 5. Bars split by platform; a null segment is not drawn (≠ 0), segments have a 2px gap between them;
  //    overlay is a separate dashed line (stories), target the dashed target line; opts.running is the week
  //    still in progress: {index, tip}: the bar is pale, tip is added to its label in the tooltip
  function stackedBars(labels, series, opts) {
    const w = opts.width, h = 180, R = 8, T = 16, B = 22;
    const totals = labels.map((_, i) => {
      const vs = series.map((sr) => sr.values[i]).filter(isNum);
      return vs.length ? vs.reduce((a, b) => a + b, 0) : null;
    });
    const ov = opts.overlay ? opts.overlay.values.filter(isNum) : [];
    const ticks = niceTicks(0, Math.max.apply(null, [1, isNum(opts.target) ? opts.target : 0].concat(totals.filter(isNum), ov)), 3);
    const L = padFor(ticks, compact, 32);
    const y = lin(0, ticks[ticks.length - 1], h - B, T);
    const root = svgRoot(w, h, opts.label);
    yGrid(root, ticks, y, L, w - R);
    if (isNum(opts.target)) targetLine(root, L, w - R, y(opts.target));   // under the bars, as in bars
    const slot = (w - L - R) / Math.max(1, labels.length), bw = Math.min(24, slot * 0.6);
    const cx = (i) => L + slot * (i + 0.5);
    labels.forEach((lab, i) => {
      const segs = series.filter((sr) => isNum(sr.values[i]) && sr.values[i] > 0);
      const run = Boolean(opts.running) && i === opts.running.index;
      let acc = 0;
      segs.forEach((sr, k) => {
        const v = sr.values[i], bottom = y(acc) - (k > 0 ? 2 : 0), end = y(acc + v);
        acc += v;
        if (k === segs.length - 1) s("path", barAttrs({d: barPath(cx(i) - bw / 2, bottom, bw, Math.min(end, bottom - 1)), fill: sr.color}, run, sr.color), root);
        else s("rect", barAttrs({x: cx(i) - bw / 2, y: end, width: bw, height: Math.max(1, bottom - end), fill: sr.color}, run, sr.color), root);
      });
      if (totals[i] === null) txt(root, cx(i), y(0) - 4, "—", "middle");
      else if (totals[i] === 0) s("rect", barAttrs({x: cx(i) - bw / 2, y: y(0) - 2, width: bw, height: 2, fill: NEED}, run, NEED), root);
      if (totals[i] !== null && slot >= 24) haloTxt(root, cx(i), y(totals[i]) - 5, fmt(totals[i]), "middle");
      if (showLabel(i, labels.length, slot)) txt(root, cx(i), h - 6, lab, "middle");
      const parts = series.map((sr) => sr.name + " " + fmt(sr.values[i]));
      if (opts.overlay) parts.push(opts.overlay.name + " " + fmt(opts.overlay.values[i]));
      tip(s("rect", {x: L + slot * i, y: T, width: slot, height: h - B - T, fill: "transparent"}, root),
        lab + (run ? opts.running.tip : "") + ": " + parts.join(", "));
    });
    if (opts.overlay) {
      const pts = opts.overlay.values.map((v, i) => [i, v]).filter((p) => isNum(p[1]));
      const xi = (i) => cx(i);
      if (pts.length > 1) s("path", {d: pathD(pts, xi, y), fill: "none", stroke: opts.overlay.color, "stroke-width": 2, "stroke-dasharray": "5 4"}, root);
      for (const p of pts) s("circle", {cx: xi(p[0]), cy: y(p[1]), r: 4, fill: opts.overlay.color, stroke: SURFACE, "stroke-width": 2}, root);
    }
    // the target label last: above the bars and the story dots
    if (isNum(opts.target)) haloTxt(root, w - R, y(opts.target) - 4, opts.targetLabel || t("target {n}", {n: fmt(opts.target)}), "end");
    return root;
  }

  /* ── sections ── */

  // the language of the page and the static texts of index.html
  function renderStatic() {
    document.documentElement.lang = lang();
    for (const id of Object.keys(STATIC_TEXT)) {
      const e = document.getElementById(id);
      if (e) e.textContent = t(STATIC_TEXT[id]);
    }
    for (const id of Object.keys(STATIC_LABEL)) {
      const e = document.getElementById(id);
      if (e) e.setAttribute("aria-label", t(STATIC_LABEL[id]));
    }
  }

  function renderHeader() {
    const title = pageTitle();
    document.title = title;
    const h1 = document.getElementById("title");
    if (h1) h1.textContent = title;
    const upd = document.getElementById("updated");
    upd.replaceChildren(agoEl(null, N_("Updated {ago}"), DATA.generated_at));
    upd.firstChild.dataset.staleH = String(STALE_PAGE_H);
    paintAgo(upd.firstChild);
    renderPeriods();
    const chips = document.getElementById("chips");
    chips.replaceChildren();
    for (const p of order()) {
      const b = el("button", "chip");
      b.type = "button";
      b.style.setProperty("--pc", colorOf(p));
      b.setAttribute("aria-pressed", state.hidden.has(p) ? "false" : "true");
      add(b, el("span", "dot"), el("span", null, nameOf(p)));
      b.addEventListener("click", () => {
        if (state.hidden.has(p)) state.hidden.delete(p); else state.hidden.add(p);
        saveState();
        render();
      });
      chips.appendChild(b);
    }
    // on a long window the growth goes by 7-day spans (renderFollowers): the button says what the chart shows
    const weekly = Number(state.period) > DAILY_MAX;
    document.querySelectorAll("[data-mode]").forEach((b) => {
      b.setAttribute("aria-pressed", String(b.dataset.mode === state.followersMode));
      const label = b.dataset.mode === "day" && weekly ? WEEKLY_LABEL : own(MODE_LABEL, b.dataset.mode);
      if (label) b.textContent = t(label);
    });
  }

  // the period buttons follow data.ui.windows: a new window of the render appears without an html change
  function renderPeriods() {
    const box = document.getElementById("period");
    if (!box) return;
    box.replaceChildren();
    for (const w of windows()) {
      const b = el("button", null, daysText(w));
      b.type = "button";
      b.dataset.period = w;
      b.setAttribute("aria-pressed", String(w === state.period));
      b.addEventListener("click", () => {
        state.period = w;
        saveState();
        render();
      });
      box.appendChild(b);
    }
  }

  function audienceTile(a) {
    const tile = add(el("div", "tile"), el("div", "label", t("Total audience")));
    if (!a || isErr(a)) return add(tile, noData(a && a.error));
    const skippedTotal = Array.isArray(a.skipped_total) ? a.skipped_total.filter((p) => !isPending(p)) : [];
    // no platform has a series: the sum 0 means nothing; custom metrics are not part of the audience
    const none = platforms().every((p) => skippedTotal.includes(p));
    add(tile, el("div", "big", (a.total === 0 && none) || !isNum(a.total) ? "—" : fmt(Math.round(a.total))));
    const d = a.delta ? a.delta[state.period] : null;
    const line = add(el("div", "small"), el("span", trend(d) + " num", signed(d)), el("span", "muted", " " + inDays(state.period)));
    const skipped = (a.skipped && Array.isArray(a.skipped[state.period]) ? a.skipped[state.period] : []).filter((p) => !isPending(p));
    if (skipped.length && isNum(d)) line.appendChild(el("span", "muted", " (" + t("excluding {names}", {names: skipped.map(nameOf).join(", ")}) + ")"));
    tile.appendChild(line);
    if (skippedTotal.length && !none) tile.appendChild(el("div", "small muted", t("excluding {names}", {names: skippedTotal.map(nameOf).join(", ")})));
    return tile;
  }

  // "posting activity over the period" from the weekly series: a window → as many latest ISO weeks as it has
  // weeks, rounded (7 days: the current one, 30: 4, 90: 13); a series with fewer weeks gets a label with
  // the number actually summed
  function contentWeeksN(cw) {
    const want = Math.max(1, Math.round(Number(state.period) / 7));
    return cw && Array.isArray(cw.weeks) && cw.weeks.length ? Math.min(want, cw.weeks.length) : want;
  }

  function contentTile(cw) {
    const weeksN = contentWeeksN(cw);
    const label = weeksN === 1 ? t("this week") : tn(weeksN, "last {n} week", "last {n} weeks");
    const tile = add(el("div", "tile"), el("div", "label", t("Posting activity · {weeks}", {weeks: label})));
    if (!cw || isErr(cw)) return add(tile, noData(cw && cw.error));
    const series = cw.series && typeof cw.series === "object" ? cw.series : {};
    // The sum of the last weeksN weeks only when every week is known: a null week (a shorter history, a cut
    // list of posts) would turn the sum into a number for a shorter span under the label of all the weeks.
    // Then "—" and how many weeks are known: " (8 of 13 weeks)"; none known is just "—": "unknown", not 0
    const lastWeeks = (arr) => {
      const vs = (Array.isArray(arr) ? arr : []).slice(-weeksN), known = vs.filter(isNum).length;
      const sum = known === weeksN ? vs.reduce((x, y) => x + y, 0) : null;
      return {sum: sum, text: fmt(sum) + (sum === null && known > 0 ? " " + t("({known} of {total} weeks)", {known: known, total: weeksN}) : "")};
    };
    const row = el("div", "content-row small");
    let total = null;
    const without = [];
    for (const p of visible()) {
      if (own(series, p) === undefined) continue;   // a custom metric and a disabled platform have no series
      const v = lastWeeks(series[p]);
      if (v.sum !== null) total = (total || 0) + v.sum; else without.push(nameOf(p));
      const dot = el("span", "dot");
      dot.style.setProperty("--pc", colorOf(p));
      add(row, add(el("span"), dot, el("span", null, nameOf(p) + " " + v.text)));
    }
    if (visible().includes("instagram") && Array.isArray(cw.ig_stories)) {
      row.appendChild(el("span", "muted", t("Instagram stories") + " " + lastWeeks(cw.ig_stories).text));
    }
    // the total covers the platforms known for every week; the others are named, as in the total audience
    return add(tile, el("div", "big", fmt(total)), row,
      total !== null && without.length ? el("div", "small muted", t("excluding {names}", {names: without.join(", ")})) : null);
  }

  function renderSummary() {
    const box = document.getElementById("summary");
    if (!box) return;
    const ov = DATA.overview;
    if (!ov || isErr(ov)) {
      box.appendChild(add(el("div", "tile"), el("div", "label", t("Audience and posting activity")), noData(ov && ov.error)));
      return;
    }
    add(box, audienceTile(ov.audience), contentTile(ov.content_weeks));
  }

  // "over the period": columns of "label above number" in a row, wrapping when they do not fit.
  // A link hint (the best post of the week) is a link on the number itself; a text hint is a note below the row
  function metricList(list) {
    if (!Array.isArray(list) || !list.length) return el("p", "nodata", t("no data for the period"));
    const dl = el("dl", "metrics"), notes = [];
    for (const m of list) {
      if (!m || typeof m !== "object") continue;
      const url = safeUrl(m.hint);
      const value = url ? link(url, fmt(m.value)) : el("span", null, fmt(m.value));
      if (url) value.setAttribute("title", shortUrl(url));
      add(dl, add(el("div", "m"), el("dt", null, m.label), add(el("dd"), value)));
      if (m.hint && !url) notes.push(el("div", "metrics-note", m.label + ": " + m.hint));
    }
    return notes.length ? add.apply(null, [el("div"), dl].concat(notes)) : dl;
  }

  // views of a card: the object of the "views" mode or null (no series, an error tile, junk)
  const viewsOf = (c) => (c.views && typeof c.views === "object" && !Array.isArray(c.views) && !isErr(c.views) ? c.views : null);
  const viewsLabel = (v) => (typeof v.label === "string" && v.label ? v.label : t("views"));
  const cardMode = (p) => own(state.cardModes, p) || own(DEFAULT_CARD_MODE, p) || "followers";

  function modeToggle(p, v, mode) {
    const box = el("div", "seg");
    box.setAttribute("role", "group");
    box.setAttribute("aria-label", t("What to show: {name}", {name: nameOf(p)}));
    for (const [m, text] of [["followers", audienceWord(p)], ["views", viewsLabel(v)]]) {
      const b = el("button", null, text);
      b.type = "button";
      b.setAttribute("aria-pressed", String(m === mode));
      b.addEventListener("click", () => {
        state.cardModes[p] = m;
        saveState();
        render();
      });
      box.appendChild(b);
    }
    return box;
  }

  // The card line covers the chosen period, like the numbers above it: the window days are taken from the
  // spark series (days through its last day), the same as in the sum and growth. A longer series is cut; a
  // shorter one (history still building, an old data.json) leaves the axis start empty
  const periodPoints = (pts) => lastDays(pts, Number(state.period));

  // No growth over the window, and the series covers the window and starts inside it: the history is shorter
  // than the window, and the start date explains the "—". Only when the start shows in spark: before the
  // first window point there are series days, none with a number. Otherwise "data since …" would lie:
  // - the series is shorter than the window (an old data.json): what came before its start is unknown;
  // - the first window point is the first spark day (window 90, spark of 90 days): the day before is unseen;
  // - a known point before the first window point: the series started earlier (a gap in the window, a stale
  //   series), and the hint of the block under "over the period" names the reason
  function sinceHint(c) {
    const spark = Array.isArray(c.spark) ? c.spark.filter(Array.isArray) : [];
    const days = spark.map((p) => dayNum(p[0])).filter((d) => d !== null);
    const pts = periodPoints(spark), first = pts.find((p) => isNum(p[1])), lo = Math.min.apply(null, days);
    if (!first || lo > dayNum(pts[0][0])) return null;
    const start = dayNum(first[0]);
    if (lo >= start || spark.some((p) => isNum(p[1]) && dayNum(p[0]) !== null && dayNum(p[0]) < start)) return null;
    return el("span", "muted", " · " + t("data since {day}", {day: dateLabel(first[0])}));
  }

  // The row of the two latest steps of a series. An hourly source (cadence "hourly" or no field): "yesterday"
  // and "today" by local days. A daily one ("daily") is taken once a day, at the start of the local day: its
  // today and yesterday are differences of neighbouring daily snapshots, not the growth of today and
  // yesterday, so the labels are "last day" and "day before", and the hover hint says where the numbers come from
  function dayRow(c) {
    const daily = c.cadence === "daily";
    const row = add(el("div", "days"),
      add(el("span"), el("span", null, (daily ? t("day before") : t("yesterday")) + " "), el("span", trend(c.yesterday) + " num", signed(c.yesterday))),
      add(el("span"), el("span", null, (daily ? t("last day") : t("today")) + " "), el("span", trend(c.today) + " num", signed(c.today))));
    if (daily) row.setAttribute("title", dailyStepHint(c.step_end));
    return row;
  }

  // step_end is the day of the latest snapshot of the step; a stale series (null) or junk goes without a date
  function dailyStepHint(end) {
    const day = typeof end === "string" && /^\d{4}-\d{2}-\d{2}$/.test(end) && dayNum(end) !== null;
    return day
      ? t("this source is collected once a day: \"last day\" is the difference between the two latest daily snapshots (latest: {day}), \"day before\" is the same difference a day earlier", {day: dayLabel(end)})
      : t("this source is collected once a day: \"last day\" is the difference between the two latest daily snapshots, \"day before\" is the same difference a day earlier");
  }

  // label is the label of a custom metric's number ("newsletter subscribers"); a platform has null: its
  // number is its audience, which the toggle and the line already say
  function followersTop(box, p, c, color, label) {
    const w = state.period;
    const d = c.delta && typeof c.delta === "object" ? c.delta[w] : null;
    add(box, add(el("div", "aud"), el("span", "big", fmt(c.audience)), label ? el("span", "muted", label) : null,
      add(el("span", "small"), el("span", trend(d) + " num", signed(d)), el("span", "muted", " " + inDays(w)),
        isNum(d) ? null : sinceHint(c))));
    box.appendChild(dayRow(c));
    box.appendChild(chartBox((cw) => spark(periodPoints(c.spark), color, cw, whatInDays(label || audienceWord(p), w)),
      noPoints(w)));
  }

  // views over the period, % vs the same previous days, the two latest days of the series, a line over the
  // same period. The windows end on views.end, the last full day of the source; a lag (YouTube ~3 days) shows
  // in the dates of the days row: "15 Oct 20 · 16 Oct 30" instead of "yesterday"
  function viewsTop(box, v, color) {
    const w = state.period, label = viewsLabel(v);
    const total = v.total && typeof v.total === "object" ? v.total[w] : null;
    const ch = v.change && typeof v.change === "object" ? v.change[w] : null;
    const times = timesText(ch);
    add(box, add(el("div", "aud"), el("span", "big", fmt(total)),
      add(el("span", "small"), el("span", trend(pctRound(ch)) + " num", times || pct(ch)),
        el("span", "muted", " " + (times ? tn(Number(w), "more than the previous {n} day", "more than the previous {n} days")
          : tn(Number(w), "vs previous {n} day", "vs previous {n} days"))))));
    const days = add(el("div", "days"), el("span", "muted", whatInDays(label, w)));
    for (const r of Array.isArray(v.days) ? v.days : []) {
      if (Array.isArray(r)) add(days, add(el("span"), el("span", null, dayName(r[0]) + " "), el("span", "num", fmt(r[1]))));
    }
    box.appendChild(days);
    box.appendChild(chartBox((cw) => spark(periodPoints(v.spark), color, cw, whatInDays(label, w)), noPoints(w)));
  }

  // 🔥 the streak of days with a post next to the name: shorter than a "days since a post" row and easier
  // to see. No post yet today: the streak lives until the day ends, the fire is muted. No streak: days without a post
  function streakBadge(c) {
    const n = c.streak, d = c.days_since_post;
    if (isNum(n) && n > 0) {
      const days = tn(n, "{n} day in a row with a post", "{n} days in a row with a post");
      const atRisk = d === 1;
      const b = el("span", atRisk ? "streak at-risk num" : "streak num", "🔥 " + fmt(n));
      const hint = atRisk ? days + " · " + t("no post yet today") : days;
      b.setAttribute("title", hint);
      b.setAttribute("aria-label", hint);
      return b;
    }
    if (n === 0 && isNum(d) && d > 0) return el("span", "streak-off", tn(d, "{n} day without a post", "{n} days without a post"));
    return null;
  }

  function card(p, c) {
    const color = colorOf(p);
    const box = el("article", "card");
    box.style.setProperty("--pc", color);
    const live = c && typeof c === "object" && !Array.isArray(c) && !isErr(c);
    const metric = live && isMetric(p);
    // the head: the name on the left, the account (a custom metric's link) and the 🔥 streak under it; the
    // toggle sits apart in the top right corner: on the name's line a long handle pushed it right or down
    const sub = live ? add(el("div", "card-sub"), c.handle ? el("span", "card-handle", c.handle) : null,
      metric ? metricLink(c.link) : null, streakBadge(c)) : null;
    const head = add(el("div", "card-head"),
      add(el("div", "card-id"), el("h2", "card-title", nameOf(p)), sub && sub.children.length ? sub : null));
    box.appendChild(head);
    if (!live) return add(box, noData(c ? c.error : t("no card in data.json")));
    const views = viewsOf(c), mode = views ? cardMode(p) : "followers";
    if (views) head.appendChild(modeToggle(p, views, mode));
    if (mode === "views") viewsTop(box, views, color); else followersTop(box, p, c, color, metric ? metricLabel(c) : null);
    const period = c.period && typeof c.period === "object" ? c.period[state.period] : null;
    add(box, add(el("div"), el("h3", null, periodText(state.period)), metricList(period)));
    // a pulse may be absent (Threads has none): then there is no row at all, not "pulse: —"
    if (c.pulse && typeof c.pulse === "object" && !Array.isArray(c.pulse) && !isErr(c.pulse)) {
      add(box, add(el("div", "pulse"), el("span", null, (c.pulse.label || t("pulse")) + ": "), el("span", "v", fmt(c.pulse.value)),
        c.pulse.hint ? el("span", "muted", " · " + c.pulse.hint) : null));
    }
    if (Array.isArray(c.notes) && c.notes.length) {
      const ul = el("ul", "notes");
      for (const n of c.notes) ul.appendChild(el("li", null, n));
      box.appendChild(ul);
    }
    return add(box, agoEl("card-foot", N_("updated {ago}"), c.captured_at));
  }

  // a custom metric: the label of its number from the data ("newsletter subscribers"), "value" as a fallback
  const metricLabel = (c) => (typeof c.audience_label === "string" && c.audience_label.trim() ? c.audience_label.trim() : t("value"));

  // the link of a custom metric: https only (safeUrl), shown as host and path; otherwise no link at all
  function metricLink(url) {
    const href = safeUrl(url);
    if (!href) return null;
    const a = link(href, shortUrl(href));
    a.className = "card-handle";
    return a;
  }

  function renderCards() {
    const box = document.getElementById("cards");
    // no platforms and no custom metrics, but the site is on or "what you can connect" follows: the card row is
    // hidden, since a request to "enable a source" would lie or say the same twice
    const siteOn = DATA.site !== null && DATA.site !== undefined, offers = rowOffers();
    if (!showBlock("cards", order().length > 0 || offers.length > 0 || !(siteOn || connectItems().length))) return;
    for (const p of visible()) box.appendChild(card(p, isErr(DATA.cards) ? DATA.cards : cardOf(p)));
    add.apply(null, [box].concat(offers));
    if (!order().length && !offers.length) box.appendChild(el("p", "nodata", t("no platforms or custom metrics: enable a source in config.toml")));
    else if (order().length && !visible().length) box.appendChild(el("p", "nodata", t("all cards are hidden by the filter")));
  }

  /* ── site: Google Analytics 4. Not a platform: no filter chip or platform color, follows the shared period ── */

  // Cyan #45fafc is the light tone farthest from the platform colors, distinct from them with color
  // blindness too, with a contrast ≥ 4.5:1 to the dark surface, like the rest of the page palette.
  // Sessions on the chart are a neutral grey, a thinner line: two 2 px cyan lines cannot be told apart.
  // Visitors are the main line, sessions the background.
  const SITE = "#45fafc", SITE_SESSIONS = "#8b93a3";

  // a share 0.62 → "62%"; above zero but under half a percent → "<1%", not "0%"
  function shareText(v) {
    if (!isNum(v) || !Number.isFinite(v * 100)) return "—";
    if (v > 0 && v < 0.005) return "<1" + formats().percent;
    return fmt(Math.round(v * 100)) + formats().percent;
  }

  // the change of a share in percentage points: 0.05 → "+5 pp"; rounded by magnitude, like pct()
  const ppRound = (v) => (isNum(v) && Number.isFinite(v * 100) ? Math.sign(v) * Math.round(Math.abs(v) * 100) + 0 : null);
  function ppText(v) {
    const r = ppRound(v);
    if (r === null) return "—";
    return t("{value} pp", {value: (r > 0 ? "+" : r < 0 ? formats().minus : "") + fmt(Math.abs(r))});
  }

  // a KPI tile: the number large, the change vs the previous window in the trend color (as on cards), a hint
  // small. "vs the previous N days" is one caption under the row of tiles: in a narrow phone tile it broke apart
  function kpiTile(k, w) {
    const share = k.unit === "share";
    const label = typeof k.label === "string" && k.label ? k.label : String(k.key || t("metric"));
    const tile = add(el("div", "tile kpi"), el("div", "label", label), el("div", "big", share ? shareText(k.value) : fmt(k.value)));
    const ch = isNum(k.change) ? k.change : null;
    const times = share ? null : timesText(ch);
    const line = add(el("div", "small"), el("span", trend(share ? ppRound(ch) : pctRound(ch)) + " num", share ? ppText(ch) : times || pct(ch)),
      times ? el("span", "muted", " " + t("more")) : null);
    if (isNum(k.prev)) {
      line.setAttribute("title", tn(Number(w), "previous {n} day: {value}", "previous {n} days: {value}",
        {value: share ? shareText(k.prev) : fmt(k.prev)}));
    }
    tile.appendChild(line);
    if (typeof k.hint === "string" && k.hint) tile.appendChild(el("div", "kpi-hint", k.hint));
    return tile;
  }

  const kpiTiles = (kpi, w) => {
    const list = kpi && typeof kpi === "object" && !Array.isArray(kpi) ? own(kpi, w) : null;
    return (Array.isArray(list) ? list : []).filter((k) => k && typeof k === "object" && !Array.isArray(k));
  };
  const hintOf = (k) => (typeof k.hint === "string" && k.hint ? k.hint : null);

  // The window starts before the first data day of the property: no tile of the window has a number, and all
  // share one hint ("GA4 data starts …, the window is longer"). It is also the reason for the lists of the
  // window: they are missing too, and "did not arrive" would lie. Otherwise null
  function cutHint(kpi, w) {
    const tiles = kpiTiles(kpi, w);
    const hints = new Set(tiles.map((k) => (isNum(k.value) ? null : hintOf(k))));
    return tiles.length && hints.size === 1 && !hints.has(null) ? Array.from(hints)[0] : null;
  }

  // cut is the hint of a window that starts before the first data day (cutHint): tiles with "—" and the reason
  // as one line under them, not the same phrase in every tile
  function siteKpis(kpi, w, end, cut) {
    const tiles = kpiTiles(kpi, w);
    // no known number and no hint: there are no totals at all (the windows did not arrive), not a row of "—"
    if (!tiles.some((k) => isNum(k.value) || hintOf(k))) {
      return add(el("div", "panel"), noData(isErr(kpi) ? kpi.error
        : tn(Number(w), "no totals for the last {n} day in the snapshots", "no totals for the last {n} days in the snapshots")));
    }
    const box = el("div", "site-kpis");
    for (const k of tiles) box.appendChild(kpiTile(cut ? Object.assign({}, k, {hint: null}) : k, w));
    const caption = end
      ? tn(Number(w), "last {n} day through {day} · change vs the previous {n} day, in percentage points for engagement",
        "last {n} days through {day} · change vs the previous {n} days, in percentage points for engagement", {day: end})
      : tn(Number(w), "last {n} day · change vs the previous {n} day, in percentage points for engagement",
        "last {n} days · change vs the previous {n} days, in percentage points for engagement");
    return add(el("div"), box, cut ? el("p", "caption", cut) : null, el("p", "caption", caption));
  }

  function siteHead(site) {
    const host = typeof site.host === "string" && site.host ? site.host : t("site");
    const end = typeof site.end === "string" && dayNum(site.end) !== null ? dayLabel(site.end) : "—";
    return add(el("div", "site-head small"), link(site.url, host), el("span", "muted", "· " + t("data through {day}", {day: end})),
      add(el("span", "muted", "· "), agoEl(null, N_("updated {ago}"), site.captured_at)));
  }

  // visitors and sessions over the chosen window through the last day of the series: the axis is the calendar
  // days of the window, a gap breaks the line instead of a zero. A series shorter than the window: the caption
  // says for how many days there is data
  function siteChart(sr, w) {
    const box = panel(t("Visitors and sessions by day"), SITE);
    if (!sr || typeof sr !== "object" || Array.isArray(sr)) return add(box, noData(t("no daily series in data.json")));
    const byDay = (rows) => {
      const m = new Map();
      for (const r of Array.isArray(rows) ? rows : []) {
        if (Array.isArray(r) && dayNum(r[0]) !== null) m.set(dayNum(r[0]), isNum(r[1]) ? r[1] : null);
      }
      return m;
    };
    const users = byDay(sr.users), sessions = byDay(sr.sessions), n = Number(w);
    const days = Array.from(users.keys()).concat(Array.from(sessions.keys()));
    const last = days.length ? Math.max.apply(null, days) : null, first = last !== null ? last - n + 1 : null;
    const pts = (m) => { const out = []; if (last !== null) for (let d = first; d <= last; d++) out.push([d, m.has(d) ? m.get(d) : null]); return out; };
    const u = pts(users), ss = pts(sessions);
    const known = u.filter((p, i) => isNum(p[1]) || isNum(ss[i][1])).length;
    const visitorsName = t("visitors"), sessionsName = t("sessions");
    box.appendChild(chartBox((cw) => lines([
      {name: visitorsName, color: SITE, points: u},
      {name: sessionsName, color: SITE_SESSIONS, width: 1.5, points: ss},
    ], {width: cw, height: 180, connectGaps: false, yZero: true, tickLabel: dayFromNum, xLabel: dayFromNum,
      label: t("site visitors and sessions by day")}), noPoints(w)));
    const head = last !== null ? tn(n, "{n} day through {day}", "{n} days through {day}", {day: dayFromNum(last)}) + coverText(known, n)
      : daysText(w);
    return add(box, legend([{color: SITE, text: visitorsName}, {color: SITE_SESSIONS, text: sessionsName}]),
      el("p", "caption", head + " · " + t("daily visitors are unique per day; the tile counts unique visitors over the whole window, not a sum of days")));
  }

  function siteList(title, rows, caption, missing, row) {
    const box = panel(title, SITE);
    if (!Array.isArray(rows)) return add(box, noData(missing));
    const items = rows.filter((r) => r && typeof r === "object" && !Array.isArray(r));
    if (!items.length) return add(box, rows.length ? noData(t("the list is broken")) : el("p", "nodata", t("nothing for the period")));
    const ul = el("ul", "site-list");
    for (const r of items) ul.appendChild(row(r));
    return add(box, el("p", "caption site-cap", caption), ul);
  }

  // a source: "linkedin.com / referral", sessions · share, a thin share bar under the row
  function sourceRow(r) {
    const li = add(el("li", "site-row"), el("div", "site-label", typeof r.label === "string" && r.label ? r.label : "(not set)"),
      el("span", "site-val", fmt(r.sessions) + " · " + shareText(r.share)));
    if (isNum(r.share)) {
      const bar = add(li, el("div", "site-bar")).lastChild;
      bar.setAttribute("aria-hidden", "true");
      add(bar, el("div", "fill")).lastChild.style.width = (Math.min(1, Math.max(0, r.share)) * 100).toFixed(1) + "%";
    }
    return li;
  }

  // a page: the path as a link (https only: link/safeUrl), views · visitors
  function pageRow(r) {
    // "/" as a link is a lone underlined slash 5 px wide: it gets a word, which is also easier to hit
    const path = r.path === "/" ? t("/ (home)") : typeof r.path === "string" && r.path ? r.path : "(not set)";
    return add(el("li", "site-row"), add(el("div", "site-label"), link(r.url, path)),
      el("span", "site-val", fmt(r.views) + " · " + fmt(r.users)));
  }

  // The section of a disabled source (site or apify = null) is not drawn at all, heading included;
  // an error tile or junk keeps the section visible with "no data"
  function showBlock(id, shown) {
    const block = document.getElementById(id);
    if (block) block.hidden = !shown;
    return shown;
  }

  function renderSite() {
    const site = DATA.site;
    if (!showBlock("site-block", siteShown())) return;
    const host = document.getElementById("site");
    if (!host) return;
    if (typeof site !== "object" || Array.isArray(site) || isErr(site)) {
      return add(host, add(el("div", "panel"), noData(isErr(site) ? site.error : t("the section is broken"))));
    }
    const w = state.period;
    const pick = (v) => (v && typeof v === "object" && !Array.isArray(v) ? v[w] : null);
    // a failed part gets a placeholder in its place, the other parts of the section are drawn
    const part = (name, fn) => {
      let node = null;
      try { node = fn(); } catch (e) {
        console.error("site, " + name + ":", e);
        node = add(el("div", "panel"), noData(t("part \"{name}\" failed to render", {name: t(name)})));
      }
      if (node) host.appendChild(node);
    };
    const cut = cutHint(site.kpi, w);
    part(N_("header"), () => siteHead(site));
    part(N_("totals"), () => siteKpis(site.kpi, w, typeof site.end === "string" && dayNum(site.end) !== null ? dayLabel(site.end) : null, cut));
    part(N_("chart"), () => siteChart(site.series, w));
    part(N_("lists"), () => add(el("div", "site-lists"),
      siteList(t("Traffic sources"), pick(site.sources),
        tn(Number(w), "sessions · share of all sessions, last {n} day", "sessions · share of all sessions, last {n} days"),
        cut || t("no traffic sources received"), sourceRow),
      siteList(t("Top pages"), pick(site.pages), tn(Number(w), "views · visitors, last {n} day", "views · visitors, last {n} days"),
        cut || t("no pages received"), pageRow)));
    part(N_("notes"), () => {
      const notes = Array.isArray(site.notes) ? site.notes.filter((n) => typeof n === "string" && n) : [];
      if (!notes.length) return null;
      const ul = el("ul", "notes");
      for (const n of notes) ul.appendChild(el("li", null, n));
      return ul;
    });
  }

  function renderFollowers() {
    const box = add(document.getElementById("followers"), el("div", "panel")).lastChild;
    const fd = DATA.charts && DATA.charts.followers_daily;
    if (!fd || isErr(fd)) return add(box, noData(fd ? fd.error : t("no chart in data.json")));
    const mode = state.followersMode, n = Number(state.period);
    // a long window in growth mode goes by 7-day spans: 90 jagged points of six platforms on a phone are a
    // mess. "Cumulative" and "total" are a level, whose line reads by day too
    const weekly = mode === "day" && n > DAILY_MAX;
    const rowsOf = (p) => (Array.isArray(own(fd, p)) ? own(fd, p) : []);
    // a custom metric is not platform followers: it is neither in the series nor in the legend
    const allPlatforms = platforms();
    // the shared axis is n + 1 days through the last date of the chart (of all platforms, hidden ones too: hiding
    // does not shift the axis); the extra day on the left gives the growth of the first window day. A broken
    // row does not take the section down
    const axis = lastDays([].concat.apply([], allPlatforms.map(rowsOf)), n + 1).map((r) => r[0]);
    const dates = axis.slice(1), buckets = weekly ? weekBuckets(dates.length) : null;
    const series = [], keys = [];
    for (const p of allPlatforms.filter((q) => !state.hidden.has(q))) {
      const byDay = new Map();
      for (const r of rowsOf(p)) if (Array.isArray(r) && isNum(r[1])) byDay.set(dayNum(r[0]), r[1]);
      const vals = axis.map((d) => (byDay.has(dayNum(d)) ? byDay.get(dayNum(d)) : null)), win = vals.slice(1);
      let shown, notes = null;
      if (mode === "day") {
        const daily = win.map((v, i) => (isNum(v) && isNum(vals[i]) ? v - vals[i] : null));
        if (weekly) {
          // the sum of a 7-day span goes by the known days; when not all are known, the tooltip says for how
          // many days: otherwise a week with one known day looks full
          const parts = buckets.map(([a, b]) => daily.slice(a, b + 1));
          shown = parts.map(sumKnown);
          notes = parts.map((part) => weekCover(part.filter(isNum).length, part.length));
        } else shown = daily;
      } else if (mode === "cumulative") {
        const first = win.find(isNum);
        shown = win.map((v) => (isNum(v) && isNum(first) ? v - first : null));
      } else shown = win;
      const hasData = shown.some(isNum);
      keys.push({color: colorOf(p), text: hasData ? nameOf(p) : t("{name} — no points", {name: nameOf(p)})});
      if (hasData) {
        series.push({name: nameOf(p), color: colorOf(p), points: shown.map((v, i) => [i, v]),
          note: notes ? (i) => notes[i] || "" : null});
      }
    }
    // a 7-day span is labelled by its last day: the right label is the last data day, as on the daily chart;
    // the hover label shows the whole range
    const tickAt = (i) => dayLabel(dates[weekly ? buckets[i][1] : i]);
    const hoverAt = (i) => (weekly ? rangeLabel(dates[buckets[i][0]], dates[buckets[i][1]]) : dayLabel(dates[i]));
    box.appendChild(chartBox((w) => lines(series, {
      width: w, height: 200, connectGaps: mode !== "day", dots: mode === "day", yZero: mode !== "total",
      tickLabel: tickAt, xLabel: hoverAt, label: t("followers by platform"),
    }), t("no points for the period")));
    add(box, legend(keys), el("p", "caption", tn(n, "{caption} · last {n} day", "{caption} · last {n} days",
      {caption: t(MODE_CAPTION[weekly ? "week" : mode])})));
  }

  // Threads by week: the account's views and the number of posts. Rows are matched by the week key, so their
  // order in data.json does not matter, a broken row (not an object, week not a string) is skipped; null is a "—" gap, not 0
  function threadsPanel(rows, target) {
    const color = colorOf("threads");
    const box = panel(t("Threads: views by week"), color);
    if (!Array.isArray(rows)) return add(box, noData(rows && rows.error ? rows.error : t("no chart in data.json")));
    const byWeek = new Map();
    for (const r of rows) if (r && typeof r === "object" && typeof r.week === "string" && !byWeek.has(r.week)) byWeek.set(r.week, r);
    const weeks = Array.from(byWeek.keys()).sort();
    const labels = weeks.map(weekLabel), running = runningWeek(weeks);
    const tipLabel = (i) => labels[i] + (running && i === running.index ? running.tip : "");
    const column = (key, what) => {
      const values = weeks.map((wk) => (isNum(byWeek.get(wk)[key]) ? byWeek.get(wk)[key] : null));
      return {values: values, titles: values.map((v, i) => tipLabel(i) + ": " + (isNum(v) ? what + " " + fmt(v) : t("no data")))};
    };
    const views = column("views", t("views")), posts = column("posts", t("posts"));
    box.appendChild(chartBox((w) => bars(labels, views.values, {
      width: w, color: color, titles: views.titles, running: running, label: t("Threads views by week"),
    }), t("no weeks")));
    box.appendChild(el("p", "caption", t("views of all the account's posts in the week; \"—\" means no data, not zero")));
    box.appendChild(el("h3", null, t("Posts per week")));
    // the target is the posts_per_week_target setting: not set, no line and no label
    box.appendChild(chartBox((w) => bars(labels, posts.values, {
      width: w, color: color, titles: posts.titles, running: running, target: isNum(target) ? target : null,
      label: t("Threads posts per week"),
    }), t("no weeks")));
    return add(box, el("p", "caption", t("ISO weeks Mon–Sun, local days ({tz})", {tz: tzText()}) + (running ? running.caption : "")));
  }

  // Joined and left over the chosen window through the last day of the series. A window longer than DAILY_MAX
  // has a bar per 7 days (the sum of the known days): 13 bars read on a phone too. The window sum goes by the
  // known days only, so the caption says for how many days of the window there is data
  function telegramPanel(rows) {
    const color = colorOf("telegram"), n = Number(state.period);
    const box = panel(t("Telegram: joined and left"), color);
    if (!Array.isArray(rows)) return add(box, noData(rows && rows.error ? rows.error : t("no chart in data.json")));
    const win = lastDays(rows, n);
    const known = (part) => part.filter((r) => isNum(r[1]) || isNum(r[2])).length;
    const weekly = win.length > DAILY_MAX;
    const bars = (weekly ? weekBuckets(win.length) : win.map((_, i) => [i, i])).map(([a, b]) => {
      const part = win.slice(a, b + 1), up = sumKnown(part.map((r) => r[1])), down = sumKnown(part.map((r) => r[2]));
      return {label: dayLabel(part[part.length - 1][0]), up: up, down: down,
        title: t("{period}: joined {up}, left {down}", {period: rangeLabel(part[0][0], part[part.length - 1][0]), up: fmt(up), down: fmt(down)}) +
          (weekly ? coverText(known(part), part.length) : "")};
    });
    box.appendChild(chartBox((w) => upDownBars(bars, {width: w, upColor: color, downColor: DOWN,
      label: weekly ? t("joined and left per 7 days") : t("joined and left per day")}), t("no points for the period")));
    const total = t("{period}: joined {up}, left {down}", {period: periodText(n) + coverText(known(win), n),
      up: fmt(sumKnown(win.map((r) => r[1]))), down: fmt(sumKnown(win.map((r) => r[2])))});
    return add(box, legend([{color: color, text: t("joined")}, {color: DOWN, text: t("left")}]),
      el("p", "caption", total + (weekly ? " · " + t("a bar is 7 days up to the date under it; the first may be shorter") : "")));
  }

  // reach by day over the chosen window through the last day of the series; a missing day is a gap in the line, not zero
  function instagramPanel(rows) {
    const color = colorOf("instagram"), n = Number(state.period);
    const box = panel(t("Instagram: reach (organic + paid)"), color);
    if (!Array.isArray(rows)) return add(box, noData(rows && rows.error ? rows.error : t("no chart in data.json")));
    const points = lastDays(rows, n).map((r) => [dayNum(r[0]), isNum(r[1]) ? r[1] : null]);
    const known = points.filter((p) => isNum(p[1])).length;
    box.appendChild(chartBox((w) => lines([{name: t("reach"), color: color, points: points}],
      {width: w, height: 160, connectGaps: false, yZero: true, tickLabel: dayFromNum, xLabel: dayFromNum, label: t("Instagram reach by day")}),
      noPoints(n)));
    return add(box, el("p", "caption", tn(n, "daily, last {n} day", "daily, last {n} days") + (points.length ? coverText(known, n) : "")));
  }

  function contentPanel(ov) {
    const box = panel(t("Posting activity by week"));
    const cw = ov && !isErr(ov) ? ov.content_weeks : ov;
    if (!cw || isErr(cw) || !Array.isArray(cw.weeks)) return add(box, noData(cw && cw.error ? cw.error : t("no chart in data.json")));
    const src = cw.series && typeof cw.series === "object" ? cw.series : {};
    const series = visible().filter((p) => Array.isArray(src[p])).map((p) => ({name: nameOf(p), color: colorOf(p), values: src[p]}));
    const showIg = visible().includes("instagram") && Array.isArray(cw.ig_stories);
    const showTarget = visible().includes("threads") && isNum(cw.threads_target);
    const stories = t("Instagram stories");
    const overlay = showIg ? {name: stories, color: colorOf("instagram"), values: cw.ig_stories} : null;
    const running = runningWeek(cw.weeks);
    box.appendChild(chartBox((w) => stackedBars(cw.weeks.map(weekLabel), series, {
      width: w, overlay: overlay, target: showTarget ? cw.threads_target : null, running: running,
      targetLabel: t("Threads target {n}", {n: fmt(cw.threads_target)}), label: t("posts by week and platform"),
    })));
    const keys = series.map((sr) => ({color: sr.color, text: sr.values.some(isNum) ? sr.name : t("{name} — no data", {name: sr.name})}));
    if (overlay) keys.push({color: overlay.color, text: stories, dashed: true});
    if (showTarget) keys.push({color: TEXT_2, text: t("Threads target"), dashed: true});
    return add(box, legend(keys), el("p", "caption",
      t("ISO weeks Mon–Sun, local days ({tz}); \"—\" means the source is unknown, not zero", {tz: tzText()}) +
      (running ? running.caption : "")));
  }

  // platform charts: a panel is drawn only if the platform is visible and its chart is in data.json;
  // a disabled platform has no key in charts
  const PLATFORM_PANELS = [["threads", "threads_weekly"], ["telegram", "telegram_joined_left"], ["instagram", "instagram_reach"]];

  function renderCharts() {
    const box = document.getElementById("charts");
    const ch = DATA.charts && typeof DATA.charts === "object" ? DATA.charts : null;
    const ov = DATA.overview;
    if (!ch || isErr(ch)) {
      box.appendChild(add(panel(), noData(ch ? ch.error : t("no charts in data.json"))));
    } else {
      const cw = ov && !isErr(ov) && ov.content_weeks && !isErr(ov.content_weeks) ? ov.content_weeks : null;
      const draw = {
        threads: (rows) => threadsPanel(rows, cw ? cw.threads_target : null),
        telegram: telegramPanel,
        instagram: instagramPanel,
      };
      for (const [p, key] of PLATFORM_PANELS) {
        if (visible().includes(p) && key in ch) box.appendChild(draw[p](ch[key]));
      }
    }
    box.appendChild(contentPanel(ov));   // the data is in overview.content_weeks: a failure of charts leaves it alone
  }

  function renderPosts() {
    const box = document.getElementById("posts");
    const posts = DATA.posts;
    if (!posts || isErr(posts)) return add(box, noData(posts ? posts.error : t("no posts in data.json")));
    // a custom metric has no posts: it has no panel here at all, not "no data"
    for (const p of visible().filter((q) => !isMetric(q))) {
      const pn = panel(nameOf(p), colorOf(p));
      const list = posts[p];
      if (!Array.isArray(list)) { box.appendChild(add(pn, noData(list && list.error ? list.error : t("no list")))); continue; }
      if (!list.length) { box.appendChild(add(pn, el("p", "nodata", t("no posts")))); continue; }
      const ul = el("ul", "post-list");
      for (const post of list) {
        if (!post || typeof post !== "object") continue;
        const text = typeof post.text === "string" && post.text.trim() ? post.text : t("post without text");
        const metrics = (Array.isArray(post.metrics) ? post.metrics : [])
          .filter((m) => m && typeof m === "object").map((m) => (m.label || "") + " " + fmt(m.value));
        ul.appendChild(add(el("li", "post"), add(el("div", "post-text"), link(post.url, text)),
          el("div", "post-meta", [dateTimeLocal(post.date)].concat(metrics).join(" · "))));
      }
      box.appendChild(add(pn, ul));
    }
  }

  /* ── Apify limit: the spending of the LinkedIn collector ── */

  // a whole number is "$5", otherwise exactly two decimals: "$2.40", not "$2.4"
  const usd = (v) => (!isNum(v) ? "—" : "$" + (Number.isInteger(v) ? fmt(v)
    : v.toLocaleString(formats().locale, {minimumFractionDigits: 2, maximumFractionDigits: 2})));

  // a token panel: the amount spent of the limit, a progress bar, the reset date and a warning
  function apifyPanel(a) {
    const box = panel(typeof a.title === "string" && a.title ? a.title : t("token"));
    if (isErr(a)) return add(box, noData(a.error));
    const warn = typeof a.warn === "string" && a.warn ? a.warn : null;
    box.className = "panel apify" + (warn ? " warn" : "");
    const head = add(el("div", "aud"), el("span", "big", usd(a.used_usd)), el("span", "muted", t("of {limit}", {limit: usd(a.limit_usd)})),
      el("span", "share num", shareText(a.share)));
    const bar = el("div", "progress");
    bar.setAttribute("role", "progressbar");
    bar.setAttribute("aria-label", t("limit used: {name}", {name: box.firstChild.textContent}));
    bar.setAttribute("aria-valuemin", "0");
    bar.setAttribute("aria-valuemax", "100");
    const share = isNum(a.share) ? Math.min(1, Math.max(0, a.share)) : 0;
    bar.setAttribute("aria-valuenow", String(Math.round(share * 100)));
    add(bar, el("div", "fill")).lastChild.style.width = (share * 100).toFixed(1) + "%";
    const reset = typeof a.resets_on === "string" && a.resets_on ? el("p", "caption", t("resets {day}", {day: dateLabel(a.resets_on)})) : null;
    // a warning is not color only: an icon and text
    return add(box, head, bar, reset, warn ? el("p", "caption stale-text", "⚠ " + warn) : null);
  }

  function renderApify() {
    const a = DATA.apify;
    if (!showBlock("apify-block", a !== null && a !== undefined && !unfinished("linkedin"))) return;
    const host = document.getElementById("apify");
    if (!host) return;
    const rows = a && Array.isArray(a.accounts)
      ? a.accounts.filter((r) => r && typeof r === "object" && !Array.isArray(r)) : [];
    if (!rows.length) return add(host, add(el("div", "panel"), noData(isErr(a) ? a.error : t("the section is broken"))));
    const list = el("div", "apify-list");
    for (const r of rows) list.appendChild(apifyPanel(r));
    add(host, list, add(el("p", "caption"), agoEl(null, N_("snapshot {ago}"), a.captured_at)));
  }

  /* ── what can be connected: a static page takes no keys, so a card ends with a phrase for the coding agent ── */

  const CONNECT_FEW = 3;                    // fewer sources work: the first offers stand in the card row

  // the phrase goes to the clipboard; without access to it (plain http on a local network) it gets selected
  function copyButton(text, source) {
    const b = el("button", "copy", t("copy for the agent"));
    b.type = "button";
    const manual = () => {
      try {
        const range = document.createRange(), sel = window.getSelection();
        range.selectNodeContents(source);
        sel.removeAllRanges();
        sel.addRange(range);
      } catch (e) { /* no selection API: the phrase is on the screen anyway */ }
      b.textContent = t("selected: press Ctrl+C");
    };
    b.addEventListener("click", () => {
      const done = () => { b.textContent = t("copied"); setTimeout(() => { b.textContent = t("copy for the agent"); }, 2000); };
      try { navigator.clipboard.writeText(text).then(done, manual); } catch (e) { manual(); }
    });
    return b;
  }

  // difficulty is three dots and a word: not color alone
  function levelBadge(i) {
    const level = isNum(i.level) ? Math.min(3, Math.max(1, Math.round(i.level))) : null;
    if (level === null) return null;
    const dots = el("span", "level-dots", "●".repeat(level) + "○".repeat(3 - level));
    dots.setAttribute("aria-hidden", "true");
    return add(el("span", "level level-" + level), dots, el("span", null, i.level_text || ""));
  }

  function connectCard(i) {
    const open = i.state === "unfinished";
    const box = el("article", "card connect-card" + (open ? " unfinished" : ""));
    box.style.setProperty("--pc", own(COLORS, i.key) || (i.key === "site" ? SITE : NEED));
    add(box, add(el("div", "connect-head"), el("h3", "card-title", i.title), levelBadge(i)));
    const about = el("div", "connect-about");
    if (i.gives) about.appendChild(el("p", null, i.gives));
    if (open) about.appendChild(el("p", "stale-text", "⚠ " + t("set up is not finished: {missing}", {missing: i.missing || "—"})));
    else if (i.needs) about.appendChild(el("p", "small muted", t("you need: {needs}", {needs: i.needs})));
    about.appendChild(el("p", "small muted", [i.via, i.cost].filter(Boolean).join(" · ")));
    box.appendChild(about);
    if (typeof i.prompt === "string" && i.prompt) {
      const text = el("span", "prompt-text", i.prompt);
      const row = add(el("div", "connect-actions"), copyButton(i.prompt, text));
      if (safeUrl(i.guide)) row.appendChild(link(i.guide, t("guide")));
      add(box, add(el("div", "prompt"), text, row));
    }
    return box;
  }

  function connectList(items) {
    const grid = el("div", "cards");
    for (const i of items) grid.appendChild(connectCard(i));
    return grid;
  }

  // The first offers take the free places of the card row while few sources work: the row of a person with one
  // source is full, and their own charts still come right below. The widest row has CARD_COLUMNS places; an offer
  // that would start a new row on a narrower screen is hidden there (it is in the list at the bottom too), except
  // an unfinished source: it needs the person's attention on any screen
  const CARD_COLUMNS = 3;

  function rowOffers() {
    const c = DATA.connect, taken = order().length;
    if (emptyPage() || !c || !isNum(c.connected) || c.connected >= CONNECT_FEW) return [];
    return connectItems().slice(0, Math.max(0, CARD_COLUMNS - taken)).map((i, n) => {
      const box = connectCard(i), fits = n < 2 - taken;
      box.className += " offer" + (i.state === "unfinished" || (n === 0 && fits) ? "" : fits ? " from-medium" : " from-wide");
      return box;
    });
  }

  function renderConnect() {
    const items = connectItems(), first = emptyPage();
    showBlock("connect-top-block", items.length > 0 && first);
    showBlock("connect-block", items.length > 0 && !first);
    if (!items.length) return;
    const how = el("p", "connect-how", t("Copy the phrase and send it to your coding agent (Claude Code, Codex) opened in the dashboard folder. It does the set-up and asks you only for the keys."));
    if (first) {
      return add(document.getElementById("connect-top"), how,
        el("p", "connect-how muted", t("Start with one, the easiest come first. To see a full page before that, ask the agent to run scripts/demo.py.")),
        connectList(items));
    }
    // folded by default; a source left half-way opens it, unless it already stands in the card row. The choice
    // survives a redraw of the page
    const inRow = rowOffers().length;
    const box = el("details", "connect-more");
    box.open = state.connectOpen === null ? items.slice(inRow).some((i) => i.state === "unfinished") : state.connectOpen;
    box.addEventListener("toggle", () => { state.connectOpen = Boolean(box.open); });
    add(box, el("summary", null, tn(items.length, "What else you can connect: {n} source", "What else you can connect: {n} sources")), how, connectList(items));
    add(document.getElementById("connect"), box);
  }

  const STATUS = {ok: N_("ok"), stale: N_("stale"), missing: N_("no snapshot")};

  // The section is redrawn both by render() and by the timer (tick): the status depends on the snapshot age,
  // and the page may stay open longer than the threshold; then "ok" turns "stale" without a reload
  function renderHealth() {
    const host = document.getElementById("health");
    host.replaceChildren();
    const box = add(host, el("div", "panel")).lastChild;
    const rows = DATA.health;
    // nothing is enabled: "what you can connect" already says so, an empty health section adds nothing
    if (!showBlock("health-block", !(Array.isArray(rows) && !rows.length && connectItems().length))) return;
    if (!Array.isArray(rows)) return add(box, noData(rows && rows.error ? rows.error : t("no health block in data.json")));
    // the rows follow the jobs of the enabled sources: an empty list means nothing is enabled
    if (!rows.length) return add(box, el("p", "nodata", t("no source is enabled")));
    const ul = el("ul", "health");
    for (const r of rows) {
      if (!r || typeof r !== "object") continue;
      // the age is counted now: the page may have stayed open longer than the threshold
      const ts = parseTs(r.captured_at);
      let status = STATUS[r.status] ? r.status : "missing";
      if (status === "ok" && ts !== null && isNum(r.threshold_h) && Date.now() - ts > r.threshold_h * 3600000) status = "stale";
      const detail = el("div", "detail");
      add(detail, ts === null ? el("span", null, t("no snapshot yet")) : agoEl(null, N_("snapshot {ago}"), r.captured_at),
        el("span", null, " · " + t("threshold {n} h", {n: fmt(r.threshold_h)})));
      // days until the token ends are calendar local days: 0 expires today, below zero has expired
      const left = r.token_days_left;
      if (isNum(left)) {
        const token = left < 0 ? t("token expired") : left === 0 ? t("token expires today") : tn(left, "token: {n} day", "token: {n} days");
        detail.appendChild(el("span", left < 14 ? "stale-text" : null, " · " + token));
      }
      if (r.last_error) detail.appendChild(el("span", null, " · " + t("error: {error}", {error: r.last_error})));
      // partial failures of the latest snapshot: the snapshot is usable, the status does not change
      const partial = r.partial && typeof r.partial === "object" && !Array.isArray(r.partial) ? Object.keys(r.partial) : [];
      const partLine = partial.length
        ? el("div", "detail", t("partial: {parts}", {parts: partial.map((k) => k + " — " + r.partial[k]).join("; ")})) : null;
      ul.appendChild(add(el("li"), el("span", "badge " + status, t(STATUS[status])), el("span", null, r.title || r.key || t("source")), detail, partLine));
    }
    box.appendChild(ul);
  }

  /* ── loop ── */

  function render() {
    if (!DATA) return;
    pending = [];
    syncPeriod();
    document.getElementById("status").hidden = true;
    // a container may be missing: a cached index.html of another version with a new app.js
    for (const id of ["summary", "cards", "connect-top", "site", "followers", "charts", "posts", "apify", "health", "connect"]) {
      const box = document.getElementById(id);
      if (box) box.replaceChildren();
    }
    // The summary, the shared chart, the platform charts and the posts are about platforms. A page of custom
    // metrics only (or with no sources) skips them: they would hold an empty axis, "—" every week and no posts
    const hasPlatforms = platforms().length > 0;
    for (const id of ["summary", "followers-block", "charts-block", "posts-block"]) showBlock(id, hasPlatforms);
    // with nothing on the page the period has nothing to switch
    showBlock("period", !emptyPage());
    const ofPlatforms = ["summary", "followers", "charts", "posts"];
    const sections = [["static", renderStatic], ["header", renderHeader], ["summary", renderSummary], ["cards", renderCards],
      ["site", renderSite], ["followers", renderFollowers], ["charts", renderCharts], ["posts", renderPosts],
      ["apify", renderApify], ["health", renderHealth], ["connect", renderConnect]];
    for (const [id, fn] of sections) {
      if (!hasPlatforms && ofPlatforms.includes(id)) continue;
      section(id, fn);
    }
    for (const [box, draw, emptyText] of pending) drawInto(box, draw, emptyText);
    pending = [];
  }

  // a section in its own try: one failure does not take the others down
  function section(id, fn) {
    try { fn(); } catch (e) {
      console.error("section " + id + ":", e);
      // the header has no single container (title, period, filter sit apart): its placeholder goes to the status line
      if (id === "header") showStatus(t("no data: {reason}", {reason: t("the header failed to render")}));
      else if (document.getElementById(id)) document.getElementById(id).replaceChildren(noData(t("the section failed to render")));
    }
  }

  // every 30 s: "N min ago" across the page and the health statuses, both depend on the current time
  function tick() {
    document.querySelectorAll("[data-ago]").forEach(paintAgo);
    if (DATA && document.getElementById("health")) section("health", renderHealth);
  }

  function showStatus(msg) {
    const st = document.getElementById("status");
    st.textContent = msg;
    st.hidden = false;
  }

  function init() {
    loadState();
    document.querySelectorAll("[data-mode]").forEach((b) => b.addEventListener("click", () => {
      state.followersMode = b.dataset.mode;
      saveState();
      render();
    }));
    let timer = null;
    window.addEventListener("resize", () => {
      clearTimeout(timer);
      timer = setTimeout(() => {
        const w = document.documentElement.clientWidth;
        if (w !== lastWidth) { lastWidth = w; render(); }
      }, 150);
    });
    setInterval(tick, 30000);
    // without data.json the page has no catalog: this message is English, like a diagnostic
    fetch("data.json", {cache: "no-store"})
      .then((r) => { if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); })
      .then((d) => {
        if (!d || typeof d !== "object" || Array.isArray(d)) throw new Error("expected an object");
        DATA = d;
        lastWidth = document.documentElement.clientWidth;
        render();
      })
      .catch((e) => showStatus("Could not load data.json: " + (e && e.message ? e.message : String(e)) + fileHint()));
  }

  // a page opened by a double click (file://) cannot read data.json: the browser does not let fetch read files
  // from disk. The person needs a hint on what to do, not "Failed to fetch"
  function fileHint() {
    try {
      return window.location && window.location.protocol === "file:"
        ? " — open the page through an HTTP server: in the dashboard folder run .venv/bin/python -m http.server -d out 8765 --bind 127.0.0.1 (on Windows .venv\\Scripts\\python.exe), then open 127.0.0.1:8765 in the browser"
        : "";
    } catch (e) { return ""; }
  }

  init();
})();
