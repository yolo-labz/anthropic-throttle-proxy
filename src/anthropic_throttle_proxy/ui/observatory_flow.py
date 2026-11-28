"""Project one additive token class from a supplied source batch onto workspace lanes.

No producer reads, identity discovery, admission, or cross-batch joins. Source
amounts and workspace attribution are independently qualified.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Protocol

from ..usage_summary import ADDITIVE_CLASSES
from .observatory_evidence import (
    Evidence,
    Generation,
    Scope,
    SelectionRelation,
    Window,
    selection_relation,
)

type SourceKey = tuple[str, str, str]
type Relation = tuple[str | None, str | None, str | None]


class IdentityResolution(Protocol):
    """Frozen internal NW-N08/NW-N18 DTO; implemented by the supplied resolver."""

    namespace: str
    source_key: SourceKey
    provider: str
    account: str | None
    relation_namespace: str | None
    relation: Relation | None
    mapping_generation: Generation | None
    effective_window: Window | None
    match: Literal["unique", "ambiguous", "unmatched"]


@dataclass(frozen=True)
class MappingPin:
    """Independently bound relation namespace and generation, not the usage pin."""

    namespace: str
    generation: Generation


@dataclass(frozen=True)
class FlowObservation:
    """One disjoint observation of the batch measure (None is no measured amount).

    observation_id is a caller-supplied deduplication key within this batch,
    not a resolver key. source_key is independently supplied with the fact.
    Without observed_at, the observation is an aggregate over the batch's
    entire actual window; an observation is never split across mappings.
    """

    observation_id: str
    amount: int | None
    source_key: SourceKey | None = None
    identity: IdentityResolution | None = None
    observed_at: datetime | None = None


@dataclass(frozen=True)
class WorkspaceLane:
    workspace: str | None
    reason: str | None
    measured: int | None
    unknown_amounts: int


@dataclass(frozen=True)
class WorkspaceFlow:
    evidence: Evidence
    selection: SelectionRelation
    lanes: tuple[WorkspaceLane, ...] = ()
    reason: str | None = None

    @property
    def measured(self) -> int | None:
        return _known_sum(lane.measured for lane in self.lanes)

    @property
    def allocated(self) -> int | None:
        return _known_sum(lane.measured for lane in self.lanes if lane.workspace is not None)

    @property
    def unallocated(self) -> int | None:
        return _known_sum(lane.measured for lane in self.lanes if lane.workspace is None)

    @property
    def unknown_amounts(self) -> int:
        return sum(lane.unknown_amounts for lane in self.lanes)

    @property
    def complete_total(self) -> int | None:
        if self.evidence.coverage.state == "complete" and not self.unknown_amounts:
            return self.measured
        return None


def _known_sum(amounts: Iterable[int | None]) -> int | None:
    known = [amount for amount in amounts if amount is not None]
    return sum(known) if known else None


def _observation_time(observed_at: datetime | None, window: Window) -> datetime | None:
    if observed_at is None:
        return None
    if observed_at.utcoffset() is None:
        raise ValueError("observation time must have an explicit time zone")
    instant = observed_at.astimezone(UTC)
    if not window.start <= instant <= window.end or (window.half_open and instant == window.end):
        raise ValueError("point outside observation evidence")
    return instant


def _workspace(
    observation: FlowObservation,
    scope: Scope,
    window: Window,
    instant: datetime | None,
    mapping: MappingPin | None,
) -> tuple[str | None, str | None]:
    identity = observation.identity
    if identity is None:
        return None, "identity_unbound"
    filters = dict(scope.filters)
    provider, account = filters.get("provider"), filters.get("account")
    if not all((scope.identity_namespace, provider, account, identity.account)):
        return None, "account_scope_unbound"
    if (identity.provider, identity.account) != (provider, account):
        return None, "provider_account_scope_mismatch"
    # These filters aren't a binding in the separate N18 relation namespace.
    if "workspace" in filters or "pane" in filters:
        return None, "relation_scope_unbound"
    key = observation.source_key
    if key is None:
        return None, "source_key_unbound"
    if (
        len(key) != 3
        or not all(key)
        or identity.namespace != scope.identity_namespace
        or identity.source_key != key
    ):
        return None, "identity_scope_mismatch"
    if identity.match in ("ambiguous", "unmatched") and identity.relation is None:
        return None, identity.match
    if identity.match != "unique":
        return None, "contradictory_mapping_assertion"
    if identity.relation is None or not identity.relation[1]:
        return None, "workspace_unbound"
    if mapping is None or not identity.relation_namespace or identity.mapping_generation is None:
        return None, "mapping_coverage_unbound"
    if identity.relation_namespace != mapping.namespace:
        return None, "relation_namespace_mismatch"
    if identity.mapping_generation != mapping.generation:
        return None, "mapping_generation_mismatch"
    effective = identity.effective_window
    if effective is None:
        return None, "mapping_coverage_unbound"
    if not effective.half_open:
        return None, "invalid_effective_window"
    contained = (
        effective.start <= instant < effective.end
        if instant is not None
        else window.half_open and effective.start <= window.start < window.end <= effective.end
    )
    if not contained:
        return None, "mapping_window_not_contained"
    return identity.relation[1], None


def build_workspace_flow(
    evidence: Evidence,
    observations: Sequence[FlowObservation] | None,
    *,
    requested_scope: Scope | None = None,
    mapping: MappingPin | None = None,
) -> WorkspaceFlow:
    """Account for one already-normalized, disjoint batch under its actual Evidence.

    Callers bind the full supplied batch to the same source, scope, window, and
    class before invoking this function. No narrower scope is inferred; an
    independent source stays independent. Duplicate observation IDs, invalid
    amounts, and out-of-window points violate the batch contract (ValueError).
    """
    scope, window = evidence.scope, evidence.window
    requested = requested_scope if requested_scope is not None else scope
    selection = (
        selection_relation(evidence, requested)
        if requested is not None
        else SelectionRelation.UNSUPPORTED
    )
    if selection is SelectionRelation.UNSUPPORTED or window is None or scope is None:
        return WorkspaceFlow(evidence, selection, reason="source_or_scope_unavailable")
    if evidence.measure not in ADDITIVE_CLASSES or evidence.unit != "tokens":
        return WorkspaceFlow(evidence, selection, reason="unsupported_measure_or_unit")
    if not observations:
        return WorkspaceFlow(evidence, selection, reason="no_supplied_observations")

    seen = set()
    grouped = defaultdict(list)
    for observation in observations:
        key = observation.observation_id
        if not key:
            raise ValueError("missing observation ID")
        if key in seen:
            raise ValueError("duplicate observation ID")
        seen.add(key)
        amount = observation.amount
        if amount is not None and (type(amount) is not int or amount < 0):
            raise ValueError("expected a nonnegative integer token amount")
        instant = _observation_time(observation.observed_at, window)
        lane = _workspace(observation, scope, window, instant, mapping)
        grouped[lane].append(amount)

    lanes = tuple(
        WorkspaceLane(workspace, reason, _known_sum(values), values.count(None))
        for (workspace, reason), values in sorted(
            grouped.items(), key=lambda item: (item[0][0] is None, item[0][0] or item[0][1])
        )
    )
    return WorkspaceFlow(evidence, selection, lanes)
