/* Дашборд: fetch("data.json") → рендер. Без сборки, без библиотек, без внешних запросов.
 * Всё, что приходит из data.json (тексты постов, подписи, причины ошибок), попадает в DOM
 * только как текст: textContent / createElement / setAttribute — HTML-парсер не участвует.
 * Любой блок может прийти плиткой {"error": "..."} — он пишет «нет данных: …», остальное рисуется.
 * Страница ничего не знает о владельце: заголовок, пояс своих суток и окна периода приходят в data.ui.
 */
(function () {
  "use strict";

  const NS = "http://www.w3.org/2000/svg";
  // Встроенный список — только запас для имён и цветов: какие площадки на странице, решает data.order.
  // Цвета — те же, что render.COLORS: они нужны, если в data.json нет colors или там мусор.
  const PLATFORMS = ["threads", "telegram", "linkedin", "instagram", "youtube", "habr"];
  const COLORS = {threads: "#ff9f43", telegram: "#4aa3ff", instagram: "#ff5fa2", youtube: "#ff5252", linkedin: "#a78bfa", habr: "#e3e35a"};
  const NAMES = {threads: "Threads", telegram: "Telegram", instagram: "Instagram", youtube: "YouTube", linkedin: "LinkedIn", habr: "Хабр"};
  const DOWN = "#c9a26b", NEED = "#8b93a3", SURFACE = "#171a21", TEXT_2 = "#b3b9c4";
  const DAY_MS = 86400000;
  const STALE_PAGE_H = 2;                   // рендер раз в час: дольше 2 ч — дашборд не обновляется
  const STORE_KEY = "social-dashboard:v1";
  // запас для data.json без ui (собран старым рендером); окна — те же, что blocks.WINDOWS рендера (тест сверяет)
  const DEFAULT_TITLE = "Мой дашборд";
  const DEFAULT_WINDOWS = ["7", "30", "90"];
  // Ключ карточки — площадка или своя метрика «m_<имя>». Списка своих метрик страница не знает: какие
  // карточки есть, решает data.order, поэтому фильтр и сохранённое состояние принимают любой ключ такого вида
  const KEY_RE = /^[A-Za-z][A-Za-z0-9_]{0,63}$/;
  const METRIC_RE = /^m_[A-Za-z0-9_]{1,62}$/;
  // Окно длиннее — дневные столбики и приросты складываются по 7 дней: 90 столбиков на 300 px телефона —
  // по 3 px, ни столбика, ни подписи не разобрать. Месяц по дням ещё читается (около 8 px на день)
  const DAILY_MAX = 31;
  // подписи дат на линиях — не чаще чем раз в столько px: на телефоне три (края и середина), на широком
  // экране — через несколько дней, а не три даты на метр графика
  const TICK_PX = 110;
  const MODES = ["day", "cumulative", "total"];
  const MODE_CAPTION = {
    day: "прирост за день — разница с предыдущим днём; пропуск — нет снимка за один из двух дней",
    week: "прирост за 7 дней — сумма известных дневных приростов; семидневки считаются назад от последнего дня, " +
      "первая может быть короче; «5 из 7 дн.» в подсказке — прирост известен не за все дни; пропуск — ни одного " +
      "известного дня",
    cumulative: "накопленный прирост с первого известного дня периода",
    total: "подписчиков всего",
  };
  // верх карточки: подписчики или просмотры (у Instagram — охват, подпись приходит в views.label).
  // По умолчанию — что на площадке важнее: у Telegram рост канала виден по подписчикам, у остальных —
  // по просмотрам; у LinkedIn просмотров нет (views = null) — переключателя нет. Выбор человека — в localStorage
  const CARD_MODES = ["followers", "views"];
  const DEFAULT_CARD_MODE = {threads: "views", telegram: "followers", instagram: "views", youtube: "views", habr: "views"};

  let DATA = null;
  // period — null, пока не пришёл data.json: окна берутся из data.ui, сохранённое сверяется с ними в syncPeriod
  const state = {period: null, hidden: new Set(), followersMode: "day", cardModes: {}};
  let savedPeriod = null;
  let pending = [];                         // [контейнер, draw(ширина) → svg|null, текст-заглушка]
  let lastWidth = 0;

  /* ── состояние: localStorage только в try/catch, без него страница работает так же ── */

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
    } catch (e) { /* хранилище недоступно или испорчено — значения по умолчанию */ }
  }

  function saveState() {
    try {
      window.localStorage.setItem(STORE_KEY, JSON.stringify(
        {period: state.period, followersMode: state.followersMode, hidden: Array.from(state.hidden), cardModes: state.cardModes}));
    } catch (e) { /* приватный режим, запрет хранилища — состояние живёт до перезагрузки */ }
  }

  /* ── data.ui: заголовок, пояс своих суток, окна периода; мусор или нет ui — запасные значения ── */

  const uiOf = () => (DATA && DATA.ui && typeof DATA.ui === "object" && !Array.isArray(DATA.ui) ? DATA.ui : {});

  function pageTitle() {
    const t = uiOf().title;
    return typeof t === "string" && t.trim() ? t.trim() : DEFAULT_TITLE;
  }

  // часы от UTC: тот же диапазон, что принимает конфиг; иначе — UTC
  function offsetHours() {
    const h = uiOf().utc_offset_hours;
    return isNum(h) && h >= -12 && h <= 14 ? h : 0;
  }

  // «UTC+7», «UTC−5», «UTC+5:30», «UTC» — подпись своих суток
  function tzText() {
    const h = offsetHours();
    if (h === 0) return "UTC";
    const m = Math.round(Math.abs(h) * 60);
    return "UTC" + (h > 0 ? "+" : "−") + Math.floor(m / 60) + (m % 60 ? ":" + pad2(m % 60) : "");
  }

  // окна периода — целые числа суток строками, по порядку data.ui.windows, без повторов
  function windows() {
    const raw = uiOf().windows;
    const out = [];
    for (const w of Array.isArray(raw) ? raw : []) {
      const s = typeof w === "number" && Number.isInteger(w) ? String(w) : w;
      if (typeof s === "string" && /^[1-9]\d{0,3}$/.test(s) && !out.includes(s)) out.push(s);
    }
    return out.length ? out : DEFAULT_WINDOWS.slice();
  }

  // выбранный период — одно из окон data.json; сохранённого окна там нет — первое окно списка
  function syncPeriod() {
    const ws = windows();
    const want = state.period || savedPeriod;
    state.period = ws.includes(want) ? want : ws[0];
  }

  /* ── форматирование ── */

  const isNum = (v) => typeof v === "number" && Number.isFinite(v);
  const isErr = (x) => x !== null && typeof x === "object" && !Array.isArray(x) && "error" in x;
  const pad2 = (n) => String(n).padStart(2, "0");
  const isKey = (p) => typeof p === "string" && KEY_RE.test(p);
  // значение по ключу из data.json — только собственное поле: ключ «constructor» не достаёт функцию из прототипа
  const own = (o, k) => (o && typeof o === "object" && Object.prototype.hasOwnProperty.call(o, k) ? o[k] : undefined);
  // сумма известных значений; ни одного — null: «не знаем», а не 0
  const sumKnown = (vs) => { const k = vs.filter(isNum); return k.length ? k.reduce((a, b) => a + b, 0) : null; };

  // Число по-русски. Минус — типографский U+2212, не дефис из toLocaleString; что округлилось до нуля
  // (−0, 1e−25), — «0» без знака. Знаков после запятой: у целого — ни одного; от 1 по модулю — до двух
  // (рейтинг 4,85, выручка 1 234,56); меньше 1 — до трёх значащих цифр (доля 0,034, прирост 0,004):
  // своя метрика бывает дробной, и один знак после запятой превращал 0,034 в «0». Хвост плавающей
  // запятой (0,0040000000000000036) отрезает то же округление
  function fmt(v) {
    if (!isNum(v)) return "—";
    const a = Math.abs(v);
    const digits = Number.isInteger(a) ? 0 : a >= 1 ? 2 : Math.min(20, 2 - Math.floor(Math.log10(a)));
    const s = a.toLocaleString("ru-RU", {maximumFractionDigits: digits});
    return v < 0 && s !== "0" ? "−" + s : s;
  }

  // со знаком: «+5», «−0,003»; что печатается нулём — «0» без знака, а не «+0» или «−0»
  function signed(v) {
    if (!isNum(v)) return "—";
    const s = fmt(Math.abs(v));
    return s === "0" ? "0" : (v > 0 ? "+" : "−") + s;
  }

  // рост аудитории — зелёный, падение — приглушённый, без красного; цвет — по тому, что напечатано
  const trend = (v) => (!isNum(v) || fmt(v) === "0" ? "flat" : v > 0 ? "up" : "down");

  // доля изменения 0,35 → «+35 %», целые проценты; неизвестно — «—». Округление по модулю:
  // Math.round(−12,5) = −12, а рост и падение на одну и ту же долю должны выглядеть одинаково
  const pctRound = (v) => (isNum(v) ? Math.sign(v) * Math.round(Math.abs(v) * 100) + 0 : null);
  function pct(v) {
    const r = pctRound(v);
    if (r === null || !Number.isFinite(r)) return "—";   // ±1e308 · 100 = ±Infinity — мусор, не процент
    return r > 0 ? "+" + fmt(r) + " %" : r < 0 ? "−" + fmt(-r) + " %" : "0 %";
  }

  // рост от 10 раз — кратностью: «в 21 раз» читается, «+2 029 %» нет; иначе — null
  const TIMES_FROM = 10;
  function timesText(v) {
    // та же граница мусора, что у pct(): доля, которая в процентах уходит в Infinity, — «—», а не «в 10^306 раз»
    if (!isNum(v) || !Number.isFinite(v * 100) || v + 1 < TIMES_FROM) return null;
    const n = Math.round(v + 1);
    return "в " + fmt(n) + " " + plural(n, "раз", "раза", "раз");
  }

  function compact(v) {
    if (!isNum(v)) return "—";
    const a = Math.abs(v);
    if (a >= 1e6) return fmt(Math.round(v / 1e5) / 10) + " млн";
    if (a >= 1e4) return fmt(Math.round(v / 1e3)) + " тыс.";
    return fmt(Math.round(v * 10) / 10);
  }

  function plural(n, one, few, many) {
    const a = Math.abs(n) % 100, b = a % 10;
    if (a > 10 && a < 20) return many;
    if (b === 1) return one;
    return b > 1 && b < 5 ? few : many;
  }

  // «7 дней», «1 день», «3 дня» — окно периода в подписях
  const daysText = (w) => w + " " + plural(Number(w), "день", "дня", "дней");

  const parseTs = (iso) => { const t = Date.parse(iso); return Number.isFinite(t) ? t : null; };

  // "2026-10-19" → "19.10": даты в data.json уже по своим суткам
  function dayLabel(d) {
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(d));
    return m ? m[3] + "." + m[2] : String(d);
  }

  // как dayLabel, но с годом, если он не текущий: «27.11», «05.01.2027»
  function dateLabel(d) {
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(d));
    if (!m) return String(d);
    return m[3] + "." + m[2] + (String(DATA.today || "").slice(0, 4) === m[1] ? "" : "." + m[1]);
  }

  // календарный номер дня для оси X (дата без времени, сдвигов поясов нет)
  const dayNum = (d) => { const t = Date.parse(String(d) + "T00:00:00Z"); return Number.isFinite(t) ? Math.round(t / DAY_MS) : null; };
  const dayFromNum = (n) => { const d = new Date(n * DAY_MS); return pad2(d.getUTCDate()) + "." + pad2(d.getUTCMonth() + 1); };
  const isoDay = (n) => new Date(n * DAY_MS).toISOString().slice(0, 10);

  // Ряд по дням [[дата, …]] → ровно n строк по последнюю дату ряда: ось графика — всё выбранное окно.
  // Дня нет в ряду (пропуск, история короче окна, data.json старого рендера) — строка [дата] без значений:
  // короткая история видна пустым началом оси, а не растягивается на всю ширину. Строка без даты — мимо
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

  // Семидневки окна из n дней: [первый, последний] индекс. Считаются назад от последнего дня, поэтому
  // последняя — ровно те 7 дней, что в окне «7 дней»; первая короче, если n не делится на 7 (90 = 6 + 12 · 7)
  function weekBuckets(n) {
    const out = [];
    for (let b = n - 1; b >= 0; b -= 7) out.unshift([Math.max(0, b - 6), b]);
    return out;
  }

  const rangeLabel = (d0, d1) => (d0 === d1 ? dayLabel(d0) : dayLabel(d0) + "–" + dayLabel(d1));
  // « (данные за 30 из 90 дней)» — у суммы и графика за окно, где известны не все дни; все известны — ничего
  const coverText = (known, n) => (known < n ? " (данные за " + known + " из " + n + " " + plural(n, "дня", "дней", "дней") + ")" : "");
  // то же короче — для строки ряда в подсказке наведения, где у каждой площадки своё покрытие: « (5 из 7 дн.)»
  const weekCover = (known, n) => (known < n ? " (" + known + " из " + n + " дн.)" : "");

  // день относительно DATA.today: «сегодня», «вчера», иначе «19.10»
  function dayName(d) {
    const n = dayNum(d), t = dayNum(DATA.today);
    if (n !== null && t !== null && n === t) return "сегодня";
    if (n !== null && t !== null && n === t - 1) return "вчера";
    return dayLabel(d);
  }

  // ISO-момент → "19.10 16:10" по своим суткам (data.ui.utc_offset_hours), а не по поясу браузера
  function dateTimeLocal(iso) {
    const t = parseTs(iso);
    if (t === null) return "—";
    const d = new Date(t + offsetHours() * 3600000);
    return pad2(d.getUTCDate()) + "." + pad2(d.getUTCMonth() + 1) + " " + pad2(d.getUTCHours()) + ":" + pad2(d.getUTCMinutes());
  }

  function ago(iso) {
    const t = parseTs(iso);
    if (t === null) return "—";
    const min = Math.floor((Date.now() - t) / 60000);
    if (min < 1) return "только что";
    if (min < 60) return min + " мин назад";
    const h = Math.floor(min / 60);
    return h < 48 ? h + " ч назад" : Math.floor(h / 24) + " дн. назад";
  }

  const weekLabel = (w) => { const m = /W(\d+)$/.exec(String(w)); return m ? "W" + m[1] : String(w); };

  // ISO-неделя своей даты «YYYY-MM-DD», как timeutil.iso_week рендера: {week: "2026-W51", day: 1..7, пн = 1}.
  // Год недели — год её четверга: 01.01.2027 (пятница) — 2026-W53
  function isoWeek(d) {
    const n = dayNum(d);
    if (n === null) return null;
    const day = new Date(n * DAY_MS).getUTCDay() || 7, thu = n + 4 - day;
    const year = new Date(thu * DAY_MS).getUTCFullYear();
    return {week: year + "-W" + pad2(Math.floor((thu - Date.UTC(year, 0, 1) / DAY_MS) / 7) + 1), day: day};
  }

  // Неделя сегодняшнего дня (DATA.today) ещё идёт: её сумма — за прошедшие дни, а не за семь, и без пометки
  // выглядит провалом. weeks — ключи недель ряда («2026-W51»); недели сегодня в ряду нет — null
  function runningWeek(weeks) {
    const cur = isoWeek(DATA.today), i = cur ? weeks.indexOf(cur.week) : -1;
    if (i < 0) return null;
    const days = cur.day + " " + plural(cur.day, "день", "дня", "дней");
    return {index: i, tip: " (идёт, день " + cur.day + " из 7)",
      caption: "; " + weekLabel(cur.week) + " ещё идёт — бледный столбик, сумма за " + days + " из 7"};
  }

  // бледная заливка и пунктир — столбик недели, которая ещё идёт; текстом это говорят подсказка и подпись
  const RUNNING_BAR = {"fill-opacity": 0.4, "stroke-dasharray": "3 2", "stroke-width": 1};
  const barAttrs = (base, running, color) => (running ? Object.assign({stroke: color}, RUNNING_BAR, base) : base);

  /* ── DOM: только текст ── */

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

  const noData = (reason) => el("p", "nodata", "нет данных: " + (reason ? String(reason) : "причина неизвестна"));

  // ссылка — только со схемой https, иначе просто текст; чужой сайт не получает ни opener, ни referrer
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

  // «N мин назад» пересчитывается в браузере каждые 30 с
  function agoEl(cls, prefix, iso) {
    const e = el("span", cls);
    e.dataset.ago = typeof iso === "string" ? iso : "";
    e.dataset.prefix = prefix;
    paintAgo(e);
    return e;
  }

  function paintAgo(e) {
    e.textContent = e.dataset.prefix + (e.dataset.ago ? ago(e.dataset.ago) : "—");
    if (e.dataset.staleH) {
      const t = parseTs(e.dataset.ago);
      e.classList.toggle("stale-text", t === null || Date.now() - t > Number(e.dataset.staleH) * 3600000);
    }
  }

  const colorOf = (p) => {
    const c = DATA && own(DATA.colors, p);
    return typeof c === "string" && /^#[0-9a-fA-F]{6}$/.test(c) ? c : (own(COLORS, p) || NEED);
  };
  const cardOf = (p) => own(DATA.cards, p);
  // название — из карточки; карточки нет (плитка ошибки) — встроенное имя площадки, у своей метрики — имя
  // из ключа: «m_newsletter» → «newsletter»
  const nameOf = (p) => {
    const c = cardOf(p);
    return (c && !isErr(c) && typeof c.title === "string" && c.title) || own(NAMES, p) ||
      (METRIC_RE.test(p) ? p.slice(2).replace(/_/g, " ") : String(p));
  };
  // своя метрика: ключ m_<имя> или карточка kind = "metric". В «аудиторию всего», общий график подписчиков,
  // выход контента и посты она не входит — у неё нет ни подписчиков площадки, ни публикаций
  const isMetric = (p) => METRIC_RE.test(p) || (cardOf(p) || {}).kind === "metric";
  const order = () => (Array.isArray(DATA.order) ? DATA.order.filter(isKey) : PLATFORMS);
  const visible = () => order().filter((p) => !state.hidden.has(p));
  // площадки страницы — order без своих метрик; скрытые фильтром тоже: фильтр прячет ряд, а не раздел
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

  // график рисуется после вставки в DOM: viewBox = реальная ширина, текст 1:1 в пикселях
  function chartBox(draw, emptyText) {
    const box = el("div", "chart");
    pending.push([box, draw, emptyText]);
    return box;
  }

  function drawInto(box, draw, emptyText) {
    let node = null;
    try { node = draw(Math.max(200, Math.floor(box.clientWidth || 300))); } catch (e) { console.error("график:", e); }
    box.appendChild(node || el("p", "nodata", emptyText || "нет точек"));
  }

  /* ── SVG: пять примитивов ── */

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
    const t = s("text", {x: x, y: y, "text-anchor": anchor || "start"}, parent);
    t.textContent = str;
    return t;
  }

  // Подпись на столбиках (число над столбиком, подпись ориентира у правого края): обводка цветом
  // карточки под буквами — текст читается и там, где ложится на столбик или пунктир ориентира
  function haloTxt(parent, x, y, str, anchor) {
    const t = txt(parent, x, y, str, anchor);
    t.setAttribute("stroke", SURFACE);
    t.setAttribute("stroke-width", "4");
    t.setAttribute("stroke-linejoin", "round");
    t.setAttribute("paint-order", "stroke");
    return t;
  }

  function tip(node, str) { s("title", {}, node).textContent = str; }

  const lin = (d0, d1, r0, r1) => (v) => (d1 === d0 ? (r0 + r1) / 2 : r0 + (v - d0) * (r1 - r0) / (d1 - d0));

  // круглые деления; шаг — целое ≥ 1 (без 2,5): на графиках только счётчики (подписчики, посты, охват)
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

  // Левое поле под подписи делений оси Y: «10 тыс.» в 36 px не влезала и резалась краем. Текст до вставки
  // в DOM не измерить, поэтому ширина — по числу знаков (шрифт 11 px — около 6,2 px на знак) плюс отступ
  const padFor = (ticks, label, min) => Math.max(min, Math.ceil(8 + 6.2 * Math.max.apply(null, ticks.map((v) => label(v).length))));

  // Деления оси X линии на отрезке [lo, hi] (целые: номер дня или точки) при ширине поля px: последнее — всегда
  // (самая свежая дата), дальше назад с шагом не чаще TICK_PX, и первое. Близкие к краю промежуточные
  // подписи убирает lines(): 90 дней на телефоне — три даты, на широком экране — через 9 дней
  function axisTicks(lo, hi, px) {
    const span = hi - lo, out = [lo];
    if (!(span > 0)) return out;
    const step = Math.max(1, Math.ceil(span * TICK_PX / Math.max(1, px)));
    const back = [];
    for (let v = hi; v > lo; v -= step) back.unshift(v);
    return out.concat(back);
  }

  // label — подпись деления: по умолчанию со знаком (прирост бывает отрицательным)
  function yGrid(root, ticks, y, x0, x1, label) {
    for (const v of ticks) {
      s("line", {class: "grid", x1: x0, x2: x1, y1: y(v), y2: y(v)}, root);
      txt(root, x0 - 6, y(v) + 4, (label || compact)(v), "end");
    }
  }

  // столбик: скругление 4px на конце с данными, у основания — прямой угол
  function barPath(x, base, w, end) {
    const r = Math.min(4, w / 2, Math.abs(base - end)), dir = end < base ? 1 : -1;
    return "M" + x + "," + base + " V" + (end + dir * r) + " Q" + x + "," + end + " " + (x + r) + "," + end +
      " H" + (x + w - r) + " Q" + (x + w) + "," + end + " " + (x + w) + "," + (end + dir * r) + " V" + base + " Z";
  }

  // подписи оси X: самая свежая всегда, остальные — с шагом, чтобы не налезали
  const showLabel = (i, n, slotPx) => (n - 1 - i) % Math.max(1, Math.ceil(44 / Math.max(1, slotPx))) === 0;

  const pathD = (pts, x, y) => pts.map((p, i) => (i ? "L" : "M") + x(p[0]).toFixed(1) + "," + y(p[1]).toFixed(1)).join(" ");

  // 1. Спарклайн: линия только через известные дни (null не превращается в 0); label — для экранного диктора.
  //    Под линией три даты — начало, середина, конец окна: без них не понять, где какой день.
  function spark(points, color, w, label) {
    const known = points.map((p, i) => [i, Array.isArray(p) && isNum(p[1]) ? p[1] : null, p && p[0]])
      .filter((p) => p[1] !== null);
    if (!known.length) return null;
    // линия — 64px, как раньше (44 было мало: всплеск просмотров сплющивал остальные дни); B — полоса под даты
    const B = 16, h = 64 + B, pd = 6;
    let lo = Math.min.apply(null, known.map((p) => p[1])), hi = Math.max.apply(null, known.map((p) => p[1]));
    if (lo === hi) { lo -= 1; hi += 1; }
    const x = lin(0, Math.max(1, points.length - 1), pd, w - pd), y = lin(lo, hi, h - B - pd, pd);
    const root = svgRoot(w, h, label || "подписчики");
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

  // Наведение на линию: вертикальная черта у ближайшего известного дня, точки рядов
  // и подпись «03.11: 31 063» (у нескольких рядов — дата и по строке на ряд). Мышь — пока курсор над
  // графиком; палец — тап или проводка вбок (touch-action: pan-y в CSS оставляет вертикальную прокрутку
  // странице), подпись остаётся до следующего касания. Вместо <title> у точек: родная подсказка браузера
  // ждёт секунду и ловит только саму точку.
  //   g.pick(sx) -> {px, dots: [[cx, cy, цвет]], lines: [строка], y0} | null; sx — в единицах viewBox
  function hoverable(root, g) {
    root.setAttribute("class", "hoverable");
    const layer = s("g", {}, root);   // последний в svg — поверх линий
    const show = (e) => {
      const rect = root.getBoundingClientRect();
      if (!rect || !rect.width || !isNum(e.clientX)) return;
      const hit = g.pick((e.clientX - rect.left) * g.w / rect.width);   // экранные px -> единицы viewBox
      layer.replaceChildren();
      if (!hit) return;
      s("line", {x1: hit.px, x2: hit.px, y1: g.top, y2: g.bottom, stroke: TEXT_2, "stroke-width": 1, "stroke-dasharray": "3 3"}, layer);
      for (const [cx, cy, color] of hit.dots) s("circle", {cx: cx, cy: cy, r: 4, fill: color, stroke: SURFACE, "stroke-width": 2}, layer);
      const right = hit.px > g.w / 2;                                   // подпись — к середине, мимо курсора
      hit.lines.forEach((str, i) => {
        txt(layer, right ? hit.px - 12 : hit.px + 12, hit.y0 + i * 15, str, right ? "end" : "start").setAttribute("class", "hover-label");
      });
    };
    root.addEventListener("pointermove", show);
    root.addEventListener("pointerdown", show);
    root.addEventListener("pointerleave", (e) => { if (e.pointerType === "mouse") layer.replaceChildren(); });
  }

  // 2. Столбики по неделям; null — пропуск с «—», настоящий 0 — плоская черта; target — пунктир ориентира
  //    (подпись — opts.targetLabel, без неё «ориентир N»); opts.running — неделя, которая ещё идёт:
  //    {index, tip} — её столбик бледный, с пунктиром, tip дописан к подписи в подсказке по умолчанию.
  //    Один ряд — values + opts.color/opts.titles. Несколько — opts.series = [{color, values, titles}]:
  //    столбики недели стоят группой в её слоте с зазором 2px, у каждого своя подсказка на своей доле слота
  function bars(labels, values, opts) {
    if (!labels.length) return null;   // пустой ввод — заглушка вместо пустой сетки
    const series = opts.series || [{color: opts.color, values: values, titles: opts.titles}];
    const n = series.length, w = opts.width, h = 150, R = 8, T = 16, B = 22;
    const known = [];
    series.forEach((sr) => sr.values.forEach((v) => { if (isNum(v)) known.push(v); }));
    const ticks = niceTicks(0, Math.max(1, Math.max.apply(null, known.concat([isNum(opts.target) ? opts.target : 0]))), 3);
    const L = padFor(ticks, compact, 36);
    const y = lin(0, ticks[ticks.length - 1], h - B, T);
    const root = svgRoot(w, h, opts.label);
    yGrid(root, ticks, y, L, w - R);
    // пунктир ориентира — под столбиками и числами над ними: число на его высоте он не перечёркивает
    if (isNum(opts.target)) targetLine(root, L, w - R, y(opts.target));
    const slot = (w - L - R) / Math.max(1, labels.length), gap = n > 1 ? 2 : 0;
    // один ряд — 60 % слота, как всегда; группа — до 80 % слота; столбик не шире 24px
    const bw = n > 1 ? Math.max(1, Math.min(24, (slot * 0.8 - gap * (n - 1)) / n)) : Math.min(24, slot * 0.6);
    const roomy = (n > 1 ? bw + gap : slot) >= 24;   // число над столбиком — когда на него приходится ≥ 24px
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
    if (isNum(opts.target)) haloTxt(root, w - R, y(opts.target) - 4, opts.targetLabel || "ориентир " + fmt(opts.target), "end");
    return root;
  }

  // пунктир ориентира от x1 до x2 на высоте y
  function targetLine(root, x1, x2, y) {
    s("line", {x1: x1, x2: x2, y1: y, y2: y, stroke: TEXT_2, "stroke-width": 1, "stroke-dasharray": "4 4"}, root);
  }

  // 3. Пришли/ушли: вверх и вниз от нуля, общий масштаб; null — пропуск.
  //    rows = [{label — подпись оси, up, down, title — подсказка}]: столбик — день или семидневка
  function upDownBars(rows, opts) {
    const w = opts.width, h = 160, R = 8, T = 10, B = 22;
    const vals = [];
    rows.forEach((r) => { if (isNum(r.up)) vals.push(r.up); if (isNum(r.down)) vals.push(r.down); });
    if (!vals.length) return null;
    const top = niceTicks(0, Math.max(1, Math.max.apply(null, vals)), 2);
    const max = top[top.length - 1], y = lin(-max, max, h - B, T);
    const magnitude = (v) => compact(Math.abs(v)), L = padFor([max], magnitude, 36);
    const root = svgRoot(w, h, opts.label);
    yGrid(root, [max, 0, -max], y, L, w - R, magnitude);   // вниз — величина «ушли», без минуса
    // 2px зазор между соседями; столбик не шире 24px — 13 семидневок на широком экране не превращаются в плиты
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

  // 4. Линии: series = [{name, color, points: [[x, y|null]], dashedFrom?, width?, note?}]; x — целое (номер дня
  //    или точки), opts.tickLabel(x) — подпись деления оси X, opts.xLabel(x) — дата в подсказке наведения;
  //    sr.note(x) — хвост строки ряда в подсказке (покрытие семидневки); connectGaps — уровень (подписчики)
  //    соединяется через пропуск, прирост — нет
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
    // точка на каждом дне — пока между соседними днями ≥ 6 px; 90 дней на телефоне — по 3 px, кружки
    // радиусом 3 слились бы в полосу. Одиночная точка между пропусками рисуется всегда: без неё её не видно
    const dots = opts.dots && (w - L - R) / Math.max(1, xMax - xMin) >= 6;
    const xTicks = opts.tickLabel ? axisTicks(xMin, xMax, w - L - R) : [];
    xTicks.forEach((t, i, all) => {
      const px = x(t), edge = i === 0 || i === all.length - 1;
      if (!edge && (px - x(all[0]) < 50 || x(all[all.length - 1]) - px < 50)) return;
      txt(root, px, h - 6, opts.tickLabel(t), i === 0 ? "start" : i === all.length - 1 ? "end" : "middle");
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

  // 5. Столбики с разбивкой по площадкам; сегмент null не рисуется (≠ 0), между сегментами зазор 2px;
  //    overlay — отдельная пунктирная линия (сторис), target — пунктир ориентира; opts.running — неделя, которая
  //    ещё идёт: {index, tip} — столбик бледный, tip дописан к её подписи в подсказке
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
    if (isNum(opts.target)) targetLine(root, L, w - R, y(opts.target));   // под столбиками, как в bars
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
    // подпись ориентира — последней: поверх столбиков и точек сторис
    if (isNum(opts.target)) haloTxt(root, w - R, y(opts.target) - 4, opts.targetLabel || "ориентир " + fmt(opts.target), "end");
    return root;
  }

  /* ── разделы ── */

  function renderHeader() {
    const title = pageTitle();
    document.title = title;
    const h1 = document.getElementById("title");
    if (h1) h1.textContent = title;
    const upd = document.getElementById("updated");
    upd.replaceChildren(agoEl(null, "Обновлено ", DATA.generated_at));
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
    // на длинном окне прирост идёт семидневками (renderFollowers) — кнопка говорит, что на графике
    const weekly = Number(state.period) > DAILY_MAX;
    document.querySelectorAll("[data-mode]").forEach((b) => {
      b.setAttribute("aria-pressed", String(b.dataset.mode === state.followersMode));
      if (b.dataset.mode === "day") b.textContent = weekly ? "прирост за 7 дней" : "прирост за день";
    });
  }

  // кнопки периода — по окнам data.ui.windows: новое окно в рендере появляется на странице без правки html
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
    const tile = add(el("div", "tile"), el("div", "label", "Аудитория всего"));
    if (!a || isErr(a)) return add(tile, noData(a && a.error));
    const skippedTotal = Array.isArray(a.skipped_total) ? a.skipped_total : [];
    // ни у одной площадки нет ряда — сумма 0 ничего не значит; свои метрики в аудиторию не входят
    const none = platforms().every((p) => skippedTotal.includes(p));
    add(tile, el("div", "big", (a.total === 0 && none) || !isNum(a.total) ? "—" : fmt(Math.round(a.total))));
    const d = a.delta ? a.delta[state.period] : null;
    const line = add(el("div", "small"), el("span", trend(d) + " num", signed(d)), el("span", "muted", " за " + daysText(state.period)));
    const skipped = a.skipped && Array.isArray(a.skipped[state.period]) ? a.skipped[state.period] : [];
    if (skipped.length && isNum(d)) line.appendChild(el("span", "muted", " (без: " + skipped.map(nameOf).join(", ") + ")"));
    tile.appendChild(line);
    if (skippedTotal.length && !none) tile.appendChild(el("div", "small muted", "без: " + skippedTotal.map(nameOf).join(", ")));
    return tile;
  }

  // «выход контента за период» из недельных рядов: окно → столько последних ISO-недель, сколько в нём
  // недель с округлением (7 дней — текущая, 30 — 4, 90 — 13); недель в ряду меньше — подпись называет
  // столько, сколько сложено
  function contentWeeksN(cw) {
    const want = Math.max(1, Math.round(Number(state.period) / 7));
    return cw && Array.isArray(cw.weeks) && cw.weeks.length ? Math.min(want, cw.weeks.length) : want;
  }

  function contentTile(cw) {
    const weeksN = contentWeeksN(cw);
    const label = weeksN === 1 ? "эта неделя" : weeksN + " " + plural(weeksN, "последняя неделя", "последние недели", "последних недель");
    const tile = add(el("div", "tile"), el("div", "label", "Выход контента · " + label));
    if (!cw || isErr(cw)) return add(tile, noData(cw && cw.error));
    const series = cw.series && typeof cw.series === "object" ? cw.series : {};
    // Сумма последних weeksN недель — только когда известна каждая: неделя null (история короче, список
    // публикаций обрезан) превратила бы сумму в число за меньший срок под подписью всех недель. Тогда «—»
    // и сколько недель известно: « (8 из 13 нед.)»; ни одной — просто «—»: «не знаем», а не 0
    const lastWeeks = (arr) => {
      const vs = (Array.isArray(arr) ? arr : []).slice(-weeksN), known = vs.filter(isNum).length;
      const sum = known === weeksN ? vs.reduce((x, y) => x + y, 0) : null;
      return {sum: sum, text: fmt(sum) + (sum === null && known > 0 ? " (" + known + " из " + weeksN + " нед.)" : "")};
    };
    const row = el("div", "content-row small");
    let total = null;
    const without = [];
    for (const p of visible()) {
      if (own(series, p) === undefined) continue;   // своей метрики и выключенной площадки в рядах нет
      const v = lastWeeks(series[p]);
      if (v.sum !== null) total = (total || 0) + v.sum; else without.push(nameOf(p));
      const dot = el("span", "dot");
      dot.style.setProperty("--pc", colorOf(p));
      add(row, add(el("span"), dot, el("span", null, nameOf(p) + " " + v.text)));
    }
    if (visible().includes("instagram") && Array.isArray(cw.ig_stories)) {
      row.appendChild(el("span", "muted", "сторис Instagram " + lastWeeks(cw.ig_stories).text));
    }
    // итог — по площадкам, известным за все недели; остальные названы, как в «Аудитории всего»
    return add(tile, el("div", "big", fmt(total)), row,
      total !== null && without.length ? el("div", "small muted", "без: " + without.join(", ")) : null);
  }

  function renderSummary() {
    const box = document.getElementById("summary");
    if (!box) return;
    const ov = DATA.overview;
    if (!ov || isErr(ov)) {
      box.appendChild(add(el("div", "tile"), el("div", "label", "Аудитория и выход контента"), noData(ov && ov.error)));
      return;
    }
    add(box, audienceTile(ov.audience), contentTile(ov.content_weeks));
  }

  // «за период» — колонки «подпись над числом» в строку; не влезли — переносятся.
  // Подсказка-ссылка (лучший пост недели) — ссылка на самом числе; текстовая — сноской под строкой
  function metricList(list) {
    if (!Array.isArray(list) || !list.length) return el("p", "nodata", "нет данных за период");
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

  // views карточки — объект режима «просмотры» или null (ряда нет, плитка ошибки, мусор)
  const viewsOf = (c) => (c.views && typeof c.views === "object" && !Array.isArray(c.views) && !isErr(c.views) ? c.views : null);
  const viewsLabel = (v) => (typeof v.label === "string" && v.label ? v.label : "просмотры");
  const cardMode = (p) => own(state.cardModes, p) || own(DEFAULT_CARD_MODE, p) || "followers";

  function modeToggle(p, v, mode) {
    const box = el("div", "seg");
    box.setAttribute("role", "group");
    box.setAttribute("aria-label", "Что показывать: " + nameOf(p));
    for (const [m, text] of [["followers", "подписчики"], ["views", viewsLabel(v)]]) {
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

  // Линия карточки — за выбранный период, как цифры над ней: из ряда spark (дни по последний день ряда)
  // берутся дни окна — те же, что в сумме и приросте. Ряд длиннее окна — обрезается; короче (история ещё
  // копится, data.json старого рендера) — начало оси пустое, линия начинается там, где начинается ряд
  const periodPoints = (pts) => lastDays(pts, Number(state.period));
  // «к прошлым 7 дням»
  const daysDative = (w) => w + " " + plural(Number(w), "дню", "дням", "дням");

  // Прироста за окно нет, а ряд накрывает окно и начинается внутри него: истории меньше окна, и «—»
  // объясняется датой начала ряда. Подпись — только когда начало ряда видно в spark: перед первой точкой окна
  // есть дни ряда, и ни в одном нет числа. Иначе «ряд с …» соврал бы:
  // - ряд короче окна (data.json старого рендера) — что было до его начала, неизвестно;
  // - первая точка окна — первый день spark (окно 90 при spark на 90 дней) — что было днём раньше, не видно;
  // - известная точка раньше первой точки окна — ряд начался раньше (пропуск в окне, ряд устарел), причину
  //   называет подсказка блока под «за период»
  function sinceHint(c) {
    const spark = Array.isArray(c.spark) ? c.spark.filter(Array.isArray) : [];
    const days = spark.map((p) => dayNum(p[0])).filter((d) => d !== null);
    const pts = periodPoints(spark), first = pts.find((p) => isNum(p[1])), lo = Math.min.apply(null, days);
    if (!first || lo > dayNum(pts[0][0])) return null;
    const start = dayNum(first[0]);
    if (lo >= start || spark.some((p) => isNum(p[1]) && dayNum(p[0]) !== null && dayNum(p[0]) < start)) return null;
    return el("span", "muted", " · ряд с " + dateLabel(first[0]));
  }

  // Строка двух последних шагов ряда. Почасовой источник (cadence "hourly" или поля нет) — «вчера» и «сегодня»
  // по своим суткам. Суточный ("daily") снимается раз в сутки, в начале своих суток: его today и yesterday —
  // разницы соседних суточных снимков, а не прирост за сегодняшний и вчерашний день, поэтому подписи —
  // «сутками раньше» и «за сутки», а подсказка наведения говорит, откуда числа и когда последний снимок
  function dayRow(c) {
    const daily = c.cadence === "daily";
    const row = add(el("div", "days"),
      add(el("span"), el("span", null, daily ? "сутками раньше " : "вчера "), el("span", trend(c.yesterday) + " num", signed(c.yesterday))),
      add(el("span"), el("span", null, daily ? "за сутки " : "сегодня "), el("span", trend(c.today) + " num", signed(c.today))));
    if (daily) row.setAttribute("title", dailyStepHint(c.step_end));
    return row;
  }

  // step_end — день последнего снимка шага; ряд устарел (null) или мусор — без даты
  function dailyStepHint(end) {
    const day = typeof end === "string" && /^\d{4}-\d{2}-\d{2}$/.test(end) && dayNum(end) !== null;
    const last = day ? " (последний — " + dayLabel(end) + ")" : "";
    return "источник собирается раз в сутки: «за сутки» — разница двух последних суточных снимков" + last +
      ", «сутками раньше» — такая же разница на сутки раньше";
  }

  // label — подпись числа у своей метрики («подписчики рассылки»); у площадки null: её число — подписчики,
  // это и так видно по переключателю и линии
  function followersTop(box, c, color, label) {
    const w = state.period;
    const d = c.delta && typeof c.delta === "object" ? c.delta[w] : null;
    add(box, add(el("div", "aud"), el("span", "big", fmt(c.audience)), label ? el("span", "muted", label) : null,
      add(el("span", "small"), el("span", trend(d) + " num", signed(d)), el("span", "muted", " за " + daysText(w)),
        isNum(d) ? null : sinceHint(c))));
    box.appendChild(dayRow(c));
    box.appendChild(chartBox((cw) => spark(periodPoints(c.spark), color, cw, (label || "подписчики") + " за " + daysText(w)),
      "нет точек за " + daysText(w)));
  }

  // просмотры за период, % к таким же прошлым дням, два последних дня ряда, линия за тот же период.
  // Окна кончаются на views.end — последнем полном дне источника; отставание (YouTube ~3 сут.) видно
  // по датам строки дней: «15.10 20 · 16.10 30» вместо «вчера»
  function viewsTop(box, v, color) {
    const w = state.period, label = viewsLabel(v);
    const total = v.total && typeof v.total === "object" ? v.total[w] : null;
    const ch = v.change && typeof v.change === "object" ? v.change[w] : null;
    const times = timesText(ch);
    add(box, add(el("div", "aud"), el("span", "big", fmt(total)),
      add(el("span", "small"), el("span", trend(pctRound(ch)) + " num", times || pct(ch)),
        el("span", "muted", times ? " больше, чем за прошлые " + daysText(w) : " к прошлым " + daysDative(w)))));
    const days = add(el("div", "days"), el("span", "muted", label + " за " + daysText(w)));
    for (const r of Array.isArray(v.days) ? v.days : []) {
      if (Array.isArray(r)) add(days, add(el("span"), el("span", null, dayName(r[0]) + " "), el("span", "num", fmt(r[1]))));
    }
    box.appendChild(days);
    box.appendChild(chartBox((cw) => spark(periodPoints(v.spark), color, cw, label + " за " + daysText(w)),
      "нет точек за " + daysText(w)));
  }

  // 🔥 серия дней с постом у названия — короче строки «дней с поста» и заметнее.
  // Сегодня поста ещё нет — серия жива до конца дня, огонь приглушён. Серии нет — сколько дней без поста
  function streakBadge(c) {
    const n = c.streak, d = c.days_since_post;
    if (isNum(n) && n > 0) {
      const days = fmt(n) + " " + plural(n, "день", "дня", "дней");
      const atRisk = d === 1;
      const b = el("span", atRisk ? "streak at-risk num" : "streak num", "🔥 " + fmt(n));
      const hint = days + " подряд с постом" + (atRisk ? " · сегодня поста ещё нет" : "");
      b.setAttribute("title", hint);
      b.setAttribute("aria-label", hint);
      return b;
    }
    if (n === 0 && isNum(d) && d > 0) return el("span", "streak-off", fmt(d) + " " + plural(d, "день", "дня", "дней") + " без поста");
    return null;
  }

  function card(p, c) {
    const color = colorOf(p);
    const box = el("article", "card");
    box.style.setProperty("--pc", color);
    const live = c && typeof c === "object" && !Array.isArray(c) && !isErr(c);
    const metric = live && isMetric(p);
    // шапка: слева название, под ним аккаунт (у своей метрики — её ссылка) и 🔥 серия; переключатель —
    // отдельно в правом верхнем углу: в одной строке с названием длинный хендл сдвигал его то вправо, то вниз
    const sub = live ? add(el("div", "card-sub"), c.handle ? el("span", "card-handle", c.handle) : null,
      metric ? metricLink(c.link) : null, streakBadge(c)) : null;
    const head = add(el("div", "card-head"),
      add(el("div", "card-id"), el("h2", "card-title", nameOf(p)), sub && sub.children.length ? sub : null));
    box.appendChild(head);
    if (!live) return add(box, noData(c ? c.error : "карточки нет в data.json"));
    const views = viewsOf(c), mode = views ? cardMode(p) : "followers";
    if (views) head.appendChild(modeToggle(p, views, mode));
    if (mode === "views") viewsTop(box, views, color); else followersTop(box, c, color, metric ? metricLabel(c) : null);
    const period = c.period && typeof c.period === "object" ? c.period[state.period] : null;
    add(box, add(el("div"), el("h3", null, "за " + daysText(state.period)), metricList(period)));
    // пульса может не быть (у Threads его нет): тогда строки нет совсем, а не «пульс: —»
    if (c.pulse && typeof c.pulse === "object" && !Array.isArray(c.pulse) && !isErr(c.pulse)) {
      add(box, add(el("div", "pulse"), el("span", null, (c.pulse.label || "пульс") + ": "), el("span", "v", fmt(c.pulse.value)),
        c.pulse.hint ? el("span", "muted", " · " + c.pulse.hint) : null));
    }
    if (Array.isArray(c.notes) && c.notes.length) {
      const ul = el("ul", "notes");
      for (const n of c.notes) ul.appendChild(el("li", null, n));
      box.appendChild(ul);
    }
    return add(box, agoEl("card-foot", "обновлено ", c.captured_at));
  }

  // своя метрика: подпись числа из данных («подписчики рассылки»), запас — «значение»
  const metricLabel = (c) => (typeof c.audience_label === "string" && c.audience_label.trim() ? c.audience_label.trim() : "значение");

  // ссылка своей метрики — только https (safeUrl), текстом — хост и путь; иначе ссылки нет совсем
  function metricLink(url) {
    const href = safeUrl(url);
    if (!href) return null;
    const a = link(href, shortUrl(href));
    a.className = "card-handle";
    return a;
  }

  function renderCards() {
    const box = document.getElementById("cards");
    // ни площадок, ни своих метрик, а сайт включён: ряд карточек скрыт — просьба «включите источник»
    // соврала бы, раздел «Сайт» ниже рисуется как обычно
    const siteOn = DATA.site !== null && DATA.site !== undefined;
    if (!showBlock("cards", order().length > 0 || !siteOn)) return;
    for (const p of visible()) box.appendChild(card(p, isErr(DATA.cards) ? DATA.cards : cardOf(p)));
    if (!order().length) box.appendChild(el("p", "nodata", "ни одной площадки и своей метрики: включите источник в config.toml"));
    else if (!visible().length) box.appendChild(el("p", "nodata", "все карточки скрыты фильтром"));
  }

  /* ── сайт: Google Analytics 4. Не площадка — без чипа фильтра и цвета площадки, по общему переключателю периода ── */

  // Бирюзовый #45fafc — самый далёкий от цветов площадок светлый тон, различимый с ними и при цветовой
  // слепоте, с контрастом ≥ 4,5:1 к тёмной поверхности, как остальная палитра страницы.
  // Сессии на графике — нейтральный серый линией тоньше: две бирюзовые линии в 2 px на глаз не различаются.
  // Посетители — главное, сессии — фон.
  const SITE = "#45fafc", SITE_SESSIONS = "#8b93a3";

  // доля 0,62 → «62 %»; больше нуля, но меньше половины процента — «<1 %», а не «0 %»
  function shareText(v) {
    if (!isNum(v) || !Number.isFinite(v * 100)) return "—";
    if (v > 0 && v < 0.005) return "<1 %";
    return fmt(Math.round(v * 100)) + " %";
  }

  // изменение доли в процентных пунктах: 0,05 → «+5 п.п.»; округление по модулю, как у pct()
  const ppRound = (v) => (isNum(v) && Number.isFinite(v * 100) ? Math.sign(v) * Math.round(Math.abs(v) * 100) + 0 : null);
  function ppText(v) {
    const r = ppRound(v);
    if (r === null) return "—";
    return (r > 0 ? "+" : r < 0 ? "−" : "") + fmt(Math.abs(r)) + " п.п.";
  }

  // плитка KPI: число крупно, изменение к прошлому окну цветом тренда (как у карточек), подсказка мелко.
  // «к прошлым N дням» — одной подписью под рядом плиток: в узкой плитке телефона фраза рвалась по словам
  function kpiTile(k, w) {
    const share = k.unit === "share";
    const label = typeof k.label === "string" && k.label ? k.label : String(k.key || "метрика");
    const tile = add(el("div", "tile kpi"), el("div", "label", label), el("div", "big", share ? shareText(k.value) : fmt(k.value)));
    const ch = isNum(k.change) ? k.change : null;
    const times = share ? null : timesText(ch);
    const line = add(el("div", "small"), el("span", trend(share ? ppRound(ch) : pctRound(ch)) + " num", share ? ppText(ch) : times || pct(ch)),
      times ? el("span", "muted", " больше") : null);
    if (isNum(k.prev)) line.setAttribute("title", "прошлые " + daysText(w) + ": " + (share ? shareText(k.prev) : fmt(k.prev)));
    tile.appendChild(line);
    if (typeof k.hint === "string" && k.hint) tile.appendChild(el("div", "kpi-hint", k.hint));
    return tile;
  }

  const kpiTiles = (kpi, w) => {
    const list = kpi && typeof kpi === "object" && !Array.isArray(kpi) ? own(kpi, w) : null;
    return (Array.isArray(list) ? list : []).filter((k) => k && typeof k === "object" && !Array.isArray(k));
  };
  const hintOf = (k) => (typeof k.hint === "string" && k.hint ? k.hint : null);

  // Окно начато раньше первого дня данных ресурса: у всех плиток окна числа нет, подсказка у всех одна
  // («данные в GA4 с ДД.ММ — окно длиннее»). Это причина и для плиток, и для списков окна: их тоже
  // нет, а «источники не пришли» соврало бы. Иначе — null
  function cutHint(kpi, w) {
    const tiles = kpiTiles(kpi, w);
    const hints = new Set(tiles.map((k) => (isNum(k.value) ? null : hintOf(k))));
    return tiles.length && hints.size === 1 && !hints.has(null) ? Array.from(hints)[0] : null;
  }

  // cut — подсказка окна, начатого раньше первого дня данных (cutHint): плитки с «—», причина — одной строкой
  // под ними, а не одна и та же фраза в каждой плитке
  function siteKpis(kpi, w, end, cut) {
    const tiles = kpiTiles(kpi, w);
    // ни одного известного числа и ни одной подсказки — итогов нет вовсе (окна не пришли), а не ряд «—»
    if (!tiles.some((k) => isNum(k.value) || hintOf(k))) {
      return add(el("div", "panel"), noData(isErr(kpi) ? kpi.error : "итогов за " + daysText(w) + " нет в снимках"));
    }
    const box = el("div", "site-kpis");
    for (const k of tiles) box.appendChild(kpiTile(cut ? Object.assign({}, k, {hint: null}) : k, w));
    return add(el("div"), box, cut ? el("p", "caption", cut) : null, el("p", "caption", "за " + daysText(w) +
      (end ? " по " + end : "") + " · изменение — к таким же прошлым " + daysDative(w) + ", у вовлечённости — в процентных пунктах"));
  }

  function siteHead(site) {
    const host = typeof site.host === "string" && site.host ? site.host : "сайт";
    const end = typeof site.end === "string" && dayNum(site.end) !== null ? dayLabel(site.end) : "—";
    return add(el("div", "site-head small"), link(site.url, host), el("span", "muted", "· данные по " + end),
      agoEl("muted", "· обновлено ", site.captured_at));
  }

  // посетители и сессии за выбранное окно по последний день ряда: ось — календарные дни окна, пропуск —
  // разрыв линии, а не ноль. Ряд короче окна — подпись говорит, за сколько дней данные есть
  function siteChart(sr, w) {
    const box = panel("Посетители и сессии по дням", SITE);
    if (!sr || typeof sr !== "object" || Array.isArray(sr)) return add(box, noData("ряда по дням нет в data.json"));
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
    box.appendChild(chartBox((cw) => lines([
      {name: "посетители", color: SITE, points: u},
      {name: "сессии", color: SITE_SESSIONS, width: 1.5, points: ss},
    ], {width: cw, height: 180, connectGaps: false, yZero: true, tickLabel: dayFromNum, xLabel: dayFromNum,
      label: "посетители и сессии сайта по дням"}), "нет точек за " + daysText(w)));
    return add(box, legend([{color: SITE, text: "посетители"}, {color: SITE_SESSIONS, text: "сессии"}]),
      el("p", "caption", daysText(w) + (last !== null ? " по " + dayFromNum(last) + coverText(known, n) : "") +
        " · посетители дня — уникальные за сутки; в плитке — уникальные за всё окно, это не сумма дней"));
  }

  function siteList(title, rows, caption, missing, row) {
    const box = panel(title, SITE);
    if (!Array.isArray(rows)) return add(box, noData(missing));
    const items = rows.filter((r) => r && typeof r === "object" && !Array.isArray(r));
    if (!items.length) return add(box, rows.length ? noData("список пришёл битым") : el("p", "nodata", "за период пусто"));
    const ul = el("ul", "site-list");
    for (const r of items) ul.appendChild(row(r));
    return add(box, el("p", "caption site-cap", caption), ul);
  }

  // источник: «linkedin.com / referral», сессии · доля, под строкой тонкая полоска доли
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

  // страница: путь ссылкой (только https — link/safeUrl), просмотры · посетители
  function pageRow(r) {
    // «/» ссылкой — одинокий подчёркнутый слэш в 5 px шириной: подписываем, по нему и попасть легче
    const path = r.path === "/" ? "/ (главная)" : typeof r.path === "string" && r.path ? r.path : "(not set)";
    return add(el("li", "site-row"), add(el("div", "site-label"), link(r.url, path)),
      el("span", "site-val", fmt(r.views) + " · " + fmt(r.users)));
  }

  // Раздел выключенного источника (site или apify = null) не рисуется вовсе, вместе с заголовком;
  // плитка ошибки или мусор — раздел виден и говорит «нет данных»
  function showBlock(id, shown) {
    const block = document.getElementById(id);
    if (block) block.hidden = !shown;
    return shown;
  }

  function renderSite() {
    const site = DATA.site;
    if (!showBlock("site-block", site !== null && site !== undefined)) return;
    const host = document.getElementById("site");
    if (!host) return;
    if (typeof site !== "object" || Array.isArray(site) || isErr(site)) {
      return add(host, add(el("div", "panel"), noData(isErr(site) ? site.error : "раздел пришёл битым")));
    }
    const w = state.period;
    const pick = (v) => (v && typeof v === "object" && !Array.isArray(v) ? v[w] : null);
    // сбой одной части — заглушка на её месте, остальные части раздела рисуются
    const part = (name, fn) => {
      let node = null;
      try { node = fn(); } catch (e) {
        console.error("сайт, " + name + ":", e);
        node = add(el("div", "panel"), noData("часть «" + name + "» не отрисовалась"));
      }
      if (node) host.appendChild(node);
    };
    const cut = cutHint(site.kpi, w);
    part("шапка", () => siteHead(site));
    part("итоги", () => siteKpis(site.kpi, w, typeof site.end === "string" && dayNum(site.end) !== null ? dayLabel(site.end) : null, cut));
    part("график", () => siteChart(site.series, w));
    part("списки", () => add(el("div", "site-lists"),
      siteList("Откуда пришли", pick(site.sources), "сессии · доля всех сессий за " + daysText(w), cut || "источники не пришли", sourceRow),
      siteList("Популярные страницы", pick(site.pages), "просмотры · посетители за " + daysText(w), cut || "страницы не пришли", pageRow)));
    part("заметки", () => {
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
    if (!fd || isErr(fd)) return add(box, noData(fd ? fd.error : "графика нет в data.json"));
    const mode = state.followersMode, n = Number(state.period);
    // длинное окно в режиме прироста — семидневками: 90 ломаных точек шести площадок на телефоне — каша.
    // «Накопленный» и «всего» — уровень, его линия читается и по дням
    const weekly = mode === "day" && n > DAILY_MAX;
    const rowsOf = (p) => (Array.isArray(own(fd, p)) ? own(fd, p) : []);
    // своя метрика — не подписчики площадки: её нет ни в рядах, ни в легенде
    const allPlatforms = platforms();
    // общая ось — n + 1 дней по последнюю дату графика (по всем площадкам, скрытые фильтром тоже: скрытие не
    // сдвигает ось); лишний день слева нужен приросту первого дня окна. Битая строка не роняет раздел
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
          // сумма семидневки — по известным дням; известны не все — подсказка говорит, за сколько дней:
          // иначе неделя с одним известным днём выглядит полной
          const parts = buckets.map(([a, b]) => daily.slice(a, b + 1));
          shown = parts.map(sumKnown);
          notes = parts.map((part) => weekCover(part.filter(isNum).length, part.length));
        } else shown = daily;
      } else if (mode === "cumulative") {
        const first = win.find(isNum);
        shown = win.map((v) => (isNum(v) && isNum(first) ? v - first : null));
      } else shown = win;
      const hasData = shown.some(isNum);
      keys.push({color: colorOf(p), text: nameOf(p) + (hasData ? "" : " — нет точек")});
      if (hasData) {
        series.push({name: nameOf(p), color: colorOf(p), points: shown.map((v, i) => [i, v]),
          note: notes ? (i) => notes[i] || "" : null});
      }
    }
    // семидневка подписана последним днём: правая подпись — последний день данных, как у графика по дням;
    // в подсказке наведения — весь диапазон
    const tickAt = (i) => dayLabel(dates[weekly ? buckets[i][1] : i]);
    const hoverAt = (i) => (weekly ? rangeLabel(dates[buckets[i][0]], dates[buckets[i][1]]) : dayLabel(dates[i]));
    box.appendChild(chartBox((w) => lines(series, {
      width: w, height: 200, connectGaps: mode !== "day", dots: mode === "day", yZero: mode !== "total",
      tickLabel: tickAt, xLabel: hoverAt, label: "подписчики по площадкам",
    }), "нет точек за период"));
    add(box, legend(keys), el("p", "caption", MODE_CAPTION[weekly ? "week" : mode] + " · последние " + daysText(state.period)));
  }

  // Threads по неделям: просмотры аккаунта и число постов. Строки сводятся по ключу week — порядок
  // в data.json не важен, битая строка (не объект, week не строка) пропускается; null — пропуск «—», а не 0
  function threadsPanel(rows, target) {
    const color = colorOf("threads");
    const box = panel("Threads: просмотры по неделям", color);
    if (!Array.isArray(rows)) return add(box, noData(rows && rows.error ? rows.error : "графика нет в data.json"));
    const byWeek = new Map();
    for (const r of rows) if (r && typeof r === "object" && typeof r.week === "string" && !byWeek.has(r.week)) byWeek.set(r.week, r);
    const weeks = Array.from(byWeek.keys()).sort();
    const labels = weeks.map(weekLabel), running = runningWeek(weeks);
    const tipLabel = (i) => labels[i] + (running && i === running.index ? running.tip : "");
    const column = (key, what) => {
      const values = weeks.map((wk) => (isNum(byWeek.get(wk)[key]) ? byWeek.get(wk)[key] : null));
      return {values: values, titles: values.map((v, i) => tipLabel(i) + ": " + (isNum(v) ? what + " " + fmt(v) : "нет данных"))};
    };
    const views = column("views", "просмотры"), posts = column("posts", "постов");
    box.appendChild(chartBox((w) => bars(labels, views.values, {
      width: w, color: color, titles: views.titles, running: running, label: "просмотры Threads по неделям",
    }), "нет недель"));
    box.appendChild(el("p", "caption", "просмотры всех публикаций аккаунта за неделю; «—» — данных нет, это не ноль"));
    box.appendChild(el("h3", null, "Постов в неделю"));
    // ориентир — настройка posts_per_week_target: не задана — ни линии, ни подписи
    box.appendChild(chartBox((w) => bars(labels, posts.values, {
      width: w, color: color, titles: posts.titles, running: running, target: isNum(target) ? target : null,
      label: "постов Threads в неделю",
    }), "нет недель"));
    return add(box, el("p", "caption", "ISO-недели пн–вс по своим суткам (" + tzText() + ")" + (running ? running.caption : "")));
  }

  // Пришли и ушли за выбранное окно по последний день ряда. Окно длиннее DAILY_MAX — столбик на 7 дней
  // (сумма известных дней): 13 столбиков читаются и на телефоне. Сумма за окно — только по известным дням,
  // поэтому подпись говорит, за сколько дней окна данные есть
  function telegramPanel(rows) {
    const color = colorOf("telegram"), n = Number(state.period);
    const box = panel("Telegram: пришли и ушли", color);
    if (!Array.isArray(rows)) return add(box, noData(rows && rows.error ? rows.error : "графика нет в data.json"));
    const win = lastDays(rows, n);
    const known = (part) => part.filter((r) => isNum(r[1]) || isNum(r[2])).length;
    const weekly = win.length > DAILY_MAX;
    const bars = (weekly ? weekBuckets(win.length) : win.map((_, i) => [i, i])).map(([a, b]) => {
      const part = win.slice(a, b + 1), up = sumKnown(part.map((r) => r[1])), down = sumKnown(part.map((r) => r[2]));
      return {label: dayLabel(part[part.length - 1][0]), up: up, down: down,
        title: rangeLabel(part[0][0], part[part.length - 1][0]) + ": пришли " + fmt(up) + ", ушли " + fmt(down) +
          (weekly ? coverText(known(part), part.length) : "")};
    });
    box.appendChild(chartBox((w) => upDownBars(bars, {width: w, upColor: color, downColor: DOWN,
      label: weekly ? "пришли и ушли по 7 дней" : "пришли и ушли по дням"}), "нет точек за период"));
    const total = "за " + daysText(n) + coverText(known(win), n) + ": пришли " + fmt(sumKnown(win.map((r) => r[1]))) +
      ", ушли " + fmt(sumKnown(win.map((r) => r[2])));
    return add(box, legend([{color: color, text: "пришли"}, {color: DOWN, text: "ушли"}]),
      el("p", "caption", total + (weekly ? " · столбик — 7 дней по подписанную дату, первый может быть короче" : "")));
  }

  // охват по дням за выбранное окно по последний день ряда; пропущенный день — пропуск в линии, а не ноль
  function instagramPanel(rows) {
    const color = colorOf("instagram"), n = Number(state.period);
    const box = panel("Instagram: охват (органика + реклама)", color);
    if (!Array.isArray(rows)) return add(box, noData(rows && rows.error ? rows.error : "графика нет в data.json"));
    const points = lastDays(rows, n).map((r) => [dayNum(r[0]), isNum(r[1]) ? r[1] : null]);
    const known = points.filter((p) => isNum(p[1])).length;
    box.appendChild(chartBox((w) => lines([{name: "охват", color: color, points: points}],
      {width: w, height: 160, connectGaps: false, yZero: true, tickLabel: dayFromNum, xLabel: dayFromNum, label: "охват Instagram по дням"}),
      "нет точек за " + daysText(n)));
    return add(box, el("p", "caption", "по дням за " + daysText(n) + (points.length ? coverText(known, n) : "")));
  }

  function contentPanel(ov) {
    const box = panel("Выход контента по неделям");
    const cw = ov && !isErr(ov) ? ov.content_weeks : ov;
    if (!cw || isErr(cw) || !Array.isArray(cw.weeks)) return add(box, noData(cw && cw.error ? cw.error : "графика нет в data.json"));
    const src = cw.series && typeof cw.series === "object" ? cw.series : {};
    const series = visible().filter((p) => Array.isArray(src[p])).map((p) => ({name: nameOf(p), color: colorOf(p), values: src[p]}));
    const showIg = visible().includes("instagram") && Array.isArray(cw.ig_stories);
    const showTarget = visible().includes("threads") && isNum(cw.threads_target);
    const overlay = showIg ? {name: "сторис Instagram", color: colorOf("instagram"), values: cw.ig_stories} : null;
    const running = runningWeek(cw.weeks);
    box.appendChild(chartBox((w) => stackedBars(cw.weeks.map(weekLabel), series, {
      width: w, overlay: overlay, target: showTarget ? cw.threads_target : null, running: running,
      targetLabel: "ориентир Threads " + fmt(cw.threads_target), label: "публикации по неделям и площадкам",
    })));
    const keys = series.map((sr) => ({color: sr.color, text: sr.name + (sr.values.some(isNum) ? "" : " — нет данных")}));
    if (overlay) keys.push({color: overlay.color, text: "сторис Instagram", dashed: true});
    if (showTarget) keys.push({color: TEXT_2, text: "ориентир Threads", dashed: true});
    return add(box, legend(keys), el("p", "caption",
      "ISO-недели пн–вс по своим суткам (" + tzText() + "); «—» — источник неизвестен, это не ноль" +
      (running ? running.caption : "")));
  }

  // графики площадок: панель рисуется, только если площадка видна и её график есть в data.json —
  // у выключенной площадки ключа в charts нет
  const PLATFORM_PANELS = [["threads", "threads_weekly"], ["telegram", "telegram_joined_left"], ["instagram", "instagram_reach"]];

  function renderCharts() {
    const box = document.getElementById("charts");
    const ch = DATA.charts && typeof DATA.charts === "object" ? DATA.charts : null;
    const ov = DATA.overview;
    if (!ch || isErr(ch)) {
      box.appendChild(add(panel(), noData(ch ? ch.error : "графиков нет в data.json")));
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
    box.appendChild(contentPanel(ov));   // данные — в overview.content_weeks, сбой charts его не касается
  }

  function renderPosts() {
    const box = document.getElementById("posts");
    const posts = DATA.posts;
    if (!posts || isErr(posts)) return add(box, noData(posts ? posts.error : "постов нет в data.json"));
    // у своей метрики публикаций нет: её панели здесь нет совсем, а не «нет данных»
    for (const p of visible().filter((q) => !isMetric(q))) {
      const pn = panel(nameOf(p), colorOf(p));
      const list = posts[p];
      if (!Array.isArray(list)) { box.appendChild(add(pn, noData(list && list.error ? list.error : "списка нет"))); continue; }
      if (!list.length) { box.appendChild(add(pn, el("p", "nodata", "постов нет"))); continue; }
      const ul = el("ul", "post-list");
      for (const post of list) {
        if (!post || typeof post !== "object") continue;
        const text = typeof post.text === "string" && post.text.trim() ? post.text : "пост без текста";
        const metrics = (Array.isArray(post.metrics) ? post.metrics : [])
          .filter((m) => m && typeof m === "object").map((m) => (m.label || "") + " " + fmt(m.value));
        ul.appendChild(add(el("li", "post"), add(el("div", "post-text"), link(post.url, text)),
          el("div", "post-meta", [dateTimeLocal(post.date)].concat(metrics).join(" · "))));
      }
      box.appendChild(add(pn, ul));
    }
  }

  /* ── лимит Apify: расход сборщика LinkedIn ── */

  // целое — «$5», иначе ровно два знака: «$2,40», а не «$2,4»
  const usd = (v) => (!isNum(v) ? "—" : "$" + (Number.isInteger(v) ? fmt(v)
    : v.toLocaleString("ru-RU", {minimumFractionDigits: 2, maximumFractionDigits: 2})));

  // панель токена: сумма из лимита, индикатор, дата сброса и предупреждение
  function apifyPanel(a) {
    const box = panel(typeof a.title === "string" && a.title ? a.title : "токен");
    if (isErr(a)) return add(box, noData(a.error));
    const warn = typeof a.warn === "string" && a.warn ? a.warn : null;
    box.className = "panel apify" + (warn ? " warn" : "");
    const head = add(el("div", "aud"), el("span", "big", usd(a.used_usd)), el("span", "muted", "из " + usd(a.limit_usd)),
      el("span", "share num", shareText(a.share)));
    const bar = el("div", "progress");
    bar.setAttribute("role", "progressbar");
    bar.setAttribute("aria-label", "потрачено из лимита: " + box.firstChild.textContent);
    bar.setAttribute("aria-valuemin", "0");
    bar.setAttribute("aria-valuemax", "100");
    const share = isNum(a.share) ? Math.min(1, Math.max(0, a.share)) : 0;
    bar.setAttribute("aria-valuenow", String(Math.round(share * 100)));
    add(bar, el("div", "fill")).lastChild.style.width = (share * 100).toFixed(1) + "%";
    const reset = typeof a.resets_on === "string" && a.resets_on ? el("p", "caption", "сброс " + dateLabel(a.resets_on)) : null;
    // предупреждение — не только цветом: значок и текст
    return add(box, head, bar, reset, warn ? el("p", "caption stale-text", "⚠ " + warn) : null);
  }

  function renderApify() {
    const a = DATA.apify;
    if (!showBlock("apify-block", a !== null && a !== undefined)) return;
    const host = document.getElementById("apify");
    if (!host) return;
    const rows = a && Array.isArray(a.accounts)
      ? a.accounts.filter((r) => r && typeof r === "object" && !Array.isArray(r)) : [];
    if (!rows.length) return add(host, add(el("div", "panel"), noData(isErr(a) ? a.error : "раздел пришёл битым")));
    const list = el("div", "apify-list");
    for (const r of rows) list.appendChild(apifyPanel(r));
    add(host, list, add(el("p", "caption"), agoEl(null, "снимок ", a.captured_at)));
  }

  const STATUS = {ok: "в норме", stale: "устарело", missing: "нет снимка"};

  // Раздел рисуется заново и при render(), и по таймеру (tick): статус зависит от возраста снимка, а страница
  // может пролежать открытой дольше порога — тогда «в норме» становится «устарело» без перезагрузки
  function renderHealth() {
    const host = document.getElementById("health");
    host.replaceChildren();
    const box = add(host, el("div", "panel")).lastChild;
    const rows = DATA.health;
    if (!Array.isArray(rows)) return add(box, noData(rows && rows.error ? rows.error : "блока нет в data.json"));
    // строки — по заданиям включённых источников: пустой список значит, что не включено ничего
    if (!rows.length) return add(box, el("p", "nodata", "ни один источник не включён"));
    const ul = el("ul", "health");
    for (const r of rows) {
      if (!r || typeof r !== "object") continue;
      // возраст считаем сейчас: страница могла пролежать открытой дольше порога
      const t = parseTs(r.captured_at);
      let status = STATUS[r.status] ? r.status : "missing";
      if (status === "ok" && t !== null && isNum(r.threshold_h) && Date.now() - t > r.threshold_h * 3600000) status = "stale";
      const detail = el("div", "detail");
      add(detail, t === null ? el("span", null, "снимка нет") : agoEl(null, "снимок ", r.captured_at),
        el("span", null, " · порог " + fmt(r.threshold_h) + " ч"));
      // дни до конца токена — календарные свои сутки: 0 — истекает сегодня, меньше нуля — уже истёк
      const left = r.token_days_left;
      if (isNum(left)) {
        const token = left < 0 ? "токен истёк" : left === 0 ? "токен истекает сегодня" : "токен: " + fmt(left) + " дн.";
        detail.appendChild(el("span", left < 14 ? "stale-text" : null, " · " + token));
      }
      if (r.last_error) detail.appendChild(el("span", null, " · ошибка: " + r.last_error));
      // частичные отказы последнего снимка: снимок годен, статус от них не меняется
      const partial = r.partial && typeof r.partial === "object" && !Array.isArray(r.partial) ? Object.keys(r.partial) : [];
      const partLine = partial.length ? el("div", "detail", "частично: " + partial.map((k) => k + " — " + r.partial[k]).join("; ")) : null;
      ul.appendChild(add(el("li"), el("span", "badge " + status, STATUS[status]), el("span", null, r.title || r.key || "источник"), detail, partLine));
    }
    box.appendChild(ul);
  }

  /* ── цикл ── */

  function render() {
    if (!DATA) return;
    pending = [];
    syncPeriod();
    document.getElementById("status").hidden = true;
    // контейнера может не быть: закэшированный index.html другой версии при новом app.js
    for (const id of ["summary", "cards", "site", "followers", "charts", "posts", "apify", "health"]) {
      const box = document.getElementById(id);
      if (box) box.replaceChildren();
    }
    // Сводка, общий график, графики площадок и посты — про площадки. Страница из одних своих метрик (или
    // вовсе без источников) их не рисует: там стояли бы пустая ось, «—» на каждой неделе и пустые посты
    const hasPlatforms = platforms().length > 0;
    for (const id of ["summary", "followers-block", "charts-block", "posts-block"]) showBlock(id, hasPlatforms);
    const ofPlatforms = ["summary", "followers", "charts", "posts"];
    const sections = [["header", renderHeader], ["summary", renderSummary], ["cards", renderCards], ["site", renderSite],
      ["followers", renderFollowers], ["charts", renderCharts], ["posts", renderPosts],
      ["apify", renderApify], ["health", renderHealth]];
    for (const [id, fn] of sections) {
      if (!hasPlatforms && ofPlatforms.includes(id)) continue;
      section(id, fn);
    }
    for (const [box, draw, emptyText] of pending) drawInto(box, draw, emptyText);
    pending = [];
  }

  // раздел в своём try: сбой одного не роняет остальные
  function section(id, fn) {
    try { fn(); } catch (e) {
      console.error("раздел " + id + ":", e);
      // у шапки нет одного контейнера (заголовок, период, фильтр — по разным местам): заглушка — в строке статуса
      if (id === "header") showStatus("нет данных: шапка не отрисовалась");
      else if (document.getElementById(id)) document.getElementById(id).replaceChildren(noData("раздел не отрисовался"));
    }
  }

  // раз в 30 с: «N мин назад» по всей странице и статусы здоровья — оба зависят от текущего времени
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
    fetch("data.json", {cache: "no-store"})
      .then((r) => { if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); })
      .then((d) => {
        if (!d || typeof d !== "object" || Array.isArray(d)) throw new Error("ожидался объект");
        DATA = d;
        lastWidth = document.documentElement.clientWidth;
        render();
      })
      .catch((e) => showStatus("Не удалось загрузить data.json: " + (e && e.message ? e.message : String(e)) + fileHint()));
  }

  // страница, открытая двойным щелчком (file://), не может прочитать data.json: браузер не даёт fetch читать
  // файлы с диска. Человеку нужна подсказка, что делать, а не «Failed to fetch»
  function fileHint() {
    try {
      return window.location && window.location.protocol === "file:"
        ? " — страницу нужно открыть через HTTP-сервер: в папке дашборда .venv/bin/python -m http.server -d out 8765 --bind 127.0.0.1 (в Windows — .venv\\Scripts\\python.exe), затем в браузере 127.0.0.1:8765"
        : "";
    } catch (e) { return ""; }
  }

  init();
})();
