"""Read-only projection of observatory-live-v1 snapshots from the local proxy.

The app owns source admission, scrape freshness and scheduling. This module
accepts only the local classic histogram's actual model label and boundaries.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Context, Decimal
from fractions import Fraction
from hashlib import sha256
from itertools import pairwise
from math import isfinite
from typing import Any

_VERSION = "observatory-live-v1"
_METRIC = "anthropic_request_duration_seconds"
_PROCESS = "anthropic_proxy_start_time_seconds"
_BUCKET = f"{_METRIC}_bucket"
_SUM = f"{_METRIC}_sum"
_COUNT = f"{_METRIC}_count"
_KINDS = {_BUCKET: "histogram_bucket", _SUM: "histogram_sum", _COUNT: "histogram_count"}
# Only the exact boundaries in metrics.M_DURATION are admitted. Decimal equates
# Prometheus spellings (e.g. 1.0 and 1), without float rounding or merging labels.
_BOUNDS = ("0.1", "0.25", "0.5", "1", "2.5", "5", "10", "25", "60", "120", "300", "600", "+Inf")
_FINITE_BOUNDS = {Decimal(bound): bound for bound in _BOUNDS[:-1]}
# Sum bounds use the exporter's binary64 comparisons, not ideal decimal labels.
_FINITE_UPPERS = tuple(Fraction.from_float(float(bound)) for bound in _BOUNDS[:-1])
_LOWERS = (Fraction(0), *_FINITE_UPPERS)
_EPSILON_DENOMINATOR = 2**52
_SUBNORMAL_DENOMINATOR = 2**1073  # Two minimum binary64 subnormals per rounding step.
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,47}")
_NOT_MEASURED = ("held", "error", "stale", "unavailable", "unknown")


def _number(value: Any) -> Decimal | None:
    if not isinstance(value, str) or len(value) > 128 or not _NUMBER.fullmatch(value):
        return None
    number = Decimal(value)
    # The source is a float64 exporter. Bounds still leave margin for exact text
    # from its collector while preventing huge exponents and unbounded display.
    if number < 0 or not -400 <= number.as_tuple().exponent <= 350 or number.adjusted() > 350:
        return None
    return number


def _text(number: Decimal) -> str:
    if not number:
        return "0"
    text = format(number, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _mean(total: Decimal, count: int) -> str | None:
    return _text(Context(prec=18).divide(total, Decimal(count))) if count else None


def _timestamp(value: Any) -> bool:
    return type(value) in (int, float) and 0 <= value < 253402300799 and isfinite(value)


def _sample_status(sample: Mapping, source: str, clock: int | float, kind: str) -> str:
    observed = sample.get("observed_at")
    if sample.get("source_key") != source or sample.get("kind") != kind:
        return "error"
    if observed is not None and (not _timestamp(observed) or observed != clock):
        return "error"
    state = sample.get("status")
    if state == "measured" or state in _NOT_MEASURED:
        return state
    return "error"


def _process_marker(
    samples: Sequence[Mapping], source: str, clock: int | float
) -> tuple[str, str | None]:
    gauge = [sample for sample in samples if sample.get("name") == _PROCESS]
    if not gauge:
        return "absent", None
    if len(gauge) != 1 or gauge[0].get("labels") != {}:
        return "invalid", None
    start = _number(gauge[0].get("value"))
    if (
        _sample_status(gauge[0], source, clock, "gauge") != "measured"
        or start is None
        or not 0 < start <= clock
    ):
        return "invalid", None
    return "measured", _text(start)


def _record(
    source: str | None, clock: int | float | None, generation: str | None, **fields: Any
) -> dict:
    scope = fields.get("scope", {})
    token = sha256(repr((source, scope.get("model"))).encode()).hexdigest()[:16]
    return {
        "key": f"request-duration-{token}",
        "metric": _METRIC,
        "scope": scope,
        "unit": "seconds",
        "source_key": source,
        "observed_at": clock,
        "generation": generation,
        "process_started_at_seconds": None,
        "process_marker_status": "absent",
        "status": "unavailable",
        "reason": None,
        "buckets": [],
        "count": None,
        "sum_seconds": None,
        "mean_seconds": None,
        "interval": _no_interval("No earlier compatible histogram snapshot was supplied."),
    } | fields


def _unpack(snapshot: Mapping) -> list[dict]:
    source, clock, generation = (
        snapshot.get(key) for key in ("source_key", "observed_at", "generation")
    )
    source = source if isinstance(source, str) and source.strip() else None
    generation = generation if isinstance(generation, str) and generation.strip() else None
    clock = clock if _timestamp(clock) else None
    samples = snapshot.get("samples")
    if (
        snapshot.get("version") != _VERSION
        or source is None
        or clock is None
        or not isinstance(samples, (list, tuple))
        or any(not isinstance(s, Mapping) for s in samples)
    ):
        return [
            _record(
                source, clock, generation, status="error", reason="Invalid live metric snapshot."
            )
        ]
    marker, start = _process_marker(samples, source, clock)
    models = defaultdict(list)
    malformed_labels = False
    for sample in samples:
        name = sample.get("name")
        if not isinstance(name, str) or name not in _KINDS:
            continue
        labels = sample.get("labels")
        model = labels.get("model") if isinstance(labels, Mapping) else None
        if not isinstance(model, str) or not model.strip():
            malformed_labels = True
        else:
            models[model].append(sample)
    common = {"process_started_at_seconds": start, "process_marker_status": marker}
    records = [
        _record(
            source,
            clock,
            generation,
            **common,
            scope={"model": model},
            **_model_metrics(group, source, clock),
        )
        for model, group in sorted(models.items())
    ]
    if malformed_labels:
        records.append(
            _record(
                source,
                clock,
                generation,
                **common,
                status="error",
                reason="Histogram sample is missing its actual model label.",
            )
        )
    if not records:
        records.append(
            _record(
                source,
                clock,
                generation,
                **common,
                reason="No request duration histogram was observed.",
            )
        )
    return records


def _disjoint_counts(cumulative: Sequence[int]) -> list[int]:
    return [current - prior for prior, current in pairwise((0, *cumulative))]


def _sum_uncertainty(total: Decimal, count: int) -> Fraction | None:
    """Allow for binary64 accumulation and text round-tripping of nonnegative sums."""
    steps = count + 4
    # With r = steps * epsilon, allow r / (1 - r) of the reported sum.
    # At r >= 1/2 the bound is too loose to infer a contradiction.
    if steps >= _EPSILON_DENOMINATOR // 2:
        return None
    relative = Fraction(steps, _EPSILON_DENOMINATOR - steps)
    return Fraction(total) * relative + Fraction(steps, _SUBNORMAL_DENOMINATOR)


def _sum_feasible(disjoint: Sequence[int], total: Decimal, uncertainty: Fraction | None) -> bool:
    if uncertainty is None:
        return True
    reported = Fraction(total)
    lower = sum(n * b for n, b in zip(disjoint, _LOWERS, strict=True) if n)
    if reported + uncertainty < lower:
        return False
    if disjoint[-1]:
        return True  # The overflow bucket has no upper limit.
    upper = sum(n * b for n, b in zip(disjoint[:-1], _FINITE_UPPERS, strict=True) if n)
    return reported - uncertainty <= upper


def _model_metrics(samples: Sequence[Mapping], source: str, clock: int | float) -> dict:
    states = {_sample_status(sample, source, clock, _KINDS[sample["name"]]) for sample in samples}
    state = next((state for state in _NOT_MEASURED if state in states), None)
    if state:
        return {
            "status": state,
            "reason": "Histogram samples are not all measured at the same source observation.",
        }
    buckets, components = {}, {}
    for sample in samples:
        name, labels = sample["name"], sample["labels"]
        measured = _number(sample.get("value"))
        expected_labels = {"model", "le"} if name == _BUCKET else {"model"}
        if measured is None or set(labels) != expected_labels:
            return {"status": "error", "reason": "Invalid histogram labels or numeric value."}
        if name == _BUCKET:
            le = labels["le"]
            bound = "+Inf" if le == "+Inf" else _FINITE_BOUNDS.get(_number(le))
            if bound is None or bound in buckets:
                return {
                    "status": "error",
                    "reason": "Histogram has an unsupported or repeated bucket boundary.",
                }
            buckets[bound] = measured
        else:
            if name in components:
                return {"status": "error", "reason": "Histogram has repeated count or sum samples."}
            components[name] = measured
    if len(buckets) != len(_BOUNDS) or len(components) != 2:
        return {
            "status": "unavailable",
            "reason": "Histogram is missing its exact bucket set, independent count, or sum.",
        }
    total = components[_SUM]
    cumulative = [buckets[bound] for bound in _BOUNDS]
    if (
        any(n != n.to_integral_value() for n in cumulative)
        or any(a > b for a, b in pairwise(cumulative))
        or cumulative[-1] != components[_COUNT]
        or (cumulative[-1] == 0 and total != 0)
    ):
        return {
            "status": "error",
            "reason": "Cumulative counts and independent histogram totals are inconsistent.",
        }
    counts = [int(n) for n in cumulative]
    count = counts[-1]
    if not _sum_feasible(_disjoint_counts(counts), total, _sum_uncertainty(total, count)):
        return {
            "status": "error",
            "reason": "Histogram duration sum is inconsistent with its bucket counts.",
        }
    return {
        "status": "measured",
        "buckets": [
            {"upper_bound_seconds": bound, "cumulative_count": str(n)}
            for bound, n in zip(_BOUNDS, counts, strict=True)
        ],
        "count": str(count),
        "sum_seconds": _text(total),
        "mean_seconds": _mean(total, count),
    }


def _no_interval(reason: str) -> dict:
    return {
        "status": "unavailable",
        "reason": reason,
        "start": None,
        "end": None,
        "count": None,
        "sum_seconds": None,
        "mean_seconds": None,
        "bucket_counts": [],
        "quantiles": [],
    }


def _quantiles(count: int, cumulative: list[int]) -> list[dict]:
    if not count:
        return []
    estimates = []
    for quantile, numerator, denominator in (("0.5", 1, 2), ("0.95", 95, 100)):
        rank = (numerator * count + denominator - 1) // denominator
        boundary = next(bound for bound, n in zip(_BOUNDS, cumulative, strict=True) if n >= rank)
        estimates.append(
            {
                "quantile": quantile,
                "estimate_seconds": None if boundary == "+Inf" else boundary,
                "reason": "Rank is in the open-ended overflow bucket."
                if boundary == "+Inf"
                else None,
            }
        )
    return estimates


def _interval(before: dict, after: dict) -> dict:
    if before["status"] != "measured" or after["status"] != "measured":
        return _no_interval("Both histogram snapshots must be measured.")
    if before["source_key"] != after["source_key"] or before["observed_at"] >= after["observed_at"]:
        return _no_interval("Source observations differ or are not strictly ordered.")
    if (
        before["generation"] is None
        or before["generation"] != after["generation"]
        or before["process_marker_status"] == "invalid"
        or after["process_marker_status"] == "invalid"
        or before["process_started_at_seconds"] != after["process_started_at_seconds"]
    ):
        return _no_interval("Process generation is unknown, changed, or inconsistent.")
    cumulative = [
        int(b["cumulative_count"]) - int(a["cumulative_count"])
        for a, b in zip(before["buckets"], after["buckets"], strict=True)
    ]
    disjoint = _disjoint_counts(cumulative)
    before_count, after_count = int(before["count"]), int(after["count"])
    before_total, after_total = Decimal(before["sum_seconds"]), Decimal(after["sum_seconds"])
    count = after_count - before_count
    total = Context(prec=800).subtract(after_total, before_total)
    if (
        any(n < 0 for n in disjoint)
        or cumulative[-1] != count
        or total < 0
        or (count == 0 and total != 0)
    ):
        return _no_interval("A counter decreased or the interval bucket deltas do not reconcile.")
    # A small increment can round away when subtracting two large lifetime sums.
    before_error = _sum_uncertainty(before_total, before_count)
    after_error = _sum_uncertainty(after_total, after_count)
    uncertainty = (
        before_error + after_error if before_error is not None and after_error is not None else None
    )
    if not _sum_feasible(disjoint, total, uncertainty):
        return _no_interval("Interval duration sum is inconsistent with its bucket deltas.")
    return {
        "status": "measured",
        "reason": None,
        "start": before["observed_at"],
        "end": after["observed_at"],
        "count": str(count),
        "sum_seconds": _text(total),
        "mean_seconds": _mean(total, count),
        "bucket_counts": [str(n) for n in disjoint],
        "quantiles": _quantiles(count, cumulative),
    }


def normalize_live_latency(snapshot: Mapping, *, previous: Mapping | None = None) -> list[dict]:
    """Return v1 latency records. Pass previous only if the app owns its continuity.

    The snapshot's opaque generation must be sourced from the process start
    gauge; when the raw gauge is retained we additionally verify its match.
    We do not interpolate, enforce a polling schedule, or claim event times.
    The single-scrape count/sum/buckets never depend on an earlier sample.
    """
    records = _unpack(snapshot)
    if previous is not None:
        earlier = {record["scope"].get("model"): record for record in _unpack(previous)}
        for record in records:
            model = record["scope"].get("model")
            if model is not None and model in earlier:
                record["interval"] = _interval(earlier[model], record)
    return records


def _utc(value: int | float | None) -> str | None:
    return datetime.fromtimestamp(value, tz=UTC).isoformat() if value is not None else None


def build_live_latency_view(
    latency: Sequence[Mapping], *, id_prefix: str = "ob-live-latency"
) -> dict:
    """Adapt normalized envelope latency for the owner partial; not a raw parser."""
    if not _ID.fullmatch(id_prefix):
        raise ValueError("invalid live latency ID prefix")
    groups = []
    occurrences: dict[str, int] = defaultdict(int)
    for record in latency:
        model = record["scope"].get("model")
        # Keep inspection links stable when other models appear or disappear.
        token = record["key"].removeprefix("request-duration-")
        index = occurrences[token]
        occurrences[token] += 1
        interval = record["interval"]
        cumulative, bins = 0, []
        lower = None
        use_delta = interval["status"] == "measured"
        for bucket_index, bucket in enumerate(record["buckets"]):
            upper = bucket["upper_bound_seconds"]
            count = int(bucket["cumulative_count"])
            delta = interval["bucket_counts"][bucket_index] if use_delta else None
            label = (
                f"≤ {upper} s"
                if lower is None
                else (f"> {lower} s (open-ended)" if upper == "+Inf" else f"({lower}, {upper}] s")
            )
            bins.append(
                {
                    "label": label,
                    "bound": upper,
                    "count": str(count - cumulative),
                    "cumulative": str(count),
                    "delta": delta,
                }
            )
            cumulative, lower = count, upper
        counts = [int(bin_["delta"] if use_delta else bin_["count"]) for bin_ in bins]
        maximum = max(counts, default=0)
        if maximum:
            for bin_, value in zip(bins, counts, strict=True):
                bin_["bar"] = value * 10_000 // maximum
        groups.append(
            {
                "id": f"{id_prefix}-{token}-{index}",
                "key": record["key"],
                "source_key": record["source_key"],
                "model": model,
                "status": record["status"],
                "reason": record["reason"],
                "observed_at": _utc(record["observed_at"]),
                "process_started_at_seconds": record["process_started_at_seconds"],
                "count": record["count"],
                "sum_seconds": record["sum_seconds"],
                "mean_seconds": record["mean_seconds"],
                "interval": dict(
                    interval, start_utc=_utc(interval["start"]), end_utc=_utc(interval["end"])
                ),
                "bins": bins,
                "maximum": maximum,
            }
        )
    return {"groups": groups}
