from pathlib import Path

import aiohttp_jinja2
import pytest
from aiohttp import web
from jinja2 import FileSystemLoader, StrictUndefined
from prometheus_client import CollectorRegistry, Gauge, Histogram, generate_latest
from prometheus_client.parser import text_string_to_metric_families
from test_observatory_coherent_cut import _DOM, _by_id

from anthropic_throttle_proxy.ui.observatory_live_latency import (
    build_live_latency_view,
    normalize_live_latency,
)

BOUNDARIES = (0.1, 0.25, 0.5, 1, 2.5, 5, 10, 25, 60, 120, 300, 600)
NAME = "anthropic_request_duration_seconds"
PROCESS = "anthropic_proxy_start_time_seconds"
SOURCE = "test/local-proxy"


def _pair(
    *, label="test-model", before=(0.05, 0.4), added=(0.2, 0.4, 2.4, 999), generation="test-run"
):
    registry = CollectorRegistry()
    h = Histogram(
        NAME, "Forwarded request duration", ["model"], buckets=BOUNDARIES, registry=registry
    )
    start = Gauge(PROCESS, "Process generation gauge", registry=registry)
    start.set(1200)
    model = h.labels(model=label)
    for value in before:
        model.observe(value)
    previous = _snapshot(registry, 1800, generation)
    for value in added:
        model.observe(value)
    return previous, _snapshot(registry, 1810, generation)


def _snapshot(registry, clock, generation):
    raw = generate_latest(registry).decode()
    samples = []
    for family in text_string_to_metric_families(raw):
        for entry in family.samples:
            kind = {
                f"{NAME}_bucket": "histogram_bucket",
                f"{NAME}_count": "histogram_count",
                f"{NAME}_sum": "histogram_sum",
                PROCESS: "gauge",
            }.get(entry.name)
            if kind:
                samples.append(_sample(entry.name, entry.labels, str(entry.value), kind, clock))
    return {
        "version": "observatory-live-v1",
        "observed_at": clock,
        "source_key": SOURCE,
        "generation": generation,
        "samples": samples,
    }


def _sample(name, labels, value, kind, clock):
    return {
        "name": name,
        "labels": labels,
        "value": value,
        "kind": kind,
        "status": "measured",
        "observed_at": clock,
        "source_key": SOURCE,
    }


def _field(snapshot, suffix, *, le=None):
    return next(
        sample
        for sample in snapshot["samples"]
        if sample["name"] == f"{NAME}_{suffix}" and (le is None or sample["labels"].get("le") == le)
    )


def _render(records, **kwargs):
    root = Path(__file__).parents[1] / "src/anthropic_throttle_proxy/ui/templates"
    env = aiohttp_jinja2.setup(
        web.Application(), loader=FileSystemLoader(root), undefined=StrictUndefined
    )
    return env.get_template("partials/observatory_live_latency.html").render(
        live_latency=build_live_latency_view(records, **kwargs)
    )


def test_real_exporter_format_preserves_cumulative_exactness_and_only_derives_interval_deltas():
    prev, now = _pair()
    [record] = normalize_live_latency(now, previous=prev)
    assert record["metric"] == NAME and record["scope"] == {"model": "test-model"}
    assert record["status"] == "measured" and record["generation"] == "test-run"
    assert record["process_started_at_seconds"] == "1200"
    assert record["count"] == "6"
    assert record["buckets"][0] == {"upper_bound_seconds": "0.1", "cumulative_count": "1"}
    assert record["buckets"][-1] == {"upper_bound_seconds": "+Inf", "cumulative_count": "6"}
    assert record["mean_seconds"] == "167.075"
    interval = record["interval"]
    assert (interval["start"], interval["end"], interval["count"]) == (1800, 1810, "4")
    assert interval["mean_seconds"] == "250.5"
    assert interval["bucket_counts"][:4] == ["0", "1", "1", "0"]
    assert interval["bucket_counts"][-1] == "1"
    assert interval["quantiles"][0] == {
        "quantile": "0.5",
        "estimate_seconds": "0.5",
        "reason": None,
    }
    assert interval["quantiles"][1] == {
        "quantile": "0.95",
        "estimate_seconds": None,
        "reason": "Rank is in the open-ended overflow bucket.",
    }


def test_no_histogram_and_measured_zero_are_distinct():
    _, empty = _pair(before=(), added=())
    [zero] = normalize_live_latency(empty)
    assert zero["status"] == "measured" and zero["count"] == "0" and zero["mean_seconds"] is None
    html = _render([zero])
    assert "No mean: the measured observation count is zero" in html
    empty["samples"] = [s for s in empty["samples"] if s["name"] == PROCESS]
    [unavailable] = normalize_live_latency(empty)
    assert unavailable["status"] == "unavailable" and unavailable["count"] is None
    assert unavailable["scope"] == {} and not unavailable["buckets"]
    assert "No request duration histogram was observed" in _render([unavailable])


@pytest.mark.parametrize(
    "mutation",
    [
        "generation",
        "unknown_generation",
        "restart",
        "closing_order",
        "bucket_reset",
        "sum_reset",
        "incompatible_bucket_deltas",
        "wrong_model",
    ],
)
def test_interval_refuses_unknown_mixed_or_decreasing_process_windows(mutation):
    prev, now = _pair()
    if mutation == "generation":
        prev["generation"] = "old"
    elif mutation == "unknown_generation":
        now["generation"] = None
    elif mutation == "restart":
        next(x for x in now["samples"] if x["name"] == PROCESS)["value"] = "1799"
    elif mutation == "closing_order":
        prev = now
    elif mutation == "bucket_reset":
        _field(prev, "bucket", le="0.1")["value"] = "2"
        _field(prev, "bucket", le="0.25")["value"] = "2"
    elif mutation == "sum_reset":
        _field(prev, "sum")["value"] = "2000"
    elif mutation == "incompatible_bucket_deltas":
        _field(prev, "bucket", le="0.1")["value"] = "0"
        _field(prev, "bucket", le="0.25")["value"] = "2"
    else:
        prev, _ = _pair(label="other-label")
    [result] = normalize_live_latency(now, previous=prev)
    assert result["count"] == "6" and result["status"] == "measured"
    assert result["interval"]["status"] != "measured" and not result["interval"]["quantiles"]
    assert result["interval"]["reason"]


@pytest.mark.parametrize(
    "mutation",
    [
        "missing_sum",
        "missing_bucket",
        "wrong_count",
        "decreasing",
        "duplicate_bound",
        "invalid_sum",
        "wrong_source",
        "old_scrape",
        "stale",
        "extra_label",
        "negative",
        "fractional_count",
    ],
)
def test_incoherent_current_histogram_never_yields_cumulative_values(mutation):
    _, now = _pair()
    if mutation == "missing_sum":
        now["samples"].remove(_field(now, "sum"))
    elif mutation == "missing_bucket":
        now["samples"].remove(_field(now, "bucket", le="0.1"))
    elif mutation == "wrong_count":
        _field(now, "count")["value"] = "7"
    elif mutation == "decreasing":
        _field(now, "bucket", le="0.1")["value"] = "5"
    elif mutation == "duplicate_bound":
        now["samples"].append(
            _field(now, "bucket", le="0.1") | {"labels": {"model": "test-model", "le": "0.10"}}
        )
    elif mutation == "invalid_sum":
        _field(now, "sum")["value"] = "NaN"
    elif mutation == "wrong_source":
        _field(now, "sum")["source_key"] = "other"
    elif mutation == "old_scrape":
        _field(now, "sum")["observed_at"] -= 5
    elif mutation == "stale":
        _field(now, "sum")["status"] = "stale"
    elif mutation == "extra_label":
        _field(now, "count")["labels"]["account"] = "not-supported"
    elif mutation == "negative":
        _field(now, "sum")["value"] = "-0.1"
    else:
        _field(now, "count")["value"] = "6.2"
    [record] = normalize_live_latency(now)
    assert record["status"] != "measured" and record["reason"]
    assert record["count"] is None and record["sum_seconds"] is None and not record["buckets"]
    if mutation == "stale":
        assert record["status"] == "stale"


def test_exact_digits_and_model_isolation_survive_serialization_without_float_conversion():
    _, a = _pair()
    _, b = _pair(label="other")
    exact = "9007199254740993"
    # The discrete values are fixture data, not a claim of extra exporter precision.
    for sample in b["samples"]:
        if sample["name"] in (f"{NAME}_bucket", f"{NAME}_count"):
            sample["value"] = exact
        elif sample["name"] == f"{NAME}_sum":
            sample["value"] = exact + ".125"
    a["samples"].extend(s for s in b["samples"] if s["name"] != PROCESS)
    first, second = normalize_live_latency(a)
    assert first["scope"] == {"model": "other"} and first["count"] == exact
    assert first["sum_seconds"] == exact + ".125"
    assert second["scope"] == {"model": "test-model"} and second["count"] == "6"


def test_compatible_zero_delta_has_no_mean_or_quantiles():
    earlier, later = _pair(added=())
    [record] = normalize_live_latency(later, previous=earlier)
    assert record["interval"]["status"] == "measured"
    assert record["interval"]["count"] == "0"
    assert record["interval"]["mean_seconds"] is None
    assert record["interval"]["quantiles"] == []
    assert record["interval"]["bucket_counts"] == ["0"] * 13
    assert "0 to 0 observations" in _render([record])


def test_inspection_ids_survive_other_model_arrival():
    _, a = _pair()
    _, b = _pair(label="alternate")
    [first] = normalize_live_latency(a)
    [second] = normalize_live_latency(b)
    [group] = build_live_latency_view([first])["groups"]
    assert build_live_latency_view([second, first])["groups"][1]["id"] == group["id"]
    repeated = build_live_latency_view([first, first])["groups"]
    assert repeated[0]["id"] != repeated[1]["id"]


def test_ssr_uses_named_keyboard_links_and_shared_exact_table_with_safe_labels():
    prev, now = _pair(label="<b>test-model</b>")
    records = normalize_live_latency(now, previous=prev)
    page = _render(records)
    assert "&lt;b&gt;test-model&lt;/b&gt;" in page and "<b>test-model</b>" not in page
    doc = _DOM(page).root
    assert "Bucket-upper-bound estimates" in doc.text() and "open-ended" in doc.text()
    [table] = doc.elements("table")
    assert len(list(table.elements("tr"))) == 14
    links = [a for a in doc.elements("a") if "-bin-" in a.attrs["href"]]
    assert len(links) == 13
    for link in links:
        row = _by_id(doc, link.attrs["href"][1:])
        assert row.attrs["tabindex"] == "-1" and link.text()
        assert link.text().replace(" ", "") in row.text().replace(" ", "")
    assert "#ob-live-latency-" in page
    with pytest.raises(ValueError, match="prefix"):
        build_live_latency_view(records, id_prefix='bad" prefix')


@pytest.mark.parametrize(
    ("observation", "impossible_total"), [(0.05, "100"), (0.75, "0.01"), (999.0, "1")]
)
def test_sum_feasibility_rejects_impossible_cumulative_totals(observation, impossible_total):
    _, now = _pair(before=(), added=(observation,))
    _field(now, "sum")["value"] = impossible_total
    [record] = normalize_live_latency(now)
    assert record["status"] == "error" and record["reason"]
    assert record["count"] is None and record["sum_seconds"] is None
    assert record["mean_seconds"] is None and not record["buckets"]


def test_sum_feasibility_rejects_impossible_interval_with_valid_endpoints():
    prev, now = _pair(before=(0.51,), added=(0.05,))
    # Both totals fit their buckets, but the extra 0.39 s cannot fit in (0, 0.1].
    _field(now, "sum")["value"] = "0.9"
    [earlier] = normalize_live_latency(prev)
    assert earlier["status"] == "measured" and earlier["sum_seconds"] == "0.51"
    [record] = normalize_live_latency(now, previous=prev)
    assert record["status"] == "measured"
    assert record["count"] == "2" and record["sum_seconds"] == "0.9"
    interval = record["interval"]
    assert interval["status"] == "unavailable" and interval["reason"]
    assert interval["count"] is None and interval["sum_seconds"] is None
    assert not interval["bucket_counts"] and not interval["quantiles"]


@pytest.mark.parametrize("observations", [(0.1,) * 257, (0.05, 999.0), (), (5e-324,), (0.75,)])
def test_sum_feasibility_preserves_real_exporter_snapshots(observations):
    prev, now = _pair(before=(), added=observations)
    [record] = normalize_live_latency(now, previous=prev)
    assert record["status"] == "measured"
    assert record["interval"]["status"] == "measured"


@pytest.mark.parametrize("observation", [0.05, 0.75])
def test_sum_feasibility_preserves_real_exporter_cancellation(observation):
    # Both increments round away at 1e16, even the one in the (0.5, 1] bucket.
    prev, now = _pair(before=(1e16,), added=(observation,))
    assert _field(prev, "sum")["value"] == _field(now, "sum")["value"]
    [record] = normalize_live_latency(now, previous=prev)
    assert record["status"] == "measured"
    assert record["interval"]["status"] == "measured"
    assert record["interval"]["count"] == "1"
    assert record["interval"]["sum_seconds"] == "0"
