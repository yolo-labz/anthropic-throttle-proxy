"""Freshness metadata for the Observatory's live-v1 source projections.

Call only with already-admitted, source-scoped inputs. This module does not poll,
read caches, authenticate observations, or rewrite any measurements. The UI
refresh interval is not a source TTL, and a reset is not a new observation.
"""

from __future__ import annotations

import math
from decimal import Decimal
from typing import Literal

from .. import accounts, lanes
from ..usage_summary import Summary
from . import usage
from .observatory_freshness import VIEW_MAX_AGE_S

LiveStatus = Literal["measured", "unknown", "stale", "error", "unavailable", "held"]
CacheKind = Literal["oauth_endpoint", "lane_report"]
_SOURCE_REASONS = {
    "stale": "Source marks this observation stale.",
    "error": "Source reports an error.",
    "unknown": "Source does not establish a usable observation.",
    "unavailable": "Source observation is unavailable.",
    "held": "Source observation is held.",
}


def _seconds(value: object) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _reading(observed_at: object, now: float | None) -> tuple[float | None, float | None]:
    stamp = _seconds(observed_at)
    if now is None or stamp is None or stamp > now:
        return None, None
    return stamp, now - stamp


def _decimal(value: float | int | None) -> str | None:
    """Live v1 encodes values/durations as decimal strings, but epochs as numbers."""
    if value is None:
        return None
    whole, _, fractional = format(Decimal(str(value)), "f").partition(".")
    fractional = fractional.rstrip("0")
    return f"{whole}.{fractional}" if fractional else whole


def _status(
    source_status: LiveStatus,
    age: float | None,
    ttl: float | None,
    *,
    expired_reset: bool = False,
    strict_ttl: bool = False,
) -> tuple[LiveStatus, str | None]:
    if source_status != "measured":
        return (
            (source_status, _SOURCE_REASONS[source_status])
            if source_status in _SOURCE_REASONS
            else ("unknown", "Source status is not recognized.")
        )
    if age is None:
        return "unknown", "Observation timestamp is missing, invalid or in the future."
    if expired_reset:
        return "stale", "Reset passed; waiting for a new observation for this window."
    if ttl is None:
        return "unknown", "No freshness policy is bound to this source."
    if age > ttl or (not strict_ttl and age == ttl):
        return "stale", "Observation exceeded the source freshness policy."
    return "measured", None


def live_feed_freshness(
    *,
    source_key: str,
    observed_at: float | None,
    now: float,
    max_age_s: float | None = None,
    source_status: LiveStatus = "measured",
) -> dict:
    """Use the process sample's own clock and an explicitly bound age limit."""
    observed, age = _reading(observed_at, _seconds(now))
    target = max_age_s if max_age_s is not None else VIEW_MAX_AGE_S.get(source_key)
    ttl = _seconds(target) or None
    status, reason = _status(source_status, age, ttl)
    return {
        "kind": "live_feed",
        "source_key": source_key,
        "observed_at": observed,
        "age_s": _decimal(age),
        "status": status,
        "reason": reason,
        "policy": {"basis": "explicit_observation_max_age", "max_age_s": _decimal(ttl)},
    }


def summary_freshness(summary: Summary | None, *, source_key: str, now: float) -> dict:
    """Use the existing summary policy, not an event watermark or publish receipt."""
    result = {
        "kind": "usage_summary",
        "source_key": source_key,
        "observed_at": None,
        "as_of": None,
        "age_s": None,
        "status": "unavailable",
        "reason": "No usage summary is available.",
        "level": None,
        "policy": {
            "basis": "summary_generation_and_window_end",
            "warn_s": _decimal(VIEW_MAX_AGE_S["usage-summary"]),
            "critical_s": _decimal(usage.STALE_CRIT_S),
            "max_clock_skew_s": _decimal(usage.SKEW_S),
        },
    }
    if summary is None:
        return result
    clock = _seconds(now)
    written, end = summary.generated_at.timestamp(), summary.window_end.timestamp()
    if clock is None or _seconds(written) is None or _seconds(end) is None:
        return {**result, "status": "error", "reason": "Summary or evaluation clock is invalid."}
    level, age = usage.freshness(summary, clock)
    if level == "invalid-source-time" or written > clock + usage.SKEW_S:
        return {
            **result,
            "status": "error",
            "level": "invalid-source-time",
            "reason": "Summary clocks exceed the allowed skew.",
        }
    return {
        **result,
        "as_of": min(written, end),
        "age_s": _decimal(age),
        "level": level,
        "status": "measured" if level == "ok" else "stale",
        "reason": None if level == "ok" else "Usage summary passed its freshness threshold.",
    }


def subscription_freshness(
    *,
    source_key: str,
    observed_at: float | None,
    reset_at: float | None,
    now: float,
    cache_kind: CacheKind | None = None,
    sample_interval_s: float | None = None,
    source_status: LiveStatus = "measured",
) -> dict:
    """Annotate one exact account/window reading; never alter usage or limits.

    Use OAuth policy only for the normalized endpoint cache (its fetched clock,
    not a Prometheus scrape); use lane policy only for its matching report row.
    A reset must be the actual epoch from the same observation, never a guessed
    duration. Rolling-window readings without an absolute reset pass None.
    """
    clock = _seconds(now)
    observed, age = _reading(observed_at, clock)
    reset = _seconds(reset_at)
    comparable_reset = clock is not None and observed is not None and reset is not None
    expired = comparable_reset and reset <= clock

    ttl = retention = None
    if cache_kind == "oauth_endpoint":
        ttl, retention = VIEW_MAX_AGE_S["oauth-endpoint"], accounts.ENDPOINT_STALE_MAX_S
    elif cache_kind == "lane_report":
        interval = _seconds(sample_interval_s)
        if interval:
            # Match the report's own strict greater-than cutoff, not UI cadence.
            ttl = _seconds(interval * lanes._STALE_INTERVALS)
    strict = cache_kind == "lane_report"
    status, reason = _status(source_status, age, ttl, expired_reset=expired, strict_ttl=strict)
    show_countdown = comparable_reset and not expired and status in {"measured", "stale"}
    return {
        "kind": "subscription_observation",
        "source_key": source_key,
        "observed_at": observed,
        "age_s": _decimal(age),
        "reset_at": reset,
        "reset_remaining_s": _decimal(reset - clock) if show_countdown else None,
        "within_retention": age <= retention if age is not None and retention else None,
        "status": status,
        "reason": reason,
        "policy": {
            "basis": cache_kind,
            "ttl_s": _decimal(ttl),
            "stale_if": ("age > ttl" if strict else "age >= ttl") if ttl is not None else None,
            "retention_s": _decimal(retention),
        },
    }


def prompt_cache_freshness(*, source_key: str) -> dict:
    """The input/cache-read/cache-write accounting carries no provider expiry."""
    return {
        "kind": "prompt_cache_accounting",
        "source_key": source_key,
        "observed_at": None,
        "status": "unavailable",
        "reason": "Token accounting does not report provider prompt-cache expiry.",
        "provider_cache_expires_at": None,
        "policy": None,
    }
