# tests/test_site.py — раздел «Сайт» (Google Analytics 4): блок socialdash/blocks/site.py
import ast
import copy
import dataclasses
import json
import shutil
from datetime import timedelta

import pytest

import render
from conftest import FIXTURES, NOW, ROOT, SOURCES, append_snapshot, make_ctx
from socialdash import series
from socialdash.blocks import SPARK_DAYS, WINDOWS, health, site
from socialdash.ctx import Ctx

SITE_FIXTURE = FIXTURES / "site" / "ga4.jsonl"
EVENT = "sign_up"
KPI_KEYS = ["users", "new_users", "sessions", "engagement", "page_views", f"event:{EVENT}"]
KPI_LABELS = ["посетители", "новые", "сессии", "вовлечённость", "просмотры страниц", EVENT]
OLD_90_NOTE = ("за 90 дней данных пока нет: снимок ga4 снят прежней версией сборщика, без этого окна — оно придёт "
               "со следующим снимком")
# окно, которое само начато раньше first_day: подсказка плиток и заметка
CUT_HINT = "данные в GA4 с {} — окно длиннее"
CUT_NOTE = "{parts} за {days} дней — нет: данные в GA4 начинаются {first}, {tail}"
ALL_PARTS = "итоги, источники и страницы"


def _cut_note(days: str, first: str, parts: str = ALL_PARTS) -> str:
    return CUT_NOTE.format(parts=parts, days=days, first=first, tail="окна длиннее" if " и " in days else "окно длиннее")


@pytest.fixture
def ctx_site(tmp_path):
    """Снимки ga4 — копия tests/fixtures/site (числа выдуманы; тест может дописать или переписать):
    суточные 17.10 и 18.10 (00:46 своих суток следующего дня), во втором уточнено 17.10 и нет части pages
    (errors.pages) — на NOW первому снимку 42,7 ч, он ещё годен для фолбэка. Окна 7, 30 и 90, ряд по дням —
    95 суток, данные в GA4 с 25.03 (first_day): все прошлые окна полные. Настройки сайта — из
    conftest: url https://example.com, ни подписей событий, ни пояса."""
    (tmp_path / "data").mkdir()
    shutil.copyfile(SITE_FIXTURE, tmp_path / "data" / "ga4.jsonl")
    return make_ctx(tmp_path / "data")


def _with_site(ctx: Ctx, **settings) -> Ctx:
    """Тот же data_dir и «сейчас», другие настройки [sources.site]; новый Ctx — снимки читаются заново."""
    return make_ctx(ctx.data_dir, now=ctx.now, sources={**copy.deepcopy(SOURCES), "site": settings})


def _snaps() -> list[dict]:
    return [json.loads(line) for line in SITE_FIXTURE.read_text(encoding="utf-8").splitlines()]


def _rewrite(ctx: Ctx, snaps: list[dict]) -> Ctx:
    """Переписать ga4.jsonl снимками snaps; новый Ctx — у старого файл уже прочитан и закэширован."""
    (ctx.data_dir / "ga4.jsonl").write_text("".join(json.dumps(s, ensure_ascii=False) + "\n" for s in snaps),
                                            encoding="utf-8")
    return dataclasses.replace(ctx)


def _kpi(block: dict, w: str) -> dict:
    return {k["key"]: k for k in block["kpi"][w]}


# --- контракт ---

def test_section_on_fixture_matches_contract(ctx_site):
    block = site.section(ctx_site)
    assert list(block) == ["title", "host", "url", "end", "kpi", "series", "sources", "pages", "captured_at", "notes"]
    assert (block["title"], block["host"], block["url"]) == ("Сайт", "example.com", "https://example.com/")
    assert block["end"] == "2026-10-18" and block["captured_at"] == "2026-10-18T17:46:00+00:00"
    for key in ("kpi", "sources", "pages"):
        assert list(block[key]) == list(WINDOWS), key                     # по окнам — ровно окна страницы
    for w in WINDOWS:
        assert [k["key"] for k in block["kpi"][w]] == KPI_KEYS
        assert [k["label"] for k in block["kpi"][w]] == KPI_LABELS
        assert all(set(k) == {"key", "label", "unit", "value", "prev", "change", "hint"} for k in block["kpi"][w])
    assert [k["unit"] for k in block["kpi"]["7"]] == ["count", "count", "count", "share", "count", "count"]
    json.dumps(block, allow_nan=False)                     # сериализуется в строгий JSON


def test_count_change_and_share_change(ctx_site):
    kpi = _kpi(site.section(ctx_site), "7")
    assert (kpi["users"]["value"], kpi["users"]["prev"], kpi["users"]["change"]) == (120, 100, 0.2)
    assert kpi["new_users"]["change"] == 0.125 and kpi["page_views"]["change"] == 0.25
    eng = kpi["engagement"]
    # доля: 108 / 180 = 0,6 против 75 / 150 = 0,5 — изменение в долях, +10 п.п., а не +20 %
    assert (eng["value"], eng["prev"], eng["change"]) == (0.6, 0.5, 0.1)
    assert eng["hint"] == "108 из 180 сессий"
    assert all(k["hint"] is None for key, k in kpi.items() if key != "engagement")


def test_prev_zero_or_unknown_gives_no_change(ctx_site):
    block = site.section(ctx_site)
    ev = _kpi(block, "7")[f"event:{EVENT}"]
    assert (ev["value"], ev["prev"], ev["change"]) == (12, 0, None)              # к нулю — не процент
    k30 = _kpi(block, "30")                                                      # прошлых 30 суток нет: все нули
    assert all(k30[key]["change"] is None for key in KPI_KEYS)
    assert (k30["engagement"]["value"], k30["engagement"]["prev"]) == (0.55, None)   # 0 сессий — доли нет
    assert k30["engagement"]["hint"] == "352 из 640 сессий"


def test_share_hint_plural():
    cur = {"engaged_sessions": 1, "sessions": 21}
    assert site._engagement_k(cur, {})["hint"] == "1 из 21 сессии"
    assert site._engagement_k({"engaged_sessions": 1200, "sessions": 2000}, {})["hint"] == "1 200 из 2 000 сессий"
    assert site._engagement_k({"engaged_sessions": 0, "sessions": 0}, {})["hint"] is None


def test_daily_series_glued_later_snapshot_wins(ctx_site):
    s1, s2 = _snaps()
    block = site.section(ctx_site)
    users, sessions = block["series"]["users"], block["series"]["sessions"]
    # самое длинное окно страницы (90 суток) по end — страница режет ряд по выбранному окну
    assert len(users) == len(sessions) == SPARK_DAYS and users[0][0] == "2026-07-21" and users[-1][0] == "2026-10-18"
    assert all(isinstance(v, int) for _, v in users)              # 95 суток снимка покрывают все 90
    assert s1["data"]["daily"]["2026-10-17"]["users"] != s2["data"]["daily"]["2026-10-17"]["users"]
    assert dict(users)["2026-10-17"] == s2["data"]["daily"]["2026-10-17"]["users"]     # поздний перекрывает
    assert dict(sessions)["2026-10-18"] == s2["data"]["daily"]["2026-10-18"]["sessions"]
    # у позднего нет daily (часть упала) — дни берутся из раннего, последний день неизвестен, а не 0
    del s2["data"]["daily"]
    users = dict(site.section(_rewrite(ctx_site, [s1, s2]))["series"]["users"])
    assert users["2026-10-17"] == s1["data"]["daily"]["2026-10-17"]["users"] and users["2026-10-18"] is None


def test_parts_fall_back_to_snapshot_not_older_than_48h(ctx_site):
    block = site.section(ctx_site)
    # pages во втором снимке нет — из первого (42,7 ч до NOW), с ним и его ссылки
    assert [p["path"] for p in block["pages"]["7"]][:2] == ["/", "/pricing"]
    assert block["pages"]["7"][0] == {"path": "/", "url": "https://example.com/", "views": 200, "users": 90}
    assert block["sources"]["7"][0]["label"] == "(direct) / (none)"            # свои — из второго
    later = site.section(dataclasses.replace(ctx_site, now=NOW + timedelta(hours=6)))   # первому 48,7 ч
    assert later["pages"] == {w: None for w in WINDOWS}
    assert later["sources"]["7"][0]["sessions"] == 70                           # последний — любой давности


# --- окно 90 ---

def test_window_90_has_real_numbers_from_first_snapshot(ctx_site):
    """Окно 90 — свои числа снимка: итоги и прошлое окно, топ источников и страниц за 90 суток, а не числа
    окна 30 и не досчёт по дням."""
    block = site.section(ctx_site)
    k = _kpi(block, "90")
    assert (k["users"]["value"], k["users"]["prev"], k["users"]["change"]) == (610, 500, 0.22)
    assert (k["sessions"]["value"], k["page_views"]["value"]) == (900, 2150)
    assert (k["engagement"]["value"], k["engagement"]["prev"], k["engagement"]["change"]) == (0.55, 0.5, 0.05)
    assert (k[f"event:{EVENT}"]["value"], k[f"event:{EVENT}"]["prev"]) == (41, 30)
    src = block["sources"]["90"]
    assert len(src) == 7 and src[0] == {"label": "(direct) / (none)", "sessions": 360, "share": 0.4}
    assert block["pages"]["90"][0] == {"path": "/", "url": "https://example.com/", "views": 1900, "users": 700}
    assert block["notes"] == ["в последнем снимке не собрались: страницы — где можно, взят прошлый снимок "
                              "(не старше 48 ч)"]


def _old(snap: dict, *windows: str) -> dict:
    """Снимок прежней версии сборщика: без окон windows во всех частях по окнам, без first_day, ряд — 35 суток."""
    data = snap["data"]
    for part in ("windows", "sources", "pages"):
        for w in windows:
            data.get(part, {}).pop(w, None)
    data.pop("first_day", None)
    data["daily"] = {day: row for day, row in data["daily"].items() if day > series.date_add(data["end"], -35)}
    return snap


def test_old_snapshot_without_window_90_is_none_not_error(ctx_site):
    """Оба снимка сняты до окна 90: на окне 90 — None (страница пишет «нет данных»), заметка, что окно придёт
    со следующим снимком; окна 7 и 30 — как есть. Ряд по дням короче 90 суток — дни без данных None, не 0."""
    s1, s2 = (_old(s, "90") for s in _snaps())
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    assert "error" not in block
    assert block["kpi"]["90"] is None and block["sources"]["90"] is None and block["pages"]["90"] is None
    assert _kpi(block, "7")["users"]["value"] == 120 and _kpi(block, "30")["users"]["value"] == 420
    assert block["sources"]["30"][0]["sessions"] == 260 and block["pages"]["7"][0]["views"] == 200
    assert block["notes"] == ["в последнем снимке не собрались: страницы — где можно, взят прошлый снимок "
                              "(не старше 48 ч)", OLD_90_NOTE]
    # ряд — 90 суток по end, но в старых снимках дни только с 13.09 (35 суток первого): раньше — разрыв
    users = block["series"]["users"]
    assert len(users) == SPARK_DAYS and users[0][0] == "2026-07-21"
    assert all((v is None) == (d < "2026-09-13") for d, v in users)
    json.dumps(block, allow_nan=False)


def test_new_snapshot_after_old_brings_window_90(ctx_site):
    """Снимок новой версии после старого: окно 90 — из него, заметки о прежней версии больше нет; ряд по дням
    склеен из обоих (новый перекрывает)."""
    s1, s2 = _snaps()
    _old(s1, "90")
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    assert _kpi(block, "90")["users"]["value"] == 610 and block["sources"]["90"][0]["sessions"] == 360
    # pages нет в новом снимке — из старого, а в нём окна 90 нет: только эта часть пустая, с заметкой
    assert block["pages"]["90"] is None and block["pages"]["7"][0]["views"] == 200
    assert OLD_90_NOTE in block["notes"]


def test_old_snapshot_with_only_one_window_names_both_missing(ctx_site):
    """Окон не хватает двух — заметка во множественном числе, по порядку окон страницы."""
    s1, s2 = (_old(s, "30", "90") for s in _snaps())
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    assert block["kpi"]["30"] is None and block["kpi"]["90"] is None and _kpi(block, "7")["users"]["value"] == 120
    assert block["notes"][-1] == ("за 30 и 90 дней данных пока нет: снимок ga4 снят прежней версией сборщика, "
                                  "без этих окон — они придут со следующим снимком")


@pytest.mark.parametrize("first, short, note", [
    ("2026-03-25", [], None),
    ("2026-04-22", [], None),                                   # ровно с начала prev90 [22.04, 20.07]
    ("2026-06-20", ["90"], "изменение за 90 дней — нет: данные в GA4 начинаются 20.06, прошлое окно неполное"),
    ("2026-07-19", ["90"], "изменение за 90 дней — нет: данные в GA4 начинаются 19.07, прошлое окно неполное"),
])
def test_prev_window_before_first_day_has_no_change(ctx_site, first, short, note):
    """Прошлое окно начато раньше first_day — в GA4 за его первые дни данных нет: prev и change окна — None,
    заметка с днём начала данных; само окно полное — его число (value) как есть. Окно, которое само начато
    раньше first_day, — в test_window_started_before_first_day_is_none_with_hint."""
    s1, s2 = _snaps()
    s2["errors"] = {}
    for s in (s1, s2):
        s["data"]["first_day"] = first
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    for w in WINDOWS:
        k = _kpi(block, w)
        assert k["users"]["value"] == s2["data"]["windows"][w]["cur"]["users"], w
        assert all(t["prev"] is None and t["change"] is None for t in block["kpi"][w]) == (w in short), w
    assert block["notes"] == ([note] if note else [])


def test_first_day_missing_or_broken_means_no_check(ctx_site):
    """first_day нет (снимок прежней версии, упала часть daily) или не дата — проверить неполное окно нечем:
    изменение как есть, заметки нет. В более раннем снимке (≤ 48 ч) он есть — берётся оттуда."""
    s1, s2 = _snaps()
    s2["errors"] = {}
    for s in (s1, s2):                       # ряд как у ресурса с тегом с 29.09: до него сборщик положил нули
        for day, row in s["data"]["daily"].items():
            if day < "2026-09-29":
                row.update(users=0, sessions=0)
    for value in (None, "oops", 5, "2026-13-01"):
        for s in (s1, s2):
            s["data"]["first_day"] = value
        block = site.section(_rewrite(ctx_site, [s1, s2]))
        assert _kpi(block, "90")["users"]["change"] == 0.22 and block["notes"] == [], value
        # без first_day не угадывается и сам ресурс: итог окна 90, его источники и нули ряда — как в снимке
        assert _kpi(block, "90")["users"]["value"] == 610 and block["sources"]["90"], value
        assert dict(block["series"]["users"])["2026-07-21"] == 0, value
    del s2["data"]["first_day"]
    s1["data"]["first_day"] = "2026-06-20"
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    assert (_kpi(block, "90")["users"]["prev"], _kpi(block, "90")["users"]["change"]) == (None, None)
    assert _kpi(block, "30")["users"]["prev"] == 0 and _kpi(block, "7")["users"]["change"] == 0.2   # эти — полные
    assert block["notes"] == ["изменение за 90 дней — нет: данные в GA4 начинаются 20.06, прошлое окно неполное"]


def test_short_prev_note_skips_windows_missing_in_old_snapshot(ctx_site):
    """Окна 90 нет в снимке с окнами (прежняя версия), а first_day из нового говорит, что прошлое окно 90
    неполное: заметка только о прежней версии — о плитках, которых нет, второй заметки не нужно."""
    s1, s2 = _snaps()
    s2["errors"] = {}
    _old(s2, "90")
    s2["data"]["first_day"] = "2026-06-20"
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    assert block["kpi"]["90"] is None and block["notes"] == [OLD_90_NOTE]
    # то же с окном, которое само начато раньше first_day: заметка о нём — только про окно 30, что есть в снимке
    s2["data"]["first_day"] = "2026-09-29"
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    assert block["kpi"]["90"] is None and block["pages"]["90"] is None
    assert all(k["value"] is None for k in block["kpi"]["30"])
    assert block["notes"] == [OLD_90_NOTE, _cut_note("30", "29.09")]


def test_window_started_before_first_day_is_none_with_hint(ctx_site):
    """Ресурсу GA4 20 суток (first_day 29.09, end 18.10): окна 30 и 90 сами начаты раньше данных — итог за 20
    дней под подписью «за 90 дней» был бы подменой. У всех плиток этих окон, события тоже, value, prev и change —
    None (на странице «—») и подсказка, с какого дня данные; источники и страницы этих окон — None: их сессии и
    просмотры — тоже за 20 дней. Заметка одна на все такие окна. Окно 7 целиком после 29.09 — как есть."""
    s1, s2 = _snaps()
    s2["errors"] = {}
    for s in (s1, s2):
        s["data"]["first_day"] = "2026-09-29"
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    for w in ("30", "90"):
        assert [k["key"] for k in block["kpi"][w]] == KPI_KEYS, w             # плитки те же — со своими «—»
        assert all((k["value"], k["prev"], k["change"]) == (None, None, None) for k in block["kpi"][w]), w
        assert {k["hint"] for k in block["kpi"][w]} == {CUT_HINT.format("29.09")}, w
        assert block["sources"][w] is None and block["pages"][w] is None, w
    k7 = _kpi(block, "7")
    assert (k7["users"]["value"], k7["users"]["prev"], k7["users"]["change"]) == (120, 100, 0.2)
    assert k7["engagement"]["hint"] == "108 из 180 сессий" and block["sources"]["7"] and block["pages"]["7"]
    assert block["notes"] == [_cut_note("30 и 90", "29.09")]
    json.dumps(block, allow_nan=False)


def test_series_days_before_first_day_are_gaps_not_zeros(ctx_site):
    """Сборщик кладёт нули в каждый день без строки GA4, в том числе до установки тега. Дни раньше first_day —
    None в обоих рядах и из обоих снимков склейки: на линии пропуск, а страница пишет «данные за 20 из 90
    дней», а не 70 измеренных нулей. С first_day и дальше — числа снимков."""
    s1, s2 = _snaps()
    for s in (s1, s2):
        s["data"]["first_day"] = "2026-09-29"
        for day, row in s["data"]["daily"].items():
            if day < "2026-09-29":
                row.update(users=0, sessions=0)
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    for name in ("users", "sessions"):
        rows = block["series"][name]
        assert len(rows) == SPARK_DAYS and rows[-1][0] == "2026-10-18", name
        assert all((v is None) == (d < "2026-09-29") for d, v in rows), name
        assert sum(v is not None for _, v in rows) == 20, name
    assert dict(block["series"]["users"])["2026-09-29"] == s2["data"]["daily"]["2026-09-29"]["users"]


@pytest.mark.parametrize("first, cut", [
    ("2026-07-21", []),                         # ровно с начала окна 90 [21.07, 18.10] — все окна полные
    ("2026-07-22", ["90"]),
    ("2026-09-19", ["90"]),                     # ровно с начала окна 30 [19.09, 18.10]
    ("2026-09-20", ["30", "90"]),
    ("2026-10-12", ["30", "90"]),               # ровно с начала окна 7 [12.10, 18.10]
    ("2026-10-13", ["7", "30", "90"]),
])
def test_window_is_cut_only_when_it_starts_before_first_day(ctx_site, first, cut):
    """Граница: окно, начатое ровно в first_day, — полное (число есть); на сутки раньше — уже «—». Все части —
    из последнего снимка (end 18.10)."""
    s1, s2 = _snaps()
    s2["data"]["pages"], s2["errors"] = copy.deepcopy(s1["data"]["pages"]), {}
    for s in (s1, s2):
        s["data"]["first_day"] = first
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    assert site.short_cur("2026-10-18", first) == cut
    for w in WINDOWS:
        assert all(k["value"] is None for k in block["kpi"][w]) == (w in cut), w
        assert (block["sources"][w] is None) == (block["pages"][w] is None) == (w in cut), w


def test_part_from_older_snapshot_is_cut_by_its_own_end(ctx_site):
    """Страницы — из прошлого снимка (end 17.10): их окно 30 [18.09, 17.10] начато раньше first_day 19.09, а
    окно 30 плиток и источников [19.09, 18.10] — полное. Каждая часть проверяется по end своего снимка: у
    страниц окна 30 — None и своя заметка, а не страницы за 29 дней под подписью «за 30 дней»; плитки и
    источники окна 30 — как есть (у плиток изменения нет: прошлое окно 30 неполное), без подсказки об окне."""
    s1, s2 = _snaps()                                     # pages в последнем снимке нет (errors.pages)
    for s in (s1, s2):
        s["data"]["first_day"] = "2026-09-19"
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    assert block["pages"]["30"] is None and block["pages"]["7"][0]["views"] == 200
    k30 = _kpi(block, "30")["users"]
    assert (k30["value"], k30["prev"], k30["change"], k30["hint"]) == (420, None, None, None)
    assert block["sources"]["30"][0]["sessions"] == 260
    assert all(k["value"] is None and k["hint"] == CUT_HINT.format("19.09") for k in block["kpi"]["90"])
    assert block["sources"]["90"] is None and block["pages"]["90"] is None
    assert block["notes"] == ["в последнем снимке не собрались: страницы — где можно, взят прошлый снимок "
                              "(не старше 48 ч)", _cut_note("30", "19.09", "страницы"), _cut_note("90", "19.09"),
                              "изменение за 30 дней — нет: данные в GA4 начинаются 19.09, прошлое окно неполное"]
    # страницы снова в последнем снимке — их окно 30 тоже [19.09, 18.10], полное
    s2["data"]["pages"], s2["errors"] = copy.deepcopy(s1["data"]["pages"]), {}
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    assert block["pages"]["30"] and block["sources"]["30"] and _kpi(block, "30")["users"]["value"] == 420
    assert block["notes"] == [_cut_note("90", "19.09"),
                              "изменение за 30 дней — нет: данные в GA4 начинаются 19.09, прошлое окно неполное"]


def test_tiles_from_older_snapshot_are_cut_while_newer_lists_are_not(ctx_site):
    """Обратный случай: окна — из прошлого снимка (end 17.10, в последнем часть windows упала), источники — из
    последнего (end 18.10). first_day 19.09: окно 30 плиток [18.09, 17.10] — «—» с подсказкой, а источники
    окна 30 [19.09, 18.10] — полные и есть. Заметка называет только итоги."""
    s1, s2 = _snaps()
    s2["data"]["pages"] = copy.deepcopy(s1["data"]["pages"])
    del s2["data"]["windows"]
    s2["errors"] = {"windows": "HTTPError HTTP 500: The service is unavailable"}
    for s in (s1, s2):
        s["data"]["first_day"] = "2026-09-19"
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    assert block["end"] == "2026-10-17"
    assert all(k["value"] is None and k["hint"] == CUT_HINT.format("19.09") for k in block["kpi"]["30"])
    assert block["sources"]["30"][0]["sessions"] == 260 and block["pages"]["30"]
    assert block["notes"] == ["в последнем снимке не собрались: итоги за 7, 30 и 90 дней — где можно, взят прошлый "
                              "снимок (не старше 48 ч)", _cut_note("30", "19.09", "итоги"), _cut_note("90", "19.09")]


def test_windows_fallback_and_end_from_same_snapshot(ctx_site):
    s1, s2 = _snaps()
    del s2["data"]["windows"]
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    assert block["end"] == "2026-10-17"                                         # end — снимка, откуда окна
    assert _kpi(block, "7")["users"]["value"] == 110
    assert block["series"]["users"][-1][0] == "2026-10-17"
    # окон нет нигде за 48 ч — плитки те же, числа неизвестны; end — последнего снимка
    block = site.section(_rewrite(ctx_site, [s2]))
    assert block["end"] == "2026-10-18" and [k["key"] for k in block["kpi"]["7"]] == KPI_KEYS
    assert all(k["value"] is None and k["change"] is None for k in block["kpi"]["7"])


def test_sources_top7_label_and_share(ctx_site):
    block = site.section(ctx_site)
    src = block["sources"]["7"]
    assert len(src) == 7 and [s["sessions"] for s in src] == [70, 40, 30, 15, 10, 8, 4]   # 9 строк -> топ-7
    assert src[3] == {"label": "example.org / referral", "sessions": 15, "share": round(15 / 180, 4)}
    assert src[0]["share"] == round(70 / 180, 4) and block["sources"]["30"][0]["share"] == round(260 / 640, 4)


def test_source_share_only_from_windows_with_same_end(ctx_site):
    """В снимке источников окна не собрались: доля — от окон плиток, только если у них тот же end. Окно на
    сутки старше — сессии других дней, доля вышла бы вплоть до > 100 %; тогда она неизвестна."""
    s1, s2 = _snaps()
    del s2["data"]["windows"]
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    assert block["end"] == "2026-10-17"                                         # окна плиток — из s1
    assert block["sources"]["7"][0]["sessions"] == 70
    assert all(s["share"] is None for w in WINDOWS for s in block["sources"][w])
    s2["data"]["end"] = s1["data"]["end"]                                       # повторный прогон тех же суток
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    assert block["sources"]["7"][0]["share"] == round(70 / 170, 4)


@pytest.mark.parametrize("path, url", [
    ("/", "https://example.com/"),
    ("/blog/post-1/", "https://example.com/blog/post-1/"),
    ("/blog/%D0%BF%D0%BE%D1%81%D1%82", "https://example.com/blog/%D0%BF%D0%BE%D1%81%D1%82"),
    ("javascript:alert(1)", None),
    ("//evil.example/x", None),
    ("/a b", None),
    ("/x\ty", None),
    ("/x\u0007y", None),
    ("/x\n", None),
    ("/\\evil.example", None),
    ("/пост", None),
    ("/x%zz", None),
    ("(not set)", None),
    ("", None),
    (None, None),
    (5, None),
])
def test_page_url_only_for_safe_path(path, url):
    assert site.page_url("https://example.com", path) == url
    assert site.page_url(None, path) is None                    # адреса сайта нет — ссылок нет


def test_unsafe_pages_keep_text_without_link(ctx_site):
    pages = {p["path"]: p["url"] for p in site.section(ctx_site)["pages"]["7"]}
    assert pages["//evil.example/x"] is None and pages["/a b"] is None and pages["/about"] == "https://example.com/about"


# --- настройки сайта ---

@pytest.mark.parametrize("url, expected", [
    ("https://example.com", ("example.com", "https://example.com/", "https://example.com")),
    ("example.com", ("example.com", "https://example.com/", "https://example.com")),          # без схемы — https
    ("  https://Example.COM/blog/?utm=x#top ", ("example.com", "https://example.com/blog/", "https://example.com")),
    ("https://user:pass@example.com:8443/", ("example.com:8443", "https://example.com:8443/",
                                             "https://example.com:8443")),
    ("пример.рф", ("пример.рф", "https://xn--e1afmkfd.xn--p1ai/", "https://xn--e1afmkfd.xn--p1ai")),
    ("https://example.com/a b", ("example.com", "https://example.com/", "https://example.com")),
    ("http://example.com", ("example.com", None, None)),        # хост есть, ссылок нет: страница открывает только https
    ("javascript:alert(1)", (None, None, None)),
    ("ftp://example.com", (None, None, None)),
    ("https://", (None, None, None)),
    ("https://exa mple.com", (None, None, None)),
    ("https://-bad-.com", (None, None, None)),
    ("", (None, None, None)),
    (None, (None, None, None)),
    (5, (None, None, None)),
])
def test_site_address_from_url_setting(url, expected):
    assert site.site_address({} if url is None else {"url": url}) == expected


def test_section_without_url_has_no_host_and_no_links(ctx_site):
    """url не задан — раздел строится, но без хоста и ссылок (ни в шапке, ни у страниц)."""
    block = site.section(_with_site(ctx_site, property="123456789"))
    assert "error" not in block and (block["host"], block["url"]) == (None, None)
    assert block["pages"]["7"] and all(p["url"] is None for p in block["pages"]["7"])
    assert _kpi(block, "7")["users"]["value"] == 120


def test_url_setting_drives_header_and_page_links(ctx_site):
    block = site.section(_with_site(ctx_site, property="123456789", url="docs.example.net/"))
    assert (block["host"], block["url"]) == ("docs.example.net", "https://docs.example.net/")
    assert block["pages"]["7"][1] == {"path": "/pricing", "url": "https://docs.example.net/pricing",
                                      "views": 80, "users": 40}


def test_event_labels_setting(ctx_site):
    """Подпись события — из event_labels; пустая, не строка или таблица не того вида — само имя события."""
    block = site.section(_with_site(ctx_site, url="https://example.com", event_labels={EVENT: " регистрации "}))
    assert _kpi(block, "7")[f"event:{EVENT}"]["label"] == "регистрации"
    for labels in ({EVENT: ""}, {EVENT: 5}, {"other": "чужое"}, ["регистрации"], "регистрации"):
        block = site.section(_with_site(ctx_site, url="https://example.com", event_labels=labels))
        assert _kpi(block, "7")[f"event:{EVENT}"]["label"] == EVENT, labels


def test_no_snapshot_is_error_tile(tmp_path):
    (tmp_path / "data").mkdir()
    ctx = make_ctx(tmp_path / "data")
    assert site.section(ctx) == {"error": "нет снимка ga4"}
    (ctx.data_dir / "ga4.jsonl").write_text('мусор {\n[1, 2]\n{"v": 1, "data": "oops"}\n', encoding="utf-8")
    assert site.section(dataclasses.replace(ctx)) == {"error": "нет снимка ga4"}


def test_broken_snapshot_rows_are_skipped_not_fatal(ctx_site):
    s1, s2 = _snaps()
    d = s2["data"]
    d["daily"]["2026-10-16"] = "oops"                                   # строка дня не объект
    d["daily"]["2026-10-15"] = {"users": "5", "sessions": True}         # числа не числа
    d["daily"]["вчера"] = {"users": 1, "sessions": 1}                   # ключ не дата
    d["windows"]["7"]["cur"]["new_users"] = "много"
    d["windows"]["7"]["prev"] = [1, 2]
    d["windows"]["30"] = "oops"
    d["events"] = [EVENT, 5, EVENT, "<b>x</b>", "a" * 41]
    d["sources"]["7"] = [None, "x", {"source": 5, "medium": None, "sessions": 9},
                         {"source": "news.example.org", "medium": "referral", "sessions": "7"}, *d["sources"]["7"][:2]]
    d["sources"]["30"] = "oops"
    d["pages"] = {"7": [{"path": None, "views": 5}, {"path": "/x", "views": None}, {"path": "/ok", "views": 3}],
                  "30": None, "90": "oops"}
    d["windows"]["90"]["cur"] = None
    d["first_day"] = ["2026-03-25"]                                     # не дата — мимо, берётся из раннего снимка
    lines = ["мусорная строка {", "[1, 2]", json.dumps({"v": 1, "source": "ga4", "data": None})]
    path = ctx_site.data_dir / "ga4.jsonl"
    path.write_text("\n".join([json.dumps(s1, ensure_ascii=False), *lines, json.dumps(s2, ensure_ascii=False)]) + "\n",
                    encoding="utf-8")
    block = site.section(dataclasses.replace(ctx_site))
    assert "error" not in block
    users = dict(block["series"]["users"])
    assert users["2026-10-16"] == s1["data"]["daily"]["2026-10-16"]["users"]    # битый день — остаётся ранний
    assert users["2026-10-15"] == s1["data"]["daily"]["2026-10-15"]["users"]
    kpi = _kpi(block, "7")
    assert [k["key"] for k in block["kpi"]["7"]] == KPI_KEYS                    # чужие имена событий — мимо
    assert kpi["new_users"]["value"] is None and kpi["users"]["value"] == 120 and kpi["users"]["prev"] is None
    assert all(k["value"] is None for k in block["kpi"]["30"])
    # битые строки источников — мимо; знаменатель доли — окно 7 суток того же снимка (180 сессий)
    assert block["sources"]["7"] == [{"label": "(direct) / (none)", "sessions": 70, "share": round(70 / 180, 4)},
                                     {"label": "news.example.org / referral", "sessions": 40,
                                      "share": round(40 / 180, 4)},
                                     {"label": "(not set) / (not set)", "sessions": 9, "share": 0.05}]
    assert block["sources"]["30"] is None
    assert block["pages"] == {"7": [{"path": "/ok", "url": "https://example.com/ok", "views": 3, "users": None}],
                              "30": None, "90": None}
    # cur окна 90 — мусор: числа окна неизвестны, прошлое окно — как есть
    k90 = _kpi(block, "90")
    assert (k90["users"]["value"], k90["users"]["prev"], k90["users"]["change"]) == (None, 500, None)
    assert block["notes"] == ["в последнем снимке не собрались: страницы — где можно, взят прошлый снимок "
                              "(не старше 48 ч)"]
    json.dumps(block, allow_nan=False)


def test_nan_and_infinity_never_reach_data_json(ctx_site):
    path = ctx_site.data_dir / "ga4.jsonl"
    text = path.read_text(encoding="utf-8").replace('"users": 120,', '"users": NaN,').replace(
        '"sessions": 180,', '"sessions": Infinity,')
    path.write_text(text, encoding="utf-8")
    block = site.section(dataclasses.replace(ctx_site))
    kpi = _kpi(block, "7")
    assert kpi["users"]["value"] is None and kpi["sessions"]["value"] is None and kpi["engagement"]["value"] is None
    json.dumps(block, allow_nan=False)


def test_tiny_denominators_never_give_infinity(ctx_site):
    """Конечное, но субнормальное число (1e-320) в знаменателе даёт при делении inf: изменение, доля
    вовлечённости и доля источника тогда неизвестны (None), а data.json остаётся строгим JSON."""
    s1, s2 = _snaps()
    windows = s2["data"]["windows"]
    windows["7"]["prev"].update(users=1e-320, sessions=1e-320)
    windows["30"]["cur"]["sessions"] = 1e-320
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    k7, k30 = _kpi(block, "7"), _kpi(block, "30")
    assert (k7["users"]["value"], k7["users"]["change"]) == (120, None)
    assert (k7["engagement"]["prev"], k7["engagement"]["change"]) == (None, None)
    assert k30["engagement"]["value"] is None
    assert block["sources"]["30"] and all(s["share"] is None for s in block["sources"]["30"])
    json.dumps(block, allow_nan=False)


def test_time_zone_is_checked_only_when_configured(ctx_site):
    """Пояс ресурса GA4 сверяется, только если в настройках задан timezone: без него — ни проверки, ни
    заметки, какой бы пояс ни пришёл в снимке."""
    assert site.section(ctx_site)["notes"] == [
        "в последнем снимке не собрались: страницы — где можно, взят прошлый снимок (не старше 48 ч)"]
    s1, s2 = _snaps()
    s2["errors"] = {}
    s2["data"]["time_zone"] = "America/Los_Angeles"
    assert site.section(_rewrite(ctx_site, [s1, s2]))["notes"] == []
    for tz, note in (("America/Los_Angeles", "часовой пояс ресурса GA4 — America/Los_Angeles, а ожидался "
                                             "Asia/Jakarta (настройка timezone): сутки отчёта не совпадают "
                                             "с сутками дашборда"),
                     ("<script>", "часовой пояс ресурса GA4 — другой, а ожидался Asia/Jakarta (настройка timezone): "
                                  "сутки отчёта не совпадают с сутками дашборда"),
                     ("Asia/Jakarta", None), (None, None)):
        s2["data"]["time_zone"] = tz
        _rewrite(ctx_site, [s1, s2])
        notes = site.section(_with_site(ctx_site, url="https://example.com", timezone=" Asia/Jakarta "))["notes"]
        assert notes == ([note] if note else []), (tz, notes)


@pytest.mark.parametrize("zone", ["", "   ", 7, None, "<b>Europe</b>"])
def test_unusable_timezone_setting_means_no_check(ctx_site, zone):
    s1, s2 = _snaps()
    s2["errors"] = {}
    s2["data"]["time_zone"] = "America/Los_Angeles"
    _rewrite(ctx_site, [s1, s2])
    assert site.section(_with_site(ctx_site, url="https://example.com", timezone=zone))["notes"] == []


def test_failed_parts_note_has_no_error_text(ctx_site):
    s1, s2 = _snaps()
    s2["errors"] = {"sources": "HTTPError HTTP 403: token ya29.secret", "events_daily": "Timeout", "x y": "z",
                    "custom_part": "boom", "daily": ""}
    notes = site.section(_rewrite(ctx_site, [s1, s2]))["notes"]
    assert notes == ["в последнем снимке не собрались: источники, события по дням, custom_part — где можно, "
                     "взят прошлый снимок (не старше 48 ч)"]
    assert "HTTP" not in json.dumps(notes, ensure_ascii=False)


def test_extra_fields_of_snapshot_do_not_pass(ctx_site):
    s1, s2 = _snaps()
    s2["data"]["client_email"] = "x@y.z"
    s2["data"]["sources"]["7"][0]["user_id"] = "SECRET_FOLLOWER_NAME"
    s2["data"]["pages"] = {"7": [{"path": "/", "views": 1, "users": 1, "token": "ya29.secret"}], "30": []}
    blob = json.dumps(site.section(_rewrite(ctx_site, [s1, s2])), ensure_ascii=False)
    for forbidden in ("x@y.z", "SECRET_FOLLOWER_NAME", "ya29", "123456789", "property"):
        assert forbidden not in blob, forbidden


def test_unknown_event_label_is_its_name(ctx_site):
    s1, s2 = _snaps()
    s2["data"]["events"] = [EVENT, "form_submit"]
    s2["data"]["windows"]["7"]["cur"]["events"]["form_submit"] = 4
    k = _kpi(site.section(_rewrite(ctx_site, [s1, s2])), "7")["event:form_submit"]
    assert (k["label"], k["value"], k["prev"], k["change"]) == ("form_submit", 4, None, None)


def test_snapshot_without_events_has_no_event_tiles(ctx_site):
    """Снимок без --events: список событий пуст, у окон events = {} — плиток событий нет."""
    s1, s2 = _snaps()
    for snap in (s1, s2):
        snap["data"]["events"] = []
        for w in snap["data"]["windows"].values():
            for m in w.values():
                m["events"] = {}
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    assert [k["key"] for k in block["kpi"]["7"]] == KPI_KEYS[:-1]


def test_events_part_failed_gives_unknown_event_values(ctx_site):
    """events_windows упала — у M нет ключа events: плитка события есть, число неизвестно, а не 0."""
    s1, s2 = _snaps()
    for side in ("cur", "prev"):
        del s2["data"]["windows"]["7"][side]["events"]
    k = _kpi(site.section(_rewrite(ctx_site, [s1, s2])), "7")[f"event:{EVENT}"]
    assert (k["value"], k["prev"], k["change"]) == (None, None, None)


# --- сборка и здоровье ---

def test_render_wires_site_but_not_as_platform(ctx_all):
    data = render.build(ctx_all)
    block = data["site"]
    assert "error" not in block and block["end"] == "2026-10-18"
    assert block["captured_at"] == "2026-10-18T17:46:05+00:00"
    assert _kpi(block, "7")["users"]["value"] == 126
    # снимки ga4 общей фикстуры — нынешнего сборщика: все окна, 90 тоже, и first_day раньше прошлого окна 90 —
    # изменение к прошлому окну есть, заметок нет
    for key in ("kpi", "sources", "pages"):
        assert list(block[key]) == list(WINDOWS) and block[key]["90"], key
    users = _kpi(block, "90")["users"]
    assert (users["value"], users["prev"], users["change"]) == (1150, 640, 0.7969)
    assert block["notes"] == []
    assert len(block["series"]["users"]) == SPARK_DAYS and block["series"]["users"][-1][0] == "2026-10-18"
    for key in ("order", "cards", "posts", "colors"):
        assert "site" not in data[key] and "ga4" not in data[key], key
    assert "site" not in data["charts"]["followers_daily"] and "site" not in data["overview"]["content_weeks"]["series"]


def test_disabled_site_is_null_in_data_json(tmp_path):
    """Источник site выключен — раздела нет (null), даже если снимки ga4 лежат в папке."""
    (tmp_path / "data").mkdir()
    shutil.copyfile(SITE_FIXTURE, tmp_path / "data" / "ga4.jsonl")
    sources = {name: table for name, table in copy.deepcopy(SOURCES).items() if name != "site"}
    data = render.build(make_ctx(tmp_path / "data", sources=sources))
    assert data["site"] is None
    assert "ga4" not in [row["key"] for row in data["health"]]


def test_crashing_site_block_is_error_tile_only_there(ctx_all, monkeypatch):
    """Сбой раздела «Сайт» — плитка ошибки только у него: всё остальное в data.json такое же, как без сбоя
    (сравнение со сборкой без сбоя, а не «ни одной плитки ошибки»: у площадки без снимка постов плитка
    {"error"} — норма)."""
    normal = render.build(ctx_all)
    monkeypatch.setattr(site, "section", lambda c: 1 / 0)
    data = render.build(ctx_all)
    assert data["site"]["error"].startswith("ZeroDivisionError") and "error" not in normal["site"]
    assert {k: v for k, v in data.items() if k != "site"} == {k: v for k, v in normal.items() if k != "site"}
    assert isinstance(data["health"], list)


def test_health_row_for_ga4_right_after_habr(ctx_all):
    rows = health.rows(ctx_all)
    keys = [r["key"] for r in rows]
    assert keys[keys.index("habr") + 1] == "ga4" and keys[-1] == "ga4"
    row = rows[keys.index("ga4")]
    assert (row["title"], row["threshold_h"], row["status"]) == ("Сайт — Google Analytics", 26, "ok")
    assert row["captured_at"] == "2026-10-18T17:46:05+00:00" and row["token_days_left"] is None


def test_health_row_ga4_partial_and_missing(ctx_site, tmp_path):
    row = {r["key"]: r for r in health.rows(ctx_site)}["ga4"]
    assert row["partial"] == {"pages": "HTTPError HTTP 500: The service is unavailable"}
    empty = tmp_path / "empty"; empty.mkdir()
    row = {r["key"]: r for r in health.rows(dataclasses.replace(ctx_site, data_dir=empty))}["ga4"]
    assert row["status"] == "missing" and row["captured_at"] is None


def test_site_files_parse_as_python_311():
    """Минимальная версия — Python 3.11: в блоке и сборщике нет синтаксиса новее."""
    for rel in ("socialdash/blocks/site.py", "collectors/ga4.py"):
        ast.parse((ROOT / rel).read_text(encoding="utf-8"), feature_version=(3, 11))


def test_appended_snapshot_becomes_latest(ctx_site):
    """Снимок, дописанный как у остальных площадок (append_snapshot), становится последним: окна, end,
    свежесть и заметки — от него (errors у него пусты — заметки об упавшей части нет)."""
    s2 = _snaps()[1]["data"]
    append_snapshot(ctx_site, "ga4", "2026-10-19T12:00:00+00:00", dict(s2, end="2026-10-19"))
    block = site.section(dataclasses.replace(ctx_site))
    assert block["end"] == "2026-10-19" and block["captured_at"] == "2026-10-19T12:00:00+00:00" and block["notes"] == []
