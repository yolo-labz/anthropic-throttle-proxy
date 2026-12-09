# throttler_rebuild — per-provider isolation scaffold (slice 04)

New code, own directory. Nothing in the Throttler repository was edited; the
repo was read at the pinned base
`c96677474d81ae4ac26f323e1cf66ced1ceeb9c7` (08/12/2026) with
`git show <rev>:<path>`. The checkout on this host is actually behind that
base (`e4c3ffd`), so every citation below is a `git show c966774:...` line,
not a working-tree line.

Toolchain used: **Elixir 1.18.6 / Erlang OTP 28** (already installed; nothing
was installed system-wide). Dependencies: **none**. The HTTP front is plain
`:gen_tcp`; JSON is the Elixir 1.18 stdlib `JSON` module. The suite runs
offline.

## What runs

One Mix project, one supervision tree, two fake provider lanes:

| Lane | Fake upstream | Purpose |
|---|---|---|
| `:walled` | always `429` + TPM headers after a 1.5 s hold | a lane that is rate-walled **and** busy |
| `:healthy` | always `200` | the lane that must not notice |

Routes (the front routes; it does not limit, retry or inspect bodies):

    GET  /health                 aggregate, read-only
    GET  /v1/:provider/health    that lane's own config + metrics
    POST /v1/:provider/messages  dispatch into one lane

Manual run:

```sh
mix run --no-start -e 'Application.put_env(:throttler_rebuild, :port, 45872); {:ok, _} = Application.ensure_all_started(:throttler_rebuild); Process.sleep(60_000)'
# in another shell (port 0 = ephemeral; the front logs the actual port)
curl -s  localhost:45872/health
curl -s -X POST localhost:45872/v1/healthy/messages -d '{}'
curl -s -i -X POST localhost:45872/v1/walled/messages -d '{}'
```

## Supervision tree

```text
ThrottlerRebuild.Supervisor                 strategy: :one_for_one
├── Core.RoutingTable                       Agent; written once at boot, read-only after
├── Core.FleetSupervisor                    strategy: :one_for_one
│   ├── Provider.Supervisor(:walled)        strategy: :one_for_all, 5 restarts / 5 s
│   │   ├── Provider.Config                 :"walled.config"
│   │   ├── Provider.CredentialStore        :"walled.credentials"
│   │   ├── Provider.Metrics                :"walled.metrics"
│   │   ├── Provider.Limiter                :"walled.limiter"
│   │   ├── Provider.Upstream               :"walled.upstream"   (fake 429)
│   │   └── Provider.Queue                  :"walled.queue"
│   └── Provider.Supervisor(:healthy)       :one_for_all, 5 restarts / 5 s
│       ├── Provider.Config                 :"healthy.config"
│       ├── ...                             same six children, "healthy.*" names
│       └── Provider.Queue                  :"healthy.queue"
└── Core.HttpFront                          acceptor + one process per connection
```

The per-lane supervisor uses `:one_for_all` so a lane is rebuilt as a unit
(a queue restart cannot leave a stale limiter behind). The fleet and top
supervisors use `:one_for_one`, so a lane restart never cascades sideways.

## Ownership contract

**The shared core owns only three things:**

1. the HTTP front (`Core.HttpFront`),
2. the routing table (`Core.RoutingTable`),
3. a read-only health/metrics aggregation (`Core.Health`, a pure
   read-through module with no process and no state).

The core holds **no** queue, **no** limiter, **no** credential and **no**
provider config. It cannot write into a lane.

Every provider subtree owns, in its own processes and under its own names:

| Owned state | Module | Never shared because |
|---|---|---|
| queue + wait list | `Provider.Queue` | registered as `:"<lane>.queue"`; only that lane calls it |
| limiter + TPM wall deadline | `Provider.Limiter` | `:"<lane>.limiter"`; only that lane calls it |
| credential store | `Provider.CredentialStore` | `:"<lane>.credentials"`; API key never exposed |
| metrics counters | `Provider.Metrics` | `:"<lane>.metrics"`; core only reads its snapshot |
| config | `Provider.Config` | `:"<lane>.config"`; `public/1` drops the key |
| fake upstream | `Provider.Upstream` | one serialized fake per lane; a slow fake slows only itself |

A lane process holds **no handle** for a sibling: its modules call
`Provider.name(its_own_name, role)`. The test
`"no lane process holds a sibling lane's name in its state"` walks every
lane process's `:sys.get_state` and fails if the other lane's name appears.

## The invariant, and what proves it

> A walled, slow, or crashed provider must not delay, fail, or restart any
> other provider.

| Brief requirement | Implementation | Test |
|---|---|---|
| one child subtree per provider, owning queue/limiter/credentials/metrics/config | `Provider.Supervisor` + six named children | tree above |
| core owns only front + routing + read-only aggregation | `Core.*` modules; no shared state | `GET /health` test |
| crash restarted by its own supervisor, others untouched | `:one_for_all` lane, `:one_for_one` fleet/app | pids compared before/after; healthy keeps serving |
| rate wall blocks only its own lane | lane-local `blocked_until` + ceiling | wall fast-fail test |
| 429 lane does not delay/fail the healthy lane | per-lane queue; caller parks, front does not | the two timing tests |
| fake 429 (TPM) + fake 200 | `Upstream` + `Fake` | wire test |
| no external deps, offline | `deps: []`, `:gen_tcp`, stdlib `JSON` | `mix test` |

The wall semantics are deliberate: after the upstream 429, the lane calls
`Limiter.record_pushback/2` **synchronously** (sets `blocked_until`, shrinks
the ceiling by 1) and only then releases its queue slot. Queued callers of
that lane therefore drain with a fast lane-local 429 instead of holding the
slot; a sibling lane never sees those calls.

## Measured evidence

`mix format --check-formatted` → 0; `mix compile --warnings-as-errors` → 0.

```text
$ mix test
............
Finished in 4.7 seconds (0.00s async, 4.7s sync)
11 tests, 0 failures
```

Run three times with different seeds: same result.

On the wire, outside ExUnit (same app, port 45872):

```text
POST /v1/walled/messages #1  -> 429, retry-after: 60, anthropic-ratelimit-tokens-remaining: 0   1534 ms
POST /v1/walled/messages #2  -> 429 (lane-local wall, no upstream call)                            10 ms
POST /v1/healthy/messages    -> 200, while the wall is in force                                   17 ms
```

**Mutation check (the test has teeth).** In a disposable copy under
`$TMPDIR`, `Lane` was changed so the healthy lane acquires and releases the
**walled** lane's queue — the smallest possible re-coupling. The isolation
test then failed exactly where it should:

```text
1) test a TPM 429 wall on :walled does not delay or fail :healthy
   8 healthy requests took 1457 ms while :walled was busy
```

The copy was deleted; no mutant remains.

## Existing code this scaffold is shaped against (base c966774)

The Python service is one process with one shared request path. That is the
coupling the scaffold separates:

| Claim | Evidence (base rev) |
|---|---|
| one `web.Application` and one catch-all route for every lane | `src/anthropic_throttle_proxy/proxy.py:9497`, `proxy.py:9542` |
| one request handler and one core for every lane | `proxy.py:7660` (`handler`), `proxy.py:7721` (`_handler_core`) |
| one flat registry of per-bearer limiters | `proxy.py:589` (`config.bearer_limiters.get(bid)`) |
| limiter state + live ceiling per bearer, one class | `src/anthropic_throttle_proxy/limiter.py:795`, `:808`, `:814` |
| one process-global upstream | `src/anthropic_throttle_proxy/config.py:24` (`UPSTREAM`) |
| one 429 classifier for all lanes | `src/anthropic_throttle_proxy/forwarding.py:265`, `:289`, `:299` |
| rate-limit header names used by the fake | `src/anthropic_throttle_proxy/ratelimit.py:98` (`_RATELIMIT_HEADER_KEYS`) |
| 429 envelope used by the fake | `ratelimit.py:291` (`{"type":"error","error":{"type":"rate_limit_error","message":"Error"}}`) |

**No invented vendor surface.** The fake 429 uses the repo's own header keys
(`retry-after`, `anthropic-ratelimit-tokens-remaining`) and the repo's own
`rate_limit_error` envelope. The message text `"TPM limit"` is scaffold
wording, not a vendor string; the repo contains no literal TPM body
(`git grep -i minimax` hits only `specs/`, no `src/` provider code). The
TPM signal in this scaffold is the header pair, exactly the header family the
service already parses.

## Deliberately not modelled

- **AIMD cooldown/ramp.** The Python `FairBearerLimiter` shrinks on 429/503
  and grows only after a cooldown; here a pushback shrinks by 1 and a success
  restores by 1 while the lane is not walled. The scaffold proves *isolation*,
  not the real control law.
- **Retries.** A 429 is relayed; the lane never retries. Retry policy belongs
  to a later slice.
- **Streaming / chunked bodies.** One request per connection,
  `content-length` only.
- **Credential lifecycle.** The store is in-memory and has no TTL or refresh.
- **Telemetry export.** Metrics are an in-process map, not Prometheus text.
- **Hot config reload.** Fleet config is static at boot on purpose.

## Files

```text
mix.exs  .formatter.exs  .gitignore  README.md
lib/throttler_rebuild/application.ex
lib/throttler_rebuild/fleet.ex
lib/throttler_rebuild/provider.ex
lib/throttler_rebuild/core/{routing_table,fleet_supervisor,health,http_front}.ex
lib/throttler_rebuild/provider/{supervisor,config,credential_store,metrics,limiter,queue,upstream,fake,lane}.ex
test/{test_helper,isolation_test,http_front_test}.exs
```
