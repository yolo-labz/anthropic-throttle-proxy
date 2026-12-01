from __future__ import annotations

import aiohttp
import pytest
from test_credit_monetary_bridge import BODY, SELECTED, make
from test_prospective_forwarding import _request, _wire

from anthropic_throttle_proxy import credit_cycle, forwarding
from anthropic_throttle_proxy.prospective_runtime import (
    RUNTIME_KEY,
    LocalProspectiveRefusal,
    ProspectiveRuntime,
    set_selected_dispatch,
)

_TIMEOUT = aiohttp.ClientTimeout(total=1)
_URL = "https://api.anthropic.com/v1/messages"


def setup_credit_request(monkeypatch, guard, selected, *, raise_on_enter=None):
    events, calls = [], []
    _wire(monkeypatch, events, calls, raise_on_enter=raise_on_enter)
    request = _request()
    if guard is not None:
        request.app[RUNTIME_KEY] = ProspectiveRuntime(monetary_guard=guard)
    set_selected_dispatch(request, selected)
    return request, calls


def verify_reserved_on_wire(monkeypatch, guard):
    session = forwarding.aiohttp.ClientSession()
    original = session.request

    def checked_wire(*args, **kwargs):
        assert credit_cycle.snapshot(guard.path)["exposure"] == 10_500
        return original(*args, **kwargs)

    monkeypatch.setattr(session, "request", checked_wire)


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupted", [False, True], ids=["successful", "ambiguous"])
async def test_real_forwarding_boundary_reserves_before_mock_wire(
    tmp_path, monkeypatch, interrupted
):
    guard = make(tmp_path, cap=10_500)
    error = (
        aiohttp.ClientConnectionError("synthetic interrupted connection") if interrupted else None
    )
    request, calls = setup_credit_request(monkeypatch, guard, SELECTED, raise_on_enter=error)
    verify_reserved_on_wire(monkeypatch, guard)
    await forwarding._forward_once(request, {}, BODY, _URL, _TIMEOUT)
    assert len(calls) == 1
    assert calls[0]["data"] == BODY
    assert credit_cycle.snapshot(guard.path)["exposure"] == 10_500
    with pytest.raises(LocalProspectiveRefusal):
        await forwarding._forward_once(request, {}, BODY, _URL, _TIMEOUT)
    assert len(calls) == 1
    assert credit_cycle.snapshot(guard.path)["remaining"] == 0


@pytest.mark.asyncio
async def test_real_forwarding_reserves_final_shaped_bytes(tmp_path, monkeypatch):
    guard = make(tmp_path, cap=10_500)
    request, calls = setup_credit_request(monkeypatch, guard, SELECTED)
    final = BODY.replace(b'"max_tokens":10', b'"max_tokens":11')
    monkeypatch.setattr(forwarding, "normalize_text_content_blocks", lambda body, url: final)
    with pytest.raises(LocalProspectiveRefusal):
        await forwarding._forward_once(request, {}, BODY, _URL, _TIMEOUT)
    assert not calls
    assert credit_cycle.snapshot(guard.path)["entries"] == 0
