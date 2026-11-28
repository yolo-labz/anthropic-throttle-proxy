import pytest

from anthropic_throttle_proxy.ratelimit import _parse_sse_usage
from anthropic_throttle_proxy.ui.observatory_live_cache import prompt_cache_measurements


def snapshot(kinds, *, ts=100, source="fixture-gateway", generation="fixture-boot", model="m"):
    return {
        "version": "observatory-live-v1",
        "observed_at": ts,
        "source_key": source,
        "generation": generation,
        "samples": [
            {
                "name": "anthropic_tokens_total",
                "labels": {"kind": kind, "model": model},
                "value": value,
                "kind": "counter",
                "status": "measured",
                "observed_at": ts,
                "source_key": source,
            }
            for kind, value in kinds.items()
        ],
    }


def measure(current, previous=None, *, now=101, model="m"):
    return {
        row["key"].rsplit("/", 1)[-1]: row
        for row in prompt_cache_measurements(current, previous=previous, now_epoch=now)
        if row["scope"] == {"model": model}
    }


def values(rows, *keys):
    return [rows[key]["value"] for key in keys]


def test_disjoint_input_kinds_and_output_already_include_reasoning():
    rows = measure(
        snapshot(
            {
                "input": "120",
                "cache_read": "60",
                "cache_creation": "20",
                "output": "19",
                "reasoning": "7",
            }
        )
    )
    assert values(rows, "input", "cache_read", "cache_creation", "input_total", "output") == [
        "120",
        "60",
        "20",
        "200",
        "19",
    ]
    assert values(rows, "read_share", "source_age") == ["30", "1"]
    assert rows["read_share"]["unit"] == "percent" and rows["read_share"]["kind"] == "ratio"
    assert rows["input"]["kind"] == "counter"
    assert rows["source_age"]["kind"] == "duration" and rows["source_age"]["unit"] == "seconds"
    assert rows["input_total"]["status"] == "measured" and "reasoning" not in rows


def test_real_usage_parser_kinds_map_without_adding_reasoning_or_cached_input_twice():
    sse = (
        b'data: {"usage":{"prompt_tokens":14,"completion_tokens":5,'
        b'"prompt_tokens_details":{"cached_tokens":6},'
        b'"completion_tokens_details":{"reasoning_tokens":3}}}\n\n'
        b'data: {"usage":{"input_tokens":2,"cache_read_input_tokens":4,'
        b'"cache_creation_input_tokens":3,"output_tokens":1}}\n\n'
    )
    # Mirror the actual counter writer: it doesn't create a series for zero.
    counts = {k: str(n) for k, n in _parse_sse_usage(sse).items() if n > 0}
    rows = measure(snapshot(counts))
    assert values(rows, "input", "cache_read", "cache_creation", "input_total", "output") == [
        "10",
        "10",
        "3",
        "23",
        "6",
    ]
    assert rows["read_share"]["value"] == "43.478261"
    assert "Rounded" in rows["read_share"]["reason"]


def test_absent_creation_keeps_exact_values_unknown_and_reports_only_safe_bounds():
    rows = measure(snapshot({"input": "2", "cache_read": "1"}))
    assert values(
        rows,
        "cache_creation",
        "input_total",
        "read_share",
        "input_lower_bound",
        "read_share_upper_bound",
    ) == [None, None, None, "3", "33.333334"]
    assert rows["cache_creation"]["status"] == "unknown"
    assert "upper bound" in rows["read_share_upper_bound"]["label"]
    without_read = measure(snapshot({"input": "2", "cache_creation": "0"}))
    assert values(without_read, "cache_read", "read_share", "read_share_upper_bound") == [None] * 3


def test_all_reported_zero_is_measured_but_zero_denominator_is_not_a_share():
    data = {"input": "0", "cache_read": "0", "cache_creation": "0", "output": "0"}
    rows = measure(snapshot(data), snapshot(data, ts=90))
    assert values(rows, "input_total", "delta_input_total", "read_share", "delta_read_share") == [
        "0",
        "0",
        None,
        None,
    ]
    assert rows["input_total"]["status"] == rows["delta_input_total"]["status"] == "measured"
    assert rows["read_share"]["status"] == "unknown"


def test_compatible_delta_uses_exact_counter_subtraction_and_the_delta_denominator():
    data = snapshot(
        {"input": "9007199254740995", "cache_read": "40", "cache_creation": "10", "output": "9"}
    )
    prior = snapshot(
        {"input": "9007199254740993", "cache_read": "37", "cache_creation": "9", "output": "9"},
        ts=90,
    )
    rows = measure(data, prior)
    assert values(
        rows,
        "input_total",
        "delta_input",
        "delta_cache_read",
        "delta_input_total",
        "delta_read_share",
        "delta_output",
        "delta_interval",
    ) == ["9007199254741045", "2", "3", "6", "50", "0", "10"]
    assert rows["delta_input"]["observed_at"] == 100 and rows["delta_input"]["status"] == "measured"


@pytest.mark.parametrize(
    "previous_changes",
    [
        {"source": "other-source"},
        {"generation": "other-boot"},
        {"generation": None},
        {"ts": 100},
        {"ts": 110},
        {"model": "another-model"},
    ],
)
def test_incompatible_prior_never_yields_a_delta(previous_changes):
    old = snapshot({"input": "4"}, **({"ts": 90} | previous_changes))
    rows = measure(snapshot({"input": "7"}), old)
    assert values(rows, "input", "delta_input", "delta_input_total", "delta_read_share") == [
        "7",
        None,
        None,
        None,
    ]


def test_a_counter_reset_invalidates_all_deltas_for_that_model():
    rows = measure(
        snapshot({"input": "5", "cache_read": "9"}),
        snapshot({"input": "6", "cache_read": "8"}, ts=90),
    )
    assert values(rows, "input", "cache_read", "delta_input", "delta_cache_read") == [
        "5",
        "9",
        None,
        None,
    ]
    assert "decreased" in rows["delta_cache_read"]["reason"]


def test_new_series_is_not_assumed_zero_at_the_previous_collection():
    rows = measure(
        snapshot({"input": "5", "cache_read": "2", "cache_creation": "1"}),
        snapshot({"input": "2", "cache_read": "1"}, ts=90),
    )
    assert values(
        rows,
        "delta_input",
        "delta_cache_read",
        "delta_cache_creation",
        "delta_input_total",
        "delta_input_lower_bound",
        "delta_read_share",
        "delta_read_share_upper_bound",
    ) == ["3", "1", None, None, "4", None, "25"]


@pytest.mark.parametrize(
    "change",
    [
        {"value": None},
        {"value": "NaN"},
        {"value": "Infinity"},
        {"value": "-1"},
        {"value": "1.2"},
        {"value": "1_000"},
        {"value": 4},
        {"status": "stale"},
        {"kind": "gauge"},
        {"observed_at": 99},
        {"source_key": "other-source"},
    ],
)
def test_non_admitted_observation_is_not_a_count(change):
    current = snapshot({"input": "9", "cache_read": "2"})
    current["samples"][0].update(change)
    rows = measure(current)
    assert values(rows, "input", "cache_read", "input_total") == [None, "2", None]


def test_never_relabels_or_joins_other_metric_labels_and_rejects_duplicate_series():
    current = snapshot({"input": "9", "cache_read": "2"})
    input_sample = current["samples"][0]
    current["samples"] += [
        input_sample,
        {**input_sample, "labels": {**input_sample["labels"], "account": "other"}},
    ]
    rows = measure(current)
    assert values(rows, "input", "cache_read", "input_total") == [None, "2", None]
    assert set(rows["input"]["scope"]) == {"model"}


def test_missing_family_is_explicit_unknown_not_an_invented_model_or_unhealthy_cache():
    current = snapshot({})
    current["samples"] = [{"name": "anthropic_inflight", "labels": {}, "value": "0"}]
    (unknown,) = prompt_cache_measurements(current, now_epoch=101)
    assert unknown["scope"] == {} and unknown["status"] == "unknown" and unknown["value"] is None
    assert "No prompt-cache token samples" in unknown["reason"]


def test_age_is_collection_age_not_a_stale_feed_decision_or_provider_expiry():
    rows = measure(snapshot({"input": "4"}, ts=100.25), now=216_100.75)
    assert values(rows, "source_age", "input") == ["216000.5", "4"]
    assert rows["source_age"]["status"] == "measured"
    assert all(
        not any(forbidden in key for forbidden in ("stale", "expiry", "occupancy")) for key in rows
    )


def test_future_snapshot_cannot_prove_a_current_sample_or_age():
    rows = measure(snapshot({"input": "4"}, ts=102), now=101)
    assert values(rows, "source_age", "input", "input_total") == [None, None, None]
