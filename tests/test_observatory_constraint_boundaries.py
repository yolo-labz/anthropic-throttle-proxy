"""THRVIZ-014 boundary tests for typed constraints: at, over, reset edge, unknown.

Each kind keeps its own unit and rule. Inputs are synthetic and pass through the
public readers (``lanes._read`` for subscription windows, ``api_capacity.snapshot``
plus ``project_api_constraints`` for refill, spend and concurrency).
"""

import json
from datetime import UTC, datetime
from functools import partial

import pytest

from anthropic_throttle_proxy import api_capacity, api_credits, lanes
from anthropic_throttle_proxy.ui.observatory_constraints import (
    ConstraintKind,
    ConstraintSource,
    ConstraintState,
    project_api_constraints,
)

NOW = 1_800_000_000.0


def _iso(epoch):
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- subscription windows (unit: percent of a provider window) -------------------


def _window(tmp_path, used, reset, *, sampled=NOW - 10, status="ok"):
    report = {
        "schema": 1,
        "generatedAt": _iso(sampled),
        "intervalSeconds": 900,
        "lanes": [
            {
                "id": "codex:a",
                "kind": "codex",
                "status": status,
                "sampledAt": _iso(sampled),
                "meters": [
                    {"limitId": "codex", "usedPercent": used, "resetsAt": reset, "windowMins": 300}
                ],
            }
        ],
    }
    path = tmp_path / "lanes.json"
    path.write_text(json.dumps(report))
    (lane,) = lanes._read(NOW, str(path))["lanes"]
    return lane


def test_window_just_below_limit_is_not_exhausted(tmp_path):
    lane = _window(tmp_path, 99.9, NOW + 60)
    assert (lane["status"], lane["binding_pct"]) == ("ok", 99.9)
    assert lane["meters"][0]["window_mins"] == 300.0  # duration in minutes, not a count


def test_window_at_limit_is_exhausted_with_measured_reset(tmp_path):
    lane = _window(tmp_path, 100, NOW + 60)
    assert lane["status"] == "exhausted"
    assert lane["reason"] == "codex meter at 100% — reopens in 1m"


def test_window_over_limit_reports_measured_percent_not_threshold(tmp_path):
    lane = _window(tmp_path, 130, NOW + 60)
    assert (lane["status"], lane["binding_pct"]) == ("exhausted", 130.0)
    assert lane["reason"] == "codex meter at 130% — reopens in 1m"


@pytest.mark.parametrize("reset", [NOW, NOW - 1])
def test_window_countdown_is_empty_at_and_after_reset(tmp_path, reset):
    assert _window(tmp_path, 50, reset)["meters"][0]["reset_in"] == ""


def test_window_stale_full_meter_is_stale_not_exhausted(tmp_path):
    lane = _window(tmp_path, 100, NOW + 60, sampled=NOW - 3600)
    assert lane["status"] == "stale"


def test_window_unreadable_percent_stays_unknown_not_zero(tmp_path):
    lane = _window(tmp_path, None, NOW + 60)
    assert lane["binding_pct"] is None and lane["meters"][0]["used_pct"] is None
    assert lane["status"] != "exhausted"


def test_typed_projection_admits_no_subscription_window_source():
    (row,) = [
        r
        for r in project_api_constraints(_snapshot({}), now=NOW)
        if r.kind == ConstraintKind.SUBSCRIPTION_WINDOW
    ]
    assert (row.state, row.source) == (ConstraintState.UNAVAILABLE, ConstraintSource.UNAVAILABLE)
    assert row.remaining is row.used is row.denominator is row.unit is row.reset_at is None


# --- continuous refill (unit: requests / tokens from API-key headers) ------------


_SNAPSHOT_AT_NOW = partial(api_capacity.snapshot, candidate_bid=None, api_label="test", now=NOW)


def _snapshot(bearers, accounts=()):
    receipt = {"schema": 1, "accounts": list(accounts)}
    return _SNAPSHOT_AT_NOW(credits=("ok", receipt), bearer_state=bearers)


def _refill(remaining, limit, reset, *, age=10):
    headers = {
        "anthropic-ratelimit-requests-remaining": remaining,
        "anthropic-ratelimit-requests-limit": limit,
        "anthropic-ratelimit-requests-reset": _iso(reset),
    }
    snap = _snapshot({"key": {"last_ratelimit_at": NOW - age, "last_ratelimit": headers}})
    (row,) = [r for r in project_api_constraints(snap, now=NOW) if r.dimension == "requests"]
    assert row.kind == ConstraintKind.CONTINUOUS_REFILL and row.unit == "requests"
    return row, snap


def test_refill_at_limit_keeps_valid_zero_and_denominator():
    row, _ = _refill("0", "10", NOW + 60)
    assert (row.state, row.remaining, row.denominator) == (ConstraintState.CURRENT, 0, 10)
    assert row.used is None  # used is never derived from limit - remaining


def test_refill_full_bucket_equals_denominator():
    row, _ = _refill("10", "10", NOW + 60)
    assert (row.remaining, row.denominator) == (10, 10)


def test_refill_remaining_above_limit_withholds_denominator():
    row, _ = _refill("11", "10", NOW + 60)
    assert (row.state, row.remaining, row.denominator) == (ConstraintState.CURRENT, 11, None)


def test_refill_negative_remaining_is_unknown_not_clamped():
    row, _ = _refill("-1", "10", NOW + 60)
    assert row.state == ConstraintState.UNKNOWN and row.remaining is row.denominator is None


def test_refill_reset_edge_expires_exactly_at_reset():
    at_reset, _ = _refill("5", "10", NOW)
    assert at_reset.state == ConstraintState.EXPIRED and at_reset.remaining is None
    assert at_reset.reset_at == _iso(NOW)
    before, _ = _refill("5", "10", NOW + 1)
    assert (before.state, before.remaining) == (ConstraintState.CURRENT, 5)


def test_refill_observation_age_limit_is_inclusive():
    _, snap = _refill("5", "10", NOW + 600)
    max_age = snap["ratelimit_max_age_s"]
    at_limit, _ = _refill("5", "10", NOW + 600, age=max_age)
    over, _ = _refill("5", "10", NOW + 600, age=max_age + 1)
    assert at_limit.state == ConstraintState.CURRENT
    assert over.state == ConstraintState.STALE and over.remaining is None


def test_refill_missing_headers_stay_unavailable():
    (row,) = [
        r
        for r in project_api_constraints(_snapshot({}), now=NOW)
        if r.kind == ConstraintKind.CONTINUOUS_REFILL
    ]
    assert row.state == ConstraintState.UNAVAILABLE and row.remaining is None


# --- spending limits (unit: ISO currency, never credit balance) ------------------


def _spend(remaining, *, valid_until=NOW + 600, currency="USD", credit=50.0):
    raw = {
        "schema": 1,
        "accounts": [
            {
                "id": "acct",
                "provider": "anthropic",
                "accountId": "private-account",
                "workspaceId": "",
                "authorized": True,
                "currency": currency,
                "observedAt": _iso(NOW - 30),
                "validUntil": _iso(valid_until),
                "credit": {"status": "available", "remaining": credit},
                "spendLimit": {"remaining": remaining, "enforced": True},
                "source": "receipt",
            }
        ],
    }
    snap = _snapshot({}, api_credits.normalize(raw, NOW)["accounts"])
    (row,) = [
        r for r in project_api_constraints(snap, now=NOW) if r.kind == ConstraintKind.SPENDING_LIMIT
    ]
    return row


def test_spend_at_limit_is_current_zero_in_currency():
    row = _spend(0.0)
    assert (row.state, row.remaining, row.unit, row.enforced) == (
        ConstraintState.CURRENT,
        0.0,
        "USD",
        True,
    )


def test_spend_never_substitutes_credit_balance():
    assert _spend(12.5, credit=999.0).remaining == 12.5


def test_spend_over_limit_negative_amount_is_unknown():
    row = _spend(-1.0)
    assert row.remaining is None and row.unit is None


def test_spend_validity_edge_is_stale_at_valid_until():
    row = _spend(12.5, valid_until=NOW)
    assert row.state != ConstraintState.CURRENT
    assert row.remaining is row.unit is row.enforced is None


# --- local concurrency and local pacing (in-process observations) ----------------


def _local_snapshot(*, concurrency=None, pacing=None, max_age=60):
    return _SNAPSHOT_AT_NOW(
        credits=("ok", {"schema": 1, "accounts": []}),
        bearer_state={},
        local_concurrency=concurrency,
        local_pacing=pacing,
        local_max_age_s=max_age,
    )


def _concurrency_row(snap):
    (row,) = [
        r for r in project_api_constraints(snap, now=NOW) if r.kind == ConstraintKind.CONCURRENCY
    ]
    return row


def _pacing_row(snap):
    (row,) = [
        r for r in project_api_constraints(snap, now=NOW) if r.kind == ConstraintKind.LOCAL_PACING
    ]
    return row


def _concurrency_obs(clock, *, inflight=2, limit=3):
    return {"observed_at": clock, "scope": "local proxy", "inflight": inflight, "limit": limit}


def _pacing_obs(clock, *, live_cap=2, hard_cap=3):
    return {
        "observed_at": clock,
        "scope": "local proxy",
        "live_cap": live_cap,
        "hard_cap": hard_cap,
    }


def _assert_fresh_local(row, kind):
    assert (row.state, row.kind, row.unit) == (ConstraintState.CURRENT, kind, "slots")
    assert (row.used, row.denominator, row.remaining) == (2, 3, None)
    assert row.observed_at == _iso(NOW - 30)
    assert row.scope and "local proxy" in row.scope
    assert row.reset_at is None and row.provider is None
    assert row.source != ConstraintSource.UNAVAILABLE


def test_local_concurrency_fresh_observation_carries_counts_clock_and_scope():
    row = _concurrency_row(_local_snapshot(concurrency=_concurrency_obs(_iso(NOW - 30))))
    _assert_fresh_local(row, ConstraintKind.CONCURRENCY)


def test_local_concurrency_stale_observation_withholds_counts():
    row = _concurrency_row(
        _local_snapshot(concurrency=_concurrency_obs(_iso(NOW - 61)), max_age=60)
    )
    assert row.state == ConstraintState.STALE
    assert row.used is row.denominator is None
    assert row.unit == "slots" and row.observed_at == _iso(NOW - 61)


@pytest.mark.parametrize(
    ("clock", "stored"),
    [
        (None, None),
        ("2027-01-15T07:59:30", None),
        (_iso(NOW + 1), _iso(NOW + 1)),
        ("2027-01-15T05:00:00-03:00", None),
    ],
    ids=["missing", "no-offset", "future", "non-utc-offset"],
)
def test_local_concurrency_invalid_or_missing_clock_is_unknown(clock, stored):
    row = _concurrency_row(_local_snapshot(concurrency=_concurrency_obs(clock)))
    assert row.state == ConstraintState.UNKNOWN
    assert row.used is row.denominator is None
    assert row.observed_at == stored


def test_local_pacing_fresh_observation_carries_live_and_hard_caps():
    row = _pacing_row(_local_snapshot(pacing=_pacing_obs(_iso(NOW - 30))))
    _assert_fresh_local(row, ConstraintKind.LOCAL_PACING)


def test_local_pacing_stale_or_missing_stays_non_current():
    stale = _pacing_row(_local_snapshot(pacing=_pacing_obs(_iso(NOW - 61)), max_age=60))
    assert stale.state == ConstraintState.STALE
    assert stale.used is stale.denominator is None
    missing = _pacing_row(_local_snapshot())
    assert (missing.state, missing.source) == (
        ConstraintState.UNAVAILABLE,
        ConstraintSource.UNAVAILABLE,
    )
    assert missing.reason == "No admitted local pacing observation"
    assert missing.used is missing.denominator is missing.unit is None


@pytest.mark.parametrize("clock", [None, _iso(NOW + 1)], ids=["missing", "future"])
def test_local_pacing_invalid_clock_is_unknown(clock):
    row = _pacing_row(_local_snapshot(pacing=_pacing_obs(clock)))
    assert row.state == ConstraintState.UNKNOWN
    assert row.used is row.denominator is None


def test_local_observations_never_supply_a_subscription_window():
    snap = _local_snapshot(
        concurrency=_concurrency_obs(_iso(NOW - 10), inflight=1),
        pacing=_pacing_obs(_iso(NOW - 10)),
    )
    rows = project_api_constraints(snap, now=NOW)
    subscription = next(r for r in rows if r.kind == ConstraintKind.SUBSCRIPTION_WINDOW)
    assert (subscription.state, subscription.source) == (
        ConstraintState.UNAVAILABLE,
        ConstraintSource.UNAVAILABLE,
    )
    assert subscription.used is subscription.remaining is subscription.denominator is None
    assert subscription.reset_at is subscription.unit is None
    assert all(
        row.reset_at is None
        for row in rows
        if row.kind in (ConstraintKind.CONCURRENCY, ConstraintKind.LOCAL_PACING)
    )


# --- concurrency (no admitted source on main) ------------------------------------


def test_concurrency_is_unavailable_and_carries_no_number():
    snap = _snapshot({})
    snap["concurrency"] = {"inflight": 3, "limit": 3}  # unadmitted field is ignored
    (row,) = [
        r for r in project_api_constraints(snap, now=NOW) if r.kind == ConstraintKind.CONCURRENCY
    ]
    assert (row.state, row.source) == (ConstraintState.UNAVAILABLE, ConstraintSource.UNAVAILABLE)
    assert row.reason == "No admitted concurrency observation"
    assert row.remaining is row.used is row.denominator is row.unit is None


# --- THRVIZ-014 option (a): post-reset verdict is display-only -------------------
#
# Routing must stay byte-identical to main. The pinned outputs below are main
# 932a7532's own answers for each fixture; the awaiting-refresh routing change
# (option b) fails the two pre-reset rows on purpose.

_ROUTING_CASES = {
    # name: (used %, reset offset, sample offset) -> main's routing answers
    "pre_reset_full": ((100, -60, -600), ("exhausted", None, False, False)),
    "pre_reset_low": ((10, -60, -600), ("ok", 10.0, True, True)),
    "post_reset_full": ((100, -60, -30), ("exhausted", None, False, False)),
    "post_reset_low": ((10, -60, -30), ("ok", 10.0, True, True)),
    "open_window_full": ((100, 600, -30), ("exhausted", None, False, False)),
    "open_window_low": ((10, 600, -30), ("ok", 10.0, True, True)),
    "stale_pre_reset": ((100, -60, -3600), ("stale", None, False, False)),
    # Mid-band readings (N02 v16 F2): an exhaustion line moved below 100 % changes these.
    "pre_reset_mid": ((50, -60, -600), ("ok", 50.0, True, True)),
    "open_window_mid": ((50, 600, -30), ("ok", 50.0, True, True)),
    "open_window_high": ((99, 600, -30), ("ok", 99.0, True, False)),
    # An idle 0 % bound seat is admitted with headroom (N13 v17 advisory, mutant M2).
    "open_window_zero": ((0, 600, -30), ("ok", 0.0, True, True)),
}


def _routing_report(tmp_path, monkeypatch):
    rows = [
        {
            "id": f"codex:{name}",
            "kind": "codex",
            "status": "ok",
            "sampledAt": _iso(NOW + sampled),
            "meters": [{"limitId": "codex", "usedPercent": used, "resetsAt": NOW + reset}],
        }
        for name, ((used, reset, sampled), _) in _ROUTING_CASES.items()
    ]
    # A two-meter lane, so reordering or editing a shared meter list is a visible change.
    two = [("codex", 40, 600), ("weekly", 20, 9000)]
    meters = [{"limitId": m, "usedPercent": u, "resetsAt": NOW + r} for m, u, r in two]
    rows.append({"id": "codex:two_meters", "kind": "codex", "status": "ok", "meters": meters})
    rows[-1]["sampledAt"] = _iso(NOW - 30)
    path = tmp_path / "lanes.json"
    path.write_text(
        json.dumps(
            {"schema": 1, "generatedAt": _iso(NOW - 30), "intervalSeconds": 900, "lanes": rows}
        )
    )
    monkeypatch.setenv("THROTTLE_LANES_FILE", str(path))


def _serve_stats() -> tuple[int, str]:
    """GET /ui/stats through the real route, in process."""
    import asyncio

    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from anthropic_throttle_proxy.ui.routes import attach_ui

    async def get():
        app = web.Application()
        attach_ui(app)
        async with TestClient(TestServer(app)) as client:
            resp = await client.get("/ui/stats")
            return resp.status, await resp.text()

    return asyncio.run(get())


@pytest.mark.parametrize("name", sorted(_ROUTING_CASES))
def test_option_a_routing_decisions_match_main(tmp_path, monkeypatch, name):
    """Main's routing answers, before and after the lane view is rendered.

    lanes.view hands ONE cached snapshot to the UI and to routing. The pin keeps
    that snapshot for the whole test and serves /ui/stats against it at the fixture
    clock, so a display write into it, or any routing change, fails here (N16 v9 M6).
    """
    import copy
    from types import SimpleNamespace

    from anthropic_throttle_proxy import accounts, config, proxy
    from anthropic_throttle_proxy.ui import routes

    _routing_report(tmp_path, monkeypatch)
    lane_id = f"codex:{name}"
    monkeypatch.setattr(config, "METER_BINDINGS", {"A": lane_id})
    monkeypatch.setattr(config, "METER_BINDINGS_VALID", True)
    monkeypatch.setattr(config, "METER_BINDING_REQUIRED", True)
    monkeypatch.setattr(accounts, "bearer_labels", lambda: {"bid-a": "A"})
    monkeypatch.setattr(lanes, "_cache", None)
    monkeypatch.setattr(lanes, "TTL_S", 1e9)  # one shared snapshot for the whole test
    # Pin only the route's clock (routes calls time.time() alone) so it reads the same snapshot.
    monkeypatch.setattr(routes, "time", SimpleNamespace(time=lambda: NOW))
    snapshot = lanes.view(NOW)
    pristine = copy.deepcopy(snapshot)

    def answers():
        return (
            next(r["status"] for r in lanes.view(NOW)["lanes"] if r["id"] == lane_id),
            lanes.plan_meter_used_percent(lane_id, NOW),
            proxy._meter_binding_allows("bid-a", NOW),
            proxy._bound_lane_has_headroom("bid-a", NOW),
        )

    assert answers() == _ROUTING_CASES[name][1]
    status, body = _serve_stats()
    assert status == 200 and f">{lane_id}<" in body  # the display path really ran
    assert lanes.view(NOW) is snapshot and snapshot == pristine  # display wrote nothing back
    assert answers() == _ROUTING_CASES[name][1]


_SIBLINGS = {
    # (sib-a used %, sib-b used %) -> main's _plan_lane_has_headroom at pressure 80 %
    "both_low": ((10, 20), True),
    "just_below": ((79.9, 10), True),
    "at_line": ((80, 10), False),
    "one_high": ((90, 10), False),
    "one_full": ((100, 10), False),
    "one_unreadable": ((10, None), False),  # an unreadable sibling is not headroom
}


@pytest.mark.parametrize("name", sorted(_SIBLINGS))
def test_option_a_sibling_headroom_matches_main(tmp_path, monkeypatch, name):
    """The unbound PLAN_METER_LANE path (all same-provider siblings must be below the
    pressure line), which the bound-seat cases above never reach (N02 v16 F2)."""
    from anthropic_throttle_proxy import config, proxy

    (used_a, used_b), expected = _SIBLINGS[name]
    rows = [
        {
            "id": f"codex:sib-{key}",
            "kind": "codex",
            "status": "ok",
            "sampledAt": _iso(NOW - 30),
            "meters": [{"limitId": "codex", "usedPercent": used, "resetsAt": NOW + 600}],
        }
        for key, used in (("a", used_a), ("b", used_b))
    ]
    report = {"schema": 1, "generatedAt": _iso(NOW - 30), "intervalSeconds": 900, "lanes": rows}
    path = tmp_path / "siblings.json"
    path.write_text(json.dumps(report))
    monkeypatch.setenv("THROTTLE_LANES_FILE", str(path))
    monkeypatch.setattr(lanes, "_cache", None)
    monkeypatch.setattr(config, "METER_BINDINGS", {})
    monkeypatch.setattr(config, "METER_BINDINGS_VALID", True)
    monkeypatch.setattr(config, "METER_BINDING_REQUIRED", False)
    monkeypatch.setattr(config, "PLAN_METER_LANE", "codex:sib-a")
    monkeypatch.setattr(config, "PLAN_PRESSURE_PERCENT", 80.0)
    assert proxy._plan_lane_has_headroom("", NOW) is expected


def _row(used, reset, sampled, *, status="ok", extra=()):
    meters = [{"label": "codex", "used_pct": used, "resets_at": NOW + reset}, *extra]
    return {"status": status, "sample_age_s": -sampled, "meters": meters}


def test_post_reset_reason_names_the_meter_and_reset():
    from anthropic_throttle_proxy.ui.routes import _post_reset_reason

    reason = _post_reset_reason(_row(10, -60, -600), NOW)
    assert reason == "codex reset 15/01/2027 07:59 UTC; usage unknown until a post-reset sample"


@pytest.mark.parametrize(
    "row",
    [
        _row(100, -60, -30),  # post-reset sample governs
        _row(10, 600, -30),  # window still open
        _row(100, -60, -600, status="stale"),  # stale already says not current
        _row(100, -60, -600, extra=[{"label": "weekly", "used_pct": 100, "resets_at": NOW + 600}]),
    ],
    ids=["post-reset-sample", "open-window", "stale", "open-full-meter-proves"],
)
def test_post_reset_reason_is_empty_when_the_rule_does_not_apply(row):
    from anthropic_throttle_proxy.ui.routes import _post_reset_reason

    assert _post_reset_reason(row, NOW) == ""


def test_option_a_lane_view_shows_post_reset_verdict_but_keeps_main_status(tmp_path, monkeypatch):
    import time

    now = time.time()
    meter = {"limitId": "codex", "usedPercent": 10, "resetsAt": now - 120}
    lane = {
        "id": "codex:pre",
        "kind": "codex",
        "status": "ok",
        "sampledAt": _iso(now - 600),
        "meters": [meter],
    }
    report = {"schema": 1, "generatedAt": _iso(now - 30), "intervalSeconds": 900, "lanes": [lane]}
    path = tmp_path / "lanes.json"
    path.write_text(json.dumps(report))
    monkeypatch.setenv("THROTTLE_LANES_FILE", str(path))
    monkeypatch.setattr(lanes, "_cache", None)

    status, body = _serve_stats()
    assert status == 200
    at = body.index(">codex:pre<")
    row = body[body.rfind("<tr", 0, at) : body.index("</tr>", at)]
    assert 'class="lane-status lane-ok"' in row  # routing verdict unchanged
    assert "the reading shown predates the reset" in row
    assert "refused" not in row  # nothing refuses this lane under option a
    assert "usage unknown until a post-reset sample" in row


@pytest.mark.parametrize("name", sorted(_ROUTING_CASES))
async def test_option_a_request_path_admits_exactly_as_main(tmp_path, monkeypatch, name):
    """The same pin through the real proxy handler, so every meter check on the
    request path (not only the helper functions) must still answer as main."""
    import time

    import test_keepalive_hold as gateway

    from anthropic_throttle_proxy import accounts, config, proxy
    from anthropic_throttle_proxy.ratelimit import _bearer_id

    class _FixtureClock:
        """The proxy module's ``time`` with ``time()`` at the fixture's NOW; the rest real."""

        def __getattr__(self, name):
            return getattr(time, name)

        @staticmethod
        def time():
            return NOW

    monkeypatch.setattr(proxy, "time", _FixtureClock())

    _routing_report(tmp_path, monkeypatch)
    monkeypatch.setattr(lanes, "_cache", None)
    token = f"Bearer option-a-{name}"
    bid = _bearer_id({"authorization": token})
    monkeypatch.setattr(config, "METER_BINDINGS", {"A": f"codex:{name}"})
    monkeypatch.setattr(config, "METER_BINDINGS_VALID", True)
    monkeypatch.setattr(config, "METER_BINDING_REQUIRED", True)
    monkeypatch.setattr(accounts, "bearer_labels", lambda: {bid: "A"})
    upstream_app = gateway._make_upstream_app(fail_count=0)
    client, upstream = await gateway._make_client_with_upstream(monkeypatch, upstream_app)
    try:
        resp = await client.post(
            "/v1/messages",
            data=json.dumps({"model": "m", "stream": True}).encode(),
            headers={"Content-Type": "application/json", "Authorization": token},
        )
        await resp.read()
        admitted = _ROUTING_CASES[name][1][2]  # main's _meter_binding_allows answer
        if admitted:
            assert resp.status == 200
        else:
            assert resp.status == 503 and resp.headers.get("x-throttle-meter-refusal") == "1"
    finally:
        await client.close()
        await upstream.close()
