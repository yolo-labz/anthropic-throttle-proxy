import copy
import json
from decimal import Decimal

import pytest

from anthropic_throttle_proxy.ui.observatory_live_contract import (
    LiveContractError,
    serialize_envelope,
    serialize_snapshot,
    validate_envelope,
    validate_snapshot,
)


def envelope(**changes):
    return {
        "version": "observatory-live-v1",
        "observed_at": 200,
        "source_key": "process",
        "generation": "100",
        "gauges": [],
        "subscriptions": [],
        "cache": [],
        "rates": [],
        "latency": [],
        "health": [],
        "history": [],
        "freshness": {},
    } | changes


def measurement(**changes):
    return {
        "key": "inflight",
        "label": "In flight",
        "scope": {},
        "source_key": "process",
        "unit": "requests",
        "kind": "gauge",
        "value": "0",
        "status": "measured",
        "observed_at": 200,
        "reason": None,
    } | changes


def subscription(**changes):
    return {
        "key": "local-a:primary:10080m",
        "label": "A · weekly",
        "source_key": "lanes",
        "scope": {
            "provider": "codex",
            "lane": "codex:a",
            "family": "openai",
            "meter": "codex",
            "window": "primary:10080m",
        },
        "unit": "percent",
        "used": None,
        "limit": None,
        "remaining": None,
        "used_percent": "93",
        "reset_at": 900,
        "observed_at": 190,
        "status": "measured",
        "reason": None,
    } | changes


def snapshot(**changes):
    return {
        "version": "observatory-live-v1",
        "observed_at": 200,
        "source_key": "process",
        "generation": "100",
        "samples": [
            {
                "name": "anthropic_requests_total",
                "labels": {"model": "m", "status": "200"},
                "value": "9007199254740993",
                "kind": "counter",
                "status": "measured",
                "observed_at": 199,
                "source_key": "process",
            }
        ],
    } | changes


def test_roundtrip_preserves_large_exact_values_zero_missing_and_independent_sources():
    unknown = measurement(
        key="tokens",
        unit="tokens",
        value=None,
        status="unknown",
        observed_at=None,
        reason="No token samples",
    )
    data = envelope(gauges=[measurement()], cache=[unknown], subscriptions=[subscription()])
    result = json.loads(serialize_envelope(data))
    assert result["gauges"][0]["value"] == "0"
    assert result["cache"][0]["value"] is None
    assert result["subscriptions"][0]["source_key"] == "lanes"
    assert "account" not in result["subscriptions"][0]["scope"]
    assert json.loads(serialize_snapshot(snapshot()))["samples"][0]["value"] == "9007199254740993"
    result["subscriptions"][0]["scope"]["lane"] = "changed"
    assert data["subscriptions"][0]["scope"]["lane"] == "codex:a"


def test_python_exact_inputs_convert_without_float_rounding():
    data = envelope(
        gauges=[measurement(value=9007199254740993)],
        rates=[
            measurement(
                key="rate", value=Decimal("0.10000000000000001"), kind="rate", unit="requests/s"
            )
        ],
    )
    result = validate_envelope(data)
    assert result["gauges"][0]["value"] == "9007199254740993"
    assert result["rates"][0]["value"] == "0.10000000000000001"


@pytest.mark.parametrize("value", [True, 0.1, "NaN", "Infinity", "1x2", "1e99999"])
def test_non_decimal_quantities_fail_closed(value):
    with pytest.raises(LiveContractError):
        validate_envelope(envelope(gauges=[measurement(value=value)]))


@pytest.mark.parametrize("value", [True, -1, float("nan"), float("inf"), "200", 2**53])
def test_invalid_snapshot_clocks_are_rejected(value):
    with pytest.raises(LiveContractError):
        validate_snapshot(snapshot(observed_at=value))


def test_retained_stale_value_is_distinct_from_fresh_zero_and_reset_is_not_rewritten():
    stale = subscription(
        status="stale", observed_at=100, reset_at=150, reason="Reset passed; waiting for source"
    )
    result = validate_envelope(envelope(subscriptions=[stale]))
    assert result["subscriptions"][0]["used_percent"] == "93"
    assert result["subscriptions"][0]["reset_at"] == 150


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "unknown", "value": "0", "reason": "Missing"},
        {"status": "unknown", "value": None},
        {"status": "measured", "value": None},
        {"status": "measured", "observed_at": None},
        {"observed_at": 201},
        {"scope": {"workspace": "invented"}},
    ],
)
def test_observation_state_and_frozen_scope_are_checked(changes):
    with pytest.raises(LiveContractError):
        validate_envelope(envelope(gauges=[measurement(**changes)]))


def test_unchecked_fields_and_secret_keys_never_leak_values_in_errors():
    sentinel = "SENSITIVE_SENTINEL"
    bad = snapshot()
    bad["samples"][0]["labels"]["access_token"] = sentinel
    with pytest.raises(LiveContractError) as error:
        validate_snapshot(bad)
    assert sentinel not in str(error.value) and "access_token" not in str(error.value)
    with pytest.raises(LiveContractError):
        validate_envelope(envelope(subscriptions=[subscription(eligibility={"paid": True})]))


def test_snapshot_source_and_duplicate_sample_are_checked():
    bad = snapshot()
    bad["samples"][0]["source_key"] = "another"
    with pytest.raises(LiveContractError):
        validate_snapshot(bad)
    bad = snapshot()
    bad["samples"] *= 2
    with pytest.raises(LiveContractError):
        validate_snapshot(bad)


def test_missing_metric_sample_is_not_a_zero_or_a_fresh_cache_mirror():
    held = snapshot()
    held["samples"][0].update(status="held", value=None, observed_at=None)
    result = validate_snapshot(held)
    assert result["samples"][0]["value"] is None
    assert result["samples"][0]["observed_at"] is None
    assert validate_snapshot(snapshot(samples=[]))["samples"] == []


@pytest.mark.parametrize(
    "changes",
    [
        {"scope": {"account": "another"}},
        {"unit": "credits"},
        {"kind": "counter"},
    ],
)
def test_same_observation_identity_cannot_change_scope_unit_or_kind(changes):
    with pytest.raises(LiveContractError):
        validate_envelope(envelope(gauges=[measurement()], health=[measurement(**changes)]))


def test_history_preserves_explicit_gaps_and_rejects_reordered_times():
    series = {
        "key": "requests/history",
        "label": "Requests",
        "scope": {},
        "source_key": "process",
        "unit": "requests/s",
        "points": [
            {"ts": 180, "value": "0", "status": "measured", "reason": None},
            {"ts": 190, "value": None, "status": "unknown", "reason": "No sample"},
        ],
    }
    assert validate_envelope(envelope(history=[series]))["history"][0]["points"] == series["points"]
    bad = copy.deepcopy(series)
    bad["points"][1]["ts"] = 180
    with pytest.raises(LiveContractError):
        validate_envelope(envelope(history=[bad]))


def test_non_core_sections_require_their_typed_owner_projection():
    hist = {"source_key": "process", "status": "unknown", "reason": "No histogram"}
    fresh = {"source_key": "lanes", "status": "stale", "age_seconds": "30"}
    data = envelope(latency=[hist], freshness={"lanes": fresh})
    with pytest.raises(LiveContractError):
        validate_envelope(data)
    seen = []

    def checked(value):
        assert "status" in value
        seen.append(value)
        return value

    result = validate_envelope(data, latency_validator=checked, freshness_validator=checked)
    assert len(seen) == 2 and result["latency"] == [hist]
    assert validate_envelope(envelope(freshness={"lanes": "unknown"}))["freshness"] == {
        "lanes": "unknown"
    }
    with pytest.raises(LiveContractError):
        validate_envelope(envelope(freshness={"other": fresh}), freshness_validator=checked)


def test_owner_callbacks_cannot_emit_nonfinite_or_secret_data():
    for value in ({"value": float("nan")}, {"authorization": "SENSITIVE_SENTINEL"}):
        with pytest.raises(LiveContractError) as error:
            validate_envelope(
                envelope(latency=[{}]), latency_validator=lambda _, current=value: current
            )
        assert "SENSITIVE_SENTINEL" not in str(error.value)


def test_optional_subscription_extension_requires_its_owner_even_when_empty():
    with pytest.raises(LiveContractError):
        validate_envelope(envelope(subscription_details=[]))


def test_typed_subscription_extension_preserves_presentation_comparison_and_core_rows():
    reading = subscription()
    detail = {
        "source_key": reading["source_key"],
        "key": reading["key"],
        "presentation": {"plan": "pro", "reset_date": "2026-12-01"},
        "comparison": {"delta": {"value": "3", "unit": "percentage_points"}},
    }
    calls = []

    def checked(value):
        assert value.keys() == {"source_key", "key", "presentation", "comparison"}
        calls.append(value)
        return value

    payload = envelope(subscriptions=[reading], subscription_details=[detail])
    result = json.loads(serialize_envelope(payload, subscription_details_validator=checked))
    assert calls == [detail]
    assert result["subscription_details"] == [detail]
    assert result["subscriptions"] == [reading]
    result["subscription_details"][0]["presentation"]["plan"] = "changed"
    assert detail["presentation"]["plan"] == "pro"


@pytest.mark.parametrize("mode", ["missing", "duplicate", "remapped"])
def test_subscription_extension_identity_must_bind_once_to_its_current_row(mode):
    reading = subscription()
    detail = {"source_key": reading["source_key"], "key": reading["key"], "presentation": {}}
    rows = [detail, detail] if mode == "duplicate" else [detail]

    def checked(value):
        return value | {"key": "other"} if mode == "remapped" else value

    subscriptions = [] if mode == "missing" else [reading]
    with pytest.raises(LiveContractError):
        validate_envelope(
            envelope(subscriptions=subscriptions, subscription_details=rows),
            subscription_details_validator=checked,
        )


def test_subscription_extension_owner_cannot_export_secret_or_nonfinite_fields():
    reading = subscription()
    detail = {"source_key": reading["source_key"], "key": reading["key"]}
    with pytest.raises(LiveContractError):
        validate_envelope(
            envelope(subscriptions=[reading], subscription_details=[detail]),
            subscription_details_validator=lambda value: value | {"api_key": "SENTINEL"},
        )


@pytest.mark.parametrize("payload", [None, [], "not an envelope"])
def test_optional_extension_detection_rejects_non_mapping_payloads(payload):
    with pytest.raises(LiveContractError):
        validate_envelope(payload)
