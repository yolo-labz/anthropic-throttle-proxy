"""Only VDO's admitted, independently verified objective count is a delivery count."""

from datetime import UTC, datetime, timedelta

import pytest

from anthropic_throttle_proxy.ui.accepted_outcomes import accepted_outcome_count

NOW = datetime(2026, 1, 1, 3, 1, tzinfo=UTC)


def overview():
    """Content-free subset of witness_v2's overview, not a second acceptance calculator."""
    return {
        "view": "overview",
        "generation": "fixture",
        "published_generation": "fixture",
        "pointer": {"generation": "fixture", "accepted": True, "quality": "passed"},
        "accepted": True,
        "quality": "passed",
        "stale": False,
        "published_at": "2026-01-01T00:00:00-03:00",
        "freshness": {"state": "fresh", "max_age_minutes": 180},
        "outcome_funnel": {
            "schema": "vdo.outcome-funnel.v1",
            "state": "ok",
            "invariants": {
                "ids_unique": True,
                "stages_monotone": True,
                "levels_sum_to_registered": True,
            },
            "chains": {"served": 1, "verified": 1, "rejected": 0},
            "levels": {"exact_keyed_production_chain": 1},
            "board_stages": {"keyed_production_chain_with_independent_pass": 1},
        },
    }


def test_two_prs_one_verified_goal_and_no_admitted_evidence():
    snapshot = overview()
    snapshot["delivery_metric"] = {"state": "unavailable", "reason": "no_admitted_result"}
    # VDO's build() reduces two PR paths for the same board row to one verified key.
    funnel = snapshot["outcome_funnel"]
    funnel["chains"]["served"] = 2
    assert accepted_outcome_count(snapshot, now=NOW) == 1
    # Two independently accepted keys, not just two paths, do make two deliveries.
    funnel["chains"]["verified"] = 2
    funnel["levels"]["exact_keyed_production_chain"] = 2
    funnel["board_stages"]["keyed_production_chain_with_independent_pass"] = 2
    assert accepted_outcome_count(snapshot, now=NOW) == 2
    del snapshot["outcome_funnel"]
    assert accepted_outcome_count(snapshot, now=NOW) is None
    assert accepted_outcome_count(None, now=NOW) is None


def test_empty_funnel_does_not_prove_zero_deliveries():
    snapshot = overview()
    funnel = snapshot["outcome_funnel"]
    funnel["chains"] = {"served": 0, "verified": 0, "rejected": 0}
    funnel["levels"]["exact_keyed_production_chain"] = 0
    funnel["board_stages"]["keyed_production_chain_with_independent_pass"] = 0
    assert accepted_outcome_count(snapshot, now=NOW) is None


@pytest.mark.parametrize(
    ("path", "bad"),
    [
        ("accepted", 1),
        ("quality", "failed"),
        ("pointer.generation", "other"),
        ("published_generation", "other"),
        ("view", "historical_cohort"),
        ("stale", True),
        ("freshness.state", "unknown"),
        ("published_at", "not-a-time"),
        ("published_at", "2026-01-01T03:00:00"),
        ("outcome_funnel.schema", "other"),
        ("outcome_funnel.state", "unavailable"),
        ("outcome_funnel.invariants.ids_unique", False),
        ("outcome_funnel.chains.verified", True),
        ("outcome_funnel.chains.rejected", 1),
        ("outcome_funnel.levels.exact_keyed_production_chain", 2),
        ("outcome_funnel.board_stages.keyed_production_chain_with_independent_pass", 0),
    ],
)
def test_refused_inconsistent_or_unknown_is_not_delivery(path, bad):
    snapshot = overview()
    target = snapshot
    *parents, key = path.split(".")
    for parent in parents:
        target = target[parent]
    target[key] = bad
    assert accepted_outcome_count(snapshot, now=NOW) is None


def test_read_clock_can_expire_a_previously_fresh_publication():
    snapshot = overview()
    assert accepted_outcome_count(snapshot, now=NOW - timedelta(minutes=2)) is None
    assert accepted_outcome_count(snapshot, now=NOW + timedelta(minutes=179)) == 1
    assert accepted_outcome_count(snapshot, now=NOW + timedelta(minutes=180)) is None
