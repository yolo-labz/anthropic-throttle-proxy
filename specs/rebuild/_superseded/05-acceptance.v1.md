# Slice 05 — blast-radius acceptance suite

Repo: `/home/notroot/Documents/Code/yolo-labz/anthropic-throttle-proxy`, read-only.
Checkout HEAD: `e4c3ffd` (#158, "Close the audit's open web UI defects…"). Line
citations below are from that tree.
Suite: `out/test_blast_radius.py` — offline, loopback only, runnable now.

```
cd ~/Documents/Code/yolo-labz/anthropic-throttle-proxy
uv run pytest /home/notroot/.local/state/throttler-rebuild/out/test_blast_radius.py -q -p no:cacheprovider
# -> 4 failed, 2 passed in ~6.9s   (twice, stable)
```

## 0. Two fixture corrections, stated before anything else

1. **The brief names a fixture that does not exist at this revision.**
   `tests/test_minimax.py` and `src/anthropic_throttle_proxy/minimax.py` are
   absent here (`wc` reports both missing); HEAD `e4c3ffd` is #158, the parent of
   the MiniMax admission commit the README calls the base `c966774`. The lane
   fixtures actually used are the ingress ones: `_boot_ingress` plus local
   `aiohttp` server lanes, `tests/test_ingress.py:44-60`, and
   `tests/conftest.py`'s `proxy_admission_app` shape (`tests/conftest.py:129-134`).
   `tests/observatory_node_harness.py` is a Node subprocess harness for the
   Observatory modules — nothing in it is a provider fixture, so it contributes
   no shape here.
2. **"A host that serves several providers" has exactly one instance today: the
   ingress.** A `throttler-gateway` process forwards every path to one
   `THROTTLE_UPSTREAM` (`config.py:24`, `forwarding.py:147-149`), so two
   providers cannot share it. The ingress routes five lanes from one process
   (`ingress.py:291`, `routing.py:119-124`), which is the shape the rebuild
   collapses into one supervised host. Every test therefore drives the ingress
   through an adapter, and the adapter — not the test — decides what a
   "provider" is.

## 1. Adapter contract (`ProviderHarness`, `test_blast_radius.py:243-333`)

The suite never imports a host module. It calls twelve operations, so the same
file runs against today's ingress (`CurrentIngressHost`) and against the
rebuild. **An operation the host cannot answer per provider is a FAILURE, never
a skip** — an unanswerable question is the coupling under test.

| Operation | Meaning |
| --- | --- |
| `start()` / `stop()` | boot / shut down the host with the two providers wired to the fake upstream URLs |
| `epoch()` | host generation: increments ONLY when the host itself restarted |
| `request(provider, timeout=)` | one client request the host routes to that provider; returns status, body, lane stamp (`x-anthropic-throttle-lane`, `ingress.py:137`), elapsed |
| `pin_slot_bound(n)` | bound the concurrent in-flight requests ONE provider may hold against its own upstream, connection reuse off |
| `keep_provider_open(provider)` | keep a walled provider selectable so its queue keeps holding requests during the measured window |
| `metrics(provider)` | `{served, errors, attributed_to_lane}` for that provider |
| `history(provider)` | same shape for the request-history series |
| `apply_provider_module(provider)` | deploy a deliberately broken module for that provider (a per-provider apply, not a host restart) |
| `write_report(rows, broken=())` | publish the dashboard rows; a provider in `broken` is one whose writer died mid-write |
| `board_row(provider)` | the dashboard row the operator sees, or `None` |

Rebuild wiring: `THROTTLER_BLAST_TARGET=rebuild THROTTLER_REBUILD_MODULE=<module
with build_harness(upstream_urls)>`. Default target is `current`.

## 2. Today's adapter is deliberately generous

`CurrentIngressHost` gives the current host every benefit of the doubt, so a
failure is never an artifact of a stingy fixture:

- background lane-health poll disabled (`LANE_HEALTH_INTERVAL_S = 0`) and lane
  state pinned open, with `_set_lane_state` neutralised for the walled lane —
  the measurement window is "the wall is up", not "the host retired the lane"
  (`ingress.py:716`, called from `_spill_or_requeue`, `ingress.py:1330`);
- `GENERATE_QUEUE_RETRIES = 0`, so the generate queue-and-wait (3 × 5 s) cannot
  dominate a timing measurement;
- every provider gets a real `Lane` entry with the real role sets;
- `pin_slot_bound` swaps the ONE session the ingress holds for all forwards
  (`ingress.py:1677-1680`) for a bounded one, rather than assuming a bound.

## 3. The six invariants

Each test name states its invariant. Common fixtures: two fake providers on
loopback (`FakeProvider`, `test_blast_radius.py:100-190`) with knobs
`wall(status, retry_after, hold_s)`, `stream(chunks, chunk_delay_s)`,
`abort_after`, plus `arrivals / inflight / max_inflight / aborted` counters.
`PROVIDER_A = "anthropic"` (role `generate`), `PROVIDER_B = "kimi"` (role `bulk`,
which deliberately excludes Anthropic — `routing.py:119-124`), so each provider
is reached by exactly one role and every response is checked against its lane
stamp.

### 3.1 `test_no_provider_can_consume_another_providers_concurrency_slots`

- **Fixture** 4-slot bound; B streams 2 chunks × 0.15 s. Baseline: 4 concurrent
  B requests (measured p95 0.309 s, max concurrency 4).
- **Action** A walled at 429 TPM, `Retry-After: 600`, each request held 2 s; six
  concurrent A requests occupy every slot A can take; then a 4-request B burst.
- **Assertion** all 4 B requests are 200 on lane `kimi`; B's max concurrency
  stays 4; B's p95 ≤ max(0.5 s, 3 × baseline).
- **Failure message** names the direction: *"anthropic's 429 TPM wall cut kimi's
  concurrency from 4 to 2; the slots anthropic holds are kimi's slots"*.
- **Measured now: FAIL.** Concurrency 2-3 of 4; B p95 **1.914 s vs 0.309 s**
  baseline (6.2×), all 200 — request-level failure containment works, capacity
  containment does not.
- **Cause (cited)** one `ClientSession` "for all forwards" (`ingress.py:1677-1680`,
  wired at `ingress.py:1716`). A walled lane that holds its queue holds the
  host's outbound slots; the rebuild must give every provider its own pool.
- **Rebuild obligation** per-provider connector; `pin_slot_bound(n)` applies
  per provider, not host-wide.

### 3.2 `test_provider_crash_midstream_does_not_disturb_another_providers_stream`

- **Fixture** A streams 4 chunks then **RSTs** the socket (`transport.abort()` at
  chunk 2 — a dead process, not a graceful EOF); B streams 5 chunks with 50 ms
  spacing.
- **Action** start 5 B requests, then let A die while they are mid-stream.
- **Assertion** all 5 B responses are 200, each carrying exactly
  `[kimi:0 … kimi:4]` in order, and B's slowest stays inside 4× its own baseline;
  the fixture also asserts A really aborted.
- **Failure message** *"anthropic's mid-stream crash failed N/5 in-flight
  requests on kimi … a crash on anthropic reached kimi's streams"* / *"…
  reordered or truncated kimi's stream"*.
- **Measured now: PASS.**
- **Cause** the relay loop is per request (`_relay_response`,
  `ingress.py:1363-1418`); an upstream payload error ends that one response.
  Nothing shared is mutated by a crash. **This is the behaviour the rebuild must
  keep** — it is the cheapest invariant to lose when providers start sharing a
  supervision tree.

### 3.3 `test_expired_credential_on_one_provider_does_not_fail_another_provider`

- **Fixture** A answers 401 `authentication_error` on every request (expired
  credential); B healthy.
- **Action** 3 rounds of (one A request, five B requests).
- **Assertion** at least one A request is refused (fixture proof) and B is
  15/15 on its own lane.
- **Failure message** *"anthropic's expired credential failed N/15 requests on
  kimi … an authentication verdict on anthropic was applied to kimi"*.
- **Measured now: PASS.**
- **Cause** lane verdicts are per lane id (`lane_state`, `_classify_state`,
  `ingress.py:854-858`; per-lane closing in `_spill_or_requeue`,
  `ingress.py:1330-1362`), and the auth verdict that *is* process-global
  (`config.state["upstream_auth_ok"]`, slice 02 §kimi) lives inside a lane
  process that serves one upstream. **The rebuild must not lift that verdict to
  the host**: the moment one process owns credentials for several providers, a
  401 on one closes the others unless the verdict is keyed by provider.

### 3.4 `test_bad_deploy_of_one_provider_module_does_not_restart_another_provider`

- **Fixture** B streams 5 chunks over 0.5 s so a request is provably in flight.
- **Action** while B streams, `apply_provider_module("anthropic")` — a broken
  module for A.
- **Assertion** B's in-flight request completes 200 with its full ordered
  stream, and `epoch()` is unchanged (the host that serves B did not restart).
- **Failure message** *"deploying a broken module for anthropic killed kimi's
  in-flight request: status=None error='ClientConnectionError: Connection
  closed' … anthropic's deploy is not contained"*.
- **Measured now: FAIL**, exactly that message.
- **Cause** no per-provider apply path exists: `LANES` is built once at import
  (`ingress.py:291`), the app is wired once (`ingress.py:1709-1722`), and one
  unit/deploy/activation serves every provider (README incident; slice 02 §U).
  Today's adapter performs the smallest action that loads a provider change — a
  host restart — and that restart is what takes B's in-flight work down.
- **Rebuild obligation** providers deploy and restart independently; the host
  generation must not move when one provider's module is replaced.

### 3.5 `test_provider_metrics_and_history_carry_only_their_own_traffic`

- **Fixture** A answers 3 × 500, B answers 3 × 200 — a split no merged counter
  can fake.
- **Action** drive exactly that traffic, then read each provider's `metrics()`
  and `history()`.
- **Assertion** `attributed_to_lane` is True for both; A reports served=3
  errors=3, B served=3 errors=0, in *both* surfaces.
- **Failure message** *"no per-provider metric attribution on this host: kimi's
  slice is the host-wide figure {'served': 46, 'errors': None, …} (delta over
  this test: host_wide 6, expected_each 3), so anthropic's 3 failures and kimi's
  3 successes are one number"*.
- **Measured now: FAIL** (same for history: one process ring, no lane field).
- **Cause (cited)** the ingress counts served in one module global
  (`_served`, `ingress.py:466`, incremented at `ingress.py:1613`, published once
  at `ingress.py:1554`); its Prometheus registry labels route *decisions* and
  failover hops by lane (`ingress.py:411-423`, `ingress.py:398-402`) but there is
  no per-lane completion or error counter at all. History is a single 360-slot
  deque per process with no lane dimension (`history.py:56-84`, `history.py:80`),
  and `Point` has no provider field, so any host serving two providers writes
  both sparklines into one series.
- **Rebuild obligation** metrics and history are keyed by provider, not by
  process.

### 3.6 `test_broken_provider_is_reported_broken_without_hiding_another_provider`

- **Fixture** the dashboard reads the lane report (`lanes.view` →
  `ui/routes.py:1406`, `_publish_lane_gauges`/`_build_subscriptions`). Both
  providers publish a healthy row.
- **Action** A's report writer dies mid-write (truncated document — what an
  interrupted atomic write leaves on a full disk or a terminated unit), then A
  publishes a malformed row instead of a valid one.
- **Assertion** B's row is still present and still `ok` both times; A is
  reported broken (present, not `ok`) rather than silently absent.
- **Failure message** *"anthropic's broken report write removed kimi from the
  dashboard: row=None; the board is one document written by one writer, so one
  provider's writer failure blanks every provider"*.
- **Measured now: FAIL** on the first action already.
- **Cause (cited)** one report file for every provider
  (`lanes.py:95-101`, default `$XDG_RUNTIME_DIR/throttle-lanes.json`) parsed as
  one document: unreadable or structurally wrong → `EMPTY`, so **every** row
  disappears (`lanes.py:552-575`); a single malformed row is dropped silently
  (`lanes.py:513-514`, `continue`) so a broken provider is reported as *missing*
  instead of *broken*; one 5 s cache holds the whole board (`lanes.py:36`,
  `lanes.py:703-705`). The per-lane *health* path is already isolated
  (`_read_lane_health` catches per lane, `ingress.py:812-843`) — the dashboard
  feed is the part that is not.
- **Rebuild obligation** one report per provider (or one durable row per
  provider); a dead writer degrades exactly its own row.

## 4. Verdict table (measured, 08/12/2026, twice)

| # | Invariant | Today | Failure the suite reports |
| --- | --- | --- | --- |
| 1 | A's 429 wall changes no sibling's latency/success/concurrency | **FAIL** | concurrency 4→2; B p95 0.309 s→1.914 s |
| 2 | A's mid-stream crash does not touch B's in-flight streams | pass | — |
| 3 | A's credential expiry does not fail B | pass | — |
| 4 | A's bad module deploy does not restart B | **FAIL** | B's in-flight request: `ClientConnectionError: Connection closed` |
| 5 | A's traffic is absent from B's metrics and history | **FAIL** | one host-wide served number; no lane-shaped history |
| 6 | A broken A is reported broken for A only | **FAIL** | A's truncation removes B's row |

Two invariants already hold and are therefore **regression gates**, not rebuild
targets: a mid-stream crash and a credential verdict are both contained at the
request/lane boundary today. Four fail, all from the same four shared
structures — one outbound pool, one apply/restart boundary, one metrics+history
namespace, one dashboard document.

## 5. How the rebuild passes

Minimum shape for the adapter the rebuild must expose
(`build_harness(upstream_urls)`):

1. one connector per provider, bounded per provider (`pin_slot_bound(n)` is a
   per-provider number);
2. per-request containment maintained (nothing in the rebuild may let an
   upstream error escape into a sibling); the crash test is the guard;
3. credential/verdict state keyed by provider;
4. a per-provider apply/restart path that leaves the host generation and every
   sibling's in-flight work untouched;
5. metrics and history keyed by provider, `attributed_to_lane` true;
6. a per-provider dashboard row whose failure cannot remove a sibling's row.

The suite needs no network, no credentials and no real provider: the two fake
upstreams are `aiohttp` servers in-process on loopback, so it can run in CI
against the rebuild exactly as it runs here against the ingress.

## 6. Honest limits of this suite

- It measures the ingress (the only multi-provider process today), not the Nix
  units around it. Unit-level blast radius (one pin, one rebuild, one
  activation) is slice 02's §U, and invariant 4 is the one test that reaches it
  — through the adapter's honest admission that a host restart is today's only
  apply path.
- Timing assertions are ratio-based with an absolute floor (≤ max(0.5 s, 3×)),
  measured twice at ~6.9 s total. The wall fixture holds 2 s, so a slow CI box
  widens both sides of the ratio together; the concurrency clause and the
  200/lane-stamp clauses carry the verdict even if timing is noisy.
- Connection reuse is disabled inside `pin_slot_bound` on purpose: with
  keep-alive a pooled idle connection can bypass the bound and hide the sharing
  (observed while building this suite — the same test passed with reuse on, and
  a slot that can be bypassed is not a slot). This is a stated fixture, not a
  hidden assumption.
- Nothing here asserts *where* the per-provider state lives (process, BEAM
  node, supervision child). The suite only asserts that one provider's failure
  cannot be observed from another provider's client, metrics, history or
  dashboard row.
