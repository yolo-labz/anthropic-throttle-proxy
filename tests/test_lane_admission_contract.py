"""Cross-endpoint admission contract: ``/health`` vs ``/admission`` vs ingress lanes.

Live defect reproduced 02/01/2027 on :8773 (MiMo proxy): ``/__throttle/health``
answered 200 with a ``lane_usable`` True verdict (and the ingress published that
lane ``open: true`` in ``/__throttle/health.lanes``) while ``/__throttle/admission``
answered ``allow: false`` and the handler refused every dispatch with 503. Meter
bindings and credential quarantine only fed ``admission()``, never the per-bearer
fields ``lane_usable`` / ``bearer_usable`` read out of ``health``.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from anthropic_throttle_proxy import accounts, config, ingress, lanes, proxy, routing

_NOW_UNIFIED = {
    "status_5h": "allowed",
    "status_7d": "allowed",
    "util_5h": 0.1,
    "util_7d": 0.2,
}


@pytest.fixture
def _clean_tables(monkeypatch):
    monkeypatch.setattr(proxy, "bearer_state", {})
    monkeypatch.setattr(proxy, "bearer_limiters", {})
    monkeypatch.setattr(config, "bearer_state", proxy.bearer_state)
    monkeypatch.setattr(config, "bearer_limiters", proxy.bearer_limiters)
    monkeypatch.setattr(proxy, "_restored_credentials", {})
    monkeypatch.setitem(config.state, "upstream_egress_ok", True)
    monkeypatch.setattr(proxy, "_admission_closed", False)
    monkeypatch.setattr(config, "METER_BINDINGS", {})
    monkeypatch.setattr(config, "METER_BINDINGS_VALID", True)
    monkeypatch.setattr(config, "METER_BINDING_REQUIRED", False)
    monkeypatch.setattr(config, "ACCOUNT_CRED_PATHS", "")
    monkeypatch.setattr(lanes, "_cache", None)
    monkeypatch.setattr(accounts, "_cache", {})


def _install_meter_rows(monkeypatch, tmp_path, rows, bindings):
    tokens = {label: "tp-" + uuid.uuid4().hex for label in bindings}
    files = []
    for label, token in tokens.items():
        path = tmp_path / f"{label}.key"
        path.write_text(token + "\n", encoding="utf-8")
        files.append(f"{label}:{path}")
    monkeypatch.setattr(config, "ACCOUNT_CRED_PATHS", ",".join(files))
    monkeypatch.setattr(config, "METER_BINDINGS", bindings)
    accounts._cache.clear()
    bids = {label: accounts._token_bearer_id(tok) for label, tok in tokens.items()}
    accounts.account_snapshot()  # populate _cache just like runtime account resolution
    monkeypatch.setattr(lanes, "_cache", None)
    monkeypatch.setattr(lanes, "_read", lambda now, path=None, *, overview=None: {"lanes": rows})
    import time as _time

    lanes.view(_time.time())
    monkeypatch.setattr(lanes, "TTL_S", 5.0)
    for bid in bids.values():
        config.bearer_state[bid] = {"unified": dict(_NOW_UNIFIED), "credential": {"ok": True}}
        config.bearer_limiters[bid] = SimpleNamespace(
            snapshot=lambda: {
                "max_concurrent": 2,
                "inflight": 0,
                "queued_total": 0,
                "retry_after_until": 0,
            }
        )
    return bids


def _meter_rows(owner: str, secondary: str) -> list[dict]:
    return [
        {
            "id": lane_id,
            "kind": "mimo",
            "status": status,
            "meters": [{"used_pct": 100.0 if status == "exhausted" else 25.0}],
        }
        for lane_id, status in (("mimo:plan", owner), ("mimo:team-b", secondary))
    ]


async def _bodies() -> tuple[dict, dict]:
    health = json.loads((await proxy.health(None)).body)
    admission = json.loads((await proxy.admission(None)).body)
    return health, admission


def _assert_lane_and_bearers_agree(health: dict, admission: dict) -> None:
    lane_open, detail = routing.lane_usable(health)
    assert (lane_open, detail == "ok") in {(True, True), (False, False)}
    assert lane_open == admission["allow"], (
        f"health lane_usable={lane_open} ({detail}) contradicts "
        f"admission allow={admission['allow']} ({admission['reason']})"
    )
    assert bool(admission["serving"]) == admission["allow"]

    # Every bearer that admission calls usable must be marked admissible in health,
    # and a bearer health marks non-admissible must never be admission-usable.
    for bid, row in admission["bearers"].items():
        hrow = health["bearers"].get(bid) or {}
        assert routing.bearer_usable(hrow) == row["usable"], (
            f"bearer {bid}: health bearer_usable={routing.bearer_usable(hrow)} "
            f"vs admission usable={row['usable']}"
        )
        if "admissible" in hrow:
            assert bool(hrow["admissible"]) == bool(row["usable"])

    # Full handler admission for the lanes ingress evaluates.
    lane = ingress.Lane("glm", "http://127.0.0.1:8766", frozenset({"generate"}))
    st = ingress._classify_state(lane, health, 1_800_000_000.0)
    assert st[0] == admission["allow"], f"ingress lane open={st[0]} vs allow={admission['allow']}"


@pytest.mark.parametrize(
    "owner,secondary,serving",
    [
        ("exhausted", "exhausted", 0),
        ("exhausted", "ok", 1),
        ("ok", "exhausted", 1),
        ("ok", "ok", 2),
    ],
)
async def test_meter_bound_health_and_admission_agree(
    _clean_tables, tmp_path, monkeypatch, meter_rows, owner, secondary, serving
):
    bids = _install_meter_rows(
        monkeypatch,
        tmp_path,
        meter_rows(owner, secondary),
        {"plan": "mimo:plan", "team-b": "mimo:team-b"},
    )
    health, admission = await _bodies()
    assert admission["serving"] == serving, admission
    _assert_lane_and_bearers_agree(health, admission)
    assert admission["serving"] == serving
    assert sum(1 for b in health["bearers"].values() if b["admissible"]) == serving
    for label, bid in bids.items():
        expected_ok = (label == "plan" and owner == "ok") or (
            label == "team-b" and secondary == "ok"
        )
        assert admission["bearers"][bid]["usable"] is expected_ok
        assert health["bearers"][bid]["admissible"] is expected_ok


async def test_health_marks_restored_quarantine_non_admissible(_clean_tables, monkeypatch):
    """A seat quarantined only on disk (restart) must not keep health open."""
    monkeypatch.setattr(proxy, "_bearer_usable", routing.bearer_usable)
    config.bearer_state["restored-dead"] = {"unified": dict(_NOW_UNIFIED)}
    proxy._restored_credentials["restored-dead"] = {
        "ok": False,
        "status": 403,
        "reason": "org-disabled",
    }
    # Proxy in-memory bstate lacks the credential dict; admission checks the union.
    health, admission = await _bodies()
    assert admission["allow"] is False
    assert health["bearers"]["restored-dead"]["admissible"] is False
    lane_open, _ = routing.lane_usable(health)
    assert lane_open is False, "health still reports open for a quarantined-only seat"


async def test_ingress_published_lane_map_never_contradicts_lane_admission(
    _clean_tables, monkeypatch, tmp_path, meter_rows
):
    """End-to-end through the ingress poller: aggregate open must equal admission."""
    _install_meter_rows(
        monkeypatch, tmp_path, meter_rows("exhausted", "exhausted"), {"plan": "mimo:plan"}
    )
    health, _ = await _bodies()
    admission_body = json.loads((await proxy.admission(None)).body)

    async def _serve_health(_req):
        return web.json_response(health)

    async def _serve_admission(_req):
        return web.json_response(admission_body)

    lane_app = web.Application()
    lane_app.router.add_get("/__throttle/health", _serve_health)
    lane_app.router.add_get("/__throttle/admission", _serve_admission)
    lane_server = TestServer(lane_app)
    await lane_server.start_server()
    try:
        lane = ingress.Lane(
            "glm", str(lane_server.make_url("")).rstrip("/"), frozenset({"generate"})
        )
        async with aiohttp.ClientSession() as session:
            body = await ingress._read_lane_health(session, lane, 1_800_000_000.0)
            assert body is not None
            st = await ingress._fresh_lane_state(session, lane, body, 1_800_000_000.0)
        assert st.open is False
    finally:
        await lane_server.close()


async def test_health_does_zero_file_or_network_io_with_meter_bindings(
    _clean_tables, tmp_path, monkeypatch, meter_rows
):
    """Invariant #4: health() with admissible stamping performs NO blocking I/O."""
    _install_meter_rows(monkeypatch, tmp_path, meter_rows("exhausted", "ok"), {"plan": "mimo:plan"})
    await proxy.health(None)  # warm

    def _forbid(*args, **kwargs):
        raise AssertionError("health() performed blocking file/network I/O")

    import os
    from unittest.mock import patch

    monkeypatch.setattr(proxy, "_account_identity_verdict", lambda: None)
    with (
        patch.object(os, "stat", _forbid),
        patch("pathlib.Path.read_text", _forbid),
        patch("pathlib.Path.open", _forbid),
    ):
        r = await proxy.health(None)
    health = json.loads(r.body)
    admission = json.loads((await proxy.admission(None)).body)
    assert health["bearers"]
    _assert_lane_and_bearers_agree(health, admission)


@pytest.mark.parametrize("cold_kind", ["lanes-cache", "lanes-stale", "labels-cache"])
async def test_cold_or_stale_cache_never_marks_passable_bearer_closed(
    _clean_tables, tmp_path, monkeypatch, meter_rows, cold_kind
):
    """Cold/expired in-memory caches must not stamp a false ``admissible: False``.

    Repro of PR #223 review on e7a4f60: cold ``lanes._cache`` produced ``lanes_rows=[]``
    in ``health()`` → ``meter_used_percent_in([], ...) is None`` → ``admissible: False``
    for every bound bearer while ``/admission`` read fresh meter rows and allowed.
    """
    import os
    import time
    from unittest.mock import patch

    bids = _install_meter_rows(monkeypatch, tmp_path, meter_rows("ok", "ok"), {"plan": "mimo:plan"})
    if cold_kind == "labels-cache":
        # Require-bound + an UNBOUND second label with a COLD label cache: health
        # cannot prove the bearer is unbound, so it must not fail closed on it.
        monkeypatch.setattr(config, "METER_BINDING_REQUIRED", True)
        extra_path = tmp_path / "extra.key"
        extra_path.write_text("tp-extra-token\n", encoding="utf-8")
        monkeypatch.setattr(
            config,
            "ACCOUNT_CRED_PATHS",
            config.ACCOUNT_CRED_PATHS + f",extra:{extra_path}",
        )

    await proxy.health(None)  # warm unrelated pre-existing health caches (metered_spend)
    if cold_kind == "lanes-cache":
        monkeypatch.setattr(lanes, "_cache", None)
    elif cold_kind == "lanes-stale":
        ts, snap = lanes._cache
        monkeypatch.setattr(lanes, "_cache", (ts - lanes.TTL_S - 1.0, snap))
    elif cold_kind == "labels-cache":
        monkeypatch.setattr(accounts, "_cache", {})

    def _forbid(*args, **kwargs):
        raise AssertionError("health() performed blocking file/network I/O for meter bindings")

    monkeypatch.setattr(proxy, "_account_identity_verdict", lambda: None)
    t0 = time.perf_counter()
    with (
        patch.object(os, "stat", _forbid),
        patch.object(lanes, "view", _forbid),
        patch.object(lanes, "_read", _forbid),
        patch.object(accounts, "account_snapshot", _forbid),
        patch.object(accounts, "bearer_labels", _forbid),
    ):
        r = await proxy.health(None)
    elapsed_ms = (time.perf_counter() - t0) * 1000

    health = json.loads(r.body)
    admission = json.loads((await proxy.admission(None)).body)
    assert elapsed_ms < 50.0, f"health() took {elapsed_ms:.2f} ms"
    assert admission["allow"] is True
    for bid in bids.values():
        hrow = health["bearers"][bid]
        assert hrow.get("admissible") is not False, f"{cold_kind}: {bid} falsely non-admissible"
        assert routing.bearer_usable(hrow) is True
    assert routing.lane_usable(health)[0] is True


async def test_meter_cache_warm_context_keeps_health_consistent_from_cold_start(
    _clean_tables, tmp_path, monkeypatch, meter_rows
):
    """Runtime warmer populates cold caches so health stamps accurate admissibility."""
    from contextlib import AsyncExitStack, asynccontextmanager

    _install_meter_rows(
        monkeypatch,
        tmp_path,
        meter_rows("exhausted", "ok"),
        {"plan": "mimo:plan", "team": "mimo:team-b"},
    )
    monkeypatch.setattr(lanes, "_cache", None)
    monkeypatch.setattr(accounts, "_cache", {})

    async with AsyncExitStack() as stack:
        await stack.enter_async_context(asynccontextmanager(proxy._meter_cache_warm_context)(None))
        assert lanes._cache is not None
        health, admission = await _bodies()
        _assert_lane_and_bearers_agree(health, admission)
        assert sum(1 for b in health["bearers"].values() if b.get("admissible")) == 1


def test_policy_cap_vs_meter_exhaustion_in_ingress():
    """Ingress distinguishes transient policy cap (admission-closed) from lane open."""
    lane = ingress.Lane("glm", "http://127.0.0.1:8766", frozenset({"generate"}))
    policy_capped = {
        "upstream_egress_ok": True,
        "admission_closed": True,
        "bearers": {"b1": {"unified": dict(_NOW_UNIFIED), "admissible": True}},
    }
    meter_exhausted = {
        "upstream_egress_ok": True,
        "admission_closed": False,
        "bearers": {"b1": {"unified": dict(_NOW_UNIFIED), "admissible": False}},
    }
    assert routing.lane_usable(policy_capped) == (False, "admission-closed")
    open_, detail, _mode, _reason, _cap = ingress._classify_state(
        lane, meter_exhausted, 1_800_000_000.0
    )
    assert (open_, detail) == (False, "no-usable-bearer")
