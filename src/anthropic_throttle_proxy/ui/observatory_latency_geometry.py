"""Bounded SVG view of the existing exact-window LatencyHeatmap (no data reads)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from .observatory_latency import LatencyBin, LatencyHeatmap

# Fixed intrinsic SVG coordinates: bounded DOM and a scrollable, readable axis.
MAX_WINDOWS = 16
PLOT_X = 174
PLOT_Y = 12
PLOT_WIDTH = 720
BIN_HEIGHT = 24
SVG_WIDTH = PLOT_X + PLOT_WIDTH + 12
_MIN_EXTENT = 2
_TICK = timedelta(microseconds=1)
_ID = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{0,47}")
# A bounded legend/ARIA payload even if the upstream internal integers are much larger.
_MAX_CHART_COUNT = 10**96 - 1
_ZERO = "#e2eff9"
_POSITIVE = ("#afd5ed", "#7ab9e3", "#316f9e", "#11446f")
_UNAVAILABLE = {
    "missing": ("#e8e8ee", "Missing"),
    "unknown": ("#f5dea5", "Unknown"),
    "rejected": ("#f1cad6", "Rejected"),
}
_GAP_COLOR = "#ffffff"


@dataclass(frozen=True)
class LegendKey:
    label: str
    fill: str
    modifier: str
    dashed: bool = False


@dataclass(frozen=True)
class Cell:
    y: int
    fill: str
    level: int
    label: str
    target: str


@dataclass(frozen=True)
class Column:
    x: int
    width: int
    cells: tuple[Cell, ...] = ()
    band: LegendKey | None = None
    target: str | None = None
    description: str | None = None


@dataclass(frozen=True)
class LatencyGeometry:
    heatmap: LatencyHeatmap
    id_prefix: str
    hold: str | None = None
    columns: tuple[Column, ...] = ()
    legend: tuple[LegendKey, ...] = ()
    gaps: tuple[Column, ...] = ()

    svg_width = SVG_WIDTH
    plot_x = PLOT_X
    plot_y = PLOT_Y
    plot_width = PLOT_WIDTH
    bin_height = BIN_HEIGHT

    @property
    def plot_bottom(self) -> int:
        return PLOT_Y + len(self.heatmap.bins) * BIN_HEIGHT


def bucket_label(bin_: LatencyBin) -> str:
    lower, upper = bin_.lower_seconds, bin_.upper_seconds
    if lower is None:
        return f"≤ {upper} s"
    if upper is None:
        return f"> {lower} s (open-ended)"
    return f"({lower}, {upper}] s"


def _band_index(count: int, peak: int) -> int:
    return (count * len(_POSITIVE) - 1) // peak


def _count_legend(peak: int) -> list[LegendKey]:
    keys = [LegendKey("0 (measured zero)", _ZERO, "ob-viz--zero ob-viz--level-0")]
    steps = len(_POSITIVE)
    for index, color in enumerate(_POSITIVE):
        lower = index * peak // steps + 1
        upper = (index + 1) * peak // steps
        if lower <= upper:
            label = str(lower) if lower == upper else f"{lower}–{upper}"
            keys.append(LegendKey(label, color, f"ob-viz--level-{index + 1}"))
    return keys


def _edges(start: datetime, end: datetime) -> str:
    return f"[{start.isoformat()}, {end.isoformat()}) UTC"


def build_latency_geometry(
    heatmap: LatencyHeatmap, *, id_prefix: str = "ob-latency-matrix"
) -> LatencyGeometry:
    """Use one elapsed UTC axis and one count scale; never rebin or merge windows.

    Use a distinct, caller-owned prefix for each partial instance in one DOM.
    If the selected extents exceed this SVG's capacity, retain the exact table.
    """
    if not _ID.fullmatch(id_prefix):
        raise ValueError("invalid latency geometry ID prefix")
    rows = heatmap.rows
    if not rows:
        return LatencyGeometry(heatmap, id_prefix)
    if len(rows) > MAX_WINDOWS:
        return LatencyGeometry(heatmap, id_prefix, f"more than {MAX_WINDOWS} supplied windows")
    if heatmap.peak_count > _MAX_CHART_COUNT:
        return LatencyGeometry(heatmap, id_prefix, "the chart scale exceeds 96 count digits")
    first, last = rows[0].window.start, rows[-1].window.end
    span = (last - first) // _TICK

    def x_at(instant: datetime) -> int:
        offset = (instant - first) // _TICK
        return PLOT_X + (2 * offset * PLOT_WIDTH + span) // (2 * span)

    legend = (
        _count_legend(heatmap.peak_count) if any(row.counts is not None for row in rows) else []
    )
    columns, gaps = [], []
    previous_end = first
    unobserved = set()
    labels = tuple(bucket_label(bin_) for bin_ in heatmap.bins)
    gap_key = LegendKey("Between supplied windows", _GAP_COLOR, "ob-viz--gap", dashed=True)
    for row_index, row in enumerate(rows):
        start, end = row.window.start, row.window.end
        x, far, previous_x = x_at(start), x_at(end), x_at(previous_end)
        if far - x < _MIN_EXTENT or (previous_end < start and x - previous_x < _MIN_EXTENT):
            return LatencyGeometry(heatmap, id_prefix, "a UTC window or gap is too narrow to draw")
        if previous_end < start:
            gap = Column(
                previous_x,
                x - previous_x,
                band=gap_key,
                target=f"{id_prefix}-gap-{row_index}",
                description=f"No supplied window for {_edges(previous_end, start)}",
            )
            columns.append(gap)
            gaps.append(gap)
        previous_end = end
        row_id = f"{id_prefix}-row-{row_index}"
        extent = _edges(start, end)
        if row.counts is None:
            unobserved.add(row.status)
            color, state = _UNAVAILABLE[row.status]
            columns.append(
                Column(
                    x,
                    far - x,
                    band=LegendKey(state, color, "ob-viz--unknown", dashed=True),
                    target=row_id,
                    description=f"{state}: {extent}",
                )
            )
            continue
        cells = []
        for index, (label, count) in enumerate(zip(labels, row.counts, strict=True)):
            level = 0 if count == 0 else _band_index(count, heatmap.peak_count) + 1
            cells.append(
                Cell(
                    PLOT_Y + index * BIN_HEIGHT,
                    _ZERO if level == 0 else _POSITIVE[level - 1],
                    level,
                    f"{extent}; {label}; {count} request observations",
                    f"{row_id}-bin-{index}",
                )
            )
        columns.append(Column(x, far - x, cells=tuple(cells)))
    legend.extend(
        LegendKey(label, color, "ob-viz--unknown", dashed=True)
        for state, (color, label) in _UNAVAILABLE.items()
        if state in unobserved
    )
    if gaps:
        legend.append(gap_key)
    return LatencyGeometry(
        heatmap, id_prefix, columns=tuple(columns), legend=tuple(legend), gaps=tuple(gaps)
    )
