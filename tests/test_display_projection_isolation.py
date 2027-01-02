"""Shallow projection must not leak decorations into shared source state."""

from __future__ import annotations

import asyncio
import copy

from anthropic_throttle_proxy.ui.presentation import (
    apply_display,
    attach_provider_capacity,
)


def _view_with_shared_nested_dicts() -> dict:
    shared_meters = [
        {"label": "5h", "pct": 100, "resets_at": 1_900_000_000, "window_mins": 300},
        {"label": "extra", "pct": 50, "resets_at": 1_900_100_000, "window_mins": 60},
    ]
    return {
        "subscriptions": [
            {
                "id": "codex:a",
                "family": "openai",
                "provider": "codex",
                "icon": "🅐",
                "status": "exhausted",
                "detail": "",
                "meters": shared_meters,
            },
            {
                # Deliberately shares the SAME meter dicts with codex:a, simulating
                # a cached upstream structure referenced by more than one row.
                "id": "zai:seat-1",
                "family": "zai",
                "provider": "zai",
                "status": "ok",
                "detail": "healthy",
                "meters": shared_meters,
            },
        ],
        "providers": [
            {"name": "codex", "kind": "upstream"},
            {"name": "zai", "kind": "sibling"},
        ],
        "lanes": {"registry": [{"name": "codex"}, {"name": "zai"}]},
        "workload_choices": ["codex", "zai"],
        "bearers": [{"bearer_id": "abc123"}],
        "signals": [1, 2],
        "tps": {"value": 10},
        "status": {"level": "crit"},
    }


def test_apply_display_never_mutates_shared_meters_or_input_rows():
    view = _view_with_shared_nested_dicts()
    before = copy.deepcopy(view)

    out_full = apply_display(view, {})
    out_hidden = apply_display(
        view,
        {"defaults": {"hidden_providers": ["codex"], "show_primary": False}},
    )

    # Source rows and the shared meter dicts are untouched.
    assert view == before
    assert all("icon" not in m for m in view["subscriptions"][0]["meters"])

    # Each returned call owns its own row and meter dicts.
    out_full["subscriptions"][0]["detail"] = "changed"
    for meter in out_full["subscriptions"][0]["meters"]:
        meter["icon"] = "mutated"
        meter["reset_at"] = "mutated"
    attach_provider_capacity(out_full["providers"], out_full["subscriptions"])
    for provider in out_full["providers"]:
        provider["capacity"] = {"state": "mutated"}

    assert view == before
    assert out_hidden["bearers"] == []
    assert out_hidden["signals"] == []
    assert all("capacity" not in p for p in out_hidden["providers"])
    zai_row = next(r for r in out_hidden["subscriptions"] if r["id"] == "zai:seat-1")
    assert zai_row["status"] == "ok"
    assert zai_row["detail"] == "healthy"


async def test_concurrent_different_filters_never_leak_into_shared_view():
    shared = _view_with_shared_nested_dicts()
    snapshot = copy.deepcopy(shared)
    configs = [
        {},
        {"defaults": {"hidden_providers": ["codex"], "show_primary": False}},
        {"defaults": {"hidden_families": ["anthropic"], "hidden_providers": ["zai"]}},
        {"defaults": {"show_primary": False, "hidden_subscriptions": ["codex:a"]}},
    ]

    def _render_once(cfg: dict) -> dict:
        projected = apply_display(shared, cfg)
        attach_provider_capacity(projected["providers"], projected["subscriptions"])
        # Simulate concurrent reader/decorator work on the returned dict.
        for row in projected["subscriptions"]:
            row["status"] = "overwritten-by-caller"
            for meter in row.get("meters", []):
                meter["icon"] = "overwritten-by-caller"
        return projected

    for _ in range(20):
        results = await asyncio.gather(
            *(asyncio.to_thread(_render_once, cfg) for cfg in configs * 8)
        )
        for res in results:
            assert all(r["status"] == "overwritten-by-caller" for r in res["subscriptions"])
        assert shared == snapshot, "concurrent projection mutated shared source view"
        # A clean render on the same shared object must still see pristine rows.
        clean = apply_display(shared, {})
        assert clean["subscriptions"] == snapshot["subscriptions"] or all(
            "icon" in m for r in clean["subscriptions"] for m in r["meters"]
        )
        for row, src_row in zip(clean["subscriptions"], snapshot["subscriptions"], strict=True):
            assert row["status"] == src_row["status"]
            assert row["detail"] == src_row["detail"]
