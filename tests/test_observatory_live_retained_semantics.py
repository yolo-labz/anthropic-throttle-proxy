"""Assembler regressions for source-local cache intervals and retained OAuth freshness."""

from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from anthropic_throttle_proxy import accounts
from anthropic_throttle_proxy.ui import observatory_live as live
from anthropic_throttle_proxy.ui.observatory_live_metrics import ProcessInputs, parse_prometheus
from anthropic_throttle_proxy.ui.observatory_live_projection import (
    PROCESS_SOURCE,
    SubscriptionComparisons,
    assemble_live,
)
from anthropic_throttle_proxy.ui.observatory_live_validation import validate_live_envelope

NOW = 1_795_895_409
STARTED = NOW - 3_600
ACCOUNT = "retained-fixture-account"


def process(now=NOW, *, counts=None, started=STARTED):
    lines = [
        f"anthropic_proxy_start_time_seconds {started}",
        "anthropic_inflight 0",
        "anthropic_queued 0",
    ]
    for kind, value in (counts or {}).items():
        lines.append(f'anthropic_tokens_total{{model="retained-fixture",kind="{kind}"}} {value}')
    snapshot = parse_prometheus("\n".join(lines), source_key=PROCESS_SOURCE, observed_at=now)
    return ProcessInputs(snapshot, {"queue_mode": "observe", "inflight": 0, "queued": 0}, (), 10)


def project(current, *, previous=None, oauth=None, comparisons=None):
    return validate_live_envelope(
        assemble_live(
            current,
            None,
            oauth or {},
            None,
            previous,
            comparisons if comparisons is not None else SubscriptionComparisons(),
        )
    )


def cache_rows(envelope):
    return {row["key"].rsplit("/", 1)[1]: row for row in envelope["cache"]}


def oauth_entry(fetched, short=0.25, long=0.50):
    return {
        ACCOUNT: {
            "fetched": fetched,
            "usage": {
                "util_5h": short,
                "reset_5h": NOW + 10_000,
                "util_7d": long,
                "reset_7d": NOW + 20_000,
            },
        }
    }


@pytest.fixture(autouse=True)
def no_provider_or_credential_io(monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("Pure retained-source assembly attempted credential/provider I/O")

    monkeypatch.setattr(accounts, "_read_token", forbidden)
    monkeypatch.setattr(accounts, "refresh_endpoint", AsyncMock(side_effect=forbidden))
    monkeypatch.setattr(accounts, "_get_json", AsyncMock(side_effect=forbidden))


def test_adjacent_prompt_cache_counters_reconcile_exact_interval_and_read_share():
    before = process(NOW - 10, counts={"input": 90, "cache_read": 40, "cache_creation": 5})
    current = process(counts={"input": 100, "cache_read": 50, "cache_creation": 10})
    rows = cache_rows(project(current, previous=before.snapshot))
    expected = {
        "delta_input": ("10", "tokens"),
        "delta_cache_read": ("10", "tokens"),
        "delta_cache_creation": ("5", "tokens"),
        "delta_input_total": ("25", "tokens"),
        "delta_read_share": ("40", "percent"),
        "delta_interval": ("10", "seconds"),
    }
    for key, (value, unit) in expected.items():
        assert rows[key]["status"] == "measured"
        assert rows[key]["value"] == value
        assert rows[key]["unit"] == unit
        assert rows[key]["observed_at"] == NOW
    assert rows["input_total"]["value"] == "160"
    assert rows["delta_output"]["status"] == "unknown"
    assert rows["delta_output"]["value"] is None


@pytest.mark.parametrize("gap,reset", [(10, True), (30, False), (31, False)])
def test_prompt_cache_comparison_is_unknown_after_generation_reset_or_sampling_gap(gap, reset):
    before = process(
        NOW - gap,
        counts={"input": 90, "cache_read": 40, "cache_creation": 5},
        started=STARTED - 3_600 if reset else STARTED,
    )
    current = process(counts={"input": 100, "cache_read": 50, "cache_creation": 10})
    rows = cache_rows(project(current, previous=before.snapshot))
    for key in (
        "delta_input",
        "delta_cache_read",
        "delta_cache_creation",
        "delta_input_total",
        "delta_read_share",
        "delta_interval",
    ):
        assert rows[key]["status"] == "unknown"
        assert rows[key]["value"] is None
        assert rows[key]["reason"]
    # The reset/gap invalidates the comparison, not the actual current counters.
    assert rows["input"]["status"] == "measured"
    assert rows["input"]["value"] == "100"
    assert rows["input_total"]["value"] == "160"


def test_prompt_cache_twenty_nine_second_adjacent_cut_keeps_its_actual_interval():
    before = process(NOW - 29, counts={"input": 90, "cache_read": 40, "cache_creation": 5})
    current = process(counts={"input": 100, "cache_read": 50, "cache_creation": 10})
    rows = cache_rows(project(current, previous=before.snapshot))
    assert rows["delta_input_total"]["value"] == "25"
    assert rows["delta_read_share"]["value"] == "40"
    assert rows["delta_interval"]["value"] == "29"
    assert rows["delta_interval"]["status"] == "measured"


def test_retained_oauth_age_one_hundred_is_stale_across_rows_cards_details_and_freshness():
    comparisons = SubscriptionComparisons()
    project(
        process(NOW - 100),
        oauth=oauth_entry(NOW - 110, 0.20, 0.45),
        comparisons=comparisons,
    )
    envelope = project(
        process(),
        oauth=oauth_entry(NOW - 100),
        comparisons=comparisons,
    )
    details = {(row["source_key"], row["key"]): row for row in envelope["subscription_details"]}
    cards = {(row["source_key"], row["key"]): row for row in live._subscription_cards(envelope)}
    assert len(envelope["subscriptions"]) == 2
    for row in envelope["subscriptions"]:
        window = row["scope"]["window"]
        assert row["used_percent"] == {"5h": "25", "7d": "50"}[window]
        assert row["observed_at"] == NOW - 100
        assert row["status"] == "stale"
        identity = (row["source_key"], row["key"])
        freshness = envelope["freshness"][":".join(identity)]
        assert freshness["status"] == "stale"
        assert freshness["age_s"] == "100"
        assert freshness["within_retention"] is True
        assert freshness["policy"] == {
            "basis": "oauth_endpoint",
            "ttl_s": "90",
            "stale_if": "age >= ttl",
            "retention_s": "1800",
        }
        comparison = details[identity]["comparison"]
        assert comparison["countdown"]["status"] == "stale"
        # A retained scheduled reset stays inspectable, but its status is stale.
        assert (
            comparison["countdown"]["remaining_seconds"]
            == {
                "5h": "10000",
                "7d": "20000",
            }[window]
        )
        assert comparison["countdown"]["reset_at"] == row["reset_at"]
        assert comparison["countdown"]["reason"]
        assert comparison["delta"]["status"] == "stale"
        assert comparison["delta"]["value"] is None
        card = cards[identity]
        assert card["status"] == "stale"
        assert card["used_percent"] == Decimal(row["used_percent"])
        assert card["reset_epoch"] is None
        assert card["live_key"] is None
        assert card["delta"] is None
        assert "stale" in card["countdown"].casefold()


@pytest.mark.parametrize("age,expected", [(89, "measured"), (90, "stale")])
def test_oauth_freshness_uses_ninety_second_boundary_not_retention(age, expected):
    envelope = project(process(), oauth=oauth_entry(NOW - age))
    cards = live._subscription_cards(envelope)
    for row, card in zip(envelope["subscriptions"], cards, strict=True):
        assert row["status"] == expected
        assert card["status"] == expected
        assert row["used_percent"] in {"25", "50"}
        freshness = envelope["freshness"][f"{row['source_key']}:{row['key']}"]
        assert freshness["status"] == expected
        assert freshness["within_retention"] is True
