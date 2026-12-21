"""Google Vertex lane: one bucket for rotating tokens, held 429s, a USD ceiling.

21/12/2026 17:11 BRT: 38 Pi seats reached Vertex directly in one minute. Google
answered 123 requests with 429, 20 sessions stopped on it, and the spend then closed
the billing account (403).
"""

import asyncio
import json
import time

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from anthropic_throttle_proxy import config, limiter, metered_spend, proxy, ratelimit, vertex

NEON = "/v1/projects/p/locations/global/publishers/google/models/gemini-4-neon"
STREAM = f"{NEON}:streamGenerateContent?alt=sse"
BODY = {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}
EXHAUSTED = {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}}
UNPAID = {
    "error": {
        "code": 403,
        "message": "There are issues with your billing account, please resolve / pay",
        "status": "PERMISSION_DENIED",
    }
}


def _sse(*usages: dict) -> bytes:
    return b"".join(
        b"data: " + json.dumps({"candidates": [], "usageMetadata": u}).encode() + b"\r\n\r\n"
        for u in usages
    )


USAGE = _sse(
    {"promptTokenCount": 1000, "candidatesTokenCount": 5, "totalTokenCount": 1005},
    {
        "promptTokenCount": 1000,
        "cachedContentTokenCount": 800,
        "candidatesTokenCount": 30,
        "thoughtsTokenCount": 20,
        "totalTokenCount": 1050,
        "promptTokensDetails": [{"modality": "TEXT", "tokenCount": 1000}],
    },
)


@pytest.fixture
def lane(monkeypatch):
    monkeypatch.setenv("THROTTLE_VERTEX_LANE", "1")
    monkeypatch.setattr(config, "API_KEY_USD_CEILING", 20.0)
    monkeypatch.setattr(config, "QUEUE_MODE", "fair")
    monkeypatch.setattr(config, "QUEUE_MAX_WAIT_S", 0.0)
    monkeypatch.setattr(config, "MAX_CONCURRENT", 4)
    monkeypatch.setattr(config, "RATE_PUSHBACK_RETRIES", 20)
    for module in (config, limiter, proxy):
        for name, value in (("AIMD_BACKOFF_S", 0.05), ("AIMD_INITIAL_CONCURRENT", 4)):
            if hasattr(module, name):
                monkeypatch.setattr(module, name, value)


async def _serve(monkeypatch, app, handler, run):
    upstream = web.Application()
    upstream.router.add_post("/{path:.*}", handler)
    async with TestServer(upstream) as origin:
        monkeypatch.setattr(config, "UPSTREAM", str(origin.make_url("")).rstrip("/"))
        async with TestClient(TestServer(app)) as client:
            return await run(client)


def _post(client, seat: int = 0, url: str = STREAM):
    return client.post(url, json=BODY, headers={"Authorization": f"Bearer ya29.seat-{seat}"})


def test_rotating_tokens_share_one_bucket(monkeypatch) -> None:
    a, b = ({"Authorization": f"Bearer ya29.{n}"} for n in "ab")
    assert ratelimit._bearer_id(a) != ratelimit._bearer_id(b)
    monkeypatch.setenv("THROTTLE_VERTEX_LANE", "1")
    assert ratelimit._bearer_id(a) == ratelimit._bearer_id(b) == vertex.BEARER_ID
    assert ratelimit._bearer_id({}) == "_anon"


def test_the_model_comes_from_the_path_only_on_this_lane(monkeypatch) -> None:
    path = STREAM.split("?")[0].lstrip("/")
    assert vertex.generation_model(path) == ""
    assert not proxy._retry_after_blocks_path(path)
    monkeypatch.setenv("THROTTLE_VERTEX_LANE", "1")
    assert vertex.generation_model(path) == "gemini-4-neon"
    assert vertex.generation_model(f"{NEON}:generateContent") == "gemini-4-neon"
    assert vertex.generation_model(f"{NEON}:countTokens") == ""
    assert proxy._retry_after_blocks_path(path)


def test_usage_is_cumulative_so_the_last_chunk_wins() -> None:
    assert ratelimit._parse_sse_usage(USAGE) == {
        "input": 200,
        "cache_read": 800,
        "output": 50,
        "cache_creation": 0,
    }
    # An intermediate chunk may carry only the traffic type.
    assert ratelimit._parse_sse_usage(USAGE + _sse({"trafficType": "ON_DEMAND"}))["output"] == 50


@pytest.mark.asyncio
async def test_a_burst_of_seats_never_sees_googles_429(
    monkeypatch, lane, proxy_admission_app
) -> None:
    live = peak = refused = 0

    async def google(request: web.Request) -> web.Response:
        nonlocal live, peak, refused
        live += 1
        peak = max(peak, live)
        try:
            await asyncio.sleep(0.01)
            if live > 2:  # more than Google takes right now
                refused += 1
                return web.json_response(EXHAUSTED, status=429)
            return web.Response(body=USAGE, content_type="text/event-stream")
        finally:
            live -= 1

    async def run(client):
        answers = await asyncio.gather(*(_post(client, seat) for seat in range(12)))
        return [a.status for a in answers], [await a.read() for a in answers]

    statuses, bodies = await asyncio.wait_for(
        _serve(monkeypatch, proxy_admission_app, google, run), 30
    )
    assert statuses == [200] * 12
    assert set(bodies) == {USAGE}
    assert refused > 0, "the fake upstream never pushed back, so nothing was proven"
    assert peak <= 4, "seats with different tokens were not one bucket"
    assert set(config.bearer_state) == {vertex.BEARER_ID}


@pytest.mark.asyncio
async def test_spend_is_counted_and_the_ceiling_refuses_without_egress(
    monkeypatch, lane, proxy_admission_app
) -> None:
    calls = 0

    async def google(_request: web.Request) -> web.Response:
        nonlocal calls
        calls += 1
        return web.Response(body=USAGE, content_type="text/event-stream")

    async def run(client):
        assert (await _post(client)).status == 200
        spent = 0.0
        for _ in range(100):  # recorded after the client already has its reply
            spent = metered_spend.window_spend(config.API_KEY_SPEND_FILE, 86400, time.time())
            if spent:
                break
            await asyncio.sleep(0.01)
        # 200 fresh x $3 + 800 cached x $0.15 + 50 out x $15, per million.
        assert spent == pytest.approx(0.00147)
        monkeypatch.setattr(config, "API_KEY_USD_CEILING", 0.001)
        over = await _post(client, 1)
        unpriced = await _post(client, url=STREAM.replace("gemini-4-neon", "gemini-9-new"))
        return over.status, await over.json(), unpriced.status

    status, body, unpriced = await _serve(monkeypatch, proxy_admission_app, google, run)
    assert (status, unpriced, calls) == (402, 402, 1)
    # Pi reads "out of budget" as final, so a seat stops instead of retrying.
    assert "out of budget" in body["error"]["message"]


@pytest.mark.asyncio
async def test_unpaid_billing_is_relayed_once_and_the_lane_reopens_by_itself(
    monkeypatch, lane, proxy_admission_app
) -> None:
    calls, paid = 0, False

    async def google(_request: web.Request) -> web.Response:
        nonlocal calls
        calls += 1
        if paid:
            return web.Response(body=USAGE, content_type="text/event-stream")
        return web.json_response(UNPAID, status=403)

    async def run(client):
        nonlocal paid
        refusals = [await _post(client, seat) for seat in range(5)]
        assert [r.status for r in refusals] == [403] * 5
        assert "billing account" in (await refusals[0].json())["error"]["message"]
        assert calls == 5  # relayed at once, never retried
        paid = True
        return (await _post(client)).status

    assert await _serve(monkeypatch, proxy_admission_app, google, run) == 200
