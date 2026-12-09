# Slice 02 — lane coupling, and the three rows that are cross-provider (08/12/2026; scoped 09/12/2026)

Analysis against `/home/notroot/Documents/Code/yolo-labz/anthropic-throttle-proxy`,
read-only, checkout HEAD `e4c3ffd` (#158). Every claim below cites `file:line` from
that tree. Test file: `out/test_coupling_evidence.py` (run command and
counterfactual in §3).

**Line-number caveat.** The declared base `c966774` (#159) is the child of #158: it
adds `src/anthropic_throttle_proxy/minimax.py` (762 lines) and shifts `proxy.py` by
**+2…+93** lines — minimum at `_Counters` (752 → 754), maximum at `metrics`
(9313 → 9406); `_aggregate_drain` (8447 → 8538) and `health` (8880 → 8971) are +91.
No other file cited here differs between the two. Citations below are from the #158
tree; on #159 read the symbol, not the number. Symbol anchors on #159:
`_Counters` 754, `_aggregate_drain` 8538, `_admission_bearers` 8727,
`_admission_gate_closed` 8783, `quiesce` 8832, `health` 8971, `metrics` 9406.
(The first draft said "+67…+93"; +67 was never measured — the floor is +2.)

Scope note, stated before the rows: on the desktop each lane runs its own
`throttler-gateway` process (unit per lane, own port, own `XDG_STATE_HOME` —
`~/NixOS/modules/home/zai-throttle-proxy.nix:16-19`,
`deepseek-throttle-proxy.nix:43-46`). The couplings below are therefore of two
classes, and each row says which:

- **P — in-process.** Real today for anything a single process serves: all
  bearers/accounts of one lane, both Z.AI protocols behind one port
  (`zai-throttle-proxy.nix` `upstream` description: "Keeping both behind this one
  process makes them share the same per-key semaphore"), and the ingress tier,
  which routes **all** providers from one process (`ingress.py:291`, `1709-1722`).
- **U — unit-level.** Reaches across provider processes on one host: one Nix pin,
  one rebuild, one activation, one shared runtime file.
- **X — cross-provider today.** Exactly three, measured 09/12/2026 01:45 BRT: the
  shared pin/deploy unit (§1.10), the ingress router (§1.11), and the cross-process
  lane report read (§1.5, file half). **No other row is cross-provider today.**
  Each lane is its own unit, port and `XDG_STATE_HOME` (`systemctl --user show -p
  Environment`: :8765 → `api.anthropic.com`, :8766 → `api.z.ai`, :8773 →
  xiaomimimo, :8770 and :8774 → opencode, :8794 → minimax via a wrapper launcher),
  and the only process that serves more than one provider is the ingress, which
  touches none of the shared objects below (`grep -cE
  "usage_ledger|FairBearerLimiter|bearer_limiters" src/anthropic_throttle_proxy/ingress.py`
  → `0`).

The rebuild target (one structure per provider) has to close class P inside a
process and class U at the deploy boundary; class X is closed at the ingest split,
not by the per-lane work. Rows marked P describe a **merged-lane** design: they
become cross-provider the moment one process serves two providers, which today is
the ingress tier and nothing else.

## 1. Every place one lane's outcome mutates state another lane reads

Read every row as *within one lane today* (P), *across lanes only after a merge*
(still P, named here because the ingress is a merge), or *across lanes today* (X).
On the desktop each provider has its own process, so a P row is a coupling between
the bearers and accounts of a single lane: real, and the reason a lane's own queue
is unfair to itself, but not a path by which Anthropic's wall reaches GLM. The three
X rows are that path.

### 1.1 AIMD live ceiling — per-bearer counter, process-global parameters (P/U)

- **Shared object:** `config.bearer_limiters` (`config.py:806-810`, one dict for
  the process) and the module globals `config.MAX_CONCURRENT` (`config.py:27`),
  `config.AIMD_MIN` / `AIMD_DECREASE` / `AIMD_RAMP_AFTER` (`limiter.py:954`,
  `974`, `1151-1155`).
- **Mutator:** `config._set_max_concurrent` (`config.py:915-917`) →
  `_schedule_existing_limiter_retune` (`config.py:847-869`) →
  `limiter.retune_existing_limiters` (`limiter.py:427-432`), which iterates
  **every** entry of the registry → `_retune_limiter_hard_max` (`limiter.py:398-425`).
  Same path for `AIMD_MIN` (`config.py:929-932`) and `AIMD_INITIAL_CONCURRENT`.
- **Reader:** `FairBearerLimiter.max_concurrent` / `.hard_max` inside every
  bearer's dispatch (`limiter.py:182-184`, `954`), then queue-depth admission
  (`proxy.py:8616`).
- **Effect on the other bearer of the same lane:** the ceiling itself is per-bearer
  (a 429 on one Anthropic account shrinks only that account's limiter — good), but
  the *knob* is not per-bearer: `/ui/config` has one `MAX_CONCURRENT`, so an
  operator tightening one walled bearer collapses every sibling bearer's live cap in
  the same process. Across providers this holds only in a merged process.
  Demonstrated: `test_one_knob_retunes_every_provider_limiter`.
  Demonstrated: `test_one_knob_retunes_every_provider_limiter`.

### 1.2 `bearer_limiters` / `bearer_state` — one registry, one lock (P)

- **Shared object:** `config.bearer_limiters`, `config.bearer_state`
  (`config.py:806-810`), `bearer_limiter_lock` (`limiter.py:1802-1848`).
- **Mutator:** `_get_bearer_limiter` (`limiter.py:1802-1848`) allocates under the
  one lock and seeds `bearer_state[bid]`; counters mutate in
  `proxy.py:768-824` (`_Counters.enqueue/enter_inflight/exit_inflight`), and
  those write the *process* totals `state["inflight"]` / `state["queued"]`
  (`proxy.py:801-819`).
- **Reader:** `/__throttle/health` (`proxy.py:8925-8930`), `/__throttle/admission`
  (`_admission_bearers`, `proxy.py:8639-8653`), `/metrics`
  (`proxy.py:9313-9326`, `M_INFLIGHT`/`M_QUEUED` are unlabeled process gauges set
  at `proxy.py:807-819`), and the meter recorder
  (`proxy.py:9414`, `meter_recorder_context(lambda: config.bearer_state)`).
- **Effect:** health latency is a sum over every bearer's `snapshot()`; invariant
  #4 requires <50 ms and Dokku kills the container at 5 s (`CLAUDE.md` invariant
  #4). One bearer with a deep queue lengthens the answer for every other bearer in
  that process — one lane's own seats, since no process mixes providers, and the unlabeled `inflight`/`queued` gauges attribute the sum to
  nobody. Both dicts are in-memory module globals with no persistence
  (`config.py:806-810`; only the Retry-After map is persisted,
  `limiter.py:352-368`), so any restart that isolates a lane at the unit level
  still discards every sibling's counters when they share a process.

### 1.3 Fair queue — per-bearer queues, one process-global pacer (P)

- **Shared object:** `pacing._dispatch_lock` + `pacing._last_dispatch_ts`
  (`pacing.py:18-19`; mutators `pacing.py:22-40`), bound once in `main()` (`proxy.py:9394-9395`).
- **Mutator:** `_pace_dispatch` sets `_last_dispatch_ts` on every upstream POST.
- **Reader:** every dispatch path that awaits `_pace_dispatch` before sending
  (`pacing.py:3` says it plainly: "A single rate limiter across all bearers").
- **Effect (same process only):** bearer A's POST rate subtracts directly from
  bearer B's. At `THROTTLE_MIN_DISPATCH_GAP_MS=250` (a value the operator can set
  per host) A can hold B to 4 POST/s regardless of B's own headroom. On the desktop
  A and B live in different units, so nothing is shared today; the coupling appears
  the moment one process serves both, which is the merged design the rebuild must
  not create. Demonstrated: `test_global_pacer_serializes_two_providers`.
- **Already mitigated:** the queueing itself is per-bearer
  (`limiter.py:795-800`, `820-843`), so A's backlog does not sit in B's queue —
  only the dispatch cadence is shared, and only inside one process.

### 1.4 Queue-depth admission — one aggregate verdict over mixed bearers (P)

- **Shared object:** the `drains` list built by iterating every usable bearer
  (`proxy.py:8582-8616`).
- **Mutator:** none — the estimator *reads* every bearer's live depth/samples.
- **Reader:** `_aggregate_drain` (`proxy.py:8447-8500`), published as
  `queue_admit_max_depth` / `admits_new_client` (`proxy.py:8616-8632`) and
  consumed by admission clients.
- **Effect:** depth is summed across bearers and the published service time is
  "the SLOWEST bearer's" (docstring `proxy.py:8452-8453`). A slow bearer therefore
  lowers the advertised admission depth for every other bearer of that same lane in
  that process. No live process mixes providers, so this is a per-lane coupling
  today; it becomes a cross-provider one only in a merged-lane design.

### 1.5 Admission gate and plan-admission file (P/U)

- **Shared object (in-process):** `_admission_closed` module global
  (`proxy.py:8686-8700`), set by `POST /__throttle/quiesce` (`proxy.py:8741-8761`)
  and cleared by `/__throttle/resume` (`proxy.py:8764-8768`), read by
  `_admission_gate_closed` on every arrival.
- **Shared object (cross-process file):** the lane report
  `$XDG_RUNTIME_DIR/throttle-lanes.json` (`lanes.py:95-101`, reader `lanes.py:552-585`),
  read by `lanes.plan_meter_used_percent` (`lanes.py:665-689`) through
  `_plan_lane_has_headroom` (`proxy.py:5131-5155`, called at `proxy.py:5116`,
  `5164`, 5197 (`plan_meter_used_percent`) and 5288 (`_plan_lane_has_headroom`); on #159: defined 5198, `plan_meter_used_percent` called at 5183, 5231, 5264, and the function itself at 5355).
- **Effect (in-process half):** a drain/close aimed at one lane's listener refuses
  **every** arrival on that listener until `resume`. That is one lane's own traffic.
- **Effect (file half, measured at both ends of the window):** a headerless 429 is
  classified "budget" (full pause) when the lane's row is missing or stale, and with
  no exact-bearer binding the code falls back to "every sibling must be fresh and
  below the line" (`proxy.py:5143-5147`). At 09/12 00:14 BRT the producer was dead,
  so the file did not exist and every lane sat in the "missing row" branch — the
  coupling was total, not conditional. At 01:30 BRT the producer had been repaired by
  a new generation (`/run/user/1000/throttle-lanes.json`, 2 428 B, 6 lanes,
  refreshed every 900 s by `throttle-lanes.timer`), so the coupling is now
  conditional on freshness. Both states are recorded because the row's truth depends
  on which one holds, and it is the only cross-process file the hot path reads.
- **Already mitigated:** `METER_BINDINGS` gives exact-bearer classification and
  is required when set (`proxy.py:5136-5142`); unset, the coupling is live.

### 1.6 `config.state` and the runtime override store (P/U)

- **Shared object:** `config.state` dict (`config.py:760-801`; the auth verdict
  `upstream_auth_ok/error/last_check` is one flag for the whole process —
  `forwarding.py:316-326`), `RUNTIME_OVERRIDES` (`config.py:895`), one
  `OVERRIDES_FILE` per instance (`config.py:873`), reloaded at boot
  (`proxy.py:9389`, `config.load_overrides` `config.py:1589`).
- **Mutator:** `/ui/config` `POST` (`ui/routes.py:1538`) and `POST /ui/config/reset`
  (`ui/routes.py:1633`) → the `_set_*` functions (`config.py:915-990`).
- **Reader:** every hot path via attribute access (`config.MAX_CONCURRENT`,
  `config.state["upstream_auth_ok"]` at `forwarding.py:316-326`).
- **Effect:** one override write is process-wide by construction (there is no
  per-provider key), and `upstream_auth_ok` conflates "this process's upstream
  key is dead" with every bearer served by it. Per-lane processes isolate this
  today; one process serving two providers (ingress-style) does not.

### 1.7 Prometheus registry (P)

- **Shared object:** `metrics.REGISTRY = CollectorRegistry()` (`metrics.py:62`),
  one per process, injected into every counter/gauge (`metrics.py:67-140`).
- **Mutator:** every `M_*.labels(bearer=bid).set(...)` (e.g. `proxy.py:808`,
  `819`, `5647`, `5682`; `limiter.py:423`, `1842`).
- **Reader:** `GET /metrics` → `generate_latest(REGISTRY)`
  (`proxy.py:9313-9326`).
- **Effect:** one scrape renders every provider's series from one lock-free
  snapshot; an unbounded label value from one provider (a bearer id, a client id)
  raises cardinality and scrape cost for all, and a scraper timing out on A never
  gets B's series either. `M_INFLIGHT`/`M_QUEUED` carry no `provider` label at
  all (`proxy.py:807-819`), so dashboards cannot tell whose load it is.

### 1.8 Usage ledger (P)

- **Shared object:** module globals `_queue: queue.Queue(maxsize=4096)` and one
  `_writer` thread (`usage_ledger.py:85`, `169-177`, created in `_enqueue`
  `421-428`); one file, one-generation rotation (`usage_ledger.py:84`,
  `453-460`).
- **Mutator:** `record()` → `_enqueue` (`usage_ledger.py:360-434`) from every
  response path.
- **Reader:** the offline warehouse/correlator reading `usage-ledger.jsonl`
  (`usage_ledger.py:199-201`).
- **Effect:** a burst from provider A fills the only queue; provider B's rows hit
  `queue.Full` and are counted `dropped` (`usage_ledger.py:430-433`) — B's usage
  silently vanishes from the ledger. Rotation replaces the shared file, so a
  burst near the 64 MiB cap truncates history for every provider at once.
  Demonstrated: `test_one_ledger_queue_drops_the_other_provider_row`.

### 1.9 Prospective plan admission (P)

- **Shared object:** one `PersistenceOwner` per process
  (`prospective_runtime.py:193-197`), whose executor is
  `ThreadPoolExecutor(max_workers=1, thread_name_prefix="prospective-owner")`
  (`prospective_admission.py:167`), with one `max_pending` budget (`146`) shared
  by every `Scope` (`prospective_admission.py:42-58`), i.e. every
  (upstream, account, model) triple of every provider.
- **Mutator:** `reserve()`/`check_and_debit()` for any scope queues work on that
  single worker (`prospective_admission.py:225-245`).
- **Reader:** the same owner's `pending`/fault verdict for all scopes
  (`prospective_admission.py:139-150`), surfaced to the hot path by
  `prospective_runtime.py:369-430`.
- **Effect:** one slow fsync for provider A's scope delays provider B's
  reservation (they share the single worker and the pending bound), and
  `_fault.set()` on any worker exception degrades every scope at once
  (`prospective_admission.py:169-176`, `prospective_admission.py:29-40`).

### 1.10 The single deployable unit (U)

- **Shared object:** one Nix derivation
  `pkgs.callPackage ../../pkgs/throttler-gateway {}`
  (`~/NixOS/modules/home/throttler-gateway.nix:57`, reused verbatim by
  `zai-throttle-proxy.nix:16`, `deepseek-throttle-proxy.nix:43`,
  `mimo-throttle-proxy.nix:14`), pinned once by
  `~/NixOS/pkgs/throttler-gateway/default.nix:1077` (`rev`) and `:1083` (`hash`);
  on the central tier one web process (`Procfile:1`, `web: throttler-gateway`).
- **Mutator:** a pin bump (`git revert`/version change) + `nixos-smart-switch`.
- **Reader:** every lane unit's `ExecStart = "${proxyScript}/bin/throttler-gateway"`
  (`~/NixOS/modules/home/throttler-gateway.nix:687`).
- **Effect:** one bad pin breaks every provider's binary on the host at once; one
  activation restarts every lane, dropping in-flight streams and cold-starting
  every limiter into `require_retry_probe` probation (`limiter.py:871-872`).

### 1.11 Ingress — the multi-provider router itself (P)

- **Shared object:** `LANES` (`ingress.py:291`), `lane_state`
  (`ingress.py:331-333`), one health loop (`ingress.py:1638-1674`), one
  `aiohttp.ClientSession` for all forwards (`ingress.py:1677-1684`), one
  `CooldownTable` (`ingress.py:216`) and one candidate table for `rank`
  (`ingress.py:248-290`).
- **Mutator:** `_set_lane_state` (`ingress.py:716`), `_active_observe`
  (`ingress.py:233-245`), `_poll_one_lane` (per-lane, gathered at `1638-1640`).
- **Reader:** `select_lane` / `_select_open_lane` (`routing.py:459-480`,
  `ingress.py:316-333`), `_active_pick` (`ingress.py:248`).
- **Effect — this is the intended one and it is exactly what the rebuild must
  remove:** with `deepseek` closed, `bulk` traffic is served by `kimi`, then
  `glm` (`routing.py:120-125`), with no client opt-in — provider A's rate wall is
  paid for by provider B's allowance. Demonstrated:
  `test_closed_provider_spills_load_onto_a_sibling`. Secondary: one shared
  connector pool (default 100 connections) means A's slow streams delay B's
  forward even though the health poll itself is concurrent
  (`ingress.py:1677-1684`).

## 2. What the code already fixed (do not re-fix, do not claim as still broken)

- Per-bearer limiter (PR #562/#573) — a 429 shrinks one bearer only
  (`config.py:802-807`).
- Exact-bearer meter binding (`proxy.py:5136-5142`) — a sibling's fresh headroom
  no longer clears another bearer's budget wall; required when configured.
- Per-(lane, credential) cooldown keys (`active_routing.py:120-140`) — a cooling
  candidate sorts last instead of hiding siblings (`active_routing.py:168-214`).
- Per-lane state roots on the desktop (`XDG_STATE_HOME`,
  `zai-throttle-proxy.nix:18-19`) — overrides/retry-after/ledger do not cross
  lanes today.
- The **bind address** is not per-lane state: `:8765` binds `0.0.0.0`
  (`THROTTLE_HOST=0.0.0.0`; `ss -ltn` → `0.0.0.0:8765`) while every other lane
  binds `127.0.0.1`. The lane that owns `/ui`, the ledger and the
  owned-credential path is reachable from the LAN and the tailnet. That is an
  exposure, not a lane coupling, and it is one reason this lane is last in the cut
  order (03 §0).

Every remaining row in §1 is a *process-global* object, the shared unit, or a
cross-process file; none of them has a per-provider key.

## 3. The runnable check

`out/test_coupling_evidence.py` — four tests, no network, all PASS on this tree:

```
cd /home/notroot/Documents/Code/yolo-labz/anthropic-throttle-proxy
PYTHONPATH=src:tests python -m pytest \
  /home/notroot/.local/state/throttler-rebuild/out/test_coupling_evidence.py \
  -q -p no:cacheprovider
# ....  4 passed
```

Run against `/nix/store/q4gmsczdjq7far0vza638byqgymsg07p-python3-3.14.7-env`
(aiohttp 3.14.3, pytest 9.1.1, jinja2, pyyaml, prometheus-client). It imports the
repo's own `tests/conftest.py` fixtures (`proxy_admission_state`,
`_isolate_retry_after_state_file`) because the file lives outside the suite's
rootdir; nothing is written into the checkout.

| test | coupling | today (shared) | isolated design |
|---|---|---|---|
| `test_global_pacer_serializes_two_providers` | §1.3 | 2 dispatches ≥ 0.40 s | ~0.00 s → assertion fails |
| `test_one_knob_retunes_every_provider_limiter` | §1.1 | both `hard_max == 1` | sibling stays 4 → fails |
| `test_one_ledger_queue_drops_the_other_provider_row` | §1.8 | `dropped + 1` | no drop → fails |
| `test_closed_provider_spills_load_onto_a_sibling` | §1.11 | `kimi`, then `glm` | `None` (own refusal) → fails |

Counterfactual measured on the same machine (per-provider structures, same
assertions): pacer `0.200 s` (A's own gap only), Kimi cap stays `4`, ledger
`dropped=0`, `select_lane=None`. All four flip to FAIL, which is the "before"
property the rebuild must invert.

Caveat, stated rather than hidden: tests 1–3 are *structure* proofs (shared lock,
shared registry, shared queue) and are deterministic; test 4 is a *policy* proof
(the spill is by design, `routing.py:120-125`), so it will keep failing until the
chain is scoped per provider or the spill becomes an explicit client opt-in.

## 4. Invariants the rebuild must satisfy, one line each, with the assertion

Framing note: items 1–5, 7–8 and 10–12 are already satisfied *across lanes* today by
process separation. They are invariants for a **merged** process (the ingress tier),
not defects to fix in the per-lane units. Two-provider phrasing below describes that
target architecture.

1. **Per-provider limiter registry.** Writing a ceiling for provider A leaves B's limiter untouched — assert `A.hard_max == 1 and B.hard_max == 4` after one A-scoped write.
2. **Per-provider dispatch cadence.** Two dispatches on different providers never serialize — assert elapsed of two concurrent dispatches `< MIN_DISPATCH_GAP_S` (0.2 s today; must be `<0.2`).
3. **No silent spill.** A closed provider refuses its own role traffic instead of spending a sibling's allowance — assert `select_lane(role_of_A, state_with_A_closed) is None` unless the request carries an explicit overflow opt-in.
4. **Per-provider queue-depth admission.** A's depth is not summed into B's verdict — assert B's `admits_new_client` is `True` while A is saturated and B is idle.
5. **Scoped admission close.** `quiesce(A)` leaves B's arrivals admitted — assert B's arrival returns 200 while A's returns the named 503.
6. **Attributable telemetry.** Every series carries a `provider` label and B's `/metrics` contains zero series from A — assert `set(label_values("provider")) == {"B"}` on B's scrape and `M_INFLIGHT` is labeled.
7. **Per-provider ledger drop accounting.** Saturating A's queue never increments B's `dropped` — assert B's counter unchanged and B's row present in B's file.
8. **Scoped plan-admission faults.** A fault in A's owner leaves B's reservations succeeding — assert B's `reserve()` returns a ticket while A raises `OwnerFaulted`.
9. **Crash isolation.** Restarting A's unit leaves B's in-flight streams alive — assert B's stream still completes and B's `/__throttle/health.build` is unchanged after A's restart.
10. **Per-provider override store.** An override written for A leaves B's effective knobs at its ENV defaults — assert `B_effective(MAX_CONCURRENT) == ENV_DEFAULT` after `POST /ui/config` on A.
11. **Deploy isolation.** Bumping A's pin does not rebuild or restart B's binary — assert B's unit start time and `build` digest are unchanged across A's activation.
12. **Per-provider plan evidence.** A's stale lane report cannot turn B's headerless 429 into a budget pause — assert B classifies "concurrency" with A's row removed.

Each assertion is checkable with the same four-test harness: the first two are
already written (`test_global_pacer_serializes_two_providers`,
`test_one_knob_retunes_every_provider_limiter`), the rest map 1:1 onto the rows
in §1.

---

## 5. Revision note (slice 10, 09/12/2026)

Changes: the H1 and §1 title no longer claim cross-provider reach for rows that are per-lane; a class X was added naming the three couplings that really are cross-provider; §1.1, §1.4 and §1.5 were rewritten to say which side of the merge they describe; §1.5's file half now records both measured states (producer dead at 00:14, live at 01:30) instead of one; §4 gained a framing note; the shift range was corrected. §2 records that :8765 binds `0.0.0.0` while every other lane binds loopback — an exposure of the lane that owns `/ui` and the ledger, not a lane-to-lane coupling (detail in 03 §0).

One review point about 02 was itself imprecise: the corrected shift ceiling is +93 (`metrics`), not +91.
