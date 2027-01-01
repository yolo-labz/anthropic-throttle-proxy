"""PLAN must not pay for the Observatory heatmap or bypass its input owners."""

import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import quota_meter_fixture as meter
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from anthropic_throttle_proxy import latency_windows as lw
from anthropic_throttle_proxy.ui import observatory_health_inputs as health
from anthropic_throttle_proxy.ui import observatory_latency_inputs as latency
from anthropic_throttle_proxy.ui import observatory_quota_inputs as quota
from anthropic_throttle_proxy.ui import routes

isolated = meter.isolated
ROWS = meter.rising(125, base=0.10)
NOW = meter.now_after(ROWS)


@pytest.fixture
def recorder():
    source = lw.LatencyRecorder(None)
    end = int(NOW // lw.GRAIN_S) * lw.GRAIN_S
    for i in range(17):
        source._snapshots.append(
            lw.Snapshot(end - (16 - i) * lw.GRAIN_S, "one", 0.0, i * 0.2, (0, *([i] * 12)))
        )
    return source


@pytest.mark.parametrize("url", ["/ui", "/ui/overview"])
@pytest.mark.parametrize("latency_first", [True, False])
async def test_only_observatory_builds_windows(url, latency_first, recorder, tmp_path, monkeypatch):
    path = tmp_path / "meter.jsonl"
    meter.write(path, ROWS)
    clock = Mock(return_value=NOW)
    monkeypatch.setattr(routes, "time", SimpleNamespace(time=clock))
    threads = []
    bound = True

    def account(bearer):
        threads.append(threading.get_ident())
        return meter.stable(bearer) if bound else quota.source_local_account(bearer)

    app = web.Application()
    health.attach_process_health(app, clock=clock)
    if latency_first:
        latency.attach_latency_windows(app, recorder=recorder)
    quota.attach_quota_history(app, clock=clock, path=path, account=account)
    if not latency_first:
        latency.attach_latency_windows(app, recorder=recorder)
    routes.attach_ui(app)
    app.cleanup_ctx.clear()
    app.on_startup.clear()
    app.on_cleanup.clear()
    windows = Mock(wraps=latency._window_result)
    digest = Mock(wraps=latency._digest)
    monkeypatch.setattr(latency, "_window_result", windows)
    monkeypatch.setattr(latency, "_digest", digest)

    async with TestClient(TestServer(app)) as client:
        response = await client.get(f"{url}?workload_percent=200")
        html = await response.text()
        assert response.status == 200 and "3332 s" in html and "1671 s" in html
        assert threads and threading.get_ident() not in threads
        assert (windows.call_count, digest.call_count) == (0, 0)

        # Same file, different binding, then a stale reader. Neither can reuse a verdict.
        bound = False
        response = await client.get(url)
        assert response.status == 200 and "no stable account binding" in await response.text()
        bound = True
        clock.return_value = ROWS[-1]["sampled_at"] + quota.MAX_AGE_S
        response = await client.get(url)
        assert response.status == 200 and "stale meter history" in await response.text()
        assert (windows.call_count, digest.call_count) == (0, 0)

        clock.return_value = NOW
        response = await client.get("/ui/observatory")
        html = await response.text()
        assert response.status == 200 and "Estimated seconds to exhaustion" in html
        assert html.count('<span class="latency-count">') == 16 * 13
        assert (windows.call_count, digest.call_count) == (16, 33)


def test_missing_and_delegated_quota_inputs(recorder, tmp_path):
    assert routes._overview_plan(None, NOW, 100).current.reason == "quota_history_not_supplied"
    path = tmp_path / "meter.jsonl"
    meter.write(path, ROWS)
    provider = quota.QuotaHistoryProvider(clock=lambda: NOW, path=path, account=meter.stable)
    custom = Mock(return_value=routes.ObservatoryInputs())
    with_latency = latency.make_latency_resolver(recorder, target="fixture", base=custom)
    assert (
        routes._overview_plan(with_latency, NOW, 100).current.reason == "quota_history_not_supplied"
    )

    resolve = quota.make_quota_resolver(with_latency, provider)
    assert routes._overview_plan(resolve, NOW, 100).current.state == "estimated"
    custom.assert_called_with({"frozen": False})
    # The custom provider's refusal takes precedence even over a usable local meter.
    custom.return_value = quota.make_quota_resolver(
        None,
        quota.QuotaHistoryProvider(
            clock=lambda: NOW, path=path, account=quota.source_local_account
        ),
    )()
    assert routes._overview_plan(resolve, NOW, 100).current.reason == "account_scope_unbound"
    assert custom.call_count == 3

    # An opaque delegate can use the full result to decide which quota to return.
    def delegate(selection):
        supplied = resolve(selection)
        if supplied.histogram_track is None:
            return routes.ObservatoryInputs()
        return supplied

    wrapped = Mock(spec=resolve, wraps=delegate)
    assert routes._overview_plan(wrapped, NOW, 100).current.reason == "account_scope_unbound"
    wrapped.assert_called_once_with({"frozen": False})
    # A custom quota remains usable with the local layer omitted or its file missing.
    custom.return_value = quota.make_quota_resolver(None, provider)()
    path.unlink()
    for source in (with_latency, resolve):
        assert routes._overview_plan(source, NOW, 100).current.state == "estimated"
    custom.side_effect = OSError("source unavailable")
    assert routes._overview_plan(resolve, NOW, 100).current.reason == "quota_provider_error"
    with pytest.raises(OSError, match="source unavailable"):
        resolve({"frozen": False})
    with pytest.raises(TypeError):
        with_latency()  # The full latency resolver requires a selection.
