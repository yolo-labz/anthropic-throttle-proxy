"""Pure projection of the frozen, supplied physical-attempt event variant.

The caller binds admission, the selected interval key and the namespace of
all opaque keys. This module checks compatibility, not admission. It cannot
read, reconstruct or reissue a request.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Literal, Protocol

from .observatory_evidence import (
    Coverage,
    Evidence,
    Generation,
    Scope,
    SourceRef,
    Window,
)
from .observatory_investigate import ConsumerResult as ConsumerResult
from .observatory_investigate import Reason as Reason

PhysicalAttemptKey = tuple[str, Literal["physical_attempt"], str]
AttemptOutcome = Literal["succeeded", "failed", "cancelled"] | None
Status = Literal["observed", "missing", "unknown", "rejected"]
RetryState = Literal["not_supplied", "parent_supplied", "parent_unresolved"]
_OBSERVED_COVERAGE = ("complete", "partial", "sampled")


class IntervalSelectionRef(Protocol):
    """Read-only shape of N17's supplied interval, not a second selection DTO."""

    @property
    def kind(self) -> Literal["selected_interval"]: ...
    @property
    def key(self) -> str: ...
    @property
    def window(self) -> Window: ...
    @property
    def scope(self) -> Scope: ...


@dataclass(frozen=True, slots=True)
class PhysicalAttemptEvent:
    kind: Literal["physical_attempt"]
    event_id: str
    at: datetime
    tie_key: str
    logical_work_id: str | None
    gateway_request_id: str | None
    attempt_id: PhysicalAttemptKey
    retry_parent_id: PhysicalAttemptKey | None
    outcome: AttemptOutcome


@dataclass(frozen=True, slots=True)
class ReplayRow:
    at: datetime
    outcome: AttemptOutcome
    retry: RetryState


@dataclass(frozen=True, slots=True)
class ReplayView:
    status: Status
    coverage: Coverage | None = None
    rows: tuple[ReplayRow, ...] = ()
    reason: Reason | None = None


def _key(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _attempt_key(value: object) -> bool:
    return (
        isinstance(value, tuple)
        and len(value) == 3
        and _key(value[0])
        and value[1] == "physical_attempt"
        and _key(value[2])
    )


def _reject(code: str, message: str) -> ReplayView:
    return ReplayView("rejected", reason=Reason(code, message))


def _unknown(code: str, message: str) -> ReplayView:
    return ReplayView("unknown", reason=Reason(code, message))


def _bound_coverage(selection: IntervalSelectionRef, evidence: Evidence) -> bool:
    return (
        isinstance(evidence.source, SourceRef)
        and isinstance(evidence.source.generation, Generation)
        and isinstance(evidence.scope, Scope)
        and evidence.scope.identity_namespace is not None
        and evidence.window == selection.window
        and evidence.scope == selection.scope
        and _key(evidence.measure)
        and _key(evidence.unit)
    )


def build_replay(
    selection: IntervalSelectionRef,
    supplied: ConsumerResult[tuple[PhysicalAttemptEvent, ...]],
) -> ReplayView:
    """Validate a single scoped envelope and return only display-safe rows."""
    if (
        getattr(selection, "kind", None) != "selected_interval"
        or not _key(getattr(selection, "key", None))
        or not isinstance(getattr(selection, "window", None), Window)
        or not selection.window.half_open
        or not isinstance(getattr(selection, "scope", None), Scope)
    ):
        return _reject("event_selection_invalid", "Replay requires a supplied half-open interval.")

    if not isinstance(supplied, ConsumerResult):
        return _reject("event_result_invalid", "Expected a typed event result.")
    evidence = supplied.evidence
    if not isinstance(evidence, Evidence) or not isinstance(evidence.coverage, Coverage):
        return _unknown("event_provenance_unbound", "No event evidence is bound to the selection.")
    if supplied.status in ("missing", "unknown", "rejected"):
        reason = supplied.reason
        if (
            supplied.value is not None
            or not isinstance(reason, Reason)
            or not _key(reason.code)
            or not _key(reason.message)
        ):
            return _reject("event_result_invalid", "An unavailable result cannot contain events.")
        coverage = evidence.coverage if _bound_coverage(selection, evidence) else None
        return ReplayView(supplied.status, coverage, reason=reason)
    if supplied.status != "observed" or supplied.reason is not None:
        return _reject(
            "event_result_invalid", "Expected an observed event result without a reason."
        )
    if not isinstance(supplied.value, tuple):
        return _reject(
            "gateway_summary_not_event_input", "Expected a tuple of typed attempt events."
        )
    if evidence.window is not None and evidence.window != selection.window:
        return _reject(
            "event_window_or_parent_scope_mismatch", "Event and selected windows differ."
        )
    if evidence.scope is not None and evidence.scope != selection.scope:
        return _reject("event_window_or_parent_scope_mismatch", "Event and selected scopes differ.")
    if not _bound_coverage(selection, evidence):
        return _unknown(
            "event_provenance_unbound",
            "Replay needs an exact source, generation and scoped window.",
        )
    coverage = evidence.coverage
    if coverage.state not in _OBSERVED_COVERAGE:
        return _reject("event_coverage_unavailable", "Unavailable coverage cannot carry events.")
    # A rejected row cannot invalidate independent, already-bound gap evidence.
    return replace(_ordered_rows(supplied.value, selection.window, coverage), coverage=coverage)


def _ordered_rows(
    events: tuple[PhysicalAttemptEvent, ...], window: Window, coverage: Coverage
) -> ReplayView:
    ordered: dict[tuple[datetime, str], PhysicalAttemptEvent] = {}
    event_ids: set[str] = set()
    attempts: set[PhysicalAttemptKey] = set()
    gap_starts = tuple(gap.start for gap in coverage.gaps)
    for event in events:
        if not isinstance(event, PhysicalAttemptEvent) or event.kind != "physical_attempt":
            return _reject("gateway_summary_not_event_input", "Expected a typed physical attempt.")
        attempt, parent = event.attempt_id, event.retry_parent_id
        if attempt is None or (
            isinstance(attempt, tuple)
            and len(attempt) == 3
            and attempt[1] == "physical_attempt"
            and any(part is None or part == "" for part in (attempt[0], attempt[2]))
        ):
            return _unknown(
                "required_attempt_identity_unavailable",
                "No source-qualified attempt ID was supplied.",
            )
        if not _attempt_key(attempt):
            return _reject("event_attempt_invalid", "Invalid physical-attempt key.")
        if not _key(event.event_id) or not _key(event.tie_key):
            return _unknown(
                "event_provenance_unbound", "Event identity or order key is unavailable."
            )
        if (
            not isinstance(event.at, datetime)
            or event.at.utcoffset() is None
            or any(
                key is not None and not _key(key)
                for key in (event.logical_work_id, event.gateway_request_id)
            )
            or event.outcome not in (None, "succeeded", "failed", "cancelled")
        ):
            return _reject(
                "event_fields_invalid", "Invalid event timestamp, optional ID or outcome."
            )
        if parent is not None and (
            not _attempt_key(parent) or parent[0] != attempt[0] or parent == attempt
        ):
            return _reject(
                "event_window_or_parent_scope_mismatch", "Incompatible retry parent key."
            )
        try:
            at = event.at.astimezone(UTC)
        except (OverflowError, ValueError):
            return _reject("event_fields_invalid", "Invalid event timestamp.")
        if not window.start <= at < window.end:
            return _reject(
                "event_window_or_parent_scope_mismatch", "Event is outside the UTC window."
            )
        gap_index = bisect_right(gap_starts, at) - 1
        if gap_index >= 0 and at < coverage.gaps[gap_index].end:
            return _reject("event_inside_gap", "A supplied event overlaps a declared coverage gap.")
        order_key = (at, event.tie_key)
        if order_key in ordered:
            return _reject(
                "event_order_collision", "Two supplied events share an instant and tie key."
            )
        if event.event_id in event_ids or attempt in attempts:
            return _reject(
                "event_identity_collision", "Two supplied rows share an event or attempt ID."
            )
        ordered[order_key] = event
        event_ids.add(event.event_id)
        attempts.add(attempt)

    rows = []
    for (at, _), event in sorted(ordered.items()):
        parent = event.retry_parent_id
        retry: RetryState = (
            "not_supplied"
            if parent is None
            else "parent_supplied"
            if parent in attempts
            else "parent_unresolved"
        )
        rows.append(ReplayRow(at, event.outcome, retry))
    return ReplayView("observed", rows=tuple(rows))
