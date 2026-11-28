"""Check frozen observatory-live-v1 rates and the existing process-local ring."""

import json
from copy import deepcopy
from decimal import Decimal, localcontext

import pytest

from anthropic_throttle_proxy import history
from anthropic_throttle_proxy.ui.observatory_live_rates import counter_measurements, history_series

REQUESTS = "anthropic_requests_total"
TOKENS = "anthropic_tokens_total"
RETRIES = "anthropic_upstream_retries_total"
HTTP = {"method": "POST", "status": "200", "model": "fixture-model"}


def sample(
    value, ts, *, name=REQUESTS, labels=None, kind="counter", status="measured", source="p1"
):
    return dict(
        name=name,
        labels=HTTP if labels is None else labels,
        value=value,
        kind=kind,
        status=status,
        observed_at=ts,
        source_key=source,
    )


def snap(ts, *samples, source="p1", generation="1800000000.125"):
    return dict(
        version="observatory-live-v1",
        observed_at=ts,
        source_key=source,
        generation=generation,
        samples=list(samples),
    )


def measures(before, after, max_gap=20):
    return counter_measurements(before, after, max_gap_seconds=max_gap)


def selected(rows, kind, term):
    return [row for row in rows if row["kind"] == kind and term in row["label"]]


def test_exact_distinct_delta_and_elapsed_rate_use_real_timestamps():
    a, b = 1800000001.25, 1800000013.75
    old, new = "9007199254740993", "9007199254741013"
    first = snap(a, sample(old, a))
    last = snap(b, sample(new, b, labels=dict(reversed(tuple(HTTP.items())))))
    before = deepcopy((first, last))
    with localcontext() as ctx:
        ctx.prec = 2
        rows = measures(first, last)
    (count,) = selected(rows, "count", "HTTP 2xx")
    (rate,) = selected(rows, "rate", "HTTP 2xx")
    assert count["value"] == "20" and count["unit"] == "requests"
    assert rate["value"] == "1.6" and rate["unit"] == "requests/s"
    assert rate["status"] == "measured" and rate["reason"] is None
    assert rate["source_key"] == "p1" and rate["observed_at"] == b
    assert rate["scope"] == {"model": "fixture-model"} and rate["key"] != count["key"]
    assert before == (first, last)
    json.dumps(rows, allow_nan=False)


def test_success_error_retry_and_physical_attempts_are_distinct():
    a, b = 1800000001, 1800000011
    failed = dict(HTTP, status="429")
    first = snap(
        a, sample("5", a), sample("8", a, labels=failed), sample("1", a, name=RETRIES, labels={})
    )
    last = snap(
        b, sample("5", b), sample("18", b, labels=failed), sample("3", b, name=RETRIES, labels={})
    )
    rows = measures(first, last)
    assert selected(rows, "rate", "HTTP 2xx")[0]["value"] == "0"
    assert selected(rows, "rate", "HTTP 429")[0]["value"] == "1"
    (retry,) = selected(rows, "rate", "Upstream retries")
    (physical,) = selected(rows, "rate", "Physical upstream attempts")
    assert retry["value"] == "0.2" and retry["unit"] == "retries/s"
    assert physical["value"] is None and physical["status"] == "unknown"
    assert "not emitted" in physical["reason"]


def test_recurring_rate_marks_rounding_without_rounding_exact_delta():
    a, b = 1800000001, 1800000013
    rows = measures(snap(a, sample("5.0", a)), snap(b, sample("8.0", b)))
    assert selected(rows, "rate", "HTTP 2xx")[0]["value"] == "0.25"
    rows = measures(snap(a, sample("5.0", a)), snap(b, sample("9.0", b)))
    (rate,) = selected(rows, "rate", "HTTP 2xx")
    assert selected(rows, "count", "HTTP 2xx")[0]["value"] == "4"
    assert Decimal(rate["value"]) == Decimal("0.3333333333333333333333333333")
    assert "round" in rate["reason"].lower()


@pytest.mark.parametrize(
    ("mode", "reason"),
    [
        ("missing_prior", "previous snapshot"),
        ("missing_sample", "missing counter sample"),
        ("wrong_labels", "missing counter sample"),
        ("source", "source changed"),
        ("generation", "process generation"),
        ("no_generation", "process generation"),
        ("after_gap", "sampling gap"),
        ("same_time", "window"),
        ("reversed_time", "window"),
        ("mixed_sample_ts", "sample timestamps"),
        ("absent_sample_ts", "sample timestamps"),
        ("different_sample_source", "sample source"),
        ("counter_decrease", "decreased"),
        ("not_measured", "not measured"),
        ("not_counter", "not a counter"),
        ("multiple_same_label", "duplicate counter"),
        ("bad_value", "nonnegative integer"),
        ("no_gap_policy", "gap bound"),
        ("different_version", "snapshot version"),
    ],
)
def test_incompatible_rate_pairs_stay_unknown(mode, reason):
    a, b = 1800000001, 1800000011
    if mode in {"after_gap", "same_time", "reversed_time"}:
        b = {"after_gap": a + 20, "same_time": a, "reversed_time": a - 10}[mode]
    first = snap(a, sample("2", a))
    last = snap(b, sample("3", b))
    if mode == "missing_prior":
        first = None
    elif mode == "missing_sample":
        first["samples"] = []
    elif mode == "wrong_labels":
        last["samples"][0]["labels"] = dict(HTTP, model="another-model")
    elif mode == "source":
        last["source_key"] = "p2"
    elif mode in {"generation", "no_generation"}:
        last["generation"] = "restarted" if mode == "generation" else None
    elif mode == "different_version":
        first["version"] = "daily-export"
    elif mode in {"mixed_sample_ts", "absent_sample_ts"}:
        first["samples"][0]["observed_at"] = a + 1 if mode == "mixed_sample_ts" else None
    elif mode == "different_sample_source":
        first["samples"][0]["source_key"] = "p2"
    elif mode == "counter_decrease":
        last["samples"][0]["value"] = "1"
    elif mode == "not_measured":
        first["samples"][0]["status"] = "stale"
    elif mode == "not_counter":
        first["samples"][0]["kind"] = "gauge"
    elif mode == "multiple_same_label":
        first["samples"].append(sample("99", a))
    elif mode == "bad_value":
        last["samples"][0]["value"] = "-1"
    rows = selected(
        measures(first, last, max_gap=None if mode == "no_gap_policy" else 20), "rate", "HTTP 2xx"
    )
    assert rows
    assert all(
        row["value"] is None and row["status"] == "unknown" and reason in row["reason"]
        for row in rows
    )


@pytest.mark.parametrize("value", ["1e" + "9" * 25, "NaN", "Infinity", "0.01", 3, True])
def test_noninteger_or_malformed_values_are_unknown_without_raising(value):
    a, b = 1800000001, 1800000011
    (rate,) = selected(
        measures(snap(a, sample("2", a)), snap(b, sample(value, b))), "rate", "HTTP 2xx"
    )
    assert rate["status"] == "unknown" and rate["value"] is None


def test_missing_families_and_unapproved_labels_never_become_rates():
    a, b = 1800000001, 1800000011
    extra_label = dict(HTTP, bearer="fixture-secret")
    rows = measures(
        snap(a, sample("2", a, labels=extra_label)), snap(b, sample("3", b, labels=extra_label))
    )
    assert selected(rows, "rate", "successful requests")[0]["status"] == "unknown"
    assert selected(rows, "rate", "Accounted tokens")[0]["status"] == "unknown"
    assert "fixture-secret" not in json.dumps(rows)


def test_token_kinds_are_not_combined_and_model_scopes_do_not_collide():
    a, b = 1800000001, 1800000011
    labels = [
        {"model": "alpha", "kind": "input"},
        {"model": "alpha", "kind": "cache_read"},
        {"model": "beta", "kind": "input"},
    ]
    first = snap(a, *(sample("10", a, name=TOKENS, labels=label) for label in labels))
    last = snap(
        b,
        *(
            sample(str(n), b, name=TOKENS, labels=label)
            for n, label in zip((10, 70, 20), labels, strict=True)
        ),
    )
    rates = selected(measures(first, last), "rate", "Accounted tokens")
    assert {row["value"] for row in rates} == {"0", "6", "1"}
    assert {row["scope"]["model"] for row in rates} == {"alpha", "beta"}
    assert len(set(row["key"] for row in rates)) == 3


def point(t, *, served=3, errors=1):
    return history.Point(t, served, errors, 0, 0, 3, None, None)


def measured_history(points, *, generation="g1"):
    return history_series(points, source_key="p1", generation=generation)


def test_actual_ring_intervals_use_close_times_not_nominal_bucket_width():
    start = 1800000001.25
    history.reset()
    try:
        history.record(0, 0, 1, now=start)
        history.observe(429, 0.2)
        history.observe(500, 0.1)
        history.observe(200, 0.1)
        history.record(0, 0, 1, now=start + 12.5)
        history.record(0, 0, 1, now=start + 22.5)
        finished, pushback = measured_history(history.series())
    finally:
        history.reset()
    assert "Finalized" in finished["label"] and "success" not in finished["label"].lower()
    assert finished["source_key"] == "p1" and finished["scope"] == {}
    assert [p["ts"] for p in finished["points"]] == [start, start + 12.5, start + 22.5]
    assert [p["value"] for p in finished["points"]] == [None, "0.24", "0"]
    assert [p["value"] for p in pushback["points"]] == [None, "0.16", "0"]


def test_ring_has_no_future_points_or_interpolation_and_keeps_at_most_360():
    initial = 1800000000
    source = [point(initial + i * 10) for i in range(365)]
    newest = source[-1].t
    source += [point(newest + 20), point(newest + 30), point(newest + 35)]
    finished, _ = measured_history(source)
    points = finished["points"]
    assert len(points) == 360 and points[0]["ts"] == source[-360].t
    assert points[0]["status"] == "unknown"
    assert [p["ts"] for p in points[-3:]] == [newest + 20, newest + 30, newest + 35]
    assert [p["value"] for p in points[-3:]] == [None, "0.3", None]
    assert "gap" in points[-3]["reason"]
    assert "window" in points[-1]["reason"]


def test_ring_token_series_keeps_actual_counts_but_zero_has_no_presence_proof():
    rows = [point(100), point(110)._replace(tok_out=305), point(120)]
    finished, pushback, output = measured_history(rows)
    assert finished["unit"] == pushback["unit"] == "requests/s"
    assert output["unit"] == "tokens/s" and "output" in output["label"]
    assert [p["value"] for p in output["points"]] == [None, "30.5", None]
    assert "presence" in output["points"][-1]["reason"]


def test_ring_absent_generation_cannot_assert_continuity():
    assert not measured_history([])
    arrived = measured_history([point(1), point(11)], generation=None)[0]["points"]
    assert all(p["status"] == "unknown" and p["value"] is None for p in arrived)


def test_bad_ring_time_does_not_emit_fabricated_ts_or_bridge_an_interval():
    rows = [point(1), point(11), point(float("nan")), point(21), point(31), point(30), point(41)]
    got = measured_history(rows)[0]["points"]
    assert [p["ts"] for p in got] == [1, 11, 21, 31, 41]
    assert [p["value"] for p in got] == [None, "0.3", None, "0.3", None]
    json.dumps(got, allow_nan=False)
