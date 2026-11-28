"""Presentation-only cards for admitted observatory-live-v1 Subscription mappings."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from math import ceil
from typing import Any

Window = Mapping[str, Any]
Details = Callable[[Window, Window], Mapping[str, Any]]
Eligibility = Mapping[tuple[str, str], Mapping[str, object]]
_SCOPE_FIELDS = ("provider", "account", "window", "lane", "family", "meter", "model")
_STATES = {"measured", "stale", "unknown", "held", "error", "unavailable"}


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _amount(value: object) -> Decimal | None:
    if not isinstance(value, str):
        return None
    try:
        number = Decimal(value)
    except ArithmeticError:
        return None
    return number if number.is_finite() and number >= 0 else None


def _time(value: object) -> datetime | None:
    if type(value) not in (int, float):
        return None
    try:
        return datetime.fromtimestamp(value, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _timestamp(value: datetime | None) -> dict[str, str] | None:
    if value is None:
        return None
    return {"datetime": value.isoformat(), "label": f"{value:%d/%m/%Y %H:%M:%S} UTC"}


def _duration(seconds: float) -> str:
    days, remainder = divmod(ceil(seconds), 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, secs = divmod(remainder, 60)
    return " ".join(
        f"{n}{suffix}" for n, suffix in zip((days, hours, minutes), "dhm", strict=True) if n
    ) + (f" {secs}s" if days or hours or minutes else f"{secs}s")


def _scope(window: Window) -> dict[str, str]:
    raw = window.get("scope")
    if not isinstance(raw, Mapping):
        return {}
    return {key: value for key in _SCOPE_FIELDS if (value := _text(raw.get(key))) is not None}


def _state(
    window: Window, now: datetime | None, observed: datetime | None, reset: datetime | None
) -> tuple[str, str | None]:
    status = _text(window.get("status"))
    reason = _text(window.get("reason"))
    if status == "measured":
        if now is None or observed is None or observed > now:
            return "unknown", "Source observation time is unavailable or invalid."
        if reset is not None and reset <= now:
            return (
                "stale",
                "The reported reset time has passed. Waiting for a new source observation.",
            )
    return (status if status in _STATES else "unknown"), reason


def _basis(window: Window) -> tuple[Decimal | None, Decimal | None, Decimal | None, Decimal | None]:
    percentage = _amount(window.get("used_percent"))
    if percentage is not None and percentage > 100:
        percentage = None
    if _text(window.get("unit")) is None:
        return None, None, None, percentage
    used, limit, remaining = (
        _amount(window.get(field)) for field in ("used", "limit", "remaining")
    )
    return used, limit, remaining, percentage


def _reset(window: Window, status: str, now: datetime | None) -> tuple[datetime | None, str]:
    if status not in {"measured", "stale"}:
        return None, "Unknown"
    reset = _time(window.get("reset_at"))
    if reset is None:
        return None, "Unknown"
    if now is None:
        return reset, "Countdown unavailable"
    if reset <= now:
        return reset, "Reset pending a new observation"
    if status == "stale":
        return reset, "Countdown unavailable from stale observation"
    return reset, _duration((reset - now).total_seconds())


def _same_series(current: Window, prior: Window) -> bool:
    scope = _scope(current)
    identified = bool(scope.get("account") or {"lane", "family", "meter"} <= scope.keys())
    return (
        identified
        and ("window" in scope or {"lane", "family", "meter"} <= scope.keys())
        and scope == _scope(prior)
        and all(
            _text(current.get(k)) is not None and current.get(k) == prior.get(k)
            for k in ("key", "source_key", "unit")
        )
    )


def _delta(
    current: Window, previous: Sequence[Window], details_for: Details | None
) -> dict[str, Any] | None:
    # N02 binds N09's comparison to the source's real age policy. No local substitute.
    if details_for is None:
        return None
    candidates = [item for item in previous if _same_series(current, item)]
    if len(candidates) != 1:
        return None
    prior = candidates[0]
    raw = details_for(prior, current).get("delta")
    if not isinstance(raw, Mapping) or raw.get("status") != "measured":
        return None
    native_unit = current["unit"]
    expected_unit = "percentage_points" if native_unit == "percent" else native_unit
    value = _amount(raw.get("value"))
    if value is None or raw.get("unit") != expected_unit:
        return None
    return {
        "value": f"+{value}" if value else str(value.copy_abs()),
        "unit": "percentage points" if native_unit == "percent" else native_unit,
        "from": _timestamp(_time(prior.get("observed_at"))),
        "to": _timestamp(_time(current.get("observed_at"))),
    }


def _calendar_date(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return value if parsed.isoformat() == value else None


def _source_details(window: Window, metadata: Eligibility) -> Mapping[str, object]:
    source, key = _text(window.get("source_key")), _text(window.get("key"))
    embedded = window.get("eligibility")
    # Only an explicit owner-supplied exclusion is supported inside the legacy DTO.
    exclusion = (
        {"paid_routing": "excluded"}
        if isinstance(embedded, Mapping) and embedded.get("paid_routing") == "excluded"
        else {}
    )
    details = metadata.get((source, key), {}) if source is not None and key is not None else {}
    return dict(details) | exclusion


def _eligibility(row: Mapping[str, object]) -> str:
    paid = row.get("paid_eligible")
    state = row.get("paid_routing")
    if state == "excluded" or paid is False:
        return "Excluded from paid routing; observed usage is not paid headroom."
    if state == "eligible" or paid is True:
        return "Eligible for paid routing; this observation is for this window only."
    return "Unknown; observed usage does not establish eligibility."


def subscription_cards(
    current: Sequence[Window],
    *,
    now: int | float,
    previous: Sequence[Window] = (),
    details_for: Details | None = None,
    eligibility: Eligibility | None = None,
    live_bindings: bool = False,
) -> tuple[dict[str, Any], ...]:
    """Build SSR context from the admitted cache cut and server UTC epoch.

    Bind details_for to N09 with the existing per-source max age, or omit it.
    Eligibility is separate admitted metadata keyed by exact (source_key, key).
    Enable live_bindings only inside N02’s eligible live panel, never frozen/as_of.
    No implicit storage, collection, identity join, entitlement, or ticking clock.
    """
    server_time = _time(now)
    # DOM v1 keys by section + key (not source); colliding rows stay server-only.
    live_keys = Counter(_text(window.get("key")) for window in current) if live_bindings else {}
    cards = []
    for window in current:
        observed = _time(window.get("observed_at"))
        scheduled_reset = _time(window.get("reset_at"))
        status, reason = _state(window, server_time, observed, scheduled_reset)
        reset, countdown = _reset(window, status, server_time)
        used, limit, remaining, percentage = (
            _basis(window) if status in {"measured", "stale"} else (None, None, None, None)
        )
        details = _source_details(window, eligibility or {})
        reset_date = (
            _calendar_date(details.get("reset_date"))
            if reset is None and status in ("measured", "stale")
            else None
        )
        key = _text(window.get("key"))
        cards.append(
            {
                "label": _text(window.get("label")) or "Subscription window",
                "live_key": key if live_keys.get(key) == 1 and status == "measured" else None,
                "reset_epoch": window.get("reset_at")
                if reset is not None and status == "measured"
                else None,
                "scope": _scope(window),
                "unit": _text(window.get("unit")),
                "eligibility": _eligibility(details),
                "plan": _text(details.get("plan")),
                "quota_state": "Unlimited (reported)"
                if details.get("quota_state") == "unlimited"
                else None,
                "reset_date": reset_date,
                "status": status,
                "reason": reason,
                "used": used,
                "used_percent": percentage,
                "limit": limit,
                "remaining": remaining,
                "observed": _timestamp(observed),
                "age": _duration((server_time - observed).total_seconds())
                if server_time is not None and observed is not None and observed <= server_time
                else None,
                "reset": _timestamp(reset),
                "countdown": countdown,
                "delta": _delta(window, previous, details_for) if status == "measured" else None,
            }
        )
    return tuple(cards)
