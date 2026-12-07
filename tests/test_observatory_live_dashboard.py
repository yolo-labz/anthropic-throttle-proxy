"""Run the real bootstrap, renderer and poller together, with no browser or network."""

from pathlib import Path

import pytest
from observatory_node_harness import run_observatory_node_case

MODULES = ("observatory_live_dashboard.js", "observatory_live_charts.js", "observatory_live.js")

HARNESS = r"""
import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
import {insertHarnessNode, durationHistogram} from './observatory-browser-helpers.mjs';

const P = 'data-observatory-chart-';
const CHART = 'data-observatory-live-chart';
const KEY = 'data-observatory-live-key';
const SOURCE = 'data-observatory-live-source';
const t0 = 1795894500, t1 = t0 + 900;
const tick = () => new Promise(resolve => setImmediate(resolve));

class Node extends EventTarget {
  constructor(tag, doc, type = 1) {
    super();
    this.localName = tag; this.ownerDocument = doc; this.nodeType = type;
    this.attrs = {}; this.childNodes = []; this.parentNode = null; this.raw = '';
    this.isConnected = true;
  }
  get children() { return this.childNodes.filter(node => node.nodeType === 1); }
  get childElementCount() { return this.children.length; }
  get id() { return this.attrs.id ?? ''; }
  set id(value) { this.setAttribute('id', value); }
  get textContent() {
    return this.raw + this.childNodes.map(node => node.textContent).join('');
  }
  set textContent(value) {
    this.childNodes.forEach(node => { node.parentNode = null; });
    this.childNodes = []; this.raw = String(value);
  }
  set innerHTML(value) { assert.fail('No HTML interpolation in the live DOM.'); }
  getAttribute(name) { return this.attrs[name] ?? null; }
  setAttribute(name, value) { this.attrs[name] = String(value); }
  hasAttribute(name) { return Object.hasOwn(this.attrs, name); }
  removeAttribute(name) { delete this.attrs[name]; }
  matches(selector) {
    if (this.nodeType !== 1) return false;
    if (selector.includes(',')) return selector.split(',').some(part => this.matches(part));
    const tag = selector.match(/^[a-z]+/i)?.[0];
    if (tag && tag !== this.localName) return false;
    return [...selector.matchAll(/\[([^=\]]+)(?:="([^"]*)")?\]/g)]
      .every(([, name, value]) => this.hasAttribute(name) &&
        (value === undefined || this.getAttribute(name) === value));
  }
  querySelectorAll(selector) {
    const nodes = this.children.flatMap(node => [node, ...node.querySelectorAll('*')]);
    return nodes.filter(node => selector === '*' || node.matches(selector));
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }
  closest(selector) {
    return this.matches(selector) ? this : this.parentNode?.closest(selector) ?? null;
  }
  contains(node) { return Boolean(node) && (this === node || this.contains(node.parentNode)); }
  append(...nodes) { nodes.forEach(node => this.insertBefore(node, null)); }
  insertBefore(node, before) {
    return insertHarnessNode(this, this.childNodes, node, before);
  }
  remove() {
    if (this.parentNode) {
      const list = this.parentNode.childNodes;
      list.splice(list.indexOf(this), 1); this.parentNode = null;
    }
  }
  focus() { this.ownerDocument.activeElement = this; }
  blur() {
    if (this.ownerDocument.activeElement === this) {
      this.ownerDocument.activeElement = null;
      this.ownerDocument.dispatchEvent(new Event('focusout'));
    }
  }
}

function payload(overrides = {}) {
  return {version: 'observatory-live-v1', source_key: 'gateway-process', generation: 'process-1',
    observed_at: t0, gauges: [], rates: [], cache: [], health: [], history: [], latency: [],
    subscriptions: [], subscription_details: [], freshness: {}, ...overrides};
}
function subscription(overrides = {}) {
  return {key: 'codex:a/codex/primary', label: 'Codex A weekly Pro', unit: 'percent',
    source_key: 'subscription-lanes', scope: {account: 'a', window: '10080 minutes'},
    status: 'measured', reason: null, observed_at: t0 - 40, used: null, limit: null,
    remaining: null, used_percent: '90', reset_at: 1796427846, ...overrides};
}
function details(row, value = '3', overrides = {}) {
  return {key: row.key, source_key: row.source_key, presentation: {plan: 'Pro',
    reset_date: null, paid_routing: 'eligible'}, comparison: {delta: {status: 'measured',
      value, unit: 'percentage_points', elapsed_seconds: 900, reason: null}}, ...overrides};
}
const point = (ts, value, status = 'measured', reason = null) => ({ts, value, status, reason});
function series(points, overrides = {}) {
  return {key: 'inflight-history', label: 'Inflight', source_key: 'gateway-process',
    unit: 'requests', scope: {}, points, ...overrides};
}
function histogram(overrides = {}) {
  return durationHistogram('duration-model-one', 'model-one', t0, overrides);
}
function gauge(value = '1', overrides = {}) {
  return {key: 'inflight', label: 'Inflight', unit: 'requests', source_key: 'gateway-process',
    scope: {}, observed_at: t0, status: 'measured', reason: null,
    kind: 'gauge', value, ...overrides};
}

class VirtualClock {
  elapsed = 0;
  pending = [];
  schedule(callback, delay) {
    const task = {at: this.elapsed + delay, callback};
    this.pending.push(task);
    this.pending.sort((left, right) => left.at - right.at);
    return task;
  }
  cancel(task) {
    const index = this.pending.indexOf(task);
    if (index >= 0) this.pending.splice(index, 1);
  }
  async advance(duration) {
    const deadline = this.elapsed + duration;
    await tick();
    while (this.pending.length && this.pending[0].at <= deadline) {
      const task = this.pending.shift();
      this.elapsed = task.at;
      task.callback();
      await tick();
    }
    this.elapsed = deadline;
    await tick();
  }
}

async function setup({initial = payload(), query = '', mode = 'live'} = {}) {
  const clock = new VirtualClock(), calls = [];
  const doc = new EventTarget(), win = new EventTarget();
  doc.visibilityState = 'visible'; doc.activeElement = null; doc.selection = null;
  doc.defaultView = win; doc.getSelection = () => doc.selection;
  doc.createElement = tag => new Node(tag, doc);
  doc.createElementNS = (ns, tag) => {
    assert.equal(ns, 'http://www.w3.org/2000/svg'); return new Node(tag, doc);
  };
  doc.createTextNode = value => {
    const node = new Node('#text', doc, 3); node.textContent = value; return node;
  };
  const root = doc.createElement('section');
  root.setAttribute('data-observatory-live-mode', mode);
  root.setAttribute('data-observatory-live-endpoint', '/ui/observatory/live');
  doc.querySelectorAll = selector => [root, ...root.querySelectorAll('*')]
    .filter(node => node.matches(selector));
  doc.querySelector = selector => doc.querySelectorAll(selector)[0] ?? null;
  doc.getElementById = id => [root, ...root.querySelectorAll('*')]
    .find(node => node.id === id) ?? null;
  const status = doc.createElement('span'); status.setAttribute('data-observatory-live-status', '');
  root.append(status);
  const resume = doc.createElement('button');
  resume.setAttribute('data-observatory-resume-live', ''); resume.hidden = true;
  root.append(resume);
  for (const section of ['subscriptions', 'history', 'latency']) {
    const container = doc.createElement('section');
    container.setAttribute('data-observatory-chart-container', section); root.append(container);
  }
  for (const section of ['gauges', 'rates', 'cache', 'health']) {
    const body = doc.createElement('tbody');
    body.setAttribute('data-observatory-measurement-rows', section); root.append(body);
  }
  const source = doc.createElement('div');
  source.setAttribute('data-observatory-freshness', 'local');
  for (const field of ['status', 'reason', 'age']) {
    const span = doc.createElement('span');
    span.setAttribute('data-observatory-freshness-' + field, ''); source.append(span);
  }
  root.append(source);
  const initialNode = doc.createElement('script');
  initialNode.setAttribute('data-observatory-initial-snapshot', '');
  initialNode.textContent = JSON.stringify(initial); root.append(initialNode);
  win.location = {href: 'https://fixture.invalid/ui/observatory' + query};
  win.history = {state: null, replaceState(state, title, url) {
    this.state = state; win.location.href = new URL(url, win.location.href).href;
  }};
  win.Date = {now: () => t0 * 1000 + clock.elapsed};
  win.performance = {now: () => clock.elapsed};
  win.setTimeout = clock.schedule.bind(clock);
  win.clearTimeout = clock.cancel.bind(clock);
  win.fetch = (url, options) => new Promise((resolve, reject) => {
    calls.push({url: String(url), options, resolve, reject, at: clock.elapsed});
  });
  globalThis.document = doc;
  const module = await import(pathToFileURL(process.env.DASHBOARD_MODULE).href);
  const stop = module.mountLiveDashboard(root);
  const reply = async data => {
    const call = calls.at(-1); assert.ok(call, 'an actual poll must precede the reply');
    assert.ok(!call.replied, 'do not replay a completed request'); call.replied = true;
    call.resolve(new Response(JSON.stringify(data), {
      status: 200, headers: {'Content-Type': 'application/json'},
    }));
    await tick(); await tick();
  };
  return {root, doc, win, calls, module, stop, advance: clock.advance.bind(clock),
    reply, status, resume};
}

const chart = (root, key) => root.querySelectorAll('[' + CHART + ']')
  .find(node => node.getAttribute(KEY) === key);
const body = panel => panel.querySelector('[' + P + 'rows]');
const row = (panel, key) => body(panel).children.find(node => node.getAttribute(P + 'id') === key);
const cells = node => node.children.map(child => child.textContent);
const mark = (panel, key) => panel.querySelector('[' + P + 'marks]').children
  .find(node => node.getAttribute(P + 'id') === key);
const detail = (panel, name) => panel.querySelectorAll('[data-observatory-detail]')
  .find(node => node.getAttribute('data-observatory-detail') === name);
const reset = panel => panel.querySelector('[data-observatory-reset-at]');

async function seededSubscription(delta = '1', options) {
  const f = await setup(options), a = subscription();
  await f.advance(0);
  await f.reply(payload({subscriptions: [a], subscription_details: [details(a, delta)]}));
  const ac = chart(f.root, a.key);
  return Object.assign(f, {a, ac, exact: row(ac, 'used_percent')});
}
function newerSubscription() {
  const a = subscription({used_percent: '93', observed_at: t1 - 40});
  return payload({observed_at: t1, subscriptions: [a], subscription_details: [details(a)]});
}
async function nextPoll(f, snapshot) {
  await f.advance(10_000);
  await f.reply(snapshot);
}
async function heldFragment() {
  const f = await seededSubscription();
  f.win.location.href += '#' + f.exact.id;
  await nextPoll(f, newerSubscription());
  return f;
}

const cases = {
  async late_series_and_two_snapshots() {
    const f = await setup(); await f.advance(0);
    assert.equal(f.calls.length, 1);
    const a = subscription();
    await f.reply(payload({subscriptions: [a], subscription_details: [details(a)],
      gauges: [gauge()], history: [series([point(t0 - 10, '0'), point(t0, '2')])],
      latency: [histogram()]}));
    const ac = chart(f.root, a.key), hc = chart(f.root, 'inflight-history');
    const lc = chart(f.root, 'duration-model-one');
    assert.ok(ac && hc && lc, 'late sections use the real bootstrap and renderer');
    const oldExact = row(hc, String(t0)), oldPoint = mark(hc, String(t0));
    const oldHeight = mark(lc, '1').querySelector('rect').getAttribute('height');
    assert.equal(mark(ac, 'arc').getAttribute('stroke-dasharray'), '90 10');
    assert.equal(cells(row(ac, 'used_percent'))[1], '90');
    assert.match(detail(ac, 'delta').textContent, /\+3 percentage points/);
    assert.equal(reset(ac).getAttribute('data-observatory-reset-at'), String(a.reset_at));
    await f.advance(10_000); assert.equal(f.calls.length, 2);
    const newerA = subscription({used_percent: '93', observed_at: t1 - 40});
    const c = subscription({key: 'codex:c/codex/primary', label: 'Codex C · Free',
      scope: {account: 'c', window: '43200 minutes'}, used_percent: '0',
      observed_at: t1, reset_at: 1798487361});
    await f.reply(payload({observed_at: t1, subscriptions: [newerA, c],
      subscription_details: [details(newerA), details(c, null, {presentation: {
        plan: 'Free', reset_date: null, paid_routing: 'excluded'}, comparison: {delta: {
          status: 'unknown', value: null, reason: 'Window changed; new baseline.'}}})],
      gauges: [gauge('2', {observed_at: t1}), gauge('0', {key: 'queued', label: 'Queued',
        observed_at: t1})],
      history: [series([point(t0 - 10, '0'), point(t0, '4'),
        point(t1 - 10, null, 'unknown', 'No sample.'), point(t1, '8')]),
      series([point(t1, '5')], {key: 'new-history', label: 'New stream'})],
      latency: [histogram({observed_at: t1, count: '9', buckets: [
        {upper_bound_seconds: '0.1', cumulative_count: '4'},
        {upper_bound_seconds: '1', cumulative_count: '5'},
        {upper_bound_seconds: '+Inf', cumulative_count: '9'}]}),
      histogram({key: 'duration-model-two', observed_at: t1, scope: {model: 'model-two'}})]}));
    assert.equal(chart(f.root, a.key), ac); assert.equal(mark(hc, String(t0)), oldPoint);
    assert.equal(row(hc, String(t0)), oldExact); assert.equal(cells(oldExact)[2], '4');
    assert.equal(mark(ac, 'arc').getAttribute('stroke-dasharray'), '93 7');
    assert.match(mark(hc, String(t0)).getAttribute('aria-label'), /: 4 at/);
    assert.equal(mark(hc, String(t0)).getAttribute('href'), '#' + oldExact.id);
    assert.notEqual(mark(lc, '1').querySelector('rect').getAttribute('height'), oldHeight);
    assert.deepEqual(cells(row(lc, '1')), ['(0.1, 1] s', '5', '1', 'Unavailable']);
    assert.ok(chart(f.root, c.key)); assert.ok(chart(f.root, 'new-history'));
    assert.ok(chart(f.root, 'duration-model-two'));
    assert.equal(f.root.querySelectorAll('[' + CHART + ']').length, 6);
    assert.match(detail(chart(f.root, c.key), 'eligibility').textContent, /Excluded/);
    assert.match(detail(chart(f.root, c.key), 'delta').textContent, /new baseline/);
    const measurements = f.root.querySelector('[data-observatory-measurement-rows="gauges"]');
    assert.equal(measurements.children.length, 2);
    assert.equal(measurements.children[0].querySelector('[data-observatory-live-field="value"]')
      .textContent, '2');
    for (const call of f.calls) {
      assert.equal(call.url, 'https://fixture.invalid/ui/observatory/live');
      assert.equal(call.options.credentials, 'same-origin');
    }
    f.stop();
  },
  async remount_keeps_newest_snapshot_and_one_poller() {
    const f = await seededSubscription('1', {
      initial: payload({subscriptions: [subscription()]}),
    });
    await nextPoll(f, newerSubscription());
    const {ac, exact} = f;
    const sameStop = f.module.mountLiveDashboard(f.root);
    assert.equal(cells(exact)[1], '93', 'remount must not replay the older initial JSON');
    assert.equal(row(ac, 'used_percent'), exact); assert.equal(sameStop, f.stop);
    await f.advance(10_000); assert.equal(f.calls.length, 3, 'exactly one ten-second poller');
    sameStop(); f.stop();
  },
  async frozen_mount_is_inert() {
    for (const options of [{query: '?mode=frozen'}, {query: '?mode=live&mode=frozen'},
      {query: '?as_of='}, {mode: 'frozen'}]) {
      const f = await setup({...options, initial: payload({subscriptions: [subscription()],
        history: [series([point(t0, '2')])], latency: [histogram()]})});
      assert.equal(f.root.querySelectorAll('[' + CHART + ']').length, 0);
      await f.advance(60_000); assert.equal(f.calls.length, 0);
      assert.equal(f.root.querySelectorAll('[' + P + 'id]').length, 0);
      f.stop();
    }
  },
  async focused_snapshot_waits_and_keeps_nodes() {
    const f = await seededSubscription(), {ac, exact} = f;
    f.doc.activeElement = exact;
    await nextPoll(f, newerSubscription());
    assert.equal(cells(exact)[1], '90'); assert.equal(f.doc.activeElement, exact);
    assert.match(detail(ac, 'delta').textContent, /\+1 /);
    f.doc.activeElement = null; f.doc.dispatchEvent(new Event('focusout')); await f.advance(0);
    assert.equal(cells(exact)[1], '93'); assert.equal(row(ac, 'used_percent'), exact);
    assert.match(detail(ac, 'delta').textContent, /\+3 /);
    assert.equal(f.calls.length, 2, 'focus release flushes the accepted pending snapshot');
    f.stop();
  },
  async selected_text_and_fragment_pause_whole_projection() {
    const f = await seededSubscription(), {a, ac, exact} = f;
    const c = subscription({key: 'codex:c', used_percent: '0', observed_at: t1});
    const next = payload({observed_at: t1, subscriptions: [subscription({used_percent: '93',
      observed_at: t1 - 40}), c], subscription_details: [details(a, '3'), details(c)]});
    f.doc.selection = {isCollapsed: false, anchorNode: exact, focusNode: exact};
    await nextPoll(f, next);
    assert.equal(cells(exact)[1], '90'); assert.equal(chart(f.root, c.key), undefined);
    assert.match(detail(ac, 'delta').textContent, /\+1 /,
      'sidecar cannot advance while its gauge and exact rows are held');
    f.doc.selection = null; await nextPoll(f, next);
    assert.equal(cells(exact)[1], '93'); assert.ok(chart(f.root, c.key));
    f.win.location.href += '#' + exact.id;
    const third = payload({observed_at: t1 + 10, subscriptions: [subscription({
      used_percent: '94', observed_at: t1 + 10})], subscription_details: [details(a, '4')]});
    await nextPoll(f, third);
    assert.equal(cells(exact)[1], '93'); assert.match(detail(ac, 'delta').textContent, /\+3 /);
    f.win.location.href = 'https://fixture.invalid/ui/observatory';
    await nextPoll(f, third);
    assert.equal(cells(exact)[1], '94'); assert.equal(row(ac, 'used_percent'), exact);
    f.stop();
  },
  async signed_metadata_and_reset_scope() {
    const f = await seededSubscription('-2'), {ac} = f;
    assert.equal(detail(ac, 'delta').textContent, '-2 percentage points over 900 s');
    assert.equal(cells(row(ac, 'used_percent'))[1], '90');
    await f.advance(10_000);
    const c = subscription({used_percent: '0', reset_at: 1798487361, observed_at: t1,
      scope: {account: 'c', window: '43200 minutes'}});
    await f.reply(payload({observed_at: t1, subscriptions: [c],
      subscription_details: [details(c, null, {presentation: {plan: 'Free',
        reset_date: '2026-12-01', paid_routing: 'excluded'}, comparison: {delta: {
          status: 'unknown', value: null, reason: 'New window baseline.'}}})]}));
    assert.match(detail(ac, 'delta').textContent, /New window baseline/);
    assert.equal(detail(ac, 'reset_date').textContent, '2026-12-01');
    assert.equal(ac.getAttribute(P + 'baseline'), 'changed');
    assert.equal(cells(row(ac, 'used_percent'))[1], '0');
    f.stop();
  },
  async explicit_resume_uses_latest_without_new_poller() {
    const f = await heldFragment(), {ac, exact} = f;
    assert.equal(f.resume.hidden, false); assert.equal(cells(exact)[1], '90');
    f.resume.focus(); f.resume.dispatchEvent(new Event('click')); await tick();
    assert.equal(new URL(f.win.location.href).hash, '');
    assert.equal(cells(exact)[1], '93'); assert.equal(row(ac, 'used_percent'), exact);
    // Resume stays reachable because deferred snapshots do not invoke the renderer.
    assert.equal(f.resume.hidden, false); assert.equal(f.calls.length, 2);
    await f.advance(10_000); assert.equal(f.calls.length, 3);
    f.stop();
  },
  async operator_zone_labels_keep_the_canonical_epoch() {
    const {formatOperatorTime, canonicalTime} = await import('./observatory_live.js');
    assert.equal(formatOperatorTime(t0, 'UTC'), '28/11/2026, 19:35:00 UTC');
    assert.equal(formatOperatorTime(t0, 'America/Recife'), '28/11/2026, 16:35:00 GMT-3');
    assert.equal(formatOperatorTime(null), 'Unavailable');
    assert.equal(canonicalTime(t0), new Date(t0 * 1000).toISOString());
    const f = await setup(); await f.advance(0);
    await f.reply(payload({gauges: [gauge()], subscriptions: [subscription()],
      subscription_details: [details(subscription())],
      freshness: {local: {status: 'measured', reason: null, age_s: '0',
        as_of: t0, observed_at: t0}}}));
    const observed = f.root.querySelector('[data-observatory-measurement-rows="gauges"]')
      .children[0].querySelector('[data-observatory-live-field="observed_at"]');
    assert.equal(observed.textContent, formatOperatorTime(t0));
    assert.equal(observed.getAttribute('title'), new Date(t0 * 1000).toISOString());
    f.stop();
  },
  async frozen_url_cannot_resume_an_older_live_mount() {
    const f = await heldFragment(), {ac, exact} = f;
    f.win.location.href = 'https://fixture.invalid/ui/observatory?as_of=recorded';
    f.resume.focus(); f.resume.dispatchEvent(new Event('click')); await tick();
    assert.equal(cells(exact)[1], '90');
    assert.match(detail(ac, 'delta').textContent, /\+1 /,
      'a frozen URL must retain the entire previously displayed projection');
    f.stop();
  },
};
await cases[process.env.DASHBOARD_CASE]();
console.log(process.env.DASHBOARD_CASE + ': passed');
"""


@pytest.mark.parametrize(
    "case",
    [
        "late_series_and_two_snapshots",
        "remount_keeps_newest_snapshot_and_one_poller",
        "frozen_mount_is_inert",
        "focused_snapshot_waits_and_keeps_nodes",
        "selected_text_and_fragment_pause_whole_projection",
        "signed_metadata_and_reset_scope",
        "explicit_resume_uses_latest_without_new_poller",
        "operator_zone_labels_keep_the_canonical_epoch",
        "frozen_url_cannot_resume_an_older_live_mount",
    ],
)
def test_live_dashboard_integration(case: str, tmp_path: Path) -> None:
    run_observatory_node_case(
        tmp_path,
        HARNESS,
        case,
        modules=MODULES,
        entry_module="observatory_live_dashboard.js",
        environment_prefix="DASHBOARD",
    )
