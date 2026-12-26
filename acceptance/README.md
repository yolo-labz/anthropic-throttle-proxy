# Black-box acceptance matrix

Provider-isolation and quota-semantics checks that run against **any** inference gateway.
The gateway under test is a set of OS processes reached over HTTP. The oracle is the mock
provider (`mock_provider.py`): every assertion reads what the provider saw (arrivals,
concurrency, aborted requests) or what a client observed. Nothing asks the gateway whether
it is healthy, and faults such as "worker crash" and "adapter redeploy" are real signals
sent to real processes.

```sh
uv run pytest acceptance -q                 # target: throttler-lanes (today's engine, one process per provider)
ACCEPTANCE_TARGET=<name> uv run pytest acceptance -q
```

A new candidate (another gateway, or the replacement) is one `Target` subclass in
`targets/` (one module per candidate): how to start it with the mock upstream URLs, the base URL per provider, and
how to kill and restart one provider's failure domain. A gateway that runs every provider
in one process kills them all when asked to kill one; the matrix then shows that.

| Check | Mandate rows (§9) |
|---|---|
| `exhausted_allowance_is_contained` | one provider exhausts its allowance; repeated 429/2056 without a futile retry loop |
| `hang_is_contained` | provider hangs indefinitely |
| `crash_is_contained(graceful=False)` | provider worker crashes |
| `crash_is_contained(graceful=True)` | individual adapter is redeployed |
| `queue_saturation_is_contained` | provider queue saturates |
| `expired_credential_is_contained` | credential expires |
| `client_disconnect_releases_upstream` | client disconnects during streaming |
| `partial_stream_failure_is_not_replayed` | stream fails after partial delivery |
| `closure_survives_restart_and_recovers` | gateway restarts (durable state); provider recovers |
| `test_a_gateway_that_lies_about_its_health_fails` | defective adapter falsely reports health: every check above must fail against `Liar` |

| `all_providers_unavailable_is_bounded_and_recovers` | all providers unavailable: prompt structured refusals, no retry storm, no gateway death, self-recovery (beta at once, plan-quota alpha within its reprobe bound) |
| `sustained_load_keeps_unrelated_provider_flat` | sustained concurrency; growth part of memory pressure (resident memory read from the OS, bounded growth; no cgroup limit is imposed) |

Not covered yet: stale quota telemetry shown as unknown, dashboard crash, legacy runtime removed,
a hard memory limit (cgroup), property-based state machines.

## Results, 12/12/2026, `throttler-lanes`

| Engine revision | Result |
|---|---|
| `8c78c14` (before the fix) | 17 passed, 1 failed: `hang_is_contained`, one hung upstream request still held 5 s after its client left |
| with `handler_cancellation` on `web.run_app` | 20 passed in 88.7 s (two checks were added with the fix) |

The gateway only learned of a departed client at its next write, so a request waiting for
the first byte of a silent provider kept its upstream connection and its slot until the
upstream read timeout. `departed_queued_clients_are_not_dispatched` passed before and
after the fix; it stays as a guard.

The nine `Liar` runs of the first version found one weak check: saturation asserted no
provider-side arrival count and let the liar pass. Every check is now run against `Liar`.

## Results, 20/12/2026, LiteLLM proxy 1.113.3 (`litellm-*`)

One CPU, harness `78dc646`. `Liar` passes (12) are excluded from the counts.

| Target | Real checks passed | Wall time |
|---|---|---|
| `throttler-lanes` | 12 of 12 | 174.7 s |
| `litellm-shared` | 2 of 12 | 396.8 s |
| `litellm-shared-noretry` | 3 of 12 | 362.4 s |
| `litellm-per-provider` | 4 of 12 | 426.7 s |
| `litellm-per-provider-noretry` | 5 of 12 | 401.2 s |

Only `client_disconnect_releases_upstream` and `partial_stream_failure_is_not_replayed` pass in
every LiteLLM row; crash and redeploy pass only with one process per provider. What the oracle saw:

- Retries against an exhausted provider: 36 upstream requests for 13 client calls, first refusal after
  6.4 s (default settings). With retries off, every call still reaches the exhausted provider.
- The concurrency bound is a refusal, not a queue: `Deployment has all max_parallel_requests slots in
  use` (429) to a healthy provider's callers.
- A fault on one provider slows the other to p95 1.7–2.4 s, even with one process per provider.
- No durable closure without a database (`closure lost on restart`), and 89–181 MiB resident growth in
  20 s of sustained load.

Full findings, run outputs and the Bifrost probe: `1. Projects/Throttler/evidence/2026-12-20-acceptance-candidates/`.

## Results, 21/12/2026, Bifrost v2.9.2 (`bifrost-*`)

`bifrost-http` v2.9.2 (`BIFROST_BIN`, default `~/.cache/bifrost/v2.9.2/bin/bifrost-http-0`, sha256
`0ab36917e5d065dd2c202b8694bf8205e3ab4fa09a131ac4e8c237e3c1da95ce`). Harness `936f5d4` plus the
`health_url` hook. The 12 `Liar` checks still pass. `bifrost-shared` ran on one CPU as eight jobs of at
most 120 s (the lane's cap; wall time is their sum); `bifrost-per-provider` needs about 0.7 GiB and ran
in one job with more CPU, where a cold boot takes 16 s instead of 22–31 s.

| Target | Real checks passed | Wall time |
|---|---|---|
| `bifrost-shared` | 8 of 12 | 398.8 s (sum of 8 jobs) |
| `bifrost-per-provider` | 9 of 12 | 282.4 s |

Failed in both rows, for one reason: Bifrost has no allowance closure. An exhausted provider received 13
upstream requests for 13 client calls, two dead providers 11 each for 22 calls, and nothing changed after a
restart. Every refusal was still prompt and structured. `worker_crash` fails only in the shared row: one
process is one failure domain, and a killed process cuts an unrelated stream after 9 of 30 events.
`adapter_redeploy` passes in both rows because a graceful stop drains in-flight streams.

What the oracle saw that passes: the concurrency bound is a queue (saturation contained, departed queued
callers not dispatched), a hung or failed provider leaves the other flat, a client disconnect releases the
upstream request, and a stream that fails after partial delivery is not replayed. Bifrost sends no retry by
default (`network_config.max_retries` is 0).

Provisioning, headless and all inside the target: `config.json` with one `custom_provider_config` per
provider (`base_provider_type: anthropic`, `network_config.base_url`, `concurrency_and_buffer_size`) and one
key per provider under `keys[].value` with the model in `keys[].models`; Bifrost knows a model only through a
key's `models`. Then `POST /api/session/setup` with `BIFROST_SETUP_TOKEN` in `X-Bifrost-Setup-Token`, and
`PUT /api/config` with `allow_direct_keys` on and `enforce_auth_on_inference` off. That last step is the
one adaptation with a security cost: in this mode Bifrost answers with no bearer, a wrong bearer and the
right bearer alike, and picks the provider by model. Bifrost's default demands a generated virtual key
(`x-bf-vk`: `virtual key is required. Provide a virtual key via the x-bf-vk header.`), which the harness
client does not send. `PUT /api/config` also rejects `log_retention_days: 0`, the shipped default, so the
target raises it to 1. Flags written in `config.json` under `client_config` were not honoured.

Resources: a 179 MiB binary, 316–392 MiB resident by default, 240–370 MiB with `GOGC=20`. Every boot of a
fresh app dir seeds a 37 MiB catalogue from 17k model-parameter records (22–31 s on one CPU), and later
boots of the same app dir sometimes repeat it.
