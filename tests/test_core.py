from socialdash import jsonl, timeutil, series

def test_read_jsonl_skips_truncated_tail(tmp_path):
    p = tmp_path / "a.jsonl"
    p.write_text('{"a": 1}\n\n[1,2]\n{"a": 2}\n{"a": 3, "b": ', encoding="utf-8")
    assert jsonl.read_jsonl(p) == [{"a": 1}, {"a": 2}]
    assert jsonl.read_jsonl(tmp_path / "missing.jsonl") == []

def test_read_jsonl_survives_partial_utf8_tail(tmp_path):
    p = tmp_path / "b.jsonl"
    p.write_bytes('{"a": "я"}\n{"a": "'.encode("utf-8") + b"\xd1")
    assert jsonl.read_jsonl(p) == [{"a": "я"}]

def test_parse_ts_formats():
    a = timeutil.parse_ts("2026-10-18T00:14:17+0000")
    b = timeutil.parse_ts("2026-10-18T00:14:17Z")
    c = timeutil.parse_ts("2026-10-18T07:14:17+07:00")
    assert a == b == c and a.tzinfo is not None

def test_local_date_and_iso_week_cross_midnight():
    dt = timeutil.parse_ts("2026-10-18T18:00:00+00:00")   # 01:00 своих суток (UTC+7), понедельник 19.10
    assert timeutil.local_date(dt) == "2026-10-19"
    assert timeutil.iso_week(dt) == "2026-W43"
    assert timeutil.iso_week(timeutil.parse_ts("2026-10-18T16:00:00Z")) == "2026-W42"

def test_daily_close_takes_last_point_of_own_day():
    pts = [(timeutil.parse_ts("2026-10-18T01:00:00Z"), 10),
           (timeutil.parse_ts("2026-10-18T16:59:00Z"), 12),   # 23:59 своих суток 18.10
           (timeutil.parse_ts("2026-10-18T17:01:00Z"), 13)]   # 00:01 своих суток 19.10
    assert series.daily_close(pts) == {"2026-10-18": 12, "2026-10-19": 13}

def test_delta_and_missing_history():
    d = {"2026-10-12": 100, "2026-10-19": 110}
    assert series.delta(d, "2026-10-19", 7) == 10
    assert series.delta(d, "2026-10-19", 30) is None

# --- прирост — ровно за окно: ни устаревший конец, ни дыра на границе не подменяют срок ---

def test_delta_is_none_when_series_is_stale():
    stale = {"2026-09-10": 90, "2026-10-05": 110}          # последней точке 14 суток
    assert series.delta(stale, "2026-10-19", 7) is None    # рост неизвестен, а не 0
    assert series.delta(stale, "2026-10-19", 30) is None   # 10.09 → 05.10 — это 25 суток, а не 30
    assert series.delta({"2026-10-19": 5}, "2026-10-19", 0) is None


def test_delta_is_none_when_window_start_is_a_gap():
    """Машина спала с 10.11 по 13.12: точка 10.11 и сегодняшняя — это 34 суток, не 7 и не 30."""
    gap = {"2026-11-10": 100, "2026-11-11": 101, "2026-12-14": 180, "2026-12-15": 181}
    assert {w: series.delta(gap, "2026-12-15", w) for w in (7, 30, 90)} == {7: None, 30: None, 90: None}
    # снимок 100 суток назад и три последних дня: «+1000 за 7, 30 и 90 дней» было бы подменой
    old = {"2026-09-06": 0, "2026-12-13": 990, "2026-12-14": 995, "2026-12-15": 1000}
    assert [series.delta(old, "2026-12-15", w) for w in (1, 2, 7, 30, 90)] == [5, 10, None, None, None]


def test_delta_takes_exact_window_and_falls_back_to_yesterday():
    d = {"2026-10-11": 90, "2026-10-12": 100, "2026-10-18": 108, "2026-10-19": 110}
    assert series.delta(d, "2026-10-19", 7) == 10          # 12.10 → 19.10
    assert series.delta(d, "2026-10-18", 7) == 18          # 11.10 → 18.10
    # сегодняшнего снимка ещё нет (суточный сбор не прошёл) — окно кончается вчера и длится те же 7 суток
    assert series.delta(d, "2026-10-20", 7) == 10 and series.delta_end(d, "2026-10-20") == "2026-10-19"
    assert series.delta(d, "2026-10-20", 8) == 20          # 11.10 → 19.10
    assert series.delta(d, "2026-10-21", 7) is None and series.delta_end(d, "2026-10-21") is None


def test_value_on_or_before():
    d = {"2026-10-12": 100, "2026-10-19": 110}
    assert series.value_on_or_before(d, "2026-10-15") == 100
    assert series.value_on_or_before(d, "2026-10-19") == 110
    assert series.value_on_or_before(d, "2026-10-11") is None
    assert series.value_on_or_before({}, "2026-10-19") is None


def test_own_day_follows_configured_offset():
    """Сутки — фиксированное смещение от UTC из конфига, а не пояс машины."""
    dt = timeutil.parse_ts("2026-10-18T22:30:00+00:00")
    timeutil.set_utc_offset(0)
    assert timeutil.local_date(dt) == "2026-10-18" and timeutil.utc_offset_hours() == 0
    timeutil.set_utc_offset(3)
    assert timeutil.local_date(dt) == "2026-10-19" and timeutil.iso_week(dt) == "2026-W43"
    timeutil.set_utc_offset(-5)
    assert timeutil.local_date(dt) == "2026-10-18" and timeutil.iso_week(dt) == "2026-W42"
    timeutil.set_utc_offset(5.5)
    assert timeutil.utc_offset_hours() == 5.5 and timeutil.tz().utcoffset(None).total_seconds() == 19800
