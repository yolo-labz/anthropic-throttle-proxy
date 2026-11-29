"""N02 re-review of N09 THRVIZ-014 stack a (0ee1d188): post-reset caption accuracy. Test-only."""

import json

import pytest
from test_observatory_constraint_boundaries import NOW, _iso, _serve_stats

from anthropic_throttle_proxy import lanes
from anthropic_throttle_proxy.ui.routes import _post_reset_reason


def _lane(meters, sampled, status="ok"):
    return {"status": status, "sample_age_s": NOW - sampled, "meters": meters}


def _meter(label, used, resets_at):
    return {"label": label, "used_pct": used, "resets_at": resets_at}


@pytest.mark.parametrize(
    "lane",
    [
        _lane([_meter("codex", 10, None)], NOW - 600),  # no reset clock at all
        _lane([_meter("codex", 10, NOW + 600)], NOW - 600),  # reset still ahead
        _lane([], NOW - 600),  # no meters
        _lane([_meter("codex", 10, NOW - 60)], NOW - 30),  # a sample after the reset
        _lane([_meter("codex", 10, NOW - 60)], NOW - 60),  # a sample at the reset instant
    ],
    ids=["no-reset-clock", "reset-ahead", "no-meters", "post-reset-sample", "sample-at-reset"],
)
def test_no_caption_without_a_pending_reset(lane):
    assert _post_reset_reason(lane, NOW) == ""


@pytest.mark.parametrize("status", ["ok", "exhausted"])
def test_reset_without_a_sample_states_meter_time_and_unknown_usage(status):
    lane = _lane(
        [_meter("codex", 100 if status == "exhausted" else 10, NOW - 60)], NOW - 600, status
    )
    assert _post_reset_reason(lane, NOW) == (
        "codex reset 15/01/2027 07:59 UTC; usage unknown until a post-reset sample"
    )


def test_route_caption_matches_the_lane_state(tmp_path, monkeypatch):
    rows = [
        ("codex:none", [{"limitId": "codex", "usedPercent": 10}], -60),
        ("codex:sampled", [{"limitId": "codex", "usedPercent": 10, "resetsAt": NOW - 60}], -30),
        ("codex:pending", [{"limitId": "codex", "usedPercent": 10, "resetsAt": NOW - 60}], -600),
    ]
    report = {
        "schema": 1,
        "generatedAt": _iso(NOW - 30),
        "intervalSeconds": 900,
        "lanes": [
            {"id": i, "kind": "codex", "status": "ok", "sampledAt": _iso(NOW + s), "meters": m}
            for i, m, s in rows
        ],
    }
    path = tmp_path / "lanes.json"
    path.write_text(json.dumps(report))
    monkeypatch.setenv("THROTTLE_LANES_FILE", str(path))
    monkeypatch.setattr(lanes, "_cache", None)
    import time as _time

    monkeypatch.setattr(_time, "time", lambda: NOW)
    status, body = _serve_stats()
    assert status == 200

    def row(lane_id):
        at = body.index(f">{lane_id}<")
        return body[body.rfind("<tr", 0, at) : body.index("</tr>", at)]

    assert "post-reset" not in row("codex:none")
    assert "post-reset" not in row("codex:sampled")
    pending = row("codex:pending")
    assert "⏳ codex reset 15/01/2027 07:59 UTC; usage unknown until a post-reset sample" in pending
    assert "the reading shown predates the reset" in pending and "refused" not in pending
    assert 'class="lane-status lane-ok"' in pending


def test_defect_each_pending_meter_is_captioned_with_its_own_reset_time(tmp_path, monkeypatch):
    # Reachable through lanes.view: a 900 s report whose last sample (1700 s ago) is not
    # yet stale (threshold 2 x 900 s), and both windows reset after it at different times.
    # The caption shows only the latest reset and attributes it to both meters.
    meters = [
        {"limitId": "5h", "usedPercent": 30, "resetsAt": NOW - 1500},
        {"limitId": "weekly", "usedPercent": 20, "resetsAt": NOW - 60},
    ]
    lane = {"id": "codex:two", "kind": "codex", "status": "ok", "sampledAt": _iso(NOW - 1700)}
    report = {"schema": 1, "generatedAt": _iso(NOW - 1700), "intervalSeconds": 900}
    path = tmp_path / "lanes.json"
    path.write_text(json.dumps(report | {"lanes": [lane | {"meters": meters}]}))
    monkeypatch.setenv("THROTTLE_LANES_FILE", str(path))
    monkeypatch.setattr(lanes, "_cache", None)
    [row] = lanes.view(NOW)["lanes"]
    assert row["status"] == "ok"  # not stale: the caption path is live for this lane
    reason = _post_reset_reason(row, NOW)
    assert "usage unknown until a post-reset sample" in reason
    assert "15/01/2027 07:35 UTC" in reason, f"5h reset time missing: {reason!r}"
    assert "15/01/2027 07:59 UTC" in reason
