<img src="https://raw.githubusercontent.com/yolo-labz/.github/96969d2591eae5b32c6f6e67a0812f2bca3085bd/profile/assets/brand/repo-headers/anthropic-throttle-proxy.png" alt="anthropic-throttle-proxy: Pace Anthropic API traffic across clients with per-bearer queues and a live dashboard." width="100%">

<p align="center">
  <img src="assets/brand/lockup.svg" alt="Throttler, fleet-wide pacing and admission" width="460">
</p>

# Throttler

> Pace Anthropic API traffic across clients with per-bearer queues and a live dashboard.
>
> Configure queue mode: the documented default is **off**. Concurrency and quota feedback are not a universal monetary budget cap, extra subscription capacity, or a promise of no 429s; provider-specific routes need their own configuration.

Self-hosted gateway and ingress for fleet-wide pacing, request admission and subscription capacity. Configurable upstream lanes support the existing Anthropic Messages, OpenAI-compatible Chat Completions and Responses adapters; provider-specific protocols and account metadata remain explicit.

Born out of [anthropics/claude-code#53915](https://github.com/anthropics/claude-code/issues/53915): Anthropic's per-account concurrent-stream cap does not scale with the Max tier, so running 15+ parallel Claude TUIs through a single OAuth bearer produces a retry storm at the HTTP layer. This proxy puts the cap **once**, fairly, in a place you control.

## Features

- **aiohttp gateway and ingress**: `throttler-gateway` runs a configurable upstream lane; `throttler-ingress` selects among existing lanes. The default gateway remains compatible with `ANTHROPIC_BASE_URL` and `https://api.anthropic.com`.
- **Subscription-only request contract**: callers of the unified `:8760` ingress can require a positively attested subscription lane per request; direct/pay-go, malformed requirements, and unknown routes fail closed (403 policy refusal) rather than receiving spill traffic, and constrained 2xx responses carry an ingress-authored `credential-mode: subscription` receipt.
- **Two roles, same binary**: `local` (per-device passthrough, optional central fanout) and `central` (fleet-wide single semaphore).
- **Fair per-bearer concurrency**: round-robin across distinct client TCPs so no Claude TUI starves the others.
- **AIMD live ceiling**: shrinks the per-bearer cap on rate pushback (`429/503`, CUBIC-style ×0.7), ramps back on consecutive 2xx successes. `529` (upstream overloaded) is counted separately and does **not** shrink the cap, it's Anthropic's capacity, not your usage.
- **Header-aware pacing**: captures `anthropic-ratelimit-*` headroom + honors `Retry-After` (uncapped) per bearer, surfaced on `/__throttle/health`, `/metrics`, and the dashboard.
- **Z.ai Coding Plan quota gates**: parses z.ai JSON error bodies (`1308`/`1316`/`1317`) into local Retry-After windows because z.ai does not send a `Retry-After` header for plan exhaustion. Concurrency pushback (`1302`) still drives AIMD shrink.
- **OAuth utilization awareness**: Claude Code Max/Pro tokens are gated by 5h-rolling + 7d-weekly windows, reported as `anthropic-ratelimit-unified-*` *utilization* (not remaining counts). The proxy surfaces utilization, **auto-pauses a bearer until reset when a window is already `rejected`** (preempting the 429 + connection-reset storm), and, opt-in via `THROTTLE_UTILIZATION_TARGET`, proactively eases off as you approach the cap.
- **Burst pacing**: optional minimum gap between dispatches to upstream so 15 simultaneous requests get spaced over the millisecond budget instead of hitting Anthropic at the same instant.
- **Dashboard**: `/ui` answers one question on one screen: which subscription lanes can work, until when, and when the others come back, on one shared 7-day axis. `/ui/tokens` has the usage tables, `/ui/gateway` the gateway's own traffic, routing and settings. Server-rendered HTMX; a hidden tab does not poll.
- **Prometheus `/metrics`**: bring your own Grafana.
- **Dokku-deploy-ready**: Dockerfile + Procfile + app.json + healthcheck endpoints.

## Quick start (local)

```sh
git clone https://github.com/yolo-labz/anthropic-throttle-proxy.git
cd anthropic-throttle-proxy
uv sync
uv run throttler-gateway
# proxy listening on http://127.0.0.1:8765
# dashboard at http://127.0.0.1:8765/ui
```

Point your clients at it:

```sh
export ANTHROPIC_BASE_URL=http://127.0.0.1:8765
claude       # an Anthropic-protocol client
```

## Development on NixOS

Enter the pinned development shell before installing or running the Python tools:

```sh
nix develop
uv sync --locked
uv run --locked python -c "import duckdb"
uv run --locked pytest
```

The shell supplies Python 3.14, uv, Node.js 22, and the C++ runtime required by
the locked DuckDB wheel. Node provides built-in SQLite and TypeScript stripping
for the OpenAI token-admission tests. Python downloads are disabled in this
shell so uv uses its Nix interpreter. Python dependencies remain governed by
`uv.lock`. The development shell does not start the gateway or change a running
service.

## Canonical commands and compatibility

The Python distribution is `throttler-gateway`; its import package is
`throttler_gateway`. `uv run throttler-gateway` (or `python -m throttler_gateway`)
starts the gateway. `uv run throttler-ingress` (or
`python -m throttler_gateway.ingress`) starts the separate ingress on its existing
configured port, using the existing lane configuration and routing policy.

The distribution also ships `anthropic-throttle-proxy`,
`anthropic-throttle-ingress` and the `anthropic_throttle_proxy` implementation
package for existing clients/services. These entry points share the same runtime;
no routing, provider enrollment or setting changes follow from the product name.
Replace the old distribution instead of co-installing it, since both own the
compatibility package. Nix integration, pin and live service migration are separate.

Existing `THROTTLE_*` / `INGRESS_*` / `CLAUDE_API_THROTTLE_MAX` configuration,
`x-anthropic-throttle-*` wire contracts, metrics, root-probe bodies and state
paths remain compatible. The repository, published image coordinates and existing
Dokku app/domain names retain their actual external names until migrated explicitly.

## Dashboard presentation (YAML)

Copy [`docs/fleet-ui.example.yaml`](docs/fleet-ui.example.yaml) to
`~/.local/state/anthropic-throttle-proxy/fleet-ui.yaml`, or set
`FLEET_UI_CONFIG=/path/to/fleet-ui.yaml`. No file is required by default.

The `subscriptions` list controls labels, emoji, plan text and display order.
Each entry requires unique `id`, `label`, and `family` strings. Match a live
source with `lane: codex:c` (also accepts `lane:codex:c`), `bearer: "hash"`,
`identity: account@example.test`, or the live row's `id`. All optional fields
are strings; `defaults.emoji_by_family` is a string-to-string mapping.
The first declaration matching a live row wins; unconfigured live rows remain.
Labels do not replace observed account identities or meter readings.

Edits reload automatically. Invalid/unreadable files retain the last valid
configuration and display an alert on every refresh, even with no rows.
Replace with `subscriptions: []` to clear customization. The file is limited
to 32,768 characters. A missing source displays **no reading**, not 0% usage.

The dashboard separates unmatched catalogue entries from active capacity.
Codex enrollment comes from the existing Nix-generated
`$XDG_CONFIG_HOME/subscription-lanes.json` (default `~/.config/`), or
`THROTTLE_LANE_REGISTRY_FILE`. Only schema-1 Codex meter membership is read;
this does not read credentials, verify authentication or enable a provider.
An enrolled source with no reading remains unknown. An unenrolled source is
marked **not enrolled**, retains any historical meter readings, and is excluded
from active capacity counts and destination capacity chips. A missing or invalid
registry leaves enrollment unknown. Other providers keep their independent
report contracts; absence from this native registry does not disable them.

The headline names its local proxy or selected workload scope. Local credential
refusal remains CRIT even when another provider reports quota headroom; the
headline does not assert fleet-wide exhaustion. The local report timestamp is
separate from independently sampled sources.

**This config does not add accounts to credential election, enable providers,
or generate telemetry.** A `codex:c` row needs a lane probe that actually
measures that account; YAML alone cannot complete that integration.

### Workload and accepted outcomes

On `/ui`, **Compare workload** takes an integer `workload_percent` from 50 to
200 (default 200). The comparison scales only future demand at a fixed work
mix. It uses the Observatory's admitted 7-day meter history for one stable
account, not a provider filter or fleet total. Times start at the last
observation. The range reflects observed burn rates, not statistical confidence.
`THROTTLE_QUOTA_HISTORY=off` leaves the forecast unavailable.

**Accepted outcomes** is opt-in. Set `THROTTLE_VDO_SNAPSHOT_PATH` to an
approved local VDO overview, e.g. `~/.local/share/vdo-witness/current/snapshot.json`.
Only the configured regular file is read (maximum 1 MiB, off the event loop).
The top-level overview must identify the published `lake-…` generation and
include observation and publication times. The count represents distinct
independently verified objectives, not PRs, attempts or a usage ratio. The overview and its refresh
check the generation and age again on every read. Missing, expired, invalid
or rejected evidence is unavailable, never a zero or a previous good count.
Neither panel is scoped to the investigation filters or changes routing.

### Combined output throughput

The dial is exact generated output recorded at completion across **Pi turns on
this host**, summed over one trailing 60-second wall-clock window. Workload
selection scopes other panels, not this combined dial. It uses only the
installed Pi completion journal; overlapping proxy/central counters are never
added. Non-Pi clients and other hosts remain visibly **unmeasured**.

`THROTTLE_PI_USAGE_PATH` overrides `~/.local/state/pi-harness/usage.jsonl`
(`PI_USAGE_STATE_DIR` is also respected). The five-second background collector
reads a bounded 2 MiB tail off the event loop; renders are cache-only. Missing,
malformed, incomplete/warming-up or stale evidence displays unknown, not zero.
A complete measured idle minute displays zero. No journal is installed or
produced by this proxy; a central/container without it stays unknown.

## Deploy to Dokku

See [`docs/DEPLOY-DOKKU.md`](docs/DEPLOY-DOKKU.md). New-install example
using app/domain `throttler`; use the actual names for an existing deployment:

```sh
ssh dokku@your.host
dokku apps:create throttler
dokku ports:add throttler http:80:8765
dokku config:set throttler \
  CLAUDE_API_THROTTLE_MAX=3 \
  THROTTLE_QUEUE_MODE=fair \
  THROTTLE_MIN_DISPATCH_GAP_MS=50 \
  THROTTLE_MAX_HOLD_RETRY_AFTER_S=60 \
  THROTTLE_HOST=0.0.0.0 \
  THROTTLE_PORT=8765
git remote add dokku dokku@your.host:throttler
git push dokku main
```

Then point your devices at `https://throttler.your.host`.

## Config reference

| Env | Default | Description |
|---|---|---|
| `CLAUDE_API_THROTTLE_MAX` | `3` | Per-bearer concurrent ceiling. AIMD adjusts the *live* value below this. Current Opus-heavy Claude Code evidence says 4-5 can still 429. |
| `THROTTLE_QUEUE_MODE` | `off` | `off` / `observe` / `fair` / `reactive`. Use `fair` on the central tier. |
| `THROTTLE_MIN_DISPATCH_GAP_MS` | `0` | Minimum gap between upstream dispatches in ms. Smooths bursts without capping throughput. **The 20/05/2026 ask.** |
| `THROTTLE_HOST` | `127.0.0.1` | Listen address. Use `0.0.0.0` inside containers. |
| `THROTTLE_PORT` | `8765` | TCP port. |
| `THROTTLE_UPSTREAM` | `https://api.anthropic.com` | Upstream target. |
| `THROTTLE_UPSTREAM_HEALTH_TIMEOUT` | `10` | Deadline for each background DNS egress probe. Health never waits for it; a timeout remains an authoritative egress failure. |
| `THROTTLE_UPSTREAM_HEALTH_INTERVAL` | `30` | Seconds between healthy background upstream-egress probes. Failed probes retry within 5 seconds. Health serves the cached verdict and never waits for DNS. |
| `THROTTLE_CENTRAL_URL` | *(unset)* | If set, the local proxy forwards each request to this URL first; on health-check failure it falls back direct-to-upstream. |
| `THROTTLE_CENTRAL_LOCAL_MAX_CONCURRENT` | `2` | Local safety cap used only when `THROTTLE_CENTRAL_URL` is set and `THROTTLE_QUEUE_MODE=off`; prevents same-host Claude Code bursts from bypassing local admission before central/AIMD feedback arrives. |
| `THROTTLE_AIMD_MIN` | `1` | Floor of the AIMD live ceiling. Must stay ≥ 1 so traffic never fully blocks. |
| `THROTTLE_AIMD_INITIAL_CONCURRENT` | `1` | Live cap assigned to a new bearer before the proxy has evidence. AIMD grows from here after successful traffic and shrinks on pushback. |
| `THROTTLE_AIMD_BACKOFF_S` | `30` | Cooldown after a shrink before ramping back up. Applied as the pause only for a **budget** soft-throttle 429 (unified windows `allowed_warning`/`rejected` or past the warn line). |
| `THROTTLE_CONCURRENCY_COOLDOWN_S` | `2` | Pause for a **concurrency/rate** 429/503: one with no `Retry-After` whose unified budget windows are still `allowed` below the warn line. AIMD shrink already sheds the load; a short cooldown just lets inflight drain instead of collapsing the account to cap=1 for 30 s. |
| `THROTTLE_AIMD_RAMP_AFTER` | `10` | Consecutive 2xx responses required to bump the live ceiling by one. |
| `THROTTLE_AIMD_DECREASE` | `0.7` | Multiplicative-decrease factor on rate pushback. `0.5` = TCP-Reno (deep cut), `0.7` = CUBIC (gentler, stays nearer the limit). |
| `THROTTLE_RATE_PUSHBACK_RETRIES` | `1` | Buffered retry count for upstream `429`/`503`/`529` before the proxy returns the pushback response to the client. Uses `Retry-After` when present; otherwise budget pushback uses `THROTTLE_AIMD_BACKOFF_S` and concurrency/rate pushback uses `THROTTLE_CONCURRENCY_COOLDOWN_S`. |
| `THROTTLE_MAX_HOLD_RETRY_AFTER_S` | `60` | Largest upstream `Retry-After` window held inside the local request before retrying. Keeps short temporary throttles hidden from Claude Code while still fast-failing multi-hour account windows. |
| `THROTTLE_QUEUE_MAX_WAIT_S` | `30` | Longest a request may wait in the fair queue for a slot before failing fast with `503` + `Retry-After` + `x-anthropic-throttle-queue-timeout: 1`. Claude Code aborts a silent request at ~60 s; a response written after that hits a closing transport and surfaces as `InvalidHTTPResponse` (a phantom 401/login error). Answering inside the client's patience window makes the SDK retry transparently instead. The bound is END-TO-END: each tier forwards the remaining budget via `x-anthropic-throttle-wait-budget-ms` and the next tier takes `min(own knob, inherited)`, so local + central waits cannot stack past the client's patience. A local tier relays the stamped 503 verbatim: no pushback retry, no AIMD shrink: and the stamp is only trusted from marker-bearing proxy responses (a raw upstream 503 carrying it is stripped). `0` disables the bound. |
| `THROTTLE_QUEUE_DRAIN_DEFAULT_S` | `10` | Service-time estimate used by queue-DEPTH admission before a lane has completed enough requests to measure its own. Bounding the wait does not bound the depth: a queue deeper than the lane can drain at its own service rate parks a request whose estimated wait is already past the budget (measured 01/09/2026 on the `:8766` lane: `max_concurrent=2`, depth 3, 30 s budget, occupied slots completing after 113.7 s and 221.2 s). Such a request is now refused BEFORE it is parked, with the drain arithmetic in the log line and in `/__throttle/admission`. The arrival's position is its round-robin rank, not raw queue depth, so a new client is not refused for a chatty client's backlog. Enforcement requires evidence: three completions, or one slot held past this default: so a lane that has measured nothing never rejects on a guess. |
| `THROTTLE_QUEUE_RETRY_AFTER_MAX_S` | `300` | Ceiling on the `Retry-After` advertised with a queue-timeout `503`. The value is the lane's drain estimate, never the old constant `5` (which stays as the floor). A request refused BEFORE it waited is additionally floored at the budget it was refused against: a shorter hint sends a compliant client straight back into the same wall (measured as four retries and an abort); one that already SPENT that budget waiting is not, because that time is behind it and a slot may free the moment after the timeout. This ceiling is a hard cap in both cases. |
| `THROTTLE_QUEUE_ALLOW_FIRST_WAITER` | `false` | Environment-only opt-in intended for the one-slot weekly MiMo queue. Permits ONE first normal waiter when the measured drain prediction exceeds its finite positive wait budget. Admission and enqueue share the lock, so simultaneous arrivals cannot claim several first places. The original actual timeout and cancellation cleanup still apply; no extra slot or longer wait is granted. Priority and multi-slot queues retain predictive refusal. Forecasts remain unchanged; `queue-first-waiter` logs the exception and the limiter snapshot reports the option. Enable only on the weekly queue instance. |
| `THROTTLE_ZAI_QUOTA_RESET_JITTER_S` | `15` | Extra seconds added to z.ai body reset times before reopening a quota-gated bearer. Avoids all clients sharing one key resuming at the exact reset second. |
| `THROTTLE_CHAT_MAX_BODY_BYTES` | `1800000` | Z.AI coding chat-completions only. A body over this many bytes has its oldest turns dropped until it fits, because a 707k-token seat (~3 MB) was refused with `413 Failed to buffer the request body: length limit exceeded` and that ceiling is not published: `/models` reports only the id and `owned_by`, the model's documentation advertises 1M tokens, a filed issue has the official API reporting 200K, and our own request died at 707k. The default sits deliberately **below** the plausible gate band: that 413 text is Bun's own body-buffering error (reported elsewhere at ~2.1 to 2.4 MB bodies) and axum's `DefaultBodyLimit` defaults to 2 MB: because a body fitted to just under a *wrong* ceiling still dies while one fitted a little too far succeeds. The system prompt is an anchor and is never dropped, the last `THROTTLE_CHAT_KEEP_TAIL` turns stay intact, and the cut never lands between an assistant tool call and the answer to it (an orphaned `role:"tool"` turn is an invalid transcript, so the proxy would be causing the refusal it prevents). Sizing costs one small serialization per turn, not a whole-body dump per probe: a 3 MB body would otherwise burn ~10 full dumps on the event loop. If even that cannot fit, the ORIGINAL body is forwarded unchanged: a lane that refuses a big body should refuse it, not receive something mangled. Both outcomes are counted (`anthropic_chat_body_fitted_total`, `anthropic_chat_body_unfittable_total`) and logged, so a fitted counter reading green can never hide a 413 still happening. Note the trade: a session past this budget is re-trimmed every turn with a shifting prefix, so its prompt cache stops being reusable: working-but-clipped beats broken, and the log's `normalized=`/`final=`/`turns_dropped=` fields are what will let the real ceiling be measured out of fleet data rather than guessed. `0` disables the trim. |
| `THROTTLE_CHAT_KEEP_TAIL` | `6` | Trailing turns the chat budget trim never drops: the model must still see the live turn and the exchange before it, or it resumes with no idea what it was doing. Minimum 2. |
| `THROTTLE_UTILIZATION_TARGET` | `0` | OAuth only. When `>0` (e.g. `0.9`), proactively shrinks the ceiling once the binding 5h/7d window utilization crosses this: eases off *before* hitting "rejected". `0` = surface utilization only. |
| `THROTTLE_PRIORITY_RESERVE_SLOTS` | `0` | Dedicated dispatch pool for short/latency-sensitive calls (Stop-hook evaluators: small `max_tokens`, no tools, small body), independent of the main AIMD pool so they never queue-starve behind long generations. Total upstream concurrency ≤ live cap + this. Default `0` keeps storm traffic inside the live account cap; raise only with fresh evidence that evaluator latency is the binding problem. |
| `THROTTLE_PRIORITY_MAX_TOKENS` | `8192` | A request classifies as priority only when its body parses with `0 < max_tokens ≤` this and no `tools`. |
| `THROTTLE_PRIORITY_MAX_BODY_BYTES` | `262144` | Priority also requires the request body ≤ this (256 KiB default): `max_tokens` caps only the output, so a giant no-tools prompt must not jump the queue. |
| `THROTTLE_ACCOUNT_CRED_PATHS` | *(unset)* | Local-only account map, `LABEL:/path/to/.credentials.json,...`, used by `/ui` to label bearer hashes and by account routing when enabled. |
| `THROTTLE_ACCOUNT_ROUTING` | `off` | `off` / `least_loaded` / `budget_paced`. With `least_loaded`, a local proxy reads `THROTTLE_ACCOUNT_CRED_PATHS`, chooses the least-loaded usable account for each `POST /v1/messages`, and rewrites only the upstream `Authorization` header. `budget_paced` keeps the same safety gates, but ranks usable accounts by reset-aware 5h/7d/scoped-window budget pressure so near-reset accounts with slack can be spent while early-cycle hot windows are protected. Raw tokens are never logged or exported. Keep off on Dokku/central tiers that do not have local credential files. |
| `THROTTLE_API_KEY_FILE` | *(unset)* | Runtime file containing one Anthropic API key for metered overflow. The key is read from disk, never from Nix/store or logs; selected requests are sent upstream with `x-api-key` and no OAuth `Authorization`. |
| `THROTTLE_API_KEY_ROUTING` | `off` | `off` / `overflow` / `prefer`. `prefer` sends `POST /v1/messages` to the API-key bearer first and keeps OAuth accounts as fallback; `overflow` uses the key only when the configured OAuth account router has no usable candidate. |
| `THROTTLE_API_KEY_MAX_CONCURRENT` | `CLAUDE_API_THROTTLE_MAX` | Independent hard cap for the API-key bearer. This can be higher than OAuth caps because it is a separate metered pool. |
| `THROTTLE_API_KEY_LABEL` | `API` | Label surfaced in route logs and `/__throttle/health.api_key`; the raw key is never exposed. |

## Architecture

```text
              ┌────────────────────────────────────────────────┐
              │            api.anthropic.com (upstream)        │
              └────────────────────▲──────────────────▲────────┘
                                   │ HTTPS            │ HTTPS
                  ┌────────────────┘                  └─────────┐
                  │                                              │
        ┌─────────┴─────────┐                          ┌────────┴───────┐
        │ central proxy     │   ──── tailnet ────►     │ local proxy    │
        │ (this binary)     │  ◄──── fallback ────     │ (this binary)  │
        │ MAX=8 fair        │                          │ off (passthru) │
        │ gap=50 ms         │                          │                │
        └────────▲──────────┘                          └────────▲───────┘
                 │                                              │
                 │                          ┌───────────────────┴────────────────────┐
                 │                          │  claude-code / opencode / codex / SDK  │
                 │                          │  (ANTHROPIC_BASE_URL=http://local:8765)│
                 │                          └────────────────────────────────────────┘
                 │
        ┌────────┴────────┐
        │ HTMX dashboard  │  /ui   ◄── you
        │ Prometheus      │  /metrics
        └─────────────────┘
```

See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for the full design write-up.

## Supply chain

Every release (a `vX.Y.Z` tag, or a manual `Release attestation` dispatch)
builds the Docker image and publishes **build-provenance + SBOM attestations**
bound to its registry digest through GitHub's native attestation API (keyless
OIDC, no long-lived signing keys). Both a CycloneDX and an SPDX SBOM are
attested. See [`.github/workflows/attest.yml`](.github/workflows/attest.yml).

Verify a published image before trusting it:

```sh
gh attestation verify \
  oci://ghcr.io/yolo-labz/anthropic-throttle-proxy:<tag> \
  --owner yolo-labz
```

A green result proves the image was built by this repo's workflow from the
tagged commit, not rebuilt or tampered with downstream.

CI gate: every PR is red unless `ruff check`, `ruff format --check`, and the
full `pytest` suite pass ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)).

## License

MIT, see [LICENSE](LICENSE).

## Author

Pedro H S Balbino (`@phsb5321`). Migrated out of the NixOS monorepo at [`phsb5321/NixOS`](https://github.com/phsb5321/NixOS) PRs #543/#549/#552/#553/#557/#562/#573/#575/#577/#580/#581 (20/05/2026, this repo is the standalone successor with Dockerfile/Dokku and HTMX dashboard).


---

Part of **[yolo-labz](https://github.com/yolo-labz)**: small tools, deliberate automation.
[Org profile](https://github.com/yolo-labz) · [All repositories](https://github.com/orgs/yolo-labz/repositories) · [Engineering notes](https://blog.home301server.com.br)
