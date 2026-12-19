"""Read-only adapters for the Observatory live-v1 subscription section.

The caller supplies retained cache entries or a decoded lane report, not
Prometheus mirrors. Mirrors can retain labelsets after their observation is gone.
No loading, probing, account joins, or entitlement inference happens here.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import NotRequired, TypedDict

from ..accounts import ENDPOINT_STALE_MAX_S
from ..lanes import _FAMILY, _STALE_INTERVALS


class Subscription(TypedDict):
    key: str
    label: str
    scope: dict[str, str]
    unit: str
    used: str | None
    limit: str | None
    remaining: str | None
    used_percent: str | None
    reset_at: float | None
    observed_at: float | None
    source_key: str
    status: str
    reason: str | None
    eligibility: NotRequired[dict[str, str]]


def _mapping(value: object) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _name(value: object) -> str | None:
    if isinstance(value, str) and value.strip() and value != "?":
        return value
    return None


def _number(value: object) -> Decimal | None:
    if not isinstance(value, int | float | Decimal) or isinstance(value, bool):
        return None
    number = Decimal(str(value))
    return number if number.is_finite() and number >= 0 else None


def _decimal(value: Decimal | None) -> str | None:
    if value is None:
        return None
    if not value:
        return "0"
    # Avoid expanding outlier exponents into arbitrarily large strings.
    if abs(value.as_tuple().exponent) > 400:
        return str(value)
    fixed = format(value, "f")
    return fixed.rstrip("0").rstrip(".") if "." in fixed else fixed


def _percent(value: object, *, fraction: bool) -> Decimal | None:
    number = _number(value)
    if number is None or number > (1 if fraction else 100):
        return None
    if not fraction:
        return number
    sign, digits, exponent = number.as_tuple()
    return Decimal((sign, digits, exponent + 2))


def _epoch(value: object) -> float | None:
    number = _number(value)
    if number is None or number <= 0:
        return None
    stamp = float(number)
    return stamp if math.isfinite(stamp) else None


def _report_time(value: object) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            return None
        return _epoch(stamp.timestamp())
    except (ValueError, OverflowError, OSError):
        return None


def _row(
    source: str,
    scope: dict[str, str],
    label: str,
    *,
    now: float,
    observed: float | None = None,
    max_age: float | None = None,
    unit: str = "percent",
    percent: Decimal | None = None,
    reset: float | None = None,
    used: Decimal | None = None,
    limit: Decimal | None = None,
    remaining: Decimal | None = None,
    stale: str | None = None,
    unavailable: tuple[str, str] | None = None,
) -> Subscription:
    if unavailable is not None:
        status, reason = unavailable
        observed = reset = percent = used = limit = remaining = None
    elif observed is None or observed > now or max_age is None:
        status, reason = "unknown", "Observation time or sampling cadence is not certified."
        observed = reset = percent = used = limit = remaining = None
    elif all(value is None for value in (percent, used, limit, remaining)):
        status, reason = "unknown", "No utilization or quota counts were supplied for this window."
        if reset is None:
            observed = None
    elif reset is not None and reset <= observed:
        status, reason = "stale", "The reported reset was not after the observation."
    elif reset is not None and reset <= now:
        status, reason = "stale", "The reported reset passed; waiting for a new reading."
    elif stale or now - observed > max_age:
        status, reason = "stale", stale or "Retained observation exceeds the source age bound."
    else:
        status, reason = "measured", None
    return {
        "key": json.dumps([source, scope], sort_keys=True, separators=(",", ":")),
        "label": label,
        "scope": scope,
        "unit": unit,
        "used": _decimal(used),
        "limit": _decimal(limit),
        "remaining": _decimal(remaining),
        "used_percent": _decimal(percent),
        "reset_at": reset,
        "observed_at": observed,
        "source_key": source,
        "status": status,
        "reason": reason,
    }


def normalize_oauth_windows(
    entries: Mapping[str, object], *, now: float, source_key: str = "anthropic_account_oauth_usage"
) -> list[Subscription]:
    """Consume configured source-local labels -> existing parsed endpoint entries.

    Caller projects the already-retained path-keyed cache through its current
    account configuration. Pass None for a configured account without an entry.
    Never pass a credential path, bearer ID, or email in place of a label.
    Equal labels across sources do not imply the same physical account.
    """
    result = []
    for label, raw in entries.items():
        if not _name(label):
            continue
        entry = _mapping(raw)
        usage = _mapping(entry.get("usage"))
        observed = _epoch(entry.get("fetched"))
        error = bool(entry.get("err"))
        unavailable = None
        if not usage:
            unavailable = (
                ("error", "The last OAuth usage refresh failed.")
                if error
                else ("unknown", "No retained OAuth usage observation for this account.")
            )
        for window, suffix in (("5h", "5h"), ("7d", "7d")):
            result.append(
                _oauth_row(
                    source_key,
                    label,
                    window,
                    None,
                    None,
                    usage.get(f"util_{suffix}"),
                    usage.get(f"reset_{suffix}"),
                    now,
                    observed,
                    error,
                    unavailable,
                )
            )
        for model, key in (("Sonnet", "sonnet"), ("Opus", "opus")):
            meter = _mapping(usage.get(key))
            if meter:
                result.append(
                    _oauth_row(
                        source_key,
                        label,
                        "7d",
                        model,
                        None,
                        meter.get("util"),
                        meter.get("reset"),
                        now,
                        observed,
                        error,
                        unavailable,
                    )
                )
        scoped = _mapping(usage.get("scoped"))
        model = _name(scoped.get("model"))
        if model and scoped.get("kind") == "weekly_scoped":
            result.append(
                _oauth_row(
                    source_key,
                    label,
                    "7d",
                    model,
                    "weekly_scoped",
                    scoped.get("util"),
                    None,
                    now,
                    observed,
                    error,
                    unavailable,
                )
            )
    return result


def _oauth_row(
    source, account, window, model, meter, util, reset, now, observed, error, unavailable
):
    scope = {"provider": "anthropic", "account": account, "window": window}
    if model is not None:
        scope["model"] = model
    if meter is not None:
        scope["meter"] = meter
    label = " · ".join(part for part in (account, window, model, meter) if part is not None)
    return _row(
        source,
        scope,
        label,
        now=now,
        observed=observed,
        max_age=ENDPOINT_STALE_MAX_S,
        percent=_percent(util, fraction=True),
        reset=_epoch(reset),
        unavailable=unavailable,
        stale="The last OAuth refresh failed; retained reading." if error else None,
    )


def _used_from_counts(used: Decimal | None, limit: Decimal | None) -> Decimal | None:
    if used is None or limit is None or limit <= 0 or used > limit:
        return None
    # Only publish a derived percentage if the calculation is exact. No rounding
    # a repeating decimal into a value that looks like an observed provider percent.
    num, den = used.as_integer_ratio()
    num *= 100
    lnum, lden = limit.as_integer_ratio()
    ratio = Decimal(num * lden) / Decimal(den * lnum)
    rnum, rden = ratio.as_integer_ratio()
    return ratio if num * lden * rden == den * lnum * rnum else None


def _window_info(window: Mapping, role: str | None) -> str | None:
    mins = _number(window.get("windowMins"))
    duration = f"{_decimal(mins)}m" if mins is not None and mins > 0 else None
    return ":".join(part for part in (role, duration) if part is not None) or None


def _report_meters(lane: Mapping, kind: str):
    if kind == "copilot":
        for meter, raw in _mapping(lane.get("quotas")).items():
            if not _name(meter) or not isinstance(raw, Mapping):
                continue
            unlimited = raw.get("unlimited")
            remaining_pct = _percent(raw.get("percentRemaining"), fraction=False)
            # No exact timestamp: quotaResetDate is a date, not a reset instant.
            entitlement = _number(raw.get("entitlement"))
            # The existing writer maps boolean false to null via jq // null.
            # Require positive bounded entitlement when the flag was lost.
            capped = unlimited is False or (
                unlimited is None and entitlement is not None and entitlement > 0
            )
            yield (
                meter,
                None,
                (
                    100 - remaining_pct if capped and remaining_pct is not None else None,
                    None,
                    None,
                    entitlement if capped else None,
                    None,
                    f"copilot:{meter}" if capped and entitlement is not None else "percent",
                ),
                False,
            )
        return
    meters = lane.get("meters")
    if not isinstance(meters, list):
        return
    for raw in meters:
        meter = _mapping(raw)
        name = _name(meter.get("limitId"))
        if name is None:
            continue
        plan = _name(meter.get("planType")) if kind == "codex" else None
        free = plan is not None and plan.casefold() == "free"
        if kind == "codex" and "windows" in meter:
            windows = _mapping(meter["windows"])
            for role in ("primary", "secondary"):
                window = windows.get(role)
                if isinstance(window, Mapping):
                    yield name, _window_info(window, role), _reading(window, credits=False), free
        else:
            yield name, _window_info(meter, None), _reading(meter, credits=kind == "zai"), free


def _reading(meter: Mapping, *, credits: bool):
    used, limit, left = (
        tuple(_number(meter.get(key)) for key in ("current", "allowance", "remaining"))
        if credits
        else (None, None, None)
    )
    percent = _percent(meter.get("usedPercent"), fraction=False)
    if percent is None and meter.get("usedPercent") is None and credits:
        percent = _used_from_counts(used, limit)
    return (
        percent,
        _epoch(meter.get("resetsAt")),
        used,
        limit,
        left,
        "credits" if credits else "percent",
    )


def normalize_lane_windows(
    report: Mapping | None, *, now: float, source_key: str = "throttle_lanes_report_v1"
) -> list[Subscription]:
    """Consume the retained, decoded schema-1 report in memory, once per observation.

    The older flat Codex fields are the binding projection, used only if the
    lossless windows object is absent. Report age alone cannot certify a lane
    whose producer supplied a separate sampledAt. Balance-only lanes are not quotas.
    """
    report = _mapping(report)
    lanes = report.get("lanes")
    if (
        type(report.get("schema")) is not int
        or report["schema"] != 1
        or not isinstance(lanes, list)
    ):
        return []
    interval = _epoch(report.get("intervalSeconds"))
    generated = _report_time(report.get("generatedAt"))
    max_age = (
        interval * _STALE_INTERVALS
        if interval is not None and math.isfinite(interval * _STALE_INTERVALS)
        else None
    )
    if generated is None or generated > now:
        max_age = None
    result: dict[str, Subscription] = {}
    for raw in lanes:
        lane = _mapping(raw)
        lane_id = _name(lane.get("id"))
        kind = _name(lane.get("kind"))
        if lane_id is None or kind not in {"codex", "zai", "mimo", "copilot"}:
            continue
        scope = {"provider": kind, "lane": lane_id, "family": _FAMILY[kind]}
        status = lane.get("status")
        observed = _report_time(lane.get("sampledAt")) if "sampledAt" in lane else generated
        stale = None
        unavailable = None
        if status == "stale" or (max_age is not None and now - generated > max_age):
            stale = "Retained lane observation or report is stale."
        if status not in ("ok", "exhausted", "stale"):
            unavailable = ("unknown", "The lane status does not certify a quota observation.")
        rows = list(_report_meters(lane, kind))
        if not rows:
            rows = [(None, None, (None, None, None, None, None, "percent"), False)]
        for meter, window, reading, free in rows:
            row_scope = dict(scope)
            if meter is not None:
                row_scope["meter"] = meter
            if window is not None:
                row_scope["window"] = window
            label = " · ".join(part for part in (lane_id, meter, window) if part is not None)
            percent, reset, used, limit, left, unit = reading
            row = _row(
                source_key,
                row_scope,
                label,
                now=now,
                observed=observed,
                max_age=max_age,
                unit=unit,
                percent=percent,
                reset=reset,
                used=used,
                limit=limit,
                remaining=left,
                stale=stale,
                unavailable=unavailable,
            )
            if free:
                detail = "Free plan; excluded from paid routing, not paid headroom."
                row["eligibility"] = {"paid_routing": "excluded", "basis": "source_free_plan"}
                row["reason"] = f"{row['reason']} {detail}" if row["reason"] else detail
            if row["key"] in result:
                row = _row(
                    source_key,
                    row_scope,
                    label,
                    now=now,
                    unit=unit,
                    unavailable=("error", "The report contains duplicate window identities."),
                )
            result[row["key"]] = row
    return list(result.values())
