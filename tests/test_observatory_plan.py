"""Plan projections use the real meter admission path, with synthetic rows and clocks."""

from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from quota_meter_fixture import RESET, T0, now_after, rising, row, stable, write

from anthropic_throttle_proxy.ui import observatory_quota_inputs as quota
from anthropic_throttle_proxy.ui.observatory_evidence import Coverage
from anthropic_throttle_proxy.ui.observatory_forecast import estimate_exhaustion
from anthropic_throttle_proxy.ui.observatory_plan import compare_workload


def inputs(tmp_path, rows, *, account=stable):
    path = tmp_path / "meter.jsonl"
    write(path, rows)
    provider = quota.QuotaHistoryProvider(path=path, clock=lambda: now_after(rows), account=account)
    supplied = quota.make_quota_resolver(None, provider)()
    return {
        "history": supplied.quota_history,
        "freshness": supplied.quota_freshness,
        "policy": supplied.forecast_policy,
    }


def test_current_is_the_observatory_fit_and_only_future_load_changes(tmp_path):
    data = inputs(tmp_path, rising(125, base=0.10))
    original = deepcopy(data)
    plan = compare_workload(**data, workload_percent=200)
    assert data == original
    assert plan.current == estimate_exhaustion(**data)
    assert compare_workload(**data, workload_percent=100).scenario == plan.current
    assert plan.coverage == "complete" and plan.quality == "sensitivity_only"
    assert plan.workload_percent == 200
    assert plan.unit == "percent" and plan.remaining_at_observation == 28
    assert plan.observed_from == datetime.fromtimestamp(T0 + 5 * 60, UTC)
    assert plan.observed_at == datetime.fromtimestamp(T0 + 124 * 60, UTC)
    assert plan.generated_at == datetime.fromtimestamp(T0 + 124 * 60 + 10, UTC)
    assert plan.current.observed_reset_at == datetime.fromtimestamp(RESET, UTC)
    assert plan.scenario.observed_reset_at == plan.current.observed_reset_at
    fit = plan.current.estimate
    assert fit.sample_count == plan.sample_count == 61
    assert fit.freshness.published_at == plan.observed_at.timestamp() + 3
    assert fit.eta_after_observation_s == 3332
    assert fit.uncertainty_after_observation_s == (1680, 3360)
    # Both projections use the same observation origin. The first 10 s already elapsed.
    scenario = plan.scenario.estimate
    assert scenario.eta_after_observation_s == 1671
    assert scenario.uncertainty_after_observation_s == (845, 1685)
    assert scenario.method != fit.method and scenario.freshness == fit.freshness
    assert "account_key" not in repr(plan) and "bearer" not in repr(plan)


def test_faster_scenario_cannot_claim_sub_microsecond_precision(tmp_path):
    data = inputs(tmp_path, rising(125, base=0.10))
    # A high-resolution meter: 29 points in the last minute, 0.0000005 left.
    data["history"]["value"][-1]["snapshot"]["used"] = 99.9999995
    clocks = data["freshness"]
    clocks["published_at"] = clocks["now"] = clocks["observed_at"]
    plan = compare_workload(**data, workload_percent=200)
    assert 1e-6 < plan.current.estimate.uncertainty_after_observation_s[0] < 2e-6
    assert plan.scenario.reason == "projected_range_below_clock_resolution"
    assert plan.scenario.estimate is None


def test_slowdown_requires_the_whole_envelope_to_fit(tmp_path):
    # 50% -> point 6654 s; slow edge 6710 s. An edge at reset is already outside.
    observed = T0 + 124 * 60
    data = inputs(tmp_path, rising(125, base=0.10, reset=observed + 6710))
    plan = compare_workload(**data, workload_percent=50)
    assert plan.current.state == "estimated"
    assert plan.scenario.estimate is None
    assert plan.scenario.reason == "projected_range_reaches_reset"

    data = inputs(tmp_path, rising(125, base=0.10))
    data["policy"] = replace(data["policy"], max_horizon_s=6709)
    plan = compare_workload(**data, workload_percent=50)
    assert plan.current.state == "estimated"
    assert plan.scenario.estimate is None
    assert plan.scenario.reason == "projected_range_exceeds_horizon"
    data["policy"] = replace(data["policy"], max_horizon_s=6710)
    fit = compare_workload(**data, workload_percent=50).scenario.estimate
    assert fit.uncertainty_after_observation_s == (3350, 6710)


@pytest.mark.parametrize("percent", [True, None, "125", 125.5, float("nan"), 0, -1, 49, 201])
def test_invalid_scenario_does_not_change_current(tmp_path, percent):
    plan = compare_workload(**inputs(tmp_path, rising(125)), workload_percent=percent)
    assert plan.current.state == "estimated"
    assert plan.scenario.reason == "invalid_workload_percent"
    assert plan.scenario.estimate is plan.workload_percent is None


def test_zero_remaining_and_flat_burn_are_observations_not_etas(tmp_path):
    flat = [row(T0 + 60 * i, 0.40) for i in range(125)]
    for rows, state, left in (
        (flat, "no_depletion", 60),
        (rising(125, base=0.38), "exhausted_at_observation", 0),
    ):
        plan = compare_workload(**inputs(tmp_path, rows), workload_percent=150)
        assert plan.current.state == plan.scenario.state == state
        assert plan.quality == "observation_only"
        assert plan.remaining_at_observation == left
        assert plan.current.estimate is plan.scenario.estimate is None


def test_missing_or_unbound_history_is_not_a_zero(tmp_path):
    missing = compare_workload(None, freshness=None, policy=None, workload_percent=125)
    assert missing.coverage == "missing" and missing.current.reason == "quota_history_not_supplied"
    assert missing.generated_at is missing.observed_at is missing.sample_count is None
    unbound = inputs(tmp_path, rising(125), account=quota.source_local_account)
    plan = compare_workload(**unbound, workload_percent=125)
    assert plan.current.reason == "account_scope_unbound"
    for result in (plan, missing):
        assert result.remaining_at_observation is None
        assert result.quality == "unavailable"
        assert result.scenario == result.current
        assert result.scenario.estimate is None


def test_partial_and_stale_cannot_be_rescued_by_a_scenario(tmp_path):
    data = inputs(tmp_path, rising(125))
    expired = data["freshness"] | {"now": data["freshness"]["observed_at"] + quota.MAX_AGE_S}
    stale = compare_workload(**(data | {"freshness": expired}), workload_percent=125)
    assert stale.current.reason == "stale_history"
    evidence = data["history"]["evidence"]
    data["history"]["evidence"] = replace(evidence, coverage=Coverage("partial", ("gap",)))
    partial = compare_workload(**data, workload_percent=200)
    assert partial.coverage == "partial"
    assert partial.current.reason == "history_continuity_unknown"
    for result in (stale, partial):
        assert result.current.estimate is result.scenario.estimate is None
        assert result.remaining_at_observation is None
