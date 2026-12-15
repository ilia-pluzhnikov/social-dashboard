"""Custom metrics: a card for every [[metrics]] table of the config.

Snapshots are data/metric-<key>.jsonl (collectors/metric.py), data = {"value": number}. The card's id
in data.json is "m_" + key: in order, colors and cards the metrics come after the platforms, in config
order. These are other quantities than followers (revenue, stars, chat members), so a metric goes
into neither the "total audience", the follower charts, posting activity nor the posts.

The card is card_base, as for platforms: the value at the close of each local day
(series.daily_close), growth per window of WINDOWS, a line of SPARK_DAYS days. Your service returns
only "now", it has no history: the series grows with your own snapshots from the first run. So the
growth for a window appears once the history covers it: for 7 days, 7 days after the metric is
added, for 90, after 90; until then it is None ("—" on the page), and the card note says since which
day there are snapshots. Growth is for exactly the window's days (series.delta): no snapshot on the window's
first day (the machine did not collect that day) or a stale series is None too, and the hint at the
growth names the reason (blocks.delta_gap). Nothing is filled in.

The module is named metrics, not metric: a submodule socialdash.blocks.metric would overwrite on
import the function blocks.metric, which the platform blocks take with `from . import metric`.
"""
import math
from collections.abc import Sequence

from .. import series
from ..config import Metric
from ..ctx import Ctx
from ..i18n import N_, day_full, day_list, t
from ..jobs import metric_key
from . import WINDOWS, captured_at, card_base, delta_gap, metric, num, parse_time

KIND = "metric"                 # tells a metric card from a platform card on the page
ID_PREFIX = "m_"
DEFAULT_LABEL = N_("value")
GROWTH = N_("growth")
# fallback colors by the metric's number in the config: far from the platform colors in render.COLORS
PALETTE = ("#7dd3fc", "#34d399", "#f0abfc", "#fcd34d", "#94a3b8", "#5eead4")


def card_id(m: Metric) -> str:
    return ID_PREFIX + m.key


def colors(metrics: Sequence[Metric]) -> dict[str, str]:
    """The card color: its own from the config, else PALETTE by the metric's number in the config, so one
    metric's color does not shift when another gets its own."""
    return {card_id(m): m.color or PALETTE[i % len(PALETTE)] for i, m in enumerate(metrics)}


def _value(raw) -> int | float | None:
    """The snapshot's number; not a number, NaN, infinity and an integer over 1e308 -> None: they do not
    belong in data.json (the page would read such an integer as Infinity), and math.isfinite raises
    OverflowError on it."""
    value = num(raw)
    if value is None:
        return None
    try:
        return value if math.isfinite(value) else None
    except OverflowError:
        return None


def daily(ctx: Ctx, m: Metric) -> dict[str, float]:
    """The value at the close of each local day. A snapshot without a number or with a broken timestamp
    is skipped: one bad run is a hole in the series, not an error tile."""
    points = [(ts, value) for snap in ctx.snapshots(metric_key(m))
              if isinstance(snap.get("data"), dict)
              and (ts := parse_time(snap.get("captured_at"))) is not None
              and (value := _value(snap["data"].get("value"))) is not None]
    return series.daily_close(points)


def history_note(d: dict[str, float], today: str) -> str | None:
    """A note when the history is shorter than some windows: growth there is None not because there is
    no growth, but because there are not that many days of snapshots yet. Shorter is counted from the
    last day of the windows (series.delta_end: today, or yesterday until today's snapshot), as growth
    itself is: otherwise, before today's snapshot, a window one day short would stay "—" unexplained.
    No history at all -> None: the empty card and health show that. A stale series (neither today's nor
    yesterday's point) -> None too: "—" is not about short history then, the hint at the growth names
    the reason (blocks.delta_gap)."""
    if not d:
        return None
    end = series.delta_end(d, today)
    if end is None:
        return None
    first = min(d)
    short = [w for w in WINDOWS if first > series.date_add(end, -int(w))]
    if not short:
        return None
    return t("snapshots since {day}: growth over {days} appears once the history covers the window",
             day=day_full(first), days=day_list(short))


def card(ctx: Ctx, m: Metric) -> dict:
    """The metric card: card_base plus kind, audience_label (the number's caption), link, growth per
    window in period and captured_at of the latest snapshot. Growth missing for a window for a reason
    other than short history (history_note tells about that) has the blocks.delta_gap hint:
    "no snapshot on {day}" or "last snapshot: {day}"."""
    d = daily(ctx, m)
    c = card_base(m.title, "", d, ctx.today)
    c["kind"] = KIND
    c["audience_label"] = m.label or t(DEFAULT_LABEL)
    # the config has already checked https; the repeat is for a Config built in code
    c["link"] = m.link if isinstance(m.link, str) and m.link.startswith("https://") else None
    # delta_gap gives no hint for a known growth
    c["period"] = {w: [metric(t(GROWTH), c["delta"][w], delta_gap(d, ctx.today, int(w)))] for w in WINDOWS}
    c["captured_at"] = captured_at(ctx, metric_key(m))
    note = history_note(d, ctx.today)
    if note:
        c["notes"].append(note)
    return c
