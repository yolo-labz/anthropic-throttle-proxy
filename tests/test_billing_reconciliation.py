from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal, localcontext

import pytest

from anthropic_throttle_proxy.billing_reconciliation import (
    BillingAdjustment,
    BillingEstimate,
    BillingSettlement,
    BillingSource,
    reconcile_billing,
)
from anthropic_throttle_proxy.price_catalog import PriceCard, PriceCatalog, TokenEstimate
from anthropic_throttle_proxy.ui.observatory_evidence import (
    Coverage,
    Evidence,
    Generation,
    Scope,
    SourceRef,
    Window,
)

# Synthetic fixtures only: these pins and keys do not attest production inputs.
START = datetime(2026, 1, 1, tzinfo=UTC)
END = START + timedelta(days=1)
PERIOD = Window(START, END, half_open=True)
GENERATION = Generation("synthetic", "billing-test", "a" * 64)
SCOPE = Scope(
    "synthetic-charges",
    (("provider", "p"), ("model", "m"), ("account", "acct-a")),
    "test-namespace",
)


def _evidence(kind, digest, proof_digest):
    return Evidence(
        SourceRef(kind, digest * 64, GENERATION),
        PERIOD,
        SCOPE,
        "metered_token_usage_charge",
        "major_currency",
        Coverage("complete", refs=(SourceRef(f"{kind}-coverage", proof_digest * 64, GENERATION),)),
    )


@pytest.fixture
def inputs():
    catalog = PriceCatalog(
        "synthetic-catalog-v1",
        (
            PriceCard(
                provider="p",
                model="m",
                plan="synthetic-plan",
                effective_from=START,
                effective_until=END,
                source_url="https://example.invalid/synthetic-prices",
                currency="USD",
                unit_tokens=1_000_000,
                rates=(("input", Decimal("1.25")),),
            ),
        ),
    )
    priced = catalog.estimate(
        provider="p",
        model="m",
        plan="synthetic-plan",
        at=START,
        usage={"input": 1_000_000, "output": 0, "cache_read": 0},
    )
    estimate = BillingEstimate(priced, _evidence("estimated-usage", "b", "c"))
    evidence = _evidence("settled-statement", "d", "e")
    statement = BillingSource(evidence.source, "statement-v2")
    settlement = BillingSettlement(statement, evidence, "USD", Decimal("1.20"))
    return estimate, settlement


def test_keeps_n12_estimate_separate_from_final_net_and_adjustments(inputs):
    estimate, settled = inputs
    offset = timezone(timedelta(hours=-3))
    adjustment = BillingAdjustment(
        "credit", (END + timedelta(days=2)).astimezone(offset), Decimal("-0.05"), settled.source
    )
    opaque_amount = BillingAdjustment("other", END, None, settled.source)
    settled = replace(settled, adjustments=(adjustment, opaque_amount))
    result = reconcile_billing(estimate, settled)
    assert result.status == "observed" and result.reason is None
    assert result.value.estimated == Decimal("1.25")
    assert result.value.settled == Decimal("1.20")
    assert result.value.delta == Decimal("-0.05")
    assert (result.value.currency, result.value.unit) == ("USD", "major_currency")
    assert result.value.adjustments == (adjustment, opaque_amount)
    assert result.value.adjustments[0].posted_at.tzinfo is UTC
    assert result.value.adjustments[1].amount is None
    assert result.evidence is settled.evidence and result.estimate_evidence is estimate.evidence


def test_rate_only_is_missing_settlement_not_zero(inputs):
    estimate, _ = inputs
    result = reconcile_billing(estimate, None)
    assert result.status == "missing"
    assert result.value is None
    assert result.reason.code == "settlement_not_supplied"
    assert result.estimate_evidence is estimate.evidence
    assert result.evidence.coverage.state == "missing"


def test_zero_is_observed_and_empty_breakdown_is_not_unknown(inputs):
    estimate, settled = inputs
    estimate = replace(estimate, estimate=replace(estimate.estimate, amount=Decimal("0")))
    result = reconcile_billing(estimate, replace(settled, amount=Decimal("0"), adjustments=()))
    assert result.status == "observed"
    assert (result.value.estimated, result.value.settled, result.value.delta) == (0, 0, 0)
    assert result.value.adjustments == ()
    assert reconcile_billing(estimate, settled).value.adjustments is None


@pytest.mark.parametrize(
    ("side", "change", "reason"),
    [
        ("settlement", {"amount": None}, "settlement_amount_unknown"),
        ("settlement", {"coverage": Coverage("partial", ("gap",))}, "complete_coverage_unbound"),
        ("estimate", {"coverage": Coverage("sampled", ("subset",))}, "complete_coverage_unbound"),
        (
            "estimate",
            {"window": Window(START, END), "coverage": Coverage("unknown", ("edges",))},
            "closed_period_unbound",
        ),
        (
            "settlement",
            {"scope": Scope("synthetic-charges", (("provider", "p"), ("model", "m")))},
            "qualified_scope_unbound",
        ),
        (
            "settlement",
            {"source": None, "coverage": Coverage("unknown", ("unbound",))},
            "source_generation_unbound",
        ),
    ],
)
def test_unsupported_inputs_stay_unknown(inputs, side, change, reason):
    estimate, settled = inputs
    if "amount" in change:
        settled = replace(settled, **change)
    elif side == "settlement":
        settled = replace(settled, evidence=replace(settled.evidence, **change))
    else:
        estimate = replace(estimate, evidence=replace(estimate.evidence, **change))
    result = reconcile_billing(estimate, settled)
    assert (result.status, result.value, result.reason.code) == ("unknown", None, reason)
    assert result.evidence == settled.evidence
    assert result.estimate_evidence == estimate.evidence


def test_catalog_unknown_never_falls_back_to_public_pricing(inputs):
    estimate, settled = inputs
    estimate = replace(estimate, estimate=TokenEstimate("synthetic-v1", "USD"))
    result = reconcile_billing(estimate, settled)
    assert (result.status, result.value, result.reason.code) == (
        "unknown",
        None,
        "estimate_amount_unknown",
    )


@pytest.mark.parametrize(
    ("key", "value", "reason"),
    [
        ("window", Window(END, END + timedelta(days=1), half_open=True), "window_mismatch"),
        ("window", Window(START, END, grain_seconds=3600, half_open=True), "window_mismatch"),
        ("scope", replace(SCOPE, identity_namespace="other-namespace"), "scope_mismatch"),
        ("scope", replace(SCOPE, population="other-population"), "scope_mismatch"),
        ("measure", "subscription_allowance", "unsupported_charge_basis"),
        ("measure", "rolling_spend", "unsupported_charge_basis"),
        ("unit", "minor_currency", "unsupported_money_unit"),
    ],
)
def test_incompatible_evidence_never_produces_a_number(inputs, key, value, reason):
    estimate, settled = inputs
    settled = replace(settled, evidence=replace(settled.evidence, **{key: value}))
    result = reconcile_billing(estimate, settled)
    assert (result.status, result.value, result.reason.code) == ("rejected", None, reason)


@pytest.mark.parametrize("field", ["provider", "account", "model"])
def test_no_cross_partition_comparison(inputs, field):
    estimate, settled = inputs
    scope = replace(
        SCOPE, filters=tuple((k, "other" if k == field else v) for k, v in SCOPE.filters)
    )
    settled = replace(settled, evidence=replace(settled.evidence, scope=scope))
    result = reconcile_billing(estimate, settled)
    assert (result.status, result.value, result.reason.code) == ("rejected", None, "scope_mismatch")


@pytest.mark.parametrize("currency", ["EUR", "eur", " U$", "ＵＳＤ"])
def test_no_currency_conversion_or_normalization(inputs, currency):
    estimate, settled = inputs
    result = reconcile_billing(estimate, replace(settled, currency=currency))
    assert result.status == "rejected" and result.value is None


@pytest.mark.parametrize(
    "variant", ["same-source", "same-kind", "same-bytes", "different-generation", "wrong-ref"]
)
def test_requires_two_distinct_sources_and_exact_common_lineage(inputs, variant):
    estimate, settled = inputs
    left, right = estimate.evidence.source, settled.evidence.source
    if variant == "different-generation":
        generation = replace(GENERATION, id="unrelated")
        coverage = replace(
            settled.evidence.coverage, refs=(SourceRef("proof", "e" * 64, generation),)
        )
        source = replace(right, generation=generation)
    else:
        coverage = settled.evidence.coverage
        source = {
            "same-source": left,
            "same-kind": replace(right, kind=left.kind),
            "same-bytes": replace(right, loaded_sha256=left.loaded_sha256),
            "wrong-ref": replace(right, loaded_sha256="f" * 64),
        }[variant]
    evidence = replace(settled.evidence, source=source, coverage=coverage)
    versioned = settled.source if variant == "wrong-ref" else replace(settled.source, ref=source)
    result = reconcile_billing(estimate, replace(settled, source=versioned, evidence=evidence))
    assert result.status == "rejected" and result.value is None


@pytest.mark.parametrize(
    "change",
    [
        {"provider": "other"},
        {"effective_from": START + timedelta(seconds=1)},
        {"effective_until": END - timedelta(seconds=1)},
    ],
)
def test_catalog_card_must_cover_exact_scope_and_whole_half_open_period(inputs, change):
    estimate, settled = inputs
    priced = estimate.estimate
    estimate = replace(
        estimate, estimate=replace(priced, price_card=replace(priced.price_card, **change))
    )
    result = reconcile_billing(estimate, settled)
    assert result.status == "rejected" and result.value is None


@pytest.mark.parametrize(
    "amount",
    [Decimal("sNaN"), Decimal("Infinity"), Decimal("1e51"), Decimal("2" * 51), 0.1, "1.20"],
)
def test_rejects_malformed_or_unsupported_settlement_amount(inputs, amount):
    estimate, settled = inputs
    result = reconcile_billing(estimate, replace(settled, amount=amount))
    assert (result.status, result.value, result.reason.code) == (
        "rejected",
        None,
        "invalid_settlement_amount",
    )


@pytest.mark.parametrize(
    "change",
    [{"posted_at": datetime(2026, 1, 1)}, {"amount": Decimal("NaN")}, {"kind": "unexpected"}],
)
def test_rejects_malformed_adjustment(inputs, change):
    estimate, settled = inputs
    adjustment = replace(BillingAdjustment("fee", END, Decimal("0.10"), settled.source), **change)
    result = reconcile_billing(estimate, replace(settled, adjustments=(adjustment,)))
    assert (result.status, result.value, result.reason.code) == (
        "rejected",
        None,
        "invalid_adjustments",
    )


def test_version_mismatch_in_adjustment_is_not_repaired(inputs):
    estimate, settled = inputs
    wrong_source = replace(settled.source, version="earlier")
    adjustment = BillingAdjustment("tax", END, Decimal("0.20"), wrong_source)
    result = reconcile_billing(estimate, replace(settled, adjustments=(adjustment,)))
    assert (result.status, result.value, result.reason.code) == (
        "rejected",
        None,
        "invalid_adjustments",
    )


def test_decimal_subtraction_is_exact_even_under_low_ambient_precision(inputs):
    estimate, settled = inputs
    estimate = replace(estimate, estimate=replace(estimate.estimate, amount=Decimal("1e-50")))
    settled = replace(settled, amount=Decimal("-" + "9" * 50 + "e50"))
    with localcontext() as ctx:
        ctx.prec = 2
        result = reconcile_billing(estimate, settled)
    assert result.status == "observed"
    assert result.value.delta == Decimal("-" + "9" * 50 + "0" * 50 + "." + "0" * 49 + "1")
