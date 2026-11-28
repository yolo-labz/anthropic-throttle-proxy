"""Build bounded SVG coordinates from the already-projected investigation view."""

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from fractions import Fraction

from .observatory_evidence import Window
from .observatory_investigate import MeasuredPoint, Panel, RecordRow, TimelineView

MAX_TRACKS = 12
MAX_MARKS_AND_GAPS = 256
# Protect the additional SVG titles and accessible names, not the exact tables.
MAX_VALUE_BITS = 1024
_INSTANCE = re.compile(r"[a-zA-Z][a-zA-Z0-9-]{0,47}")


@dataclass(frozen=True, slots=True)
class Axes:
    start_label: str
    end_label: str
    # Reserve room for a 10-glyph scientific label without squeezing the time axis.
    x0: int = 112
    x1: int = 712
    y0: int = 20
    y1: int = 118
    width: int = 740
    height: int = 160


@dataclass(frozen=True, slots=True)
class Mark:
    target: str
    x: float
    y: float
    label: str
    zero: bool = False


@dataclass(frozen=True, slots=True)
class Gap:
    x: float
    width: float


@dataclass(frozen=True, slots=True)
class Track:
    id: str
    marks: tuple[Mark, ...]
    gaps: tuple[Gap, ...]
    peak: int | float | None = None
    peak_label: str = ""


@dataclass(frozen=True, slots=True)
class TimelineGeometry:
    axes: Axes | None = None
    selected: tuple[Track | None, ...] = ()
    independent: tuple[Track | None, ...] = ()
    records: Track | None = None
    reason: str | None = None


def _label(instant: datetime) -> str:
    clock = instant.timetz().isoformat().removesuffix("+00:00")
    return f"{instant.day:02}/{instant.month:02}/{instant.year:04} {clock}Z"


def _x(axes: Axes, window: Window, instant: datetime) -> float:
    position = (instant - window.start) / (window.end - window.start)
    return axes.x0 + (axes.x1 - axes.x0) * position


def _gaps(axes: Axes, window: Window, panel: Panel) -> tuple[Gap, ...]:
    gaps = []
    for gap in panel.evidence.coverage.gaps:
        left = _x(axes, window, gap.start)
        right = _x(axes, window, gap.end)
        gaps.append(Gap(round(left, 5), round(right - left, 5)))
    return tuple(gaps)


def _point_marks(
    axes: Axes, window: Window, panel: Panel[MeasuredPoint], track_id: str, peak: int | float
) -> tuple[Mark, ...]:
    domain = Fraction(peak)
    result = []
    for index, row in enumerate(panel.rows or ()):
        value = row.value
        fraction = float(Fraction(value) / domain) if domain else 0.0
        x = round(_x(axes, window, row.observed_at), 5)
        y = round(axes.y1 - (axes.y1 - axes.y0) * fraction, 5)
        label = f"{_label(row.observed_at)}: {value} {panel.evidence.unit}"
        result.append(Mark(f"{track_id}-row-{index}", x, y, label, value == 0))
    return tuple(result)


def _observed(panel: Panel, window: Window) -> bool:
    return (
        panel.status == "observed"
        and panel.evidence.window == window
        and bool(panel.rows or panel.evidence.coverage.gaps)
    )


def _series_track(
    axes: Axes, window: Window, panel: Panel[MeasuredPoint], track_id: str
) -> Track | None:
    if not _observed(panel, window):
        return None
    gaps = _gaps(axes, window, panel)
    if not panel.rows:
        return Track(track_id, (), gaps)
    peak = max(row.value for row in panel.rows)
    text = str(peak)
    label = text if len(text) <= 9 else f"≈{Decimal(text):.2E}"
    return Track(track_id, _point_marks(axes, window, panel, track_id, peak), gaps, peak, label)


def _record_track(
    axes: Axes, window: Window, panel: Panel[RecordRow] | None, track_id: str
) -> Track | None:
    if panel is None or not _observed(panel, window):
        return None
    # All records share the categorical lane. Coincident records remain distinct anchors.
    y = (axes.y0 + axes.y1) / 2
    marks = tuple(
        Mark(
            f"{track_id}-row-{index}",
            round(_x(axes, window, row.observed_at), 5),
            y,
            f"{_label(row.observed_at)}: {row.kind}",
        )
        for index, row in enumerate(panel.rows or ())
    )
    return Track(track_id, marks, _gaps(axes, window, panel))


def _over_capacity(view: TimelineView, window: Window) -> bool:
    records = view.records
    if len(view.selected) + len(view.independent) + (records is not None) > MAX_TRACKS:
        return True
    series = tuple(p for p in (*view.selected, *view.independent) if _observed(p, window))
    tracks = (*series, records) if records is not None and _observed(records, window) else series
    if sum(len(p.rows or ()) + len(p.evidence.coverage.gaps) for p in tracks) > MAX_MARKS_AND_GAPS:
        return True
    return any(
        isinstance(row.value, int) and row.value.bit_length() > MAX_VALUE_BITS
        for panel in series
        for row in panel.rows or ()
    )


def build_timeline_geometry(
    view: TimelineView, *, instance_id: str = "ob-investigate"
) -> TimelineGeometry:
    """Return plot-only data; the caller still renders all exact rows from TimelineView.

    Use a distinct static instance_id for each repeated partial on the same page.
    Neither identifier keys nor source pins are used in IDs or labels.
    """
    if not _INSTANCE.fullmatch(instance_id):
        raise ValueError("expected a safe timeline instance ID")
    window = view.window
    if view.selection_kind != "selected_interval" or window is None or not window.half_open:
        return TimelineGeometry()
    if _over_capacity(view, window):
        return TimelineGeometry(
            reason="Timeline geometry capacity exceeded. All exact data remain below."
        )
    axes = Axes(_label(window.start), _label(window.end))
    selected = tuple(
        _series_track(axes, window, panel, f"{instance_id}-selected-{index}")
        for index, panel in enumerate(view.selected)
    )
    independent = tuple(
        _series_track(axes, window, panel, f"{instance_id}-independent-{index}")
        for index, panel in enumerate(view.independent)
    )
    records = _record_track(axes, window, view.records, f"{instance_id}-records")
    return TimelineGeometry(axes, selected, independent, records)
