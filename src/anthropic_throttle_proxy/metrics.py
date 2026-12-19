"""Prometheus metric definitions for the throttle proxy.

A single process-local ``CollectorRegistry`` keeps ``/metrics`` fully isolated
from the default global registry, so a uvicorn-style multi-worker setup could
not double-register. We currently run single-worker but keep the isolation.
"""

from __future__ import annotations

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from prometheus_client.core import GaugeMetricFamily

__all__ = [
    "CONTENT_TYPE_LATEST",
    "REGISTRY",
    "M_START_TIME",
    "M_REQUESTS",
    "M_TOKENS",
    "M_WEEKLY_BURN",
    "M_WEEKLY_BURN_ALERTS",
    "M_WEEKLY_PACING_DEFERS",
    "M_POINTS_SETTLED",
    "M_POINTS_CREDIT",
    "M_POINTS_WOULD_DEFER",
    "M_COST",
    "M_DURATION",
    "M_INFLIGHT",
    "M_QUEUED",
    "M_INFLIGHT_BEARER",
    "M_QUEUED_BEARER",
    "M_CLIENT_DISCONNECTS",
    "M_QUEUE_WAIT_TIMEOUTS",
    "M_UPSTREAM_RETRIES",
    "M_CENTRAL_STATUS",
    "M_AIMD_MAX",
    "M_AIMD_FLOOR",
    "M_AIMD_SHRINKS",
    "M_AIMD_GROWS",
    "M_AIMD_OVERLOAD",
    "M_OAUTH_ENTITLEMENT_REFUSALS",
    "M_CREDENTIAL_NUDGE",
    "M_BODY_SHRINK_TRIMMED",
    "M_BODY_SHRINK_BYTES_SAVED",
    "M_CHAT_BODY_FITTED",
    "M_CHAT_BODY_UNFITTABLE",
    "M_RATELIMIT_REQUESTS_REMAINING",
    "M_RATELIMIT_TOKENS_REMAINING",
    "M_UTIL_5H",
    "M_UTIL_7D",
    "M_UTIL_7D_OI",
    "M_KEEPALIVE_HOLDS",
    "generate_latest",
]

REGISTRY = CollectorRegistry()
# Process start time, set once in proxy.main(). A step change in this gauge is
# a restart — the proxy can be SIGKILLed mid-stream (29/05/2026: 8 in-flight
# streams dropped, the only evidence was a single journald line). Surfacing it
# as a metric makes restarts visible as a jump in Grafana/Gatus.
M_START_TIME = Gauge(
    "anthropic_proxy_start_time_seconds",
    "Unix start time of the proxy process; a step change = a restart.",
    registry=REGISTRY,
)
M_REQUESTS = Counter(
    "anthropic_requests_total",
    "Requests processed by the throttle proxy, labeled by HTTP method, status, and model.",
    ["method", "status", "model"],
    registry=REGISTRY,
)
M_OBSERVATORY_PROVIDER_ERRORS = Counter(
    "anthropic_observatory_provider_errors_total",
    "Observatory input providers that raised and were contained; the page failed closed.",
    ["provider"],
    registry=REGISTRY,
)
M_PROSPECTIVE_REFUSALS = Counter(
    "anthropic_prospective_refusals_total",
    "Strict local admission refusals, separate from provider pushback.",
    ["reason"],
    registry=REGISTRY,
)
M_PROSPECTIVE_OBSERVATIONS = Counter(
    "anthropic_prospective_observations_total",
    "Bounded shadow outcomes; unknown/dropped samples are not measured headroom.",
    ["outcome"],
    registry=REGISTRY,
)
M_CALIBRATION_SAMPLES = Counter(
    "anthropic_prospective_calibration_samples_total",
    "Observe attempt usage quality and independent terminal outcome; no content labels.",
    ["scope", "outcome", "terminal"],
    registry=REGISTRY,
)
M_CALIBRATION_TOKENS = Counter(
    "anthropic_prospective_calibration_tokens_total",
    "Paired comparable samples only; output_bound is a ceiling, not a prediction.",
    ["scope", "kind"],
    registry=REGISTRY,
)
M_CALIBRATION_INPUT_RATIO = Histogram(
    "anthropic_prospective_calibration_input_ratio",
    "Reported full input / estimated input, comparable single-scope observe attempts only.",
    ["scope"],
    buckets=(0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 3.0, 4.0, 8.0),
    registry=REGISTRY,
)
M_TOKENS = Counter(
    "anthropic_tokens_total",
    "Tokens parsed from Anthropic SSE usage blocks.",
    # kind label is one of: input | output | cache_read | cache_creation
    ["model", "kind"],
    registry=REGISTRY,
)
M_COST = Counter(
    "anthropic_cost_usd_total",
    "Estimated USD cost (from claude.com rate table) per token kind.",
    ["model", "kind"],
    registry=REGISTRY,
)
M_DURATION = Histogram(
    "anthropic_request_duration_seconds",
    "Wall-clock duration of forwarded requests (excluding queue wait).",
    ["model"],
    buckets=(0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 25.0, 60.0, 120.0, 300.0, 600.0),
    registry=REGISTRY,
)
# Spec 337 (active routing): cost accounting per lane/seat + failover observability.
# Appended-only; the historical model/kind counters above are untouched.
M_SPEND = Counter(
    "anthropic_spend_usd_total",
    "Estimated USD spend parsed from upstream usage blocks, by lane and seat.",
    ["lane", "seat", "model"],
    registry=REGISTRY,
)
M_WEEKLY_BURN = Gauge(
    "anthropic_weekly_burn_projection",
    "Projected 7d utilisation at reset (slope over the window), by bearer and window.",
    ["bearer", "window"],
    registry=REGISTRY,
)
M_WEEKLY_BURN_ALERTS = Counter(
    "anthropic_weekly_burn_alerts_total",
    "Multi-window burn alert transitions (24h and 6h projections both above 1.0).",
    ["bearer"],
    registry=REGISTRY,
)
M_WEEKLY_PACING_DEFERS = Counter(
    "anthropic_weekly_pacing_defers_total",
    "Non-priority requests refused by weekly pacing, by verdict.",
    ["reason"],
    registry=REGISTRY,
)
M_POINTS_SETTLED = Counter(
    "anthropic_points_settled_total",
    "Settled weekly-limit points debited in observe mode (100 = one account-week).",
    ["model", "project"],
    registry=REGISTRY,
)
M_POINTS_CREDIT = Gauge(
    "anthropic_points_credit",
    "Points bucket credit per account (negative = debt); observe mode only.",
    ["account"],
    registry=REGISTRY,
)
M_POINTS_WOULD_DEFER = Counter(
    "anthropic_points_would_defer_total",
    "Would-defer transitions of the points bucket in observe mode; nothing was refused.",
    ["reason"],
    registry=REGISTRY,
)
M_INFLIGHT = Gauge("anthropic_inflight", "Current in-flight requests.", registry=REGISTRY)
M_QUEUED = Gauge(
    "anthropic_queued",
    "Current queued requests waiting for the proxy limiter.",
    registry=REGISTRY,
)
# PR #562: per-bearer parallelism — distinct OAuth bearers run in distinct
# Semaphore slots so two Claude Max accounts on different hosts don't fight
# for one global slot. bearer_id = 8-hex-char sha256 of Authorization header.
M_INFLIGHT_BEARER = Gauge(
    "anthropic_inflight_per_bearer",
    "Current in-flight requests per bearer (8-hex sha256 of Authorization).",
    ["bearer"],
    registry=REGISTRY,
)
M_QUEUED_BEARER = Gauge(
    "anthropic_queued_per_bearer",
    "Current queued requests per bearer.",
    ["bearer"],
    registry=REGISTRY,
)
M_CLIENT_DISCONNECTS = Counter(
    "anthropic_client_disconnects_total",
    "Client disconnections during response stream (claude gave up / network blip).",
    registry=REGISTRY,
)
M_QUEUE_WAIT_TIMEOUTS = Counter(
    "anthropic_queue_wait_timeouts_total",
    "Requests failed fast with 503 after waiting QUEUE_MAX_WAIT_S without a slot.",
    ["bearer"],
    registry=REGISTRY,
)
M_UPSTREAM_RETRIES = Counter(
    "anthropic_upstream_retries_total",
    "Upstream-error retries (via=central failover OR direct-upstream resilience).",
    registry=REGISTRY,
)
M_CENTRAL_STATUS = Gauge(
    "anthropic_central_status",
    "Central-tier health: 1=up, 0=down, -1=unknown (no central configured).",
    registry=REGISTRY,
)
# PR #55: account-scoped endpoint truth (set by the UI's slow refresher —
# absent until THROTTLE_ACCOUNT_CRED_PATHS is configured AND a fetch lands).
M_ACCOUNT_USAGE = Gauge(
    "anthropic_account_usage_fraction",
    "Per-account unified-window utilization (0..1) from /api/oauth/usage.",
    ["account", "window"],
    registry=REGISTRY,
)
M_ACCOUNT_RESET = Gauge(
    "anthropic_account_resets_at_seconds",
    "Per-account unified-window reset instant (epoch s) from /api/oauth/usage.",
    ["account", "window"],
    registry=REGISTRY,
)
# Spec 2: the weekly per-model (scoped) meter from limits[]. Post-Nov-2025 the
# Sonnet weekly budget is SEPARATE from all-models/Opus — the representative
# 7d gauge alone can't tell which meter is filling. Labeled by the model the
# scoped window currently tracks (flips Fable→Sonnet as the client mix shifts).
M_ACCOUNT_SCOPED = Gauge(
    "anthropic_account_scoped_utilization",
    "Per-account weekly SCOPED (per-model) window utilization 0..1 from limits[].",
    ["account", "model"],
    registry=REGISTRY,
)
M_ACCOUNTS_DISTINCT = Gauge(
    "anthropic_accounts_identity_distinct",
    "1=credential files belong to distinct accounts, 0=COLLAPSED to one, -1=unknown.",
    registry=REGISTRY,
)
# FR-005: partial-collision count. M_ACCOUNTS_DISTINCT is all-or-nothing
# (collapsed only when EVERY store shares one account), so it reads 1 when
# some-but-not-all stores collide (09/07: A+B on pm.me, C distinct). This
# counts credential stores tied to a VERIFIED non-unique account (every member
# email confirmed by a live profile probe); 0 = no verified collision. A shared
# email pending/failing verification counts in M_ACCOUNT_SUSPECTED instead —
# alert on (collisions > 0 OR suspected > 0) to keep the 09/07 dead-token
# collision class visible.
M_ACCOUNT_COLLISIONS = Gauge(
    "anthropic_account_identity_collisions",
    "Credential stores resolving to a VERIFIED non-unique account identity "
    "(duplicate-account collision; mutually revokes refresh tokens). 0=none verified.",
    registry=REGISTRY,
)
M_ACCOUNT_SUSPECTED = Gauge(
    "anthropic_account_identity_suspected",
    "Credential stores in a SUSPECTED shared-account group (shared email with an "
    "unverified member — stale label or dead token) pending live-probe verification.",
    registry=REGISTRY,
)
# PR #575: AIMD ceiling per bearer + shrink counter.
# Subscription-lane report (NixOS modules.home.throttleLanes). Every meter the
# host pays for, including the lanes this proxy does NOT route (Codex accounts,
# Copilot), so Grafana can alert on "Anthropic capped while ChatGPT idle".
M_LANE_USED = Gauge(
    "subscription_lane_used_percent",
    "Per-lane meter fill 0..100 from the out-of-process lane report.",
    ["lane", "family", "meter"],
    registry=REGISTRY,
)
M_LANE_REPORT_AGE = Gauge(
    "subscription_lane_report_age_seconds",
    "Age of the lane report file. Grows without bound when the probe timer dies.",
    registry=REGISTRY,
)
M_AIMD_MAX = Gauge(
    "anthropic_aimd_max_concurrent",
    "Current AIMD ceiling (mutable per-bearer max_concurrent).",
    ["bearer"],
    registry=REGISTRY,
)
# Free-gate observability (19/10/2026 incident): the AIMD ceiling alone cannot
# tell a *healthy* low ceiling from a *pinned* one. During the 18:57-19:06 go-gate
# incident the shared bearer e574f38a shrank 8 -> 5 -> 3 -> 2 -> 1 in seven
# minutes and then rested at the floor; every other request was refused 503
# because the drain estimate (210-355 s) exceeded the 180 s client wait budget.
# `anthropic_aimd_max_concurrent` showed `1` — a value that is equally correct
# for a cold, idle bearer. Pairing it with the configured floor makes the
# condition machine-checkable: `max_concurrent <= floor` sustained is a pin.
#
# The floor is read at SCRAPE time rather than set once, because
# `THROTTLE_AIMD_MIN` is hot-tunable through the config-knob surface; a gauge
# set at import would go stale the moment an operator raised the floor.
M_AIMD_FLOOR_NAME = "anthropic_aimd_floor"


class _AimdFloorCollector:
    """Emit ``anthropic_aimd_floor{bearer}`` from live config at scrape time."""

    def collect(self):
        """Prometheus Collector protocol entrypoint (gauge/counter snapshots)."""
        from . import config

        floor = float(config.AIMD_MIN)
        family = GaugeMetricFamily(
            M_AIMD_FLOOR_NAME,
            "Configured AIMD floor (THROTTLE_AIMD_MIN) the live ceiling must not "
            "rest at or below; sustained max_concurrent <= floor is a pinned bearer.",
            labels=["bearer"],
        )
        bearers = sorted(getattr(config, "bearer_limiters", {}) or {})
        # Before the first request no bearer exists yet; publish the process-wide
        # floor under the `_anon` slot so a watchdog has a value on a cold gate
        # instead of an absent series (absent != healthy).
        for bid in bearers or ["_anon"]:
            family.add_metric([bid], floor)
        yield family


M_AIMD_FLOOR = _AimdFloorCollector()
REGISTRY.register(M_AIMD_FLOOR)
M_AIMD_SHRINKS = Counter(
    "anthropic_aimd_shrinks_total",
    "AIMD multiplicative-decrease events triggered by upstream rate pushback (429/503).",
    ["bearer", "status"],
    registry=REGISTRY,
)
M_AIMD_GROWS = Counter(
    "anthropic_aimd_grows_total",
    "AIMD additive-increase events after sustained successes past cooldown.",
    ["bearer"],
    registry=REGISTRY,
)
M_AIMD_OVERLOAD = Counter(
    "anthropic_overload_total",
    "Upstream 529 overloaded events (Anthropic-side capacity, not your usage). "
    "Does NOT shrink the ceiling; retry-after is still honored.",
    ["bearer"],
    registry=REGISTRY,
)
M_OAUTH_ENTITLEMENT_REFUSALS = Counter(
    "anthropic_oauth_entitlement_refusals_total",
    "Masked 429s from Anthropic's OAuth entitlement gate: the request's first "
    "system block was not the Claude Code identity string, so a subscription "
    "bearer is refused regardless of quota. Never shrinks, pauses, or retries.",
    ["bearer", "model"],
    registry=REGISTRY,
)
# Credential-failover nudge: when the captive broker swaps the fleet's single
# active credential file to the other account on a 7d limit, a still-running
# tab keeps the old (now-exhausted) token in memory. Instead of fast-failing it
# for the multi-day Retry-After, the proxy returns a LOCAL 401 so claude's 401
# self-heal re-reads the swapped file and adopts the live account (no restart).
# This is NOT a rewritten upstream token (invariant #2/#5 hold).
M_CREDENTIAL_NUDGE = Counter(
    "anthropic_credential_nudge_total",
    "Local 401 nudges sent to stale tabs after a captive-broker account swap, "
    "so claude re-reads the swapped credential and adopts the live account.",
    ["bearer"],
    registry=REGISTRY,
)
# PR #15: body_shrink counters. ``still_oversize`` label is "true" when the
# trim could not get the body under the soft cap (a single huge attachment
# in the last KEEP_TURNS messages — operator should chase client-side fix).
M_BODY_SHRINK_TRIMMED = Counter(
    "anthropic_body_shrink_trimmed_total",
    "POST /v1/messages bodies trimmed by the proxy to fit under Anthropic's 32MB cap.",
    ["model", "still_oversize"],
    registry=REGISTRY,
)
M_BODY_SHRINK_BYTES_SAVED = Counter(
    "anthropic_body_shrink_bytes_saved_total",
    "Bytes removed from POST /v1/messages bodies by tool_result trimming.",
    ["model"],
    registry=REGISTRY,
)
# The Z.AI coding lane's own budget, counted separately from body_shrink: the
# lever is different (whole oldest turns vs tool_result stubs) and only this one
# can shrink a string-content body. A non-zero rate means sessions on that lane
# are having history clipped — the alternative was a 413 that never recovers.
M_CHAT_BODY_FITTED = Counter(
    "anthropic_chat_body_fitted_total",
    "Z.AI coding chat-completions bodies whose oldest turns were dropped to fit "
    "this lane's unpublished request budget.",
    registry=REGISTRY,
)
# The honest sibling: over budget and NOT fittable even after dropping every turn
# outside the protected tail. This is the counter that stays red when the lane's
# real ceiling turns out to be below the guessed budget, so a green
# M_CHAT_BODY_FITTED can never be mistaken for "the 413 is gone".
M_CHAT_BODY_UNFITTABLE = Counter(
    "anthropic_chat_body_unfittable_total",
    "Z.AI coding chat-completions bodies left over budget after every droppable "
    "turn was dropped, and therefore forwarded unchanged.",
    registry=REGISTRY,
)
# Last-seen upstream rate-limit headroom per bearer (proactive-pacing signal).
M_RATELIMIT_REQUESTS_REMAINING = Gauge(
    "anthropic_ratelimit_requests_remaining",
    "Last-seen anthropic-ratelimit-requests-remaining header value.",
    ["bearer"],
    registry=REGISTRY,
)
M_RATELIMIT_TOKENS_REMAINING = Gauge(
    "anthropic_ratelimit_tokens_remaining",
    "Last-seen anthropic-ratelimit-tokens-remaining header value.",
    ["bearer"],
    registry=REGISTRY,
)
# OAuth (Claude Code Max/Pro) unified-window utilization (0..1). The OAuth
# regime is gated by a 5-hour rolling + 7-day weekly window rather than
# RPM/ITPM/OTPM, reported via anthropic-ratelimit-unified-*-utilization.
M_UTIL_5H = Gauge(
    "anthropic_ratelimit_unified_5h_utilization",
    "OAuth 5-hour rolling window utilization (0..1).",
    ["bearer"],
    registry=REGISTRY,
)
M_UTIL_7D = Gauge(
    "anthropic_ratelimit_unified_7d_utilization",
    "OAuth 7-day weekly window utilization (0..1).",
    ["bearer"],
    registry=REGISTRY,
)
M_UTIL_7D_OI = Gauge(
    "anthropic_ratelimit_unified_7d_oi_utilization",
    "OAuth Fable bucket (7d_oi) utilization (0..1). The bucket is half the weekly limit; "
    "only Fable responses report it, so the gauge holds the last Fable reading.",
    ["bearer"],
    registry=REGISTRY,
)
M_UTIL_WARNINGS = Counter(
    "anthropic_ratelimit_unified_warnings_total",
    "Binding unified window crossed THROTTLE_UTILIZATION_WARN while still "
    "'allowed' — the early signal before a 'rejected'/429. Counted once per "
    "(bearer, window) reset cycle. Warn-only: does NOT shrink the ceiling.",
    ["bearer", "window"],
    registry=REGISTRY,
)
# Spec 085 / pane-19 gap: the 7d brake (THROTTLE_UTILIZATION_TARGET) shipped in
# #80 but defaults to 0 (off), so it can sit silently dormant while accounts
# march to a hard 1.0 lockout. These make the disabled state a first-class,
# alertable signal without changing throttle behavior (warn-only, safe).
M_BRAKE_ENABLED = Gauge(
    "anthropic_util_brake_enabled",
    "1 when the utilization brake (THROTTLE_UTILIZATION_TARGET>0) is active, else 0.",
    registry=REGISTRY,
)
M_BRAKE_DISABLED_HOT = Counter(
    "anthropic_util_brake_disabled_hot_total",
    "Early-warnings fired while the brake was DISABLED — an account crossed the "
    "warn line with no glide and will hard-lock at 1.0 into a multi-day lockout.",
    ["bearer", "window"],
    registry=REGISTRY,
)

# Spec 092 SSE keepalive-hold: counts holds by outcome. ``outcome="streamed"``
# when an internal retry succeeded and the real upstream body was piped through
# the open 200 SSE response; ``outcome="errored"`` when the hold exhausted its
# wait-budget and the bound-exhausted SSE error tail fired.
M_KEEPALIVE_HOLDS = Counter(
    "anthropic_keepalive_holds_total",
    "SSE keepalive-holds fired for TRANSIENT throttle on streaming requests. "
    "outcome=streamed: upstream eventually returned 200 through the open response. "
    "outcome=errored: wait-budget exhausted; SSE error event sent instead of banner.",
    ["outcome"],
    registry=REGISTRY,
)
