import asyncio
import json

import pytest

from anthropic_throttle_proxy import credit_cycle
from anthropic_throttle_proxy.credit_admission import GrantAdmission, VerifiedGrantScope
from anthropic_throttle_proxy.credit_quote import AttestedRate, quote
from anthropic_throttle_proxy.prospective_runtime import (
    LocalProspectiveRefusal,
    ProspectiveRuntime,
    SelectedDispatch,
)

SCOPE = VerifiedGrantScope(
    "metered-api",
    "https://api.anthropic.com",
    "fixture-org",
    "fixture-workspace",
    "fixture-grant",
    "a" * 64,
    "b" * 64,
    100,
)
SELECTED = SelectedDispatch("metered-api", SCOPE.endpoint, "direct", False)
RATE = AttestedRate("exact-model", 1000, 100, 10_000_000, 50_000_000, 1, 90, "c" * 64)
BODY = b'{"model":"exact-model","max_tokens":10,"messages":[{"role":"user","content":"x"}]}'
BINDING = dict(account=SCOPE.account, workspace=SCOPE.workspace, grant=SCOPE.grant)


def make(tmp_path, *, cap=21_000, receipt=SCOPE.wallet_receipt_sha256, expiry=100):
    p = tmp_path / "wallet.json"
    credit_cycle.initialize(
        p,
        **BINDING,
        cap=cap,
        verified_remaining=cap,
        receipt=receipt,
        expires_at=expiry,
        now=10,
    )
    return GrantAdmission(p, SCOPE, (RATE,), clock=lambda: 10)


def test_quote_uses_attested_maximum_not_body_size():
    a = quote(BODY, RATE, now=10)
    assert a.upper_bound_micros == 10_500
    assert a.model == RATE.model and len(a.payload_sha256) == 64
    assert a.rate_evidence_sha256 == RATE.evidence_sha256


@pytest.mark.parametrize(
    "changes",
    [
        {"model": "exact-model-unverified"},
        {"max_tokens": 101},
        {"max_tokens": True},
        {"tools": [{"type": "web_search_20250305", "name": "web_search"}]},
        {"thinking": {"type": "enabled", "budget_tokens": 10}},
        {"service_tier": "priority"},
        {"cache_control": {"type": "ephemeral"}},
        {"messages": [{"role": "user", "content": [{"type": "image", "source": {}}]}]},
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "x", "cache_control": {"type": "ephemeral"}}
                    ],
                }
            ]
        },
    ],
)
def test_unattested_features_refused(changes):
    b = json.dumps(json.loads(BODY) | changes).encode()
    with pytest.raises(credit_cycle.CreditRefusal):
        quote(b, RATE, now=10)


def test_duplicate_nonfinite_and_stale():
    for b in [
        BODY.replace(b'"max_tokens":10', b'"max_tokens":10,"max_tokens":20'),
        BODY.replace(b'"max_tokens":10', b'"max_tokens":NaN'),
    ]:
        with pytest.raises(credit_cycle.CreditRefusal):
            quote(b, RATE, now=10)
    with pytest.raises(credit_cycle.CreditRefusal):
        quote(BODY, RATE, now=90)


def test_local_custom_tools_and_results_are_supported():
    p = json.loads(BODY)
    p["tools"] = [{"name": "read_file", "input_schema": {"type": "object"}}]
    p["messages"] += [
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "t1", "name": "read_file", "input": {}}],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "result"}],
        },
    ]
    assert quote(json.dumps(p).encode(), RATE, now=10).upper_bound_micros == 10_500


@pytest.mark.asyncio
async def test_each_physical_attempt_keeps_unknown_debt(tmp_path):
    guard = make(tmp_path)
    attempts = []
    for _ in range(2):
        async with guard.reserve(SELECTED, BODY) as permit:
            attempts.append(permit.attempt)
            permit.handoff()
    assert len(set(attempts)) == 2
    assert credit_cycle.snapshot(guard.path)["remaining"] == 0
    with pytest.raises(credit_cycle.CreditRefusal):
        async with guard.reserve(SELECTED, BODY):
            pytest.fail("unfunded transport admitted")


@pytest.mark.asyncio
async def test_unconsumed_permit_releases_only_proven_unsent(tmp_path):
    guard = make(tmp_path)
    with pytest.raises(ValueError):
        async with guard.reserve(SELECTED, BODY):
            raise ValueError("cancel before handoff")
    assert credit_cycle.snapshot(guard.path)["exposure"] == 0


@pytest.mark.asyncio
async def test_after_handoff_exception_retains_exposure(tmp_path):
    guard = make(tmp_path)
    with pytest.raises(asyncio.CancelledError):
        async with guard.reserve(SELECTED, BODY) as permit:
            permit.handoff()
            raise asyncio.CancelledError()
    assert credit_cycle.snapshot(guard.path)["exposure"] == 10_500


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "selected",
    [
        SelectedDispatch("metered-api", "https://different.invalid", "direct", False),
        SelectedDispatch("metered-api", SCOPE.endpoint, "central", False),
        SelectedDispatch("metered-api", SCOPE.endpoint, "direct", True),
    ],
)
async def test_route_mismatch_never_reserves(tmp_path, selected):
    guard = make(tmp_path)
    with pytest.raises(credit_cycle.CreditRefusal):
        async with guard.reserve(selected, BODY):
            pytest.fail("unbound route")
    assert credit_cycle.snapshot(guard.path)["entries"] == 0


@pytest.mark.asyncio
async def test_wrong_wallet_receipt_and_expiry_refuse(tmp_path):
    guard = make(tmp_path, receipt="d" * 64)
    with pytest.raises(credit_cycle.CreditRefusal):
        async with guard.reserve(SELECTED, BODY):
            pytest.fail("wrong wallet")


@pytest.mark.asyncio
async def test_integration_gate_works_even_with_token_runtime_off(tmp_path):
    guard = make(tmp_path, cap=10_500)
    runtime = ProspectiveRuntime(monetary_guard=guard)
    async with runtime.reserve(SELECTED, BODY) as permit:
        permit.handoff()
    with pytest.raises(LocalProspectiveRefusal):
        async with runtime.reserve(SELECTED, BODY):
            pytest.fail("off token accounting bypassed money")
    assert credit_cycle.snapshot(guard.path)["exposure"] == 10_500


@pytest.mark.asyncio
async def test_noncredit_scope_keeps_existing_off_behavior(tmp_path):
    guard = make(tmp_path)
    runtime = ProspectiveRuntime(monetary_guard=guard)
    other = SelectedDispatch("subscription", SCOPE.endpoint, "direct", False)
    async with runtime.reserve(other, object()) as permit:
        permit.handoff()
    assert credit_cycle.snapshot(guard.path)["entries"] == 0


@pytest.mark.asyncio
async def test_recheck_expiry_at_handoff(tmp_path):
    guard = make(tmp_path)
    current = [10]
    guard.clock = lambda: current[0]
    with pytest.raises(LocalProspectiveRefusal):
        async with ProspectiveRuntime(monetary_guard=guard).reserve(SELECTED, BODY) as permit:
            current[0] = 90
            permit.handoff()
    assert credit_cycle.snapshot(guard.path)["exposure"] == 0
