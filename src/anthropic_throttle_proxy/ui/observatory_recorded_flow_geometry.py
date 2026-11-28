"""Render the retained W17 source, not an account/workspace or causal flow."""

import re
import sys
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256

from .. import usage_summary as us

_MEASURES = {
    "tokens": "Accounted tokens",
    "requests": "Recorded calls",
    "fresh_input": "Fresh input tokens",
    "cache_write": "Cache write tokens",
    "cache_read": "Cache read tokens",
    "output": "Output tokens",
    "reasoning": "Reasoning tokens · within output",
}
_ROLES = {"turn": "Model turns", "compaction": "Compaction"}
_FILTERS = ("provider", "model", "role")
_MAX_MODELS = 36
_MAX_PROVIDERS = 24
_RES = 10_000
_SCALE = 180 * _RES
_GAP = 20 * _RES
_X = (12, 246, 478)
_BAR = 10
_WIDTH = 630
# W17's JSON loader already uses Python's integer text limit. Checking the sum
# too keeps the partial renderable when aggregation grows the decimal length.
_MAX_AMOUNT = 10 ** (sys.get_int_max_str_digits() or 4300) - 1

type Dimensions = tuple[str, str, str]
type Key = tuple[str, ...]


@dataclass(frozen=True)
class Cell:
    amount: int | None
    unknown: int


@dataclass(frozen=True)
class RecordedRow:
    key: Dimensions
    cell: Cell
    number: int | None = None
    pane: str | None = None

    @property
    def role_label(self) -> str:
        return _ROLES[self.key[2]]


@dataclass(frozen=True)
class Node:
    id: str
    stage: int
    label: str
    name: str
    cell: Cell
    x: int
    y: str
    text_y: str
    svg_height: str
    height: int


@dataclass(frozen=True)
class Link:
    id: str
    stage: int
    source: str
    target: str
    name: str
    cell: Cell
    height: int
    path: str | None


@dataclass(frozen=True)
class Layout:
    nodes: tuple[Node, ...]
    links: tuple[Link, ...]
    width: int
    height: int
    scale_height: int = _SCALE


@dataclass(frozen=True)
class RecordedFlow:
    reason: str | None
    digest: str | None = None
    window: tuple[datetime, datetime] | None = None
    selection: Mapping[str, str] | None = None
    measure_label: str | None = None
    unit: str | None = None
    files_skipped: int = 0
    rejected_rows: int = 0
    total: Cell = Cell(None, 0)
    groups: tuple[RecordedRow, ...] = ()
    source_rows: tuple[RecordedRow, ...] = ()
    graph: Layout | None = None

    @property
    def lower_bound(self) -> bool:
        return self.total.amount is not None and bool(
            self.total.unknown or self.files_skipped or self.rejected_rows
        )


def _combine(cells: Iterable[Cell]) -> Cell:
    amount, unknown = None, 0
    for cell in cells:
        if cell.amount is not None:
            amount = (amount or 0) + cell.amount
        unknown += cell.unknown
    return Cell(amount, unknown)


def _row_cell(row: us.Row, measure: str) -> Cell:
    keys = us.ADDITIVE_CLASSES if measure == "tokens" else (measure,)
    values = [row.value(key) for key in keys]
    known = [value for value in values if value is not None]
    return Cell(sum(known) if known else None, len(values) - len(known))


def _id(digest: str, *parts: str) -> str:
    seed = "\0".join((digest, *parts)).encode()
    return "ob-recorded-flow-" + sha256(seed).hexdigest()


def _coord(ticks: int) -> str:
    whole, frac = divmod(ticks, _RES)
    return f"{whole}.{frac:04d}" if frac else str(whole)


def _node_keys(key: Dimensions) -> tuple[Key, Key, Key]:
    provider, model, role = key
    return ("provider", provider), ("model", provider, model), ("role", role)


def _band(x1: int, x2: int, y1: int, y2: int, height: int) -> str:
    a, b, c, d = map(_coord, (y1, y2, y1 + height, y2 + height))
    mid = (x1 + x2) // 2
    return f"M {x1} {a} C {mid} {a} {mid} {b} {x2} {b} L {x2} {d} C {mid} {d} {mid} {c} {x1} {c} Z"


def _partitions(groups: tuple[RecordedRow, ...], total: int):
    """Quantize only leaf widths, then reuse them at every endpoint and stage."""
    amounts: dict[Key, list[Cell]] = defaultdict(list)
    heights: dict[Key, int] = defaultdict(int)
    incoming: dict[tuple[Key, Key], list[Cell]] = defaultdict(list)
    widths: dict[tuple[Key, Key], int] = defaultdict(int)
    edge = cumulative = 0
    for group in groups:
        cumulative += group.cell.amount or 0
        end = (cumulative * _SCALE + total // 2) // total
        height = end - edge
        edge = end
        keys = _node_keys(group.key)
        for key in keys:
            amounts[key].append(group.cell)
            heights[key] += height
        for pair in zip(keys, keys[1:], strict=False):
            incoming[pair].append(group.cell)
            widths[pair] += height
    return amounts, heights, incoming, widths


def _layout(groups: tuple[RecordedRow, ...], total: int, digest: str) -> Layout:
    amounts, heights, incoming, widths = _partitions(groups, total)
    nodes, starts = {}, {}
    largest = 0
    for stage, kind in enumerate(("provider", "model", "role")):
        y = _GAP
        for key in sorted(key for key in amounts if key[0] == kind):
            starts[key] = y
            label = _ROLES[key[1]] if kind == "role" else key[-1]
            name = f"{key[1]} / {label}" if kind == "model" else label
            height = heights[key]
            nodes[key] = Node(
                _id(digest, *key),
                stage,
                label,
                name,
                _combine(amounts[key]),
                _X[stage],
                _coord(y),
                _coord(y - 4 * _RES),
                _coord(height),
                height,
            )
            y += height + _GAP
        largest = max(largest, y)
    outgoing, entering = starts.copy(), starts.copy()
    links = []
    for left, right in sorted(incoming, key=lambda pair: (nodes[pair[0]].stage, pair)):
        cells = incoming[left, right]
        a, b = nodes[left], nodes[right]
        height = widths[left, right]
        path = _band(a.x + _BAR, b.x, outgoing[left], entering[right], height) if height else None
        links.append(
            Link(
                _id(digest, "edge", *left, *right),
                a.stage,
                a.id,
                b.id,
                f"{a.name} → {b.name}",
                _combine(cells),
                height,
                path,
            )
        )
        outgoing[left] += height
        entering[right] += height
    return Layout(tuple(nodes.values()), tuple(links), _WIDTH, largest // _RES)


def build_recorded_flow(summary: us.Summary | None, selection: Mapping[str, str]) -> RecordedFlow:
    """Project the exact already-loaded Summary and W17's validated selected mapping.

    No read, current-clock lookup, cache, scope inference or effect. Caller must
    retain the same Summary object used by build_view, not re-open its path.
    """
    if summary is None or not re.fullmatch(r"[0-9a-f]{64}", summary.loaded_sha256 or ""):
        return RecordedFlow("unbound_source")
    digest = summary.loaded_sha256
    if (
        selection.keys() != {*_FILTERS, "measure"}
        or selection["measure"] not in _MEASURES
        or selection["role"] not in {"", *us.ROLES}
    ):
        return RecordedFlow("unsupported_selection", digest=digest)
    measure = selection["measure"]
    metadata = dict(
        digest=digest,
        window=(summary.window_start.astimezone(UTC), summary.window_end.astimezone(UTC)),
        selection=dict(selection),
        measure_label=_MEASURES[measure],
        unit="recorded calls" if measure == "requests" else "tokens",
        files_skipped=summary.files_skipped,
        rejected_rows=summary.rejected_rows,
    )
    if len(summary.rows) > us.MAX_ROWS:
        return RecordedFlow("source_capacity", **metadata)
    rows = tuple(
        RecordedRow((row.provider, row.model, row.role), _row_cell(row, measure), i, row.pane)
        for i, row in enumerate(summary.rows, start=1)
        if all(not selection[k] or getattr(row, k) == selection[k] for k in _FILTERS)
    )
    buckets = defaultdict(list)
    for row in rows:
        buckets[row.key].append(row.cell)
    groups = tuple(RecordedRow(key, _combine(cells)) for key, cells in sorted(buckets.items()))
    total = _combine(row.cell for row in groups)
    if any(
        n > _MAX_AMOUNT for n in (total.amount or 0, summary.files_skipped, summary.rejected_rows)
    ):
        return RecordedFlow("amount_capacity", **metadata)
    reason, graph = None, None
    if not rows:
        reason = "no_selected_rows"
    elif total.amount is None:
        reason = "unknown_amounts"
    elif total.amount == 0:
        reason = "measured_zero"
    elif len({g.key[0] for g in groups}) > _MAX_PROVIDERS or (
        len({g.key[:2] for g in groups}) > _MAX_MODELS
    ):
        # ponytail: real 6/13 fits; dense scopes keep every exact row and can use W17 filters.
        reason = "geometry_capacity"
    else:
        graph = _layout(groups, total.amount, digest)
    return RecordedFlow(
        reason, total=total, groups=groups, source_rows=rows, graph=graph, **metadata
    )
