# 05 — Acceptance: blast-radius suite for per-provider isolation

**Revision 2 — 09/12/2026.** Base commit `c96677474d81ae4ac26f323e1cf66ced1ceeb9c7`.
Deliverables: this file and `test_blast_radius.py` (6 tests, 1 per invariant,
runnable today and against the rebuild).
Revision 1 (08/12/2026, base `e4c3ffd`) is preserved verbatim at
`_superseded/05-acceptance.v1.md`; its findings are unchanged and still true —
what changed is the oracle design, because revision 1's suite was measured to be
fakeable (section 2).

---

## 1. What this file claims

| Claim | Evidence |
| --- | --- |
| The suite passes 6/6 against a host that really isolates providers | `THROTTLER_BLAST_TARGET=reference` → 6 passed (~5.1 s) |
| The suite fails against today's unified ingress, and says which provider leaked | `THROTTLER_BLAST_TARGET=current` → 5 failed, 1 passed (~7 s; 6.99 / 7.18 / 7.32 s across three runs) |
| A dishonest adapter can no longer pass by asserting its own health | lying adapter, `THROTTLER_BLAST_TARGET=rebuild` → 2 failed, 4 passed (was 5 passed / 1 failed in v1) |
| Each test can run alone, offline, loopback only | no test reaches a host outside `127.0.0.1`; fake upstreams bind ephemeral loopback ports |

"Today's ingress" is the checkout at `c966774`, started in-process by the suite
via `ingress.build_app()` with `THROTTLE_UPSTREAM` pointed at fixture upstreams.
Nothing outside the process is touched: the report file and the lanes document
live in a per-test `tmpdir`.

---

## 2. Why revision 1 was replaced

Revision 1 was reviewed adversarially (slice 09) and lost:

1. **Adapters graded themselves.** `metrics()`, `history()`, `lane_state()` and
   `board_rows()` were adapter methods with no independent expectation, so an
   adapter that returned invented numbers passed the tests that read them.
   Measured: a lying adapter passed **5 of 6** invariants.
2. **Invariant 5 could never fail on a whole-document board.** The test wrote a
   board, asked the adapter for rows, then compared totals the adapter itself had
   just produced; its second half was unreachable after an early abort — dead
   code in the only test that claimed attribution.
3. **Invariant 3 was vacuous.** It asserted a lane goes closed on credential
   death, but the current ingress never records such a death
   (`ingress.py:1348` is the only `_set_lane_state(open_=False)` call, and its
   detail is `"saturated"`). The test passed for the wrong reason and could not
   distinguish "contained" from "ignored".
4. **Fixture errors looked like leaks.** A missing 429 wall surfaced as an
   isolation assertion failure, which is how a suite earns the right to be
   ignored. v2 separates them: `Failed: fixture error: …` for a broken fixture,
   `AssertionError: …` for leak evidence.
5. **Stale citations.** v1 pinned `e4c3ffd`; the checkout is now `c966774`.
   The citations still resolve, and `minimax.py`, absent at `e4c3ffd`, exists at
   `c966774`. All line numbers below are re-verified at `c966774`.

---

## 3. The adapter contract

The suite never reads the gateway's internals. It asks a fixed set of questions
and decides whether the answers are consistent with **fixture-owned truth** — the
upstreams it controls.

| Method | Question | Oracle that can catch a lie |
| --- | --- | --- |
| `start()` / `stop()` | bring the host up on loopback | must answer `GET /health` |
| `request(provider, role, body, timeout)` | send one client turn to a provider | status/body come from the fake upstream |
| `pin_slot_bound(provider, n)` | hold n slots open at a provider | fixture counts arrivals, so a real wall must produce refusals |
| `keep_provider_open(provider)` | stream one long response | fixture counts in-flight and max concurrency |
| `lane_identity(provider)` | which code generation serves the lane | fixture keeps its own per-provider generation counter |
| `lane_state(provider)` | is the lane open or broken | fixture knows which status it returned |
| `metrics(provider)` / `history(provider)` | per-provider counters | fixture counts every arrival and every failure it emitted |
| `apply_provider_module(provider)` | deploy one provider's module | fixture sees whether a new generation arrived |
| `publish_report(rows, broken=…)` / `board_rows()` | what the operator board shows | fixture writes the malformed row itself |

Three targets:

- `current` (default) — today's unified ingress (`CurrentIngressHost`).
- `reference` — a reference double: two fully separate segments with separate
  report files. It must pass; it is the suite's positive control.
- `rebuild` — whatever module `THROTTLER_REBUILD_MODULE` names, expected to
  expose `build_harness(upstream_urls)`.

`current` pins each provider to a distinct overridable role (`judge` for A,
`bulk` for B) because the ingress only honours that header for those two roles
(`routing.py:677`, `ingress.py:134`); a shared role lets the router pick a lane
and the fixture stops addressing a provider at all.

---

## 4. The six invariants

Each test is named after its invariant and prints both providers in its failure
message. Below: fixture, action, assertion, and the message shape.

### I1 — `test_a_429_tpm_wall_on_one_provider_does_not_change_another_providers_latency_or_slots`

- Fixture: A holds 4 slots open; B streams; then A's upstream starts returning
  `429` with `retry-after` and a TPM body.
- Action: keep driving B while A is walled; measure B's concurrent in-flight
  maximum and its latency.
- Assertion: A's wall actually reached its upstream (`refusals > 0`), B's
  `max_inflight` stays at its own bound, and B's latency stays inside the
  fixture's own service time.
- Failure: `anthropic's 429 TPM wall cut kimi's concurrency from 4 to 2; the
  slots anthropic holds are kimi's slots`.

### I2 — `test_provider_crash_midstream_does_not_disturb_another_providers_stream`

- Fixture: A aborts one stream after 2 chunks with an RST; B streams 12 chunks.
- Assertion: B receives every chunk, in order, and its connection is not reset;
  A's aborted stream is reported aborted.
- Failure: `anthropic's mid-stream crash truncated kimi's stream at chunk 3 of
  12; one process death is visible in another provider's bytes`.
- This is the one test that passes on today's host: an aiohttp per-request
  forward already contains a single upstream RST. It stays as a regression gate
  for the rebuild, not as evidence of isolation.

### I3 — `test_expired_credential_on_one_provider_does_not_fail_another_provider`

- Fixture: A's key is expired — its upstream answers `401` (3 times); B is
  healthy.
- Assertion: B's requests all succeed **and** A is marked broken; otherwise the
  test cannot tell containment from silence.
- Failure (today): `anthropic's expired credential (401 on 3 requests) was never
  recorded: the host still reports anthropic as 'ok'. The containment test above
  cannot distinguish 'contained' from 'ignored' until the verdict lands on
  anthropic only`.
- Code fact behind it: `ingress.py:1348` is the only lane-closing call and fires
  on `saturated`; `401/402/403` never close a lane, and
  `forwarding.note_upstream_auth` (`forwarding.py:299`, called at `:374`)
  belongs to the gateway's own credential logic, not to ingress lane state.

### I4 — `test_bad_deploy_of_one_provider_module_does_not_restart_another_provider`

- Fixture: record A's and B's code generation and identity; deploy a module for
  A that cannot start; re-read both identities and stream B.
- Assertion: A's identity changed (the deploy happened), B's did not, and B's
  in-flight stream survived.
- Failure (today): `deploying a broken module for anthropic killed kimi's
  in-flight request: status=None error='ClientConnectionError: Connection
  closed' (apply raised None); anthropic's deploy is not contained`.
- Second failure shape: `anthropic's deploy did not take effect (lane identity
  unchanged: …); a no-op apply is not a deploy and cannot prove containment` —
  this is what catches a lying adapter.

### I5 — `test_provider_metrics_and_history_carry_only_their_own_traffic`

- Fixture: drives a known mix (A: 5 turns, 5 failures; B: 2 turns, 0 failures).
- Assertion: `metrics` and `history` for A report exactly A's numbers and for B
  exactly B's, with `attributed_to_lane` true — one shared number cannot satisfy
  both.
- Failure (today): `no per-provider metric attribution:
  anthropic={'served': 47, 'errors': None, 'decisions': None,
  'attributed_to_lane': False}, …; anthropic's 5 failures and kimi's 2 successes
  are one host-wide number`.
- Code facts: one ring for every provider (`history.py:80`, `Point` at `:56`),
  one dashboard document written whole and read whole (`lanes.py:552`).

### I6 — `test_broken_provider_is_reported_broken_without_hiding_another_provider`

- Fixture: A's row is deliberately malformed (its `plan` is a number, its
  meters are junk); B's row is valid.
- Assertion: the board still shows A, marked broken with a reason, and shows B
  healthy — degraded must not mean invisible, and one bad row must not take the
  other rows with it.
- Failure (today): A is rendered `status: ok`, `plan: ''` — the operator sees a
  healthy-looking provider whose dependency is unproven, which is worse than a
  missing row.
- Code facts: the reader parses a single document and normalizes per row
  (`lanes.py:503`, `:552`); `lanes.py:486` reads `intervalSeconds` and
  `desktop_report.py:62` writes `generatedAt` as `%Y-%m-%dT%H:%M:%SZ` — the
  fixture now writes both in the real writer's shape, so a fixture bug cannot
  masquerade as a lane defect.

---

## 5. Measured results

Run from the repo root with a scratch virtualenv (section 7):

    THROTTLER_BLAST_TARGET=reference  pytest out/test_blast_radius.py -q  → 6 passed (5.14 s)
    THROTTLER_BLAST_TARGET=current    pytest out/test_blast_radius.py -q  → 5 failed, 1 passed (~7 s, three runs)
    THROTTLER_BLAST_TARGET=rebuild THROTTLER_REBUILD_MODULE=lying_blast_host
                                                                          → 2 failed, 4 passed (6.72 s)

Current-target failures, verbatim (each names both providers):

    I1 anthropic's 429 TPM wall cut kimi's concurrency from 4 to 2; the slots anthropic holds are kimi's slots
    I3 anthropic's expired credential (401 on 3 requests) was never recorded: the host still reports anthropic as 'ok'
    I4 deploying a broken module for anthropic killed kimi's in-flight request (ClientConnectionError: Connection closed)
    I5 no per-provider metric attribution: anthropic={'served': 47, 'errors': None, …}, kimi={'served': 47, …}
    I6 anthropic's malformed row was not reported broken for anthropic: row={… 'status': 'ok', 'plan': '' …}

I2 passes on today's host by design (see I2 above).

The rebuild is expected to invert I1, I3, I4, I5 and I6 and keep I2 green. The
rebuild's adapter is the only file that has to change.

---

## 6. What the suite still cannot prove

A dishonest adapter that also lies *consistently* still passes 4 of 6:

- I3 passes if the adapter hardcodes "A is broken".
- I5 passes if the adapter hardcodes the per-provider totals the fixture drove.
- I6 passes if the adapter keeps an in-memory board instead of a file.
- I2 passes because per-request relay is genuinely contained today.

It fails I1 (shared slots are measured from the fixture's own concurrency) and
I4 (a no-op deploy is caught by the fixture's generation counter). Closing the
rest needs the fixture to inject a per-request nonce that must reappear in
metrics, history and the published report — a liar would then have to read
fixture memory. Tracked as follow-up; not claimed by v2.

The suite is also blind to what it cannot drive: a lane that misbehaves only
under multi-hour queue buildup, and operator actions (kill, restart,
`systemctl stop` of one unit) that are not expressed as a deploy.

---

## 7. How to run

    cd /home/notroot/Documents/Code/yolo-labz/anthropic-throttle-proxy
    UV_PROJECT_ENVIRONMENT=$TMPDIR/blast-venv uv sync --frozen --offline --group dev
    THROTTLER_BLAST_TARGET=current $TMPDIR/blast-venv/bin/python -m pytest \
        /home/notroot/.local/state/throttler-rebuild/out/test_blast_radius.py -q

The suite needs no network and writes only inside a `tmpdir`. The repo stays
untouched (no `.venv` in the checkout; no bytecode: `PYTHONDONTWRITEBYTECODE=1`).
Each test is independent and can be selected with `-k`.

---

## 8. What the failures say about the current design

Five of six invariants fail today, and all five are structural, not bugs:

1. **One code path, one process.** `ingress.py:291` builds `LANES` once at
   import; every provider is served by the same handlers, so "deploy provider A"
   is "restart the process" — the measured kill of kimi's in-flight request is
   the process going away.
2. **One credential dimension.** `forwarding.note_upstream_auth` is host-wide,
   and ingress never closes a lane on `401/403/402`; an expired key keeps taking
   traffic while the rest of the fleet is unchanged.
3. **One slot accounting.** A single limiter and a single queue serve every
   provider; a wall on A consumes slots B needs.
4. **One observation channel.** Metrics are process-local, history is one ring,
   and the operator board is one document — attribution is impossible by
   construction, not by omission.
5. **One failure mode for degraded data.** A malformed lane row is normalized
   into a healthy-looking row rather than reported broken.

The reference double in this file shows the shape a rebuild needs in order to
pass: per-provider segment, per-provider limiter and queue, per-provider report
file, per-provider code generation.

---

## 9. Handover

- Run it before touching the rebuild: `current` must show 5 failed / 1 passed.
- Run it against the rebuild with `THROTTLER_BLAST_TARGET=rebuild
  THROTTLER_REBUILD_MODULE=<module>`; the module only needs
  `build_harness(upstream_urls)`.
- Keep `reference` green: it is the suite's own control — if it ever fails, the
  suite is wrong, not the host.
- Follow-ups: (a) fixture-side nonce to close the remaining four self-report
  escapes; (b) an operator-action test (kill one lane unit) once the rebuild has
  units; (c) the slice-09 invariant 7 (a lane crash-looping 100 times must not
  disturb a sibling stream) — today's host cannot express it, and the Elixir
  scaffold fails it at round 96.
