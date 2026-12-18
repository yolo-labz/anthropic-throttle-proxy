"""Synthetic prices test comparisons, quota reserve and current-model choice."""

import pytest
from test_model_policy import NOW, candidate, exclusions, identity, model, snapshot, task

from anthropic_throttle_proxy.model_comparison import quality_cost_frontier, token_cost
from anthropic_throttle_proxy.model_policy import is_retired_model, quota_pressure, select_model


def test_cache_tokens_are_not_charged_again_as_uncached_input():
    request = task(
        expected_input_tokens=1000000,
        expected_output_tokens=100000,
        expected_cache_hit_tokens=700000,
        expected_cache_write_tokens=100000,
    )
    prices = {"input": 2, "output": 10, "cache_hit": 0.1, "cache_write": 3}
    assert token_cost(request, prices) == pytest.approx(1.77)
    prices["cache_hit"] = None
    assert token_cost(request, prices) is None
    with pytest.raises(ValueError, match="invalid_cache_token_mix"):
        token_cost(task(expected_input_tokens=1, expected_cache_hit_tokens=2), prices)


def test_pareto_accepts_newer_smarter_cheaper_and_preserves_unknowns():
    rows = [
        {"identity": "old", "intelligence": 35, "cash": 2},
        {"identity": "new", "intelligence": 40, "cash": 1},
        {"identity": "premium", "intelligence": 60, "cash": 3},
        {"identity": "unknown", "intelligence": 80, "cash": None},
    ]
    result = quality_cost_frontier(rows, "cash")
    assert result["frontier"] == ["new", "premium"]
    assert result["dominated"] == [{"identity": "old", "dominated_by": ["new"]}]
    assert result["unknown_cost_or_quality"] == ["unknown"]


def test_fresh_native_window_percentages_are_pressure_not_token_units():
    assert quota_pressure({"meters": [{"usedPercent": 10}, {"usedPercent": 12}]}) == 0.12
    assert quota_pressure({"used_fraction": 0.83}) == 0.83
    assert quota_pressure({"remaining": 100000, "unit": "tokens_unknown"}) is None


def test_low_stakes_reserves_scarce_subscription_for_complex_tasks():
    reserved, cheap = candidate("strong"), candidate("cheap")
    reserved["provider"] = "codex-subscription"
    reserved["quota"]["used_fraction"] = 0.83
    cheap["quota"]["used_fraction"] = 0.12
    evidence = snapshot(model("strong", intelligence=61), model("cheap", intelligence=40))
    selected = select_model(task(kind="log_format"), [reserved, cheap], evidence, now=NOW)
    assert selected["selected"]["model"] == "cheap"
    assert "quota_reserved_for_complex_tasks" in exclusions(selected)[identity(reserved)]
    critical = select_model(task(kind="critical"), [reserved, cheap], evidence, now=NOW)
    assert critical["selected"]["model"] == "strong"
    assert critical["allocation_policy"]["measured_task_win"] is False


def test_current_cheaper_stronger_model_is_not_blocked_by_provider_preference():
    familiar, better = candidate("familiar", cash=2), candidate("new-stronger", cash=1)
    evidence = snapshot(model("familiar", intelligence=36), model("new-stronger", intelligence=40))
    selected = select_model(task(kind="docs_research"), [familiar, better], evidence, now=NOW)
    assert selected["selected"]["model"] == "new-stronger"
    frontier = selected["quality_cost_frontiers"]["marginal_cash_usd"]
    assert frontier["frontier"] == [identity(better)]


def test_critical_quality_floor_accepts_cheaper_qualified_model():
    premium, affordable = candidate("premium", cash=8), candidate("affordable", cash=3)
    evidence = snapshot(model("premium", intelligence=61), model("affordable", intelligence=60))
    selected = select_model(task(kind="critical"), [premium, affordable], evidence, now=NOW)
    assert selected["selected"]["model"] == "affordable"


def test_historical_comparison_row_cannot_dispatch():
    evidence = snapshot()
    evidence["models"][0]["comparison_only"] = True
    route = candidate()
    held = select_model(task(), [route], evidence, now=NOW)
    assert "benchmark_comparison_only" in exclusions(held)[identity(route)]


def test_absolute_role_floors_require_review_of_a_new_index_methodology():
    evidence, route = snapshot(), candidate()
    evidence["methodology_version"] = "6.0.0"
    held = select_model(task(), [route], evidence, now=NOW)
    assert "benchmark_methodology_unreviewed" in exclusions(held)[identity(route)]


def test_deprecated_muse_suffix_cannot_escape_into_current_variant():
    assert is_retired_model("meta/muse-ember:free")
    assert not is_retired_model("meta/muse-ember-1.1:free")
