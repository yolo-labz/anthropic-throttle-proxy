"""Render existing observations, never read a source or infer a subscription pool."""

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_DOWN, Decimal, localcontext
from typing import Any

_VERSION = "observatory-live-v1"
_MAX_CARDS = 48
_OBSERVED = frozenset({"measured", "stale"})
_STATES = _OBSERVED | {"unknown", "error", "unavailable", "held"}
_SECTIONS = (
    ("subscriptions", "Subscription utilization"),
    ("gauges", "Current usage"),
    ("rates", "Current rates"),
)
_SCOPE = ("provider", "account", "lane", "family", "meter", "window", "model")
_DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?")
_UNITS = {"percent": "%", "concurrency": "concurrent requests"}


@dataclass(frozen=True, slots=True)
class GaugeCard:
    label: str
    scope: tuple[tuple[str, str], ...]
    status: str
    reason: str | None
    value: str | None
    meter_percent: str | None
    meter_text: str | None
    fields: tuple[tuple[str, str], ...]
    observed_at: datetime | None
    reset_at: datetime | None = None
    reset_text: str | None = None


@dataclass(frozen=True, slots=True)
class LiveGaugePanel:
    groups: tuple[tuple[str, tuple[GaugeCard, ...]], ...] = ()
    reason: str | None = None


def _decimal(value: object) -> Decimal | None:
    # Only normalized wire decimals. Bound length/exponent to avoid expanded output.
    if not isinstance(value, str) or len(value) > 128 or not _DECIMAL.fullmatch(value):
        return None
    number = Decimal(value)
    return number if number >= 0 and abs(number.adjusted()) <= 128 else None


def _valid_percent(number: Decimal | None) -> Decimal | None:
    return number if number is not None and number <= 100 else None


def _text(number: Decimal, unit: str) -> str:
    number_text = _number_text(number)
    return number_text + "%" if unit == "percent" else f"{number_text} {_UNITS.get(unit, unit)}"


def _number_text(number: Decimal) -> str:
    return str(number) if number else "0"


def _time(value: object) -> datetime | None:
    if type(value) not in (int, float):
        return None
    try:
        return datetime.fromtimestamp(value, UTC)
    except (ValueError, OverflowError, OSError):
        return None


def _status(row: Mapping[str, Any], observed: datetime | None) -> tuple[str, str | None]:
    status = row["status"] if row["status"] in _STATES else "unknown"
    if status in _OBSERVED and observed is None:
        return "unknown", "No matching observation timestamp; this value is not shown."
    return status, row.get("reason")


def _card_scope(row: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    scope = row["scope"]
    return tuple((field, scope[field]) for field in _SCOPE if field in scope)


def _measurement(row: Mapping[str, Any]) -> GaugeCard:
    observed = _time(row.get("observed_at"))
    status, reason = _status(row, observed)
    unit = row["unit"]
    number = _decimal(row.get("value")) if status in _OBSERVED else None
    if unit == "percent":
        number = _valid_percent(number)
    if status in _OBSERVED and number is None:
        status, reason = "unknown", "No valid numeric reading for this unit."
    value = _text(number, unit) if number is not None else None
    meter = (
        _number_text(number)
        if number is not None and status == "measured" and unit == "percent"
        else None
    )
    fields = (("Source", row["source_key"]), ("Unit", _UNITS.get(unit, unit)))
    return GaugeCard(
        row["label"], _card_scope(row), status, reason, value, meter, value, fields, observed
    )


def _reset_text(
    reset: datetime | None, observed: datetime | None, as_of: datetime | None, status: str
) -> str:
    if reset is None:
        return "Reset time unavailable."
    if status == "stale":
        return "Last observed reset; no live countdown for a stale observation."
    if as_of is None or observed is None or as_of < observed:
        return "Observed reset; no compatible snapshot time for a countdown."
    if reset <= as_of:
        return "Reported reset time has passed; awaiting a new observation."
    duration = math.ceil((reset - as_of).total_seconds())
    days, rest = divmod(duration, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, seconds = divmod(rest, 60)
    parts = " ".join(
        f"{n}{suffix}"
        for n, suffix in zip((days, hours, minutes, seconds), ("d", "h", "m", "s"), strict=True)
        if n
    )
    return f"Reset in {parts} as of snapshot."


def _subscription_meter(
    used: Decimal | None, limit: Decimal | None, explicit: Decimal | None
) -> tuple[Decimal | None, bool]:
    if used is not None and limit is not None and used > limit:
        return None, False  # Keep the exact observation; a bounded dial would lie.
    if explicit is not None:
        return explicit, False  # Independent normalized source utilization, not a raw limit guess.
    if used is None or limit is None or limit == 0:
        return None, False
    with localcontext() as ctx:
        # Input precision is capped at 128 characters. Scale the numerator exactly
        # before rounding the division, then compare without residual rounding.
        ctx.prec = 160
        numerator = used * 100
        ctx.prec = 14
        ctx.rounding = ROUND_DOWN
        approximate = numerator / limit
        ctx.prec = 160
        return approximate, approximate * limit != numerator


def _subscription_value(used, limit, percent, unit, approximate):
    if used is not None and limit is not None:
        value = f"{_text(used, unit)} of {_text(limit, unit)}"
        if percent is not None:
            value += f" · {'Approximately ' if approximate else ''}{_text(percent, 'percent')} used"
        return value
    if used is not None and percent is not None:
        return f"{_text(used, unit)} · {_text(percent, 'percent')} used"
    if used is not None:
        return _text(used, unit)
    return f"{_text(percent, 'percent')} used" if percent is not None else None


def _subscription(row: Mapping[str, Any], as_of: datetime | None) -> GaugeCard:
    observed = _time(row.get("observed_at"))
    status, reason = _status(row, observed)
    unit = row["unit"]
    used, limit, remaining, raw_percent = (
        _decimal(row.get(k)) if status in _OBSERVED else None
        for k in ("used", "limit", "remaining", "used_percent")
    )
    explicit = _valid_percent(raw_percent)
    percent, approximate = _subscription_meter(used, limit, explicit)
    value = _subscription_value(used, limit, percent, unit, approximate)
    reset = _time(row.get("reset_at")) if status in _OBSERVED else None
    fields = [("Source", row["source_key"]), ("Unit", _UNITS.get(unit, unit))]
    fields.extend(
        (label, _text(amount, unit))
        for label, amount in (
            ("Used", used),
            ("Limit", limit),
            ("Remaining", remaining),
        )
        if amount is not None
    )
    if explicit is not None:
        fields.append(("Reported utilization", _text(explicit, "percent")))
    if not value and status in _OBSERVED:
        reason = (
            reason
            or "No valid utilization reading; independently reported fields are listed below."
        )
    if value and percent is None:
        reason = reason or (
            "Known limit not supplied; showing exact usage without a scale."
            if limit is None
            else "Reported amounts do not support a bounded utilization gauge."
        )
    reset_text = _reset_text(reset, observed, as_of, status) if status in _OBSERVED else None
    meter = _number_text(percent) if status == "measured" and percent is not None else None
    return GaugeCard(
        row["label"],
        _card_scope(row),
        status,
        reason,
        value,
        meter,
        value,
        tuple(fields),
        observed,
        reset,
        reset_text,
    )


def build_live_gauges(envelope: Mapping[str, Any]) -> LiveGaugePanel:
    """Consume N14-validated frozen v1 sections; preserve each exact source and scope."""
    if envelope.get("version") != _VERSION:
        return LiveGaugePanel()
    sections = [(key, label, envelope.get(key, ())) for key, label in _SECTIONS]
    if sum(len(rows) for _, _, rows in sections) > _MAX_CARDS:
        return LiveGaugePanel(
            reason="Live gauges exceed this panel’s capacity; no subset is shown."
        )
    as_of = _time(envelope.get("observed_at"))
    groups = tuple(
        (
            label,
            tuple(
                _subscription(row, as_of) if key == "subscriptions" else _measurement(row)
                for row in rows
            ),
        )
        for key, label, rows in sections
        if rows
    )
    return LiveGaugePanel(groups)
