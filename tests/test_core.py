from pathlib import Path

from socialdash import jsonl, timeutil, series

def test_read_jsonl_skips_truncated_tail(tmp_path):
    p = tmp_path / "a.jsonl"
    p.write_text('{"a": 1}\n\n[1,2]\n{"a": 2}\n{"a": 3, "b": ', encoding="utf-8")
    assert jsonl.read_jsonl(p) == [{"a": 1}, {"a": 2}]
    assert jsonl.read_jsonl(tmp_path / "missing.jsonl") == []

def test_read_jsonl_survives_partial_utf8_tail(tmp_path):
    p = tmp_path / "b.jsonl"
    p.write_bytes('{"a": "é"}\n{"a": "'.encode("utf-8") + b"\xc3")   # the tail ends inside a two-byte letter
    assert jsonl.read_jsonl(p) == [{"a": "é"}]

def test_parse_ts_formats():
    a = timeutil.parse_ts("2026-10-18T00:14:17+0000")
    b = timeutil.parse_ts("2026-10-18T00:14:17Z")
    c = timeutil.parse_ts("2026-10-18T07:14:17+07:00")
    assert a == b == c and a.tzinfo is not None

def test_local_date_and_iso_week_cross_midnight():
    dt = timeutil.parse_ts("2026-10-18T18:00:00+00:00")   # 01:00 local time (UTC+7), Monday 19 Oct
    assert timeutil.local_date(dt) == "2026-10-19"
    assert timeutil.iso_week(dt) == "2026-W43"
    assert timeutil.iso_week(timeutil.parse_ts("2026-10-18T16:00:00Z")) == "2026-W42"

def test_daily_close_takes_last_point_of_own_day():
    pts = [(timeutil.parse_ts("2026-10-18T01:00:00Z"), 10),
           (timeutil.parse_ts("2026-10-18T16:59:00Z"), 12),   # 23:59 local time on 18 Oct
           (timeutil.parse_ts("2026-10-18T17:01:00Z"), 13)]   # 00:01 local time on 19 Oct
    assert series.daily_close(pts) == {"2026-10-18": 12, "2026-10-19": 13}

def test_delta_and_missing_history():
    d = {"2026-10-12": 100, "2026-10-19": 110}
    assert series.delta(d, "2026-10-19", 7) == 10
    assert series.delta(d, "2026-10-19", 30) is None

# --- growth covers exactly the window: neither a stale end nor a gap at the edge changes the span ---

def test_delta_is_none_when_series_is_stale():
    stale = {"2026-09-10": 90, "2026-10-05": 110}          # the last point is 14 days old
    assert series.delta(stale, "2026-10-19", 7) is None    # growth is unknown, not 0
    assert series.delta(stale, "2026-10-19", 30) is None   # 10 Sep → 5 Oct is 25 days, not 30
    assert series.delta({"2026-10-19": 5}, "2026-10-19", 0) is None


def test_delta_is_none_when_window_start_is_a_gap():
    """The machine slept from 10 Nov to 13 Dec: the 10 Nov point and today's are 34 days apart, not 7 or 30."""
    gap = {"2026-11-10": 100, "2026-11-11": 101, "2026-12-14": 180, "2026-12-15": 181}
    assert {w: series.delta(gap, "2026-12-15", w) for w in (7, 30, 90)} == {7: None, 30: None, 90: None}
    # a snapshot 100 days ago plus the last three days: "+1000 over 7, 30 and 90 days" would be false
    old = {"2026-09-06": 0, "2026-12-13": 990, "2026-12-14": 995, "2026-12-15": 1000}
    assert [series.delta(old, "2026-12-15", w) for w in (1, 2, 7, 30, 90)] == [5, 10, None, None, None]


def test_delta_takes_exact_window_and_falls_back_to_yesterday():
    d = {"2026-10-11": 90, "2026-10-12": 100, "2026-10-18": 108, "2026-10-19": 110}
    assert series.delta(d, "2026-10-19", 7) == 10          # 12 Oct → 19 Oct
    assert series.delta(d, "2026-10-18", 7) == 18          # 11 Oct → 18 Oct
    # no snapshot today yet (the daily run has not happened): the window ends yesterday and still spans 7 days
    assert series.delta(d, "2026-10-20", 7) == 10 and series.delta_end(d, "2026-10-20") == "2026-10-19"
    assert series.delta(d, "2026-10-20", 8) == 20          # 11 Oct → 19 Oct
    assert series.delta(d, "2026-10-21", 7) is None and series.delta_end(d, "2026-10-21") is None


def test_value_on_or_before():
    d = {"2026-10-12": 100, "2026-10-19": 110}
    assert series.value_on_or_before(d, "2026-10-15") == 100
    assert series.value_on_or_before(d, "2026-10-19") == 110
    assert series.value_on_or_before(d, "2026-10-11") is None
    assert series.value_on_or_before({}, "2026-10-19") is None


def test_own_day_follows_configured_offset():
    """The local day is a fixed offset from UTC from the config, not the machine's time zone."""
    dt = timeutil.parse_ts("2026-10-18T22:30:00+00:00")
    timeutil.set_utc_offset(0)
    assert timeutil.local_date(dt) == "2026-10-18" and timeutil.utc_offset_hours() == 0
    timeutil.set_utc_offset(3)
    assert timeutil.local_date(dt) == "2026-10-19" and timeutil.iso_week(dt) == "2026-W43"
    timeutil.set_utc_offset(-5)
    assert timeutil.local_date(dt) == "2026-10-18" and timeutil.iso_week(dt) == "2026-W42"
    timeutil.set_utc_offset(5.5)
    assert timeutil.utc_offset_hours() == 5.5 and timeutil.tz().utcoffset(None).total_seconds() == 19800


def test_every_collector_prints_utf8():
    """Run by hand on Windows, a collector gets the old code page for redirected output: post texts would break
    print. run.py turns UTF-8 on by itself, so only this check notices a collector without it."""
    files = sorted((Path(__file__).resolve().parents[1] / "collectors").glob("*.py"))
    assert len(files) > 5
    assert [f.name for f in files if 'reconfigure(encoding="utf-8"' not in f.read_text(encoding="utf-8")] == []
