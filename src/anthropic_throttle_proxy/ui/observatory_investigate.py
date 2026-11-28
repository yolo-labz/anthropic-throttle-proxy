"""Pure projection of the frozen internal timeline DTO; never admits or loads data."""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal, Never

from .observatory_evidence import (
    Evidence,
    Scope,
    SelectionRelation,
    SourceRef,
    Window,
    selection_relation,
)

_SHA256 = re.compile(r"[0-9a-f]{64}")
_CODE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,95}")
_MEASURED_COVERAGE = {"complete", "partial", "sampled"}

type Status = Literal["observed", "missing", "unknown", "rejected"]


def _utc(instant: datetime) -> datetime:
    if instant.utcoffset() is None:
        raise ValueError("timeline observations require explicit time zones")
    return instant.astimezone(UTC)


def _opaque(value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("timeline reference requires a supplied opaque key")


@dataclass(frozen=True, slots=True)
class SummarySelectionRef:
    loaded_sha256: str
    kind: Literal["w17_summary"] = field(default="w17_summary", init=False)

    def __post_init__(self) -> None:
        if not _SHA256.fullmatch(self.loaded_sha256):
            raise ValueError("expected an exact W17 loaded-byte SHA-256")


@dataclass(frozen=True, slots=True)
class IntervalSelectionRef:
    key: str = field(repr=False)
    window: Window
    scope: Scope
    kind: Literal["selected_interval"] = field(default="selected_interval", init=False)

    def __post_init__(self) -> None:
        _opaque(self.key)
        if not self.window.half_open:
            raise ValueError("timeline selection requires explicit half-open UTC edges")


type SelectionRef = SummarySelectionRef | IntervalSelectionRef


@dataclass(frozen=True, slots=True)
class Reason:
    code: str
    message: str


@dataclass(frozen=True, slots=True)
class ConsumerResult[T]:
    status: Status
    value: T | None
    evidence: Evidence
    reason: Reason | None


@dataclass(frozen=True, slots=True)
class MeasuredPoint:
    observed_at: datetime
    value: int | float

    def __post_init__(self) -> None:
        object.__setattr__(self, "observed_at", _utc(self.observed_at))
        if type(self.value) not in (int, float) or self.value < 0:
            raise ValueError("timeline points require nonnegative numeric measurements")
        if isinstance(self.value, float) and not math.isfinite(self.value):
            raise ValueError("timeline points require finite measurements")


@dataclass(frozen=True, slots=True)
class MeasuredSeries:
    selection_ref: IntervalSelectionRef
    points: tuple[MeasuredPoint, ...]
    evidence: Evidence


@dataclass(frozen=True, slots=True)
class ExactRecordRef:
    source: SourceRef
    namespace: str
    record_kind: str
    key: str = field(repr=False)

    def __post_init__(self) -> None:
        _opaque(self.namespace)
        _opaque(self.key)
        if not _CODE.fullmatch(self.record_kind):
            raise ValueError("exact records require a safe kind code")


@dataclass(frozen=True, slots=True)
class ExactRecord:
    ref: ExactRecordRef
    observed_at: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "observed_at", _utc(self.observed_at))


@dataclass(frozen=True, slots=True)
class ExactRecordSubset:
    selection_ref: IntervalSelectionRef
    records: tuple[ExactRecord, ...]
    evidence: Evidence


@dataclass(frozen=True, slots=True)
class TimelineInput:
    selection_ref: SelectionRef
    series: tuple[ConsumerResult[MeasuredSeries], ...] = ()
    exact_records: ConsumerResult[ExactRecordSubset] | None = None


@dataclass(frozen=True, slots=True)
class RecordRow:
    observed_at: datetime
    kind: str


@dataclass(frozen=True, slots=True)
class Panel[T]:
    status: Status
    evidence: Evidence
    rows: tuple[T, ...] | None = None
    reason: Reason | None = None


@dataclass(frozen=True, slots=True)
class TimelineView:
    selection_kind: Literal["w17_summary", "selected_interval"]
    window: Window | None = None
    selected: tuple[Panel[MeasuredPoint], ...] = ()
    independent: tuple[Panel[MeasuredPoint], ...] = ()
    unavailable: tuple[Panel[MeasuredPoint], ...] = ()
    records: Panel[RecordRow] | None = None


def _refused(evidence: Evidence, code: str, message: str) -> Panel[Never]:
    return Panel("rejected", evidence, reason=Reason(code, message))


def _check_result[T](result: ConsumerResult[T]) -> Panel[Never] | None:
    if result.status == "observed" and result.value is not None and result.reason is None:
        return None
    if (
        result.status in {"missing", "unknown", "rejected"}
        and result.value is None
        and result.reason is not None
        and _CODE.fullmatch(result.reason.code)
        and result.reason.message.strip()
    ):
        return Panel(result.status, result.evidence, reason=result.reason)
    return _refused(result.evidence, "invalid_result", "Incompatible timeline result.")


def _check_binding(
    selection: IntervalSelectionRef,
    supplied: IntervalSelectionRef,
    outer: Evidence,
    evidence: Evidence,
) -> Panel[Never] | None:
    if selection != supplied or outer != evidence or evidence.window != selection.window:
        return _refused(outer, "selection_mismatch", "Selection or UTC window does not match.")
    if evidence.coverage.state == "unknown" or None in (
        evidence.source,
        evidence.scope,
        evidence.measure,
        evidence.unit,
    ):
        reason = Reason("unresolved_evidence", "Source, scope, units or coverage are unresolved.")
        return Panel("unknown", evidence, reason=reason)
    if evidence.coverage.state not in _MEASURED_COVERAGE:
        return _refused(evidence, "unusable_coverage", "No usable measured evidence was supplied.")
    return None


def _within(window: Window, evidence: Evidence, instant: datetime) -> bool:
    return window.start <= instant < window.end and not any(
        gap.start <= instant < gap.end for gap in evidence.coverage.gaps
    )


def _series(
    selection: IntervalSelectionRef, result: ConsumerResult[MeasuredSeries]
) -> tuple[SelectionRelation, Panel[MeasuredPoint]]:
    evidence = result.evidence
    relation = selection_relation(evidence, selection.scope)
    issue = _check_result(result)
    if issue is not None:
        return relation, issue
    value = result.value
    if not isinstance(value, MeasuredSeries):
        return relation, _refused(evidence, "invalid_series", "Expected a measured series.")
    issue = _check_binding(selection, value.selection_ref, evidence, value.evidence)
    if issue is not None:
        return SelectionRelation.UNSUPPORTED, issue
    if relation == SelectionRelation.UNSUPPORTED:
        return relation, _refused(evidence, "scope_mismatch", "Series scope does not match.")
    instants = {point.observed_at for point in value.points}
    if len(instants) != len(value.points) or any(
        not _within(selection.window, evidence, instant) for instant in instants
    ):
        return relation, _refused(
            evidence, "invalid_points", "Duplicate, out-of-window or gap observations were refused."
        )
    return relation, Panel(
        "observed", evidence, tuple(sorted(value.points, key=lambda point: point.observed_at))
    )


def _records(
    selection: IntervalSelectionRef, result: ConsumerResult[ExactRecordSubset]
) -> Panel[RecordRow]:
    issue = _check_result(result)
    if issue is not None:
        return issue
    value = result.value
    evidence = result.evidence
    if not isinstance(value, ExactRecordSubset):
        return _refused(evidence, "invalid_records", "Expected an exact record subset.")
    issue = _check_binding(selection, value.selection_ref, evidence, value.evidence)
    if issue is not None:
        return issue
    if selection_relation(evidence, selection.scope) != SelectionRelation.MATCHED:
        return _refused(evidence, "record_scope_mismatch", "Exact record scope does not match.")
    namespace = selection.scope.identity_namespace
    if namespace is None:
        reason = Reason("record_namespace_unknown", "The exact record namespace is unresolved.")
        return Panel("unknown", evidence, reason=reason)
    refs = {record.ref for record in value.records}
    if len(refs) != len(value.records) or any(
        record.ref.source != evidence.source
        or record.ref.namespace != namespace
        or not _within(selection.window, evidence, record.observed_at)
        for record in value.records
    ):
        return _refused(
            evidence, "records_mismatch", "The supplied exact record subset was refused."
        )
    rows = tuple(
        RecordRow(record.observed_at, record.ref.record_kind)
        for record in sorted(value.records, key=lambda row: (row.observed_at, row.ref.record_kind))
    )
    return Panel("observed", evidence, rows)


def _series_key(
    evidence: Evidence,
) -> tuple[SourceRef | None, Scope | None, str | None, str | None]:
    return evidence.source, evidence.scope, evidence.measure, evidence.unit


def build_investigate(timeline: TimelineInput) -> TimelineView:
    """Project supplied values only. Pass the view as ‘investigate’ to the partial."""
    selection = timeline.selection_ref
    if isinstance(selection, SummarySelectionRef):
        return TimelineView(selection.kind)

    selected = []
    independent = []
    unavailable = []
    panels = tuple(_series(selection, result) for result in timeline.series)
    counts = Counter(
        _series_key(panel.evidence) for _, panel in panels if panel.status == "observed"
    )
    for relation, panel in panels:
        if panel.status == "observed" and counts[_series_key(panel.evidence)] > 1:
            panel = _refused(
                panel.evidence, "duplicate_series", "Multiple series share one identity."
            )
        if relation == SelectionRelation.INDEPENDENT_GLOBAL:
            independent.append(panel)
        elif relation == SelectionRelation.MATCHED:
            selected.append(panel)
        else:
            unavailable.append(panel)
    records = (
        None if timeline.exact_records is None else _records(selection, timeline.exact_records)
    )
    return TimelineView(
        selection.kind,
        selection.window,
        tuple(selected),
        tuple(independent),
        tuple(unavailable),
        records,
    )
