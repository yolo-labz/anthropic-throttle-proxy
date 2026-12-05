import json
from dataclasses import replace

import pytest
from test_credit_owned_egress import _SELECTED, bound
from test_credit_pi_fable import PI_RATE, payload

from anthropic_throttle_proxy import credit_cycle
from anthropic_throttle_proxy.credit_admission import GrantAdmission
from anthropic_throttle_proxy.prospective_runtime import LocalProspectiveRefusal, ProspectiveRuntime


@pytest.mark.asyncio
async def test_provider_billing_keeps_bound_route_and_accepts_concurrent_requests(tmp_path):
    base = bound(tmp_path, cap=1)
    guard = GrantAdmission(base.path, base.scope, (PI_RATE,), clock=lambda: 10)
    guard.provider_billing = True
    runtime = ProspectiveRuntime(monetary_guard=guard)
    kwargs = dict(
        credential_sha256=guard.scope.credential_sha256, api_version=guard.scope.api_version
    )
    body = json.dumps(payload("max")).encode()
    async with runtime.reserve_owned_credit(_SELECTED, body, **kwargs) as first:
        async with runtime.reserve_owned_credit(_SELECTED, body, **kwargs) as second:
            first.handoff()
            second.handoff()
    assert credit_cycle.snapshot(base.path)["entries"] == 0
    for selection, packet, details in [
        (_SELECTED, b'{"model":"another"}', kwargs),
        (replace(_SELECTED, internal_probe=True), body, kwargs),
        (replace(_SELECTED, topology="central"), body, kwargs),
        (_SELECTED, body, dict(kwargs, credential_sha256="0" * 64)),
    ]:
        with pytest.raises(LocalProspectiveRefusal):
            async with runtime.reserve_owned_credit(selection, packet, **details):
                pytest.fail("invalid paid dispatch")
    async with runtime.reserve_owned_credit(_SELECTED, body, **kwargs) as pending:
        guard.clock = lambda: base.scope.expires_at
        with pytest.raises(LocalProspectiveRefusal):
            pending.handoff()


def test_native_billing_uses_only_fable_and_the_configured_official_route(monkeypatch, tmp_path):
    from anthropic_throttle_proxy import config, proxy

    monkeypatch.setattr(config, "PI_FABLE_GRANT_ONLY", True)
    monkeypatch.setattr(config, "FABLE_PROVIDER_BILLING", True)
    monkeypatch.setattr(config, "UPSTREAM", "https://api.anthropic.com")
    monkeypatch.setattr(config, "API_CREDITS_FILE", "/missing/local/meter")
    monkeypatch.setattr(proxy, "_api_key_routing_enabled", lambda: True)
    fixture_key = tmp_path.name
    monkeypatch.setattr(proxy, "_owned_api_key_token", lambda: fixture_key)
    monkeypatch.setattr(proxy, "_bearer_retry_after_remaining", lambda _: 0)
    assert proxy._api_key_candidate("claude-fable-5-2")["token"] == fixture_key
    assert proxy._api_key_candidate("claude-sonnet-5-5") is None
    monkeypatch.setattr(config, "UPSTREAM", "https://example.invalid")
    assert proxy._api_key_candidate("claude-fable-5-2") is None
