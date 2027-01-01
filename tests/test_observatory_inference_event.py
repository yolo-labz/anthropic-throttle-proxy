"""THRTL-38: only a normally settled Messages exchange can refresh inference health."""

import asyncio
import math
import time
from collections.abc import Mapping

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from anthropic_throttle_proxy import config, limiter, metrics, proxy, usage_ledger
from anthropic_throttle_proxy.ui import observatory_health_inputs as binder
from anthropic_throttle_proxy.ui import observatory_live_metrics as live_metrics
from anthropic_throttle_proxy.ui.observatory_health import HealthSignal, assess_operational_health

KEY = "observatory_last_successful_inference"
SIGNAL = HealthSignal.SUCCESSFUL_INFERENCE
STARTED = 1_600_000_000.125  # Fractional process start, exported in scientific notation.
MESSAGES = "/v1/messages"
PARTIAL = (
    b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_synthetic"}}\n\n'
    b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":1}}\n\n'
)
STOP = b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
COMPLETE = PARTIAL + STOP


@pytest.fixture
async def gateway(monkeypatch):
    # proxy imports these dictionaries by reference. Keep both views on the same test state.
    for name, value in (
        ("state", config.state.copy()),
        ("bearer_state", {}),
        ("bearer_limiters", {}),
    ):
        for module in (config, proxy):
            monkeypatch.setattr(module, name, value)
    config.state.pop(KEY, None)
    monkeypatch.setattr(limiter, "bearer_limiter_lock", asyncio.Lock())
    monkeypatch.setattr(config, "MIN_DISPATCH_GAP_S", 0)
    monkeypatch.setattr(config, "CENTRAL_URL", "")
    monkeypatch.setattr(config, "USAGE_LEDGER_MODE", "off")
    release = asyncio.Event()
    finished = asyncio.Event()

    async def stub(request):
        await request.read()
        mode = request.headers["X-Stub-Mode"]
        response = web.StreamResponse(status=400 if mode == "failed" else 200)
        response.content_type = "text/event-stream"
        await response.prepare(request)
        if mode == "partial":
            await response.write(PARTIAL)
        elif mode == "error":
            await response.write(PARTIAL + b'event: error\ndata: {"type":"error"}\n\n' + STOP)
        elif mode != "empty":
            await response.write(COMPLETE)
        if mode in ("hold", "abort"):
            await release.wait()  # The client has read message_stop, but not the final HTTP chunk.
            if mode == "abort":
                request.transport.close()
                return response
        await response.write_eof()
        return response

    async def forward(request):
        try:
            return await proxy.handler(request)
        finally:
            finished.set()  # Downstream EOF can precede the gateway's final bookkeeping.

    upstream = web.Application()
    upstream.router.add_route("*", "/{path:.*}", stub)
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", forward)

    async def send(method="POST", path=MESSAGES, mode="ok", model="unknown"):
        finished.clear()
        release.clear()
        previous = config.state.get(KEY)
        body = None
        if method == "POST":
            body = {
                "model": model,
                "max_tokens": 8,
                "stream": True,
                "messages": [{"role": "user", "content": "synthetic"}],
            }
        async with asyncio.timeout(5):
            async with client.request(
                method, path, json=body, headers={"X-Stub-Mode": mode}
            ) as response:
                assert response.status == (400 if mode == "failed" else 200)
                if mode in ("hold", "abort"):
                    try:
                        assert await response.content.readexactly(len(COMPLETE)) == COMPLETE
                        assert config.state.get(KEY) is previous
                    finally:
                        release.set()
                await response.read()
                await finished.wait()

    old_start = metrics.M_START_TIME.collect()[0].samples[0].value
    metrics.M_START_TIME.set(STARTED)
    try:
        async with TestServer(upstream) as server, TestClient(TestServer(app)) as client:
            monkeypatch.setattr(config, "UPSTREAM", str(server.make_url("")).rstrip("/"))
            yield send
    finally:
        metrics.M_START_TIME.set(old_start)


@pytest.mark.parametrize(
    ("ledger", "model"), [("off", "unknown"), ("observe", "claude-sonnet-5-5")]
)
async def test_terminal_and_eof_publish_one_immutable_event(gateway, monkeypatch, ledger, model):
    rows = []
    monkeypatch.setattr(usage_ledger, "_enqueue", rows.append)  # No writer thread or disk I/O.
    monkeypatch.setattr(config, "USAGE_LEDGER_MODE", ledger)
    before = time.time()
    await gateway(mode="hold", model=model)
    now = time.time()
    assert [row["settlement"] for row in rows] == ([] if ledger == "off" else ["normal"])
    event = config.state.get(KEY)
    assert isinstance(event, Mapping)
    assert set(event) == {"operation", "settlement", "generation", "observed_at", "published_at"}
    assert (event["operation"], event["settlement"]) == ("inference", "normal")
    snapshot = live_metrics.collect_process_inputs(source_key="flowtest", observed_at=now).snapshot
    assert event["generation"] == snapshot["generation"] == str(STARTED)
    observed, published = event["observed_at"], event["published_at"]
    assert math.isfinite(observed) and math.isfinite(published)
    assert 0 < STARTED <= before <= observed <= published <= now
    with pytest.raises(TypeError):
        event["observed_at"] = 0

    # Polling later must age the original evidence, not re-date a cumulative HTTP counter.
    bound = binder.process_health_input(now=now)
    assert assess_operational_health(**bound)[SIGNAL].current is True
    later = binder.process_health_input(now=now + bound["max_age_s"][SIGNAL] + 1)
    reading = assess_operational_health(**later)[SIGNAL]
    assert reading.current is None and reading.freshness.state == "stale"
    assert reading.evidence.generation == event["generation"]
    assert (reading.evidence.observed_at, reading.evidence.published_at) == (observed, published)
    assert config.state[KEY] is event
    metrics.M_START_TIME.set(STARTED + 1)
    assert SIGNAL not in binder.process_health_input(now=now)["evidence"]


@pytest.mark.parametrize(
    ("method", "path", "mode"),
    [
        ("GET", "/api/oauth/usage", "ok"),
        ("GET", MESSAGES, "ok"),
        ("POST", "/v1/models", "ok"),
        ("POST", "/v1/messages/count_tokens", "ok"),
        ("POST", MESSAGES, "failed"),
        ("POST", MESSAGES, "empty"),
        ("POST", MESSAGES, "partial"),
        ("POST", MESSAGES, "error"),
        ("POST", MESSAGES, "abort"),
    ],
)
async def test_non_success_neither_creates_nor_refreshes_evidence(gateway, method, path, mode):
    await gateway(method, path, mode)
    assert config.state.get(KEY) is None
    assert SIGNAL not in binder.process_health_input(now=time.time())["evidence"]

    await gateway()
    original = dict(config.state[KEY])
    await gateway(method, path, mode)
    assert config.state[KEY] == original
