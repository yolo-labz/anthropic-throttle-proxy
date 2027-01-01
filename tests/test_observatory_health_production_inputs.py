"""The six operational signals need independent evidence and source clocks."""

import time
from pathlib import Path
from types import MappingProxyType

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from prometheus_client import CollectorRegistry, Counter, Gauge

from anthropic_throttle_proxy import config, history, metrics
from anthropic_throttle_proxy.ui import auth, observatory_live_metrics, routes, usage
from anthropic_throttle_proxy.ui import observatory_health_inputs as binder
from anthropic_throttle_proxy.ui.observatory_health import HealthSignal, assess_operational_health
from anthropic_throttle_proxy.ui.routes import _observatory_sections

_LAST_SUCCESS = "observatory_last_successful_inference"
_SUCCESS = MappingProxyType(
    {
        "operation": "inference",
        "settlement": "normal",
        "generation": "900.25",
        "observed_at": 980.0,
        "published_at": 995.0,
    }
)
_FIXTURE = (
    Path(__file__).resolve().parents[1] / "specs/380-usage-panel/usage-summary.v1.example.json"
)


class Limiter:
    def __init__(self, remaining: float) -> None:
        self.remaining = remaining

    def retry_after_remaining(self) -> float:
        return self.remaining


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    registry = CollectorRegistry()
    Gauge("anthropic_proxy_start_time_seconds", "start", registry=registry).set(900.25)
    monkeypatch.setattr(metrics, "REGISTRY", registry)
    monkeypatch.delitem(config.state, _LAST_SUCCESS, raising=False)
    monkeypatch.setattr(history, "series", lambda: [])
    for key in ("upstream_egress_ok", "upstream_auth_ok"):
        monkeypatch.setitem(config.state, key, True)
    for key in ("upstream_egress_last_check", "upstream_auth_last_check"):
        monkeypatch.setitem(config.state, key, 0)
    monkeypatch.setattr(config, "bearer_limiters", {})
    yield


def _point(t, served=0):
    return history.Point(t, served, 0, 0, 0, 8, None, None)


def _evidence(bound):
    return bound["evidence"] if bound else {}


def test_cold_start_asserts_only_what_has_a_clock():
    # Configuration is checkable right now; the two probes have never run.
    bound = binder.process_health_input(now=1000.0)
    found = _evidence(bound)
    assert set(found) == {HealthSignal.CONFIGURATION}
    assert found[HealthSignal.CONFIGURATION].value is True
    assert bound["scope"] == binder.SCOPE
    # Omitted is unknown, never a false verdict.
    assert HealthSignal.CONNECTIVITY not in found
    assert HealthSignal.AUTHENTICATION not in found


def test_probe_verdicts_use_the_probe_clock_not_the_render_clock(monkeypatch):
    monkeypatch.setitem(config.state, "upstream_egress_ok", False)
    monkeypatch.setitem(config.state, "upstream_egress_last_check", 940.0)
    monkeypatch.setitem(config.state, "upstream_auth_ok", True)
    monkeypatch.setitem(config.state, "upstream_auth_last_check", 950.0)
    found = _evidence(binder.process_health_input(now=1000.0))
    assert found[HealthSignal.CONNECTIVITY].value is False
    assert found[HealthSignal.CONNECTIVITY].observed_at == 940.0
    assert found[HealthSignal.AUTHENTICATION].value is True
    assert found[HealthSignal.AUTHENTICATION].observed_at == 950.0


def test_a_future_probe_clock_is_not_evidence(monkeypatch):
    monkeypatch.setitem(config.state, "upstream_egress_last_check", 1200.0)
    found = _evidence(binder.process_health_input(now=1000.0))
    assert HealthSignal.CONNECTIVITY not in found


def test_activity_reads_the_ring_and_never_invents_a_bucket(monkeypatch):
    monkeypatch.setattr(history, "series", lambda: [_point(900.0), _point(980.0, served=3)])
    found = _evidence(binder.process_health_input(now=1000.0))
    assert found[HealthSignal.ACTIVITY].value is True
    assert found[HealthSignal.ACTIVITY].observed_at == 980.0
    # Traffic from fifty minutes ago is not current activity: age decides.
    monkeypatch.setattr(history, "series", lambda: [_point(680.0, served=9), _point(980.0)])
    aged = _evidence(binder.process_health_input(now=1000.0))
    assert aged[HealthSignal.ACTIVITY].value is False
    # An idle newest window is observed inactivity, not missing evidence.
    monkeypatch.setattr(history, "series", lambda: [_point(975.0), _point(985.0)])
    idle = _evidence(binder.process_health_input(now=1000.0))
    assert idle[HealthSignal.ACTIVITY].value is False


def test_routing_eligibility_follows_the_bearer_wall_state(monkeypatch):
    monkeypatch.setattr(config, "bearer_limiters", {"a": Limiter(0.0), "b": Limiter(120.0)})
    found = _evidence(binder.process_health_input(now=1000.0))
    assert found[HealthSignal.ROUTING_ELIGIBILITY].value is True
    monkeypatch.setattr(config, "bearer_limiters", {"a": Limiter(30.0), "b": Limiter(120.0)})
    walled = _evidence(binder.process_health_input(now=1000.0))
    assert walled[HealthSignal.ROUTING_ELIGIBILITY].value is False


def test_routing_eligibility_is_unknown_without_a_bearer(monkeypatch):
    found = _evidence(binder.process_health_input(now=1000.0))
    assert HealthSignal.ROUTING_ELIGIBILITY not in found


@pytest.fixture
def requests_total():
    return Counter(
        "anthropic_requests_total",
        "HTTP requests",
        ["method", "status", "model"],
        registry=metrics.REGISTRY,
    )


def _assert_inference_unknown():
    bound = binder.process_health_input(now=1000.0)
    assert HealthSignal.SUCCESSFUL_INFERENCE not in bound["evidence"]
    reading = assess_operational_health(**bound)[HealthSignal.SUCCESSFUL_INFERENCE]
    assert reading.current is None and reading.reason == "missing_evidence"
    assert reading.freshness.state == "unknown" and reading.freshness.source_age_s is None


@pytest.mark.parametrize(
    ("method", "status", "model"),
    [
        pytest.param("GET", "200", "unknown", id="oauth-telemetry-200"),
        pytest.param("POST", "200", "unknown", id="unknown-model-200"),
        pytest.param("POST", "200", "fixture", id="named-model-200"),
        pytest.param("POST", "429", "fixture", id="pushback"),
        pytest.param("POST", "503", "fixture", id="unavailable"),
    ],
)
def test_request_counters_alone_cannot_prove_inference(requests_total, method, status, model):
    # GET /api/oauth/usage and POST /v1/messages/count_tokens have no path label here.
    requests_total.labels(method, status, model).inc(4)
    _assert_inference_unknown()


def test_normal_inference_can_have_an_unknown_model(monkeypatch, requests_total):
    requests_total.labels("POST", "200", "unknown").inc()
    event = MappingProxyType(_SUCCESS | {"observed_at": 900.25, "published_at": 900.25})
    monkeypatch.setitem(config.state, _LAST_SUCCESS, event)
    bound = binder.process_health_input(now=900.25)
    reading = assess_operational_health(**bound)[HealthSignal.SUCCESSFUL_INFERENCE]
    assert reading.current is True
    assert reading.freshness.generation == "900.25"
    assert reading.freshness.source_age_s == 0


def test_inference_keeps_both_clocks_and_goes_stale_on_repeated_reads(monkeypatch):
    monkeypatch.setitem(config.state, _LAST_SUCCESS, _SUCCESS)
    resolve = binder.make_process_health_resolver(clock=lambda: now)
    # At 30s the observation is stale even though publication is only 15s old.
    for now, age, publication_age, state, current in (
        (1000.0, 20, 5, "fresh", True),
        (1009.0, 29, 14, "fresh", True),
        (1010.0, 30, 15, "stale", None),
        (1100.0, 120, 105, "stale", None),
    ):
        reading = assess_operational_health(**resolve({}).health)[HealthSignal.SUCCESSFUL_INFERENCE]
        assert reading.evidence is not None and reading.evidence.value is True
        assert reading.evidence.generation == "900.25"
        assert (reading.evidence.observed_at, reading.evidence.published_at) == (980.0, 995.0)
        assert reading.freshness.evaluated_at == now
        assert reading.freshness.source_age_s == age
        assert reading.freshness.publication_age_s == publication_age
        assert reading.freshness.state == state
        assert reading.current is current
        assert config.state[_LAST_SUCCESS] is _SUCCESS


@pytest.mark.parametrize("field", tuple(_SUCCESS))
def test_incomplete_inference_is_unknown(monkeypatch, field):
    event = dict(_SUCCESS)
    del event[field]
    monkeypatch.setitem(config.state, _LAST_SUCCESS, MappingProxyType(event))
    _assert_inference_unknown()


@pytest.mark.parametrize(
    "change",
    [
        {"operation": "oauth_telemetry"},
        {"operation": "count_tokens"},
        {"settlement": "error"},
        {"generation": "899.25"},
        {"generation": "900.250"},
        {"generation": 900.25},
        {"observed_at": 900.0},  # Before this process started.
        {"observed_at": True},
        {"observed_at": float("nan")},
        {"published_at": float("inf")},
        {"published_at": "995"},
        {"published_at": 979.0},  # Before observation.
        {"published_at": 1001.0},
        {"observed_at": 1001.0, "published_at": 1001.0},
    ],
)
def test_invalid_inference_cannot_fall_back_to_a_200(monkeypatch, requests_total, change):
    requests_total.labels("POST", "200", "fixture").inc()
    monkeypatch.setitem(config.state, _LAST_SUCCESS, MappingProxyType(_SUCCESS | change))
    _assert_inference_unknown()


def test_inference_requires_a_mapping_and_a_live_generation(monkeypatch):
    monkeypatch.setitem(config.state, _LAST_SUCCESS, True)
    _assert_inference_unknown()
    monkeypatch.setitem(config.state, _LAST_SUCCESS, _SUCCESS)
    monkeypatch.setattr(metrics, "REGISTRY", CollectorRegistry())
    _assert_inference_unknown()


def test_ages_come_from_each_source_clock(monkeypatch):
    monkeypatch.setattr(history, "series", lambda: [_point(980.0, served=1)])
    health = _observatory_sections(
        {},
        None,
        resolver=binder.make_process_health_resolver(clock=lambda: 1000.0),
        summary_resolver=lambda _binding: pytest.fail("summary path must not be used"),
    )["health"]
    assert set(health) == set(HealthSignal)
    assert health[HealthSignal.ACTIVITY].current is True
    assert health[HealthSignal.ACTIVITY].freshness.source_age_s == pytest.approx(20.0)
    assert health[HealthSignal.CONNECTIVITY].current is None
    assert health[HealthSignal.CONNECTIVITY].reason == "missing_evidence"


def test_resolver_returns_bound_inputs_and_a_dead_source_costs_one_signal(monkeypatch):
    resolve = binder.make_process_health_resolver(clock=lambda: 1000.0)
    bound = resolve({})
    assert bound.health is not None and bound.health["now"] == 1000.0
    assert bound.workspace is None and bound.timeline is None

    # A missing process generation costs only inference, even with a retained success.
    monkeypatch.setitem(config.state, _LAST_SUCCESS, _SUCCESS)

    def gone(**_kwargs):
        raise observatory_live_metrics.MetricSnapshotError("registry gone")

    monkeypatch.setattr(observatory_live_metrics, "collect_process_inputs", gone)
    assert set(resolve({}).health["evidence"]) == {HealthSignal.CONFIGURATION}


def test_the_live_process_binder_is_what_attach_ui_reads():
    import inspect

    from anthropic_throttle_proxy import proxy

    source = inspect.getsource(proxy.main)
    assert "attach_process_health(app)" in source
    assert source.index("attach_process_health(app)") < source.index("attach_ui(app)")
    assert time is not None


async def _served_observatory(now=1000.0):
    app = web.Application()
    binder.attach_process_health(app, clock=lambda: now)
    routes.attach_ui(app)
    app.on_startup.clear()
    app.on_cleanup.clear()
    async with TestClient(TestServer(app)) as client:
        response = await client.get("/ui/observatory")
        return response.status, await response.text()


def _health_section(page):
    return page.split("<h2>Operational health</h2>", 1)[1].split(
        "<h2>Quota exhaustion forecast</h2>", 1
    )[0]


def _health_row(section, label):
    marker = f"<dt>{label}</dt>"
    assert marker in section, f"served health section lacks row {label!r}"
    return section.split(marker, 1)[1].split("<dt>", 1)[0]


async def test_served_observatory_health_renders_six_rows_with_evidence_and_age(monkeypatch):
    monkeypatch.delenv(auth.ENV, raising=False)
    monkeypatch.setenv(usage.ENV, str(_FIXTURE))
    monkeypatch.setattr(usage, "_cache", {"key": None, "result": (None, None)})
    monkeypatch.setitem(config.state, "upstream_egress_ok", True)
    monkeypatch.setitem(config.state, "upstream_egress_last_check", 980.0)
    monkeypatch.setitem(config.state, "upstream_auth_ok", True)
    monkeypatch.setitem(config.state, "upstream_auth_last_check", 990.0)
    monkeypatch.setattr(config, "bearer_limiters", {"a": Limiter(0.0)})
    monkeypatch.setattr(history, "series", lambda: [_point(985.0, served=3)])
    monkeypatch.setitem(config.state, _LAST_SUCCESS, _SUCCESS)
    bound = binder.process_health_input(now=1000.0)
    inference = bound["evidence"][HealthSignal.SUCCESSFUL_INFERENCE]
    assert "inference" in inference.source_ref.lower()
    assert "counter" not in inference.source_ref.lower()

    status, page = await _served_observatory()
    assert status == 200
    section = _health_section(page)
    expected = {
        "configuration": (f"process configuration: upstream={config.UPSTREAM.strip()}", "age 0s"),
        "connectivity": ("upstream egress probe", "age 20s"),
        "authentication": ("upstream credential probe", "age 10s"),
        "observed activity": ("history ring: newest 30s window", "age 15s"),
        "routing eligibility": ("bearer wall state: 1 bearer(s)", "age 0s"),
        "successful inference": (inference.source_ref, "age 20s"),
    }
    for label, (evidence, age) in expected.items():
        row = _health_row(section, label)
        assert "Yes" in row
        assert f"Evidence: {evidence}" in row
        assert f"scope {binder.SCOPE}" in row
        assert "Freshness: fresh" in row
        assert age in row

    status, page = await _served_observatory(now=1010.0)
    assert status == 200
    stale = _health_row(_health_section(page), "successful inference")
    assert "Unavailable: age limit reached" in stale and "Yes" not in stale
    assert f"Evidence: {inference.source_ref}" in stale
    assert "Freshness: stale" in stale and "age 30s" in stale


@pytest.mark.parametrize("telemetry", [False, True], ids=["cold", "oauth-telemetry-200"])
async def test_served_observatory_health_keeps_unknown_rows_without_evidence(
    monkeypatch, requests_total, telemetry
):
    if telemetry:
        requests_total.labels("GET", "200", "unknown").inc()
    monkeypatch.delenv(auth.ENV, raising=False)
    monkeypatch.setenv(usage.ENV, str(_FIXTURE))
    monkeypatch.setattr(usage, "_cache", {"key": None, "result": (None, None)})

    status, page = await _served_observatory()
    assert status == 200
    section = _health_section(page)
    for label in (
        "connectivity",
        "authentication",
        "observed activity",
        "routing eligibility",
        "successful inference",
    ):
        row = _health_row(section, label)
        assert "Unavailable: missing evidence" in row
        assert "Evidence: unavailable" in row
        assert "Freshness: unknown" in row
        assert "age unavailable" in row
    configuration = _health_row(section, "configuration")
    assert "Yes" in configuration and "age 0s" in configuration
