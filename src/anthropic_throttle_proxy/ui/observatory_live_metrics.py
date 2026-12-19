"""Exact local-process telemetry for Observatory; no provider or HTTP reads."""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Literal, TypedDict

from prometheus_client import generate_latest
from prometheus_client.parser import parse_labels

from .. import config, history, metrics

VERSION = "observatory-live-v1"
_START = "anthropic_proxy_start_time_seconds"
_LOCAL_GAUGES = {"inflight": "anthropic_inflight", "queued": "anthropic_queued"}
_MAX_TEXT = 1_048_576
_MAX_SAMPLES = 4096
_MAX_LINE = 8192
_NUMBER = r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
_NONFINITE = {"NaN", "Inf", "+Inf", "-Inf"}
_NAME = re.compile(r"[a-zA-Z_:][a-zA-Z0-9_:]*")
_SAMPLE = re.compile(
    r"(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)"
    r'(?:\{(?P<labels>(?:[^"{}\\]|"(?:[^"\\]|\\.)*")*)\})?'
    r"[ \t]+(?P<value>[^ \t]+)(?:[ \t]+(?P<ms>[+-]?[0-9]+))?"
)
_SOURCE_KEY = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,95}")

MetricKind = Literal["counter", "gauge", "histogram_bucket", "histogram_sum", "histogram_count"]


class MetricSample(TypedDict):
    name: str
    labels: dict[str, str]
    value: str | None
    kind: MetricKind
    status: Literal["measured", "unknown", "held"]
    observed_at: float | None
    source_key: str


class Snapshot(TypedDict):
    version: Literal["observatory-live-v1"]
    observed_at: float
    source_key: str
    generation: str | None
    samples: list[MetricSample]


# Exact names and dimensions from metrics.py; HELP/TYPE declarations are not samples.
# requests = finalized proxy HTTP requests and early 499s, not physical attempts.
# retries = actual retries, not a way to derive dispatch count. Duration excludes queue wait.
# Tokens are observed parsed usage by model/kind, not a subscription meter.
_SPECS: dict[str, tuple[MetricKind, frozenset[str]]] = {
    _START: ("gauge", frozenset()),
    **{name: ("gauge", frozenset()) for name in _LOCAL_GAUGES.values()},
    "anthropic_requests_total": ("counter", frozenset({"method", "status", "model"})),
    "anthropic_tokens_total": ("counter", frozenset({"model", "kind"})),
    "anthropic_upstream_retries_total": ("counter", frozenset()),
    "anthropic_client_disconnects_total": ("counter", frozenset()),
    "anthropic_request_duration_seconds_bucket": ("histogram_bucket", frozenset({"model", "le"})),
    "anthropic_request_duration_seconds_sum": ("histogram_sum", frozenset({"model"})),
    "anthropic_request_duration_seconds_count": ("histogram_count", frozenset({"model"})),
    "anthropic_account_usage_fraction": ("gauge", frozenset({"account", "window"})),
    "anthropic_account_resets_at_seconds": ("gauge", frozenset({"account", "window"})),
    "anthropic_account_scoped_utilization": ("gauge", frozenset({"account", "model"})),
    "subscription_lane_used_percent": ("gauge", frozenset({"lane", "family", "meter"})),
    "subscription_lane_report_age_seconds": ("gauge", frozenset()),
}
_MIRRORS = frozenset(
    name for name in _SPECS if name.startswith(("anthropic_account_", "subscription_lane_"))
)
_REGISTRY_NAMES = frozenset(_SPECS).difference(_MIRRORS, _LOCAL_GAUGES.values())


class MetricSnapshotError(ValueError):
    """Fixed diagnostic only; malformed source text and labels must not leak."""


@dataclass(frozen=True)
class ProcessInputs:
    """Internal assembler input, not the public envelope or a health-handler invocation."""

    snapshot: Snapshot
    health: dict[str, int | float | str | bool]
    history: tuple[history.Point, ...]
    history_resolution_s: float
    history_restored_through: float | None = None


def _decimal(value: str) -> str | None:
    if value in _NONFINITE:
        return None
    if len(value) > 128 or re.fullmatch(_NUMBER, value) is None:
        raise MetricSnapshotError("invalid metric number")
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise MetricSnapshotError("invalid metric number") from None
    # ponytail: bound expansion of hostile exponents; far wider than the float exporter.
    if abs(number.as_tuple().exponent) > 1024:
        raise MetricSnapshotError("metric exponent outside snapshot bounds")
    if not number:
        return "0"
    fixed = format(number, "f")  # no float round-trip or Decimal context rounding
    return fixed.rstrip("0").rstrip(".") if "." in fixed else fixed


def _clock(value: object) -> bool:
    return (type(value) is int and 0 <= value < 2**53) or (
        type(value) is float and math.isfinite(value) and 0 <= value < 2**53
    )


def _sample(name, labels, value, when, source_key) -> MetricSample:
    held = name in _MIRRORS
    return {
        "name": name,
        "labels": labels,
        "value": None if held else value,
        "kind": _SPECS[name][0],
        "status": "held" if held else "unknown" if value is None else "measured",
        "observed_at": None if held else when,
        "source_key": source_key,
    }


def parse_prometheus(text: str, *, source_key: str, observed_at: float) -> Snapshot:
    """Parse the admitted ASCII-named sample subset of Prometheus text exposition.

    Preserve numeric lexemes exactly as plain decimal strings. Optional sample
    timestamps are Prometheus epoch milliseconds. Cached mirrors are retained
    diagnostics only: no source-time provenance, never an admitted observation.
    No per-bearer identity or unrelated family crosses this boundary.
    """
    if not _clock(observed_at) or _SOURCE_KEY.fullmatch(source_key) is None:
        raise MetricSnapshotError("invalid snapshot provenance")
    if len(text) > _MAX_TEXT:
        raise MetricSnapshotError("metric exposition outside snapshot bounds")
    samples: list[MetricSample] = []
    seen = set()
    generation = None
    for raw in text.split("\n"):
        line = raw.strip(" \t\r")
        prefix = _NAME.match(line)
        if prefix is None or (name := prefix.group()) not in _SPECS:
            continue
        match = _SAMPLE.fullmatch(line) if len(line) <= _MAX_LINE else None
        if match is None:
            raise MetricSnapshotError("invalid admitted metric sample")
        try:
            labels = parse_labels(match["labels"] or "")
        except ValueError:
            raise MetricSnapshotError("invalid admitted metric labels") from None
        if labels.keys() != _SPECS[name][1]:
            raise MetricSnapshotError("unexpected admitted metric dimensions")
        identity = (name, tuple(sorted(labels.items())))
        if identity in seen or len(seen) >= _MAX_SAMPLES:
            raise MetricSnapshotError("duplicate or excess metric samples")
        seen.add(identity)
        when = observed_at
        if (ms := match["ms"]) is not None:
            if len(ms) > 17 or not 0 <= int(ms) <= Decimal(str(observed_at)) * 1000:
                raise MetricSnapshotError("sample timestamp outside snapshot window")
            when = int(ms) / 1000
        value = _decimal(match["value"])
        if name == _START and value is not None and 0 < Decimal(value) <= Decimal(str(when)):
            generation = value
        samples.append(_sample(name, labels, value, when, source_key))
    return {
        "version": VERSION,
        "source_key": source_key,
        "observed_at": observed_at,
        "generation": generation,
        "samples": samples,
    }


def _health_values(now: float) -> dict[str, int | float | str | bool]:
    # Read the state used by health itself, not health(), which publishes gauges
    # and inspects unrelated credential, limiter and persisted-spend state.
    values: dict[str, int | float | str | bool] = {}
    for name in ("inflight", "queued", "served", "client_disconnects", "upstream_retries"):
        value = config.state.get(name)
        if type(value) is int and value >= 0:
            values[name] = value
    mode = config.QUEUE_MODE
    if mode in {"fair", "reactive", "observe", "off"}:
        values.update(
            queue_mode=mode,
            queue_enabled=mode in {"fair", "reactive"},
            observe_enabled=mode != "off",
        )
    checked = config.state.get("upstream_egress_last_check")
    verdict = config.state.get("upstream_egress_ok")
    if _clock(checked) and 0 < checked <= now and type(verdict) is bool:
        values.update(upstream_egress_last_check=checked, upstream_egress_ok=verdict)
    return values


def collect_process_inputs(*, source_key: str, observed_at: float | None = None) -> ProcessInputs:
    """Take one bounded same-process cut; never refresh caches or mutate registry/ring."""
    now = time.time() if observed_at is None else observed_at
    restricted = metrics.REGISTRY.restricted_registry(_REGISTRY_NAMES)
    snapshot = parse_prometheus(
        generate_latest(restricted).decode("utf-8"), source_key=source_key, observed_at=now
    )
    health = _health_values(now)
    # /metrics republishes these mirrors on scrape. Read its authoritative live
    # values instead of using a previous scrape's values or writing the gauges.
    for field, name in _LOCAL_GAUGES.items():
        if field in health:
            snapshot["samples"].append(_sample(name, {}, str(health[field]), now, source_key))
    if len(snapshot["samples"]) > _MAX_SAMPLES:
        raise MetricSnapshotError("excess process samples")
    generation = snapshot["generation"]
    points = ()
    restored_through = history.restored_through()
    if generation is not None:
        # Preserve actual closed Point.t; no synthetic slots and no inferred token
        # evidence from a ring's zero accumulator. N06 qualifies the series. A
        # restored prefix from a prior generation keeps its own close times;
        # only those persisted closes precede this process's start.
        started = float(generation)
        points = tuple(
            p
            for p in history.series()[-history.POINTS :]
            if p.t <= now
            and (started <= p.t or (restored_through is not None and p.t <= restored_through))
        )
    return ProcessInputs(snapshot, health, points, history.RESOLUTION_S, restored_through)
