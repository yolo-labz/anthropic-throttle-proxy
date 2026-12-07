// Auth and source admission belong to the /ui handler, not this client.
const INTERVAL = 10_000;
const TIMEOUT = 8_000;
const MAX_BACKOFF = 120_000;
const MAX_BYTES = 2 * 1024 * 1024;
const MAX_ROWS = 512;
const RING_SLOTS = 360;
const MODE = 'data-observatory-live-mode';
const ENDPOINT = 'data-observatory-live-endpoint';
const STATUS = '[data-observatory-live-status]';
const STATE = 'data-observatory-live-state';
const SECTION = 'data-observatory-live-section';
const KEY = 'data-observatory-live-key';
const FIELD = 'data-observatory-live-field';
const RESET = 'data-observatory-reset-at';
const ROW = '[' + SECTION + '][' + KEY + ']';
const MEASURES = ['gauges', 'cache', 'rates', 'health'];
const COMMON_FIELDS = ['label', 'unit', 'status', 'reason', 'observed_at'];
const SUB_VALUES = ['used', 'limit', 'remaining', 'used_percent'];
const SUB_DISPLAY_FIELDS = [...SUB_VALUES, 'reset_at'];
const STATES = new Set(['measured', 'unknown', 'stale', 'error', 'unavailable', 'held']);
const KINDS = new Set(['gauge', 'counter', 'rate', 'ratio', 'duration', 'count']);
const DECIMAL = /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$/;
const active = new WeakMap();
// Live controls stay focused after activation; they are not an inspected value.
export const LIVE_CONTROLS = '[data-observatory-resume-live],[data-observatory-pause-live]';
export const inspecting = (root, doc) => root.contains(doc.activeElement) &&
  !doc.activeElement.matches?.(LIVE_CONTROLS);
// Operator-zone labels. The canonical epoch stays in the payload and in a
// <time datetime>; the visible label is the reader's own zone with an explicit
// date, so a reset that crosses midnight cannot be read as "today" and an
// unlabelled UTC string cannot be read as local time (project audit,
// 05/12/2026).
export const operatorZone = () => {
  try { return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC'; }
  catch { return 'UTC'; }
};
export const canonicalTime = value => epoch(value) ? new Date(value * 1000).toISOString() : null;
export function formatOperatorTime(value, zone = operatorZone()) {
  if (!epoch(value)) return 'Unavailable';
  return new Intl.DateTimeFormat('en-GB', {
    timeZone: zone, year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
    timeZoneName: 'short',
  }).format(new Date(value * 1000));
}
const noop = () => undefined;
const object = value => value !== null && typeof value === 'object' && !Array.isArray(value);
const nonempty = value => typeof value === 'string' && value.trim() !== '';
const epoch = value => Number.isFinite(value) && Math.abs(value) <= 8.64e12;
const nullableEpoch = value => value === null || epoch(value);
const nullableText = value => value === null || typeof value === 'string';
const quantity = value => value === null || (typeof value === 'string' && DECIMAL.test(value));
const retainsValue = row => row.status === 'measured' || row.status === 'stale';
const validState = row => STATES.has(row.status) &&
  (row.status === 'measured' ? nullableText(row.reason) : nonempty(row.reason));
const exactValue = (row, value) => quantity(value) && (value === null || retainsValue(row));
const bounded = rows => Array.isArray(rows) && rows.length <= MAX_ROWS;
const frozen = url => url.searchParams.has('as_of') || url.searchParams.getAll('mode').includes('frozen');

function endpointFor(value, page) {
  if (!nonempty(value)) return null;
  try {
    const url = new URL(value, page);
    if (!['http:', 'https:'].includes(url.protocol) || url.origin !== page.origin ||
        !url.pathname.startsWith('/ui/') || url.username || url.password || /[?#]/.test(url.href)) {
      return null;
    }
    return url;
  } catch {
    return null;
  }
}

function keyed(rows, valid) {
  if (!bounded(rows)) throw new Error('Invalid live section');
  const index = new Map();
  for (const row of rows) {
    if (!object(row) || !nonempty(row.key) || index.has(row.key) || !nonempty(row.label) ||
        !nonempty(row.unit) || !nonempty(row.source_key) || !object(row.scope) || !valid(row)) {
      throw new Error('Invalid live row');
    }
    index.set(row.key, row);
  }
  return index;
}

function validate(payload) {
  if (!object(payload) || payload.version !== 'observatory-live-v1' ||
      !epoch(payload.observed_at) || !nonempty(payload.source_key) || !nullableText(payload.generation) ||
      !bounded(payload.latency) || !payload.latency.every(object) || !object(payload.freshness)) {
    throw new Error('Invalid live envelope');
  }
  const observation = row => validState(row) && nullableEpoch(row.observed_at);
  const indices = new Map(MEASURES.map(name => [name, keyed(payload[name], row =>
    observation(row) && exactValue(row, row.value) && KINDS.has(row.kind))]));
  indices.set('subscriptions', keyed(payload.subscriptions, row => observation(row) &&
    SUB_VALUES.every(field => exactValue(row, row[field])) && nullableEpoch(row.reset_at) &&
    (row.reset_at === null || retainsValue(row))));
  keyed(payload.history, row => Array.isArray(row.points) && row.points.length <= RING_SLOTS &&
    row.points.every((point, i) => object(point) && epoch(point.ts) && validState(point) &&
      exactValue(point, point.value) && (!i || row.points[i - 1].ts < point.ts)));
  // N14 and the source owners validate any typed latency/freshness extensions.
  const stale = Object.values(payload.freshness).some(value => value === 'stale' || value?.status === 'stale') ||
    Array.from(indices.values()).some(index => Array.from(index.values()).some(row => row.status === 'stale'));
  return {indices, stale};
}

async function readSnapshot(response) {
  const media = response.headers.get('Content-Type');
  if (!response.body || !/^application\/json(?:\s*;|$)/i.test(media ?? '') ||
      Number(response.headers.get('Content-Length')) > MAX_BYTES) {
    throw new Error('Invalid live response');
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder('utf-8', {fatal: true});
  let size = 0;
  let text = '';
  try {
    for (;;) {
      const {done, value} = await reader.read();
      if (done) return JSON.parse(text + decoder.decode());
      size += value.byteLength;
      if (size > MAX_BYTES) throw new Error('Live response too large');
      text += decoder.decode(value, {stream: true});
    }
  } finally {
    reader.releaseLock();
  }
}

function setText(node, value) {
  // Keep keyboard targets, row order, and existing descendants intact.
  if (node.childElementCount === 0 && node.textContent !== value) node.textContent = value;
}

function updateRows(root, indices) {
  for (const card of root.querySelectorAll(ROW)) {
    const name = card.getAttribute(SECTION);
    const subscription = name === 'subscriptions';
    if (!subscription && !MEASURES.includes(name)) continue;
    const row = indices.get(name)?.get(card.getAttribute(KEY));
    card.setAttribute(STATE, row?.status ?? 'unavailable');
    const fields = [...COMMON_FIELDS, ...(subscription ? SUB_DISPLAY_FIELDS : ['value'])];
    for (const slot of card.querySelectorAll('[' + FIELD + ']')) {
      const field = slot.getAttribute(FIELD);
      if (!fields.includes(field) || slot.closest(ROW) !== card) continue;
      if (!row && ['label', 'unit'].includes(field)) continue;
      const value = row?.[field];
      const stamped = ['observed_at', 'reset_at'].includes(field);
      const canonical = stamped ? canonicalTime(value) : null;
      const text = canonical ? formatOperatorTime(value) :
        value ?? (field === 'reason' ? '' : field === 'status' ? 'unavailable' : 'Unavailable');
      setText(slot, text);
      if (slot.localName === 'time' && stamped) {
        if (canonical) slot.setAttribute('datetime', canonical);
        else slot.removeAttribute('datetime');
      }
    }
    for (const meter of card.querySelectorAll('[data-observatory-live-meter]')) {
      if (meter.closest(ROW) !== card) continue;
      const percent = row?.unit === 'percent' && row.status === 'measured' && row.value !== null ?
        Number(row.value) : NaN;
      const valid = Number.isFinite(percent) && percent >= 0 && percent <= 100;
      meter.hidden = !valid;
      if (valid) {
        meter.setAttribute('value', row.value);
        meter.setAttribute('aria-valuetext', row.value + '%');
      } else {
        meter.removeAttribute('value');
        meter.removeAttribute('aria-valuetext');
      }
    }
    if (subscription) {
      for (const slot of card.querySelectorAll('[' + RESET + ']')) {
        if (slot.closest(ROW) === card) slot.setAttribute(RESET, row?.reset_at ?? '');
      }
    }
  }
}

function countdowns(root, now) {
  let pending = false;
  for (const slot of root.querySelectorAll('[' + RESET + ']')) {
    const raw = slot.getAttribute(RESET);
    const reset = raw !== '' && DECIMAL.test(raw) ? Number(raw) : NaN;
    if (!epoch(reset)) {
      setText(slot, 'Reset time unavailable');
      continue;
    }
    const state = slot.closest?.(ROW)?.getAttribute(STATE) ?? slot.getAttribute(STATE);
    if (state && state !== 'measured') {
      setText(slot, 'Retained reset; observation is ' + state);
      continue;
    }
    const seconds = Math.ceil(reset - now);
    if (seconds <= 0) {
      setText(slot, 'Reset time reached; awaiting observation');
      continue;
    }
    const parts = [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60];
    setText(slot, parts.map(part => String(part).padStart(2, '0')).join(':'));
    pending = true;
  }
  return pending;
}

/** Apply one validated snapshot's bound leaves without polling or scheduling.
 *  Managed renderers call this inside their own pause-checked projection.
 */
export function applyObservatoryLiveRows(root, payload) {
  updateRows(root, validate(payload).indices);
}

/** Deliver the newest queued snapshot when the existing client permits updates.
 *  This never starts a request or creates a second client. False means no delivery.
 */
export function announceObservatoryLive(root) {
  active.get(root)?.announce();
}

export function flushObservatoryLive(root) {
  return active.get(root)?.flush() ?? false;
}

/** Start one poller per live SSR root. Return an idempotent unmount function.
 *  Standalone mode applies bound leaves itself. A managed renderer instead calls
 *  applyObservatoryLiveRows inside its atomic projection. canUpdate gates delivery
 *  and countdown mutation; focus also defers delivery. No renderer may fetch.
 */
export function startObservatoryLive(options = {}) {
  const {root, endpoint} = options;
  const doc = root?.ownerDocument;
  const win = doc?.defaultView;
  if (!win || !root.isConnected || root.getAttribute(MODE) !== 'live') return noop;
  const page = new URL(win.location.href);
  const url = endpointFor(endpoint, page);
  if (!url || frozen(page)) return noop;
  const running = active.get(root);
  if (running) {
    running.setRenderer(options);
    return running.stop;
  }

  let onSnapshot = options.onSnapshot;
  let managedValueUpdates = options.managedValueUpdates === true;
  let canUpdate = options.canUpdate;
  let describePause = options.describePause;
  let stopped = false, suspended = false, inFlight, pollTimer, clockTimer, deadline, pending;
  let settleTimer;
  let serverEpoch, serverReceivedAt;
  let nextAt = 0, backoff = INTERVAL;
  let connection = 'connecting';
  let message = 'Connecting to the live feed.';
  const allowed = () => !stopped && root.isConnected && root.getAttribute(MODE) === 'live' &&
    !frozen(new URL(win.location.href));
  const visible = () => !suspended && doc.visibilityState === 'visible';
  const mono = () => win.performance.now();
  const now = () => serverEpoch === undefined ? win.Date.now() / 1000 :
    serverEpoch + (mono() - serverReceivedAt) / 1000;
  const mayUpdate = () => {
    try { return typeof canUpdate !== 'function' || canUpdate() === true; }
    catch { return false; }
  };

  function showState(state, text) {
    if (root.getAttribute(STATE) !== state) root.setAttribute(STATE, state);
    let held = null;
    if (state === 'connected' || state === 'stale') {
      try { held = typeof describePause === 'function' ? describePause() : null; }
      catch { held = null; }
    }
    // setText writes only on change, so a steady pause is announced once.
    const shown = held ? text + ' ' + held : text;
    for (const status of root.querySelectorAll(STATUS)) setText(status, shown);
  }
  const announce = () => { if (allowed() && visible()) showState(connection, message); };

  function flushGraph() {
    if (!allowed() || !visible() || !mayUpdate() || inspecting(root, doc)) return false;
    const snapshot = pending;
    if (snapshot) {
      pending = undefined;
      onSnapshot(snapshot);
    }
    clock();
    return Boolean(snapshot);
  }
  // Browsers report <body> as active during focusout and run microtasks before focusin.
  // Judge the hold (announcement and delivery) only after focus settles: on focusin, or
  // in the next task when focus left for nowhere. A move inside the panel keeps the hold.
  const settle = () => { announce(); flushGraph(); };
  const focusout = () => {
    win.clearTimeout(settleTimer);
    settleTimer = win.setTimeout(settle, 0);
  };
  const focusin = () => {
    win.clearTimeout(settleTimer);
    queueMicrotask(settle);
  };

  function clock() {
    win.clearTimeout(clockTimer);
    if (allowed() && visible() && mayUpdate() && countdowns(root, now())) clockTimer = win.setTimeout(clock, 1000);
  }

  function schedule() {
    win.clearTimeout(pollTimer);
    if (!allowed()) return stop();
    if (visible() && !inFlight) pollTimer = win.setTimeout(poll, Math.max(0, nextAt - mono()));
  }

  async function poll() {
    if (!allowed()) return stop();
    if (!visible() || inFlight) return;
    nextAt = mono() + INTERVAL;
    const controller = new AbortController();
    inFlight = controller;
    let expired = false;
    deadline = win.setTimeout(() => { expired = true; controller.abort(); }, TIMEOUT);
    const current = () => allowed() && visible() && !controller.signal.aborted;
    try {
      const response = await win.fetch(url.href, {
        method: 'GET', credentials: 'same-origin', mode: 'same-origin', redirect: 'manual',
        cache: 'no-store', headers: {Accept: 'application/json'}, signal: controller.signal,
      });
      if (!current()) return;
      // The auth guard may return a sign-in redirect instead of 401. Never follow it.
      if (response.type === 'opaqueredirect' || response.status === 401 || response.status === 403 ||
          (response.status >= 300 && response.status < 400)) {
        if (!managedValueUpdates) {
          updateRows(root, new Map());
          for (const slot of root.querySelectorAll('[' + RESET + ']')) slot.setAttribute(RESET, '');
          countdowns(root, now());
        }
        showState('disconnected', 'Live feed access ended. Reload after signing in.');
        return stop();
      }
      if (!response.ok) throw new Error('Live request failed');
      const payload = await readSnapshot(response);
      if (!current()) return;
      const {indices, stale} = validate(payload);
      if (!managedValueUpdates && mayUpdate()) updateRows(root, indices);
      // The supplied snapshot clock plus monotonic elapsed time. Re-reading the
      // same cached observation cannot restart its countdown.
      serverEpoch = serverEpoch === undefined ? payload.observed_at : Math.max(now(), payload.observed_at);
      serverReceivedAt = mono();
      backoff = INTERVAL;
      connection = stale ? 'stale' : 'connected';
      message = stale ? 'Live feed connected. Some source data is stale.' : 'Live feed connected.';
      showState(connection, message);
      if (!managedValueUpdates) clock();
      if (typeof onSnapshot === 'function') pending = payload;
    } catch {
      if (allowed() && visible() && (!controller.signal.aborted || expired)) {
        pending = undefined;
        backoff = Math.min(MAX_BACKOFF, backoff * 2);
        nextAt = mono() + backoff;
        connection = 'disconnected';
        message = 'Live feed disconnected. Any retained values may be stale.';
        showState(connection, message);
      }
    } finally {
      win.clearTimeout(deadline);
      controller.abort(); // Cancel unread or rejected bodies, not another request.
      inFlight = undefined;
      if (stopped) active.delete(root);
      else schedule();
    }
    // Rendering is not a transport failure and cannot affect retry timing.
    if (pending) queueMicrotask(flushGraph);
  }

  function visibility() {
    if (!allowed()) return stop();
    if (!visible()) {
      pending = undefined;
      win.clearTimeout(pollTimer);
      win.clearTimeout(clockTimer);
      win.clearTimeout(deadline);
      inFlight?.abort();
      showState('paused', 'Live updates paused. Displayed values may be stale.');
      return;
    }
    showState(connection, message);
    clock();
    schedule();
  }

  const hidePage = () => { suspended = true; visibility(); };
  const showPage = () => { suspended = false; visibility(); };
  function stop() {
    if (stopped) return;
    stopped = true;
    pending = undefined;
    win.clearTimeout(pollTimer);
    win.clearTimeout(clockTimer);
    win.clearTimeout(deadline);
    win.clearTimeout(settleTimer);
    inFlight?.abort();
    doc.removeEventListener('visibilitychange', visibility);
    win.removeEventListener('pagehide', hidePage);
    win.removeEventListener('pageshow', showPage);
    win.removeEventListener('popstate', visibility);
    doc.removeEventListener('focusout', focusout);
    doc.removeEventListener('focusin', focusin);
    if (!inFlight) active.delete(root);
  }

  active.set(root, {stop, announce, flush: flushGraph, setRenderer: next => {
    if (typeof next.onSnapshot === 'function') onSnapshot = next.onSnapshot;
    if (Object.hasOwn(next, 'managedValueUpdates')) managedValueUpdates = next.managedValueUpdates === true;
    if (Object.hasOwn(next, 'canUpdate')) canUpdate = next.canUpdate;
    if (Object.hasOwn(next, 'describePause')) describePause = next.describePause;
    clock();
    if (pending) queueMicrotask(flushGraph);
  }});
  doc.addEventListener('visibilitychange', visibility);
  win.addEventListener('pagehide', hidePage);
  win.addEventListener('pageshow', showPage);
  win.addEventListener('popstate', visibility);
  doc.addEventListener('focusout', focusout);
  doc.addEventListener('focusin', focusin);
  visibility();
  return stop;
}

if (typeof document !== 'undefined') {
  for (const root of document.querySelectorAll('[' + MODE + '="live"][' + ENDPOINT + ']')) {
    startObservatoryLive({root, endpoint: root.getAttribute(ENDPOINT)});
  }
}
