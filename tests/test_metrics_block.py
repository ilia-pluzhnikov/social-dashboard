"""Custom metric: the card of socialdash/blocks/metrics.py — why a window has no growth.

The service returns only "now", the series grows with your own snapshots. Growth for a window covers
exactly its days (series.delta): the end is today, or yesterday until today's snapshot, the start is
exactly one window earlier. No growth -> the "—" has a reason: history shorter than the window (the
card note), a gap on the window's first day or a stale series (the hint at the growth, blocks.delta_gap).

Test days are UTC+7, NOW is Mon 19 Oct 2026 19:30 local time (conftest).
"""
import pytest

import render
from conftest import append_snapshot, make_ctx
from socialdash import blocks, series

STARS = {"key": "stars", "title": "Stars", "command": ["python", "my/count.py"]}   # an invented command
KEY = "metric-stars"


def _ctx(tmp_path):
    """Ctx with the single metric STARS and no platforms."""
    (tmp_path / "data").mkdir()
    return make_ctx(tmp_path / "data", sources={}, metrics=[STARS])


def _snapshots(ctx, days: int, last_back: int = 0, skip=()) -> None:
    """A snapshot at 17:00 local time on each of days days in a row up to today − last_back; +10 a day,
    the first is 1000. skip: how many days before today had no snapshot."""
    for back in range(last_back + days - 1, last_back - 1, -1):
        if back not in skip:
            day = series.date_add(ctx.today, -back)
            append_snapshot(ctx, KEY, f"{day}T10:00:00+00:00", {"value": 1000 + 10 * (last_back + days - 1 - back)})


def _card(ctx) -> dict:
    return render.build(ctx)["cards"]["m_stars"]


def _hints(card) -> dict:
    return {w: card["period"][w][0]["hint"] for w in blocks.WINDOWS}


def test_short_history_is_counted_by_yesterday_until_todays_snapshot(tmp_path):
    # snapshots 12–18 Oct, none today yet: growth counts from yesterday, and window 7 (11–18 Oct) is one
    # day short. The note names window 7 too: without that the "—" for 7 days would stay unexplained
    ctx = _ctx(tmp_path)
    _snapshots(ctx, 7, last_back=1)
    card = _card(ctx)
    assert card["delta"] == {w: None for w in blocks.WINDOWS}
    assert card["notes"] == ["snapshots since 12 Oct 2026: growth over 7, 30 and 90 days appears once "
                             "the history covers the window"]
    assert _hints(card) == {w: None for w in blocks.WINDOWS}      # short history is a note, not a hint


def test_todays_snapshot_completes_the_window(tmp_path):
    # the same series plus today's snapshot: 12 Oct is exactly 7 days before today, growth over 7 is known
    ctx = _ctx(tmp_path)
    _snapshots(ctx, 8)
    card = _card(ctx)
    assert card["delta"] == {"7": 70, "30": None, "90": None}
    assert card["notes"] == ["snapshots since 12 Oct 2026: growth over 30 and 90 days appears once "
                             "the history covers the window"]


def test_missing_snapshot_on_first_day_of_window_is_named(tmp_path):
    # 120 days of snapshots, but the machine did not collect on 12 Oct: growth over 7 is "—" with the
    # reason, not growth from 11 Oct over 8 days under the label "7 days"; windows 30 and 90 are real
    ctx = _ctx(tmp_path)
    _snapshots(ctx, 120, skip={7})
    card = _card(ctx)
    assert card["delta"] == {"7": None, "30": 300, "90": 900}
    assert _hints(card) == {"7": "no snapshot on 12 Oct", "30": None, "90": None}
    assert card["notes"] == []


@pytest.mark.parametrize("days", [120, 5])
def test_stale_series_names_its_last_snapshot_not_short_history(tmp_path, days):
    # the last snapshot is 16 Oct, neither today's nor yesterday's: no growth for any window, and the reason
    # is the same for all. Short history (5 days) has nothing to do with it: no note about it
    ctx = _ctx(tmp_path)
    _snapshots(ctx, days, last_back=3)
    card = _card(ctx)
    assert card["delta"] == {w: None for w in blocks.WINDOWS}
    assert _hints(card) == {w: "last snapshot: 16 Oct" for w in blocks.WINDOWS}
    assert card["notes"] == []
    assert card["audience"] == 1000 + 10 * (days - 1)                # the value itself is the last known one


def test_yesterday_is_enough_to_count_growth(tmp_path):
    # no snapshot today yet: the windows end yesterday (18 Oct), growth over 7 is from 11 Oct, the series is not stale
    ctx = _ctx(tmp_path)
    _snapshots(ctx, 120, last_back=1)
    card = _card(ctx)
    assert card["delta"] == {"7": 70, "30": 300, "90": 900}
    assert _hints(card) == {w: None for w in blocks.WINDOWS} and card["notes"] == []
