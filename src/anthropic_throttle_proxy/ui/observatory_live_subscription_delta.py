"""Optional subscription details for two source-admitted observatory-live-v1 readings.

The caller supplies the source's existing age policy and distinct observations
from the normalized cache, not from gauge scrapes or UI refresh ticks. The
subscription key/account must already be source-qualified by the caller; this
helper never admits sources, joins identities, stores history, or polls.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import ROUND_HALF_EVEN, Context, Decimal, Inexact, localcontext
from typing import TypedDict


class _Delta(TypedDict):
    value: str | None
    unit: str | None
    elapsed_seconds: str | None
    burn_rate: str | None
    burn_rate_unit: str | None
    burn_rate_rounded: bool | None
    status: str
    reason: str | None


class _Countdown(TypedDict):
    reset_at: int | float | None
    remaining_seconds: str | None
    phase: str
    status: str
    reason: str | None


class SubscriptionDetails(TypedDict):
    delta: _Delta
    countdown: _Countdown


_DecimalText = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,4})?")
_SCOPE_KEYS = frozenset(("provider", "account", "model", "lane", "family", "meter", "window"))
_PAIR_KEYS = ("account", "meter", "window")
_OTHER_STATES = ("unknown", "stale", "error", "unavailable", "held")


def _amount(value: object) -> Decimal | None:
    # Bound extreme wire encodings, not valid subscriptions or source-age policy.
    if not isinstance(value, str) or len(value) > 128 or not _DecimalText.fullmatch(value):
        return None
    number = Decimal(value)
    if number < 0 or abs(number.as_tuple().exponent) > 128 or number.adjusted() > 128:
        return None
    return number


def _epoch(value: object) -> Decimal | None:
    if type(value) not in (int, float) or not 0 <= value < 10**20:
        return None
    number = Decimal(str(value))
    return number if number.as_tuple().exponent >= -128 else None


def _text(number: Decimal) -> str:
    if not number:
        return "0"
    text = format(number, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _reading_state(
    reading: Mapping[str, object] | None, now: Decimal | None, age_limit: Decimal | None
) -> tuple[str, str | None, Decimal | None]:
    if reading is None:
        return "unknown", "Source observation is missing", None
    status = reading.get("status")
    observed = _epoch(reading.get("observed_at"))
    if status in _OTHER_STATES and status != "stale":
        return status, f"Source observation is {status}", observed
    if status not in ("measured", "stale") or now is None or observed is None or observed > now:
        return "unknown", "Actual source observation clock is missing or invalid", None
    if status == "stale" or (age_limit is not None and now - observed >= age_limit):
        return "stale", "Source observation is stale", observed
    if age_limit is None:
        return "unknown", "Source's maximum observation age is not established", observed
    return "measured", None, observed


def _countdown(
    reading: Mapping[str, object] | None,
    now: Decimal | None,
    reading_state: tuple[str, str | None, Decimal | None],
) -> _Countdown:
    status, reason, observed = reading_state
    raw = reading.get("reset_at") if reading else None
    reset = _epoch(raw)
    result: _Countdown = {
        "reset_at": None,
        "remaining_seconds": None,
        "phase": "unknown",
        "status": status,
        "reason": reason,
    }
    if status not in ("measured", "stale"):
        return result
    if now is None or observed is None or reset is None or observed >= reset:
        return result | {
            "status": "unknown",
            "reason": "No observed reset after the source observation",
        }
    if now >= reset:
        return result | {
            "reset_at": raw,
            "remaining_seconds": "0",
            "phase": "reset-pending",
            "reason": "Observed reset reached; awaiting another source observation",
        }
    return result | {"reset_at": raw, "remaining_seconds": _text(reset - now), "phase": "counting"}


def _identity(reading: Mapping[str, object]) -> tuple | None:
    scope = reading.get("scope")
    parts = tuple(reading.get(key) for key in ("source_key", "key", "unit"))
    if not all(isinstance(part, str) and part.strip() for part in parts):
        return None
    if not isinstance(scope, Mapping) or not all(key in scope for key in _PAIR_KEYS):
        return None
    if not all(
        key in _SCOPE_KEYS and isinstance(value, str) and value.strip()
        for key, value in scope.items()
    ):
        return None
    return (*parts, dict(scope))


def _percent(reading: Mapping[str, object]) -> Decimal | None:
    supplied, used = reading.get("used_percent"), reading.get("used")
    pct = _amount(supplied if supplied is not None else used)
    if pct is None or pct > 100 or (used is not None and _amount(used) != pct):
        return None
    return pct


def _amounts(
    older: Mapping[str, object], newer: Mapping[str, object], unit: str
) -> tuple[Decimal | None, Decimal | None, str | None]:
    old_raw, new_raw = older.get("limit"), newer.get("limit")
    before, after = _amount(old_raw), _amount(new_raw)
    if old_raw is not None or new_raw is not None:
        if before is None or before <= 0 or before != after:
            return None, None, "Denominator changed or is unqualified"
    if unit == "percent":
        if before is not None and before != 100:
            return None, None, "Percent denominator is not on the 0–100 scale"
        return _percent(older), _percent(newer), None
    if before is None:
        return None, None, "Absolute usage denominator is unknown"
    return _amount(older.get("used")), _amount(newer.get("used")), None


def _delta(
    older: Mapping[str, object] | None,
    newer: Mapping[str, object] | None,
    now: Decimal | None,
    age_limit: Decimal | None,
    newest: tuple[str, str | None, Decimal | None],
    *,
    identity_pair: tuple[tuple | None, tuple | None] | None = None,
    identity_reason: str = "Source, account, meter, window or unit is missing or changed",
) -> _Delta:
    result: _Delta = {
        "value": None,
        "unit": None,
        "elapsed_seconds": None,
        "burn_rate": None,
        "burn_rate_unit": None,
        "burn_rate_rounded": None,
        "status": "unknown",
        "reason": None,
    }
    new_state, reason, new_time = newest
    if new_state != "measured":
        return result | {"status": new_state, "reason": reason}
    old_state, reason, old_time = _reading_state(older, now, age_limit)
    if old_state != "measured":
        return result | {"status": old_state, "reason": reason}
    if older is None or newer is None or now is None or old_time is None or new_time is None:
        return result | {"reason": "Two source observations are required"}
    before_identity, identity = (
        (_identity(older), _identity(newer)) if identity_pair is None else identity_pair
    )
    if identity is None or before_identity != identity:
        return result | {"reason": identity_reason}
    reset = _epoch(newer.get("reset_at"))
    if reset is None or reset != _epoch(older.get("reset_at")) or now >= reset:
        return result | {"reason": "Observed reset is unknown, reached or changed"}
    if old_time >= new_time:
        return result | {"reason": "Source observations are not strictly ordered"}
    native_unit = identity[2]
    before, after, reason = _amounts(older, newer, native_unit)
    if before is None or after is None:
        return result | {
            "reason": reason or "Both observations must supply used quota in the same unit"
        }
    if after < before:
        return result | {"reason": "Used quota decreased within one reset window; burn is unknown"}
    delta, elapsed = after - before, new_time - old_time
    # These bounded inputs admit every terminating quotient within 1024 digits.
    # For repeating rates keep the exact inputs and mark the rounded display rate.
    with localcontext(Context(prec=1024, rounding=ROUND_HALF_EVEN)) as ctx:
        rate = delta / elapsed
        rounded = ctx.flags[Inexact]
        if rounded:
            ctx.prec = 28
            rate = delta / elapsed
    unit = "percentage_points" if native_unit == "percent" else native_unit
    return result | {
        "value": _text(delta),
        "unit": unit,
        "elapsed_seconds": _text(elapsed),
        "burn_rate": _text(rate),
        "burn_rate_unit": f"{unit}/s",
        "burn_rate_rounded": rounded,
        "status": "measured",
    }


def subscription_details(
    older: Mapping[str, object] | None,
    newer: Mapping[str, object] | None,
    *,
    now: int | float,
    max_age_s: int | float | None,
) -> SubscriptionDetails:
    """Return optional per-subscription delta/countdown, without modifying inputs.

    Missing age policy stays unknown. Cached stale values can supply a labeled
    countdown only. Pair changes are elapsed observations, not forecasts or an
    ordered history. Native count/credit/currency usage never uses used_percent.
    """
    evaluated, age_limit = _epoch(now), _epoch(max_age_s) or None
    with localcontext(Context(prec=400, rounding=ROUND_HALF_EVEN)):
        newest = _reading_state(newer, evaluated, age_limit)
        return {
            "delta": _delta(older, newer, evaluated, age_limit, newest),
            "countdown": _countdown(newer, evaluated, newest),
        }


_LANE_PAIR_KEYS = frozenset(("provider", "lane", "family", "meter", "window"))
_LANE_WINDOW = re.compile(r"[^:\s]{1,64}:[1-9][0-9]{0,8}m")


def _lane_identity(
    reading: Mapping[str, object] | None, presentation: Mapping[str, object] | None
) -> tuple | None:
    if reading is None or not isinstance(presentation, Mapping):
        return None
    scope = reading.get("scope")
    if not isinstance(scope, Mapping) or not _LANE_PAIR_KEYS <= scope.keys():
        return None
    if not all(
        key in _SCOPE_KEYS and isinstance(value, str) and value.strip()
        for key, value in scope.items()
    ):
        return None
    parts = tuple(reading.get(key) for key in ("source_key", "key", "unit"))
    if not all(isinstance(part, str) and part.strip() for part in parts):
        return None
    if _LANE_WINDOW.fullmatch(scope["window"]) is None:
        return None
    if any(presentation.get(key) != reading[key] for key in ("source_key", "key")):
        return None
    detail = presentation.get("presentation")
    plan = detail.get("plan") if isinstance(detail, Mapping) else None
    if not isinstance(plan, str) or not plan.strip():
        return None
    return (*parts, dict(scope), plan)


def source_lane_subscription_details(
    older: Mapping[str, object] | None,
    newer: Mapping[str, object] | None,
    *,
    older_presentation: Mapping[str, object] | None,
    newer_presentation: Mapping[str, object] | None,
    now: int | float,
    max_age_s: int | float | None,
) -> SubscriptionDetails:
    """Compare two observations of one source-local lane, without claiming account custody.

    Each presentation record is bound to its own observation's source_key/key and
    contains its source-observed plan under presentation.plan. Callers retain those
    records with the corresponding observations; the latest plan cannot qualify an
    older reading. Window role and duration, plan, scope, unit and reset must agree.
    """
    evaluated, age_limit = _epoch(now), _epoch(max_age_s) or None
    pair = (_lane_identity(older, older_presentation), _lane_identity(newer, newer_presentation))
    with localcontext(Context(prec=400, rounding=ROUND_HALF_EVEN)):
        newest = _reading_state(newer, evaluated, age_limit)
        return {
            "delta": _delta(
                older,
                newer,
                evaluated,
                age_limit,
                newest,
                identity_pair=pair,
                identity_reason=(
                    "Source-local lane, plan, meter, window or unit is missing or changed"
                ),
            ),
            "countdown": _countdown(newer, evaluated, newest),
        }
