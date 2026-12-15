# tests/test_site.py — the "Site" section (Google Analytics 4): the socialdash/blocks/site.py block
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
KPI_LABELS = ["visitors", "new visitors", "sessions", "engagement", "page views", EVENT]
OLD_90_NOTE = ("no data for 90 days yet: the ga4 snapshot was taken by an older collector, without this window; "
               "it comes with the next snapshot")
# the "not collected" note when the latest snapshot has no pages part
PAGES_NOTE = ("not collected in the latest snapshot: pages; where possible, the previous snapshot is used "
              "(at most 48 h old)")
# a window that itself starts before first_day: the tiles' hint and the note
CUT_HINT = "GA4 data starts {}, the window is longer"
CUT_NOTE = "no {parts} for {days} days: GA4 data starts {first}, {tail}"
ALL_PARTS = "totals, sources and pages"


def _cut_note(days: str, first: str, parts: str = ALL_PARTS) -> str:
    tail = "the windows are longer" if " and " in days else "the window is longer"
    return CUT_NOTE.format(parts=parts, days=days, first=first, tail=tail)


@pytest.fixture
def ctx_site(tmp_path):
    """ga4 snapshots, a copy of tests/fixtures/site (invented numbers; a test may append or rewrite them):
    daily ones for 17 and 18 Oct (00:46 local time of the next day); the second refines 17 Oct and has no pages
    part (errors.pages); at NOW the first snapshot is 42.7 h old, still good for the fallback. Windows 7, 30
    and 90, the daily series 95 days, GA4 data from 25 Mar (first_day): every previous window is full. Site
    settings come from conftest: url https://example.com, no event labels, no time zone."""
    (tmp_path / "data").mkdir()
    shutil.copyfile(SITE_FIXTURE, tmp_path / "data" / "ga4.jsonl")
    return make_ctx(tmp_path / "data")


def _with_site(ctx: Ctx, **settings) -> Ctx:
    """The same data_dir and "now", other [sources.site] settings; a new Ctx reads the snapshots again."""
    return make_ctx(ctx.data_dir, now=ctx.now, sources={**copy.deepcopy(SOURCES), "site": settings})


def _snaps() -> list[dict]:
    return [json.loads(line) for line in SITE_FIXTURE.read_text(encoding="utf-8").splitlines()]


def _rewrite(ctx: Ctx, snaps: list[dict]) -> Ctx:
    """Rewrite ga4.jsonl with snaps; a new Ctx, because the old one has read and cached the file."""
    (ctx.data_dir / "ga4.jsonl").write_text("".join(json.dumps(s, ensure_ascii=False) + "\n" for s in snaps),
                                            encoding="utf-8")
    return dataclasses.replace(ctx)


def _kpi(block: dict, w: str) -> dict:
    return {k["key"]: k for k in block["kpi"][w]}


# --- contract ---

def test_section_on_fixture_matches_contract(ctx_site):
    block = site.section(ctx_site)
    assert list(block) == ["title", "host", "url", "end", "kpi", "series", "sources", "pages", "captured_at", "notes"]
    assert (block["title"], block["host"], block["url"]) == ("Site", "example.com", "https://example.com/")
    assert block["end"] == "2026-10-18" and block["captured_at"] == "2026-10-18T17:46:00+00:00"
    for key in ("kpi", "sources", "pages"):
        assert list(block[key]) == list(WINDOWS), key                     # per window: exactly the page windows
    for w in WINDOWS:
        assert [k["key"] for k in block["kpi"][w]] == KPI_KEYS
        assert [k["label"] for k in block["kpi"][w]] == KPI_LABELS
        assert all(set(k) == {"key", "label", "unit", "value", "prev", "change", "hint"} for k in block["kpi"][w])
    assert [k["unit"] for k in block["kpi"]["7"]] == ["count", "count", "count", "share", "count", "count"]
    json.dumps(block, allow_nan=False)                     # serializes to strict JSON


def test_count_change_and_share_change(ctx_site):
    kpi = _kpi(site.section(ctx_site), "7")
    assert (kpi["users"]["value"], kpi["users"]["prev"], kpi["users"]["change"]) == (120, 100, 0.2)
    assert kpi["new_users"]["change"] == 0.125 and kpi["page_views"]["change"] == 0.25
    eng = kpi["engagement"]
    # a share: 108 / 180 = 0.6 vs 75 / 150 = 0.5, the change in shares is +10 pp, not +20%
    assert (eng["value"], eng["prev"], eng["change"]) == (0.6, 0.5, 0.1)
    assert eng["hint"] == "108 of 180 sessions"
    assert all(k["hint"] is None for key, k in kpi.items() if key != "engagement")


def test_prev_zero_or_unknown_gives_no_change(ctx_site):
    block = site.section(ctx_site)
    ev = _kpi(block, "7")[f"event:{EVENT}"]
    assert (ev["value"], ev["prev"], ev["change"]) == (12, 0, None)              # vs zero: no percentage
    k30 = _kpi(block, "30")                                                      # no previous 30 days: all zeros
    assert all(k30[key]["change"] is None for key in KPI_KEYS)
    assert (k30["engagement"]["value"], k30["engagement"]["prev"]) == (0.55, None)   # 0 sessions: no share
    assert k30["engagement"]["hint"] == "352 of 640 sessions"


def test_share_hint_plural():
    cur = {"engaged_sessions": 1, "sessions": 21}
    assert site._engagement_k(cur, {})["hint"] == "1 of 21 sessions"
    assert site._engagement_k({"engaged_sessions": 1, "sessions": 1}, {})["hint"] == "1 of 1 session"
    assert site._engagement_k({"engaged_sessions": 1200, "sessions": 2000}, {})["hint"] == "1,200 of 2,000 sessions"
    assert site._engagement_k({"engaged_sessions": 0, "sessions": 0}, {})["hint"] is None


def test_daily_series_glued_later_snapshot_wins(ctx_site):
    s1, s2 = _snaps()
    block = site.section(ctx_site)
    users, sessions = block["series"]["users"], block["series"]["sessions"]
    # the page's longest window (90 days) up to end: the page cuts the series to the chosen window
    assert len(users) == len(sessions) == SPARK_DAYS and users[0][0] == "2026-07-21" and users[-1][0] == "2026-10-18"
    assert all(isinstance(v, int) for _, v in users)              # 95 days of the snapshot cover all 90
    assert s1["data"]["daily"]["2026-10-17"]["users"] != s2["data"]["daily"]["2026-10-17"]["users"]
    assert dict(users)["2026-10-17"] == s2["data"]["daily"]["2026-10-17"]["users"]     # the later one wins
    assert dict(sessions)["2026-10-18"] == s2["data"]["daily"]["2026-10-18"]["sessions"]
    # the later one has no daily (the part failed): days come from the earlier one, the last day is unknown, not 0
    del s2["data"]["daily"]
    users = dict(site.section(_rewrite(ctx_site, [s1, s2]))["series"]["users"])
    assert users["2026-10-17"] == s1["data"]["daily"]["2026-10-17"]["users"] and users["2026-10-18"] is None


def test_parts_fall_back_to_snapshot_not_older_than_48h(ctx_site):
    block = site.section(ctx_site)
    # the second snapshot has no pages: they come from the first (42.7 h before NOW), with its links
    assert [p["path"] for p in block["pages"]["7"]][:2] == ["/", "/pricing"]
    assert block["pages"]["7"][0] == {"path": "/", "url": "https://example.com/", "views": 200, "users": 90}
    assert block["sources"]["7"][0]["label"] == "(direct) / (none)"            # its own, from the second
    later = site.section(dataclasses.replace(ctx_site, now=NOW + timedelta(hours=6)))   # the first is 48.7 h old
    assert later["pages"] == {w: None for w in WINDOWS}
    assert later["sources"]["7"][0]["sessions"] == 70                           # the latest, at any age


# --- 90-day window ---

def test_window_90_has_real_numbers_from_first_snapshot(ctx_site):
    """The 90-day window has the snapshot's own numbers: totals and the previous window, top sources and pages
    over 90 days, not the numbers of the 30-day window and not a sum of days."""
    block = site.section(ctx_site)
    k = _kpi(block, "90")
    assert (k["users"]["value"], k["users"]["prev"], k["users"]["change"]) == (610, 500, 0.22)
    assert (k["sessions"]["value"], k["page_views"]["value"]) == (900, 2150)
    assert (k["engagement"]["value"], k["engagement"]["prev"], k["engagement"]["change"]) == (0.55, 0.5, 0.05)
    assert (k[f"event:{EVENT}"]["value"], k[f"event:{EVENT}"]["prev"]) == (41, 30)
    src = block["sources"]["90"]
    assert len(src) == 7 and src[0] == {"label": "(direct) / (none)", "sessions": 360, "share": 0.4}
    assert block["pages"]["90"][0] == {"path": "/", "url": "https://example.com/", "views": 1900, "users": 700}
    assert block["notes"] == [PAGES_NOTE]


def _old(snap: dict, *windows: str) -> dict:
    """A snapshot of an older collector: no windows in every per-window part, no first_day, a 35-day series."""
    data = snap["data"]
    for part in ("windows", "sources", "pages"):
        for w in windows:
            data.get(part, {}).pop(w, None)
    data.pop("first_day", None)
    data["daily"] = {day: row for day, row in data["daily"].items() if day > series.date_add(data["end"], -35)}
    return snap


def test_old_snapshot_without_window_90_is_none_not_error(ctx_site):
    """Both snapshots predate the 90-day window: None on window 90 (the page writes "no data"), a note that the
    window comes with the next snapshot; windows 7 and 30 as they are. The daily series is shorter than 90
    days: days without data are None, not 0."""
    s1, s2 = (_old(s, "90") for s in _snaps())
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    assert "error" not in block
    assert block["kpi"]["90"] is None and block["sources"]["90"] is None and block["pages"]["90"] is None
    assert _kpi(block, "7")["users"]["value"] == 120 and _kpi(block, "30")["users"]["value"] == 420
    assert block["sources"]["30"][0]["sessions"] == 260 and block["pages"]["7"][0]["views"] == 200
    assert block["notes"] == [PAGES_NOTE, OLD_90_NOTE]
    # the series is 90 days up to end, but the old snapshots have days only from 13 Sep (35 days of the first):
    # before that, a gap
    users = block["series"]["users"]
    assert len(users) == SPARK_DAYS and users[0][0] == "2026-07-21"
    assert all((v is None) == (d < "2026-09-13") for d, v in users)
    json.dumps(block, allow_nan=False)


def test_new_snapshot_after_old_brings_window_90(ctx_site):
    """A snapshot of the current collector after an old one: window 90 comes from it, no note about the older
    version any more; the daily series is glued from both (the new one wins)."""
    s1, s2 = _snaps()
    _old(s1, "90")
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    assert _kpi(block, "90")["users"]["value"] == 610 and block["sources"]["90"][0]["sessions"] == 360
    # no pages in the new snapshot: they come from the old one without window 90: only this part is empty, with a note
    assert block["pages"]["90"] is None and block["pages"]["7"][0]["views"] == 200
    assert OLD_90_NOTE in block["notes"]


def test_old_snapshot_with_only_one_window_names_both_missing(ctx_site):
    """Two windows are missing: the note is in the plural, in the order of the page windows."""
    s1, s2 = (_old(s, "30", "90") for s in _snaps())
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    assert block["kpi"]["30"] is None and block["kpi"]["90"] is None and _kpi(block, "7")["users"]["value"] == 120
    assert block["notes"][-1] == ("no data for 30 and 90 days yet: the ga4 snapshot was taken by an older collector, "
                                  "without these windows; they come with the next snapshot")


@pytest.mark.parametrize("first, short, note", [
    ("2026-03-25", [], None),
    ("2026-04-22", [], None),                                   # exactly from the start of prev90 [22 Apr, 20 Jul]
    ("2026-06-20", ["90"], "no change for 90 days: GA4 data starts 20 Jun, the previous window is incomplete"),
    ("2026-07-19", ["90"], "no change for 90 days: GA4 data starts 19 Jul, the previous window is incomplete"),
])
def test_prev_window_before_first_day_has_no_change(ctx_site, first, short, note):
    """The previous window starts before first_day, GA4 has no data for its first days: prev and change of the
    window are None, with a note naming the first day of data; the window itself is full, its number (value)
    stays. A window that itself starts before first_day: test_window_started_before_first_day_is_none_with_hint."""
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
    """No first_day (an older snapshot, the daily part failed) or not a date: nothing to check an incomplete
    window with, the change stays, no note. An earlier snapshot (≤ 48 h) has it: it is taken from there."""
    s1, s2 = _snaps()
    s2["errors"] = {}
    for s in (s1, s2):                       # a series of a property tagged on 29 Sep: zeros from the collector before
        for day, row in s["data"]["daily"].items():
            if day < "2026-09-29":
                row.update(users=0, sessions=0)
    for value in (None, "oops", 5, "2026-13-01"):
        for s in (s1, s2):
            s["data"]["first_day"] = value
        block = site.section(_rewrite(ctx_site, [s1, s2]))
        assert _kpi(block, "90")["users"]["change"] == 0.22 and block["notes"] == [], value
        # without first_day nothing about the property is guessed: window 90, its sources, the zeros as in the snapshot
        assert _kpi(block, "90")["users"]["value"] == 610 and block["sources"]["90"], value
        assert dict(block["series"]["users"])["2026-07-21"] == 0, value
    del s2["data"]["first_day"]
    s1["data"]["first_day"] = "2026-06-20"
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    assert (_kpi(block, "90")["users"]["prev"], _kpi(block, "90")["users"]["change"]) == (None, None)
    assert _kpi(block, "30")["users"]["prev"] == 0 and _kpi(block, "7")["users"]["change"] == 0.2   # these are full
    assert block["notes"] == ["no change for 90 days: GA4 data starts 20 Jun, the previous window is incomplete"]


def test_short_prev_note_skips_windows_missing_in_old_snapshot(ctx_site):
    """The snapshot with windows has no window 90 (an older version), and first_day from the new one says the
    previous 90-day window is incomplete: only the note about the older version, no second note about tiles
    that are not there."""
    s1, s2 = _snaps()
    s2["errors"] = {}
    _old(s2, "90")
    s2["data"]["first_day"] = "2026-06-20"
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    assert block["kpi"]["90"] is None and block["notes"] == [OLD_90_NOTE]
    # the same with a window that itself starts before first_day: its note covers only window 30, in the snapshot
    s2["data"]["first_day"] = "2026-09-29"
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    assert block["kpi"]["90"] is None and block["pages"]["90"] is None
    assert all(k["value"] is None for k in block["kpi"]["30"])
    assert block["notes"] == [OLD_90_NOTE, _cut_note("30", "29 Sep")]


def test_window_started_before_first_day_is_none_with_hint(ctx_site):
    """The GA4 property is 20 days old (first_day 29 Sep, end 18 Oct): windows 30 and 90 start before the data,
    a 20-day total under a 90-day label would be a substitution. Every tile of these windows, events too, has
    value, prev and change None (the page shows "—") and a hint naming the first day of data; the sources and
    pages of these windows are None: their sessions and views cover 20 days too. One note covers all such
    windows. Window 7 lies after 29 Sep whole: as it is."""
    s1, s2 = _snaps()
    s2["errors"] = {}
    for s in (s1, s2):
        s["data"]["first_day"] = "2026-09-29"
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    for w in ("30", "90"):
        assert [k["key"] for k in block["kpi"][w]] == KPI_KEYS, w             # the same tiles, with their "—"
        assert all((k["value"], k["prev"], k["change"]) == (None, None, None) for k in block["kpi"][w]), w
        assert {k["hint"] for k in block["kpi"][w]} == {CUT_HINT.format("29 Sep")}, w
        assert block["sources"][w] is None and block["pages"][w] is None, w
    k7 = _kpi(block, "7")
    assert (k7["users"]["value"], k7["users"]["prev"], k7["users"]["change"]) == (120, 100, 0.2)
    assert k7["engagement"]["hint"] == "108 of 180 sessions" and block["sources"]["7"] and block["pages"]["7"]
    assert block["notes"] == [_cut_note("30 and 90", "29 Sep")]
    json.dumps(block, allow_nan=False)


def test_series_days_before_first_day_are_gaps_not_zeros(ctx_site):
    """The collector puts zeros in every day without a GA4 row, including days before the tag. Days before
    first_day are None in both series and from both glued snapshots: a gap on the line, and the page says
    "data for 20 of 90 days", not 70 measured zeros. From first_day on, the snapshots' numbers."""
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
    ("2026-07-21", []),                         # exactly from the start of window 90 [21 Jul, 18 Oct]: all full
    ("2026-07-22", ["90"]),
    ("2026-09-19", ["90"]),                     # exactly from the start of window 30 [19 Sep, 18 Oct]
    ("2026-09-20", ["30", "90"]),
    ("2026-10-12", ["30", "90"]),               # exactly from the start of window 7 [12 Oct, 18 Oct]
    ("2026-10-13", ["7", "30", "90"]),
])
def test_window_is_cut_only_when_it_starts_before_first_day(ctx_site, first, cut):
    """The edge: a window that starts exactly on first_day is full (the number is there); a day earlier it is
    already "—". Every part comes from the latest snapshot (end 18 Oct)."""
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
    """Pages come from the previous snapshot (end 17 Oct): their window 30 [18 Sep, 17 Oct] starts before
    first_day 19 Sep, while window 30 of the tiles and sources [19 Sep, 18 Oct] is full. Each part is checked
    against the end of its own snapshot: pages of window 30 are None with their own note, not 29 days of pages
    under a 30-day label; tiles and sources of window 30 stay (the tiles have no change: the previous 30-day
    window is incomplete), with no window hint."""
    s1, s2 = _snaps()                                     # the latest snapshot has no pages (errors.pages)
    for s in (s1, s2):
        s["data"]["first_day"] = "2026-09-19"
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    assert block["pages"]["30"] is None and block["pages"]["7"][0]["views"] == 200
    k30 = _kpi(block, "30")["users"]
    assert (k30["value"], k30["prev"], k30["change"], k30["hint"]) == (420, None, None, None)
    assert block["sources"]["30"][0]["sessions"] == 260
    assert all(k["value"] is None and k["hint"] == CUT_HINT.format("19 Sep") for k in block["kpi"]["90"])
    assert block["sources"]["90"] is None and block["pages"]["90"] is None
    assert block["notes"] == [PAGES_NOTE, _cut_note("30", "19 Sep", "pages"), _cut_note("90", "19 Sep"),
                              "no change for 30 days: GA4 data starts 19 Sep, the previous window is incomplete"]
    # pages are in the latest snapshot again: their window 30 is [19 Sep, 18 Oct] too, full
    s2["data"]["pages"], s2["errors"] = copy.deepcopy(s1["data"]["pages"]), {}
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    assert block["pages"]["30"] and block["sources"]["30"] and _kpi(block, "30")["users"]["value"] == 420
    assert block["notes"] == [_cut_note("90", "19 Sep"),
                              "no change for 30 days: GA4 data starts 19 Sep, the previous window is incomplete"]


def test_tiles_from_older_snapshot_are_cut_while_newer_lists_are_not(ctx_site):
    """The reverse case: windows come from the previous snapshot (end 17 Oct, the latest lost its windows part),
    sources from the latest one (end 18 Oct). first_day 19 Sep: window 30 of the tiles [18 Sep, 17 Oct] is "—"
    with a hint, while the sources of window 30 [19 Sep, 18 Oct] are full and present. The note names only the
    totals."""
    s1, s2 = _snaps()
    s2["data"]["pages"] = copy.deepcopy(s1["data"]["pages"])
    del s2["data"]["windows"]
    s2["errors"] = {"windows": "HTTPError HTTP 500: The service is unavailable"}
    for s in (s1, s2):
        s["data"]["first_day"] = "2026-09-19"
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    assert block["end"] == "2026-10-17"
    assert all(k["value"] is None and k["hint"] == CUT_HINT.format("19 Sep") for k in block["kpi"]["30"])
    assert block["sources"]["30"][0]["sessions"] == 260 and block["pages"]["30"]
    assert block["notes"] == ["not collected in the latest snapshot: totals for 7, 30 and 90 days; where possible, the "
                              "previous snapshot is used (at most 48 h old)", _cut_note("30", "19 Sep", "totals"),
                              _cut_note("90", "19 Sep")]


def test_windows_fallback_and_end_from_same_snapshot(ctx_site):
    s1, s2 = _snaps()
    del s2["data"]["windows"]
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    assert block["end"] == "2026-10-17"                                         # end of the snapshot with the windows
    assert _kpi(block, "7")["users"]["value"] == 110
    assert block["series"]["users"][-1][0] == "2026-10-17"
    # no windows anywhere within 48 h: the same tiles, unknown numbers; end of the latest snapshot
    block = site.section(_rewrite(ctx_site, [s2]))
    assert block["end"] == "2026-10-18" and [k["key"] for k in block["kpi"]["7"]] == KPI_KEYS
    assert all(k["value"] is None and k["change"] is None for k in block["kpi"]["7"])


def test_sources_top7_label_and_share(ctx_site):
    block = site.section(ctx_site)
    src = block["sources"]["7"]
    assert len(src) == 7 and [s["sessions"] for s in src] == [70, 40, 30, 15, 10, 8, 4]   # 9 rows -> top 7
    assert src[3] == {"label": "example.org / referral", "sessions": 15, "share": round(15 / 180, 4)}
    assert src[0]["share"] == round(70 / 180, 4) and block["sources"]["30"][0]["share"] == round(260 / 640, 4)


def test_source_share_only_from_windows_with_same_end(ctx_site):
    """The snapshot with sources has no windows: the share comes from the tiles' windows, only with the same
    end. A window a day older has sessions of other days, the share could go above 100%; then it is unknown."""
    s1, s2 = _snaps()
    del s2["data"]["windows"]
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    assert block["end"] == "2026-10-17"                                         # the tiles' windows come from s1
    assert block["sources"]["7"][0]["sessions"] == 70
    assert all(s["share"] is None for w in WINDOWS for s in block["sources"][w])
    s2["data"]["end"] = s1["data"]["end"]                                       # a rerun on the same day
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    assert block["sources"]["7"][0]["share"] == round(70 / 170, 4)


@pytest.mark.parametrize("path, url", [
    ("/", "https://example.com/"),
    ("/blog/post-1/", "https://example.com/blog/post-1/"),
    ("/blog/caf%C3%A9", "https://example.com/blog/caf%C3%A9"),
    ("javascript:alert(1)", None),
    ("//evil.example/x", None),
    ("/a b", None),
    ("/x\ty", None),
    ("/x\u0007y", None),
    ("/x\n", None),
    ("/\\evil.example", None),
    ("/café", None),
    ("/x%zz", None),
    ("(not set)", None),
    ("", None),
    (None, None),
    (5, None),
])
def test_page_url_only_for_safe_path(path, url):
    assert site.page_url("https://example.com", path) == url
    assert site.page_url(None, path) is None                    # no site address, no links


def test_unsafe_pages_keep_text_without_link(ctx_site):
    pages = {p["path"]: p["url"] for p in site.section(ctx_site)["pages"]["7"]}
    assert pages["//evil.example/x"] is None and pages["/a b"] is None and pages["/about"] == "https://example.com/about"


# --- site settings ---

@pytest.mark.parametrize("url, expected", [
    ("https://example.com", ("example.com", "https://example.com/", "https://example.com")),
    ("example.com", ("example.com", "https://example.com/", "https://example.com")),          # no scheme: https
    ("  https://Example.COM/blog/?utm=x#top ", ("example.com", "https://example.com/blog/", "https://example.com")),
    ("https://user:pass@example.com:8443/", ("example.com:8443", "https://example.com:8443/",
                                             "https://example.com:8443")),
    ("bücher.example", ("bücher.example", "https://xn--bcher-kva.example/", "https://xn--bcher-kva.example")),
    ("https://example.com/a b", ("example.com", "https://example.com/", "https://example.com")),
    ("http://example.com", ("example.com", None, None)),        # a host, no links: the page opens only https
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
    """No url: the section is built, but without a host and links (neither in the header nor for pages)."""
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
    """The event label comes from event_labels; empty, not a string or a table of the wrong shape: the event name."""
    block = site.section(_with_site(ctx_site, url="https://example.com", event_labels={EVENT: " sign-ups "}))
    assert _kpi(block, "7")[f"event:{EVENT}"]["label"] == "sign-ups"
    for labels in ({EVENT: ""}, {EVENT: 5}, {"other": "someone else's"}, ["sign-ups"], "sign-ups"):
        block = site.section(_with_site(ctx_site, url="https://example.com", event_labels=labels))
        assert _kpi(block, "7")[f"event:{EVENT}"]["label"] == EVENT, labels


def test_no_snapshot_is_error_tile(tmp_path):
    (tmp_path / "data").mkdir()
    ctx = make_ctx(tmp_path / "data")
    assert site.section(ctx) == {"error": "no ga4 snapshot"}
    (ctx.data_dir / "ga4.jsonl").write_text('garbage {\n[1, 2]\n{"v": 1, "data": "oops"}\n', encoding="utf-8")
    assert site.section(dataclasses.replace(ctx)) == {"error": "no ga4 snapshot"}


def test_broken_snapshot_rows_are_skipped_not_fatal(ctx_site):
    s1, s2 = _snaps()
    d = s2["data"]
    d["daily"]["2026-10-16"] = "oops"                                   # a day row is not an object
    d["daily"]["2026-10-15"] = {"users": "5", "sessions": True}         # numbers that are not numbers
    d["daily"]["yesterday"] = {"users": 1, "sessions": 1}               # a key that is not a date
    d["windows"]["7"]["cur"]["new_users"] = "many"
    d["windows"]["7"]["prev"] = [1, 2]
    d["windows"]["30"] = "oops"
    d["events"] = [EVENT, 5, EVENT, "<b>x</b>", "a" * 41]
    d["sources"]["7"] = [None, "x", {"source": 5, "medium": None, "sessions": 9},
                         {"source": "news.example.org", "medium": "referral", "sessions": "7"}, *d["sources"]["7"][:2]]
    d["sources"]["30"] = "oops"
    d["pages"] = {"7": [{"path": None, "views": 5}, {"path": "/x", "views": None}, {"path": "/ok", "views": 3}],
                  "30": None, "90": "oops"}
    d["windows"]["90"]["cur"] = None
    d["first_day"] = ["2026-03-25"]                                     # not a date: taken from the earlier snapshot
    lines = ["garbage line {", "[1, 2]", json.dumps({"v": 1, "source": "ga4", "data": None})]
    path = ctx_site.data_dir / "ga4.jsonl"
    path.write_text("\n".join([json.dumps(s1, ensure_ascii=False), *lines, json.dumps(s2, ensure_ascii=False)]) + "\n",
                    encoding="utf-8")
    block = site.section(dataclasses.replace(ctx_site))
    assert "error" not in block
    users = dict(block["series"]["users"])
    assert users["2026-10-16"] == s1["data"]["daily"]["2026-10-16"]["users"]    # a broken day keeps the earlier one
    assert users["2026-10-15"] == s1["data"]["daily"]["2026-10-15"]["users"]
    kpi = _kpi(block, "7")
    assert [k["key"] for k in block["kpi"]["7"]] == KPI_KEYS                    # bad event names are skipped
    assert kpi["new_users"]["value"] is None and kpi["users"]["value"] == 120 and kpi["users"]["prev"] is None
    assert all(k["value"] is None for k in block["kpi"]["30"])
    # broken source rows are skipped; the share denominator is the 7-day window of the same snapshot (180 sessions)
    assert block["sources"]["7"] == [{"label": "(direct) / (none)", "sessions": 70, "share": round(70 / 180, 4)},
                                     {"label": "news.example.org / referral", "sessions": 40,
                                      "share": round(40 / 180, 4)},
                                     {"label": "(not set) / (not set)", "sessions": 9, "share": 0.05}]
    assert block["sources"]["30"] is None
    assert block["pages"] == {"7": [{"path": "/ok", "url": "https://example.com/ok", "views": 3, "users": None}],
                              "30": None, "90": None}
    # cur of window 90 is garbage: the window's numbers are unknown, the previous window stays
    k90 = _kpi(block, "90")
    assert (k90["users"]["value"], k90["users"]["prev"], k90["users"]["change"]) == (None, 500, None)
    assert block["notes"] == [PAGES_NOTE]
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
    """A finite but subnormal number (1e-320) as a denominator gives inf: the change, the engagement share and
    the source share are then unknown (None), and data.json stays strict JSON."""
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
    """The GA4 property time zone is checked only if the settings have timezone: without it, no check and no
    note, whatever zone the snapshot has."""
    assert site.section(ctx_site)["notes"] == [PAGES_NOTE]
    s1, s2 = _snaps()
    s2["errors"] = {}
    s2["data"]["time_zone"] = "America/Los_Angeles"
    assert site.section(_rewrite(ctx_site, [s1, s2]))["notes"] == []
    for tz, note in (("America/Los_Angeles", "the GA4 property time zone is America/Los_Angeles, but the timezone "
                                             "setting expects Asia/Jakarta: GA4 report days do not match the "
                                             "dashboard's days"),
                     ("<script>", "the GA4 property time zone differs from Asia/Jakarta in the timezone setting: "
                                  "GA4 report days do not match the dashboard's days"),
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
    assert notes == ["not collected in the latest snapshot: sources, events by day, custom_part; where possible, "
                     "the previous snapshot is used (at most 48 h old)"]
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
    """A snapshot without --events: the event list is empty, windows have events = {}: no event tiles."""
    s1, s2 = _snaps()
    for snap in (s1, s2):
        snap["data"]["events"] = []
        for w in snap["data"]["windows"].values():
            for m in w.values():
                m["events"] = {}
    block = site.section(_rewrite(ctx_site, [s1, s2]))
    assert [k["key"] for k in block["kpi"]["7"]] == KPI_KEYS[:-1]


def test_events_part_failed_gives_unknown_event_values(ctx_site):
    """events_windows failed, M has no events key: the event tile is there, its number unknown, not 0."""
    s1, s2 = _snaps()
    for side in ("cur", "prev"):
        del s2["data"]["windows"]["7"][side]["events"]
    k = _kpi(site.section(_rewrite(ctx_site, [s1, s2])), "7")[f"event:{EVENT}"]
    assert (k["value"], k["prev"], k["change"]) == (None, None, None)


# --- build and health ---

def test_render_wires_site_but_not_as_platform(ctx_all):
    data = render.build(ctx_all)
    block = data["site"]
    assert "error" not in block and block["end"] == "2026-10-18"
    assert block["captured_at"] == "2026-10-18T17:46:05+00:00"
    assert _kpi(block, "7")["users"]["value"] == 126
    # the ga4 snapshots of the shared fixture are from the current collector: every window, 90 too, and
    # first_day before the previous 90-day window: the change vs the previous window is there, no notes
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
    """The site source is off: no section (null), even if ga4 snapshots lie in the folder."""
    (tmp_path / "data").mkdir()
    shutil.copyfile(SITE_FIXTURE, tmp_path / "data" / "ga4.jsonl")
    sources = {name: table for name, table in copy.deepcopy(SOURCES).items() if name != "site"}
    data = render.build(make_ctx(tmp_path / "data", sources=sources))
    assert data["site"] is None
    assert "ga4" not in [row["key"] for row in data["health"]]


def test_crashing_site_block_is_error_tile_only_there(ctx_all, monkeypatch):
    """A failure of the "Site" section is an error tile only there: the rest of data.json is the same as without
    the failure (compared with a build without it, not "no error tiles at all": a platform without a posts
    snapshot has an {"error"} tile, and that is normal)."""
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
    assert (row["title"], row["threshold_h"], row["status"]) == ("Site — Google Analytics", 26, "ok")
    assert row["captured_at"] == "2026-10-18T17:46:05+00:00" and row["token_days_left"] is None


def test_health_row_ga4_partial_and_missing(ctx_site, tmp_path):
    row = {r["key"]: r for r in health.rows(ctx_site)}["ga4"]
    assert row["partial"] == {"pages": "HTTPError HTTP 500: The service is unavailable"}
    empty = tmp_path / "empty"; empty.mkdir()
    row = {r["key"]: r for r in health.rows(dataclasses.replace(ctx_site, data_dir=empty))}["ga4"]
    assert row["status"] == "missing" and row["captured_at"] is None


def test_site_files_parse_as_python_311():
    """The minimum version is Python 3.11: the block and the collector have no newer syntax."""
    for rel in ("socialdash/blocks/site.py", "collectors/ga4.py"):
        ast.parse((ROOT / rel).read_text(encoding="utf-8"), feature_version=(3, 11))


def test_appended_snapshot_becomes_latest(ctx_site):
    """A snapshot appended as for the other platforms (append_snapshot) becomes the latest: windows, end,
    freshness and notes come from it (its errors are empty: no note about a failed part)."""
    s2 = _snaps()[1]["data"]
    append_snapshot(ctx_site, "ga4", "2026-10-19T12:00:00+00:00", dict(s2, end="2026-10-19"))
    block = site.section(dataclasses.replace(ctx_site))
    assert block["end"] == "2026-10-19" and block["captured_at"] == "2026-10-19T12:00:00+00:00" and block["notes"] == []
