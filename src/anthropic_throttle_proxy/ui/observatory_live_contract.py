"""Validate the frozen Observatory live wire shapes without reading any source."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

VERSION = "observatory-live-v1"
SectionValidator = Callable[[Mapping[str, object]], Mapping[str, object]]
_STATES = frozenset(("measured", "unknown", "stale", "error", "unavailable", "held"))
_EMPTY_STATES = _STATES - {"measured", "stale"}
_SCOPE_KEYS = frozenset(("provider", "account", "model", "lane", "family", "meter", "window"))
_SAMPLE_KINDS = frozenset(
    ("counter", "gauge", "histogram_bucket", "histogram_sum", "histogram_count", "unknown")
)
_MEASUREMENT_KINDS = frozenset(("gauge", "counter", "rate", "ratio", "duration", "count"))
_SECRET = re.compile(
    r"(?:^|_)(?:authorization|credential|credentials|password|secret|"
    r"api_key|access_token|refresh_token|bearer_token|token_file|cookie)(?:$|_)"
)
_DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,4})?")
_BASE = frozenset(("key", "label", "scope", "source_key"))
_READING = frozenset(("status", "observed_at", "reason"))
_MEASUREMENT = _BASE | _READING | {"value", "unit", "kind"}
_SUBSCRIPTION = (
    _BASE | _READING | {"unit", "used", "limit", "remaining", "used_percent", "reset_at"}
)
_ENVELOPE = frozenset(
    (
        "version",
        "observed_at",
        "source_key",
        "generation",
        "gauges",
        "subscriptions",
        "cache",
        "rates",
        "latency",
        "health",
        "history",
        "freshness",
    )
)


class LiveContractError(ValueError):
    """Only structural locations and fixed reasons appear in diagnostics."""


def _fail(path: str, reason: str) -> None:
    raise LiveContractError(f"{path}: {reason}")


def _text(value: object, path: str, *, limit: int = 2048) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        _fail(path, "expected bounded nonempty text")
    return value


def _mapping(value: object, path: str) -> dict:
    if not isinstance(value, Mapping) or len(value) > 256:
        _fail(path, "expected bounded mapping")
    if any(not isinstance(k, str) or _SECRET.search(k.lower().replace("-", "_")) for k in value):
        _fail(path, "invalid or secret-bearing field")
    return dict(value)


def _object(value: object, fields: set | frozenset, path: str) -> dict:
    result = _mapping(value, path)
    if result.keys() != fields:
        _fail(path, "missing or unchecked fields")
    return result


def _array(value: object, path: str, *, limit: int = 4096) -> list:
    if not isinstance(value, (list, tuple)) or len(value) > limit:
        _fail(path, "expected bounded array")
    return list(value)


def _epoch(value: object, path: str, *, nullable: bool = False) -> int | float | None:
    if value is None and nullable:
        return None
    if type(value) not in (int, float) or not 0 <= value < 2**53 or not math.isfinite(value):
        _fail(path, "expected finite epoch seconds")
    return value


def _quantity(value: object, path: str) -> str | None:
    if value is None:
        return None
    if type(value) is int and value.bit_length() > 4096:
        _fail(path, "integer outside bounds")
    if type(value) is int or isinstance(value, Decimal):
        value = str(value)
    if not isinstance(value, str) or len(value) > 256 or _DECIMAL.fullmatch(value) is None:
        _fail(path, "expected exact decimal text or null")
    try:
        number = Decimal(value)
    except InvalidOperation:
        _fail(path, "invalid decimal")
    if not number.is_finite() or abs(number.as_tuple().exponent) > 1024:
        _fail(path, "decimal outside bounds")
    return value


def _scope(value: object, path: str) -> dict[str, str]:
    scope = _mapping(value, path)
    if not scope.keys() <= _SCOPE_KEYS:
        _fail(path, "unchecked scope dimension")
    return {key: _text(item, path, limit=256) for key, item in scope.items()}


def _header(value: dict, path: str) -> None:
    if value["version"] != VERSION:
        _fail(path, "unsupported wire version")
    value["observed_at"] = _epoch(value["observed_at"], path + ".observed_at")
    value["source_key"] = _text(value["source_key"], path + ".source_key", limit=256)
    if value["generation"] is not None:
        value["generation"] = _text(value["generation"], path + ".generation", limit=256)


def _state(value: object, path: str) -> str:
    if not isinstance(value, str) or value not in _STATES:
        _fail(path, "unknown observation state")
    return value


def _reading(row: dict, clock: int | float, path: str, quantities: tuple[str, ...]) -> None:
    row["status"] = _state(row["status"], path + ".status")
    row["observed_at"] = _epoch(row["observed_at"], path + ".observed_at", nullable=True)
    if row["observed_at"] is not None and row["observed_at"] > clock:
        _fail(path, "observation is after snapshot")
    if row["reason"] is not None:
        row["reason"] = _text(row["reason"], path + ".reason")
    if row["status"] != "measured" and row["reason"] is None:
        _fail(path, "non-measured observation needs a reason")
    if row["status"] in {"measured", "stale"} and row["observed_at"] is None:
        _fail(path, "retained observation needs its source clock")
    for name in quantities:
        row[name] = _quantity(row[name], path + "." + name)
        if row["status"] in _EMPTY_STATES and row[name] is not None:
            _fail(path, "unavailable observation cannot carry a quantity")


def _base(row: dict, path: str) -> None:
    for name in ("key", "label", "source_key"):
        row[name] = _text(row[name], path + "." + name)
    row["scope"] = _scope(row["scope"], path + ".scope")
    row["unit"] = _text(row["unit"], path + ".unit", limit=128)


def _measurement(value: object, clock: int | float, path: str) -> dict:
    row = _object(value, _MEASUREMENT, path)
    _base(row, path)
    if not isinstance(row["kind"], str) or row["kind"] not in _MEASUREMENT_KINDS:
        _fail(path, "unknown measurement kind")
    _reading(row, clock, path, ("value",))
    if row["status"] == "measured" and row["value"] is None:
        _fail(path, "measured value is missing")
    return row


def _subscription(value: object, clock: int | float, path: str) -> dict:
    row = _object(value, _SUBSCRIPTION, path)
    _base(row, path)
    _reading(row, clock, path, ("used", "limit", "remaining", "used_percent"))
    row["reset_at"] = _epoch(row["reset_at"], path + ".reset_at", nullable=True)
    return row


def _series(value: object, clock: int | float, path: str) -> dict:
    row = _object(value, _BASE | {"unit", "points"}, path)
    _base(row, path)
    points = []
    previous = None
    for item in _array(row["points"], path + ".points", limit=720):
        point = _object(item, {"ts", "value", "status", "reason"}, path + ".points[]")
        point["ts"] = _epoch(point["ts"], path + ".points[].ts")
        if point["ts"] > clock or (previous is not None and point["ts"] <= previous):
            _fail(path + ".points", "source times are not strictly ordered within snapshot")
        previous = point["ts"]
        converted = {
            "observed_at": point["ts"],
            "value": point["value"],
            "status": point["status"],
            "reason": point["reason"],
        }
        _reading(converted, clock, path + ".points[]", ("value",))
        if converted["status"] == "measured" and converted["value"] is None:
            _fail(path + ".points", "measured point is missing")
        points.append(point | {key: converted[key] for key in ("value", "status", "reason")})
    return row | {"points": points}


def _owner_json(value: object, path: str, depth: int = 0) -> Any:
    if depth > 12:
        _fail(path, "owner projection is too deep")
    if value is None or type(value) is bool:
        return value
    if isinstance(value, str):
        if len(value) > 4096:
            _fail(path, "owner text is too large")
        return value
    if type(value) is int:
        if value.bit_length() > 4096:
            _fail(path, "owner integer outside bounds")
        return value
    if type(value) is float:
        if not math.isfinite(value):
            _fail(path, "non-finite owner quantity")
        return value
    if isinstance(value, Decimal):
        return _quantity(value, path)
    if isinstance(value, Mapping):
        return {
            key: _owner_json(item, path + ".field", depth + 1)
            for key, item in _mapping(value, path).items()
        }
    if isinstance(value, (list, tuple)):
        return [_owner_json(item, path + "[]", depth + 1) for item in _array(value, path)]
    _fail(path, "owner projection is not JSON data")


def _owner_section(value: object, validator: SectionValidator | None, path: str) -> dict:
    value = _mapping(value, path)
    if validator is None:
        _fail(path, "typed owner validator is required")
    try:
        projected = validator(value)
    except (ValueError, TypeError, KeyError, OverflowError):
        _fail(path, "typed owner validation failed")
    return _owner_json(_mapping(projected, path), path)


def _identity(row: dict) -> tuple:
    return (row["source_key"], row["key"])


def _check_identities(rows: list[dict], seen: dict[tuple, tuple], path: str) -> None:
    local = set()
    for row in rows:
        key = _identity(row)
        identity = (dict(row["scope"]), row["unit"], row.get("kind"))
        if key in local:
            _fail(path, "duplicate observation identity")
        local.add(key)
        if key in seen and identity != seen[key]:
            _fail(path, "scope, unit or kind changed for one observation identity")
        seen[key] = identity


def validate_snapshot(payload: Mapping[str, object]) -> dict[str, Any]:
    """Validate exact metric labels and source clocks; never admit an absent sample."""
    result = _object(
        payload, {"version", "observed_at", "source_key", "generation", "samples"}, "snapshot"
    )
    _header(result, "snapshot")
    samples = []
    seen = set()
    fields = {"name", "labels", "value", "kind", "status", "observed_at", "source_key"}
    for item in _array(result["samples"], "snapshot.samples"):
        sample = _object(item, fields, "snapshot.samples[]")
        sample["name"] = _text(sample["name"], "snapshot.samples[].name", limit=256)
        sample["labels"] = {
            key: _text(value, "snapshot.samples[].labels", limit=256)
            for key, value in _mapping(sample["labels"], "snapshot.samples[].labels").items()
        }
        if sample["source_key"] != result["source_key"]:
            _fail("snapshot.samples", "sample belongs to a different source")
        if not isinstance(sample["kind"], str) or sample["kind"] not in _SAMPLE_KINDS:
            _fail("snapshot.samples", "unknown metric kind")
        sample["status"] = _state(sample["status"], "snapshot.samples[].status")
        sample["value"] = _quantity(sample["value"], "snapshot.samples[].value")
        sample["observed_at"] = _epoch(
            sample["observed_at"], "snapshot.samples[].observed_at", nullable=True
        )
        if sample["status"] in {"measured", "stale"} and sample["observed_at"] is None:
            _fail("snapshot.samples", "retained sample needs its source clock")
        if sample["observed_at"] is not None and sample["observed_at"] > result["observed_at"]:
            _fail("snapshot.samples", "sample is after snapshot")
        if (sample["status"] == "measured" and sample["value"] is None) or (
            sample["status"] in _EMPTY_STATES and sample["value"] is not None
        ):
            _fail("snapshot.samples", "quantity contradicts observation state")
        identity = (sample["name"], tuple(sorted(sample["labels"].items())))
        if identity in seen:
            _fail("snapshot.samples", "duplicate metric sample")
        seen.add(identity)
        samples.append(sample)
    return result | {"samples": samples}


def _subscription_extensions(
    values: object, subscriptions: list[dict], validator: SectionValidator | None
) -> list[dict]:
    path = "envelope.subscription_details"
    if validator is None:
        _fail(path, "typed subscription details validator is required")
    admitted = {_identity(row) for row in subscriptions}
    seen = set()
    result = []
    for value in _array(values, path, limit=512):
        raw = _mapping(value, path + "[]")
        key = tuple(_text(raw.get(name), path + "[].identity") for name in ("source_key", "key"))
        projected = _owner_section(raw, validator, path + "[]")
        if key not in admitted or key in seen:
            _fail(path, "detail does not bind once to a current subscription")
        if tuple(projected.get(name) for name in ("source_key", "key")) != key:
            _fail(path, "typed projection changed subscription identity")
        seen.add(key)
        result.append(projected)
    return result


def validate_envelope(
    payload: Mapping[str, object],
    *,
    latency_validator: SectionValidator | None = None,
    freshness_validator: SectionValidator | None = None,
    subscription_details_validator: SectionValidator | None = None,
) -> dict[str, Any]:
    """Return a detached v1 projection; non-core detail requires its typed owner seam.

    The latency callback receives one normalized histogram. The freshness callback
    receives one per-source detail mapping. State-only freshness needs no callback.
    """
    raw = _mapping(payload, "envelope")
    fields = _ENVELOPE | {"subscription_details"} if "subscription_details" in raw else _ENVELOPE
    result = _object(raw, fields, "envelope")
    _header(result, "envelope")
    clock = result["observed_at"]
    seen: dict[tuple, tuple] = {}
    for section in ("gauges", "cache", "rates", "health", "subscriptions", "history"):
        convert = (
            _subscription
            if section == "subscriptions"
            else (_series if section == "history" else _measurement)
        )
        rows = [
            convert(item, clock, "envelope." + section + "[]")
            for item in _array(result[section], "envelope." + section, limit=512)
        ]
        _check_identities(rows, seen, "envelope." + section)
        result[section] = rows
    result["latency"] = [
        _owner_section(item, latency_validator, "envelope.latency[]")
        for item in _array(result["latency"], "envelope.latency", limit=256)
    ]
    freshness = {}
    for key, item in _mapping(result["freshness"], "envelope.freshness").items():
        _text(key, "envelope.freshness.source", limit=256)
        if isinstance(item, str):
            freshness[key] = _state(item, "envelope.freshness.state")
        else:
            projected = _owner_section(item, freshness_validator, "envelope.freshness.detail")
            if "source_key" in projected and projected["source_key"] != key:
                _fail("envelope.freshness", "detail belongs to a different source")
            freshness[key] = projected
    if "subscription_details" in result:
        result["subscription_details"] = _subscription_extensions(
            result["subscription_details"], result["subscriptions"], subscription_details_validator
        )
    return result | {"freshness": freshness}


def serialize_snapshot(payload: Mapping[str, object]) -> str:
    return json.dumps(validate_snapshot(payload), ensure_ascii=False, allow_nan=False)


def serialize_envelope(
    payload: Mapping[str, object],
    *,
    latency_validator: SectionValidator | None = None,
    freshness_validator: SectionValidator | None = None,
    subscription_details_validator: SectionValidator | None = None,
) -> str:
    return json.dumps(
        validate_envelope(
            payload,
            latency_validator=latency_validator,
            freshness_validator=freshness_validator,
            subscription_details_validator=subscription_details_validator,
        ),
        ensure_ascii=False,
        allow_nan=False,
    )
