"""Exercise the actual SVG callback and exact rows in Node, without a browser."""

from pathlib import Path

import pytest
from observatory_node_harness import observatory_static_source, run_observatory_node_case

MODULE = observatory_static_source() / "observatory_live_charts.js"

HARNESS = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {insertHarnessNode, durationHistogram} from './observatory-browser-helpers.mjs';

const code = readFileSync(process.env.N19_MODULE);
const {createObservatoryLiveChartRenderer} = await import(
  'data:text/javascript;base64,' + code.toString('base64'));
const P = 'data-observatory-chart-';
const mode = 'data-observatory-live-mode';
const state = 'data-observatory-live-state';
const source = 'subscription-lanes';
const t0 = 1795894500;
const t1 = t0 + 900;

class Element {
  constructor(tag, doc) {
    this.localName = tag; this.ownerDocument = doc; this.attrs = {};
    this.children = []; this.parentNode = null; this.raw = ''; this.isConnected = true;
  }
  get childElementCount() { return this.children.length; }
  get id() { return this.getAttribute('id') ?? ''; }
  set id(value) { this.setAttribute('id', value); }
  get textContent() { return this.raw + this.children.map(child => child.textContent).join(''); }
  set textContent(value) {
    this.children.forEach(child => { child.parentNode = null; });
    this.children = []; this.raw = String(value);
  }
  set innerHTML(value) { assert.fail('HTML interpolation is forbidden'); }
  getAttribute(name) { return this.attrs[name] ?? null; }
  setAttribute(name, value) { this.attrs[name] = String(value); }
  removeAttribute(name) { delete this.attrs[name]; }
  hasAttribute(name) { return Object.hasOwn(this.attrs, name); }
  matches(selector) {
    if (selector.includes(',')) return selector.split(',').some(part => this.matches(part));
    const tag = selector.match(/^[a-z]+/i)?.[0];
    if (tag && tag !== this.localName) return false;
    return [...selector.matchAll(/\[([^=\]]+)(?:="([^"]*)")?\]/g)].every(([, name, value]) =>
      this.hasAttribute(name) && (value === undefined || this.getAttribute(name) === value));
  }
  querySelectorAll(selector) {
    const descendants = this.children.flatMap(child => [child, ...child.querySelectorAll('*')]);
    return descendants.filter(child => selector === '*' || child.matches(selector));
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }
  contains(node) { return Boolean(node) && (node === this || this.contains(node.parentNode)); }
  append(...nodes) { nodes.forEach(node => this.insertBefore(node, null)); }
  insertBefore(node, before) {
    return insertHarnessNode(this, this.children, node, before);
  }
  remove() {
    if (this.parentNode) {
      const list = this.parentNode.children;
      list.splice(list.indexOf(this), 1); this.parentNode = null;
    }
  }
}

function setup() {
  const doc = {visibilityState: 'visible', activeElement: null, selection: null,
    defaultView: {location: {href: 'https://fixture.invalid/ui/observatory'}},
    createElement(tag) { return new Element(tag, doc); },
    createElementNS(ns, tag) {
      assert.equal(ns, 'http://www.w3.org/2000/svg'); return new Element(tag, doc);
    },
    getSelection() { return this.selection; },
    getElementById(id) {
      return [root, ...root.querySelectorAll('*')].find(node => node.id === id) ?? null;
    }};
  const root = doc.createElement('section'); root.setAttribute(mode, 'live');
  const render = createObservatoryLiveChartRenderer({root});
  function chart(kind, section, key, src = source, plotTag = 'svg') {
    const wrapper = doc.createElement('article');
    for (const [name, value] of Object.entries({'data-observatory-live-chart': kind,
      'data-observatory-live-section': section, 'data-observatory-live-key': key,
      'data-observatory-live-source': src})) wrapper.setAttribute(name, value);
    const plot = doc.createElement(plotTag); plot.setAttribute(P + 'plot', '');
    const body = doc.createElement('tbody'); body.setAttribute(P + 'rows', '');
    const leaves = {};
    const names = ['label', 'value', 'status', 'scale', 'observed', 'start', 'end',
      'unit', 'scope'];
    for (const name of names) {
      const leaf = doc.createElement('span'); leaf.setAttribute(P + name, '');
      leaves[name] = leaf; wrapper.append(leaf);
    }
    wrapper.append(plot, body); root.append(wrapper);
    return {wrapper, plot, body, leaves};
  }
  return {doc, root, render, chart};
}

const rowBy = (body, id) => body.children.find(row => row.getAttribute(P + 'id') === id);
const markBy = (plot, id) => plot.querySelector('[' + P + 'marks]')?.children
  .find(row => row.getAttribute(P + 'id') === id);
const cells = row => row.children.map(cell => cell.textContent);
function snapshot(overrides = {}) {
  return {version: 'observatory-live-v1', source_key: 'gateway-process', generation: 'process-1',
    observed_at: t0, gauges: [], subscriptions: [], rates: [], cache: [], health: [],
    latency: [], history: [], freshness: {}, ...overrides};
}
function subscription(overrides = {}) {
  // Primary retained local observations: Codex A weekly Pro, ninety to ninety-three.
  return {key: 'codex:a/codex/primary', label: 'Codex A · primary · 10080 minutes · Pro',
    scope: {provider: 'codex', account: 'a', meter: 'codex', window: '10080 minutes'},
    source_key: source, unit: 'percent', status: 'measured', reason: null,
    observed_at: t0 - 40, used: null, limit: null, remaining: null, used_percent: '90',
    reset_at: 1796427846, ...overrides};
}
function history(points, overrides = {}) {
  return {key: 'inflight-history', label: 'Inflight', unit: 'requests',
    source_key: 'gateway-process',
    scope: {lane: 'zai'}, points, ...overrides};
}
const point = (ts, value, status = 'measured', reason = null) => ({ts, value, status, reason});
function histogram(overrides = {}) {
  return durationHistogram('request-duration-model', 'glm-5.3', t0, overrides);
}

const cases = {
  subscription_pair() {
    const f = setup(), row = subscription(), c = f.chart('gauge', 'subscriptions', row.key);
    assert.equal(f.render(snapshot({subscriptions: [row]})).updated, 1);
    const arc = markBy(c.plot, 'arc'), exact = rowBy(c.body, 'used_percent');
    assert.equal(c.plot.getAttribute('viewBox'), '0 0 120 120');
    assert.equal(arc.localName, 'circle'); assert.equal(arc.getAttribute('r'), '48');
    assert.equal(arc.getAttribute('pathLength'), '100');
    assert.equal(arc.getAttribute('stroke-dasharray'), '90 10');
    assert.equal(cells(exact)[1], '90');
    const id = exact.id;
    f.render(snapshot({observed_at: t1,
      subscriptions: [subscription({used_percent: '93', observed_at: t1 - 40})]}));
    assert.equal(markBy(c.plot, 'arc'), arc, 'the geometry node is retained');
    assert.equal(arc.getAttribute('stroke-dasharray'), '93 7');
    assert.equal(rowBy(c.body, 'used_percent'), exact);
    assert.equal(exact.id, id); assert.equal(cells(exact)[1], '93');
    assert.match(c.plot.getAttribute('aria-label'), /93% used/);
    assert.equal(c.wrapper.getAttribute(P + 'baseline'), 'same');
    assert.equal(cells(rowBy(c.body, 'reset_at'))[1], new Date(1796427846 * 1000).toISOString());
  },
  reset_baseline() {
    const f = setup(), row = subscription({key: 'codex:c/codex/primary', label: 'Codex C · Free',
      scope: {account: 'c', window: '43200 minutes'}, used_percent: '0', reset_at: 1798486462});
    const c = f.chart('gauge', 'subscriptions', row.key);
    f.render(snapshot({subscriptions: [row]}));
    f.render(snapshot({observed_at: t1,
      subscriptions: [{...row, observed_at: t1, reset_at: 1798487361}]}));
    assert.equal(c.wrapper.getAttribute(P + 'baseline'), 'changed');
    assert.equal(cells(rowBy(c.body, 'used_percent'))[1], '0');
    assert.equal(markBy(c.plot, 'arc').getAttribute('stroke-dasharray'), '0 100');
    assert.match(cells(rowBy(c.body, 'reset_at'))[1], /^2026-/);
    assert.ok(!c.body.textContent.includes('delta'), 'window rollover creates no client delta');
  },
  stale_unknown_and_zero() {
    const f = setup(), row = subscription(), c = f.chart('gauge', 'subscriptions', row.key);
    f.render(snapshot({subscriptions: [row]}));
    f.render(snapshot({observed_at: t0 + 10,
      subscriptions: [{...row, status: 'stale', reason: 'Source aged.'}]}));
    assert.equal(markBy(c.plot, 'arc'), undefined);
    assert.equal(cells(rowBy(c.body, 'used_percent'))[1], '90');
    assert.equal(c.wrapper.getAttribute(state), 'stale');
    f.render(snapshot({observed_at: t0 + 20, subscriptions: [{...row, status: 'unknown',
      reason: 'No observation.', used_percent: null, observed_at: null, reset_at: null}]}));
    assert.equal(cells(rowBy(c.body, 'used_percent'))[1], 'Unavailable');
    f.render(snapshot({observed_at: t0 + 30, subscriptions: [{...row, used_percent: '0'}]}));
    assert.equal(markBy(c.plot, 'arc').getAttribute('data-observatory-chart-percent'), '0');
  },
  no_concurrency_allowance() {
    const f = setup(), c = f.chart('gauge', 'gauges', 'inflight', 'gateway-process');
    const row = {key: 'inflight', source_key: 'gateway-process', unit: 'requests',
      label: 'Inflight',
      scope: {}, observed_at: t0, status: 'measured', reason: null, kind: 'gauge', value: '12'};
    f.render(snapshot({gauges: [row]}));
    assert.equal(markBy(c.plot, 'arc'), undefined);
    assert.equal(cells(rowBy(c.body, 'value'))[1], '12');
    assert.equal(c.leaves.scale.textContent, 'No utilization scale');
    f.render(snapshot({observed_at: t0 + 10, gauges: [{...row, value: '9007199254740993'}]}));
    assert.equal(cells(rowBy(c.body, 'value'))[1], '9007199254740993');
  },
  meter_and_real_denominator() {
    const f = setup(), row = subscription({
      used: '1', limit: '4', used_percent: null, unit: 'requests'});
    const c = f.chart('gauge', 'subscriptions', row.key, source, 'meter');
    f.render(snapshot({subscriptions: [row]}));
    assert.equal(c.plot.getAttribute('value'), '25'); assert.equal(c.plot.hidden, false);
    f.render(snapshot({observed_at: t0 + 1, subscriptions: [{...row, used: '5'}]}));
    assert.equal(c.plot.getAttribute('value'), null); assert.equal(c.plot.hidden, true);
    assert.equal(cells(rowBy(c.body, 'used'))[1], '5', 'overflow never clamps to a full dial');
    f.render(snapshot({observed_at: t0 + 2, subscriptions: [{...row,
      used: '9007199254740993', limit: '9007199254740992', used_percent: '100'}]}));
    assert.equal(c.plot.hidden, true, 'exact over-limit comparison survives float precision loss');
  },
  history_geometry_and_rows() {
    const f = setup(), c = f.chart('history', 'history', 'inflight-history', 'gateway-process');
    const points = [point(t0, '0'), point(t0 + 10, '2'),
      point(t0 + 20, null, 'unknown', 'No sample.')];
    f.render(snapshot({observed_at: t0 + 20, history: [history(points)]}));
    const prior = markBy(c.plot, String(t0 + 10)), exact = rowBy(c.body, String(t0 + 10));
    const beforeX = prior.querySelector('circle').getAttribute('cx');
    assert.equal(markBy(c.plot, String(t0)).querySelector('circle').getAttribute('fill'), 'none');
    assert.equal(c.plot.querySelector('[' + P + 'gaps]').children.length, 1);
    const next = [points[0], point(t0 + 10, '4'), points[2], point(t0 + 30, '8')];
    f.render(snapshot({observed_at: t0 + 30, history: [history(next)]}));
    assert.equal(markBy(c.plot, String(t0 + 10)), prior);
    assert.notEqual(prior.querySelector('circle').getAttribute('cx'), beforeX);
    assert.equal(prior.querySelector('circle').getAttribute('cy'), '63');
    assert.equal(rowBy(c.body, String(t0 + 10)), exact); assert.equal(cells(exact)[2], '4');
    assert.equal(c.body.children.length, 4);
    assert.match(prior.getAttribute('aria-label'), /: 4 at/);
    assert.equal(prior.getAttribute('href'), '#' + exact.id);
    assert.equal(c.leaves.scale.textContent, '0 to 8 requests');
    assert.equal(c.leaves.end.textContent, new Date((t0 + 30) * 1000).toISOString());
    assert.equal(c.plot.querySelectorAll('path').length, 0, 'points never interpolate a gap');
  },
  gap_becomes_measurement() {
    const f = setup(), c = f.chart('history', 'history', 'inflight-history', 'gateway-process');
    f.render(snapshot({history: [history([point(t0, '7', 'stale', 'Old source.')])]}));
    const exact = rowBy(c.body, String(t0));
    assert.equal(c.wrapper.getAttribute(state), 'stale');
    assert.equal(markBy(c.plot, String(t0)), undefined);
    f.render(snapshot({observed_at: t0 + 1, history: [history([point(t0, '7')])]}));
    assert.equal(rowBy(c.body, String(t0)), exact);
    assert.equal(c.plot.querySelector('[' + P + 'gaps]').children.length, 0);
    assert.ok(markBy(c.plot, String(t0)));
  },
  process_scope_and_absence() {
    const f = setup(), c = f.chart('history', 'history', 'inflight-history', 'gateway-process');
    f.render(snapshot({history: [history([point(t0, '9')])]}));
    f.render(snapshot({observed_at: t0 + 10, generation: 'process-2',
      history: [history([point(t0 + 10, '1')], {unit: 'tokens', scope: {lane: 'other'}})]}));
    assert.equal(c.wrapper.getAttribute(P + 'baseline'), 'changed');
    assert.equal(c.body.children.length, 1); assert.equal(rowBy(c.body, String(t0)), undefined);
    assert.match(c.leaves.label.textContent, /tokens/);
    assert.match(c.leaves.scope.textContent, /other/);
    f.render(snapshot({observed_at: t0 + 20, history: [history([point(t0 + 20, '50')],
      {source_key: 'another-source'})]}));
    assert.equal(c.body.children.length, 0);
    assert.equal(c.plot.querySelector('[' + P + 'marks]').children.length, 0);
    assert.equal(c.wrapper.getAttribute(state), 'unavailable');
  },
  latency_bands_and_interval() {
    const f = setup();
    const c = f.chart('latency', 'latency', 'request-duration-model', 'gateway-process');
    f.render(snapshot({latency: [histogram()]}));
    const bar = markBy(c.plot, '1'), exact = rowBy(c.body, '1');
    const height = bar.querySelector('rect').getAttribute('height');
    const next = histogram({observed_at: t0 + 10, count: '9', buckets: [
      {upper_bound_seconds: '0.1', cumulative_count: '4'},
      {upper_bound_seconds: '1', cumulative_count: '5'},
      {upper_bound_seconds: '+Inf', cumulative_count: '9'}]});
    f.render(snapshot({observed_at: t0 + 10, latency: [next]}));
    assert.equal(markBy(c.plot, '1'), bar); assert.equal(rowBy(c.body, '1'), exact);
    assert.notEqual(bar.querySelector('rect').getAttribute('height'), height);
    assert.deepEqual(cells(exact), ['(0.1, 1] s', '5', '1', 'Unavailable']);
    next.interval = {status: 'measured', start: t0, end: t0 + 10,
      count: '4', bucket_counts: ['2', '0', '2']};
    f.render(snapshot({observed_at: t0 + 11, latency: [next]}));
    assert.equal(bar.querySelector('rect').getAttribute('height'), '0');
    assert.equal(cells(exact)[3], '0'); assert.match(c.leaves.scale.textContent, /^Between-scrape/);
    assert.match(bar.getAttribute('aria-label'), /0 observations/);
  },
  histogram_schema_reset() {
    const f = setup();
    const c = f.chart('latency', 'latency', 'request-duration-model', 'gateway-process');
    f.render(snapshot({latency: [histogram()]}));
    f.render(snapshot({observed_at: t0 + 10, generation: 'process-2', latency: [histogram({
      generation: 'process-2', observed_at: t0 + 10, count: '2', buckets: [
        {upper_bound_seconds: '0.25', cumulative_count: '0'},
        {upper_bound_seconds: '2', cumulative_count: '1'},
        {upper_bound_seconds: '+Inf', cumulative_count: '2'}]})]}));
    assert.equal(c.wrapper.getAttribute(P + 'baseline'), 'changed');
    assert.equal(markBy(c.plot, '0.1'), undefined); assert.equal(rowBy(c.body, '0.1'), undefined);
    assert.ok(markBy(c.plot, '0.25')); assert.match(c.leaves.scale.textContent, /^Cumulative/);
    assert.equal(c.body.children.length, 3);
  },
  stale_latency_preserves_exact_values() {
    const f = setup();
    const c = f.chart('latency', 'latency', 'request-duration-model', 'gateway-process');
    f.render(snapshot({latency: [histogram()]}));
    const exact = rowBy(c.body, '1');
    f.render(snapshot({observed_at: t0 + 10,
      latency: [histogram({status: 'stale', reason: 'Last good scrape.'})]}));
    assert.equal(rowBy(c.body, '1'), exact);
    assert.deepEqual(cells(exact), ['(0.1, 1] s', '4', '2', 'Unavailable']);
    assert.equal(c.plot.querySelector('[' + P + 'marks]').children.length, 0);
    assert.equal(c.wrapper.getAttribute(state), 'stale');
    assert.match(c.leaves.scale.textContent, /stale/);
  },
  focused_frozen_and_selected() {
    const f = setup(), row = subscription(), c = f.chart('gauge', 'subscriptions', row.key);
    f.render(snapshot({subscriptions: [row]}));
    const exact = rowBy(c.body, 'used_percent'), next = snapshot({observed_at: t1,
      subscriptions: [subscription({used_percent: '93'})]});
    f.doc.activeElement = exact;
    assert.equal(f.render(next).paused, 'focused-inspection');
    assert.equal(cells(exact)[1], '90'); assert.equal(f.doc.activeElement, exact);
    f.doc.activeElement = null;
    f.doc.selection = {isCollapsed: false, anchorNode: exact, focusNode: exact};
    assert.equal(f.render(next).paused, 'selected-text');
    f.doc.selection = null; f.doc.defaultView.location.href += '#' + exact.id;
    assert.equal(f.render(next).paused, 'selected-observation');
    assert.equal(cells(exact)[1], '90');
    for (const query of ['?mode=frozen', '?mode=live&mode=frozen', '?as_of=']) {
      f.doc.defaultView.location.href = 'https://fixture.invalid/ui/observatory' + query;
      assert.equal(f.render(next).paused, 'frozen');
    }
    f.doc.defaultView.location.href = 'https://fixture.invalid/ui/observatory';
    f.doc.visibilityState = 'hidden'; assert.equal(f.render(next).paused, 'hidden');
    f.doc.visibilityState = 'visible'; assert.equal(f.render(next).updated, 1);
    assert.equal(cells(exact)[1], '93'); assert.equal(rowBy(c.body, 'used_percent'), exact);
  },
  exact_extreme_and_safe_text() {
    const f = setup(), c = f.chart('history', 'history', 'inflight-history', 'gateway-process');
    f.render(snapshot({history: [history([point(t0, '1e10000')],
      {label: '<img src=x onerror=bad>'})]}));
    assert.equal(cells(rowBy(c.body, String(t0)))[2], '1e10000');
    assert.equal(c.plot.querySelector('[' + P + 'marks]').children.length, 0);
    assert.match(c.leaves.scale.textContent, /unavailable/);
    assert.match(c.leaves.label.textContent, /<img/);
    assert.equal(c.leaves.label.children.length, 0);
    f.render(snapshot({observed_at: t0 + 1, history: [history([point(t0, '1e-10000')])]}));
    assert.equal(c.plot.querySelector('[' + P + 'marks]').children.length, 0,
      'underflow is not measured zero');
  },
  malformed_snapshot_is_atomic() {
    const f = setup(), g = f.chart('gauge', 'subscriptions', subscription().key);
    const h = f.chart('history', 'history', 'inflight-history', 'gateway-process');
    f.render(snapshot({subscriptions: [subscription()], history: [history([point(t0, '1')])]}));
    const exact = rowBy(g.body, 'used_percent');
    const arc = markBy(g.plot, 'arc').getAttribute('stroke-dasharray');
    const result = f.render(snapshot({observed_at: t1,
      subscriptions: [subscription({used_percent: '93'})],
      history: [history([point(t0, 'NaN')])]}));
    assert.ok(result.error); assert.equal(result.updated, 0);
    assert.equal(cells(exact)[1], '90');
    assert.equal(markBy(g.plot, 'arc').getAttribute('stroke-dasharray'), arc);
    assert.equal(cells(rowBy(h.body, String(t0)))[2], '1');
    assert.match(g.leaves.status.textContent, /previous snapshot retained/);
    assert.equal(g.wrapper.getAttribute(state), 'error');
    assert.ok(f.render(snapshot({observed_at: t0 - 1})).error);
  },
  invalid_interval_does_not_reuse_bands() {
    const f = setup();
    const c = f.chart('latency', 'latency', 'request-duration-model', 'gateway-process');
    const result = f.render(snapshot({latency: [histogram({interval: {status: 'measured',
      start: t0 - 10, end: t0, count: '2', bucket_counts: ['2', '0']}})]}));
    assert.ok(result.error); assert.equal(c.body.children.length, 0);
    assert.equal(c.plot.querySelector('[' + P + 'marks]'), null);
  },
  managed_ssr_nodes_and_ids() {
    const f = setup(), c = f.chart('history', 'history', 'inflight-history', 'gateway-process');
    const exact = f.doc.createElement('tr'); exact.id = 'server-exact-point';
    exact.setAttribute(P + 'id', String(t0));
    const timeCell = f.doc.createElement('td'), time = f.doc.createElement('time');
    timeCell.append(time);
    exact.append(timeCell); c.body.append(exact);
    const marks = f.doc.createElement('g'); marks.setAttribute(P + 'marks', '');
    c.plot.append(marks);
    const anchor = f.doc.createElement('a'); anchor.setAttribute(P + 'id', String(t0));
    const circle = f.doc.createElement('circle'); anchor.append(circle); marks.append(anchor);
    f.render(snapshot({history: [history([point(t0, '3')])]}));
    assert.equal(rowBy(c.body, String(t0)), exact); assert.equal(exact.id, 'server-exact-point');
    assert.equal(exact.children[0].children[0], time);
    assert.equal(time.getAttribute('datetime'), utc(t0));
    assert.equal(markBy(c.plot, String(t0)), anchor);
    assert.equal(anchor.querySelector('circle'), circle);
    assert.equal(anchor.getAttribute('href'), '#server-exact-point');
    const unmarked = f.doc.createElement('tr'); c.body.append(unmarked);
    const prior = circle.getAttribute('cy');
    assert.ok(f.render(snapshot({observed_at: t1, history: [history([point(t0, '4')])]})).error);
    assert.equal(circle.getAttribute('cy'), prior); assert.equal(unmarked.parentNode, c.body);
  },
  ssr_missing_id_is_assigned_once() {
    const f = setup(), c = f.chart('history', 'history', 'inflight-history', 'gateway-process');
    const exact = f.doc.createElement('tr'); exact.setAttribute(P + 'id', String(t0));
    c.body.append(exact);
    f.render(snapshot({history: [history([point(t0, '3')])]}));
    assert.match(exact.id, /^ob-live-chart-row-/);
    const id = exact.id;
    f.render(snapshot({observed_at: t0 + 1, history: [history([point(t0, '4')])]}));
    assert.equal(exact.id, id); assert.equal(rowBy(c.body, String(t0)), exact);
  },
  future_clock_and_generation_mismatch() {
    const f = setup(); f.chart('latency', 'latency', 'request-duration-model', 'gateway-process');
    assert.ok(f.render(snapshot({latency: [histogram({observed_at: t0 + 1})]})).error);
    assert.ok(f.render(snapshot({generation: 'process-2', latency: [histogram()]})).error);
    const g = setup(); g.chart('history', 'history', 'inflight-history', 'gateway-process');
    assert.ok(g.render(snapshot({history: [history([point(t0 + 1, '1')])]})).error);
  },
  overflow_is_explicit() {
    const f = setup(), c = f.chart('history', 'history', 'inflight-history', 'gateway-process');
    const result = f.render(snapshot({history: [history(
      Array.from({length: 361}, (_, i) => point(t0 + i, '1')))]}));
    assert.ok(result.error); assert.equal(c.body.children.length, 0, 'no silent top-N truncation');
  },
};
const utc = value => new Date(value * 1000).toISOString();
await cases[process.env.N19_CASE]();
console.log(process.env.N19_CASE + ': passed');
"""


@pytest.mark.parametrize(
    "case",
    [
        "subscription_pair",
        "reset_baseline",
        "stale_unknown_and_zero",
        "no_concurrency_allowance",
        "meter_and_real_denominator",
        "history_geometry_and_rows",
        "gap_becomes_measurement",
        "process_scope_and_absence",
        "latency_bands_and_interval",
        "histogram_schema_reset",
        "stale_latency_preserves_exact_values",
        "focused_frozen_and_selected",
        "exact_extreme_and_safe_text",
        "malformed_snapshot_is_atomic",
        "invalid_interval_does_not_reuse_bands",
        "managed_ssr_nodes_and_ids",
        "ssr_missing_id_is_assigned_once",
        "future_clock_and_generation_mismatch",
        "overflow_is_explicit",
    ],
)
def test_live_chart_behavior(case: str, tmp_path: Path) -> None:
    run_observatory_node_case(
        tmp_path,
        HARNESS,
        case,
        modules=(MODULE.name,),
        entry_module=MODULE.name,
        environment_prefix="N19",
    )


def test_renderer_has_no_second_transport_or_html_sink() -> None:
    source_text = MODULE.read_text()
    for forbidden in ("fetch(", "setTimeout(", "setInterval(", "innerHTML", "eval("):
        assert forbidden not in source_text
