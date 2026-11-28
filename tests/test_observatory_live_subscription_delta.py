import pytest

from anthropic_throttle_proxy.ui.observatory_live_subscription_delta import (
    source_lane_subscription_details,
    subscription_details,
)


def observed(ts=60, **overrides):
    return {
        "key": "quota:fixture-account:primary",
        "label": "Primary quota",
        "scope": {"provider": "fixture", "account": "local-a", "meter": "plan", "window": "5h"},
        "unit": "percent",
        "used": None,
        "limit": None,
        "remaining": None,
        "used_percent": "10.5",
        "reset_at": 300,
        "observed_at": ts,
        "source_key": "cache:fixture",
        "status": "measured",
        "reason": None,
    } | overrides


def details(older, newer, *, now=122, max_age_s=90):
    return subscription_details(older, newer, now=now, max_age_s=max_age_s)


def test_two_native_percent_observations_measure_percentage_points_not_counts():
    old, new = observed(), observed(120, used_percent="13.5")
    result = details(old, new)
    assert result["delta"] == {
        "value": "3",
        "unit": "percentage_points",
        "elapsed_seconds": "60",
        "burn_rate": "0.05",
        "burn_rate_unit": "percentage_points/s",
        "burn_rate_rounded": False,
        "status": "measured",
        "reason": None,
    }
    assert result["countdown"] == {
        "reset_at": 300,
        "remaining_seconds": "178",
        "phase": "counting",
        "status": "measured",
        "reason": None,
    }
    assert new["used_percent"] == "13.5"


def test_counted_allowance_preserves_its_unit_and_does_not_read_used_percent():
    older = observed(unit="tokens", used="0", limit="100", used_percent="0")
    newer = observed(120, unit="tokens", used="3", limit="100", used_percent="3")
    result = details(older, newer)["delta"]
    assert (result["value"], result["unit"], result["burn_rate_unit"]) == (
        "3",
        "tokens",
        "tokens/s",
    )
    assert details(older, newer | {"used": None, "remaining": "97"})["delta"]["value"] is None


def test_large_terminating_decimal_rate_stays_exact():
    amount = "123456789012345678901234567890123456789"
    older = observed(119, unit="requests", used="0", limit="1e40")
    newer = observed(120, unit="requests", used=amount, limit="1e40")
    delta = details(older, newer)["delta"]
    assert delta["value"] == delta["burn_rate"] == amount
    assert delta["burn_rate_rounded"] is False


def test_no_consumption_is_measured_zero_and_rate_can_state_rounding():
    assert details(observed(), observed(120))["delta"]["value"] == "0"
    result = details(observed(110), observed(121, used_percent="11.5"))["delta"]
    assert (result["value"], result["elapsed_seconds"]) == ("1", "11")
    assert result["burn_rate"] == "0.09090909090909090909090909091"
    assert result["burn_rate_rounded"] is True


@pytest.mark.parametrize(
    "field,value",
    [
        ("source_key", "another-cache"),
        ("key", "another-account-key"),
        ("unit", "tokens"),
        ("reset_at", 301),
        ("limit", "200"),
        ("limit", "NaN"),
        ("observed_at", 60),
        ("observed_at", 59),
        ("observed_at", 123),
        ("observed_at", None),
        ("status", "held"),
        ("status", "unavailable"),
        ("used_percent", "NaN"),
        ("used_percent", "101"),
        ("used_percent", "1e99999"),
        ("used_percent", None),
        ("used", "9"),
    ],
)
def test_incompatible_pair_never_emits_a_quantity_or_rate(field, value):
    old, new = observed(), observed(120, **{field: value})
    delta = details(old, new)["delta"]
    assert delta["status"] != "measured" and delta["reason"]
    assert delta["value"] is delta["burn_rate"] is None


@pytest.mark.parametrize(
    "dimension", ["account", "provider", "meter", "window", "family", "model", "lane"]
)
def test_scope_differences_are_not_joinable_even_with_the_same_key(dimension):
    old, new = observed(), observed(120)
    new["scope"][dimension] = "different"
    assert details(old, new)["delta"]["value"] is None


def test_unknown_account_or_meter_cannot_turn_a_shared_pool_into_an_account_delta():
    old, new = observed(), observed(120)
    for sample in (old, new):
        sample["scope"].pop("account")
    result = details(old, new)
    assert result["delta"]["value"] is None
    assert result["countdown"]["phase"] == "counting"


@pytest.mark.parametrize("now", [300, 301])
def test_reset_pending_never_synthesizes_fresh_quota_zero(now):
    old, new = observed(280), observed(290, used_percent="99")
    result = details(old, new, now=now)
    assert result["countdown"]["phase"] == "reset-pending"
    assert result["countdown"]["remaining_seconds"] == "0"
    assert result["delta"]["value"] is result["delta"]["burn_rate"] is None
    assert new["used_percent"] == "99"


def test_crossing_the_reset_with_a_retained_reset_field_is_rejected():
    result = details(observed(290), observed(300), now=301)
    assert result["delta"]["value"] is None
    assert result["countdown"]["phase"] == "unknown"


def test_countdown_survives_single_cached_reading_without_claiming_a_delta():
    new = observed(120, status="stale")
    result = details(None, new, now=145)
    assert result["delta"]["status"] == "stale"
    assert result["countdown"]["status"] == "stale"
    assert result["countdown"]["remaining_seconds"] == "155"
    assert details(None, new, now=300)["countdown"]["phase"] == "reset-pending"


def test_freshness_uses_both_actual_clocks_and_requires_source_age_policy():
    old, new = observed(), observed(120)
    assert details(old, new, now=150)["delta"]["status"] == "stale"
    unknown_policy = details(old, new, max_age_s=None)
    assert (
        unknown_policy["delta"]["status"] == "unknown"
        and unknown_policy["countdown"]["status"] == "unknown"
    )
    assert details(old, new | {"observed_at": None, "published_at": 120})["delta"]["value"] is None
    held = details(old, new | {"status": "held"})
    assert held["countdown"]["status"] == "held" and held["countdown"]["remaining_seconds"] is None


def test_same_epoch_decrease_or_unknown_absolute_denominator_is_not_burn():
    assert details(observed(), observed(120, used_percent="9"))["delta"]["value"] is None
    old = observed(unit="credits", used="2")
    new = observed(120, unit="credits", used="3")
    assert details(old, new)["delta"]["burn_rate"] is None


def lane_observed(ts=1795894460, **changes):
    scope = {
        "provider": "codex",
        "lane": "codex:a",
        "family": "openai",
        "meter": "codex",
        "window": "primary:10080m",
    }
    return (
        observed(
            ts,
            key="source-local-a-primary-10080m",
            scope=scope,
            source_key="subscription-lanes",
            used_percent="90",
            reset_at=1796427846,
        )
        | changes
    )


def presentation(reading, plan="pro"):
    return {
        "source_key": reading["source_key"],
        "key": reading["key"],
        "presentation": {"plan": plan},
    }


def lane_details(old, new, **changes):
    kwargs = {
        "older_presentation": presentation(old),
        "newer_presentation": presentation(new),
        "now": 1795895360,
        "max_age_s": 1800,
    } | changes
    return source_lane_subscription_details(old, new, **kwargs)


def test_actual_source_local_weekly_pair_is_three_percentage_points_over_nine_hundred_seconds():
    old = lane_observed()
    new = lane_observed(1795895360, used_percent="93")
    result = lane_details(old, new)
    assert result["delta"]["status"] == "measured"
    assert result["delta"]["value"] == "3"
    assert result["delta"]["unit"] == "percentage_points"
    assert result["delta"]["elapsed_seconds"] == "900"
    assert result["delta"]["burn_rate"] == "0.003333333333333333333333333333"
    assert result["delta"]["burn_rate_rounded"] is True
    assert result["countdown"]["reset_at"] == 1796427846
    assert "account" not in old["scope"] and "account" not in new["scope"]
    canonical = subscription_details(old, new, now=1795895360, max_age_s=1800)
    assert canonical["delta"]["value"] is None


def test_actual_free_lane_changed_reset_starts_baseline_instead_of_zero_delta():
    scope = dict(lane_observed()["scope"], lane="codex:c", window="primary:43200m")
    old = lane_observed(1795894500, scope=scope, used_percent="0", reset_at=1798486462)
    new = lane_observed(1795895400, scope=scope, used_percent="0", reset_at=1798487361)
    result = lane_details(
        old,
        new,
        now=1795895400,
        older_presentation=presentation(old, "free"),
        newer_presentation=presentation(new, "free"),
    )
    assert result["delta"]["value"] is None
    assert "reset" in result["delta"]["reason"].lower()
    assert result["countdown"]["reset_at"] == 1798487361


@pytest.mark.parametrize("dimension", ["provider", "lane", "family", "meter", "window"])
def test_source_lane_scope_change_never_joins_observations(dimension):
    old, new = lane_observed(), lane_observed(1795895360, used_percent="93")
    new["scope"][dimension] = "another"
    assert lane_details(old, new)["delta"]["value"] is None


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        {},
        {"plan": "pro"},
        {
            "source_key": "another",
            "key": "source-local-a-primary-10080m",
            "presentation": {"plan": "pro"},
        },
        {"source_key": "subscription-lanes", "key": "another", "presentation": {"plan": "pro"}},
    ],
)
def test_source_lane_plan_metadata_must_bind_to_its_observation(metadata):
    old, new = lane_observed(), lane_observed(1795895360, used_percent="93")
    assert lane_details(old, new, newer_presentation=metadata)["delta"]["value"] is None


def test_source_lane_plan_unit_age_and_window_duration_remain_independent_gates():
    old, new = lane_observed(), lane_observed(1795895360, used_percent="93")
    assert (
        lane_details(old, new, newer_presentation=presentation(new, "free"))["delta"]["value"]
        is None
    )
    assert lane_details(old, new | {"unit": "credits"})["delta"]["value"] is None
    assert lane_details(old, new, now=1795897160)["delta"]["status"] == "stale"
    old["scope"]["window"] = new["scope"]["window"] = "primary"
    assert lane_details(old, new)["delta"]["value"] is None


@pytest.mark.parametrize("malformed", ["1x2", "1/2", ".x", "10a0"])
def test_malformed_decimal_is_unknown_in_both_modes_without_throwing(malformed):
    assert details(observed(), observed(120, used_percent=malformed))["delta"]["value"] is None
    assert (
        lane_details(lane_observed(), lane_observed(1795895360, used_percent=malformed))["delta"][
            "value"
        ]
        is None
    )
