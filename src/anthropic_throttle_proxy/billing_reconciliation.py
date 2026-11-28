"""Compare admitted billing DTOs, not rates, reports, or identity labels.

The caller is responsible for admission and charge-basis attestation. These
checks can rule out a comparison; they cannot authenticate an invoice.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Context, Decimal
from typing import Literal

from .price_catalog import TokenEstimate
from .ui.observatory_evidence import Coverage, Evidence, SourceRef, pair_evidence

_MEASURE = "metered_token_usage_charge"
_UNIT = "major_currency"
_SCOPE_KEYS = frozenset({"provider", "account", "model"})
_MAX_DIGITS = 50
_MAX_ABS_EXPONENT = 50
_CURRENCY = re.compile(r"[A-Z]{3}")
AdjustmentKind = Literal["credit", "tax", "fee", "refund", "correction", "other"]
Unavailable = Literal["missing", "unknown", "rejected"]
Status = Literal["observed", "missing", "unknown", "rejected"]


@dataclass(frozen=True, slots=True)
class BillingSource:
    ref: SourceRef
    version: str


@dataclass(frozen=True, slots=True)
class BillingEstimate:
    estimate: TokenEstimate
    evidence: Evidence


@dataclass(frozen=True, slots=True)
class BillingAdjustment:
    kind: AdjustmentKind
    posted_at: datetime
    amount: Decimal | None
    source: BillingSource

    def __post_init__(self) -> None:
        if isinstance(self.posted_at, datetime) and self.posted_at.utcoffset() is not None:
            object.__setattr__(self, "posted_at", self.posted_at.astimezone(UTC))


@dataclass(frozen=True, slots=True)
class BillingSettlement:
    source: BillingSource
    evidence: Evidence
    currency: str
    amount: Decimal | None
    adjustments: tuple[BillingAdjustment, ...] | None = None


@dataclass(frozen=True, slots=True)
class BillingComparison:
    estimated: Decimal
    settled: Decimal
    delta: Decimal
    currency: str
    unit: Literal["major_currency"]
    adjustments: tuple[BillingAdjustment, ...] | None


@dataclass(frozen=True, slots=True)
class BillingReason:
    code: str
    message: str


@dataclass(frozen=True, slots=True)
class BillingResult:
    status: Status
    value: BillingComparison | None
    evidence: Evidence
    reason: BillingReason | None
    estimate_evidence: Evidence | None


def _unavailable(
    status: Unavailable,
    code: str,
    estimate: BillingEstimate | None,
    settled: BillingSettlement | None,
) -> BillingResult:
    evidence = (
        Evidence(None, None, None, None, None, Coverage("missing", ("settlement_not_supplied",)))
        if settled is None
        else settled.evidence
    )
    return BillingResult(
        status,
        None,
        evidence,
        BillingReason(code, code.replace("_", " ")),
        None if estimate is None else estimate.evidence,
    )


def _valid_amount(amount: Decimal) -> bool:
    if not isinstance(amount, Decimal) or not amount.is_finite():
        return False
    parts = amount.as_tuple()
    return (
        len(parts.digits) <= _MAX_DIGITS
        and isinstance(parts.exponent, int)
        and abs(parts.exponent) <= _MAX_ABS_EXPONENT
    )


def _valid_currency(currency: str) -> bool:
    return isinstance(currency, str) and _CURRENCY.fullmatch(currency) is not None


def _evidence_refusal(evidence: Evidence) -> tuple[Unavailable, str] | None:
    if evidence.coverage.state == "rejected":
        return "rejected", "input_evidence_rejected"
    if evidence.measure not in (None, _MEASURE):
        return "rejected", "unsupported_charge_basis"
    if evidence.unit not in (None, _UNIT):
        return "rejected", "unsupported_money_unit"
    if evidence.window is None or evidence.window.half_open is not True:
        return "unknown", "closed_period_unbound"
    scope = evidence.scope
    if (
        scope is None
        or scope.identity_namespace is None
        or not _SCOPE_KEYS <= dict(scope.filters).keys()
    ):
        return "unknown", "qualified_scope_unbound"
    if evidence.source is None or evidence.source.generation is None:
        return "unknown", "source_generation_unbound"
    if evidence.coverage.state != "complete":
        return "unknown", "complete_coverage_unbound"
    return None


def _valid_adjustments(settled: BillingSettlement) -> bool:
    adjustments = settled.adjustments
    return adjustments is None or (
        isinstance(adjustments, tuple)
        and all(
            isinstance(item, BillingAdjustment)
            and item.kind in {"credit", "tax", "fee", "refund", "correction", "other"}
            and isinstance(item.posted_at, datetime)
            and item.posted_at.tzinfo is UTC
            and (item.amount is None or _valid_amount(item.amount))
            and item.source == settled.source
            for item in adjustments
        )
    )


def _compatibility_refusal(
    estimate: BillingEstimate, settled: BillingSettlement
) -> tuple[Unavailable, str] | None:
    priced = estimate.estimate
    version = settled.source.version
    if not isinstance(version, str) or not version.strip():
        return "unknown", "settlement_version_unbound"
    if settled.evidence.source is not None and settled.source.ref != settled.evidence.source:
        return "rejected", "settlement_source_mismatch"
    if not _valid_currency(priced.currency) or not _valid_currency(settled.currency):
        return "rejected", "invalid_currency"
    if priced.currency != settled.currency:
        return "rejected", "currency_mismatch"
    for evidence in (settled.evidence, estimate.evidence):
        if refusal := _evidence_refusal(evidence):
            return refusal

    pair = pair_evidence(estimate.evidence, settled.evidence)
    if not pair.compatible:
        return "rejected", pair.mismatches[0]
    if estimate.evidence.source == settled.evidence.source:
        return "rejected", "settlement_not_independent"
    return None


def _estimate_refusal(estimate: BillingEstimate) -> tuple[Unavailable, str] | None:
    priced = estimate.estimate
    if priced.amount is None:
        return "unknown", "estimate_amount_unknown"
    if not _valid_amount(priced.amount) or priced.amount < 0:
        return "rejected", "invalid_estimate_amount"
    card = priced.price_card
    if (
        card is None
        or not isinstance(priced.catalog_version, str)
        or not priced.catalog_version.strip()
    ):
        return "unknown", "estimate_rate_unbound"
    assert estimate.evidence.scope is not None and estimate.evidence.window is not None
    filters = dict(estimate.evidence.scope.filters)
    if (card.provider, card.model, card.currency) != (
        filters["provider"],
        filters["model"],
        priced.currency,
    ):
        return "rejected", "estimate_rate_scope_mismatch"
    period = estimate.evidence.window
    if card.effective_from > period.start or (
        card.effective_until is not None and card.effective_until < period.end
    ):
        return "rejected", "estimate_rate_period_mismatch"
    return None


def reconcile_billing(
    estimate: BillingEstimate | None, settlement: BillingSettlement | None
) -> BillingResult:
    """Reconcile exact same-period amounts; do not reprice usage or net adjustments."""
    if settlement is None:
        return _unavailable("missing", "settlement_not_supplied", estimate, None)
    if estimate is None:
        return _unavailable("missing", "estimate_not_supplied", None, settlement)
    if refusal := _compatibility_refusal(estimate, settlement):
        return _unavailable(*refusal, estimate, settlement)
    if not _valid_adjustments(settlement):
        return _unavailable("rejected", "invalid_adjustments", estimate, settlement)
    if settlement.amount is None:
        return _unavailable("unknown", "settlement_amount_unknown", estimate, settlement)
    if not _valid_amount(settlement.amount):
        return _unavailable("rejected", "invalid_settlement_amount", estimate, settlement)
    if refusal := _estimate_refusal(estimate):
        return _unavailable(*refusal, estimate, settlement)

    estimated = estimate.estimate.amount
    assert estimated is not None
    # Preserve every accepted digit across the maximum exponent gap plus a carry.
    delta = Context(prec=_MAX_DIGITS + 2 * _MAX_ABS_EXPONENT + 1).subtract(
        settlement.amount, estimated
    )
    value = BillingComparison(
        estimated, settlement.amount, delta, settlement.currency, _UNIT, settlement.adjustments
    )
    return BillingResult("observed", value, settlement.evidence, None, estimate.evidence)
