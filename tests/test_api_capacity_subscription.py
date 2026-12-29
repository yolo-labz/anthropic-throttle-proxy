"""THRVIZ-014 third kind: the provider subscription window admitted as typed.

The entry always carries the provider's own 7d utilization and reset with its
own observation clock: no ratio (allowed/elapsed/pacing) is derived, and a
local cap or a spend amount never fills the row. Invalid or aged evidence is
non-current with a specific reason; an absent registry stays unavailable.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime

import pytest

from anthropic_throttle_proxy import api_capacity as ac
from anthropic_throttle_proxy.ui.observatory_constraints import (
    ConstraintKind,
    ConstraintSource,
    ConstraintState,
    project_api_constraints,
)

NOW = 1_800_000_000.0


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _entry(**over: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "label": "gmail",
        "window": "7d",
        "util_7d": 0.88,
        "reset_at": _iso(NOW + 3600),
        "observed_at": _iso(NOW - 30),
        "stale": False,
    }
    entry.update(over)
    return entry


def _snap(*, subscription_window: object = None, max_age: int = 300):
    return ac.snapshot(
        credits=("absent", {"schema": 1, "accounts": []}),
        bearer_state={},
        candidate_bid=None,
        api_label="test",
        now=NOW,
        subscription_window=subscription_window,
        local_max_age_s=max_age,
    )


def _rows(snap) -> list:
    return [
        r
        for r in project_api_constraints(snap, now=NOW)
        if r.kind == ConstraintKind.SUBSCRIPTION_WINDOW
    ]


def _row(snap):
    (row,) = _rows(snap)
    return row


# --- snapshot carriage -------------------------------------------------------


def test_snapshot_carries_subscription_window_without_extra_fields():
    snap = _snap(subscription_window=[_entry(bearer_blob="sk-secret", util_extra=1)])
    assert snap["subscription_window"] == [_entry()]
    assert snap["subscription"] == {
        "state": "linked",
        "href": "/__throttle/admission",
        "pointer": "/weekly_pacing",
        "observed_at": None,
        "age_s": None,
        "fresh": False,
        "freshness": "linked",
    }
    assert "sk-secret" not in json.dumps(snap)


def test_snapshot_without_subscription_window_keeps_none_and_link():
    snap = _snap()
    assert snap["subscription_window"] is None
    assert snap["subscription"]["pointer"] == "/weekly_pacing"


# --- projection: current / stale / unavailable -------------------------------


def test_current_subscription_window_carries_provider_utilization():
    row = _row(_snap(subscription_window=[_entry()]))
    assert (row.state, row.kind) == (ConstraintState.CURRENT, ConstraintKind.SUBSCRIPTION_WINDOW)
    assert row.source == ConstraintSource.SUBSCRIPTION_WINDOW
    assert row.source != ConstraintSource.UNAVAILABLE
    assert (row.used, row.denominator, row.remaining) == (0.88, 1.0, None)
    assert row.unit == "fraction of provider-reported 7d window"
    assert row.dimension == "7d utilization"
    assert row.scope and "gmail" in row.scope
    assert (row.observed_at, row.reset_at) == (_iso(NOW - 30), _iso(NOW + 3600))


def test_one_row_per_account_label():
    rows = _rows(_snap(subscription_window=[_entry(), _entry(label="work", util_7d=0.5)]))
    assert [(r.scope, r.used) for r in rows] == [
        ("Subscription window: gmail", 0.88),
        ("Subscription window: work", 0.5),
    ]
    assert all(r.state == ConstraintState.CURRENT for r in rows)


def test_no_reading_is_distinct_from_a_broken_clock():
    entry = _entry(util_7d=None, reset_at=None, observed_at=None, stale=True)
    row = _row(_snap(subscription_window=[entry]))
    assert (row.state, row.used) == (ConstraintState.UNKNOWN, None)
    assert "No provider reading" in row.reason
    assert "clock" in _row(_snap(subscription_window=[_entry(observed_at=None)])).reason


def test_stale_subscription_window_withholds_utilization():
    row = _row(_snap(subscription_window=[_entry(observed_at=_iso(NOW - 61))], max_age=60))
    assert row.state == ConstraintState.STALE
    assert row.used is row.denominator is None
    assert row.unit == "fraction of provider-reported 7d window"


def test_marked_stale_subscription_window_is_stale_even_when_recent():
    row = _row(_snap(subscription_window=[_entry(stale=True)]))
    assert (row.state, row.used, row.denominator) == (ConstraintState.STALE, None, None)


def test_reset_reaching_now_is_stale_not_expired():
    """Equality boundary: ``reset_at == now`` satisfies ``reset <= now``, so the row is STALE.

    Header dimensions read EXPIRED at the same reached reset (``_header_state``); the
    subscription window keeps its own STALE verdict. THRTL-33 follow-up.
    """
    row = _row(_snap(subscription_window=[_entry(reset_at=_iso(NOW))]))
    assert (row.state, row.used, row.denominator) == (ConstraintState.STALE, None, None)
    assert row.reason == "Subscription window reset has passed"


def test_observation_exactly_at_maximum_age_is_still_current():
    """Equality boundary: ``now - observed > max_age`` is false at the limit itself (300 s)."""
    at_limit = _row(_snap(subscription_window=[_entry(observed_at=_iso(NOW - 300))]))
    assert (at_limit.state, at_limit.used, at_limit.denominator) == (
        ConstraintState.CURRENT,
        0.88,
        1.0,
    )
    past_limit = _row(_snap(subscription_window=[_entry(observed_at=_iso(NOW - 301))]))
    assert (past_limit.state, past_limit.reason) == (
        ConstraintState.STALE,
        "Subscription window observation exceeds its maximum observation age",
    )


@pytest.mark.parametrize("window", [None, []])
def test_empty_registry_stays_unavailable_with_todays_reason(window):
    row = _row(_snap(subscription_window=window))
    assert (row.state, row.source) == (ConstraintState.UNAVAILABLE, ConstraintSource.UNAVAILABLE)
    assert row.reason == "No admitted subscription window observation"
    assert row.used is row.remaining is row.denominator is None
    assert row.reset_at is row.unit is None


# --- projection: hostile clocks, window, label and values --------------------


@pytest.mark.parametrize("clock", [None, _iso(NOW + 1), "2027-01-15T05:00:00-03:00"])
def test_invalid_subscription_clock_is_unknown_never_current(clock):
    row = _row(_snap(subscription_window=[_entry(observed_at=clock)]))
    assert row.state == ConstraintState.UNKNOWN
    assert row.used is row.denominator is None


@pytest.mark.parametrize(
    "util",
    [None, float("nan"), float("inf"), -0.1, 1.1, "0.5", True],
)
def test_hostile_utilization_is_unknown_never_current(util):
    row = _row(_snap(subscription_window=[_entry(util_7d=util)]))
    assert row.state == ConstraintState.UNKNOWN
    assert row.used is row.denominator is None


def test_zero_and_one_utilization_are_admitted():
    for util in (0, 1):
        row = _row(_snap(subscription_window=[_entry(util_7d=util)]))
        assert (row.state, row.used) == (ConstraintState.CURRENT, util)


@pytest.mark.parametrize("window", [None, "5h", "7D"])
def test_non_7d_window_is_unknown(window):
    row = _row(_snap(subscription_window=[_entry(window=window)]))
    assert row.state == ConstraintState.UNKNOWN and row.used is None


@pytest.mark.parametrize("label", [None, "", "   ", 42])
def test_invalid_label_is_unknown(label):
    row = _row(_snap(subscription_window=[_entry(label=label)]))
    assert row.state == ConstraintState.UNKNOWN and row.used is None


def test_past_reset_is_stale_and_missing_reset_is_unknown():
    stale = _row(_snap(subscription_window=[_entry(reset_at=_iso(NOW - 1))]))
    assert (stale.state, stale.used) == (ConstraintState.STALE, None)
    assert "reset has passed" in stale.reason.lower()
    missing = _row(_snap(subscription_window=[_entry(reset_at=None)]))
    assert (missing.state, missing.used) == (ConstraintState.UNKNOWN, None)


def test_malformed_window_value_is_unknown_not_dropped():
    for raw in ("oops", [{"label": "gmail"}], [None]):
        assert _row(_snap(subscription_window=raw)).state == ConstraintState.UNKNOWN


# --- live inputs reuse the admission view ------------------------------------


def test_live_inputs_reuse_the_weekly_pacing_view(monkeypatch):
    from anthropic_throttle_proxy import proxy

    monkeypatch.setattr(
        proxy,
        "_weekly_pacing_view",
        lambda: {
            "accounts": [
                {
                    "label": "gmail",
                    "util_7d": 0.88,
                    "reset_7d": NOW + 3600,
                    "observed_at": _iso(NOW - 10),
                    "stale": False,
                },
                {
                    "label": "work",
                    "util_7d": None,
                    "reset_7d": None,
                    "observed_at": None,
                    "stale": True,
                },
            ]
        },
    )
    live = ac._subscription_window_inputs(NOW)
    assert live["subscription_window"] == [
        {
            "label": "gmail",
            "window": "7d",
            "util_7d": 0.88,
            "reset_at": _iso(NOW + 3600),
            "observed_at": _iso(NOW - 10),
            "stale": False,
        },
        {
            "label": "work",
            "window": "7d",
            "util_7d": None,
            "reset_at": None,
            "observed_at": None,
            "stale": True,
        },
    ]


def test_live_inputs_unreadable_view_is_not_an_observation(monkeypatch):
    from anthropic_throttle_proxy import proxy

    def _boom():
        raise RuntimeError("meter unreadable")

    monkeypatch.setattr(proxy, "_weekly_pacing_view", _boom)
    assert ac._subscription_window_inputs(NOW) == {}


# --- served panel: the three labels with their units --------------------------


def test_served_api_capacity_shows_subscription_concurrency_and_pacing_with_units(monkeypatch):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    now = time.time()
    snap = ac.snapshot(
        credits=("absent", {"schema": 1, "accounts": []}),
        bearer_state={},
        candidate_bid=None,
        api_label="test",
        now=now,
        local_concurrency={
            "observed_at": _iso(now - 10),
            "scope": "local proxy",
            "inflight": 1,
            "limit": 2,
        },
        local_pacing={
            "observed_at": _iso(now - 10),
            "scope": "local proxy",
            "live_cap": 2,
            "hard_cap": 3,
        },
        subscription_window=[
            {
                "label": "gmail",
                "window": "7d",
                "util_7d": 0.88,
                "reset_at": _iso(now + 3600),
                "observed_at": _iso(now - 10),
                "stale": False,
            }
        ],
    )
    monkeypatch.setattr(ac, "current", lambda: snap)

    async def _get():
        app = web.Application()
        ac.attach_api_capacity(app)
        async with TestClient(TestServer(app)) as client:
            html_resp = await client.get("/ui/api-capacity")
            json_resp = await client.get("/__throttle/api-capacity")
            return (
                html_resp.status,
                await html_resp.text(),
                json_resp.status,
                await json_resp.json(),
            )

    html_status, body, json_status, payload = asyncio.run(_get())
    assert html_status == 200 and json_status == 200
    lowered = body.lower()
    assert "subscription window" in lowered
    assert "concurrency" in lowered
    assert "local pacing" in lowered
    assert "fraction of provider-reported 7d window" in lowered
    assert "slots" in lowered
    assert "gmail" in lowered
    assert payload["subscription_window"][0]["label"] == "gmail"
    assert payload["subscription"]["pointer"] == "/weekly_pacing"
