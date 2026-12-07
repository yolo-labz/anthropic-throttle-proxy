"""Exercise new subscription windows through the real poller and dashboard."""

from html.parser import HTMLParser
from pathlib import Path

import pytest
from observatory_node_harness import run_observatory_node_case
from test_observatory_live_dashboard import HARNESS, MODULES
from test_observatory_live_view import envelope, render, subscription

ARRIVAL_CASES = r"""
const {formatOperatorTime} = await import('./observatory_live.js');
function arrivalTargets(f) {
  const table = f.doc.createElement('div');
  table.setAttribute('data-observatory-subscription-table', '');
  table.hidden = true;
  const exact = f.doc.createElement('tbody');
  exact.setAttribute('data-observatory-subscription-rows', '');
  table.append(exact);
  const sources = f.doc.createElement('dl');
  sources.setAttribute('data-observatory-freshness-list', '');
  const empty = f.doc.createElement('p');
  empty.setAttribute('data-observatory-empty-state', 'freshness');
  f.root.append(table, sources, empty);
  return {table, exact, sources, empty};
}
const freshnessKey = window => window.source_key + ':' + window.key;
function observation(window, observedAt) {
  const age = window.observed_at === null ? null : String(observedAt - window.observed_at);
  return {kind: 'subscription_observation', source_key: freshnessKey(window),
    observed_at: window.observed_at, status: window.status, reason: window.reason,
    age_s: age, reset_at: window.reset_at,
    reset_remaining_s: window.reset_at === null ? null : String(window.reset_at - observedAt),
    within_retention: null,
    policy: {basis: 'lane_report', ttl_s: '900', stale_if: 'age > ttl', retention_s: null}};
}
function windowsSnapshot(windows, observedAt = t0) {
  return payload({observed_at: observedAt, subscriptions: windows,
    freshness: Object.fromEntries(windows.map(window =>
      [freshnessKey(window), observation(window, observedAt)])),
    subscription_details: windows.map(window => details(window, '3', {
      presentation: {plan: 'Synthetic fixture',
        reset_date: window.reset_at === null ? '2026-12-01' : null,
        paid_routing: 'excluded', quota_state: 'bounded'},
      comparison: {delta: {status: 'measured', value: '3', unit: 'percentage_points',
        elapsed_seconds: 900, burn_rate: '0.00333333333333333',
        burn_rate_unit: 'percentage_points_per_second', burn_rate_rounded: true, reason: null}},
    }))});
}
const field = (node, name) =>
  node.querySelector('[data-observatory-live-field="' + name + '"]').textContent;
const sourceNode = (sources, window) => sources.children.find(node =>
  node.getAttribute('data-observatory-freshness') === freshnessKey(window));
const freshField = (node, name) =>
  node.querySelector('[data-observatory-freshness-' + name + ']').textContent;
function arrivingWindow() {
  return subscription({key: 'synthetic:monthly/premium', label: 'Synthetic monthly premium',
    scope: {account: 'fixture-only', window: 'monthly'}, unit: 'requests',
    used: '14', limit: '200', remaining: '186', used_percent: '7', reset_at: null,
    observed_at: t1 - 1200, status: 'stale', reason: 'Observation is older than its TTL.'});
}
async function initialized() {
  const f = await setup(), targets = arrivalTargets(f), a = subscription();
  await f.advance(0); await f.reply(windowsSnapshot([a]));
  return Object.assign(f, targets, {a});
}
const arrivalCases = {
  async exact_rows_and_typed_freshness_follow_new_windows() {
    const f = await initialized(), first = f.exact.children[0];
    assert.equal(f.table.hidden, false); assert.equal(f.empty.hidden, true);
    assert.equal(f.exact.children.length, 1); assert.equal(f.sources.children.length, 1);
    assert.equal(first.getAttribute(SOURCE), f.a.source_key);
    assert.equal(field(first, 'used_percent'), '90');
    const a = subscription({used_percent: '93', observed_at: t1 - 40});
    const b = arrivingWindow(), next = windowsSnapshot([a, b], t1);
    await nextPoll(f, next);
    assert.equal(f.exact.children[0], first, 'existing exact rows retain their node identity');
    assert.equal(f.exact.children.length, 2); assert.equal(f.sources.children.length, 2);
    const added = f.exact.children[1], fresh = sourceNode(f.sources, b);
    assert.equal(added.getAttribute(KEY), b.key);
    assert.equal(added.getAttribute(SOURCE), b.source_key);
    assert.deepEqual(['used', 'limit', 'remaining', 'used_percent',
      'status', 'observed_at', 'reset_at']
      .map(name => field(added, name)), ['14', '200', '186', '7', 'stale',
        formatOperatorTime(b.observed_at), 'Unavailable']);
    assert.match(added.textContent, /account: fixture-only.*window: monthly.*subscription-lanes/);
    assert.match(added.children[1].textContent, /14 requests/);
    assert.equal(freshField(fresh, 'status'), 'stale');
    assert.equal(freshField(fresh, 'age'), '1200');
    assert.equal(freshField(fresh, 'observed'), formatOperatorTime(b.observed_at));
    assert.match(fresh.textContent, /Cache TTL: 900 s/);
    assert.match(fresh.textContent, /Observation is older than its TTL/);
    assert.ok(chart(f.root, b.key), 'the new exact row accompanies the real new gauge card');
    assert.equal(detail(chart(f.root, b.key), 'reset_date').textContent, '2026-12-01');
    assert.equal(reset(chart(f.root, b.key)).getAttribute('data-observatory-reset-at'), '');
    assert.match(detail(chart(f.root, a.key), 'burn_rate').textContent,
      /0\.00333333333333333 percentage points per second \(rounded\)/);
    await nextPoll(f, next);
    assert.equal(f.exact.children.length, 2); assert.equal(f.sources.children.length, 2);
    assert.equal(f.exact.children[1], added); assert.equal(sourceNode(f.sources, b), fresh);
    await nextPoll(f, windowsSnapshot([a], t1));
    assert.equal(field(added, 'status'), 'unavailable');
    assert.equal(field(added, 'used_percent'), 'Unavailable');
    assert.equal(freshField(fresh, 'status'), 'Unavailable');
    assert.equal(freshField(fresh, 'age'), 'Unavailable');
    const rebound = {...a, source_key: 'new-observed-source', label: 'New observed source'};
    await nextPoll(f, windowsSnapshot([rebound], t1));
    assert.equal(f.exact.children[0], first);
    assert.equal(first.getAttribute(SOURCE), rebound.source_key);
    assert.equal(field(first, 'label'), rebound.label);
    assert.match(first.textContent, /new-observed-source/);
    assert.ok(sourceNode(f.sources, rebound));
    assert.equal(freshField(sourceNode(f.sources, a), 'status'), 'Unavailable');
    f.stop();
  },
  async focus_holds_new_rows_and_freshness_until_resume() {
    const f = await initialized(), first = f.exact.children[0], b = arrivingWindow();
    first.focus();
    await nextPoll(f, windowsSnapshot([f.a, b], t1));
    assert.equal(f.doc.activeElement, first);
    assert.equal(f.exact.children.length, 1); assert.equal(f.sources.children.length, 1);
    assert.equal(chart(f.root, b.key), undefined);
    first.blur(); await f.advance(0);
    assert.equal(f.exact.children.length, 2); assert.equal(f.sources.children.length, 2);
    assert.ok(chart(f.root, b.key)); assert.ok(sourceNode(f.sources, b));
    assert.equal(f.calls.length, 2, 'resume uses the already accepted snapshot');
    f.stop();
  },
};
await arrivalCases[process.env.DASHBOARD_CASE]();
console.log(process.env.DASHBOARD_CASE + ': passed');
"""


@pytest.mark.parametrize(
    "case",
    [
        "exact_rows_and_typed_freshness_follow_new_windows",
        "focus_holds_new_rows_and_freshness_until_resume",
    ],
)
def test_new_subscription_arrival(case: str, tmp_path: Path) -> None:
    marker = "\nconst cases = {"
    assert HARNESS.count(marker) == 1
    run_observatory_node_case(
        tmp_path,
        HARNESS.split(marker, 1)[0] + ARRIVAL_CASES,
        case,
        modules=MODULES,
        entry_module="observatory_live_dashboard.js",
        environment_prefix="DASHBOARD",
    )


class _Markup(HTMLParser):
    def __init__(self, html: str) -> None:
        super().__init__()
        self.elements = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))


@pytest.mark.parametrize("populated", [False, True])
def test_server_panel_keeps_arrival_targets_and_exact_source_binding(populated: bool) -> None:
    windows = [subscription()] if populated else []
    html = render(
        envelope(subscriptions=windows),
        context={"live_endpoint": "/ui/observatory/live"},
    )
    elements = _Markup(html).elements
    table = [attrs for _, attrs in elements if "data-observatory-subscription-table" in attrs]
    assert len(table) == 1
    assert ("hidden" in table[0]) is not populated
    assert sum("data-observatory-subscription-rows" in attrs for _, attrs in elements) == 1
    assert sum("data-observatory-freshness-list" in attrs for _, attrs in elements) == 1
    exact = [
        attrs
        for tag, attrs in elements
        if tag == "tr" and attrs.get("data-observatory-live-section") == "subscriptions"
    ]
    assert len(exact) == int(populated)
    if populated:
        assert exact[0]["data-observatory-live-key"] == windows[0]["key"]
        assert exact[0]["data-observatory-live-source"] == windows[0]["source_key"]
