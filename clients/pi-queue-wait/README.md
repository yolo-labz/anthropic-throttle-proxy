# pi-queue-wait

A Pi extension that keeps a **stamped queue-timeout rejection** from a local
[anthropic-throttle-proxy](../../README.md) ZAI or MiMo lane pending and retries
it after the advised delay, instead of losing the turn to a transient admission
failure (specs 227/243).

## What happens without it

When the proxy's fair queue is saturated, it fails a request fast with:

- HTTP `503`
- `x-anthropic-throttle-proxy: 1` (proxy provenance)
- `x-anthropic-throttle-queue-timeout: 1` (this proxy generated the queue timeout itself)
- body exactly: `proxy queue wait exceeded; slots saturated — retrying will re-enter the fair queue\n`
- `Retry-After` set to the proxy's drain estimate (default-configured bounds:
  floor 5 s, cap `THROTTLE_QUEUE_RETRY_AFTER_MAX_S`, default 300 — a knob, not
  an immutable universal cap)

The native provider path surfaces this as an assistant error and the turn dies.
The proxy intends the clean 503 to be retried; this extension performs that
retry, transparently.

## What it does

- Intercepts **only** POSTs on these provider-bound loopback HTTP tuples:

  | Provider | Models | Port | Exact path |
  |---|---|---|---|
  | `zai` | `glm-5.3-flash`, `glm-5.3` | `8766` | `/api/coding/paas/v4/chat/completions` |
  | `mimo-desktop` | configured `mimo-*` models using `openai-completions` | `8773` | `/v1/chat/completions` |

  MiMo never inherits ZAI's port/path or vice versa; no model catalog is added.
  Other MiMo providers, direct upstreams and legacy bridge ports pass through.
- Treats a response as a queue rejection only when **all** hold: status 503,
  both stamps exactly `1`, no redirect (final URL equals the request URL),
  body byte-equal to the sentence above plus its trailing newline, and the
  native error event carries empty content with **every** usage and cost field
  zero, both terminal reasons are exactly `error`, and no earlier event of any type was emitted.
- Waits `Retry-After` plus strictly positive jitter (1–1000 ms), then
  re-dispatches **the same model request** — same model, context, options.
  Missing/unparsable/non-positive `Retry-After` falls back to 15 s.
- Every other response or error — auth/quota failures, a raw 503 without the
  stamps, foreign origins or redirects, partial streams with any prior event,
  any non-zero usage/cost — passes through the native path unchanged.

## What it never does

- Never touches the proxy, its semaphore, or its queue.
- Never retries after real output: no retry once any stream event was emitted,
  after an abort, or when usage/cost is non-zero.
- Never logs bearer tokens or request bodies.
- Never retries a non-queue error (429s, quota, overflow keep their native
  semantics, including the native SDK's own pushback handling and the caller's
  `maxRetries`, which are preserved untouched). For a fully proven queue rejection
  only, a response-header overlay (`x-should-retry: false`) prevents native
  retries from bypassing the outer wait budget. The original headers stay untouched.
- No toggle commands (`queue-wait-off` / `queue-wait-on` do not exist):
  disabling is removing/reloading this extension only. Unregistering a provider
  at runtime could erase another extension's merged overlay.

## Source-only delivery status

The [original DENY](../../specs/227-pi-queue-wait/transport-review.md) is preserved.
Main already contains the subsequent native retry accounting, strict terminal
semantics, clock/abort handling and zero-usage fixes from PR #228. Spec 243 reuses
that code; it does not reopen the frozen worker candidate.

The [MiMo acceptance evidence](../../specs/243-mimo-pi-queue-wait/evidence.md)
records RED→GREEN on **actual Pi 0.85.1**, including 210–241 s advice and native
`maxRetries > 0`. Long waits use an injected sleep; cancellation also exercises
the real timer. Tests use synthetic auth and an ephemeral loopback HTTP server,
never the live proxy. No installation, reload, restart or live recovery claim is
part of this source delivery.

Run the client tests on the desktop or the Pi mount with the installed runtime.

```sh
node --test --test-concurrency=1 clients/pi-queue-wait/*.test.mjs clients/openai-token-admission/*.test.mjs
```

For the release check, supply both native Pi package directories. The script checks
the agent and adapter versions and runs the same tests against each one. HTTP
fixtures stay on loopback. A real Pi agent executes a counter tool across queue
waits before and after the tool call.

```sh
scripts/check-pi-replay /path/to/0.85.1/pi-coding-agent ~/.local/share/pi-fleet/current
```

The historical adapter can serialize foreign thinking as assistant text and only
calls `onResponse` for successful requests. Pi 1.7.0 drops the foreign block on
this fixture and also calls `onResponse` for the queue rejection. Both versions
must preserve the tool schema, paired call and result, and original request on
retry. Set `PI_CODING_AGENT_ROOT` to select a package directory for a single run.

## Install (separate operator-authorized activation only)

Copy this directory into your Pi extensions directory:

```sh
mkdir -p ~/.pi/agent/extensions
cp -r clients/pi-queue-wait ~/.pi/agent/extensions/pi-queue-wait
```

No build step, no new runtime dependency: `index.ts` is loaded by Pi's jiti
loader and imports the sibling plain-ESM `queue-wait.mjs`. The native adapter
is imported from `@earendil-works/pi-ai/compat`, the loader-safe public entry
that re-exports the OpenAI-completions factory.

Registration uses only `{ api: "openai-completions", streamSimple }` — no
models/baseUrl/apiKey/headers. ZAI keeps its existing load-time overlay. MiMo is
overlaid at `session_start` **only if `mimo-desktop` is already configured**;
absent configuration creates no empty provider/auth entry. Both providers retain
their configured auth, endpoints, models and caller options. Adding MiMo
configuration after session start requires a separately authorized extension reload.

## Knobs

Default admission waiting is **pending until admitted or cancelled**, not a
30-minute/32-retry deadline (spec 287 supersedes those original defaults).
This covers only the proven pre-stream queue rejection above, never quota/auth
errors or partial streams. It preserves a live request, not a durable job across
process restarts. Retry-After pacing and the wait status remain visible.

Optional finite ceilings live in `QUEUE_WAIT_DEFAULTS` (`queue-wait.mjs`) and can
be selected through `createQueueWaitStream(deps)` (dependency injection only —
there is no config/env surface in v1):

| Dep | Default | Meaning |
|---|---|---|
| `maxWaitMs` | `Infinity` | No default cumulative sleep limit. An explicit positive finite value bounds sleeps only, never a started stream; exceeding it emits a synthetic error. |
| `maxRejections` | `Infinity` | No default retry-count limit. With an explicit positive finite value, the `(maxRejections + 1)`-th queue rejection emits the synthetic give-up error. |
| `fallbackRetryAfterMs` | `15_000` | Wait used when `Retry-After` is missing, unparsable, or ≤ 0 (conservative, non-hot). |
| `jitterMaxMs` | `1_000` | Strictly positive jitter bound added to every wait. |
| `allowedBaseUrls` | *(unset)* | **DI-only test seam.** Exact `http://` loopback base URLs whose origin is additionally eligible. Never set it in production wiring; omission keeps each provider's strict port/path. |
| `onWait(info \| null)` | no-op | Counters-only wait signal: `{ attempt, delayMs, retryAfterMs, fallback, waitedMs }`, `null` clears. |

Non-finite numeric Retry-After values use the conservative fallback. Finite
advice above Node's timer ceiling is slept in cancellable chunks rather than
overflowing into a 1 ms hot retry loop.

Explicit finite-ceiling exhaustion/abort surface as ordinary assistant errors whose text is explicit
and contains no generic retry triggers (`503`, `rate limit`), so nothing above
the model layer re-enters a hot loop:

- `queue-wait: admission wait budget exhausted after N queue rejections and X ms of waiting; the model was never streamed`
- `queue-wait: gave up after N queue rejections (limit M); the model was never streamed`

## Safety envelope

- The production request-URL gate requires `http:`, a canonical loopback host
  (`127.0.0.1`, `::1`, `localhost`), the provider's exact port/path above, no
  credentials/query/fragment, and the same final response URL. Redirects cannot
  lend provenance. The DI-only seam may allow other explicit loopback test origins.
- The sleep happens only after the native attempt has fully ended, so native
  per-attempt HTTP timeouts are done before waiting; the parent AbortSignal
  stays live through the sleep and aborting emits no retry.
- Concurrent requests are fully isolated (all state is per-call closure).
- If the operator's lane is not the expected URL, the extension silently
  passes everything through — the safe default.

## Relation to the proxy

The extension recognizes exactly the queue-timeout response documented in
`src/anthropic_throttle_proxy/` (`MARKER_HEADER`, `QUEUE_TIMEOUT_HEADER`,
`QUEUE_TIMEOUT_RETRY_AFTER_S` floor, `THROTTLE_QUEUE_RETRY_AFTER_MAX_S` cap —
a default-configured bound, tunable). It does not weaken any proxy-side
enforcement: the retry re-enters the fair queue like any other arrival.
