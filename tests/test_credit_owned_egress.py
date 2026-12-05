"""Synthetic final-wire credit fencing; no provider connections or real credentials."""

from __future__ import annotations

import hashlib

import aiohttp
import pytest
from test_credit_monetary_bridge import BODY, RATE, SCOPE, make
from test_credit_monetary_lifecycle import make_runner
from test_credit_monetary_transport import setup_credit_request, verify_reserved_on_wire
from test_prospective_forwarding import _request

from anthropic_throttle_proxy import config, credit_cycle, credit_egress, forwarding, proxy
from anthropic_throttle_proxy.credit_admission import GrantAdmission, VerifiedGrantScope
from anthropic_throttle_proxy.prospective_runtime import (
    RUNTIME_KEY,
    LocalProspectiveRefusal,
    ProspectiveRuntime,
    SelectedDispatch,
    get_runtime,
)

_KEY = "fixture-owned-not-a-provider-credential"
_LABEL = SCOPE.credential_source
_URL = "https://api.anthropic.com/v1/messages"
_HEADERS = {"x-api-key": _KEY, "anthropic-version": "2023-06-01"}
_SELECTED = SelectedDispatch(_LABEL, SCOPE.endpoint, "direct", False)


@pytest.fixture(autouse=True)
def policy(monkeypatch):
    monkeypatch.setattr(config, "PROMOTIONAL_CREDIT_ONLY", True)
    monkeypatch.setattr(config, "API_KEY_LABEL", _LABEL)
    monkeypatch.setattr(config, "API_KEY_FILE", "fixture-file")
    monkeypatch.setattr(config, "UPSTREAM", SCOPE.endpoint)
    monkeypatch.setattr(proxy, "_owned_api_key_token", lambda: _KEY)


def bound(tmp_path, *, cap=10_500):
    old = make(tmp_path, cap=cap)
    scope = VerifiedGrantScope(
        _LABEL,
        SCOPE.endpoint,
        SCOPE.account,
        SCOPE.workspace,
        SCOPE.grant,
        SCOPE.wallet_receipt_sha256,
        SCOPE.credential_binding_receipt_sha256,
        SCOPE.expires_at,
        credential_sha256=hashlib.sha256(_KEY.encode()).hexdigest(),
        api_version="2023-06-01",
    )
    return GrantAdmission(old.path, scope, (RATE,), clock=lambda: 10)


def context(runtime, selected=_SELECTED, method="POST", url=_URL, headers=None):
    return credit_egress.owned_reservation(
        runtime,
        selected,
        method=method,
        url=url,
        headers=_HEADERS if headers is None else headers,
        body=BODY,
    )


async def _attempt_forward(request, *, sse):
    timeout = aiohttp.ClientTimeout(total=1)
    if sse:
        return await proxy._forward_once_into_sse(request, _HEADERS, BODY, _URL, timeout, object())
    return await forwarding._forward_once(request, _HEADERS, BODY, _URL, timeout)


async def _no_pace():
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize("sse", [False, True], ids=["ordinary", "sse-retry"])
async def test_owned_boundary_refuses_missing_guard(monkeypatch, sse):
    from anthropic_throttle_proxy import pacing

    monkeypatch.setattr(pacing, "_pace_dispatch", _no_pace)
    request, calls = setup_credit_request(monkeypatch, None, _SELECTED)
    with pytest.raises(LocalProspectiveRefusal):
        await _attempt_forward(request, sse=sse)
    assert not calls


@pytest.mark.asyncio
@pytest.mark.parametrize("sse", [False, True], ids=["ordinary", "sse-retry"])
async def test_bound_owned_key_reserves_once_before_wire(tmp_path, monkeypatch, sse):
    from anthropic_throttle_proxy import pacing

    guard = bound(tmp_path)
    error = aiohttp.ClientConnectionError("fixture transport interruption") if sse else None
    request, calls = setup_credit_request(monkeypatch, guard, _SELECTED, raise_on_enter=error)
    monkeypatch.setattr(pacing, "_pace_dispatch", _no_pace)
    verify_reserved_on_wire(monkeypatch, guard)
    await _attempt_forward(request, sse=sse)
    assert len(calls) == 1
    with pytest.raises(LocalProspectiveRefusal):
        await _attempt_forward(request, sse=sse)
    assert len(calls) == 1
    assert credit_cycle.snapshot(guard.path)["entries"] == 1


@pytest.mark.parametrize(
    "change",
    [
        {"selected": None},
        {"selected": SelectedDispatch("wrong-source", SCOPE.endpoint, "direct", False)},
        {"selected": SelectedDispatch(_LABEL, SCOPE.endpoint, "central", False)},
        {"selected": SelectedDispatch(_LABEL, SCOPE.endpoint, "direct", True)},
        {"method": "GET"},
        {"url": _URL + "/batches"},
        {"url": _URL + "?beta=true"},
        {"url": "https://other.invalid/v1/messages"},
        {"headers": _HEADERS | {"authorization": "Bearer other"}},
        {"headers": _HEADERS | {"X-API-Key": _KEY}},
        {"headers": _HEADERS | {"anthropic-beta": "unverified-feature"}},
        {"headers": _HEADERS | {"anthropic-version": "unverified-version"}},
        {"headers": {"x-api-key": "another-key", "anthropic-version": "2023-06-01"}},
        {"headers": {"authorization": "Bearer " + _KEY, "anthropic-version": "2023-06-01"}},
    ],
)
def test_inconsistent_owned_attempt_is_refused(tmp_path, change):
    guard = bound(tmp_path)
    runtime = ProspectiveRuntime(monetary_guard=guard)
    with pytest.raises(LocalProspectiveRefusal):
        context(runtime, **change)
    assert credit_cycle.snapshot(guard.path)["entries"] == 0


def test_unbound_fingerprint_is_refused(tmp_path):
    guard = make(tmp_path, cap=10_500)
    runtime = ProspectiveRuntime(monetary_guard=guard)
    with pytest.raises(LocalProspectiveRefusal):
        context(runtime)
    assert credit_cycle.snapshot(guard.path)["entries"] == 0


def test_rotation_invalidates_binding(tmp_path, monkeypatch):
    guard = bound(tmp_path)
    runtime = ProspectiveRuntime(monetary_guard=guard)
    monkeypatch.setattr(proxy, "_owned_api_key_token", lambda: "rotated-fixture")
    with pytest.raises(LocalProspectiveRefusal):
        context(runtime, headers=_HEADERS | {"x-api-key": "rotated-fixture"})
    assert credit_cycle.snapshot(guard.path)["entries"] == 0


def test_missing_owned_credential_refuses_ambiguous_api_key(monkeypatch):
    monkeypatch.setattr(proxy, "_owned_api_key_token", lambda: None)
    with pytest.raises(LocalProspectiveRefusal):
        context(get_runtime(_request()), selected=None)


def test_other_credentials_preserve_existing_route():
    other = SelectedDispatch("subscription", SCOPE.endpoint, "direct", False)
    assert (
        context(
            get_runtime(_request()),
            selected=other,
            headers={"authorization": "Bearer fixture-other"},
        )
        is None
    )
    assert (
        context(get_runtime(_request()), selected=None, headers={"x-api-key": "fixture-client-key"})
        is None
    )


@pytest.mark.asyncio
async def test_owned_diagnostic_probe_never_creates_transport(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("diagnostic attempted transport")

    monkeypatch.setattr(proxy.aiohttp, "ClientSession", forbidden)
    probe = proxy.ProbeProspective(None, SelectedDispatch(_LABEL, SCOPE.endpoint, "direct", True))
    with pytest.raises(LocalProspectiveRefusal):
        await proxy._post_internal_probe_headers(
            probe,
            _URL,
            _HEADERS,
            {"model": RATE.model, "max_tokens": 1},
            aiohttp.ClientTimeout(total=1),
        )


def _configure_startup(monkeypatch, account):
    monkeypatch.setattr(config, "API_KEY_ROUTING_MODE", "prefer")
    monkeypatch.setattr(config, "API_KEY_ACCOUNT_ID", account)
    monkeypatch.setattr(config, "API_KEY_WORKSPACE_ID", SCOPE.workspace)
    monkeypatch.setenv("THROTTLE_PROSPECTIVE_MODE", "off")


@pytest.mark.asyncio
@pytest.mark.parametrize("has_guard", [False, True], ids=["unbound", "wrong-scope"])
async def test_promotional_startup_refuses_unqualified_scope(tmp_path, monkeypatch, has_guard):
    _configure_startup(monkeypatch, "wrong-organization" if has_guard else SCOPE.account)
    app, runner = make_runner(bound(tmp_path) if has_guard else None)
    try:
        with pytest.raises(ValueError, match="promotional route"):
            await runner.setup()
        assert RUNTIME_KEY not in app
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_promotional_startup_attaches_exact_prequalified_scope(tmp_path, monkeypatch):
    _configure_startup(monkeypatch, SCOPE.account)
    guard = bound(tmp_path)
    app, runner = make_runner(guard)
    await runner.setup()
    try:
        async with context(app[RUNTIME_KEY]) as permit:
            permit.handoff()
    finally:
        await runner.cleanup()
    assert credit_cycle.snapshot(guard.path)["entries"] == 1


@pytest.mark.asyncio
async def test_only_attested_sdk_query_can_reserve(tmp_path, monkeypatch):
    import json

    from test_credit_pi_fable import MODEL, PI_RATE, payload

    guard = bound(tmp_path)
    req, calls = setup_credit_request(monkeypatch, guard, _SELECTED)
    runtime = get_runtime(req)
    guard.rates[MODEL] = PI_RATE
    draft = payload("max")
    del draft["service_tier"]
    original = json.dumps(draft).encode()
    body, _ = forwarding.reconcile_attempt_body(req, original, _HEADERS)
    assert json.loads(body) == draft | {"service_tier": "standard_only"}

    def reserve(url, wire=body, headers=_HEADERS):
        return credit_egress.owned_reservation(
            runtime, _SELECTED, method="POST", url=url, headers=headers, body=wire
        )

    # The fixture has only $0.0105. The full Fable quote must exhaust it
    # before the transport mock observes a send.
    with pytest.raises(LocalProspectiveRefusal):
        async with reserve(_URL + "?beta=true"):
            pytest.fail("underfunded Pi request reached the wire")
    assert not calls
    for path, wire, headers in (
        (_URL + "?beta=true&foo=1", body, _HEADERS),
        (_URL + "?beta=true", body, _HEADERS | {"anthropic-beta": "unknown"}),
        (_URL + "?beta=true", b'{"model":"other"}', _HEADERS),
    ):
        with pytest.raises(LocalProspectiveRefusal):
            reserve(path, wire, headers)


@pytest.mark.asyncio
@pytest.mark.parametrize("sse", [False, True], ids=["ordinary", "keepalive"])
async def test_fable_pi_reservation_is_durable_before_transport(tmp_path, monkeypatch, sse):
    import json

    from test_credit_pi_fable import MODEL, PI_RATE, payload

    from anthropic_throttle_proxy import pacing

    cap = 16_020_480
    guard = bound(tmp_path, cap=cap)
    guard.rates[MODEL] = PI_RATE
    interrupted = aiohttp.ClientConnectionError("interrupted stream fixture") if sse else None
    req, calls = setup_credit_request(monkeypatch, guard, _SELECTED, raise_on_enter=interrupted)
    monkeypatch.setattr(pacing, "_pace_dispatch", _no_pace)
    session = forwarding.aiohttp.ClientSession()
    send = session.request
    draft = payload("max")
    del draft["service_tier"]
    raw = json.dumps(draft).encode()
    endpoint = _URL + "?beta=true"
    timeout = aiohttp.ClientTimeout(total=1)

    def checked_wire(*args, **kwargs):
        assert credit_cycle.snapshot(guard.path)["exposure"] == cap
        assert json.loads(kwargs["data"]) == draft | {"service_tier": "standard_only"}
        return send(*args, **kwargs)

    monkeypatch.setattr(session, "request", checked_wire)

    async def forward():
        if sse:
            return await proxy._forward_once_into_sse(
                req, _HEADERS, raw, endpoint, timeout, object()
            )
        return await forwarding._forward_once(req, _HEADERS, raw, endpoint, timeout)

    await forward()
    assert len(calls) == 1
    with pytest.raises(LocalProspectiveRefusal):
        await forward()
    assert len(calls) == 1


def test_absent_paid_key_preserves_verified_subscription_only(monkeypatch):
    from anthropic_throttle_proxy import accounts

    monkeypatch.setattr(config, "PI_FABLE_GRANT_ONLY", True)
    monkeypatch.setattr(proxy, "_owned_api_key_token", lambda: None)
    monkeypatch.setattr(
        accounts, "routing_snapshot", lambda: [{"label": "seat", "token": "oauth-fixture"}]
    )
    selected = SelectedDispatch("seat", SCOPE.endpoint, "direct", False)
    assert (
        credit_egress._owned_wire_key(selected, {"authorization": "Bearer oauth-fixture"}) is None
    )
    for headers in [{"authorization": "Bearer unknown"}, {"x-api-key": "unknown"}]:
        with pytest.raises(LocalProspectiveRefusal):
            credit_egress._owned_wire_key(selected, headers)
