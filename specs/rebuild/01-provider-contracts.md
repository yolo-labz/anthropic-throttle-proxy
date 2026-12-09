# Slice 01 — provider contract inventory

Base: c96677474d81ae4ac26f323e1cf66ced1ceeb9c7 (08/12/2026 03:29 UTC, "fix: share MiniMax plan admission across fleet clients (#159)").
Method: read-only git show <base>:<path>; every claim cites file:line at that revision. No gateway run, no network call.
> **Revised 09/12/2026 01:45 BRT (slice 10, defect 6).** The drift warning that stood here was wrong and is retracted. `e4c3ffd0` is `c966774`'s **parent**, not a later HEAD that deleted MiniMax: `git merge-base --is-ancestor e4c3ffd c966774` → true; no commit in any ref deletes `src/anthropic_throttle_proxy/minimax.py` (`git log --diff-filter=D --all -- src/anthropic_throttle_proxy/minimax.py` → 0 commits); and `c966774` **adds** the lane (`git show --stat c966774` → `minimax.py | 762 +++++`, `docs/MINIMAX.md | 142 +++++`, `tests/test_minimax.py | 777 +++++`; 6 files, +1843/−18). The checkout was simply one commit behind when the first draft was written. A rebuild from `c966774` keeps the MiniMax lane; nothing has to be re-added, and nothing was lost.

## 0. Two levels of "provider", and the naming trap

The gateway is **one process per upstream**, and an ingress process routes across those processes.

1. **Provider proxy** — one throttler-gateway process. Its whole identity is THROTTLE_UPSTREAM (config.py:24), THROTTLE_PORT (config.py:26) and CLAUDE_API_THROTTLE_MAX (config.py:27). It forwards any path to UPSTREAM + "/" + path (forwarding.py:147-149) — there is no per-provider route table inside it.
2. **Ingress lane registry** — routing.py: a static dict of five lanes with base URLs, roles and optional model remap (routing.py:199-324).

Naming is not one-to-one, and this is the first thing a rebuild must fix:

| Provider | routing.py lane id | lanes.py / report kind | wire prefix |
| --- | --- | --- | --- |
| Anthropic | anthropic (routing.py:261) | anthropic (lanes.py:47) | — (bearer hash) |
| Z.AI / GLM | glm (routing.py:277) | zai (lanes.py:55) | — |
| Moonshot / Kimi | kimi | kimi | — |
| DeepSeek | deepseek | deepseek | — |
| Codex sidecar | codex | codex | — |
| MiniMax / MiMo | — (absent from default_lanes) | mimo (lanes.py:57) | minimax: (minimax.py:31) |

glm / zai / mimo / minimax are two names each for one provider. Any config key, metric label or admission file that joins on the name will silently miss.

## 1. Summary matrix

| Provider | Selected by | Auth | Upstream | Quota model |
| --- | --- | --- | --- | --- |
| anthropic | role chains generate and judge (routing.py:121-122) | client-supplied, or owned key/OAuth pool | https://api.anthropic.com (config.py:24) | 5h/7d utilization (OAuth) or remaining counts (API key) |
| glm (z.ai) | roles generate, judge, bulk (routing.py:280) | **client key only** — proxy_owns_key False (routing.py:277-284) | https://api.z.ai, path /api/coding/paas/v4/chat/completions (routing.py:727) | Coding Plan credits + 5h/7d meters |
| kimi | roles generate, bulk (routing.py:271) | proxy owns key (routing.py:275) | configured THROTTLE_UPSTREAM | balance only |
| deepseek | roles bulk, generate (routing.py:288) | proxy owns key (routing.py:292) | configured THROTTLE_UPSTREAM | pay-go balance (402 at zero) |
| codex | role code only (routing.py:304) | sidecar owns the session (routing.py:298-306) | sidecar on :8769 | ChatGPT window, request percentages |
| minimax (mimo) | opt-in THROTTLE_MINIMAX_PLAN=1 (minimax.py:47-48) | per-credential fingerprint (minimax.py:51-53) | dedicated listener | weekly window, durable per credential |

Display-only kinds (meters, never routed): copilot (lanes.py:192-223), groq, deepinfra, plus the kimi/zai/mimo balance fallback (lanes.py:226-259).

## 2. anthropic

| Field | Contract | Evidence |
| --- | --- | --- |
| id / selection | lane anthropic; first in the generate and judge chains; generate is Anthropic-only unless overflow is enabled | routing.py:121-122, routing.py:440-456 |
| auth | client Authorization / x-api-key forwarded verbatim; bearer id = hash of the header; optional owned key or account-pool rewrite | ratelimit.py:39, proxy.py:2463-2479, proxy.py:1491-1512 |
| base URL / paths | https://api.anthropic.com; any path, built as base + "/" + path | config.py:24, forwarding.py:147-157 |
| rate-limit signals | anthropic-ratelimit-{requests,tokens,input-tokens,output-tokens}-*; OAuth anthropic-ratelimit-unified-{status,reset,5h-*,7d,7d_oi}-*; Retry-After | ratelimit.py:98-123, ratelimit.py:357 |
| action per signal | allowlist into meta; a real Retry-After pauses uncapped; unified rejected pauses to reset; allowed + low util with no header means a short concurrency cooldown; API-key counters publish gauges | ratelimit.py:136-148, proxy.py:5392-5431, ratelimit.py:343-355 |
| error taxonomy | budget vs concurrency split by _budget_under_pressure (429/503: unified headers on the response, else cached bearer state, else assume budget); entitlement 429 via _is_oauth_entitlement_refusal + _is_entitlement_refusal_attempt; 529 counted, never shrinks | proxy.py:5358-5389, ratelimit.py:280-340, proxy.py:3668 |
| quota model | OAuth 5h/7d utilization 0..1 with per-window reset epochs; API key remaining counts; credit balance from the credits report, which admits only openai and anthropic accounts and downgrades a provider-header-only balance to unknown | ratelimit.py:110-122, api_credits.py:44-140, api_credits.py:57-58, api_credits.py:92-95 |
| pricing | the only priced provider: three models, USD per million, source platform.claude.com, coverage from 28/11/2026 | price_catalog.py:153-176 |
| global state today | config.state, bearer_limiters, bearer_state, process MAX_CONCURRENT, one metrics registry | config.py:760-809, metrics.py:62 |

Synthetic probes on an OAuth token must carry the exact CLAUDE_CODE_SYSTEM_PROMPT as the first system block, or the entitlement gate refuses them (config.py:755-758, ratelimit.py:283-296).

## 3. glm — Z.AI Coding Plan

| Field | Contract | Evidence |
| --- | --- | --- |
| id / selection | lane glm; roles generate, judge, bulk; appears in every non-code chain | routing.py:277-284, routing.py:120-125 |
| auth | client-provides-key: proxy_owns_key is False, so an empty bearer map makes the lane unusable rather than open | routing.py:153-157, routing.py:277-284 |
| base URL / paths | https://api.z.ai; the only shaped path is /api/coding/paas/v4/chat/completions — a chat-completions shape, not Messages | routing.py:727, routing.py:845-854 |
| request shaping | on that endpoint only: Anthropic content blocks rewritten to chat text plus tool_calls, then body fitting drops turns | routing.py:947, routing.py:1168, forwarding.py:518-542 |
| rate-limit signals | no Retry-After header; the reset lives in the JSON body (reset_time / reset_at / resume_at, or "reset at ..." text) plus a code field | ratelimit.py:215-263 |
| action per signal | body becomes a synthesized retry-after (plus 15 s jitter), zai-error-code and zai-quota-gate; only 429/5xx bodies are read, so a 200 never costs a stream | ratelimit.py:253-263, config.py:483-485, forwarding.py:375-384 |
| error taxonomy | quota = 1308/1316/1317 (_is_zai_quota_gate); concurrency = 1302 (_is_zai_concurrency_refusal) giving a short cooldown and bounded retries, with no AIMD collapse; 402 = exhausted plan, lane closed as billing-dead | ratelimit.py:125-133, ratelimit.py:266-270, forwarding.py:262-296 (`_lane_credential_dead`); the first draft also cited config.py:291-300, which is `RATE_PUSHBACK_RETRIES`/`ZAI_CONCURRENCY_RETRIES` and not the 402 path — removed 09/12 |
| quota model | Coding Plan credits with 5h and 7d windows; meter rows carry allowance, current and remaining | lanes.py:128-150, lanes.py:366 |
| pricing | none — unknown cost, never guessed | pricing.py:97-109 |
| global state today | everything anthropic has, plus the Z.AI shaping predicate and the 1302 retry budget, which are process-wide config rather than lane-scoped | routing.py:849-854, config.py:297-300 |

## 4. kimi — Moonshot

| Field | Contract | Evidence |
| --- | --- | --- |
| id / selection | lane kimi; roles generate and bulk; middle fallback in both chains | routing.py:268-276, routing.py:121-123 |
| auth | proxy owns key: the lane injects its own credential, so a 401/403 is a lane-level dead key and never a per-client one | routing.py:275, forwarding.py:248-256 |
| base URL / paths | configured THROTTLE_UPSTREAM; egress model remap kimi-k3 for generate, kimi-k2.6 for bulk and judge | routing.py:211-215, routing.py:701-722 |
| rate-limit signals | Retry-After only; a 429 carrying "insufficient balance" or "suspended" is a billing verdict, not a rate limit | forwarding.py:259-273 |
| action per signal | the body is scanned only on 429 for the dead markers; a match closes the lane until a 2xx reopens it | forwarding.py:289-327 |
| error taxonomy | dead credential or billing via _lane_credential_dead; no provider-specific code table | forwarding.py:289-296 |
| quota model | balance only (lane.balance.total): no window, no percentage | lanes.py:226-259 |
| pricing | none — unknown cost | pricing.py:105-109 |
| global state today | a single upstream_auth_ok verdict per process (config.py:798-800), correct only because one process serves one lane | config.py:790-801 |

## 5. deepseek

| Field | Contract | Evidence |
| --- | --- | --- |
| id / selection | lane deepseek; roles bulk and generate; leads the bulk chain and fall-backs after Codex and Anthropic for code | routing.py:285-293, routing.py:121-124 |
| auth | proxy owns key | routing.py:292 |
| base URL / paths | configured THROTTLE_UPSTREAM; egress model deepseek-v4-flash for both roles | routing.py:218-221 |
| rate-limit signals | Retry-After and status only | ratelimit.py:151-163 |
| action per signal | standard pushback pause; 402 is billing-dead | proxy.py:5392-5431, forwarding.py:291 |
| error taxonomy | dead credential or billing via _lane_credential_dead; 402 "insufficient balance" is the observed zero-balance signal | forwarding.py:265-296 |
| quota model | pay-go balance; a drained wallet yields the exhausted verdict | lanes.py:345-354 |
| pricing | none — unknown cost, documented as deliberate | pricing.py:105-109 |
| global state today | as kimi | config.py:798-800 |

## 6. codex — claude-code-proxy sidecar

| Field | Contract | Evidence |
| --- | --- | --- |
| id / selection | lane codex; role code only, chosen by body shape (tools present, body at most 32 KiB, 0 < max_tokens <= 4096) rather than by model tier, and not gated by the overflow flag | routing.py:643-668, routing.py:112-124, routing.py:132-133 |
| auth | the sidecar holds its own OAuth/ChatGPT session; nothing is per-client | routing.py:294-306 |
| base URL / paths | sidecar on :8769; no model remap by default, so the client id is forwarded and the alias table lives in the sidecar; optional INGRESS_CODEX_CODE_MODEL pin | routing.py:241-245, routing.py:301-306 |
| health | the sidecar does not serve /__throttle/health; it answers /healthz with {"ok": true}, normalized at the ingress boundary and only for lane.id == "codex" | routing.py:307-311, ingress.py:835-841 |
| rate-limit signals | none parsed here — the sidecar owns translation | routing.py:294-299 |
| action per signal | standard pushback pause on whatever status the sidecar returns | proxy.py:5392-5431 |
| error taxonomy | generic status classes; no provider code table | forwarding.py:289-296 |
| quota model | ChatGPT subscription window, measured by the lane report as request percentages | lanes.py:128-134, lanes.py:366 |
| pricing | none | pricing.py:97-109 |
| global state today | as kimi, plus a special-case branch in the health normalizer keyed on the lane id string | ingress.py:840 |


## 7. minimax — M4 Token Plan profile (mimo)

| Field | Contract | Evidence |
| --- | --- | --- |
| id / selection | opt-in profile on a dedicated listener: THROTTLE_MINIMAX_PLAN=1; bearer prefix "minimax:"; it creates no service and no route lane | minimax.py:1-7, minimax.py:47-48, minimax.py:31 |
| auth | one credential resolved from x-api-key or Authorization: Bearer; identity = sha256("minimax\0" + key); conflicting or duplicate headers are refused before egress; the raw key is never persisted | minimax.py:51-101, docs/MINIMAX.md:27-44 |
| base URL / paths | dedicated listener; this profile only classifies and gates | docs/MINIMAX.md:3-6 |
| rate-limit signals | JSON code: 1039 and 2062 transient, 2056 and 2067 terminal; Retry-After numeric or HTTP-date, and zero is honored | minimax.py:32-34, docs/MINIMAX.md:21-25 |
| action per signal | headerless transient codes use the local concurrency cooldown (1-60 s); terminal codes close the credential until a measured reset; x-should-retry: false is stamped on a terminal | docs/MINIMAX.md:21-25, forwarding.py:389-390 |
| error taxonomy | terminal() and response_code(); a numeric code inside generated text is not an error | minimax.py:166-200, tests/test_minimax.py:562 |
| quota model | M4 weekly window, timestamps normalized to Unix seconds, no invented TPM or RPM ceiling | docs/MINIMAX.md:51-52, docs/MINIMAX.md:21-22 |
| pricing | none | pricing.py:97-109 |
| global state today | a durable file shared across fleet clients: THROTTLE_MINIMAX_ADMISSION_FILE as input and minimax-plan-state.json as the gateway-owned atomic output | minimax.py:202-238, minimax.py:395-405, minimax.py:576-578, docs/MINIMAX.md:12-19 |

This is the only provider whose quota evidence is deliberately cross-process, and the base commit is exactly the change that made it fleet-shared (#159). It is also the clearest existing precedent for "private quota state, shared observation file".

## 8. Error taxonomy — one table

| Meaning | Detector | Gateway action |
| --- | --- | --- |
| budget (5h/7d wall) | _budget_under_pressure then _pushback_evidence (proxy.py:5358-5389) | full AIMD_BACKOFF_S pause, clamped to MAX_HOLD_RETRY_AFTER_S = 60 |
| concurrency (Anthropic) | same detector, all windows allowed below the warn level | CONCURRENCY_COOLDOWN_S (default 2 s) |
| concurrency (Z.AI 1302) | _is_zai_concurrency_refusal (ratelimit.py:131-133) | short cooldown plus up to ZAI_CONCURRENCY_RETRIES inside ZAI_CONCURRENCY_RETRY_BUDGET_S |
| quota / TPM (Z.AI) | _is_zai_quota_gate (ratelimit.py:266-270) | pause to the body-derived reset; AIMD skip at proxy.py:5639 |
| entitlement (Anthropic OAuth) | _is_oauth_entitlement_refusal plus _is_entitlement_refusal_attempt | relay immediately with a stamped header; no retry, no pause, no shrink |
| dead credential or billing | _lane_credential_dead (forwarding.py:289-296) | close the lane until a 2xx reopens it |
| terminal plan (MiniMax) | terminal() (minimax.py:198-200) | close the credential until the measured reset |
| upstream overload 529 | counted only (M_OVERLOAD) | never shrinks |

## 9. State that is GLOBAL today and would leak between providers

| Shared object | Where | Leak mechanism |
| --- | --- | --- |
| config.UPSTREAM and every env-derived module value | config.py:24-26 (112 THROTTLE_* reads) | one process can only be one provider; isolation today is by process count, not by design |
| config.state (inflight, queued, served, upstream_auth_ok, egress, central) | config.py:760-801 | one dict per process; upstream_auth_ok is a single boolean that any lane's 401 clears |
| config.bearer_limiters / bearer_state | config.py:807-809 | keyed by bearer hash in one process-wide dict, so a minimax: hash and an Anthropic hash coexist in one map |
| AIMD live ceiling | limiter.py:808-814, per limiter | the ceiling is per bearer and correct; the table holding them is shared |
| MAX_CONCURRENT | config.py:27 | process-wide hard cap; two providers in one process would share it |
| fair queue | one FairBearerLimiter per bearer (limiter.py:795-814) | depth is provider-local per bearer, but its wait bound is a process knob |
| admission and plan files | minimax.py:576-578 | deliberately cross-process: one provider's quota observation gates every client of that plan |
| Prometheus registry | metrics.py:62 | one process-local CollectorRegistry; labels are bearer, never provider, so aggregates mix lanes |
| history ring | history.py (360 slots at 10 s) | per process; dashboard sparklines have no provider axis |
| points and settled cost | admission payload; price_catalog.py:156-176 | Anthropic-only prices mean non-Anthropic usage is unpriced, and the aggregate silently mixes priced with unpriced |
| deployment unit and Nix pin | README incident (one package for all lanes) | one bad pin 404s every lane's UI at once |
| path-based pauses | _retry_after_blocks_path (proxy.py:3252-3255) | keyed on a path suffix, not a provider: /chat/completions is shared by Z.AI, MiniMax and any future chat-shaped lane |

## 10. Isolation requirements

**Must be private to one provider — nothing else may read or write it.**

| Scope | Private state |
| --- | --- |
| every lane | upstream base URL and socket timeouts (config.py:24,116); credential source and the proxy_owns_key verdict (forwarding.py:248-256); upstream_auth_ok with error and last_check (config.py:798-800); egress probe result (config.py:787-789) |
| every lane | its own limiter table, live AIMD ceiling and queue depth (config.py:807-809, limiter.py:808-814); its own hard concurrency cap, which is today MAX_CONCURRENT (config.py:27) |
| every lane | its own rate-limit parser and header allowlist (ratelimit.py:98-123); its own error-code table (ratelimit.py:125-133, minimax.py:32-34); its own pause policy (proxy.py:5392-5431) |
| every lane | its own provider id, spelled exactly once (see section 0) |
| anthropic | the OAuth unified-window cache per bearer, and the entitlement-429 exemption (proxy.py:3668-3800) |
| glm | the chat-completions shaping predicate and body fitting (routing.py:845-854, routing.py:1168); the 1302 retry budget (config.py:297-300) |
| minimax | the credential fingerprint (minimax.py:51-53) and terminal/cooldown state per credential |
| codex | the /healthz shape adapter (ingress.py:835-841) |

**May stay shared, read-only and provider-tagged.**

| Shared thing | Condition |
| --- | --- |
| Prometheus registry | only with a mandatory provider or lane label on every series (metrics.py:62) |
| history ring | a dict keyed by provider, never one flat ring |
| price catalog | shared lookup, per-provider cards; an unknown price stays None (pricing.py:97-109) and never becomes a default rate |
| lane report reader (lanes.py) | already read-only and provider-keyed (lanes.py:46-71); safe once the naming map in section 0 is fixed |
| MiniMax admission file | the one intentional cross-process read (minimax.py:395-405); it must stay observation-only and never become a scheduler (minimax.py:240-241) |
| ingress role chains | shared policy, provided effective_chain mutating one provider's chain cannot touch another's (routing.py:440-456) |

## 11. Gaps a rebuild must decide — no source answer exists

1. **No provider identity on the wire path.** Everything is inferred from a URL hostname check (routing.py:849-854), a path suffix (proxy.py:3252-3255) or a bearer hash. A rebuild needs an explicit provider identity at request entry.
2. **No provider label in metrics.** metrics.py labels bearer only; per-lane dashboards cannot be separated without a label change.
3. **No pricing outside Anthropic** (price_catalog.py:156-176: three cards, provider anthropic, unit 1,000,000 tokens). Per-provider cost is structurally unknown today, and credit visibility is limited to the two providers the credits schema admits (api_credits.py:57-58).
4. **No per-provider concurrency** independent of the process: MAX_CONCURRENT is a module constant (config.py:27).
5. **glm depends on the client sending a valid Z.AI key** (routing.py:277-284). Any plan-admission fix that assumes a proxy-owned credential does not apply to this lane.
6. **MiniMax exists only at the base commit — and that commit is the tip.** `c966774` is `main`; `e4c3ffd` is its parent. Any future cut that moves off `main` must either keep the 762-line `minimax.py` or drop the lane deliberately; the previous text said HEAD had deleted it, which was never true.

---

## 12. Revision note (slice 10, 09/12/2026)

Two defects were reported against this inventory and both were real: the drift warning above (defect 6 — in fact backward, the tree was behind, not ahead) and one stray range in the §3 error-taxonomy cell. Both are corrected in place; no other claim changed and no citation moved.

The review's verdicts on this file were otherwise accurate, so there is nothing to add to 03 §6 for these two rows.
