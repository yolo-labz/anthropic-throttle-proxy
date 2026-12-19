"""Spec245 T006 falsifier 4: cache-hit admission keeps full input weight.

Uses an explicit fictional test authority and loopback-only/no-network runtime:
a synthetic cache-hit request carrying cache_control breakpoints and prompt-cache
metadata must reserve full input estimate + output bound. No cache discount may
inflate headroom or admit a second request.
"""

from __future__ import annotations

import json

import pytest

from anthropic_throttle_proxy.ledger import Budgets
from anthropic_throttle_proxy.prospective import account_request
from anthropic_throttle_proxy.prospective_admission import Scope
from anthropic_throttle_proxy.prospective_refusal import RefusalReason
from anthropic_throttle_proxy.prospective_runtime import (
    LocalProspectiveRefusal,
    ProspectiveRuntime,
    SelectedDispatch,
)
from anthropic_throttle_proxy.prospective_scope import ScopeResolver

MODEL = "mimo-v2.6-pro"
KEY = ("fixture-upstream", "fixture-account", MODEL)
ENDPOINT = "https://fixture.invalid/api"
SELECTED = SelectedDispatch("configured-source", ENDPOINT, "direct", False)
OUTPUT_BOUND = 64


@pytest.fixture
def tmp_path(tmpfs_state_path):
    """Keep ledger fsync on tmpfs; this test bounds admission, not host disk."""
    return tmpfs_state_path


def _cache_hit_body() -> bytes:
    cached_prefix = "synthetic cached prefix " * 256
    return json.dumps(
        {
            "model": MODEL,
            "max_tokens": OUTPUT_BOUND,
            "system": [
                {
                    "type": "text",
                    "text": cached_prefix,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "cache-read follow-up",
                            "cache_control": {"type": "ephemeral"},
                        }
                    ],
                }
            ],
            # Synthetic cache-hit routing marker; no provider call is made.
            "prompt_cache_key": "synthetic-cache-hit",
        },
        separators=(",", ":"),
    ).encode("utf-8")


def _expected_full_input_tokens(body: bytes) -> int:
    """Independent spec245 full-weight bytes/4 input estimate (no discount)."""
    obj = json.loads(body)
    payload = {key: value for key, value in obj.items() if key not in ("model", "max_tokens")}
    nbytes = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    return max(1, (nbytes + 3) // 4)


def _runtime(tmp_path, budgets: Budgets) -> ProspectiveRuntime:
    rows = [
        {
            "source": SELECTED.credential_source,
            "endpoint": ENDPOINT,
            "alias": MODEL,
            "upstream": KEY[0],
            "account": KEY[1],
            "model": KEY[2],
            "budgets": budgets,
            "output_default": 7,
        }
    ]
    return ProspectiveRuntime(
        mode="strict",
        resolver=ScopeResolver(
            rows,
            sources=[SELECTED.credential_source],
            endpoints=[ENDPOINT],
            models=[MODEL],
        ),
        scopes=[Scope(KEY, budgets, str(tmp_path / "ledger.json"), True)],
        max_pending=2,
        wait_timeout=2.0,
        budget_label="fixture-authority",
        retry_after_s=3,
    )


async def test_cache_hit_admission_reserves_full_input_and_keeps_headroom_uninflated(
    tmp_path,
):
    body = _cache_hit_body()
    expected_input = _expected_full_input_tokens(body)
    expected_reserved = expected_input + OUTPUT_BOUND
    cost = account_request(body, {MODEL: 7})
    assert cost is not None
    assert (cost.input_tokens, cost.output_bound) == (expected_input, OUTPUT_BOUND)

    # max_requests=2 keeps the second attempt from failing on RPM: the only
    # way it is refused is zero token headroom after the full reservation.
    runtime = _runtime(tmp_path, Budgets(2, expected_reserved))
    await runtime.start()
    try:
        async with runtime.reserve(SELECTED, body) as permit:
            permit.handoff()
        lane = json.loads((tmp_path / "ledger.json").read_text(encoding="utf-8"))["lanes"][0]
        assert [entry["tokens"] for entry in lane["entries"]] == [expected_reserved]
        assert sum(entry["tokens"] for entry in lane["entries"]) == expected_reserved

        with pytest.raises(LocalProspectiveRefusal) as caught:
            async with runtime.reserve(SELECTED, body):
                pytest.fail("cache-hit accounting inflated headroom and admitted a second request")
        assert caught.value.refusal.reason is RefusalReason.EXHAUSTED
        lane_after = json.loads((tmp_path / "ledger.json").read_text(encoding="utf-8"))["lanes"][0]
        assert [entry["tokens"] for entry in lane_after["entries"]] == [expected_reserved]
    finally:
        await runtime.aclose()
