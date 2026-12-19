"""Project admitted live v1 sections into one snapshot for Jinja, without I/O.

N02 composes independent chart/card presenters from the same admitted envelope.
This module supplies the panel hierarchy, readouts and exact values, not source
admission, provider policies, or the client refresh loop.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

VERSION = "observatory-live-v1"
_PREFIX = re.compile(r"[a-z][a-z0-9-]{0,63}")
_DECIMAL = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", re.ASCII)
_STATES = frozenset({"measured", "unknown", "stale", "error", "unavailable", "held"})
_SCOPE = ("provider", "account", "lane", "family", "meter", "window", "model")
_FRESHNESS_KINDS = {
    "live_feed": "Live feed",
    "usage_summary": "Usage summary",
    "subscription_observation": "Subscription observation",
    "prompt_cache_accounting": "Provider prompt-cache expiry",
}
_POLICY_LABELS = {
    "max_age_s": "Observation age limit",
    "ttl_s": "Cache TTL",
    "warn_s": "Warning threshold",
    "critical_s": "Critical threshold",
}


def _text(value: object) -> str | None:
    # Drop any str subclass's markup safety marker: all source text is text.
    return str(value) if isinstance(value, str) and value.strip() else None


def _number(value: object) -> str | None:
    raw = _text(value)
    return raw if raw is not None and _DECIMAL.fullmatch(raw) else None


def _time(value: object) -> dict[str, Any] | None:
    if type(value) not in (int, float) or not 0 <= value < 253_402_300_800:
        return None
    try:
        parsed = datetime.fromtimestamp(value, UTC)
    except (OverflowError, OSError, ValueError):
        return None
    clock = parsed.strftime("%d/%m/%Y %H:%M:%S")
    if parsed.microsecond:
        clock += f".{parsed.microsecond:06d}".rstrip("0")
    return {"epoch": value, "iso": parsed.isoformat(), "label": f"{clock} UTC"}


def _rows(values: object) -> tuple[Mapping, ...]:
    if not isinstance(values, (list, tuple)):
        return ()
    return tuple(row for row in values if isinstance(row, Mapping))


def _scope(row: Mapping) -> tuple[str, ...]:
    scope = row.get("scope")
    if not isinstance(scope, Mapping):
        return ()
    return tuple(
        f"{key}: {label}" for key in _SCOPE if (label := _text(scope.get(key))) is not None
    )


def _status(value: object) -> str:
    return value if isinstance(value, str) and value in _STATES else "unknown"


def _freshness(rows: object) -> dict[str, dict[str, Any]]:
    if not isinstance(rows, Mapping):
        return {}
    result = {}
    for key, entry in rows.items():
        source = _text(key)
        if source is None:
            continue
        result[source] = _source_freshness(source, entry)
    return result


def _source_freshness(source: str, entry: object) -> dict[str, Any]:
    # The object form is N04's validated optional projection; v1 strings remain valid.
    detail = entry if isinstance(entry, Mapping) and entry.get("source_key") == source else {}
    kind = _text(detail.get("kind"))
    policy = detail.get("policy")
    target_s = None
    if isinstance(policy, Mapping):
        for key in ("max_age_s", "warn_s", "ttl_s"):
            target_s = _number(policy.get(key))
            if target_s is not None:
                break
    return {
        "source": source,
        "kind": kind,
        "label": _FRESHNESS_KINDS.get(kind),
        "status": _status(detail.get("status", entry)),
        "reason": _text(detail.get("reason")),
        "observed_at": _time(detail.get("observed_at")),
        "as_of": _time(detail.get("as_of")),
        "age_s": _number(detail.get("age_s")),
        "target_s": target_s,
        "policy": tuple(
            (label, value)
            for key, label in _POLICY_LABELS.items()
            if isinstance(policy, Mapping) and (value := _number(policy.get(key))) is not None
        ),
    }


def _state(row: Mapping, observed: object, feed: Mapping | None = None) -> tuple[str, str | None]:
    status, reason = _status(row.get("status")), _text(row.get("reason"))
    if status not in {"measured", "stale"}:
        return status, reason
    if feed is not None and feed["status"] not in {"measured", "stale"}:
        return feed["status"], feed["reason"] or "Reading source is not current."
    if observed is None:
        return "unknown", "Observation time unavailable."
    if feed is not None and feed["status"] == "stale":
        return "stale", reason or feed["reason"] or "Reading source is stale."
    return status, reason


def _observation(row: Mapping, feeds: Mapping) -> dict[str, Any]:
    observed_at = _time(row.get("observed_at"))
    source = _text(row.get("source_key"))
    feed = feeds.get(source)
    if feed is not None and feed["kind"] not in {None, "live_feed"}:
        # A quota window, summary publication or provider expiry has its own clock.
        feed = None
    status, reason = _state(row, observed_at, feed)
    if source is None and status in {"measured", "stale"}:
        status, reason = "unknown", "Reading source unavailable."
    return {
        "key": _text(row.get("key")),
        "label": _text(row.get("label")) or "Unnamed observation",
        "unit": _text(row.get("unit")),
        "scope": _scope(row),
        "source": source,
        "status": status,
        "reason": reason,
        "observed_at": observed_at,
    }


def _measurements(rows: object, feeds: Mapping) -> tuple[dict, ...]:
    result = []
    for row in _rows(rows):
        out = _observation(row, feeds)
        value = _number(row.get("value")) if out["status"] in {"measured", "stale"} else None
        if out["status"] == "measured" and (value is None or out["unit"] is None):
            out.update(status="unknown", reason="Exact value or unit unavailable.")
        out["value"] = value if out["unit"] is not None else None
        result.append(out)
    return tuple(result)


def _countdown(seconds: int) -> str:
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours} h {minutes:02d} min"
    return f"{minutes} min {seconds:02d} s"


def _subscription(row: Mapping, now: dict | None) -> dict[str, Any]:
    # A source-level cache or report age does not attest this account/window.
    out = _observation(row, {})
    visible = out["status"] in {"measured", "stale"}
    for key in ("used", "limit", "remaining"):
        out[key] = _number(row.get(key)) if visible and out["unit"] is not None else None
    percent = _number(row.get("used_percent")) if visible else None
    try:
        out["percent"] = percent if percent is not None and 0 <= Decimal(percent) <= 100 else None
    except ArithmeticError:
        out["percent"] = None
    reset = _time(row.get("reset_at")) if visible else None
    if reset and out["observed_at"] and reset["epoch"] <= out["observed_at"]["epoch"]:
        if out["status"] == "measured":
            out.update(status="stale", reason="Reset boundary reached; awaiting a new observation.")
    remaining_s = math.ceil(reset["epoch"] - now["epoch"]) if reset and now else None
    if remaining_s is not None and remaining_s <= 0:
        out.update(
            status="stale", reason="Reset pending a new observation; allowance not inferred."
        )
    if out["status"] == "measured" and all(
        out[k] is None for k in ("used", "limit", "remaining", "percent")
    ):
        out.update(status="unknown", reason="Utilization was not supplied.")
    out["reset"] = reset
    out["countdown"] = (
        _countdown(remaining_s)
        if out["status"] == "measured" and remaining_s is not None and remaining_s > 0
        else None
    )
    return out


def _history(rows: object) -> tuple[dict, ...]:
    result = []
    for row in _rows(rows):
        label = _text(row.get("label")) or "Unnamed series"
        unit = _text(row.get("unit"))
        source = _text(row.get("source_key"))
        points = []
        for raw in _rows(row.get("points")):
            when = _time(raw.get("ts"))
            status, reason = _state(raw, when)
            value = _number(raw.get("value")) if status in {"measured", "stale"} else None
            if status == "measured" and (value is None or unit is None or source is None):
                status, reason = "unknown", "Exact value, unit or source unavailable."
            points.append(
                {
                    "observed_at": when,
                    "status": status,
                    "reason": reason,
                    "value": value if unit is not None and source is not None else None,
                }
            )
        result.append(
            {
                "label": label,
                "unit": unit,
                "source": source,
                "scope": _scope(row),
                "points": tuple(points),
            }
        )
    return tuple(result)


def build_live_panel(
    envelope: Mapping | None,
    *,
    now: int | float | None,
    frozen: bool = False,
    instance_id: str = "ob-live",
) -> dict[str, Any] | None:
    """Return a display projection or None when live must be absent (frozen)."""
    if frozen:
        return None
    if _PREFIX.fullmatch(instance_id) is None:
        raise ValueError("Invalid live panel instance ID")
    view: dict[str, Any] = {"id": instance_id, "available": False}
    if not isinstance(envelope, Mapping) or envelope.get("version") != VERSION:
        return view
    evaluated_at = _time(now)
    feeds = _freshness(envelope.get("freshness"))
    gauges = _measurements(envelope.get("gauges"), feeds)
    rates = _measurements(envelope.get("rates"), feeds)
    subscriptions = tuple(
        _subscription(row, evaluated_at) for row in _rows(envelope.get("subscriptions"))
    )
    return view | {
        "available": True,
        "observed_at": _time(envelope.get("observed_at")),
        "evaluated_at": evaluated_at,
        "gauges": gauges,
        "rates": rates,
        "health": _measurements(envelope.get("health"), feeds),
        "subscriptions": subscriptions,
        "subscription_first": any(row["status"] == "measured" for row in subscriptions),
        "cache": _measurements(envelope.get("cache"), feeds),
        "history": _history(envelope.get("history")),
        "freshness": tuple(feeds.values()),
    }
