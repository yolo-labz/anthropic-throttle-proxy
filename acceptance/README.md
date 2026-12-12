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

Not covered yet: stale quota telemetry shown as unknown, all providers unavailable,
dashboard crash, legacy runtime removed, sustained concurrency, memory pressure,
property-based state machines.

## Baseline, 12/12/2026, `throttler-lanes` at `8c78c14`

18 checks: **17 passed, 1 failed** in 90.6 s.

- Failed: `hang_is_contained`. One of two hung upstream requests is still held 5 s after
  its client left. Root cause not yet established.
- The nine `Liar` runs all fail as required. The first run of the matrix let `Liar` pass
  the saturation check (it asserted no provider-side arrival count); the check now counts
  arrivals at both providers.
