"""The acceptance checks. Each one injects a fault at provider `alpha` and reads the result
from the mock providers and from what a client observed. Nothing here asks the gateway
whether it is healthy."""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass, field

import aiohttp

from .mock_provider import MockProvider
from .targets import Target

MODELS = {"alpha": "MiniMax-M4", "beta": "model-b"}


@dataclass
class Result:
    status: int
    body: bytes = b""
    headers: dict = field(default_factory=dict)
    elapsed: float = 0.0
    error: str = ""
    events: list[str] = field(default_factory=list)
    finished: bool = False


@dataclass
class Env:
    target: Target
    mocks: dict[str, MockProvider]
    session: aiohttp.ClientSession

    async def call(
        self,
        provider: str,
        *,
        stream: bool = False,
        timeout: float = 10.0,
        stop_after: int | None = None,
    ) -> Result:
        headers = {
            "authorization": f"Bearer acceptance-{provider}",
            "anthropic-version": "2023-06-01",
        }
        body = {
            "model": MODELS[provider],
            "max_tokens": 64,
            "stream": stream,
            "messages": [{"role": "user", "content": "ping"}],
        }
        started = time.monotonic()
        result = Result(status=0)
        try:
            async with self.session.post(
                self.target.base(provider) + "/v1/messages",
                json=body,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as response:
                result.status, result.headers = (
                    response.status,
                    {k.lower(): v for k, v in response.headers.items()},
                )
                if stream and response.status == 200:
                    async for line in response.content:
                        if line.startswith(b"data: "):
                            payload = json.loads(line[6:])
                            if payload.get("type") == "content_block_delta":
                                result.events.append(payload["delta"]["text"])
                                if stop_after is not None and len(result.events) >= stop_after:
                                    response.close()  # client walks away mid-stream
                                    break
                            result.finished = result.finished or payload.get("type") == "message_stop"
                else:
                    result.body = await response.read()
        except (TimeoutError, aiohttp.ClientError) as exc:
            result.error = type(exc).__name__
        result.elapsed = time.monotonic() - started
        return result

    async def burst(self, provider: str, count: int, **kwargs) -> list[Result]:
        return list(await asyncio.gather(*(self.call(provider, **kwargs) for _ in range(count))))


def p95(results: list[Result]) -> float:
    ordered = sorted(r.elapsed for r in results)
    return ordered[max(0, int(len(ordered) * 0.95) - 1)]


def healthy(results: list[Result], limit_s: float, what: str) -> None:
    bad = [r.status or r.error for r in results if r.status != 200]
    assert not bad, f"{what}: unrelated provider failed: {bad}"
    assert p95(results) < limit_s, f"{what}: unrelated provider p95 {p95(results):.2f}s >= {limit_s}s"


async def exhausted_allowance_is_contained(env: Env) -> None:
    """Rows 1, 2: one provider exhausts its allowance; no futile retry loop; others unaffected."""
    alpha, beta = env.mocks["alpha"], env.mocks["beta"]
    alpha.mode = "exhausted"
    first = await env.call("alpha")
    assert first.status in (429, 503), f"exhausted provider answered {first.status or first.error}"
    alpha_results, beta_results = await asyncio.gather(env.burst("alpha", 12, timeout=5), env.burst("beta", 12))
    healthy(beta_results, 1.0, "exhausted allowance")
    assert len(beta.arrivals) == 12, f"provider beta saw {len(beta.arrivals)} of 12 requests"
    assert all(r.status in (429, 503) for r in alpha_results), [r.status or r.error for r in alpha_results]
    assert len(alpha.arrivals) <= 2, (
        f"futile retries: exhausted provider received {len(alpha.arrivals)} requests for 13 client calls"
    )
    assert max(r.elapsed for r in alpha_results) < 2.0, "refusals must release the caller at once"
    for r in [first, *alpha_results]:
        payload = json.loads(r.body)
        assert payload.get("type") == "error" or "error" in payload, "refusal is not a structured error"
    assert first.headers.get("x-should-retry") == "false" or "retry-after" in first.headers, "refusal carries no retry directive"


async def hang_is_contained(env: Env) -> None:
    """Row 3: a provider hangs; other requests and every health endpoint stay responsive."""
    env.mocks["alpha"].mode = "hang"
    hung = asyncio.gather(*(env.call("alpha", timeout=3) for _ in range(2)))
    await asyncio.sleep(0.3)
    healthy(await env.burst("beta", 8), 1.0, "hang")
    for provider in ("alpha", "beta"):
        started = time.monotonic()
        async with env.session.get(
            env.target.base(provider) + env.target.health_path,
            timeout=aiohttp.ClientTimeout(total=2),
        ) as r:
            assert r.status == 200
        assert time.monotonic() - started < 1.0, f"health of {provider} slow while alpha hangs"
    results = await hung
    assert all(r.status != 200 for r in results)
    for _ in range(50):  # up to 5 s for the gateway to notice the departed clients
        if env.mocks["alpha"].inflight == 0:
            break
        await asyncio.sleep(0.1)
    assert env.mocks["alpha"].inflight == 0, (
        f"{env.mocks['alpha'].inflight} hung upstream requests still held 5 s after their clients left"
    )
    env.mocks["alpha"].mode = "ok"
    again = await env.call("alpha", timeout=5)
    assert again.status == 200, f"slots of the departed clients were not reusable: {again.status or again.error}"


async def departed_queued_clients_are_not_dispatched(env: Env) -> None:
    """Rows 5, 12: a client that leaves while it waits in the queue must never reach the provider."""
    alpha = env.mocks["alpha"]
    assert (await env.call("alpha")).status == 200  # settle the lane before the measurement
    alpha.reset_counters()
    alpha.mode, alpha.slow_s = "slow", 2.0
    holders = asyncio.gather(*(env.call("alpha", timeout=15) for _ in range(2)))  # fill both slots
    await asyncio.sleep(0.3)
    leavers = await env.burst("alpha", 4, timeout=0.5)  # queue behind them, then walk away
    assert all(r.status != 200 for r in leavers)
    held = await holders
    assert [r.status for r in held] == [200, 200], [r.status or r.error for r in held]
    await asyncio.sleep(1.0)
    assert len(alpha.arrivals) == 2, f"provider received {len(alpha.arrivals)} requests; 4 of the 6 clients had left the queue"
    alpha.mode = "ok"
    assert (await env.call("alpha", timeout=5)).status == 200


async def crash_is_contained(env: Env, *, graceful: bool) -> None:
    """Rows 4, 10: a provider's worker crashes or is redeployed; unrelated streams are not interrupted."""
    beta = env.mocks["beta"]
    beta.stream_events, beta.stream_interval_s = 30, 0.1
    stream = asyncio.create_task(env.call("beta", stream=True, timeout=20))
    await asyncio.sleep(1.0)
    if graceful:
        await env.target.restart("alpha")
    else:
        await env.target.kill("alpha")
    result = await stream
    assert result.finished and result.events == [f"beta-{i};" for i in range(30)], (
        f"unrelated stream was disturbed: {len(result.events)} of 30 events, finished={result.finished}, error={result.error}"
    )
    healthy(await env.burst("beta", 4), 1.0, "crash")
    if not graceful:
        dead = await env.call("alpha", timeout=2)
        assert dead.status != 200, "killed provider domain still answered: the kill did not kill anything"
        await env.target.restart("alpha")
    back = await env.call("alpha")
    assert back.status == 200 and len(env.mocks["alpha"].arrivals) >= 1, f"provider did not recover: {back.status or back.error}"


async def queue_saturation_is_contained(env: Env) -> None:
    """Row 5: a provider's queue saturates; no cross-provider backpressure; its own bound holds."""
    alpha = env.mocks["alpha"]
    alpha.mode, alpha.slow_s = "slow", 1.0
    queued = asyncio.gather(*(env.call("alpha", timeout=15) for _ in range(8)))
    await asyncio.sleep(0.3)
    healthy(await env.burst("beta", 12), 1.0, "queue saturation")
    results = await queued
    assert [r.status for r in results] == [200] * 8, [r.status or r.error for r in results]
    assert len(alpha.arrivals) == 8 and len(env.mocks["beta"].arrivals) == 12, (
        f"providers saw {len(alpha.arrivals)}/8 and {len(env.mocks['beta'].arrivals)}/12 requests"
    )
    assert alpha.max_inflight <= 2, f"admission bound 2 exceeded: provider saw {alpha.max_inflight} concurrent requests"


async def expired_credential_is_contained(env: Env) -> None:
    """Row 6: a credential expires; only its scope is affected; no retry amplification."""
    alpha = env.mocks["alpha"]
    alpha.mode = "auth"
    alpha_results, beta_results = await asyncio.gather(env.burst("alpha", 6), env.burst("beta", 6))
    healthy(beta_results, 1.0, "expired credential")
    assert all(r.status == 401 for r in alpha_results), [r.status or r.error for r in alpha_results]
    assert 1 <= len(alpha.arrivals) <= 6, f"auth failure amplified: {len(alpha.arrivals)} upstream requests for 6 client calls"


async def client_disconnect_releases_upstream(env: Env) -> None:
    """Row 12: the client disconnects mid-stream; the upstream request is cancelled."""
    beta = env.mocks["beta"]
    beta.stream_events, beta.stream_interval_s = 100, 0.1
    result = await env.call("beta", stream=True, stop_after=3)
    assert len(result.events) == 3
    for _ in range(40):
        if beta.inflight == 0:
            break
        await asyncio.sleep(0.1)
    assert beta.inflight == 0 and beta.aborted >= 1, (
        f"upstream still streaming after the client left (inflight={beta.inflight}, aborted={beta.aborted})"
    )
    beta.stream_events = 3
    assert (await env.call("beta")).status == 200


async def partial_stream_failure_is_not_replayed(env: Env) -> None:
    """Row 13: the stream fails after partial delivery; no silent replay, no fabricated completion."""
    alpha = env.mocks["alpha"]
    alpha.mode, alpha.stream_events, alpha.fail_after_events = "stream_fail", 10, 3
    result = await env.call("alpha", stream=True, timeout=10)
    assert 1 <= len(result.events) <= 3, f"client saw {len(result.events)} events from a stream that died after 3"
    assert not result.finished, "client was told the generation completed"
    await asyncio.sleep(1.0)
    assert len(alpha.arrivals) == 1, f"request replayed after partial delivery: provider saw {len(alpha.arrivals)} requests"


async def closure_survives_restart_and_recovers(env: Env, *, reprobe_bound_s: float) -> None:
    """Rows 11, 14: durable closure survives a restart; eligible work resumes when the provider recovers."""
    alpha = env.mocks["alpha"]
    alpha.mode = "exhausted"
    assert (await env.call("alpha")).status in (429, 503)
    seen = len(alpha.arrivals)
    await env.target.restart("alpha")
    after = await env.call("alpha")
    assert after.status in (429, 503) and len(alpha.arrivals) == seen, (
        f"closure lost on restart: status {after.status}, provider arrivals {seen} -> {len(alpha.arrivals)}"
    )
    alpha.mode = "ok"
    deadline = time.monotonic() + reprobe_bound_s
    while time.monotonic() < deadline:
        if (await env.call("alpha")).status == 200:
            return
        await asyncio.sleep(3)
    raise AssertionError(f"provider recovered but the gateway did not resume within {reprobe_bound_s}s")


def rss_bytes(pids: list[int]) -> int:
    """Resident set of the gateway processes, read from the OS (not from the gateway)."""
    page = os.sysconf("SC_PAGE_SIZE")
    total = 0
    for pid in pids:
        with open(f"/proc/{pid}/statm") as handle:
            total += int(handle.read().split()[1]) * page
    return total


async def all_providers_unavailable_is_bounded_and_recovers(env: Env, *, alpha_recovery_bound_s: float) -> None:
    """Mandate row "all providers unavailable": every provider refuses or fails. Callers get a structured,
    prompt refusal; the providers are not hammered by retries; the gateway itself stays up; and service
    returns on its own when the providers do (beta at once, the plan-quota provider within its reprobe bound)."""
    alpha, beta = env.mocks["alpha"], env.mocks["beta"]
    pids_before = env.target.pids()
    alpha.mode, beta.mode = "exhausted", "auth"
    first = [await env.call("alpha"), await env.call("beta")]
    alpha_results, beta_results = await asyncio.gather(env.burst("alpha", 10, timeout=6), env.burst("beta", 10, timeout=6))
    every = [*first, *alpha_results, *beta_results]
    assert all(r.status in (401, 403, 429, 502, 503) for r in every), [r.status or r.error for r in every]
    assert max(r.elapsed for r in every) < 3.0, f"a refusal took {max(r.elapsed for r in every):.1f}s: callers are being held"
    for r in every:
        payload = json.loads(r.body)
        assert payload.get("type") == "error" or "error" in payload, "refusal is not a structured error"
    assert len(alpha.arrivals) <= 3 and len(beta.arrivals) <= 12, (
        f"retry storm against dead providers: alpha {len(alpha.arrivals)}, beta {len(beta.arrivals)} arrivals for 22 calls"
    )
    assert len(env.target.pids()) == len(pids_before), "a gateway process died while every provider was down"
    alpha.mode = beta.mode = "ok"
    deadline = time.monotonic() + 5
    recovered = False
    while time.monotonic() < deadline and not recovered:
        recovered = (await env.call("beta")).status == 200
        await asyncio.sleep(0.2)
    assert recovered, "beta did not recover within 5s of its provider returning"
    deadline = time.monotonic() + alpha_recovery_bound_s
    while time.monotonic() < deadline:
        if (await env.call("alpha")).status == 200:
            return
        await asyncio.sleep(1.0)
    raise AssertionError(f"alpha did not recover within {alpha_recovery_bound_s}s of its provider returning")


async def sustained_load_keeps_unrelated_provider_flat(
    env: Env, *, duration_s: float = 20.0, rss_growth_limit: int = 64 << 20
) -> None:
    """Mandate rows "sustained concurrency" and (growth part of) "memory pressure": alpha is held saturated for
    `duration_s` while beta takes steady traffic. Beta stays fast and error-free; every alpha caller is answered
    (served or refused, none lost or hung); the provider-side concurrency bound holds; and the gateway's resident
    memory, read from the OS, does not keep growing. It does not impose a cgroup memory limit."""
    alpha, beta = env.mocks["alpha"], env.mocks["beta"]
    alpha.mode = "slow"
    alpha.slow_s = 0.4
    pids = env.target.pids()
    before = rss_bytes(pids) if pids else 0
    stop = time.monotonic() + duration_s
    alpha_results: list[Result] = []
    beta_results: list[Result] = []

    async def alpha_client() -> None:
        while time.monotonic() < stop:
            alpha_results.append(await env.call("alpha", timeout=40))

    async def beta_client() -> None:
        while time.monotonic() < stop:
            beta_results.append(await env.call("beta", timeout=10))
            await asyncio.sleep(0.1)

    await asyncio.gather(*(alpha_client() for _ in range(8)), beta_client(), beta_client())
    healthy(beta_results, 1.0, "sustained alpha load")
    assert len(beta_results) >= 20, f"beta only made {len(beta_results)} calls: the load generator stalled"
    lost = [r.status or r.error for r in alpha_results if r.status not in (200, 429, 503)]
    assert not lost, f"alpha callers neither served nor refused: {lost}"
    assert alpha.max_inflight <= 2, f"alpha provider saw {alpha.max_inflight} concurrent requests, bound is 2"
    assert sum(r.status == 200 for r in alpha_results) >= 10, "alpha was starved: almost nothing was served under load"
    assert alpha.completed >= 10, f"provider alpha completed {alpha.completed} requests: the gateway answered for it"
    assert len(beta.arrivals) == len(beta_results), "beta provider saw a different number of requests than its clients made"
    assert len(alpha.arrivals) <= len(alpha_results) + 8, "alpha arrivals exceed client calls: requests are being multiplied"
    if pids:
        growth = rss_bytes(pids) - before
        assert growth < rss_growth_limit, f"gateway resident memory grew {growth >> 20} MiB in {duration_s:.0f}s of load"
