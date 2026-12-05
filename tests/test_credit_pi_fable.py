"""Grant-path regression using the installed Pi Fable Messages wire format."""

import hashlib
import json
from dataclasses import replace

import pytest
from test_credit_monetary_bridge import RATE

from anthropic_throttle_proxy.credit_cycle import CreditRefusal
from anthropic_throttle_proxy.credit_quote import quote

MODEL = "claude-fable-5-2"
PI_RATE = replace(
    RATE,
    model=MODEL,
    max_billable_input_tokens=1_000_000,
    max_output_tokens=128_000,
    max_input_rate_micros_per_million=16_000_000,
    max_output_rate_micros_per_million=40_000_000,
    pi_adaptive_cache=True,
)


def payload(effort):
    cache = {"type": "ephemeral"}
    return {
        "model": MODEL,
        "max_tokens": 512,
        "stream": True,
        "service_tier": "standard_only",
        "thinking": {"type": "adaptive", "display": "summarized"},
        "output_config": {"effort": effort},
        "system": [{"type": "text", "text": "Local status", "cache_control": cache}],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "Check", "cache_control": cache}]}
        ],
        "tools": [
            {
                "name": "read_status",
                "description": "Read public status",
                "input_schema": {"type": "object"},
                "eager_input_streaming": True,
                "cache_control": cache,
            }
        ],
    }


@pytest.mark.parametrize("effort", ["high", "max"])
def test_original_pi_bytes_and_maximum_charge(effort):
    request = json.dumps(payload(effort)).encode()
    result = quote(request, PI_RATE, now=10)
    assert result.payload_sha256 == hashlib.sha256(request).hexdigest()
    assert result.upper_bound_micros == 16_020_480
    with pytest.raises(CreditRefusal):
        quote(request, replace(PI_RATE, pi_adaptive_cache=False), now=10)


@pytest.mark.parametrize(
    "changes",
    [
        {"service_tier": "priority"},
        {"output_config": {"effort": "unpriced"}},
        {"thinking": {"type": "unknown"}},
        {"model": "other"},
        {"tools": [{"type": "web_search_20250305", "name": "web_search"}]},
        {"system": [{"type": "text", "text": "x", "cache_control": {"type": "unknown"}}]},
    ],
)
def test_unpriced_features_never_acquire_a_quote(changes):
    with pytest.raises(CreditRefusal):
        quote(json.dumps(payload("high") | changes).encode(), PI_RATE, now=10)


def test_old_or_insufficient_cache_tariff_refused():
    with pytest.raises(CreditRefusal):
        replace(PI_RATE, max_input_rate_micros_per_million=8_000_000)


def test_paid_route_only_for_original_pi_fable_messages(monkeypatch):
    from aiohttp import web

    from anthropic_throttle_proxy import config, proxy

    monkeypatch.setattr(config, "PI_FABLE_GRANT_ONLY", True)
    monkeypatch.setattr(config, "LOCAL_API_KEY_SENTINEL", "pi-sentinel")
    monkeypatch.setattr(proxy, "_account_routing_enabled", lambda: False)
    paid = {"bearer_id": "api-key", "auth_type": "api_key", "token": "fixture", "label": "grant"}
    monkeypatch.setattr(proxy, "_api_key_candidate", lambda model: paid)

    def route(headers, model=MODEL, path="v1/messages"):
        return proxy._route_account_if_enabled(
            headers, "incoming", method="POST", path=path, model=model
        )

    original = {"x-api-key": "pi-sentinel"}
    assert route(original) == ("api-key", "grant")
    assert original == {"x-api-key": "fixture"}
    for headers, model in [
        ({"Authorization": "Bearer own"}, MODEL),
        ({"x-api-key": "client-owned"}, MODEL),
        ({"x-api-key": "pi-sentinel"}, "claude-opus-5-5"),
    ]:
        assert route(headers, model) == ("incoming", None)
        assert headers.get("x-api-key") != "fixture"
    with pytest.raises(web.HTTPServiceUnavailable):
        route({"x-api-key": "pi-sentinel"}, path="v1/messages/batches")
    monkeypatch.setattr(proxy, "_api_key_candidate", lambda model: None)
    with pytest.raises(web.HTTPServiceUnavailable):
        route({"x-api-key": "pi-sentinel"})


def test_activation_is_single_use_across_workers_and_cannot_reopen_after_restart(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from anthropic_throttle_proxy.credit_manifest import consume_fable_activation

    pin = "9" * 64
    assert not consume_fable_activation(pin, directory=tmp_path)
    (tmp_path / ("armed-" + pin)).touch(mode=0o600)
    with ThreadPoolExecutor(max_workers=4) as workers:
        outcomes = list(
            workers.map(lambda _: consume_fable_activation(pin, directory=tmp_path), range(8))
        )
    assert outcomes.count(True) == 1
    assert not consume_fable_activation(pin, directory=tmp_path)
    # An old arm file restored alongside a used stamp cannot pay again.
    (tmp_path / ("armed-" + pin)).touch(mode=0o600)
    assert not consume_fable_activation(pin, directory=tmp_path)


@pytest.mark.asyncio
async def test_home_ledger_rollback_cannot_reopen_live_money(tmp_path):
    from test_credit_monetary_bridge import SELECTED, make

    from anthropic_throttle_proxy.credit_admission import GrantAdmission

    cap = 16_020_480
    old = make(tmp_path, cap=cap)
    guard = GrantAdmission(
        old.path, replace(old.scope, authorized_cap_micros=cap), (PI_RATE,), clock=lambda: 10
    )
    guard.bind_finite_activation()
    opening = guard.path.read_bytes()
    raw = json.dumps(payload("max")).encode()
    async with guard.reserve(SELECTED, raw) as permit:
        permit.handoff()
    guard.path.write_bytes(opening)
    with pytest.raises(CreditRefusal, match="finite activation exhausted"):
        async with guard.reserve(SELECTED, raw):
            pytest.fail("rollback reopened the financial authority")
    with pytest.raises(CreditRefusal, match="already bound"):
        guard.bind_finite_activation()


@pytest.mark.parametrize("wrapped", [False, True], ids=["user-image", "tool-result-image"])
def test_inline_images_only_and_priced_at_full_input_bound(wrapped):
    image = {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="},
    }

    def body():
        block = (
            {"type": "tool_result", "tool_use_id": "t1", "content": [image]} if wrapped else image
        )
        return json.dumps(
            payload("high") | {"messages": [{"role": "user", "content": [block]}]}
        ).encode()

    assert quote(body(), PI_RATE, now=10).upper_bound_micros == 16_020_480
    image["source"] = {"type": "url", "url": "https://example.invalid/image"}
    with pytest.raises(CreditRefusal):
        quote(body(), PI_RATE, now=10)
