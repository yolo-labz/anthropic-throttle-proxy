"""Prompt-cache token observations from an already normalized local metrics snapshot."""

import math
import re
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

from .cache_health import KINDS

_VERSION = "observatory-live-v1"
_METRIC = "anthropic_tokens_total"
_INPUT_KINDS = ("input", "cache_read", "cache_creation")
_LABELS = {
    "input": "Uncached input tokens",
    "cache_read": "Cache-read input tokens",
    "cache_creation": "Cache-creation input tokens",
    "output": "Output tokens (includes reasoning)",
}
_TOKEN_COUNT = re.compile(r"[0-9]+(?:[.][0-9]+)?(?:[eE][+-]?[0-9]+)?")


def _epoch(value: object) -> bool:
    return type(value) in (int, float) and 0 <= value < math.inf


def _token_count(value: object) -> int | None:
    if not isinstance(value, str) or len(value) > 512 or not _TOKEN_COUNT.fullmatch(value):
        return None
    try:
        count = Decimal(value)
    except InvalidOperation:
        return None  # The counter cannot be represented; don't publish a number.
    # Prometheus supplies finite binary64 counters; bound conversion to that magnitude.
    if count.adjusted() <= 308 and count == count.to_integral_value():
        return int(count)
    return None


def _counts(snapshot: dict, observed_at: int | float | None) -> dict[str, dict[str, int | None]]:
    if snapshot.get("version") != _VERSION:
        return {}
    models: dict[str, dict[str, int | None]] = {}
    for sample in snapshot["samples"]:
        if sample.get("name") != _METRIC:
            continue
        labels = sample.get("labels", {})
        if labels.keys() != {"model", "kind"}:
            continue
        model, kind = labels["model"], labels["kind"]
        if not model or kind not in KINDS:
            continue
        counts = models.setdefault(model, {})
        eligible = (
            kind not in counts
            and observed_at is not None
            and _epoch(sample.get("observed_at"))
            and sample["observed_at"] == observed_at
            and sample.get("source_key") == snapshot["source_key"]
            and sample.get("kind") == "counter"
            and sample.get("status") == "measured"
        )
        counts[kind] = _token_count(sample.get("value")) if eligible else None
    return models


def _delta(current: dict, prior: dict | None) -> tuple[dict, str | None]:
    if prior is None:
        return {}, "No compatible previous observation for this model and process generation."
    common = {
        kind: value - prior[kind]
        for kind, value in current.items()
        if value is not None and prior.get(kind) is not None
    }
    if any(value < 0 for value in common.values()):
        return {}, "A counter decreased; no delta across the reset."
    return common, None


def _seconds(newer: int | float, older: int | float) -> str:
    value = Decimal(str(newer)) - Decimal(str(older))
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _percent(part: int, whole: int, *, upper_bound: bool = False) -> tuple[str, bool]:
    # Six decimal places for display. Round bounds outwards; counts remain exact.
    scale = 1_000_000
    scaled, remainder = divmod(100 * scale * part, whole)
    if remainder and (upper_bound or 2 * remainder >= whole):
        scaled += 1
    integer, fractional = divmod(scaled, scale)
    return f"{integer}.{fractional:06d}".rstrip("0").rstrip("."), remainder != 0


class _Measurements:
    def __init__(self, source: str, model: str | None, observed_at: int | float | None) -> None:
        self.model = model
        self.source = source
        self.observed_at = observed_at
        self.rows: list[dict] = []

    def add(self, key, label, value, *, unit="tokens", kind="counter", reason=None) -> None:
        scope = {"model": self.model} if self.model is not None else {}
        model = quote(self.model, safe="") if self.model is not None else ""
        self.rows.append(
            {
                "key": f"prompt_cache/{quote(self.source, safe='')}/{model}/{key}",
                "label": label,
                "value": None if value is None else str(value),
                "unit": unit,
                "kind": kind,
                "scope": scope,
                "status": "unknown" if value is None else "measured",
                "observed_at": self.observed_at,
                "source_key": self.source,
                "reason": reason,
            }
        )

    def token_rows(self, counts: dict, *, delta: bool = False, held: str | None = None) -> None:
        prefix, title, kind = ("delta_", "Interval ", "count") if delta else ("", "", "counter")
        for token_kind in KINDS:
            amount = counts.get(token_kind)
            self.add(
                prefix + token_kind,
                title + _LABELS[token_kind],
                amount,
                kind=kind,
                reason=None if amount is not None else held or "Token kind not observed.",
            )
        observed = [counts[k] for k in _INPUT_KINDS if counts.get(k) is not None]
        total = sum(observed)
        complete = len(observed) == len(_INPUT_KINDS)
        self.add(
            prefix + "input_total",
            title + "Total input tokens",
            total if complete else None,
            kind=kind,
            reason=None if complete else held or "Input token kinds are incomplete.",
        )
        self.add(
            prefix + "input_lower_bound",
            title + "Input tokens (lower bound)",
            total if observed and not complete else None,
            kind=kind,
            reason="Sum of observed input kinds only."
            if observed and not complete
            else held or "No partial input total to bound.",
        )
        self._shares(prefix, title, counts, total, complete, held)

    def _shares(self, prefix, title, counts, total, complete, held) -> None:
        share, bound = None, None
        share_reason = held or "Cache-read share needs a complete, nonzero input denominator."
        bound_reason = held or "No compatible incomplete input denominator to bound."
        read = counts.get("cache_read")
        if complete and total:
            share, rounded = _percent(read, total)
            share_reason = (
                "Rounded to six decimals; exact numerator and denominator are shown."
                if rounded
                else None
            )
        elif read is not None and counts.get("input") is not None and total:
            bound, _ = _percent(read, total, upper_bound=True)
            bound_reason = "Cache-creation tokens are unknown; rounded up to preserve the bound."
        self.add(
            prefix + "read_share",
            title + "Cache-read share of input tokens",
            share,
            unit="percent",
            kind="ratio",
            reason=share_reason,
        )
        self.add(
            prefix + "read_share_upper_bound",
            title + "Cache-read share (upper bound)",
            bound,
            unit="percent",
            kind="ratio",
            reason=bound_reason,
        )


def prompt_cache_measurements(
    snapshot: dict, *, previous: dict | None = None, now_epoch: int | float
) -> list[dict]:
    """Build live-v1 cache measurements without I/O; source freshness stays separate.

    Pass only an adjacent admitted previous snapshot from the same metrics feed.
    A missing generation permits lifetime counters but never interval deltas.
    Positive-only instrumentation makes missing kinds unknown, not zero. Counts
    describe this process/model as exported, not provider/account cache state.
    """
    source, timestamp = snapshot["source_key"], snapshot.get("observed_at")
    observed_at = (
        timestamp if _epoch(timestamp) and _epoch(now_epoch) and timestamp <= now_epoch else None
    )
    current = _counts(snapshot, observed_at)
    if not current:
        out = _Measurements(source, None, observed_at)
        out.add(
            "availability",
            "Prompt-cache token samples",
            None,
            reason="No prompt-cache token samples in this observation.",
        )
        return out.rows

    prior: dict[str, dict[str, int | None]] = {}
    earlier = previous.get("observed_at") if previous is not None else None
    generation = snapshot.get("generation")
    if (
        previous is not None
        and observed_at is not None
        and _epoch(earlier)
        and earlier < observed_at
        and previous.get("source_key") == source
        and isinstance(generation, str)
        and generation
        and previous.get("generation") == generation
    ):
        prior = _counts(previous, earlier)

    rows: list[dict] = []
    for model, counts in sorted(current.items()):
        out = _Measurements(source, model, observed_at)
        deltas, hold = _delta(counts, prior.get(model))
        out.token_rows(counts)
        out.token_rows(deltas, delta=True, held=hold)
        out.add(
            "delta_interval",
            "Counter comparison interval",
            _seconds(observed_at, earlier) if deltas else None,
            unit="seconds",
            kind="duration",
            reason=None if deltas else hold or "No jointly observed token kinds.",
        )
        out.add(
            "source_age",
            "Age of metrics observation",
            _seconds(now_epoch, observed_at) if observed_at is not None else None,
            unit="seconds",
            kind="duration",
            reason=None
            if observed_at is not None
            else "Observation time is unavailable or in the future.",
        )
        rows.extend(out.rows)
    return rows
