"""MiniMax plan incidents exercised offline with the real gateway and fake upstream."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from contextlib import asynccontextmanager
from email.utils import formatdate
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from anthropic_throttle_proxy import config, forwarding, limiter, minimax, pacing, proxy
from anthropic_throttle_proxy.ratelimit import _bearer_id

_KEY = "fixture-minimax-key"
_FP = minimax.credential_fingerprint(_KEY)
_BID = "minimax:" + _FP
_PAYLOAD = {
    "model": "MiniMax-M4",
    "max_tokens": 512,
    "messages": [{"role": "user", "content": "Perform the assigned offline source review."}],
}
_SSE = (
    b"event: message_start\n"
    b'data: {"type":"message_start","message":{"usage":{"input_tokens":1}}}\n\n'
    b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
)


def error(code: str, *, status: int = 429, retry_after: str | None = None):
    headers = {"retry-after": retry_after} if retry_after is not None else {}
    return web.json_response(
        {
            "type": "error",
            "error": {"type": "rate_limit_error", "message": f"provider refusal ({code})"},
        },
        status=status,
        headers=headers,
    )


def success():
    return web.json_response(
        {
            "type": "message",
            "content": [{"type": "text", "text": "fixture result"}],
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
    )


def observation(now, *, state="exhausted", remaining=0, fingerprint=_FP, observed=None, reset=None):
    return {
        "version": 1,
        "provider": "minimax",
        "entries": {
            fingerprint: {
                "observed_at": now if observed is None else observed,
                "source": "minimax-token-plan-remains",
                "base_status_code": 0,
                "weekly_state": state,
                "weekly_remaining_percent": remaining,
                "weekly_start_at": now - 3600,
                "weekly_reset_at": now + 172800 if reset is None else reset,
            }
        },
    }


@pytest.fixture(autouse=True)
def isolated_plan(monkeypatch, tmp_path):
    monkeypatch.setenv("THROTTLE_MINIMAX_PLAN", "1")
    monkeypatch.setenv("THROTTLE_MINIMAX_STATE_FILE", str(tmp_path / "plan-state.json"))
    monkeypatch.setenv("THROTTLE_MINIMAX_ADMISSION_FILE", str(tmp_path / "observation.json"))
    minimax._store = None
    yield
    minimax._store = None


@pytest.fixture
def fake_gateway(monkeypatch, proxy_admission_state):
    for name, value in {
        "QUEUE_MODE": "fair",
        "MAX_CONCURRENT": 4,
        "AIMD_INITIAL_CONCURRENT": 4,
        "AIMD_MIN": 1,
        "AIMD_BACKOFF_S": 0.01,
        "CONCURRENCY_COOLDOWN_S": 0.01,
        "MIN_DISPATCH_GAP_S": 0,
        "PRIORITY_RESERVE_SLOTS": 0,
        "MAX_HOLD_RETRY_AFTER_S": 2,
        "QUEUE_MAX_WAIT_S": 2,
        "RATE_PUSHBACK_RETRIES": 0,
        "KEEPALIVE_HOLD": False,
        "STREAM_HOLD_ON_DEFER": "off",
        "ACCOUNT_ROUTING_MODE": "off",
        "API_KEY_ROUTING_MODE": "off",
        "CENTRAL_URL": "",
        "PLAN_METER_LANE": "",
        "METER_BINDINGS": {},
    }.items():
        monkeypatch.setattr(config, name, value)
    monkeypatch.setitem(config.state, "served", 0)
    monkeypatch.setitem(config.state, "admitted_holds", 0)
    pacing.set_lock(asyncio.Lock())

    @asynccontextmanager
    async def build(handler):
        upstream = web.Application()
        upstream.router.add_post("/v1/messages", handler)
        async with TestServer(upstream) as server:
            monkeypatch.setattr(config, "UPSTREAM", str(server.make_url("")).rstrip("/"))
            app = web.Application()
            app.router.add_get("/__throttle/health", proxy.health)
            app.router.add_route("*", "/{path:.*}", proxy.handler)
            async with TestClient(TestServer(app)) as client:
                yield client

    return build


async def post(client, headers=None, *, stream=False, max_tokens=512):
    request_headers = {"x-api-key": _KEY, "anthropic-version": "2023-06-01"}
    if headers is not None:
        request_headers = headers
    response = await client.post(
        "/v1/messages",
        json={**_PAYLOAD, "stream": stream, "max_tokens": max_tokens},
        headers=request_headers,
    )
    body = await response.read()
    for _ in range(5):
        await asyncio.sleep(0)
    return response.status, body, dict(response.headers)


@pytest.mark.parametrize(
    "headers",
    [
        {"x-api-key": _KEY},
        {"Authorization": "Bearer " + _KEY},
        {"aUtHoRiZaTiOn": "bEaReR " + _KEY},
        {"X-API-Key": _KEY},
        {"Authorization": "Bearer " + _KEY, "x-api-key": _KEY},
    ],
)
def test_actual_sdk_header_shapes_share_credential_identity(headers):
    assert _bearer_id(headers) == _BID


def test_different_keys_are_isolated_and_anthropic_identity_is_unchanged(monkeypatch):
    assert _bearer_id({"x-api-key": _KEY + "-other"}) != _BID
    monkeypatch.setenv("THROTTLE_MINIMAX_PLAN", "0")
    assert _bearer_id({"x-api-key": _KEY}) == "api-key"
    assert (
        _bearer_id({"Authorization": "Bearer " + _KEY})
        == hashlib.sha256(("Bearer " + _KEY).encode()).hexdigest()[:8]
    )


@pytest.mark.parametrize(
    "headers",
    [
        {"x-api-key": _KEY, "Authorization": "Bearer another-key"},
        {"x-api-key": _KEY, "Authorization": "Basic ignored"},
        {"x-api-key": ""},
        {"Authorization": "Bearer"},
        {},
    ],
)
async def test_bad_credentials_never_forward(fake_gateway, headers):
    calls = 0

    async def upstream(request):
        nonlocal calls
        calls += 1
        return success()

    async with fake_gateway(upstream) as client:
        status, _, _ = await post(client, headers)
    assert status in {400, 401}
    assert calls == 0
    assert not config.bearer_limiters


@pytest.mark.parametrize("code", ["2056", "2067"])
async def test_terminal_quota_is_not_retried_and_survives_restart(fake_gateway, monkeypatch, code):
    monkeypatch.setattr(config, "RATE_PUSHBACK_RETRIES", 5)
    calls = []

    async def upstream(request):
        calls.append(dict(request.headers))
        return error(code)

    async with fake_gateway(upstream) as client:
        first = await post(client)
        second = await post(client, {"Authorization": "Bearer " + _KEY})
        saved = minimax.initialize().path.read_text()
        minimax._store = None
        config.bearer_limiters.clear()
        config.bearer_state.clear()
        limiter._reset_retry_probe_gates()
        third = await post(client)
    assert first[0] == second[0] == third[0] == 429
    assert first[2]["x-should-retry"] == second[2]["x-should-retry"] == "false"
    assert len(calls) == 1
    assert calls[0]["x-api-key"] == _KEY
    assert "Authorization" not in calls[0]
    assert _KEY not in saved
    persisted = json.loads(saved)["entries"][_FP]
    assert persisted["phase"] == "closed"
    assert persisted["reset_at"] is None


async def test_parallel_sdk_clients_share_terminal_latch_but_other_key_serves(fake_gateway):
    calls = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def upstream(request):
        key = request.headers.get(
            "x-api-key", request.headers.get("Authorization", "").removeprefix("Bearer ")
        )
        calls.append(key)
        if key == _KEY:
            started.set()
            await release.wait()
            return error("2056")
        return success()

    async with fake_gateway(upstream) as client:
        first = asyncio.create_task(post(client, {"x-api-key": _KEY, "X-Throttle-Client-Id": "a"}))
        await asyncio.wait_for(started.wait(), 1)
        siblings = [
            asyncio.create_task(
                post(client, {"Authorization": "Bearer " + _KEY, "X-Throttle-Client-Id": str(i)})
            )
            for i in range(4)
        ]
        other = await post(client, {"x-api-key": "other-credential"})
        release.set()
        outcomes = await asyncio.wait_for(asyncio.gather(first, *siblings), 2)
    assert other[0] == 200
    assert all(item[0] == 429 for item in outcomes)
    assert calls.count(_KEY) == 1
    assert calls.count("other-credential") == 1


async def test_shared_cooldown_has_one_real_half_open_request(fake_gateway):
    calls = []
    reopened = asyncio.Event()
    finish_probe = asyncio.Event()

    async def upstream(request):
        calls.append(time.monotonic())
        if len(calls) == 1:
            return error("1039", retry_after="0.08")
        if len(calls) == 2:
            reopened.set()
            await finish_probe.wait()
        return success()

    async with fake_gateway(upstream) as client:
        first = await post(client)
        siblings = [
            asyncio.create_task(
                post(
                    client,
                    {
                        "Authorization": "Bearer " + _KEY,
                        "X-Throttle-Client-Id": str(i),
                    },
                )
            )
            for i in range(4)
        ]
        await asyncio.wait_for(reopened.wait(), 1)
        await asyncio.sleep(0.02)
        assert len(calls) == 2
        assert calls[1] - calls[0] >= 0.07
        finish_probe.set()
        outcomes = await asyncio.wait_for(asyncio.gather(*siblings), 2)
    assert first[0] == 429
    assert all(item[0] == 200 for item in outcomes)
    assert len(calls) == 5


async def test_gateway_retry_budget_is_finite_and_uses_the_shared_pause(fake_gateway, monkeypatch):
    monkeypatch.setattr(config, "RATE_PUSHBACK_RETRIES", 1)
    calls = []

    async def upstream(request):
        calls.append(time.monotonic())
        return error("2062", retry_after="0.05")

    async with fake_gateway(upstream) as client:
        status, _, _ = await asyncio.wait_for(post(client), 1)
    assert status == 429
    assert len(calls) == 2
    assert calls[1] - calls[0] >= 0.04


async def test_short_cooldown_defers_state_write_but_long_window_persists(tmp_path, monkeypatch):
    """Short cooldowns update memory without an inline fsync; long ones stay restart-durable."""
    writes = []
    real_write = minimax._write_json

    def record_write(path, payload):
        writes.append(dict(payload["entries"]))
        real_write(path, payload)

    monkeypatch.setattr(minimax, "_write_json", record_write)
    state = minimax.PlanState(tmp_path / "state.json")
    await state.note_response(
        _FP, "2062", {"retry-after": "0.05"}, status=429, started_at=time.time(), confirmed=False
    )
    assert writes == []
    assert state.entries[_FP]["phase"] == "cooldown"
    await state.note_response(
        _FP, "1039", {"retry-after": "3600"}, status=429, started_at=time.time(), confirmed=False
    )
    assert len(writes) == 1
    assert json.loads(state.path.read_text())["entries"][_FP]["code"] == "1039"


@pytest.mark.parametrize("code", ["1039", "2062"])
async def test_headerless_cooldown_is_bounded_not_a_guessed_token_ceiling(
    monkeypatch, tmp_path, code
):
    monkeypatch.setattr(config, "CONCURRENCY_COOLDOWN_S", 999)
    state = minimax.PlanState(tmp_path / "state.json")
    before = time.time()
    meta = await state.note_response(_FP, code, {}, status=429, started_at=before, confirmed=False)
    assert meta["minimax-synthetic-pause"] == "true"
    assert float(meta["retry-after"]) == 60
    assert 59 <= state.entries[_FP]["until"] - before <= 61


def test_retry_after_numeric_date_zero_and_invalid_values():
    now = 1_800_000_000.0
    assert minimax.retry_after({"Retry-After": "120"}, now) == 120
    assert minimax.retry_after({"retry-after": "0"}, now) == 0
    assert minimax.retry_after({"Retry-After": formatdate(now + 90, usegmt=True)}, now) == 90
    for bad in ["NaN", "Infinity", "-1", "junk"]:
        assert minimax.retry_after({"retry-after": bad}, now) is None
    assert proxy._pushback_pause(
        {"minimax-retry-after": "0", "minimax-synthetic-pause": "false"}
    ) == (0, False)


async def test_retry_after_is_authoritative_and_restored_without_generic_cap(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "RETRY_AFTER_RESTORE_CAP_S", 900)
    state = minimax.PlanState(tmp_path / "state.json")
    now = time.time()
    await state.note_response(
        _FP, "1039", {"retry-after": "3600"}, status=429, started_at=now, confirmed=False
    )
    minimax._store = minimax.PlanState(state.path)
    limiter.set_lock(asyncio.Lock())
    lim = await limiter._get_bearer_limiter(_BID)
    refusal = await minimax.prepare(_BID, lim)
    assert refusal is None
    assert lim.retry_after_remaining() > 3590


async def test_weekly_reset_is_a_bound_not_a_multi_day_lock(tmp_path):
    now = time.time()
    obs_path = tmp_path / "observation.json"
    obs_path.write_text(json.dumps(observation(now)))
    state = minimax.PlanState(tmp_path / "state.json", obs_path)
    await state.refresh()
    reset = state.entries[_FP]["reset_at"]
    restored = minimax.PlanState(state.path, obs_path)
    assert restored.entries[_FP]["reset_at"] == reset
    assert reset - now == 172800
    # The 2-day weekly epoch never makes the hold longer than the bounded probe.
    blocked_at = restored.entries[_FP]["blocked_at"]
    assert restored.refusal(_FP, blocked_at + 30).status == 429
    assert restored.refusal(_FP, blocked_at + minimax._TERMINAL_REPROBE_S + 1) is None
    assert restored.entries[_FP]["phase"] == "probe"
    assert limiter.retry_probe_required(_BID)
    assert limiter.try_begin_retry_probe(_BID)
    assert not limiter.try_begin_retry_probe(_BID)


async def test_credit_top_up_reopens_through_one_bounded_probe(fake_gateway, tmp_path):
    """Adding credits cannot clear an observation: the probe is the release path."""
    calls = []

    async def upstream(request):
        calls.append(1)
        return error("2056") if len(calls) == 1 else success()

    async with fake_gateway(upstream) as client:
        first = await post(client)
        second = await post(client)
        assert first[0] == second[0] == 429
        assert second[2]["x-should-retry"] == "false"
        assert len(calls) == 1
        state = minimax.initialize()
        entry = state.entries[_FP]
        assert entry["phase"] == "closed"
        aged = minimax._TERMINAL_REPROBE_S + 1
        state.entries[_FP] = {
            **entry,
            "blocked_at": entry["blocked_at"] - aged,
            "reprobe_at": entry["reprobe_at"] - aged,
        }
        state._dirty = True
        await state.persist()
        minimax._store = None
        third = await post(client)
    assert third[0] == 200
    assert b"fixture result" in third[1]
    assert len(calls) == 2
    assert _FP not in minimax.PlanState(tmp_path / "plan-state.json").entries


async def test_positive_meter_only_rearms_and_old_inflight_success_cannot_clear(tmp_path):
    now = time.time()
    obs_path = tmp_path / "observation.json"
    state = minimax.PlanState(tmp_path / "state.json", obs_path)
    await state.note_response(_FP, "2056", {}, status=429, started_at=now, confirmed=False)
    blocked_at = state.entries[_FP]["blocked_at"]
    obs_path.write_text(
        json.dumps(
            observation(
                now,
                state="allowed",
                remaining=10,
                observed=blocked_at + 0.001,
            )
        )
    )
    await state.refresh()
    assert state.entries[_FP]["phase"] == "probe"
    await state.note_response(
        _FP,
        None,
        {},
        status=200,
        started_at=blocked_at - 1,
        confirmed=True,
        probe_generation=state.entries[_FP]["generation"],
        owns_probe=True,
    )
    assert _FP in state.entries
    await state.note_response(
        _FP,
        None,
        {},
        status=200,
        started_at=blocked_at + 1,
        confirmed=True,
        probe_generation=state.entries[_FP]["generation"],
        owns_probe=True,
    )
    assert _FP not in state.entries


@pytest.mark.parametrize(
    "change",
    [
        {"observed_at": -1},
        {"observed_at": float("nan")},
        {"weekly_remaining_percent": 0},
        {"weekly_state": "unknown"},
        {"base_status_code": 1000},
    ],
)
async def test_invalid_positive_observation_cannot_reopen(tmp_path, change):
    now = time.time()
    path = tmp_path / "observation.json"
    state = minimax.PlanState(tmp_path / "state.json", path)
    await state.note_response(_FP, "2056", {}, status=429, started_at=now, confirmed=False)
    value = observation(now, state="allowed", remaining=20, observed=now + 0.1)
    value["entries"][_FP].update(change)
    path.write_text(json.dumps(value))
    await state.refresh()
    assert state.entries[_FP]["phase"] == "closed"


async def test_missing_old_foreign_and_five_hour_evidence_cannot_reopen(tmp_path):
    now = time.time()
    path = tmp_path / "observation.json"
    state = minimax.PlanState(tmp_path / "state.json", path)
    await state.note_response(_FP, "2056", {}, status=429, started_at=now, confirmed=False)
    for value in [
        observation(now, state="allowed", remaining=10, observed=now - 500),
        observation(now, state="allowed", remaining=10, observed=now + 60),
        observation(now, state="allowed", remaining=10, fingerprint="f" * 64),
        {
            "version": 1,
            "provider": "minimax",
            "entries": {_FP: {"interval_remaining_percent": 100}},
        },
    ]:
        path.write_text(json.dumps(value))
        await state.refresh()
        assert state.entries[_FP]["phase"] == "closed"
    path.unlink()
    await state.refresh()
    assert state.entries[_FP]["phase"] == "closed"


async def test_corrupt_persisted_state_stays_closed_and_health_never_reads_disk(
    tmp_path, monkeypatch
):
    path = tmp_path / "state.json"
    path.write_text("{broken")
    minimax._store = minimax.PlanState(path)
    assert minimax._store.refusal(_FP, time.time()).status == 503
    monkeypatch.setattr(minimax, "_read_json", lambda *_: pytest.fail("health performed file I/O"))
    assert minimax.health()["state_error"]


@pytest.mark.parametrize("stream_hold", [False, True])
@pytest.mark.parametrize("priority", [False, True])
async def test_latch_after_queue_and_pacing_prevents_another_transport(
    fake_gateway, monkeypatch, stream_hold, priority
):
    physical_calls = 0
    quota_started = asyncio.Event()
    quota_reply = asyncio.Event()
    waiting_at_pacer = asyncio.Event()
    release_pacer = asyncio.Event()
    paced = 0

    async def upstream(request):
        nonlocal physical_calls
        physical_calls += 1
        if physical_calls == 1:
            return success()
        quota_started.set()
        await quota_reply.wait()
        return error("2056")

    async def controlled_pacer():
        nonlocal paced
        paced += 1
        if paced == 3:
            waiting_at_pacer.set()
            await release_pacer.wait()

    monkeypatch.setattr(forwarding, "_pace_dispatch", controlled_pacer)
    monkeypatch.setattr(pacing, "_pace_dispatch", controlled_pacer)
    monkeypatch.setattr(config, "PRIORITY_RESERVE_SLOTS", 2 if priority else 0)
    if stream_hold:
        monkeypatch.setattr(config, "STREAM_HOLD_ON_DEFER", "on")
    async with fake_gateway(upstream) as client:
        assert (await post(client))[0] == 200
        first = asyncio.create_task(post(client, stream=stream_hold))
        await asyncio.wait_for(quota_started.wait(), 1)
        second = asyncio.create_task(
            post(
                client,
                {"Authorization": "Bearer " + _KEY},
                stream=stream_hold,
                max_tokens=1 if priority else 512,
            )
        )
        await asyncio.wait_for(waiting_at_pacer.wait(), 1)
        quota_reply.set()
        await asyncio.wait_for(first, 1)
        release_pacer.set()
        status, body, _ = await asyncio.wait_for(second, 1)
        assert physical_calls == 2
        assert b"2056" in body
        assert status == (200 if stream_hold else 429)


@pytest.mark.parametrize("wrapped", ["json", "sse"])
@pytest.mark.parametrize("stream_hold", [False, True])
@pytest.mark.parametrize("code", ["2056", "2067"])
async def test_http_200_error_envelope_closes_instead_of_reopening(
    fake_gateway, monkeypatch, wrapped, stream_hold, code
):
    monkeypatch.setattr(config, "RATE_PUSHBACK_RETRIES", 3)
    if stream_hold:
        monkeypatch.setattr(config, "STREAM_HOLD_ON_DEFER", "on")
    calls = 0

    async def upstream(request):
        nonlocal calls
        calls += 1
        if wrapped == "json":
            return error(code, status=200)
        return web.Response(
            body=(
                "event: error\ndata: "
                + json.dumps(
                    {
                        "type": "error",
                        "error": {"type": "rate_limit_error", "message": f"quota ({code})"},
                    }
                )
                + "\n\n"
            ).encode(),
            content_type="text/event-stream",
        )

    async with fake_gateway(upstream) as client:
        first = await post(client, stream=stream_hold)
        second = await post(client, {"Authorization": "Bearer " + _KEY})
    assert code.encode() in first[1]
    if stream_hold:
        assert b"event: error" in first[1]
    assert second[0] == 429
    assert calls == 1
    assert minimax.initialize().entries[_FP]["phase"] == "closed"
    assert json.loads(minimax.initialize().path.read_text())["entries"][_FP]["code"] == code
    assert limiter.retry_probe_required(_BID)
    assert not limiter.retry_probe_inflight(_BID)


def test_generated_text_with_numeric_code_is_not_an_error():
    body = json.dumps(
        {"type": "message", "content": [{"type": "text", "text": "Example (2056)"}]}
    ).encode()
    assert minimax.response_code(body) is None


def sse_delta(text: str, n: int = 1) -> bytes:
    return (
        b"event: content_block_delta\ndata: "
        + json.dumps(
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": text * n},
            }
        ).encode()
        + b"\n\n"
    )


def sse_error(message: str, **extra) -> bytes:
    err = {"type": "rate_limit_error", "message": message, **extra}
    return b"event: error\ndata: " + json.dumps({"type": "error", "error": err}).encode() + b"\n\n"


async def assert_midstream_2056_closes(fake_gateway, body: bytes, *, second_stream: bool):
    calls = 0

    async def upstream(request):
        nonlocal calls
        calls += 1
        return web.Response(body=body, content_type="text/event-stream")

    async with fake_gateway(upstream) as client:
        first = await post(client, stream=True)
        second = await post(client, stream=second_stream)
    assert first[0] == 200 and b"2056" in first[1]
    assert second[0] == 429 and second[2]["x-should-retry"] == "false"
    assert calls == 1
    assert minimax.initialize().entries[_FP]["code"] == "2056"


async def test_midsseam_2056_error_after_long_text_closes_weekly_plan(fake_gateway):
    """A 2056 error event past the 64 KiB head cut must not vanish from capture."""
    pad = sse_delta("x", 85000)
    err = sse_error("Token Plan weekly (2056)")
    # >65 KiB padding on both sides puts the 2056 frame in the discarded middle.
    body = pad + err + sse_delta("y", 90000) + _SSE
    err_end = body.find(b"2056") + len(b"2056")
    assert 65536 < body.find(b"2056") and err_end < len(body) - 65536
    await assert_midstream_2056_closes(fake_gateway, body, second_stream=True)


async def test_oversized_sse_error_line_and_split_chunks_still_close_plan(fake_gateway):
    # Stop bytes in the tail make an unexamined capture look like a completion.
    body = sse_error("weekly quota (2056)", request_id="r" * 140000) + _SSE
    await assert_midstream_2056_closes(fake_gateway, body, second_stream=False)


def test_incremental_sse_scan_ignores_text_quoting_codes_and_prefers_terminal():
    cap = minimax.ResponseCapture("")
    # Generated text contains JSON-looking text and "(2056)", but inside a text delta.
    text_payload = sse_delta('Example code: {"error":{"code":"2056"}} (2056) ', 8)
    for i in range(0, len(text_payload), 17):
        cap.feed(text_payload[i : i + 17])
    assert cap.observed_code is None

    line = b"data: " + json.dumps({"type": "error", "error": {"message": "weekly (2056)"}}).encode()
    for i in range(0, len(line), 7):
        cap.feed(line[i : i + 7])
    cap.feed(b"\n\n")
    assert cap.observed_code == "2056"
    later = (
        b"data: "
        + json.dumps({"type": "error", "error": {"message": "rate (1039)"}}).encode()
        + b"\n\n"
    )
    cap.feed(later)
    assert cap.observed_code == "2056"


async def test_generated_text_quoting_2056_across_middle_does_not_close_plan(fake_gateway):
    calls = 0

    async def upstream(request):
        nonlocal calls
        calls += 1
        quoted = sse_delta('note "error":{"code":"2056"} weekly (2056) ', 120)
        return web.Response(
            body=quoted + sse_delta("tail ", 6000) + _SSE, content_type="text/event-stream"
        )

    async with fake_gateway(upstream) as client:
        first = await post(client, stream=True)
        second = await post(client, stream=True)
    assert calls == 2
    assert first[0] == second[0] == 200
    assert minimax.initialize().entries.get(_FP) is None


async def test_weekly_exhaustion_dominates_newer_transient_and_preserves_retry_after(tmp_path):
    now = time.time()
    path = tmp_path / "observation.json"
    state = minimax.PlanState(tmp_path / "state.json", path)
    await state.note_response(
        _FP, "1039", {"retry-after": "3600"}, status=429, started_at=now, confirmed=False
    )
    until = state.entries[_FP]["until"]
    path.write_text(json.dumps(observation(now, observed=now - 60)))
    await state.refresh()
    assert state.entries[_FP]["phase"] == "closed"
    assert state.entries[_FP]["code"] == "2056"
    assert state.entries[_FP]["until"] == until
    await state.note_response(_FP, "1039", {}, status=429, started_at=now, confirmed=False)
    assert state.entries[_FP]["phase"] == "closed"
    assert state.entries[_FP]["until"] == until
    path.write_text(
        json.dumps(
            observation(
                now,
                state="allowed",
                remaining=10,
                observed=now + 0.001,
            )
        )
    )
    await state.refresh()
    assert state.entries[_FP]["phase"] == "probe"
    minimax._store = minimax.PlanState(state.path, path)
    limiter.set_lock(asyncio.Lock())
    lim = await limiter._get_bearer_limiter(_BID)
    assert await minimax.prepare(_BID, lim) is None
    assert lim.retry_after_remaining() > 3590


@pytest.mark.parametrize("stream_hold", [False, True])
async def test_real_stream_completion_reopens_after_cooldown(
    fake_gateway, monkeypatch, stream_hold
):
    import gzip

    calls = 0
    if stream_hold:
        monkeypatch.setattr(config, "STREAM_HOLD_ON_DEFER", "on")

    async def upstream(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return error("1039", retry_after="0")
        return web.Response(
            body=gzip.compress(_SSE),
            content_type="text/event-stream",
            headers={"Content-Encoding": "gzip"},
        )

    async with fake_gateway(upstream) as client:
        await post(client, stream=stream_hold)
        status, body, _ = await post(client, stream=stream_hold)
        assert status == 200
        assert b"message_stop" in body
        assert _FP not in minimax.initialize().entries
        assert not limiter.retry_probe_required(_BID)
    assert calls == 2


@pytest.mark.parametrize("rearm", ["observation", "reset"])
async def test_backdated_quota_observation_cannot_make_old_inflight_success_the_probe(
    fake_gateway,
    rearm,
    monkeypatch,
):
    calls = 0
    old_started = asyncio.Event()
    release_old = asyncio.Event()
    probe_started = asyncio.Event()
    release_probe = asyncio.Event()

    async def upstream(request):
        nonlocal calls
        calls += 1
        if calls == 2:
            old_started.set()
            await release_old.wait()
        elif calls == 3:
            probe_started.set()
            await release_probe.wait()
        return success()

    async with fake_gateway(upstream) as client:
        assert (await post(client))[0] == 200
        old = asyncio.create_task(post(client, {"x-api-key": _KEY, "X-Throttle-Client-Id": "old"}))
        await asyncio.wait_for(old_started.wait(), 1)
        now = time.time()
        state = minimax.initialize()
        # File I/O must not advance the plan past reset before we assert the 429.
        if rearm == "reset":
            monkeypatch.setattr(minimax, "time", SimpleNamespace(time=lambda: now))
        reset = now + 1 if rearm == "reset" else now + 172800
        state.admission_path.write_text(
            json.dumps(observation(now, observed=now - 10, reset=reset))
        )
        assert (await post(client))[0] == 429
        closed_generation = state.entries[_FP]["generation"]
        if rearm == "reset":
            now = reset
        else:
            state.admission_path.write_text(
                json.dumps(
                    observation(
                        now,
                        state="allowed",
                        remaining=10,
                        observed=time.time(),
                    )
                )
            )
        probe = asyncio.create_task(
            post(
                client,
                {
                    "Authorization": "Bearer " + _KEY,
                    "X-Throttle-Client-Id": "probe",
                },
            )
        )
        await asyncio.wait_for(probe_started.wait(), 1)
        assert state.entries[_FP]["generation"] != closed_generation
        release_old.set()
        assert (await asyncio.wait_for(old, 1))[0] == 200
        assert state.entries[_FP]["phase"] == "probe"
        assert limiter.retry_probe_inflight(_BID)
        waiting = asyncio.create_task(
            post(
                client,
                {
                    "x-api-key": _KEY,
                    "X-Throttle-Client-Id": "waiting",
                },
            )
        )
        await asyncio.sleep(0.02)
        assert calls == 3
        release_probe.set()
        assert (await asyncio.wait_for(probe, 1))[0] == 200
        assert (await asyncio.wait_for(waiting, 1))[0] == 200
        assert _FP not in state.entries
    assert calls == 4


async def test_late_retry_after_is_preserved_while_quota_stays_closed_and_after_probe(tmp_path):
    now = time.time()
    path = tmp_path / "observation.json"
    state = minimax.PlanState(tmp_path / "state.json", path)
    await state.note_response(_FP, "2056", {}, status=429, started_at=now, confirmed=False)
    blocked = state.entries[_FP]["blocked_at"]
    meta = await state.note_response(
        _FP,
        "2062",
        {"Retry-After": formatdate(now + 7200, usegmt=True)},
        status=429,
        started_at=now - 1,
        confirmed=False,
    )
    assert float(meta["retry-after"]) > 7190
    assert state.entries[_FP]["phase"] == "closed"
    assert state.entries[_FP]["blocked_at"] == blocked
    until = state.entries[_FP]["until"]
    path.write_text(
        json.dumps(
            observation(
                now,
                state="allowed",
                remaining=10,
                observed=blocked + 0.001,
            )
        )
    )
    await state.refresh()
    generation = state.entries[_FP]["generation"]
    # A different/old generation and a non-owner cannot establish recovery.
    for proof in [
        {"probe_generation": "0" * 32, "owns_probe": True},
        {"probe_generation": generation, "owns_probe": False},
    ]:
        await state.note_response(
            _FP,
            None,
            {},
            status=200,
            started_at=now + 1,
            confirmed=True,
            **proof,
        )
        assert state.entries[_FP]["phase"] == "probe"
    await state.note_response(
        _FP,
        None,
        {},
        status=200,
        started_at=now + 1,
        confirmed=True,
        probe_generation=generation,
        owns_probe=True,
    )
    assert state.entries[_FP]["phase"] == "cooldown"
    assert state.entries[_FP]["code"] == "2062"
    assert state.entries[_FP]["until"] == until
    minimax._store = minimax.PlanState(state.path)
    limiter.set_lock(asyncio.Lock())
    lim = await limiter._get_bearer_limiter(_BID)
    assert await minimax.prepare(_BID, lim) is None
    assert lim.retry_after_remaining() > 7190
