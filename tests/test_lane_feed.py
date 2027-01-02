"""Tests for `lane_feed` — one lane contract shared by the page and stdlib CLIs.

Includes the real-snapshot proof from the F1 brief: one status per lane, identical
open-lane count for every reader, and readings older than the limit `Unknown` never `Open`.
The snapshot is the fixture in `tests/fixtures/lane_feed_snapshot` (taken 27/12/2026 00:28 BRT:
lanes report, admission, health; no credentials).
"""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from anthropic_throttle_proxy import accounts, lane_feed, lanes, usage_allocator
from anthropic_throttle_proxy.ui import overview, presentation

MODULE_PATH = Path(lane_feed.__file__).resolve()
REPO_SNAPSHOT_DIR = Path(__file__).resolve().parent / "fixtures" / "lane_feed_snapshot"

EXPECTED_SNAPSHOT_STATUS = {
    "anthropic:proxy": "Low",
    "codex:a": "Open",
    "codex:c": "Unknown",
    "copilot:personal": "Open",
    "deepseek:plan": "Closed",
    "kimi:plan": "Open",
    "minimax:plan": "Closed",
    "zai:plan": "Closed",
}


def _snapshot_dir() -> Path:
    override = os.environ.get("LANE_FEED_SNAPSHOT_DIR", "").strip()
    candidates = [Path(override)] if override else []
    candidates.append(REPO_SNAPSHOT_DIR)
    for candidate in candidates:
        if (candidate / "lanes.json").is_file():
            return candidate
    pytest.fail(f"lane feed snapshot not found in {[str(c) for c in candidates]}")


def _load_snapshot() -> tuple[dict, dict, dict, float]:
    snap = _snapshot_dir()
    report = json.loads((snap / "lanes.json").read_text(encoding="utf-8"))
    admission = json.loads((snap / "admission.json").read_text(encoding="utf-8"))
    health = json.loads((snap / "health.json").read_text(encoding="utf-8"))
    now = float(health["upstream_egress_last_check"])
    return report, admission, health, now


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat()


def _reader_open_counts(feed: dict[str, Any]) -> dict[str, int]:
    """Six reader projections of one feed: every one must yield the same Open count."""
    rows = feed["lanes"]
    status_map = lane_feed.lane_status_map(feed)
    minimal_pairs = [(row["id"], row["status"]) for row in rows]
    return {
        "summary": feed["summary"]["Open"],
        "page_list": sum(1 for row in rows if row["status"] == "Open"),
        "lane_health_map": sum(1 for s in status_map.values() if s == "Open"),
        "subscriptions_pairs": sum(1 for _, s in minimal_pairs if s == "Open"),
        "open_lane_ids_fn": len(lane_feed.open_lane_ids(feed)),
        "status_words_filter": list(status_map.values()).count("Open"),
    }


def _base_lane(**extra: Any) -> dict[str, Any]:
    lane: dict[str, Any] = {
        "id": "kimi:plan",
        "kind": "kimi",
        "status": "ok",
        "sampledAt": "2026-12-27T03:16:53Z",
        "meters": [
            {"limitId": "month", "usedPercent": 40, "resetsAt": 1801008000, "windowMins": 43200}
        ],
    }
    lane.update(extra)
    return lane


def _report_with(*rows: dict[str, Any], generated_at: str = "2026-12-27T03:16:54Z", interval=900):
    return {
        "schema": 1,
        "generatedAt": generated_at,
        "intervalSeconds": interval,
        "lanes": list(rows),
    }


def _lane_by_id(feed: dict[str, Any], lane_id: str) -> dict[str, Any]:
    return next(row for row in feed["lanes"] if row["id"] == lane_id)


# ---------------------------------------------------------------------------
# Item 4: real snapshot proof
# ---------------------------------------------------------------------------


def test_real_snapshot_one_status_per_lane_and_no_private_leaks():
    report, admission, health, now = _load_snapshot()
    report_copy, admission_copy = copy.deepcopy(report), copy.deepcopy(admission)
    feed = lane_feed.build_lane_feed(report, now=now, admission=admission, health=health)

    assert report == report_copy and admission == admission_copy  # pure inputs

    ids = [row["id"] for row in feed["lanes"]]
    assert len(ids) == len(set(ids)), "every lane appears at most once"
    assert ids == [
        "anthropic:proxy",
        "codex:a",
        "codex:c",
        "copilot:personal",
        "deepseek:plan",
        "kimi:plan",
        "minimax:plan",
        "zai:plan",
    ]
    assert lane_feed.lane_status_map(feed) == EXPECTED_SNAPSHOT_STATUS

    for row in feed["lanes"]:
        assert row["status"] in lane_feed.STATUS_WORDS and isinstance(row["status"], str)
        assert row["status_shape"] == lane_feed.STATUS_SHAPES[row["status"]]
        assert row["kind"] in {"subscription", "credits", "prepaid", "unmetered"}
        assert isinstance(row["name"], str) and row["name"]
        assert isinstance(row["provider"], str) and row["provider"]
        assert isinstance(row["reason"], str) and row["reason"]
        assert row["limits"], f"{row['id']} must carry at least one explicit limit"
        for lim in row["limits"]:
            for key in (
                "id",
                "unit",
                "used",
                "total",
                "window",
                "reset",
                "rate",
                "forecast_end",
                "observed_at",
                "source",
            ):
                assert key in lim
            assert lim["unit"] in {"percent", "credits", "requests", "money", "boolean"}
            assert lim["reset"]["kind"] in {"exact", "date only", "none"}
            if lim["reset"]["kind"] in ("date only", "none"):
                assert "at" not in lim["reset"]  # date-only never becomes a midnight countdown

    copilot = _lane_by_id(feed, "copilot:personal")
    premium = next(m for m in copilot["limits"] if m["id"] == "premium_interactions")
    assert premium["reset"] == {"kind": "date only", "date": "2027-01-01"}
    assert premium["used_percent"] == pytest.approx(0.1)  # 99.9 remaining -> 0.1 used, exact

    blob = json.dumps(feed, ensure_ascii=False)
    for forbidden in ("@", "gmail", "/home/", "/nix/store/", "sha256"):
        assert forbidden not in blob.lower()


def test_real_snapshot_same_open_count_for_every_reader():
    report, admission, health, now = _load_snapshot()
    feed = lane_feed.build_lane_feed(report, now=now, admission=admission, health=health)

    counts = _reader_open_counts(feed)
    assert set(counts.values()) == {3}
    assert set(lane_feed.open_lane_ids(feed)) == {"codex:a", "copilot:personal", "kimi:plan"}
    assert feed["summary"] == {"Open": 3, "Low": 1, "Closed": 3, "Unknown": 1, "total": 8}

    snap = _snapshot_dir()
    now_json_path = snap.parent.parent / "boards" / "now.json" if snap else None
    if now_json_path and now_json_path.is_file():
        now_json = json.loads(now_json_path.read_text(encoding="utf-8"))
        expected = {row["id"]: row["status"] for row in now_json["states"]["normal"]["lanes"]}
        assert lane_feed.lane_status_map(feed) == expected

    later = lane_feed.evaluate_feed(feed, now=now + 120)
    assert set(_reader_open_counts(later).values()) == {3}


def test_real_snapshot_old_reading_is_unknown_never_open():
    report, admission, health, now = _load_snapshot()
    feed = lane_feed.build_lane_feed(report, now=now, admission=admission, health=health)
    max_age = feed["max_age_seconds"]
    assert max_age == 1800  # 2 * 900 from lanes.py _STALE_INTERVALS

    # (a) Everything stale by age -> every lane Unknown in every reader projection.
    feed_gen = lane_feed._ts(report["generatedAt"])
    stale_all = lane_feed.evaluate_feed(feed, now=feed_gen + max_age + 1802)
    assert all(s == "Unknown" for s in lane_feed.lane_status_map(stale_all).values())
    assert set(_reader_open_counts(stale_all).values()) == {0}

    # (b) Feed clock stale while gateway Claude fresh: the 7 feed lanes all Unknown.
    adm_fresh = copy.deepcopy(admission)
    now_feed_stale = feed_gen + max_age + 1
    for acc in adm_fresh["weekly_pacing"]["accounts"]:
        acc["observed_at"] = _iso(now_feed_stale - 5)
        acc["stale"] = False
    feed_only_stale = lane_feed.build_lane_feed(
        report, now=now_feed_stale, admission=adm_fresh, health=health
    )
    for lid, status in lane_feed.lane_status_map(feed_only_stale).items():
        if lid != "anthropic:proxy":
            assert status == "Unknown"
    assert feed_only_stale["summary"]["Unknown"] == 7

    # (c) Strict > boundary on a single lane whose clock equals the report clock.
    iso_t = "2026-12-27T03:16:54Z"
    t0 = lane_feed._ts(iso_t)
    boundary = lane_feed.build_lane_feed(
        _report_with(_base_lane(sampledAt=iso_t), generated_at=iso_t),
        now=t0 + max_age,
        admission=adm_fresh,
        health=health,
    )
    assert lane_feed.lane_status_map(boundary)["kimi:plan"] == "Open"
    over = lane_feed.evaluate_feed(boundary, now=t0 + max_age + 0.001)
    assert lane_feed.lane_status_map(over)["kimi:plan"] == "Unknown"

    # (d) One lane's own sample older than the limit while report clock is fresh.
    stale_row = _base_lane(sampledAt="2026-12-27T02:00:00Z")
    single_stale = lane_feed.build_lane_feed(
        _report_with(stale_row), now=now, admission=admission, health=health
    )
    assert lane_feed.lane_status_map(single_stale)["kimi:plan"] == "Unknown"
    klim = _lane_by_id(single_stale, "kimi:plan")["limits"][0]
    assert klim["used"] == 40  # last-known value kept
    assert klim["forecast_end"]["at"] is None and klim["pace_ratio"] is None


# ---------------------------------------------------------------------------
# Status rule — branches and precedence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw_status", sorted(lane_feed.REFUSING_STATUSES))
def test_refusing_statuses_map_to_closed_even_with_low_meter(raw_status):
    row = _base_lane(status=raw_status, reason=f"upstream said {raw_status}")
    feed = lane_feed.build_lane_feed(_report_with(row), now=lane_feed._ts("2026-12-27T03:16:54Z"))
    assert lane_feed.lane_status_map(feed)["kimi:plan"] == "Closed"


def test_refused_beats_unlimited_and_never_uses_broken_or_walled():
    row = {
        "id": "deepseek:plan",
        "kind": "deepseek",
        "status": "refused",
        "reason": "insufficient balance",
        "quotas": {"chat": {"unlimited": True, "percentRemaining": 100}},
    }
    feed = lane_feed.build_lane_feed(_report_with(row), now=lane_feed._ts("2026-12-27T03:16:54Z"))
    lane = _lane_by_id(feed, "deepseek:plan")
    assert lane["status"] == "Closed"
    assert lane["kind"] == "prepaid"


def test_full_meter_closes_ok_lane_unless_unlimited_or_stale():
    now = lane_feed._ts("2026-12-27T03:16:54Z")
    meter = {"limitId": "7d", "usedPercent": 100, "resetsAt": now + 3600, "windowMins": 10080}
    feed = lane_feed.build_lane_feed(_report_with(_base_lane(meters=[meter])), now=now)
    lane = _lane_by_id(feed, "kimi:plan")
    assert lane["status"] == "Closed"
    assert "100%" in lane["reason"] and "reset" in lane["reason"]

    copilot = {
        "id": "copilot:personal",
        "kind": "copilot",
        "status": "ok",
        "quotaResetDate": "2027-01-01",
        "quotas": {
            "premium_interactions": {"percentRemaining": 0, "entitlement": 200},
            "chat": {"unlimited": True, "percentRemaining": 100},
        },
    }
    clane = _lane_by_id(
        lane_feed.build_lane_feed(_report_with(copilot), now=now), "copilot:personal"
    )
    assert clane["status"] == "Open"
    assert [m["id"] for m in clane["limits"]] == ["premium_interactions", "chat"]
    assert clane["limits"][0]["used"] == 100

    # Stale 100% is Unknown (could already have reset), never Closed and never Open.
    stale_full = lane_feed.evaluate_feed(feed, now=now + 1801)
    assert _lane_by_id(stale_full, "kimi:plan")["status"] == "Unknown"


def test_low_threshold_boundaries():
    now = lane_feed._ts("2026-12-27T03:16:54Z")

    for pct, expected in (
        (0, "Open"),
        (89.9, "Open"),
        (90.0, "Low"),
        (99.9, "Low"),
        (100.0, "Closed"),
    ):
        row = _base_lane(
            id="zai:plan",
            kind="zai",
            meters=[
                {"limitId": "5h", "usedPercent": pct, "resetsAt": now + 3600, "windowMins": 300}
            ],
        )
        feed = lane_feed.build_lane_feed(_report_with(row), now=now)
        assert lane_feed.lane_status_map(feed)["zai:plan"] == expected, pct
    assert lane_feed.LOW_USED_PERCENT == 90.0


def test_claude_law_ahead_low_and_gateway_clock_staleness():
    obs = 1_800_000_000.0
    now = obs + 60.0
    acc = {
        "label": "private-label-do-not-print",
        "util_7d": 0.5,  # 50% used, below 90% Low percent threshold
        "reset_7d": obs + 7 * 86400 - 3600,  # 1 h already elapsed so pace_ratio is defined
        "burn_per_h": 0.02,  # far above sustainable remaining cap (~0.12 pp/h)
        "wait_s": 1800.0,
        "law": "remaining",
        "observed_at": obs,
        "stale": False,
    }
    adm = {"weekly_pacing": {"mode": "off", "accounts": [acc]}}
    report = _report_with(generated_at="2027-01-15T08:00:00Z")
    feed = lane_feed.build_lane_feed(
        report, now=now, admission=adm, health={"upstream_egress_ok": True}
    )
    claude = _lane_by_id(feed, "anthropic:proxy")
    assert claude["status"] == "Low" and "burn ahead" in claude["reason"]
    assert "private-label-do-not-print" not in json.dumps(feed)
    lim7 = next(m for m in claude["limits"] if m["id"] == "7d")
    assert lim7["unit"] == "percent" and lim7["used"] == 50
    assert lim7["rate"]["per_hour"] == 2.0 and lim7["rate"]["lookback_seconds"] == 1800.0
    assert lim7["rate"]["basis"] == "gateway-burn"
    assert lim7["forecast_end"]["at"] is not None and lim7["forecast_end"]["before_reset"] is True
    assert lim7["pace_ratio"] is not None

    # Optional 5h field on admission becomes a real window limit when present.
    adm5 = copy.deepcopy(adm)
    adm5["weekly_pacing"]["accounts"][0]["util_5h"] = 0.25
    adm5["weekly_pacing"]["accounts"][0]["reset_5h"] = obs + 3600
    f5 = lane_feed.build_lane_feed(report, now=now, admission=adm5, health={})
    lim5 = next(m for m in _lane_by_id(f5, "anthropic:proxy")["limits"] if m["id"] == "5h")
    assert lim5["kind"] == "window" and lim5["used"] == 25

    # Gateway down: Claude Unknown, never Open.
    down = lane_feed.build_lane_feed(report, now=now, admission=adm, health=None)
    assert lane_feed.lane_status_map(down)["anthropic:proxy"] == "Unknown"

    # Gateway quota older than ENDPOINT_STALE_MAX_S or flagged stale -> Unknown.
    for mutate in ("old", "flag"):
        bad = copy.deepcopy(adm)
        row = bad["weekly_pacing"]["accounts"][0]
        if mutate == "old":
            row["observed_at"] = now - 1801
        else:
            row["stale"] = True
        fbad = lane_feed.build_lane_feed(report, now=now, admission=bad, health={})
        assert lane_feed.lane_status_map(fbad)["anthropic:proxy"] == "Unknown"

    # No account row in admission -> Claude Unknown, never Open.
    fempty = lane_feed.build_lane_feed(
        report, now=now, admission={"weekly_pacing": {"accounts": []}}, health={}
    )
    assert lane_feed.lane_status_map(fempty)["anthropic:proxy"] == "Unknown"


def test_claude_passed_reset_since_observation_is_unknown_not_open():
    """Admission drops reset_7d once it passes, but keeps publishing pre-reset util_7d.

    When the 7d reset elapsed AFTER the sample was taken (obs < reset <= now),
    the cached 50% reading describes a closed cycle. Dropping reset_7d before
    evaluation erased that evidence and reported Open on a stale reading.
    """
    obs = 1_800_000_000.0
    now = obs + 60.0
    reset = obs + 30.0  # obs < reset < now
    base = {
        "label": "acct-a",
        "util_7d": 0.50,
        "reset_7d": reset,
        "observed_at": _iso(obs),
        "burn_per_h": 0.0,
        "stale": False,
    }
    report = _report_with(generated_at=_iso(now))

    for extra in ({}, {"util_5h": 0.25, "reset_5h": now + 3600}):
        acc = {**base, **extra}
        adm = {"weekly_pacing": {"mode": "observe", "accounts": [acc]}}
        feed = lane_feed.build_lane_feed(
            report, now=now, admission=adm, health={"upstream_egress_ok": True}
        )
        lane = _lane_by_id(feed, "anthropic:proxy")
        lim7 = next(m for m in lane["limits"] if m["id"] == "7d")
        assert lim7["reset"]["kind"] == "exact"
        assert lim7["reset"]["at"] == reset
        assert lim7["reset"]["passed"] is True
        assert lane["status"] == "Unknown", (extra, lane)
        assert "reset" in lane["reason"]

    # A live 7d reset alongside an unexpired 5h reset still reads as fresh.
    live = {
        **base,
        "reset_7d": now + 86400,
        "util_5h": 0.25,
        "reset_5h": now + 3600,
    }
    adm_live = {"weekly_pacing": {"mode": "observe", "accounts": [live]}}
    fresh = lane_feed.build_lane_feed(
        report, now=now, admission=adm_live, health={"upstream_egress_ok": True}
    )
    assert _lane_by_id(fresh, "anthropic:proxy")["status"] == "Open"


# ---------------------------------------------------------------------------
# Rate, look-back, forecast, pace
# ---------------------------------------------------------------------------


def test_sample_rate_lookback_zero_vs_unmeasured_and_reset_filtering():
    obs = 1_000_000.0
    r_short = lane_feed.sample_rate([(obs - 300, 10.0), (obs, 11.0)], observed_at=obs)
    assert r_short["per_hour"] is None and r_short["lookback_seconds"] is None

    pts = [(obs - 1200, 10.0, 5000), (obs - 600, 12.0, 5000), (obs, 14.0, 5000)]
    r = lane_feed.sample_rate(pts, observed_at=obs)
    assert r["per_hour"] == 12.0 and r["lookback_seconds"] == 1200 and r["basis"] == "observed"

    flat = lane_feed.sample_rate([(obs - 1200, 10.0), (obs, 10.0)], observed_at=obs)
    assert flat["per_hour"] == 0.0 and flat["lookback_seconds"] == 1200  # real zero, not None

    with_reset = [
        (obs - 3600, 80.0, 1111),
        (obs - 2000, 85.0, 1111),
        (obs - 1500, 5.0, 2222),
        (obs - 750, 10.0, 2222),
        (obs, 15.0, 2222),
        (obs + 60, 90.0, 2222),  # after observed_at -> ignored
    ]
    rr = lane_feed.sample_rate(with_reset, observed_at=obs)
    assert rr["per_hour"] == 24.0 and rr["lookback_seconds"] == 1500

    # Malformed rows and non-monotonic timestamps are dropped safely.
    messy = [("bad", 1), None, (obs - 900, 10.0), (obs - 900, 99.0), (obs - 300, 12.0), (obs, 16.0)]
    rm = lane_feed.sample_rate(messy, observed_at=obs)
    assert rm["lookback_seconds"] == 900 and rm["per_hour"] == pytest.approx(24.0)
    assert lane_feed.sample_rate([("x", 1)], observed_at=obs)["per_hour"] is None


def test_forecast_anchored_at_observed_at_and_past_runout_unknown():
    now = lane_feed._ts("2026-12-27T03:16:54Z")
    obs = now - 600
    reset_at = now + 3600 * 10
    row = _base_lane(
        sampledAt=_iso(obs),
        meters=[{"limitId": "5h", "usedPercent": 20, "resetsAt": reset_at, "windowMins": 600}],
    )
    samples = {"kimi:plan:5h": [(obs - 1800, 10.0, reset_at), (obs, 20.0, reset_at)]}
    lane = _lane_by_id(
        lane_feed.build_lane_feed(_report_with(row), now=now, samples=samples), "kimi:plan"
    )
    lim = lane["limits"][0]
    assert lim["rate"]["per_hour"] == 20.0 and lim["rate"]["lookback_seconds"] == 1800
    assert lim["forecast_end"]["at"] == round(obs + 80 / 20.0 * 3600.0, 3)  # anchored at obs
    assert lim["forecast_end"]["before_reset"] is True and lane["status"] == "Low"

    # Gentle burn lasting past reset -> before_reset False -> Open.
    slow = {"kimi:plan:5h": [(obs - 1800, 19.5, reset_at), (obs, 20.0, reset_at)]}
    lslow = _lane_by_id(
        lane_feed.build_lane_feed(_report_with(row), now=now, samples=slow), "kimi:plan"
    )
    assert lslow["limits"][0]["forecast_end"]["before_reset"] is False
    assert lslow["status"] == "Open"

    # Flat measured rate -> real 0.0/h and no forecast -> Open (not Low).
    flat = {"kimi:plan:5h": [(obs - 1800, 20.0, reset_at), (obs, 20.0, reset_at)]}
    lflat = _lane_by_id(
        lane_feed.build_lane_feed(_report_with(row), now=now, samples=flat), "kimi:plan"
    )
    assert lflat["limits"][0]["rate"]["per_hour"] == 0.0
    assert lflat["limits"][0]["forecast_end"]["at"] is None and lflat["status"] == "Open"

    # Projected run-out already before `now` while observation is fresh -> Unknown.
    obs2 = now - 1200
    late_row = _base_lane(
        sampledAt=_iso(obs2),
        meters=[{"limitId": "5h", "usedPercent": 99, "resetsAt": reset_at, "windowMins": 300}],
    )
    samples_past = {"kimi:plan:5h": [(obs2 - 1200, 0.0, reset_at), (obs2, 99.0, reset_at)]}
    lpast = _lane_by_id(
        lane_feed.build_lane_feed(_report_with(late_row), now=now, samples=samples_past),
        "kimi:plan",
    )
    assert lpast["status"] == "Unknown" and lpast["status"] != "Open"
    assert lpast["limits"][0]["forecast_end"]["at"] is None

    # Samples passed with no observation clock -> rate None, forecast None.
    no_clock_row = _base_lane(sampledAt=None)
    no_clock_row["sampledAt"] = None
    rep_nc = _report_with(no_clock_row, generated_at="invalid")
    fnc = lane_feed.build_lane_feed(rep_nc, now=now, samples={"kimi:plan:month": [(1, 1), (2, 2)]})
    assert _lane_by_id(fnc, "kimi:plan")["limits"][0]["rate"]["per_hour"] is None


# ---------------------------------------------------------------------------
# Reset semantics, clocks, expiry, units, multi-window, ordering, masking
# ---------------------------------------------------------------------------


def test_reset_kinds_and_passed_reset_since_observation_is_unknown():
    now = lane_feed._ts("2026-12-27T03:16:54Z")
    obs_before_reset = now - 2000
    reset_passed = obs_before_reset + 1000  # obs < reset < now
    assert obs_before_reset < reset_passed < now
    row = _base_lane(
        sampledAt=_iso(obs_before_reset),
        meters=[{"limitId": "5h", "usedPercent": 100, "resetsAt": reset_passed, "windowMins": 300}],
    )
    lane = _lane_by_id(lane_feed.build_lane_feed(_report_with(row), now=now), "kimi:plan")
    assert lane["status"] == "Unknown"
    assert (
        lane["limits"][0]["reset"]["kind"] == "exact"
        and lane["limits"][0]["reset"]["passed"] is True
    )

    row_null = _base_lane(meters=[{"limitId": "5h", "usedPercent": 10, "resetsAt": None}])
    lnone = _lane_by_id(lane_feed.build_lane_feed(_report_with(row_null), now=now), "kimi:plan")
    assert lnone["limits"][0]["reset"] == {"kind": "none"}
    assert lnone["status"] == "Open"

    # Naive timestamps without timezone are untrusted -> Unknown.
    naive = _report_with(row, generated_at="2026-12-27T03:16:54")
    naive["lanes"][0]["sampledAt"] = "2026-12-27T03:16:54"
    f_naive = lane_feed.build_lane_feed(naive, now=now)
    assert f_naive["max_age_seconds"] is None
    assert lane_feed.lane_status_map(f_naive)["kimi:plan"] == "Unknown"

    # Invalid date-only reset strings -> kind none, never crash.
    bad_q = {
        "id": "copilot:personal",
        "kind": "copilot",
        "status": "ok",
        "quotaResetDate": "2027-02-30",
        "quotas": {"chat": {"percentRemaining": 80}},
    }
    lq = _lane_by_id(lane_feed.build_lane_feed(_report_with(bad_q), now=now), "copilot:personal")
    assert lq["limits"][0]["reset"] == {"kind": "none"}


@pytest.mark.parametrize(
    ("obs_offset", "limit_clock"),
    [(-5, "limit"), (-60, "limit"), (None, None)],
)
def test_reset_already_in_past_at_observation_is_unknown_never_open(obs_offset, limit_clock):
    now = lane_feed._ts("2026-12-27T03:16:54Z")
    lane_obs = now - 10 if obs_offset is None else now + obs_offset
    row = _base_lane(
        sampledAt=_iso(lane_obs),
        meters=[{"limitId": "5h", "usedPercent": 40, "resetsAt": now - 30, "windowMins": 300}],
    )
    feed = lane_feed.build_lane_feed(_report_with(row), now=now)
    lane = _lane_by_id(feed, "kimi:plan")
    if limit_clock is None:
        lane["observed_at"] = None
        lane["limits"][0]["observed_at"] = None
        feed = lane_feed.evaluate_feed(feed, now=now)
    lane = _lane_by_id(feed, "kimi:plan")
    lim = lane["limits"][0]
    if obs_offset == -5:
        assert lane["status"] == "Open"
        assert "kimi:plan" in lane_feed.open_lane_ids(feed)
        assert lim["reset"].get("passed") is not True
    else:
        assert lane["status"] == "Unknown"
        assert "kimi:plan" not in lane_feed.open_lane_ids(feed)
        assert lim["reset"]["passed"] is True
        assert lim["forecast_end"]["at"] is None


def test_expires_at_ttl_missing_interval_and_missing_report_fail_closed():
    now = lane_feed._ts("2026-12-27T03:16:54Z")
    expired = _base_lane(expires_at="2026-12-27T03:16:54Z")
    assert (
        lane_feed.lane_status_map(lane_feed.build_lane_feed(_report_with(expired), now=now + 1))[
            "kimi:plan"
        ]
        == "Unknown"
    )

    f_bad = lane_feed.build_lane_feed(_report_with(_base_lane(), interval=None), now=now)
    assert f_bad["max_age_seconds"] is None
    assert lane_feed.lane_status_map(f_bad)["kimi:plan"] == "Unknown"
    assert lane_feed.lane_status_map(f_bad)["anthropic:proxy"] == "Unknown"

    empty = lane_feed.build_lane_feed(None, now=now)
    assert empty["lanes"] == [] and empty["summary"]["total"] == 0 and empty["error"]
    assert lane_feed.build_lane_feed({"lanes": "not-a-list"}, now=now)["error"]
    assert (
        lane_feed.evaluate_feed({"lanes": None, "max_age_seconds": 1800}, now=now)["summary"][
            "total"
        ]
        == 0
    )


@pytest.mark.parametrize(
    ("balance", "status", "reason"),
    [
        (0, "Closed", "prepaid balance is zero or below"),
        (-1, "Closed", "prepaid balance is zero or below"),
        (1, "Open", "balance USD 1.00; usage share not metered"),
    ],
)
def test_deepinfra_balance_reason_is_factual(balance, status, reason):
    row = {
        "id": "deepinfra:plan",
        "kind": "deepinfra",
        "status": "ok",
        "balance": {"total": balance},
    }
    report = _report_with(row)
    feed = lane_feed.build_lane_feed(report, now=lane_feed._ts(report["generatedAt"]))
    lane = _lane_by_id(feed, "deepinfra:plan")
    assert (lane["status"], lane["reason"]) == (status, reason)


def test_units_kinds_money_balance_and_unmetered():
    now = lane_feed._ts("2026-12-27T03:16:54Z")
    zai = {
        "id": "zai:plan",
        "kind": "zai",
        "status": "ok",
        "meters": [
            {
                "limitId": "7d",
                "usedPercent": 50,
                "resetsAt": now + 50000,
                "windowMins": 10080,
                "allowance": 140000,
                "current": 70000,
            },
            {
                "limitId": "5h",
                "usedPercent": 0,
                "resetsAt": None,
                "windowMins": 300,
                "allowance": 28000,
                "current": 0,
            },
        ],
    }
    rich = {
        "id": "deepseek:plan",
        "kind": "deepseek",
        "status": "ok",
        "balance": {"total": "12.50", "currency": "USD"},
    }
    poor = {"id": "deepinfra:plan", "kind": "deepinfra", "status": "ok", "balance": {"total": 0}}
    bad_bal = {
        "id": "groq:bal",
        "kind": "groq",
        "status": "ok",
        "balance": {"total": "not-a-number"},
    }
    cred = {
        "id": "credits:pack",
        "kind": "credits",
        "billing_kind": "credits",
        "status": "ok",
        "meters": [{"limitId": "pack", "usedPercent": 10, "resetsAt": None}],
    }
    unmetered = {"id": "opencode-go:free", "kind": "opencode-go", "status": "ok"}
    unknown_no_meters = {
        "id": "other:thing",
        "kind": "custom",
        "status": "ok",
        "billing_kind": "subscription",
    }

    feed = lane_feed.build_lane_feed(
        _report_with(zai, rich, poor, bad_bal, cred, unmetered, unknown_no_meters), now=now
    )
    by_id = {row["id"]: row for row in feed["lanes"]}
    assert by_id["zai:plan"]["kind"] == "subscription"
    z7 = next(m for m in by_id["zai:plan"]["limits"] if m["id"] == "7d")
    assert z7["unit"] == "credits" and z7["used"] == 70000 and z7["total"] == 140000
    assert z7["used_percent"] == 50

    assert (
        by_id["deepseek:plan"]["kind"] == "prepaid" and by_id["deepseek:plan"]["status"] == "Open"
    )
    assert by_id["deepseek:plan"]["limits"][0]["balance"] == 12.5
    assert by_id["deepinfra:plan"]["status"] == "Closed"
    assert by_id["groq:bal"]["kind"] == "unmetered"
    assert by_id["credits:pack"]["kind"] == "credits"
    assert (
        by_id["opencode-go:free"]["kind"] == "unmetered"
        and by_id["opencode-go:free"]["status"] == "Open"
    )
    assert (
        by_id["other:thing"]["kind"] == "subscription"
        and by_id["other:thing"]["status"] == "Unknown"
    )

    # Credit meter with allowance but missing numeric `current` falls back to honest percent.
    z_partial = {**zai, "meters": [{"limitId": "7d", "usedPercent": 44, "allowance": 100}]}
    zp = _lane_by_id(lane_feed.build_lane_feed(_report_with(z_partial), now=now), "zai:plan")[
        "limits"
    ][0]
    assert zp["unit"] == "percent" and zp["used"] == 44

    assert lane_feed._lim("x", "X", unit="boolean", total=1)["unit"] == "boolean"
    assert lane_feed._lim("x", "X", unit="requests")["unit"] == "requests"
    assert lane_feed._lim("x", "X", unit="bogus")["unit"] == "percent"
    assert lane_feed._lane_sort_key("codex:a")[0] == 0 and lane_feed._lane_sort_key("zzz")[0] == 1


def test_multi_window_codex_secondary_not_hidden_and_duplicates_removed():
    now = lane_feed._ts("2026-12-27T03:16:54Z")
    codex = {
        "id": "codex:b",
        "kind": "codex",
        "status": "ok",
        "sampledAt": "2026-12-27T03:16:40Z",
        "meters": [
            {
                "limitId": "codex",
                "usedPercent": 50,
                "resetsAt": now + 600000,
                "windowMins": 10080,
                "planType": "pro",
                "windows": {
                    "primary": {"usedPercent": 20, "resetsAt": now + 9000, "windowMins": 300},
                    "secondary": {"usedPercent": 50, "resetsAt": now + 600000, "windowMins": 10080},
                    "broken": "not-a-dict",
                    "nullpct": {"usedPercent": None},
                },
            },
            "not-a-dict-meter",
        ],
    }
    dup = {**codex, "status": "refused"}
    feed = lane_feed.build_lane_feed(_report_with(codex, dup), now=now)
    rows = [row for row in feed["lanes"] if row["id"] == "codex:b"]
    assert len(rows) == 1
    lane = rows[0]
    assert lane["name"] == "GPT · b" and lane["plan"] == "pro"
    assert {m["id"] for m in lane["limits"]} == {"codex", "codex:primary"}
    assert lane["status"] == "Open"


def test_lane_fixed_order_names_and_no_unknown_rows_dropped():
    now = lane_feed._ts("2026-12-27T03:16:54Z")
    rows = [
        _base_lane(id="zai:plan", kind="zai", status="unknown", meters=[]),
        _base_lane(id="aardvark:extra", kind="custom", status="ok"),
        _base_lane(id="codex:a", kind="codex", status="ok"),
        _base_lane(id="mimo:desktop-subscription", kind="mimo", status="ok"),
        _base_lane(id="mimo:team-owner", kind="mimo", status="ok"),
        _base_lane(id="mimo:team-b", kind="mimo", status="ok"),
        _base_lane(id="mimo:team-a", kind="mimo", status="ok"),
        _base_lane(id="mimo:plan", kind="mimo", status="ok"),
        _base_lane(id="anthropic:secondary", kind="anthropic", status="unknown"),
    ]
    feed = lane_feed.build_lane_feed(_report_with(*rows), now=now)
    ids = [row["id"] for row in feed["lanes"]]
    assert ids[0] == "anthropic:proxy"
    assert ids.index("codex:a") < ids.index("zai:plan") < ids.index("aardvark:extra")
    assert lane_feed.lane_status_map(feed)["zai:plan"] == "Unknown"
    by_id = {row["id"]: row for row in feed["lanes"]}
    assert by_id["anthropic:secondary"]["name"] == "Claude · secondary"
    assert by_id["mimo:desktop-subscription"]["name"] == "MiMo Desktop"
    assert by_id["mimo:team-owner"]["name"] == "MiMo Team"
    assert by_id["mimo:team-b"]["name"] == "MiMo Team B"
    assert by_id["mimo:team-a"]["name"] == "MiMo Team A"
    assert by_id["mimo:plan"]["name"] == "MiMo"
    assert lane_feed._report_name("copilot", "copilot:work") == "Copilot · work"


def test_remaining_edge_branches_covered():
    now = lane_feed._ts("2026-12-27T03:16:54Z")
    assert lane_feed._num(10**400) is None
    assert lane_feed._rate(None, None, None, "x")["per_hour"] is None
    assert lane_feed._copilot_limits({"quotas": {"x": "bad"}}, lane_obs=None, index=0) == []
    assert lane_feed._balance_limit({"balance": {"total": True}}, lane_obs=None) is None

    stale_src = _base_lane(status="stale")
    feed = lane_feed.build_lane_feed(_report_with(stale_src), now=now)
    assert lane_feed.lane_status_map(feed)["kimi:plan"] == "Unknown"

    only_unlim = {
        "id": "copilot:personal",
        "kind": "copilot",
        "status": "ok",
        "quotas": {"chat": {"unlimited": True, "percentRemaining": 100}},
    }
    f_un = lane_feed.build_lane_feed(_report_with(only_unlim), now=now)
    assert lane_feed.lane_status_map(f_un)["copilot:personal"] == "Open"

    full_no_reset = _base_lane(
        meters=[{"limitId": "7d", "usedPercent": 100, "resetsAt": None, "windowMins": 10080}]
    )
    f_fr = lane_feed.build_lane_feed(_report_with(full_no_reset), now=now)
    assert lane_feed.lane_status_map(f_fr)["kimi:plan"] == "Closed"

    zero_interval = _report_with(_base_lane(), interval=0)
    f_zi = lane_feed.build_lane_feed(zero_interval, now=now)
    assert f_zi["interval_seconds"] is None and f_zi["max_age_seconds"] is None

    f_nondict = lane_feed.build_lane_feed({**_report_with(), "lanes": [None, "x", 3]}, now=now)
    assert [row["id"] for row in f_nondict["lanes"]] == ["anthropic:proxy"]


def test_safe_names_mask_email_paths_hashes_and_never_use_raw_label():
    now = lane_feed._ts("2026-12-27T03:16:54Z")
    raw = _base_lane(
        id="kimi:plan",
        status="refused",
        reason=(
            "user alice@example.com token sk-abcdef123456 path /home/alice/x "
            "store /nix/store/aaaaaaaaaaaaaaa-foo hash 666a53af\nnext line"
        ),
    )
    adm = {
        "weekly_pacing": {
            "accounts": [
                {
                    "label": "gmail",
                    "util_7d": 0.2,
                    "reset_7d": now + 3600,
                    "observed_at": now - 5,
                    "burn_per_h": 0.001,
                    "wait_s": 1800,
                    "stale": False,
                }
            ]
        }
    }
    feed = lane_feed.build_lane_feed(
        _report_with(raw), now=now, admission=adm, health={"upstream_egress_ok": True}
    )
    blob = json.dumps(feed, ensure_ascii=False)
    for secret in ("@", "alice", "sk-abcdef", "/home/", "666a53af", "gmail"):
        assert secret not in blob, secret
    assert lane_feed._safe_id("weird id!@#:x", "fallback") == "weirdid:x"
    assert lane_feed._safe_id("", "fallback") == "fallback"
    assert lane_feed._safe_text(123) == "123"
    assert lane_feed._ts("not-a-date") is None and lane_feed._ts("") is None
    assert lane_feed._ts(True) is None


# ---------------------------------------------------------------------------
# evaluate_feed purity/idempotency, standalone loading, source parity
# ---------------------------------------------------------------------------


def test_evaluate_feed_is_pure_and_idempotent_and_rejects_bad_now():
    report, admission, health, now = _load_snapshot()
    feed = lane_feed.build_lane_feed(report, now=now, admission=admission, health=health)
    snapshot = copy.deepcopy(feed)
    once = lane_feed.evaluate_feed(feed, now=now + 30)
    twice = lane_feed.evaluate_feed(once, now=now + 30)
    assert once == twice, "evaluate_feed must be idempotent at the same clock"
    assert feed == snapshot, "evaluate_feed must not mutate its input"
    later1 = lane_feed.evaluate_feed(feed, now=now + 4000)
    later2 = lane_feed.evaluate_feed(later1, now=now + 4000)
    assert later1 == later2, "repeated stale evaluation must not grow nested reason text"
    assert all(
        row["status"] == "Unknown"
        for row in lane_feed.evaluate_feed(feed, now=float("nan"))["lanes"]
    )


def test_module_loads_standalone_by_file_path_without_package():
    name = "lane_feed_isolated_copy_test"
    spec = importlib.util.spec_from_file_location(name, MODULE_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    assert name not in sys.modules  # exec_module with non-package name: no package context
    spec.loader.exec_module(mod)
    assert mod.__package__ in (None, "")
    feed = mod.build_lane_feed(
        {"schema": 1, "generatedAt": "2026-12-27T03:16:54Z", "intervalSeconds": 900, "lanes": []},
        now=1_798_342_094.28919,
    )
    assert feed["schema"] == lane_feed.SCHEMA == mod.SCHEMA
    assert feed["summary"]["total"] == 1  # anthropic:proxy present as Unknown without gateway data


def test_constants_and_formulas_match_existing_sources():
    assert lane_feed.STALE_INTERVALS == lanes._STALE_INTERVALS
    assert lane_feed.QUOTA_MAX_AGE_S == accounts.ENDPOINT_STALE_MAX_S
    assert lane_feed.REFUSING_STATUSES == presentation._REFUSING_STATUSES
    assert lane_feed.RATE_WINDOW_S == overview.RATE_WINDOW_S
    assert lane_feed.RATE_MIN_SPAN_S == overview.RATE_MIN_SPAN_S
    assert lane_feed.DEFAULT_RATE_WINDOW_S == usage_allocator.DEFAULT_RATE_WINDOW_S
    assert lane_feed.RATE_MARGIN == usage_allocator.DEFAULT_RATE_MARGIN
    for key, fam in lanes._FAMILY.items():
        assert lane_feed._FAMILIES[key] == fam
    for key, (_, name) in lanes._PROVIDER.items():
        if key != "claude":
            assert lane_feed._PROVIDER_NAMES[key] == name
    assert lane_feed.STATUS_WORDS == ("Open", "Low", "Closed", "Unknown")
    assert lane_feed.STATUS_SHAPES == {
        "Open": "circle",
        "Low": "triangle",
        "Closed": "square",
        "Unknown": "diamond",
    }

    now = 1_800_000_000.0
    util, reset, burn = 0.6, now + 36000.0, 0.02
    cap = usage_allocator.remaining_cap_per_h(util, reset, now)
    assert lane_feed._law_ahead(util, burn, reset, now) == ((burn - round(cap, 6) * 1.1) > 0)
    assert lane_feed._law_ahead(None, burn, reset, now) is False
    assert lane_feed._law_ahead(util, burn, now - 1, now) is False
    assert lane_feed._law_ahead(util, None, reset, now) is False

    cop = {"quotas": {"premium_interactions": {"percentRemaining": 12.5, "unlimited": False}}}
    legacy_m = lanes._copilot_meters(cop)[0]
    our_lim = lane_feed._copilot_limits(cop, lane_obs=now, index=0)[0]
    assert our_lim["used_percent"] == pytest.approx(legacy_m["used_pct"]) == 87.5
    assert lane_feed._balance_limit({"balance": None}, lane_obs=None) is None
