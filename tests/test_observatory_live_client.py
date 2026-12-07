"""Run the real browser module in Node with a fake clock, DOM and fetch, no browser."""

import shutil
import subprocess
from pathlib import Path

import pytest

MODULE = (
    Path(__file__).resolve().parents[1]
    / "src/anthropic_throttle_proxy/ui/static/observatory_live.js"
)

_HARNESS = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';

const js = readFileSync(process.env.N21_MODULE);
const uri = 'data:text/javascript;base64,' + js.toString('base64');
const {startObservatoryLive, applyObservatoryLiveRows, flushObservatoryLive,
  formatOperatorTime} = await import(uri);
const epoch = 1_700_000_000;
const endpoint = '/ui/fixture-live';
const section = 'data-observatory-live-section';
const key = 'data-observatory-live-key';
const field = 'data-observatory-live-field';
const reset = 'data-observatory-reset-at';
const state = 'data-observatory-live-state';
const mode = 'data-observatory-live-mode';
const status = 'data-observatory-live-status';
const label = '<strong>fixture label</strong>';
const source = 'fixture';
const tick = () => new Promise(resolve => setImmediate(resolve));

function leaf(attrs = {}, content = '') {
  return {
    attrs: {...attrs}, textContent: content, children: [], parent: null, isConnected: true,
    get childElementCount() { return this.children.length; },
    get ownerDocument() { return this.doc ?? this.parent?.ownerDocument; },
    getAttribute(name) { return this.attrs[name] ?? null; },
    setAttribute(name, value) { this.attrs[name] = String(value); },
    removeAttribute(name) { delete this.attrs[name]; },
    matches(selector) {
      return Array.from(selector.matchAll(/\[([^\]]+)\]/g), match => match[1])
        .every(name => Object.hasOwn(this.attrs, name));
    },
    closest(selector) {
      return this.matches(selector) ? this : this.parent?.closest(selector) ?? null;
    },
    contains(node) { return Boolean(node) && (node === this || this.contains(node.parent)); },
    querySelectorAll(selector) {
      const descendants = this.children.flatMap(child => [
        child, ...child.querySelectorAll(selector),
      ]);
      return descendants.filter(child => child.matches(selector));
    },
    append(...children) {
      children.forEach(child => { child.parent = this; this.children.push(child); });
    },
    set innerHTML(_) { assert.fail('untrusted HTML sink'); },
  };
}

function setup() {
  let now = 0, nextId = 0;
  const timers = new Map();
  const calls = [];
  const doc = new EventTarget();
  doc.visibilityState = 'visible';
  const win = new EventTarget();
  win.location = {href: 'https://fixture.invalid/ui/observatory'};
  win.Date = {now: () => epoch * 1000 + now};
  win.performance = {now: () => now};
  win.setTimeout = (fn, ms) => { const id = ++nextId; timers.set(id, [now + ms, fn]); return id; };
  win.clearTimeout = id => timers.delete(id);
  win.fetch = (url, options) => new Promise((resolve, reject) => {
    calls.push({url: String(url), options, resolve, reject, time: now});
  });
  doc.defaultView = win;
  const root = leaf({[mode]: 'live'});
  root.doc = doc;
  const text = leaf({[status]: ''});
  const subscription = leaf({[section]: 'subscriptions', [key]: 'account/window'});
  const count = leaf({[reset]: String(epoch + 25)});
  const used = leaf({[field]: 'used'}, 'SSR retained value');
  const name = leaf({[field]: 'label'}, 'SSR window');
  const measured = leaf({[field]: 'status'});
  const percent = leaf({[field]: 'used_percent'}, 'SSR percentage');
  const observed = leaf({[field]: 'observed_at'}, 'SSR observation');
  const resetValue = leaf({[field]: 'reset_at'}, 'SSR reset');
  // The real template renders these two slots as <time>, which is where the
  // canonical epoch stays while the visible label moves to the operator zone.
  observed.localName = 'time';
  resetValue.localName = 'time';
  const gauge = leaf({[section]: 'gauges', [key]: 'queued'});
  const value = leaf({[field]: 'value'});
  const complex = leaf({[field]: 'label'});
  const inspect = leaf();
  complex.append(inspect);
  root.append(text, subscription, gauge);
  subscription.append(count, used, name, measured, complex, percent, observed, resetValue);
  gauge.append(value);
  const advance = async ms => {
    await tick();
    const end = now + ms;
    for (;;) {
      const next = Array.from(timers.entries()).filter(([, [at]]) => at <= end)
        .sort((a, b) => a[1][0] - b[1][0])[0];
      if (!next) break;
      const [id, [at, fn]] = next;
      timers.delete(id);
      now = at;
      fn();
      await tick();
    }
    now = end;
    await tick();
  };
  const show = visibility => {
    doc.visibilityState = visibility;
    doc.dispatchEvent(new Event('visibilitychange'));
  };
  return {root, text, subscription, count, used, name, measured, gauge, value, inspect,
    percent, observed, resetValue, advance, show, doc, win, calls, timers};
}

function payload(overrides = {}) {
  return {
    version: 'observatory-live-v1', observed_at: epoch, source_key: source, generation: null,
    subscriptions: [{key: 'account/window', label, scope: {account: 'fixture', window: 'short'},
      unit: 'tokens', used: '9007199254740993', limit: null, remaining: null, used_percent: null,
      reset_at: epoch + 25, observed_at: epoch, source_key: source,
      status: 'measured', reason: null}],
    gauges: [{key: 'queued', label: 'Queued', value: '0', unit: 'requests', kind: 'gauge',
      scope: {}, status: 'measured', observed_at: epoch, source_key: source, reason: null}],
    cache: [], rates: [], latency: [], health: [], history: [], freshness: {}, ...overrides,
  };
}
function reply(call, data = payload(), statusCode = 200) {
  call.resolve(new Response(JSON.stringify(data), {
    status: statusCode, headers: {'Content-Type': 'application/json'},
  }));
}

function windowSnapshot(percent, offset = 0) {
  const snapshot = payload({observed_at: epoch + offset});
  Object.assign(snapshot.subscriptions[0], {unit: 'percent', used: null,
    used_percent: String(percent), observed_at: epoch + offset, reset_at: epoch + 120 + offset});
  return snapshot;
}
const displayed = f => [f.percent.textContent, f.observed.textContent,
  f.resetValue.textContent, f.count.textContent];
async function nextReply(f, data, elapsed = 10_000) {
  await f.advance(elapsed);
  reply(f.calls.at(-1), data);
  await tick();
}
function managedFixture() {
  const f = setup(), frames = [], beforeApply = [];
  let blocked = false;
  const options = {root: f.root, endpoint, managedValueUpdates: true,
    canUpdate: () => {
      if (blocked === 'error') throw new Error('fixture selection predicate failed');
      return !blocked && !f.root.contains(f.doc.activeElement);
    },
    onSnapshot: snapshot => {
      beforeApply.push(displayed(f));
      applyObservatoryLiveRows(f.root, snapshot);
      frames.push(snapshot);
    },
  };
  return Object.assign(f, {frames, beforeApply, block: value => { blocked = value; },
    stop: startObservatoryLive(options)});
}

const cases = {
  async basics() {
    const f = setup(), graphs = [];
    const stop = startObservatoryLive({root: f.root, endpoint, onSnapshot: p => graphs.push(p)});
    await f.advance(0);
    assert.equal(f.calls.length, 1);
    assert.equal(startObservatoryLive({root: f.root, endpoint}), stop);
    assert.equal(f.calls[0].url, 'https://fixture.invalid' + endpoint);
    const options = f.calls[0].options;
    assert.equal(options.method, 'GET');
    assert.equal(options.credentials, 'same-origin');
    assert.equal(options.mode, 'same-origin');
    assert.equal(options.cache, 'no-store');
    assert.equal(options.redirect, 'manual');
    assert.equal(options.headers.Accept, 'application/json');
    const point = {ts: epoch, value: null, status: 'unknown', reason: 'gap'};
    reply(f.calls[0], payload({history: [{key: 'series', label: 'Observed', unit: 'requests',
      scope: {}, source_key: source, points: [point]}]}));
    await tick();
    assert.equal(f.used.textContent, '9007199254740993');
    assert.equal(f.value.textContent, '0');
    assert.equal(f.name.textContent, label);
    assert.equal(f.measured.textContent, 'measured');
    assert.equal(f.root.getAttribute(state), 'connected');
    assert.equal(f.count.textContent, '00:00:25');
    assert.deepEqual(graphs[0].history[0].points, [point]);
    await f.advance(9_999);
    assert.equal(f.calls.length, 1);
    await f.advance(1);
    assert.equal(f.calls.length, 2);
    f.doc.activeElement = f.inspect;
    reply(f.calls[1], payload({subscriptions: [], freshness: {[source]: 'stale'}}));
    await tick();
    assert.equal(f.root.getAttribute(state), 'stale');
    assert.match(f.text.textContent, /stale/i);
    assert.equal(f.doc.activeElement, f.inspect);
    assert.equal(f.inspect.parent.children[0], f.inspect);
    assert.equal(graphs.length, 1);
    assert.equal(f.used.textContent, 'Unavailable');
    assert.equal(f.count.textContent, 'Reset time unavailable');
    stop();
    await f.advance(120_000);
    assert.equal(f.calls.length, 2);
    assert.equal(f.timers.size, 0);
  },
  async hidden() {
    const f = setup();
    f.show('hidden');
    const stop = startObservatoryLive({root: f.root, endpoint});
    await f.advance(30_000);
    assert.equal(f.calls.length, 0);
    f.show('visible');
    await f.advance(0);
    assert.equal(f.calls.length, 1);
    f.show('hidden');
    assert.equal(f.calls[0].options.signal.aborted, true);
    f.show('visible');
    await f.advance(12_000);
    assert.equal(f.calls.length, 1, 'aborted but unsettled request still owns the slot');
    reply(f.calls[0]);
    await f.advance(0);
    assert.equal(f.calls.length, 2);
    assert.equal(f.used.textContent, 'SSR retained value', 'ignored cancelled response');
    stop();
    assert.equal(f.calls[1].options.signal.aborted, true);
    reply(f.calls[1]);
    await f.advance(0);
    assert.equal(f.used.textContent, 'SSR retained value');
  },
  async frozen() {
    for (const [page, ep, attr] of [
      ['?mode=frozen', endpoint, 'live'], ['?mode=live&mode=frozen', endpoint, 'live'],
      ['?as_of=', endpoint, 'live'], ['', endpoint + '?as_of=digest', 'live'],
      ['', endpoint + '?mode=frozen', 'live'], ['', endpoint + '?provider=other', 'live'],
      ['', endpoint, 'frozen'],
      ['', 'https://unrelated.invalid/ui/data', 'live'], ['', '/metrics', 'live'],
      ['', 'javascript:alert(1)', 'live'], ['', 'https://user@fixture.invalid/ui/data', 'live'],
    ]) {
      const f = setup();
      f.win.location.href += page;
      f.root.setAttribute(mode, attr);
      const stop = startObservatoryLive({root: f.root, endpoint: ep});
      f.show('visible');
      await f.advance(120_000);
      assert.equal(f.calls.length, 0, [page, ep, attr].join(' '));
      assert.equal(f.count.textContent, '');
      stop();
    }
    const f = setup();
    startObservatoryLive({root: f.root, endpoint});
    await f.advance(0);
    f.win.location.href += '?as_of=actual';
    reply(f.calls[0]);
    await f.advance(120_000);
    assert.equal(f.calls.length, 1);
    assert.equal(f.used.textContent, 'SSR retained value');
  },
  async failures() {
    const f = setup();
    startObservatoryLive({root: f.root, endpoint});
    await f.advance(0);
    reply(f.calls[0]);
    await f.advance(10_000);
    for (const delay of [20_000, 40_000, 80_000, 120_000, 120_000]) {
      const num = f.calls.length;
      f.calls.at(-1).reject(new Error('offline'));
      await tick();
      assert.equal(f.root.getAttribute(state), 'disconnected');
      assert.match(f.text.textContent, /stale/i);
      assert.equal(f.used.textContent, '9007199254740993');
      f.show('hidden');
      f.show('visible');
      await f.advance(delay - 1);
      assert.equal(f.calls.length, num);
      await f.advance(1);
      assert.equal(f.calls.length, num + 1);
    }
    reply(f.calls.at(-1));
    await f.advance(10_000);
    reply(f.calls.at(-1), payload(), 403);
    await tick();
    assert.equal(f.root.getAttribute(state), 'disconnected');
    assert.match(f.text.textContent, /access|session/i);
    assert.equal(f.used.textContent, 'Unavailable');
    assert.equal(f.count.textContent, 'Reset time unavailable');
    const num = f.calls.length;
    f.show('hidden');
    f.show('visible');
    await f.advance(180_000);
    assert.equal(f.calls.length, num);
    assert.equal(f.timers.size, 0);
  },
  async countdown() {
    const f = setup();
    const stop = startObservatoryLive({root: f.root, endpoint});
    await f.advance(0);
    const first = payload();
    first.subscriptions[0].reset_at = epoch + 2;
    reply(f.calls[0], first);
    await tick();
    assert.equal(f.count.textContent, '00:00:02');
    const announce = f.text.textContent;
    f.win.Date.now = () => 0; // The response clock, not the changed workstation clock, ticks.
    await f.advance(2_000);
    assert.match(f.count.textContent, /reset time reached.*awaiting/i);
    assert.equal(f.text.textContent, announce);
    assert.equal(f.used.textContent, '9007199254740993');
    await f.advance(8_000);
    reply(f.calls[1], first); // Identical observation cannot restart the countdown.
    await tick();
    assert.match(f.count.textContent, /reset time reached.*awaiting/i);
    await f.advance(10_000);
    first.subscriptions[0].status = 'held';
    first.subscriptions[0].reason = 'Fixture hold';
    first.subscriptions[0].used = null;
    first.subscriptions[0].reset_at = null;
    reply(f.calls[2], first);
    await tick();
    assert.equal(f.count.textContent, 'Reset time unavailable');
    assert.equal(f.used.textContent, 'Unavailable');
    assert.equal(f.measured.textContent, 'held');
    stop();
  },
  async invalid() {
    const f = setup(), graphs = [];
    const stop = startObservatoryLive({root: f.root, endpoint, onSnapshot: p => graphs.push(p)});
    await f.advance(0);
    const bad = payload();
    bad.subscriptions.push(bad.subscriptions[0]);
    reply(f.calls[0], bad);
    await f.advance(20_000);
    assert.equal(f.root.getAttribute(state), 'disconnected');
    assert.equal(f.used.textContent, 'SSR retained value');
    assert.equal(graphs.length, 0);
    const bytes = new Uint8Array(2 * 1024 * 1024 + 1);
    f.calls[1].resolve(new Response(bytes, {headers: {'Content-Type': 'application/json'}}));
    await f.advance(40_000);
    assert.equal(f.calls[1].options.signal.aborted, true);
    const p = {ts: epoch, value: '0', status: 'measured', reason: null};
    reply(f.calls[2], payload({history: [{key: 'series', label: 'Ring', unit: 'requests',
      scope: {}, source_key: source, points: Array(361).fill(p)}]}));
    await f.advance(0);
    assert.equal(f.root.getAttribute(state), 'disconnected');
    assert.equal(graphs.length, 0);
    await f.advance(80_000);
    const smuggled = payload();
    smuggled.gauges[0].status = 'unknown';
    smuggled.gauges[0].reason = 'Fixture missing sample';
    reply(f.calls[3], smuggled); // Unknown cannot carry an apparent measured zero.
    await tick();
    assert.equal(f.root.getAttribute(state), 'disconnected');
    assert.equal(graphs.length, 0);
    stop();
  },
  async autoAndFocus() {
    const f = setup();
    f.root.setAttribute('data-observatory-live-endpoint', endpoint);
    globalThis.document = {querySelectorAll: () => [f.root]};
    const {startObservatoryLive: mount} = await import(uri + '#with-document');
    const seen = [];
    const stop = mount({root: f.root, endpoint, onSnapshot: snapshot => seen.push(snapshot)});
    f.doc.activeElement = f.inspect;
    await f.advance(0);
    assert.equal(f.calls.length, 1);
    reply(f.calls[0]);
    await f.advance(10_000);
    const newer = payload({observed_at: epoch + 10});
    reply(f.calls[1], newer);
    await tick();
    assert.deepEqual(seen, []);
    f.doc.activeElement = null;
    f.doc.dispatchEvent(new Event('focusout'));
    await f.advance(0);
    assert.deepEqual(seen, [newer]);
    await f.advance(10_000);
    f.calls[2].resolve({type: 'opaqueredirect', status: 0});
    await f.advance(180_000);
    assert.equal(f.calls.length, 3);
    assert.match(f.text.textContent, /access ended/i);
    assert.equal(f.used.textContent, 'Unavailable');
    assert.equal(f.inspect.parent.children[0], f.inspect);
    delete globalThis.document;
    stop();
  },
  async timedout() {
    const f = setup();
    const stop = startObservatoryLive({root: f.root, endpoint});
    await f.advance(0);
    const hung = f.calls[0];
    hung.options.signal.addEventListener('abort', () => hung.reject(new Error('abort')));
    await f.advance(8_000);
    assert.equal(hung.options.signal.aborted, true);
    assert.equal(f.root.getAttribute(state), 'disconnected');
    await f.advance(19_999);
    assert.equal(f.calls.length, 1);
    await f.advance(1);
    assert.equal(f.calls.length, 2);
    stop();
  },
  async managedFocusIsAtomic() {
    const f = managedFixture();
    await nextReply(f, windowSnapshot(90), 0);
    assert.equal(f.beforeApply[0][0], 'SSR percentage', 'no automatic leaf update before renderer');
    assert.equal(f.percent.textContent, '90');
    const held = displayed(f);
    f.doc.activeElement = f.inspect;
    await nextReply(f, windowSnapshot(93, 10));
    assert.deepEqual(displayed(f), held, 'values, source/reset clocks and countdown stay together');
    assert.equal(flushObservatoryLive(f.root), false);
    assert.equal(f.frames.length, 1);
    f.doc.activeElement = null;
    f.doc.dispatchEvent(new Event('focusout'));
    await f.advance(0);
    assert.equal(f.frames.length, 2);
    assert.deepEqual(f.beforeApply[1], held);
    assert.equal(f.percent.textContent, '93');
    assert.equal(f.observed.textContent, formatOperatorTime(epoch + 10));
    assert.equal(f.resetValue.textContent, formatOperatorTime(epoch + 130));
    assert.equal(f.observed.getAttribute('datetime'),
      new Date((epoch + 10) * 1000).toISOString());
    assert.equal(f.inspect.parent.children[0], f.inspect);
    assert.equal(f.calls.length, 2, 'focus release flushes without another request');
    f.stop();
  },
  async predicateHoldsLatestUntilFlush() {
    const f = managedFixture();
    await nextReply(f, windowSnapshot(90), 0);
    f.block(true);
    const held = displayed(f);
    await nextReply(f, windowSnapshot(93, 10));
    await nextReply(f, windowSnapshot(95, 20));
    assert.deepEqual(displayed(f), held);
    assert.equal(f.frames.length, 1);
    f.block(false);
    assert.equal(flushObservatoryLive(f.root), true);
    assert.equal(f.percent.textContent, '95');
    assert.equal(f.frames.length, 2);
    assert.equal(f.frames[1].observed_at, epoch + 20);
    assert.equal(flushObservatoryLive(f.root), false,
      'a flush cannot replay an already delivered cut');
    assert.equal(f.calls.length, 3);
    await f.advance(1_000);
    assert.equal(f.count.textContent, '00:01:59', 'only the existing clock resumes');
    f.stop();
    assert.equal(f.timers.size, 0);
  },
  async frozenUrlRejectsQueuedFlush() {
    const f = managedFixture();
    f.block(true);
    const held = displayed(f);
    await nextReply(f, windowSnapshot(93, 10), 0);
    f.win.location.href += '?as_of=recorded';
    f.block(false);
    assert.equal(flushObservatoryLive(f.root), false);
    assert.deepEqual(displayed(f), held);
    await f.advance(60_000);
    assert.equal(f.frames.length, 0);
    assert.equal(f.calls.length, 1);
    f.stop();
  },
  async autoMountUpgradesManagedOptions() {
    const f = setup(), frames = [];
    let selected = true;
    f.root.setAttribute('data-observatory-live-endpoint', endpoint);
    globalThis.document = {querySelectorAll: () => [f.root]};
    const client = await import(uri + '#managed-auto');
    const stop = client.startObservatoryLive({root: f.root, endpoint,
      managedValueUpdates: true, canUpdate: () => !selected,
      onSnapshot: snapshot => {
        client.applyObservatoryLiveRows(f.root, snapshot);
        frames.push(snapshot);
      }});
    const held = displayed(f);
    await nextReply(f, windowSnapshot(90), 0);
    assert.equal(client.startObservatoryLive({root: f.root, endpoint}), stop);
    await nextReply(f, windowSnapshot(93, 10));
    assert.deepEqual(displayed(f), held, 'omitted remount options preserve the managed pause');
    assert.equal(frames.length, 0);
    selected = false;
    assert.equal(client.flushObservatoryLive(f.root), true);
    assert.equal(f.percent.textContent, '93');
    assert.equal(frames.length, 1);
    await f.advance(10_000);
    assert.equal(f.calls.length, 3, 'the original auto-mounted poller owns all requests');
    stop();
    reply(f.calls.at(-1));
    await tick();
    delete globalThis.document;
  },
  async managedAccessLossKeepsOneSnapshot() {
    const f = managedFixture();
    await nextReply(f, windowSnapshot(90), 0);
    const before = displayed(f).slice(0, 3);
    await f.advance(10_000);
    reply(f.calls.at(-1), payload(), 403);
    await tick();
    assert.deepEqual(displayed(f).slice(0, 3), before,
      'no partial clearing while geometry is retained');
    assert.equal(f.frames.length, 1);
    assert.equal(flushObservatoryLive(f.root), false);
    assert.match(f.text.textContent, /access ended/i);
    await f.advance(120_000);
    assert.equal(f.calls.length, 2);
    assert.equal(f.timers.size, 0);
    f.stop();
  },
  async timestampFieldsAndStaleClock() {
    const f = setup(), snapshot = windowSnapshot(90);
    applyObservatoryLiveRows(f.root, snapshot);
    assert.equal(f.observed.textContent, formatOperatorTime(epoch));
    assert.equal(f.resetValue.textContent, formatOperatorTime(epoch + 120));
    assert.equal(f.resetValue.getAttribute('datetime'),
      new Date((epoch + 120) * 1000).toISOString());
    const bad = windowSnapshot(93, 10);
    bad.subscriptions[0].reset_at = 'not-an-epoch';
    assert.throws(() => applyObservatoryLiveRows(f.root, bad));
    assert.equal(f.percent.textContent, '90', 'validation completes before any leaf mutation');
    snapshot.subscriptions[0].status = 'stale';
    snapshot.subscriptions[0].reason = 'Retained source exceeded its freshness policy';
    const stop = startObservatoryLive({root: f.root, endpoint});
    await nextReply(f, snapshot, 0);
    assert.match(f.count.textContent, /Retained reset; observation is stale/);
    assert.equal(f.resetValue.textContent, formatOperatorTime(epoch + 120));
    stop();
  },
  async predicateFailurePreservesPending() {
    const f = managedFixture();
    f.block('error');
    const before = displayed(f);
    await nextReply(f, windowSnapshot(93), 0);
    assert.deepEqual(displayed(f), before);
    assert.equal(flushObservatoryLive(f.root), false);
    assert.equal(f.frames.length, 0);
    f.block(false);
    assert.equal(flushObservatoryLive(f.root), true);
    assert.equal(f.percent.textContent, '93');
    assert.equal(f.calls.length, 1);
    f.stop();
  },
};
await cases[process.env.N21_CASE]();
"""


@pytest.mark.parametrize(
    "case",
    [
        "basics",
        "hidden",
        "frozen",
        "failures",
        "countdown",
        "invalid",
        "autoAndFocus",
        "timedout",
        "managedFocusIsAtomic",
        "predicateHoldsLatestUntilFlush",
        "frozenUrlRejectsQueuedFlush",
        "autoMountUpgradesManagedOptions",
        "managedAccessLossKeepsOneSnapshot",
        "timestampFieldsAndStaleClock",
        "predicateFailurePreservesPending",
    ],
)
def test_live_client(case: str) -> None:
    node = shutil.which("node")
    assert node is not None, "The offline JavaScript contract tests require Node 22 on PATH"
    process = subprocess.run(
        ["/usr/bin/env", "node", "--input-type=module", "-"],
        input=_HARNESS,
        env={"PATH": str(Path(node).parent), "N21_MODULE": str(MODULE), "N21_CASE": case},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert process.returncode == 0, process.stderr or process.stdout
