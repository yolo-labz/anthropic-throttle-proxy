# Slice 06 — the 28 open THRVIZ rows, mapped to production reality

Read on 09/12/2026 00:07-00:15 BRT (wednesday). Register: /home/notroot/Documents/Notes/1. Projects/Throttler/evidence/2026-12-05-project-audit/observatory-register.csv (39 rows, 11 accepted, 28 open).
Repo: anthropic-throttle-proxy at e4c3ffd0 (HEAD), read-only. No edits, no network, no credentials.
Checked, not assumed: 1264 observatory/thrviz tests pass (47.17 s); the 6-file acceptance batch passes (172 tests, 4.14 s); live unit environment read with systemctl show; the three production source files stat-ed.

## Verdict definitions (fixed for this document)

- READY — the remaining work is code plus a runnable acceptance check. No new data source, no owner decision, no open dependency.
- DATA — needs a warehouse cut or an admitted producer receipt that does not exist yet.
- DECISION — needs Pedro (owner policy, retention, integration choice); no amount of code settles it.
- BLOCKED-ON-ROW — its own dependency list contains a row that is still open. The binding constraint is that row, not this one.

## The finding that governs the whole register

The Observatory's four historical views are **pure projectors**: they accept already-admitted evidence and refuse to read, probe, infer or join anything themselves (observatory_investigate.py:1, observatory_flow.py:1-5, observatory_latency.py:1-6, observatory_replay.py:1-7, observatory_health.py:1-8, observatory_forecast.py:1-7, observatory_marginals.py:1-6, observatory_generation.py:1-7, observatory_interval_coverage.py:1).

Their one production input slot is empty, and the source says so in plain words:

    routes.py:1810-1813
    # Only a trusted in-process owner may bind this. It is not a reader, auth grant,
    # or wire API; the installed application has no admitted provider for it yet.
    OBSERVATORY_INPUTS: web.AppKey[Callable[[Mapping[str, Any]], ObservatoryInputs]]

So today the page resolves every historical section from an empty ObservatoryInputs() (routes.py:1836-1841) except the one summary-backed path (routes.py:1902 -> observatory_runtime_inputs.py:29-67). Latency, period comparison, investigation timeline, replay, health states, forecast history and billing reconciliation all render their explicit empty state.

What production really has, verified at 00:12 BRT on 09/12:

| Source | State |
| --- | --- |
| usage-summary.v1 | PRESENT: 168 rows, coverage 02/12 23:49 to 09/12 23:49 BRT, generated 08/12 23:49 BRT, 23 min old at read time |
| api-credits.json | ABSENT (~/.local/state/throttle-lanes/api-credits.json missing) |
| lane report | ABSENT (/run/user/1000/throttle-lanes.json missing) |
| history ring | process-local only: THROTTLE_HISTORY_STATE is not set on the live unit |
| attempt capture | off: THROTTLE_ATTEMPT_ID_CAPTURE is not set, default off (config.py:543) |
| live panel | WORKS: /ui/observatory/live (observatory.py:426) projects process metrics, OAuth windows and freshness |

That single paragraph explains most of the 28: the code was built on 27-28/11 (git log: c20df4a constraints, 42d5ab4 forecast, e55fcfd coherent source cut) and the producer boundary was never filled.

## Summary

| Row | Verdict | Binding blocker |
| --- | --- | --- |
| 006 | DECISION | no issue/ownership mapping exists; the CSV is the only tracker |
| 007 | DATA | no accepted warehouse generation; gateway consumer is a flat JSON file, not the marts |
| 008 | DECISION | per-view freshness targets are a policy value, not a measurable fact |
| 009 | DATA | the only production source is one 7-day aggregate; no interval coverage exists |
| 010 | READY | persistence code exists and is unwired (THROTTLE_HISTORY_STATE unset) |
| 011 | DATA | no verified identity registry; pane labels are explicitly not keys |
| 013 | DATA | no multi-account production reconciliation exists |
| 014 | READY | 3 of 5 constraint kinds are never produced although their data is in-process |
| 015 | DATA | request/attempt capture disabled in production |
| 016 | DATA | no admitted histogram windows; only the live process histogram |
| 017 | DATA | one provider priced; no settled-billing evidence in-tree |
| 018 | DATA | coverage envelopes exist; the joined views they must wrap do not |
| 019 | READY | six health signals defined, none bound in production |
| 020 | BLOCKED-ON-ROW | 008, 013 and 018 are open |
| 021 | BLOCKED-ON-ROW | 009 and 018 are open |
| 023 | BLOCKED-ON-ROW | 020 and 021 are open |
| 024 | BLOCKED-ON-ROW | 008 and 009 are open |
| 026 | BLOCKED-ON-ROW | 017 is open |
| 027 | BLOCKED-ON-ROW | 007 and 011 are open |
| 028 | BLOCKED-ON-ROW | 015 is open |
| 029 | BLOCKED-ON-ROW | 016 is open |
| 030 | BLOCKED-ON-ROW | 011 and 013 are open |
| 031 | BLOCKED-ON-ROW | 009 and 026 are open |
| 032 | BLOCKED-ON-ROW | 011, 013 and 017 are open |
| 033 | BLOCKED-ON-ROW | 013 and 020 are open |
| 035 | READY | depends only on accepted 005 and 034 |
| 038 | READY | independent and incremental |
| 039 | BLOCKED-ON-ROW | final closeout after 001-038 |

Counts: 5 READY, 8 DATA, 2 DECISION, 13 BLOCKED-ON-ROW.


## Per-row map

### THRVIZ-006 — Establish real tracking, ownership and dependencies

Verdict: **DECISION**
Work (quoted): "Establish real tracking, ownership and dependencies". Dependencies: "Independent / incremental". Required evidence (quoted): "Verify existing LIVE THRTL; map every THRVIZ row to a real issue or explicitly linked existing issue, with actual assignee, dependencies, acceptance and evidence. Reuse the existing project."

Exists today: the register itself is the only tracker. The ids appear in-tree only as test names and one comment (tests/test_thrviz_014_rereview_n02.py:1, tests/test_thrviz_037_review.py, routes.py:984), so no issue link, assignee or acceptance record lives in the repository.

Blocker: missing decision (which project, which owner per row) plus a missing artifact: the CSV has no issue column (/home/notroot/Documents/Notes/1. Projects/Throttler/evidence/2026-12-05-project-audit/observatory-register.csv:1 has 7 columns, none of them an issue or assignee).

Smallest production change: none in code. Add an issue/assignee pair per open row, then keep them in the register.

Acceptance: no command can prove ownership. The check this row needs is a register assertion, for example one that fails while any open row has an empty issue field. That check cannot be written until the column exists.

### THRVIZ-007 — Connect the authoritative warehouse sources

Verdict: **DATA**
Work (quoted): "Connect the authoritative warehouse sources". Dependencies: "Independent / incremental". Required evidence (quoted): "Identify canonical marts/publications and supported read paths, record accepted generations/contracts, and verify the deployed consumer uses the intended integration. Reuse existing producers."

Exists today: a complete read-only warehouse path. scripts/token-usage-lake/research/rill/token-diet/rill.yaml:1-5 declares compiler rillv1, olap_connector duckdb over the Parquet mirror of a verified S3 generation. Five models: models/marts_fact_calls.sql:1-3 and models/marts_fact_meter_hourly.sql:1-3 read declared Parquet and cross-join marts_publication; models/marts_publication.sql projects generation, quality_verdict (Accepted/Rejected/Unknown) and observed_through in Recife time; models/marts_fact_tasks.sql:1-2 and models/marts_fact_points_hourly.sql. Builder marts.py:1-10 drops text-bearing columns by name, hashes every file (SHA-256 + MD5) and writes a manifest. serving.py:1-7 opens only declared Parquet over a verified generation and refuses a manifest/file mismatch. objectstore.py re-checks every file hash on download.

Blocker: missing data, in the register's own sense. There is no accepted generation record for production, and the deployed consumer is not the marts layer: the gateway reads one flat JSON document from THROTTLE_USAGE_SUMMARY_PATH (usage_summary.py:1-10), produced by a session-log scanner. The Rill tree is present but not the path production uses.

Smallest production change: publish the existing marts generation and record its lake_run_id as the accepted generation the Observatory cites. No new producer.

Acceptance: .venv/bin/python -m pytest -q scripts/token-usage-lake/research/test_marts_s3.py against a published generation, plus the accepted lake_run_id recorded beside it. Without a generation this test cannot pass, which is exactly the blocker.

### THRVIZ-008 — Define and satisfy freshness requirements

Verdict: **DECISION**
Work (quoted): "Define and satisfy freshness requirements". Dependencies: THRVIZ-007. Required evidence (quoted): "Give each operational view an explicit freshness target, measured publication cadence and visible source age; production observations establish compliance and stale-state behavior."

Exists today: the classifier and its policy hook. observatory_freshness.py:1-8 states the rule — the caller supplies the owner's age limit and evaluation time, the module reads no clock, file or environment — and returns fresh/stale/unknown with source_age_s and max_age_s. The live path already applies per-source age policy (observatory_live_projection.py:107) and carries a freshness section (observatory_live_projection.py:197). usage-summary has its own as-of rule: window_end IS the source time, generated_at is only write time, and a window_end in the future is invalid, never fresh (usage_summary.py:30-38).

Blocker: missing decision. The code classifies; the per-view max age is a policy value nobody has set. This is the difference between "we can compute staleness" and "this view is allowed to be 45 minutes old".

Smallest production change: one table of view to max_age_s, passed to classify_freshness, rendered next to the source age.

Acceptance: .venv/bin/python -m pytest -q -p no:cacheprovider tests/test_observatory_freshness.py tests/test_observatory_live_freshness.py.

### THRVIZ-009 — Supply usage queryable by selected time interval

Verdict: **DATA**
Work (quoted): "Supply usage queryable by selected time interval". Dependencies: THRVIZ-007. Required evidence (quoted): "An accepted source supports explicit interval queries with boundary semantics and retained coverage; deployed queries reconcile to source totals without falsely subdividing the seven-day aggregate."

Exists today: the projector that binds a W07 aggregate to an independent coverage receipt, and deliberately does not compute coverage itself (observatory_interval_coverage.py:1, with the validator supplied only by trusted wiring at observatory_interval_coverage.py:17-18, 65 KiB input ceiling).

Blocker: missing data, and it is measurable. The only production source is a single seven-day window: usage-summary.json read at 00:12 BRT on 09/12 declares coverage.window_start 02/12 and coverage.window_end 09/12 with generated_at equal to window_end. There is no retained per-interval coverage, so any interval split would be exactly the forbidden subdivision.

Smallest production change: have the producer emit per-interval aggregates with coverage, or accept the 7-day window as the only selectable interval and label the rest unsupported.

Acceptance: .venv/bin/python -m pytest -q -p no:cacheprovider tests/test_observatory_interval_coverage.py proves the projector; the row also needs a receipt whose window matches a served interval, which does not exist yet.

### THRVIZ-010 — Resolve durable history and restart gaps

Verdict: **READY**
Work (quoted): "Resolve durable history and restart gaps". Dependencies: THRVIZ-007. Required evidence (quoted): "Make source/retention explicit; test restart and missing-interval behavior; production history is inspectable with truthful gaps. Do not present the process-local one-hour ring as durable."

Exists today: the ring is 360 slots at 10 s (history.py:1-9), and it already has durable plumbing: state_path() honours THROTTLE_HISTORY_STATE (history.py:181-183), persist() writes atomically from the sampler loop only (history.py:186-207), restore() runs at startup (routes.py:1756) and persist() every cycle (routes.py:1745).

Blocker: missing code plus one unset variable. THROTTLE_HISTORY_STATE is absent from the live unit environment, so persistence is disabled and the ring really is process-local — the exact thing the evidence forbids presenting as durable. Missing-interval behaviour is also not marked on the timeline.

Smallest production change: set THROTTLE_HISTORY_STATE in the gateway module (/home/notroot/NixOS/modules/home/zai-throttle-proxy.nix:157 is the existing pattern for a state path), and render the restored prefix as a gap boundary instead of a continuous series.

Acceptance: a restart test (persist, restart, restore, assert the gap is labelled) plus tests/test_observatory_live_timeline.py; then systemctl --user show throttler-gateway.service -p Environment must list THROTTLE_HISTORY_STATE.

### THRVIZ-011 — Establish provider/account/model/pane/project/workspace identity mappings

Verdict: **DATA**
Work (quoted): "Establish provider/account/model/pane/project/workspace identity mappings". Dependencies: THRVIZ-007. Required evidence (quoted): "Version source-scoped identifiers and verified mappings; retain ambiguous/unmatched values; check production joins against authoritative identities. Sanitized labels alone do not establish ownership."

Exists today: the seven live dimensions (provider, account, model, lane, family, meter, window) with per-metric required labels in observatory_live_scope.py:1-30, and the evidence-side filter split (_IDENTITY_FILTERS vs _SUMMARY_FILTERS, observatory_evidence.py:20-21). The summary path states the limit outright: "IDs are only disjoint within this batch. Pane labels are not identity keys." (observatory_runtime_inputs.py:61).

Blocker: missing data. There is no verified pane-to-project/workspace registry anywhere in the tree; the loader's row carries provider, model, pane, role and tokens only (usage_summary.py:69-75).

Smallest production change: publish a versioned identity map and consume it at the dimension join, keeping unmatched panes unallocated.

Acceptance: tests/test_observatory_source_coverage.py plus a production join whose unmatched count is reported, not zero-filled.

### THRVIZ-013 — Resolve allocation and attribution across multiple accounts

Verdict: **DATA**
Work (quoted): "Resolve allocation and attribution across multiple accounts". Dependencies: THRVIZ-011, THRVIZ-012. Required evidence (quoted): "Identify and replace or correctly scope single-account assumptions; reconcile multi-account production examples without double attribution or unsupported calibration."

Exists today: multi-account is real in the runtime — accounts.py maintains the per-bearer OAuth pool, api_capacity.py projects one row per account, and observatory_live_subscription_delta.py (314 lines) diffs subscription windows per account across observations.

Blocker: missing data. No reconciled multi-account production example exists; the usage summary has no account dimension at all (usage_summary.py:69-75 lists provider, model, pane, role and token classes only), so cross-account allocation cannot be checked against anything.

Smallest production change: carry an account dimension through the summary producer, then reconcile one real two-account window.

Acceptance: a reconciliation test asserting per-account totals sum to the source total with zero double attribution; the account dimension must exist first.

### THRVIZ-014 — Preserve distinct constraint semantics

Verdict: **READY**
Work (quoted): "Preserve distinct constraint semantics". Dependencies: "Independent / incremental". Required evidence (quoted): "Subscription windows, continuous refill, spending limits and concurrency have explicit types, units and rules; boundary tests and deployed labels preserve their differences."

Exists today: all five kinds are typed with units and rules (ConstraintKind at observatory_constraints.py:18-23: subscription window, continuous refill, spending limit, concurrency, local pacing), the projection is wired into the api-capacity panel (api_capacity.py:48 import, api_capacity.py:662 call), and the boundary suite is thorough (tests/test_observatory_constraint_boundaries.py plus tests/test_thrviz_014_rereview_n02.py and tests/test_thrviz_014_review_n16.py; 172 tests pass in the batch that includes them).

Blocker: missing code, and it is narrow. project_api_constraints can only produce header rows (continuous refill) and spend rows (api_capacity.py path, constraints observatory_constraints.py:140, 220). Subscription window, concurrency and local pacing always fall through to the unavailable reasons at observatory_constraints.py:64-70 — "No admitted subscription window observation", "No admitted concurrency observation", "No admitted local pacing observation". All three observations exist in-process: the lane report (lanes.py:95-100), the admission saturation block, and the AIMD live cap (limiter.py:5-6).

Smallest production change: admit those three observations into the same snapshot the projector reads, keeping each kind's type and unit and inventing no ratio.

Acceptance: .venv/bin/python -m pytest -q -p no:cacheprovider tests/test_observatory_constraint_boundaries.py tests/test_thrviz_014_rereview_n02.py, then a served /ui/api-capacity assertion that the three labels appear with their units.

### THRVIZ-015 — Verify and integrate request/attempt lineage

Verdict: **DATA**
Work (quoted): "Verify and integrate request/attempt lineage". Dependencies: THRVIZ-007, THRVIZ-011. Required evidence (quoted): "Establish actual capture enablement, retention, dropped-event accounting and identity coverage; accepted production records distinguish logical work, gateway requests, physical attempts, retries, timestamps and outcomes."

Exists today: the contract is written and precise — docs/ATTEMPT-CORRELATION.md:1-12 defines gateway request, physical attempt and provider request, and states it is opt-in and content-free. The switch exists: THROTTLE_ATTEMPT_ID_CAPTURE defaults to "off" (config.py:543).

Blocker: missing data. Capture is off on the live unit (the name is absent from the unit environment), so there are no physical-attempt records to reconcile. Retention and dropped-event accounting therefore have nothing to describe.

Smallest production change: enable both flags (THROTTLE_USAGE_LEDGER=observe and THROTTLE_ATTEMPT_ID_CAPTURE=observe) for a bounded window, then reconcile one request with two attempts.

Acceptance: a ledger extraction showing one gateway_request_id with physical_attempts=2 and a matching provider request id.

### THRVIZ-016 — Obtain actual latency-distribution data

Verdict: **DATA**
Work (quoted): "Obtain actual latency-distribution data". Dependencies: THRVIZ-007, THRVIZ-018. Required evidence (quoted): "An accepted sample or histogram source supplies defined units, bucket/sample semantics and coverage, with reconciled totals. Never expand percentiles into invented distributions."

Exists today: two distinct paths. The live panel already normalizes the local classic histogram from the process metrics snapshot (observatory_live_latency.py:1-5, boundaries and model label only) and exposes it as a live section (observatory_live_projection.py:192). The historical heatmap projector requires admitted per-window histograms with exact opening and closing scrapes and continuity inside one emitter/replica/reset segment (observatory_latency.py:1-6) and rejects subtraction across windows.

Blocker: missing data for the historical view. Only in-process histograms exist, and they reset with the process; nothing publishes admitted windows.

Smallest production change: scrape the histogram at window boundaries and publish the pair, which is what the projector already expects.

Acceptance: tests/test_observatory_latency.py plus tests/test_observatory_latency_heatmap.py for the projector, then a published window pair that reconciles count and sum.

### THRVIZ-017 — Establish a defensible cost and spend model

Verdict: **DATA**
Work (quoted): "Establish a defensible cost and spend model". Dependencies: THRVIZ-007, THRVIZ-014. Required evidence (quoted): "Verify price coverage/effective dates, preserve unknown prices, and separate estimates, subscription allowances, rolling spend and settled billing with reconciled production examples."

Exists today: the only real price catalog in the fleet — three Anthropic cards, USD per 1,000,000 tokens, five token classes, effective_from 2026-11-28, source platform.claude.com (price_catalog.py:153-176). Unknown stays unknown rather than becoming zero (pricing.py:97-109: "unknown providers (Z.AI, DeepSeek, ...)" are an honest gap). Estimate-versus-settlement separation is implemented (billing_reconciliation.py:215 reconcile_billing, wired at routes.py:1883).

Blocker: missing data. No settled billing evidence exists in-tree, and four of the six providers remain unpriced. The api-credits receipt that would carry balances is absent from production (~/.local/state/throttle-lanes/api-credits.json missing at 00:12 BRT).

Smallest production change: produce the credits receipt and one settled invoice line, then reconcile estimate to settlement for that line.

Acceptance: tests for reconcile_billing plus a reconciled pair whose difference is zero or explicitly attributed.

### THRVIZ-018 — Preserve source coverage and lineage through every join

Verdict: **DATA**
Work (quoted): "Preserve source coverage and lineage through every join". Dependencies: THRVIZ-007. Required evidence (quoted): "Every joined production view retains source generation, window, scope and completeness limits; examples/tests cover rejects, dropped events, missing intervals, unmatched identities and partial data."

Exists today: the envelope itself, and it is stricter than the ask — schema thrviz.observatory-evidence.v1 (observatory_evidence.py:16), Coverage with measured/partial/sampled/rejected/missing states, and ABSENT = {missing, rejected} treated explicitly rather than as zero (observatory_evidence.py:23). Pairing validates metadata without joining records or producing a number (observatory_evidence.py:1-5). Scope and generation binding (observatory_generation.py:1-7) and the W07 marginal preflight (observatory_marginals.py:1-6) are the same family. 17 test files reference the module.

Blocker: missing data. The envelope is ready; the joined views it must wrap are exactly the ones with no producer (009, 016, 021, 028). This row is the general form of the producer gap, so it cannot close before at least one real join exists.

Smallest production change: wrap the one join that does exist today — usage-summary to workspace flow — end to end with its generation and coverage, and let that be the template.

Acceptance: tests/test_observatory_evidence_scope.py tests/test_observatory_source_coverage.py, plus one served view whose rendered footer names the generation and window it came from.

### THRVIZ-019 — Define operational health states accurately

Verdict: **READY**
Work (quoted): "Define operational health states accurately". Dependencies: THRVIZ-004 (accepted). Required evidence (quoted): "Deployed states distinguish configuration, connectivity, authentication, observed activity, routing eligibility and successful inference, with evidence and freshness for each."

Exists today: the six signals are defined as an enum with exactly those names (observatory_health.py:19-25), and the module refuses to let one prove another — "A gateway health response can prove reachability of that gateway, not provider auth, eligibility or completed inference" (observatory_health.py:1-8). The live panel already renders process health separately (observatory_live_health.py, build_process_health used by observatory_live_projection.py:17).

Blocker: missing code. The historical health section is only rendered when supplied.health is not None (routes.py:1875-1877), and nothing in production constructs ObservatoryHealthInput. Every piece of evidence needed already exists in-process: configuration (config.py), connectivity (egress probe, config.py:787-789), authentication (upstream_auth_ok, config.py:798-800), observed activity (history ring), routing eligibility (lane state / admission), successful inference (2xx counts in history).

Smallest production change: one binder that fills ObservatoryHealthInput from those six in-process sources with per-signal freshness, registered on OBSERVATORY_INPUTS.

Acceptance: .venv/bin/python -m pytest -q -p no:cacheprovider tests/test_observatory_health_states.py, then a served /ui/observatory assertion that all six state rows render with an evidence line and an age.


### THRVIZ-020 — Build the Capacity horizon

Verdict: **BLOCKED-ON-ROW** (THRVIZ-008, 013, 018)
Work (quoted): "Build the Capacity horizon". Dependencies: 008, 012 (accepted), 013, 014, 018. Required evidence (quoted): "Deploy real account/quota lanes, remaining allowance, limiting constraints and reset windows; reconcile unknown, exhausted, stale and multi-account cases to sources and rendered acceptance."

Exists today: the horizon arithmetic and its gate — runway.py projects remaining allowance from summary plus forecast constraints and is wired at routes.py:939-941, over the api-capacity rows and the constraint projection (see 014).

Blocker: three open dependencies. 008 has no max-age policy, so stale is indistinguishable from fresh; 013 has no multi-account reconciliation; 018 has no joined view to wrap. The code is not the constraint.

Smallest production change: none of its own. It lands when 008, 013 and 018 land; then the horizon renders their outputs.

Acceptance: a served /ui/api-capacity assertion covering unknown, exhausted, stale and two-account cases, each traced to its source row.

### THRVIZ-021 — Build temporal investigation

Verdict: **BLOCKED-ON-ROW** (THRVIZ-009, 018)
Work (quoted): "Build temporal investigation". Dependencies: 009, 010, 018, 019, 022 (accepted). Required evidence (quoted): "Production queue, concurrency, throughput, latency, errors and throttle evidence align to explicit windows; interval selection exposes matching records while preserving gaps and source limits."

Exists today: the projector (observatory_investigate.py:1, "Pure projection over an already frozen, bounded event set ... never admits or loads data") and the accepted telemetry scope from 022 that defines the record fields.

Blocker: the frozen event sets do not exist. Without 009 there is no window to align to and without 018 no recorded coverage, so the timeline would have to invent membership.

Smallest production change: none of its own.

Acceptance: tests/test_observatory_investigate.py for the projector; production needs one recorded event set per window.

### THRVIZ-023 — Link compatible selections across views

Verdict: **BLOCKED-ON-ROW** (THRVIZ-009, 011, 018, 020, 021)
Work (quoted): "Link compatible selections across views". Required evidence (quoted): "Provider, model, account and time selections update compatible charts and evidence consistently; chart/table reconciliation passes and unsupported joins/scopes remain explicit."

Exists today: the cross-view contract — observatory_live_scope.py:1-30 defines the dimensions and what each metric requires, which is precisely the compatibility rule this row must enforce.

Blocker: five open dependencies, including the two views it links. Selection propagation without 009/018 would propagate an unsupported scope.

Smallest production change: none until 020 and 021 exist.

Acceptance: chart/table reconciliation test plus the explicit unsupported-join assertion; both need the views.

### THRVIZ-024 — Add live and frozen inspection states

Verdict: **BLOCKED-ON-ROW** (THRVIZ-008, 009, 023)
Work (quoted): "Add live and frozen inspection states". Required evidence (quoted): "Deployed refresh preserves filters, inspected records, keyboard focus and selected time; frozen views keep their observation timestamp and remain stable while sources advance."

Exists today: the dual path is real here — the live panel projects current in-process telemetry (observatory_live.py:1-25, route at observatory.py:426, projection at observatory_live_projection.py:157-197) while the historical views freeze supplied inputs. The frozen-selection contract has its own suite (tests/test_observatory_frozen_selection.py, green in this run).

Blocker: 008 and 009. The live side cannot be frozen without an observation timestamp policy, and the historical side cannot freeze a window that does not exist.

Smallest production change: none of its own; the timestamp half belongs to 008.

Acceptance: tests/test_observatory_frozen_selection.py tests/test_observatory_live_timeline.py for the contract, then a browser-free served check that refresh keeps filters.

### THRVIZ-026 — Add useful operational comparisons

Verdict: **BLOCKED-ON-ROW** (THRVIZ-009, 017, 018)
Work (quoted): "Add useful operational comparisons". Dependencies: 009, 010, 017, 018. Required evidence (quoted): "Deployed comparisons answer documented questions about changes, cache composition, turn/compaction usage, allowance pressure or slow intervals; baselines, units, coverage and evidence are inspectable."

Exists today: the comparison projector is built and its population is named explicitly (observatory_compare.py:1, POPULATION gateway_requests_utc:all; tests/test_observatory_period_compare.py).

Blocker: 009, 017, 018. Cache composition and per-turn usage have no admitted source; allowance pressure needs 017; coverage needs 018. 010 is READY, so it is not the gate.

Smallest production change: none of its own.

Acceptance: tests/test_observatory_period_compare.py plus one documented question answered against two accepted intervals.

### THRVIZ-027 — Validate the broader visual direction against real tasks

Verdict: **BLOCKED-ON-ROW** (THRVIZ-007, 011)
Work (quoted): "Validate the broader visual direction against real tasks". Required evidence (quoted): "Compare Flow, Capacity and Investigate with the same fixture and operating questions; record findings, selected direction and walkthrough evidence against delivered views 020-026. Design selection is delegated; do not invent a new user-approval gate or claim user approval."

Exists today: the Flow view renders against the live summary source, and the preview harness renders the real template with labelled synthetic data (tests/observatory_preview.py:1-8) — an existing, honest way to compare views before data exists.

Blocker: 007 and 011, plus the deliverable views themselves (020-026). The register explicitly delegates the design call, so this is not a Pedro gate; it is blocked on material to compare.

Smallest production change: none. Run the harness against the same fixture once 020-026 render.

Acceptance: a recorded walkthrough comparing the three views on one fixture with the same operating questions.

### THRVIZ-028 — Implement request replay

Verdict: **BLOCKED-ON-ROW** (THRVIZ-015, 018, 021)
Work (quoted): "Implement request replay". Required evidence (quoted): "Deployed replay uses accepted event identities and timestamps, distinguishes retries/gaps and reconciles to exact records; sampled playback is labeled."

Exists today: the projector, with the right refusal — observatory_replay.py:1-7 projects a frozen supplied command variant only and states it cannot read, reconstruct or reissue a request.

Blocker: 015 (capture off, no attempt lineage), 018, 021. Replay of records that were never captured is impossible, and the register forbids widening the projector.

Smallest production change: none of its own. 015 is the gate.

Acceptance: tests/test_observatory_replay.py for the projector; production replay needs captured identities with retries distinguishable.

### THRVIZ-029 — Implement latency heatmaps

Verdict: **BLOCKED-ON-ROW** (THRVIZ-016, 018, 021)
Work (quoted): "Implement latency heatmaps". Required evidence (quoted): "A deployed time-by-latency distribution reconciles to accepted samples/buckets, exposes coverage and supports inspection without manufactured density."

Exists today: the time-by-latency geometry and its acceptance suite exist and pass (tests/test_observatory_latency_heatmap.py, in the 6-file batch run here).

Blocker: 016 (no admitted per-window histograms), 018, 021. The heatmap would have exactly one row of data from the process histogram.

Smallest production change: none of its own.

Acceptance: tests/test_observatory_latency_heatmap.py plus a published window pair that reconciles count and sum.

### THRVIZ-030 — Implement workspace consumption flows

Verdict: **BLOCKED-ON-ROW** (THRVIZ-011, 013, 018)
Work (quoted): "Implement workspace consumption flows". Dependencies: 011, 013, 018, 025 (accepted). Required evidence (quoted): "Deployed workspace/pane attribution uses verified mappings and account scope; missing identities remain unallocated and totals reconcile."

Exists today: the flow projector and geometry are built and wired (observatory_flow.py:1-5, observatory_flow_geometry.py, call site routes.py:1857-1863, tests/test_observatory_workspace_flow.py), and the live source already emits per-pane rows (168 today).

Blocker: 011 (no verified pane-to-project map) and 013 (no account scope in the source). The view therefore renders panes as panes, which the row forbids counting as workspace attribution.

Smallest production change: none in the view. The map belongs to 011.

Acceptance: tests/test_observatory_workspace_flow.py plus a production join whose unmatched panes are reported as unallocated.

### THRVIZ-031 — Implement period and baseline comparisons

Verdict: **BLOCKED-ON-ROW** (THRVIZ-009, 026)
Work (quoted): "Implement period and baseline comparisons". Required evidence (quoted): "Deployed comparisons use compatible intervals, coverage and units, treat partial periods explicitly and reconcile both sides to accepted generations."

Exists today: compatibility rules on the live side (observatory_live_scope.py) and the compare projector's unit/total handling (observatory_compare.py).

Blocker: 009. With one seven-day window there is exactly one period, so a comparison is arithmetic on the same window. 026 is itself blocked by 009.

Smallest production change: none of its own.

Acceptance: needs two accepted intervals whose totals reconcile to their generations.

### THRVIZ-032 — Implement detailed cost attribution

Verdict: **BLOCKED-ON-ROW** (THRVIZ-011, 013, 017)
Work (quoted): "Implement detailed cost attribution". Required evidence (quoted): "Deployed provider/model/workspace costs use supported attribution and explicit pricing/billing evidence; estimates, unknowns and settled amounts remain distinct and reconcile within scope."

Exists today: per-model price cards for one provider (price_catalog.py:153-176), the unknown-stays-unknown rule (pricing.py:97-109), and estimate-versus-settlement separation (billing_reconciliation.py:215).

Blocker: 011 (no workspace identity), 013 (no account scope), 017 (no settled billing, four providers unpriced). Cost per model is computable today; cost per workspace is not.

Smallest production change: none of its own.

Acceptance: a per-provider/per-model cost table that reconciles to the price cards, with unknowns listed and no workspace split.

### THRVIZ-033 — Implement evidence-backed exhaustion forecasts

Verdict: **BLOCKED-ON-ROW** (THRVIZ-008, 013, 014, 020)
Work (quoted): "Implement evidence-backed exhaustion forecasts". Dependencies: 008, 012 (accepted), 013, 014, 020. Required evidence (quoted): "Deployed forecasts meet existing evidence requirements, distinguish prediction from observed reset and return unknown for stale, flat or insufficient samples; verify reset/decrease and multi-account boundaries."

Exists today: the forecaster and its discipline — observatory_forecast.py:1-7 states that admission and the write trust boundary belong to the producer, the module cannot write, reissue or treat prediction as observed reset, and unknown is returned for insufficient data; MAX_SAMPLES 256 bounds it (observatory_forecast.py:24). tests/test_observatory_forecast.py is green in this run.

Blocker: 008 (stale), 013 (multi-account boundary), 014's three absent observations, and 020 as the surface. The forecaster is not the missing piece.

Smallest production change: none of its own.

Acceptance: tests/test_observatory_forecast.py plus a production forecast that returns unknown on stale, flat and insufficient input.

### THRVIZ-035 — Establish a measured performance baseline

Verdict: **READY**
Work (quoted): "Establish a measured performance baseline". Dependencies: 005 and 034 (both accepted). Required evidence (quoted): "Measure response time, page/DOM size, rendering cost and memory on representative and supported-bound inputs; justify rendering technology from measured deployed workload."

Exists today: an owned-file renderer that produces real HTML without a browser (tests/observatory_node_harness.py, tests/observatory_preview.py:1-8, default synthetic data that is visibly labelled), so response time, byte size and memory are measurable in-process today; the six acceptance tests already render the real page in 4.14 s total.

Blocker: none for a first baseline. The "supported-bound inputs" need a recorded bound, which the harness can state.

Smallest production change: none in product code — a measurement script that renders the page at stated bounds and records time, bytes and peak RSS.

Acceptance: the measurement artifact itself: p50/p95 render time, HTML byte size and peak memory at the declared bounds, attached to a served revision.

### THRVIZ-038 — Add tests for new behavior and contracts

Verdict: **READY** (incremental, partially satisfied)
Work (quoted): "Add tests for new behavior and contracts". Dependencies: "Independent / incremental". Required evidence (quoted): "Incremental with 007-033: meaningful tests cover new joins, units, resets, restart gaps, selected time and stale forecasts; attach exact results to deployed revisions and preserve the pilot baseline."

Exists today: the baseline is measurable and green — 1264 tests selected by "observatory or thrviz or pace_replay" pass in 47.17 s on this working tree, and the six-file acceptance batch passes 172 tests in 4.14 s.

Blocker: none, but three named areas have no test because they have no behaviour yet: restart gaps (010), selected time (009) and stale forecasts (008).

Smallest production change: none; this row tracks the tests of the others.

Acceptance: .venv/bin/python -m pytest -q -p no:cacheprovider tests/ -k "observatory or thrviz or pace_replay" stays green with a count that only grows, plus the exact results attached to the served revision.

### THRVIZ-039 — Complete release handoffs and final production acceptance

Verdict: **BLOCKED-ON-ROW** (final closeout)
Work (quoted): "Complete release handoffs and final production acceptance". Dependencies: 003, 004, 005, 034 (all accepted). Required evidence (quoted): "Each release records integration decision, target, served commit, rollback and acceptance. Final closeout reconciles rows 001-038 plus this release record to actual operational/production evidence; patches, screenshots and accepted prompts alone do not close a row."

Exists today: the per-release record format itself is described in the row, and the mechanisms exist — pkgmgr-style pins are out of scope here, but the deployed unit is introspectable (systemctl --user show, used in this document) and the served page is renderable offline.

Blocker: it closes only after 001-038 reconcile. As of today 28 rows are open, so this is the last row by construction.

Smallest production change: none of its own; write the release record for each release as it lands.

Acceptance: a release record naming integration decision, target, served commit, rollback command and acceptance evidence, checked against the running unit.

## Ranked READY list

Ordered by value per unit of risk. Each item has a runnable check; none needs a new data source.

1. **THRVIZ-010 (durable history).** Highest value: it is one environment variable plus a gap label, and it removes a false durability claim from the live page. Check: THROTTLE_HISTORY_STATE present in the unit, restart test, tests/test_observatory_live_timeline.py.
2. **THRVIZ-019 (health states).** Six signals, all six evidence sources already in-process; this is the binder the whole register keeps pointing at. Check: tests/test_observatory_health_states.py plus a served six-row assertion.
3. **THRVIZ-014 (constraint semantics).** Types and boundary tests exist; three kinds are permanently unavailable only because nobody feeds them. Check: tests/test_observatory_constraint_boundaries.py tests/test_thrviz_014_rereview_n02.py.
4. **THRVIZ-035 (performance baseline).** Pure measurement, no product change, and it answers the rendering-technology question with numbers. Check: the recorded render-time/bytes/RSS artifact.
5. **THRVIZ-038 (tests).** Already green at 1264; keep the count monotone and attach results to revisions. Check: the same pytest selection.

## What would move the most rows at once

Eight rows are DATA and six more are BLOCKED behind them. Two of the three missing producers are not research problems:

- The credits receipt (THROTTLE_API_CREDITS_FILE) is configured on the live unit and the file does not exist. That single file unblocks 017's spend half and shrinks 020/032/033 to their remaining dependencies.
- Interval coverage is absent because the producer emits one 7-day aggregate. Emitting per-interval aggregates with retained coverage is the single change that unblocks 009, then 021, 023, 024, 026, 028, 029 and 031.

The third (verified identity mapping, row 011) is the one true data project: without it, workspace attribution and per-workspace cost cannot be honest.

## Scope and limits of this document

- Verbatim register quotations are given for every row; rows 006-019 were dumped in full, rows 020-039 through the work, dependency and required-evidence fields.
- Repo claims cite file:line at HEAD e4c3ffd0. Where a claim depends on the working tree rather than HEAD, it says so (the test counts are working-tree).
- Production claims are timestamped 09/12/2026 00:12-00:15 BRT and rest on four read-only checks: systemctl --user show throttler-gateway.service -p Environment, an ls and field read of ~/.local/state/throttle-lanes/, an existence check of /run/user/1000/throttle-lanes.json, and the pytest runs above.
- No gateway was started, no HTTP request was made to the gateway, no credentials were read, no browser was used.
- This slice changed nothing in the repository. Only this file was written.

