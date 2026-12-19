# Artificial Analysis and task-aware model policy

This implementation is a shared decision component, with an explicit dispatch
recheck. It does not change a pane, launch a model, alter the ingress defaults,
purchase API access, or submit task content to Artificial Analysis.

`anthropic_throttle_proxy.aa_catalog` owns benchmark snapshots.
`anthropic_throttle_proxy.aa_public` refreshes a configured public-page cohort.
`anthropic_throttle_proxy.model_policy` owns eligibility and selection.
`scripts/model-policy.py` exposes both through a small JSON CLI.

## Source and currentness

The refresh endpoint is the current v2 free data feed:

`https://artificialanalysis.ai/api/v2/language/models/free?page=1`

Authentication uses `x-api-key`. The CLI accepts the key only through
`ARTIFICIAL_ANALYSIS_API_KEY`, `AA_API_KEY`, or a local file named by
`ARTIFICIAL_ANALYSIS_API_KEY_FILE` / `--credential-file`. The key is never put
in a URL, output snapshot, receipt, or command-line argument. The status command
reports presence without reading credential-file contents.

The adapter checks every page number, total page count, page size, `has_more`,
tier and methodology version. Duplicate stable model IDs are rejected. A failed
request or an inconsistent page prevents publication. The previous snapshot
survives unchanged. A successful refresh validates the entire result and then
uses fsync plus atomic replacement. It does not retry or revert to v1.

The free API does not expose a reasoning-setting field. It therefore produces
`reasoning_setting: null` unless a separate, explicit verified ID binding is
provided. Names, slugs and text such as `(Max)` are not parsed to invent a
mapping. A high-effort runtime cannot use a Max benchmark as evidence.

Public-page evidence can be imported with `source_kind: "public_page"` (the
alias `aa_public_manual` is also accepted), `coverage: "partial"`, an observed
timestamp, methodology version, and source URL/hash. The exact public variant
URL can be the stable record ID when no API UUID is available. A public import
cannot claim complete API coverage or automatic refresh.

The separate `refresh-public` command requires no API key. Its configuration
names exact official model-page URLs, displayed model names, and required
efforts. It reads ordinary HTTPS pages only from `artificialanalysis.ai/models/`,
checks redirects against the same allowlist, and never evaluates page scripts.
It parses the visible, exact model FAQ for each effort's intelligence score,
API list prices, methodology version, and the explicit deprecation banner.
It does not take a Max score for a high runtime or read hidden script values.
Each row records a SHA-256 of the raw HTML bytes; the snapshot also hashes the
source manifest. This remains partial coverage of the configured cohort.

The Intelligence Index moved from v5.0.2 to v5.1 on 18/12/2026. A version has
two or three parts. Deprecated models carry no v5.1 score, and GLM-5.4 and
MiniMax-M4 publish only Max and Low, so the example cohort requests those rows
only. v5.1 is a reviewed version with a floor offset; see "Reviewed index
versions" below.

Every requested page must parse with one consistent methodology before the
snapshot replaces its predecessor. A missing effort, changed FAQ, ambiguous
data, or transport failure retains the last-good snapshot and writes a typed
`.status.json` failure. Consumers must use `aa_public.load_snapshot(path)` to
attach this health state. Selection then holds with `benchmark_refresh_failed`.
The loader also holds when the successful status hash does not match the file.
Snapshot age remains an independent freshness requirement. Manual/API feeds
and a scheduled public feed should use distinct output paths.

`render-public-timer` writes a distinct `aa-model-public-refresh` user service
and six-hour timer into a review directory. It refuses existing files and does
not install or start the timer. The metadata-only oneshot retains
`NoNewPrivileges`, a restrictive umask, and reduced scheduling priority. It
does not impose a service-specific memory ceiling or execution deadline;
normal platform safeguards and per-request transport bounds still apply. Its
first scheduled run is after five minutes; ordinary runs are at six-hour
boundaries with up to ten minutes of jitter. Configuring these exact pages
does not prove provider availability, authentication, quota, or runtime
registration.

The user retired the entire GLM 5.3 family. Its final model basename is matched
with `^glm-5\.3(?:$|[-:])`, including provider prefixes and documented Flash,
Highspeed and batch aliases. This deliberately does not match GLM 5.30.
GPT 6.2 Astra is explicitly retired following its published deprecation.
Original Muse Ember and its colon-suffixed provider aliases are also retired
following their published deprecation; version 1.1 is a distinct model.
Other model families are excluded only through exact retirement entries or
verified lifecycle metadata. No lexical version guessing is used for them.

Runtime candidates must be registered, authorized, identity-verified and
marked current by dated, verified catalog evidence. A public benchmark record
marked deprecated or superseded overrides a contradictory runtime current flag.
An exhausted current model produces a hold; a retired model is never a fallback.

`retirement_catalog()` and `export-retirement` expose the same versioned,
hash-bound authority for other Python, JavaScript, and Nix consumers. Its
preferred-runtime entries are candidate preferences, not permission to dispatch.
The native consumer must still enforce fresh admission and current registration.
`current_runtime_candidates` also names the current Astra 6.3 variant, separately
from the default preference order. This is an eligibility catalog, not proof
that a particular machine's installed client advertises or admits the model.
The public cohort records high-effort Sol 6.2, GLM 5.4 and Astra 6.3 explicitly.
It also records MiniMax M4 High/Max, Gemini 4 Neon High and Muse Ember 1.1 Max.
GLM 5.3 Max, Astra 6.2 High and original Muse Ember Max are historical,
comparison-only rows. GLM 5.4 Max is included for the same-effort upgrade
comparison. Runtime/provider equivalence, including a free third-party route,
requires an independent verified binding; a public page cannot certify it.

## Shared callable contract

```python
from anthropic_throttle_proxy.model_policy import select_model, dispatch_gate

decision = select_model(
    task, candidates, snapshot,
    now=observed_epoch,
    previous=previous_decision,
    policy=policy_configuration,
)

# Immediately before an existing authorized adapter dispatches:
gate = dispatch_gate(
    decision, task, fresh_candidates, fresh_snapshot,
    now=dispatch_epoch,
    policy=policy_configuration,
)
# Only gate["allowed"] is permission from this policy component.
# The application's other authorization and dispatch controls still apply.
```

The policy has no I/O. All task contents stay with the caller. Only a task ID,
class, token estimates, required capabilities and constraints are needed.

Task fields are `task_id`, `kind`, `context_tokens`, `expected_input_tokens`,
`expected_output_tokens`, `required_capabilities`, and `privacy`. Supported
classes are `docs_research`, `log_format`, `bounded_edit`, `multi_file`,
`critical`, and `general`. Optional constraints are `capability_floors`,
`min_intelligence`, `min_local_success_rate`, `max_cash_usd`,
`max_latency_seconds`, and `harness_version`.

Each candidate contains:

- Exact `provider`, `model`, `effort`, `registered`, `authorized`,
  `identity_verified`, `capabilities`, `context_window`, and `privacy_classes`.
- `lifecycle`: `status`, `verified`, `observed_at`, and a `source` with a path
  or URL and SHA-256. The status must be `current`.
- `quota`: `status`, `observed_at`, `expires_at`, and optional `remaining` and
  `unit`. Unknown, stale, expired or exhausted quota is ineligible.
- `benchmark`: exact snapshot `id`, `reasoning_setting`, `verified`,
  `observed_at`, and `source`. The benchmark setting must equal native effort.
- `cost`: `kind` (`subscription` or `api`), `source`,
  `marginal_cash_usd_per_mtok_input`, and
  `marginal_cash_usd_per_mtok_output`. Optional quota-conversion fields are
  `quota_unit`, `quota_units_per_input_token`, and
  `quota_units_per_output_token`.

Subscription marginal cash may explicitly be zero. AA API list prices remain
separate annotations and never substitute for the user's actual subscription
cost. Missing cash cost is unknown, not free. Raw provider quota units are not
treated as tokens. A quota estimate is calculated only when both conversion
rates and an exactly matching unit are supplied.

## Normalized snapshot

The schema is `aa-model-snapshot/1`. It contains `source_kind`, `coverage`,
`observed_at`, `methodology_version`, `source: {url, sha256}`, and `models`.
Every model contains:

- `id`, `reasoning_setting`, `intelligence` and a `capabilities` index mapping.
- `pricing`: `input`, `output`, `cache_hit`, `cache_write` (USD per million
  tokens; null means unknown).
- `performance`: `output_tokens_per_second`, `time_to_first_token_seconds`,
  `time_to_first_answer_token_seconds` (null means unknown).
- Optional per-model `source` and lifecycle metadata.

Legacy AA coding and agentic indices are ignored. Null capability values are
retained. AA intelligence is an external aggregate, not a task-specific coding
success rate. A caller can require specific published capability-index floors,
but must not reinterpret an aggregate as another benchmark.

AA v3 performance indicators are retained separately. Their throughput timing
includes startup/reasoning behavior, so `TTFA + answer_tokens / throughput` is
not used as a task-duration estimate. A task deadline requires a directly
comparable local measurement; otherwise task latency is unknown.

## Quality, expected work and stability

Hard gates are applied first. The approved allocation policy uses intelligence
floors of thirty-six for routine documents/logs, fifty for bounded and multi-file
coding, and sixty for critical coordination, design and reasoning. These are
explicit engineering assumptions, not measured task win rates. An optional
relative quality-retention setting can raise a floor. No model-family preference
is hardcoded into the final ranking. A stronger and cheaper eligible current
model can replace any familiar model.

Fresh quota meters supply the most constrained observed usage fraction. The
default policy reserves Codex subscription capacity from routine document/log
work when usage reaches eighty percent. Unknown pressure cannot bypass that
reserve. Coding and critical roles may still use genuinely admitted capacity.
Meter percentages describe headroom, never estimated token consumption or money.

Qualified candidates are ordered by expected cash, observed quota headroom,
then comparable local time, unless a latency/quality objective is configured.
An explicitly configured task preference remains visible in the receipt; defaults
leave it empty. The exact intelligence score breaks remaining ties. Unknown
values remain visible and never receive an
implicit zero. A supplied deadline or cash ceiling rejects an unknown estimate.

Each receipt exposes separate quality/cost Pareto frontiers for actual marginal
cash, API list cost for the supplied token mix, acceptance-adjusted local cost,
and exact-effort AA benchmark cost per task. A model dominates another on one
frontier only when it costs no more and scores at least as high, with one strict
improvement. Unknown values cannot dominate. Quota, task timing and admission
remain independent dimensions. The `compare` CLI can include historical rows
for dated comparisons; `comparison_only` rows are excluded from dispatch.

Input token estimates include cache hits/writes. `expected_cache_hit_tokens`
and `expected_cache_write_tokens` are removed from the uncached count before
pricing. Missing rates for used cache categories produce an unknown estimate.
Actual provider cash rates never inherit AA list prices. Public refresh parses
benchmark task cost only when a sentence names the exact effort; an aggregate
default/Max task cost is not assigned to High. Rounded cache-discount percentages
are never reversed into a cache price.
Expected output-token counts must include billable reasoning output when the
provider charges for it. These scenario estimates do not certify future usage.
The configured absolute floors apply only to reviewed methodology versions;
an unfamiliar index version holds routing until the thresholds are reviewed.

### Reviewed index versions

The role floors are stated on the v5.0.x scale. A new index version re-bases
every score, so the same number no longer means the same model tier.
`methodology_floor_offsets` adds a fixed number of points to each role floor for
one reviewed version; a version without an entry uses the floors unchanged. The
receipt reports the role floor, the offset and the effective threshold. An
explicit `min_intelligence` on a task is the caller's own number and is not
shifted.

v5.1 review (19/12/2026). Nine exact model/effort rows were read under both
versions on 18/12/2026:

| Model, effort | v5.0.2 | v5.1 | Difference |
|---|---|---|---|
| GLM-5.4, max | 42 | 37 | -5 |
| GPT-6.2 Sol, high | 55 | 51 | -4 |
| GPT-6.2 Sol, max | 57 | 54 | -3 |
| GPT-6.3 Astra, high | 61 | 58 | -3 |
| GPT-6.3 Astra, max | 64 | 61 | -3 |
| Gemini 4 Neon, high | 60 | 57 | -3 |
| Gemini 4 Neon, xhigh | 62 | 59 | -3 |
| MiniMax-M4, max | 47 | 43 | -4 |
| Muse Ember 1.1, max | 41 | 37 | -4 |

The offset is the median difference, -3. The effective v5.1 floors are 33, 47
and 57. With that offset the same rows qualify for every role on both scales.
With the floors unchanged, the critical role would keep GPT-6.3 Astra at Max
only and drop Astra High, Neon High and Neon Xhigh. The offset keeps the
approved allocation; it does not make any role stricter or looser.

To review the next version: read the same exact rows under the old and the new
version, take the median difference, check that each role keeps the same
qualified rows, then add the version and its offset in one change.

Optional `local_quality` records carry `identity`, `task_kind`,
`harness_version`, `attempts`, `accepted`, `posterior_mean`,
`posterior_lower_95`, `verified`, `observed_at`, and `source: {path, sha256}`.
The identity is exactly `provider/model:effort`. Records require the same task
and harness, a verified source, freshness, and at least thirty attempts by
default. A configured quality floor uses the lower confidence bound. Expected
cost per accepted task divides the per-attempt estimate by the posterior mean,
with the constant-cost, independent-attempt assumption stated in the receipt.
Without a verified acceptance estimate, expected cost/time per accepted task
remain null. Ranking can still use explicitly labelled single-attempt cash/time
through `selection_cash_usd` and `selection_latency_seconds`. It does not invent
a one-hundred-percent success rate. A total expected-cash ceiling therefore
holds when acceptance is unknown.

`observed_performance` accepts the same identity/task/harness/provenance fields
and a `latency_seconds` measurement. Unverified or mismatched observations are
ignored. Merely sharing a provider or model-family substring is insufficient.

Hysteresis can retain an eligible previous model during the short dwell period
when the measurable improvement is small. It cannot retain a retired,
unregistered, unauthorized, quota-blocked or quality-disqualified model.
An explicit quality-first objective does not apply cash/time hysteresis.

Every decision includes exclusions, exact score and cost evidence, snapshot and
policy hashes, methodology and coverage, a deterministic receipt hash and the
hysteresis outcome. `dispatch_gate` verifies the receipt and age, then reruns
selection using fresh evidence. A changed or ineligible selection is refused.

This guarantees policy compliance for the supplied verified candidates. It
does not claim global optimality, perfect future quality, complete coverage
from public pages, or admission from a benchmark score alone.

## Commands and validation

```bash
python scripts/model-policy.py credential-status
python scripts/model-policy.py refresh --output /path/to/aa-snapshot.json
python scripts/model-policy.py import-public --input public-evidence.json --output /path/to/aa-snapshot.json
python scripts/model-policy.py refresh-public --config config/aa-public-refresh.example.json --output /path/to/aa-public.json
python scripts/model-policy.py render-public-timer --python /absolute/python --script /absolute/scripts/model-policy.py --config /absolute/config/aa-public-refresh.example.json --snapshot-output /path/to/aa-public.json --unit-directory /path/to/reviewed-units
python scripts/model-policy.py export-retirement --output /path/to/model-retirement-catalog.json
python scripts/model-policy.py compare --task token-mix.json --snapshot /path/to/aa-public.json --receipt comparison.json
python scripts/model-policy.py select --task task.json --candidates candidates.json --snapshot /path/to/aa-snapshot.json --policy config/model-policy.example.json --receipt decision.json
python scripts/model-policy.py dispatch-check --decision decision.json --task task.json --candidates fresh-candidates.json --snapshot /path/to/aa-snapshot.json
pytest tests/test_aa_catalog.py tests/test_model_policy.py tests/test_aa_public.py tests/test_model_comparison.py
```

All test scores and prices are explicitly synthetic fixtures. No artificial
benchmark values are shipped in the configuration. Importing real data and
activating an existing dispatch consumer are separate observable steps.

Official references:

- https://artificialanalysis.ai/data-api/docs/reference
- https://artificialanalysis.ai/methodology/performance-benchmarking
- https://artificialanalysis.ai/models/gpt-6-2-astra
