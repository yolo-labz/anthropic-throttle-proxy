"""Read-only typed projection of the published api-capacity.v1 snapshot.

Keys are local to a snapshot/receipt. They must not join to usage or account
history. A compatible header family alone does not identify the provider.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum


class ConstraintKind(StrEnum):
    SUBSCRIPTION_WINDOW = "subscription window"
    CONTINUOUS_REFILL = "continuous refill"
    SPENDING_LIMIT = "spending limit"
    CONCURRENCY = "concurrency"
    LOCAL_PACING = "local pacing"


class ConstraintSource(StrEnum):
    API_HEADERS = "API-key rate-limit headers (Anthropic format)"
    API_SPEND_RECEIPT = "API spend-limit receipt"
    LOCAL_CONCURRENCY = "local proxy concurrency observation"
    LOCAL_PACING = "local proxy pacing observation"
    SUBSCRIPTION_WINDOW = "provider-reported subscription window observation"
    UNAVAILABLE = "no admitted source"


class ConstraintState(StrEnum):
    CURRENT = "current"
    STALE = "stale"
    EXPIRED = "expired"
    UNKNOWN = "unknown"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class ConstraintObservation:
    kind: ConstraintKind
    source: ConstraintSource
    state: ConstraintState
    reason: str
    scope: str | None = None
    provider: str | None = None
    dimension: str | None = None
    unit: str | None = None
    denominator: int | float | None = None
    remaining: int | float | None = None
    used: int | float | None = None
    reset_at: str | None = None
    observed_at: str | None = None
    enforced: bool | None = None


_HEADER_UNITS = {
    "requests": "requests",
    "tokens": "tokens",
    "input_tokens": "input tokens",
    "output_tokens": "output tokens",
}
_NO_SOURCE = {
    ConstraintKind.SUBSCRIPTION_WINDOW: "No admitted subscription window observation",
    ConstraintKind.CONTINUOUS_REFILL: "No API-key rate-limit dimensions observed",
    ConstraintKind.SPENDING_LIMIT: "No admitted API spend-limit receipt account",
    ConstraintKind.CONCURRENCY: "No admitted concurrency observation",
    ConstraintKind.LOCAL_PACING: "No admitted local pacing observation",
}


def _object(value: object) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _objects(value: object) -> list[Mapping]:
    return (
        [entry for entry in value if isinstance(entry, Mapping)] if isinstance(value, list) else []
    )


def _clock(value: object) -> tuple[str | None, float | None]:
    if isinstance(value, str) and len(value) <= 64:
        try:
            clock = datetime.fromisoformat(value)
            if clock.utcoffset() is not None:
                return value, clock.timestamp()
        except (ValueError, OverflowError, OSError):
            return None, None  # No usable source clock; the caller marks this unknown.
    return None, None


def _utc_clock(value: object) -> tuple[str | None, float | None]:
    stamp, epoch = _clock(value)
    if stamp is None or epoch is None:
        return None, None
    if datetime.fromisoformat(stamp).utcoffset() != timedelta(0):
        return None, None
    return stamp, epoch


def _local_scope(value: object) -> str | None:
    if isinstance(value, str) and 0 < len(value.strip()) <= 120:
        return value.strip()
    return None


def _local_clock_state(
    observed: float | None, now: float, max_age: object, stale_reason: str
) -> tuple[ConstraintState, str] | None:
    if observed is None or observed > now:
        return ConstraintState.UNKNOWN, "Observation clock is missing or invalid"
    if type(max_age) is not int or max_age <= 0:
        return ConstraintState.UNKNOWN, "Maximum observation age is unavailable"
    if now - observed > max_age:
        return ConstraintState.STALE, stale_reason
    return None


def _header_state(
    upstream: object, observed: float | None, reset: float | None, now: float, max_age: object
) -> tuple[ConstraintState, str]:
    if observed is None or observed > now:
        return ConstraintState.UNKNOWN, "Observation clock is missing or invalid"
    if reset is not None and reset <= now:
        return ConstraintState.EXPIRED, "This dimension's observed reset has passed"
    if type(max_age) is not int or max_age <= 0:
        return ConstraintState.UNKNOWN, "Maximum observation age is unavailable"
    if now - observed > max_age:
        return ConstraintState.STALE, "Header capture exceeds its maximum observation age"
    if reset is None:
        return ConstraintState.UNKNOWN, "This dimension's reset is unknown"
    if upstream != "current":
        return ConstraintState.UNKNOWN, "This dimension has no qualified current reading"
    return ConstraintState.CURRENT, "API rate limit; refill interval and rate not observed"


def _header_rows(snapshot: Mapping, now: float) -> list[ConstraintObservation]:
    max_age = snapshot.get("ratelimit_max_age_s")
    lanes = [
        (name, _object(lane.get("rate_limit")))
        for lane in _objects(snapshot.get("header_lanes"))
        if isinstance(name := lane.get("lane"), str) and re.fullmatch(r"api:[a-z0-9-]{1,40}", name)
    ]
    counts = Counter(name for name, _ in lanes)
    rows = []
    for name, rate in lanes:
        if counts[name] != 1:
            continue
        observed_at, observed = _clock(rate.get("observed_at"))
        for dimension, entry in _object(rate.get("dimensions")).items():
            dim = _object(entry)
            if dimension not in _HEADER_UNITS or dim.get("status") in (None, "absent"):
                continue
            reset_at, reset = _clock(_object(dim.get("historical")).get("reset_at"))
            state, reason = _header_state(dim.get("status"), observed, reset, now, max_age)
            remaining, denominator = dim.get("current_remaining"), dim.get("ratio_denominator")
            if state == ConstraintState.CURRENT and (type(remaining) is not int or remaining < 0):
                state, reason = (
                    ConstraintState.UNKNOWN,
                    "This dimension's remaining amount is unknown",
                )
            current = state == ConstraintState.CURRENT
            rows.append(
                ConstraintObservation(
                    ConstraintKind.CONTINUOUS_REFILL,
                    ConstraintSource.API_HEADERS,
                    state,
                    reason,
                    scope=f"Proxy snapshot: {name}",
                    dimension=dimension,
                    unit=_HEADER_UNITS[dimension],
                    remaining=remaining if current else None,
                    denominator=denominator
                    if current and type(denominator) is int and 0 < denominator >= remaining
                    else None,
                    reset_at=reset_at,
                    observed_at=observed_at,
                )
            )
    return rows


def _funding_key(account: Mapping) -> tuple[str, str, str] | None:
    provider, account_ref, workspace_ref = (
        account.get(key) for key in ("provider", "account_ref", "workspace_ref")
    )
    if provider not in ("openai", "anthropic"):
        return None
    if not isinstance(account_ref, str) or not re.fullmatch(r"h:[a-f0-9]{8}", account_ref):
        return None
    if not isinstance(workspace_ref, str) or (
        workspace_ref and not re.fullmatch(r"h:[a-f0-9]{8}", workspace_ref)
    ):
        return None
    return provider, account_ref, workspace_ref


def _valid_amount(value: object) -> bool:
    return (type(value) is int and value >= 0) or (
        type(value) is float and math.isfinite(value) and value >= 0
    )


def _spend_rows(snapshot: Mapping, now: float) -> list[ConstraintObservation]:
    accounts = [
        (key, _object(_object(account.get("meters")).get("spend_limit")))
        for account in _objects(snapshot.get("accounts"))
        if (key := _funding_key(account)) is not None
    ]
    counts = Counter(key for key, _ in accounts)
    rows = []
    for key, meter in accounts:
        if counts[key] != 1:
            continue
        provider, account_ref, workspace_ref = key
        observed_at, observed = _clock(meter.get("observed_at"))
        _, valid_until = _clock(meter.get("valid_until"))
        amount, currency, enforced = (meter.get(k) for k in ("remaining", "currency", "enforced"))
        valid = (
            observed is not None
            and valid_until is not None
            and observed <= now
            and observed < valid_until
        )
        fresh = valid and now < valid_until and meter.get("fresh") is True
        known_amount = (
            fresh
            and _valid_amount(amount)
            and isinstance(currency, str)
            and re.fullmatch(r"[A-Z]{3}", currency) is not None
        )
        known_enforced = fresh and type(enforced) is bool
        if known_amount or known_enforced:
            state, reason = ConstraintState.CURRENT, "Spending limit, not credit balance"
        elif valid and now >= valid_until:
            state, reason = ConstraintState.STALE, "Spend-limit receipt validity has ended"
        else:
            state, reason = (
                ConstraintState.UNKNOWN,
                "Spend-limit evidence is unavailable or unqualified",
            )
        scope = " / ".join(part for part in (account_ref, workspace_ref) if part)
        rows.append(
            ConstraintObservation(
                ConstraintKind.SPENDING_LIMIT,
                ConstraintSource.API_SPEND_RECEIPT,
                state,
                reason,
                scope=f"Receipt scope: {scope}",
                provider=provider,
                dimension="spend",
                unit=currency if known_amount else None,
                remaining=amount if known_amount else None,
                enforced=enforced if known_enforced else None,
                observed_at=observed_at,
            )
        )
    return rows


def _local_concurrency_rows(snapshot: Mapping, now: float) -> list[ConstraintObservation]:
    raw = snapshot.get("local_concurrency")
    if raw is None:
        return []
    entry = _object(raw)
    observed_at, observed = _utc_clock(entry.get("observed_at"))
    scope = _local_scope(entry.get("scope"))
    inflight, limit = entry.get("inflight"), entry.get("limit")
    verdict = _local_clock_state(
        observed,
        now,
        snapshot.get("local_max_age_s"),
        "Concurrency observation exceeds its maximum observation age",
    )
    if verdict is None and scope is None:
        verdict = ConstraintState.UNKNOWN, "Observation scope is missing"
    if verdict is None and not (
        type(inflight) is int and inflight >= 0 and type(limit) is int and limit > 0
    ):
        verdict = ConstraintState.UNKNOWN, "Concurrency counts are invalid or incomplete"
    state, reason = verdict or (
        ConstraintState.CURRENT,
        "In-process concurrency; observed inflight/cap, not a provider window",
    )
    current = state == ConstraintState.CURRENT
    return [
        ConstraintObservation(
            ConstraintKind.CONCURRENCY,
            ConstraintSource.LOCAL_CONCURRENCY,
            state,
            reason,
            scope=f"Proxy local concurrency: {scope}" if scope else None,
            dimension="inflight",
            unit="slots",
            denominator=limit if current else None,
            used=inflight if current else None,
            observed_at=observed_at,
        )
    ]


def _valid_subscription_util(value: object) -> bool:
    if type(value) is int:
        return 0 <= value <= 1
    return type(value) is float and math.isfinite(value) and 0 <= value <= 1


def _subscription_rows(snapshot: Mapping, now: float) -> list[ConstraintObservation]:
    raw = snapshot.get("subscription_window")
    if raw is None:
        return []
    entries = raw if isinstance(raw, list) else [raw]
    return [_subscription_row(entry, snapshot, now) for entry in entries]


def _subscription_row(entry_raw: object, snapshot: Mapping, now: float) -> ConstraintObservation:
    entry = _object(entry_raw)
    observed_at, observed = _utc_clock(entry.get("observed_at"))
    reset_at, reset = _utc_clock(entry.get("reset_at"))
    label = _local_scope(entry.get("label"))
    util = entry.get("util_7d")
    verdict = _local_clock_state(
        observed,
        now,
        snapshot.get("local_max_age_s"),
        "Subscription window observation exceeds its maximum observation age",
    )
    if (
        label is not None
        and entry.get("window") == "7d"
        and util is None
        and entry.get("observed_at") is None
        and entry.get("reset_at") is None
    ):
        verdict = ConstraintState.UNKNOWN, "No provider reading for this 7-day window yet"
    if verdict is None and entry.get("stale") is True:
        verdict = ConstraintState.STALE, "Subscription window observation is marked stale"
    if verdict is None and reset is not None and reset <= now:
        verdict = ConstraintState.STALE, "Subscription window reset has passed"
    if verdict is None and reset is None:
        verdict = ConstraintState.UNKNOWN, "Subscription window reset is missing or invalid"
    if verdict is None and entry.get("window") != "7d":
        verdict = ConstraintState.UNKNOWN, "Subscription window is not the observed 7d window"
    if verdict is None and label is None:
        verdict = ConstraintState.UNKNOWN, "Subscription account label is missing or invalid"
    if verdict is None and not _valid_subscription_util(util):
        verdict = (
            ConstraintState.UNKNOWN,
            "Subscription utilization is not a provider-reported 0..1 value",
        )
    state, reason = verdict or (
        ConstraintState.CURRENT,
        "Provider-reported 7d subscription utilization; not a local limit or spend",
    )
    current = state == ConstraintState.CURRENT
    return ConstraintObservation(
        ConstraintKind.SUBSCRIPTION_WINDOW,
        ConstraintSource.SUBSCRIPTION_WINDOW,
        state,
        reason,
        scope=f"Subscription window: {label}" if label else None,
        dimension="7d utilization",
        unit="fraction of provider-reported 7d window",
        denominator=1.0 if current else None,
        remaining=None,
        used=util if current else None,
        reset_at=reset_at,
        observed_at=observed_at,
    )


def _local_pacing_rows(snapshot: Mapping, now: float) -> list[ConstraintObservation]:
    raw = snapshot.get("local_pacing")
    if raw is None:
        return []
    entry = _object(raw)
    observed_at, observed = _utc_clock(entry.get("observed_at"))
    scope = _local_scope(entry.get("scope"))
    live_cap, hard_cap = entry.get("live_cap"), entry.get("hard_cap")
    verdict = _local_clock_state(
        observed,
        now,
        snapshot.get("local_max_age_s"),
        "Local pacing observation exceeds its maximum observation age",
    )
    if verdict is None and scope is None:
        verdict = ConstraintState.UNKNOWN, "Observation scope is missing"
    if verdict is None and not (
        type(live_cap) is int and type(hard_cap) is int and live_cap > 0 and hard_cap >= live_cap
    ):
        verdict = ConstraintState.UNKNOWN, "Local pacing counts are invalid or incomplete"
    state, reason = verdict or (
        ConstraintState.CURRENT,
        "In-process AIMD live cap; local pacing ceiling, not a provider window",
    )
    current = state == ConstraintState.CURRENT
    return [
        ConstraintObservation(
            ConstraintKind.LOCAL_PACING,
            ConstraintSource.LOCAL_PACING,
            state,
            reason,
            scope=f"Proxy local pacing: {scope}" if scope else None,
            dimension="live cap",
            unit="slots",
            denominator=hard_cap if current else None,
            used=live_cap if current else None,
            observed_at=observed_at,
        )
    ]


def project_api_constraints(
    snapshot: Mapping | None, *, now: float
) -> tuple[ConstraintObservation, ...]:
    """Project existing observations; no I/O, identity join, ratios, or inferred resets."""
    snap = _object(snapshot)
    rows = []
    if snap.get("schema") == "api-capacity.v1" and math.isfinite(now):
        rows = (
            _header_rows(snap, now)
            + _spend_rows(snap, now)
            + _local_concurrency_rows(snap, now)
            + _local_pacing_rows(snap, now)
            + _subscription_rows(snap, now)
        )
    present = {row.kind for row in rows}
    return tuple(rows) + tuple(
        ConstraintObservation(
            kind, ConstraintSource.UNAVAILABLE, ConstraintState.UNAVAILABLE, reason
        )
        for kind, reason in _NO_SOURCE.items()
        if kind not in present
    )
