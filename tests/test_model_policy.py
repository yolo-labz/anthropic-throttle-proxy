"""Synthetic decisions prove behavior; fixture scores are not production data."""

from __future__ import annotations

import copy

import pytest

from anthropic_throttle_proxy.aa_catalog import digest
from anthropic_throttle_proxy.model_policy import (
    dispatch_gate,
    identity,
    is_retired_model,
    retirement_catalog,
    select_model,
)

NOW = 1_800_000_000.0
HASH = "f" * 64


def task(**updates):
    return {
        "task_id": "synthetic-task",
        "kind": "bounded_edit",
        "context_tokens": 2000,
        "expected_input_tokens": 1000,
        "expected_output_tokens": 1000,
        "required_capabilities": ["tools"],
        "privacy": "public",
        **updates,
    }


def candidate(model="fixture-a", *, cash=0, benchmark_id=None, effort="high"):
    return {
        "provider": "fixture-provider",
        "model": model,
        "effort": effort,
        "authorized": True,
        "identity_verified": True,
        "registered": True,
        "lifecycle": {
            "status": "current",
            "verified": True,
            "source": {"path": "fixture-catalog", "sha256": HASH},
            "observed_at": NOW,
        },
        "quota": {
            "status": "ok",
            "observed_at": NOW,
            "expires_at": NOW + 900,
            "remaining": 100,
            "unit": "fixture-unit",
        },
        "capabilities": ["tools", "reasoning"],
        "context_window": 100000,
        "benchmark": {
            "id": benchmark_id or model,
            "reasoning_setting": effort,
            "verified": True,
            "source": "fixture-binding",
            "observed_at": NOW,
        },
        "cost": {
            "kind": "subscription",
            "source": "fixture-plan",
            "marginal_cash_usd_per_mtok_input": cash,
            "marginal_cash_usd_per_mtok_output": cash,
        },
    }


def model(model_id="fixture-a", *, intelligence=50, effort="high", speed=100, first=5):
    return {
        "id": model_id,
        "reasoning_setting": effort,
        "intelligence": intelligence,
        "capabilities": {"fixture_capability_index": 50},
        "pricing": {"input": 10, "output": 20, "cache_hit": None, "cache_write": None},
        "performance": {
            "output_tokens_per_second": speed,
            "time_to_first_token_seconds": 1,
            "time_to_first_answer_token_seconds": first,
        },
    }


def snapshot(*models):
    return {
        "schema": "aa-model-snapshot/1",
        "source_kind": "public_page",
        "coverage": "partial",
        "observed_at": NOW,
        "methodology_version": "5.0.2",
        "source": {"url": "https://artificialanalysis.ai/models/synthetic-fixture", "sha256": HASH},
        "models": list(models) or [model()],
    }


def exclusions(decision):
    return {row["identity"]: row["reasons"] for row in decision["exclusions"]}


def test_quality_floor_precedes_cost_and_latency():
    strong, cheap = candidate("strong", cash=2), candidate("cheap", cash=0)
    decision = select_model(
        task(),
        [cheap, strong],
        snapshot(
            model("strong", intelligence=50, speed=10), model("cheap", intelligence=20, speed=1000)
        ),
        now=NOW,
    )
    assert decision["selected"]["identity"] == identity(strong)
    assert "relative_task_quality_floor" in exclusions(decision)[identity(cheap)]


def test_task_profile_changes_a_measured_tradeoff_without_universal_best_claim():
    expensive, cheap = candidate("strong", cash=2), candidate("cheap", cash=0)
    evidence = snapshot(model("strong", intelligence=60), model("cheap", intelligence=55))
    bounded = select_model(task(), [expensive, cheap], evidence, now=NOW)
    critical = select_model(task(kind="critical"), [expensive, cheap], evidence, now=NOW)
    assert bounded["selected"]["model"] == "cheap"
    assert critical["selected"]["model"] == "strong"
    assert critical["guarantees"]["global_optimality"] is False


def test_subscription_cash_is_zero_but_quota_and_list_price_are_separate():
    route = candidate()
    decision = select_model(task(), [route], snapshot(), now=NOW)
    estimates = decision["ranking"][0]["estimates"]
    assert estimates["marginal_cash_usd"] == 0
    assert estimates["selection_cash_usd"] == 0
    assert estimates["expected_cash_per_accepted"] is None
    assert estimates["quota_units"] is None
    assert estimates["list_price_usd_per_mtok"]["input"] == 10
    assert estimates["latency_seconds"] is None  # v3 rate cannot predict this task's time
    assert estimates["aa_performance_indicators"]["time_to_first_answer_token_seconds"] == 5


def test_unknown_cash_does_not_become_free():
    route = candidate()
    route["cost"].pop("marginal_cash_usd_per_mtok_input")
    decision = select_model(task(), [route], snapshot(), now=NOW)
    assert decision["state"] == "hold"
    assert "cash_cost_unknown" in exclusions(decision)[identity(route)]


def test_missing_token_estimate_is_unknown_for_paid_routes():
    route, request = candidate(cash=2), task()
    request.pop("expected_output_tokens")
    decision = select_model(request, [route], snapshot(), now=NOW)
    assert decision["state"] == "hold"
    assert "cash_cost_unknown" in exclusions(decision)[identity(route)]


@pytest.mark.parametrize(
    "name",
    [
        "glm-5.3",
        "glm-5.3-flash",
        "glm-5.3-highspeed",
        "z-ai/glm-5.3:batch",
        "z-ai/glm-5.3-flashx-legal",
        "zai-org/GLM-5.3",
        "gpt-6.2-astra",
    ],
)
def test_retirement_is_a_hard_gate_for_all_exact_family_routes(name):
    old = candidate(name)
    decision = select_model(task(), [old], snapshot(model(name, intelligence=999)), now=NOW)
    assert decision["state"] == "hold"
    assert "model_retired" in exclusions(decision)[identity(old)]
    assert (
        dispatch_gate(decision, task(), [old], snapshot(model(name)), now=NOW)["allowed"] is False
    )


def test_known_retired_family_does_not_guess_other_versions():
    assert not is_retired_model("glm-5.30")
    assert not is_retired_model("unknown-frontier-model")


def test_retirement_export_is_versioned_and_cannot_mutate_authority():
    exported = retirement_catalog()
    assert exported["schema"] == "model-retirement-catalog/1"
    assert exported["catalog_sha256"] == digest(
        {k: v for k, v in exported.items() if k != "catalog_sha256"}
    )
    exported["retired_exact_ids"].clear()
    assert is_retired_model("gpt-6.2-astra")


def test_current_catalog_is_separate_from_default_and_runtime_admission():
    exported = retirement_catalog()
    current = {row["model"] for row in exported["current_runtime_candidates"]}
    preferred = {row["model"] for row in exported["preferred_runtime_candidates"]}
    assert "gpt-6.3-astra" in current
    assert "gpt-6.3-astra" not in preferred
    route = candidate("gpt-6.3-astra")
    route["registered"] = False
    decision = select_model(task(), [route], snapshot(model("gpt-6.3-astra")), now=NOW)
    assert decision["state"] == "hold"
    assert "runtime_registration_unverified" in exclusions(decision)[identity(route)]


def test_exhausted_current_model_never_falls_back_to_retired_one():
    current, old = candidate("current"), candidate("glm-5.3")
    current["quota"]["status"] = "exhausted"
    decision = select_model(
        task(),
        [current, old],
        snapshot(model("current"), model("glm-5.3", intelligence=999)),
        now=NOW,
    )
    assert decision["state"] == "hold"
    assert decision["selected"] is None
    assert "quota_exhausted" in exclusions(decision)[identity(current)]
    assert "model_retired" in exclusions(decision)[identity(old)]


@pytest.mark.parametrize(
    "mutation,reason",
    [
        (lambda c: c["quota"].update(observed_at=NOW - 2000), "quota_stale_or_unknown"),
        (lambda c: c["quota"].update(expires_at=NOW - 1), "quota_observation_expired"),
        (lambda c: c.update(registered=False), "runtime_registration_unverified"),
        (lambda c: c["lifecycle"].update(status="superseded"), "catalog_not_current"),
        (lambda c: c["lifecycle"].update(verified=False), "catalog_currentness_unverified"),
        (lambda c: c["benchmark"].update(verified=False), "benchmark_binding_unverified"),
        (lambda c: c["benchmark"].update(id="wrong-id"), "benchmark_exact_identity_missing"),
        (lambda c: c["benchmark"].update(reasoning_setting="max"), "benchmark_reasoning_mismatch"),
        (lambda c: c.update(capabilities=[]), "capability_missing"),
    ],
)
def test_runtime_admission_and_identity_are_never_overridden_by_score(mutation, reason):
    route = candidate()
    mutation(route)
    decision = select_model(task(), [route], snapshot(), now=NOW)
    assert decision["state"] == "hold"
    assert reason in exclusions(decision)[identity(route)]


def test_null_intelligence_and_unknown_reasoning_are_not_zero_or_default():
    route = candidate()
    decision = select_model(task(), [route], snapshot(model(intelligence=None)), now=NOW)
    assert "intelligence_unknown" in exclusions(decision)[identity(route)]
    route["benchmark"]["reasoning_setting"] = None
    evidence = snapshot(model())
    evidence["models"][0]["reasoning_setting"] = None
    decision = select_model(task(), [route], evidence, now=NOW)
    assert "benchmark_reasoning_unknown" in exclusions(decision)[identity(route)]


def test_last_good_snapshot_after_failed_refresh_does_not_silently_route():
    evidence, route = snapshot(), candidate()
    evidence["refresh_status"] = {"state": "failed", "reason": "public_markup_changed"}
    decision = select_model(task(), [route], evidence, now=NOW)
    assert decision["state"] == "hold"
    assert "benchmark_refresh_failed" in exclusions(decision)[identity(route)]


def test_public_deprecation_overrides_bad_runtime_current_flag():
    evidence = snapshot()
    evidence["models"][0]["lifecycle"] = {"status": "deprecated", "verified": True}
    route = candidate()
    decision = select_model(task(), [route], evidence, now=NOW)
    assert "benchmark_catalog_not_current" in exclusions(decision)[identity(route)]


def test_known_quota_estimate_uses_same_units_and_respects_remaining():
    route = candidate()
    route["cost"].update(
        quota_unit="fixture-unit", quota_units_per_input_token=0.1, quota_units_per_output_token=0.1
    )
    decision = select_model(task(), [route], snapshot(), now=NOW)
    assert "estimated_quota_exceeds_remaining" in exclusions(decision)[identity(route)]
    route["cost"]["quota_unit"] = "incomparable-other-unit"
    decision = select_model(task(), [route], snapshot(), now=NOW)
    assert decision["ranking"][0]["estimates"]["quota_units"] is None


def test_local_quality_requires_exact_identity_task_and_harness():
    route = candidate()
    route["local_quality"] = {
        "identity": identity(route),
        "task_kind": "bounded_edit",
        "harness_version": "fixture-harness",
        "attempts": 40,
        "accepted": 35,
        "posterior_mean": 0.8,
        "posterior_lower_95": 0.7,
        "verified": True,
        "source": {"path": "fixture-oracle", "sha256": HASH},
        "observed_at": NOW,
    }
    request = task(harness_version="fixture-harness", min_local_success_rate=0.6)
    route["observed_performance"] = {
        "identity": identity(route),
        "task_kind": "bounded_edit",
        "harness_version": "fixture-harness",
        "verified": True,
        "latency_seconds": 15,
        "observed_at": NOW,
        "source": {"path": "fixture-timing", "sha256": HASH},
    }
    selected = select_model(request, [route], snapshot(), now=NOW)
    assert selected["ranking"][0]["estimates"]["expected_seconds_per_accepted"] == pytest.approx(
        15 / 0.8
    )
    route["local_quality"]["harness_version"] = "different"
    held = select_model(request, [route], snapshot(), now=NOW)
    assert "local_quality_floor_unproven" in exclusions(held)[identity(route)]


def test_hysteresis_never_keeps_an_ineligible_or_retired_previous_model():
    a, b = candidate("a", cash=1), candidate("b", cash=1.01)
    evidence = snapshot(model("a"), model("b"))
    previous = select_model(task(), [a, b], evidence, now=NOW)
    b["cost"].update(marginal_cash_usd_per_mtok_input=0.99, marginal_cash_usd_per_mtok_output=0.99)
    kept = select_model(task(), [a, b], evidence, now=NOW + 5, previous=previous)
    assert kept["selected"]["model"] == "a"
    assert kept["hysteresis"]["applied"] is True
    a["lifecycle"]["status"] = "superseded"
    moved = select_model(task(), [a, b], evidence, now=NOW + 6, previous=previous)
    assert moved["selected"]["model"] == "b"
    assert moved["hysteresis"]["applied"] is False


def test_quality_objective_does_not_apply_cash_hysteresis_to_a_better_score():
    a, b = candidate("a", cash=1), candidate("b", cash=1)
    evidence = snapshot(model("a", intelligence=50), model("b", intelligence=49))
    policy = {"objective": "quality", "quality_retention": 0.9}
    previous = select_model(task(), [a, b], evidence, now=NOW, policy=policy)
    evidence["models"][1]["intelligence"] = 55
    selected = select_model(task(), [a, b], evidence, now=NOW + 1, previous=previous, policy=policy)
    assert selected["selected"]["model"] == "b"
    assert selected["hysteresis"]["applied"] is False


def test_dispatch_rechecks_fresh_quota_and_receipt_integrity():
    route = candidate()
    evidence = snapshot()
    decision = select_model(task(), [route], evidence, now=NOW)
    assert dispatch_gate(decision, task(), [route], evidence, now=NOW + 1)["allowed"]
    route["quota"]["status"] = "exhausted"
    assert not dispatch_gate(decision, task(), [route], evidence, now=NOW + 2)["allowed"]
    changed = copy.deepcopy(decision)
    changed["selected"]["model"] = "glm-5.3"
    assert (
        dispatch_gate(changed, task(), [route], evidence, now=NOW + 2)["reason"]
        == "decision_receipt_invalid"
    )
    assert decision["receipt_id"] == digest(
        {k: v for k, v in decision.items() if k != "receipt_id"}
    )


def test_dispatch_rejects_expired_decision_even_if_model_is_still_eligible():
    route, evidence = candidate(), snapshot()
    decision = select_model(task(), [route], evidence, now=NOW)
    assert (
        dispatch_gate(decision, task(), [route], evidence, now=NOW + 61)["reason"]
        == "decision_expired"
    )


def test_dispatch_receipt_is_bound_to_exact_task_constraints():
    route, evidence = candidate(), snapshot()
    decision = select_model(task(), [route], evidence, now=NOW)
    changed = task(context_tokens=90000)
    assert (
        dispatch_gate(decision, changed, [route], evidence, now=NOW + 1)["reason"]
        == "decision_task_changed"
    )


def test_duplicate_runtime_routes_refuse_ambiguous_selection():
    route = candidate()
    decision = select_model(task(), [route, copy.deepcopy(route)], snapshot(), now=NOW)
    assert decision["reason"] == "duplicate_runtime_identity"


def test_no_input_mutation():
    request, route, evidence = task(), candidate(), snapshot()
    before = copy.deepcopy((request, route, evidence))
    select_model(request, [route], evidence, now=NOW)
    assert (request, route, evidence) == before


# Exact model/effort rows read under both index versions on 18/12/2026 (public pages).
V502_V51_PAIRS = {
    "GLM-5.4:max": (42, 37),
    "GPT-6.2 Sol:high": (55, 51),
    "GPT-6.2 Sol:max": (57, 54),
    "GPT-6.3 Astra:high": (61, 58),
    "GPT-6.3 Astra:max": (64, 61),
    "Gemini 4 Neon:high": (60, 57),
    "Gemini 4 Neon:xhigh": (62, 59),
    "MiniMax-M4:max": (47, 43),
    "Muse Ember 1.1:max": (41, 37),
}


def _qualified(kind, version, column, policy=None):
    names = sorted(V502_V51_PAIRS)
    routes = [candidate(f"m{i}") for i in range(len(names))]
    evidence = snapshot(
        *(model(f"m{i}", intelligence=V502_V51_PAIRS[n][column]) for i, n in enumerate(names))
    )
    evidence["methodology_version"] = version
    decision = select_model(task(kind=kind), routes, evidence, now=NOW, policy=policy)
    floored = {
        row["identity"]
        for row in decision["exclusions"]
        if "relative_task_quality_floor" in row["reasons"]
    }
    return decision, {n for i, n in enumerate(names) if identity(routes[i]) not in floored}


@pytest.mark.parametrize("kind", ["docs_research", "log_format", "bounded_edit", "critical"])
def test_reviewed_v51_offset_keeps_the_same_rows_qualified_for_each_role(kind):
    before, old = _qualified(kind, "5.0.2", 0)
    after, new = _qualified(kind, "5.1", 1)
    assert old == new
    assert after["state"] == "selected" and old
    assert before["allocation_policy"]["methodology_floor_offset"] == 0
    assert after["allocation_policy"]["methodology_floor_offset"] == -3
    assert after["quality_threshold"] == before["quality_threshold"] - 3
    assert (
        after["allocation_policy"]["min_intelligence"]
        == (before["allocation_policy"]["min_intelligence"])
    )


def test_unshifted_floor_on_v51_would_drop_the_critical_incumbents():
    # Why the offset exists: 60 on the v5.1 scale admits only one of four former rows.
    _, old = _qualified("critical", "5.0.2", 0)
    _, unshifted = _qualified("critical", "5.1", 1, {"methodology_floor_offsets": {}})
    assert old - unshifted == {"GPT-6.3 Astra:high", "Gemini 4 Neon:high", "Gemini 4 Neon:xhigh"}


def test_unreviewed_index_version_still_holds_and_bad_offsets_are_refused():
    route, evidence = candidate(), snapshot(model(intelligence=90))
    evidence["methodology_version"] = "5.2"
    decision = select_model(task(), [route], evidence, now=NOW)
    assert decision["state"] == "hold"
    assert "benchmark_methodology_unreviewed" in exclusions(decision)[identity(route)]
    for bad in ({"5.1": "low"}, {"5.1": float("nan")}, ["5.1"]):
        with pytest.raises(ValueError, match="invalid_methodology_floor_offsets"):
            select_model(
                task(), [route], snapshot(), now=NOW, policy={"methodology_floor_offsets": bad}
            )


def test_floor_offset_never_makes_a_role_floor_negative():
    route, evidence = candidate(), snapshot(model(intelligence=1))
    evidence["methodology_version"] = "5.1"
    decision = select_model(task(kind="general"), [route], evidence, now=NOW)
    assert decision["state"] == "selected"
    assert decision["quality_threshold"] >= 0
