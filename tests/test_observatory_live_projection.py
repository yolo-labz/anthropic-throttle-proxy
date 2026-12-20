"""Read-only integration checks for the real live projection and collector."""

import asyncio
import copy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from anthropic_throttle_proxy.ui import observatory_live as live
from anthropic_throttle_proxy.ui.observatory_live_metrics import ProcessInputs
from anthropic_throttle_proxy.ui.observatory_live_projection import (
    PROCESS_SOURCE,
    SubscriptionComparisons,
    assemble_live,
)
from anthropic_throttle_proxy.ui.observatory_live_validation import validate_live_envelope

FIRST_SAMPLE = 1795894460
SECOND_SAMPLE = 1795895360
RESET = 1796427846
FIRST_CUT = FIRST_SAMPLE + 50
SECOND_CUT = SECOND_SAMPLE + 50


def iso(epoch):
    return datetime.fromtimestamp(epoch, UTC).isoformat().replace("+00:00", "Z")


def report(sample=FIRST_SAMPLE, used=90, *, reset=RESET, plan="pro", minutes=10080):
    window = {"usedPercent": used, "resetsAt": reset, "windowMins": minutes}
    return {
        "schema": 1,
        "generatedAt": iso(sample + 44),
        "intervalSeconds": 900,
        "registryProviders": ["codex", "zai"],
        "lanes": [
            {
                "id": "codex:a",
                "kind": "codex",
                "status": "ok",
                "sampledAt": iso(sample),
                "meters": [
                    {
                        "limitId": "codex",
                        "windows": {"primary": dict(window)},
                        **window,
                        "planType": plan,
                    }
                ],
            }
        ],
    }


def process(now):
    snapshot = {
        "version": "observatory-live-v1",
        "observed_at": now,
        "source_key": PROCESS_SOURCE,
        "generation": "1795890000",
        "samples": [
            {
                "name": "anthropic_proxy_start_time_seconds",
                "labels": {},
                "value": "1795890000",
                "kind": "gauge",
                "status": "measured",
                "observed_at": now,
                "source_key": PROCESS_SOURCE,
            },
        ],
    }
    return ProcessInputs(snapshot, {"queue_mode": "observe", "inflight": 0, "queued": 0}, (), 10)


def project(comparisons, source, now, previous=None):
    result = assemble_live(process(now), source, {}, None, previous, comparisons)
    return validate_live_envelope(result)


def test_poll_budget_preserves_complete_counter_pairs_or_explains_the_gap():
    cut = process(FIRST_CUT)
    samples = cut.snapshot["samples"]
    for i in range(119):
        samples.append(
            {
                **samples[0],
                "name": "anthropic_requests_total",
                "kind": "counter",
                "labels": {"model": f"fixture-{i}", "method": "POST", "status": "200"},
                "value": "1",
            }
        )
    extra = samples.pop()
    full = assemble_live(cut, None, {}, None, None, SubscriptionComparisons())
    # 118 model counters, the process rows and freshness fill exactly 256 slots.
    assert len(validate_live_envelope(full)["rates"]) == 244
    samples.append(extra)
    overflow = assemble_live(cut, None, {}, None, None, SubscriptionComparisons())
    (notice,) = validate_live_envelope(overflow)["rates"]
    assert notice["status"] == "unavailable" and notice["value"] is None
    assert "no subset" in notice["reason"]
    assert overflow | {"rates": full["rates"]} == full


def test_live_capture_fails_closed_if_even_the_notice_wont_fit(monkeypatch):
    from anthropic_throttle_proxy.ui import observatory_live_projection as projection

    monkeypatch.setattr(projection, "prompt_cache_measurements", lambda *_a, **_kw: [{}] * 256)
    with pytest.raises(ValueError, match="poll budget"):
        project(SubscriptionComparisons(), None, FIRST_CUT)


def only_detail(envelope):
    row = next(row for row in envelope["subscriptions"] if row["scope"].get("lane") == "codex:a")
    matches = [
        item
        for item in envelope["subscription_details"]
        if (item["source_key"], item["key"]) == (row["source_key"], row["key"])
    ]
    assert len(matches) == 1
    return matches[0]


def test_observed_pair_has_no_initial_delta_then_exact_three_points_over_nine_hundred_seconds():
    comparisons = SubscriptionComparisons()
    first = project(comparisons, report(), FIRST_CUT)
    assert only_detail(first)["comparison"]["delta"]["value"] is None
    assert only_detail(first)["previous_observed_at"] is None
    second = project(comparisons, report(SECOND_SAMPLE, 93), SECOND_CUT)
    detail = only_detail(second)
    assert detail["presentation"]["plan"] == "pro"
    assert detail["comparison"]["delta"]["value"] == "3"
    assert detail["comparison"]["delta"]["unit"] == "percentage_points"
    assert detail["comparison"]["delta"]["elapsed_seconds"] == "900"
    assert detail["previous_observed_at"] == FIRST_SAMPLE
    assert "account" not in second["subscriptions"][0]["scope"]


def test_repeated_browser_polls_keep_provider_observations_and_existing_delta():
    comparisons = SubscriptionComparisons()
    project(comparisons, report(), FIRST_CUT)
    source = report(SECOND_SAMPLE, 93)
    second = project(comparisons, source, SECOND_CUT)
    prior_delta = only_detail(second)["comparison"]["delta"]
    for offset in (10, 20, 30):
        repeated = project(comparisons, source, SECOND_CUT + offset)
        detail = only_detail(repeated)
        assert detail["comparison"]["delta"] == prior_delta
        assert detail["previous_observed_at"] == FIRST_SAMPLE
        assert repeated["subscriptions"][0]["observed_at"] == SECOND_SAMPLE
        identity = (detail["source_key"], detail["key"])
        assert comparisons.latest[identity][0]["observed_at"] == SECOND_SAMPLE
        assert comparisons.previous[identity][0]["observed_at"] == FIRST_SAMPLE
        assert len(comparisons.latest) == len(repeated["subscriptions"])


@pytest.mark.parametrize("boundary", ["reset", "plan", "window"])
def test_reset_plan_and_window_changes_start_a_new_comparison_baseline(boundary):
    comparisons = SubscriptionComparisons()
    project(comparisons, report(), FIRST_CUT)
    options = {
        "reset": {"reset": RESET + 3600},
        "plan": {"plan": "team"},
        "window": {"minutes": 300, "reset": SECOND_SAMPLE + 18000},
    }[boundary]
    changed = project(comparisons, report(SECOND_SAMPLE, 93, **options), SECOND_CUT)
    assert only_detail(changed)["comparison"]["delta"]["value"] is None
    next_cut = project(comparisons, report(SECOND_SAMPLE + 900, 94, **options), SECOND_CUT + 900)
    assert only_detail(next_cut)["comparison"]["delta"]["value"] == "1"
    assert only_detail(next_cut)["comparison"]["delta"]["elapsed_seconds"] == "900"


def test_source_disappearance_clears_previous_observations_before_a_returned_source():
    comparisons = SubscriptionComparisons()
    project(comparisons, report(), FIRST_CUT)
    project(comparisons, report(SECOND_SAMPLE, 93), SECOND_CUT)
    missing = project(comparisons, None, SECOND_CUT + 10)
    assert all(row["used_percent"] is None for row in missing["subscriptions"])
    assert all(
        row["comparison"]["delta"]["value"] is None for row in missing["subscription_details"]
    )
    resumed = project(comparisons, report(SECOND_SAMPLE + 900, 94), SECOND_CUT + 900)
    assert only_detail(resumed)["comparison"]["delta"]["value"] is None
    assert only_detail(resumed)["previous_observed_at"] is None
    next_cut = project(comparisons, report(SECOND_SAMPLE + 1800, 95), SECOND_CUT + 1800)
    assert only_detail(next_cut)["comparison"]["delta"]["value"] == "1"


def test_ttl_and_missing_metric_states_validate_without_fabricating_cache_or_rates():
    comparisons = SubscriptionComparisons()
    initial = project(comparisons, report(), FIRST_CUT)
    row = initial["subscriptions"][0]
    source_key = f"{row['source_key']}:{row['key']}"
    policy = initial["freshness"][source_key]["policy"]
    assert policy["basis"] == "lane_report" and policy["ttl_s"] == "1800"
    assert policy["stale_if"] == "age > ttl"
    assert initial["freshness"]["provider-prompt-cache-expiry"]["status"] == "unavailable"
    assert all(row["value"] is None for row in initial["cache"])
    assert initial["history"] == []
    stale = project(comparisons, report(), FIRST_SAMPLE + 1801)
    assert stale["subscriptions"][0]["status"] == "stale"
    assert only_detail(stale)["comparison"]["delta"]["status"] == "stale"
    assert stale["freshness"][source_key]["status"] == "stale"
    assert stale["subscriptions"][0]["used_percent"] == "90"


def test_retained_reset_does_not_turn_into_a_new_zero_observation():
    comparisons = SubscriptionComparisons()
    old = report(FIRST_SAMPLE, 90, reset=FIRST_SAMPLE + 100)
    project(comparisons, old, FIRST_CUT)
    expired = project(comparisons, old, FIRST_SAMPLE + 101)
    row = expired["subscriptions"][0]
    assert row["used_percent"] == "90"
    assert row["observed_at"] == FIRST_SAMPLE
    assert only_detail(expired)["comparison"]["delta"]["value"] is None
    assert only_detail(expired)["comparison"]["countdown"]["phase"] == "reset-pending"


def test_retained_oauth_view_never_reads_or_refreshes_credentials(monkeypatch):
    cached = {"fetched_at": 123, "usage": {"kept": "opaque test data"}}
    monkeypatch.setattr(live.accounts, "parse_spec", lambda _: [("fixture", "retained-key")])
    monkeypatch.setattr(live.accounts, "_endpoint_cache", {"retained-key": cached})

    def forbidden(*_args, **_kwargs):
        raise AssertionError("credential or provider I/O during retained cache read")

    monkeypatch.setattr(live.accounts, "_read_token", forbidden)
    refresh = AsyncMock(side_effect=forbidden)
    request = AsyncMock(side_effect=forbidden)
    monkeypatch.setattr(live.accounts, "refresh_endpoint", refresh)
    monkeypatch.setattr(live.accounts, "_get_json", request)
    assert live._oauth_observations() == {"fixture": cached}
    refresh.assert_not_called()
    request.assert_not_called()


async def test_live_collector_coalesces_reads_without_relabeling_cached_provider_time(monkeypatch):
    clock = {"wall": FIRST_CUT, "monotonic": 1000.0}
    state = {"report": report()}
    calls = {"retained": 0, "process": 0, "oauth": 0}

    def retained():
        calls["retained"] += 1
        return copy.deepcopy(state["report"]), None

    def sampled(*, source_key, observed_at):
        calls["process"] += 1
        assert source_key == PROCESS_SOURCE and observed_at == clock["wall"]
        return process(observed_at)

    def oauth():
        calls["oauth"] += 1
        return {}

    monkeypatch.setattr(
        live,
        "time",
        SimpleNamespace(time=lambda: clock["wall"], monotonic=lambda: clock["monotonic"]),
    )
    monkeypatch.setattr(live, "_retained_sources", retained)
    monkeypatch.setattr(live, "collect_process_inputs", sampled)
    monkeypatch.setattr(live, "_oauth_observations", oauth)
    collector = live.LiveCollector()
    batch = await asyncio.gather(*(collector() for _ in range(8)))
    assert calls == {"retained": 1, "process": 1, "oauth": 1}
    assert all(item is batch[0] for item in batch)
    first = validate_live_envelope(batch[0])
    assert only_detail(first)["comparison"]["delta"]["value"] is None

    clock.update(wall=FIRST_CUT + 5, monotonic=1005.0)
    assert await collector() is batch[0]
    assert calls["retained"] == 1
    clock.update(wall=FIRST_CUT + 10, monotonic=1010.0)
    unchanged = validate_live_envelope(await collector())
    assert only_detail(unchanged)["comparison"]["delta"]["value"] is None
    assert unchanged["subscriptions"][0]["observed_at"] == FIRST_SAMPLE

    state["report"] = report(SECOND_SAMPLE, 93)
    clock.update(wall=SECOND_CUT, monotonic=1900.0)
    changed = validate_live_envelope(await collector())
    assert only_detail(changed)["comparison"]["delta"]["value"] == "3"
    clock.update(wall=SECOND_CUT + 10, monotonic=1910.0)
    repeated = validate_live_envelope(await collector())
    assert only_detail(repeated)["comparison"]["delta"]["value"] == "3"
    assert only_detail(repeated)["previous_observed_at"] == FIRST_SAMPLE
    assert repeated["subscriptions"][0]["observed_at"] == SECOND_SAMPLE
    assert calls == {"retained": 4, "process": 4, "oauth": 4}
