"""Live v1 row identity uses the labels of the existing source shapes."""

import json

import pytest

from anthropic_throttle_proxy.ui.observatory_live_scope import scope_identity

ACCOUNT_METRIC = "anthropic_account_usage_fraction"
USAGE_COUNTER = "anthropic_tokens_total"


def test_existing_account_label_and_window_are_preserved():
    row = scope_identity(
        "proxy-a:oauth", ACCOUNT_METRIC, "fraction", {"account": "Plan A", "window": "5h"}
    )

    assert row is not None
    assert row["scope"] == {"account": "Plan A", "window": "5h"}
    assert row["source_key"] == "proxy-a:oauth"
    assert row["unit"] == "fraction"
    assert "Plan A" in row["label"] and "5h" in row["label"]


def test_source_and_unit_and_scope_are_distinct_series_namespaces():
    labels = {"provider": "Anthropic", "account": "A", "model": "model-a", "window": "5h"}
    cases = [
        ("oauth-a", "usage", "percent", labels),
        ("oauth-b", "usage", "percent", labels),
        ("oauth-a", "usage", "fraction", labels),
        ("oauth-a", "usage", "percent", labels | {"account": "a"}),
        ("oauth-a", "usage", "percent", labels | {"window": "7d"}),
        ("oauth-a", "usage", "percent", labels | {"model": "model-b"}),
        ("oauth-a", "usage", "percent", labels | {"provider": "another"}),
        ("oauth-a", "reset_at", "percent", labels),
    ]
    keys = [scope_identity(*args)["key"] for args in cases]

    assert len(set(keys)) == len(cases)
    assert (
        scope_identity("oauth-a", "usage", "percent", dict(reversed(list(labels.items()))))["key"]
        == keys[0]
    )
    assert all("oauth-a" not in key and "model-a" not in key for key in keys)


def test_existing_rate_unit_is_kept_exact_and_does_not_merge_with_token_count():
    rate = scope_identity("history-ring", "input", "tokens/s", {})
    count = scope_identity("history-ring", "input", "tokens", {})

    assert rate["unit"] == "tokens/s"
    assert rate["key"] != count["key"]
    assert scope_identity("history-ring", "input", "tokens/../../s", {}) is None


def test_admitted_existing_identity_and_separate_display_label():
    row = scope_identity(
        "account-cache",
        "usage",
        "percent",
        {"provider": "Anthropic", "account": "Plan.Owner@example.test", "window": "7d"},
        account_label="Plan A (Work)",
    )
    renamed = scope_identity(
        "account-cache",
        "usage",
        "percent",
        row["scope"],
        account_label="Plan A (Renamed)",
    )

    assert row["scope"]["account"] == "Plan.Owner@example.test"
    assert "Plan A (Work)" in row["label"]
    assert "Plan.Owner@example.test" not in row["label"]
    assert renamed["key"] == row["key"]


def test_external_mirror_carries_lane_family_meter_not_inferred_account_or_provider():
    labels = {"lane": "codex:b", "family": "openai", "meter": "codex"}
    row = scope_identity("lane-report", "subscription_lane_used_percent", "percent", labels)

    assert row["scope"] == labels
    assert "codex:b" in row["label"]
    other_meter = scope_identity(
        "lane-report", "subscription_lane_used_percent", "percent", labels | {"meter": "weekly"}
    )
    assert other_meter["key"] != row["key"]


def test_token_counter_kinds_are_not_merged_or_serialized_as_account_scope():
    labels = {
        "model": "claude-example",
        "pane": "1",
        "workspace": "work",
        "lane": "not-a-token-label",
    }
    rows = [
        scope_identity("proxy-a", USAGE_COUNTER, "tokens", labels | {"kind": kind})
        for kind in ("input", "output", "cache_read", "cache_creation")
    ]

    assert len({row["key"] for row in rows}) == 4
    assert all(row["scope"] == {"model": "claude-example"} for row in rows)
    assert "cache_read" in rows[2]["label"]
    assert scope_identity("proxy-a", USAGE_COUNTER, "tokens", labels) is None


def test_only_approved_dimensions_are_serialized_and_keep_provenance():
    labels = {
        "account": "Plano São Paulo / Team #2",
        "window": "7d",
        "authorization": "fixture-only-header",
        "api_key": "fixture-only-key",
        "bearer_id": "deadbeef",
        "credential": {"path": "/private/source"},
        "email": "unselected@example.test",
        "cookie": "fixture-only-cookie",
        "verified": "true",
    }
    row = scope_identity("oauth-cache", ACCOUNT_METRIC, "fraction", labels)
    clean = scope_identity(
        "oauth-cache", ACCOUNT_METRIC, "fraction", {"account": labels["account"], "window": "7d"}
    )

    assert row == clean
    assert set(row) == {"key", "label", "unit", "scope", "source_key"}
    assert row["scope"]["account"] == "Plano São Paulo / Team #2"
    output = json.dumps(row)
    for secret in (
        "fixture-only",
        "deadbeef",
        "/private/source",
        "unselected@example.test",
        "verified",
    ):
        assert secret not in output


@pytest.mark.parametrize(
    "value",
    [
        "Bearer fixture-secret",
        "sk-ant-fixture",
        "abc sk-proj-fixture",
        "https://user:pw@host.test/path",
        "<script>alert(1)</script>",
        "a\nb",
        "a\u202eb",
        "ghp_fixture",
        "api_key=hypothetical",
        "a.b.c=" + "x" * 142,
    ],
)
def test_unsafe_selected_account_value_fails_without_a_fallback_identity(value):
    assert (
        scope_identity("cache", ACCOUNT_METRIC, "fraction", {"account": value, "window": "5h"})
        is None
    )


@pytest.mark.parametrize(
    ("source", "signal", "unit"),
    [
        ("Bearer fixture", "usage", "percent"),
        ("https://host.test", "usage", "percent"),
        ("cache", "sk-proj-fixture", "percent"),
        ("cache", "usage", "api_key=fixture"),
    ],
)
def test_credential_like_routing_and_unit_values_are_not_serialized(source, signal, unit):
    assert scope_identity(source, signal, unit, {}) is None


def test_missing_family_labels_fail_instead_of_conflating_accounts_or_meters():
    assert (
        scope_identity("cache", ACCOUNT_METRIC, "fraction", {"window": "7d", "pane": "A"}) is None
    )
    assert (
        scope_identity(
            "cache", "anthropic_account_scoped_utilization", "fraction", {"account": "A"}
        )
        is None
    )
    assert (
        scope_identity(
            "cache",
            "subscription_lane_used_percent",
            "percent",
            {"lane": "codex:b", "family": "openai"},
        )
        is None
    )


def test_generic_process_scope_stays_empty_and_per_bearer_mirror_is_not_collapsed():
    row = scope_identity(
        "proxy-a", "anthropic_inflight", "requests", {"bearer": "abcd", "pane": "p1"}
    )

    assert row["scope"] == {}
    assert (
        scope_identity("proxy-a", "anthropic_inflight_per_bearer", "requests", {"bearer": "abcd"})
        is None
    )
    assert (
        scope_identity("proxy-a", "anthropic_queued_per_bearer", "requests", {"bearer": "abcd"})
        is None
    )


def test_no_credential_like_account_display_override():
    labels = {"account": "A", "window": "5h"}
    assert scope_identity(
        "cache", ACCOUNT_METRIC, "fraction", labels, account_label="Bearer fiction"
    ) == scope_identity("cache", ACCOUNT_METRIC, "fraction", labels)
