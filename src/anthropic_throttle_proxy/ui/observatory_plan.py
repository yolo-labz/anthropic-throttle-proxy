"""Read-only Plan comparison for one admitted Observatory quota segment.

The workload assumption changes burn from evaluation onward, holding the
work mix and quota per unit fixed. The envelope is sensitivity to observed
rates, not a confidence interval, an assessment of model quality or a claim
about month-wide capacity. No account keys or source rows travel to the view.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Literal

from . import observatory_quota_inputs as quota
from .observatory_forecast import (
    ExhaustionResult,
    ForecastPolicy,
    FreshnessInput,
    QuotaHistoryResult,
    estimate_exhaustion,
)


@dataclass(frozen=True, slots=True)
class WorkloadPlan:
    current: ExhaustionResult
    scenario: ExhaustionResult
    workload_percent: int | None
    coverage: str
    quality: Literal["sensitivity_only", "observation_only", "unavailable"] = "unavailable"
    generated_at: datetime | None = None
    observed_from: datetime | None = None
    observed_at: datetime | None = None
    sample_count: int | None = None
    unit: str | None = None
    remaining_at_observation: int | float | None = None


def _scenario(current: ExhaustionResult, percent: int | None) -> ExhaustionResult:
    reset = current.observed_reset_at
    if percent is None:
        return ExhaustionResult("unknown", "invalid_workload_percent", reset)
    fit = current.estimate
    if fit is None or percent == 100:
        return current
    age = fit.freshness.source_age_s
    assert age is not None and reset is not None  # Required by estimate_exhaustion.

    def offset(seconds: float) -> float:
        # Keep the observation origin; don't retroactively scale elapsed time.
        return age + (seconds - age) * 100 / percent

    earliest, latest = map(offset, fit.uncertainty_after_observation_s)
    if earliest <= age or earliest < 1e-6:
        return ExhaustionResult("unknown", "projected_range_below_clock_resolution", reset)
    if latest >= (reset - fit.fit_observations[1]).total_seconds():
        return ExhaustionResult("unknown", "projected_range_reaches_reset", reset)
    if latest > fit.horizon_after_observation_s:
        return ExhaustionResult("unknown", "projected_range_exceeds_horizon", reset)
    return ExhaustionResult(
        "estimated",
        "bounded_workload_scenario",
        reset,
        replace(
            fit,
            method="prospective_workload_scaled_rate_envelope",
            eta_after_observation_s=offset(fit.eta_after_observation_s),
            uncertainty_after_observation_s=(earliest, latest),
        ),
    )


def compare_workload(
    history: QuotaHistoryResult | None,
    *,
    freshness: FreshnessInput | None,
    policy: ForecastPolicy | None,
    workload_percent: int,
) -> WorkloadPlan:
    """Bind the resolver's three quota inputs, never a snapshot or a second clock.

    100 is current demand. Limit the what-if control to 50–200% of that
    workload; this is a scenario bound, not a provider or routing policy.
    """
    current = estimate_exhaustion(history, freshness=freshness, policy=policy)
    percent: int | None = workload_percent
    if type(percent) is not int or not 50 <= percent <= 200:
        percent = None
    scenario = _scenario(current, percent)
    coverage = history["evidence"].coverage.state if history is not None else "missing"
    if current.state == "unknown":
        return WorkloadPlan(current, scenario, percent, coverage)

    # Only a validated fit or an explicit flat/zero observation admits quantities.
    assert history is not None and history["value"] and freshness is not None
    samples = history["value"]
    last = samples[-1]["snapshot"]
    remaining = last["remaining"]
    if remaining is None:
        assert last["limit"] is not None and last["used"] is not None
        remaining = last["limit"] - last["used"]
    return WorkloadPlan(
        current,
        scenario,
        percent,
        coverage,
        quality="sensitivity_only" if current.estimate else "observation_only",
        generated_at=datetime.fromtimestamp(freshness["now"], UTC),
        observed_from=samples[0]["snapshot"]["observed_at"],
        observed_at=last["observed_at"],
        sample_count=len(samples),
        unit=last["unit"],
        remaining_at_observation=remaining,
    )


def unavailable(percent: int, reason: str) -> WorkloadPlan:
    result = ExhaustionResult("unknown", reason)
    return WorkloadPlan(result, result, percent, "unknown")


def overview_plan(
    history: QuotaHistoryResult | None,
    *,
    freshness: FreshnessInput | None,
    policy: ForecastPolicy | None,
    workload_percent: int,
    now: float,
) -> WorkloadPlan:
    """Re-evaluate the admitted segment at this render, never at a cached reader clock."""
    plan = compare_workload(
        history,
        freshness={**freshness, "now": now} if freshness is not None else None,
        policy=policy,
        workload_percent=workload_percent,
    )
    if plan.current.state == "unknown":
        return plan
    # The generic fit proves consistency across samples. The front page additionally
    # promises *this* meter and only its proved account and observation interval.
    assert history is not None and history["value"] and plan.observed_at is not None
    evidence = history["evidence"]
    scope = evidence.scope
    if (
        evidence.source is None
        or evidence.source.kind != "quota-meter-log"
        or evidence.measure != quota.MEASURE
        or plan.unit != quota.UNIT
        or any(sample["snapshot"]["limit"] != 100 for sample in history["value"])
        or history["value"][0]["snapshot"]["native_meter_key"] != quota.METER_KEY
        or scope is None
        or scope.population != quota.POPULATION
        or len(scope.filters) != 1
        or evidence.window is None
        or evidence.window.start != plan.observed_from
        or evidence.window.end - plan.observed_at != timedelta(microseconds=1)
    ):
        return unavailable(workload_percent, "meter_scope_mismatch")
    return plan
