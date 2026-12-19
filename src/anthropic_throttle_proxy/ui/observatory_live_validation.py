"""Typed owner projections for the Observatory live envelope."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date
from decimal import ROUND_HALF_EVEN, Context, Decimal, Inexact, localcontext
from hashlib import sha256

from .. import accounts
from . import usage
from .observatory_freshness import VIEW_MAX_AGE_S
from .observatory_live_contract import (
    _array,
    _epoch,
    _fail,
    _mapping,
    _object,
    _quantity,
    _state,
    _text,
    validate_envelope,
)
from .observatory_live_latency import _BOUNDS, _METRIC

_COMMON_FRESHNESS = {"kind", "source_key", "observed_at", "status", "reason"}
_FRESHNESS_FIELDS = {
    "live_feed": _COMMON_FRESHNESS | {"age_s", "policy"},
    "usage_summary": _COMMON_FRESHNESS | {"as_of", "age_s", "level", "policy"},
    "subscription_observation": _COMMON_FRESHNESS
    | {"age_s", "reset_at", "reset_remaining_s", "within_retention", "policy"},
    "prompt_cache_accounting": _COMMON_FRESHNESS | {"provider_cache_expires_at", "policy"},
}
_LATENCY_FIELDS = {
    "key",
    "metric",
    "scope",
    "unit",
    "source_key",
    "observed_at",
    "generation",
    "process_started_at_seconds",
    "process_marker_status",
    "status",
    "reason",
    "buckets",
    "count",
    "sum_seconds",
    "mean_seconds",
    "interval",
}
_INTERVAL_FIELDS = {
    "status",
    "reason",
    "start",
    "end",
    "count",
    "sum_seconds",
    "mean_seconds",
    "bucket_counts",
    "quantiles",
}
_DELTA_FIELDS = {
    "value",
    "unit",
    "elapsed_seconds",
    "burn_rate",
    "burn_rate_unit",
    "burn_rate_rounded",
    "status",
    "reason",
}
_COUNTDOWN_FIELDS = {"reset_at", "remaining_seconds", "phase", "status", "reason"}
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _stamp(value: object, path: str, *, nullable: bool = True):
    value = _epoch(value, path, nullable=nullable)
    if value is not None and value >= 253402300799:
        _fail(path, "epoch is outside the supported calendar")
    return value


def _decimal(value: object, path: str, *, nullable: bool = True):
    if value is not None and not isinstance(value, str):
        _fail(path, "owner quantity must be exact decimal text")
    text = _quantity(value, path)
    if text is None:
        if not nullable:
            _fail(path, "missing quantity")
        return None
    number = Decimal(text)
    if number < 0:
        _fail(path, "negative quantity")
    return number


def _count(value: object, path: str) -> int:
    number = _decimal(value, path, nullable=False)
    if number != number.to_integral_value():
        _fail(path, "histogram counts must be integral")
    return int(number)


def _status(row: dict, path: str, *, allowed: set | None = None):
    state = _state(row["status"], path)
    if allowed is not None and state not in allowed:
        _fail(path, "state is not emitted by this owner projection")
    if row["reason"] is not None:
        _text(row["reason"], path)
    if state != "measured" and row["reason"] is None:
        _fail(path, "non-measured state needs a reason")
    return state


def _age(age: object, stamp: int | float | None, now: int | float, path: str):
    number = _decimal(age, path)
    if stamp is None:
        if number is not None:
            _fail(path, "age has no source clock")
    elif number is None or number != Decimal(str(max(0.0, float(now) - float(stamp)))):
        _fail(path, "age differs from its source clock")
    return number


def _live_freshness(row: dict, now: int | float, path: str) -> None:
    age = _age(row["age_s"], row["observed_at"], now, path)
    policy = _object(row["policy"], {"basis", "max_age_s"}, path)
    ttl = _decimal(policy["max_age_s"], path)
    if policy["basis"] != "explicit_observation_max_age" or ttl == 0:
        _fail(path, "invalid live-feed freshness policy")
    target = VIEW_MAX_AGE_S.get(row["source_key"])
    if target is not None and ttl != Decimal(str(target)):
        _fail(path, "live-feed policy differs from the view target")
    if row["status"] == "measured" and (age is None or ttl is None or age >= ttl):
        _fail(path, "fresh observation does not satisfy its age policy")


def _summary_freshness(row: dict, now: int | float, path: str) -> None:
    warn_s = VIEW_MAX_AGE_S["usage-summary"]
    expected = {
        "basis": "summary_generation_and_window_end",
        "warn_s": str(warn_s),
        "critical_s": str(usage.STALE_CRIT_S),
        "max_clock_skew_s": str(usage.SKEW_S),
    }
    policy = _object(row["policy"], set(expected), path)
    if any(
        policy[key] != value
        if key == "basis"
        else _decimal(policy[key], path, nullable=False) != Decimal(value)
        for key, value in expected.items()
    ):
        _fail(path, "summary policy differs from the declared source policy")
    if row["observed_at"] is not None:
        _fail(path, "summary coverage is not an event observation clock")
    if row["level"] not in {None, "ok", "warn", "crit", "invalid-source-time"}:
        _fail(path, "unknown summary freshness level")
    as_of = _stamp(row["as_of"], path)
    if as_of is not None and as_of > now + usage.SKEW_S:
        _fail(path, "summary clock exceeds its skew allowance")
    age = _age(row["age_s"], as_of, now, path)
    if row["status"] in {"measured", "stale"}:
        if age is None:
            _fail(path, "usable summary has no coverage age")
        level = "crit" if age >= usage.STALE_CRIT_S else ("warn" if age >= warn_s else "ok")
        if row["level"] != level or (row["status"] == "measured") != (level == "ok"):
            _fail(path, "summary state differs from its declared threshold")
    elif row["status"] not in {"error", "unavailable"} or as_of is not None or age is not None:
        _fail(path, "unavailable summary contains a usable coverage clock")


def _subscription_policy(row: dict, age: Decimal | None, path: str):
    policy = _object(row["policy"], {"basis", "ttl_s", "stale_if", "retention_s"}, path)
    ttl = _decimal(policy["ttl_s"], path)
    retention = _decimal(policy["retention_s"], path)
    basis = policy["basis"]
    if basis == "oauth_endpoint":
        if (ttl, retention, policy["stale_if"]) != (
            Decimal(str(VIEW_MAX_AGE_S["oauth-endpoint"])),
            Decimal(str(accounts.ENDPOINT_STALE_MAX_S)),
            "age >= ttl",
        ):
            _fail(path, "OAuth policy differs from the existing cache policy")
    elif basis == "lane_report":
        if (
            retention is not None
            or ttl == 0
            or policy["stale_if"] != ("age > ttl" if ttl is not None else None)
        ):
            _fail(path, "invalid lane report policy")
    elif (
        basis is not None
        or ttl is not None
        or retention is not None
        or policy["stale_if"] is not None
    ):
        _fail(path, "unbound subscription inherited another cache policy")
    expected_retention = age <= retention if age is not None and retention else None
    if row["within_retention"] is not None and type(row["within_retention"]) is not bool:
        _fail(path, "retention must be explicit boolean or unknown")
    if row["within_retention"] != expected_retention:
        _fail(path, "retention differs from the declared cache policy")
    return basis, ttl


def _subscription_freshness(row: dict, now: int | float, path: str) -> None:
    age = _age(row["age_s"], row["observed_at"], now, path)
    basis, ttl = _subscription_policy(row, age, path)
    reset = _stamp(row["reset_at"], path)
    remaining = _decimal(row["reset_remaining_s"], path)
    countdown = (
        row["observed_at"] is not None
        and reset is not None
        and reset > now
        and row["status"] in {"measured", "stale"}
    )
    expected = Decimal(str(float(reset) - float(now))) if countdown else None
    if remaining != expected:
        _fail(path, "reset countdown is not anchored to the observed epoch")
    if row["status"] == "measured":
        expired = reset is not None and reset <= now
        too_old = (
            age is not None
            and ttl is not None
            and (age > ttl if basis == "lane_report" else age >= ttl)
        )
        if age is None or ttl is None or expired or too_old:
            _fail(path, "fresh subscription does not satisfy its source policy")


def _freshness(value: Mapping, now: int | float) -> dict:
    path = "freshness detail"
    raw = _mapping(value, path)
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in _FRESHNESS_FIELDS:
        _fail(path, "unknown freshness kind")
    row = _object(raw, _FRESHNESS_FIELDS[kind], path)
    _text(row["source_key"], path)
    _status(row, path)
    row["observed_at"] = _stamp(row["observed_at"], path)
    if row["observed_at"] is not None and row["observed_at"] > now:
        _fail(path, "source clock is after the live envelope")
    if kind == "live_feed":
        _live_freshness(row, now, path)
    elif kind == "usage_summary":
        _summary_freshness(row, now, path)
    elif kind == "subscription_observation":
        _subscription_freshness(row, now, path)
    elif (
        row["status"] != "unavailable"
        or row["observed_at"] is not None
        or row["provider_cache_expires_at"] is not None
        or row["policy"] is not None
    ):
        _fail(path, "token accounting cannot establish provider cache expiry")
    return row


def _totals(row: dict, path: str):
    count = _count(row["count"], path)
    total = _decimal(row["sum_seconds"], path, nullable=False)
    mean = _decimal(row["mean_seconds"], path)
    expected = Context(prec=18).divide(total, Decimal(count)) if count else None
    if mean != expected or (count == 0 and total != 0):
        _fail(path, "histogram total and mean do not reconcile")
    return count, total


def _bucket_counts(row: dict, path: str) -> list[int]:
    buckets = _array(row["buckets"], path, limit=len(_BOUNDS))
    if len(buckets) != len(_BOUNDS):
        _fail(path, "histogram does not have its exact boundary set")
    counts = []
    for expected, value in zip(_BOUNDS, buckets, strict=True):
        bucket = _object(value, {"upper_bound_seconds", "cumulative_count"}, path)
        if bucket["upper_bound_seconds"] != expected:
            _fail(path, "unsupported or reordered histogram boundary")
        counts.append(_count(bucket["cumulative_count"], path))
    if any(a > b for a, b in zip(counts, counts[1:], strict=False)):
        _fail(path, "histogram cumulative counts decrease")
    return counts


def _quantiles(values: object, counts: list[int], count: int, path: str) -> None:
    rows = _array(values, path, limit=2)
    if len(rows) != (2 if count else 0):
        _fail(path, "quantile availability differs from interval count")
    cumulative = []
    total = 0
    for value in counts:
        total += value
        cumulative.append(total)
    for value, (quantile, numerator, denominator) in zip(
        rows, (("0.5", 1, 2), ("0.95", 95, 100)), strict=False
    ):
        row = _object(value, {"quantile", "estimate_seconds", "reason"}, path)
        rank = (numerator * count + denominator - 1) // denominator
        bound = next(bound for bound, n in zip(_BOUNDS, cumulative, strict=True) if n >= rank)
        if row["quantile"] != quantile or row["estimate_seconds"] != (
            None if bound == "+Inf" else bound
        ):
            _fail(path, "quantile does not match its observed bucket rank")
        if bound == "+Inf":
            _text(row["reason"], path)
        elif row["reason"] is not None:
            _fail(path, "bounded quantile has an unsupported reason")


def _interval(value: object, record: dict, cumulative: list[int], path: str) -> None:
    row = _object(value, _INTERVAL_FIELDS, path)
    state = _status(row, path, allowed={"measured", "unavailable"})
    if state == "unavailable":
        if any(
            row[key] is not None for key in ("start", "end", "count", "sum_seconds", "mean_seconds")
        ):
            _fail(path, "unavailable interval cannot carry a quantity")
        if row["bucket_counts"] != [] or row["quantiles"] != []:
            _fail(path, "unavailable interval cannot carry bucket estimates")
        return
    start, end = (_stamp(row[key], path, nullable=False) for key in ("start", "end"))
    if (
        record["status"] != "measured"
        or record["generation"] is None
        or record["process_marker_status"] == "invalid"
        or not start < end
        or end != record["observed_at"]
    ):
        _fail(path, "measured interval lacks compatible process observations")
    process_start = _decimal(record["process_started_at_seconds"], path)
    if process_start is not None and process_start > Decimal(str(start)):
        _fail(path, "interval starts before its process")
    count, total = _totals(row, path)
    bins = [_count(item, path) for item in _array(row["bucket_counts"], path, limit=len(_BOUNDS))]
    if len(bins) != len(_BOUNDS) or sum(bins) != count:
        _fail(path, "interval buckets do not reconcile to the interval count")
    lifetime = [b - a for a, b in zip([0, *cumulative[:-1]], cumulative, strict=True)]
    if any(a > b for a, b in zip(bins, lifetime, strict=True)) or total > Decimal(
        record["sum_seconds"]
    ):
        _fail(path, "interval exceeds its observed cumulative histogram")
    _quantiles(row["quantiles"], bins, count, path)


def _latency(value: Mapping, now: int | float) -> dict:
    path = "latency detail"
    row = _object(value, _LATENCY_FIELDS, path)
    state = _status(row, path)
    if row["metric"] != _METRIC or row["unit"] != "seconds":
        _fail(path, "unsupported latency metric or unit")
    scope = _mapping(row["scope"], path)
    if scope.keys() not in (set(), {"model"}):
        _fail(path, "latency scope is not an actual model label")
    if scope:
        _text(scope["model"], path, limit=256)
    source = row["source_key"]
    if source is not None:
        _text(source, path, limit=256)
    clock = _stamp(row["observed_at"], path)
    if clock is not None and clock > now:
        _fail(path, "latency observation is after the envelope")
    token = sha256(repr((source, scope.get("model"))).encode()).hexdigest()[:16]
    if row["key"] != f"request-duration-{token}":
        _fail(path, "latency key differs from its source and model")
    if row["generation"] is not None:
        _text(row["generation"], path, limit=256)
    marker = row["process_marker_status"]
    start = _decimal(row["process_started_at_seconds"], path)
    if marker not in {"absent", "invalid", "measured"}:
        _fail(path, "unknown process marker state")
    if marker == "measured":
        if start is None or clock is None or not 0 < start <= Decimal(str(clock)):
            _fail(path, "process marker is inconsistent")
    elif start is not None:
        _fail(path, "unobserved process marker has a value")
    cumulative = []
    if state == "measured":
        if source is None or clock is None or not scope:
            _fail(path, "measured histogram lacks its source observation")
        count, _ = _totals(row, path)
        cumulative = _bucket_counts(row, path)
        if cumulative[-1] != count:
            _fail(path, "cumulative histogram does not reconcile to its independent count")
    elif row["buckets"] != [] or any(
        row[key] is not None for key in ("count", "sum_seconds", "mean_seconds")
    ):
        _fail(path, "unmeasured histogram cannot publish quantities")
    _interval(row["interval"], row, cumulative, path)
    return row


def _presentation(value: object, current: dict, path: str) -> dict:
    row = _object(value, {"plan", "reset_date", "paid_routing", "quota_state"}, path)
    if row["plan"] is not None:
        _text(row["plan"], path, limit=128)
    if row["reset_date"] is not None:
        text = _text(row["reset_date"], path, limit=10)
        try:
            valid_date = (
                bool(_DATE.fullmatch(text)) and date.fromisoformat(text).isoformat() == text
            )
        except ValueError:
            valid_date = False
        if not valid_date:
            _fail(path, "reset date is not an actual ISO calendar date")
    if row["paid_routing"] not in {"unknown", "excluded", "eligible"}:
        _fail(path, "unknown paid routing state")
    if row["quota_state"] not in {"unknown", "unlimited", "bounded"}:
        _fail(path, "unknown quota state")
    if str(row["plan"]).casefold() == "free" and row["paid_routing"] == "eligible":
        _fail(path, "Free plan is not paid headroom")
    if row["quota_state"] == "unlimited" and current["limit"] is not None:
        _fail(path, "unlimited subscription carries a bounded quota limit")
    return row


def _delta(value: object, current: dict, previous: int | float | None, path: str) -> None:
    row = _object(value, _DELTA_FIELDS, path)
    state = _status(row, path)
    if state != "measured":
        if any(row[key] is not None for key in _DELTA_FIELDS - {"status", "reason"}):
            _fail(path, "unmeasured delta cannot publish quantities")
        return
    observed = current["observed_at"]
    if (
        current["status"] != "measured"
        or previous is None
        or observed is None
        or previous >= observed
    ):
        _fail(path, "delta lacks distinct actual source observations")
    amount = _decimal(row["value"], path, nullable=False)
    elapsed = _decimal(row["elapsed_seconds"], path, nullable=False)
    rate = _decimal(row["burn_rate"], path, nullable=False)
    with localcontext(Context(prec=400, rounding=ROUND_HALF_EVEN)):
        expected_elapsed = Decimal(str(observed)) - Decimal(str(previous))
    if elapsed != expected_elapsed or elapsed <= 0 or type(row["burn_rate_rounded"]) is not bool:
        _fail(path, "delta elapsed time or rounding state is inconsistent")
    unit = "percentage_points" if current["unit"] == "percent" else current["unit"]
    if row["unit"] != unit or row["burn_rate_unit"] != f"{unit}/s":
        _fail(path, "delta and burn rate do not use the source unit")
    with localcontext(Context(prec=1024, rounding=ROUND_HALF_EVEN)) as context:
        expected_rate = amount / elapsed
        rounded = context.flags[Inexact]
        if rounded:
            context.prec = 28
            expected_rate = amount / elapsed
    if rate != expected_rate or row["burn_rate_rounded"] != rounded:
        _fail(path, "burn rate does not reconcile to exact delta and elapsed time")


def _countdown(value: object, current: dict, now: int | float, path: str) -> None:
    row = _object(value, _COUNTDOWN_FIELDS, path)
    state = _status(row, path)
    reset = _stamp(row["reset_at"], path)
    remaining = _decimal(row["remaining_seconds"], path)
    phase = row["phase"]
    if phase == "unknown":
        if reset is not None or remaining is not None or state == "measured":
            _fail(path, "unknown countdown cannot carry a reset estimate")
        return
    observed = current["observed_at"]
    if (
        phase not in {"counting", "reset-pending"}
        or state not in {"measured", "stale"}
        or reset is None
        or reset != current["reset_at"]
        or observed is None
        or observed >= reset
    ):
        _fail(path, "countdown is not bound to the source reset")
    with localcontext(Context(prec=400, rounding=ROUND_HALF_EVEN)):
        expected = max(Decimal(0), Decimal(str(reset)) - Decimal(str(now)))
    if remaining != expected or (phase == "counting") != (reset > now):
        _fail(path, "countdown is not anchored to the source reset epoch")
    if phase == "reset-pending" and row["reason"] is None:
        _fail(path, "reset passage needs an awaiting-observation reason")


def _details(value: Mapping, subscriptions: dict, now: int | float) -> dict:
    path = "subscription detail"
    row = _object(
        value, {"source_key", "key", "presentation", "comparison", "previous_observed_at"}, path
    )
    identity = tuple(_text(row[key], path) for key in ("source_key", "key"))
    current = subscriptions.get(identity)
    if current is None:
        _fail(path, "detail has no current source subscription")
    previous = _stamp(row["previous_observed_at"], path)
    if previous is not None and previous > now:
        _fail(path, "previous observation is after the envelope")
    _presentation(row["presentation"], current, path)
    comparison = _object(row["comparison"], {"delta", "countdown"}, path)
    _delta(comparison["delta"], current, previous, path)
    _countdown(comparison["countdown"], current, now, path)
    return row


def validate_live_envelope(payload: Mapping[str, object]) -> dict:
    """Validate core fields and the exact installed owners' optional projections."""
    raw = _mapping(payload, "envelope")
    now = _stamp(raw.get("observed_at"), "envelope.observed_at", nullable=False)
    subscriptions = {}
    for row in _array(raw.get("subscriptions"), "envelope.subscriptions", limit=512):
        row = _mapping(row, "envelope.subscriptions[]")
        identity = tuple(
            _text(row.get(key), "envelope.subscription.identity") for key in ("source_key", "key")
        )
        subscriptions[identity] = row
    return validate_envelope(
        raw,
        latency_validator=lambda row: _latency(row, now),
        freshness_validator=lambda row: _freshness(row, now),
        subscription_details_validator=lambda row: _details(row, subscriptions, now),
    )
