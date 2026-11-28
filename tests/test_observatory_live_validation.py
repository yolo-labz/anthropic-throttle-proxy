import copy
from datetime import UTC, datetime

import pytest
from test_observatory_live_latency import _pair

from anthropic_throttle_proxy.ui.observatory_live_contract import LiveContractError
from anthropic_throttle_proxy.ui.observatory_live_freshness import (
    live_feed_freshness,
    prompt_cache_freshness,
    subscription_freshness,
    summary_freshness,
)
from anthropic_throttle_proxy.ui.observatory_live_latency import normalize_live_latency
from anthropic_throttle_proxy.ui.observatory_live_subscription_delta import (
    source_lane_subscription_details,
    subscription_details,
)
from anthropic_throttle_proxy.ui.observatory_live_validation import validate_live_envelope
from anthropic_throttle_proxy.usage_summary import Summary

NOW = 2000


def envelope(**changes):
    return {
        "version": "observatory-live-v1",
        "observed_at": NOW,
        "source_key": "process",
        "generation": "1200",
        "gauges": [],
        "subscriptions": [],
        "cache": [],
        "rates": [],
        "latency": [],
        "health": [],
        "history": [],
        "freshness": {},
    } | changes


def current(**changes):
    return {
        "source_key": "subscription-lanes",
        "key": "source-local-a-primary",
        "label": "Source-local A",
        "scope": {
            "provider": "codex",
            "family": "openai",
            "lane": "codex:a",
            "meter": "codex",
            "window": "primary:10080m",
        },
        "unit": "percent",
        "used": None,
        "limit": None,
        "remaining": None,
        "used_percent": "93",
        "reset_at": 3000,
        "observed_at": 1990,
        "status": "measured",
        "reason": None,
    } | changes


def details(row=None):
    row = current() if row is None else row
    previous = row | {"used_percent": "90", "observed_at": 1900}
    metadata = {"source_key": row["source_key"], "key": row["key"], "presentation": {"plan": "pro"}}
    comparison = source_lane_subscription_details(
        previous,
        row,
        older_presentation=metadata,
        newer_presentation=metadata,
        now=NOW,
        max_age_s=1800,
    )
    return {
        "source_key": row["source_key"],
        "key": row["key"],
        "previous_observed_at": 1900,
        "presentation": {
            "plan": "pro",
            "reset_date": None,
            "paid_routing": "unknown",
            "quota_state": "bounded",
        },
        "comparison": comparison,
    }


def freshness():
    clocks = [datetime.fromtimestamp(value, UTC) for value in (1900, 0, 1900)]
    summary = Summary(*clocks, 0, 0)
    return {
        "process": live_feed_freshness(
            source_key="process", observed_at=1995, now=NOW, max_age_s=30
        ),
        "summary": summary_freshness(summary, source_key="summary", now=NOW),
        "oauth": subscription_freshness(
            source_key="oauth",
            observed_at=1900,
            reset_at=3000,
            now=NOW,
            cache_kind="oauth_endpoint",
        ),
        "lane": subscription_freshness(
            source_key="lane",
            observed_at=1100,
            reset_at=3000,
            now=NOW,
            cache_kind="lane_report",
            sample_interval_s=900,
        ),
        "prompt": prompt_cache_freshness(source_key="prompt"),
    }


def test_real_owner_shapes_pass_without_losing_source_policies_or_exact_quantities():
    before, after = _pair()
    latency = normalize_live_latency(after, previous=before)
    data = envelope(
        freshness=freshness(),
        latency=latency,
        subscriptions=[current()],
        subscription_details=[details()],
    )
    result = validate_live_envelope(data)
    assert result == data
    assert result["freshness"]["oauth"]["status"] == "stale"
    assert result["freshness"]["oauth"]["policy"]["ttl_s"] == "90"
    assert result["freshness"]["lane"]["policy"]["ttl_s"] == "1800"
    assert result["latency"][0]["interval"]["count"] == "4"
    assert result["subscription_details"][0]["comparison"]["delta"]["value"] == "3"
    result["freshness"]["lane"]["policy"]["ttl_s"] = "changed"
    assert data["freshness"]["lane"]["policy"]["ttl_s"] == "1800"


def test_no_histogram_and_measured_zero_keep_distinct_normalized_shapes():
    _, empty = _pair(before=(), added=())
    measured = normalize_live_latency(empty)
    assert validate_live_envelope(envelope(latency=measured))["latency"][0]["count"] == "0"
    empty["samples"] = [
        sample
        for sample in empty["samples"]
        if sample["name"] == "anthropic_proxy_start_time_seconds"
    ]
    missing = normalize_live_latency(empty)
    assert validate_live_envelope(envelope(latency=missing))["latency"][0]["count"] is None


@pytest.mark.parametrize(
    "kind,field,value",
    [
        ("process", "unexpected", "unchecked"),
        ("process", "age_s", "0"),
        ("oauth", "within_retention", False),
        ("lane", "reset_remaining_s", "1"),
        ("prompt", "provider_cache_expires_at", 3000),
        ("summary", "observed_at", 1900),
        ("summary", "level", "ok-but-stale"),
    ],
)
def test_freshness_fields_and_source_clock_meanings_are_checked(kind, field, value):
    data = freshness()
    data[kind][field] = value
    with pytest.raises(LiveContractError):
        validate_live_envelope(envelope(freshness=data))


@pytest.mark.parametrize(
    "kind,field,value",
    [
        ("oauth", "ttl_s", "5"),
        ("oauth", "retention_s", "9999"),
        ("lane", "stale_if", "age >= ttl"),
        ("lane", "retention_s", "1800"),
        ("summary", "warn_s", "10"),
        ("process", "max_age_s", "0"),
    ],
)
def test_freshness_policy_does_not_inherit_browser_polling_or_another_source(kind, field, value):
    data = freshness()
    data[kind]["policy"][field] = value
    with pytest.raises(LiveContractError):
        validate_live_envelope(envelope(freshness=data))


def test_unknown_policy_reset_passage_and_date_only_unlimited_are_preserved():
    unbound = subscription_freshness(source_key="unbound", observed_at=1990, reset_at=3000, now=NOW)
    expired = subscription_freshness(
        source_key="expired",
        observed_at=1900,
        reset_at=1950,
        now=NOW,
        cache_kind="lane_report",
        sample_interval_s=900,
    )
    data = envelope(freshness={"unbound": unbound, "expired": expired})
    result = validate_live_envelope(data)
    assert result["freshness"]["unbound"]["status"] == "unknown"
    assert result["freshness"]["expired"]["reset_remaining_s"] is None
    row = current(
        used_percent=None,
        reset_at=None,
        observed_at=None,
        status="unknown",
        reason="Unlimited source does not provide utilization",
    )
    item = details()
    item.update(
        previous_observed_at=None,
        presentation={
            "plan": None,
            "reset_date": "2026-12-01",
            "paid_routing": "unknown",
            "quota_state": "unlimited",
        },
        comparison=subscription_details(None, row, now=NOW, max_age_s=1800),
    )
    validated = validate_live_envelope(envelope(subscriptions=[row], subscription_details=[item]))
    assert validated["subscription_details"][0]["presentation"]["reset_date"] == "2026-12-01"
    assert validated["subscriptions"][0]["reset_at"] is None


@pytest.mark.parametrize(
    "mutation",
    [
        "extra",
        "scope",
        "boundary",
        "count",
        "mean",
        "interval_count",
        "interval_quantile",
        "unknown_interval_quantity",
        "unknown_histogram_quantity",
    ],
)
def test_normalized_latency_cannot_publish_malformed_or_unreconciled_geometry(mutation):
    before, after = _pair()
    [row] = normalize_live_latency(after, previous=before)
    if mutation == "extra":
        row["unchecked"] = "SENTINEL"
    elif mutation == "scope":
        row["scope"]["account"] = "fabricated"
    elif mutation == "boundary":
        row["buckets"][0]["upper_bound_seconds"] = "0.2"
    elif mutation == "count":
        row["count"] = "99"
    elif mutation == "mean":
        row["mean_seconds"] = "0"
    elif mutation == "interval_count":
        row["interval"]["bucket_counts"][0] = "99"
    elif mutation == "interval_quantile":
        row["interval"]["quantiles"][0]["estimate_seconds"] = "600"
    elif mutation == "unknown_interval_quantity":
        row["interval"]["status"] = "unavailable"
        row["interval"]["reason"] = "Missing baseline"
    else:
        row["status"] = "unavailable"
        row["reason"] = "Missing source"
    with pytest.raises(LiveContractError):
        validate_live_envelope(envelope(latency=[row]))


@pytest.mark.parametrize(
    "mutation",
    [
        "bad_date",
        "free_paid",
        "bad_quota",
        "wrong_unit",
        "wrong_elapsed",
        "wrong_rate",
        "wrong_reset",
        "future_prior",
        "secret",
    ],
)
def test_subscription_detail_extension_keeps_plan_units_and_observed_reset_scoped(mutation):
    item = details()
    if mutation == "bad_date":
        item["presentation"]["reset_date"] = "2026-02-30"
    elif mutation == "free_paid":
        item["presentation"].update(plan="free", paid_routing="eligible")
    elif mutation == "bad_quota":
        item["presentation"]["quota_state"] = "spare"
    elif mutation == "wrong_unit":
        item["comparison"]["delta"]["unit"] = "tokens"
    elif mutation == "wrong_elapsed":
        item["comparison"]["delta"]["elapsed_seconds"] = "900"
    elif mutation == "wrong_rate":
        item["comparison"]["delta"]["burn_rate"] = "1"
    elif mutation == "wrong_reset":
        item["comparison"]["countdown"]["reset_at"] = 4000
    elif mutation == "future_prior":
        item["previous_observed_at"] = 3000
    else:
        sentinel = "SENTINEL_MUST_NOT_LEAK"
        item["presentation"]["access_token"] = sentinel
    with pytest.raises(LiveContractError) as error:
        validate_live_envelope(envelope(subscriptions=[current()], subscription_details=[item]))
    assert "SENTINEL_MUST_NOT_LEAK" not in str(error.value)


def test_nonfinite_owner_fields_and_missing_detail_shape_fail_closed():
    data = freshness()
    data["lane"]["age_s"] = "NaN"
    with pytest.raises(LiveContractError):
        validate_live_envelope(envelope(freshness=data))
    item = copy.deepcopy(details())
    del item["presentation"]["quota_state"]
    with pytest.raises(LiveContractError):
        validate_live_envelope(envelope(subscriptions=[current()], subscription_details=[item]))
