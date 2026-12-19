"""THRVIZ-019: production binding of the six operational health signals.

Each test fails on the pre-change tree for one reason: nothing registered an
``OBSERVATORY_INPUTS`` resolver, so the historical health section received
``None`` and every signal rendered as unavailable.
"""

import time
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from anthropic_throttle_proxy import config, history
from anthropic_throttle_proxy.ui import auth, routes, usage
from anthropic_throttle_proxy.ui import observatory_health_inputs as binder
from anthropic_throttle_proxy.ui.observatory_health import HealthSignal
from anthropic_throttle_proxy.ui.routes import _observatory_sections

_REAL_SAMPLES = binder._samples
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
    monkeypatch.setattr(binder, "_samples", lambda now: [])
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


def test_only_nonzero_2xx_counters_are_inference_evidence(monkeypatch):
    samples = [
        {"name": "anthropic_requests_total", "labels": {"status": "200"}, "value": "4"},
        {"name": "anthropic_requests_total", "labels": {"status": "429"}, "value": "9"},
    ]
    monkeypatch.setattr(binder, "_samples", lambda now: samples)
    found = _evidence(binder.process_health_input(now=1000.0))
    assert found[HealthSignal.SUCCESSFUL_INFERENCE].value is True
    # A 4xx/5xx-only process has no positive inference evidence, and absence is
    # not turned into a false claim.
    monkeypatch.setattr(binder, "_samples", lambda now: samples[1:])
    assert HealthSignal.SUCCESSFUL_INFERENCE not in _evidence(
        binder.process_health_input(now=1000.0)
    )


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

    # A source that cannot be read costs its own signal, never the page.
    monkeypatch.setattr(binder, "_samples", _REAL_SAMPLES)

    def gone(**_kwargs):
        raise binder.live_metrics.MetricSnapshotError("registry gone")

    monkeypatch.setattr(binder.live_metrics, "collect_process_inputs", gone)
    assert HealthSignal.SUCCESSFUL_INFERENCE not in _evidence(
        binder.process_health_input(now=1000.0)
    )


def test_the_live_process_binder_is_what_attach_ui_reads():
    import inspect

    from anthropic_throttle_proxy import proxy

    source = inspect.getsource(proxy.main)
    assert "attach_process_health(app)" in source
    assert source.index("attach_process_health(app)") < source.index("attach_ui(app)")
    assert time is not None


async def _served_observatory():
    app = web.Application()
    binder.attach_process_health(app, clock=lambda: 1000.0)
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
    monkeypatch.setattr(
        binder,
        "_samples",
        lambda now: [
            {"name": "anthropic_requests_total", "labels": {"status": "200"}, "value": "4"}
        ],
    )

    status, page = await _served_observatory()
    assert status == 200
    section = _health_section(page)
    expected = {
        "configuration": (f"process configuration: upstream={config.UPSTREAM.strip()}", "age 0s"),
        "connectivity": ("upstream egress probe", "age 20s"),
        "authentication": ("upstream credential probe", "age 10s"),
        "observed activity": ("history ring: newest 30s window", "age 15s"),
        "routing eligibility": ("bearer wall state: 1 bearer(s)", "age 0s"),
        "successful inference": ("2xx request counters: 1 status/model series", "age 0s"),
    }
    for label, (evidence, age) in expected.items():
        row = _health_row(section, label)
        assert "Yes" in row
        assert f"Evidence: {evidence}" in row
        assert f"scope {binder.SCOPE}" in row
        assert "Freshness: fresh" in row
        assert age in row


async def test_served_observatory_health_keeps_unknown_rows_without_evidence(monkeypatch):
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
