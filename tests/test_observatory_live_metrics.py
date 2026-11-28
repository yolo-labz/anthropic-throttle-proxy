"""Exact process samples and snapshots from existing local sources."""

import json
from collections import deque
from pathlib import Path

import pytest
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

from anthropic_throttle_proxy import config, history, metrics
from anthropic_throttle_proxy.ui import observatory_live_metrics as live

_SOURCE = "test-local-proxy"
_NOW = 200.75


def _parse(text):
    return live.parse_prometheus(text, source_key=_SOURCE, observed_at=_NOW)


def _by_name(snapshot):
    return {sample["name"]: sample for sample in snapshot["samples"]}


def test_exact_prometheus_values_labels_kinds_and_source_timestamps():
    snapshot = _parse(
        "# TYPE anthropic_tokens counter\n"
        "anthropic_proxy_start_time_seconds 1.2525E2\n"
        'anthropic_tokens_total{model="m,a\\"b\\\\c\\nd",kind="cache_read"}'
        " 9007199254740993.000012345678901234567890 200125\n"
        'anthropic_request_duration_seconds_bucket{model="m",le="+Inf"} 4\n'
        'anthropic_request_duration_seconds_count{model="m"} 4.0\n'
        'anthropic_request_duration_seconds_sum{model="m"} 1.70e-1\n'
        "anthropic_queued -0.000\n"
        "anthropic_inflight NaN\n"
        'not_admitted{secret="ignored"} 3\n'
    )
    assert snapshot["version"] == "observatory-live-v1"
    assert snapshot["source_key"] == _SOURCE and snapshot["observed_at"] == _NOW
    assert snapshot["generation"] == "125.25"
    samples = _by_name(snapshot)
    measured = samples["anthropic_tokens_total"]
    assert measured == {
        "name": "anthropic_tokens_total",
        "labels": {"model": 'm,a"b\\c\nd', "kind": "cache_read"},
        "value": "9007199254740993.00001234567890123456789",
        "kind": "counter",
        "status": "measured",
        "observed_at": 200.125,
        "source_key": _SOURCE,
    }
    for suffix, kind, value in [
        ("bucket", "histogram_bucket", "4"),
        ("count", "histogram_count", "4"),
        ("sum", "histogram_sum", "0.17"),
    ]:
        sample = samples[f"anthropic_request_duration_seconds_{suffix}"]
        assert (sample["kind"], sample["value"]) == (kind, value)
    assert samples["anthropic_queued"]["value"] == "0"
    assert samples["anthropic_inflight"]["value"] is None
    assert samples["anthropic_inflight"]["status"] == "unknown"
    assert "not_admitted" not in samples
    json.dumps(snapshot, allow_nan=False)


def test_declared_absence_and_cache_mirror_provenance():
    snapshot = _parse(
        "# TYPE anthropic_tokens counter\n"
        "# TYPE anthropic_account_usage_fraction gauge\n"
        "subscription_lane_report_age_seconds 0\n"
        'subscription_lane_used_percent{lane="example",family="codex",meter="7d"} 0\n'
        'anthropic_inflight_per_bearer{bearer="abcdef01"} 3\n'
    )
    assert snapshot["generation"] is None
    mirror = _by_name(snapshot)
    assert mirror.keys() == {
        "subscription_lane_report_age_seconds",
        "subscription_lane_used_percent",
    }
    for sample in mirror.values():
        # A retained exporter zero is not an admitted source reading.
        assert sample["value"] is None
        assert sample["observed_at"] is None and sample["status"] == "held"


@pytest.mark.parametrize(
    "line",
    [
        "anthropic_queued 0\nanthropic_queued 1",
        'anthropic_queued{account="must-not-leak"} 1',
        'anthropic_tokens_total{model="a",model="b",kind="input"} 3',
        'anthropic_tokens_total{model="m",kind="input"} 1_000',
        'anthropic_tokens_total{model="m",kind="input"} 1e10000000',
        "anthropic_queued 1 202000",
        "anthropic_queued 1 1000 2",
        "anthropic_queued\t0\nanthropic_queued\t3",
    ],
)
def test_invalid_admitted_samples_fail_closed_without_echo(line):
    with pytest.raises(live.MetricSnapshotError) as fail:
        _parse(line)
    assert "must-not-leak" not in str(fail.value)


@pytest.mark.parametrize("value", ["0", "+Inf", "201", "NaN"])
def test_generation_never_falls_back_to_scrape_clock(value):
    assert _parse(f"anthropic_proxy_start_time_seconds {value}")["generation"] is None


def test_generation_and_label_identity_remain_distinct():
    first = _parse(
        "anthropic_proxy_start_time_seconds 125\n"
        'anthropic_requests_total{method="POST",status="499",model="m"} 5'
    )
    second = live.parse_prometheus(
        "anthropic_proxy_start_time_seconds 125.0\n"
        'anthropic_requests_total{model="m",status="499",method="POST"} 6',
        source_key=_SOURCE,
        observed_at=_NOW + 10,
    )
    assert first["generation"] == second["generation"] == "125"
    key = "anthropic_requests_total"
    assert _by_name(first)[key]["labels"] == _by_name(second)[key]["labels"]
    assert (int(_by_name(second)[key]["value"]) - int(_by_name(first)[key]["value"])) == 1
    assert _parse("anthropic_proxy_start_time_seconds 130")["generation"] != first["generation"]


def test_collection_uses_local_authoritative_gauges_and_actual_closed_points(monkeypatch):
    prom = CollectorRegistry()
    Gauge("anthropic_proxy_start_time_seconds", "test", registry=prom).set(120.5)
    Gauge("anthropic_inflight", "old scrape mirror", registry=prom).set(99)
    Gauge("anthropic_queued", "old scrape mirror", registry=prom).set(42)
    Counter("anthropic_tokens", "test", ["model", "kind"], registry=prom)
    Gauge("anthropic_account_usage_fraction", "old mirror", ["account", "window"], registry=prom)
    Gauge("subscription_lane_report_age_seconds", "old mirror", registry=prom).set(0)
    Gauge(
        "subscription_lane_used_percent", "old mirror", ["lane", "family", "meter"], registry=prom
    ).labels("fixture", "codex", "weekly").set(0)
    Gauge("anthropic_inflight_per_bearer", "test", ["bearer"], registry=prom).labels(
        "abcdef01"
    ).set(4)
    Counter("anthropic_upstream_retries", "test", registry=prom).inc(2)
    Counter("anthropic_client_disconnects", "test", registry=prom).inc(1)
    Histogram("anthropic_request_duration_seconds", "test", ["model"], registry=prom).labels(
        "fixture"
    ).observe(0.25)
    monkeypatch.setattr(metrics, "REGISTRY", prom)
    state = {
        "inflight": 3,
        "queued": 0,
        "served": 5,
        "client_disconnects": 1,
        "upstream_retries": 2,
        "upstream_egress_ok": False,
        "upstream_egress_last_check": 155,
        "upstream_egress_error": "must-not-leak",
    }
    monkeypatch.setattr(config, "state", state)
    monkeypatch.setattr(config, "QUEUE_MODE", "observe")
    real = history.Point(170.25, 1, 0, 3, 2, 12, None, None)
    future = real._replace(t=210)
    old = real._replace(t=100)
    monkeypatch.setattr(history, "_ring", deque([old, real, future], maxlen=history.POINTS))

    def no_io(*_args, **_kwargs):
        pytest.fail("in-process read must not open a source, start a sampler or write any gauge")

    monkeypatch.setattr(Path, "open", no_io)
    monkeypatch.setattr(history, "record", no_io)
    monkeypatch.setattr(Gauge, "set", no_io)
    result = live.collect_process_inputs(source_key=_SOURCE, observed_at=_NOW)
    samples = _by_name(result.snapshot)
    assert samples["anthropic_inflight"]["value"] == "3"
    assert samples["anthropic_queued"]["value"] == "0"
    assert samples["anthropic_upstream_retries_total"]["value"] == "2"
    assert samples["anthropic_client_disconnects_total"]["value"] == "1"
    assert samples["anthropic_request_duration_seconds_sum"]["value"] == "0.25"
    assert not any(
        any(term in name for term in ("tokens", "account", "lane", "bearer")) for name in samples
    )
    assert result.snapshot["generation"] == "120.5"
    assert result.history == (real,) and result.history_resolution_s == history.RESOLUTION_S
    assert result.health == {
        "inflight": 3,
        "queued": 0,
        "served": 5,
        "client_disconnects": 1,
        "upstream_retries": 2,
        "queue_mode": "observe",
        "queue_enabled": False,
        "observe_enabled": True,
        "upstream_egress_ok": False,
        "upstream_egress_last_check": 155,
    }
    assert list(history._ring) == [old, real, future]
    assert prom.get_sample_value("anthropic_inflight") == 99
    assert prom.get_sample_value("anthropic_queued") == 42


def test_collector_does_not_invent_samples_or_history_when_unbound(monkeypatch):
    monkeypatch.setattr(metrics, "REGISTRY", CollectorRegistry())
    monkeypatch.setattr(
        config, "state", {"upstream_egress_ok": True, "upstream_egress_last_check": 0}
    )
    monkeypatch.setattr(history, "series", lambda: [history.Point(170, 0, 0, 0, 0, 0, None, None)])
    result = live.collect_process_inputs(source_key=_SOURCE, observed_at=_NOW)
    assert result.snapshot["samples"] == [] and result.snapshot["generation"] is None
    assert not result.history
    assert "upstream_egress_ok" not in result.health
