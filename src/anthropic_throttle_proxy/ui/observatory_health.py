"""Read-model adapter for independent, owner-admitted operational evidence.

This module does not probe, admit sources, infer provider scope or read a clock.
Bind an assertion to the actual proposition and scope it tests. A gateway
health response can prove reachability of that gateway, not provider auth,
eligibility or completed inference. The dashboard TPS gauge measures accounted
output in its process ring; it is not an inference or temporal coverage source.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from .observatory_freshness import Freshness, classify_freshness


class HealthSignal(StrEnum):
    CONFIGURATION = "configuration"
    CONNECTIVITY = "connectivity"
    AUTHENTICATION = "authentication"
    ACTIVITY = "observed_activity"
    ROUTING_ELIGIBILITY = "routing_eligibility"
    SUCCESSFUL_INFERENCE = "successful_inference"


@dataclass(frozen=True, slots=True)
class HealthEvidence:
    """One explicit yes/no assertion with an admitted, safe-to-display reference.

    Times are Unix UTC seconds. Use None for unavailable clocks, not the time
    of a render or collector read. Scope names the exact subject and check (as
    needed, e.g. gateway or provider/account/model/route); no implicit rollup.
    An absent event is not a negative assertion without a coverage contract.
    """

    signal: HealthSignal
    value: bool
    source_ref: str
    scope: str
    observed_at: float | None
    published_at: float | None
    generation: str | None = None


@dataclass(frozen=True, slots=True)
class HealthReading:
    evidence: HealthEvidence | None
    freshness: Freshness
    reason: str

    @property
    def current(self) -> bool | None:
        """Fresh evidence can assert either value; stale evidence is historical only."""
        if self.evidence is None or self.freshness.state != "fresh":
            return None
        return self.evidence.value


def assess_operational_health(
    *,
    scope: str,
    now: float,
    evidence: Mapping[HealthSignal, HealthEvidence],
    max_age_s: Mapping[HealthSignal, float],
) -> dict[HealthSignal, HealthReading]:
    """Evaluate each signal independently at now, with no global age default.

    Omit evidence when a source is unbound. Omit age policy when the owner
    has not attested it. Missing policy or clocks keep current unknown while
    known evidence and its age remain available for inspection.
    """
    readings = {}
    for signal in HealthSignal:
        item = evidence.get(signal)
        if item is None:
            unavailable = "missing_evidence"
        elif not isinstance(item, HealthEvidence) or item.signal is not signal:
            unavailable = "invalid_signal_evidence"
        elif not isinstance(scope, str) or not scope.strip() or item.scope != scope:
            unavailable = "scope_mismatch"
        elif not isinstance(item.source_ref, str) or not item.source_ref.strip():
            unavailable = "missing_source_reference"
        elif type(item.value) is not bool:
            unavailable = "invalid_assertion"
        else:
            unavailable = None
        bound = item if unavailable is None else None
        freshness = classify_freshness(
            observed_at=bound.observed_at if bound else None,
            published_at=bound.published_at if bound else None,
            now=now,
            max_age_s=max_age_s.get(signal),
            generation=bound.generation if bound else None,
        )
        readings[signal] = HealthReading(bound, freshness, unavailable or freshness.reason)
    return readings
