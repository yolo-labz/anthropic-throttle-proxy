"""Both send paths measure the first dispatch only; no observation is admission policy."""

import asyncio
import json
import time
from collections import Counter

import pytest
from aiohttp import web, web_response
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

from anthropic_throttle_proxy import (
    accounts,
    claude_reserve,
    config,
    metrics,
    project_share,
    proxy,
    reserve_observer,
)

_REQUESTS = "anthropic_claude_reserve_requests_total"
_ERRORS = "anthropic_claude_reserve_errors_total"
_START = b'event: message_start\ndata: {"type":"message_start"}\n\n'
_STOP = b'event: message_stop\ndata: {"type":"message_stop"}\n\n'


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.setattr(reserve_observer._metrics, "requests", Counter())
    monkeypatch.setattr(reserve_observer._metrics, "errors", 0)
    monkeypatch.setattr(config, "WEEKLY_PACING_MODE", "off")
    monkeypatch.setattr(config, "CLAUDE_RESERVE_MODE", "observe")
    monkeypatch.setattr(config, "CLAUDE_RESERVE_PRIVATE_PROJECTS", {"example-slug"})


def _reading(now):
    return {
        "unified_at": now,
        "unified": {"status_7d": "allowed", "util_7d": 0.60, "reset_7d": now + 84 * 3600},
    }


def _fault(*args, **kwargs):
    raise RuntimeError("injected measurement failure")


def _samples():
    return [
        (sample.labels, sample.value)
        for metric in metrics.REGISTRY.collect()
        for sample in metric.samples
        if sample.name == _REQUESTS
    ]


def test_no_enforcement_mode_and_one_startup_warning(capsys):
    assert config._claude_reserve_mode("off") == "off"
    assert config._claude_reserve_mode("observe") == "observe"
    assert config._claude_reserve_mode("enforce") == "off"
    assert capsys.readouterr().err.count("THROTTLE_CLAUDE_RESERVE_MODE") == 1


@pytest.mark.parametrize(
    ("method", "path"), [("GET", "/v1/messages"), ("POST", "/v1/messages/count_tokens")]
)
def test_only_message_posts_count(method, path):
    reserve_observer.observe(make_mocked_request(method, path), {})
    assert _samples() == []


@pytest.mark.parametrize(
    ("kind", "project", "claim"),
    [
        ("json", "Example Slug", "claimed_private"),
        ("stream", "/fake/project", "other"),
        ("held", None, "unlabelled"),
        ("retry", "Example Slug", "claimed_private"),
    ],
)
async def test_wire_parity_and_first_dispatch_only(
    proxy_admission_app, monkeypatch, kind, project, claim
):
    stream = kind in ("stream", "held")
    calls = []
    release = asyncio.Event()

    async def upstream(request):
        calls.append((request.headers.get("Authorization"), await request.read()))
        assert project_share.PROJECT_HEADER not in request.headers
        if kind == "retry" and len(calls) == 1:
            return web.Response(status=429, headers={"Retry-After": "0"})
        if not stream:
            return web.json_response({"answer": 42}, headers={"X-Result": "json"})
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        await response.write(_START)
        await release.wait()  # Prove the proxy streams before EOF.
        await response.write(_STOP)
        return response

    # The caller has no reading. Only the account chosen by the router is at 60%.
    selected = "Bearer fake-selected"
    bid = proxy._bearer_id({"Authorization": selected})
    account = {"label": "A", "token": "fake-selected", "bearer_id": bid}
    monkeypatch.setattr(proxy, "_account_routing_enabled", lambda: True)
    monkeypatch.setattr(accounts, "routing_snapshot", lambda now=None: [account])
    monkeypatch.setattr(config, "ACCOUNT_ROUTING_MODE", "least_loaded")
    monkeypatch.setattr(config, "CENTRAL_URL", "")
    monkeypatch.setattr(config, "QUEUE_MODE", "fair")
    monkeypatch.setattr(config, "RATE_PUSHBACK_RETRIES", 1)
    monkeypatch.setattr(config, "AIMD_BACKOFF_S", 0.01)
    monkeypatch.setattr(config, "STREAM_HOLD_ON_DEFER", kind == "held")
    monkeypatch.setattr(config, "KEEPALIVE_INTERVAL_MS", 15_000)
    monkeypatch.setattr(
        web_response, "rfc822_formatted_time", lambda: "Sat, 26 Dec 2026 23:00:00 GMT"
    )
    await proxy._get_bearer_limiter(bid, "fair", 3)
    config.bearer_state[bid].update(_reading(time.time()))
    headers = {
        "Authorization": "Bearer fake-caller",
        "X-Throttle-Client-Id": "example-slug",
        project_share.SEAT_HEADER: "session/workspace/pane",
    }
    if project:
        headers[project_share.PROJECT_HEADER] = project
    app = web.Application()
    app.router.add_post("/v1/messages", upstream)
    async with TestServer(app) as server, TestClient(TestServer(proxy_admission_app)) as client:
        monkeypatch.setattr(config, "UPSTREAM", str(server.make_url("")).rstrip("/"))
        results = []
        for mode in ("off", "observe", "fault"):
            calls.clear()
            release.clear()
            monkeypatch.setattr(
                config, "CLAUDE_RESERVE_MODE", "off" if mode == "off" else "observe"
            )
            if mode == "fault":
                monkeypatch.setattr(claude_reserve, "decide", _fault)
            try:
                async with asyncio.timeout(10):
                    response = await client.post(
                        "/v1/messages?beta=true",
                        headers=headers,
                        json={"model": "claude-sonnet-4-6", "stream": stream},
                    )
                    if stream:
                        assert await response.content.readexactly(len(_START)) == _START
                        release.set()
                    body = await response.read()
            finally:
                release.set()
            assert response.status == 200
            assert body == _STOP if stream else json.loads(body) == {"answer": 42}
            assert [auth for auth, _ in calls] == [selected] * (2 if kind == "retry" else 1)
            results.append((response.status, response.raw_headers, body, list(calls)))
            assert _samples() == (
                []
                if mode == "off"
                else [
                    ({"limit": "fixed", "reason": "reached", "claimed_class": claim}, 1),
                    ({"limit": "line", "reason": "below", "claimed_class": claim}, 1),
                ]
            )
            assert metrics.REGISTRY.get_sample_value(_ERRORS) == int(mode == "fault")
        assert results[0] == results[1] == results[2]


async def test_direct_account_uses_original_observation_time(proxy_admission_state, monkeypatch):
    now = 1_800_000_000
    monkeypatch.setattr(proxy, "_account_routing_enabled", lambda: False)
    monkeypatch.setattr(time, "time", lambda: now)
    config.bearer_state["aaaa1111"] = _reading(now - 300)
    for reason in ("reached", "stale"):
        body = json.loads((await proxy.admission(None)).body)
        (row,) = body["claude_reserve"]["accounts"]
        assert row["label"] == "aaaa1111"
        assert row["fixed"]["reason"] == reason
        now += 1
    assert _samples() == []


async def test_admission_is_additive_health_unchanged(proxy_admission_state, monkeypatch):
    now = 1_800_000_000
    monkeypatch.setattr(time, "time", lambda: now)
    snapshot = [{"bearer_id": "aaaa1111", "label": "A"}, {"bearer_id": "bbbb2222", "label": "B"}]
    monkeypatch.setattr(proxy, "_account_routing_enabled", lambda: True)
    monkeypatch.setattr(accounts, "routing_snapshot", lambda now=None: snapshot)
    config.bearer_state.update(aaaa1111=_reading(now), bbbb2222=_reading(now - 301))
    monkeypatch.setattr(config, "CLAUDE_RESERVE_MODE", "off")
    before = json.loads((await proxy.admission(None)).body)
    health = (await proxy.health(None)).body
    assert "claude_reserve" not in json.loads(health)
    assert before.pop("claude_reserve") == {"mode": "off", "enforced": False, "accounts": []}
    monkeypatch.setattr(config, "CLAUDE_RESERVE_MODE", "observe")
    after = json.loads((await proxy.admission(None)).body)
    view = after.pop("claude_reserve")
    assert after == before
    assert after["allow"] and after["weekly_pacing"]["mode"] == "off"
    assert (await proxy.health(None)).body == health
    assert view["mode"] == "observe" and view["enforced"] is False
    a, b = view["accounts"]
    assert a == {
        "label": "A",
        "fixed": {"would_stop": True, "reason": "reached"},
        "line": {"would_stop": False, "reason": "below"},
    }
    assert b["fixed"] == b["line"] == {"would_stop": True, "reason": "stale"}
    monkeypatch.setattr(claude_reserve, "decide", _fault)
    failed = json.loads((await proxy.admission(None)).body)
    failed.pop("claude_reserve")
    assert failed == before
    assert metrics.REGISTRY.get_sample_value(_ERRORS) == 1
    assert _samples() == []
