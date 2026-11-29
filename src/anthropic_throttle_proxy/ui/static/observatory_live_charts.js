// Pure rendering callback for N21's existing poller. No collection or scheduling.
// Same rule as observatory_live.js; this module stays import-free for standalone use.
const LIVE_CONTROLS = '[data-observatory-resume-live],[data-observatory-pause-live]';
const inspecting = (root, doc) => root.contains(doc.activeElement) &&
  !doc.activeElement.matches?.(LIVE_CONTROLS);
const NS = 'http://www.w3.org/2000/svg';
const PREFIX = 'data-observatory-chart-';
const CHART = 'data-observatory-live-chart';
const SECTION = 'data-observatory-live-section';
const KEY = 'data-observatory-live-key';
const SOURCE = 'data-observatory-live-source';
const STATE = 'data-observatory-live-state';
const DECIMAL = /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$/;
const STATES = new Set(['measured', 'stale', 'unknown', 'error', 'unavailable', 'held']);
const MEASURES = new Set(['gauges', 'rates', 'cache', 'health', 'subscriptions']);
const BOUNDS = {left: 32, right: 632, top: 18, bottom: 108};
const object = value => value !== null && typeof value === 'object' && !Array.isArray(value);
const text = value => typeof value === 'string' && value.trim() !== '';
const epoch = value => typeof value === 'number' && Number.isFinite(value) &&
  value >= 0 && value < 253402300799;
const quantity = value => typeof value === 'string' && value.length <= 128 && DECIMAL.test(value);
const retained = row => row.status === 'measured' || row.status === 'stale';
const utc = value => epoch(value) ? new Date(value * 1000).toISOString() : 'Not supplied';
let serial = 0;

function numeric(value) {
  if (!quantity(value)) return null;
  const number = Number(value);
  const isZero = !/[1-9]/.test(value.split(/[eE]/)[0]);
  return Number.isFinite(number) && (number !== 0 || isZero) ? number : null;
}

function decimal(value) {
  if (!quantity(value)) return null;
  const [mantissa, exponent = '0'] = value.toLowerCase().split('e');
  const parts = mantissa.replace(/^[+-]/, '').split('.');
  const power = Number(exponent) - (parts[1]?.length ?? 0);
  if (!Number.isSafeInteger(power) || Math.abs(power) > 4096) return null;
  return {n: BigInt(parts.join('')) * (mantissa.startsWith('-') ? -1n : 1n), power};
}

function compare(a, b) {
  const x = decimal(a), y = decimal(b);
  if (!x || !y) return null;
  const base = Math.min(x.power, y.power);
  const left = x.n * 10n ** BigInt(x.power - base);
  const right = y.n * 10n ** BigInt(y.power - base);
  return left < right ? -1 : left > right ? 1 : 0;
}

function field(node, name, value) {
  for (const leaf of node.querySelectorAll('[' + PREFIX + name + ']')) {
    if (leaf.childElementCount === 0) {
      leaf.textContent = String(value ?? 'Unavailable');
      if (leaf.localName === 'time') {
        if (typeof value === 'string' && /^\d{4}-\d\d-\d\dT/.test(value)) leaf.setAttribute('datetime', value);
        else leaf.removeAttribute('datetime');
      }
    }
  }
}

function attrs(node, values) {
  for (const [name, value] of Object.entries(values)) node.setAttribute(name, String(value));
}

function make(doc, tag, values = {}, svg = false) {
  const node = svg ? doc.createElementNS(NS, tag) : doc.createElement(tag);
  attrs(node, values);
  return node;
}

function layer(plot, name) {
  let node = plot.querySelector('[' + PREFIX + name + ']');
  if (!node) {
    node = make(plot.ownerDocument, 'g', {[PREFIX + name]: ''}, true);
    plot.append(node);
  }
  return node;
}

function reconcile(parent, rows, create, update) {
  const existing = new Map();
  for (const child of parent.children) {
    const id = child.getAttribute(PREFIX + 'id');
    if (id === null || existing.has(id)) throw new Error('Chart children need unique semantic keys.');
    existing.set(id, child);
  }
  const ordered = [];
  for (const row of rows) {
    const node = existing.get(row.id) ?? create(row);
    attrs(node, {[PREFIX + 'id']: row.id});
    update(node, row);
    ordered.push(node);
    existing.delete(row.id);
  }
  for (const node of existing.values()) node.remove();
  // This callback never runs while this panel is being inspected. Retained nodes
  // and IDs survive; only new samples are inserted and expired keys removed.
  ordered.forEach((node, index) => {
    if (parent.children[index] !== node) parent.insertBefore(node, parent.children[index] ?? null);
  });
}

function tableRows(body, rows, ids) {
  reconcile(body, rows, row => {
    const node = make(body.ownerDocument, 'tr', {tabindex: '-1'});
    return node;
  }, (node, row) => {
    if (!node.id) {
      let candidate;
      do { candidate = 'ob-live-chart-row-' + (++serial); }
      while (body.ownerDocument.getElementById(candidate));
      node.id = candidate;
    }
    ids.set(row.id, node.id);
    attrs(node, {[STATE]: row.status ?? 'measured'});
    while (node.children.length < row.cells.length) node.append(make(node.ownerDocument, 'td'));
    while (node.children.length > row.cells.length) node.children[node.children.length - 1].remove();
    row.cells.forEach((value, index) => {
      const cell = node.children[index];
      if (cell.childElementCount === 0) cell.textContent = String(value ?? 'Unavailable');
      else {
        // An SSR time element keeps its identity and machine-readable timestamp.
        const time = cell.children.length === 1 && cell.children[0].localName === 'time' ?
          cell.children[0] : null;
        if (!time || time.childElementCount) throw new Error('Exact cells need text or one time element.');
        time.textContent = String(value ?? 'Unavailable');
        if (epoch(row.ts)) time.setAttribute('datetime', utc(row.ts));
      }
    });
  });
}

function observation(row) {
  if (!object(row) || !STATES.has(row.status) ||
      (row.observed_at !== null && !epoch(row.observed_at)) ||
      (row.status !== 'measured' && !text(row.reason))) throw new Error('Invalid observation state.');
}

function identity(row, payload, extra = null) {
  const scope = Object.entries(row.scope).sort(([a], [b]) => a.localeCompare(b));
  return JSON.stringify([row.source_key, row.key, row.unit, scope,
    row.generation ?? (row.source_key === payload.source_key ? payload.generation : null),
    row.reset_at ?? null, row.window_seconds ?? null, row.window_minutes ?? null,
    row.plan ?? null, extra]);
}

function pauseReason(root) {
  const doc = root.ownerDocument, win = doc?.defaultView;
  if (!root.isConnected || root.getAttribute('data-observatory-live-mode') !== 'live') return 'frozen';
  if (root.getAttribute(PREFIX + 'frozen') === 'true') return 'frozen';
  const page = new URL(win?.location?.href ?? 'https://invalid.local/');
  if (page.searchParams.has('as_of') || page.searchParams.getAll('mode').includes('frozen')) return 'frozen';
  if (doc.visibilityState === 'hidden') return 'hidden';
  if (inspecting(root, doc)) return 'focused-inspection';
  const selection = doc.getSelection?.();
  if (selection && !selection.isCollapsed &&
      (root.contains(selection.anchorNode) || root.contains(selection.focusNode))) return 'selected-text';
  let selected;
  try { selected = page.hash ? doc.getElementById(decodeURIComponent(page.hash.slice(1))) : null; }
  catch { selected = null; }
  if (selected && root.contains(selected) && selected.hasAttribute(PREFIX + 'id')) return 'selected-observation';
  return null;
}

function descriptor(wrapper, root) {
  const kind = wrapper.getAttribute(CHART), section = wrapper.getAttribute(SECTION);
  const key = wrapper.getAttribute(KEY), source = wrapper.getAttribute(SOURCE);
  if (!['gauge', 'history', 'latency'].includes(kind) || !text(key) || !text(source) ||
      (kind === 'gauge' ? !MEASURES.has(section) : kind !== section)) {
    throw new Error('Chart requires an exact section, key and source binding.');
  }
  const plot = wrapper.querySelector('[' + PREFIX + 'plot]');
  const tableId = wrapper.getAttribute(PREFIX + 'table');
  const body = tableId ? root.ownerDocument.getElementById(tableId) :
    wrapper.querySelector('[' + PREFIX + 'rows]');
  if (!plot || !body || body.localName !== 'tbody' || !root.contains(body) ||
      (plot.localName !== 'svg' && !(kind === 'gauge' && plot.localName === 'meter'))) {
    throw new Error('Chart needs its bound plot and exact-value table body.');
  }
  return {wrapper, kind, section, key, source, plot, body};
}

function gauge(row, section) {
  observation(row);
  const names = section === 'subscriptions' ?
    ['used', 'limit', 'remaining', 'used_percent'] : ['value'];
  for (const name of names) {
    if (row[name] !== null && (!quantity(row[name]) || !retained(row))) {
      throw new Error('Invalid exact gauge value.');
    }
  }
  const values = names.map(name => ({id: name, status: row.status, cells: [name,
    row[name] ?? 'Unavailable', name === 'used_percent' ? 'percent' : row.unit]}));
  values.push({id: 'status', status: row.status, cells: ['Status', row.status, row.reason ?? '']},
    {id: 'observed_at', cells: ['Observed UTC', utc(row.observed_at), row.source_key]},
    {id: 'scope', cells: ['Scope', JSON.stringify(row.scope), '']});
  if (section === 'subscriptions') values.push({id: 'reset_at', cells: [
    'Recorded reset UTC', utc(row.reset_at), 'A passed reset awaits a new observation.']});
  const explicit = section === 'subscriptions' ? row.used_percent :
    row.unit === 'percent' ? row.value : null;
  let percent = numeric(explicit), reason = row.reason ?? '';
  if (percent !== null && (compare(explicit, '0') === -1 || compare(explicit, '100') === 1)) percent = null;
  if (section === 'subscriptions' && row.used !== null && row.limit !== null) {
    const order = compare(row.used, row.limit);
    if (order === null || order > 0 || compare(row.used, '0') < 0 || compare(row.limit, '0') <= 0) {
      percent = null;
    } else if (explicit === null) {
      const used = numeric(row.used), limit = numeric(row.limit);
      percent = used !== null && limit !== null && limit > 0 ? used / limit * 100 : null;
    }
  }
  if (!Number.isFinite(percent) || percent < 0 || percent > 100 || row.status !== 'measured' ||
      !epoch(row.observed_at)) percent = null;
  const value = section === 'subscriptions' ?
    (row.used_percent !== null ? row.used_percent + '% used' :
      row.used !== null ? row.used + ' ' + row.unit + ' used' : 'Unavailable') :
    (row.value !== null ? row.value + ' ' + row.unit : 'Unavailable');
  if (percent === null && row.status === 'measured') reason = reason ||
    'Exact reading shown without a supported bounded utilization scale.';
  return {rows: values, percent, value, reason, status: row.status};
}

function history(row, observedAt) {
  if (!Array.isArray(row.points) || row.points.length > 360) throw new Error('Invalid retained history.');
  let previous = -Infinity, low = '0', high = '0', scaleValid = true;
  const points = row.points.map(point => {
    if (!object(point) || !epoch(point.ts) || point.ts > observedAt ||
        point.ts <= previous || !STATES.has(point.status) ||
        (point.status !== 'measured' && !text(point.reason)) ||
        (point.value !== null && (!quantity(point.value) || !retained(point)))) {
      throw new Error('Invalid history point or ordering.');
    }
    previous = point.ts;
    const number = point.status === 'measured' ? numeric(point.value) : null;
    if (point.status === 'measured') {
      if (number === null || compare(point.value, low) === null) scaleValid = false;
      else {
        if (compare(point.value, low) < 0) low = point.value;
        if (compare(point.value, high) > 0) high = point.value;
      }
    }
    return {...point, id: String(point.ts), number};
  });
  const min = numeric(low), max = numeric(high);
  if (min === null || max === null || !Number.isFinite(max - min)) scaleValid = false;
  const start = points[0]?.ts, end = points.at(-1)?.ts;
  const x = t => start === end ? 332 : 32 + 600 * (t - start) / (end - start);
  const marks = [], gaps = [];
  for (const point of points) {
    const base = {...point, x: x(point.ts)};
    if (point.status !== 'measured') gaps.push(base);
    else if (scaleValid && point.number !== null) marks.push({...base,
      y: max === min ? 108 : 108 - 90 * (point.number - min) / (max - min)});
  }
  const measured = points.some(point => point.status === 'measured');
  const latest = points.at(-1);
  return {rows: points.map(p => ({id: p.id, ts: p.ts, status: p.status,
    cells: [utc(p.ts), p.id, p.value ?? 'Unavailable', p.status, p.reason ?? '']})),
  marks, gaps, start, end, scale: scaleValid && measured ? low + ' to ' + high + ' ' + row.unit :
    'Scale unavailable; exact values retained.',
  status: !latest ? 'unavailable' : latest.status !== 'measured' ? latest.status :
    scaleValid ? 'measured' : 'unknown',
  reason: !latest ? 'No retained observations.' : !scaleValid ?
    'A measured value is absent or exceeds finite chart scale capacity; no geometry is inferred.' : latest.reason ?? ''};
}

function latency(row) {
  observation(row);
  if (!retained(row) || (row.status === 'stale' && !row.buckets?.length)) return {
    rows: [], bars: [], scale: 'Unavailable',
    status: row.status, reason: row.reason, schema: []};
  if (!Array.isArray(row.buckets) || row.buckets.length < 1 || row.buckets.length > 64) {
    throw new Error('Invalid latency bucket set.');
  }
  const whole = value => typeof value === 'string' && /^\d{1,128}$/.test(value);
  let before = 0n, bound = -Infinity, priorLabel = null;
  const bins = row.buckets.map((bucket, index) => {
    const upper = bucket.upper_bound_seconds;
    const number = upper === '+Inf' ? Infinity : numeric(upper);
    if (number === null || number <= bound || number < 0 || !whole(bucket.cumulative_count) ||
        (upper === '+Inf' && index !== row.buckets.length - 1)) throw new Error('Invalid latency boundary.');
    const count = BigInt(bucket.cumulative_count);
    if (count < before) throw new Error('Latency cumulative buckets decreased.');
    const item = {id: upper, cumulative: bucket.cumulative_count, count: String(count - before),
      label: priorLabel === null ? '≤ ' + upper + ' s' : upper === '+Inf' ?
        '> ' + priorLabel + ' s (open-ended)' : '(' + priorLabel + ', ' + upper + '] s'};
    before = count; bound = number; priorLabel = upper;
    return item;
  });
  if (bins.at(-1).id !== '+Inf' || !whole(row.count) || before !== BigInt(row.count)) {
    throw new Error('Latency buckets do not reconcile to the count.');
  }
  const interval = row.interval;
  const useInterval = row.status === 'measured' && object(interval) && interval.status === 'measured';
  if (useInterval && (!text(row.generation) || !epoch(interval.start) || !epoch(interval.end) ||
      interval.start >= interval.end || interval.end !== row.observed_at ||
      !Array.isArray(interval.bucket_counts) || interval.bucket_counts.length !== bins.length ||
      !interval.bucket_counts.every(whole) || !whole(interval.count) ||
      interval.bucket_counts.reduce((sum, n) => sum + BigInt(n), 0n) !== BigInt(interval.count))) {
    throw new Error('Invalid supplied latency interval.');
  }
  const counts = bins.map((bin, i) => BigInt(useInterval ? interval.bucket_counts[i] : bin.count));
  const maximum = counts.reduce((a, b) => a > b ? a : b, 0n);
  const mode = useInterval ? 'Between-scrape' : 'Cumulative';
  return {rows: bins.map((bin, i) => ({id: bin.id, status: row.status, cells: [bin.label, bin.cumulative,
    bin.count, useInterval ? interval.bucket_counts[i] : 'Unavailable']})),
  bars: row.status === 'stale' ? [] : bins.map((bin, i) => ({...bin, value: String(counts[i]),
    x: 32 + i * 600 / bins.length, width: 600 / bins.length - 2,
    height: maximum ? Number(counts[i] * 90000n / maximum) / 1000 : 0})),
  status: row.status, reason: row.status === 'stale' ? row.reason :
    useInterval ? '' : interval?.reason ?? 'No compatible interval supplied.',
  scale: mode + ': 0 to ' + maximum + ' observations; duration buckets are categories.' +
    (row.status === 'stale' ? ' Last reported values are stale.' : ''),
  schema: bins.map(bin => bin.id), mode};
}

function latencyDetails(row) {
  const interval = row?.interval;
  const measured = row?.status === 'measured' && interval?.status === 'measured';
  const cumulative = row && retained(row) && row.count !== null ?
    'Cumulative: ' + row.count + ' observations; total duration ' + row.sum_seconds + ' s. ' +
    (row.mean_seconds !== null ? 'Mean from sum ÷ count: ' + row.mean_seconds + ' s (rounded if needed).' :
      'No mean: the measured observation count is zero.') : 'Cumulative latency unavailable.';
  const between = measured ? 'Between scrapes ' + utc(interval.start) + ' and ' + utc(interval.end) +
    ' (UTC): ' + interval.count + ' observations. ' + (interval.mean_seconds !== null ?
      'Mean from interval sum ÷ count: ' + interval.mean_seconds + ' s (rounded if needed).' :
      'No interval mean: the measured observation count is zero.') :
    'Interval unavailable — ' + (row?.status === 'stale' ? row.reason : interval?.reason ??
      'No compatible interval supplied.') + ' Showing retained cumulative buckets only.';
  const estimates = measured && interval.quantiles?.length ?
    'Bucket-upper-bound estimates, not exact percentiles: ' + interval.quantiles.map(item =>
      (item.quantile === '0.5' ? 'p50' : item.quantile === '0.95' ? 'p95' : item.quantile) +
      ' estimate: ' + (item.estimate_seconds !== null ? item.estimate_seconds + ' s' :
        'Unavailable — ' + item.reason)).join('; ') :
    'Bucket-upper-bound estimates unavailable for this interval.';
  return {cumulative, interval: between, quantiles: estimates,
    process: row?.process_started_at_seconds != null ?
      'Process start: ' + row.process_started_at_seconds + ' Unix seconds.' : 'Process start unavailable.'};
}

function paintGauge(binding, model, ids) {
  const {plot} = binding, visible = model.percent !== null;
  if (plot.localName === 'meter') {
    plot.hidden = !visible;
    if (visible) attrs(plot, {min: 0, max: 100, value: model.percent, 'aria-valuetext': model.value});
    else { plot.removeAttribute('value'); plot.removeAttribute('aria-valuetext'); }
    return;
  }
  attrs(plot, {viewBox: '0 0 120 120', role: 'img'});
  const marks = layer(plot, 'marks');
  reconcile(marks, visible ? [{id: 'arc', percent: model.percent}] : [], () => make(
    plot.ownerDocument, 'circle', {cx: 60, cy: 60, r: 48, pathLength: 100,
      transform: 'rotate(-90 60 60)', fill: 'none', stroke: 'currentColor',
      'stroke-width': 12}, true), (node, row) => {
    attrs(node, {'stroke-dasharray': row.percent + ' ' + (100 - row.percent),
      'data-observatory-chart-percent': row.percent});
  });
}

// 24 CSS px at the 510px minimum width of the 664-unit live plots (SPACING-CONTRACT-v1).
const HIT = 32;

function paintHistory(binding, model, ids, row) {
  const {plot} = binding, doc = plot.ownerDocument;
  attrs(plot, {viewBox: '0 0 664 142', role: 'group'});
  // Marks closer than one target: per-point links stay for screen readers but are not
  // keyboard or pointer targets; one link per aggregation bin replaces them.
  const dense = model.marks.some((point, i) => i > 0 && point.x - model.marks[i - 1].x < HIT);
  reconcile(layer(plot, 'marks'), model.marks, () => {
    const link = make(doc, 'a', {class: 'ob-viz__inspect'}, true);
    link.append(make(doc, 'circle', {r: 4, stroke: 'currentColor'}, true));
    return link;
  }, (link, point) => {
    const label = row.label + ' (' + row.unit + '): ' + point.value + ' at ' + utc(point.ts);
    attrs(link, {href: '#' + ids.get(point.id), 'aria-label': label, tabindex: dense ? -1 : 0,
      class: 'ob-viz__inspect' + (dense ? ' ob-viz__inspect--passive' : '')});
    const mark = link.querySelector('circle');
    if (!mark) throw new Error('History marks require a circle.');
    attrs(mark, {cx: point.x, cy: point.y, fill: point.number === 0 ? 'none' : 'currentColor',
      class: 'ob-viz__mark ob-viz--current' + (point.number === 0 ? ' ob-viz--zero' : '')});
    let hit = link.querySelector('[' + PREFIX + 'hit]');
    if (!hit) {
      hit = make(doc, 'rect', {[PREFIX + 'hit']: '', class: 'ob-viz__hit'}, true);
      link.append(hit);
    }
    attrs(hit, {x: point.x - HIT / 2, y: point.y - HIT / 2, width: HIT, height: HIT});
  });
  const span = BOUNDS.right - BOUNDS.left, count = Math.floor(span / HIT), width = span / count;
  const groups = new Map();
  if (dense) {
    for (const point of model.marks) {
      const k = Math.min(count - 1, Math.floor((point.x - BOUNDS.left) / width));
      if (!groups.has(k)) groups.set(k, []);
      groups.get(k).push(point);
    }
  }
  reconcile(layer(plot, 'bins'), [...groups].map(([k, members]) => ({id: 'bin-' + k, k, members})),
    () => {
      const link = make(doc, 'a', {tabindex: 0, class: 'ob-viz__inspect'}, true);
      link.append(make(doc, 'rect', {[PREFIX + 'hit']: '', class: 'ob-viz__hit'}, true));
      return link;
    }, (link, bin) => {
      const first = bin.members[0], last = bin.members.at(-1);
      attrs(link, {href: '#' + ids.get(first.id), 'aria-label': row.label + ' (' + row.unit + '): ' +
        bin.members.length + ' observation' + (bin.members.length === 1 ? '' : 's') + ' from ' +
        utc(first.ts) + ' to ' + utc(last.ts) + '; latest ' + last.value});
      attrs(link.querySelector('[' + PREFIX + 'hit]'), {x: BOUNDS.left + bin.k * width,
        y: BOUNDS.top, width, height: BOUNDS.bottom - BOUNDS.top});
    });
  reconcile(layer(plot, 'gaps'), model.gaps, () => make(plot.ownerDocument, 'line', {
    stroke: 'currentColor', 'stroke-dasharray': '4 3', class: 'ob-viz--gap'}, true), (line, point) => {
    attrs(line, {x1: point.x, x2: point.x, y1: BOUNDS.top, y2: BOUNDS.bottom,
      'aria-label': point.status + ': ' + point.reason + ' at ' + utc(point.ts)});
  });
  field(binding.wrapper, 'start', utc(model.start));
  field(binding.wrapper, 'end', utc(model.end));
}

function paintLatency(binding, model, ids) {
  const {plot} = binding;
  attrs(plot, {viewBox: '0 0 664 160', role: 'group'});
  reconcile(layer(plot, 'marks'), model.bars, () => {
    const link = make(plot.ownerDocument, 'a', {tabindex: 0, class: 'ob-viz__inspect'}, true);
    link.append(make(plot.ownerDocument, 'rect', {fill: 'currentColor', class: 'ob-viz__mark'}, true));
    return link;
  }, (link, bin) => {
    attrs(link, {href: '#' + ids.get(bin.id), 'aria-label':
      model.mode + ' ' + bin.label + ': ' + bin.value + ' observations'});
    const rect = link.querySelector('rect');
    if (!rect) throw new Error('Latency marks require a rectangle.');
    attrs(rect, {x: bin.x, y: 108 - bin.height, width: bin.width, height: bin.height,
      'data-observatory-chart-count': bin.value, class: 'ob-viz__mark'});
    // Full-column hit area: visible focus ring and a stable target even for a zero bar.
    let hit = link.querySelector('[' + PREFIX + 'hit]');
    if (!hit) {
      hit = make(plot.ownerDocument, 'rect', {[PREFIX + 'hit']: '', class: 'ob-viz__hit'}, true);
      link.append(hit);
    }
    attrs(hit, {x: bin.x, y: BOUNDS.top, width: bin.width, height: BOUNDS.bottom - BOUNDS.top});
  });
}

/** Bind only explicitly marked SSR surfaces; no shared templates are changed.
 * Each wrapper identifies its exact section, key and source. It contains a
 * marked plot, marked leaf labels, and a marked tbody (or its ID). SSR managed
 * children use data-observatory-chart-id: timestamp, upper bound, or field name.
 * Pass the returned function as N21's onSnapshot. No second poller is created.
 */
export function createObservatoryLiveChartRenderer({root} = {}) {
  if (!root?.ownerDocument) throw new Error('A live root is required.');
  const identities = new WeakMap();
  let lastObserved = -Infinity;
  const rejected = reason => {
    for (const wrapper of root.querySelectorAll('[' + CHART + ']')) {
      wrapper.setAttribute(STATE, 'error');
      field(wrapper, 'status', 'Update rejected; previous snapshot retained. ' + reason);
      const plot = wrapper.querySelector('[' + PREFIX + 'plot]');
      plot?.setAttribute('aria-label', 'Update rejected; previous snapshot retained. ' + reason);
    }
    return {updated: 0, error: reason};
  };
  return payload => {
    const paused = pauseReason(root);
    if (paused) return {updated: 0, paused};
    if (!object(payload) || payload.version !== 'observatory-live-v1' ||
        !epoch(payload.observed_at) || payload.observed_at < lastObserved) {
      return rejected('Invalid or out-of-order live snapshot.');
    }
    const prepared = [];
    try {
      for (const wrapper of root.querySelectorAll('[' + CHART + ']')) {
        const binding = descriptor(wrapper, root), rows = payload[binding.section];
        if (!Array.isArray(rows) || rows.length > 512) throw new Error('Invalid selected section.');
        const matches = rows.filter(row => row?.key === binding.key && row.source_key === binding.source);
        if (matches.length > 1) throw new Error('Repeated selected chart identity.');
        const row = matches[0];
        if (row && (!text(row.unit) || !object(row.scope) ||
            (binding.kind !== 'latency' && !text(row.label)))) throw new Error('Invalid chart identity.');
        if (row && ((epoch(row.observed_at) && row.observed_at > payload.observed_at) ||
            (row.source_key === payload.source_key && text(row.generation) &&
              text(payload.generation) && row.generation !== payload.generation))) {
          throw new Error('Observation clock or generation disagrees with its snapshot.');
        }
        const model = !row ? {rows: [], marks: [], gaps: [], bars: [], percent: null,
          status: 'unavailable', reason: 'Selected source reading is absent.', value: 'Unavailable',
          scale: 'Unavailable', schema: []} : binding.kind === 'gauge' ? gauge(row, binding.section) :
          binding.kind === 'history' ? history(row, payload.observed_at) : latency(row);
        const nextIdentity = row ? identity(row, payload, model.schema ?? null) : null;
        prepared.push({binding, row, model, nextIdentity});
      }
      // Validate managed ownership before changing any chart or fallback table.
      for (const {binding} of prepared) {
        const parents = [binding.body, ...binding.plot.querySelectorAll(
          '[' + PREFIX + 'marks],[' + PREFIX + 'gaps]')];
        for (const parent of parents) {
          const keys = [...parent.children].map(node => node.getAttribute(PREFIX + 'id'));
          if (keys.includes(null) || new Set(keys).size !== keys.length) {
            throw new Error('Existing chart children need unique semantic keys.');
          }
        }
        for (const row of binding.body.children) for (const cell of row.children) {
          if (cell.childElementCount && !(cell.children.length === 1 &&
              cell.children[0].localName === 'time' && !cell.children[0].childElementCount)) {
            throw new Error('Exact cells need text or one time element.');
          }
        }
        const marks = binding.plot.querySelector('[' + PREFIX + 'marks]');
        if (marks) for (const mark of marks.children) {
          if (binding.kind === 'gauge' ? mark.localName !== 'circle' :
              !mark.querySelector(binding.kind === 'history' ? 'circle' : 'rect')) {
            throw new Error('Existing chart mark shape does not match its binding.');
          }
        }
        const gaps = binding.plot.querySelector('[' + PREFIX + 'gaps]');
        if (gaps && [...gaps.children].some(node => node.localName !== 'line')) {
          throw new Error('Existing gap marks must be lines.');
        }
      }
    } catch (error) {
      return rejected(error.message);
    }
    for (const {binding, row, model, nextIdentity} of prepared) {
      const {wrapper, plot, body} = binding, ids = new Map();
      const oldIdentity = identities.get(wrapper);
      tableRows(body, model.rows, ids);
      if (binding.kind === 'gauge') paintGauge(binding, model, ids);
      else if (binding.kind === 'history') paintHistory(binding, model, ids, row);
      else paintLatency(binding, model, ids);
      const label = (row?.label ?? row?.scope?.model ?? 'Selected live reading') +
        (row?.unit ? ' (' + row.unit + ')' : '');
      attrs(wrapper, {[STATE]: model.status, [PREFIX + 'observed-at']: payload.observed_at,
        [PREFIX + 'baseline']: oldIdentity !== undefined && oldIdentity !== nextIdentity ? 'changed' : 'same'});
      attrs(plot, {'aria-label': label + ': ' + model.status +
        (model.value ? ' — ' + model.value : '') + (model.reason ? ' — ' + model.reason : '')});
      field(wrapper, 'label', label);
      field(wrapper, 'unit', row?.unit ?? 'Unavailable');
      field(wrapper, 'source', row?.source_key ?? binding.source);
      field(wrapper, 'scope', row ? JSON.stringify(row.scope) : 'Unavailable');
      field(wrapper, 'value', model.value ?? 'Exact observations below');
      field(wrapper, 'status', model.status + (model.reason ? ': ' + model.reason : ''));
      field(wrapper, 'scale', model.scale ?? (model.percent !== null ? '0 to 100 percent' : 'No utilization scale'));
      field(wrapper, 'observed', row?.observed_at === undefined ? utc(payload.observed_at) : utc(row.observed_at));
      if (binding.kind === 'latency') {
        for (const [name, value] of Object.entries(latencyDetails(row))) field(wrapper, name, value);
      }
      identities.set(wrapper, nextIdentity);
    }
    lastObserved = payload.observed_at;
    return {updated: prepared.length, paused: null};
  };
}
