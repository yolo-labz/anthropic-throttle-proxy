"""Pure v1 identity for already admitted observations, not an auth or freshness check."""

import hashlib
import json
import re
from collections.abc import Mapping
from typing import TypedDict

_DIMENSIONS = ("provider", "account", "model", "lane", "family", "meter", "window")
_ACCOUNT_WINDOW = ("provider", "account", "window")
_REQUIRED_LABELS = {
    "anthropic_account_usage_fraction": ("account", "window"),
    "anthropic_account_resets_at_seconds": ("account", "window"),
    "anthropic_account_scoped_utilization": ("account", "model"),
    "subscription_lane_used_percent": ("lane", "family", "meter"),
}
_METRIC_DIMENSIONS = {
    "anthropic_account_usage_fraction": _ACCOUNT_WINDOW,
    "anthropic_account_resets_at_seconds": _ACCOUNT_WINDOW,
    "anthropic_account_scoped_utilization": ("provider", "account", "model", "window"),
    "subscription_lane_used_percent": ("provider", "lane", "family", "meter", "window"),
    "anthropic_tokens_total": ("provider", "model"),
    "anthropic_request_duration_seconds": ("provider", "model"),
    "anthropic_inflight": ("provider",),
    "anthropic_queued": ("provider",),
}
# Their only identity is a bearer hash; discarding it would merge different rows.
_BEARER_METRICS = {"anthropic_inflight_per_bearer", "anthropic_queued_per_bearer"}
_TOKEN_KINDS = {"input", "output", "cache_read", "cache_creation"}
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_UNIT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*(?:/[A-Za-z0-9][A-Za-z0-9_.:-]*)?")
_CREDENTIAL = re.compile(
    r"\b(?:bearer|basic)\s+\S|://"
    r"|\b(?:api[-_ ]?key|password|secret|(?:access|refresh)[-_ ]?token)\s*[=:]"
    r"|\b(?:sk-ant-|sk-proj-|sk-[a-z0-9]{16}|gsk_|gh[pousr]_|github_pat_"
    r"|xox[baprs]-|tp-[a-z0-9]{16}|eyJ[a-z0-9_-]+\.[a-z0-9_-]+\.)",
    re.IGNORECASE,
)


class ScopeIdentity(TypedDict):
    key: str
    label: str
    scope: dict[str, str]
    unit: str
    source_key: str


def _safe_label(value: object) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= 128
        and bool(value.strip())
        and value.isprintable()
        and "<" not in value
        and ">" not in value
        and _CREDENTIAL.search(value) is None
    )


def scope_identity(
    source_key: str,
    signal: str,
    unit: str,
    labels: Mapping[str, object],
    *,
    account_label: str | None = None,
) -> ScopeIdentity | None:
    """Project source labels into the five v1 measurement/series identity fields.

    Supply a non-secret source identifier and the exact signal and unit. For
    retained views, pass only admitted source dimensions (e.g. a configured
    account label as account). An existing display label can override the account
    text without changing the key. This is plain text, not HTML or authorization.
    Compare observations only within compatible windows and reset epochs.
    """
    for value, pattern in ((source_key, _IDENTIFIER), (signal, _IDENTIFIER), (unit, _UNIT)):
        if not _safe_label(value) or pattern.fullmatch(value) is None:
            return None
    if signal in _BEARER_METRICS or signal == "anthropic_request_duration_seconds_bucket":
        return None

    scope = {}
    for dimension in _METRIC_DIMENSIONS.get(signal, _DIMENSIONS):
        value = labels.get(dimension)
        if value is None or value == "":
            continue
        if not isinstance(value, str) or not _safe_label(value):
            return None  # Do not silently merge an invalid dimension into a wider scope.
        scope[dimension] = value
    if any(dimension not in scope for dimension in _REQUIRED_LABELS.get(signal, ())):
        return None
    kind = None
    if signal == "anthropic_tokens_total":
        kind = labels.get("kind")
        if not isinstance(kind, str) or kind not in _TOKEN_KINDS:
            return None

    material = ("observatory-live-v1", source_key, signal, unit, scope, kind)
    encoded = json.dumps(material, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    key = "live-" + hashlib.sha256(encoded.encode("ascii")).hexdigest()
    display = [
        account_label if dimension == "account" and _safe_label(account_label) else value
        for dimension, value in scope.items()
    ]
    if kind is not None:
        display.append(kind)
    return {
        "key": key,
        "label": " · ".join(display) if display else signal,
        "scope": scope,
        "unit": unit,
        "source_key": source_key,
    }
