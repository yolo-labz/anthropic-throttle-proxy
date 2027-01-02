"""Anthropic API throttle proxy with optional central-tier fanout.

Two roles (same binary, different env):

LOCAL ROLE (default, ANTHROPIC_BASE_URL=http://127.0.0.1:8765):
    - Per-device proxy that every claude/opencode/codex client points at.
    - Tries to forward to $THROTTLE_CENTRAL_URL first; if that fails any
      health check (`/__throttle/health`) the request goes direct to
      $THROTTLE_UPSTREAM. So `dokku ps:scale anthropic-throttle 0` →
      transparent fallback to per-device serialization.
    - THROTTLE_QUEUE_MODE controls dispatch + observation independently:
      `off`     — pass-through. No queue, no AIMD counters.
      `observe` — no queue (PR #580). AIMD counters DO move on upstream
                  429/503/529, so /__throttle/health + Prometheus surface
                  early-warning signal while clients see no slow-down.
      `fair` / `reactive` — queue + AIMD. `reactive` is a legacy alias;
                  semantically identical to `fair`. Use `observe` if you
                  want AIMD signal WITHOUT queue stall.

CENTRAL ROLE (Dokku app on tailnet, no THROTTLE_CENTRAL_URL):
    - Uses the same queue mode as local. queue_mode=off means central is
      only a routing and observability point, not a bottleneck.
    - Listens on $THROTTLE_HOST:$THROTTLE_PORT — typical = 0.0.0.0:8765
      inside the container, exposed only to the tailnet by Dokku.

Health endpoint /__throttle/health returns: inflight, queued, served,
max_concurrent, upstream, central_url (or "" if local-direct), and the
most recent central-check status (`up`/`down`/`unknown`).

Module layout (PR: SonarQube clean-up). The hot-path helpers are split across
focused sibling modules — :mod:`config`, :mod:`metrics`, :mod:`pricing`,
:mod:`pacing`, :mod:`limiter`, :mod:`ratelimit`, :mod:`forwarding`. This module
keeps the request ``handler`` + control endpoints,
and re-exports the public names so ``from .. import proxy`` (ui.routes) and the
test-suite keep working unchanged.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import socket
import time
import zlib
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

from . import __build__ as _build_identity
from . import __version__ as _version
from . import account_pool as _account_pool
from . import api_credits as _api_credits
from . import config, reserve_observer, usage_ledger
from . import consumers as _consumers
from . import free_budget as _free_budget
from . import history as _history
from . import lanes as _lanes
from . import limiter as _limiter
from . import metered_spend as _metered_spend
from . import minimax as _minimax
from . import model_retry as _model_retry
from . import pacing as _pacing
from . import points as _points
from . import session_affinity as _session_affinity
from . import summary_breaker as _summary_breaker
from . import usage_allocator as _usage_allocator
from . import vertex as _vertex
from .body_shrink import shrink_body
from .capability import attach_capability, record_loaded_module

# Re-exported config (env scalars + shared mutable state + log + HOP_HEADERS).
# These are the proxy module's stable public surface; ``ui.routes`` does
# ``from .. import proxy`` and reads ``proxy.MAX_CONCURRENT`` etc., and the
# test-suite imports the AIMD names from here. ``__all__`` (below)
# declares them as exports so they are not flagged as unused.
from .config import (
    AIMD_BACKOFF_S,
    AIMD_DECREASE,
    AIMD_INITIAL_CONCURRENT,
    AIMD_MIN,
    AIMD_RAMP_AFTER,
    AIMD_STATUSES,
    CENTRAL_FORWARD_TIMEOUT,
    CENTRAL_HEALTH_INTERVAL,
    CENTRAL_HEALTH_PATH,
    CENTRAL_HEALTH_TIMEOUT,
    CENTRAL_URL,
    CLAUDE_CODE_SYSTEM_PROMPT,
    HOP_HEADERS,
    LISTEN_HOST,
    LISTEN_PORT,
    MAX_CONCURRENT,
    MAX_HOLD_RETRY_AFTER_S,
    MIN_DISPATCH_GAP_S,
    OVERLOAD_STATUSES,
    QUEUE_MODE,
    RATE_PUSHBACK_RETRIES,
    THROTTLE_STATUSES,
    UPSTREAM,
    bearer_limiters,
    bearer_state,
    log,
    log_mode,
    state,
)
from .forwarding import (
    RetryableStatusError,
    StreamCommittedError,
    _forward_once,
    capture_response_chunk,
    central_health_loop,
    direct_target,
    is_central_response,
    note_upstream_auth,
    notify_success_headers,
    pick_target,
    reconcile_attempt_body,
    set_success_headers_callback,
    stamp_proxy_marker,
)
from .limiter import (
    FairBearerLimiter,
    QueueLeft,
    QueueWaitTimeout,
    _FairSlotContext,
    _get_bearer_limiter,
    budget_floored_retry_after,
    cold_drain_estimate,
)
from .metrics import (
    CONTENT_TYPE_LATEST,
    M_ACCOUNT_COLLISIONS,
    M_ACCOUNT_SUSPECTED,
    M_AIMD_GROWS,
    M_AIMD_MAX,
    M_AIMD_OVERLOAD,
    M_AIMD_SHRINKS,
    M_BODY_SHRINK_BYTES_SAVED,
    M_BODY_SHRINK_TRIMMED,
    M_BRAKE_DISABLED_HOT,
    M_BRAKE_ENABLED,
    M_CENTRAL_STATUS,
    M_CLIENT_DISCONNECTS,
    M_COST,
    M_CREDENTIAL_NUDGE,
    M_DURATION,
    M_INFLIGHT,
    M_INFLIGHT_BEARER,
    M_KEEPALIVE_HOLDS,
    M_OAUTH_ENTITLEMENT_REFUSALS,
    M_POINTS_CREDIT,
    M_POINTS_SETTLED,
    M_POINTS_WOULD_DEFER,
    M_QUEUE_WAIT_TIMEOUTS,
    M_QUEUED,
    M_QUEUED_BEARER,
    M_REQUESTS,
    M_SPEND,
    M_START_TIME,
    M_TOKENS,
    M_UPSTREAM_RETRIES,
    M_UTIL_5H,
    M_UTIL_7D,
    M_UTIL_7D_OI,
    M_UTIL_WARNINGS,
    M_WEEKLY_BURN,
    M_WEEKLY_BURN_ALERTS,
    M_WEEKLY_PACING_DEFERS,
    REGISTRY,
    generate_latest,
)
from .pricing import _pricing_for, costs_for_usage
from .project_share import PROJECT_HEADER as _PROJECT_HEADER
from .project_share import SEAT_HEADER as _SEAT_HEADER
from .project_share import SHARE as _PROJECT_SHARE
from .project_share import project_of as _project_of
from .project_share import seat_of as _seat_of
from .ratelimit import (
    API_KEY_BEARER_ID,
    _api_key_id,
    _bearer_id,
    _binding_utilization,
    _binding_window,
    _client_id,
    _extract_model_from_body,
    _extract_ratelimit,
    _extract_zai_ratelimit_from_body,
    _is_oauth_entitlement_refusal,
    _is_zai_concurrency_refusal,
    _is_zai_quota_gate,
    _parse_retry_after,
    _parse_sse_usage,
    _parse_sse_usage_with_cache_tiers,
    _parse_unified,
    _publish_ratelimit_gauges,
    _short_request_hint,
)
from .routing import LANE_UNMARKED_BODY as _LANE_UNMARKED_BODY
from .routing import bearer_usable as _bearer_usable
from .routing import lane_usable as _lane_usable
from .routing import unified_live_view as _unified_live_view

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    # The route/probe operations a request's pre-dispatch gate can invoke.
    # Named once so the phase helpers can take them without repeating four long
    # annotations (and so two near-identical signatures are not mistaken for
    # duplication). Annotation-only: never evaluated at runtime.
    _FinishProbe = Callable[..., None]
    _TryReroute = Callable[[str, float, str], tuple[str, dict[str, str]] | None]
    _Reroute = Callable[[], tuple[str, dict[str, str]]]
    _WaitAlternate = Callable[[], Awaitable[bool]]
    _WaitReval = Callable[[Callable[[], Awaitable[None]]], Awaitable[bool]]

record_loaded_module(__file__)

# Public surface re-exported from the focused sibling modules + defined here.
# Declared so static analysis treats the re-exports above as intentional.
__all__ = [
    # config scalars + shared state
    "AIMD_BACKOFF_S",
    "AIMD_DECREASE",
    "AIMD_INITIAL_CONCURRENT",
    "AIMD_MIN",
    "AIMD_RAMP_AFTER",
    "AIMD_STATUSES",
    "CENTRAL_FORWARD_TIMEOUT",
    "CENTRAL_HEALTH_INTERVAL",
    "CENTRAL_HEALTH_PATH",
    "CENTRAL_HEALTH_TIMEOUT",
    "CENTRAL_URL",
    "HOP_HEADERS",
    "LISTEN_HOST",
    "LISTEN_PORT",
    "MAX_CONCURRENT",
    "MAX_HOLD_RETRY_AFTER_S",
    "MIN_DISPATCH_GAP_S",
    "OVERLOAD_STATUSES",
    "QUEUE_MODE",
    "RATE_PUSHBACK_RETRIES",
    "THROTTLE_STATUSES",
    "UPSTREAM",
    "bearer_limiters",
    "bearer_state",
    "log",
    "log_mode",
    "state",
    # forwarding / limiter / pricing / ratelimit helpers
    "FairBearerLimiter",
    "_get_bearer_limiter",
    "_forward_once",
    "central_health_loop",
    "pick_target",
    "_pricing_for",
    "_bearer_id",
    "_binding_utilization",
    "_binding_window",
    "_client_id",
    "_extract_model_from_body",
    "_extract_ratelimit",
    "API_KEY_BEARER_ID",
    "_extract_zai_ratelimit_from_body",
    "_is_oauth_entitlement_refusal",
    "_is_zai_concurrency_refusal",
    "_is_zai_quota_gate",
    "_parse_retry_after",
    "_parse_sse_usage",
    "_parse_unified",
    "_publish_ratelimit_gauges",
    # metrics
    "CONTENT_TYPE_LATEST",
    "REGISTRY",
    "generate_latest",
    "M_AIMD_GROWS",
    "M_AIMD_MAX",
    "M_AIMD_OVERLOAD",
    "M_AIMD_SHRINKS",
    "M_CREDENTIAL_NUDGE",
    "M_CENTRAL_STATUS",
    "M_CLIENT_DISCONNECTS",
    "M_COST",
    "M_DURATION",
    "M_INFLIGHT",
    "M_INFLIGHT_BEARER",
    "M_QUEUED",
    "M_QUEUED_BEARER",
    "M_REQUESTS",
    "M_SPEND",
    "M_START_TIME",
    "M_TOKENS",
    "M_UPSTREAM_RETRIES",
    "M_UTIL_5H",
    "M_UTIL_7D",
    "M_UTIL_7D_OI",
    "M_UTIL_WARNINGS",
    "M_KEEPALIVE_HOLDS",
    # defined in this module
    "UTILIZATION_TARGET",
    "UTILIZATION_WARN",
    "_apply_unified",
    "handler",
    "health",
    "metrics",
    "root_probe",
    "statusline",
    "main",
]

# WS-B2: OAuth unified-window utilization pacing. When > 0, once the binding
# window's utilization crosses this fraction (while still "allowed"), shrink the
# ceiling one AIMD step to ease off BEFORE hitting "rejected" — "glide near the
# limit without hitting it". 0 = disabled (surface utilization only). The
# proactive pause on an already-"rejected" window is unconditional (it just
# preempts a 429 you'd otherwise get).
#
# Defined HERE (not in config) because the test-suite monkeypatches it on the
# ``proxy`` namespace, and ``_apply_unified`` below reads the module global.
UTILIZATION_TARGET = float(os.environ.get("THROTTLE_UTILIZATION_TARGET", "0"))

# WS-B2 early-warning (observability only). When the binding unified window
# crosses this fraction while still "allowed", emit ONE WARNING line + a counter
# per (bearer, reset-window) — the pre-"rejected" signal the journal previously
# lacked (the 06/06/2026 5h-window incident logged nothing until the 429 itself).
# Warn-ONLY: it never shrinks the ceiling, so it is INDEPENDENT of
# UTILIZATION_TARGET (which IS a brake, default off) and safe to leave on. Set
# <= 0 to disable. Defined here (not config) for the same monkeypatch reason as
# UTILIZATION_TARGET.
UTILIZATION_WARN = float(os.environ.get("THROTTLE_UTILIZATION_WARN", "0.9"))

# How long a bearer's cached unified state stays trustworthy for classifying a
# 429 that arrived WITHOUT unified headers (see _budget_under_pressure). This is
# the discriminator between the two headerless-429 shapes: a concurrency storm
# interleaves successful streams that DO carry headers, so the cache keeps
# refreshing and stays fresh; a genuine budget wall 429s *every* response, so no
# refresh arrives and the cache ages past this window → we fall back to the
# conservative "assume budget" default. Long enough to bridge a concurrency
# storm's 429 bursts, short enough that a real wall is not read off a stale
# "allowed" sample. ponytail: fixed window, not a knob — tune here if the burst
# cadence changes.
UNIFIED_CACHE_FRESH_S = float(os.environ.get("THROTTLE_UNIFIED_CACHE_FRESH_S", "120"))

# Budget-paced routing (spec 4). Window lengths feed the elapsed-fraction pacing
# math; the elapsed-fraction FLOOR stops an early-cycle window (reset far away)
# from dividing pace toward infinity; the pacing SPAN is kept strictly below the
# inflight weight (10.0 in the score) so queue + inflight pressure always
# outweigh the pacing tie-breaker — the anti-dogpile invariant. The per-request
# util cost gives pacing an "after this request" projection; it is deliberately
# small because utilization is normalized 0..1 with no absolute cap on the hot
# path (a tier weight scales it, Opus/Fable heaviest).
_WINDOW_5H_S = 5 * 3600.0
_WINDOW_7D_S = 7 * 86400.0
_PACE_ELAPSED_FLOOR = 0.02
_PACING_SPAN = 9.0
_DEFAULT_REQUEST_UTIL_COST = 0.005
_TYPICAL_MAX_TOKENS = 4096.0
# Slope debt is a routing penalty for accounts burning faster than their
# reset-window pace. It is intentionally below one queued request (100.0), so
# a badly queued safe account can still lose to a merely-overpace account, but
# it is strong enough that the selector does not keep spending a near-empty
# window just because its current queue is short.
_OVERPACE_SURCHARGE = 60.0
# budget_paced weekly share: an account whose 7d pace exceeds 1x has its share
# scaled by max(0, 1 - k*(pace-1)); at k=2 it reaches zero share at 1.5x.
_WEEKLY_PACE_K = 2.0
# Weekly share term: S*(1-exp(-k/K)), monotone in k=(requests+1)/w, bounded by S.
# S must stay below the warning step (80) and the queue-vs-warning margin (100-80=20),
# so queue dominance and the warning surcharge still decide the old backpressure tests.
# It may exceed one inflight step (10): that is the deliberate relaxation that lets the
# weekly share steer the split under load. Queue depth (100) still outranks it.
_WEEKLY_SHARE_SPAN = 19.0
_WEEKLY_SHARE_K = 1000.0
_QUEUE_SPILLOVER_LOAD_THRESHOLD = 100.0
_TARGET_SPILLOVER_SURCHARGE = 100.0
# Keep below one queued-request weight (100.0): a warning account stays protected
# under light inflight-only load, but strict-account queueing can spend it.
_WARNING_BACKPRESSURE_SURCHARGE = 80.0
# A bearer inside a SHORT Retry-After window (≤ MAX_HOLD_RETRY_AFTER_S) stays
# routable — the dispatch path can hold through it (wait_retry_after). Price
# each remaining second like one inflight request (10.0), so a clean account
# always outranks it but it still beats the no-candidate fallback. 15/07/2026
# incident: a 2 s window on the only healthy account hard-gated it to inf,
# routing fell back to the incoming DEAD bearer (41 h window) and the request
# fast-failed instead of holding 2 s.
_RETRY_AFTER_SURCHARGE_PER_S = 10.0


# Strong refs to fire-and-forget tasks. asyncio only keeps a weak reference to
# a task, so a bare `create_task(...)` whose result is never awaited can be
# garbage-collected mid-flight. Hold the ref until the task is done.
_background_tasks: set[asyncio.Task] = set()

# Storm early-warning latch. The process-global upstream-retry counter only
# grows; we want ONE WARNING line each time it crosses STORM_WARN_RETRIES, not
# one per request once it's over. Latch on the way up, reset when the counter
# falls back below the threshold (a fresh process or a manual state reset) so a
# later storm warns again.
_storm_warned = False


def _maybe_warn_storm(retries: int) -> None:
    """Emit one WARNING line per upward crossing of ``config.STORM_WARN_RETRIES``.

    Reads ``config.STORM_WARN_RETRIES`` via attribute access so a future runtime
    override is honoured. No-op when the threshold is non-positive (disabled).
    """
    global _storm_warned
    threshold = config.STORM_WARN_RETRIES
    if threshold <= 0:
        return
    if retries >= threshold:
        if not _storm_warned:
            _storm_warned = True
            log(
                f"STORM WARNING: upstream retries={retries} exceeded "
                f"THROTTLE_STORM_WARN_RETRIES={threshold} — likely a "
                f"stale-token / 429 storm"
            )
    elif _storm_warned:
        _storm_warned = False


_direct_fallback_lock: asyncio.Lock | None = None
_api_key_cache: tuple[int, int, str, str] | None = None


def _api_key_bid(token: str) -> str:
    return _api_key_id(token)


def _is_api_key_bid(bid: str) -> bool:
    return bid.startswith("api-")


def _effective_admission(bid: str = "") -> tuple[str, int]:
    """Admission mode and hard cap for this request.

    Local deployments normally run ``THROTTLE_QUEUE_MODE=off`` because the
    central tier owns the fleet-wide fair queue. Runtime evidence from Opus
    4.7/1M bursts showed central-only admission reacts too late for same-host
    dogpiles, so a central-backed local proxy still keeps a small fair queue.
    """
    if _is_api_key_bid(bid):
        hard = config.API_KEY_MAX_CONCURRENT
        if config.QUEUE_MODE == "off" and config.CENTRAL_URL:
            return "fair", hard
        return config.QUEUE_MODE, hard
    if config.QUEUE_MODE == "off" and config.CENTRAL_URL:
        return "fair", max(1, min(config.CENTRAL_LOCAL_MAX_CONCURRENT, config.MAX_CONCURRENT))
    return config.QUEUE_MODE, config.MAX_CONCURRENT


def _get_direct_fallback_lock() -> asyncio.Lock:
    """Process-wide gate for direct retries after a central forward failure."""
    global _direct_fallback_lock
    if _direct_fallback_lock is None:
        _direct_fallback_lock = asyncio.Lock()
    return _direct_fallback_lock


def _per_reset_debounce_key(prefix: str, reset: int | None) -> str:
    """One stable key per (prefix, reset window) for once-per-window debouncing.

    Falls back to an AIMD-backoff time bucket when the reset epoch is missing,
    so a window with no reset header still debounces instead of firing per
    response. Shared by the warn signal and the opt-in glide.
    """
    if reset:
        return f"{prefix}:{reset}"
    cooldown = max(1.0, config.AIMD_BACKOFF_S)
    return f"{prefix}:bucket:{int(time.time() // cooldown)}"


def _maybe_warn_unified(
    bid: str,
    bstate: dict[str, object],
    unified: Mapping[str, object],
) -> None:
    """Emit ONE early-warning per (bearer, window, reset) when nearing the cap.

    Warn-ONLY: never shrinks the ceiling (that is ``UTILIZATION_TARGET``'s job,
    default off), so it is safe to leave on and gives the pre-"rejected" signal
    the journal previously lacked. Flat guard clauses keep cognitive complexity
    low. No-op when disabled or below threshold.
    """
    if UTILIZATION_WARN <= 0:
        return
    binding = _binding_utilization(unified)
    if binding is None or binding < UTILIZATION_WARN:
        return
    window = _binding_window(unified) or "?"
    reset = unified.get(f"reset_{window}") or unified.get("reset")
    warn_key = _per_reset_debounce_key(window, reset)
    if bstate.get("_util_warn_key") == warn_key:
        return
    bstate["_util_warn_key"] = warn_key
    M_UTIL_WARNINGS.labels(bearer=bid, window=window).inc()
    reset_in = int(reset - time.time()) if reset else -1
    log(
        f"unified-warning bid={bid} window={window} "
        f"util={binding:.2f}>={UTILIZATION_WARN:.2f} reset_in={reset_in}s "
        "(approaching cap, still allowed)"
    )
    _note_brake_disabled_hot(bid, bstate, unified)


def _note_brake_disabled_hot(
    bid: str,
    bstate: dict[str, object],
    unified: Mapping[str, object],
) -> None:
    """Fire the disabled-brake visibility ONCE per (bearer, window, reset).

    An account is 'hot while unbraked' whether it is APPROACHING the cap (the
    warn path) or ALREADY rejected/hard-locked. Codex MAJOR: the rejected path
    returns before the warn, so a sample first seen as ``rejected`` never fired
    the metric that exists precisely to surface that hard-lock. Own debounce key
    so it fires once regardless of which path observes it first. No-op when the
    brake is armed.
    """
    if UTILIZATION_TARGET > 0:
        return
    window = _binding_window(unified) or "?"
    reset = unified.get(f"reset_{window}") or unified.get("reset")
    key = _per_reset_debounce_key(window, reset)
    if bstate.get("_brake_hot_key") == key:
        return
    bstate["_brake_hot_key"] = key
    M_BRAKE_DISABLED_HOT.labels(bearer=bid, window=window).inc()
    log(
        f"BRAKE DISABLED bid={bid} window={window} (THROTTLE_UTILIZATION_TARGET=0) — "
        "no glide; this window hard-locks at 1.0 into a multi-day lockout. "
        "Set the target to brake."
    )


# A five_hour reset is at most 5 h away; anything longer is a bad reading, not a
# window we should hold a bearer for. Slack covers clock skew on the reset epoch.
_FIVE_HOUR_MAX_PAUSE_S = 5 * 3600 + 300


def _maybe_guard_five_hour(bid: str, usage: Mapping[str, object], now: float) -> None:
    """Opt-in 5h guard fed by the account usage endpoint (THROTTLE_5H_SOURCE).

    Exists because upstream stopped sending ``anthropic-ratelimit-unified-5h-*``
    (last observed 2026-10-31T20:45Z): ``_apply_unified`` then has no 5h window to
    bind on and ``_binding_utilization`` silently falls back to 7d, so a five-hour
    wall can only be met reactively by a 429. This feeds the same helpers the
    header path uses instead of inventing a second policy:

    * ``observe`` — ``_maybe_warn_unified`` on a synthetic five_hour window: one
      log line + ``anthropic_ratelimit_unified_warnings_total{window="5h"}``,
      debounced once per reset.
    * ``enforce`` — additionally hold the bearer until the 5h reset the way a
      rejected window does (``note_retry_after``), so dispatch waits instead of
      spending the wall.

    ``off`` is a pure no-op, and absent five_hour data always falls through to
    today's behaviour: this must never harden UNKNOWN into a block.
    """
    mode = config.FIVE_HOUR_SOURCE
    if mode == "off":
        return
    util_5h = usage.get("util_5h")
    reset_5h = usage.get("reset_5h")
    if not isinstance(util_5h, (int, float)) or not isinstance(reset_5h, (int, float)):
        return
    unified: dict[str, object] = {
        "util_5h": float(util_5h),
        "reset_5h": int(reset_5h),
        "representative_claim": "five_hour",
    }
    bstate = config.bearer_state.setdefault(bid, {})
    _maybe_warn_unified(bid, bstate, unified)
    if mode != "enforce" or float(util_5h) < 1.0:
        return
    pause = min(max(0.0, float(reset_5h) - now), _FIVE_HOUR_MAX_PAUSE_S)
    if pause <= 0:
        return
    limiter = config.bearer_limiters.get(bid)
    note = getattr(limiter, "note_retry_after", None)
    if note is None:
        return
    note(pause)
    log(f"five-hour-enforce bid={bid} util={float(util_5h):.2f} pause={int(pause)}s until 5h reset")


def _publish_unified_gauges(bid: str, unified: Mapping[str, object]) -> None:
    """Mirror the 5h/7d/Fable utilization fractions onto their Prometheus gauges."""
    if unified.get("util_5h") is not None:
        M_UTIL_5H.labels(bearer=bid).set(unified["util_5h"])
    if unified.get("util_7d") is not None:
        M_UTIL_7D.labels(bearer=bid).set(unified["util_7d"])
    if unified.get("util_7d_oi") is not None:
        M_UTIL_7D_OI.labels(bearer=bid).set(unified["util_7d_oi"])


def _keep_fable_bucket(bstate: dict[str, object], unified: Mapping[str, object]) -> None:
    """Remember the last Fable-bucket (``7d_oi``) reading for this bearer.

    Only Fable responses carry the ``7d_oi`` headers (measured 11/11/2026: Opus and
    Sonnet 200s on the same account omit them), and ``bstate["unified"]`` is replaced
    by every response. Without this copy the next non-Fable response erases the
    Fable meter from the recorder, the health view and the dashboard.
    """
    if unified.get("util_7d_oi") is None:
        return
    bstate["fable_bucket"] = {
        "util_7d_oi": unified.get("util_7d_oi"),
        "status_7d_oi": unified.get("status_7d_oi"),
        "reset_7d_oi": unified.get("reset_7d_oi"),
        "at": time.time(),
    }


def _budget_pacing_target() -> float:
    """Soft utilization target used by reset-aware account routing."""
    if UTILIZATION_TARGET > 0:
        return min(max(UTILIZATION_TARGET, 0.0), 1.0)
    return 1.0


def _maybe_pause_rejected(
    bid: str,
    limiter: FairBearerLimiter,
    unified: Mapping[str, object],
    *,
    model: str = "",
    meta: Mapping[str, str] | None = None,
) -> bool:
    """Pause the bearer until reset when a window is already "rejected".

    Returns ``True`` when a window is rejected (caller must stop) — this
    preempts the 429 + ClientConnectionReset storm of hammering an exhausted
    cap. ``False`` when no window is rejected.
    """
    rejected = "rejected" in (
        unified.get("status"),
        unified.get("status_5h"),
        unified.get("status_7d"),
    )
    if not rejected:
        return False
    reset = unified.get("reset") or unified.get("reset_5h") or unified.get("reset_7d") or 0
    pause = reset - time.time()
    cap = config.RETRY_AFTER_REJECT_CAP_S
    if cap > 0 and pause > cap:
        log(f"unified-rejected-capped bid={bid} orig={int(pause)}s cap={int(cap)}s")
        pause = cap
    if pause > 0:
        _model_retry.note_pause(limiter, pause, meta, model)
        log(f"unified-rejected bid={bid} pause={int(pause)}s until reset (proactive 429-avoid)")
    return True


async def _maybe_glide(
    bid: str,
    bstate: dict[str, object],
    limiter: FairBearerLimiter,
    unified: Mapping[str, object],
) -> None:
    """Opt-in proactive shrink as the binding window nears the cap (WS-B2).

    No-op unless ``UTILIZATION_TARGET > 0`` and the binding window crosses it.
    Shrinks ONCE per reset window — repeated per-response shrink collapses an
    active swarm to one slot without any real 429/503 signal. Default off.
    """
    if UTILIZATION_TARGET <= 0:
        return
    binding = _binding_utilization(unified)
    if binding is None or binding < UTILIZATION_TARGET:
        return
    reset = unified.get("reset") or unified.get("reset_5h") or unified.get("reset_7d")
    # Prefix is the bare target so the key is byte-identical to the pre-refactor
    # format — a hot code-reload that keeps bearer_state won't shrink twice.
    shrink_key = _per_reset_debounce_key(str(UTILIZATION_TARGET), reset)
    if bstate.get("_util_shrink_key") == shrink_key:
        return
    new_max = await limiter.shrink()
    if new_max is None:
        return
    bstate["_util_shrink_key"] = shrink_key
    M_AIMD_SHRINKS.labels(bearer=bid, status="util").inc()
    M_AIMD_MAX.labels(bearer=bid).set(new_max)
    log(f"util-shrink bid={bid} util={binding:.2f}>={UTILIZATION_TARGET} max_concurrent={new_max}")


async def _apply_unified(
    bid: str,
    bstate: dict[str, object],
    limiter: FairBearerLimiter,
    meta: Mapping[str, str],
    *,
    model: str = "",
) -> None:
    """React to OAuth unified-window headers (WS-B2).

    A flat pipeline of single-purpose helpers (each kept low-complexity):
    1. ``_publish_unified_gauges`` — surface utilization, always.
    2. ``_maybe_pause_rejected`` — pause until reset if a window is already
       "rejected"; preempts the 429 + ClientConnectionReset storm.
    2b. ``_maybe_warn_unified`` — log one early-warning per window before the
        cap (observability only, never shrinks).
    3. ``_maybe_glide`` — opt-in proactive shrink near the cap; unlike a real
       rejected window, crossing this soft target never creates Retry-After
       (``UTILIZATION_TARGET > 0``, default off).

    Never raises into the hot path (caller wraps in try/except).
    """
    unified = _parse_unified(meta)
    if not unified:
        return
    if _model_retry.fable_window(meta, model):
        # Generic rejected describes the representative Fable bucket, not the week.
        unified["status"] = unified.get("status_7d")
        unified["reset"] = unified.get("reset_7d")
    bstate["unified"] = unified
    _keep_fable_bucket(bstate, unified)
    # Per-project 5 h share (advisory): the pace projector's only meter input.
    _PROJECT_SHARE.observe_meter(unified)
    if config.WEEKLY_PACING_MODE != "off":
        _WEEK_SAMPLES.observe(bid, time.time(), unified.get("util_7d"), unified.get("reset_7d"))
        _refresh_burn(time.time())
    # Stamp when this sample landed so a headerless-429 classification can tell a
    # fresh cache (concurrency storm, still receiving header-bearing successes)
    # from a stale one (budget wall, every response 429ing) — see
    # _budget_under_pressure / UNIFIED_CACHE_FRESH_S.
    bstate["unified_at"] = time.time()
    _publish_unified_gauges(bid, unified)
    if _model_retry.fable_window(meta, model):
        pause = _parse_retry_after(meta) or max(
            0, float(unified.get("reset_7d_oi") or 0) - time.time()
        )
        _model_retry.note_pause(limiter, pause, meta, model)
    if _maybe_pause_rejected(bid, limiter, unified, model=model, meta=meta):
        # Rejected = already hard-locked. If the brake is off, this IS the
        # "hard-lock while unbraked" event the visibility metric must catch —
        # the warn path below is never reached (Codex MAJOR).
        _note_brake_disabled_hot(bid, bstate, unified)
        return
    _maybe_warn_unified(bid, bstate, unified)
    await _maybe_glide(bid, bstate, limiter, unified)


class _Counters:
    """Bundle of the three nested counter scopes touched per request.

    ``s`` is the process-global ``state`` dict, ``b`` the per-bearer dict, and
    ``c`` the per-client dict. Grouping them lets the queue/inflight bookkeeping
    move into small helpers without threading three arguments everywhere.
    """

    def __init__(
        self, bid: str, cid: str, bstate: dict[str, object], cstate: dict[str, int]
    ) -> None:
        self.bid = bid
        self.cid = cid
        self.s = state
        self.b = bstate
        self.c = cstate
        self.queued_incremented = False
        # Synchronous liveness claim, made before the caller's first await:
        # from construction the entry is prune-immune, so a sibling's exit
        # cannot pop a request that registered but has not yet incremented
        # queued/inflight (Codex BLOCK on PR #217 — shared client-id over-prune
        # in the off/observe park window).
        self.c["hold"] = self.c.get("hold", 0) + 1

    def enqueue(self, request: web.Request, path: str) -> None:
        """Increment the queue counters (queue modes only) + publish gauges."""
        self.s["queued"] += 1
        self.b["queued"] += 1
        self.c["queued"] += 1
        self.queued_incremented = True
        M_QUEUED.set(self.s["queued"])
        M_QUEUED_BEARER.labels(bearer=self.bid).set(self.b["queued"])
        log(
            f"queue+ method={request.method} path=/{path} bid={self.bid} "
            f"cid={self.cid} inflight={self.s['inflight']} queued={self.s['queued']}"
        )

    def dequeue(self) -> None:
        """Roll the queue counters back (slot acquired, or cancellation rollback)."""
        if not self.queued_incremented:
            return
        self.s["queued"] -= 1
        self.b["queued"] -= 1
        self.c["queued"] -= 1
        self.queued_incremented = False
        M_QUEUED.set(self.s["queued"])
        M_QUEUED_BEARER.labels(bearer=self.bid).set(self.b["queued"])

    def enter_inflight(self) -> None:
        """Bump the in-flight counters once a slot is held + publish gauges."""
        self.s["inflight"] += 1
        self.b["inflight"] += 1
        self.c["inflight"] += 1
        M_QUEUED.set(self.s["queued"])
        M_QUEUED_BEARER.labels(bearer=self.bid).set(self.b["queued"])
        M_INFLIGHT.set(self.s["inflight"])
        M_INFLIGHT_BEARER.labels(bearer=self.bid).set(self.b["inflight"])

    def exit_inflight(self, final_status: int) -> None:
        """Drop the in-flight counters + record served on a 2xx/3xx."""
        self.s["inflight"] -= 1
        self.b["inflight"] -= 1
        self.c["inflight"] -= 1
        if final_status and 200 <= final_status < 400:
            self.b["served"] += 1
            self.c["served"] += 1
        M_INFLIGHT.set(self.s["inflight"])
        M_INFLIGHT_BEARER.labels(bearer=self.bid).set(self.b["inflight"])

    def release_client_hold(self) -> None:
        """Drop this attempt's liveness hold; prune the entry if fully idle.

        Called from the handler's guaranteed per-attempt ``finally``, so every
        post-registration path (return, cancellation, QueueWaitTimeout,
        reroute-continue) releases exactly once. This is the single prune
        authority: while the owning attempt lives, ``hold`` keeps its entry
        pop-proof regardless of counter timing.
        """
        self.c["hold"] = max(0, self.c.get("hold", 0) - 1)
        self.prune_client_if_idle()

    def prune_client_if_idle(self) -> None:
        """Discard terminal per-connection state without touching live peers."""
        if self.c["queued"] or self.c["inflight"] or self.c.get("hold"):
            return
        clients = self.b.get("clients")
        if isinstance(clients, dict) and clients.get(self.cid) is self.c:
            clients.pop(self.cid)


class _Attempt:
    """Mutable result accumulator for a request's forward attempt(s)."""

    def __init__(self) -> None:
        self.response: web.StreamResponse | None = None
        self.final_status = 0
        self.captured: bytearray | None = None
        self.meta: dict[str, str] | None = None
        self.started_at: float | None = None
        self.pushback_since: float | None = None  # monotonic time of the first retry
        self.context: dict[str, str] = {}
        # Set by the keepalive-hold, which applies AIMD feedback per-throttle
        # itself. _finalize must then SKIP its own _aimd_feedback so an
        # exhausted 529/queue-timeout hold (terminal synthetic 503) does not
        # AIMD-shrink the bearer (invariants 7 + 9; Codex panel BLOCKER).
        self.aimd_owned = False
        self.local_meter_refused = False
        # Internal provenance for a LOCAL prospective-admission refusal: kept
        # distinct from the plan-meter label so no consumer can conflate local
        # budget policy with seat-meter exhaustion. Together with
        # ``aimd_owned`` it skips every later finalization/retry/hold feedback.
        self.local_prospective_refused = False


# Client-side disconnects we must NOT retry upstream (the client gave up).
_CLIENT_DISCONNECT_EXC = (
    ConnectionResetError,
    aiohttp.ClientConnectionResetError,
    asyncio.CancelledError,
)


def _record_disconnect(
    path: str, where: str, exc: BaseException, attempt: _Attempt
) -> web.Response:
    """Account a client disconnect (no upstream retry) and build a 499 reply."""
    state["client_disconnects"] += 1
    M_CLIENT_DISCONNECTS.inc()
    parts = ["client-disconnect", f"where={where}", f"path=/{path}"]
    for key in ("method", "bid", "cid", "via", "model"):
        value = attempt.context.get(key)
        if value:
            parts.append(f"{key}={value}")
    if attempt.started_at is not None:
        parts.append(f"elapsed_ms={int((time.time() - attempt.started_at) * 1000)}")
    exc_text = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
    parts.append(f"exc={exc_text!r}")
    parts.append("no_upstream_retry=true")
    log(" ".join(parts))
    attempt.final_status = 499
    return web.Response(status=499)


def _request_disconnected(request: web.Request) -> bool:
    """True when aiohttp no longer has an open client transport."""
    transport = request.transport
    return transport is None or transport.is_closing()


def _is_queue_timeout_response(response: web.StreamResponse | None) -> bool:
    """True for a proxy-generated queue-wait-timeout 503 (ours or relayed).

    The local tier must hand these to the client verbatim: pushback-retrying
    would spin against the same full central queue, and AIMD-shrinking would
    misattribute central's queue depth to this bearer's upstream behavior.
    """
    return response is not None and config.QUEUE_TIMEOUT_HEADER in response.headers


# A saturated queue and an EXHAUSTED WINDOW are different walls and need
# different Retry-After values. The queue unjams as soon as a slot frees
# (seconds), so the drain estimate is right there. A window at its cap does
# not move until its reset, and telling the client "come back in N seconds"
# sends it straight back into the same wall.
#
# Measured 26/10/2026 12:16: 5h util 0.91 / 7d 0.90 with live slots collapsing
# to 1, so every request 503'd carrying a drain-estimate Retry-After. pi does
# not honour Retry-After and retries 10x at a fixed 6 s, so a pane printed ~10
# "503 queue wait exceeded" lines and waited out the whole storm while each
# retry re-entered the fair queue and pushed the next one deeper.
#
# The client cannot be fixed from here, but the SERVER can stop lying: when the
# binding window is at/over its soft target, quote the time to ITS reset.
# UTILIZATION_TARGET is 0 by default ("no ceiling"), and 0 means OFF rather
# than "brake at zero", so it cannot be used as the wall threshold directly.
_WINDOW_WALL_TARGET = UTILIZATION_TARGET or 0.90


def _window_wall_retry_after(bid: str) -> int | None:
    """Seconds until the binding window's reset, when that window is at the wall.

    ``None`` means "no window wall" -> the caller keeps the drain estimate.
    Never returns 0: a caller that gets a number must have something to wait
    for, and a passed reset means the window rolled over while this snapshot
    is still stale, which an immediate retry would misread.
    """
    try:
        state = bearer_state.get(bid) or {}
        unified = state.get("unified") or {}
    except Exception:  # a broken meter must never block a refusal path
        return None
    if not isinstance(unified, dict):
        return None
    window = _binding_window(unified)
    if window is None:
        return None
    util = unified.get(f"util_{window}")
    reset = unified.get(f"reset_{window}")
    if not isinstance(util, (int, float)) or not isinstance(reset, (int, float)):
        return None
    if float(util) < _WINDOW_WALL_TARGET:
        return None
    remaining = int(reset - time.time())
    return remaining if remaining > 0 else None


def _patience_bound(headers: Mapping[str, str]) -> float | None:
    """Seconds this client will wait for a slot, from PATIENCE_HEADER (ms).

    ``None`` = header absent, unparseable, non-finite or non-positive, so the
    default bound applies. A valid value is clamped to QUEUE_MAX_PATIENT_WAIT_S.
    """
    raw = headers.get(config.PATIENCE_HEADER)
    if raw is None:
        return None
    try:
        asked = float(raw) / 1000.0
    except ValueError:
        return None
    if not math.isfinite(asked) or asked <= 0:
        return None
    return min(asked, config.QUEUE_MAX_PATIENT_WAIT_S)


# Waits (seconds) of requests that were served from the fair queue, newest last.
_QUEUE_WAIT_SAMPLES: list[float] = []
_QUEUE_WAIT_SAMPLE_CAP = 256


class _QueueWaitMark:
    """One request's time in the fair queue: patient count plus served-wait samples.

    ``end`` is idempotent, so the slot-acquired point and the outer ``finally``
    can both call it without double-decrementing the patient counter.
    """

    __slots__ = ("patient", "started", "open")

    def __init__(self, patient: bool) -> None:
        self.patient = patient
        self.started = time.monotonic()
        self.open = True
        if patient:
            state["queue_patient_waiting"] = int(state["queue_patient_waiting"]) + 1

    def end(self, *, served: bool) -> None:
        if not self.open:
            return
        self.open = False
        if self.patient:
            state["queue_patient_waiting"] = max(0, int(state["queue_patient_waiting"]) - 1)
        if served:
            _QUEUE_WAIT_SAMPLES.append(time.monotonic() - self.started)
            del _QUEUE_WAIT_SAMPLES[:-_QUEUE_WAIT_SAMPLE_CAP]


def _queue_health() -> dict:
    """Health view of the fair queue: patient waiters and served-wait p50/p95."""
    waits = sorted(_QUEUE_WAIT_SAMPLES)

    def pct(q: float) -> float | None:
        if not waits:
            return None
        return round(waits[min(len(waits) - 1, max(0, math.ceil(q * len(waits)) - 1))], 3)

    return {
        "patient_waiting": int(state["queue_patient_waiting"]),
        "wait_p50_s": pct(0.5),
        "wait_p95_s": pct(0.95),
        "wait_samples": len(waits),
    }


def _queue_wait_timeout_response(
    bid: str,
    cid: str,
    path: str,
    limiter: FairBearerLimiter,
    max_wait: float,
    *,
    timeout: QueueWaitTimeout | None = None,
) -> web.Response:
    """Fail a queued request fast with a clean 503 while the client transport
    is still alive.

    Answering INSIDE claude's patience window (it aborts a silent request at
    ~60 s) is the whole point: a response written after the client hangs up
    lands on a closing transport and surfaces client-side as truncated HTTP →
    ``InvalidHTTPResponse`` → a phantom 401/login error (07/07/2026 incident).
    A clean 503 + Retry-After makes the SDK retry transparently and re-enter
    the round-robin fairly.

    The interval is the lane's DRAIN estimate, not a constant. A hardcoded 5 s
    against a lane whose slots were completing after 113.7 s and 221.2 s sends
    the client straight back into the same wall — measured 01/09/2026 as four
    retries and an abort. ``timeout`` carries the estimate already computed at
    the rejection; without it the estimate is recomputed here, which is what
    the pre-dispatch call sites (spent budget, expired deadline) need.

    A request refused BEFORE it waited is told to come back no sooner than the
    budget it was refused against (still under the hard ceiling); one that
    already spent that budget waiting is not, because that time is behind it
    and the lane may free a slot the moment after the timeout.
    """
    M_QUEUE_WAIT_TIMEOUTS.labels(bearer=bid).inc()
    snap = limiter.snapshot()
    estimate = timeout.estimate if timeout is not None and timeout.estimate else None
    if estimate is None:
        estimate = limiter.drain_estimate(max_wait, client_id=cid)
    pre_queue = timeout is not None and timeout.pre_queue
    retry_after_s = budget_floored_retry_after(estimate) if pre_queue else estimate.retry_after_s

    # A window wall outranks the queue estimate: waiting for a slot cannot help
    # while the WINDOW is exhausted, and a short Retry-After makes the client
    # hammer it (measured: 10 retries at 6 s into a 93-min wall).
    wall_s = _window_wall_retry_after(bid)
    if wall_s is not None:
        retry_after_s = max(int(retry_after_s), wall_s)
    log(
        f"queue-wait-timeout bid={bid} cid={cid} path=/{path} "
        f"reason={'pre-queue-depth' if pre_queue else 'elapsed'} "
        f"max_wait_s={max_wait:g} inflight={snap['inflight']} "
        f"queued_total={snap['queued_total']} max_concurrent={snap['max_concurrent']} "
        f"service_s={estimate.service_time_s:g} source={estimate.source} "
        f"est_wait_s={estimate.wait_s:g} retry_after_s={retry_after_s}"
    )
    return web.Response(
        status=503,
        headers={
            "retry-after": str(retry_after_s),
            config.QUEUE_TIMEOUT_HEADER: "1",
        },
        text=(
            "proxy queue wait exceeded; slots saturated — retrying will re-enter the fair queue\n"
        ),
    )


def _effective_queue_max_wait(headers: Mapping[str, str]) -> float | None:
    """This tier's queue-wait bound: min(local knob, inherited budget).

    Without the inherited term the local and central bounds STACK — 30 s in
    the local queue plus 30 s in central's puts the client at ~60 s of
    silence, exactly the abort threshold the bound exists to stay under
    (Codex BLOCKER on PR #83). ``None`` = unbounded (knob off, no budget
    header). A client-supplied budget can only shorten its own wait — min()
    never exceeds the local knob — so the header needs no trust filtering.
    """
    knob = config.QUEUE_MAX_WAIT_S or None
    patient = _patience_bound(headers)
    if patient is not None and knob is not None:
        # Raise-only: a patient caller lifts the local bound, never lowers it.
        # A disabled knob (None) stays unbounded — the header adds no bound.
        knob = max(knob, patient)
    raw = headers.get(config.WAIT_BUDGET_HEADER)
    if raw is None:
        return knob
    try:
        inherited = max(0.0, float(raw) / 1000.0)
    except ValueError:
        return knob
    return inherited if knob is None else min(knob, inherited)


def _is_priority_request(max_tokens: int | None, has_tools: bool, body_len: int) -> bool:
    """Classify a request for the limiter priority lane.

    Priority = provably short: a parsed 0 < max_tokens ≤ PRIORITY_MAX_TOKENS,
    no tools, and a body ≤ PRIORITY_MAX_BODY_BYTES. Every gate fails safe
    toward the normal lane.
    """
    return (
        max_tokens is not None
        and 0 < max_tokens <= config.PRIORITY_MAX_TOKENS
        and not has_tools
        and body_len <= config.PRIORITY_MAX_BODY_BYTES
    )


# Spec 377 phase 2: process-local, bounded. Tokens are measured upstream usage only.
_WEEKLY_TOKENS = _usage_allocator.WeeklyTokens()
_WEEK_SAMPLES = _usage_allocator.WeekSamples()
# Points bucket (observe only, pace-option-draft §4.1): process-local, never persisted.
_points_book = _points.Book()
_POINTS_KEY = "throttle_points_reservation"


def _seed_week_samples(path: object = None, now: float | None = None) -> int:
    """Restore the burn history from the persisted meter log (startup only).

    Without it, every restart re-derives burn from a few minutes of samples and
    can misread one 1 pt meter step as a fleet-wide overpace (06/11/2026).
    Failure is logged and leaves today's behaviour: an empty history.
    """
    from . import meter_recorder

    now = time.time() if now is None else now
    path = meter_recorder.default_path() if path is None else path
    try:
        rows = meter_recorder.recent_rows(path, now - _usage_allocator.SAMPLE_KEEP_S)
    except OSError as exc:
        log(f"week-samples-seed-error path={path}: {exc!r}")
        return 0
    kept = _WEEK_SAMPLES.seed(rows, now)
    log(f"week-samples-seeded readings={kept} bearers={len(_WEEK_SAMPLES.keys())}")
    return kept


_BURN_EVAL_S = 60.0
_burn_last_eval = float("-inf")
_burn_firing: set[str] = set()


def _weekly_project_of(headers: object) -> str:
    """Attribution for the 7d share: project header, else workspace label, else ``_direct``."""
    get = getattr(headers, "get", None)
    if get is None:
        return _usage_allocator.DIRECT_PROJECT
    return _usage_allocator.weekly_project(get(_PROJECT_HEADER), get("X-Throttle-Client-Id"))


def _refresh_burn(now: float, *, force: bool = False) -> None:
    """Publish burn gauges and fire one alert per transition (never refuses)."""
    global _burn_last_eval
    if not force and now - _burn_last_eval < _BURN_EVAL_S:
        return
    _burn_last_eval = now
    for key in _WEEK_SAMPLES.keys():
        alert = _usage_allocator.burn_alert(_WEEK_SAMPLES.samples(key), now)
        for window, value in (("24h", alert["long_24h"]), ("6h", alert["short_6h"])):
            if value is not None:
                M_WEEKLY_BURN.labels(bearer=key, window=window).set(value)
        if alert["firing"] and key not in _burn_firing:
            _burn_firing.add(key)
            M_WEEKLY_BURN_ALERTS.labels(bearer=key).inc()
            log(
                f"weekly-burn-alert bid={key} projected_24h={alert['long_24h']} "
                f"projected_6h={alert['short_6h']} (both > 1.0)"
            )
        elif not alert["firing"]:
            _burn_firing.discard(key)


def _weekly_share_defer(project: str, priority: bool) -> int | None:
    """Spec 377 phase 2: defer a client over its 7d share ONLY while the fleet is ahead.

    Enforce-only. Priority is exempt. Borrowing when the fleet is on schedule is
    the Kueue-cohort rule: an idle share is lent, not hoarded.
    """
    if config.WEEKLY_PACING_MODE != "enforce" or priority or not config.CLIENT_SHARES:
        return None
    if not _account_routing_enabled():
        return None
    from . import accounts

    now = time.time()
    states = _weekly_pacing_states(accounts.routing_snapshot(now), now)
    fleet = _usage_allocator.publish(
        states, mode="enforce", burst=config.WEEKLY_BURST, shares=config.CLIENT_SHARES
    )
    fleet_pace = fleet["fleet_pace"]
    fleet_ahead = fleet_pace is not None and fleet_pace > 1.0
    others = _WEEKLY_TOKENS.active(now) - {project}
    contended = any(name in config.CLIENT_SHARES for name in others)
    verdict = _usage_allocator.decide_client_share(
        project,
        _WEEKLY_TOKENS.totals(now),
        config.CLIENT_SHARES,
        fleet_ahead=fleet_ahead,
        contended=contended,
    )
    if verdict != "defer":
        return None
    ahead = [s for s in states if s.get("state") == "ahead"]
    return _usage_allocator.catchup_retry(
        ahead, now=now, cap_s=config.QUEUE_RETRY_AFTER_MAX_S, burst=config.WEEKLY_BURST
    )


def _weekly_pacing_states(snapshot: list[dict[str, object]], now: float) -> list[dict]:
    """Per-account 7d pace from the unified readings the proxy already holds (spec 377)."""
    states = []
    for acct in snapshot:
        bid = str(acct.get("bearer_id", ""))
        unified = (config.bearer_state.get(bid) or {}).get("unified") or {}
        burn = None
        if config.WEEKLY_PACING_LAW == "remaining":
            # Window-fraction per hour, the same unit as remaining_cap_per_h.
            burn = _usage_allocator.burn_per_h(
                _WEEK_SAMPLES.samples(bid), now, config.WEEKLY_RATE_WINDOW_S
            )
        states.append(
            _usage_allocator.account_state(
                str(acct.get("label", bid)),
                unified.get("util_7d"),
                unified.get("reset_7d"),
                now,
                config.WEEKLY_BURST,
                law=config.WEEKLY_PACING_LAW,
                burn=burn,
                rate_window_s=config.WEEKLY_RATE_WINDOW_S,
                margin=config.WEEKLY_RATE_MARGIN,
            )
        )
    return states


def _weekly_pacing_eligible(
    snapshot: list[dict[str, object]], now: float, *, model: str = "", max_tokens: int | None = None
) -> list[dict[str, object]]:
    """Only hard-routable accounts can offer a pacing spill target or suppress deferral."""
    return [
        acct
        for acct in snapshot
        if math.isfinite(
            _account_routing_candidate_score(
                acct,
                "",
                allow_pressure=True,
                allow_target_spillover=True,
                allow_retry_probe=True,
                model=model,
                max_tokens=max_tokens,
                now=now,
            )
        )
    ]


def _weekly_pacing_filter(
    snapshot: list[dict[str, object]], now: float, *, model: str = "", max_tokens: int | None = None
) -> list[dict[str, object]]:
    """Spill-only: drop ahead accounts only when a hard-eligible sibling has room."""
    if config.WEEKLY_PACING_MODE != "enforce" or not snapshot:
        return snapshot
    eligible = _weekly_pacing_eligible(snapshot, now, model=model, max_tokens=max_tokens)
    verdict, labels = _usage_allocator.decide_pacing(
        _weekly_pacing_states(eligible, now),
        mode="enforce",
        priority=False,
        now=now,
        cap_s=config.QUEUE_RETRY_AFTER_MAX_S,
        burst=config.WEEKLY_BURST,
    )
    if verdict != "route" or labels is None:
        return snapshot
    return [acct for acct in snapshot if str(acct.get("label")) in labels]


def _weekly_pacing_defer(
    priority: bool, *, model: str = "", max_tokens: int | None = None
) -> int | None:
    """Honest Retry-After when every hard-eligible account is ahead, except priority."""
    if config.WEEKLY_PACING_MODE != "enforce" or not _account_routing_enabled():
        return None
    from . import accounts

    now = time.time()
    eligible = _weekly_pacing_eligible(
        accounts.routing_snapshot(now), now, model=model, max_tokens=max_tokens
    )
    states = _weekly_pacing_states(eligible, now)
    verdict, retry_after = _usage_allocator.decide_pacing(
        states,
        mode="enforce",
        priority=priority,
        now=now,
        cap_s=config.QUEUE_RETRY_AFTER_MAX_S,
        burst=config.WEEKLY_BURST,
    )
    return retry_after if verdict == "defer" else None


def _weekly_pacing_response(
    retry_after_s: int,
    reason: str = "every account is ahead of schedule",
    verdict: str = "all_ahead",
) -> web.Response:
    """A weekly-pacing refusal, shaped as a rate limit rather than an outage.

    The queue-timeout stamp is kept so a client re-enters through Retry-After and
    the local tier relays it verbatim; the stamp — not the status — is what keeps
    this response out of pushback-retry and AIMD shrink. 429, because the fleet's
    only wall-recovery helper (`herdr-429-resume`) resumes a pane whose last line
    reads as a rate limit, and a bare 503 there means "the lane is broken" — how the
    31/10 panes were lost. The pacing stamp + counter + log line are what a wall
    previously lacked (22 panes, days, nothing in Prometheus or the journal);
    ``verdict`` separates the two ways in (every account ahead vs over its share).
    """
    M_WEEKLY_PACING_DEFERS.labels(reason=verdict).inc()
    log(f"weekly-pacing-defer verdict={verdict} retry_after_s={retry_after_s}")
    return web.Response(
        status=429,
        headers={
            "retry-after": str(retry_after_s),
            config.QUEUE_TIMEOUT_HEADER: "1",
            config.PACING_HEADER: "1",
        },
        text=f"weekly pacing: {reason}; retry after catch-up\n",
    )


def _stamp_observation(rows: list[dict], snapshot: list[dict[str, object]], now: float) -> None:
    """Additive: when each published account's unified reading was observed.

    ``rows`` are built from ``snapshot`` in order (``_weekly_pacing_states`` →
    ``publish``). Same age rule and bound as the UI accounts path (#38).
    """
    from . import accounts

    for row, acct in zip(rows, snapshot, strict=True):
        bid = str(acct.get("bearer_id", ""))
        observed = (config.bearer_state.get(bid) or {}).get("unified_at")
        age = accounts.observation_age(observed, now)
        # time.gmtime, not datetime.UTC: capability.config_sha256 hashes every uppercase
        # module-level name here and fails closed on a value that is not configuration.
        row["observed_at"] = (
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(observed)) if age is not None else None
        )
        row["stale"] = accounts.observation_stale(age)


def _weekly_accounts(now: float) -> list[dict[str, object]]:
    from . import accounts

    snapshot = accounts.routing_snapshot(now) if _account_routing_enabled() else []
    return [acct for acct in snapshot if not _bearer_credential_dead(str(acct["bearer_id"]))]


def _weekly_pacing_view(
    snapshot: list[dict[str, object]] | None = None, now: float | None = None
) -> dict:
    """Read-only publication for /__throttle/admission (never changes a decision)."""
    now = time.time() if now is None else now
    if snapshot is None:
        snapshot = _weekly_accounts(now)
    states = _weekly_pacing_states(snapshot, now)
    view = _usage_allocator.publish(
        states,
        mode=config.WEEKLY_PACING_MODE,
        burst=config.WEEKLY_BURST,
        shares=config.CLIENT_SHARES,
    )
    _stamp_observation(view["accounts"], snapshot, now)
    # The number a non-priority call would be told right now. Publishing it makes
    # the wall readable from the endpoint clients already poll, instead of
    # re-deriving the verdict from the per-account block.
    verdict, detail = _usage_allocator.decide_pacing(
        _weekly_pacing_states(_weekly_pacing_eligible(snapshot, now), now),
        mode=config.WEEKLY_PACING_MODE,
        priority=False,
        now=now,
        cap_s=config.QUEUE_RETRY_AFTER_MAX_S,
        burst=config.WEEKLY_BURST,
    )
    view["retry_after_s"] = detail if verdict == "defer" else None
    view["client_shares"]["enforced"] = config.WEEKLY_PACING_MODE == "enforce"
    view["client_shares"]["phase"] = (
        "enforced-when-fleet-ahead" if view["client_shares"]["enforced"] else "observe-only"
    )
    view["weekly_tokens"] = _WEEKLY_TOKENS.totals(now)
    view["burn"] = {
        key: _usage_allocator.burn_alert(_WEEK_SAMPLES.samples(key), now)
        for key in _WEEK_SAMPLES.keys()
    }
    return view


def _points_view(now: float) -> dict:
    """Read-only publication of the observe-mode points bucket (never changes a decision)."""
    rates = {bid: _points_rate(bid, now)[0] for bid in list(_points_book.buckets)}
    return {"mode": config.POINTS_MODE, **_points_book.view(rates, now)}


def _account_routing_enabled() -> bool:
    return config.ACCOUNT_ROUTING_MODE in {"least_loaded", "budget_paced", "round_robin"} and bool(
        config.ACCOUNT_CRED_PATHS
    )


def _api_key_routing_enabled() -> bool:
    return config.API_KEY_ROUTING_MODE in {"overflow", "prefer"} and bool(config.API_KEY_FILE)


def _metered_lane_bound() -> bool:
    """The owned key spends real dollars: the Anthropic API-key lane."""
    upstream = urlsplit(config.UPSTREAM)
    return upstream.scheme == "https" and upstream.hostname == "api.anthropic.com"


def _caller_supplied_api_key(headers: object) -> bool:
    """The client sent its OWN key: ``x-api-key``, no Authorization, not the sentinel.

    Same predicate the router uses to skip the owned candidate
    (``explicit_api_key`` in ``_route_account_if_enabled``). Such a request
    shares the ``api-key`` bearer id with the owned key (``ratelimit._api_key_id``
    is constant), so without this its spend would count against the owned USD
    ceiling and refuse the owned key early (p2S adversarial read of #62, S2).
    """
    get = getattr(headers, "get", None)
    if get is None:
        return False
    key = get("x-api-key") or get("X-Api-Key") or get("X-API-Key")
    if not key or get("Authorization") or get("authorization"):
        return False
    owned = _owned_api_key_token()
    if owned is not None and hmac.compare_digest(key.encode(), owned.encode()):
        return False  # the owned key itself, presented by a client: still owned spend (N1)
    return key != config.LOCAL_API_KEY_SENTINEL


_metered_refusal_logged = ""


def _metered_refusal(model: str) -> str | None:
    """Why the owned metered key must not take this request (USD ceiling), or None.

    No ceiling, an unreadable spend file, a spent window, or a model whose price
    is unknown (its spend could never be counted) all refuse. One log line per
    change of reason, so a refused storm does not flood the journal.
    """
    global _metered_refusal_logged
    reason = _metered_spend.refusal(
        config.API_KEY_USD_CEILING,
        config.API_KEY_SPEND_FILE,
        config.API_KEY_USD_WINDOW_S,
        time.time(),
    )
    if reason is None and model and _pricing_for(model) is None:
        reason = "unpriced-model"
    kind = reason.split(" ", 1)[0] if reason else "allowed"
    if kind != _metered_refusal_logged:
        _metered_refusal_logged = kind
        lane = "vertex-lane" if _vertex.enabled() else "api-key-candidate"
        log(f"{lane} {'refused reason=' + reason if reason else 'allowed'}")
    return reason


def _bearer_retry_after_remaining(bid: str) -> float:
    retry_after_remaining = getattr(config.bearer_limiters.get(bid), "retry_after_remaining", None)
    if callable(retry_after_remaining):
        return retry_after_remaining()
    return max(0.0, float(_limiter._load_retry_after_state().get(bid, 0.0)) - time.time())


def _owned_api_key_token() -> str | None:
    """The gateway-owned key from its 0600 runtime file, cached by (mtime, size).

    A request normally pays one stat(); rotation is picked up without restart.
    """
    if not config.API_KEY_FILE:
        return None
    try:
        st = os.stat(config.API_KEY_FILE)
    except OSError:
        return None
    global _api_key_cache
    if _api_key_cache is None or _api_key_cache[:2] != (st.st_mtime_ns, st.st_size):
        try:
            with open(config.API_KEY_FILE, encoding="utf-8") as fh:
                token = fh.read().strip()
        except OSError:
            return None
        if not token:
            return None
        _api_key_cache = (st.st_mtime_ns, st.st_size, _api_key_bid(token), token)
    return _api_key_cache[3]


def _api_key_candidate(
    model: str = "", *, allow_model_less: bool = False
) -> dict[str, object] | None:
    """Return the configured API-key candidate, or None when disabled/unusable.

    Anthropic automatic routing also requires fresh funding for the bound
    account and workspace. ``model`` scopes the rate evidence to that model's
    measured window when the collector sampled one; ``allow_model_less`` exists
    for reads that carry no model at all (``GET /v1/models``), which only the
    metered key can serve. Other configured providers retain their existing key
    routing. Explicit caller API keys bypass this owned candidate.
    The key stays in a 0600 runtime file. The hot path caches by (mtime, size)
    so a request normally pays one stat(), while key rotation is picked up
    without a restart. The raw key is returned only to the header-rewrite helper.
    """
    if config.PI_FABLE_GRANT_ONLY and model != "claude-fable-5-2":
        return None
    if not _api_key_routing_enabled():
        return None
    upstream = urlsplit(config.UPSTREAM)
    native_billing = (
        config.FABLE_PROVIDER_BILLING and config.PI_FABLE_GRANT_ONLY and model == "claude-fable-5-2"
    )
    if native_billing and config.UPSTREAM != "https://api.anthropic.com":
        return None
    if (
        upstream.scheme == "https"
        and upstream.hostname == "api.anthropic.com"
        and not native_billing
    ):
        if not all((config.API_KEY_ACCOUNT_ID, config.API_KEY_WORKSPACE_ID, config.API_KEY_SCOPE)):
            return None
        if not model and not allow_model_less:
            return None
        try:
            with open(config.API_CREDITS_FILE, "rb") as receipt:
                encoded = receipt.read(256 * 1024 + 1)
            if len(encoded) > 256 * 1024:
                return None
            raw = json.loads(encoded)
        except (OSError, ValueError):
            return None
        credits = _api_credits.normalize(
            raw.get("apiCredits", raw) if isinstance(raw, dict) else raw, time.time()
        )
        matching = [
            account
            for account in credits["accounts"]
            if account["provider"] == "anthropic"
            and account["accountId"] == config.API_KEY_ACCOUNT_ID
            and account["workspaceId"] == config.API_KEY_WORKSPACE_ID
        ]
        if len(matching) != 1 or not _api_credits.capacity_for(
            matching[0], model, config.API_KEY_SCOPE
        ):
            return None
        if _metered_refusal(model) is not None:
            return None
    token = _owned_api_key_token()
    if token is None:
        return None
    bid = _api_key_bid(token)
    if _bearer_retry_after_remaining(bid) > 0:
        return None
    return {
        "label": config.API_KEY_LABEL,
        "bearer_id": bid,
        "token": token,
        "auth_type": "api_key",
    }


def _model_tier(model: str) -> str:
    """Coarse model tier from a model id / display name, or "" when unknown.

    ``claude-sonnet-4-6`` → ``sonnet``, ``Fable`` → ``fable``. Matches on exact
    separator-split tokens (not raw substrings, so ``sonnets`` ≠ ``sonnet``) and
    treats an ambiguous id carrying >1 tier token as unknown (Codex LOW). Used
    to align a request with the account's scoped (per-model) weekly meter.
    """
    normalized = model.lower()
    for sep in "-_./":
        normalized = normalized.replace(sep, " ")
    tokens = set(normalized.split())
    tiers = [tier for tier in ("opus", "sonnet", "haiku", "fable") if tier in tokens]
    return tiers[0] if len(tiers) == 1 else ""


def _append_window(
    windows: list[tuple[float, float | None, float]],
    util: object,
    reset: object,
    length: float,
) -> None:
    """Record a ``(utilization, reset-epoch|None, window-length-s)`` budget window.

    Only appends when ``util`` is numeric; a non-numeric/absent reset becomes
    ``None`` (priced on utilization alone, no deadline discount).
    """
    if isinstance(util, (int, float)):
        reset_epoch = float(reset) if isinstance(reset, (int, float)) else None
        windows.append((float(util), reset_epoch, length))


def _window_elapsed_fraction(reset: float | None, length: float, now: float) -> float:
    if reset is None or reset <= now or length <= 0:
        return 1.0
    elapsed_frac = (length - (reset - now)) / length
    return min(max(elapsed_frac, _PACE_ELAPSED_FLOOR), 1.0)


def _expected_request_util_cost(model: str, max_tokens: int | None = None) -> float:
    """Projected utilization one request adds — pacing's "after this request" view.

    Utilization is normalized 0..1 with no absolute cap exposed on the hot path,
    so this is a deliberately small heuristic: a tier weight (Opus/Fable heaviest)
    times a token factor when ``max_tokens`` is cheaply known, else a conservative
    constant. Ceiling: the token factor is capped at 4× so one huge request cannot
    dominate the deadline signal.
    """
    tier_weight = {"opus": 2.0, "fable": 2.0, "sonnet": 1.0, "haiku": 0.5}.get(
        _model_tier(model), 1.0
    )
    token_factor = 1.0
    if isinstance(max_tokens, int) and max_tokens > 0:
        token_factor = min(max_tokens / _TYPICAL_MAX_TOKENS, 4.0)
    return _DEFAULT_REQUEST_UTIL_COST * tier_weight * token_factor


def _budget_pacing_pressure(
    windows: list[tuple[float, float | None, float]], expected_cost: float, now: float
) -> float:
    """Deadline-aware pacing price for a candidate account (lower is cheaper).

    Water-filling / max-min fairness: the tightest (binding) window sets the
    price, so we take the MAX per-window pace — routing then minimizes it across
    accounts, keeping the most-constrained budget as loose as possible. Each
    window's pace is ``projected_util ÷ elapsed-cycle-fraction`` (the same dual
    price as the accounts-view burn meter): a window early in its cycle burning
    fast is expensive, one near its reset with slack is cheap. ``projected_util``
    folds in the expected request cost so a candidate is priced AFTER admitting
    the request. The result is a bounded monotone map into ``[0, _PACING_SPAN)``
    so queue/inflight/retry gates always outweigh pacing (anti-dogpile). A
    bearer in ``allowed_warning`` gets a finite surcharge when pressure is
    allowed, so warning accounts stay protected under light load but can beat a
    non-warning bearer whose local queue is already large enough to surface
    client retries.
    """
    worst = 0.0
    for util, reset, length in windows:
        projected = min(util + expected_cost, 1.0)
        elapsed_frac = _window_elapsed_fraction(reset, length, now)
        pace = projected / elapsed_frac
        worst = max(worst, pace)
    return _PACING_SPAN * worst / (worst + 1.0)


def _budget_pacing_overpace(
    windows: list[tuple[float, float | None, float]], expected_cost: float, now: float
) -> float:
    """Return the worst target-slope debt across observed reset windows.

    A value of 0 means projected utilization is at or below the sustainable
    line for every window. Positive values mean this candidate is spending
    faster than the target fraction can sustain until reset.
    """
    target = _budget_pacing_target()
    if target <= 0 or target >= 1.0:
        return 0.0
    worst = 0.0
    for util, reset, length in windows:
        projected = min(util + expected_cost, 1.0)
        elapsed_frac = _window_elapsed_fraction(reset, length, now)
        sustainable = target * elapsed_frac
        debt = max(0.0, projected - sustainable)
        worst = max(worst, debt / max(target, 0.01))
    return worst


def _budget_pacing_target_crossed(
    windows: list[tuple[float, float | None, float]], expected_cost: float
) -> bool:
    target = _budget_pacing_target()
    if target <= 0 or target >= 1.0:
        return False
    return any(min(util + expected_cost, 1.0) >= target for util, _, _ in windows)


# ── Credential quarantine ───────────────────────────────────────────────────
# ``forwarding.note_upstream_auth`` already draws this verdict for a lane that
# owns its key, and its docstring is explicit that the same status on the
# client-provides-key lane "means one client's OAuth token went stale, which is
# a per-request event and must never be published as a lane-level verdict".
# That is right about the LANE and silent about the BEARER. An organization that
# turns OAuth off kills exactly one account while its siblings keep serving, so
# the verdict belongs per-bearer — next to the Retry-After window it is so
# easily mistaken for. See ``config.CREDENTIAL_RECHECK_S`` for the incident.

# ``error.details.error_code`` values meaning "refused until a human acts".
# Measured verbatim from api.anthropic.com on 04/08/2026:
#   {"type":"error","error":{"type":"permission_error","message":"OAuth
#    authentication is currently not allowed for this organization.",
#    "details":{"error_code":"oauth_not_allowed_for_organization"}}}
_CREDENTIAL_DEAD_CODES = frozenset({"oauth_not_allowed_for_organization"})

# ``error.type`` values that are credential death on their own.
# ``permission_error`` is deliberately ABSENT: Anthropic returns it for
# per-REQUEST permission failures too ("this account cannot use model X"), and
# quarantining a healthy account on one of those would be a worse outage than
# the one this fixes. A permission_error qualifies only via its error_code
# above, or via the streak floor.
_CREDENTIAL_DEAD_TYPES = frozenset({"authentication_error"})

#
# The OpenCode free gateways answer a free-catalog model it no longer serves
# with
#   403 {"type":"error","error":{"type":"FreeTierError","message":"OpenCode's
#        free tier can only be used from within OpenCode…"}}
# The bearer is FINE — the same key serves 200s on the sibling lane and from a
# real client on this one — so this must not consume the streak floor. Measured
# 20/10/2026 on :8774: three consecutive FreeTierError 403s (the proxy's own
# credential-recheck probes, ``max_tokens=8``) drove ``credential-dead
# reason=streak-3`` and quarantined a healthy bearer, then ``credential-recovered``
# on the next 200. That flapping is exactly what ``permission_error`` was kept out
# of ``_CREDENTIAL_DEAD_TYPES`` for; a tier refusal is the same shape, one level
# further out (entitlement rather than permission), so it is named explicitly
# instead of relying on the streak to be lenient.
_CREDENTIAL_EXEMPT_TYPES = frozenset({"FreeTierError", "free_tier_error", "tier_error"})

_CREDENTIAL_DEAD_STATUSES = frozenset({401, 403})


def _extra_dead_codes() -> frozenset[str]:
    raw = config.CREDENTIAL_DEAD_CODES_EXTRA
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


def _credential_dead_reason(status: int, captured: bytearray | None) -> str:
    """Why this response proves the bearer's credential is refused; ``''`` if it doesn't.

    Conservative by construction: an unrecognised 401/403 returns ``''`` and the
    request behaves exactly as it does today. The streak floor in
    ``_note_bearer_credential`` is what stops an unrecognised-but-permanent
    rejection (or an empty error envelope — PR #20) from looping forever.
    """
    if status not in _CREDENTIAL_DEAD_STATUSES:
        return ""
    if status == 401:
        # Invalid/expired token. Quarantining is safe even when a broker is
        # about to refresh it: a refreshed token hashes to a NEW bearer id, so
        # the fresh credential is never the quarantined one.
        return "status-401"
    if not captured:
        return ""
    try:
        payload = json.loads(decompressed_body(bytes(captured[:65536])))
    except (ValueError, TypeError):
        return ""
    if not isinstance(payload, dict):
        return ""
    error = payload.get("error")
    error = error if isinstance(error, dict) else {}
    details = error.get("details")
    details = details if isinstance(details, dict) else {}
    code = str(details.get("error_code") or "").strip()
    if code and (code in _CREDENTIAL_DEAD_CODES or code in _extra_dead_codes()):
        return code
    etype = str(error.get("type") or "").strip()
    return etype if etype in _CREDENTIAL_DEAD_TYPES else ""


def _is_tier_refusal(captured: bytearray | None) -> bool:
    """True when the error envelope names a tier/entitlement refusal.

    Deliberately narrow: only an explicitly listed ``error.type`` qualifies, and
    an unparseable or absent body returns ``False`` so unrecognised rejections
    keep the historical streak behaviour. See ``_CREDENTIAL_EXEMPT_TYPES`` for
    the measured envelope and the 20/10/2026 quarantine flap it caused.
    """
    if not captured:
        return False
    try:
        payload = json.loads(decompressed_body(bytes(captured[:65536])))
    except (ValueError, TypeError):
        return False
    if not isinstance(payload, dict):
        return False
    error = payload.get("error")
    error = error if isinstance(error, dict) else {}
    etype = str(error.get("type") or payload.get("type") or "").strip()
    return etype in _CREDENTIAL_EXEMPT_TYPES


# Quarantines restored from disk, keyed by bearer id. Consulted only when the
# live bearer_state carries no verdict, so an in-process decision always wins.
# NOT seeded into bearer_state directly: entries there are created by the
# request path with a `clients` map that the hot path indexes unguarded.
_restored_credentials: dict[str, dict[str, object]] = {}


def _credential_state_path() -> Path | None:
    raw = config.CREDENTIAL_STATE_FILE
    return Path(os.path.expanduser(raw)) if raw else None


def load_credential_state() -> None:
    """Restore quarantines from disk. Corrupt/missing file is a clean start."""
    _restored_credentials.clear()
    path = _credential_state_path()
    if path is None:
        return
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(raw, dict):
        return
    for bid, cred in raw.items():
        if isinstance(bid, str) and isinstance(cred, dict) and cred.get("ok") is False:
            _restored_credentials[bid] = dict(cred)
    if _restored_credentials:
        log(f"credential-restore bids={','.join(sorted(_restored_credentials))}")


def _persist_credential_state() -> None:
    path = _credential_state_path()
    if path is None:
        return
    live = {bid: cred for bid, cred in _restored_credentials.items() if cred.get("ok") is False}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.tmp")
        tmp.write_text(json.dumps(live, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        log(f"credential-state-write-error path={path} err={exc!r}")


def _bearer_credential(bid: str) -> dict[str, object]:
    bstate = config.bearer_state.get(bid)
    cred = bstate.get("credential") if isinstance(bstate, dict) else None
    if isinstance(cred, dict):
        return cred
    restored = _restored_credentials.get(bid)
    return restored if isinstance(restored, dict) else {}


def _bearer_credential_dead(bid: str) -> bool:
    """True while ``bid``'s credential is quarantined — never routable, never probed."""
    return _bearer_credential(bid).get("ok") is False


def _quarantine_bearer(
    bid: str, bstate: dict[str, object], status: int, reason: str, detail: str
) -> None:
    if _bearer_credential_dead(bid):
        return
    now = time.time()
    credential: dict[str, object] = {
        "ok": False,
        "status": status,
        "reason": reason,
        "detail": detail,
        "since": now,
        "last_checked": now,
    }
    bstate["credential"] = credential
    # The half-open gate can never reopen on its own — only a success does that,
    # and a refused credential has none to give. Drop it so no further client
    # turn is spent as a probe: that election loop IS the reported outage.
    _limiter.clear_retry_probe(bid)
    # A copy, not the live dict: the recheck loop stamps `last_checked` on the
    # bstate entry, and the persisted record should not churn on every probe.
    _restored_credentials[bid] = dict(credential)
    _persist_credential_state()
    log(f"credential-dead bid={bid} status={status} reason={reason} detail={detail!r}")


def _clear_bearer_credential(bid: str, bstate: dict[str, object]) -> None:
    was_dead = _bearer_credential_dead(bid)
    bstate.pop("credential", None)
    bstate.pop("credential_streak", None)
    if _restored_credentials.pop(bid, None) is not None:
        _persist_credential_state()
    if was_dead:
        log(f"credential-recovered bid={bid}")


def _note_bearer_credential(
    bid: str, bstate: dict[str, object], status: int, captured: bytearray | None
) -> None:
    """Fold one response's credential verdict into the bearer's quarantine state."""
    if not bid:
        return
    if 200 <= status < 300:
        _clear_bearer_credential(bid, bstate)
        return
    if status not in _CREDENTIAL_DEAD_STATUSES:
        return
    detail = ""
    if captured:
        try:
            _etype, detail = _error_envelope_fields(captured)
        except (ValueError, TypeError):
            # UnicodeDecodeError derives from ValueError; listing it is noise.
            detail = ""
    reason = _credential_dead_reason(status, captured)
    if reason:
        _quarantine_bearer(bid, bstate, status, reason, detail)
        return
    if _is_tier_refusal(captured):
        # A tier refusal PROVES the credential authenticated. It must not advance
        # the streak toward quarantine, and it clears any partial streak so two
        # stale 403s before it cannot combine with a later unrelated one.
        bstate["credential_streak"] = 0
        log(f"credential-exempt bid={bid} status={status} reason=tier-refusal detail={detail!r}")
        return
    previous = bstate.get("credential_streak")
    streak = (previous if isinstance(previous, int) else 0) + 1
    bstate["credential_streak"] = streak
    if streak >= config.CREDENTIAL_DEAD_STREAK:
        _quarantine_bearer(bid, bstate, status, f"streak-{streak}", detail)
    else:
        log(
            f"credential-reject bid={bid} status={status} "
            f"streak={streak}/{config.CREDENTIAL_DEAD_STREAK} detail={detail!r}"
        )


def _weekly_share_inputs(
    bid: str, unified: object
) -> tuple[tuple[float, float | None] | None, float]:
    """(7d utilisation, reset) for the weekly share, and the bearer's live request count."""
    weekly = None
    if isinstance(unified, dict) and isinstance(unified.get("util_7d"), (int, float)):
        weekly = (float(unified["util_7d"]), unified.get("reset_7d"))
    lim = config.bearer_limiters.get(bid)
    request_count = (lim.queued_total + lim.priority_queued + lim.inflight) if lim else 0.0
    return weekly, float(request_count)


def _account_routing_candidate_score(
    acct: dict[str, object],
    incoming_bid: str,
    *,
    allow_pressure: bool = False,
    allow_target_spillover: bool = False,
    allow_retry_probe: bool = False,
    model: str = "",
    max_tokens: int | None = None,
    now: float | None = None,
) -> float:
    """Lower is better for account routing. Uses only live pressure, no secrets.

    ``model`` (spec 3) makes routing model-aware: when the request's tier matches
    the account's scoped (per-model) weekly meter, that meter's utilization is
    folded into the pressure — a Sonnet request avoids an account whose Sonnet
    meter is near cap even if its all-models window still has room.

    Two ranking modes share ONE gate structure (``config.ACCOUNT_ROUTING_MODE``):
    ``least_loaded`` ranks on raw max utilization; ``budget_paced`` (spec 4) ranks
    on deadline-aware pacing over each observed 5h/7d/scoped budget window. The
    hard gates (retry-after, rejected, util≥1.0, endpoint 429, warning-pressure
    without ``allow_pressure``) and the queue/inflight prefix are identical in
    both modes — only the sub-gate tie-breaker term differs.

    This function owns the ORDER the gates run in and nothing else: the unified
    and endpoint gates live in ``_unified_window_pressure`` /
    ``_endpoint_window_pressure`` (each returning ``None`` for hard-unusable), and
    the two ranking tails live in ``_routing_pressure_score``.
    """
    now = time.time() if now is None else now
    bid = acct.get("bearer_id")
    if not isinstance(bid, str) or not bid:
        return math.inf
    if _model_retry.scoped_remaining(bid, model) > 0:
        return math.inf
    retry_after_remaining = _bearer_routing_retry_after(bid, allow_retry_probe=allow_retry_probe)
    if retry_after_remaining is None:
        return math.inf
    load = _bearer_local_load_score(bid)
    # (util, reset-epoch|None, window-length) per observed budget window. Fed to
    # the budget_paced ranker below; least_loaded ignores it (uses max util only).
    # Both gate passes append to it, so a gate that hard-blocks must not have
    # already priced a window it rejected on.
    windows: list[tuple[float, float | None, float]] = []
    under_pressure = False
    util = 0.0
    bstate = config.bearer_state.get(bid, {})
    unified = bstate.get("unified") if isinstance(bstate, dict) else None
    if isinstance(unified, dict):
        unified_gate = _unified_window_pressure(unified, now, windows, allow_pressure)
        if unified_gate is None:
            return math.inf
        util, under_pressure = unified_gate
    endpoint = acct.get("endpoint")
    if isinstance(endpoint, dict):
        endpoint_gate = _endpoint_window_pressure(
            endpoint, model, util, under_pressure, windows, allow_pressure
        )
        if endpoint_gate is None:
            return math.inf
        util, under_pressure = endpoint_gate
    # Queue dominates; utilization/pacing is a soft tie-breaker below the warn line.
    # Stickiness is dropped while the incoming bearer is inside a Retry-After
    # window: otherwise the -0.01 bonus lets a windowed incoming (even a
    # sub-millisecond one) undercut a genuinely clean sibling (Codex MAJOR).
    stickiness = -0.01 if (bid == incoming_bid and retry_after_remaining <= 0) else 0.0
    weekly, request_count = _weekly_share_inputs(bid, unified)
    return _routing_pressure_score(
        load=load,
        util=util,
        under_pressure=under_pressure,
        stickiness=stickiness,
        retry_after_remaining=retry_after_remaining,
        windows=windows,
        model=model,
        max_tokens=max_tokens,
        now=now,
        allow_target_spillover=allow_target_spillover,
        weekly=weekly,
        request_count=request_count,
    )


def _bearer_routing_retry_after(bid: str, *, allow_retry_probe: bool) -> float | None:
    """The eligibility gates that need no per-request reading; ``None`` = not routable.

    Returns the remaining Retry-After rather than a bare boolean so the caller
    prices exactly the reading this gate judged — two separate clock reads could
    disagree between the gate and the surcharge.
    """
    # A refused credential is neither pressure nor a window: it carries no
    # Retry-After and no unified gauges, so every gate below reads it as an idle,
    # zero-utilization account — the CHEAPEST candidate in the fleet. Gate it
    # first, ABOVE the retry-probe branch, so ``allow_retry_probe`` can never
    # elect a dead account. That election is what spent 40 client turns on 403s.
    if _bearer_credential_dead(bid):
        return None
    if not _meter_binding_allows(bid):
        # Account-bound meter refusal: this seat's bound quota row is spent,
        # stale or unreadable — no new scoped dispatch, and it claims no
        # eligible capacity (spec 279 seat-b plan).
        return None
    retry_after_remaining = _bearer_retry_after_remaining(bid)
    if _limiter.retry_probe_required(bid) and (
        _limiter.retry_probe_inflight(bid)
        or not allow_retry_probe
        or (retry_after_remaining > 0 and _limiter.retry_probe_blocks_routing(bid))
    ):
        return None
    if retry_after_remaining > config.MAX_HOLD_RETRY_AFTER_S:
        return None
    return retry_after_remaining


def _unified_window_pressure(
    unified: dict,
    now: float,
    windows: list[tuple[float, float | None, float]],
    allow_pressure: bool,
) -> tuple[float, bool] | None:
    """Gate on the bearer's unified gauges; ``(util, under_pressure)`` or None.

    ``None`` is the fail-closed verdict: this account is HARD-unusable for this
    request and the caller must return ``math.inf``. Drained windows are appended
    to ``windows`` as they are read, because the budget_paced ranker prices them.

    The order of the three gates is load-bearing. A ``rejected`` status gates
    above the utilization read (the credential is refusing, not merely loaded),
    and a fully-exhausted window gates above the ``allow_pressure`` branch.
    """
    # Drop windows whose own reset epoch has passed BEFORE they gate anything:
    # this snapshot only refreshes from the bearer's own response headers, so
    # a gated-off bearer can never clear its own gate. See unified_live_view.
    unified = _unified_live_view(unified, now)
    statuses = (unified.get("status"), unified.get("status_5h"), unified.get("status_7d"))
    if "rejected" in statuses:
        return None
    under_pressure = any(status == "allowed_warning" for status in statuses)
    util = max(
        float(v)
        for v in (unified.get("util_5h"), unified.get("util_7d"), 0.0)
        if isinstance(v, (int, float))
    )
    _append_window(windows, unified.get("util_5h"), unified.get("reset_5h"), _WINDOW_5H_S)
    _append_window(windows, unified.get("util_7d"), unified.get("reset_7d"), _WINDOW_7D_S)
    # A fully-exhausted unified window is HARD-unusable regardless of the
    # (sometimes lagging/inconsistent) status field — mirror the endpoint
    # and scoped branches, which already gate util>=1.0 to inf. Without
    # this an `allowed`+util=1.0 sample slips past the pressure gate under
    # allow_pressure (e.g. the spillover pass) and draws a real 429
    # (Codex round-2 MAJOR).
    if util >= 1.0:
        return None
    under_pressure = under_pressure or (UTILIZATION_WARN > 0 and util >= UTILIZATION_WARN)
    if under_pressure and not allow_pressure:
        return None
    return util, under_pressure


def _endpoint_window_pressure(
    endpoint: dict,
    model: str,
    util: float,
    under_pressure: bool,
    windows: list[tuple[float, float | None, float]],
    allow_pressure: bool,
) -> tuple[float, bool] | None:
    """Gate on the account's endpoint usage headers; ``(util, under_pressure)``.

    Takes the running values from the unified gate and returns them updated, so
    utilization is the max across both sources and pressure is sticky across
    them. ``None`` is the fail-closed verdict (caller returns ``math.inf``).
    """
    usage = endpoint.get("usage")
    if "(429)" in str(endpoint.get("err") or "") and not isinstance(usage, dict):
        return None
    if not isinstance(usage, dict):
        return util, under_pressure
    endpoint_util = max(
        float(v)
        for v in (usage.get("util_5h"), usage.get("util_7d"), 0.0)
        if isinstance(v, (int, float))
    )
    if endpoint_util >= 1.0:
        return None
    util = max(util, endpoint_util)
    _append_window(windows, usage.get("util_5h"), usage.get("reset_5h"), _WINDOW_5H_S)
    _append_window(windows, usage.get("util_7d"), usage.get("reset_7d"), _WINDOW_7D_S)
    if UTILIZATION_WARN > 0 and endpoint_util >= UTILIZATION_WARN and not allow_pressure:
        return None
    under_pressure = under_pressure or (UTILIZATION_WARN > 0 and endpoint_util >= UTILIZATION_WARN)
    return _scoped_window_pressure(
        usage.get("scoped"), model, util, under_pressure, windows, allow_pressure
    )


def _scoped_window_pressure(
    scoped: object,
    model: str,
    util: float,
    under_pressure: bool,
    windows: list[tuple[float, float | None, float]],
    allow_pressure: bool,
) -> tuple[float, bool] | None:
    """Model-aware gate on the account's scoped (per-model) weekly meter.

    Applies only when the request's tier matches the scoped meter's model; with
    no scoped reading — or a different tier — the incoming values pass through
    unchanged. ``None`` is the fail-closed verdict (caller returns ``math.inf``).
    """
    # spec 3: model-aware — if this request's tier matches the account's
    # scoped weekly meter, fold that meter's utilization in (it is the
    # binding budget for THIS request even when all-models has room).
    if not (model and isinstance(scoped, dict)):
        return util, under_pressure
    s_util = scoped.get("util")
    if not isinstance(s_util, (int, float)) or _model_tier(model) != _model_tier(
        str(scoped.get("model") or "")
    ):
        return util, under_pressure
    if s_util >= 1.0:
        return None
    util = max(util, float(s_util))
    # scoped is a per-model 7d budget; its reset (when present) prices it.
    _append_window(windows, s_util, scoped.get("reset"), _WINDOW_7D_S)
    if UTILIZATION_WARN > 0 and s_util >= UTILIZATION_WARN and not allow_pressure:
        return None
    under_pressure = under_pressure or (UTILIZATION_WARN > 0 and s_util >= UTILIZATION_WARN)
    return util, under_pressure


def _weekly_pace(util_7d: float, reset_7d: float | None, now: float) -> float:
    """7d pace = utilization ÷ elapsed fraction of the 7d window (1.0 = on pace).

    An unknown or already-passed reset reads as a fresh window (elapsed floor),
    which is the same convention ``_window_elapsed_fraction`` uses for pacing.
    """
    return util_7d / _window_elapsed_fraction(reset_7d, _WINDOW_7D_S, now)


def _bearer_weekly_pace(bstate: dict, now: float) -> float | None:
    """Health-facing 7d pace for one bearer, or None when 7d data is absent."""
    unified = bstate.get("unified") or {}
    util = unified.get("util_7d")
    if not isinstance(util, (int, float)):
        return None
    return round(_weekly_pace(float(util), unified.get("reset_7d"), now), 3)


def _weekly_share_health(
    bearers: dict[str, dict], usable: dict[str, bool], now: float
) -> tuple[dict[str, float | None], float | None]:
    """Per-bearer share target w_i/Σw over usable bearers, and fleet pace.

    ``weekly_pace_aggregate`` = Σutil_7d / Σelapsed_fraction over bearers with
    7d data (1.0 = fleet on pace). Both are None when no bearer has 7d data.
    """
    weights: dict[str, float] = {}
    util_sum = 0.0
    elapsed_sum = 0.0
    for bid, bstate in bearers.items():
        unified = bstate.get("unified") or {}
        util = unified.get("util_7d")
        if not isinstance(util, (int, float)):
            continue
        reset = unified.get("reset_7d")
        util_sum += float(util)
        elapsed_sum += _window_elapsed_fraction(reset, _WINDOW_7D_S, now)
        if usable.get(bid):
            weights[bid] = _weekly_share_weight(float(util), reset, now)
    total = sum(weights.values())
    targets: dict[str, float | None] = {
        bid: (round(w / total, 4) if total > 0 else None) for bid, w in weights.items()
    }
    aggregate = round(util_sum / elapsed_sum, 3) if elapsed_sum > 0 else None
    return targets, aggregate


def _weekly_share_weight(util_7d: float, reset_7d: float | None, now: float) -> float:
    """Remaining weekly allowance RATE, pace-penalised (0 = no share).

    ``headroom ÷ hours-to-reset`` (1 h floor), scaled by
    ``max(0, 1 - k·(pace-1))`` once pace exceeds 1x. Under-pace accounts keep
    their full share; an account past 1.5x gets none while over pace.
    """
    headroom = max(0.0, 1.0 - util_7d)
    if reset_7d is None or reset_7d <= now:
        hours = _WINDOW_7D_S / 3600.0
    else:
        hours = min(reset_7d - now, _WINDOW_7D_S) / 3600.0
    pace = _weekly_pace(util_7d, reset_7d, now)
    penalty = max(0.0, 1.0 - _WEEKLY_PACE_K * (pace - 1.0)) if pace > 1.0 else 1.0
    return headroom * penalty / max(hours, 1.0)


def _routing_pressure_score(
    *,
    load: float,
    util: float,
    under_pressure: bool,
    stickiness: float,
    retry_after_remaining: float,
    windows: list[tuple[float, float | None, float]],
    model: str,
    max_tokens: int | None,
    now: float,
    allow_target_spillover: bool,
    weekly: tuple[float, float | None] | None = None,
    request_count: float = 0.0,
) -> float:
    """Combine the surviving gate readings into the ranking score.

    This is the only mode-dependent part of the score: ``budget_paced`` adds
    deadline-aware pacing (and hard-gates on a crossed target), ``least_loaded``
    returns the raw max-utilization form. Every hard gate has already run.
    """
    warning_surcharge = _WARNING_BACKPRESSURE_SURCHARGE if under_pressure else 0.0
    retry_after_surcharge = retry_after_remaining * _RETRY_AFTER_SURCHARGE_PER_S
    if config.ACCOUNT_ROUTING_MODE == "budget_paced":
        expected_cost = _expected_request_util_cost(model, max_tokens)
        target_crossed = _budget_pacing_target_crossed(windows, expected_cost)
        if target_crossed and not allow_target_spillover:
            return math.inf
        pressure = _budget_pacing_pressure(windows, expected_cost, now)
        overpace = _budget_pacing_overpace(windows, expected_cost, now)
        target_surcharge = _TARGET_SPILLOVER_SURCHARGE if target_crossed else 0.0
        if weekly is not None:
            # Weekly share replaces only the pacing tail. Bounded below the
            # inflight/queue/warning weights, so queue dominance is untouched.
            weight = _weekly_share_weight(weekly[0], weekly[1], now)
            if weight > 0:
                k = (request_count + 1.0) / weight
                pacing_tail = _WEEKLY_SHARE_SPAN * (1.0 - math.exp(-k / _WEEKLY_SHARE_K))
            else:
                pacing_tail = _WEEKLY_SHARE_SPAN
        else:
            pacing_tail = pressure + overpace * _OVERPACE_SURCHARGE
        return (
            load
            + warning_surcharge
            + target_surcharge
            + retry_after_surcharge
            + pacing_tail
            + stickiness
        )
    return load + warning_surcharge + retry_after_surcharge + util * 5.0 + stickiness


def _bearer_local_load_score(bid: str) -> float:
    """Queue/inflight pressure only; lower is better for same-host admission.

    Reads limiter properties directly rather than materializing ``snapshot``'s
    ``queued_per_client`` and ``rr_order`` collections on every scoring pass.
    ``queued_total`` still sums one deque per actively queued client, so CPU is
    O(active queue clients) even though the statusline payload is O(1); maintained
    queue counters are the documented upgrade if that measured ceiling matters.
    """
    lim = config.bearer_limiters.get(bid)
    if lim is None:
        # No limiter allocated yet is the one honest zero: nothing is parked on
        # a bearer that has never dispatched. Read the scalars directly
        # otherwise — a limiter that cannot report its load must raise here
        # rather than default to 0.0, because "no data" scored as "idle" makes
        # the loaded account look like the cheapest one in the fleet.
        return 0.0
    pressure = lim.queued_total * 100.0 + lim.priority_queued * 100.0 + lim.inflight * 10.0
    # Compare occupancy against each bearer's live ceiling, not raw counts.
    # Retain the original score scale at full configured capacity so budget,
    # Retry-After and spillover surcharges keep their units. Reserved slots
    # remain independent in the limiter; this is only a routing estimate.
    reference = config.MAX_CONCURRENT + config.PRIORITY_RESERVE_SLOTS
    capacity = max(1, lim.max_concurrent + config.PRIORITY_RESERVE_SLOTS)
    return pressure * reference / capacity


def _round_robin_candidates(
    snapshot: list[dict[str, object]],
    *,
    model: str,
    max_tokens: int | None,
    now: float,
    allow_retry_probe: bool,
) -> list[dict[str, object]]:
    by_bearer: dict[str, dict[str, object]] = {}
    for acct in snapshot:
        bid = acct.get("bearer_id")
        if not isinstance(bid, str) or not isinstance(acct.get("token"), str):
            continue
        if _bearer_retry_after_remaining(bid) > 0:
            continue
        score = _account_routing_candidate_score(
            acct,
            "",
            model=model,
            max_tokens=max_tokens,
            now=now,
            allow_pressure=True,
            allow_target_spillover=True,
            allow_retry_probe=allow_retry_probe,
        )
        if math.isfinite(score):
            by_bearer.setdefault(bid, acct)
    return list(by_bearer.values())


def _account_selection(
    snapshot: list[dict[str, object]],
    incoming_bid: str,
    *,
    model: str = "",
    max_tokens: int | None = None,
    now: float,
    allow_retry_probe: bool,
) -> tuple[dict[str, object] | None, float]:
    """``(account the router would pick, strict-candidate load floor)``.

    PURE by construction — it only reads limiter and bearer state. The probation
    WRITE that ``allow_retry_probe`` implies lives in the caller
    (:func:`_route_account_if_enabled` seeds it before calling), never here, so
    a read-only consumer can ask "who serves my next request" and get the same
    answer the hot path is about to act on.

    That shared answer is the point. ``/__throttle/statusline`` previously
    re-derived a similar-looking ladder and diverged three ways at once: it
    returned the strict best without ever comparing it against the pressured
    best, never ran the spillover pass, and passed ``allow_retry_probe=False``
    while both real callers pass ``True``. Each divergence names a different
    account than the one that serves — the exact failure the endpoint exists to
    fix. Parity is now structural rather than restated.
    """

    def score(
        acct: dict[str, object], *, allow_pressure: bool = False, spillover: bool = False
    ) -> float:
        return _account_routing_candidate_score(
            acct,
            incoming_bid,
            allow_pressure=allow_pressure,
            allow_target_spillover=spillover,
            allow_retry_probe=allow_retry_probe,
            model=model,
            max_tokens=max_tokens,
            now=now,
        )

    routable = [
        acct
        for acct in snapshot
        if isinstance(acct.get("token"), str) and isinstance(acct.get("bearer_id"), str)
    ]
    if config.ACCOUNT_ROUTING_MODE == "round_robin":
        candidates = _round_robin_candidates(
            routable,
            model=model,
            max_tokens=max_tokens,
            now=now,
            allow_retry_probe=allow_retry_probe,
        )
        floor = min(
            (_bearer_local_load_score(str(acct["bearer_id"])) for acct in candidates),
            default=math.inf,
        )

        def work_key(acct: dict[str, object]) -> tuple[int, int]:
            lim = config.bearer_limiters.get(str(acct["bearer_id"]))
            queued = lim.queued_total + lim.priority_queued if lim is not None else 0
            return _account_pool.BALANCER.key(str(acct["label"]), queued)

        return (min(candidates, key=work_key) if candidates else None), floor
    strict_candidates = [acct for acct in routable if score(acct) < math.inf]
    best_configured_load = min(
        (_bearer_local_load_score(str(acct["bearer_id"])) for acct in strict_candidates),
        default=math.inf,
    )
    spillover = bool(strict_candidates) and best_configured_load >= _QUEUE_SPILLOVER_LOAD_THRESHOLD

    def ranked(acct: dict[str, object], spill: bool) -> float:
        """The ONE key every comparison below shares, so pools stay commensurable."""
        return score(acct, allow_pressure=True, spillover=spill)

    pressure_candidates = [acct for acct in routable if ranked(acct, spillover) < math.inf]
    candidates = strict_candidates or pressure_candidates
    if strict_candidates and pressure_candidates:
        # Both pools have members: the pressured pool wins only when it actually
        # ranks BETTER on the common key. A clean-but-queued account must not
        # beat an idle one that merely crossed its warning line.
        strict_best = min(strict_candidates, key=lambda acct: ranked(acct, spillover))
        pressure_best = min(pressure_candidates, key=lambda acct: ranked(acct, spillover))
        if ranked(pressure_best, spillover) < ranked(strict_best, spillover):
            candidates = pressure_candidates
    if not candidates:
        # budget_paced: "no candidates" can mean every account merely crossed
        # its SOFT pacing target (still below hard cap, dispatchable), not that
        # any is truly unusable. Recover those via a spillover pass before
        # falling back, so real capacity isn't stranded behind the stale
        # incoming bearer (Codex MAJOR). Hard-unusable accounts (util>=1,
        # scoped full, rejected, retry-after>MAX_HOLD) still score inf here, so
        # this never routes to a will-fail account.
        spillover_candidates = [acct for acct in routable if ranked(acct, True) < math.inf]
        if spillover_candidates:
            candidates, spillover = spillover_candidates, True
    if not candidates:
        return None, best_configured_load
    return min(candidates, key=lambda acct: ranked(acct, spillover)), best_configured_load


def _route_to_selected_auth(
    headers: dict[str, str], incoming_bid: str, selected: dict[str, object]
) -> tuple[str, str | None]:
    selected_bid = str(selected["bearer_id"])
    for key in [k for k in headers if k.lower() in {"authorization", "x-api-key"}]:
        del headers[key]
    token = str(selected["token"])
    label = str(selected.get("label") or "")
    if selected.get("auth_type") == "api_key":
        headers["x-api-key"] = token
        if selected_bid != incoming_bid:
            log(f"api-key-route from={incoming_bid} to={selected_bid} label={label or '?'}")
    else:
        headers["Authorization"] = f"Bearer {token}"
        if selected_bid != incoming_bid:
            log(f"account-route from={incoming_bid} to={selected_bid} label={label or '?'}")
    return selected_bid, label


def _healthy_known_unconfigured_bearer(
    incoming_bid: str,
    configured_bids: set[str],
    best_configured_load: float,
    now: float,
    *,
    static_pool: bool,
) -> bool:
    """Fresh unconfigured OAuth evidence may escape an OAuth-only pool."""
    if (
        static_pool
        or not incoming_bid
        or incoming_bid in configured_bids
        or _bearer_credential_dead(incoming_bid)
    ):
        return False
    limiter = config.bearer_limiters.get(incoming_bid)
    if limiter is None:
        return False
    if getattr(limiter, "retry_after_remaining", lambda: 0.0)() > 0:
        return False
    bstate = config.bearer_state.get(incoming_bid)
    if not isinstance(bstate, dict):
        return False
    unified = bstate.get("unified")
    unified_at = bstate.get("unified_at")
    if not (
        isinstance(unified, dict)
        and isinstance(unified_at, (int, float))
        and (now - unified_at) <= UNIFIED_CACHE_FRESH_S
    ):
        return False
    statuses = (unified.get("status"), unified.get("status_5h"), unified.get("status_7d"))
    if any(status in ("allowed_warning", "rejected") for status in statuses):
        return False
    binding = _binding_utilization(unified)
    if binding is None or (UTILIZATION_WARN > 0 and binding >= UTILIZATION_WARN):
        return False
    return _bearer_local_load_score(incoming_bid) <= best_configured_load


def _pinned_account(
    snapshot: list[dict[str, object]],
    session_key: str | None,
    incoming_bid: str,
    *,
    model: str,
    max_tokens: int | None,
    now: float,
    allow_retry_probe: bool,
    wait_budget_s: float | None = None,
) -> dict[str, object] | None:
    """The account this session already runs on, while it is still routable (pure)."""
    return _pin_verdict(
        snapshot,
        session_key,
        incoming_bid,
        model=model,
        max_tokens=max_tokens,
        now=now,
        allow_retry_probe=allow_retry_probe,
        wait_budget_s=wait_budget_s,
    )[0]


def _pin_verdict(
    snapshot: list[dict[str, object]],
    session_key: str | None,
    incoming_bid: str,
    *,
    wait_budget_s: float | None = None,
    model: str,
    max_tokens: int | None,
    now: float,
    allow_retry_probe: bool,
) -> tuple[dict[str, object] | None, str | None]:
    """``(pinned account, None)`` while the pin holds, else ``(None, release reason)``.

    The reason is ``retry_after``, ``not_routable``, ``strict_gate`` or
    ``would_queue``; no pin (or affinity off) is ``(None, None)``.

    Prompt caches are per account, so a hop re-writes the whole conversation
    (TD-B0a). Pure: it reads the pin and the STRICT gate (``allow_pressure`` off),
    which is ``inf`` for Retry-After/429, brake, dead credential, rejected,
    util >= 1 and util >= warn. An open Retry-After window, or a request that
    would queue on the pinned account while a sibling dispatches at once, also
    release the pin. Any release,
    or no pin, returns ``None`` and the normal pool/pacing choice runs (that
    choice is then re-pinned by the caller).
    """
    if not session_key or not _session_affinity.enabled():
        return None, None
    pinned_bid = _session_affinity.pinned(session_key, now)
    if pinned_bid is None:
        return None, None
    # Any open Retry-After window (a 429 or the brake) releases the pin, even
    # one short enough that the score only surcharges it instead of gating it.
    # A model-scoped window (#46) would also release it via the strict score;
    # naming it here only keeps the logged reason honest.
    if (
        _bearer_retry_after_remaining(pinned_bid) > 0
        or _model_retry.scoped_remaining(pinned_bid, model) > 0
    ):
        return None, "retry_after"

    def strict_ok(acct: dict[str, object]) -> bool:
        return (
            _account_routing_candidate_score(
                acct,
                incoming_bid,
                allow_retry_probe=allow_retry_probe,
                model=model,
                max_tokens=max_tokens,
                now=now,
            )
            < math.inf
        )

    pinned = next(
        (
            acct
            for acct in snapshot
            if acct.get("bearer_id") == pinned_bid and isinstance(acct.get("token"), str)
        ),
        None,
    )
    if pinned is None:
        return None, "not_routable"
    if not strict_ok(pinned):
        return None, "strict_gate"
    # A cache hop costs one rewrite; waiting behind a full account costs up to the
    # queue budget on every turn, and sessions sharing a key (identical prompts)
    # would otherwise all pile onto one account. Release only on an actual wait:
    # the load score crosses its threshold at 10 inflight of 20 free slots, when
    # the pinned account would still dispatch at once (Token Diet 08/11/2026).
    # And only on a LONG wait: at 20/20 on both accounts the pinned one frees a
    # slot within seconds, and 392 hops in 89 min re-wrote 19.9 M cache tokens
    # (33 % of all writes) to dodge a median 3.3 s wait (Throttler 11/11/2026).
    if _pinned_wait_worth_a_hop(pinned_bid, max_wait=wait_budget_s) and any(
        acct is not pinned
        and isinstance(acct.get("token"), str)
        and strict_ok(acct)
        and not _bearer_would_queue(str(acct["bearer_id"]))
        for acct in snapshot
    ):
        return None, "would_queue"
    return pinned, None


def _parked_closed_for(
    bid: str, incoming_bid: str, *, model: str, max_tokens: int | None
) -> float | None:
    """Seconds ``bid`` stays closed when a request parked on it should move; else None.

    No pin, no log, no limiter mutation, so a queued request can ask it every
    poll; the sibling scan is memoised for 1 s per (account, model, size), and
    ``incoming_bid`` only breaks ties between finite scores, so it is not keyed.
    It answers only for an account-pool bearer whose Retry-After
    (bearer-wide or model-scoped) outlasts MAX_HOLD_RETRY_AFTER_S — the bound
    past which the dispatch path already refuses to hold a window in place —
    while another pool account would accept the request now and opens sooner.
    API-key traffic and single-account setups never match: neither has a
    sibling in the pool snapshot. 13/11/2026: ten requests parked 37 h on an
    exhausted account while its sibling served new traffic with free slots.
    """
    if not _account_routing_enabled():
        return None
    closed = max(_bearer_retry_after_remaining(bid), _model_retry.scoped_remaining(bid, model))
    if closed <= config.MAX_HOLD_RETRY_AFTER_S:
        return None
    key = (bid, model, max_tokens)
    tick = time.monotonic()
    cached = _parked_sibling_verdicts.get(key)
    if cached is None or cached[0] <= tick:
        # Measured 13/11/2026: 200 parked requests x 3 accounts cost 4.9 ms
        # (max 8.8 ms) of event loop per poll uncached. One scan per account,
        # model and size per second makes that independent of the queue length.
        cached = (tick + 1.0, _parked_sibling_open(bid, incoming_bid, closed, model, max_tokens))
        _parked_sibling_verdicts[key] = cached
    return closed if cached[1] else None


# (bid, model, max_tokens) -> (monotonic expiry, a sibling would take it now).
# ponytail: unbounded in theory, but keyed by pool accounts x models x sizes,
# which stays a handful; prune expired entries if that ever grows.
_parked_sibling_verdicts: dict[tuple[str, str, int | None], tuple[float, bool]] = {}


def _parked_sibling_open(
    bid: str, incoming_bid: str, closed: float, model: str, max_tokens: int | None
) -> bool:
    """Whether another pool account would accept the request now and opens sooner."""
    from . import accounts

    now = time.time()
    snapshot = accounts.routing_snapshot(now)
    if not any(acct.get("bearer_id") == bid for acct in snapshot):
        return False
    for acct in snapshot:
        other = acct.get("bearer_id")
        if other == bid or not isinstance(other, str) or not isinstance(acct.get("token"), str):
            continue
        if _bearer_retry_after_remaining(other) >= closed:
            continue
        score = _account_routing_candidate_score(
            acct,
            incoming_bid,
            allow_retry_probe=True,
            model=model,
            max_tokens=max_tokens,
            now=now,
        )
        if score < math.inf:
            return True
    return False


def _parked_terminal_for(
    limiter: FairBearerLimiter, bid: str, path: str, model: str
) -> float | None:
    """Seconds ``bid`` stays closed when a parked request must be ended, else None.

    The test a NEW arrival already meets (``_retry_after_fast_fail_response``):
    the window outlasts MAX_HOLD_RETRY_AFTER_S. Parked entries never met it, so
    one queued just before a 171,837 s Retry-After sat 38.6 h behind SSE pings
    (13/11/2026). Callers ask only after ``_parked_closed_for`` found no sibling.
    An OAuth entitlement refusal never arms a window (``_aimd_skip_entitlement_
    refusal``), so that shape is exempt by construction.
    """
    closed = max(
        _retry_after_remaining_for_path(limiter, path), _model_retry.scoped_remaining(bid, model)
    )
    return closed if closed > config.MAX_HOLD_RETRY_AFTER_S else None


def _parked_terminal_response(bid: str, cid: str, path: str, closed: float) -> web.Response:
    """The 429 a parked request is ended with; a committed SSE hold carries its text.

    Names the account window honestly (seconds, from now) and says retrying THIS
    account earlier cannot help, since the SSE error has no header to say so.
    """
    retry_after_s = max(1, math.ceil(closed))
    log(
        f"parked-terminal bid={bid} cid={cid} path=/{path} remaining={retry_after_s} "
        f"max_hold={config.MAX_HOLD_RETRY_AFTER_S} reason=no_sibling_account_closed_past_hold_bound"
    )
    return web.Response(
        status=429,
        headers={"retry-after": str(retry_after_s)},
        text=(
            f"throttle-proxy: this account is closed for {retry_after_s} s (upstream Retry-After) "
            "and no other account can take the request; ending it instead of holding it. "
            f"Retrying this account before {retry_after_s} s will not help\n"
        ),
    )


def _bearer_would_queue(bid: str) -> bool:
    """A new normal-lane request on ``bid`` would park instead of dispatching now."""
    lim = config.bearer_limiters.get(bid)
    if lim is None or not lim.queue_enabled:
        return False
    busy = _limiter.normal_busy(lim.inflight, lim.priority_inflight)
    return lim.queued_total > 0 or busy >= lim.max_concurrent


def _pinned_wait_worth_a_hop(
    bid: str,
    min_wait_s: float = 60.0,
    *,
    max_wait: float | None = None,
    recent_timeout_s: float = 120.0,
    unbounded_wait_s: float = 30.0,
) -> bool:
    """``bid`` would queue a new request, and long enough to justify a cache rewrite.

    ``max_wait`` is THIS request's own queue budget (``_effective_queue_max_wait``:
    min of the knob and any inherited wait budget): admission refuses the arrival
    against that, not against the configured bound, and a refused request is
    answered 503 without a re-route. ``None`` keeps the configured bound. A spent
    budget (``<= 0``) reads as "not enforced" to ``drain_estimate`` but is refused
    pre-queue, so it always releases the pin.

    Only an EVIDENCED drain estimate at or under ``min_wait_s`` (about how long a
    client tolerates a silent request) keeps the session where it is, and only
    while admission would still take the arrival: under a 30 s queue bound a 45 s
    wait is a pre-queue 503, so the session moves instead. With no queue bound the
    hold stops at ``unbounded_wait_s``, below the client's own abort point. An
    account that timed out a queued request in the last ``recent_timeout_s`` has
    shown its estimate to be optimistic, so it also releases. No limiter, or a
    cold limiter that only guesses its wait, keeps the plain release-on-queue
    rule: like admission (``DrainEstimate.rejects``), a guess never changes traffic.
    """
    if not _bearer_would_queue(bid):
        return False
    if max_wait is not None and max_wait <= 0:
        return True
    lim = config.bearer_limiters.get(bid)
    if lim is None:
        return True
    if time.time() - lim.last_queue_timeout_at < recent_timeout_s:
        return True
    estimate = lim.drain_estimate(max_wait)
    limit = min_wait_s if estimate.enforced else min(min_wait_s, unbounded_wait_s)
    return not estimate.evidenced or estimate.rejects or estimate.wait_s > limit


def _account_route_decision(
    snapshot: list[dict[str, object]],
    incoming_bid: str,
    *,
    explicit_api_key: bool,
    api_key: dict[str, object] | None,
    model: str,
    max_tokens: int | None,
    now: float,
    allow_retry_probe: bool,
    session_key: str | None = None,
    pin_snapshot: list[dict[str, object]] | None = None,
    wait_budget_s: float | None = None,
) -> tuple[dict[str, object] | None, bool]:
    """Return ``(credential rewrite, used_dead_fallback)`` for one message.

    ``pin_snapshot`` is the routable pool BEFORE soft weekly-pacing spill: a warm
    pin is checked against it, so pacing places new sessions and never hops one.

    This is the side-effect-free top-level routing decision shared by the hot
    path and ``/__throttle/statusline``. ``None`` means preserve the caller's
    credential. Keeping API-key prefer/overflow, healthy unconfigured callers,
    and the dead-credential fallback here prevents the projection from claiming
    parity with only the configured-OAuth middle of the real route.
    """
    if explicit_api_key:
        return None, False
    if api_key is not None and config.API_KEY_ROUTING_MODE == "prefer":
        return api_key, False
    if not _account_routing_enabled():
        return api_key, False
    pinned = _pinned_account(
        snapshot if pin_snapshot is None else pin_snapshot,
        session_key,
        incoming_bid,
        model=model,
        max_tokens=max_tokens,
        now=now,
        allow_retry_probe=allow_retry_probe,
        wait_budget_s=wait_budget_s,
    )
    if pinned is not None:
        return pinned, False

    configured_bids = {
        str(acct["bearer_id"])
        for acct in snapshot
        if isinstance(acct.get("token"), str) and isinstance(acct.get("bearer_id"), str)
    }
    selected, best_configured_load = _account_selection(
        snapshot,
        incoming_bid,
        model=model,
        max_tokens=max_tokens,
        now=now,
        allow_retry_probe=allow_retry_probe,
    )
    # The OAuth escape preserves independently healthy Claude accounts. A
    # configured static pool is authoritative: an old rotated key must not
    # beat its replacement merely because its stale limiter looks idle.
    static_pool = any(acct.get("credential_kind") == "static" for acct in snapshot)
    if _healthy_known_unconfigured_bearer(
        incoming_bid, configured_bids, best_configured_load, now, static_pool=static_pool
    ):
        return None, False
    if selected is not None:
        return selected, False
    if api_key is not None and config.API_KEY_ROUTING_MODE == "overflow":
        return api_key, False
    # No account can dispatch yet. A static replacement may be mid-probe:
    # stay on its admission gate instead of escaping with a retired key.
    # OAuth-only pools still preserve a merely throttled incoming bearer.
    dead = _bearer_credential_dead(incoming_bid)
    if dead or (static_pool and incoming_bid not in configured_bids):
        live = [
            acct
            for acct in snapshot
            if isinstance(acct.get("token"), str)
            and isinstance(acct.get("bearer_id"), str)
            and not _bearer_credential_dead(str(acct["bearer_id"]))
        ]
        if live:
            return min(
                live, key=lambda acct: _bearer_local_load_score(str(acct["bearer_id"]))
            ), dead
    return None, False


def _seed_cold_start_probation(snapshot: list[dict[str, object]]) -> None:
    """Seed probation for configured cold-start accounts.

    Routing runs before limiter allocation; this is synchronous so the seed
    cannot race a first-await claim on the same bearer.
    """
    for acct in snapshot:
        configured_bid = acct.get("bearer_id")
        if (
            isinstance(acct.get("token"), str)
            and isinstance(configured_bid, str)
            and configured_bid not in config.bearer_limiters
        ):
            _limiter.require_retry_probe(configured_bid)


def _strip_sentinel_api_key(headers: dict[str, str]) -> bool:
    """Remove the sentinel ``x-api-key``; True when it was present.

    A local client that sends the sentinel as ``x-api-key`` is asking for the
    SUBSCRIPTION lane, not the metered API-key lane: dropping the header lets
    the account router rewrite ``Authorization``. Returned as a bool so the
    caller only flips its own state, keeping this branch out of its complexity
    budget (Sonar S3776 counts every nested branch of the caller).
    """
    sentinel = config.LOCAL_API_KEY_SENTINEL
    if not sentinel:
        return False
    for key in [k for k in headers if k.lower() == "x-api-key"]:
        if headers[key] == sentinel:
            del headers[key]
            return True
    return False


def _remember_session_account(
    snapshot: list[dict[str, object]],
    session_key: str | None,
    selected: dict[str, object],
    now: float,
    release_reason: Callable[[], str | None] = lambda: None,
) -> None:
    """Pin the session to the OAuth account just chosen (never the metered API-key lane).

    ``release_reason`` is evaluated only for a migration, before the re-pin, so
    the logged reason reads the same pin and gate state the route decision did.
    """
    bid = selected.get("bearer_id")
    if not session_key or not isinstance(bid, str) or selected.get("auth_type") == "api_key":
        return
    if not any(acct.get("bearer_id") == bid for acct in snapshot):
        return
    previous = _session_affinity.pinned(session_key, now)
    reason = (release_reason() or "unknown") if previous not in (None, bid) else None
    _session_affinity.pin(session_key, bid, now)
    if reason is not None:
        log(f"affinity-migrate session={session_key} from={previous} to={bid} reason={reason}")


def _route_account_if_enabled(
    headers: dict[str, str],
    incoming_bid: str,
    *,
    method: str,
    path: str,
    model: str = "",
    max_tokens: int | None = None,
    allow_retry_probe: bool = False,
    wait_budget_s: float | None = None,
) -> tuple[str, str | None]:
    """Optionally rewrite upstream Authorization to a configured account.

    Returns ``(bearer_id_used_for_limiter, account_label_or_none)``. Raw tokens
    are kept inside the header dict sent upstream and are never logged. ``model``
    (spec 3) biases selection toward the account with headroom on that model's
    scoped weekly meter.
    """
    if method != "POST" or (MESSAGES_SUBPATH not in path and CHAT_COMPLETIONS_SUBPATH not in path):
        # The sentinel asks for routing on EVERY path, but a read like
        # GET /v1/models carries no model and only the metered key can serve it:
        # left in place the sentinel reaches Anthropic verbatim and comes back
        # 401 "invalid x-api-key" (measured 09/11/2026 once the metered lane
        # started carrying traffic). Leave the header untouched when there is no
        # candidate, so the upstream verdict never describes a credential we did
        # not send.
        api_key = _api_key_candidate(allow_model_less=True)
        if api_key is not None and _strip_sentinel_api_key(headers):
            return _route_to_selected_auth(headers, incoming_bid, api_key)
        return incoming_bid, None
    lower_header_keys = {key.lower() for key in headers}
    explicit_api_key = "x-api-key" in lower_header_keys and "authorization" not in lower_header_keys
    # Sentinel lane key (22/10/2026): a local client's x-api-key that matches
    # the configured sentinel is a REQUEST FOR ROUTING, not an API-key lane
    # member — strip it so the account router rewrites Authorization.
    sentinel = explicit_api_key and _strip_sentinel_api_key(headers)
    if sentinel:
        explicit_api_key = False
    if config.PI_FABLE_GRANT_ONLY:
        api_key = None
        if sentinel and model == "claude-fable-5-2":
            if path in {"v1/messages", "/v1/messages"}:
                api_key = _api_key_candidate(model)
            if api_key is None:
                raise web.HTTPServiceUnavailable(
                    text=json.dumps(
                        {
                            "type": "error",
                            "error": {
                                "type": "overloaded_error",
                                "message": "Funded Fable ingress unavailable.",
                            },
                        }
                    ),
                    content_type="application/json",
                    headers={"Retry-After": "60"},
                )
            return _route_to_selected_auth(headers, incoming_bid, api_key)
    else:
        api_key = None if explicit_api_key else _api_key_candidate(model)
    now = time.time()
    session_key = _session_affinity.current_key()
    snapshot: list[dict[str, object]] = []
    routable: list[dict[str, object]] = []
    if (
        not explicit_api_key
        and not (api_key is not None and config.API_KEY_ROUTING_MODE == "prefer")
        and _account_routing_enabled()
    ):
        from . import accounts

        # One clock for the snapshot and every pacing score: budget_paced divides
        # by time-to-reset, so a split clock can change the winner at the edge.
        routable = accounts.routing_snapshot(now)
        # Spill-only pacing chooses where NEW sessions start; a pinned session keeps
        # its warm account (a hop re-writes its whole conversation, TD-B0a) until
        # the strict gate or the queue spill in ``_pinned_account`` releases it.
        # ponytail: an active session stays home for life; pacing balances through new
        # sessions while the strict gate (util >= target, warn, 429, brake) still caps
        # each account. Upgrade path: one dwell-limited pacing hop per session per hour.
        snapshot = _weekly_pacing_filter(routable, now, model=model, max_tokens=max_tokens)
        if allow_retry_probe:
            # Routing runs before limiter allocation. Seed probation for
            # configured cold-start accounts synchronously (no first-await race).
            _seed_cold_start_probation(snapshot)
    selected, dead_fallback = _account_route_decision(
        snapshot,
        incoming_bid,
        explicit_api_key=explicit_api_key,
        api_key=api_key,
        model=model,
        max_tokens=max_tokens,
        now=now,
        allow_retry_probe=allow_retry_probe,
        session_key=session_key,
        pin_snapshot=routable,
        wait_budget_s=wait_budget_s,
    )
    if selected is None:
        return incoming_bid, None
    _remember_session_account(
        routable,
        session_key,
        selected,
        now,
        # Log-only: the same pure verdict ``_account_route_decision`` used, re-read
        # for its reason; it never changes ``selected`` or the pin.
        lambda: _pin_verdict(
            routable,
            session_key,
            incoming_bid,
            wait_budget_s=wait_budget_s,
            model=model,
            max_tokens=max_tokens,
            now=now,
            allow_retry_probe=allow_retry_probe,
        )[1],
    )
    if dead_fallback:
        log(f"dead-credential-fallback from={incoming_bid} to={selected['bearer_id']}")
    if config.ACCOUNT_ROUTING_MODE == "round_robin":
        members = {
            str(acct["label"]): str(acct["bearer_id"])
            for acct in _round_robin_candidates(
                snapshot,
                model=model,
                max_tokens=max_tokens,
                now=now,
                allow_retry_probe=allow_retry_probe,
            )
        }
        label = str(selected.get("label", ""))
        if label in members:
            _account_pool.BALANCER.selected(label, members)
    return _route_to_selected_auth(headers, incoming_bid, selected)


def _route_account_and_claim_retry_probe(
    headers: dict[str, str],
    incoming_bid: str,
    *,
    method: str,
    path: str,
    model: str = "",
    max_tokens: int | None = None,
    wait_budget_s: float | None = None,
) -> tuple[str, str | None, bool]:
    """Select an account and atomically claim its half-open message probe.

    This function is synchronous by design: no request task can select the
    same half-open bearer between selection and ``try_begin_retry_probe``.
    """
    bid, label = _route_account_if_enabled(
        headers,
        incoming_bid,
        method=method,
        path=path,
        model=model,
        max_tokens=max_tokens,
        allow_retry_probe=True,
        wait_budget_s=wait_budget_s,
    )
    if method != "POST" or not _retry_after_blocks_path(path) or not bid:
        return bid, label, False
    if bid not in config.bearer_limiters:
        _limiter.require_retry_probe(bid)
    if _bearer_retry_after_remaining(bid) > 0:
        return bid, label, False
    claimed = _limiter.try_begin_retry_probe(bid)
    return bid, label, claimed


def _retry_after_reroute_headers(
    base_headers: Mapping[str, str],
    incoming_bid: str,
    current_bid: str,
    seen_bids: set[str],
    method: str,
    path: str,
    model: str,
    max_tokens: int | None,
    current_remaining: float,
    wait_budget_s: float | None = None,
) -> tuple[str, str | None, dict[str, str]] | None:
    """Re-run account routing after a selected bearer has Retry-After state."""
    headers = dict(base_headers)
    rerouted_bid, label = _route_account_if_enabled(
        headers,
        incoming_bid,
        method=method,
        path=path,
        model=model,
        max_tokens=max_tokens,
        wait_budget_s=wait_budget_s,
        # Cold-start probation must not disqualify the ESCAPE target. Every
        # FairBearerLimiter.__init__ arms require_retry_probe, so for a few
        # seconds after a restart no bearer has been probed yet; scoring with
        # allow_retry_probe=False makes every sibling math.inf, the router
        # hands back the incoming bearer, `rerouted_bid == current_bid` below
        # returns None, and the caller fast-fails a 429 that kills the whole
        # client turn. Observed 31/07/2026: 13 kills in the minute after one
        # restart, 4 after the next — one burst per restart, all day.
        # Probation means "dispatch one probe first", and a rerouted request
        # IS that probe: the caller's loop re-enters the probation gate on the
        # new bid and claims the lease via try_begin_retry_probe(). This is
        # the same flag the ingress path already passes (see
        # _route_account_and_claim_probe). The genuinely-unsafe cases stay
        # math.inf inside _account_routing_candidate_score regardless: a probe
        # already inflight, and an open Retry-After window whose probation
        # blocks routing.
        allow_retry_probe=True,
    )
    if rerouted_bid == current_bid or rerouted_bid in seen_bids:
        return None
    if _account_routing_enabled():
        from . import accounts

        allowed_bids = {
            str(acct["bearer_id"])
            for acct in accounts.routing_snapshot(time.time())
            if isinstance(acct.get("token"), str) and isinstance(acct.get("bearer_id"), str)
        }
        api_key = _api_key_candidate(model)
        if api_key is not None and isinstance(api_key.get("bearer_id"), str):
            allowed_bids.add(str(api_key["bearer_id"]))
        if rerouted_bid not in allowed_bids:
            # The router's empty-candidate path can return the raw incoming
            # bearer; never let that masquerade as a reroute onto a stale /
            # unconfigured tab. Reroute targets must be accounts we manage.
            log(
                f"retry-after-reroute-skip from={current_bid} to={rerouted_bid} "
                f"path=/{path} reason=unconfigured-or-stale-incoming"
            )
            return None
    # Re-sample BOTH windows at the same instant so an elapsed gap between the
    # caller's snapshot and now can't let an equal/worse target slip through
    # (Codex MINOR). ``current_remaining`` is the caller's floor; take the
    # fresher of the two for the current bearer.
    current_now = max(current_remaining, _bearer_retry_after_remaining(current_bid))
    if _bearer_retry_after_remaining(rerouted_bid) >= current_now:
        # Only reroute to a bearer that can dispatch SOONER than the one we
        # are escaping. Without this, a configured-but-also-throttled sibling
        # could still steal the request onto a LONGER window: 15/07/2026 a 2 s
        # window on the current bearer hopped the request onto a 41 h-window
        # bearer → pre-dispatch fast-fail, instead of holding those 2 s.
        return None
    return rerouted_bid, label, headers


def _try_retry_after_reroute(
    base_headers: Mapping[str, str],
    incoming_bid: str,
    current_bid: str,
    seen_bids: set[str],
    *,
    method: str,
    path: str,
    model: str,
    max_tokens: int | None,
    cid: str,
    retry_after_remaining: float,
    source: str,
    request: web.Request,
    via: str,
) -> tuple[str, dict[str, str]] | None:
    rerouted = _retry_after_reroute_headers(
        base_headers,
        incoming_bid,
        current_bid,
        seen_bids,
        method,
        path,
        model,
        max_tokens,
        retry_after_remaining,
        wait_budget_s=_effective_queue_max_wait(request.headers),
    )
    if rerouted is None:
        return None
    next_bid, next_label, next_headers = rerouted
    log(
        f"{source}-reroute from={current_bid} to={next_bid} "
        f"label={next_label or '?'} cid={cid} path=/{path} "
        f"retry_after={math.ceil(retry_after_remaining)}"
    )
    seen_bids.add(next_bid)
    # P1 (pF): this successful Retry-After replacement swaps the credential
    # WITHOUT passing through _reroute_from_base — record the new trusted
    # authority here or A's identity would ride B's headers. next_label is the
    # routing decision's own label; None clears (never derived from a bearer
    # hash or a label map).
    from . import prospective_runtime

    prospective_runtime.set_selected_dispatch(
        request, _selected_dispatch(via, credential_source=next_label)
    )
    return next_bid, next_headers


# The Claude Messages route, in the two spellings this module needs: a bare
# subpath for substring/equality checks against aiohttp's ``request.path``
# (which arrives without the leading slash) and the absolute form for the
# upstream URL and the retry-after path test. Named so the six call sites
# cannot drift apart (Sonar python:S1192).
MESSAGES_SUBPATH = "v1/messages"
COMPLETIONS_SUBPATH = "chat/completions"
MESSAGES_PATH = f"/{MESSAGES_SUBPATH}"
# OpenAI-compatible posts (the MiMo Token Plan clients, `mimo-desktop` seats)
# participate in account routing too: same upstream-Authorization rewrite, so
# one request pool can span several `tp-…` accounts (spec: account pool).
CHAT_COMPLETIONS_SUBPATH = "v1/chat/completions"

# Emitted on every JSON response or re-mapped request we synthesise locally.
CONTENT_TYPE_JSON = "application/json"


def _retry_after_blocks_path(path: str) -> bool:
    """Retry-After admission pauses apply to generation traffic, not probes."""
    normalized = "/" + path.strip("/")
    return normalized.endswith((MESSAGES_PATH, "/chat/completions", "/responses")) or bool(
        _vertex.generation_model(path)
    )


def _retry_after_remaining_for_path(limiter: FairBearerLimiter, path: str) -> float:
    return limiter.retry_after_remaining() if _retry_after_blocks_path(path) else 0.0


def _attempt_for_request(
    request: web.Request, bid: str, cid: str, via: str, model_label: str
) -> _Attempt:
    attempt = _Attempt()
    attempt.started_at = time.time()
    attempt.context = {
        "method": request.method,
        # match_info path, no leading slash — the same form the log lines and
        # `_is_oauth_telemetry_path` normalize from.
        "path": request.match_info.get("path", ""),
        "bid": bid,
        "cid": cid,
        "via": via,
        "model": model_label,
    }
    return attempt


def _record_closed_before_dispatch(path: str, where: str, attempt: _Attempt) -> web.Response:
    return _record_disconnect(
        path,
        where,
        ConnectionResetError("client transport closed before upstream dispatch"),
        attempt,
    )


def _record_early_disconnect_metrics(
    request: web.Request, model_label: str, attempt: _Attempt
) -> None:
    M_REQUESTS.labels(method=request.method, status="499", model=model_label).inc()
    if attempt.started_at is not None:
        M_DURATION.labels(model_label).observe(time.time() - attempt.started_at)


def _disconnect_before_forward(
    request: web.Request,
    path: str,
    where: str,
    bid: str,
    cid: str,
    via: str,
    model_label: str,
    exc: BaseException | None = None,
) -> web.Response:
    """Record a client disconnect before any upstream/central capacity is spent."""
    attempt = _attempt_for_request(request, bid, cid, via, model_label)
    if exc is None:
        response = _record_closed_before_dispatch(path, where, attempt)
    else:
        response = _record_disconnect(path, where, exc, attempt)
    _record_early_disconnect_metrics(request, model_label, attempt)
    return response


def _log_request_start(
    request: web.Request,
    path: str,
    bid: str,
    cid: str,
    via: str,
    model_label: str,
    max_tokens: int | None = None,
    priority: bool = False,
) -> None:
    safe_path = _bounded_error_field(path, 256)
    safe_cid = _bounded_error_field(cid, 128)
    safe_via = _bounded_error_field(via, 64)
    safe_model = _bounded_error_field(model_label, 128)
    log(
        f"start  method={request.method} path=/{safe_path} bid={bid} cid={safe_cid} "
        f"via={safe_via} model={safe_model} max_tokens={max_tokens} "
        f"lane={'priority' if priority else 'normal'} "
        f"inflight={state['inflight']} queued={state['queued']}"
    )


_LAST_INFERENCE = "observatory_last_successful_inference"


def _publish_completed_inference(
    request: web.Request,
    response: web.StreamResponse | None,
    status: int | None,
    captured: bytearray | None,
) -> None:
    """Observe only a clean return from the current send, never accumulated retry state.

    A committed stream error can reach _finalize with status 200 and even a
    successful write_eof. Neither transport calls this on its error path.
    """
    try:
        if (
            request.method != "POST"
            or request.path != MESSAGES_PATH
            or status is None
            or not 200 <= status < 300
            or not captured
            or not isinstance(response, web.StreamResponse)
            or not 200 <= response.status < 300
            or not response.body_length  # aiohttp sets this only after write_eof succeeds
            or _request_disconnected(request)
        ):
            return
        observed_at = time.time()
        started = M_START_TIME.collect()[0].samples[0].value
        if not 0 < started <= observed_at < 2**53:
            return

        # Both pipes exhaust iter_any and finish the downstream write before
        # returning successfully. Reuse the optional ledger tail only if it
        # belongs to this exact buffer; never enable capture to get one.
        evidence = request.get(usage_ledger.CAPTURE_KEY, {})
        if evidence.get("captured") is not captured:
            evidence = {}
        if not usage_ledger.is_normal_inference(
            status=status,
            captured=captured,
            tail=evidence.get("tail"),
            eof=evidence.get("eof", True),
            stream_error=evidence.get("error", False),
        ):
            return

        from .ui.observatory_live_metrics import _decimal

        generation = _decimal(str(started))
        previous = config.state.get(_LAST_INFERENCE)
        if (
            previous
            and previous["generation"] == generation
            and previous["observed_at"] >= observed_at
        ):
            return
        published_at = time.time()
        if generation is None or not observed_at <= published_at < 2**53:
            return
        config.state[_LAST_INFERENCE] = MappingProxyType(
            {
                "operation": "inference",
                "settlement": "normal",
                "generation": generation,
                "observed_at": observed_at,
                "published_at": published_at,
            }
        )
    except Exception:
        # Observation must never turn a completed response into a retry.
        return


async def _try_forward(
    request: web.Request,
    headers: Mapping[str, str],
    body: bytes | None,
    url: str,
    client_timeout: aiohttp.ClientTimeout,
    attempt: _Attempt,
    retryable_statuses: set[int] | None = None,
) -> tuple[web.StreamResponse | None, Exception | None]:
    """One ``_forward_once`` call, recording success bookkeeping into ``attempt``.

    Returns ``(response, None)`` on success (and increments ``served``), or
    ``(None, exc)`` on an upstream error so the caller can decide whether to
    retry. Client-side disconnects propagate as exceptions to the caller.
    """
    bid = _bearer_id(headers)
    if not _meter_binding_allows(bid):
        # Recheck after queue waits and before every ordinary/direct retry.
        # Internal provenance prevents this local503 becoming provider feedback.
        response = _meter_refusal_response(bid, request.path.lstrip("/"))
        attempt.local_meter_refused = True
        attempt.aimd_owned = True
        attempt.final_status = response.status
        attempt.response = response
        attempt.meta = None
        attempt.captured = None
        return response, None
    if _retry_after_blocks_path(request.path.lstrip("/")):
        # Free-tier budget: ONE claim per upstream attempt, at the last point
        # before transport (spec 335) — a request that queued, or died on the
        # client, never spends a unit, while a request that goes out always
        # counts. A refusal here is OUR minted policy, not pushback: the
        # provenance flags below keep it out of retry, AIMD and fast-fail.
        decision = _free_budget.admit_and_count(str(attempt.context.get("model", "")))
        if not decision.allowed:
            response = decision.response
            log(
                f"free-budget-refusal where=dispatch path={request.path.lstrip('/')} "
                f"model={attempt.context.get('model')} reason={decision.reason} "
                f"retry_after={decision.retry_after_s} budget={decision.budget_label} "
                f"used={decision.used}/{decision.budget}"
            )
            attempt.local_prospective_refused = True
            attempt.aimd_owned = True
            attempt.final_status = response.status
            attempt.response = response
            attempt.meta = None
            attempt.captured = None
            return response, None
    if vertex_model := _vertex.generation_model(request.path):
        # Same provenance as the free budget above: our policy, not pushback. Checked
        # per attempt, so a request that queued cannot outlive the budget.
        reason = _metered_refusal(vertex_model)
        if reason is not None:
            response = _vertex.budget_refusal(reason)
            attempt.local_prospective_refused = True
            attempt.aimd_owned = True
            attempt.final_status = response.status
            attempt.response = response
            attempt.meta = None
            attempt.captured = None
            return response, None
    from .prospective_refusal import local_refusal_response
    from .prospective_runtime import LocalProspectiveRefusal

    try:
        response, status, captured, exc, meta = await _forward_once(
            request, headers, body, url, client_timeout, retryable_statuses
        )
    except LocalProspectiveRefusal as refused:
        response = local_refusal_response(refused.refusal)
        attempt.local_prospective_refused = True
        attempt.aimd_owned = True
        attempt.final_status = response.status
        attempt.response = response
        attempt.meta = None
        attempt.captured = None
        return response, None
    if captured is not None:
        attempt.captured = captured
    if meta is not None:
        attempt.meta = meta
        if meta.get("minimax-local-refusal"):
            attempt.local_meter_refused = True
            attempt.aimd_owned = True
    if exc is None:
        if not attempt.local_meter_refused:
            state["served"] += 1
        attempt.final_status = status
        attempt.response = response
        _publish_completed_inference(request, response, status, captured)
        return response, None
    # A mid-stream upstream error (StreamCommittedError) leaves the 200 + partial
    # body already on the wire + write_eof'd. Preserve the committed response so
    # the caller returns it as-is instead of retrying (re-prepare → corruption).
    if isinstance(exc, StreamCommittedError) and response is not None:
        attempt.final_status = status
        attempt.response = response
        return response, exc
    return None, exc


def _maybe_fast_fail_throttle_direct(
    bid: str,
    path: str,
    response: web.StreamResponse,
    attempt: _Attempt,
) -> web.Response | None:
    """Return a fast-fail 429/401 for a throttle status on the direct-fallback path."""
    if (
        attempt.local_meter_refused
        or attempt.local_prospective_refused
        or _minimax.terminal(attempt.meta)
    ):
        return None
    if not (bid and not response.prepared and attempt.final_status in THROTTLE_STATUSES):
        return None
    pause, _ = _pushback_pause(attempt.meta, bid)
    return _retry_after_fast_fail_response(bid, path, pause, source="direct-fallback")


async def _retry_direct_once(
    request: web.Request,
    headers: Mapping[str, str],
    body: bytes | None,
    path: str,
    via: str,
    url: str,
    client_timeout: aiohttp.ClientTimeout,
    first_exc: Exception,
    attempt: _Attempt,
    bid: str = "",
) -> web.StreamResponse | web.Response:
    """One direct retry after the first attempt's upstream error.

    A central failure marks central DOWN and retries against the direct
    upstream; a direct failure retries the same URL once. Returns the streamed
    response on success, a 499 on a client disconnect, or a 502 if the retry
    also fails.
    """
    if via == "central" and isinstance(first_exc, RetryableStatusError) and first_exc.proxy_served:
        # Central itself answered — the 5xx is Anthropic's, relayed (the
        # response carried MARKER_HEADER). Retry direct for THIS request but
        # keep central UP: force-marking DOWN here turned every upstream blip
        # into a fleet-wide stampede past the central semaphore (05/07/2026).
        log(f"central relayed upstream 5xx: {first_exc!r} → central stays up, retrying direct")
        # pick_target would re-pick the still-up central; go direct explicitly.
        retry_url, retry_timeout = direct_target(path, request.query_string)
        retry_via = "direct"
        retry_where = "during direct-retry"
    elif via == "central":
        log(f"central forward failed: {first_exc!r} → marking DOWN, retrying direct")
        # A real failed request is a stronger signal than a health probe, so we
        # force DOWN immediately (bypassing the probe-fail threshold). Reset the
        # ok streak so recovery still has to clear the OK_THRESHOLD hysteresis.
        state["central_status"] = "down"
        state["central_consecutive_ok"] = 0
        retry_url, retry_timeout, retry_via = pick_target(path, request.query_string)
        retry_where = "during direct-retry"
    else:
        log(f"upstream-error path=/{path}: {first_exc!r} → retry direct once")
        retry_url, retry_timeout = url, client_timeout
        retry_via = via
        retry_where = "during upstream-retry"
    if via == "central":
        attempt.context["via"] = "direct-fallback"
    # T003 target identity: every target selection re-records the exact
    # endpoint/topology. This fallback never replaces the credential (same
    # headers), so the authoritative source is preserved from the record; an
    # absent record stays unknown — never derived from a bearer hash or a
    # label map.
    from . import prospective_runtime

    prior = prospective_runtime.get_selected_dispatch(request)
    prospective_runtime.set_selected_dispatch(
        request,
        _selected_dispatch(
            retry_via,
            credential_source=getattr(prior, "credential_source", None),
        ),
    )
    # Telemetry polls are counted separately from fleet traffic. The retry
    # counter is read as upstream pushback — on the dashboard's `N retries` and
    # on `/metrics` — and a self-inflicted poll against a dead account endpoint
    # is neither pushback nor fleet traffic. Measured live 19/09/2026: the
    # figure stood at 739 with EVERY increment coming from the refresher
    # polling `127.0.0.1:<port>/api/oauth/usage` through its own loopback. The
    # `_is_oauth_telemetry_path` exclusion already covers pushback-retry,
    # fast-fail, AIMD and the history ring; this is the counter it missed.
    if not _is_oauth_telemetry_path(path):
        state["upstream_retries"] += 1
        M_UPSTREAM_RETRIES.inc()

    lock: asyncio.Lock | None = None
    if via == "central" and config.QUEUE_MODE == "off" and config.CENTRAL_URL:
        # Central failed after this request had already bypassed the local
        # queue. Serialize the emergency direct retry so a central flap cannot
        # turn into N simultaneous direct Anthropic requests.
        lock = _get_direct_fallback_lock()

    try:
        if lock is None:
            response, exc2 = await _try_forward(
                request, headers, body, retry_url, retry_timeout, attempt
            )
        else:
            async with lock:
                response, exc2 = await _try_forward(
                    request, headers, body, retry_url, retry_timeout, attempt
                )
    except _CLIENT_DISCONNECT_EXC as cexc:
        return _record_disconnect(path, retry_where, cexc, attempt)
    if exc2 is None:
        # A direct-fallback throttle response (central down + the account
        # exhausted upstream) skips the pushback loop, so apply the same
        # nudge/fast-fail here — otherwise a stale tab gets a raw multi-day
        # Retry-After 429 instead of the 401 credential re-read nudge. Short
        # retry-afters fall through (fast-fail returns None) unchanged. ``bid``
        # is empty only in unit tests that bypass the nudge wiring.
        if (
            not _is_oauth_telemetry_path(path)
            and (ff := _maybe_fast_fail_throttle_direct(bid, path, response, attempt)) is not None
        ):
            return ff
        return response
    log(f"upstream-error final path=/{path}: {exc2!r}")
    attempt.final_status = 502
    # Exception CLASS only — the repr already went to the internal log line
    # above; echoing it to the client leaks upstream/central topology detail
    # (py/stack-trace-exposure).
    return web.Response(status=502, text=f"upstream error: {type(exc2).__name__}\n")


# Read-only OAuth telemetry paths polled through the loopback by the dashboard
# refresher (accounts.py::_oauth_base → 127.0.0.1). A 429 from these is the
# endpoint's OWN rate limit, NOT a POST /v1/messages quota signal, so it must
# not feed the message-dispatch AIMD/pushback/fast-fail machinery below.
_OAUTH_TELEMETRY_PATHS = frozenset({"/api/oauth/usage", "/api/oauth/profile"})


def _is_oauth_telemetry_path(path: str) -> bool:
    """True for read-only OAuth telemetry reads that bypass message throttling.

    ``path`` arrives without a leading slash (handler match_info ``/{path:.*}``;
    the ``path=/{path}`` log lines add it back), so normalize before comparing.
    """
    p = path if path.startswith("/") else "/" + path
    return p in _OAUTH_TELEMETRY_PATHS


# Inbound GET /api/oauth/{usage,profile} cache (W1, 26/10/2026). Clients polled
# this gateway at ~4 s per bearer and every poll was forwarded upstream: ~880
# upstream 429s/h. Serve the last good answer for OAUTH_TELEMETRY_TTL_S, fetch at
# most once per TTL per (bearer, path) under a per-key lock, and back off
# exponentially on 429/5xx. ponytail: in-memory dicts keyed by (bearer, path);
# ceiling = bearers x 2 paths; a restart costs one upstream fetch per bearer.
OAUTH_TELEMETRY_TTL_S = 90.0
_OAUTH_TELEMETRY_STALE_MAX_S = 1800.0
_oauth_telemetry_cache: dict[tuple[str, str], tuple[float, int, bytes, str]] = {}
_oauth_telemetry_fail: dict[tuple[str, str], tuple[float, int]] = {}  # (until, streak)
_oauth_telemetry_locks: dict[tuple[str, str], asyncio.Lock] = {}
_OAUTH_DROP = {
    "content-length",
    "content-encoding",
    "transfer-encoding",
    "connection",
    "keep-alive",
}


def _oauth_telemetry_reply(entry: tuple[float, int, bytes, str]) -> web.Response:
    return web.Response(status=entry[1], body=entry[2], headers={"Content-Type": entry[3]})


def _oauth_telemetry_unavailable(
    hit: tuple[float, int, bytes, str] | None, delay: float
) -> web.Response:
    """Serve the last good reading while backing off, else a bounded 429."""
    if hit is not None and time.time() - hit[0] < _OAUTH_TELEMETRY_STALE_MAX_S:
        return _oauth_telemetry_reply(hit)
    return web.Response(
        status=429,
        text="oauth telemetry backing off\n",
        headers={"Retry-After": str(max(1, int(delay)))},
    )


async def _oauth_telemetry_serve(request: web.Request) -> web.StreamResponse:
    """Single-flight, TTL-cached answer for an inbound OAuth telemetry GET."""
    path = request.match_info.get("path", "")
    key = (_bearer_id(request.headers), path)
    if key[0] == "_anon":
        return await _serve(request)  # no credential: nothing to key a cache on
    lock = _oauth_telemetry_locks.setdefault(key, asyncio.Lock())
    async with lock:
        now = time.time()
        hit = _oauth_telemetry_cache.get(key)
        if hit is not None and now - hit[0] < OAUTH_TELEMETRY_TTL_S:
            return _oauth_telemetry_reply(hit)
        until, streak = _oauth_telemetry_fail.get(key, (0.0, 0))
        if now < until:
            return _oauth_telemetry_unavailable(hit, until - now)
        status, body, retry_after, hdrs, ctype = 0, b"", None, {}, "application/json"
        try:
            timeout = aiohttp.ClientTimeout(total=6)
            async with (
                aiohttp.ClientSession(timeout=timeout) as session,
                session.get(
                    config.UPSTREAM.rstrip("/") + "/" + path,
                    headers=_forward_headers(request),
                ) as up,
            ):
                status, body = up.status, await up.read()
                hdrs = {k: v for k, v in up.headers.items() if k.lower() not in _OAUTH_DROP}
                retry_after = up.headers.get("Retry-After")
                ctype = up.headers.get("Content-Type", ctype)
        except (aiohttp.ClientError, TimeoutError):
            status = 0  # Transport/read failure: use the unavailable/backoff path below.
        now = time.time()
        if status == 200:
            _oauth_telemetry_cache[key] = (now, 200, body, ctype)
            _oauth_telemetry_fail.pop(key, None)
            return web.Response(status=200, body=body, headers=hdrs)
        if status == 401:
            _oauth_telemetry_cache.pop(key, None)  # dead credential: drop stale numbers
            return web.Response(status=401, body=body, headers=hdrs)
        if status == 0 or status == 429 or status >= 500:
            streak += 1
            delay = min(OAUTH_TELEMETRY_TTL_S * 2 ** (streak - 1), _OAUTH_TELEMETRY_STALE_MAX_S)
            if retry_after and retry_after.isdigit():
                delay = max(delay, float(retry_after))
            _oauth_telemetry_fail[key] = (now + delay, streak)
            log(
                f"oauth-telemetry-backoff path=/{path} status={status} "
                f"streak={streak} delay={delay:.0f}s"
            )
            if status and hit is None:
                # First failure: relay upstream unchanged (Retry-After, budget headers).
                return web.Response(status=status, body=body, headers=hdrs)
            return _oauth_telemetry_unavailable(hit, delay)
        return web.Response(status=status, body=body, headers=hdrs)


def _is_entitlement_refusal_attempt(attempt: _Attempt, bid: str = "") -> bool:
    """True when THIS attempt's throttle is Anthropic's OAuth entitlement gate.

    The gate refuses a subscription bearer whose request does not carry the
    Claude Code identity as its first ``system`` block, and it masks the refusal
    as a bare 429 (see ``_is_oauth_entitlement_refusal``). It is PERMANENT for
    that request shape: retrying, pausing, or shrinking the bearer only converts
    an instant client-side error into a ~60 s stall plus a collapsed cap on an
    account that is still serving 200s (17/08/2026 incident — three
    ``max_tokens=1`` diagnostic probes on healthy ``allowed_warning`` bearers
    drove ``max_concurrent`` to the floor and stalled the fleet).

    Three scopes narrow the pure body/header predicate to the only traffic the
    measurement covers (Codex adversarial review, findings 2 + 3):

    * ``POST /v1/messages`` only — the gate is a Messages-API entitlement, and
      the envelope is generic enough that another proxied provider could emit
      it on some other route.
    * OAuth bearers only — the API-key lane authenticates differently and is not
      subject to this gate, so it must keep the conservative pushback handling.
    * NOT while the bearer's FRESH cached unified state says a window is
      ``rejected``. A hard wall is the one case where refusing to shrink would
      hammer a genuinely constrained account, and it is cheap to give up: in the
      incident all three bearers were ``allowed_warning``, never ``rejected``,
      so the exemption still fires where it matters. ``allowed_warning`` alone
      must NOT veto — the same bearer answered 200 for the same model 3 s later,
      which is precisely why utilization cannot classify this 429.
    """
    return _entitlement_scoped(attempt, bid, attempt.captured)


def _relayed_entitlement_verdict(attempt: _Attempt) -> bool | None:
    """A SIBLING proxy tier's verdict, or ``None`` when no sibling answered.

    Authoritative in BOTH directions, which is the whole point. With
    local→central account routing the two tiers are often talking about
    DIFFERENT accounts: central picks the credential that actually reaches
    Anthropic, while this tier's ``bearer_state`` is keyed to the client's own
    bearer. So, for a response that really came from central:

    * stamp present → central hit the gate; relay its verdict, do not shrink.
    * marker but NO stamp → central already ruled the gate out (it saw the real
      bearer's windows). Re-deriving here against OUR unrelated cache would
      manufacture a false entitlement verdict and skip a shrink the walled
      account needs.
    * otherwise → we talked to the upstream ourselves; re-derive locally.

    The "did a sibling answer" test is ``via``, which THIS process set from
    ``pick_target`` — not a response header. Keying it on ``MARKER_HEADER``
    alone let a raw upstream emit that one header and suppress local gate
    detection entirely, dropping the required spoof from marker+stamp to marker
    (Codex fourth pass). The marker is still required on top, so a non-proxy
    error page returned by central's front door does not count as a verdict.
    """
    if attempt.context.get("via") != "central":
        return None
    response = attempt.response
    if response is None or config.MARKER_HEADER not in response.headers:
        return None
    return response.headers.get(config.ENTITLEMENT_REFUSAL_HEADER, "").strip() == "1"


def _entitlement_scoped(attempt: _Attempt, bid: str, body: bytes | bytearray | None) -> bool:
    """Shared scope gate. ``body`` is the caller's choice of evidence."""
    if attempt.context.get("method") != "POST" or attempt.context.get("path") != MESSAGES_SUBPATH:
        return False
    if bid == API_KEY_BEARER_ID:
        return False
    relayed = _relayed_entitlement_verdict(attempt)
    if relayed is not None:
        return relayed
    if not _is_oauth_entitlement_refusal(attempt.final_status, attempt.meta, body):
        return False
    # Local re-derivation only. A fresh `rejected` window on OUR bearer means a
    # hard wall, the one case where skipping the shrink would hammer a genuinely
    # constrained account. `allowed_warning` must NOT veto: in the 17/08 incident
    # all three bearers were `allowed_warning` and the same bearer answered 200
    # for the same model 3 s later, which is exactly why utilization cannot
    # classify this 429.
    return not _cached_unified_rejected(bid)


def _stamp_entitlement_refusal(attempt: _Attempt, bid: str) -> None:
    """Label a relayed entitlement 429 so the operator learns retrying is futile.

    Keyed on the RESPONSE's own body, not ``attempt.captured``: a locally
    synthesized fast-fail 429 must not inherit the verdict from a previous
    upstream attempt. A prepared (already-streaming) response is skipped — its
    headers went out long ago.
    """
    response = attempt.response
    body = getattr(response, "body", None)
    if response is None or response.prepared or not isinstance(body, (bytes, bytearray)):
        return
    if _entitlement_scoped(attempt, bid, body):
        response.headers[config.ENTITLEMENT_REFUSAL_HEADER] = "1"
    else:
        # An upstream may have set the stamp itself. We did not endorse it, so it
        # must not reach the client wearing this proxy's marker.
        response.headers.pop(config.ENTITLEMENT_REFUSAL_HEADER, None)


def _cached_unified_rejected(bid: str) -> bool:
    """True when the bearer's FRESH cached unified state shows a rejected window.

    Same freshness rule as ``_budget_under_pressure``: a budget wall stops
    producing the header-bearing successes that refresh the cache, so a stale
    sample must not be trusted in either direction.
    """
    if not bid:
        return False
    bstate = bearer_state.get(bid) or {}
    cached = bstate.get("unified")
    cached_at = bstate.get("unified_at")
    if not isinstance(cached, dict) or not isinstance(cached_at, (int, float)):
        return False
    if (time.time() - cached_at) > UNIFIED_CACHE_FRESH_S:
        return False
    return "rejected" in (cached.get("status"), cached.get("status_5h"), cached.get("status_7d"))


def _should_retry_pushback(
    response: web.StreamResponse | web.Response | None,
    attempt: _Attempt,
    pushback_retries: int,
    bid: str = "",
) -> bool:
    """True when an unprepared throttle response is still within the retry budget.

    A relayed queue-wait-timeout 503 is exempt: central's queue is FULL, so a
    pushback retry would only re-park this request against the same saturated
    queue and burn the client's remaining patience — relay it instead so the
    SDK retries on its own clock. An OAuth entitlement refusal is exempt for the
    opposite reason: no amount of waiting can change the request's shape, so the
    retry budget would only be spent proving that.
    """
    return (
        response is not None
        and not response.prepared
        and attempt.final_status in THROTTLE_STATUSES
        and pushback_retries < _pushback_retry_budget(attempt)
        and not _is_queue_timeout_response(response)
        and not _is_entitlement_refusal_attempt(attempt, bid)
        and not _minimax.terminal(attempt.meta)
        and not (attempt.meta or {}).get("minimax-local-refusal")
    )


def _pushback_retry_budget(attempt: _Attempt) -> int:
    """Retries this request may still spend: the generic count, widened for a Z.AI
    concurrency refusal (1302) while its elapsed-time budget lasts (config.py).
    """
    budget = config.RATE_PUSHBACK_RETRIES
    if not _is_zai_concurrency_refusal(attempt.meta):
        return budget
    horizon = config.ZAI_CONCURRENCY_RETRY_BUDGET_S
    if horizon <= 0:
        return budget
    if attempt.pushback_since is not None and time.monotonic() - attempt.pushback_since >= horizon:
        return budget
    return max(budget, config.ZAI_CONCURRENCY_RETRIES)


# ---------------------------------------------------------------------------
# Spec 092 — SSE keepalive-hold primitives
# ---------------------------------------------------------------------------
#
# For a STREAMING POST /v1/messages that hits a TRANSIENT throttle (529,
# central-queue-depth 503, concurrency 429/503), we commit a "200
# text/event-stream" client response immediately and emit SSE ":" keepalive
# comment frames while internally retrying. The SDK parser silently drops
# SSE comment lines (invariant 3), so the client sees a slow response rather
# than an error banner. The hold consumes the same wait-budget as the queue
# bound so local + central can never stack past client patience (invariant 6).


def _is_streaming_body(body: bytes | None) -> bool:
    """True when the POST body declares ``"stream": true``."""
    if not body:
        return False
    try:
        obj = json.loads(body)
    except (ValueError, TypeError):
        return False
    return isinstance(obj, dict) and obj.get("stream") is True


def _truthy_env(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _block_text_len(content: object) -> int | None:
    """Chars in one message ``content`` (string or text-block list), else ``None``.

    ``None`` is the caller's signal to reject the whole shape: a probe whose
    content is not plain text is not the narrow shape this gate answers.
    """
    if isinstance(content, str):
        return len(content)
    if not isinstance(content, list):
        return None
    total = 0
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "text":
            return None
        text = block.get("text")
        if not isinstance(text, str):
            return None
        total += len(text)
    return total


def _message_text_len(messages: object) -> int | None:
    """Total text chars for narrow Claude CLI probe shapes, else ``None``."""
    if not isinstance(messages, list):
        return None
    total = 0
    for message in messages:
        if not isinstance(message, dict):
            return None
        part = _block_text_len(message.get("content"))
        if part is None:
            return None
        total += part
    return total


def _is_empty_probe_messages(messages: object) -> bool:
    """True only for the empty Claude CLI one-token probe message shape."""
    if not isinstance(messages, list) or len(messages) != 1:
        return False
    message = messages[0]
    if not isinstance(message, dict) or message.get("role") != "user":
        return False
    content = message.get("content")
    if content == "":
        return True
    return (
        isinstance(content, list)
        and len(content) == 1
        and isinstance(content[0], dict)
        and content[0].get("type") == "text"
        and content[0].get("text") == ""
    )


_SYNTHETIC_PROBE_PAYLOAD_KEYS = frozenset({"model", "max_tokens", "messages", "stream"})


def _synthetic_probe_shape(payload: object) -> tuple[int, int] | None:
    """``(text_len, message_count)`` when the payload is the exact probe shape.

    Shape checks are only a secondary filter behind the caller's positive
    Claude CLI signal, so SDK/opencode/codex requests that happen to be tiny
    ``max_tokens=1`` calls fail here and are forwarded unchanged. ``None``
    means "not this shape", never "reject the request".
    """
    if not isinstance(payload, dict) or payload.get("stream") is True:
        return None
    if any(key not in _SYNTHETIC_PROBE_PAYLOAD_KEYS for key in payload):
        return None
    if payload.get("tools") or payload.get("tool_choice"):
        return None
    messages = payload.get("messages")
    if not isinstance(messages, list) or len(messages) > 2:
        return None
    text_len = _message_text_len(messages)
    if text_len is None or text_len > 16 or not _is_empty_probe_messages(messages):
        return None
    return text_len, len(messages)


def _synthetic_one_token_probe_response(
    request: web.Request,
    path: str,
    body: bytes | None,
    model_label: str,
    req_max_tokens: int | None,
    req_has_tools: bool,
) -> web.Response | None:
    """Answer Claude CLI startup probes locally during recovery.

    The safe gate is a positive Claude CLI signal first. Shape checks are only
    a secondary filter, so SDK/opencode/codex requests that happen to be tiny
    max_tokens=1 calls are forwarded unchanged.
    """
    if not _truthy_env("THROTTLE_SYNTHETIC_ONE_TOKEN_PROBES"):
        return None
    if not request.headers.get("User-Agent", "").startswith("claude-cli/"):
        return None
    if request.method != "POST" or path != MESSAGES_SUBPATH:
        return None
    if req_max_tokens != 1 or req_has_tools or not body or len(body) > 2048:
        return None
    try:
        payload = json.loads(body)
    except (TypeError, ValueError):
        return None
    shape = _synthetic_probe_shape(payload)
    if shape is None:
        return None
    text_len, message_count = shape

    now_ms = int(time.time() * 1000)
    log(
        f"synthetic-one-token-probe path=/{path} model={model_label} "
        f"bytes={len(body)} messages={message_count} text_len={text_len}"
    )
    return web.json_response(
        {
            "id": f"msg_throttle_probe_{now_ms}",
            "type": "message",
            "role": "assistant",
            "model": model_label,
            "content": [{"type": "text", "text": "."}],
            "stop_reason": "max_tokens",
            "stop_sequence": None,
            "usage": {
                "input_tokens": 0,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
                "output_tokens": 1,
            },
        }
    )


def _is_transient_throttle(
    status: int,
    meta: dict[str, str] | None,
    bid: str,
    response: web.StreamResponse | web.Response | None = None,
    body: bytes | bytearray | None = None,
) -> bool:
    """True when this throttle is TRANSIENT (hold candidate), not BUDGET.

    Transient = 529 upstream-overloaded, a central-queue-timeout 503, or a
    concurrency/rate 429/503 whose unified budget windows are still "allowed"
    with low utilization. Budget = any of: unified status "allowed_warning" /
    "rejected", binding utilization >= UTILIZATION_WARN, a real Retry-After
    (long windows are budget soft-throttles not concurrency blips).

    Preserves existing invariants:
    * 529 never AIMD-shrinks (OVERLOAD_STATUSES) — we DO hold on 529.
    * Central-queue-timeout 503 is exempt from AIMD and pushback-retry —
      we DO hold (give upstream time to drain), but must not AIMD-shrink.
    * Budget-rejected / long Retry-After / non-streaming → NOT held.
    """
    if status not in THROTTLE_STATUSES or _minimax.terminal(meta):
        return False
    # An OAuth entitlement refusal never clears: committing a 200 SSE hold for it
    # would spend the client's whole wait budget and then still have to error,
    # which is strictly worse than relaying the 429 the instant it arrives.
    if _is_oauth_entitlement_refusal(status, meta, body):
        return False
    # Central-queue-depth 503: always transient (central queue is full, will
    # drain) — the hold is exactly the banner-killer for it. Its Retry-After is
    # admission backpressure, not a defined upstream window, so it does NOT shed.
    if _is_queue_timeout_response(response):
        return True
    # A real Retry-After beyond the hold ceiling is a DEFINED back-off window,
    # not a momentary blip — shed it (the SDK retries the whole request later)
    # rather than commit a doomed keepalive hold that would only run to the
    # budget deadline and error out. This now covers 529 too: an overloaded
    # upstream asking for a long window will not clear within the client's
    # budget (Codex panel MAJOR — 529 + long Retry-After was always held).
    retry_after = _parse_retry_after(meta)
    if retry_after > config.MAX_HOLD_RETRY_AFTER_S:
        return False
    # 529 = transient (Anthropic capacity, not our usage) once past the RA gate.
    if status in OVERLOAD_STATUSES:
        return True
    # Remaining: ambiguous 429/503. Use _budget_under_pressure to distinguish
    # concurrency (transient) from budget soft-throttle (hold would be wrong).
    return not _budget_under_pressure(meta, bid)


async def _emit_keepalive_frames(
    response: web.StreamResponse,
    interval_ms: int,
    *,
    on_disconnect: Callable[[], object] | None = None,
    queue_status: dict[str, str | int] | None = None,
) -> None:
    """Emit SSE comment keepalive frames until cancelled.

    Writes ``: keepalive\n\n`` every ``interval_ms`` milliseconds, plus an
    advisory Anthropic-compatible ping when queue status is supplied. The
    Anthropic SDK parser silently drops SSE comment lines (spec 092 invariant 3)
    so the client receives heartbeats that reset its idle timer without seeing
    any message content. Must be cancelled from the outside (via Task.cancel).

    07/07 footgun guard: interval must be < the client's idle timeout (~60 s).
    The caller is responsible for passing a sane interval (MIN 500 ms enforced
    in config). This coroutine trusts the caller-validated value.
    """
    interval_s = max(0.5, interval_ms / 1000.0)
    started = time.monotonic()
    while True:
        await asyncio.sleep(interval_s)
        frame = b": keepalive\n\n"
        if queue_status is not None:
            payload = {
                "type": "ping",
                "throttler_queue": {
                    **queue_status,
                    "elapsed_ms": max(0, int((time.monotonic() - started) * 1000)),
                },
            }
            frame += f"event: ping\ndata: {json.dumps(payload)}\n\n".encode()
        try:
            await response.write(frame)
        except OSError:
            # Production does not automatically cancel disconnected handlers.
            # An unbounded deferral must also cancel its parked queue acquire.
            if on_disconnect is not None:
                on_disconnect()
            return


async def _emit_sse_error_terminal(
    response: web.StreamResponse,
    message: str,
    error_type: str = "throttle_timeout",
) -> None:
    """Write a terminal SSE error event + EOF to an already-prepared response.

    Spec 092 invariant 4: once a 200 SSE response is .prepared, an HTTP error
    status can no longer be sent — the bound-exhausted tail MUST degrade to a
    well-formed SSE error event, never a bare socket close. Callers rely on
    this for the 07/07 falsification: no truncated write.
    """
    import json as _json_mod

    payload = _json_mod.dumps({"type": "error", "error": {"type": error_type, "message": message}})
    try:
        await response.write(f"event: error\ndata: {payload}\n\n".encode())
        await response.write_eof()
    except OSError:
        # Client already gone; write_eof on a dead socket is expected.
        # ConnectionResetError and aiohttp's ClientConnectionResetError are both
        # OSError subclasses — naming them again adds nothing.
        return


async def _capture_throttle_upstream(
    upstream: aiohttp.ClientResponse, meta: dict[str, str]
) -> tuple[int, dict[str, str], bytearray]:
    """Read a non-2xx upstream into the captured form, marker headers included.

    Surfaces the proxy-private queue-timeout marker to the caller so the hold
    can classify a relayed central queue-timeout 503 (no AIMD shrink —
    invariant 7). ``_extract_ratelimit`` does NOT capture this header, so add
    it explicitly — ONLY from the configured central transport plus marker,
    never a raw upstream asserting its own provenance (same as ``_stream_response``).
    """
    from .ratelimit import _extract_zai_ratelimit_from_body

    upstream_body = await upstream.read()
    note_upstream_auth(upstream.status, upstream_body)
    meta.update(
        _extract_zai_ratelimit_from_body(
            upstream_body,
            quota_jitter_s=config.ZAI_QUOTA_RESET_JITTER_S,
        )
    )
    if is_central_response(upstream):
        # A sibling tier answered. Record THAT — an entitlement verdict is
        # authoritative in both directions (present = gate, absent = central
        # already ruled it out), so the hold must be able to tell "no sibling
        # spoke" from "sibling said no" (Codex third pass).
        meta[config.MARKER_HEADER] = "1"
        for header in (
            config.QUEUE_TIMEOUT_HEADER,
            config.ENTITLEMENT_REFUSAL_HEADER,
        ):
            if header in upstream.headers:
                meta[header] = upstream.headers[header]
    captured = bytearray(upstream_body[: 1024 * 1024])
    return upstream.status, meta, captured


async def _pipe_sse_upstream(
    request: web.Request,
    upstream: aiohttp.ClientResponse,
    sse_resp: web.StreamResponse,
    cancel_keepalive: Callable[[], Awaitable[None]] | None,
) -> bytearray:
    """Pipe a 2xx upstream body into the prepared response, capturing ≤ 1 MiB.

    Stops the keepalive emitter BEFORE the first body byte so it can never
    interleave a ``: keepalive`` comment into the real SSE frames.
    """
    notify_success_headers(request, upstream.status)
    if cancel_keepalive is not None:
        await cancel_keepalive()
    captured = bytearray()
    cap_limit = 1024 * 1024
    tail = bytearray()
    _minimax.start_capture(
        request,
        content_type=upstream.headers.get("Content-Type", ""),
    )  # This transport already decodes upstream encoding.
    ledger_on = config.USAGE_LEDGER_MODE != "off"
    stream_error = True
    try:
        async for chunk in upstream.content.iter_any():
            if not chunk:
                break
            capture_response_chunk(request, captured, chunk, cap_limit)
            if ledger_on:
                tail.extend(chunk[-65536:])
                del tail[: max(0, len(tail) - 65536)]
            await sse_resp.write(chunk)
        if not _minimax.enabled():
            await sse_resp.write_eof()
        stream_error = False
    finally:
        if ledger_on:
            usage_ledger.save_capture(request, upstream, captured, tail, stream_error)
    return captured


async def _forward_once_into_sse(
    request: web.Request,
    headers: dict,
    body: bytes | None,
    url: str,
    client_timeout: aiohttp.ClientTimeout,
    sse_resp: web.StreamResponse,
    cancel_keepalive: Callable[[], Awaitable[None]] | None = None,
) -> tuple[int, dict[str, str] | None, bytearray | None, Exception | None]:
    """Forward one attempt; on a 2xx, pipe upstream chunks into ``sse_resp``.

    Unlike ``_try_forward`` / ``_stream_response``, this does NOT call
    ``response.prepare(request)`` because ``sse_resp`` is already prepared.
    Returns ``(status, meta, captured, exc)``; ``exc`` non-None means upstream
    network error (not a throttle status — those return normally with their
    status codes). Client-side disconnects raise ``_CLIENT_DISCONNECT_EXC``
    for the caller to handle.

    ``cancel_keepalive`` MUST be awaited the instant a 2xx is confirmed and
    BEFORE the first body chunk is written — otherwise the keepalive emitter and
    the real upstream body race on ``sse_resp.write()`` and a ``: keepalive``
    comment lands mid-frame, corrupting any generation that streams past one
    keepalive interval (the common case for long Opus responses). Cancelling
    here (not in the caller after the pipe) is the ONLY safe ordering because
    only this function knows, per attempt, whether the status is 2xx (pipe →
    cancel first) or a throttle (return → keep the emitter running for the next
    retry).
    """
    from .pacing import _pace_dispatch
    from .prospective_calibration import calibration_attempt
    from .prospective_refusal import strip_incoming_provenance
    from .prospective_runtime import get_runtime, get_selected_dispatch
    from .ratelimit import _extract_ratelimit

    # Trust boundary: a client-minted provenance stamp is never forwarded —
    # but only when the prospective runtime actually engages the boundary.
    # Default-off must keep byte parity (no header rewriting at all).
    runtime = get_runtime(request)
    if runtime.mode != "off":
        headers = strip_incoming_provenance(headers)
    # The hold builds its OWN request, so it needs the same per-attempt body
    # reconciliation as the direct transport. Streaming is a pane's common case:
    # without this a metered attempt carried the OAuth identity block and
    # answered 400 credit-balance (measured 09/11/2026, stream=true).
    body, headers = reconcile_attempt_body(request, body, headers)
    selected = get_selected_dispatch(request)
    connector = aiohttp.TCPConnector(ssl=True)
    # The hold already committed plaintext SSE headers (and possibly pings).
    # Decode here: compressed bytes cannot be spliced into that open stream.
    async with aiohttp.ClientSession(
        timeout=client_timeout, connector=connector, auto_decompress=True
    ) as session:
        await _pace_dispatch()
        # Post-pacer reservation over the exact final bytes; the synchronous
        # handoff immediately precedes transport with no intervening await.
        # A LocalProspectiveRefusal from reserve entry or handoff propagates
        # OUT of this seam (outside the transport try, so it can never be
        # misread as a network error) and is classified by the caller before
        # any provider retry/AIMD handling.
        from .credit_egress import owned_reservation

        owned = owned_reservation(
            runtime,
            selected,
            method=request.method,
            url=url,
            headers=headers,
            body=body,
        )
        context = runtime.reserve(selected, body) if owned is None else owned
        async with context as permit:
            with calibration_attempt(permit) as calibration:
                refusal = _minimax.dispatch_refusal(request, headers)
                if refusal is not None:
                    return (
                        refusal.status,
                        _minimax.local_meta(refusal),
                        bytearray(refusal.body),
                        None,
                    )
                permit.handoff()
                try:
                    reserve_observer.observe(request, headers)
                    usage_ledger.note_physical_attempt(request)
                    async with session.request(
                        request.method, url, headers=headers, data=body, allow_redirects=False
                    ) as upstream:
                        usage_ledger.note_response(request, upstream)
                        meta = _extract_ratelimit(upstream.headers)
                        # Throttle / error status: capture, without inventing completion.
                        minimax_json = (
                            _minimax.enabled() and upstream.content_type == "application/json"
                        )
                        if (
                            upstream.status in config.THROTTLE_STATUSES
                            or upstream.status >= 400
                            or minimax_json
                        ):
                            status, meta, captured = await _capture_throttle_upstream(
                                upstream, meta
                            )
                            status, provider_meta = await _minimax.observe_response(
                                request, headers, status, upstream.headers, captured
                            )
                            meta.update(provider_meta)
                            if minimax_json and 200 <= status < 300:
                                # Preserve a legitimate non-stream JSON body, but never
                                # pipe a JSON error into an already-open SSE stream.
                                if cancel_keepalive is not None:
                                    await cancel_keepalive()
                                notify_success_headers(request, status)
                                await sse_resp.write(await upstream.read())
                                await sse_resp.write_eof()
                            calibration.response(captured, status, upstream.headers, request.path)
                            return status, meta, captured, None
                        # The pipe still cancels keepalive BEFORE the first body byte.
                        captured = await _pipe_sse_upstream(
                            request, upstream, sse_resp, cancel_keepalive
                        )
                        record_credit = getattr(permit, "record_credit_response", None)
                        if record_credit is not None:
                            await record_credit(upstream, captured, None)
                        status, provider_meta = await _minimax.observe_response(
                            request,
                            headers,
                            upstream.status,
                            upstream.headers,
                            _minimax.captured_body(request, captured),
                        )
                        meta.update(provider_meta)
                        if status != upstream.status:
                            meta["minimax-stream-ended"] = "true"
                        notify_success_headers(request, status)
                        if _minimax.enabled():
                            await sse_resp.write_eof()
                        calibration.response(
                            captured, upstream.status, upstream.headers, request.path
                        )
                        return status, meta, captured, None
                except (TimeoutError, aiohttp.ClientError) as exc:
                    calibration.transport_error()
                    if isinstance(exc, aiohttp.ClientConnectionResetError):
                        # Client disconnect retains its original exception and policy.
                        raise
                    return -1, None, None, exc


async def _keepalive_hold_and_retry(
    request: web.Request,
    headers: dict,
    body: bytes | None,
    path: str,
    via: str,
    url: str,
    client_timeout: aiohttp.ClientTimeout,
    attempt: _Attempt,
    bid: str,
    limiter: FairBearerLimiter,
    wait_deadline: float | None,
    first_status: int,
) -> web.StreamResponse:
    """Keepalive-hold path for TRANSIENT streaming throttle (spec 092 T002).

    Prepares a 200 text/event-stream client response immediately, starts the
    keepalive emitter, and internally retries until upstream returns 200 (then
    pipes the real body through the open response) or the wait-budget exhausts
    (then emits a terminal SSE error event — invariant 4, no socket close).

    OWNS the response lifetime: prepares, drains, and writes EOF before
    returning. The caller must return the resulting response without writing.

    Design note on the two-response problem: ``_stream_response`` always calls
    ``response.prepare(request)``. Since ``sse_resp`` is already prepared here,
    we cannot use ``_try_forward`` / ``_forward_once`` for the success retry
    path — they would try to prepare a second response on the same request and
    raise. ``_forward_once_into_sse`` pipes chunks directly into ``sse_resp``
    bypassing the prepare step.

    The retry loop is a controller only. One iteration is
    ``_keepalive_one_attempt`` (stamp headers, forward, interpret); each way the
    hold can end is its own named terminal — ``_keepalive_exhausted_terminal``,
    ``_keepalive_reclassified_terminal``, ``_keepalive_internal_error_terminal``
    — because every one of them must emit a well-formed SSE close rather than
    let the socket drop.
    """
    sse_resp = web.StreamResponse(
        status=200,
        headers={"content-type": "text/event-stream", "cache-control": "no-cache"},
    )
    await sse_resp.prepare(request)

    interval_ms = config.KEEPALIVE_INTERVAL_MS
    log(
        f"keepalive-hold bid={bid} status={first_status} path=/{path} "
        f"interval_ms={interval_ms} deadline={wait_deadline!r}"
    )

    keepalive_task = asyncio.create_task(_emit_keepalive_frames(sse_resp, interval_ms))
    _background_tasks.add(keepalive_task)
    keepalive_task.add_done_callback(_background_tasks.discard)
    # Bound once, so every exit path cancels this exact emitter task.
    await_keepalive_cancel = partial(_keepalive_cancel_emitter, keepalive_task, bid)

    # Counted from HERE, not from function entry: everything above (prepare,
    # emitter spawn) can still raise, and a raise before the try never reaches
    # the finally that decrements. Health reads this to answer "is the proxy
    # holding streams open right now" — the one hold signal a scrape cannot get
    # from the terminal-only holds_total counter (spec 092 T003).
    state["keepalive_holds_active"] = int(state["keepalive_holds_active"]) + 1
    try:
        await _keepalive_apply_origin_aimd(bid, limiter, attempt)
        while True:
            if wait_deadline is not None and time.time() >= wait_deadline:
                return await _keepalive_exhausted_terminal(
                    sse_resp=sse_resp,
                    attempt=attempt,
                    bid=bid,
                    path=path,
                    cancel_keepalive=await_keepalive_cancel,
                )

            # Honor any outstanding Retry-After, but never past the deadline.
            await _keepalive_wait_out_retry_after(limiter, wait_deadline)

            terminal = await _keepalive_one_attempt(
                request=request,
                headers=headers,
                body=body,
                url=url,
                client_timeout=client_timeout,
                via=via,
                wait_deadline=wait_deadline,
                sse_resp=sse_resp,
                attempt=attempt,
                bid=bid,
                path=path,
                limiter=limiter,
                cancel_keepalive=await_keepalive_cancel,
            )
            if terminal is not None:
                return terminal

    except asyncio.CancelledError:
        # Client/loop cancellation — stop the emitter and propagate.
        await await_keepalive_cancel()
        raise
    except Exception as hold_err:
        return await _keepalive_internal_error_terminal(
            sse_resp=sse_resp,
            attempt=attempt,
            bid=bid,
            hold_err=hold_err,
            cancel_keepalive=await_keepalive_cancel,
        )
    finally:
        _keepalive_release_hold_slot(keepalive_task)


async def _keepalive_cancel_emitter(keepalive_task: asyncio.Task, bid: str) -> None:
    """Cancel the keepalive emitter and absorb our own cancellation.

    Partial-applied to ``(keepalive_task, bid)`` so every exit path of a hold
    cancels the exact emitter task it spawned.
    """
    keepalive_task.cancel()
    try:
        await keepalive_task
    except asyncio.CancelledError:
        # OUR cancel() above — expected, and deliberately swallowed: this
        # runs first in the cleanup path, so re-raising would skip the
        # terminal-SSE emit and leave the client a truncated 200.
        # An OUTER cancellation (client gone, server shutting down) is a
        # different event and must still unwind; the task is only
        # cancelled() once the cancellation we requested has landed.
        if not keepalive_task.cancelled():
            raise
    except Exception as ka_err:
        # The emitter died with a real error, not just our cancel. Record it,
        # but NEVER let it propagate out of cleanup: this runs first in the
        # broad exception handler of the hold, so a re-raise here would skip the
        # terminal-SSE emit and leave the client a truncated 200 (Codex
        # round-3 MAJOR — the same post-prepare footgun, one level down).
        log(f"keepalive-emitter-error bid={bid}: {ka_err!r}")


async def _keepalive_apply_origin_aimd(
    bid: str, limiter: FairBearerLimiter, attempt: _Attempt
) -> None:
    """Apply the triggering throttle's AIMD once, and take ownership of it.

    The throttle that triggered the hold is a real throttle event: apply its AIMD
    once (canonical _aimd_feedback — 529 + a marked queue-timeout never shrink; a
    budget/Retry-After 429 shrinks, a concurrency 429 only paces via
    CONCURRENCY_COOLDOWN_S), then take ownership so _finalize skips its own
    _aimd_feedback (no double-apply on the terminal). Guarded so a metrics error
    cannot kill the hold, and called INSIDE the caller's outer try so ANY raise
    still hits the terminal-SSE + task-cancel safety there — never a leaked
    emitter or truncated 200 (Codex round-2 MAJOR).
    """
    attempt.aimd_owned = True
    try:
        await _aimd_feedback(bid, limiter, attempt)
    except Exception as origin_aimd_err:
        log(f"keepalive-hold origin-aimd-error bid={bid}: {origin_aimd_err!r}")


async def _keepalive_exhausted_terminal(
    *,
    sse_resp: web.StreamResponse,
    attempt: _Attempt,
    bid: str,
    path: str,
    cancel_keepalive: Callable[[], Awaitable[None]],
) -> web.StreamResponse:
    """The wait-budget ran out: emit the error SSE event, never a bare close.

    Budget exhausted — spec 092 invariant 4: emit error SSE, not a bare socket
    close. The 07/07 falsification test checks this.
    """
    await cancel_keepalive()
    M_KEEPALIVE_HOLDS.labels(outcome="errored").inc()
    log(f"keepalive-hold-exhausted bid={bid} path=/{path}")
    await _emit_sse_error_terminal(
        sse_resp,
        "proxy keepalive hold exhausted; upstream capacity unavailable within budget",
    )
    attempt.final_status = 503
    attempt.response = sse_resp
    return sse_resp


async def _keepalive_internal_error_terminal(
    *,
    sse_resp: web.StreamResponse,
    attempt: _Attempt,
    bid: str,
    hold_err: Exception,
    cancel_keepalive: Callable[[], Awaitable[None]],
) -> web.StreamResponse:
    """Unexpected failure mid-hold: stop the emitter, then close the SSE cleanly.

    We already prepared a 200 SSE, so an HTTP error can no longer be returned.
    Stop the emitter FIRST (never race the terminal write), then emit a
    well-formed terminal SSE error + clean EOF so the client gets a clean close,
    never a truncated write / phantom 401 (07/07; Codex round-2 MAJOR).
    """
    await cancel_keepalive()
    log(f"keepalive-hold internal-error bid={bid}: {hold_err!r}")
    try:
        await _emit_sse_error_terminal(sse_resp, "proxy keepalive hold internal error")
    except Exception as term_err:
        # The client transport is already gone — the terminal write is best
        # effort; record why it failed rather than swallow it silently.
        log(f"keepalive-hold terminal-emit-failed bid={bid}: {term_err!r}")
    M_KEEPALIVE_HOLDS.labels(outcome="errored").inc()
    attempt.final_status = 503
    attempt.response = sse_resp
    return sse_resp


def _keepalive_release_hold_slot(keepalive_task: asyncio.Task) -> None:
    """Release the hold slot and guarantee the emitter cannot outlive the call.

    The floor is not covering a double-decrement (increment and decrement pair
    exactly, one statement each, neither behind an await). It covers the counter
    being zeroed underneath an open hold — which no production path does, but the
    per-test ``state.update({...})`` resetters do — where a bare decrement would
    leave a negative that sticks forever. The cancel is belt-and-suspenders: the
    emitter must NEVER outlive this call (leaked task / SSE dribble to a dead
    client). Every normal exit already awaited its cancel; this covers any path
    that did not.
    """
    state["keepalive_holds_active"] = max(0, int(state["keepalive_holds_active"]) - 1)
    if not keepalive_task.done():
        keepalive_task.cancel()


async def _keepalive_one_attempt(
    *,
    request: web.Request,
    headers: dict,
    body: bytes | None,
    url: str,
    client_timeout: aiohttp.ClientTimeout,
    via: str,
    wait_deadline: float | None,
    sse_resp: web.StreamResponse,
    attempt: _Attempt,
    bid: str,
    path: str,
    limiter: FairBearerLimiter,
    cancel_keepalive: Callable[[], Awaitable[None]],
) -> web.StreamResponse | None:
    """One retry attempt inside the hold; ``None`` means loop for another one.

    Stamps the central-bound wait budget, forwards, and hands the result to
    ``_keepalive_attempt_verdict``. A client disconnect ends the hold with 499; a
    network error is logged and retried after a brief pause.
    """
    if not _meter_binding_allows(bid):
        # HTTP200 is already committed: stop our emitter, send one terminal
        # SSE error and EOF; never prepare a second HTTP response or retry.
        await cancel_keepalive()
        await _emit_sse_error_terminal(
            sse_resp, "local policy: seat quota meter exhausted or unreadable"
        )
        M_KEEPALIVE_HOLDS.labels(outcome="errored").inc()
        attempt.final_status = 503
        attempt.response = sse_resp
        attempt.meta = None
        attempt.captured = None
        return sse_resp
    # Stamp the remaining budget on central-bound requests.
    send_headers: dict = dict(headers)
    if via == "central" and wait_deadline is not None:
        remaining_ms = max(0, int((wait_deadline - time.time()) * 1000))
        send_headers[config.WAIT_BUDGET_HEADER] = str(remaining_ms)

    from .prospective_refusal import ERROR_TYPE as PROSPECTIVE_ERROR_TYPE
    from .prospective_runtime import LocalProspectiveRefusal

    try:
        status, meta, captured, exc = await _forward_once_into_sse(
            request,
            send_headers,
            body,
            url,
            client_timeout,
            sse_resp,
            cancel_keepalive=cancel_keepalive,
        )
    except _CLIENT_DISCONNECT_EXC:
        # Client disconnected during our retry.
        await cancel_keepalive()
        attempt.final_status = 499
        attempt.response = sse_resp
        return sse_resp
    except LocalProspectiveRefusal as refused:
        # LOCAL policy, not provider pushback. The 200 is already committed:
        # stop the keeper FIRST, then exactly one existing terminal error.
        # Never a second response, never retry/AIMD shrink/hold/spill, never
        # upstream usage manufactured. Explicit internal provenance below
        # guarantees ALL later finalization/retry/hold feedback is skipped,
        # not just this immediate branch. The only branch where a local
        # prospective exception skips provider feedback.
        await cancel_keepalive()
        await _emit_sse_error_terminal(sse_resp, refused.refusal.message, PROSPECTIVE_ERROR_TYPE)
        M_KEEPALIVE_HOLDS.labels(outcome="errored").inc()
        attempt.local_prospective_refused = True
        attempt.aimd_owned = True
        attempt.final_status = 503
        attempt.response = sse_resp
        attempt.meta = None
        attempt.captured = None
        return sse_resp

    if exc is not None:
        # Network-level error; retry after a brief pause.
        log(f"keepalive-hold net-error bid={bid}: {exc!r}")
        await asyncio.sleep(0.5)
        return None

    terminal = await _keepalive_attempt_verdict(
        sse_resp=sse_resp,
        attempt=attempt,
        bid=bid,
        path=path,
        status=status,
        meta=meta,
        captured=captured,
        limiter=limiter,
        cancel_keepalive=cancel_keepalive,
    )
    if terminal is not None:
        _publish_completed_inference(request, terminal, status, captured)
    return terminal


async def _keepalive_wait_out_retry_after(
    limiter: FairBearerLimiter, wait_deadline: float | None
) -> None:
    """Sleep out an outstanding Retry-After, never past the client's wait budget.

    Honor any outstanding Retry-After, but NEVER sleep past the end-to-end
    deadline: the hold must not hold the fair slot past the client's wait-budget
    (invariant 6 — Codex + Opus panel MAJOR). Keepalives keep flowing during this
    sleep; the caller re-checks the deadline on the next loop iteration and exits
    with a clean SSE error if it is reached.
    """
    ra_remaining = limiter.retry_after_remaining()
    if ra_remaining > 0:
        budget_left = (wait_deadline - time.time()) if wait_deadline is not None else ra_remaining
        await asyncio.sleep(max(0.0, min(ra_remaining, budget_left)))


def _keepalive_retry_headers(meta: dict[str, str] | None) -> dict:
    """The upstream headers the transient re-check reads from one attempt.

    Copy the VALUE, not a normalized "1": the entitlement verdict is read as
    ``== "1"``, so flattening some other value into "1" would turn a sibling's
    non-verdict into a positive one (Codex fourth pass).
    """
    retry_resp_headers: dict = {}
    for header in (
        config.QUEUE_TIMEOUT_HEADER,
        config.MARKER_HEADER,
        config.ENTITLEMENT_REFUSAL_HEADER,
    ):
        if meta and header in meta:
            retry_resp_headers[header] = meta[header]
    return retry_resp_headers


async def _keepalive_reclassified_terminal(
    *,
    sse_resp: web.StreamResponse,
    attempt: _Attempt,
    bid: str,
    path: str,
    status: int,
    limiter: FairBearerLimiter,
    cancel_keepalive: Callable[[], Awaitable[None]],
) -> web.StreamResponse:
    """Terminal SSE for a retry that is no longer a transient throttle.

    Reclassified mid-hold. Two causes, and the client must be able to tell them
    apart: the windows tightened into BUDGET, or the retry hit the OAuth
    entitlement gate. The response is already prepared, so
    ``_stamp_entitlement_refusal`` can no longer add a header (Codex second pass,
    finding 6) — the SSE error text is the only channel left, so it must name the
    real cause instead of blaming a budget that is not exhausted.
    """
    await cancel_keepalive()
    M_KEEPALIVE_HOLDS.labels(outcome="errored").inc()
    if (attempt.meta or {}).get("minimax-error-code"):
        code = attempt.meta["minimax-error-code"]
        await _emit_sse_error_terminal(
            sse_resp, f"MiniMax Token Plan refusal ({code})", "rate_limit_error"
        )
        attempt.final_status = status
        attempt.response = sse_resp
        return sse_resp
    if _entitlement_scoped(attempt, bid, attempt.captured):
        log(f"keepalive-hold-entitlement-refusal bid={bid} path=/{path}")
        await _emit_sse_error_terminal(
            sse_resp,
            "proxy keepalive hold stopped: upstream refused this request's "
            "shape (a subscription bearer requires the Claude Code system "
            "prompt as its first system block) — retrying will not help",
        )
        attempt.final_status = status
        attempt.response = sse_resp
        return sse_resp
    if status not in config.THROTTLE_STATUSES:
        # A committed hold cannot relay HTTP401, but must preserve the fatal
        # provider envelope rather than invent a retryable quota timeout.
        error_type, message = "api_error", f"upstream returned HTTP {status}"
        if attempt.captured:
            try:
                error_type, message = _error_envelope_fields(attempt.captured)
            except (ValueError, TypeError) as exc:
                log(f"hold-error-invalid status={status} error={type(exc).__name__}")
        log(f"keepalive-hold-upstream-fatal bid={bid} status={status}")
        await _emit_sse_error_terminal(sse_resp, message, error_type)
        attempt.final_status = status
        attempt.response = sse_resp
        return sse_resp
    # The hold OWNS AIMD (`aimd_owned`), so `_finalize` will skip its
    # own call — and this terminal branch never made one, letting a
    # genuine budget 429 that arrived mid-hold escape the shrink
    # entirely (Codex fifth pass). `_aimd_feedback` still encodes
    # every per-status invariant itself: a 529 counts overload without
    # shrinking, and `retry_fake` carries the anti-spoof-gated
    # queue-timeout marker so a relayed central timeout early-returns.
    await _aimd_feedback(bid, limiter, attempt)
    log(f"keepalive-hold-budget-reclassified bid={bid} path=/{path}")
    await _emit_sse_error_terminal(
        sse_resp,
        "proxy keepalive hold stopped: upstream budget exhausted",
    )
    attempt.final_status = status
    attempt.response = sse_resp
    return sse_resp


async def _keepalive_attempt_verdict(
    *,
    sse_resp: web.StreamResponse,
    attempt: _Attempt,
    bid: str,
    path: str,
    status: int,
    meta: dict[str, str] | None,
    captured: bytearray | None,
    limiter: FairBearerLimiter,
    cancel_keepalive: Callable[[], Awaitable[None]],
) -> web.StreamResponse | None:
    """Read one forwarded attempt inside the hold; ``None`` means retry again.

    Returns the response the hold must return when the attempt ends it — the
    success path, or the reclassified terminal — and ``None`` when the only
    remaining move is another attempt.
    """
    # Update attempt with the latest meta/captured.
    if meta is not None:
        attempt.meta = meta
    if captured is not None:
        attempt.captured = captured

    if meta and meta.get("minimax-stream-ended"):
        await cancel_keepalive()
        M_KEEPALIVE_HOLDS.labels(outcome="errored").inc()
        attempt.final_status = status
        attempt.response = sse_resp
        return sse_resp  # The upstream terminal error and EOF are already on the wire.
    if 200 <= status < 300:
        # _forward_once_into_sse already piped the body and called
        # write_eof. The hold succeeded.
        await cancel_keepalive()
        M_KEEPALIVE_HOLDS.labels(outcome="streamed").inc()
        log(f"keepalive-hold-streamed bid={bid} status={status}")
        attempt.final_status = status
        attempt.response = sse_resp
        return sse_resp

    # Build a minimal response object so _is_queue_timeout_response
    # can inspect the headers from the new attempt.
    retry_fake = web.Response(status=status, headers=_keepalive_retry_headers(meta))
    attempt.final_status = status
    attempt.response = retry_fake

    if _is_transient_throttle(status, meta, bid, retry_fake, attempt.captured):
        # Still transient: the canonical _aimd_feedback already does the
        # right thing per status (529 + a marked central queue-timeout
        # never shrink — invariants 7, 9; a budget/Retry-After 429 shrinks,
        # a concurrency 429 holds the cap + paces via CONCURRENCY_COOLDOWN_S).
        # attempt already reflects this retry's status/meta/response, and
        # retry_fake carries the anti-spoof-gated queue-timeout marker.
        await _aimd_feedback(bid, limiter, attempt)
        return None
    return await _keepalive_reclassified_terminal(
        sse_resp=sse_resp,
        attempt=attempt,
        bid=bid,
        path=path,
        status=status,
        limiter=limiter,
        cancel_keepalive=cancel_keepalive,
    )


class _RetryAfterArmed(Exception):
    """A pushback handed the request back to the routing gate for failover.

    Raised instead of returning the fast-fail (long Retry-After) or waiting the
    pause out on the same bearer (generic pushback) so the dispatch loop can
    hand the slot back and re-enter the routing gate, which reroutes onto a
    healthy bearer and only fast-fails when none is better.

    Why this matters: the request that discovers a still-capped account IS a
    real user request. ``try_begin_retry_probe`` volunteers the first caller
    after a window expires as the recovery probe, so returning the 429 straight
    from here destroyed that caller's whole turn (31/07/2026: 9- and 12-minute
    turns killed) while a healthy sibling account sat idle serving other tabs.
    Pre-dispatch already reroutes in this situation; pushback did not.
    """

    def __init__(self, remaining: float) -> None:
        super().__init__(remaining)
        self.remaining = remaining


async def _forward_with_retry(
    request: web.Request,
    headers: Mapping[str, str],
    body: bytes | None,
    path: str,
    via: str,
    url: str,
    client_timeout: aiohttp.ClientTimeout,
    attempt: _Attempt,
    bid: str,
    limiter: FairBearerLimiter,
    wait_deadline: float | None = None,
    on_success_headers: Callable[[], None] | None = None,
) -> web.StreamResponse | web.Response:
    """Forward once, then retry direct on upstream error. Behavior-identical to
    the original inline chain: a central failure marks central DOWN and retries
    direct; a direct failure retries direct once; client disconnects yield 499.

    ``wait_deadline`` (epoch seconds) is the end of this request's queue-wait
    budget, stamped per central attempt by ``_central_attempt_headers``.

    The two decisions that used to be inline predicates are named for what they
    answer: ``_keepalive_hold_engages`` (does this throttle earn the SSE hold?)
    and the pushback pair ``_should_retry_pushback`` /
    ``_pushback_retry_step`` (is this pushback retryable, and what does the retry
    do when it is?).
    """
    if on_success_headers is not None:
        set_success_headers_callback(request, on_success_headers)
    pushback_retries = 0
    while True:
        send_headers = _central_attempt_headers(headers, via, wait_deadline)
        response, retryable = await _forward_or_recover(
            request=request,
            send_headers=send_headers,
            body=body,
            url=url,
            client_timeout=client_timeout,
            attempt=attempt,
            via=via,
            path=path,
            headers=headers,
            bid=bid,
        )
        if not retryable:
            return response
        # Spec 092 keepalive-hold FIRST — BEFORE the legacy pushback-retry. See
        # `_keepalive_hold_engages` for why the order is load-bearing.
        if _keepalive_hold_engages(request, body, path, response, attempt, bid, wait_deadline):
            return await _keepalive_hold_and_retry(
                request,
                dict(headers),
                body,
                path,
                via,
                url,
                client_timeout,
                attempt,
                bid,
                limiter,
                wait_deadline,
                attempt.final_status,
            )
        if _pushback_retry_engages(response, attempt, pushback_retries, bid, path):
            pushback_retries += 1
            fast_fail = await _pushback_retry_step(bid, limiter, path, attempt, pushback_retries)
            if fast_fail is not None:
                return fast_fail
            continue
        return response


async def _forward_or_recover(
    *,
    request: web.Request,
    send_headers: Mapping[str, str],
    body: bytes | None,
    url: str,
    client_timeout: aiohttp.ClientTimeout,
    attempt: _Attempt,
    via: str,
    path: str,
    headers: Mapping[str, str],
    bid: str,
) -> tuple[web.StreamResponse | web.Response | None, bool]:
    """Run one ``_try_forward``; ``(response, retryable)``.

    ``retryable`` False means this attempt already decided the request — a client
    disconnect (499), a mid-stream failure whose response is committed, a client
    that gave up, or a completed direct retry — so the caller returns
    ``response`` verbatim. True means the throttle still has to be classified:
    keepalive hold, pushback retry, or plain relay.
    """
    try:
        response, exc = await _try_forward(
            request,
            send_headers,
            body,
            url,
            client_timeout,
            attempt,
            retryable_statuses={500, 502, 504} if via == "central" else None,
        )
    except _CLIENT_DISCONNECT_EXC as cexc:
        return _record_disconnect(path, "first", cexc, attempt), False
    if exc is None:
        return response, not (attempt.local_meter_refused or attempt.local_prospective_refused)
    return (
        await _forward_recover_from_error(
            request, headers, body, path, via, url, client_timeout, response, exc, attempt, bid
        ),
        False,
    )


def _pushback_retry_engages(
    response: web.StreamResponse | web.Response | None,
    attempt: _Attempt,
    pushback_retries: int,
    bid: str,
    path: str,
) -> bool:
    """Is this throttle a retryable pushback on a path that wants the retry?

    OAuth telemetry 429s (usage/profile) are the endpoint's own rate limit, not
    message-quota pushback — relaying them through shrink / fast-fail / retry_after
    collapsed a healthy message bearer on every dashboard poll (13/07 incident:
    hourly aimd-shrink path=/api/oauth/usage parked the workhorse ~58 min). The
    poller backs off its own Retry-After (PR #101), so just relay the upstream 429
    unchanged.
    """
    return _should_retry_pushback(response, attempt, pushback_retries, bid) and not (
        _is_oauth_telemetry_path(path)
    )


def _central_attempt_headers(
    headers: Mapping[str, str], via: str, wait_deadline: float | None
) -> Mapping[str, str]:
    """Stamp the queue-wait budget REMAINING at send time onto central attempts.

    Stamped per attempt, not once before the loop: stamping once let a
    pushback-retry sleep here and then re-grant central the original full window,
    reopening the >60 s silence (Codex round-2 BLOCKER on PR #83). Direct sends
    to the raw upstream never carry the proxy-private header — the unstamped
    ``headers`` mapping is returned as-is, not copied.
    """
    if via != "central" or wait_deadline is None:
        return headers
    send_headers = dict(headers)
    send_headers[config.WAIT_BUDGET_HEADER] = str(max(0, int((wait_deadline - time.time()) * 1000)))
    return send_headers


async def _forward_recover_from_error(
    request: web.Request,
    headers: Mapping[str, str],
    body: bytes | None,
    path: str,
    via: str,
    url: str,
    client_timeout: aiohttp.ClientTimeout,
    response: web.StreamResponse | web.Response | None,
    exc: Exception,
    attempt: _Attempt,
    bid: str,
) -> web.StreamResponse | web.Response:
    """Decide what an upstream error means: committed response, gone client, retry.

    Three outcomes, in this order, because the first two cannot be retried:

    - #130 deferred follow-up (a): the upstream stalled/errored AFTER the 200 +
      body were already streamed to this client. The response is committed +
      write_eof'd — return it as-is; retrying would re-prepare a second response
      on the committed connection → the client sees InvalidHTTPResponse (the
      recurring :8766 z.ai failure).
    - #130 deferred follow-up (b): client already gave up before the retry (long
      stall → SocketTimeoutError → disconnect). Don't write into the closing
      transport — account + stop; the client retries.
    - otherwise: hand the request to ``_retry_direct_once``.
    """
    if isinstance(exc, StreamCommittedError) and response is not None:
        log(f"upstream-mid-stream path=/{path}: {exc.__cause__!r} → response committed, no retry")
        return response
    if _request_disconnected(request):
        return _record_disconnect(path, "before-upstream-retry", exc, attempt)
    return await _retry_direct_once(
        request, headers, body, path, via, url, client_timeout, exc, attempt, bid
    )


def _keepalive_hold_engages(
    request: web.Request,
    body: bytes | None,
    path: str,
    response: web.StreamResponse | web.Response | None,
    attempt: _Attempt,
    bid: str,
    wait_deadline: float | None,
) -> bool:
    """Should this throttle engage the keepalive hold instead of the pushback path?

    Spec 092 keepalive-hold runs FIRST — BEFORE the legacy pushback-retry. With
    the default RATE_PUSHBACK_RETRIES=1 the pushback branch's silent
    `wait_retry_after` would otherwise run on the FIRST transient throttle,
    leaving the client in silence with no SSE committed and no keepalive — the
    exact 07/07 truncated-write class this feature exists to prevent (Codex panel
    BLOCKER). For an eligible streaming + transient throttle, engage the hold
    now; it owns its own retries WITH keepalives and its own AIMD. Non-streaming
    / budget / no-wait-budget throttles fall through to the unchanged pushback
    path.

    The five conditions, in the order they are cheapest to falsify:
      1. KEEPALIVE_HOLD enabled
      2. response is an unprepared throttle (can still upgrade to 200 SSE)
      3. streaming POST /v1/messages (stream:true)
      4. a wait-budget exists and is not yet spent
      5. the throttle is TRANSIENT not budget (checked LAST — most costly)
    """
    return (
        config.KEEPALIVE_HOLD
        and response is not None
        and not response.prepared
        and attempt.final_status in THROTTLE_STATUSES
        and request.method == "POST"
        and path == MESSAGES_SUBPATH
        and _is_streaming_body(body)
        and wait_deadline is not None
        and time.time() < wait_deadline
        and _is_transient_throttle(
            attempt.final_status, attempt.meta, bid, response, attempt.captured
        )
    )


async def _pushback_retry_step(
    bid: str,
    limiter: FairBearerLimiter,
    path: str,
    attempt: _Attempt,
    pushback_retries: int,
) -> web.Response | None:
    """One retryable-pushback step; the fast-fail response, or None to re-enter.

    Logs the retry, and either returns the armed-Retry-After fast fail for the
    caller to relay, latches the window and raises ``_RetryAfterArmed`` to hand
    the request back to the routing gate, or applies AIMD + waits out the pause —
    none of which the caller can decide for it.
    """
    retry_after = _parse_retry_after(attempt.meta)
    pause, synthetic_pause = _pushback_pause(attempt.meta, bid)
    if attempt.pushback_since is None:
        attempt.pushback_since = time.monotonic()
    log(
        f"rate-pushback-retry bid={bid} status={attempt.final_status} "
        f"retry={pushback_retries}/{_pushback_retry_budget(attempt)} "
        f"pause={pause} retry_after={retry_after} synthetic_pause={synthetic_pause}"
    )
    if (
        fast_fail := _retry_after_fast_fail_response(bid, path, pause, source="pushback")
    ) is not None:
        if not _account_routing_enabled():
            # Single-active-account mode: there is no sibling bearer to
            # reroute onto, and the 401 credential nudge is itself the
            # answer (it makes the tab adopt the swapped credential).
            return fast_fail
        # Latch the window BEFORE handing the request back to the routing
        # gate: `_pushback_pause` is pure, and without this the retry would
        # see remaining<=0 and re-probe this same bearer forever. Recording
        # it also arms `require_retry_probe(block_while_retry=True)`, which
        # is what makes the pre-dispatch reroute branch fire on re-entry.
        _model_retry.note_pause(limiter, pause, attempt.meta, str(attempt.context.get("model", "")))
        raise _RetryAfterArmed(pause)
    if _account_routing_enabled():
        # ACTIVE ROUTING (S1, docs/ACTIVE-ROUTING-DESIGN-2026-10-09.md): a
        # generic pushback is handed back to the routing gate instead of
        # AIMD-wait-and-retry on the same bearer, so the retry lands on a
        # healthier sibling NOW and the turn does not serialise behind this
        # bearer's pause ("spread the usage on more keys"). When nothing is
        # better the gate re-dispatches on this same bearer and the limiter
        # honors the latched window first — the same-bearer wait survives as
        # the safety net, never the schedule. Latching BOTH real and synthetic
        # pauses keeps the re-entry loop bounded (an unlatched synthetic pause
        # could ping-pong between two pushing-back bearers past the per-call
        # `RATE_PUSHBACK_RETRIES` budget, which resets on every `_forward_with_retry`)
        # and enforces the cooldown the pause exists to represent. AIMD and
        # metrics run exactly once via the handler's finalize on the raise
        # path — the same contract as the armed-Retry-After branch above — so
        # this raise happens BEFORE `_aimd_feedback`, never after.
        _model_retry.note_pause(limiter, pause, attempt.meta, str(attempt.context.get("model", "")))
        raise _RetryAfterArmed(pause)
    await _aimd_feedback(bid, limiter, attempt)
    await limiter.wait_retry_after()
    if _is_zai_concurrency_refusal(attempt.meta) and pushback_retries > 1 and pause > 0:
        # Desynchronise the retry wave: every refused request shares the bearer's
        # short cooldown, so without jitter they all re-arrive in the same instant.
        await asyncio.sleep(secrets.SystemRandom().uniform(0.0, pause))
    return None


def _meter_bound_lane(bid: str) -> str | None:
    """Validated lane id this credential is bound to; None when unbound.

    ``""`` (a malformed mapping entry) is preserved as-is so callers can fail
    closed on it distinctly from "no binding".
    """
    bindings = config.METER_BINDINGS
    if not bindings:
        return None
    from . import accounts

    label = accounts.bearer_labels().get(bid)
    return bindings.get(label)


def _meter_binding_allows(bid: str, now: float | None = None) -> bool:
    """Apply only this credential's fresh meter to admission and route selection."""
    if not config.METER_BINDINGS_VALID:
        return False
    bindings = config.METER_BINDINGS
    if not bindings:
        return not config.METER_BINDING_REQUIRED
    lane_id = _meter_bound_lane(bid)
    if lane_id is None:
        return not config.METER_BINDING_REQUIRED
    if not lane_id:
        return False
    used = _lanes.plan_meter_used_percent(lane_id, time.time() if now is None else now)
    return used is not None and 0.0 <= used < 100.0


def _meter_refusal_response(bid: str, path: str) -> web.Response:
    """Honest bounded refusal for a meter-refused scoped seat (fail closed)."""
    retry_after_s = max(1, int(config.QUEUE_TIMEOUT_RETRY_AFTER_S))
    log(f"meter-binding-refusal bid={bid} path=/{path} retry_after={retry_after_s}")
    return web.Response(
        status=503,
        headers={"retry-after": str(retry_after_s), "x-throttle-meter-refusal": "1"},
        text="local policy: seat quota meter is exhausted or unreadable; refusing new dispatch\n",
    )


def _plan_lane_has_headroom(bid: str = "", now: float | None = None) -> bool:
    """True when the meter evidence for THIS bearer's 429 rules out a budget wall.

    Two evidence regimes, selected by the validated binding:

    * binding configured (spec 279 seat-b plan) → EXACT-bearer classification:
      only the bearer's own bound row may clear it (``METER_BINDINGS`` label ->
      lane id over the existing bearer-to-label metadata). A sibling's
      headroom never borrows the inference: exhausted A must not drag fresh B
      into budget backoff, and fresh B must not clear A's wall. Malformed
      mappings, unknown/unmapped bindings and stale or unreadable rows all
      fail closed to the conservative budget backoff.
    * binding unconfigured → the legacy conservative all-sibling scan below:
      the knob names one lane, but the headerless 429 may belong to any
      same-provider sibling allowance, so the inference fires only when EVERY
      one of them is fresh and below the pressure line.

    The evidence is the out-of-process lane report — a cached file read, never
    a credential or an outbound call — and every way of answering "we do not
    know" keeps the conservative budget backoff as the default.
    """
    if not config.METER_BINDINGS_VALID:
        return False
    if not config.METER_BINDINGS and not config.METER_BINDING_REQUIRED:
        return _plan_lane_siblings_have_headroom(now)
    return _bound_lane_has_headroom(bid, now)


def _bound_lane_has_headroom(bid: str, now: float | None = None) -> bool:
    """Exact-bearer read: only THIS bearer's bound row may show headroom."""
    lane_id = _meter_bound_lane(bid)
    if not lane_id:
        return False  # unknown/unmapped binding: fail closed
    used = _lanes.plan_meter_used_percent(lane_id, time.time() if now is None else now)
    return used is not None and 0.0 <= used < config.PLAN_PRESSURE_PERCENT


def _plan_lane_siblings_have_headroom(now: float | None = None) -> bool:
    """Legacy scan: every same-provider lane must be fresh and below pressure.

    The knob names ONE lane's meter, but the headerless 429 being classified
    belongs to whatever bearer routed here — and since spec 281 one instance
    routes SIBLING allowances (``mimo:plan`` + ``mimo:team-owner``: two
    independent allowances, never additive). Without a binding, "a plan far
    from its allowance cannot be at a budget wall" is only sound for a bearer
    spending a quota we can see, so the inference fires only when EVERY
    same-provider lane in the report is fresh and below the pressure line.
    One exhausted or unreadable sibling means an allowance in play is unknown
    → the conservative budget backoff stands.
    """
    lane_id = config.PLAN_METER_LANE
    if not lane_id:
        return False
    now = time.time() if now is None else now
    rows = _lanes.view(now).get("lanes")
    if not isinstance(rows, list):
        return False
    namespace = f"{lane_id.split(':', 1)[0]}:"
    seen = False
    for row in rows:
        if not isinstance(row, dict):
            continue
        rid = str(row.get("id") or "")
        if rid != lane_id and not rid.startswith(namespace):
            continue
        seen = True
        used = _lanes.plan_meter_used_percent(rid, now)
        if used is None or used >= config.PLAN_PRESSURE_PERCENT:
            return False
    return seen


def _unified_for_classification(
    meta: Mapping[str, str] | None, bid: str
) -> Mapping[str, object] | None:
    """Unified windows for a pushback classification: the response, else a FRESH cache.

    Split out of ``_budget_under_pressure`` (spec 334) so every consumer of the
    pushback classification reads the same two sources in the same order. A
    budget wall stops producing the header-bearing successes that refresh the
    cache, so the cache is trusted ONLY while fresh (adversarial review
    05/07/2026) — a stale sample must not keep a walled account classified as
    concurrency.
    """
    unified = _parse_unified(meta)
    if unified:
        return unified
    if not bid:
        return None
    # ``.get(bid)`` not ``[bid]``: never KeyError for a bearer not yet in
    # bearer_state (defensive — the hot path initializes it first).
    bstate = bearer_state.get(bid) or {}
    cached = bstate.get("unified")
    cached_at = bstate.get("unified_at")
    if (
        cached
        and isinstance(cached_at, (int, float))
        and (time.time() - cached_at) <= UNIFIED_CACHE_FRESH_S
    ):
        return cached
    return None


def _pushback_evidence(meta: Mapping[str, str] | None, bid: str = "") -> str:
    """WHICH limit did this 429/503 come from? One classifier, one answer.

    Returns ``"retry-after"`` | ``"budget"`` | ``"concurrency"`` | ``"unknown"``.

    The whole point (spec 334) is that these four answers look identical on the
    wire and have completely different correct reactions. Before this existed,
    ``_budget_under_pressure`` answered a BOOLEAN and its fallback was
    ``True`` — so a 429 with **no evidence at all** travelled as "budget", and
    ``_aimd_apply_pushback``'s log labelled it ``budget/real-retry-after
    pushback`` while shrinking the ceiling. The 19/10/2026 go-gate incident
    prints exactly that: ``retry_after=0.0`` on every one of the four shrinks
    that pinned bearer ``e574f38a`` at ``max_concurrent=1`` for 15.2 min. A
    guess was wearing a measurement's label.

    The classes, and what each is evidence of:

    * ``retry-after`` — the upstream TOLD us when to come back. A hard limit.
    * ``budget`` — positive evidence of an allowance wall: unified
      ``allowed_warning``/``rejected``, a binding window at/over the warn line,
      or a fresh, actually-measured plan meter at/over its line. The ceiling is
      NOT the signal here; the window is already the gate.
    * ``concurrency`` — positive evidence the windows are fine: unified
      ``allowed`` below warn, or a measured plan meter with headroom. This is a
      width signal and the one class where shrinking is honest.
    * ``unknown`` — nothing was measured. Kept on the conservative (shrink)
      path, because an opencode 429 with no headers IS that lane's rate limit
      and must still shed width — but now it is LOGGED as unknown, so the next
      incident does not have to re-derive that the old label was a guess.
    """
    if _parse_retry_after(meta) > 0:
        return "retry-after"
    unified = _unified_for_classification(meta, bid)
    if unified:
        statuses = (unified.get("status"), unified.get("status_5h"), unified.get("status_7d"))
        if any(s in ("allowed_warning", "rejected") for s in statuses):
            return "budget"
        binding = _binding_utilization(unified)
        if binding is None or binding >= UTILIZATION_WARN:
            return "budget"
        return "concurrency"
    # No unified headers on the response and no fresh cached sample. Without a
    # configured plan meter there is nothing left to measure against, so this is
    # genuinely UNKNOWN — not budget. With one, the fresh meter is real evidence.
    #
    # Declared free-tier budget (spec 335) joins here as POSITIVE evidence only:
    # a lane whose own declared window is spent is at a budget wall whatever the
    # headers say. Headroom is deliberately NOT promoted to "concurrency" — the
    # declaration is an operator estimate and a vendor limit can be tighter, so
    # an unmeasured 429 keeps its conservative answer.
    if _free_budget.budget_blocks():
        return "budget"
    if not (config.PLAN_METER_LANE or config.METER_BINDINGS):
        return "unknown"
    return "concurrency" if _plan_lane_has_headroom(bid) else "budget"


def _budget_under_pressure(meta: Mapping[str, str] | None, bid: str = "") -> bool:
    """True when the OAuth unified windows say a 429 is BUDGET, not concurrency.

    Thin wrapper over :func:`_pushback_evidence` (spec 334). It keeps its
    historical "budget **or unknown**" answer on purpose: every existing caller
    uses it to choose the conservative pause, and an unmeasured 429 must stay
    conservative there. The AIMD site, which needs to tell the two apart, reads
    the evidence class directly instead.

    Anthropic returns 429-without-Retry-After for two very different reasons:
    a 5h/7d budget soft-throttle, and a per-account concurrency / rate cap.
    They are told apart by the ``anthropic-ratelimit-unified-*`` headers on the
    same response — a budget throttle shows ``allowed_warning``/``rejected`` (or
    the binding window's utilization at/over the warn line), while a pure
    concurrency 429 arrives while every window is still ``allowed`` with low
    utilization.

    A concurrency/rate 429 frequently arrives WITHOUT unified headers on its own
    response. Defaulting straight to "budget" there re-opens the concentration
    incident from the other side: an account that is 91 % weekly-empty gets the
    full ``AIMD_BACKOFF_S`` collapse because one burst tripped its concurrency
    cap (05/07/2026 — fresh account absorbed the whole fleet, u7d=0.09,
    unified-status=allowed, yet every headerless 429 read as budget → cap
    collapsed to 1 → queue → disconnects). So when the 429 itself carries no
    unified headers, fall back to the bearer's CACHED unified state (updated on
    every response that DOES carry them, ``bearer_state[bid]["unified"]``): a
    real budget wall shows ``allowed_warning``/``rejected`` there before it ever
    424s, so the cache reliably distinguishes the two. Only when neither the
    response nor the cache has unified data (API-key traffic) → assume budget so
    the historical conservative backoff is preserved.
    """
    return _pushback_evidence(meta, bid) in ("budget", "unknown")


def _pushback_pause(meta: Mapping[str, str] | None, bid: str = "") -> tuple[float, bool]:
    """Return the pause seconds and whether it was synthesized locally.

    A real ``Retry-After`` always wins. Without one, classify by the unified
    budget headers (falling back to the bearer's cached unified state when the
    429 itself omits them — see ``_budget_under_pressure``): a genuine budget
    soft-throttle gets the full AIMD cooldown (hold until the window eases), but
    a concurrency/rate 429 gets only a short ``CONCURRENCY_COOLDOWN_S`` — the
    AIMD shrink already sheds the load and the 429 clears the instant inflight
    drops, so a 30s pause would needlessly collapse the active account to cap=1
    and hold it there under fleet load.

    A synthetic pause is a LOCAL pacing decision, not an upstream instruction, so
    it is clamped to ``MAX_HOLD_RETRY_AFTER_S`` — the longest the gateway can hold
    a request before the client (claude) aborts the silent turn at ~60s. Only a
    REAL upstream ``Retry-After`` is honored uncapped and allowed to exceed that
    ceiling (a genuine wall SHOULD fast-fail past it — holding longer truncates
    the transport → phantom 401 storm). Latching a self-invented window past the
    ceiling instead makes ``_retry_after_fast_fail_response`` kill client turns
    for a pause we never actually received: 01/08 storm — host AIMD_BACKOFF_S=90 >
    MAX_HOLD=60, so every budget 429 on a still-serving allowed_warning bearer
    (b144f62f, 7d=0.85) emitted ~30s of pre-dispatch turn-killers per event.
    """
    if _minimax.terminal(meta):
        return 0.0, False
    if meta and "minimax-retry-after" in meta:
        return float(meta["minimax-retry-after"]), meta.get("minimax-synthetic-pause") == "true"
    retry_after = _parse_retry_after(meta)
    if retry_after > 0:
        return _clamp_rejected_7d_pause(retry_after, meta, bid), False
    cap = config.MAX_HOLD_RETRY_AFTER_S
    if _is_zai_concurrency_refusal(meta):
        # Z.AI 1302 names the limit: concurrency, not budget. It clears the instant
        # a slot frees, so the short cooldown is the honest pause. Reading it as
        # "unknown => budget" (no unified headers on z.ai) latched 30 s on the whole
        # bearer per 1302 and made every one a ~34 s client wait (04/12/2026).
        return min(max(0.0, config.CONCURRENCY_COOLDOWN_S), cap), True
    if _budget_under_pressure(meta, bid):
        return min(max(0.0, config.AIMD_BACKOFF_S), cap), True
    return min(max(0.0, config.CONCURRENCY_COOLDOWN_S), cap), True


def _clamp_rejected_7d_pause(retry_after: float, meta: Mapping[str, str] | None, bid: str) -> float:
    """Cap a real Retry-After at the reject cap when the same response is 7d-rejected.

    ``_maybe_pause_rejected`` already caps its pause at ``RETRY_AFTER_REJECT_CAP_S``
    for this response, but ``note_retry_after`` only extends, so the uncapped value
    from this path won: at 18:00:00 on 13/11/2026 a boundary 429 (status computed
    for the old week, reset for the new) carried ``Retry-After: 604799`` and latched
    gmail for 2 h 40 min, while the account was at 0 %. A 7d wall is re-tested by
    the half-open probe every cap seconds instead; a genuine wall answers rejected
    again and re-latches, one probe per window. Only an explicit 7d ``rejected``
    narrows it: 5h windows, Fable-scoped rejections (7d allowed) and responses
    without unified headers keep the upstream value.
    """
    cap = config.RETRY_AFTER_REJECT_CAP_S
    if cap <= 0 or retry_after <= cap or not meta:
        return retry_after
    if meta.get("anthropic-ratelimit-unified-7d-status") != "rejected":
        return retry_after
    log(f"retry-after-7d-capped bid={bid} orig={int(retry_after)}s cap={int(cap)}s")
    return cap


def _note_retry_after_if_set(
    limiter: FairBearerLimiter, meta: Mapping[str, str] | None, bid: str = ""
) -> tuple[float, bool]:
    """Apply pushback pause to limiter when one is set; return (pause, synthetic_pause)."""
    pause, synthetic_pause = _pushback_pause(meta, bid)
    if pause > 0:
        _model_retry.note_pause(limiter, pause, meta)
    return pause, synthetic_pause


# Cache of the active-account credential's bearer id, keyed by (mtime_ns, size)
# so the common case is one stat() per fast-fail decision.
_active_bearer_cache: tuple[int, int, str] | None = None


def _active_account_bearer() -> str:
    """Bearer id of the fleet's current active credential, or '' when disabled.

    ``config.ACTIVE_CRED_PATH`` (``THROTTLE_ACTIVE_CRED_PATH``) names the single
    credential file every tab reads under the single-active-account failover
    model. A captive broker swaps it between accounts on a 7d limit; comparing
    an exhausted request's bearer against this is what lets the proxy 401-nudge
    a stale tab into re-reading the swapped file. The token is hashed exactly as
    ``_bearer_id`` hashes the Authorization header and immediately dropped
    (invariant #2). mtime/size cached; returns '' on any miss so the caller
    falls back to the historical fast-fail.
    """
    path = config.ACTIVE_CRED_PATH
    if not path:
        return ""
    global _active_bearer_cache
    try:
        st = os.stat(path)
    except OSError:
        _active_bearer_cache = None
        return ""
    key = (st.st_mtime_ns, st.st_size)
    cached = _active_bearer_cache
    if cached is not None and cached[:2] == key:
        return cached[2]
    try:
        with open(path, encoding="utf-8") as fh:
            token = (json.load(fh).get("claudeAiOauth") or {}).get("accessToken")
    except (OSError, ValueError, AttributeError):
        _active_bearer_cache = None
        return ""
    if not isinstance(token, str) or not token:
        _active_bearer_cache = None
        return ""
    bid = hashlib.sha256(f"Bearer {token}".encode("utf-8", "replace")).hexdigest()[:8]
    _active_bearer_cache = (key[0], key[1], bid)
    return bid


def _credential_nudge_response(bid: str, path: str, source: str) -> web.Response:
    """Local 401 that triggers claude's credential re-read (see ACTIVE_CRED_PATH).

    Returned INSTEAD of the long-Retry-After 429 when the fleet's active account
    was swapped out from under a still-running tab. The body mirrors an Anthropic
    auth error so the client's 401 self-heal fires; it carries no Retry-After (a
    401 means "re-read your creds", not "back off"). Disabled when account
    routing is enabled, because the router already selects the upstream bearer
    per request.
    """
    M_CREDENTIAL_NUDGE.labels(bearer=bid).inc()
    log(f"credential-nudge bid={bid} path=/{path} source={source}")
    return web.Response(
        status=401,
        content_type=CONTENT_TYPE_JSON,
        text=(
            '{"type":"error","error":{"type":"authentication_error",'
            '"message":"throttle-proxy: active account changed; re-read credentials"}}'
        ),
    )


def _retry_after_fast_fail_response(
    bid: str,
    path: str,
    remaining_s: float,
    *,
    source: str,
) -> web.Response | None:
    """Return a local 401 nudge or 429 when the Retry-After window is too long.

    When ``ACTIVE_CRED_PATH`` is set and the active credential's bearer differs
    from this exhausted request's bearer, the fleet has failed over to the other
    account and this tab is stale: return a 401 so claude re-reads the swapped
    credential and adopts the live account (no restart). Otherwise fall back to
    the historical 429 fast-fail. Once a tab adopts the new token its bearer
    matches the active one, so no further nudge fires — no loop, and if BOTH
    accounts are exhausted the 429 is the correct answer.
    """
    if remaining_s <= config.MAX_HOLD_RETRY_AFTER_S:
        return None
    active = "" if _account_routing_enabled() else _active_account_bearer()
    if active and active != bid:
        return _credential_nudge_response(bid, path, source)
    retry_after_s = max(1, math.ceil(remaining_s))
    log(
        f"retry-after-fast-fail bid={bid} path=/{path} source={source} "
        f"remaining={retry_after_s} max_hold={config.MAX_HOLD_RETRY_AFTER_S}"
    )
    return web.Response(
        status=429,
        headers={"retry-after": str(retry_after_s)},
        text=(
            "upstream retry-after window is active; failing fast instead "
            "of holding the local gateway request\n"
        ),
    )


async def _aimd_feedback(bid: str, limiter: FairBearerLimiter, attempt: _Attempt) -> None:
    """Apply AIMD shrink/overload/grow + Retry-After feedback for one request.

    A dispatcher over the per-status rules. Each rule is a named helper because
    the thing being encoded is *which* feedback is honest for *which* upstream
    signal — five of them look like "the upstream said no" and only two of them
    are evidence about this bearer's ceiling.
    """
    final_status = attempt.final_status
    if _minimax.terminal(attempt.meta) or (attempt.meta or {}).get("minimax-local-refusal"):
        return  # Provider quota/admission is not evidence about concurrency width.
    if final_status in AIMD_STATUSES and _model_retry.fable_window(
        attempt.meta, str(attempt.context.get("model", ""))
    ):
        pause, _ = _pushback_pause(attempt.meta, bid)
        _model_retry.note_pause(limiter, pause, attempt.meta, str(attempt.context.get("model", "")))
        return  # A model quota says nothing about the shared concurrency ceiling.
    retry_after = _parse_retry_after(attempt.meta)
    if _aimd_skip_queue_timeout(bid, attempt, final_status):
        return
    if _aimd_skip_entitlement_refusal(bid, attempt, final_status):
        return
    if _aimd_skip_zai_quota_gate(bid, limiter, attempt, final_status, retry_after):
        return
    if final_status in AIMD_STATUSES:
        await _aimd_apply_pushback(bid, limiter, attempt, final_status, retry_after)
    elif final_status in OVERLOAD_STATUSES:
        await _aimd_note_overload(bid, limiter, attempt, final_status, retry_after)
    elif final_status and 200 <= final_status < 400:
        await _aimd_grow(bid, limiter)


def _aimd_skip_queue_timeout(bid: str, attempt: _Attempt, final_status: int | None) -> bool:
    """True (and logged) when this 429/503 is central's relayed queue timeout.

    A relayed queue-wait-timeout 503 is central admission backpressure, not
    upstream pushback on this bearer: shrinking here would misattribute central's
    queue depth to the bearer's own upstream behavior and collapse a healthy
    local cap.
    """
    if final_status in AIMD_STATUSES and _is_queue_timeout_response(attempt.response):
        log(f"queue-timeout-relay bid={bid} status={final_status} (no aimd shrink)")
        return True
    return False


def _aimd_skip_entitlement_refusal(bid: str, attempt: _Attempt, final_status: int | None) -> bool:
    """True (and counted) when the 429 is the OAuth entitlement gate, not pushback.

    Anthropic's OAuth entitlement gate, masked as a 429 (see
    `_is_oauth_entitlement_refusal`). The bearer is healthy — it answers 200 for
    the same model on the very next correctly-shaped request — so this says
    nothing about the right concurrency ceiling. Shrinking here is what turned
    three `max_tokens=1` diagnostic probes into a fleet-wide stall on 17/08/2026:
    cap 5 -> 1 on two `allowed_warning` bearers that were still serving. No
    shrink, and NO retry_after latch: a synthetic pause would park the next real
    turn behind a window the upstream never asked for.
    """
    if final_status in AIMD_STATUSES and _is_entitlement_refusal_attempt(attempt, bid):
        model = attempt.context.get("model") or "unknown"
        M_OAUTH_ENTITLEMENT_REFUSALS.labels(bearer=bid, model=model).inc()
        log(
            f"oauth-entitlement-refusal bid={bid} status={final_status} model={model} "
            "(no aimd shrink, no pause) — request's first system block is not the "
            "Claude Code identity; a subscription bearer cannot serve this shape"
        )
        return True
    return False


def _aimd_skip_zai_quota_gate(
    bid: str,
    limiter: FairBearerLimiter,
    attempt: _Attempt,
    final_status: int | None,
    retry_after: float,
) -> bool:
    """True (and logged) when the refusal is a plan-window quota gate.

    Z.ai 1316/1317/1308 mean the plan window is exhausted. That is a quota gate,
    not evidence that the current concurrency ceiling is too high, so hold
    admission until the body reset instead of AIMD shrinking.
    """
    if final_status in AIMD_STATUSES and _is_zai_quota_gate(attempt.meta):
        pause, synthetic_pause = _note_retry_after_if_set(limiter, attempt.meta, bid)
        code = (attempt.meta or {}).get("zai-error-code", "unknown")
        reset = (attempt.meta or {}).get("zai-reset-epoch", "unknown")
        log(
            f"quota-gate bid={bid} provider=zai status={final_status} code={code} "
            f"retry_after={retry_after} pause={pause} reset_epoch={reset} "
            f"synthetic_pause={synthetic_pause} (no aimd shrink)"
        )
        return True
    return False


async def _aimd_apply_pushback(
    bid: str,
    limiter: FairBearerLimiter,
    attempt: _Attempt,
    final_status: int | None,
    retry_after: float,
) -> None:
    """Shrink or pace on real pushback (429/503).

    Rate pushback (429/503). A headerless 429 with the unified windows still
    ``allowed`` and low utilization is a transient CONCURRENCY / per-rate cap,
    not budget exhaustion: it clears once in-flight drains, so the short
    ``CONCURRENCY_COOLDOWN_S`` pause (set below) is enough. Multiplicatively
    decreasing the cap there collapses throughput under fleet bursts — 17/07
    19:03: three headerless 429s on b144f62f (2 % util, windows allowed) shrank
    it 8→4→2→1 → queue flood → 503 storm → 3 dead sessions (prompts-tab fleet
    brief 19:15). Reserve the shrink for real pushback: a ``Retry-After`` header
    (hard limit) or a headerless 429 the unified windows flag as budget
    (``allowed_warning``/``rejected``/binding util ≥ warn). Sustained overload
    climbs util, which flips this gate True and re-arms shrink.
    """
    evidence = _pushback_evidence(attempt.meta, bid)
    pause, synthetic_pause = _note_retry_after_if_set(limiter, attempt.meta, bid)
    new_max: int | None = None
    if evidence == "concurrency":
        label, reason = "concurrency-429", "no shrink — windows allowed"
    else:
        # `retry-after`, `budget` and `unknown` all still shrink.
        #
        # `unknown` (nothing measured at all) is the class spec 334 considered
        # sparing and deliberately does NOT. It is exactly the 19/10/2026 go-gate
        # case — live `__throttle/health` proves `unified: null` on that upstream,
        # and with no PLAN_METER_LANE and no METER_BINDINGS `_plan_lane_has_headroom`
        # can only answer True, so `Headerless 429 == budget` there BY CONSTRUCTION
        # (`docs/incidents/2026-10-19-free-lane-collapse.md` R2). The free-tier
        # research measured those 429s as neither concurrency nor budget (they land
        # at inflight 0-2, and free models do not count toward budgets at all), so
        # the case for sparing the ceiling is genuinely good.
        #
        # But `unknown` is not a provider — it is the ABSENCE of evidence, shared
        # with the zai quota-gate and spoofed-queue-timeout paths, and three
        # regression pins require those to keep shrinking
        # (test_zai_concurrency_1302_still_triggers_aimd_shrink,
        # test_spoofed_queue_timeout_header_is_stripped_and_still_shrinks,
        # test_sibling_tier_verdict_is_authoritative_both_ways). Narrowing that
        # means revisiting those pins one at a time with per-gate meter evidence —
        # not widening one branch here.
        #
        # What this change DOES fix is the label: the incident's four lines read
        # `aimd-shrink … (budget/real-retry-after pushback)`, which made a guess
        # look like a measurement and cost the next reader an hour of forensics.
        # It now carries `evidence=unknown`.
        new_max = await limiter.shrink()
        M_AIMD_SHRINKS.labels(bearer=bid, status=str(final_status)).inc()
        if new_max is not None:
            M_AIMD_MAX.labels(bearer=bid).set(new_max)
        label, reason = "aimd-shrink", f"{evidence} pushback"
    log(
        f"{label} bid={bid} status={final_status} evidence={evidence} "
        f"max_concurrent={new_max if new_max is not None else limiter.max_concurrent} "
        f"retry_after={retry_after} pause={pause} "
        f"synthetic_pause={synthetic_pause} ({reason})"
    )


async def _aimd_note_overload(
    bid: str,
    limiter: FairBearerLimiter,
    attempt: _Attempt,
    final_status: int | None,
    retry_after: float,
) -> None:
    """Count a 529 and honor any retry-after — without shrinking the ceiling.

    529 = upstream overloaded (not our usage): honor any retry-after but do NOT
    shrink the ceiling.
    """
    M_AIMD_OVERLOAD.labels(bearer=bid).inc()
    pause, synthetic_pause = _note_retry_after_if_set(limiter, attempt.meta, bid)
    log(
        f"overload bid={bid} status={final_status} retry_after={retry_after} "
        f"pause={pause} synthetic_pause={synthetic_pause} (no shrink)"
    )


async def _aimd_grow(bid: str, limiter: FairBearerLimiter) -> None:
    """A served request is the only evidence that earns the ceiling back."""
    new_max = await limiter.grow()
    if new_max is not None:
        M_AIMD_GROWS.labels(bearer=bid).inc()
        M_AIMD_MAX.labels(bearer=bid).set(new_max)
        log(f"aimd-grow bid={bid} max_concurrent={new_max}")


def _spend_lane_label() -> str:
    """Spec 337: lane name for spend attribution (one proxy process per lane)."""
    return os.environ.get("THROTTLE_LANE_NAME", "").strip() or "local"


def _points_rate(bid: str, now: float) -> tuple[float | None, float | None]:
    """(refill rate in points/h, 7d reset) for one account; rate None = no verdict."""
    unified = (config.bearer_state.get(bid) or {}).get("unified") or {}
    reset, util = unified.get("reset_7d"), unified.get("util_7d")
    if util is not None:
        util = max(float(util), _points_book.settled_since_reset(bid, reset) / _points.WEEK_POINTS)
    return _points.regime_rate(util, reset, now), reset


def _points_observe_debit(
    model: str,
    model_label: str,
    usage: dict[str, int],
    seat: str,
    project: str | None,
    status: int | None,
) -> None:
    """Observe mode: debit one settled request. Reads usage, writes only the points book."""
    if config.POINTS_MODE != "observe":
        return
    if sum(usage.values()) <= 0:
        _points_book.unsettled_total += 1  # unknown is not free: counted, debit 0, never defers
        return
    points = _points.settled_points(model, usage, status)
    if points is None:
        if _points_book.note_unpriced(model_label):
            log(f"points-unpriced model={model_label} (no weight; debit 0)")
        return
    now = time.time()
    rate, reset = _points_rate(seat, now)
    project_label = project or ""
    credit = _points_book.debit(
        seat, points, now, rate=rate, reset=reset, model=model_label, project=project_label
    )
    M_POINTS_SETTLED.labels(model=model_label, project=project_label).inc(points)
    M_POINTS_CREDIT.labels(account=seat).set(credit)


def _points_observe_admit(
    request: web.Request, is_priority: bool, *, model: str, max_tokens: int | None
) -> None:
    """Observe mode at the weekly-pacing call: compute would-defer, log on transition.

    Never alters the request, a response, a header, a slot or a Retry-After. The
    reservation it takes is released in ``handler``'s ``finally``.
    """
    if config.POINTS_MODE != "observe" or not _account_routing_enabled():
        return
    try:
        from . import accounts

        now = time.time()
        eligible = _weekly_pacing_eligible(
            accounts.routing_snapshot(now), now, model=model, max_tokens=max_tokens
        )
        rates = {
            str(a.get("bearer_id", "")): _points_rate(str(a.get("bearer_id", "")), now)[0]
            for a in eligible
        }
        fam = _points.family(model)
        reserve = None if fam is None else _points.P90[fam]
        would_defer, bid, reserved = _points_book.admit(rates, now, reserve)
        if reserved and bid is not None:
            request[_POINTS_KEY] = (bid, reserved)
        if is_priority and would_defer:
            would_defer = False  # the priority lane always passes (§2.5)
        if _points_book.note_verdict(would_defer):
            if would_defer:
                M_POINTS_WOULD_DEFER.labels(reason="all_in_debt").inc()
            log(
                f"points-would-defer state={'on' if would_defer else 'off'} accounts={len(rates)} "
                f"model={model or 'unknown'} (observe: nothing refused)"
            )
    except Exception as exc:
        log(f"points-observe-error: {exc!r}")


def _points_release(request: web.Request) -> None:
    held = request.get(_POINTS_KEY)
    if held is not None:
        request[_POINTS_KEY] = None
        _points_book.release(*held)


def _record_usage(
    model: str,
    model_label: str,
    captured: bytearray,
    path: str,
    *,
    seat: str = "",
    lane: str = "",
    project: str | None = None,
    weekly_project: str | None = None,
    seat_headers: object = None,
    status: int | None = None,
) -> None:
    """Parse the SSE/JSON usage block, bump token/cost metrics + the TPS ring.

    Both vocabularies land here: Anthropic `/v1/messages` streams
    (input/output/cache fields) and OpenAI-compatible `chat/completions`
    (prompt/completion/cached details) — the z.ai and MiMo lanes only ever
    speak the second, which is why the dashboard's tokens/s gauge reads the
    history ring this feeds rather than a per-request counter.
    """
    try:
        usage, cache_split = _parse_sse_usage_with_cache_tiers(bytes(captured))
        now = time.time()
        for kind, count in usage.items():
            if count > 0:
                M_TOKENS.labels(model=model_label, kind=kind).inc(count)
        costs = costs_for_usage(model, usage, cache_split, now)
        spend_usd = 0.0
        if costs is not None:
            for kind, cost in costs.items():
                M_COST.labels(model=model_label, kind=kind).inc(cost)
                spend_usd += cost
        unknown_writes = costs is None and cache_split != (0, 0)
        metered = seat == _vertex.BEARER_ID or (
            seat == API_KEY_BEARER_ID
            and _metered_lane_bound()
            and not _caller_supplied_api_key(seat_headers)
        )
        if (
            metered
            and (spend_usd > 0 or unknown_writes)
            and not _metered_spend.record(
                config.API_KEY_SPEND_FILE,
                None if unknown_writes else spend_usd,
                config.API_KEY_USD_WINDOW_S,
                now,
            )
        ):
            log("api-key-spend unrecorded: spend file unreadable; metered lane stays refused")
        if spend_usd > 0 and (lane or seat):
            # Spec 337: per-lane/seat spend — what is being spent, by whom.
            M_SPEND.labels(lane=lane or "local", seat=seat or "unknown", model=model_label).inc(
                spend_usd
            )
        _points_observe_debit(model, model_label, usage, seat, project, status)
        if weekly_project is not None and config.WEEKLY_PACING_MODE != "off":
            # Spec 377 phase 2: measured usage only; zero/absent is never recorded.
            _WEEKLY_TOKENS.add(weekly_project, sum(usage.values()), time.time())
        if project is not None:
            # Unknown-cost models still mark the project active (0 USD).
            _PROJECT_SHARE.record_spend(project, spend_usd)
        if seat_headers is not None and not unknown_writes:
            # Spec 378: who spent it — observation only, env-gated, never routed on.
            _consumers.record_seat(seat_headers, project, spend_usd)
        _history.observe_tokens(
            out=usage["output"],
            in_=usage["input"] + usage["cache_read"] + usage["cache_creation"],
            fresh=usage["input"],
        )
    except Exception as ue:
        log(f"usage-parse-error path=/{path}: {ue!r}")


_CREDENTIAL_LABEL_PATTERN = (
    r"(authorization|proxy-authorization|x-api-key|api[-_]?key|access[-_]?token|"
    r"refresh[-_]?token|oauth[-_]?token|client[-_]?secret|token)"
)
_SCHEME_CREDENTIAL_ASSIGNMENT_RE = re.compile(
    rf"(?<![\w-])[\"']?{_CREDENTIAL_LABEL_PATTERN}[\"']? *[:=] *"
    r"(?:bearer|basic) +[^ ,;\"']+",
    re.IGNORECASE,
)
_CREDENTIAL_ASSIGNMENT_RE = re.compile(
    rf"(?<![\w-])[\"']?{_CREDENTIAL_LABEL_PATTERN}[\"']? *[:=] *"
    r"(?:\"[^\"]*\"|'[^']*'|[^ ,;\"']+)",
    re.IGNORECASE,
)
_AUTH_SCHEME_SECRET_RE = re.compile(
    r"\b(bearer|basic) +(?:\"[^\"]*\"|'[^']*'|[^ ,;\"']+)", re.IGNORECASE
)
# IGNORECASE already covers a-z, so listing both ranges is a duplicate
# character class (python:S5869).
_PREFIXED_SECRET_RE = re.compile(r"\b(?:sk-ant-|sk-proj-|gsk_)[A-Z0-9._-]+", re.IGNORECASE)


def _bounded_error_field(value: object, limit: int = 512) -> str:
    text = " ".join(str(value).split())
    text = _SCHEME_CREDENTIAL_ASSIGNMENT_RE.sub(lambda match: f"{match.group(1)}=<redacted>", text)
    text = _CREDENTIAL_ASSIGNMENT_RE.sub(lambda match: f"{match.group(1)}=<redacted>", text)
    text = _AUTH_SCHEME_SECRET_RE.sub(lambda match: f"{match.group(1)} <redacted>", text)
    text = _PREFIXED_SECRET_RE.sub("<redacted>", text)
    return text[:limit] or "<empty>"


def decompressed_body(raw: bytes) -> bytes:
    """Best-effort decompress a captured upstream body. Never raises.

    ``_forward_once`` captures an error response EXACTLY as it came off the
    wire, and Anthropic serves it **gzipped**. So every JSON consumer of
    ``captured`` has been parsing compressed bytes and silently failing — which
    is why the 413 diagnostic added in PR #19/#20 kept reporting
    ``reason=empty_body`` / an unparseable preview for bodies that were neither
    empty nor malformed. Measured 04/08/2026 against a live 403: the captured
    body began ``1f 8b`` and `json.loads` raised on the very first byte.

    Sniffs the magic bytes rather than trusting a Content-Encoding header,
    because the capture path keeps only a filtered header map and a proxied
    body can be re-encoded in transit. Unknown or already-plain input is
    returned unchanged, so a caller can always parse the result.
    """
    if raw[:2] == b"\x1f\x8b":  # gzip
        try:
            return gzip.decompress(raw)
        except (OSError, EOFError, zlib.error):
            return raw
    if raw[:1] == b"\x78":  # zlib/deflate
        try:
            return zlib.decompress(raw)
        except zlib.error:
            return raw
    return raw


def _error_envelope_fields(captured: bytearray) -> tuple[str, str]:
    payload = json.loads(decompressed_body(bytes(captured[:65536])))
    if not isinstance(payload, dict):
        raise TypeError("error envelope is not an object")
    nested = payload.get("error")
    error = nested if isinstance(nested, dict) else {}
    return (
        _bounded_error_field(error.get("type") or payload.get("type") or "<no type>"),
        _bounded_error_field(error.get("message") or payload.get("message") or "<no message>"),
    )


def _log_413_reason(bid: str, model_label: str, captured: bytearray | None) -> None:
    """Surface the actual Anthropic error reason on a 413 response.

    claude-code's TUI hard-codes "Request too large (max 32MB)" for every
    413 status, but Anthropic's 413 has a JSON body with the real cause:
    ``prompt is too long`` (token-count cap), ``input messages exceed
    maximum allowed`` (per-message), ``the beta header ...`` (combination
    rejected), and so on. PR #17 already showed bodies under 1 MiB getting
    413'd — so the 32 MiB byte cap is a red herring; this log pins the
    real bottleneck. Caps response read at 64 KiB to keep the journal
    line bounded for edge-case error envelopes.

    PR #20: handle the empty-captured case explicitly. Observed
    empirically on Pedro's desktop: the central tier sometimes
    forwards a Content-Length:0 413 envelope, so ``captured`` arrives
    here as an empty ``bytearray``. The original guard in ``_finalize``
    short-circuited those, leaving 413s entirely undiagnosed. Log
    `empty_body` instead so the operator at least knows the upstream
    rejected without an error envelope.
    """
    safe_model = _bounded_error_field(model_label, 128)
    if not captured:
        log(f"upstream_413 bid={bid} model={safe_model} reason=empty_body")
        return
    try:
        etype, msg = _error_envelope_fields(captured)
        log(f"upstream_413 bid={bid} model={safe_model} type={etype!r} message={msg!r}")
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError) as exc:
        raw = bytes(captured[:65536])
        preview = _bounded_error_field(raw.decode("utf-8", "replace"), 200)
        log(
            f"upstream_413 bid={bid} model={safe_model} "
            f"parse_error={type(exc).__name__} preview={preview!r}"
        )


def _log_400_reason(path: str, attempt: _Attempt) -> None:
    """Log a bounded Anthropic 400 reason with request correlation fields."""
    parts = ["upstream_400", f"path=/{_bounded_error_field(path, 256)}"]
    for key in ("method", "bid", "cid", "via", "model"):
        parts.append(f"{key}={_bounded_error_field(attempt.context.get(key) or '?', 128)}")
    if not attempt.captured:
        parts.append("reason=empty_body")
        log(" ".join(parts))
        return
    try:
        etype, message = _error_envelope_fields(attempt.captured)
        parts.extend((f"type={etype!r}", f"message={message!r}"))
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError) as exc:
        parts.extend(
            (
                "reason=unparseable_body",
                f"body_bytes={len(attempt.captured)}",
                f"parse_error={type(exc).__name__}",
            )
        )
    log(" ".join(parts))


async def _finalize_ratelimit_feedback(
    bid: str,
    bstate: dict[str, object],
    limiter: FairBearerLimiter,
    attempt: _Attempt,
    telemetry_path: bool,
) -> None:
    """Capture upstream rate-limit headroom and let the unified policy react.

    Telemetry probes are excluded: their endpoint rate limit is not a
    message-quota signal and would distort the fleet's headroom reading.
    """
    meta = attempt.meta
    if not meta or telemetry_path:
        return
    bstate["last_ratelimit"] = meta
    # The uncapped header is relative to this response, not the next dashboard read.
    if "retry-after" in meta:
        bstate["retry_after_observed_at"] = time.time()
    _publish_ratelimit_gauges(bid, meta)
    try:
        await _apply_unified(
            bid, bstate, limiter, meta, model=str(attempt.context.get("model", ""))
        )
    except Exception as ue:
        log(f"unified-error bid={bid}: {ue!r}")


async def _finalize_aimd_feedback(
    bid: str, limiter: FairBearerLimiter, attempt: _Attempt, telemetry_path: bool
) -> None:
    """Apply decorrelated AIMD feedback — unless another mechanism owns it.

    The keepalive-hold applies AIMD per-throttle itself; re-applying here would
    double-shrink and, on an exhausted 529/queue-timeout hold (terminal
    synthetic 503), wrongly shrink the bearer (invariants 7 + 9 — Codex BLOCKER).
    OAuth telemetry 429s (usage/profile) are also exempt — their endpoint rate
    limit is not a message-quota signal (13/07 incident; see _forward_with_retry).
    """
    if attempt.aimd_owned or telemetry_path:
        return
    try:
        await _aimd_feedback(bid, limiter, attempt)
    except Exception as aimde:
        log(f"aimd-error bid={bid}: {aimde!r}")


async def _finalize_credential_note(
    bid: str,
    bstate: dict[str, object],
    final_status: int,
    attempt: _Attempt,
    telemetry_path: bool,
) -> None:
    """Record the credential verdict for THIS bearer.

    Telemetry paths are excluded on purpose: /api/oauth/usage has its own
    endpoint-level 401/403/429 policy (13/07 incident) and must never be read
    as the message credential failing.
    """
    if telemetry_path:
        return
    try:
        _note_bearer_credential(bid, bstate, final_status, attempt.captured)
    except Exception as cexc:
        log(f"credential-note-error bid={bid}: {cexc!r}")


def _log_final_status_reason(
    bid: str, model_label: str, attempt: _Attempt, final_status: int, path: str
) -> None:
    """Emit the 413/400 body diagnostics for a finished request."""
    if final_status == 413:
        # PR #19/#20: log Anthropic's 413 response body so the operator
        # can read the actual error reason. claude-code's TUI paraphrases
        # every 413 as "Request too large (max 32MB)" regardless of cause.
        # PR #20 drops the `and attempt.captured` guard — observed
        # empirically that some upstream paths return 413 with an empty
        # body, which made the guard short-circuit and leave the event
        # entirely undiagnosed. _log_413_reason now handles None / empty
        # captured by logging `reason=empty_body`, so every 413 produces
        # at least one diagnostic line.
        _log_413_reason(bid, model_label, attempt.captured)
    elif final_status == 400:
        _log_400_reason(path, attempt)


async def _finalize(
    counters: _Counters,
    bid: str,
    limiter: FairBearerLimiter,
    bstate: dict[str, object],
    attempt: _Attempt,
    t0: float,
    model: str,
    model_label: str,
    request: web.Request,
    path: str,
) -> None:
    """Run the per-request ``finally`` bookkeeping: counters, gauges, AIMD,
    and usage parsing. Exactly mirrors the original inline block.
    """
    final_status = attempt.final_status
    telemetry_path = _is_oauth_telemetry_path(path)
    counters.exit_inflight(final_status)
    duration = time.time() - t0
    M_REQUESTS.labels(method=request.method, status=str(final_status), model=model_label).inc()
    M_DURATION.labels(model=model_label).observe(duration)
    # Same reading, kept for 60 minutes so /ui can plot it. Telemetry probes
    # are not fleet traffic and would flatten the rate trace.
    if not telemetry_path:
        _history.observe(final_status, duration)

    await _finalize_ratelimit_feedback(bid, bstate, limiter, attempt, telemetry_path)

    await _finalize_aimd_feedback(bid, limiter, attempt, telemetry_path)

    # Stamp the entitlement verdict HERE, not at the pushback loop's return:
    # `_maybe_fast_fail_throttle_direct` and the direct-fallback retry return
    # earlier, so stamping there left those relays unlabelled (Codex adversarial
    # review, finding 6). `_finalize` runs in the handler's `finally`, before the
    # response is serialized, so mutating headers is still in time. Test the
    # response's OWN body rather than `attempt.captured`: a locally fabricated
    # fast-fail 429 must not inherit the upstream attempt's fingerprint.
    _stamp_entitlement_refusal(attempt, bid)

    await _finalize_credential_note(bid, bstate, final_status, attempt, telemetry_path)

    if (
        attempt.captured
        and request.method == "POST"
        and (
            MESSAGES_SUBPATH in path
            or COMPLETIONS_SUBPATH in path
            or _vertex.generation_model(path)
        )
    ):
        _record_usage(
            model,
            model_label,
            attempt.captured,
            path,
            seat=bid,
            lane=_spend_lane_label(),
            project=_project_of(request.headers),
            weekly_project=_weekly_project_of(request.headers),
            seat_headers=request.headers,
            status=final_status,
        )
    if request.method == "POST" and MESSAGES_SUBPATH in path:
        observed = request.get(usage_ledger.CAPTURE_KEY, {})
        usage_ledger.record(
            bearer=observed.get("bearer", bid),
            model=model_label,
            project=_project_of(request.headers),
            seat=_seat_of(request.headers),
            session=_session_affinity.current_key(),
            status=final_status,
            captured=observed.get("captured", attempt.captured),
            tail=observed.get("tail", (attempt.meta or {}).get("usage_tail")),
            eof=observed.get("eof"),
            stream_error=observed.get("error"),
            via=observed.get("via", attempt.context.get("via", "unknown")),
            elapsed_ms=int(duration * 1000),
            correlation=usage_ledger.correlation_of(
                request, observed.get("via", attempt.context.get("via", "unknown"))
            ),
        )
        _summary_breaker.settle(request, final_status, duration)
    _log_final_status_reason(bid, model_label, attempt, final_status, path)
    elapsed_ms = int((time.time() - t0) * 1000)
    safe_path = _bounded_error_field(path, 256)
    safe_cid = _bounded_error_field(attempt.context.get("cid") or "?", 128)
    safe_via = _bounded_error_field(attempt.context.get("via") or "?", 64)
    safe_model = _bounded_error_field(model_label, 128)
    log(
        f"done   method={request.method} path=/{safe_path} status={final_status} bid={bid} "
        f"cid={safe_cid} via={safe_via} model={safe_model} elapsed_ms={elapsed_ms} "
        f"project={_project_of(request.headers)} seat={_seat_of(request.headers)} "
        f"inflight={counters.s['inflight']} "
        f"queued={counters.s['queued']} served={counters.s['served']} "
        f"disc={counters.s['client_disconnects']} retries={counters.s['upstream_retries']}"
    )
    _maybe_warn_storm(counters.s["upstream_retries"])


def _apply_body_shrink(
    request: web.Request,
    body: bytes,
    path: str,
    model_label: str,
    headers: dict[str, str],
) -> bytes:
    """Trim oversize POST /v1/messages bodies (PR #15) and emit diagnostics.

    Returns the (possibly trimmed) body and refreshes ``headers['Content-Length']``
    in place when it shrinks. Behavior-identical to the former inline block; the
    no-trim ``v1/messages`` case logs a passthrough breadcrumb (PR #17).
    """
    body, shrink_meta = shrink_body(body, path)
    if shrink_meta.get("trimmed"):
        still = "true" if shrink_meta.get("still_oversize") else "false"
        M_BODY_SHRINK_TRIMMED.labels(model=model_label, still_oversize=still).inc()
        M_BODY_SHRINK_BYTES_SAVED.labels(model=model_label).inc(shrink_meta.get("bytes_saved", 0))
        log(
            f"body_shrink bid={_bearer_id(request.headers)} model={model_label} "
            f"original={shrink_meta['original_bytes']} "
            f"final={shrink_meta['final_bytes']} "
            f"blocks_trimmed={shrink_meta['blocks_trimmed']} "
            f"saved={shrink_meta['bytes_saved']} "
            f"still_oversize={shrink_meta['still_oversize']}"
        )
        # When the proxy MUTATES the body we have to refresh Content-Length; the
        # header dict we forward was built from the ORIGINAL request and would
        # lie about the payload size if we left it untouched.
        headers["Content-Length"] = str(len(body))
    elif MESSAGES_SUBPATH in path and shrink_meta.get("original_bytes") is not None:
        reason = shrink_meta.get("reason", "under-cap")
        log(
            f"body_passthrough bid={_bearer_id(request.headers)} "
            f"model={model_label} bytes={shrink_meta['original_bytes']} "
            f"reason={reason}"
        )
    return body


def _finish_retry_probe(probe_lease: dict[str, str], *, success: bool) -> None:
    """Release this request's half-open retry-probe lease, at most once."""
    lease_bid = probe_lease["bid"]
    if lease_bid:
        _limiter.finish_retry_probe(
            lease_bid, success=success and _minimax.can_finish_probe(lease_bid)
        )
        probe_lease["bid"] = ""


async def _wait_for_revalidation(
    waiter: Callable[[], Awaitable[None]], wait_deadline: float | None
) -> bool:
    """Run ``waiter``, bounded by this request's remaining queue-wait budget.

    False means the wait timed out (or the budget was already spent). Every
    revalidation wait in the handler is capped this way; ``QUEUE_MAX_WAIT_S=0``
    leaves ``wait_deadline`` None and the wait unbounded, exactly as the
    operator asked for.
    """
    wait = None if wait_deadline is None else wait_deadline - time.time()
    if wait is not None and wait <= 0:
        return False
    try:
        if wait is None:
            await waiter()
        else:
            await asyncio.wait_for(waiter(), timeout=wait)
    except TimeoutError:
        return False
    return True


def _selected_dispatch(via: str, *, credential_source: str | None):
    """Build the bridge's SelectedDispatch for THIS attempt's target (pure).

    Endpoint is the exact configured base for the selected target (no
    normalization): central relays identify ``topology="central"`` and must
    never pretend direct authority. An unrecognized target stays explicit
    (endpoint unknown) rather than borrowing a base. Keyword args only — the
    credential source is the selected operator account label or None.
    """
    from . import prospective_runtime

    if via == "central":
        endpoint, topology = config.CENTRAL_URL, "central"
    elif via == "direct":
        endpoint, topology = config.UPSTREAM, "direct"
    else:
        endpoint, topology = None, str(via) if via else "unknown"
    return prospective_runtime.SelectedDispatch(
        credential_source=credential_source,
        endpoint=endpoint,
        topology=topology,
        internal_probe=False,  # a real user's half-open recovery is not a probe
    )


def _reroute_from_base(
    route_base_headers: Mapping[str, str],
    incoming_bid: str,
    probe_lease: dict[str, str],
    seen_retry_after_bids: set[str],
    *,
    request: web.Request,
    path: str,
    model: str,
    req_max_tokens: int | None,
    via: str,
) -> tuple[str, dict[str, str]]:
    """Re-run account routing from the original auth headers.

    Returns the new (bid, headers); claims the new bearer's half-open probe into
    ``probe_lease`` and records it in ``seen_retry_after_bids`` so a reroute
    never bounces back to a bearer already tried.
    """
    headers = dict(route_base_headers)
    bid, account_label, claimed = _route_account_and_claim_retry_probe(
        headers,
        incoming_bid,
        wait_budget_s=_effective_queue_max_wait(request.headers),
        method=request.method,
        path=path,
        model=model,
        max_tokens=req_max_tokens,
    )
    # T003 route identity: a reroute REPLACES the selected credential, so the
    # previous authority is stale — re-record from this routing decision's own
    # authoritative label (None when it has none: clear, never derive).
    from . import prospective_runtime

    prospective_runtime.set_selected_dispatch(
        request, _selected_dispatch(via, credential_source=account_label)
    )
    probe_lease["bid"] = bid if claimed else ""
    seen_retry_after_bids.add(bid)
    return bid, headers


async def _wait_for_alternate_probe(
    *,
    bid: str,
    cid: str,
    path: str,
    probe_lease: dict[str, str],
    probe_waited: set[str],
    wait_reval: _WaitReval,
) -> bool:
    """Park on another bearer's in-flight probe instead of fast-failing.

    ``_account_routing_candidate_score`` scores a bearer ``inf`` while its
    half-open probe is in flight, so for the lifetime of ONE probe the fleet
    can look candidate-less even though a healthy account exists. Every
    request that lands in that window used to take the 429 fast-fail — a
    dead client turn. Measured 31/07/2026: the first request claimed the
    probe on the one healthy account, and the next 24 got
    ``retry-after-fast-fail source=pre-dispatch`` with no ``account-route``
    line at all. One probe killed 24 tabs.

    A probe resolves in a single upstream round trip, comfortably inside the
    queue-wait budget, so waiting for it strictly dominates failing. Bounded
    twice over: each alternate is waited on at most once per request, and
    every wait goes through ``wait_reval``, which is capped by
    ``wait_deadline``. That cap is only as strong as the queue-wait knob —
    ``QUEUE_MAX_WAIT_S=0`` leaves ``wait_deadline`` None and this wait
    unbounded, exactly as it already leaves the two sibling revalidation
    waits unbounded; the operator asking for no wait bound gets none
    here either. Returns True when the caller should re-route.

    Deliberately NOT wired into the post-slot fast-fail: that path holds a
    dispatch slot, and parking while counted inflight is the failure mode
    its neighbouring comments exist to prevent. The observed kill was
    pre-dispatch on every one of the 24 requests.

    A request that already holds a probe lease never parks. It is reachable
    here: the reroute helper can claim a lease on the new bearer,
    and a small non-zero window on that bearer then slips past the first
    site's ``probe_lease["bid"] != bid`` guard. Parking in that state closes
    a cycle — R1 holds A's lease and waits on B's probe while R2 holds B's
    and waits on A's — and pins BOTH accounts invisible to routing for the
    whole queue budget, which is the very pathology this function exists to
    undo. Nothing is lost by refusing: a lease is only ever claimed on a
    bearer routing scored under ``MAX_HOLD_RETRY_AFTER_S``, so the fast-fail
    below returns None for it and the request dispatches rather than dying.
    """
    if probe_lease["bid"] or not _account_routing_enabled():
        return False
    for alt_bid in _limiter.probe_inflight_bids():
        if alt_bid == bid or alt_bid in probe_waited:
            continue
        probe_waited.add(alt_bid)
        log(f"retry-after-probe-wait bid={bid} alt={alt_bid} cid={cid} path=/{path}")
        if await wait_reval(lambda b=alt_bid: _limiter.wait_retry_probe(b)):
            return True
    return False


def _forward_headers(request: web.Request) -> dict[str, str]:
    """Headers to forward upstream, minus the ones this tier owns.

    The wait-budget header is CONSUMED here (via _effective_queue_max_wait)
    and re-stamped canonically per forward attempt — passing a client's
    mixed-case copy through would coexist with the stamped lowercase one,
    and the next tier's CIMultiDict.get() would read the client's value
    first, defeating the min() (Codex round-2 BLOCKER on PR #83).
    """
    return {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in HOP_HEADERS
        and k.lower() != config.WAIT_BUDGET_HEADER
        and k.lower() != config.PATIENCE_HEADER
        # attribution is this tier's business, never Anthropic's
        and k.lower() not in (_PROJECT_HEADER, _SEAT_HEADER)
    }


async def _read_forward_body(
    request: web.Request, path: str, bid: str, cid: str, via: str
) -> tuple[bytes | None, web.Response | None]:
    """Read the request body; a client that is already gone gets its 499 here."""
    try:
        return (await request.read() if request.body_exists else None), None
    except _CLIENT_DISCONNECT_EXC as exc:
        return None, _disconnect_before_forward(
            request, path, "read-body", bid, cid, via, "unknown", exc
        )


def _model_and_priority(
    request: web.Request, path: str, body: bytes | None
) -> tuple[str, str, int | None, bool, bool, web.Response | None]:
    """Model label, the priority-lane hint, and the synthetic probe reply.

    PR #557: extract model from POST /v1/messages body for metrics labels.

    Priority lane: a short/latency-sensitive call (the /goal Stop-hook
    evaluator — small max_tokens, no tools, small body) dispatches from a
    dedicated reserve pool so it never starves behind long generations.
    Fail-safe: an unparseable/absent max_tokens stays in the normal lane,
    and so does any large body — max_tokens caps only the OUTPUT, so a
    giant no-tools prompt could otherwise jump the queue.

    Returns (model, model_label, req_max_tokens, req_has_tools, is_priority,
    synthetic_response); a non-None response is this tier's own answer.
    """
    model = _vertex.generation_model(path) or (_extract_model_from_body(body) if body else "")
    model_label = model or "unknown"
    req_max_tokens, req_has_tools = _short_request_hint(body)
    synthetic_response = _synthetic_one_token_probe_response(
        request, path, body, model_label, req_max_tokens, req_has_tools
    )
    if synthetic_response is not None:
        return model, model_label, req_max_tokens, req_has_tools, False, synthetic_response
    is_priority = _is_priority_request(req_max_tokens, req_has_tools, len(body or b""))
    return model, model_label, req_max_tokens, req_has_tools, is_priority, None


def _pre_queue_disconnect_response(
    request: web.Request, path: str, bid: str, cid: str, via: str, model_label: str
) -> web.Response | None:
    """499 when the client vanished after the body read but before any queue."""
    if _request_disconnected(request):
        return _disconnect_before_forward(request, path, "pre-queue", bid, cid, via, model_label)
    return None


def _is_sentinel_lane_request(request: web.Request) -> bool:
    """True only for traffic that rode the LOCAL sentinel lane (spec 344).

    Mirrors the strip in ``_route_account_if_enabled``: the sentinel is an
    ``x-api-key`` with NO ``Authorization`` header. Claude Code's own OAuth
    traffic therefore never matches, which is what keeps its multi-block
    system and ``cache_control`` breakpoints intact.
    """
    if not config.LOCAL_API_KEY_SENTINEL or request.method != "POST":
        return False
    incoming = request.headers
    sentinel_hit = incoming.get("x-api-key", "") == config.LOCAL_API_KEY_SENTINEL
    return "authorization" not in incoming and sentinel_hit


def _lane_five_hour_window() -> tuple[float, float]:
    """Highest 5h utilisation across bearers, with that window's reset.

    The reserve exists for ONE thing: keeping the tail of the rolling 5h
    window free for interactive Claude Code. The 7d window is deliberately NOT
    consulted — it resets days out, so gating on it produced a 5.7-hour
    ``Retry-After`` that burned a client's whole retry budget and killed the
    turn (measured 23/10/2026 on five panes). A 7d wall is a different regime
    and is already handled by the rejected-window pause.
    """
    util, reset = 0.0, 0.0
    for bearer in bearer_state.values():
        unified = bearer.get("unified") or {}
        value = unified.get("util_5h")
        if not isinstance(value, (int, float)):
            continue
        if float(value) > util:
            util = float(value)
            candidate = unified.get("reset_5h")
            reset = float(candidate) if isinstance(candidate, (int, float)) else 0.0
    return util, reset


def _fleet_budget_response(request: web.Request) -> web.Response | None:
    """429 fleet traffic when the shared window is nearly spent (reserve rule).

    Only the SENTINEL lane is refused: Claude Code sends its own Authorization
    bearer and is the traffic this ceiling exists to protect, so it always
    passes. Disabled by default (``THROTTLE_FLEET_MAX_UTILIZATION=0``).
    """
    ceiling = config.FLEET_MAX_UTILIZATION
    if ceiling <= 0 or not _is_sentinel_lane_request(request):
        return None
    util, reset = _lane_five_hour_window()
    if util < ceiling:
        return None
    # Bounded on purpose: a client retries a handful of times before it gives
    # up, so the pause must be short enough to ride out and the window's real
    # reset is at most one 5h period away. 180 s is well inside pi's default
    # retry budget and far below the hours a reset-derived value produced.
    retry_after = min(180, max(5, int(reset - time.time()) if reset else 60))
    return web.json_response(
        {
            "type": "error",
            "error": {
                "type": "rate_limit_error",
                "message": (
                    f"fleet budget reserve: the shared window is at {util:.0%} "
                    f"(ceiling {ceiling:.0%}); the remainder is reserved for "
                    "interactive Claude Code."
                ),
            },
        },
        status=429,
        headers={
            "retry-after": str(retry_after),
            "x-anthropic-throttle-fleet-reserve": "1",
        },
    )


def _json_object(body: bytes) -> dict[str, object] | None:
    """Best-effort body parse; anything that is not a JSON object returns None."""
    try:
        obj = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return obj if isinstance(obj, dict) else None


def _leading_system_text(obj: dict[str, object]) -> str:
    """The first system block's text, whether ``system`` is a string or a list."""
    sys_val = obj.get("system")
    if isinstance(sys_val, list) and sys_val and isinstance(sys_val[0], dict):
        return str(sys_val[0].get("text", ""))
    if isinstance(sys_val, str):
        return sys_val
    return ""


def _first_cache_breakpoint(sys_val: object) -> dict[str, object] | None:
    """The first ``cache_control`` marker among the system blocks, if any.

    Moving pi's system prompt into the first user message otherwise DROPS the
    marker that makes it a stable cache prefix: Anthropic then re-writes the
    prompt as fresh input on every turn instead of reading it back, which is the
    difference between the cache-write and cache-read rates on the largest
    block in the request.
    """
    if not isinstance(sys_val, list):
        return None
    for block in sys_val:
        if isinstance(block, dict) and block.get("cache_control"):
            return block["cache_control"]
    return None


def _fold_pi_system_into_first_message(obj: dict[str, object]) -> None:
    """Move pi's own system prompt into the first user message.

    Measured 22/10: the entitlement/metering gate bills any request whose
    ``system`` carries NON-Claude-Code blocks after the marker as extra usage,
    even with the marker first. Marker-ONLY passes, so pi's prompt becomes a
    bracketed preamble (behaviour-neutral for the model, gate-neutral for
    billing) instead of a second system block.
    """
    sys_val = obj.get("system")
    if isinstance(sys_val, list):
        pi_system = "\n\n".join(b.get("text", "") for b in sys_val if isinstance(b, dict))
    elif isinstance(sys_val, str):
        pi_system = sys_val
    else:
        return
    if not pi_system:
        return
    msgs = obj.get("messages")
    if not (isinstance(msgs, list) and msgs):
        return
    first = msgs[0]
    content = first.get("content") if isinstance(first, dict) else None
    preamble = f"[system preamble]\n{pi_system}\n[end system preamble]\n\n"
    # Carry the client's cache breakpoint onto the preamble (see
    # _first_cache_breakpoint): the preamble is byte-stable for a given system
    # prompt, so the breakpoint stays equivalent where it lands.
    cache_control = _first_cache_breakpoint(sys_val)
    preamble_block: dict[str, object] = {"type": "text", "text": preamble}
    if cache_control is not None:
        preamble_block["cache_control"] = cache_control
    if isinstance(content, str):
        # A plain string cannot carry cache metadata: keep the old shape unless
        # there is a breakpoint to preserve.
        if cache_control is None:
            first["content"] = preamble + content
        else:
            first["content"] = [preamble_block, {"type": "text", "text": content}]
    elif isinstance(content, list):
        first["content"] = [preamble_block] + list(content)


def _inject_lane_system_prompt(request: web.Request, body: bytes | None) -> bytes | None:
    """Sentinel-lane entitlement fix (22/10/2026).

    Subscription (OAuth) bearers refuse ``POST /v1/messages`` unless the
    Claude Code identity is the FIRST system block (the documented entitlement
    gate). Local clients riding the sentinel lane (pi's custom provider) send
    their own system prompt, so this makes the marker the only system block and
    folds pi's prompt into the first user message.

    Per-request scope: a request is rewritten ONLY when it actually rode the
    sentinel lane (see ``_is_sentinel_lane_request``). Claude Code's own
    traffic is forwarded byte-identical, and a body whose first system block
    already IS the marker is left untouched. Best-effort: unparsable bodies
    pass through unchanged.

    The rewrite is OAuth-specific, so the unmarked body is stashed for the
    transport (``_forward_once``) to send on any attempt that ends up holding a
    metered ``x-api-key`` credential instead. Measured 09/11/2026: the marker on
    an API-key request bills it to the Claude Code credit pool, which is empty,
    and Anthropic answers ``400 invalid_request_error: Your credit balance is
    too low`` even while the org holds $200 of API credits — the same request
    without the marker returns 200.
    """
    if body is None or not _is_sentinel_lane_request(request):
        return body
    obj = _json_object(body)
    if obj is None:
        return body
    marker = config.CLAUDE_CODE_SYSTEM_PROMPT
    if _leading_system_text(obj).strip() == marker:
        return body
    _fold_pi_system_into_first_message(obj)
    obj["system"] = [{"type": "text", "text": marker}]
    request[_LANE_UNMARKED_BODY] = body
    return json.dumps(obj).encode("utf-8", "replace")


def _shrink_forward_body(
    request: web.Request, body: bytes | None, path: str, model_label: str, headers: dict[str, str]
) -> bytes | None:
    """PR #15: trim oversize POST /v1/messages bodies before forwarding so we
    do not hand Anthropic a payload they will reject with the 32MB cap.
    See body_shrink.py for the algorithm + trade-offs (cache invalidation,
    breadcrumb stubs, hard floor on single-attachment overruns).
    """
    if body is not None and request.method == "POST":
        # Shrink the client's real body first, then apply the OAuth-only
        # identity rewrite: the unmarked body it stashes must already be the
        # final payload an api-key attempt would send. See
        # ``lane_body_for_attempt``.
        body = _apply_body_shrink(request, body, path, model_label, headers)
        return _inject_lane_system_prompt(request, body)
    return body


def _claim_route(
    request: web.Request,
    path: str,
    headers: dict[str, str],
    bid: str,
    model: str,
    req_max_tokens: int | None,
    via: str,
) -> tuple[str, dict[str, str], dict[str, str]]:
    """Select the routed account and claim its half-open retry probe.

    Returns (bid, route_base_headers, probe_lease). ``probe_lease`` is the
    mutable holder ``finish_probe`` empties; it starts claimed only when this
    call actually won the probe.
    """
    route_base_headers = dict(headers)
    bid, account_label, probe_claimed = _route_account_and_claim_retry_probe(
        headers,
        bid,
        method=request.method,
        path=path,
        model=model,
        max_tokens=req_max_tokens,
        wait_budget_s=_effective_queue_max_wait(request.headers),
    )
    # T003 route identity: record the SELECTED operator account label and this
    # attempt's exact configured target. Missing label is None (unknown) —
    # never a caller header, a bearer hash, or a label guessed from a token.
    from . import prospective_runtime

    prospective_runtime.set_selected_dispatch(
        request, _selected_dispatch(via, credential_source=account_label)
    )
    return bid, route_base_headers, {"bid": bid if probe_claimed else ""}


def _queue_wait_budget(
    request: web.Request, handler_start: float, body: bytes | None
) -> tuple[float | None, float | None]:
    """(max_wait, wait_deadline) — the queue-wait budget this request may spend.

    A held request (200 SSE committed, keepalive pings flowing) has no client
    idle timer to beat, which is the only reason the bound exists. It therefore
    waits until it is served or its client disconnects: every message is queued
    and answered as capacity frees (Pedro, 07/11/2026 — 126 held Pi turns/hour
    were being dropped at the 240 s bound while weekly pacing deferred them).
    An explicit bound still applies — a patience header (the client asked for a
    limit) or an inherited wait budget (a sibling tier is spending its own).
    """
    asked = _patience_bound(request.headers) is not None
    if (
        _stream_hold_wanted(request, body)
        and not asked
        and (config.WAIT_BUDGET_HEADER not in request.headers)
    ):
        return None, None
    max_wait = _effective_queue_max_wait(request.headers)
    return max_wait, None if max_wait is None else handler_start + max_wait


async def _expired_wait_budget_response(
    bid: str, cid: str, path: str, max_wait: float, finish_probe: Callable[..., None]
) -> web.Response:
    """The upstream tier already spent the whole wait budget; don't park."""
    queue_mode, hard_max = _effective_admission(bid)
    limiter = await _get_bearer_limiter(bid, queue_mode, hard_max)
    finish_probe(success=False)
    return _queue_wait_timeout_response(bid, cid, path, limiter, max_wait)


async def _pre_dispatch_retry_after(
    *,
    bid: str,
    headers: dict[str, str],
    path: str,
    retry_after_remaining: float,
    source: str,
    finish_probe: _FinishProbe,
    release_on_reroute: bool,
    try_reroute: _TryReroute,
    wait_alternate: _WaitAlternate,
    reroute: _Reroute,
) -> tuple[str, dict[str, str], web.Response | None, str]:
    """Answer an armed Retry-After for a bearer this request may not dispatch on.

    Returns (bid, headers, response, action): ``action`` is ``"reroute"``
    (re-enter the gate with the returned route), ``"answer"`` (send
    ``response``) or ``"proceed"`` (no fast-fail fired — the caller decides
    whether to park on the bearer's own window or to dispatch).

    ``release_on_reroute`` is the one site difference: the standalone
    pre-dispatch check releases the held probe lease before handing the request
    back to routing, the probe gate itself does not (its guard means no lease on
    this bearer is being given up).
    """
    rerouted = try_reroute(bid, retry_after_remaining, source)
    if rerouted is not None:
        if release_on_reroute:
            finish_probe(success=False)
        return rerouted[0], rerouted[1], None, "reroute"
    # No candidate MAY mean "every alternate is mid-probe", not "every
    # alternate is capped". Check before killing the turn.
    if await wait_alternate():
        new_bid, new_headers = reroute()
        return new_bid, new_headers, None, "reroute"
    fast_fail = _retry_after_fast_fail_response(bid, path, retry_after_remaining, source=source)
    if fast_fail is not None:
        return bid, headers, fast_fail, "answer"
    return bid, headers, None, "proceed"


async def _pre_dispatch_probe_gate(
    *,
    bid: str,
    headers: dict[str, str],
    path: str,
    cid: str,
    limiter: FairBearerLimiter,
    retry_after_remaining: float,
    probe_lease: dict[str, str],
    finish_probe: _FinishProbe,
    try_reroute: _TryReroute,
    wait_alternate: _WaitAlternate,
    reroute: _Reroute,
    wait_reval: _WaitReval,
) -> tuple[str, dict[str, str], web.Response | None, str]:
    """The gate for a Retry-After-blocked path with no lease on this bearer.

    An armed window reroutes, parks on an alternate's probe, fast-fails, or
    parks on the bearer's own window; an unarmed one takes (or waits for) the
    half-open probe lease. Returns (bid, headers, response, action) with the
    same vocabulary as ``_pre_dispatch_retry_after`` plus ``"proceed"``.
    """
    if retry_after_remaining > 0:
        bid, headers, response, action = await _pre_dispatch_retry_after(
            bid=bid,
            headers=headers,
            path=path,
            retry_after_remaining=retry_after_remaining,
            source="pre-dispatch",
            finish_probe=finish_probe,
            release_on_reroute=False,
            try_reroute=try_reroute,
            wait_alternate=wait_alternate,
            reroute=reroute,
        )
        if action == "reroute":
            return bid, headers, None, "reroute"
        if action == "answer":
            finish_probe(success=False)
            return bid, headers, response, "answer"
        if not await wait_reval(limiter.wait_retry_after):
            return (
                bid,
                headers,
                _queue_wait_timeout_response(bid, cid, path, limiter, 0.0),
                "answer",
            )
        new_bid, new_headers = reroute()
        return new_bid, new_headers, None, "reroute"
    if limiter.try_begin_retry_probe():
        probe_lease["bid"] = bid
        return bid, headers, None, "proceed"
    if not limiter.retry_probe_required():
        return bid, headers, None, "proceed"
    if not limiter.retry_probe_inflight():
        # The deadline may have changed between the checks; retry routing
        # instead of dispatching without a lease.
        return bid, headers, None, "reroute"
    if not await wait_reval(limiter.wait_retry_probe):
        return bid, headers, _queue_wait_timeout_response(bid, cid, path, limiter, 0.0), "answer"
    new_bid, new_headers = reroute()
    return new_bid, new_headers, None, "reroute"


def _free_budget_gate(
    path: str,
    model: str,
    headers: dict[str, str],
) -> tuple[dict[str, str], web.Response, str] | None:
    """Pre-dispatch free-tier budget verdict, or ``None`` to continue.

    Free-tier budget consult BEFORE the slot phase (spec 335): a request that
    cannot be dispatched inside this window must fail fast here, not buy a 180 s
    queue wait first. Generation paths only — probes/health stay free, exactly
    as Retry-After pauses already do. No unit is claimed (that happens
    immediately before transport), and the refusal never reaches AIMD:
    admission is upstream of pushback by construction.

    Lifted out of ``_pre_dispatch_gate`` (Sonar: cognitive complexity 18 > 15).
    """
    if not _retry_after_blocks_path(path):
        return None
    decision = _free_budget.admit(model)
    if decision.allowed:
        return None
    log(
        f"free-budget-refusal where=pre-dispatch path={path} model={model} "
        f"reason={decision.reason} retry_after={decision.retry_after_s} "
        f"budget={decision.budget_label} used={decision.used}/{decision.budget}"
    )
    return headers, decision.response, "answer"


async def _park_on_pre_dispatch_retry_after(
    *,
    limiter: FairBearerLimiter,
    bid: str,
    headers: dict[str, str],
    path: str,
    cid: str,
    retry_after_remaining: float,
    finish_probe: _FinishProbe,
    try_reroute: _TryReroute,
    wait_alternate: _WaitAlternate,
    reroute: _Reroute,
    wait_reval: _WaitReval,
) -> tuple[FairBearerLimiter, str, dict[str, str], web.Response | None, str]:
    """Answer an armed pre-dispatch Retry-After window for this route.

    The ``retry_after_remaining > 0`` branch of ``_pre_dispatch_gate``, lifted
    out for the same Sonar limit. A short pause need not arm the half-open probe
    gate: park here too, because falling through churns slots until
    ``_post_slot_recheck`` returns them.
    """
    bid, headers, response, action = await _pre_dispatch_retry_after(
        bid=bid,
        headers=headers,
        path=path,
        retry_after_remaining=retry_after_remaining,
        source="pre-dispatch",
        finish_probe=finish_probe,
        release_on_reroute=True,
        try_reroute=try_reroute,
        wait_alternate=wait_alternate,
        reroute=reroute,
    )
    if action == "reroute":
        return limiter, bid, headers, None, "reroute"
    if action == "answer":
        return limiter, bid, headers, response, "answer"
    if not await wait_reval(limiter.wait_retry_after):
        finish_probe(success=False)
        return (
            limiter,
            bid,
            headers,
            _queue_wait_timeout_response(bid, cid, path, limiter, 0.0),
            "answer",
        )
    # Recheck the gate with the same route/lease. Routing afresh while we own a
    # probe would overwrite its owner and wait on our own probe.
    return limiter, bid, headers, None, "reroute"


def _model_pause_response(seconds: float) -> web.Response:
    return web.Response(
        status=429,
        headers={"retry-after": str(max(1, math.ceil(seconds)))},
        text="Selected model subscription allowance is temporarily held; retry the same model.\n",
    )


async def _recheck_subscription_pause(limiter, model, headers, prospective) -> None:
    authorization = next(
        (value for name, value in headers.items() if name.lower() == "authorization"), ""
    )
    if (
        not _account_routing_enabled()
        or not authorization.startswith("Bearer ")
        or not model
        or not _meter_binding_allows(limiter.bearer_id)
    ):
        return
    if "x-api-key" in {name.lower() for name in headers}:
        return
    from . import accounts

    if not any(
        acct.get("bearer_id") == limiter.bearer_id
        and authorization == "Bearer " + str(acct.get("token", ""))
        for acct in accounts.routing_snapshot()
    ):
        return  # Caller-supplied Bearer API keys must never fund synthetic probes.

    async def send():
        payload = {
            "model": model,
            "max_tokens": 8,
            "system": [{"type": "text", "text": CLAUDE_CODE_SYSTEM_PROMPT}],
            "messages": [{"role": "user", "content": "Reply OK."}],
        }
        if model.startswith("claude-fable-"):
            payload.update(max_tokens=64, thinking={"type": "adaptive"})
            payload["output_config"] = {"effort": "low"}
        probe_headers = {
            "authorization": authorization,
            "anthropic-version": "2023-06-01",
            "anthropic-beta": "oauth-2025-04-20",
            "content-type": CONTENT_TYPE_JSON,
        }
        return await _post_internal_probe_headers(
            prospective,
            config.UPSTREAM.rstrip("/") + MESSAGES_PATH,
            probe_headers,
            payload,
            aiohttp.ClientTimeout(total=config.UPSTREAM_HEALTH_TIMEOUT),
        )

    try:
        meta = await _model_retry.recheck(limiter, model, send)
        if meta:
            await _apply_unified(
                limiter.bearer_id,
                bearer_state.setdefault(limiter.bearer_id, {}),
                limiter,
                meta,
                model=model,
            )
    except Exception as exc:
        log(
            f"subscription-recheck bid={limiter.bearer_id} "
            f"result=inconclusive type={type(exc).__name__}"
        )


async def _pre_dispatch_gate(
    *,
    path: str,
    cid: str,
    bid: str,
    headers: dict[str, str],
    model: str = "",
    probe_lease: dict[str, str],
    finish_probe: _FinishProbe,
    try_reroute: _TryReroute,
    wait_alternate: _WaitAlternate,
    reroute: _Reroute,
    wait_reval: _WaitReval,
    meter_wait_bounded: bool,
    prospective: ProbeProspective | None = None,
) -> tuple[FairBearerLimiter | None, str, dict[str, str], web.Response | None, str]:
    """The pre-dispatch admission gate: Retry-After, then half-open probe ownership.

    Returns (limiter, bid, headers, response, action): ``"proceed"`` hands the
    caller the limiter for the slot phase, ``"answer"`` means send
    ``response``, ``"reroute"`` re-enters this gate with the returned route.
    """
    queue_mode, hard_max = _effective_admission(bid)
    limiter = await _get_bearer_limiter(bid, queue_mode, hard_max)
    if _retry_after_blocks_path(path):
        refusal = await _minimax.prepare(bid, limiter)
        if refusal is not None:
            finish_probe(success=False)
            return limiter, bid, headers, refusal, "answer"
    refusal = _free_budget_gate(path, model, headers)
    if refusal is not None:
        refusal_headers, refusal_response, refusal_action = refusal
        return limiter, bid, refusal_headers, refusal_response, refusal_action
    if not _meter_binding_allows(bid):
        # A fresh sibling may be temporarily unselectable while its cold probe
        # runs. Reuse the bounded alternate-probe wait before refusing this
        # credential; never dispatch it using a sibling's meter. Release only
        # the probe lease owned by this request.
        if probe_lease["bid"] == bid:
            finish_probe(success=False)
        if meter_wait_bounded and await wait_alternate():
            new_bid, new_headers = reroute()
            return limiter, new_bid, new_headers, None, "reroute"
        return limiter, bid, headers, _meter_refusal_response(bid, path), "answer"
    if _retry_after_blocks_path(path):
        if not await wait_reval(
            lambda: _recheck_subscription_pause(limiter, model, headers, prospective)
        ):
            finish_probe(success=False)
            return (
                limiter,
                bid,
                headers,
                _queue_wait_timeout_response(bid, cid, path, limiter, 0.0),
                "answer",
            )
        scoped_wait = _model_retry.scoped_remaining(bid, model)
        if scoped_wait > 0:
            alternate = try_reroute(bid, scoped_wait, "model-pre-dispatch")
            if alternate is not None:
                finish_probe(success=False)
                return limiter, alternate[0], alternate[1], None, "reroute"
            return limiter, bid, headers, _model_pause_response(scoped_wait), "answer"
    retry_after_remaining = _retry_after_remaining_for_path(limiter, path)
    if (
        _retry_after_blocks_path(path)
        and limiter.retry_probe_required()
        and probe_lease["bid"] != bid
    ):
        bid, headers, response, action = await _pre_dispatch_probe_gate(
            bid=bid,
            headers=headers,
            path=path,
            cid=cid,
            limiter=limiter,
            retry_after_remaining=retry_after_remaining,
            probe_lease=probe_lease,
            finish_probe=finish_probe,
            try_reroute=try_reroute,
            wait_alternate=wait_alternate,
            reroute=reroute,
            wait_reval=wait_reval,
        )
        return limiter, bid, headers, response, action
    if retry_after_remaining > 0:
        return await _park_on_pre_dispatch_retry_after(
            limiter=limiter,
            bid=bid,
            headers=headers,
            path=path,
            cid=cid,
            retry_after_remaining=retry_after_remaining,
            finish_probe=finish_probe,
            try_reroute=try_reroute,
            wait_alternate=wait_alternate,
            reroute=reroute,
            wait_reval=wait_reval,
        )
    # Same escape as the probe gate above; unlike that branch this one is
    # reachable holding a lease on `bid`, which wait_for_alternate_probe refuses
    # to park on (see its docstring — that way lies a lease cycle).
    return limiter, bid, headers, None, "proceed"


def _slot_remaining_wait(wait_deadline: float | None) -> float | None:
    """This request's remaining queue-wait budget; None = unbounded."""
    if wait_deadline is None:
        return None
    return wait_deadline - time.time()


async def _post_slot_recheck(
    *,
    request: web.Request,
    headers: dict[str, str],
    attempt: _Attempt,
    held: _FairSlotContext,
    req_max_tokens: int | None,
    limiter: FairBearerLimiter,
    counters: _Counters,
    probe_lease: dict[str, str],
    try_reroute: _TryReroute,
) -> tuple[str, dict[str, str], web.Response | None, bool]:
    """Re-check routing and probe state with the slot held.

    Returns (bid, headers, response, give_back): ``give_back`` True means hand
    the slot back and re-enter the pre-dispatch gate — this request must never
    wait on, or dispatch to, a half-open bearer from inside a slot.

    The request's route facts come back out of ``attempt.context`` (this
    attempt recorded them when it started) rather than as five more arguments.
    """
    bid = str(attempt.context.get("bid", ""))
    path = str(attempt.context.get("path", ""))
    cid = str(attempt.context.get("cid", ""))
    via = str(attempt.context.get("via", ""))
    model_label = str(attempt.context.get("model", ""))
    if _request_disconnected(request):
        return bid, headers, _record_closed_before_dispatch(path, "post-queue", attempt), False
    refusal = _minimax.queued_refusal(bid)
    if refusal is not None:
        attempt.final_status = refusal.status
        attempt.aimd_owned = True
        attempt.local_meter_refused = True
        return bid, headers, refusal, False
    # held.priority is the EFFECTIVE lane (reserve 0 or a mid-wait
    # retune can demote) — log that, not the requested one.
    _log_request_start(request, path, bid, cid, via, model_label, req_max_tokens, held.priority)
    # A bearer can cross its 5h/7d target while this request is parked in its
    # local fair queue. Re-run account routing from the original auth headers
    # before surfacing a stale 429.
    scoped_wait = _model_retry.scoped_remaining(bid, model_label)
    if _retry_after_blocks_path(path) and scoped_wait > 0:
        rerouted = try_reroute(bid, scoped_wait, "model-post-slot")
        if rerouted is not None:
            counters.exit_inflight(0)
            return rerouted[0], rerouted[1], None, True
        attempt.final_status = 429
        attempt.aimd_owned = True  # Local quota refusal is not upstream congestion.
        return bid, headers, _model_pause_response(scoped_wait), False
    retry_after_remaining = _retry_after_remaining_for_path(limiter, path)
    if retry_after_remaining > 0:
        rerouted = try_reroute(bid, retry_after_remaining, "post-slot")
        if rerouted is not None:
            counters.exit_inflight(0)
            return rerouted[0], rerouted[1], None, True
        # Honor any outstanding upstream Retry-After for this bearer
        # before we dispatch — don't spin a request against a
        # known-closed window.
        fast_fail = _retry_after_fast_fail_response(
            bid, path, retry_after_remaining, source="post-slot"
        )
        if fast_fail is not None:
            attempt.final_status = fast_fail.status
            return bid, headers, fast_fail, False
    if (
        _retry_after_blocks_path(path)
        and limiter.retry_probe_required()
        and probe_lease["bid"] != bid
    ):
        # State changed while this request was queued. Give the
        # slot back and re-enter the pre-queue gate; never wait
        # on or dispatch a half-open bearer from inside a slot.
        counters.exit_inflight(0)
        return bid, headers, None, True
    retry_after_remaining = _retry_after_remaining_for_path(limiter, path)
    if retry_after_remaining > 0:
        # A concurrent response can arm Retry-After after the
        # post-slot snapshot above. Give this slot back and
        # re-enter the deadline-bounded routing/probe gate;
        # never sleep on Retry-After while counted inflight.
        counters.exit_inflight(0)
        return bid, headers, None, True
    if _request_disconnected(request):
        return bid, headers, _record_closed_before_dispatch(path, "pre-dispatch", attempt), False
    return bid, headers, None, False


_QUEUE_WAIT_EXCEEDED_TEXT = (
    "proxy queue wait exceeded; slots saturated — retrying will re-enter the fair queue\n"
)
_DEFER_HOLD_KEY = "throttle_deferral_hold"
_DEFER_PING_CAP_MS = 15_000


class _DeferralHold:
    """A 200 text/event-stream response committed BEFORE a queue or pacing wait.

    The keepalive emitter pings it while the request waits. ``stop`` is
    idempotent: it ends the emitter (awaited, so no ping can interleave with
    the terminal event) and drops the active-hold gauge exactly once.
    """

    __slots__ = ("sse", "task", "bid", "open", "status")

    def __init__(
        self, sse: web.StreamResponse, task: asyncio.Task, bid: str, status: dict[str, str | int]
    ) -> None:
        self.sse = sse
        self.task = task
        self.bid = bid
        self.open = True
        self.status = status

    async def stop(self) -> None:
        if self.open:
            self.open = False
            state["keepalive_holds_active"] = max(0, int(state["keepalive_holds_active"]) - 1)
        await _keepalive_cancel_emitter(self.task, self.bid)


def _stream_hold_wanted(request: web.Request, body: bytes | None) -> bool:
    """Stream the wait only for streaming requests that opted in (or knob on)."""
    if not _is_streaming_body(body):
        return False
    return config.STREAM_HOLD_ON_DEFER or config.PATIENCE_HEADER in request.headers


async def _open_deferral_hold(
    request: web.Request, bid: str, *, reason: str = "queue"
) -> _DeferralHold:
    """Commit the 200 SSE and start pings, then park the hold on the request."""
    sse = web.StreamResponse(
        status=200, headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"}
    )
    await sse.prepare(request)
    interval_ms = min(config.KEEPALIVE_INTERVAL_MS, _DEFER_PING_CAP_MS)
    owner = asyncio.current_task()
    status: dict[str, str | int] = {
        "version": 1,
        "source": "throttler-gateway",
        "state": "waiting",
        "reason": reason,
        "next_check_ms": interval_ms,
    }
    task = asyncio.create_task(
        _emit_keepalive_frames(
            sse, interval_ms, on_disconnect=owner.cancel if owner else None, queue_status=status
        )
    )
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    state["keepalive_holds_active"] = int(state["keepalive_holds_active"]) + 1
    hold = _DeferralHold(sse, task, bid, status)
    request[_DEFER_HOLD_KEY] = hold
    log(f"deferral-hold-open bid={bid} path={request.path} interval_ms={interval_ms}")
    return hold


async def _hold_deferral(
    request: web.Request,
    bid: str,
    poll: Callable[[], int | None],
    max_wait: float | None,
) -> web.StreamResponse | None:
    """Hold a streaming request while ``poll`` reports a deferral.

    Returns ``None`` once the deferral clears (the hold stays on the request
    for the queue dispatch). Expiry remains fail-closed: waiting must never
    bypass pacing or hard account eligibility. Sequential pacing/share waits
    reuse the same committed SSE response and spend one end-to-end budget.
    """
    hold = request.get(_DEFER_HOLD_KEY)
    if hold is None:
        hold = await _open_deferral_hold(request, bid, reason="weekly_pacing")
    hold.status["reason"] = "weekly_pacing"
    # None = a held request without a client-asked bound: wait for capacity.
    deadline = None if max_wait is None else time.monotonic() + max_wait
    while True:
        retry_after = poll()
        if retry_after is None:
            return None
        if _request_disconnected(request):
            await hold.stop()
            log(f"deferral-hold-client-gone bid={bid} path={request.path}")
            return hold.sse
        remaining = math.inf if deadline is None else deadline - time.monotonic()
        if remaining <= 0:
            budget = max_wait
            await hold.stop()
            await _emit_sse_error_terminal(hold.sse, _QUEUE_WAIT_EXCEEDED_TEXT)
            log(f"deferral-hold-expired bid={bid} path={request.path} budget_s={budget:g}")
            return hold.sse
        delay = min(remaining, max(0.5, min(float(retry_after), 15.0)))
        hold.status["next_check_ms"] = max(0, int(delay * 1000))
        await asyncio.sleep(delay)


async def _dispatch_into_hold(
    *,
    request: web.Request,
    hold: _DeferralHold,
    headers: dict[str, str],
    body: bytes | None,
    target: tuple[str, aiohttp.ClientTimeout, str],
    bid: str,
    cid: str,
    model: str,
    model_label: str,
    limiter: FairBearerLimiter,
    counters: _Counters,
    wait_deadline: float | None,
) -> web.StreamResponse:
    """Dispatch an admitted request inside its committed hold (existing retry path)."""
    path = request.match_info.get("path", "")
    url, client_timeout, via = target
    t0 = time.time()
    attempt = _attempt_for_request(request, bid, cid, via, model_label)
    attempt.started_at = t0
    try:
        while True:
            if _request_disconnected(request):
                # The wait is unbounded for a held request, so the client may be
                # long gone by the time a slot frees: never spend quota on it.
                await hold.stop()
                attempt.final_status = 499
                attempt.response = hold.sse
                return hold.sse
            if wait_deadline is not None and time.time() >= wait_deadline:
                await hold.stop()
                await _emit_sse_error_terminal(hold.sse, _QUEUE_WAIT_EXCEEDED_TEXT)
                attempt.final_status = 503
                attempt.response = hold.sse
                return hold.sse
            hold.status["reason"] = (
                "retry_after" if limiter.retry_after_remaining() > 0 else "queue"
            )
            await _keepalive_wait_out_retry_after(limiter, wait_deadline)
            terminal = await _keepalive_one_attempt(
                request=request,
                headers=dict(headers),
                body=body,
                url=url,
                client_timeout=client_timeout,
                via=via,
                wait_deadline=wait_deadline,
                sse_resp=hold.sse,
                attempt=attempt,
                bid=bid,
                path=path,
                limiter=limiter,
                cancel_keepalive=hold.stop,
            )
            if terminal is not None:
                return terminal
    finally:
        await hold.stop()
        await _finalize(
            counters,
            bid,
            limiter,
            bearer_state[bid],
            attempt,
            t0,
            model,
            model_label,
            request,
            path,
        )


async def _run_slot(
    *,
    request: web.Request,
    cid: str,
    bid: str,
    headers: dict[str, str],
    body: bytes | None,
    target: tuple[str, aiohttp.ClientTimeout, str],
    model: str,
    priority_hint: tuple[int | None, bool],
    limiter: FairBearerLimiter,
    probe_lease: dict[str, str],
    wait_deadline: float | None,
    try_reroute: _TryReroute,
    parked_left: set[str] | None = None,
    incoming_bid: str = "",
) -> tuple[str, dict[str, str], web.Response | None, bool]:
    """Acquire the fair-queue slot and run one dispatch attempt end to end.

    While parked in the queue, the request leaves (once per account, tracked
    in ``parked_left``) when ``_parked_closed_for`` says its account stays
    closed past the hold bound and a sibling would take it now; the caller's
    pre-dispatch gate then re-routes it. Nothing has been sent upstream yet.

    Returns (bid, headers, response, reroute): a reroute means the slot was
    given back and the caller must re-enter the pre-dispatch gate with the
    returned route — it has already run its own finalize. Every other exit
    answers with ``response`` and finalizes in the inner ``finally``. The queue
    rollback, client-hold release and terminal probe release run here, once per
    slot attempt.
    """
    path = request.match_info.get("path", "")
    url, client_timeout, via = target
    model_label = model or "unknown"
    req_max_tokens, is_priority = priority_hint
    bstate = bearer_state[bid]
    slot_max_wait = _slot_remaining_wait(wait_deadline)
    if slot_max_wait is not None and slot_max_wait <= 0.0:
        _finish_retry_probe(probe_lease, success=False)
        # Before registration: an expired budget must not create a
        # client entry no terminal path would ever prune (Codex BLOCK
        # on PR #217).
        return bid, headers, _queue_wait_timeout_response(bid, cid, path, limiter, 0.0), False
    cstate = bstate["clients"].setdefault(cid, {"queued": 0, "inflight": 0, "served": 0})
    counters = _Counters(bid, cid, bstate, cstate)

    if limiter.queue_enabled:
        counters.enqueue(request, path)
    else:
        log(
            f"queue-bypass method={request.method} path=/{path} bid={bid} "
            f"cid={cid} inflight={state['inflight']} queue_mode={config.QUEUE_MODE}"
        )

    rerouted = False
    if request.get(_DEFER_HOLD_KEY) is None and _stream_hold_wanted(request, body):
        await _open_deferral_hold(request, bid)
    hold = request.get(_DEFER_HOLD_KEY)
    if hold is not None:
        hold.status.update(
            reason="queue", next_check_ms=min(config.KEEPALIVE_INTERVAL_MS, _DEFER_PING_CAP_MS)
        )
    wait_mark = _QueueWaitMark(patient=_patience_bound(request.headers) is not None)
    leave_when = None
    verdict: dict[str, float | str] = {}
    if parked_left is not None:

        def leave_when() -> bool:
            if bid not in parked_left:
                moved = _parked_closed_for(
                    bid, incoming_bid, model=model, max_tokens=req_max_tokens
                )
                if moved is not None:
                    verdict.update(kind="move")
                    return True
            # No sibling would take it: end it as a new arrival would be (priority exempt).
            ended = None if is_priority else _parked_terminal_for(limiter, bid, path, model)
            if ended is None:
                return False
            verdict.update(kind="terminal", closed=ended)
            return True

    try:
        async with limiter.slot(
            cid,
            priority=is_priority,
            max_wait=slot_max_wait,
            project=_project_of(request.headers),
            leave_when=leave_when,
        ) as held:
            wait_mark.end(served=True)
            counters.dequeue()
            counters.enter_inflight()
            hold = request.get(_DEFER_HOLD_KEY)
            if hold is not None:
                if probe_lease["bid"] == bid:
                    set_success_headers_callback(
                        request, lambda: _finish_retry_probe(probe_lease, success=True)
                    )
                held_response = await _dispatch_into_hold(
                    request=request,
                    hold=hold,
                    headers=headers,
                    body=body,
                    target=target,
                    bid=bid,
                    cid=cid,
                    model=model,
                    model_label=model_label,
                    limiter=limiter,
                    counters=counters,
                    wait_deadline=wait_deadline,
                )
                return bid, headers, held_response, False
            t0 = time.time()
            attempt = _attempt_for_request(request, bid, cid, via, model_label)
            attempt.started_at = t0
            try:
                bid, headers, response, give_back = await _post_slot_recheck(
                    attempt=attempt,
                    held=held,
                    request=request,
                    headers=headers,
                    req_max_tokens=req_max_tokens,
                    limiter=limiter,
                    counters=counters,
                    probe_lease=probe_lease,
                    try_reroute=try_reroute,
                )
                if give_back:
                    rerouted = True
                    return bid, headers, None, True
                if response is not None:
                    return bid, headers, response, False
                try:
                    forwarded = await _forward_with_retry(
                        request,
                        headers,
                        body,
                        path,
                        via,
                        url,
                        client_timeout,
                        attempt,
                        bid,
                        limiter,
                        # Deadline (not a snapshot): every central attempt re-stamps
                        # the REMAINING budget, so pushback sleeps between retries
                        # keep eating it instead of re-granting central a full
                        # window (Codex round-2 BLOCKER on PR #83).
                        wait_deadline=wait_deadline,
                        on_success_headers=(
                            (lambda: _finish_retry_probe(probe_lease, success=True))
                            if probe_lease["bid"] == bid
                            else None
                        ),
                    )
                    return bid, headers, forwarded, False
                except _RetryAfterArmed:
                    # The bearer we dispatched on answered with a Retry-After
                    # too long to hold. Record the attempt (this is a REAL
                    # upstream 429, so it must hit metrics/AIMD), release the
                    # probe lease so the pre-dispatch gate below is reachable,
                    # then re-enter routing. Setting `rerouted` suppresses the
                    # finally-block finalize we just ran ourselves.
                    await _finalize(
                        counters,
                        bid,
                        limiter,
                        bstate,
                        attempt,
                        t0,
                        model,
                        model_label,
                        request,
                        path,
                    )
                    _finish_retry_probe(probe_lease, success=False)
                    rerouted = True
                    return bid, headers, None, True
            finally:
                if not rerouted:
                    try:
                        await _finalize(
                            counters,
                            bid,
                            limiter,
                            bstate,
                            attempt,
                            t0,
                            model,
                            model_label,
                            request,
                            path,
                        )
                    finally:
                        if probe_lease["bid"] == bid:
                            _finish_retry_probe(
                                probe_lease, success=200 <= attempt.final_status < 300
                            )
    except QueueLeft:
        # Gave the queue position back before any slot was held (the limiter
        # rolled the entry back); nothing reached upstream, so re-routing
        # cannot send this request twice.
        counters.dequeue()
        _finish_retry_probe(probe_lease, success=False)
        assert parked_left is not None
        if verdict.get("kind") == "terminal":
            return (
                bid,
                headers,
                _parked_terminal_response(bid, cid, path, float(verdict["closed"])),
                False,
            )
        parked_left.add(bid)
        closed = _parked_closed_for(bid, incoming_bid, model=model, max_tokens=req_max_tokens)
        log(
            f"parked-reroute from={bid} cid={cid} path=/{path} "
            f"closed_s={math.ceil(closed or 0.0)} reason=account_closed_past_hold_bound"
        )
        return bid, headers, None, True
    except QueueWaitTimeout as queue_timeout:
        # No slot within the wait bound: answer 503 while the client's
        # transport is still open (the limiter already rolled its queue entry
        # back via acquire's cancellation path, or never parked the request
        # at all when the depth was already undrainable; no release is owed).
        counters.dequeue()
        _finish_retry_probe(probe_lease, success=False)
        return (
            bid,
            headers,
            _queue_wait_timeout_response(
                bid, cid, path, limiter, slot_max_wait or 0.0, timeout=queue_timeout
            ),
            False,
        )
    finally:
        wait_mark.end(served=False)
        # PR #575 B1 fix: if we got cancelled between incrementing `queued`
        # and the inner `async with limiter.slot()` body decrementing it,
        # roll back the queue counter so it doesn't leak forever and starve
        # the /__throttle/health gauge.
        if counters.queued_incremented:
            counters.dequeue()
            log(f"queue-leak-rollback bid={bid} cid={cid} (cancelled before slot dispatch)")
        counters.release_client_hold()
        _finish_retry_probe(probe_lease, success=False)


async def handler(request: web.Request) -> web.StreamResponse:
    """Entry point; releases an observe-mode points reservation however the request ends."""
    try:
        return await _handler_held(request)
    finally:
        _points_release(request)


async def _handler_held(request: web.Request) -> web.StreamResponse:
    """Run the request core, then keep any committed hold valid.

    Once a deferral hold has committed its 200 SSE, no other status can be sent.
    A non-SSE answer from the core is therefore delivered as the hold's terminal
    SSE error event, carrying the same text, and the hold closes exactly once.
    """
    try:
        response = await _handler_core(request)
    except BaseException:
        hold = request.get(_DEFER_HOLD_KEY)
        if hold is not None:
            await hold.stop()
        raise
    hold = request.get(_DEFER_HOLD_KEY)
    if hold is None or response is hold.sse:
        return response
    await hold.stop()
    text = getattr(response, "text", None) or "proxy request ended before dispatch\n"
    await _emit_sse_error_terminal(hold.sse, text.strip())
    return hold.sse


# Read-only inspection surfaces: everything under /__throttle/* plus /metrics.
# They are registered ABOVE the catch-all in main(), so a registered one never
# reaches this handler. One that is not registered — an env-gated view with its
# flag off — used to fall through into the forwarding path and be refused by the
# weekly-pacing brake: measured 04/11/2026, `GET /__throttle/consumers` answered
# "weekly pacing: every account is ahead of schedule", i.e. the instrument that
# reports who is consuming the lane was itself throttled. Route CLASS, not a
# path allowlist, so a future read-only endpoint cannot inherit the bug.
_INSPECTION_PREFIX = "__throttle"
_INSPECTION_PATHS = frozenset({"metrics"})


def _is_read_only_inspection(request: web.Request, path: str) -> bool:
    """True for GET/HEAD on the inspection route class, registered or not."""
    if request.method not in ("GET", "HEAD"):
        return False
    if path in _INSPECTION_PATHS:
        return True
    return path == _INSPECTION_PREFIX or path.startswith(f"{_INSPECTION_PREFIX}/")


def _unmatched_inspection_response(path: str) -> web.Response:
    """Answer an unclaimed inspection path locally: never paced, never forwarded."""
    return web.Response(
        status=404,
        text=f"unknown inspection endpoint: /{path}\n",
        content_type="text/plain",
    )


async def _handler_core(request: web.Request) -> web.StreamResponse:
    """Request core behind ``handler``: quiesce gate + liveness claim BEFORE any await.

    The claim is synchronous, so a request that passed the gate is counted from
    the first instant it exists server-side — even while its body is still
    uploading and no queued/inflight counter tracks it yet — until the
    guaranteed finally below runs (returns, errors and cancellation alike).
    This is what makes quiesce-then-drain race-free: the drain counters cannot
    read zero while an admitted request is alive.
    """
    if _admission_gate_closed():
        # Quiesced window: refuse before reading the body or touching any
        # limiter/queue state — existing work is already past this line.
        return _admission_closed_response()
    state["admitted_holds"] = int(state.get("admitted_holds", 0)) + 1
    try:
        if request.method == "GET" and _is_oauth_telemetry_path(request.match_info.get("path", "")):
            return await _oauth_telemetry_serve(request)
        return await _serve(request)
    finally:
        state["admitted_holds"] = max(0, int(state.get("admitted_holds", 0)) - 1)


async def _serve(request: web.Request) -> web.StreamResponse:
    """Main reverse-proxy handler: queue, forward (with retry), and stream back.

    Acquires a per-bearer fair slot, picks central-or-direct upstream, forwards
    the request, streams the response, and on the way out applies AIMD feedback,
    publishes metrics and parses SSE usage.

    The phases are named helpers: ``_forward_headers`` / ``_read_forward_body`` /
    ``_model_and_priority`` (preflight), ``_claim_route`` (route + probe claim),
    ``_pre_dispatch_gate`` (Retry-After + probe gate), ``_run_slot`` →
    ``_dispatch_in_slot`` → ``_post_slot_recheck`` (admission, dispatch,
    finalize). The revalidation closures below stay here as thin delegators:
    they hold this request's mutable route (``bid`` / ``headers`` /
    ``probe_lease`` / ``seen_retry_after_bids``) while their bodies live in
    module-level helpers.
    """
    handler_start = time.time()
    path = request.match_info.get("path", "")
    if _is_read_only_inspection(request, path):
        # An inspection route that no resource claimed (feature flag off) must
        # answer locally: pacing it makes the observability surface the outage,
        # and forwarding it would send an internal path upstream.
        return _unmatched_inspection_response(path)
    auth_refusal = _minimax.auth_refusal(request.headers)
    if auth_refusal is not None:
        return auth_refusal
    headers = _forward_headers(request)
    bid = _bearer_id(request.headers)
    cid = _client_id(request)
    wproject = _weekly_project_of(request.headers)
    url, client_timeout, via = pick_target(path, request.query_string)
    body, early_response = await _read_forward_body(request, path, bid, cid, via)
    if early_response is not None:
        return early_response
    model, model_label, req_max_tokens, _req_has_tools, is_priority, synthetic_response = (
        _model_and_priority(request, path, body)
    )
    if synthetic_response is not None:
        return synthetic_response
    early_response = _pre_queue_disconnect_response(request, path, bid, cid, via, model_label)
    if early_response is not None:
        return early_response
    early_response = _fleet_budget_response(request)
    if early_response is not None:
        return early_response
    if request.method == "POST" and MESSAGES_SUBPATH in path:
        # Before any queue, limiter or upstream work: a refused summary costs nothing.
        early_response = _summary_breaker.gate(request, body, model)
        if early_response is not None:
            return early_response
        _session_affinity.begin_request(body, model)
    body = _shrink_forward_body(request, body, path, model_label, headers)
    max_wait, wait_deadline = _queue_wait_budget(request, handler_start, body)
    _points_observe_admit(request, is_priority, model=model, max_tokens=req_max_tokens)
    paced_retry_after = _weekly_pacing_defer(is_priority, model=model, max_tokens=req_max_tokens)
    if paced_retry_after is not None:
        if not _stream_hold_wanted(request, body):
            return _weekly_pacing_response(paced_retry_after)
        terminal = await _hold_deferral(
            request,
            bid,
            lambda: _weekly_pacing_defer(is_priority, model=model, max_tokens=req_max_tokens),
            _slot_remaining_wait(wait_deadline),
        )
        if terminal is not None:
            return terminal
    share_retry_after = _weekly_share_defer(wproject, is_priority)
    if share_retry_after is not None:
        if not _stream_hold_wanted(request, body):
            return _weekly_pacing_response(
                share_retry_after,
                "client over its weekly share while the fleet is ahead",
                verdict="client_share",
            )
        terminal = await _hold_deferral(
            request,
            bid,
            lambda: _weekly_share_defer(wproject, is_priority),
            _slot_remaining_wait(wait_deadline),
        )
        if terminal is not None:
            return terminal
    incoming_bid = bid
    bid, route_base_headers, probe_lease = _claim_route(
        request, path, headers, bid, model, req_max_tokens, via
    )

    _minimax.bind_probe_lease(request, probe_lease)

    def finish_probe(*, success: bool) -> None:
        _finish_retry_probe(probe_lease, success=success)

    # Cancellation can land at any await after the synchronous route+claim.
    # The task callback is a final safety net; normal exits release eagerly.
    handler_task = asyncio.current_task()
    if handler_task is not None:
        handler_task.add_done_callback(lambda _task: finish_probe(success=False))

    if max_wait is not None and max_wait <= 0.0:
        # The upstream tier already spent the whole wait budget; don't park.
        return await _expired_wait_budget_response(bid, cid, path, max_wait, finish_probe)

    seen_retry_after_bids = {bid}

    def reroute_after_revalidation() -> tuple[str, dict[str, str]]:
        nonlocal bid, headers
        bid, headers = _reroute_from_base(
            route_base_headers,
            incoming_bid,
            probe_lease,
            seen_retry_after_bids,
            request=request,
            path=path,
            model=model,
            req_max_tokens=req_max_tokens,
            via=via,
        )
        return bid, headers

    async def wait_for_revalidation(waiter: Callable[[], Awaitable[None]]) -> bool:
        # A probe gate precedes slot admission; it must not be a silent wait.
        # Only real upstream success settles the lease, never this SSE 200.
        if request.get(_DEFER_HOLD_KEY) is None and _stream_hold_wanted(request, body):
            await _open_deferral_hold(request, bid, reason="retry_after")
        return await _wait_for_revalidation(waiter, wait_deadline)

    def try_retry_after_reroute(
        current_bid: str, remaining: float, source: str
    ) -> tuple[str, dict[str, str]] | None:
        return _try_retry_after_reroute(
            route_base_headers,
            incoming_bid,
            current_bid,
            seen_retry_after_bids,
            method=request.method,
            path=path,
            model=model,
            max_tokens=req_max_tokens,
            cid=cid,
            retry_after_remaining=remaining,
            source=source,
            request=request,
            via=via,
        )

    probe_waited: set[str] = set()
    parked_left: set[str] = set()

    async def wait_for_alternate_probe() -> bool:
        return await _wait_for_alternate_probe(
            bid=bid,
            cid=cid,
            path=path,
            probe_lease=probe_lease,
            probe_waited=probe_waited,
            wait_reval=wait_for_revalidation,
        )

    while True:
        limiter, bid, headers, response, action = await _pre_dispatch_gate(
            path=path,
            cid=cid,
            bid=bid,
            headers=headers,
            model=model_label,
            probe_lease=probe_lease,
            finish_probe=finish_probe,
            try_reroute=try_retry_after_reroute,
            wait_alternate=wait_for_alternate_probe,
            reroute=reroute_after_revalidation,
            wait_reval=wait_for_revalidation,
            meter_wait_bounded=wait_deadline is not None,
            prospective=_app_probe(request.app),
        )
        if action == "answer":
            assert response is not None
            return response
        if action == "reroute":
            continue
        assert limiter is not None
        bid, headers, response, reroute = await _run_slot(
            request=request,
            cid=cid,
            bid=bid,
            headers=headers,
            body=body,
            target=(url, client_timeout, via),
            model=model,
            priority_hint=(req_max_tokens, is_priority),
            limiter=limiter,
            probe_lease=probe_lease,
            wait_deadline=wait_deadline,
            try_reroute=try_retry_after_reroute,
            parked_left=parked_left,
            incoming_bid=incoming_bid,
        )
        if reroute:
            continue
        assert response is not None
        return response


async def _check_upstream_egress() -> tuple[bool, str]:
    try:
        parsed = urlsplit(config.UPSTREAM)
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return False, "invalid upstream URL"
    if parsed.scheme not in {"http", "https"} or not host:
        return False, "invalid upstream URL"
    loop = asyncio.get_running_loop()
    try:
        await asyncio.wait_for(
            loop.getaddrinfo(host, port, type=socket.SOCK_STREAM),
            timeout=config.UPSTREAM_HEALTH_TIMEOUT,
        )
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
    return True, ""


async def _refresh_upstream_egress() -> None:
    """Refresh the cached egress verdict without blocking the health route.

    The longer background deadline tolerates slow container DNS without
    weakening the failure signal: a timeout still replaces the cached verdict.
    """
    ok, error = await _check_upstream_egress()
    state["upstream_egress_ok"] = ok
    state["upstream_egress_error"] = error
    state["upstream_egress_last_check"] = time.time()


async def _upstream_egress_loop() -> None:
    """Continuously refresh the cached upstream egress verdict."""
    while True:
        probe_failed = True
        try:
            await _refresh_upstream_egress()
            probe_failed = not bool(state["upstream_egress_ok"])
        except Exception as exc:
            log(f"upstream egress probe error: {exc!r}")
        interval = max(1.0, config.UPSTREAM_HEALTH_INTERVAL)
        await asyncio.sleep(min(interval, 5.0) if probe_failed else interval)


class _OffReservation:
    """Transparent no-op reservation for genuinely-unconfigured deployments."""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def handoff(self):
        return None


class ProbeProspective:
    """Explicit runtime injection for request-less internal probe seams.

    Lifecycle rule (mandatory): any owner of an enabled (observe/strict)
    ProspectiveRuntime MUST inject it here with a SelectedDispatch carrying
    internal_probe=True; None is legal ONLY for genuinely unconfigured
    deployments. Internal probes are NEVER defaulted to off while the main
    runtime is enabled. Strict mode refuses internal probes at the bridge (no
    probe carve-out is invented) and the seams map that local refusal to
    LOCAL INCONCLUSIVE — never a credential verdict.
    """

    __slots__ = ("runtime", "selected")

    def __init__(self, runtime, selected) -> None:
        if not getattr(selected, "internal_probe", False):
            raise ValueError("probe dispatch must carry internal_probe=True")
        self.runtime = runtime
        self.selected = selected

    def reserve(self, final_body: bytes):
        if self.runtime is None:
            return _OffReservation()
        return self.runtime.reserve(self.selected, final_body)


def _app_probe(app: web.Application) -> ProbeProspective:
    from .prospective_runtime import RUNTIME_KEY, SelectedDispatch

    # Strict excludes probes regardless of source: no invented credential or
    # allowance. Observe records unknown. Off retains the existing wire path.
    return ProbeProspective(
        app.get(RUNTIME_KEY),
        SelectedDispatch(None, config.UPSTREAM, "direct", True),
    )


async def _post_internal_probe(prospective, url, headers, payload, client_timeout):
    status, body, _ = await _post_internal_probe_headers(
        prospective, url, headers, payload, client_timeout
    )
    return status, body


async def _post_internal_probe_headers(prospective, url, headers, payload, client_timeout):
    """Reserve the serialized body once, then retain sent debt through the reply."""
    final_bytes = json.dumps(payload).encode()
    probe = prospective or ProbeProspective(None, _unconfigured_probe_dispatch())
    from .credit_egress import reject_owned_probe

    reject_owned_probe(probe.selected, headers)
    async with (
        aiohttp.ClientSession(timeout=client_timeout) as session,
        probe.reserve(final_bytes) as permit,
    ):
        permit.handoff()
        async with session.post(
            url, headers=headers, data=final_bytes, allow_redirects=False
        ) as response:
            return response.status, await response.read(), _extract_ratelimit(response.headers)


async def _probe_upstream_auth_once(*, prospective: ProbeProspective | None = None) -> None:
    """Ask the upstream whether this lane's own key is still accepted.

    A ``max_tokens: 1`` message against ``{UPSTREAM}/v1/messages``. 401/403
    closes the lane; a 2xx reopens it ONLY when the body is a real Anthropic
    message. Everything else — 400 on a wrong model id, 429, 5xx, a timeout —
    is INCONCLUSIVE and leaves the verdict untouched: a probe that cannot
    answer must not manufacture one.

    The strict success check is not paranoia. ``api.moonshot.ai/v1/models``
    answers **200** with a ``url.not_found`` body, so a status-only probe would
    have reopened a lane whose key is dead.
    """
    candidate = _api_key_candidate(config.AUTH_PROBE_MODEL)
    if candidate is None or not config.AUTH_PROBE_MODEL:
        return
    url = config.UPSTREAM.rstrip("/") + MESSAGES_PATH
    timeout = aiohttp.ClientTimeout(total=config.UPSTREAM_HEALTH_TIMEOUT)
    headers = {
        "authorization": f"Bearer {candidate['token']}",
        "x-api-key": str(candidate["token"]),
        "anthropic-version": "2023-06-01",
        "content-type": CONTENT_TYPE_JSON,
    }
    payload = {
        "model": config.AUTH_PROBE_MODEL,
        "max_tokens": 1,
        "messages": [{"role": "user", "content": "."}],
    }
    from .prospective_runtime import LocalProspectiveRefusal

    try:
        status, body = await _post_internal_probe(prospective, url, headers, payload, timeout)
        if 200 <= status < 300:
            # Only a real completion body reopens the lane (see docstring).
            if _is_anthropic_message(body):
                note_upstream_auth(status)
        else:
            # Only credential/billing verdicts affect authentication state.
            note_upstream_auth(status, body)
    except LocalProspectiveRefusal:
        # LOCAL INCONCLUSIVE: a local policy refusal is not a credential
        # verdict — no note_upstream_auth (never quarantine a valid
        # credential), no fabricated probe budget, no verdict change.
        log("auth-probe result=inconclusive reason=local-prospective-refusal")
        return


def _unconfigured_probe_dispatch():
    """Honest unknown identity for a genuinely-unconfigured deployment."""
    from .prospective_runtime import SelectedDispatch

    return SelectedDispatch(
        credential_source=None, endpoint=None, topology="direct", internal_probe=True
    )


def _is_anthropic_message(body: bytes) -> bool:
    """True only for a real ``{"type": "message", ...}`` completion body."""
    try:
        payload = json.loads(body[:8192].decode("utf-8", "replace"))
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("type") == "message"


# Ceiling for the auth probe's failure backoff. The verdict feeds lane
# selection, so an unreachable upstream must not be probed harder than this —
# but it must still be re-probed, because it is also how a recovered lane is
# noticed at all.
_AUTH_PROBE_MAX_BACKOFF_S = 1800.0
# Doublings allowed before the ceiling applies (30s base → ~16 min at 5).
_AUTH_PROBE_BACKOFF_STEPS = 6


def _auth_probe_delay(failures: int) -> float:
    """Seconds to wait before the next auth probe.

    `AUTH_PROBE_INTERVAL_S` is a healthy-lane cadence, and the loop used it on
    every path — so a probe that could never answer was repeated at full rate
    forever and logged on every attempt. Measured on the usage-endpoint sibling
    of this loop on 19/09/2026: 739 consecutive failures at a flat 91.5 s, four
    journal lines each. The same shape, one `log()` removed.

    A failed probe is re-tried at 2x, 4x, 8x … the base up to
    `_AUTH_PROBE_MAX_BACKOFF_S`; a probe that returns a verdict resets it.
    """
    base = max(30.0, config.AUTH_PROBE_INTERVAL_S)
    if failures <= 0:
        return base
    steps = min(failures - 1, _AUTH_PROBE_BACKOFF_STEPS)
    return min(base * (2**steps), _AUTH_PROBE_MAX_BACKOFF_S)


async def _upstream_auth_loop(*, prospective: ProbeProspective | None = None) -> None:
    """Refresh the credential verdict on a slow timer. Key-owning lanes only."""
    failures = 0
    while True:
        try:
            await _probe_upstream_auth_once(prospective=prospective)
        except Exception as exc:  # inconclusive: network/TLS/timeout
            failures += 1
            # Log on the first failure and then only on each doubling: an
            # upstream that is down for a day is one fact, not 2,880 of them.
            if failures & (failures - 1) == 0:
                log(f"upstream auth probe error: {exc!r} (consecutive failures: {failures})")
        else:
            failures = 0
        await asyncio.sleep(_auth_probe_delay(failures))


async def _upstream_auth_context(app: web.Application):
    if not (_api_key_routing_enabled() and config.AUTH_PROBE_INTERVAL_S > 0):
        yield
        return
    task = asyncio.create_task(_upstream_auth_loop(prospective=_app_probe(app)))
    yield
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


def _touch_credential_check(bid: str) -> None:
    cred = _bearer_credential(bid)
    if cred:
        cred["last_checked"] = time.time()


async def _credential_recheck_one(
    bid: str, token: str, *, prospective: ProbeProspective | None = None
) -> None:
    """One synthetic ``max_tokens: 1`` message on a quarantined account's own token."""
    if not _meter_binding_allows(bid):
        # Keep quarantine and normal probe cadence; no synthetic quota spend.
        _touch_credential_check(bid)
        return
    url = config.UPSTREAM.rstrip("/") + MESSAGES_PATH
    timeout = aiohttp.ClientTimeout(total=config.UPSTREAM_HEALTH_TIMEOUT)
    headers = {
        "authorization": f"Bearer {token}",
        "anthropic-version": "2023-06-01",
        # Subscription (OAuth) bearers are what this lane carries. Measured
        # 04/08/2026 that the upstream answers identically with and without this
        # header, but a real client sends it, so the probe should too.
        "anthropic-beta": "oauth-2025-04-20",
        "content-type": CONTENT_TYPE_JSON,
    }
    payload = {
        "model": config.CREDENTIAL_RECHECK_MODEL,
        "max_tokens": 1,
        # REQUIRED, not decoration: an OAuth bearer is refused with a masked 429
        # unless the FIRST system block is this exact string (see
        # `_is_oauth_entitlement_refusal`). Without it a recovered account could
        # never clear quarantine on a premium recheck model — the probe would
        # 429 forever and `_touch_credential_check` would keep it dead (Codex
        # adversarial review, finding 5).
        "system": [{"type": "text", "text": CLAUDE_CODE_SYSTEM_PROMPT}],
        "messages": [{"role": "user", "content": "."}],
    }
    from .prospective_runtime import LocalProspectiveRefusal

    try:
        status, body = await _post_internal_probe(prospective, url, headers, payload, timeout)
    except LocalProspectiveRefusal:
        # LOCAL INCONCLUSIVE — local policy, not a credential verdict: the
        # quarantine is never touched by it and no probe budget is fabricated.
        # Cadence touch only, matching every other inconclusive outcome.
        log(f"credential-recheck bid={bid} result=inconclusive reason=local-refusal")
        _touch_credential_check(bid)
        return
    except Exception as exc:  # network/TLS/timeout — inconclusive, stay dead
        log(f"credential-recheck bid={bid} result=error err={exc!r}")
        _touch_credential_check(bid)
        return
    bstate = config.bearer_state.get(bid)
    if 200 <= status < 300 and _is_anthropic_message(body):
        if not isinstance(bstate, dict):
            bstate = config.bearer_state.setdefault(bid, {})
        _clear_bearer_credential(bid, bstate)
        return
    _touch_credential_check(bid)
    log(f"credential-recheck bid={bid} result=still-dead status={status}")


async def _credential_recheck_once(*, prospective: ProbeProspective | None = None) -> None:
    """Re-test every quarantined account. Recovery must not need a restart.

    Quarantine without a recovery path is a trap: a dead account receives no
    traffic, so it can never produce the success that would clear it, and an
    organization re-enabling OAuth would go unnoticed indefinitely. The probe is
    deliberately SYNTHETIC — one token, off the limiter, never a client's turn.
    That distinction is the whole point of the feature: the half-open retry probe
    it replaces spent real requests to learn the same thing.

    Only a real Anthropic message body reopens an account (same strictness as
    ``_probe_upstream_auth_once``, and for the same reason). A 429, a 5xx or a
    timeout is inconclusive and leaves the quarantine untouched.
    """
    if config.CREDENTIAL_RECHECK_S <= 0 or not config.CREDENTIAL_RECHECK_MODEL:
        return
    from . import accounts

    now = time.time()
    due: list[tuple[str, str]] = []
    for acct in accounts.routing_snapshot(now):
        bid = acct.get("bearer_id")
        token = acct.get("token")
        if not isinstance(bid, str) or not isinstance(token, str) or not token:
            continue
        cred = _bearer_credential(bid)
        if cred.get("ok") is not False:
            continue
        last = cred.get("last_checked")
        last_checked = float(last) if isinstance(last, (int, float)) else 0.0
        if now - last_checked < config.CREDENTIAL_RECHECK_S:
            continue
        due.append((bid, token))
    for bid, token in due:
        await _credential_recheck_one(bid, token, prospective=prospective)


async def _credential_recheck_loop(*, prospective: ProbeProspective | None = None) -> None:
    while True:
        try:
            await _credential_recheck_once(prospective=prospective)
        except Exception as exc:
            log(f"credential-recheck loop error: {exc!r}")
        await asyncio.sleep(max(30.0, config.CREDENTIAL_RECHECK_S))


async def _credential_recheck_context(app: web.Application):
    if config.CREDENTIAL_RECHECK_S <= 0 or not config.CREDENTIAL_RECHECK_MODEL:
        yield
        return
    task = asyncio.create_task(_credential_recheck_loop(prospective=_app_probe(app)))
    yield
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def _upstream_egress_context(_app: web.Application):
    task = asyncio.create_task(_upstream_egress_loop())
    yield
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


# FR-005 distinctness guard: last-warned collision signature, so the health
# poll (every ~5 s) emits ONE log line per distinct collision set instead of
# spamming. Empty = no collision currently warned. "emitted_sus" tracks the
# last verdict signature whose UNVERIFIED warning was actually logged —
# concurrent verifier tasks (different suspected keys) reaching the same
# still-suspected verdict must not both emit it (Codex re-verify MINOR).
_identity_warn_state: dict[str, str] = {"sig": "", "emitted_sus": ""}
# suspected-signature → in-flight verification task (verify-before-warn):
# dedupes the probe while health keeps polling the same suspicion.
_identity_verify_tasks: dict[str, asyncio.Task] = {}
# Gap before the second probe attempt of an unresolved suspicion. Module-level
# so tests can zero it.
_IDENTITY_VERIFY_RETRY_S = 5.0


def _account_identity_verdict() -> dict[str, object] | None:
    """Cheap cross-store identity verdict for the health surface (or None).

    Off the request hot path; each ``guard_email`` is a cache hit except on a
    credential rotation (then one small local read). Returns None when account
    routing/paths are unconfigured so the field stays invisible on the central
    tier. Never raises to the caller — health is load-bearing (invariant #4).
    """
    if not config.ACCOUNT_CRED_PATHS:
        return None
    from . import accounts

    view = []
    for acct in accounts.account_snapshot():
        email, verified = accounts.guard_email(acct["path"])
        view.append({"label": acct["label"], "email": email, "verified": verified})
    return accounts.identity_state(view)


def _identity_sig(verdict: dict[str, object]) -> str:
    """Debounce signature over BOTH verified and suspected collision sets."""
    dup = verdict.get("duplicates") or {}
    sus = verdict.get("suspected") or {}
    return ";".join(
        [f"dup:{email}={','.join(labels)}" for email, labels in sorted(dup.items())]
        + [f"sus:{email}={','.join(labels)}" for email, labels in sorted(sus.items())]
    )


def _emit_identity_warning(groups: dict[str, list[str]], verified: bool) -> None:
    """One collision log line; the unverified variant names its uncertainty."""
    detail = "; ".join(f"{'+'.join(labels)} → {email}" for email, labels in sorted(groups.items()))
    if verified:
        log(
            f"ACCOUNT COLLISION: credential stores share one account — {detail}. "
            "The same account in >1 store rotates one refresh-token family and mutually "
            "revokes it (09/07 outage). Give each store a DISTINCT account."
        )
    else:
        log(
            f"ACCOUNT COLLISION (unverified): credential stores may share one account — "
            f"{detail} — but the profile probe could not confirm it (dead token or "
            "throttled probe). The shared email may also be a stale .claude.json label "
            "(promote credential swap). Verify the stores before re-authing anything."
        )


def _verify_suspected_key(suspected: dict[str, list[str]]) -> str:
    return ";".join(f"{email}={','.join(labels)}" for email, labels in sorted(suspected.items()))


async def _probe_suspected_labels(flagged: set[str], paths: dict[str, str]) -> None:
    """Force-verify every flagged label the profile probe has not resolved yet.

    Two passes: the first promotes whatever the probe can resolve, the second
    re-checks after a short sleep for labels that were still mid-refresh.
    """
    from . import accounts

    for attempt in range(2):
        unresolved = [
            paths[lb]
            for lb in sorted(flagged)
            if lb in paths and not accounts.guard_email(paths[lb])[1]
        ]
        if not unresolved:
            break
        if attempt:
            await asyncio.sleep(_IDENTITY_VERIFY_RETRY_S)
        for path in unresolved:
            await accounts.force_verify_email(path)


def _warn_identity_probe_verdict(key: str, verdict: dict[str, object]) -> None:
    """Publish gauges and the debounced warnings for a fresh probe verdict."""
    duplicates = verdict.get("duplicates") or {}
    still_suspected = verdict.get("suspected") or {}
    M_ACCOUNT_COLLISIONS.set(sum(len(labels) for labels in duplicates.values()))
    M_ACCOUNT_SUSPECTED.set(sum(len(labels) for labels in still_suspected.values()))
    # Debounce against interleaved emitters (Codex MINOR): a health poll may
    # have already warned this verdict while we slept — only the verifier
    # warns unverified, so that branch is its own once-per-epoch emitter.
    new_sig = _identity_sig(verdict)
    changed = new_sig != _identity_warn_state["sig"]
    _identity_warn_state["sig"] = new_sig
    if duplicates and changed:
        _emit_identity_warning(duplicates, verified=True)
    if still_suspected:
        if _identity_warn_state["emitted_sus"] != new_sig:
            _identity_warn_state["emitted_sus"] = new_sig
            _emit_identity_warning(still_suspected, verified=False)
    else:
        # Resolved (verified or cleared): re-arm the unverified emitter so a
        # LATER re-suspicion (a real new transition) warns again.
        _identity_warn_state["emitted_sus"] = ""
        if not duplicates and changed:
            log(
                f"account-identity: suspected collision cleared by profile probe ({key})"
                " — stale .claude.json label (e.g. promote credential swap); stores"
                " verified distinct."
            )


async def _verify_suspected_identity(key: str, suspected: dict[str, list[str]]) -> None:
    """Probe the live tokens behind a SUSPECTED collision before alarming.

    A suspected group carries at least one email that is only a local
    ``.claude.json`` label. Probing ``/api/oauth/profile`` for the unverified
    members either dissolves the group (stale label — the 10/07 promote-swap
    false alarm held for ~2.6 h before this path existed), confirms a real
    verified collision (warn exactly as before), or fails (dead token — warn,
    flagged unverified, so the 09/07 dead-collision class stays detectable).
    """
    from . import accounts

    try:
        flagged = {label for labels in suspected.values() for label in labels}
        paths = {a["label"]: a["path"] for a in accounts.account_snapshot()}
        await _probe_suspected_labels(flagged, paths)
        _warn_identity_probe_verdict(key, _account_identity_verdict() or {})
    except Exception as exc:
        log(f"account-identity verification error (non-fatal): {exc!r}")


def _spawn_identity_verification(suspected: dict[str, list[str]]) -> None:
    key = _verify_suspected_key(suspected)
    task = _identity_verify_tasks.get(key)
    if task is not None and not task.done():
        return
    task = asyncio.create_task(_verify_suspected_identity(key, suspected))
    _identity_verify_tasks[key] = task

    def _cleanup(_t: asyncio.Task, key: str = key, task: asyncio.Task = task) -> None:
        # Pop only OUR entry: a stale done-callback firing after a same-key
        # respawn must not evict the newer live task (Codex MAJOR).
        if _identity_verify_tasks.get(key) is task:
            _identity_verify_tasks.pop(key, None)

    task.add_done_callback(_cleanup)


def _note_identity_collision(verdict: dict[str, object] | None) -> None:
    """Gauge + debounced warning on VERIFIED duplicates; probe suspected ones.

    Health must answer in <50 ms (invariant #4), so suspected groups are never
    probed inline — a background task verifies, then warns or clears.
    """
    duplicates = (verdict or {}).get("duplicates") or {}
    suspected = (verdict or {}).get("suspected") or {}
    M_ACCOUNT_COLLISIONS.set(sum(len(labels) for labels in duplicates.values()))
    M_ACCOUNT_SUSPECTED.set(sum(len(labels) for labels in suspected.values()))
    sig = _identity_sig(verdict or {})
    if sig == _identity_warn_state["sig"]:
        return
    _identity_warn_state["sig"] = sig
    if duplicates:
        _emit_identity_warning(duplicates, verified=True)
    if suspected:
        _spawn_identity_verification(suspected)


def _publish_brake_enabled() -> None:
    """Mirror the brake-armed state onto its gauge. Called from BOTH health()
    and metrics() (Codex MAJOR: health-only left a /metrics scrape stale until
    the first health poll)."""
    M_BRAKE_ENABLED.set(1 if UTILIZATION_TARGET > 0 else 0)


def _bearer_due_in(view: dict, now: float) -> list[float]:
    """Seconds until this bearer could serve again, per lock it currently holds.

    Two independent locks, so both are collected and the caller takes the min:
    an active ``Retry-After``, and a ``rejected`` window's reset. A window whose
    reset has already passed is a stale reading rather than a lock —
    ``unified_live_view`` has dropped it before we look.
    """
    due: list[float] = []
    limiter = view.get("limiter") or {}
    try:
        until = float(limiter.get("retry_after_until", 0) or 0)
    except (TypeError, ValueError):
        until = 0.0
    if until > now:
        due.append(until - now)
    live = _unified_live_view(view.get("unified") or {}, now)
    for suffix in ("_5h", "_7d"):
        if live.get(f"status{suffix}") != "rejected":
            continue
        reset = live.get(f"reset{suffix}")
        if isinstance(reset, (int, float)) and not isinstance(reset, bool) and float(reset) > now:
            due.append(float(reset) - now)
    return due


def _soonest_bearer_due(bearers: dict[str, dict], now: float) -> float:
    """When the lane could next serve — 0 when nothing is on a timed lock."""
    due = [d for view in bearers.values() for d in _bearer_due_in(view, now)]
    return round(min(due), 3) if due else 0.0


def _nonnegative_int(snapshot: dict, key: str) -> int | None:
    value = snapshot.get(key)
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _aggregate_drain(drains: list[object], bypass_bearers: int = 0) -> tuple[int, dict]:
    """Lane-wide queue-depth bound + the estimator inputs behind it.

    Depth sums across measured bearers, matching the ``slots``/``free``/
    ``queued`` sums beside it: an arrival may land on any of them. The
    published service time is the SLOWEST bearer's, with that bearer's
    provenance, because the slow one is what decides whether a queue drains.

    The horizon is the CONFIGURED ``THROTTLE_QUEUE_MAX_WAIT_S`` and the arrival
    is assumed to be a NEW client. A request that inherits a shorter end-to-end
    budget is judged against that shorter horizon on the hot path, so this is
    advisory capacity for the configured bound — ``max_wait_s`` states which
    horizon it describes, and a consumer with a tighter budget must scale it
    rather than read it as its own admission verdict.

    ``queue_admit_max_depth`` counts requests DISPATCHED AHEAD of an arrival,
    which under per-client round-robin is not the raw ``queued`` beside it: 100
    requests from one chatty client put a new arrival second in line, while the
    same 100 spread over 100 clients put it hundredth. Comparing the two
    directly reads a healthy lane as saturated, so ``ahead`` (a new client's
    rank right now) and ``admits_new_client`` (the direct answer) are published
    with it.

    With nothing measured (a freshly restarted process that has not seen a
    request yet) the bound comes from config, flagged ``source: config`` — a
    consumer must never read "0" and conclude the lane admits nothing.

    A bearer in ``off``/``observe`` mode has no queue and therefore no depth to
    admit against. It contributes ``bypass_bearers`` instead of a bound, and
    any bypass forces ``enforced: false`` — publishing a fair-queue number for
    a lane that never enforces one would be fabricated capacity.
    """
    valid = [
        d
        for d in drains
        if isinstance(d, dict)
        and isinstance(d.get("max_depth"), int)
        and not isinstance(d.get("max_depth"), bool)
        and isinstance(d.get("service_time_s"), int | float)
        and not isinstance(d.get("service_time_s"), bool)
    ]
    if not valid:
        cold = cold_drain_estimate()
        return cold.max_depth, {
            "service_time_s": cold.service_time_s,
            "samples": 0,
            "source": "bypass" if bypass_bearers else "config",
            "slots": cold.slots,
            "free": cold.free,
            "ahead": cold.ahead,
            "admits_new_client": True if bypass_bearers else cold.admits,
            "max_wait_s": cold.max_wait_s,
            "enforced": cold.enforced and not bypass_bearers,
            "bypass_bearers": bypass_bearers,
        }
    slowest = max(valid, key=lambda d: float(d["service_time_s"]))
    fair_source = str(slowest.get("source", "cold"))
    return sum(int(d["max_depth"]) for d in valid), {
        "service_time_s": float(slowest["service_time_s"]),
        "samples": sum(int(d.get("samples") or 0) for d in valid),
        # A mixed lane is a bypass lane: an arrival can land on the bearer that
        # never queues, so the queueing bearers' bound is not the lane's answer.
        "source": "bypass" if bypass_bearers else fair_source,
        "fair_source": fair_source,
        "slots": sum(int(d.get("slots") or 0) for d in valid),
        "free": sum(int(d.get("free") or 0) for d in valid),
        # `ahead` is a new client's round-robin rank on the WORST bearer; the
        # lane admits one if ANY bearer would take it (or a bypass bearer,
        # which never queues at all).
        "ahead": max(int(d.get("ahead") or 0) for d in valid),
        "admits_new_client": bool(bypass_bearers) or any(bool(d.get("admits")) for d in valid),
        "max_wait_s": float(slowest.get("max_wait_s", config.QUEUE_MAX_WAIT_S)),
        "enforced": bool(slowest.get("enforced", False)) and not bypass_bearers,
        "bypass_bearers": bypass_bearers,
    }


def _limiter_observation(bearers: dict[str, dict], bid: str, ok: bool) -> dict | None:
    """The bearer's limiter snapshot when it is a complete, testable observation.

    ``None`` covers every form of untestable: bearer unusable, no snapshot, or
    a snapshot without the ``queue_enabled`` flag. An untestable bearer never
    counts as measured, so it keeps the lane from claiming saturation.
    """
    if not ok:
        return None
    snapshot = bearers[bid].get("limiter")
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("queue_enabled"), bool):
        return None
    return snapshot


def _pool_reading(snapshot: dict) -> tuple[int, int, int, int] | None:
    """``(cap, total, reserve, depth)`` for a queue-enabled snapshot, or None.

    Incomplete when any field is absent/negative, and when ``reserve > total``
    (the reserve is carved out of inflight, so a larger reserve is untrustworthy).
    """
    cap = _nonnegative_int(snapshot, "max_concurrent")
    total = _nonnegative_int(snapshot, "inflight")
    reserve = _nonnegative_int(snapshot, "priority_inflight")
    depth = _nonnegative_int(snapshot, "queued_total")
    if cap is None or cap <= 0 or total is None or reserve is None or depth is None:
        return None
    if reserve > total:
        return None
    return cap, total, reserve, depth


def _lane_saturation(bearers: dict[str, dict], usable: dict[str, bool]) -> dict:
    """Whether every usable bearer's normal pool would park a new request.

    ``allow`` answers "is a window open". It does NOT answer whether a bounded
    one-shot starts now, and the two diverge exactly when the fleet is busiest.
    Measured 23/08/2026: this endpoint returned ``allow: true`` while all ten
    usable normal slots were occupied and five requests were queued, so Pi
    spawned ``claude -p`` children that blocked their seats for minutes.

    ``allow`` remains the ONLY go/no-go signal. This is a conservative parking
    hint: it becomes true only when EVERY usable bearer has a complete limiter
    snapshot and each normal pool would park. One free or unmeasured bearer
    keeps it false, avoiding the manufactured fleet refusal from 19/08.

    The priority reserve dispatches outside the normal pool: ``inflight``
    includes it, while ``max_concurrent`` does not. Match the limiter's own
    admission predicate (``limiter.normal_busy``) before comparing normal
    occupancy with the cap — at most the live reserve is subtracted, so
    retired holders from a lowered reserve count as normal occupancy. A
    non-empty normal queue also means a new normal request parks even if a slot
    has just freed, because dequeue is FIFO.
    """
    usable_count = sum(1 for ok in usable.values() if ok)
    measured_count = 0
    slots = normal_inflight = priority_inflight = queued = free = 0
    all_would_park = True
    drains: list[object] = []
    bypass_count = 0

    for bid, ok in usable.items():
        snapshot = _limiter_observation(bearers, bid, ok)
        if snapshot is None:
            continue

        # Queue mode off never parks a normal request. It is still a complete
        # observation, and therefore falsifies "every usable bearer parks".
        if snapshot["queue_enabled"] is False:
            measured_count += 1
            all_would_park = False
            bypass_count += 1
            continue

        reading = _pool_reading(snapshot)
        if reading is None:
            continue
        cap, total, reserve, depth = reading

        measured_count += 1
        drains.append(snapshot.get("drain"))
        normal = _limiter.normal_busy(total, reserve)
        bearer_free = max(0, cap - normal)
        slots += cap
        normal_inflight += normal
        priority_inflight += reserve
        queued += depth
        free += bearer_free
        if bearer_free > 0 and depth == 0:
            all_would_park = False

    measured = usable_count > 0 and measured_count == usable_count
    admit_max_depth, admit_inputs = _aggregate_drain(drains, bypass_count)
    return {
        "usable_bearers": usable_count,
        "measured_bearers": measured_count,
        "slots": slots,
        "normal_inflight": normal_inflight,
        "priority_inflight": priority_inflight,
        "queued": queued,
        "free": free,
        "measured": measured,
        "all_usable_bearers_would_park": measured and all_would_park,
        "queue_max_wait_s": float(config.QUEUE_MAX_WAIT_S),
        # Queue-DEPTH admission: the largest queue depth this lane can still
        # drain inside the configured wait bound, plus the estimator inputs, so
        # a consumer reads saturation instead of re-deriving it.
        "queue_admit_max_depth": admit_max_depth,
        "queue_admit": admit_inputs,
    }


def _drop_readless_unknown_bearers(bearers: dict[str, dict]) -> dict[str, dict]:
    """Exclude readless tokens that are not configured accounts when windows exist."""
    # A cancelled request leaves a readless bearer_state entry that bearer_usable
    # counts as usable; next to a 100% account it falsely keeps admission open.
    # Read account_snapshot only when a bearer meets conditions 1, 3 and 4.
    if not config.ACCOUNT_CRED_PATHS or not any(v.get("unified") for v in bearers.values()):
        return bearers
    readless = {bid for bid, v in bearers.items() if not v.get("unified")}
    if not readless:
        return bearers
    from . import accounts

    known = {acct.get("bearer_id") for acct in accounts.account_snapshot()}
    return {bid: v for bid, v in bearers.items() if bid in known or bid not in readless}


def _bearer_admissible(
    bid: str,
    view: Mapping[str, object],
    now: float,
    *,
    label_map: dict[str, str] | None = None,
    lanes_rows: list[dict] | None = None,
) -> bool:
    """Single per-bearer admission predicate shared by ``admission`` and ``health``.

    Window/Retry-After usability alone misses meter-binding refusals and restored
    credential quarantine. Pass ``label_map`` + ``lanes_rows`` from in-memory caches
    (as ``health`` does) to skip ``os.stat`` / lane-report disk reads entirely.
    """
    if not (_bearer_usable(dict(view), now) and not _bearer_credential_dead(bid)):
        return False
    if lanes_rows is None:
        return _meter_binding_allows(bid, now)
    if not config.METER_BINDINGS_VALID:
        return False
    bindings = config.METER_BINDINGS
    if not bindings:
        return not config.METER_BINDING_REQUIRED
    label = (label_map or {}).get(bid)
    lane_id = bindings.get(label) if label is not None else None
    if lane_id is None:
        return not config.METER_BINDING_REQUIRED
    if not lane_id:
        return False
    used = _lanes.meter_used_percent_in(lanes_rows, lane_id)
    return used is not None and 0.0 <= used < 100.0


def _health_bearer_admissible(bid: str, view: Mapping[str, object], now: float) -> bool | None:
    """Pure zero-I/O admissibility for ``health``; None = omit meter verdict.

    Window/credential refusals and config-policy refusals are always exact and
    pure. A meter verdict is stamped ONLY when the label cache is complete and
    ``lanes._cache`` sits inside ``view(now)``'s TTL window — the exact snapshot
    ``admission()`` reads. On a cold/expired cache we omit ``admissible`` instead
    of guessing False against a bearer ``admission`` can serve.
    """
    from . import accounts

    if not (_bearer_usable(dict(view), now) and not _bearer_credential_dead(bid)):
        return False
    if not config.METER_BINDINGS and not config.METER_BINDING_REQUIRED:
        return True
    if not config.METER_BINDINGS_VALID:
        return False
    label_map = accounts.cached_bearer_labels_complete()
    cached_lanes = _lanes.cached_view_fresh(now)
    if label_map is None or cached_lanes is None:
        return None
    return _bearer_admissible(
        bid,
        view,
        now,
        label_map=label_map,
        lanes_rows=cached_lanes.get("lanes") or [],
    )


def _warm_meter_caches_once(now: float | None = None) -> None:
    """Refresh lane and account-label caches off the request path (blocking I/O)."""
    from . import accounts

    if not config.METER_BINDINGS and not config.METER_BINDING_REQUIRED:
        return
    now = time.time() if now is None else now
    accounts.account_snapshot()
    _lanes.view(now)


async def _meter_cache_warm_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(_warm_meter_caches_once)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log(f"meter-cache warm loop error (non-fatal): {exc!r}")
        # Keep the 5 s TTL window continuously warm while meter bindings exist.
        await asyncio.sleep(min(1.0, max(0.1, _lanes.TTL_S / 4)))


async def _meter_cache_warm_context(_app: web.Application):
    try:
        await asyncio.to_thread(_warm_meter_caches_once)
    except Exception as exc:
        log(f"initial meter-cache warm error (non-fatal): {exc!r}")
    task = asyncio.create_task(_meter_cache_warm_loop())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def _admission_bearers() -> dict[str, dict]:
    """Live per-bearer views for admission, excluding the non-answerable slots."""
    bearers: dict[str, dict] = {}
    for bid, bstate in bearer_state.items():
        # `_anon` is the shared bypass slot for unauthenticated traffic
        # (health/metrics) and `api-key` is pay-go, not a subscription bearer.
        # Neither can answer the question this endpoint is asked.
        if bid in ("_anon", API_KEY_BEARER_ID):
            continue
        view = dict(bstate)
        lim = bearer_limiters.get(bid)
        if lim is not None:
            view["limiter"] = lim.snapshot()
        bearers[bid] = view
    return _drop_readless_unknown_bearers(bearers)


def _admission_verdict(
    allow: bool,
    bearers: dict[str, dict],
    serving: list[str],
    lane_open: bool,
    lane_detail: str,
) -> tuple[str, str]:
    """``(state, reason)`` for admission. ``capped`` only when nothing can serve.

    `capped` means no bearer can serve the next token — the only conclusive
    stop. A consumer may still queue behind it, but it must not pretend the
    lane is open. Anything else is `open`: a warning, a high-but-serving
    window and a paced bearer are all still serving.
    """
    if allow:
        return "open", f"{len(serving)}/{len(bearers)} bearers serving"
    if not bearers:
        return "capped", "no bearers observed yet"
    if not lane_open:
        return "capped", f"lane closed: {lane_detail}"
    return "capped", f"0/{len(bearers)} bearers serving"


# --- admission quiesce gate (race-free close-admission before a swap) ---
# Process-local and synchronous on the event loop: once quiesce() returns, EVERY
# subsequent handler entry refuses BEFORE any queue/limiter/body interaction, so
# an idle-gate observation can only converge (no new admits) and the SIGTERM
# window never cuts admitted work. Deliberately NOT an EDITABLE_KNOB: it must
# never persist across a restart (a fresh process is OPEN — exactly the rollback
# semantics) and must not reach overrides.json. The /__throttle/* routes stay
# live while closed so drain polling and reopen keep working.
# Every quiesce carries a lifetime (config.QUIESCE_DEFAULT_S / QUIESCE_MAX_S):
# a caller that dies before resume can no longer close the gateway for good.
_admission_closed = False
_admission_closed_since: float | None = None  # monotonic, first close of this window
_admission_deadline: float | None = None  # monotonic; None = no lifetime (tests only)
_quiesce_clock = time.monotonic


def _admission_gate_closed() -> bool:
    """Whether the quiesce gate refuses now; an expired lifetime reopens it here."""
    global _admission_closed, _admission_closed_since, _admission_deadline
    if not _admission_closed:
        return False
    if _admission_deadline is None or _quiesce_clock() < _admission_deadline:
        return True
    held = _quiesce_clock() - (_admission_closed_since or _admission_deadline)
    _admission_closed, _admission_closed_since, _admission_deadline = False, None, None
    log(f"admission-auto-resume held_s={held:.0f} (quiesce lifetime ended without resume)")
    return False


def _admission_remaining_s() -> float | None:
    """Seconds until a closed gate reopens by itself; None when open or unbounded."""
    if not _admission_gate_closed() or _admission_deadline is None:
        return None
    return max(0.0, _admission_deadline - _quiesce_clock())


def _admission_closed_response() -> web.Response:
    """Bounded refusal for the closed-admission window: new work is not admitted."""
    retry_after_s = max(1, int(config.QUEUE_TIMEOUT_RETRY_AFTER_S))
    remaining = _admission_remaining_s()
    if remaining is not None:
        # Never tell a client to wait past the moment the gate reopens.
        retry_after_s = max(1, min(retry_after_s, math.ceil(remaining)))
    log(f"admission-closed-refusal retry_after={retry_after_s}")
    return web.Response(
        status=503,
        headers={"retry-after": str(retry_after_s), "x-throttle-admission-closed": "1"},
        text="local policy: admission is quiesced; not accepting new work\n",
    )


def _quiesce_ttl(request: web.Request | None) -> float | None:
    """``?ttl_s=`` clamped to [1, QUIESCE_MAX_S]; absent → default; invalid → None."""
    raw = request.query.get("ttl_s") if request is not None else None
    if raw is None:
        return config.QUIESCE_DEFAULT_S
    try:
        ttl = float(raw)
    except ValueError:
        return None
    if not math.isfinite(ttl):
        return None
    return min(config.QUIESCE_MAX_S, max(1.0, ttl))


async def quiesce(request: web.Request | None) -> web.Response:
    """POST /__throttle/quiesce[?ttl_s=N] — close NEW admission atomically, for a while.

    Work already past the gate keeps running to completion; after this returns,
    no request can enter the admission path until resume OR the lifetime ends.
    This is the close-admission step that makes a subsequent drain convergent.
    A repeated quiesce may move the deadline, but never past QUIESCE_MAX_S from
    the first close of the current window.
    """
    global _admission_closed, _admission_closed_since, _admission_deadline
    ttl = _quiesce_ttl(request)
    if ttl is None:
        return web.json_response({"error": "ttl_s must be a finite number"}, status=400)
    now = _quiesce_clock()
    if not _admission_gate_closed() or _admission_closed_since is None:
        _admission_closed_since = now
    _admission_deadline = min(now + ttl, _admission_closed_since + config.QUIESCE_MAX_S)
    _admission_closed = True
    return web.json_response(
        {"admission": "closed", "expires_in_s": round(_admission_deadline - now, 3)}
    )


async def resume(_request: web.Request) -> web.Response:
    """POST /__throttle/resume — reopen admission (also the rollback path)."""
    global _admission_closed, _admission_closed_since, _admission_deadline
    _admission_closed, _admission_closed_since, _admission_deadline = False, None, None
    return web.json_response({"admission": "open"})


async def admission(_request: web.Request) -> web.Response:
    """GET /__throttle/admission — the authoritative "may a request be served now?".

    This exists because every consumer that re-derives the answer from
    ``/__throttle/health`` gets it wrong eventually, and each one gets it wrong
    differently. The proxy is the only component that actually knows: it holds
    the live unified windows, it applies ``Retry-After``, it pauses a
    ``rejected`` bearer, and it is the thing that would carry the request.

    Measured 19/08/2026, the cost of the duplicate: pi's own oracle refused
    every seat in the fleet for two hours with

        1/3 serving; 47f0b262 7d=76% 5h=38%; only serving bearer is warning

    while THIS proxy was serving that same bearer normally. ``allowed_warning``
    is a flag Anthropic raises long before a window is spent; the proxy has
    never treated it as a stop, because ``bearer_usable`` gates on an active
    retry-after, any live aggregate/5h/7d ``rejected`` status, or live
    utilization at 1.0 — never on ``allowed_warning``. The consumer had
    invented a stricter warning rule and then enforced it fleet-wide.

    So the verdict below is computed with the SAME predicates the hot path
    uses (``routing.bearer_usable`` / ``routing.lane_usable``), not a parallel
    copy. One owner for availability, which is the rule this repo already
    states for pacing.

    ``saturation`` is separate and never changes ``allow``. Its only verdict is
    a fail-open parking hint for bounded normal-pool one-shots, true only when
    every usable bearer has a complete snapshot and would queue the request.

    Cheap by construction (invariant #4 applies here too — a consumer polls
    this): it reads the same in-memory dicts ``health`` renders and does no
    I/O.
    """
    now = time.time()
    bearers = _admission_bearers()

    # Window/Retry-After capacity is insufficient when the credential itself
    # is quarantined. Use the same live+restored accessor as account routing;
    # otherwise a restart resurrects an org-dead bearer in admission only.
    usable = {bid: _bearer_admissible(bid, view, now) for bid, view in bearers.items()}
    serving = [bid for bid, ok in usable.items() if ok]
    lane_open, lane_detail = _lane_usable(
        {
            "upstream_egress_ok": bool(state["upstream_egress_ok"]),
            "upstream_auth_ok": state.get("upstream_auth_ok"),
            "bearers": bearers,
        },
        now,
    )

    # `capped` means no bearer can serve the next token — the only conclusive
    # stop. The verdict itself lives in `_admission_verdict`.
    closed = _admission_gate_closed()
    allow = bool(lane_open and serving and not closed)
    state_name, reason = _admission_verdict(allow, bearers, serving, lane_open, lane_detail)
    if closed:
        # Quiesced: the HANDLER gate (PR #298) ENFORCES closure at request level;
        # this verdict only REFLECTS it for the consumers that already read
        # `/__throttle/admission` (the ingress endpoint reader, routing URLs and
        # the shared limiter predicate) — those are NOT universal producer
        # coverage. Distinct state — never inferred from zero counts.
        state_name, reason = (
            "quiesced",
            "admission quiesced (POST /__throttle/quiesce); existing work continues",
        )

    # When nothing can serve, say WHEN — the soonest a paused bearer is due
    # back. A consumer that knows this can wait instead of refusing outright,
    # which is the difference between a pause and an outage.
    retry_after_s = 0.0 if allow else _soonest_bearer_due(bearers, now)
    saturation = _lane_saturation(bearers, usable)
    share_targets, weekly_aggregate = _weekly_share_health(bearers, usable, now)
    weekly_accounts = _weekly_accounts(now)

    # Additive typed contract so consumers (HIL advise, ingress, watchers) can
    # enforce mode, freshness and expiry instead of trusting `allow` alone.
    admission_mode = getattr(config, "ADMISSION_MODE", "enforce")
    max_age_s = float(getattr(config, "ADMISSION_MAX_AGE_S", 15.0))
    authoritative_mode = admission_mode in {"enforce", "fair", "reactive"}
    grants_capacity = bool(authoritative_mode and allow and state_name == "open")

    return web.json_response(
        {
            "allow": allow,
            "state": state_name,
            "status": state_name,
            "mode": admission_mode,
            "admission_mode": admission_mode,
            "observed_at": now,
            "max_age_s": max_age_s,
            "expires_at": now + max_age_s,
            "grants_capacity": grants_capacity,
            "reason": reason,
            "serving": len(serving),
            "total": len(bearers),
            "selected": serving[0] if serving else None,
            "retry_after_s": retry_after_s,
            "lane": {"open": lane_open, "detail": lane_detail},
            "saturation": saturation,
            "weekly_pacing": _weekly_pacing_view(weekly_accounts, now),
            "claude_reserve": reserve_observer.view(weekly_accounts, bearers, now),
            "points": _points_view(now),
            "weekly_pace_aggregate": weekly_aggregate,
            "bearers": {
                bid: {
                    "usable": ok,
                    "status_5h": (bearers[bid].get("unified") or {}).get("status_5h"),
                    "status_7d": (bearers[bid].get("unified") or {}).get("status_7d"),
                    "util_5h": (bearers[bid].get("unified") or {}).get("util_5h"),
                    "util_7d": (bearers[bid].get("unified") or {}).get("util_7d"),
                    "weekly_pace": _bearer_weekly_pace(bearers[bid], now),
                    "weekly_share_target": share_targets.get(bid),
                }
                for bid, ok in usable.items()
            },
        }
    )


async def health(_request: web.Request) -> web.Response:
    """GET /__throttle/health — fast JSON snapshot of proxy + per-bearer state."""
    from .prospective_runtime import get_runtime

    # Reflect status into the gauge for /metrics scrape; encoded as 1/0/-1.
    cs = state["central_status"]
    M_CENTRAL_STATUS.set({"up": 1, "down": 0}.get(cs, -1))
    # PR #573: zip limiter scheduler internals into the bearer view so
    # `curl /__throttle/health | jq '.bearers[].limiter.queued_per_client'`
    # surfaces starvation empirically without spelunking the process.
    bearers_view = {}
    health_now = time.time()
    for bid, bstate in bearer_state.items():
        view = dict(bstate)
        lim = bearer_limiters.get(bid)
        if lim is not None:
            view["limiter"] = lim.snapshot()
        bearers_view[bid] = view
    # A quarantine RESTORED from disk lives in `_restored_credentials`, not in
    # `bearer_state` — seeding it there would hand the hot path an entry with no
    # `clients` map. Routing reads both (see `_bearer_credential`), but health
    # rendered only `bearer_state`, so after a restart the `credential` row
    # silently vanished from the payload while the bearer stayed correctly
    # quarantined. That is not cosmetic: `claude-account-pick` gates its own
    # account choice on this exact field (NixOS #1634), so a restart left the
    # LAUNCH picker electing the dead account again while the proxy refused it.
    # Measured 05/08/2026 — `.bearers.<bid>.credential.ok` read `null` after a
    # restart and the picker went back to `pick=a`.
    for bid, cred in _restored_credentials.items():
        view = bearers_view.setdefault(bid, {})
        view.setdefault("credential", dict(cred))
    for bid, view in bearers_view.items():
        admissible = _health_bearer_admissible(bid, view, health_now)
        if admissible is not None:
            view["admissible"] = admissible
    upstream_egress_ok = bool(state["upstream_egress_ok"])
    upstream_egress_error = str(state["upstream_egress_error"])
    account_identity = None
    try:
        account_identity = _account_identity_verdict()
        _note_identity_collision(account_identity)
    except Exception as exc:
        # Health is load-bearing (invariant #4) — the identity guard must never
        # break it. Don't silently swallow (adversarial-review MEDIUM #2): a
        # recurring guard error should be visible, but health must still answer.
        log(f"account-identity guard error (non-fatal): {exc!r}")
        account_identity = None
    _publish_brake_enabled()
    body = {
        # What the PROCESS is actually running, resolved at import. Compare it
        # against the unit's ExecStart to catch an activated-but-not-restarted
        # service in one command instead of two (see __init__.__build__).
        "build": _build_identity,
        "version": _version,
        "inflight": state["inflight"],
        "queued": state["queued"],
        "queue": _queue_health(),
        "served": state["served"],
        # Streams currently parked in a keepalive-hold. Distinct from inflight:
        # a held request has already been answered 200 and is being kept alive
        # while the proxy retries behind it, so it is invisible to every other
        # counter here (spec 092 T003).
        "keepalive_holds_active": state["keepalive_holds_active"],
        "admitted_holds": state.get("admitted_holds", 0),
        "admission_closed": _admission_gate_closed(),
        "admission_closed_remaining_s": _admission_remaining_s(),
        "client_disconnects": state["client_disconnects"],
        "upstream_retries": state["upstream_retries"],
        "max_concurrent": config.MAX_CONCURRENT,
        "queue_mode": config.QUEUE_MODE,
        # Overrides that CONTRADICT the unit file. Empty is the healthy case; a
        # non-empty map is a knob the declared config does not actually control.
        "config_override_drift": config.override_drift(),
        "min_dispatch_gap_ms": int(config.MIN_DISPATCH_GAP_S * 1000),
        "upstream": config.UPSTREAM,
        "upstream_egress_ok": upstream_egress_ok,
        "upstream_egress_error": upstream_egress_error,
        "upstream_egress_last_check": state["upstream_egress_last_check"],
        # Credential verdict for a proxy-owns-key lane. null on a lane where
        # the CLIENT supplies the token — there is no lane-wide credential to
        # judge, and publishing True would be a claim nobody measured.
        "upstream_auth_ok": (
            bool(state["upstream_auth_ok"]) if _api_key_routing_enabled() else None
        ),
        "upstream_auth_error": state["upstream_auth_error"],
        "upstream_auth_last_check": state["upstream_auth_last_check"],
        "central_url": config.CENTRAL_URL,
        "central_status": cs,
        # FR-005: distinct-account guard — {collapsed,duplicates,suspected,
        # distinct,known} or null when unconfigured. duplicates non-empty ⇒ a
        # VERIFIED mutually-revoking same-account-in-two-stores collision (the
        # 09/07 outage). suspected non-empty ⇒ a shared email pending live-token
        # verification (a stale .claude.json label after a promote credential
        # swap looks identical until probed — the 10/07 false alarm).
        "account_identity": account_identity,
        "session_affinity": {"enabled": _session_affinity.enabled(), **_session_affinity.stats()},
        # Pane-19 gap: surface whether the 7d/5h utilization brake is armed.
        # enabled=false means accounts can march to a hard 1.0 lockout unbraked.
        "brake": {
            "enabled": UTILIZATION_TARGET > 0,
            "target": UTILIZATION_TARGET,
            "warn": UTILIZATION_WARN,
        },
        "api_key": {
            "enabled": _api_key_candidate() is not None,
            "routing": config.API_KEY_ROUTING_MODE,
            "label": config.API_KEY_LABEL,
            "max_concurrent": config.API_KEY_MAX_CONCURRENT,
            # 09/11 incident: the ceiling and the window's persisted spend.
            "usd_ceiling": config.API_KEY_USD_CEILING,
            "usd_window_s": config.API_KEY_USD_WINDOW_S,
            "usd_window_spend": _metered_spend.window_spend(
                config.API_KEY_SPEND_FILE, config.API_KEY_USD_WINDOW_S, time.time()
            ),
        },
        "central_last_check": state["central_last_check"],
        # PR #562/#573: per-bearer + per-client view so /__throttle/health
        # shows fleet parallelism + fair-RR queue depths in one glance.
        "bearers": bearers_view,
    }
    if _minimax.enabled():
        body["minimax_plan"] = _minimax.health()
    # Publish the Fable authority only on the dedicated provider-billed lane.
    if config.FABLE_PROVIDER_BILLING and getattr(_request, "app", None) is not None:
        body["fable_provider_billing_until"] = get_runtime(_request).provider_billing_until
    # Opt-in dashboard telemetry leaves the default health schema/size unchanged.
    # Bounded token counts only: no account identity, prompts or external I/O.
    if _request is not None and _request.query.get("telemetry") == "1":
        body["throughput"] = {
            "bucket_seconds": _history.RESOLUTION_S,
            "tokens": [[p.tok_out, p.tok_in] for p in _history.series()],
            # Additive sidecar keeps the published two-column buckets
            # schema-compatible: absent = fresh unknown (legacy sibling);
            # present (incl. 0) = measured fresh subset of tok_in.
            "tokens_fresh": [p.tok_in_fresh for p in _history.series()],
        }
    return web.json_response(body, status=200 if upstream_egress_ok else 503)


# ── GET /__throttle/statusline ──────────────────────────────────────────────
#
# A bounded PROJECTION of health for a per-render consumer (spec 205). Health
# answers everything an operator asks mid-incident and pays for it: measured
# 16/08/2026 it was 72,643 B, of which 84 % was the per-client topology map,
# growing ~131 B/min because ``clients`` is keyed by ephemeral TCP port. A
# terminal statusline redrawing at ~3 Hz on 20+ panes cannot poll that, so it
# reads its 5h/7d numbers out of its own session JSON instead — which describes
# the bearer the TUI LAUNCHED with, while account routing rewrites the upstream
# credential per request. The numbers on screen name the wrong account.
#
# This answers one sentence: WHICH account serves my next request, HOW FULL is
# its binding window, WHEN does it reset, and am I QUEUED or THROTTLED. Every
# field is a scalar; nothing here is sized by client count, bearer count, or
# request history (FR-003).
_STATUSLINE_SCHEMA = "statusline/1"
# Bypass slots, not accounts: ``_anon`` carries health/metrics traffic and
# ``api-key`` the proxy-owned key lane. Neither has unified windows, so both
# would rank as idle zero-utilization winners in any election (spec edge case).
_STATUSLINE_PSEUDO_BEARERS = frozenset({"_anon", "api-key"})


def _statusline_unified(bid: str) -> dict[str, object]:
    """The RAW stored unified snapshot for ``bid`` (may describe a dead window)."""
    bstate = config.bearer_state.get(bid)
    unified = bstate.get("unified") if isinstance(bstate, dict) else None
    return unified if isinstance(unified, dict) else {}


def _statusline_rejected(bid: str | None, now: float) -> bool:
    """Does ``bid`` hold a LIVE ``rejected`` window, in any of the three slots?

    Deliberately wider than ``account.status``, which reports only the BINDING
    window. A snapshot carrying ``representative_claim="five_hour"`` binds to 5h
    even while its 7d window is rejected at 1.0, so the published status reads
    ``allowed`` for an account the router scores ``math.inf`` and refuses to
    use. Reporting ``ok`` there is the same class of lie as rendering a dead
    window as capacity (adversarial review MAJOR).
    """
    if not bid:
        return False
    live = _unified_live_view(_statusline_unified(bid), now)
    return "rejected" in (live.get("status"), live.get("status_5h"), live.get("status_7d"))


def _statusline_bearer_usable(bid: str, now: float) -> bool:
    """Is ``bid`` routable right now — the same question ``fleet.usable`` counts.

    One definition, two callers (the fleet tally and the ``exhausted`` gate), so
    the headline state cannot contradict the counters printed beside it.
    """
    if _bearer_credential_dead(bid):
        return False
    view = {
        # ``bearer_usable`` reads a health-shaped dict; hand it the two fields
        # it gates on rather than the whole limiter snapshot.
        "limiter": {"retry_after_until": now + _bearer_retry_after_remaining(bid)},
        "unified": _statusline_unified(bid),
    }
    return bool(_bearer_usable(view, now))


def _statusline_best_observed(now: float) -> str | None:
    """Least-loaded bearer the proxy has actually seen, when no account is configured.

    The central tier and any local proxy without ``THROTTLE_ACCOUNT_CRED_PATHS``
    hold no credentials to rank, but they still serve a bearer whose windows the
    renderer wants. Ranks unblocked before blocked, then KNOWN utilization
    before unknown, then by live binding utilization.

    The unknown tier is load-bearing: a bearer the proxy has never read windows
    for has no utilization at all, and scoring that absence as ``0.0`` made it
    the cheapest candidate in the fleet — the same "no data reads as idle
    capacity" trap the pseudo-bearer and quarantine gates above already close
    (adversarial review MAJOR).
    """
    ranked: list[tuple[bool, bool, float, str]] = []
    # No snapshot, no list(): every helper below is a synchronous pure read and
    # the loop contains no await, so bearer_state cannot be mutated underneath
    # it. (An await would make this a "changed size during iteration" bug — if
    # one is ever added here, take the snapshot first.)
    for bid in config.bearer_state:
        if bid in _STATUSLINE_PSEUDO_BEARERS or _bearer_credential_dead(bid):
            continue
        blocked = _bearer_retry_after_remaining(bid) > 0 or _statusline_rejected(bid, now)
        util = _binding_utilization(_unified_live_view(_statusline_unified(bid), now))
        ranked.append((blocked, util is None, float(util or 0.0), bid))
    return min(ranked)[3] if ranked else None


def _statusline_elect(
    snapshot: list[dict[str, object]],
    now: float,
    model: str,
    incoming_bid: str = "",
    max_tokens: int | None = None,
) -> tuple[str | None, str | None, bool]:
    """``(bearer_id, label, route_decision)`` for the supplied context.

    ``bearer`` and ``max_tokens`` are optional at the HTTP surface because an
    old renderer may not know them. When supplied, both top-level credential
    routing and configured-account selection are shared with the real request
    path: explicit client keys, pay-go prefer/overflow, healthy unconfigured
    callers, retry probation, and token-size pacing all take the same branch.
    """
    from . import accounts

    selected, _dead_fallback = _account_route_decision(
        snapshot,
        incoming_bid,
        explicit_api_key=incoming_bid == "api-key",
        api_key=None if incoming_bid == "api-key" else _api_key_candidate(model),
        model=model,
        max_tokens=max_tokens,
        now=now,
        # Mirrors both real message-routing callers. The probation WRITE lives
        # in the hot-path caller, so projection remains read-only.
        allow_retry_probe=True,
    )
    selected_label = selected.get("label") if selected is not None else None
    bid = str(selected["bearer_id"]) if selected is not None else incoming_bid or None
    if bid is None:
        bid = _statusline_best_observed(now)
    if bid is None:
        return None, None, False
    # Label off the decision/snapshot already in hand. Only an observed bearer
    # outside both costs the cached label traversal.
    labels = {str(acct["bearer_id"]): acct.get("label") for acct in snapshot}
    label = selected_label or labels.get(bid) or accounts.bearer_labels().get(bid)
    # A best-observed fallback keeps credential-less tiers informative, but it
    # is not a route and therefore cannot suppress `exhausted` for a configured
    # fleet. A selected rewrite or preserved caller context is authoritative.
    route_decision = selected is not None or bool(incoming_bid)
    return bid, str(label) if label else None, route_decision


def _statusline_window(bid: str | None, now: float) -> dict[str, object]:
    """Binding-window reading for ``bid``, with dead windows dropped (FR-005/006).

    ``stale`` compares the RAW snapshot's binding window against the live view's.
    They differ exactly when the raw binding window's own reset epoch has already
    passed — the 31/07/2026 trap where a frozen ``rejected``/``util=1.0`` sample
    outlives the window it describes, and its mirror where a frozen ``allowed``
    0.0 reads as free capacity. So an emitted non-null ``reset`` is ALWAYS in the
    future, and ``stale`` is the renderer's cue that the number is unconfirmed.
    """
    raw = _statusline_unified(bid) if bid else {}
    live = _unified_live_view(raw, now)
    window = _binding_window(live)
    if window is None:
        # Every window dropped, or none ever observed: there is no reading to
        # confirm, which is the same thing a renderer must not trust.
        return {"window": None, "util": None, "status": None, "reset": None, "stale": True}
    suffix = "_5h" if window == "5h" else "_7d"
    util = _binding_utilization(live)
    reset = live.get(f"reset{suffix}")
    return {
        "window": window,
        # 4 decimals: the wire stays short and the precision still beats what a
        # gauge can resolve.
        "util": None if util is None else round(float(util), 4),
        "status": live.get(f"status{suffix}"),
        "reset": int(reset)
        if isinstance(reset, (int, float)) and not isinstance(reset, bool)
        else None,
        "stale": _binding_window(raw) != window,
    }


def _statusline_queue(bid: str | None, now: float) -> tuple[dict[str, int], int | None]:
    """``({depth, inflight, cap}, blocked_until)`` for the elected bearer.

    Reads the three limiter scalars directly instead of ``snapshot()``: that one
    also builds ``queued_per_client`` and ``rr_order``, both keyed by client.
    """
    lim = config.bearer_limiters.get(bid) if bid else None
    if lim is None:
        # No limiter allocated yet — nothing is queued, and the ceiling a first
        # request would meet is the configured one.
        return {"depth": 0, "inflight": 0, "cap": config.MAX_CONCURRENT}, None
    remaining = lim.retry_after_remaining()
    queue = {
        # Both lanes, matching what routing's load score weighs. A reserved
        # priority lane backed up behind long generations is a real wait;
        # counting only the fair queue reported depth 0 while callers waited.
        "depth": lim.queued_total + lim.priority_queued,
        "inflight": lim.inflight,
        "cap": lim.max_concurrent,
    }
    # Derived from the remaining seconds rather than the stored epoch so the
    # countdown is consistent with the ``now`` in this same payload.
    return queue, int(now + remaining) if remaining > 0 else None


def _statusline_fleet(snapshot: list[dict[str, object]], now: float) -> tuple[int, int]:
    """``(usable, configured)`` — is there anywhere else for traffic to go.

    ``configured`` is the parsed env spec, not a resolved-file count: it is the
    denominator the operator wrote down, and parsing it costs no I/O at all. A
    proxy with no accounts configured reports ``0/0`` rather than inventing a
    fleet out of whatever bearers happened to call — the central tier holds no
    credentials and should say so.
    """
    from . import accounts

    usable = sum(_statusline_bearer_usable(str(acct["bearer_id"]), now) for acct in snapshot)
    return usable, len(accounts.parse_spec(config.ACCOUNT_CRED_PATHS))


def _statusline_state(
    *,
    account: dict[str, object],
    depth: int,
    blocked_until: int | None,
    usable: int,
    configured: int,
    rejected: bool,
    elected_usable: bool,
) -> str:
    """First match wins, most severe first (FR-008).

    ``exhausted`` is gated on ``configured > 0`` so a freshly-started process
    that has served nothing yet reads ``ok``, not "every account is dead". It is
    ALSO gated on the elected bearer being unusable: the fleet tally counts only
    CONFIGURED accounts, while election can fall back to an unconfigured bearer
    the proxy has served — exactly what the router does when every configured
    account is budget-locked. Without that gate the payload announced
    ``exhausted`` beside a healthy account it had just named, during the one
    incident a human reads it (adversarial review MAJOR).
    """
    if not state["upstream_egress_ok"]:
        return "down"
    if configured > 0 and usable == 0 and not elected_usable:
        return "exhausted"
    if blocked_until is not None or rejected:
        return "throttled"
    if depth > 0:
        return "queued"
    util = account["util"]
    if account["status"] == "allowed_warning" or (
        UTILIZATION_WARN > 0 and isinstance(util, float) and util >= UTILIZATION_WARN
    ):
        return "warn"
    return "ok"


async def statusline(request: web.Request) -> web.Response:
    """GET /__throttle/statusline — bounded per-render projection of health.

    Always 200, including while upstream egress is down (FR-009): the state is
    in the body, because a shell renderer that gets a non-2xx has to fall into
    an error branch it cannot parse.
    """
    from . import accounts

    now = time.time()
    model = request.query.get("model", "")
    raw_bearer = request.query.get("bearer", "")
    incoming_bid = (
        raw_bearer if raw_bearer == "api-key" or re.fullmatch(r"[0-9a-f]{8}", raw_bearer) else ""
    )
    try:
        max_tokens = int(request.query["max_tokens"]) if "max_tokens" in request.query else None
    except ValueError:
        max_tokens = None
    if max_tokens is not None and max_tokens <= 0:
        max_tokens = None
    # ONE credential-cache traversal per request, shared by election and fleet
    # count. ``routing_snapshot`` hits the ``(mtime_ns, size)``-keyed cache: a
    # stat per configured account on the steady path and no parse. A file-change
    # cache miss remains synchronous and is explicitly recorded as residual risk.
    snapshot = accounts.routing_snapshot(now)
    bid, label, route_decision = _statusline_elect(snapshot, now, model, incoming_bid, max_tokens)
    account = _statusline_window(bid, now)
    queue, blocked_until = _statusline_queue(bid, now)
    usable, configured = _statusline_fleet(snapshot, now)
    level = _statusline_state(
        account=account,
        depth=queue["depth"],
        blocked_until=blocked_until,
        usable=usable,
        configured=configured,
        rejected=_statusline_rejected(bid, now),
        elected_usable=route_decision and bool(bid) and _statusline_bearer_usable(str(bid), now),
    )
    body = {
        "schema": _STATUSLINE_SCHEMA,
        "now": int(now),
        "state": level,
        "state_since_s": int(_history.level_since(level, now, track="statusline")),
        # Only the 8-hex OAuth hash (or fixed `api-key` pseudonym) and configured
        # short label — never a token, path, or email (invariant #2, FR-012).
        "account": {"label": label, "bearer": bid, **account},
        "queue": queue,
        "blocked_until": blocked_until,
        "fleet": {"usable": usable, "configured": configured},
        "queue_mode": config.QUEUE_MODE,
    }
    return web.json_response(body, headers={"Cache-Control": "no-store"})


async def metrics(
    _request: web.Request,
) -> web.Response:
    """GET /metrics — Prometheus scrape endpoint."""
    M_INFLIGHT.set(state["inflight"])
    M_QUEUED.set(state["queued"])
    cs = state["central_status"]
    M_CENTRAL_STATUS.set({"up": 1, "down": 0}.get(cs, -1))
    _publish_brake_enabled()
    # aiohttp rejects charset in content_type kwarg → set full type via headers.
    return web.Response(
        body=generate_latest(REGISTRY),
        headers={"Content-Type": CONTENT_TYPE_LATEST},
    )


async def root_probe(
    request: web.Request,
) -> web.Response:
    """GET/HEAD / — local connectivity probe, never forwarded upstream."""
    if request.method == "HEAD":
        return web.Response(status=200)
    return web.Response(text="anthropic-throttle-proxy\n")


def _systemd_listen_sockets() -> list[socket.socket]:
    """Return socket-activation FDs passed by systemd, duplicated for aiohttp."""
    listen_fds_raw = os.environ.get("LISTEN_FDS")
    if not listen_fds_raw:
        return []
    try:
        listen_fds = int(listen_fds_raw)
    except ValueError:
        return []
    if listen_fds <= 0:
        return []

    listen_pid = os.environ.get("LISTEN_PID")
    if listen_pid:
        try:
            if int(listen_pid) != os.getpid():
                return []
        except ValueError:
            return []

    sockets: list[socket.socket] = []
    try:
        for fd in range(3, 3 + listen_fds):
            dup_fd = os.dup(fd)
            os.set_inheritable(dup_fd, False)
            sock = socket.socket(fileno=dup_fd)
            sock.setblocking(False)
            sockets.append(sock)
    except OSError:
        for sock in sockets:
            sock.close()
        raise
    finally:
        # Match sd_listen_fds(unset_environment=1): child processes should not
        # accidentally inherit stale activation metadata.
        for key in ("LISTEN_FDS", "LISTEN_PID", "LISTEN_FDNAMES"):
            os.environ.pop(key, None)
    return sockets


def main() -> None:
    """Boot the aiohttp app: bind locks, mount routes + UI, and serve forever."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    # Record the process start time once. A step change in this gauge is a
    # restart — the only durable signal that the proxy was bounced mid-stream.
    M_START_TIME.set(time.time())
    # PR #22: re-apply any persisted /ui/config overrides on top of the env
    # defaults loaded at import time. Runs BEFORE limiter / pacing locks are
    # bound so any overridden MAX_CONCURRENT / AIMD_MIN / MIN_DISPATCH_GAP_S
    # is already in place when the first bearer-limiter is allocated.
    config.load_overrides()
    # PR #562 + #573: per-bearer FairBearerLimiter registry replaces the
    # single global Semaphore. Limiters are allocated lazily in
    # _get_bearer_limiter; the lock prevents racing dict.setdefault.
    _limiter.set_lock(asyncio.Lock())
    # Burst-smoothing lock (process-global, single source of pacing truth).
    _pacing.set_lock(asyncio.Lock())
    # Restore credential quarantines BEFORE the listener accepts anything, so a
    # restart cannot re-derive a known-dead account at the cost of client turns.
    load_credential_state()
    loop.run_until_complete(_minimax.refresh())
    # Same restore-before-serve rule for the weekly burn history.
    _seed_week_samples()
    if config.CENTRAL_URL:
        loop.create_task(central_health_loop())
    app = web.Application(client_max_size=128 * 1024 * 1024)
    from .prospective_lifecycle import prospective_context

    app.cleanup_ctx.append(prospective_context)
    app.cleanup_ctx.append(_upstream_egress_context)
    app.cleanup_ctx.append(_upstream_auth_context)
    app.cleanup_ctx.append(_credential_recheck_context)
    app.cleanup_ctx.append(_meter_cache_warm_context)
    # Measurement only: persist each bearer's cached 5h/7d meter once a minute
    # and label same-reset falls as recalibrations (meter_recorder.py).
    from .meter_recorder import meter_recorder_context

    app.cleanup_ctx.append(meter_recorder_context(lambda: config.bearer_state))
    # Every response this proxy serves carries MARKER_HEADER so a downstream
    # local tier can tell a central-served 5xx (relay — keep central up) from
    # dokku nginx answering for a dead container (mark central down).
    app.on_response_prepare.append(stamp_proxy_marker)
    app.router.add_get("/", root_probe)
    attach_capability(app)
    app.router.add_get("/__throttle/health", health)
    app.router.add_get("/__throttle/admission", admission)
    app.router.add_post("/__throttle/quiesce", quiesce)
    app.router.add_post("/__throttle/resume", resume)
    # Registered with the other infrastructure probes, ABOVE the catch-all, so
    # it never consumes a bearer slot and never reaches upstream (FR-002).
    app.router.add_get("/__throttle/statusline", statusline)
    app.router.add_get("/metrics", metrics)
    from .consumers import attach_consumers

    attach_consumers(app)  # spec 378 phase 1: read-only, env-gated
    from .api_capacity import attach_api_capacity  # api-capacity.v1, read-only

    attach_api_capacity(app)
    # UI + control plane (standalone-repo addition; mounted at /ui/*).
    from .ui.observatory_health_inputs import attach_process_health
    from .ui.routes import attach_ui

    # THRVIZ-019: bind this process's own six health readings. attach_ui reads
    # the key when it wires the renderer, so it must be set first.
    attach_process_health(app)
    # THRVIZ-016: durable latency windows. Wraps the resolver set above, so it
    # must sit between attach_process_health and attach_ui; off = no change.
    from .ui.observatory_latency_inputs import attach_latency_windows

    attach_latency_windows(app)
    from .ui.observatory_quota_inputs import attach_quota_history

    attach_quota_history(app)  # THRVIZ-033: admitted 7d quota history; THROTTLE_QUOTA_HISTORY=off
    attach_ui(app)
    from .ui.usage import attach_usage

    attach_usage(app)  # spec 380: read-only, env-gated
    from .ui.cache_health import attach_cache_health

    attach_cache_health(app)  # spec 381: live, in-process counters only
    from .api_capacity import attach_api_capacity_globals

    attach_api_capacity_globals(app)  # api-capacity card flag, needs the jinja env
    from .ui.bedrock_spend import attach_bedrock_spend

    attach_bedrock_spend(app)  # Amazon Bedrock FinOps: read-only, tail-bounded
    app.router.add_route("*", "/{path:.*}", handler)
    if config.log_mode:
        log(f"invalid THROTTLE_QUEUE_MODE={config.log_mode!r}; falling back to off")
    sockets = _systemd_listen_sockets()
    listen_desc = (
        f"{len(sockets)} systemd socket(s)"
        if sockets
        else f"{config.LISTEN_HOST}:{config.LISTEN_PORT}"
    )
    log(
        f"listening on {listen_desc} "
        f"max_concurrent={config.MAX_CONCURRENT} queue_mode={config.QUEUE_MODE} "
        f"upstream={config.UPSTREAM} central={config.CENTRAL_URL or '(direct)'} "
        f"dispatch_gap_ms={int(config.MIN_DISPATCH_GAP_S * 1000)} "
        f"egress_probe_timeout_s={config.UPSTREAM_HEALTH_TIMEOUT}"
    )
    # shutdown_timeout: on SIGTERM, aiohttp closes the listener (no new conns)
    # then waits this long for in-flight streaming turns to finish before
    # force-closing. The bare default (config.SHUTDOWN_TIMEOUT_S=85s) sits under
    # systemd's 90s DefaultTimeoutStopSec so it is always honored; the NixOS
    # module couples a higher value with a matching TimeoutStopSec. Turns that
    # exceed the window are still cut.
    run_kwargs = {
        "print": None,
        "loop": loop,
        "shutdown_timeout": config.SHUTDOWN_TIMEOUT_S,
        # A client that leaves while the provider is silent must release its upstream
        # request and its slot at once; without this the handler only learns of the
        # disconnect at its next write, i.e. never for a hung provider.
        "handler_cancellation": True,
    }
    if sockets:
        run_kwargs["sock"] = sockets
    else:
        run_kwargs["host"] = config.LISTEN_HOST
        run_kwargs["port"] = config.LISTEN_PORT
    web.run_app(app, **run_kwargs)


if __name__ == "__main__":
    main()
