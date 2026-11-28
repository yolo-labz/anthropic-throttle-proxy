from dataclasses import replace

import pytest

from anthropic_throttle_proxy.ui.observatory_health import (
    HealthEvidence,
    HealthSignal,
    assess_operational_health,
)


def test_connectivity_is_not_an_auth_routing_activity_or_inference_verdict():
    # A scoped, admitted gateway endpoint response is evidence only of that
    # connection; there is no payload field that creates a second verdict.
    probe = HealthEvidence(
        signal=HealthSignal.CONNECTIVITY,
        value=True,
        source_ref="gateway-health-response:fixture",
        scope="fixture:gateway-a",
        observed_at=90,
        published_at=92,
    )
    health = assess_operational_health(
        scope="fixture:gateway-a",
        now=100,
        evidence={HealthSignal.CONNECTIVITY: probe},
        max_age_s={HealthSignal.CONNECTIVITY: 20},
    )
    assert set(health) == set(HealthSignal)
    assert health[HealthSignal.CONNECTIVITY].current is True
    assert health[HealthSignal.CONNECTIVITY].freshness.source_age_s == 10
    assert health[HealthSignal.CONNECTIVITY].evidence is probe
    for signal in set(HealthSignal) - {HealthSignal.CONNECTIVITY}:
        assert health[signal].current is None
        assert health[signal].reason == "missing_evidence"
        assert health[signal].evidence is None
        assert health[signal].freshness.state == "unknown"


def test_activity_ages_across_reloads_even_if_republished():
    activity = HealthEvidence(
        signal=HealthSignal.ACTIVITY,
        value=True,
        source_ref="accounted-activity:fixture/bucket-1",
        scope="fixture:gateway-a",
        observed_at=100,
        published_at=102,
        generation="fixture-1",
    )
    fresh = assess_operational_health(
        scope=activity.scope,
        now=129,
        evidence={activity.signal: activity},
        max_age_s={activity.signal: 30},
    )[activity.signal]
    assert fresh.current is True
    assert fresh.freshness.source_age_s == 29

    republished = replace(activity, published_at=130, generation="fixture-2")
    stale = assess_operational_health(
        scope=activity.scope,
        now=130,
        evidence={activity.signal: republished},
        max_age_s={activity.signal: 30},
    )[activity.signal]
    assert stale.current is None
    assert stale.evidence is republished  # Historical positive, not a current verdict.
    assert stale.freshness.state == "stale"
    assert stale.freshness.source_age_s == 30
    assert stale.freshness.publication_age_s == 0


def test_every_dimension_has_its_own_evidence_value_and_policy():
    scope = "fixture:gateway-a"
    observations = {
        signal: HealthEvidence(signal, i % 2 == 0, f"fixture:{signal}", scope, 90 - i, 95)
        for i, signal in enumerate(HealthSignal)
    }
    health = assess_operational_health(
        scope=scope,
        now=100,
        evidence=observations,
        max_age_s={
            HealthSignal.CONFIGURATION: 11,
            HealthSignal.CONNECTIVITY: 12,
            HealthSignal.AUTHENTICATION: 12,
            HealthSignal.ACTIVITY: 14,
            HealthSignal.SUCCESSFUL_INFERENCE: 16,
        },
    )
    assert {signal: reading.current for signal, reading in health.items()} == {
        HealthSignal.CONFIGURATION: True,
        HealthSignal.CONNECTIVITY: False,
        HealthSignal.AUTHENTICATION: None,
        HealthSignal.ACTIVITY: False,
        HealthSignal.ROUTING_ELIGIBILITY: None,
        HealthSignal.SUCCESSFUL_INFERENCE: False,
    }
    assert health[HealthSignal.AUTHENTICATION].freshness.state == "stale"
    assert health[HealthSignal.ROUTING_ELIGIBILITY].reason == "missing_age_policy"
    for i, signal in enumerate(HealthSignal):
        assert health[signal].evidence is observations[signal]
        assert health[signal].freshness.source_age_s == 10 + i


@pytest.mark.parametrize(
    ("changes", "reason", "source_age"),
    [
        ({"observed_at": None}, "missing_observation_time", None),
        ({"published_at": None}, "missing_publication_time", 10),
        ({"observed_at": float("nan")}, "invalid_observation_time", None),
        ({"observed_at": 101}, "source_time_in_future", None),
        ({"published_at": 89}, "observation_after_publication", 10),
    ],
)
def test_unusable_clocks_do_not_promote_evidence(changes, reason, source_age):
    original = HealthEvidence(
        HealthSignal.ACTIVITY, True, "fixture:activity", "fixture:gateway-a", 90, 95
    )
    item = replace(original, **changes)
    reading = assess_operational_health(
        scope=item.scope,
        now=100,
        evidence={item.signal: item},
        max_age_s={item.signal: 30},
    )[item.signal]
    assert reading.current is None
    assert reading.evidence is item
    assert reading.freshness.state == "unknown"
    assert reading.freshness.source_age_s == source_age
    assert reading.reason == reason


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"signal": HealthSignal.CONNECTIVITY}, "invalid_signal_evidence"),
        ({"scope": "fixture:other-gateway"}, "scope_mismatch"),
        ({"source_ref": " "}, "missing_source_reference"),
        ({"value": 1}, "invalid_assertion"),
    ],
)
def test_wrong_scope_bad_provenance_and_implicit_verdicts_are_not_bound(changes, reason):
    evidence = HealthEvidence(
        HealthSignal.AUTHENTICATION, True, "fixture:auth", "fixture:gateway-a", 90, 95
    )
    reading = assess_operational_health(
        scope=evidence.scope,
        now=100,
        evidence={evidence.signal: replace(evidence, **changes)},
        max_age_s={evidence.signal: 30},
    )[evidence.signal]
    assert reading.current is None
    assert reading.evidence is None
    assert reading.freshness.state == "unknown"
    assert reading.freshness.source_age_s is None
    assert reading.reason == reason
