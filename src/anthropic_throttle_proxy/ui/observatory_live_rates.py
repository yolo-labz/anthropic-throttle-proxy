"""Pure rates for actual observatory-live-v1 counters and the local history ring.

No collection, authorization, or historical reconstruction. Live callers must
supply consecutive snapshots (including missed captures), not cherry-picked
endpoints. Ring callers supply only the current process's history.series().
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from decimal import ROUND_HALF_EVEN, Context, Decimal, InvalidOperation
from fractions import Fraction
from hashlib import sha256

from ..history import POINTS, RESOLUTION_S, Point

_VERSION = "observatory-live-v1"
_REQUESTS = "anthropic_requests_total"
_TOKENS = "anthropic_tokens_total"
_RETRIES = "anthropic_upstream_retries_total"
_DISCONNECTS = "anthropic_client_disconnects_total"
_FAMILIES = {
    _REQUESTS: ("requests", {"method", "status", "model"}),
    _TOKENS: ("tokens", {"model", "kind"}),
    _RETRIES: ("retries", set()),
    _DISCONNECTS: ("disconnects", set()),
}
_TOKEN_KINDS = {"input", "output", "cache_read", "cache_creation"}
_DECIMAL = re.compile(r"[+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_ROUNDED = "Rate rounded to 28 significant digits from the exact delta and elapsed seconds."
_HISTORY_FIELDS = (
    ("served", "Finalized requests (ring, all outcomes)", "requests/s"),
    ("errors", "Pushback/error outcomes (ring)", "requests/s"),
    ("tok_in", "Accounted input tokens (ring, including cache)", "tokens/s"),
    ("tok_out", "Accounted output tokens (ring)", "tokens/s"),
)


def _epoch(value: object) -> int | float | None:
    if type(value) is int and 0 <= value and value.bit_length() <= 1024:
        return value
    if type(value) is float and math.isfinite(value) and value >= 0:
        return value
    return None


def _key(source: str, *identity: object) -> str:
    encoded = json.dumps((source, *identity), ensure_ascii=True, separators=(",", ":")).encode()
    return "live-rate-" + sha256(encoded).hexdigest()


def _counter(value: object) -> int | None:
    # Actual counters are integer events/tokens, delivered as Prometheus decimal
    # strings. Bound parsing around the underlying binary64 metric source.
    if not isinstance(value, str) or len(value) > 400 or not _DECIMAL.fullmatch(value):
        return None
    try:
        number = Decimal(value)
    except InvalidOperation:
        return None
    if number.is_zero():
        return 0
    if not 0 <= number.adjusted() <= 308 or number != number.to_integral_value():
        return None
    return int(number)


def _rate(delta: int, elapsed: Fraction) -> tuple[str, str | None]:
    quotient = Fraction(delta) / elapsed
    denominator = quotient.denominator
    digits = 0
    for factor in (2, 5):
        while denominator % factor == 0:
            digits += 1
            denominator //= factor
    if denominator == 1:
        precision, reason = len(str(quotient.numerator)) + digits, None
    else:
        # Only recurring quotients need rounding for the frozen decimal wire.
        precision, reason = 28, _ROUNDED
    number = Context(prec=precision, rounding=ROUND_HALF_EVEN).divide(
        Decimal(quotient.numerator), Decimal(quotient.denominator)
    )
    spelling = format(number, "f")
    return (spelling.rstrip("0").rstrip(".") if "." in spelling else spelling), reason


def _seconds(before: int | float, after: int | float) -> Fraction:
    return Fraction(str(after)) - Fraction(str(before))


def _pair_window(
    previous: Mapping | None, current: Mapping, gap: object
) -> tuple[Fraction | None, str | None]:
    if previous is None:
        return None, "No previous snapshot."
    if previous.get("version") != _VERSION or current.get("version") != _VERSION:
        return None, "Incompatible snapshot version."
    if previous.get("source_key") != current.get("source_key"):
        return None, "Counter source changed between snapshots."
    generation = current.get("generation")
    if (
        not isinstance(generation, str)
        or not generation
        or previous.get("generation") != generation
    ):
        return None, "Missing or changed process generation."
    start, end, bound = (
        _epoch(previous.get("observed_at")),
        _epoch(current.get("observed_at")),
        _epoch(gap),
    )
    if bound is None or bound == 0:
        return None, "An explicit positive sampling gap bound is required."
    if start is None or end is None or end <= start:
        return None, "Incompatible observation window."
    elapsed = _seconds(start, end)
    if elapsed >= Fraction(str(bound)):
        return None, "A sampling gap separates these observations."
    return elapsed, None


def _index(snapshot: Mapping | None) -> dict[tuple, Mapping | None]:
    """Index the exact approved label sets. None marks a duplicate."""
    index: dict[tuple, Mapping | None] = {}
    samples = snapshot.get("samples") if snapshot is not None else None
    if not isinstance(samples, (list, tuple)):
        return index
    for item in samples:
        if not isinstance(item, Mapping):
            continue
        name, labels = item.get("name"), item.get("labels")
        if not isinstance(name, str) or name not in _FAMILIES or not isinstance(labels, Mapping):
            continue
        if labels.keys() != _FAMILIES[name][1] or not all(
            isinstance(v, str) for v in labels.values()
        ):
            continue
        if name == _TOKENS and labels["kind"] not in _TOKEN_KINDS:
            continue
        key = (name, tuple(sorted(labels.items())))
        index[key] = None if key in index else item
    return index


def _delta(
    old: Mapping, new: Mapping, previous: Mapping, current: Mapping
) -> tuple[int | None, str | None]:
    for item, snapshot in ((old, previous), (new, current)):
        if item.get("source_key") != snapshot["source_key"]:
            return None, "Counter sample source differs from its snapshot."
        clock = _epoch(item.get("observed_at"))
        if clock is None or clock != snapshot["observed_at"]:
            return None, "Counter sample timestamps do not match the observation window."
        if item.get("kind") != "counter":
            return None, "Source field is not a counter."
        if item.get("status") != "measured":
            return None, "Counter sample not measured."
    a, b = _counter(old.get("value")), _counter(new.get("value"))
    if a is None or b is None:
        return None, "Counter values must be exact nonnegative integers."
    if b < a:
        return None, "Counter decreased; reset or incompatible observation."
    return b - a, None


def _label(name: str, labels: Mapping[str, str]) -> str:
    if name == _REQUESTS:
        status = labels["status"]
        outcome = (
            "HTTP 2xx responses"
            if re.fullmatch(r"2[0-9]{2}", status)
            else f"HTTP {status} responses"
        )
        return f"{outcome} ({labels['method']})"
    if name == _TOKENS:
        return f"Accounted tokens ({labels['kind']})"
    return "Upstream retries" if name == _RETRIES else "Client disconnects"


def _measure(source, identity, label, unit, scope, ts, delta, elapsed, issue) -> list[dict]:
    rate, reason = _rate(delta, elapsed) if delta is not None else (None, issue)
    return [
        dict(
            key=_key(source, identity, kind),
            label=f"{label} {suffix}",
            scope=scope,
            source_key=source,
            observed_at=ts,
            status="unknown" if value is None else "measured",
            kind=kind,
            unit=shown_unit,
            value=value,
            reason=why,
        )
        for kind, suffix, shown_unit, value, why in (
            ("count", "delta", unit, None if delta is None else str(delta), issue),
            ("rate", "rate", unit + "/s", rate, reason),
        )
    ]


def counter_measurements(
    previous: Mapping | None, current: Mapping, *, max_gap_seconds: int | float | None
) -> list[dict]:
    """Return count/rate Measurements for one pair of coherent capture instants.

    A separation at/above the caller's gap bound is unknown. Never substitute
    seven-day totals, ring counts, HTTP outcomes or retries for physical sends.
    Success is the literal HTTP 2xx label, not end-to-end success or entitlement.
    """
    source, ts = current.get("source_key"), _epoch(current.get("observed_at"))
    if not isinstance(source, str) or not source:
        return []
    elapsed, pair_issue = _pair_window(previous, current, max_gap_seconds)
    old = _index(previous) if previous is not None and previous.get("source_key") == source else {}
    new = _index(current)
    rows, seen = [], set()
    for key in sorted(old.keys() | new.keys()):
        name, pairs = key
        labels = dict(pairs)
        label = _label(name, labels)
        scope = {"model": labels["model"]} if "model" in labels else {}
        seen.add(name)
        if name == _REQUESTS and re.fullmatch(r"2[0-9]{2}", labels["status"]):
            seen.add("http-2xx")
        value, issue = None, pair_issue
        if issue is None:
            if key not in old or key not in new:
                issue = "A missing counter sample prevents an interval comparison."
            elif old[key] is None or new[key] is None:
                issue = "A duplicate counter label set prevents an interval comparison."
            else:
                value, issue = _delta(old[key], new[key], previous, current)
        rows.extend(
            _measure(source, key, label, _FAMILIES[name][0], scope, ts, value, elapsed, issue)
        )
    for identity, label, unit, reason in (
        ("http-2xx", "HTTP successful requests", "requests", "HTTP 2xx samples are missing."),
        (_TOKENS, "Accounted tokens", "tokens", "Token counter samples are missing."),
        (_RETRIES, "Upstream retries", "retries", "Upstream retry counter samples are missing."),
        (
            _DISCONNECTS,
            "Client disconnects",
            "disconnects",
            "Client disconnect counter samples are missing.",
        ),
        (
            "physical-attempts",
            "Physical upstream attempts",
            "attempts",
            "A live physical-attempt counter is not emitted.",
        ),
    ):
        if identity not in seen:
            rows.extend(_measure(source, identity, label, unit, {}, ts, None, None, reason))
    return rows


def history_series(
    points: Sequence[Point],
    *,
    source_key: str,
    generation: str | None,
    restored_through: float | None = None,
) -> list[dict]:
    """Adapt at most 360 original closed buckets, using actual previous close times.

    The ring is process-global and has no per-point labels or generation. The
    caller must supply one process's unaltered ring and its generation; never
    combine rings. A persisted prefix restored from an earlier generation
    (``restored_through`` is its newest close) stays visible at its real close
    times; the first close after it is an explicit restart gap, never an
    interval computed across the restart. The first close has no proven start.
    A span from 10 to under 20 seconds permits scheduling jitter; 20 seconds can
    include a missed close, and shorter spans do not match the sampler's sleep
    contract. Token sums have no presence bit: report positive accounted counts
    only, and leave zero/absent token buckets unknown rather than claiming no
    usage.
    """
    if not source_key or not points:
        return []
    series = [
        dict(
            key=_key(source_key, generation, "ring", field),
            label=label,
            unit=unit,
            scope={},
            source_key=source_key,
            points=[],
        )
        for field, label, unit in _HISTORY_FIELDS
    ]
    before = latest = None
    restored = False
    for point in points[-POINTS:]:
        ts = _epoch(point.t)
        if ts is None or (latest is not None and ts <= latest):
            before = None
            restored = False
            continue
        latest = ts
        elapsed = _seconds(before, ts) if before is not None else None
        # The interval between a restored close and this generation's first
        # close spans the restart; no rate may be derived across that hole.
        restart_gap = restored_through is not None and restored and ts > restored_through
        before = ts
        restored = restored_through is not None and ts <= restored_through
        counts_ok = (
            type(point.served) is int
            and type(point.errors) is int
            and 0 <= point.errors <= point.served
            and point.served.bit_length() <= 1024
        )
        if not generation:
            issue = "Process generation is unknown."
        elif elapsed is None:
            issue = "No preceding ring close; interval is unknown."
        elif restart_gap:
            issue = "A process restart gap separates the retained ring closes."
        elif elapsed >= 2 * int(RESOLUTION_S):
            issue = "A sampling gap separates the ring closes."
        elif elapsed < int(RESOLUTION_S):
            issue = "Incompatible ring sampling window."
        elif not counts_ok:
            issue = "Incompatible ring counts."
        else:
            issue = None
        for entry, (field, _, unit) in zip(series, _HISTORY_FIELDS, strict=True):
            count, reason = getattr(point, field), issue
            if (
                reason is None
                and unit == "tokens/s"
                and (type(count) is not int or count <= 0 or count.bit_length() > 1024)
            ):
                reason = "The ring has no positive accounted token count or usage-presence flag."
            value, reason = (None, reason) if reason else _rate(count, elapsed)
            entry["points"].append(
                dict(
                    ts=ts,
                    value=value,
                    status="unknown" if value is None else "measured",
                    reason=reason,
                )
            )
    # Do not advertise an all-unknown token series when none was observed.
    return [
        entry
        for entry in series
        if entry["points"]
        and (entry["unit"] != "tokens/s" or any(p["status"] == "measured" for p in entry["points"]))
    ]
