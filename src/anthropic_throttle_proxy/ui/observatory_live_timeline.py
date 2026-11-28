"""Pure live-series geometry over normalized observatory-live-v1 history.

The sampler/ring belongs to the existing source. Each render takes a new snapshot;
retention here only limits that snapshot, never stitches across source generations.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from itertools import islice

RETAINED_POINTS = 360
MAX_TRACKS = 12
X0, X1 = 32, 632
Y0, Y1 = 18, 108
_STATES = frozenset({"measured", "unknown", "stale", "error", "unavailable", "held"})
_SCOPE = frozenset({"provider", "account", "model", "lane", "family", "meter", "window"})
_ID = re.compile(r"[a-zA-Z][a-zA-Z0-9-]{0,47}")
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


@dataclass(frozen=True, slots=True)
class LiveRow:
    id: str
    timestamp: str
    utc: datetime
    status: str
    value: str | None
    reason: str | None
    x: float
    y: float | None
    zero: bool


@dataclass(frozen=True, slots=True)
class LiveTrack:
    label: str
    unit: str
    source_key: str
    scope: tuple[tuple[str, str], ...]
    rows: tuple[LiveRow, ...]
    dropped: int
    low: str | None
    high: str | None
    plot_reason: str | None
    key: str = ""


@dataclass(frozen=True, slots=True)
class LiveTimeline:
    id: str
    source_key: str | None
    tracks: tuple[LiveTrack, ...] = ()
    start_label: str | None = None
    end_label: str | None = None
    reason: str | None = None
    left: int = X0
    right: int = X1
    top: int = Y0
    bottom: int = Y1


@dataclass(frozen=True, slots=True)
class _Point:
    epoch: Decimal
    utc: datetime
    status: str
    number: Decimal | None
    value: str | None
    reason: str | None


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("live history requires nonempty normalized text")
    return value


def _point(item: Mapping) -> _Point:
    ts = item.get("ts")
    if type(ts) not in (int, float):
        raise ValueError("live history requires numeric UTC epoch seconds")
    try:
        utc = datetime.fromtimestamp(ts, UTC)
    except (OSError, OverflowError, ValueError):
        raise ValueError("live history timestamp is out of range") from None
    status = _text(item.get("status"))
    if status not in _STATES:
        raise ValueError("unrecognized live observation state")
    reason = item.get("reason")
    if status != "measured" or reason is not None:
        reason = _text(reason)
    value = item.get("value")
    if status not in {"measured", "stale"} and value is not None:
        raise ValueError("unavailable live observations have no numeric value")
    if value is None and status != "measured":
        number = None
    elif isinstance(value, str) and _NUMBER.fullmatch(value):
        try:
            number = Decimal(value)
        except ArithmeticError:
            raise ValueError("invalid live decimal value") from None
    else:
        raise ValueError("live history values require exact decimal strings")
    return _Point(Decimal(str(ts)), utc, status, number, value, reason)


def _epoch_label(point: _Point) -> str:
    return (
        point.utc.strftime("%d/%m/%Y %H:%M:%S UTC")
        if not point.utc.microsecond
        else (point.utc.strftime("%d/%m/%Y %H:%M:%S.%f UTC"))
    )


def _coordinate(value: Decimal, low: Decimal, high: Decimal, start: int, end: int) -> float:
    if low == high:
        return (start + end) / 2  # Only one observed coordinate; not a second timestamp/value.
    with localcontext() as context:
        context.prec = 32
        fraction = (value - low) / (high - low)
        return round(start + (end - start) * float(fraction), 5)


def _extremes(points: tuple[_Point, ...]) -> tuple[Decimal, Decimal] | None:
    nums = [p.number for p in points if p.status == "measured" and p.number is not None]
    if not nums:
        return None
    return min(Decimal(0), min(nums)), max(Decimal(0), max(nums))


def _track(
    data: Mapping, points: tuple[_Point, ...], left: _Point | None, right: _Point | None, ident: str
) -> LiveTrack:
    label, unit, source = (_text(data.get(key)) for key in ("label", "unit", "source_key"))
    scope = data.get("scope")
    if not isinstance(scope, Mapping) or not scope.keys() <= _SCOPE:
        raise ValueError("unrecognized live scope dimension")
    dimensions = tuple(sorted((key, _text(value)) for key, value in scope.items()))
    limits = _extremes(points)
    plot_reason = None
    # Avoid unbounded decimal exponent arithmetic. Exact values remain in the table.
    if limits and any(not value.is_zero() and abs(value.adjusted()) > 4096 for value in limits):
        limits = None
        plot_reason = "A measured value exceeds chart scale capacity; exact values remain below."
    rows = []
    if left is not None and right is not None:
        for i, p in enumerate(points):
            number = p.number if p.status == "measured" else None
            x = _coordinate(p.epoch, left.epoch, right.epoch, X0, X1)
            y = None
            if limits and number is not None:
                n = Decimal(0) if number.is_zero() else number
                y = Y1 if limits[0] == limits[1] else _coordinate(n, *limits, Y1, Y0)
            rows.append(
                LiveRow(
                    f"{ident}-p{i}",
                    str(p.epoch),
                    p.utc,
                    p.status,
                    p.value,
                    p.reason,
                    x,
                    y,
                    number is not None and number.is_zero(),
                )
            )
    return LiveTrack(
        label,
        unit,
        source,
        dimensions,
        tuple(rows),
        len(data["points"]) - len(points),
        str(limits[0]) if limits else None,
        str(limits[1]) if limits else None,
        plot_reason,
        key=data["key"],
    )


def build_live_timeline(
    history: Sequence[Mapping],
    *,
    instance_id: str = "ob-live-timeline",
    source_key: str | None = None,
) -> LiveTimeline:
    """Project one v1 envelope's history. An exact source filter never falls back."""
    if not _ID.fullmatch(instance_id):
        raise ValueError("live timeline instance ID must be a safe static identifier")
    if source_key is not None:
        _text(source_key)
    matching = (
        series for series in history if source_key is None or series["source_key"] == source_key
    )
    selected = tuple(islice(matching, MAX_TRACKS + 1))
    if not selected:
        return LiveTimeline(
            instance_id, source_key, reason="No retained observations for this selection."
        )
    if len(selected) > MAX_TRACKS:
        return LiveTimeline(
            instance_id,
            source_key,
            reason="Timeline series capacity exceeded. Select a narrower source.",
        )
    retained = []
    seen = set()
    for series in selected:
        key = (_text(series.get("source_key")), _text(series.get("key")))
        if key in seen:
            raise ValueError("duplicate live series identity")
        seen.add(key)
        points = tuple(_point(raw) for raw in series["points"][-RETAINED_POINTS:])
        if any(a.epoch >= b.epoch for a, b in zip(points, points[1:], strict=False)):
            raise ValueError("retained live observations must increase strictly in UTC")
        retained.append((series, points))
    left = min((points[0] for _, points in retained if points), key=lambda p: p.epoch, default=None)
    right = max(
        (points[-1] for _, points in retained if points), key=lambda p: p.epoch, default=None
    )
    tracks = tuple(
        _track(series, points, left, right, f"{instance_id}-s{i}")
        for i, (series, points) in enumerate(retained)
    )
    return LiveTimeline(
        instance_id,
        source_key,
        tracks,
        _epoch_label(left) if left else None,
        _epoch_label(right) if right else None,
    )
