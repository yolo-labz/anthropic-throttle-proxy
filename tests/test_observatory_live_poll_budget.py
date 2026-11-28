"""Poll budgets at the browser, JSON and in-process source boundaries.

Run the full gate on N02's assembled follow-on tree with Node installed.
For the isolated source checks, use -k 'not assembled_live_route'.
"""

from __future__ import annotations

import asyncio
import builtins
import io
import json
import os
import shutil
from asyncio.subprocess import PIPE
from contextlib import contextmanager, nullcontext
from pathlib import Path
from secrets import token_urlsafe

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

from anthropic_throttle_proxy import history, proxy
from anthropic_throttle_proxy.ui import auth
from anthropic_throttle_proxy.ui.routes import attach_ui

_ROOT = Path(__file__).resolve().parents[1]
_BROWSER_ASSET = _ROOT / "src/anthropic_throttle_proxy/ui/static/observatory_live.js"
# The registered path is frozen in N02-N16-N21-DOM-CONTRACT-v1.json.
_LIVE_PATH = "/ui/observatory/live"
_FORWARD = {"X-Forwarded-For": "203.0.113.10", "Accept": "application/json"}
# Proposed wire ceilings, not new producer limits. The byte bound applies
# after decompression. The aggregate cap prevents many legal series multiplying
# the ring. N02 can cut fewer series or return explicit unavailability.
_MAX_BYTES = 512 * 1024
_MAX_ENTITIES = 256
_MAX_SERIES = 32
_MAX_POINTS = 360
_MAX_TOTAL_POINTS = 4096
_SECTIONS = ("gauges", "subscriptions", "cache", "rates", "latency", "health", "history")


def _check_budget(body: bytes) -> dict:
    assert len(body) <= _MAX_BYTES, "decoded live response byte budget exceeded"
    data = json.loads(body)
    assert data["version"] == "observatory-live-v1"
    assert all(isinstance(data[name], list) for name in _SECTIONS)
    assert isinstance(data["freshness"], dict)
    assert sum(len(data[name]) for name in _SECTIONS) + len(data["freshness"]) <= _MAX_ENTITIES, (
        "live entity budget exceeded"
    )
    assert len(data["history"]) <= _MAX_SERIES, "history series budget exceeded"
    counts = [len(series["points"]) for series in data["history"]]
    assert max(counts, default=0) <= _MAX_POINTS, "per-series point budget exceeded"
    assert sum(counts) <= _MAX_TOTAL_POINTS, "total point budget exceeded"
    return data


def _envelope():
    return {
        "version": "observatory-live-v1",
        "observed_at": 1_800_000_000,
        "source_key": "fixture-snapshot",
        "generation": None,
        **{name: [] for name in _SECTIONS},
        "freshness": {},
    }


def _series(index, points):
    return {
        "key": f"fixture-history-{index}",
        "label": "Recorded observations",
        "unit": "requests",
        "scope": {},
        "source_key": "fixture-snapshot",
        "points": [
            {"ts": 1_799_990_000 + t * 10, "value": "0", "status": "measured", "reason": None}
            for t in range(points)
        ],
    }


def test_existing_history_ring_evicts_oldest_at_ten_second_resolution():
    history.reset()
    try:
        assert history.RESOLUTION_S == 10
        for i in range(365):
            history.record(queued=0, inflight=i, cap=500, now=1_800_000_000 + 10 * i)
        buckets = history.series()
        assert len(buckets) == 360
        assert [buckets[0].inflight, buckets[-1].inflight] == [5, 364]
        assert buckets[-1].t - buckets[0].t == 3590
        assert history.series() == buckets  # reading is non-destructive
    finally:
        history.reset()


@pytest.fixture
def forbid_source_io(monkeypatch):
    """Source fixtures are prepared before entering this fence, not re-opened per poll."""

    def fail(*_args, **_kwargs):
        pytest.fail("an in-process live refresh attempted to open an external source")

    # Expose a context because pytest/Node/imports themselves legitimately open files.
    @contextmanager
    def checked():
        with monkeypatch.context() as m:
            for owner in (builtins, io, os):
                m.setattr(owner, "open", fail)
            yield

    return checked


async def test_existing_metrics_and_history_can_refresh_without_reopening_sources(forbid_source_io):
    request = make_mocked_request("GET", "/metrics")
    with forbid_source_io():
        for _ in range(3):
            response = await proxy.metrics(request)
            assert response.status == 200
            for metric in (b"anthropic_inflight ", b"anthropic_queued "):
                assert any(line.startswith(metric) for line in response.body.splitlines())
            assert len(history.series()) <= _MAX_POINTS


def test_wire_budget_accepts_full_ring_and_distinguishes_zero_and_null():
    envelope = _envelope()
    series = _series(0, 360)
    series["points"][-1].update(value=None, status="unknown", reason="no sample")
    envelope["history"] = [series]
    res = _check_budget(json.dumps(envelope).encode())
    assert [res["history"][0]["points"][i]["value"] for i in (0, -1)] == ["0", None]


@pytest.mark.parametrize(
    ("series_count", "points", "entities", "pad", "failure"),
    [
        (0, 0, 0, _MAX_BYTES, "byte budget"),
        (0, 0, _MAX_ENTITIES + 1, 0, "entity budget"),
        (_MAX_SERIES + 1, 0, 0, 0, "series budget"),
        (1, _MAX_POINTS + 1, 0, 0, "per-series point budget"),
        (12, _MAX_POINTS, 0, 0, "total point budget"),
    ],
)
def test_wire_budget_rejects_oversized_payloads(series_count, points, entities, pad, failure):
    envelope = _envelope()
    envelope["source_key"] += "x" * pad
    envelope["history"] = [_series(i, points) for i in range(series_count)]
    envelope["freshness"] = {f"fixture-{i}": "unknown" for i in range(entities)}
    with pytest.raises(AssertionError, match=failure):
        _check_budget(json.dumps(envelope, separators=(",", ":")).encode())


@pytest.fixture
def ui_token(tmp_path, monkeypatch):
    token = token_urlsafe()
    path = tmp_path / "test-ui-token"
    path.write_text(token, encoding="utf-8")
    monkeypatch.setenv(auth.ENV, str(path))
    return token


async def _assert_auth_then_poll(app, path, token, *, source_fence=nullcontext, assembled=False):
    async with TestClient(TestServer(app), headers=_FORWARD) as client:
        # Representative relayed peer: direct-loopback bypass must not apply.
        missing = await client.get(path, allow_redirects=False)
        assert missing.status in (401, 403, 303)
        assert missing.content_type != "application/json"
        if missing.status == 303:
            assert missing.headers["Location"] == auth.LOGIN_PATH
        await missing.read()
        login = await client.post(auth.LOGIN_PATH, data={"token": token}, allow_redirects=False)
        assert login.status == 303
        assert auth.COOKIE in login.cookies
        for i in range(3):
            # Permit one warmed authenticated snapshot, not reopen-on-every-poll.
            with nullcontext() if i == 0 else source_fence():
                async with client.get(path, allow_redirects=False) as response:
                    assert (response.status, response.content_type) == (200, "application/json")
                    assert "no-store" in response.headers.get("Cache-Control", "").lower()
                    # Bound the test's own read and measure decoded bytes, not headers.
                    body = bytearray()
                    async for chunk in response.content.iter_chunked(16_384):
                        body.extend(chunk)
                        assert len(body) <= _MAX_BYTES, "decoded live response byte budget exceeded"
                    assert token.encode() not in body
                    _check_budget(bytes(body))
        if assembled:
            with source_fence():
                for query in ({"mode": "frozen"}, {"as_of": "fixture"}, {"provider": "fixture"}):
                    async with client.get(path, params=query, allow_redirects=False) as response:
                        assert response.status == 400
                        await response.read()
        client.session.cookie_jar.clear()
        denied = await client.get(path, allow_redirects=False)
        assert denied.status in (401, 403, 303)
        await denied.read()


async def test_existing_guard_keeps_poll_collector_behind_login(ui_token):
    # Synthetic mount of the real guard so this runs before the N02 route lands.
    path = "/ui/test-poll-budget"
    calls = []

    async def collect(_request):
        calls.append(1)
        return web.json_response(_envelope(), headers={"Cache-Control": "no-store"})

    app = web.Application()
    auth.attach_login(app)
    app.router.add_get(path, auth.guard(collect))
    await _assert_auth_then_poll(app, path, ui_token)
    assert len(calls) == 3  # neither signed-out request reached the collector


async def test_assembled_live_route_preserves_cookie_gate_and_wire_budget(
    ui_token, forbid_source_io, monkeypatch, tmp_path
):
    # Stay offline and do not fall back to the operator's usage summary.
    monkeypatch.setenv("THROTTLE_USAGE_SUMMARY_PATH", str(tmp_path / "absent-usage.json"))
    app = web.Application()
    attach_ui(app)
    app.on_startup.clear()  # leave provider refresh/sampler tasks off in offline tests
    await _assert_auth_then_poll(
        app, _LIVE_PATH, ui_token, source_fence=forbid_source_io, assembled=True
    )


# No browser launch or real network. Use actual asset code, virtual time, and
# externally observable timers/fetch. Fixtures intentionally do not mock internals.
_BROWSER_HARNESS = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';

const uri = 'data:text/javascript;base64,' + readFileSync(process.argv[1]).toString('base64');
const {startObservatoryLive} = await import(uri);
const scenario = process.argv[2];
const origin = 'https://observatory.invalid';
const endpoint = '/ui/test-live';
const payload = {
  version: 'observatory-live-v1', observed_at: 1800000000,
  source_key: 'test-source', generation: null,
  gauges: [{key: 'queued', label: 'Queued', unit: 'requests', kind: 'gauge', scope: {},
    source_key: 'test-source', observed_at: 1800000000, value: '0',
    status: 'measured', reason: null}],
  subscriptions: [], cache: [], rates: [], latency: [],
  health: [], history: [], freshness: {},
};

let now = 0, id = 0;
const timers = new Map(), polls = [], attempts = [];
const pending = new Set();
let peak = 0;
const document = Object.assign(new EventTarget(), {
  visibilityState: scenario === 'hidden' ? 'hidden' : 'visible',
  baseURI: origin + '/ui/observatory',
});
const page = Object.assign(new EventTarget(), {document, location: new URL(document.baseURI)});
const root = Object.assign(new EventTarget(), {
  ownerDocument: document, isConnected: true,
  mode: scenario === 'frozen' ? 'frozen' : 'live',
  getAttribute(name) { return name === 'data-observatory-live-mode' ? this.mode : null; },
  querySelector: () => null, querySelectorAll: () => [], contains: () => false,
  setAttribute() {}, removeAttribute() {},
});
Object.assign(document, {defaultView: page, querySelectorAll: () => []});
class TestDate extends Date {
  static now() { return 1800000000000 + now; }
}
function setTimer(fn, delay) {
  timers.set(++id, {fn, at: now + Number(delay ?? 0)});
  return id;
}
function clearTimer(key) { timers.delete(key); }
function fetchStub(url, opts = {}) {
  attempts.push(String(url));
  assert.equal(new URL(url, document.baseURI).origin, origin);
  assert.equal(new URL(url, document.baseURI).pathname, endpoint);
  assert.equal(opts.method ?? 'GET', 'GET');
  assert.equal(opts.credentials, 'same-origin');
  assert.equal(opts.mode, 'same-origin');
  assert.equal(opts.cache, 'no-store');
  assert(['error', 'manual'].includes(opts.redirect), 'must not follow network redirects');
  for (const key of ['Authorization', 'X-Throttle-UI-Token']) {
    assert.equal(new Headers(opts.headers).has(key), false);
  }
  return new Promise((resolve, reject) => {
    const item = {at: now, signal: opts.signal, aborted: false};
    const finish = (cb) => { if (pending.delete(item)) cb(); };
    item.respond = response => finish(() => resolve(response));
    item.reply = (status = 200) => item.respond(new Response(
      JSON.stringify(payload), {status, headers: {'Content-Type': 'application/json'}},
    ));
    const abort = () => {
      item.aborted = true;
      if (scenario !== 'single-flight') {
        finish(() => reject(new DOMException('aborted', 'AbortError')));
      }
    };
    pending.add(item);
    polls.push(item);
    peak = Math.max(peak, pending.size);
    if (opts.signal?.aborted) abort();
    else opts.signal?.addEventListener('abort', abort, {once: true});
  });
}
Object.assign(page, {
  Date: TestDate, performance: {now: () => now},
  fetch: fetchStub, setTimeout: setTimer, clearTimeout: clearTimer,
});
// N21's explicit initializer/teardown is the only adapter here. Test URL is a fixture.
const start = (opts = {}) => startObservatoryLive({root, endpoint, ...opts});
const settle = async () => { await new Promise(resolve => setImmediate(resolve)); };

async function advance(ms) {
  const target = now + ms;
  for (let runs = 0; ; runs++) {
    assert(runs < 128, 'runaway scheduling');
    const due = [...timers].filter(([, job]) => job.at <= target)
      .sort((a, b) => a[1].at - b[1].at)[0];
    if (!due) break;
    const [key, job] = due;
    now = job.at;
    timers.delete(key);
    job.fn();
    await settle();
  }
  now = target;
  await settle();
}
async function first() {
  await advance(0);
  assert.equal(polls.length, 1, 'a visible live view starts one immediate refresh');
}
async function visible(isVisible) {
  document.visibilityState = isVisible ? 'visible' : 'hidden';
  document.dispatchEvent(new Event('visibilitychange'));
  await settle();
}
async function nextPoll() {
  const count = polls.length;
  // Step to the next due job, including any local countdown ticks.
  for (let elapsed = 0; elapsed < 120 && polls.length === count; elapsed++) {
    await advance(1000);
  }
  assert.equal(polls.length, count + 1, 'no bounded next refresh');
  return polls.at(-1);
}

if (scenario === 'origin') {
  try { start({endpoint: 'https://other.invalid/ui/test-live'}); }
  catch (error) { assert(error.name === 'TypeError' || error.name === 'Error'); }
  await advance(60000);
  assert.equal(attempts.length, 0, 'foreign origin was handed to fetch');
} else if (scenario === 'frozen') {
  start();
  await advance(60000);
  assert.equal(attempts.length, 0);
} else {
  const received = [];
  const stop = start({onSnapshot: data => received.push(data)});
  await settle();
  if (scenario === 'hidden') {
    await advance(60000);
    assert.equal(polls.length, 0, 'timer started in an initially hidden tab');
    await visible(true);
    await first();
    polls[0].reply(); await settle();
    await visible(false);
    await advance(60000);
    assert.equal(polls.length, 1);
    await visible(true);
    await nextPoll();
    assert.equal(peak, 1);
    stop();
  } else if (scenario === 'single-flight') {
    await first();
    await advance(30000);
    assert.equal(polls.length, 1, 'slow request caused overlapping fetches');
    assert.equal(peak, 1);
    polls[0].reply(); await settle();
    const next = await nextPoll();
    assert.equal(peak, 1);
    assert.equal(received.length, 0, 'expired response must not render');
    next.reply(); await settle();
    assert.equal(received.length, 1, 'a normal refresh must deliver evidence');
    assert.equal((await nextPoll()).at - next.at, 10000, 'recovery did not restore cadence');
    stop();
  } else if (scenario === 'backoff') {
    await first();
    const gaps = [];
    for (let attempt = 0; attempt < 5; attempt++) {
      const last = polls.at(-1);
      last.reply(503); await settle();
      const gap = (await nextPoll()).at - last.at;
      assert(gap >= 10000 && gap <= 120000, 'retry outside the proposed bound');
      gaps.push(gap);
    }
    assert(gaps.some((gap, i) => i > 0 && gap > gaps[i - 1]), 'no increased delay');
    const recovered = polls.at(-1);
    recovered.reply(); await settle();
    assert.equal((await nextPoll()).at - recovered.at, 10000);
    stop();
  } else if (scenario === 'auth-loss') {
    await first();
    polls[0].reply(401);
    await settle();
    await visible(false); await visible(true);
    await advance(120000);
    assert.equal(polls.length, 1, 'auth failure must not start a retry or token exchange');
    assert.equal(received.length, 0);
    stop();
  } else if (scenario === 'stream-budget') {
    await first();
    let chunks = 0;
    // No Content-Length: prove the body limit is applied while reading, not
    // just to a header or after response.json() has buffered the whole body.
    const body = new ReadableStream({
      pull(controller) {
        if (chunks === 64) controller.close();
        else { chunks++; controller.enqueue(new Uint8Array(65536)); }
      },
    });
    polls[0].respond(new Response(body, {headers: {'Content-Type': 'application/json'}}));
    await settle();
    assert.equal(received.length, 0);
    assert(polls[0].signal.aborted && chunks < 64, 'oversized stream was fully buffered');
    stop();
  } else if (scenario === 'teardown') {
    await first();
    stop(); await settle();
    assert.equal(polls[0].aborted, true, 'teardown did not abort the in-flight fetch');
    await visible(false); await visible(true);
    await advance(120000);
    assert.equal(polls.length, 1, 'teardown allowed work to restart');
  } else {
    assert.fail('unknown scenario');
  }
}
"""


@pytest.mark.parametrize(
    "case",
    [
        "single-flight",
        "hidden",
        "backoff",
        "teardown",
        "origin",
        "frozen",
        "auth-loss",
        "stream-budget",
    ],
)
async def test_live_client_obeys_request_budget(case):
    assert _BROWSER_ASSET.is_file(), "N21 live client source not in this isolated tree"
    node = shutil.which("node")
    assert node, "Node is needed for deterministic poll tests (no browser session)"
    # The test may run only Node, pinned repository source and fixed scenarios.
    process = await asyncio.create_subprocess_exec(
        node,
        "--input-type=module",
        "-e",
        _BROWSER_HARNESS,
        str(_BROWSER_ASSET),
        case,
        stdout=PIPE,
        stderr=PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=10)
    finally:
        if process.returncode is None:
            process.kill()
            await process.communicate()
    lines = stderr.decode(errors="replace").splitlines()
    error = "\n".join(line for line in lines if not line.startswith("data:"))
    assert process.returncode == 0, stdout.decode(errors="replace") + error
