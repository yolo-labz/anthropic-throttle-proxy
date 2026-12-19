import {startObservatoryLive, applyObservatoryLiveRows, flushObservatoryLive, inspecting,
  announceObservatoryLive, formatOperatorTime, canonicalTime} from './observatory_live.js';
import {createObservatoryLiveChartRenderer} from './observatory_live_charts.js';

const SECTION = 'data-observatory-live-section';
const KEY = 'data-observatory-live-key';
const SOURCE = 'data-observatory-live-source';
const CHART = 'data-observatory-live-chart';
const SVG = 'http://www.w3.org/2000/svg';
const mounted = new WeakMap();
const text = (node, value) => { if (node && node.childElementCount === 0) node.textContent = value ?? 'Unavailable'; };
const element = (doc, tag, value, attrs = {}) => {
  const node = doc.createElement(tag);
  if (value !== undefined) node.textContent = value;
  for (const [key, val] of Object.entries(attrs)) node.setAttribute(key, String(val));
  return node;
};
const clock = value => formatOperatorTime(value);
const stamp = (doc, field, value) => {
  const canonical = canonicalTime(value);
  const attrs = {'data-observatory-live-field': field};
  if (canonical) attrs.title = canonical;
  return element(doc, 'span', clock(value), attrs);
};
const scope = row => Object.entries(row.scope ?? {}).map(([key, value]) => key + ': ' + value).join(' · ');
const identity = row => JSON.stringify([row.source_key, row.key]);

function measurementRows(root, payload) {
  const doc = root.ownerDocument;
  for (const body of root.querySelectorAll('[data-observatory-measurement-rows]')) {
    const section = body.getAttribute('data-observatory-measurement-rows');
    for (const row of payload[section] ?? []) {
      if ([...body.children].some(node => node.getAttribute(KEY) === row.key)) continue;
      const tr = element(doc, 'tr', undefined, {[SECTION]: section, [KEY]: row.key, [SOURCE]: row.source_key});
      tr.append(element(doc, 'th', row.label, {scope: 'row'}));
      const value = element(doc, 'td');
      value.append(element(doc, 'span', row.value ?? 'Unknown', {'data-observatory-live-field': 'value'}));
      value.append(doc.createTextNode(' ' + row.unit));
      tr.append(value);
      const state = element(doc, 'td');
      state.append(element(doc, 'span', row.status, {'data-observatory-live-field': 'status'}));
      state.append(doc.createTextNode(' · '));
      state.append(element(doc, 'span', row.reason ?? '', {'data-observatory-live-field': 'reason'}));
      const observedCell = element(doc, 'td');
      observedCell.append(stamp(doc, 'observed_at', row.observed_at));
      tr.append(state, element(doc, 'td', scope(row) + ' · ' + row.source_key), observedCell);
      body.append(tr);
    }
  }
}

function subscriptionRows(root, payload) {
  const doc = root.ownerDocument;
  const body = root.querySelector('[data-observatory-subscription-rows]');
  if (!body) return;
  const existing = new Map([...body.children].map(node => [node.getAttribute(KEY), node]));
  for (const row of payload.subscriptions) {
    let tr = existing.get(row.key);
    if (!tr) {
      tr = element(doc, 'tr', undefined, {[SECTION]: 'subscriptions', [KEY]: row.key});
      const heading = element(doc, 'th', undefined, {scope: 'row'});
      heading.append(element(doc, 'span', row.label, {'data-observatory-live-field': 'label'}),
        element(doc, 'small', '', {'data-observatory-subscription-scope': ''}));
      tr.append(heading);
      for (const field of ['used', 'limit', 'remaining', 'used_percent']) {
        const cell = element(doc, 'td');
        cell.append(element(doc, 'span', row[field] ?? 'Unknown', {'data-observatory-live-field': field}));
        cell.append(doc.createTextNode(' ' + (field === 'used_percent' ? '%' : row.unit)));
        tr.append(cell);
      }
      const state = element(doc, 'td');
      state.append(element(doc, 'strong', row.status, {'data-observatory-live-field': 'status'}),
        doc.createTextNode(' · '),
        element(doc, 'span', row.reason ?? '', {'data-observatory-live-field': 'reason'}));
      tr.append(state);
      for (const field of ['observed_at', 'reset_at']) {
        const cell = element(doc, 'td');
        cell.append(stamp(doc, field, row[field]));
        tr.append(cell);
      }
      body.append(tr);
      existing.set(row.key, tr);
    }
    tr.setAttribute(SOURCE, row.source_key);
    text(tr.querySelector('[data-observatory-subscription-scope]'), scope(row) + ' · ' + row.source_key);
  }
  const container = body.closest('[data-observatory-subscription-table]');
  if (container) container.hidden = body.children.length === 0;
}

function chartPlot(doc, kind, row) {
  const svg = doc.createElementNS(SVG, 'svg');
  svg.setAttribute('viewBox', kind === 'gauge' ? '0 0 120 120' : kind === 'history' ? '0 0 664 142' : '0 0 664 160');
  svg.setAttribute('data-observatory-chart-plot', '');
  // Only the dial has no focusable children; charts with links must not be role=img.
  svg.setAttribute('role', kind === 'gauge' ? 'img' : 'group');
  svg.setAttribute('aria-label', row.label ?? 'Request latency distribution');
  svg.setAttribute('class', kind === 'gauge' ? 'ob-live-dynamic-dial' : 'ob-viz__plot');
  if (kind === 'gauge') {
    const track = doc.createElementNS(SVG, 'circle');
    for (const [key, value] of Object.entries({cx: 60, cy: 60, r: 48, fill: 'none', 'stroke-width': 12, class: 'ob-live-dial-track'})) track.setAttribute(key, value);
    svg.append(track);
  }
  for (const name of kind === 'history' ? ['gaps', 'marks'] : ['marks']) {
    const group = doc.createElementNS(SVG, 'g');
    group.setAttribute('data-observatory-chart-' + name, '');
    svg.append(group);
  }
  return svg;
}

function newChart(root, section, row) {
  const doc = root.ownerDocument;
  const container = root.querySelector('[data-observatory-chart-container="' + section + '"]');
  if (!container) return;
  const kind = section === 'history' ? 'history' : section === 'latency' ? 'latency' : 'gauge';
  const panel = element(doc, 'article', undefined, {
    class: 'ob-live-card', [CHART]: kind, [SECTION]: section, [KEY]: row.key, [SOURCE]: row.source_key,
  });
  panel.append(element(doc, 'h4', row.label ?? row.scope?.model ?? 'Request latency', {'data-observatory-chart-label': ''}));
  panel.append(element(doc, 'p', scope(row), {class: 'ob-viz__meta'}));
  panel.append(element(doc, 'p', row.status ?? '', {'data-observatory-chart-status': ''}));
  const plot = element(doc, 'div', undefined, {class: 'ob-viz__scroller', tabindex: 0, role: 'region', 'aria-label': 'Live chart'});
  plot.append(chartPlot(doc, kind, row));
  panel.append(plot);
  panel.append(element(doc, 'p', row.value ?? row.used_percent ?? '', {'data-observatory-chart-value': ''}));
  panel.append(element(doc, 'p', '', {'data-observatory-chart-scale': ''}));
  panel.append(element(doc, 'p', '', {'data-observatory-chart-start': ''}));
  panel.append(element(doc, 'p', '', {'data-observatory-chart-end': ''}));
  if (kind === 'latency') {
    for (const name of ['observed', 'process', 'cumulative', 'interval', 'quantiles']) {
      panel.append(element(doc, 'p', '', {['data-observatory-chart-' + name]: '', class: 'ob-viz__meta'}));
    }
  }
  if (section === 'subscriptions') {
    const facts = element(doc, 'dl', undefined, {class: 'ob-live-card-facts'});
    for (const [name, label] of [['plan', 'Plan'], ['reset_date', 'Reset'], ['delta', 'Usage change'], ['burn_rate', 'Observed burn rate'], ['age', 'Observation age'], ['eligibility', 'Paid routing'], ['quota_state', 'Quota type'], ['reset_precision', 'Reset precision']]) {
      const pair = element(doc, 'div');
      pair.append(element(doc, 'dt', label), element(doc, 'dd', 'Unavailable', {'data-observatory-detail': name}));
      facts.append(pair);
    }
    const reset = element(doc, 'p');
    reset.append(element(doc, 'span', 'Reset time unavailable', {'data-observatory-reset-at': row.reset_at ?? ''}));
    panel.append(facts, reset);
  }
  const details = element(doc, 'details', undefined, {class: 'ob-live-card-exact'});
  details.append(element(doc, 'summary', 'Inspect exact live values'));
  const table = element(doc, 'table', undefined, {class: 'ob-viz__table'});
  table.append(element(doc, 'caption', row.label ?? 'Exact latency buckets'));
  const head = element(doc, 'thead'), headers = element(doc, 'tr');
  const names = kind === 'history' ? ['Observed UTC', 'Epoch seconds', 'Value', 'State', 'Reason'] :
    kind === 'latency' ? ['Duration range', 'Cumulative count', 'In range', 'Between scrapes'] : ['Reading', 'Exact value', 'Unit or context'];
  for (const name of names) headers.append(element(doc, 'th', name, {scope: 'col'}));
  head.append(headers);
  table.append(head, element(doc, 'tbody', undefined, {'data-observatory-chart-rows': ''}));
  details.append(table);
  panel.append(details);
  container.append(panel);
}

function ensureCharts(root, payload) {
  for (const section of ['subscriptions', 'history', 'latency']) {
    for (const empty of root.querySelectorAll('[data-observatory-empty-state="' + section + '"]')) {
      empty.hidden = (payload[section] ?? []).length > 0;
    }
    const existing = new Set([...root.querySelectorAll('[' + CHART + '][' + SECTION + '="' + section + '"]')]
      .map(node => JSON.stringify([node.getAttribute(SOURCE), node.getAttribute(KEY)])));
    for (const row of payload[section] ?? []) if (!existing.has(identity(row))) {
      newChart(root, section, row);
      existing.add(identity(row));
    }
  }
}

function subscriptionDetails(root, payload) {
  const windows = new Map(payload.subscriptions.map(row => [identity(row), row]));
  const details = new Map((payload.subscription_details ?? []).map(row => [identity(row), row]));
  for (const panel of root.querySelectorAll('[' + CHART + '][data-observatory-live-section="subscriptions"]')) {
    const key = JSON.stringify([panel.getAttribute(SOURCE), panel.getAttribute(KEY)]);
    const detail = details.get(key), row = windows.get(key);
    const delta = detail?.comparison?.delta;
    const metadata = detail?.presentation;
    const age = row?.observed_at == null ? null : Math.max(0, payload.observed_at - row.observed_at);
    const eligibility = metadata?.paid_routing === 'excluded' ? 'Excluded from paid routing; usage is not paid headroom.' :
      metadata?.paid_routing === 'eligible' ? 'Eligible for paid routing; this window only.' : 'Eligibility not established by this observation.';
    const values = {
      plan: metadata?.plan ?? 'Unknown',
      dial_percent: row?.used_percent ?? '—',
      dial_unit: row?.used_percent == null ? 'usage unknown' : '% used',
      quota_state: metadata?.quota_state === 'unlimited' ? 'Unlimited (reported)' :
        metadata?.quota_state === 'bounded' ? 'Bounded (reported)' : 'Not reported',
      reset_precision: metadata?.reset_date ? 'Reported date; exact time unknown.' : '',
      reset_date: metadata?.reset_date ?? (row?.reset_at ? clock(row.reset_at) : 'Unavailable'),
      delta: delta?.status === 'measured' ? (delta.value.startsWith('-') ? '' : '+') + delta.value + ' ' + delta.unit.replaceAll('_', ' ') + ' over ' + delta.elapsed_seconds + ' s' :
        delta?.reason ?? 'Awaiting comparable readings',
      burn_rate: delta?.status === 'measured' && delta.burn_rate != null ?
        delta.burn_rate + ' ' + delta.burn_rate_unit.replaceAll('_', ' ') + (delta.burn_rate_rounded ? ' (rounded)' : '') :
        delta?.reason ?? 'Awaiting comparable readings',
      age: age === null ? 'Unavailable' : age < 60 ? Math.floor(age) + ' s' : Math.floor(age / 60) + ' min',
      eligibility,
    };
    for (const slot of panel.querySelectorAll('[data-observatory-detail]')) text(slot, values[slot.getAttribute('data-observatory-detail')]);
  }
}

function freshnessEntries(root, payload) {
  const list = root.querySelector('[data-observatory-freshness-list]');
  if (!list) return;
  const labels = {live_feed: 'Live feed', usage_summary: 'Usage summary',
    subscription_observation: 'Subscription observation', prompt_cache_accounting: 'Provider prompt-cache expiry'};
  const policies = {max_age_s: 'Observation age limit', ttl_s: 'Cache TTL',
    warn_s: 'Warning threshold', critical_s: 'Critical threshold'};
  const existing = new Set([...list.children].map(node => node.getAttribute('data-observatory-freshness')));
  const doc = root.ownerDocument;
  for (const [source, detail] of Object.entries(payload.freshness)) {
    if (existing.has(source)) continue;
    const panel = element(doc, 'div', undefined, {'data-observatory-freshness': source});
    panel.append(element(doc, 'dt', labels[detail?.kind] ? labels[detail.kind] + ' · ' + source : source));
    const value = element(doc, 'dd');
    value.append(element(doc, 'span', '', {'data-observatory-freshness-status': ''}),
      doc.createTextNode(' · '), element(doc, 'span', '', {'data-observatory-freshness-reason': ''}));
    for (const [field, prefix, suffix] of [['observed', 'Source as of ', ''], ['age', 'Source age: ', ' s at snapshot']]) {
      const line = element(doc, 'small');
      line.append(doc.createTextNode(prefix),
        element(doc, 'span', '', {['data-observatory-freshness-' + field]: ''}),
        doc.createTextNode(suffix));
      value.append(line);
    }
    const target = detail?.policy?.max_age_s ?? detail?.policy?.warn_s ?? detail?.policy?.ttl_s;
    if (target != null) {
      const line = element(doc, 'small', 'Target: ');
      line.append(element(doc, 'span', '', {'data-observatory-freshness-target': ''}),
        doc.createTextNode(' s'));
      value.append(line);
    }
    for (const [field, label] of Object.entries(policies)) {
      if (detail?.policy?.[field] != null) value.append(element(doc, 'small', label + ': ' + detail.policy[field] + ' s'));
    }
    panel.append(value);
    list.append(panel);
    existing.add(source);
  }
  for (const empty of root.querySelectorAll('[data-observatory-empty-state="freshness"]')) {
    empty.hidden = list.children.length > 0;
  }
}

function freshness(root, payload) {
  freshnessEntries(root, payload);
  for (const panel of root.querySelectorAll('[data-observatory-freshness]')) {
    const detail = payload.freshness[panel.getAttribute('data-observatory-freshness')];
    text(panel.querySelector('[data-observatory-freshness-status]'), typeof detail === 'string' ? detail : detail?.status);
    text(panel.querySelector('[data-observatory-freshness-reason]'), detail?.reason ?? '');
    text(panel.querySelector('[data-observatory-freshness-age]'), detail?.age_s ?? 'Unavailable');
    text(panel.querySelector('[data-observatory-freshness-observed]'), clock(detail?.as_of ?? detail?.observed_at));
    const target = detail?.policy?.max_age_s ?? detail?.policy?.warn_s ?? detail?.policy?.ttl_s;
    const targetNode = panel.querySelector('[data-observatory-freshness-target]');
    if (targetNode && target != null) text(targetNode, target);
  }
}

function paused(root) {
  const doc = root.ownerDocument;
  const win = doc.defaultView;
  const current = new URL(win.location.href);
  if (current.searchParams.has('as_of') || current.searchParams.getAll('mode').includes('frozen') ||
      root.getAttribute('data-observatory-live-mode') !== 'live') return true;
  if (!root.isConnected || root.getAttribute('data-observatory-chart-frozen') === 'true' ||
      doc.visibilityState === 'hidden' || inspecting(root, doc)) return true;
  const selection = doc.getSelection?.();
  if (selection && !selection.isCollapsed &&
      (root.contains(selection.anchorNode) || root.contains(selection.focusNode))) return true;
  try {
    const target = doc.getElementById(decodeURIComponent(new URL(win.location.href).hash.slice(1)));
    if (target && root.contains(target) && target.hasAttribute('data-observatory-chart-id')) return true;
  } catch {
    // A malformed fragment is not an observation selection.
  }
  return false;
}

function pauseText(root) {
  if (root.getAttribute('data-observatory-chart-frozen') === 'true') {
    return 'Live updates paused. Select Resume live charts to continue.';
  }
  return paused(root) ? 'Updates held while you inspect this panel; shown values may be stale.' : null;
}

export function mountLiveDashboard(root) {
  if (mounted.has(root)) return mounted.get(root);
  const url = new URL(root.ownerDocument.defaultView.location.href);
  if (url.searchParams.has('as_of') || url.searchParams.getAll('mode').includes('frozen') ||
      root.getAttribute('data-observatory-live-mode') !== 'live') return () => undefined;
  const render = createObservatoryLiveChartRenderer({root});
  let latest;
  const resume = root.querySelector('[data-observatory-resume-live]');
  if (resume) resume.hidden = false;
  const pause = root.querySelector('[data-observatory-pause-live]');
  if (pause) { pause.hidden = false; pause.setAttribute('aria-pressed', 'false'); }
  const update = payload => {
    latest = payload;
    if (paused(root)) return;
    measurementRows(root, payload);
    subscriptionRows(root, payload);
    ensureCharts(root, payload);
    applyObservatoryLiveRows(root, payload);
    render(payload);
    subscriptionDetails(root, payload);
    freshness(root, payload);
    for (const stamp of root.querySelectorAll('[data-observatory-envelope-observed]')) text(stamp, clock(payload.observed_at));
  };
  const initial = root.querySelector('[data-observatory-initial-snapshot]');
  if (initial) update(JSON.parse(initial.textContent));
  const stop = startObservatoryLive({root, endpoint: root.getAttribute('data-observatory-live-endpoint'),
    onSnapshot: update, managedValueUpdates: true, canUpdate: () => !paused(root),
    describePause: () => pauseText(root)});
  const pauseUpdates = () => {
    // aria-pressed makes this a toggle: a second activation releases the pause.
    if (pause?.getAttribute('aria-pressed') === 'true') return resumeUpdates();
    root.setAttribute('data-observatory-chart-frozen', 'true');
    pause?.setAttribute('aria-pressed', 'true');
    announceObservatoryLive(root);
  };
  const resumeUpdates = () => {
    const win = root.ownerDocument.defaultView;
    const current = new URL(win.location.href);
    current.hash = '';
    win.history.replaceState(win.history.state, '', current.href);
    root.removeAttribute('data-observatory-chart-frozen');
    pause?.setAttribute('aria-pressed', 'false');
    const selection = root.ownerDocument.getSelection?.();
    if (selection && !selection.isCollapsed &&
        (root.contains(selection.anchorNode) || root.contains(selection.focusNode))) selection.removeAllRanges();
    if (!flushObservatoryLive(root) && latest) update(latest);
    announceObservatoryLive(root);
  };
  resume?.addEventListener('click', resumeUpdates);
  pause?.addEventListener('click', pauseUpdates);
  const unmount = () => {
    stop();
    resume?.removeEventListener('click', resumeUpdates);
    pause?.removeEventListener('click', pauseUpdates);
    mounted.delete(root);
  };
  mounted.set(root, unmount);
  return unmount;
}

if (typeof document !== 'undefined') {
  for (const root of document.querySelectorAll('[data-observatory-live-mode="live"][data-observatory-live-endpoint]')) {
    mountLiveDashboard(root);
  }
}
