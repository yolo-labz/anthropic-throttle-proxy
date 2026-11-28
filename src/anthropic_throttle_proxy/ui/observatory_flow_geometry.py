"""Render one WorkspaceFlow batch: a shared source, with no inferred joins."""

from dataclasses import dataclass
from hashlib import sha256
from typing import Literal

from ..usage_summary import ADDITIVE_CLASSES
from .observatory_evidence import SelectionRelation
from .observatory_flow import WorkspaceFlow, WorkspaceLane

MAX_LANES = 12
_MAX_LABEL_CHARS = 256
_MAX_INLINE_COUNT = 10**1000 - 1  # Bound decimal output without converting token counts.
_UNIT = 10_000  # Fixed-point SVG coordinates, never floats converted from token counts.
_SOURCE_HEIGHT = 96
_MARGIN = 12
_GAP = 12


@dataclass(frozen=True)
class FlowMark:
    id: str
    lane: WorkspaceLane
    state: Literal["drawn", "zero", "unknown", "below_resolution"]
    path: str | None = None
    destination_y: str | None = None


@dataclass(frozen=True)
class FlowGeometry:
    measure: str | None = None
    lanes: tuple[FlowMark, ...] = ()
    source_height: int | None = None
    height: int | None = None
    reason: str | None = None


def _coordinate(ticks: int) -> str:
    whole, fraction = divmod(ticks, _UNIT)
    return f"{whole}.{fraction:04d}" if fraction else str(whole)


def _ribbon(start: int, end: int, offset: int) -> str:
    top, bottom = _coordinate(start), _coordinate(end)
    dest_top, dest_bottom = _coordinate(start + offset), _coordinate(end + offset)
    # Corresponding control points keep the same thickness through the curve.
    return (
        f"M 28 {top} C 122 {top} 238 {dest_top} 332 {dest_top} "
        f"L 332 {dest_bottom} C 238 {dest_bottom} 122 {bottom} 28 {bottom} Z"
    )


def _lane_ids(lanes: tuple[WorkspaceLane, ...]) -> tuple[str, ...]:
    ids = []
    for lane in lanes:
        kind = "workspace" if lane.workspace is not None else "unallocated"
        label = lane.workspace if lane.workspace is not None else (lane.reason or "")
        digest = sha256(f"{kind}:{label}".encode()).hexdigest()
        ids.append(f"ob-flow-lane-{digest}")
    return tuple(ids)


def build_flow_geometry(flow: WorkspaceFlow) -> FlowGeometry:
    """Project the exact supplied lanes without allocating or regrouping anything.

    Round cumulative shares rather than independent widths so drawn ribbons
    fill the source scale exactly. A positive amount below coordinate
    resolution remains an inspectable exact row, never a minimum-width band.
    """
    evidence = flow.evidence
    if (
        evidence.source is None
        or evidence.window is None
        or evidence.scope is None
        or evidence.coverage.state in {"missing", "rejected"}
        or flow.selection is SelectionRelation.UNSUPPORTED
        or evidence.measure not in ADDITIVE_CLASSES
        or evidence.unit != "tokens"
    ):
        return FlowGeometry(reason="incompatible_source")
    measure = evidence.measure
    if not flow.lanes:
        return FlowGeometry(measure, reason="no_lanes")
    total = flow.measured
    if (total is not None and total > _MAX_INLINE_COUNT) or (
        flow.unknown_amounts > _MAX_INLINE_COUNT
    ):
        return FlowGeometry(measure, reason="amount_capacity")
    # ponytail: don't paginate a plot or silently coalesce additional lanes.
    if len(flow.lanes) > MAX_LANES:
        return FlowGeometry(measure, reason="lane_capacity")
    if any(
        max(len(lane.workspace or ""), len(lane.reason or "")) > _MAX_LABEL_CHARS
        for lane in flow.lanes
    ):
        return FlowGeometry(measure, reason="label_capacity")
    ids = _lane_ids(flow.lanes)
    if len(set(ids)) != len(ids) or any(
        (lane.measured is not None and lane.measured < 0) or lane.unknown_amounts < 0
        for lane in flow.lanes
    ):
        return FlowGeometry(measure, reason="invalid_lanes")

    marks = []
    cumulative = drawn = 0
    edge = _MARGIN * _UNIT
    for mark_id, lane in zip(ids, flow.lanes, strict=True):
        amount = lane.measured
        if amount is None:
            marks.append(FlowMark(mark_id, lane, "unknown"))
        elif amount == 0:
            marks.append(FlowMark(mark_id, lane, "zero"))
        elif total:
            cumulative += amount
            next_edge = (
                _MARGIN * _UNIT + (cumulative * _SOURCE_HEIGHT * _UNIT + total // 2) // total
            )
            if next_edge == edge:
                marks.append(FlowMark(mark_id, lane, "below_resolution"))
            else:
                offset = drawn * _GAP * _UNIT
                path = _ribbon(edge, next_edge, offset)
                center = _coordinate((edge + next_edge) // 2 + offset)
                marks.append(FlowMark(mark_id, lane, "drawn", path, center))
                drawn += 1
            edge = next_edge
    if not drawn:
        reason = "unknown_amounts_only" if total is None else "all_measured_zero"
        return FlowGeometry(measure, tuple(marks), reason=reason)
    height = _SOURCE_HEIGHT + (drawn - 1) * _GAP + 2 * _MARGIN
    return FlowGeometry(measure, tuple(marks), _SOURCE_HEIGHT, height)
