import asyncio
import hashlib
import json
import os
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_credit_monetary_bridge import SELECTED, make
from test_credit_pi_fable import PI_RATE, payload

from anthropic_throttle_proxy import credit_cycle, credit_reconciliation
from anthropic_throttle_proxy.credit_admission import GrantAdmission


def upstream(account):
    return SimpleNamespace(
        status=200,
        content=SimpleNamespace(at_eof=lambda: True),
        url="https://api.anthropic.com/v1/messages?beta=true",
        headers={"request-id": "req_12345678", "anthropic-organization-id": account},
    )


def wire_result():
    return (
        None,
        200,
        b"event: message_start\n"
        b'data: {"type":"message_start","message":{"id":"msg_bound"}}\n\n'
        b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
        None,
        {},
    )


@pytest.mark.asyncio
async def test_confirmed_specific_attempt_once(tmp_path, monkeypatch):
    cap = 16_020_480
    old = make(tmp_path, cap=cap)
    guard = GrantAdmission(
        old.path, replace(old.scope, authorized_cap_micros=cap), (PI_RATE,), clock=lambda: 10
    )
    guard.bind_finite_activation()
    authority = tmp_path / "confirmed"
    authority.mkdir(mode=0o700)
    guard.settlement_directory = authority
    raw = json.dumps(payload("max")).encode()
    async with guard.reserve(SELECTED, raw) as money:
        money.handoff()
        await guard.record_response(money, upstream(guard.scope.account), wire_result()[2], None)
    a = money.attempt
    proof = hashlib.sha256(b"independent UI proof").hexdigest()
    credit_cycle.confirm_billed_bound(
        guard.path, attempt=a, request_id="req_12345678", upper=100, proof=proof
    )
    await guard._collect_confirmations()
    assert guard._activation_remaining == 0
    f = authority / credit_reconciliation.receipt_name(a)
    ack = {"attempt": a, "upper": 100, "proof": proof, "request_id": "req_12345678"}
    f.write_text(json.dumps(ack))
    f.chmod(0o600)
    await guard._collect_confirmations()
    assert guard._activation_remaining == 0  # writable source
    monkeypatch.setattr(os, "statvfs", lambda _: SimpleNamespace(f_flag=os.ST_RDONLY))
    f.write_text(json.dumps({**ack, "request_id": "req_98765432"}))
    await guard._collect_confirmations()
    assert guard._activation_remaining == 0
    f.write_text(json.dumps(ack))
    await asyncio.gather(guard._collect_confirmations(), guard._collect_confirmations())
    await guard._collect_confirmations()
    assert guard._activation_remaining == cap - 100


@pytest.mark.parametrize("change", ["org", "status", "origin", "truncated", "transport", "id"])
def test_no_witness_for_uncertain_message(change):
    r = upstream("org")
    out = wire_result()
    if change == "org":
        r.headers["anthropic-organization-id"] = "other"
    if change == "status":
        r.status = 429
    if change == "origin":
        r.url = "https://other.example/v1/messages"
    if change == "truncated":
        r.content.at_eof = lambda: False
    if change == "transport":
        out = out[:3] + (RuntimeError(), {})
    if change == "id":
        r.headers["request-id"] = "malformed"
    assert credit_reconciliation.response_binding(r, out[2], out[3], "org") is None


def test_reconciled_activation_never_exceeds_either_ceiling(tmp_path):
    cap = 32_040_960
    old = make(tmp_path, cap=cap)
    guard = GrantAdmission(
        old.path, replace(old.scope, authorized_cap_micros=cap), (PI_RATE,), clock=lambda: 10
    )
    with pytest.raises(credit_cycle.CreditRefusal):
        guard.bind_finite_activation(cap + 1)
    guard.bind_finite_activation(7_100_000)
    assert guard._activation_remaining == 7_100_000
