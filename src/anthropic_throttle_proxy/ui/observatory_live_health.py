"""Live v1 measurements for one gateway process, not upstream health or capacity."""

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from math import isfinite
from re import fullmatch

_VERSION = "observatory-live-v1"
_QUEUE_MODES = ("off", "observe", "fair", "reactive")
_NON_MEASURED = ("unknown", "stale", "error", "unavailable", "held")
_Reading = tuple[str | None, str, float | None, str | None]


def _epoch(value: object) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        return float(value) if value >= 0 and isfinite(value) else None
    except OverflowError:
        return None


def _decimal(value: object) -> Decimal | None:
    if not isinstance(value, str) or not fullmatch(
        r"[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", value
    ):
        return None
    try:
        return Decimal(value)
    except InvalidOperation:
        return None


def _gauge(
    snapshot: Mapping | None,
    name: str,
    source_key: str,
    *,
    start_time: bool = False,
    if_absent: _Reading | None = None,
) -> _Reading:
    if snapshot is None:
        return if_absent or (None, "unknown", None, "No process metrics snapshot.")
    samples = snapshot.get("samples")
    collected_at = _epoch(snapshot.get("observed_at"))
    if (
        snapshot.get("version") != _VERSION
        or snapshot.get("source_key") != source_key
        or not isinstance(samples, list)
        or collected_at is None
    ):
        return None, "error", None, "Invalid or mismatched process metrics snapshot."
    named = [
        sample for sample in samples if isinstance(sample, Mapping) and sample.get("name") == name
    ]
    matches = [sample for sample in named if sample.get("labels") == {}]
    if not matches:
        return if_absent or (None, "unknown", None, "No unlabelled process gauge sample.")
    if len(matches) != 1:
        return None, "error", None, "Duplicate unlabelled process gauge samples."
    sample = matches[0]
    if sample.get("kind") != "gauge" or sample.get("source_key") != source_key:
        return None, "error", None, "Invalid or mismatched process gauge sample."
    observed_at = _epoch(sample.get("observed_at"))
    if observed_at is not None and observed_at > collected_at:
        return None, "error", None, "Gauge observation is newer than its snapshot."
    status = sample.get("status")
    if status in _NON_MEASURED:
        return None, status, observed_at, "Process gauge is not a current measurement."
    if status != "measured":
        return None, "error", None, "Invalid process gauge status."
    if observed_at is None:
        return None, "unknown", None, "No valid process gauge observation time."
    value = sample.get("value")
    numeric = _decimal(value)
    if numeric is None:
        return None, "error", observed_at, "Invalid process gauge value."
    if start_time:
        if numeric == 0:
            return None, "unknown", observed_at, "Process start time has not been set."
        if numeric > Decimal(str(observed_at)):
            return None, "error", observed_at, "Process start is later than its observation."
    elif numeric != numeric.to_integral_value():
        return None, "error", observed_at, "Process request gauge is not an integer count."
    return "0" if numeric == 0 else value, "measured", observed_at, None


def _health_reading(
    health: Mapping | None,
    health_at: float | None,
    started_at: Decimal | None,
    field: str,
) -> _Reading:
    mode = field == "queue_mode"
    if health is None:
        return None, "unknown", None, "No current gateway health observation."
    if health_at is None:
        return None, "unknown", None, "No valid gateway health observation time."
    if started_at is not None and Decimal(str(health_at)) < started_at:
        return None, "error", None, "Health observation predates this process generation."
    value = health.get(field)
    if value is None:
        return None, "unknown", None, "Field absent from gateway health."
    if mode and isinstance(value, str) and value in _QUEUE_MODES:
        if value == "observe":
            # A nested limiter drain estimate can still report enforced=true.
            # It cannot turn observational concurrency targets into admission slots.
            return (
                "1",
                "measured",
                health_at,
                "Local queue mode: observe. The local limiter queue is disabled. "
                "Concurrency targets are not enforced or available capacity.",
            )
        return "0", "measured", health_at, f"Local queue mode: {value}."
    if not mode and type(value) is int and value >= 0:
        return str(value), "measured", health_at, None
    return None, "error", health_at, "Invalid gateway health field."


def build_process_health(
    *,
    source_key: str,
    health: Mapping | None,
    health_observed_at: float | None,
    snapshot: Mapping | None,
) -> list[dict]:
    """Map existing local health fields and exact unlabelled MetricSamples to v1 rows.

    The authenticated caller must bind both inputs to the same process and pass
    an opaque non-secret process key. Pass only a current, admitted /__throttle/health
    observation (not cached last-known-good) and its capture time, or None.
    Snapshot and sample source_key must match. Health's root inflight/queued
    values are used only when the metric is absent, never on an explicit
    stale/error/held/unknown sample. Times are Unix UTC seconds; health has no
    observation clock of its own. No collector, clock, or I/O runs here.
    """
    rows = []

    def add(key, label, unit, kind, result, meaning):
        value, status, observed_at, reason = result
        rows.append(
            dict(
                key=key,
                label=label,
                value=value,
                unit=unit,
                kind=kind,
                scope={},  # Process-wide. No provider, model or account dimensions.
                status=status,
                observed_at=observed_at,
                source_key=source_key,
                reason=reason or meaning,
            )
        )

    start = _gauge(snapshot, "anthropic_proxy_start_time_seconds", source_key, start_time=True)
    add(
        "process_start",
        "Gateway process start",
        "epoch_seconds",
        "gauge",
        start,
        "Process generation marker.",
    )
    started_at = Decimal(start[0]) if start[0] is not None else None

    health_at = _epoch(health_observed_at)

    for key, label, meaning in (
        (
            "inflight",
            "Local in-flight requests",
            "Current in-flight requests in this gateway process.",
        ),
        (
            "queued",
            "Local queued requests",
            "Waiting on this gateway's limiter; not provider capacity.",
        ),
    ):
        fallback = _health_reading(health, health_at, started_at, key)
        if fallback[1] == "measured":
            fallback = (
                fallback[0],
                "measured",
                fallback[2],
                f"{meaning} Source: /__throttle/health.",
            )
        gauge = _gauge(snapshot, f"anthropic_{key}", source_key, if_absent=fallback)
        if started_at is not None and gauge[2] is not None and Decimal(str(gauge[2])) < started_at:
            gauge = None, "error", None, "Gauge observation predates this process generation."
        add(key, label, "requests", "gauge", gauge, meaning)

    add(
        "observe_mode",
        "Local observe mode",
        "flag",
        "gauge",
        _health_reading(health, health_at, started_at, "queue_mode"),
        None,
    )
    for key, label, unit, meaning in (
        (
            "served",
            "Forwarded responses since start",
            "responses",
            "Forwarding completed without a forwarding exception; not successful inference.",
        ),
        (
            "upstream_retries",
            "Upstream retries since start",
            "retries",
            "Retry attempts counted by this process; not distinct requests.",
        ),
        (
            "client_disconnects",
            "Client disconnects since start",
            "disconnects",
            "Client stream disconnections counted by this process.",
        ),
    ):
        add(
            key,
            label,
            unit,
            "counter",
            _health_reading(health, health_at, started_at, key),
            meaning,
        )
    return rows
