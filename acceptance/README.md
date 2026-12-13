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
`targets.py`: how to start it with the mock upstream URLs, the base URL per provider, and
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
