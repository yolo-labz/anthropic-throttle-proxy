# Slice 09 — adversarial review: the Elixir scaffold and the acceptance suite

Date: 09/12/2026. Repo read-only throughout. Checkout HEAD is
`c96677474d81ae4ac26f323e1cf66ced1ceeb9c7` (the rebuild README's base), not the
`e4c3ffd` the acceptance doc names. Suite run with the checkout's own
`.venv` (Python 3.14, pytest 9.2.0) and `PYTHONDONTWRITEBYTECODE=1`; no file
in the repo was created or modified (`git status --porcelain` shows only a
pre-existing untracked sibling directory).

What was executed, not just read:

| Run | Command | Result |
| --- | --- | --- |
| Scaffold suite | `mix test` in `out/elixir_scaffold` | 11 tests, 0 failures, 4.7 s |
| Six invariants vs today | `pytest out/test_blast_radius.py -q` | **4 failed, 2 passed**, 6.70 s |
| Same six vs a lying adapter | `THROTTLER_BLAST_TARGET=rebuild` | **1 failed, 5 passed**, 6.74 s |
| Crash-loop probe | kill `:walled.queue` every 20 ms | whole app exited at round **96** (twice) |
| One-lane health probe | `:sys.suspend(:"walled.metrics")` | `GET /health` closed after **5035 ms** |
| Wall-timing probe | timestamp `Limiter.walled?(:walled)` | wall recorded at ~1650 ms, measured at 50 ms |

## 1. Does the scaffold isolate providers? (check 1)

**No provider subtree reads another provider's state on the request path.**
`Lane.request/2` receives one provider name and passes only that name to
Metrics, Limiter, Queue and Upstream (`provider/lane.ex:15-18`, `:20`,
`:25`, `:50`, `:54-57`, `:70`, `:90`). The front resolves the path
segment against the routing table before dispatch and does not create atoms
(`core/http_front.ex:230-248`), so `/v1/nope/messages` is a 404, not a guess.

**But the boundary is a naming convention, not an access control.** Nothing
stops one lane's code from addressing another lane:

- `Provider.name/2` is a global constructor with no ownership check
  (`provider.ex:14`), and every lane GenServer is registered under the atom it
  returns (`queue.ex:14`, `limiter.ex:19`, `metrics.ex:24`,
  `credential_store.ex:10`, `config.ex:10`, `upstream.ex:13`).
- `CredentialStore.api_key/1` returns **any** lane's API key to **any** caller
  (`credential_store.ex:12`, `:24`), which falsifies the claim "no other lane
  can read them" (`credential_store.ex:3-4`) as a capability statement.
- `Queue.reset/1` (`queue.ex:20`), `Limiter.reset/1` (`limiter.ex:32`) and
  `Metrics.reset/1` (`metrics.ex:31`) let any process mutate any lane. The
  scaffold's own test setup does exactly that across lanes
  (`test/isolation_test.exs:9-12`), proving the capability exists.
- The core's routing table stores each lane's queue/metrics address
  (`core/routing_table.ex:23-24`); the front needs only the name.

The test that claims otherwise, "no lane process holds a sibling lane's name in
its state" (`test/isolation_test.exs:106-116`), only walks
`:sys.get_state` looking for the sibling atom; it skips the lane supervisor
(`:110`) and cannot see a call path. It proves no *stored handle*, not no
*reachability*.

Verdict: true today, unenforced by construction. A future lane that calls
`CredentialStore.api_key(other_lane)` compiles, runs and passes every test.

## 2. Does the ExUnit test prove the 429 wall does not delay a healthy lane? (check 2)

Partly — and not the case its name states. Measured timeline from the actual
test sequence:

```text
t=50ms    Limiter.walled?(:walled) = :ok            (no wall yet)
          8 sequential healthy requests = 9 ms, all 200
t=1650ms  Limiter.walled?(:walled) = {:rate_walled, 60}   (wall just recorded)
          8 sequential healthy requests = 0 ms, all 200
```

The healthy measurement happens **before** the first 429 is recorded. At t=50 ms
the walled lane is merely blocked in its fake upstream's 1.5 s sleep
(`fleet.ex:18`); the lane only sets `blocked_until` when the first upstream
429 returns (`lane.ex:52-54`, `limiter.ex:57-59`). So the test proves "a lane
busy on a slow upstream does not delay 8 sequential healthy calls" — a real
property — but not "a recorded TPM wall does not delay". The recorded-wall case
is only covered by the next test (`isolation_test.exs:53-62`), which runs with
no load and no latency bound.

It is better than a happy path: it asserts the three walled tasks are still
running at t=50 ms (`:26`), the healthy calls are all 200 (`:34`), and 8
calls finish under 300 ms (`:37`). The slice-04 mutation check (healthy lane
borrowing the walled queue) failed it at 1457 ms, so it is sensitive to queue
sharing.

What it still cannot see:

- **capacity.** Eight sequential calls pass even if the healthy lane's ceiling
  was cut from 4 to 2 — the exact defect measured on the real host (4→2 slots).
  There is no `Limiter.ceiling(:healthy)` assertion and no concurrent burst.
- **the wall itself.** `Metrics.snapshot(:walled).counters.rate_limited >= 1`
  (`:47`) is checked after the fact; nothing asserts the wall is in force
  during the measured window.
- **a shared limiter.** A shared limiter would surface as healthy 429s, so that
  mutation is caught; a shared *ceiling* without a shared wall is not.

## 3. Can each of the six invariants fail for the reason it names? (check 3)

| # | Assertion site | Independent oracle? | Can fail for the named reason? | Verdict |
| --- | --- | --- | --- | --- |
| 1 | `test_blast_radius.py:582,588` | yes: fixture `max_inflight`, status, elapsed | yes — measured 4→2 slots, p95 1.914 s | **strong gate** |
| 2 | `:600-653` | yes: fixture `aborted`, ordered `data:` sequence | yes — a dropped/reordered B stream fails | real, but passes today |
| 3 | `:655-690` | partial: only B's failures | only if B fails; a host that *ignores* A's 401 passes | **weak positive** |
| 4 | `:726` | no: `epoch()` is a harness counter (`:335`) | no — a no-op apply + constant epoch passes | **false oracle** |
| 5 | `:767,777,785` | no: adapter-reported `attributed_to_lane` and numbers (`:414-433`) | no — a lying adapter passes | **false oracle** |
| 6 | `:819,836` | no: `write_report`/`board_row` are adapter methods (`:444`,`:468`) | no — an in-memory dict passes | **false oracle** |

Measured proof for 4–6: a `LyingHost` that inherits today's ingress but
returns a constant epoch, a no-op apply, hardcoded metrics/history and an
in-memory board scores **5 passed, 1 failed** — only Invariant 1 fails. In other
words four of the six green lights can be lit without isolating anything.

Two additional defects inside the tests:

- **Invariant 6's second half never executes.** `test_blast_radius.py:819`
  aborts the test on the truncated-document action, so the malformed-row
  assertion at `:836` (the one that proves a *present but broken* row) is dead
  code in the current run.
- **Invariant 5's 3/3 split is symmetric.** The doc calls it "a split no merged
  counter can fake" (`05-acceptance.md`, §3.5), but a merged counter that
  reports half the host total reports exactly 3 and 3. The fixture must be
  asymmetric (e.g. A=5, B=2) for a host-wide number to be unable to match both.

## 4. Would any invariant pass against today's single-process host? (check 4)

Two readings, both answered:

- **Against `throttler-gateway` (:8765):** the suite cannot run at all. The
  gateway has one `THROTTLE_UPSTREAM` (`config.py:24`) and the adapter boots
  `ingress.build_app()` with an overridden `LANES` dict
  (`test_blast_radius.py:291-300`). Two providers cannot be wired, so the
  question is *inapplicable*, not "all six pass".
- **Against today's only multi-provider process, the ingress (:8760):**
  Invariants **2 and 3 pass** with no isolation at all — the acceptance doc says
  so itself (`05-acceptance.md`, §4) and the run reproduces it. Both are
  therefore regression gates, not rebuild gates.
- **Against a dishonest adapter:** 4, 5 and 6 also pass (see §3).

The only invariant that is both failing today and unfakeable without changing
the host's shared pool is **Invariant 1**. A suite whose pass condition can be
met by today's process plus four stub methods is not a rebuild gate.

## 5. Defect table

| # | Artifact | Claim | Verdict | Evidence |
| --- | --- | --- | --- | --- |
| S1 | `provider/credential_store.ex:3-4`, `:12` | "No other lane can read them" | **DEFECT (unenforced)** | `api_key/1` returns any lane's key; `Provider.name/2` (`provider.ex:14`) has no ownership check; the test only proves the two keys differ (`isolation_test.exs:64-68`) |
| S2 | `README.md:62`; `application.ex:4-5` | "a lane restart never cascades sideways" | **FALSE** | Killing `:walled.queue` every 20 ms terminated the whole app at round **96** (twice): `healthy=nil`, `top=nil`, `app_running=false`. Budgets: lane 5/5 (`provider/supervisor.ex:30-31`), fleet 3/10 (`fleet_supervisor.ex:23-24`), top defaults (`application.ex:19`) |
| S3 | `core/health.ex:30-36` | read-only aggregation is core-owned and safe | **DEFECT** | With `:"walled.metrics"` suspended, `GET /health` blocked **5035 ms** then returned `{:error, :closed}`; after resume, 200 in 9 ms. `health.ex:34` calls `GenServer.call` (5 s default) per lane; `http_front.ex:102-103` rescues exceptions but not exits; `lane_health` (`:216-228`) is unguarded |
| S4 | `test/isolation_test.exs:18-51` | "a TPM 429 wall … does not delay" | **MISLABELED WINDOW** | At t=50 ms `walled?=:ok`; wall recorded at t≈1650 ms, after the 8-request measurement (9 ms). The window is a slow-upstream window |
| S5 | `test/isolation_test.exs:37` | 8 healthy calls under 300 ms proves isolation | **WEAK** | Sequential calls cannot see a ceiling cut 4→2; no concurrent burst, no `ceiling(:healthy)` assertion |
| S6 | `test/isolation_test.exs:64-68` | "each lane owns a distinct credential store" | **WEAK** | Proves distinct values, not inaccessibility; `api_key(:healthy)` is callable from walled-lane code |
| S7 | `test/isolation_test.exs:106-116` | "no lane process holds a sibling lane's name" | **WEAK** | State-atom scan only; excludes the supervisor (`:110`); cannot detect a call |
| S8 | `provider/supervisor.ex:28-32` | `:one_for_all` keeps the lane consistent | **OBSERVATION** | It also means an upstream crash restarts the lane's limiter and queue, erasing the TPM wall/ceiling; same-lane only, but it weakens the limiter. The test itself shows the queue reset (`isolation_test.exs:87`) |
| A1 | `05-acceptance.md:4` | checkout HEAD `e4c3ffd` | **STALE** | Actual HEAD is `c966774` (the README's base) |
| A2 | `05-acceptance.md:17-18` | `minimax.py` absent at this revision | **STALE at the rebuild base** | Absent at `e4c3ffd`, **exists** at `c966774`; the doc reviewed the parent of the MiniMax commit |
| A3 | `05-acceptance.md` citations | shared session, LANES, `_served`, whole-document board, one history ring | **VERIFIED** | `ingress.py:1677` `_session_context`, `:291` `LANES = default_lanes()`, `:466` `_served = 0`, `:1554` `"served": _served`, `:1613` `_served += 1`; `lanes.py:552-575` `return EMPTY`, `:513` per-row drop; `history.py:56,80` one `Point` ring; `routing.py:120-124` bulk chain without Anthropic |
| T1 | `test_blast_radius.py:530-598` | Inv 1: A's wall changes no sibling's capacity | **STRONG** | Fails at `:582` with `2 >= 4`; p95 1.914 s vs 0.309 s baseline; fixture-side oracle |
| T2 | `:600-653` | Inv 2: A's crash does not touch B's streams | **REAL, PASSES TODAY** | Reproduced pass; per-request relay already contains it |
| T3 | `:655-690` | Inv 3: A's expired credential does not fail B | **WEAK POSITIVE** | Reproduced pass; nothing asserts A's verdict was recorded, and 15 sequential B requests give a race no chance to show |
| T4 | `:692-735` | Inv 4: A's deploy does not restart B | **FALSE ORACLE** | `epoch()` is the harness's own counter (`:335`); `apply_provider_module` (`:435`) is whatever the harness chooses. Lying adapter passes |
| T5 | `:737-795` | Inv 5: metrics/history are per-provider | **FALSE ORACLE** | `attributed_to_lane` and the numbers are self-reported (`:414-433`); fixture `arrivals` are available and unused; the 3/3 split is symmetric. Lying adapter passes |
| T6 | `:797-842` | Inv 6: a broken A is reported broken for A only | **FALSE ORACLE + SHADOWED** | `write_report`/`board_row` are adapter methods; `:819` aborts before the malformed-row assertion at `:836`. Lying adapter passes |
| T7 | `test_blast_radius.py:29,191` vs `05-acceptance.md:37` | adapter size | **DOC MISMATCH** | "nine methods" vs "twelve operations"; the class exposes 12 |

## 6. The three changes that would make the suite able to fail

**1. Replace every self-reported surface with a fixture-side oracle.**
Invariant 5 must compare the adapter's numbers against the fake providers' own
`arrivals` and failure counts, with an asymmetric split (A=5, B=2) so a
host-wide counter cannot match both; it must require the history buckets to sum
to the same per-provider totals. Invariant 6 must have the host write the real
report file and the **test** corrupt it (truncate, then a malformed row), with
`board_row` reading that file — not an adapter dict. Invariant 4 must read a
generation the host itself owns (a module/version counter that changes for A and
not for B), not `harness.epoch()`; the apply must also fail if no observable
change occurred. Invariant 3 must assert that A's verdict *was recorded* (A's
lane state changed, B's did not) before asserting B is fine.

**2. Assert the trigger is in force before measuring, then measure capacity.**
Invariant 1 must wait until the fake A has actually returned a 429
(`provider_a.arrivals` with status 429) and the adapter reports A walled,
before starting B's burst; otherwise it measures a pre-failure window. The
ExUnit test must call `Limiter.record_pushback(:walled, 60)` (or await the
first 429) *before* the healthy window, assert
`Limiter.walled?(:walled) == {:rate_walled, _}` at window start, and send a
concurrent healthy burst that asserts `Limiter.ceiling(:healthy) == 4` and
`max_inflight == 4`. That is the difference between the 9 ms/0 ms windows and
the defect the rebuild must fix.

**3. Require a coupled control adapter as a negative control, and add a restart
invariant.** Ship `SharedHostControl` (today's ingress) alongside the rebuild
adapter and make CI require the pattern "1 FAIL, 2/3 PASS, 4/5/6 FAIL". Any
invariant that passes on the control is not a gate. The lying-adapter run
(5 passed) is the proof that 4–6 are currently unanchored. Add invariant 7:
crash-loop one lane's child 100 times in 2 s and require the sibling's in-flight
stream to complete and the front to keep serving — the scaffold dies at round
96, so this invariant would already have caught the supervision defect.

## 7. What already holds

The scaffold compiles clean (`--warnings-as-errors`), the 11-test suite is
stable at 4.7 s, the queue mutation is caught, and Invariant 1 is a genuine
per-provider gate that today's host fails (4→2 slots, 1.914 s vs 0.309 s).
The acceptance doc's measured table reproduces exactly (4 failed, 2 passed,
6.70 s) at `c966774`, and its core citations verify line-for-line. The rebuild
target should keep Invariant 1 and the per-request relay (Invariant 2) and treat
the rest as tests to strengthen, not evidence.
