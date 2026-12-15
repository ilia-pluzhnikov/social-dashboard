"""Своя метрика: карточка socialdash/blocks/metrics.py — почему у окна нет прироста.

Сервис отдаёт только «сейчас», ряд копится своими снимками. Прирост за окно — ровно за его сутки
(series.delta): конец — сегодня, а пока сегодняшнего снимка нет — вчера, начало — ровно на окно раньше.
Нет прироста — у «—» есть причина: история короче окна (заметка карточки), пропуск на первый день окна
или устаревший ряд (подсказка у прироста, blocks.delta_gap).

Сутки тестов — UTC+7, NOW — пн 19.10.2026 19:30 своих суток (conftest).
"""
import pytest

import render
from conftest import append_snapshot, make_ctx
from socialdash import blocks, series

STARS = {"key": "stars", "title": "Звёзды", "command": ["python", "my/count.py"]}   # выдуманная команда
KEY = "metric-stars"


def _ctx(tmp_path):
    """Ctx с одной метрикой STARS и без площадок."""
    (tmp_path / "data").mkdir()
    return make_ctx(tmp_path / "data", sources={}, metrics=[STARS])


def _snapshots(ctx, days: int, last_back: int = 0, skip=()) -> None:
    """Снимок в 17:00 своих суток каждого из days дней подряд по сегодня − last_back; +10 в сутки, первый — 1000.
    skip — сколько суток назад от сегодня снимка не было."""
    for back in range(last_back + days - 1, last_back - 1, -1):
        if back not in skip:
            day = series.date_add(ctx.today, -back)
            append_snapshot(ctx, KEY, f"{day}T10:00:00+00:00", {"value": 1000 + 10 * (last_back + days - 1 - back)})


def _card(ctx) -> dict:
    return render.build(ctx)["cards"]["m_stars"]


def _hints(card) -> dict:
    return {w: card["period"][w][0]["hint"] for w in blocks.WINDOWS}


def test_short_history_is_counted_by_yesterday_until_todays_snapshot(tmp_path):
    # снимки 12–18.10, сегодняшнего ещё нет: прирост считается по вчера, и окну 7 (11–18.10) не хватает
    # одного дня. Заметка называет и окно 7 — без этого «—» за 7 дней осталось бы без объяснения
    ctx = _ctx(tmp_path)
    _snapshots(ctx, 7, last_back=1)
    card = _card(ctx)
    assert card["delta"] == {w: None for w in blocks.WINDOWS}
    assert card["notes"] == ["снимки идут с 12.10.2026: прирост за 7, 30 и 90 дней появится, "
                             "когда история покроет окно"]
    assert _hints(card) == {w: None for w in blocks.WINDOWS}      # о короткой истории — заметка, не подсказка


def test_todays_snapshot_completes_the_window(tmp_path):
    # тот же ряд и сегодняшний снимок: 12.10 — ровно 7 суток до сегодня, прирост за 7 есть
    ctx = _ctx(tmp_path)
    _snapshots(ctx, 8)
    card = _card(ctx)
    assert card["delta"] == {"7": 70, "30": None, "90": None}
    assert card["notes"] == ["снимки идут с 12.10.2026: прирост за 30 и 90 дней появится, "
                             "когда история покроет окно"]


def test_missing_snapshot_on_first_day_of_window_is_named(tmp_path):
    # 120 суток снимков, но 12.10 машина не собирала: прирост за 7 — «—» с причиной, а не рост
    # с 11.10 за 8 суток под подписью «за 7 дней»; окна 30 и 90 — настоящие
    ctx = _ctx(tmp_path)
    _snapshots(ctx, 120, skip={7})
    card = _card(ctx)
    assert card["delta"] == {"7": None, "30": 300, "90": 900}
    assert _hints(card) == {"7": "нет снимка за 12.10", "30": None, "90": None}
    assert card["notes"] == []


@pytest.mark.parametrize("days", [120, 5])
def test_stale_series_names_its_last_snapshot_not_short_history(tmp_path, days):
    # последний снимок — 16.10, ни сегодняшнего, ни вчерашнего нет: прироста нет ни за одно окно, и причина
    # у всех одна. Короткая история (5 суток) тут ни при чём — заметки о ней нет
    ctx = _ctx(tmp_path)
    _snapshots(ctx, days, last_back=3)
    card = _card(ctx)
    assert card["delta"] == {w: None for w in blocks.WINDOWS}
    assert _hints(card) == {w: "последний снимок — 16.10" for w in blocks.WINDOWS}
    assert card["notes"] == []
    assert card["audience"] == 1000 + 10 * (days - 1)                # само значение — последнее известное


def test_yesterday_is_enough_to_count_growth(tmp_path):
    # сегодняшнего снимка ещё нет: окна кончаются вчера (18.10), прирост за 7 — от 11.10, ряд не устарел
    ctx = _ctx(tmp_path)
    _snapshots(ctx, 120, last_back=1)
    card = _card(ctx)
    assert card["delta"] == {"7": 70, "30": 300, "90": 900}
    assert _hints(card) == {w: None for w in blocks.WINDOWS} and card["notes"] == []
