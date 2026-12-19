import json
from copy import deepcopy

import pytest

from anthropic_throttle_proxy.ui.observatory_live_subscriptions import (
    normalize_lane_windows,
    normalize_oauth_windows,
)

NOW = 1_800_000_000
SAMPLED_AT = "2026-12-19T04:47:40.695927+00:00"
SAMPLED_TS = 1_797_655_660.695927
RESETS_AT = 1_797_892_265


def report(*lanes):
    return {
        "schema": 1,
        "generatedAt": "2027-01-15T08:00:00Z",
        "intervalSeconds": 900,
        "lanes": list(lanes),
    }


def test_oauth_fraction_true_zero_reset_and_absence():
    rows = normalize_oauth_windows(
        {
            "A": {
                "fetched": NOW - 30,
                "usage": {"util_5h": 0.125, "reset_5h": NOW + 60, "util_7d": 0},
            },
            "B": {},
        },
        now=NOW,
    )
    short, long, absent, _ = rows
    assert short["scope"] == {"provider": "anthropic", "account": "A", "window": "5h"}
    assert (short["used_percent"], short["reset_at"], short["observed_at"], short["status"]) == (
        "12.5",
        NOW + 60,
        NOW - 30,
        "measured",
    )
    assert short["used"] is short["limit"] is short["remaining"] is None
    assert long["used_percent"] == "0" and long["reset_at"] is None
    assert absent["used_percent"] is absent["reset_at"] is absent["observed_at"] is None
    assert absent["status"] == "unknown"
    assert len({row["key"] for row in rows}) == 4
    assert json.loads(json.dumps(rows, allow_nan=False)) == rows


def test_reported_reset_does_not_turn_missing_utilization_into_a_measurement():
    short, _ = normalize_oauth_windows(
        {"A": {"fetched": NOW - 30, "usage": {"reset_5h": NOW + 600}}}, now=NOW
    )
    assert (short["status"], short["used_percent"], short["reset_at"], short["observed_at"]) == (
        "unknown",
        None,
        NOW + 600,
        NOW - 30,
    )


def test_retained_oauth_numbers_are_not_reset_or_freshened():
    rows = normalize_oauth_windows(
        {
            "A": {"fetched": NOW - 40, "usage": {"util_5h": 0.71, "reset_5h": NOW}},
            "B": {"fetched": NOW - 1801, "usage": {"util_5h": 0.41}},
            "C": {"fetched": NOW - 30, "err": "private note", "usage": {"util_5h": 0.21}},
            "D": {"fetched": NOW, "err": "private note", "usage": None},
        },
        now=NOW,
    )
    assert [(r["used_percent"], r["status"]) for r in rows[::2]] == [
        ("71", "stale"),
        ("41", "stale"),
        ("21", "stale"),
        (None, "error"),
    ]
    assert rows[0]["reset_at"] == NOW and rows[6]["observed_at"] is None
    assert "private note" not in json.dumps(rows)


@pytest.mark.parametrize("bad", [True, -0.01, 1.01, float("inf"), "20%"])
def test_malformed_utilization_cannot_become_zero_or_100(bad):
    short, _ = normalize_oauth_windows({"A": {"fetched": NOW, "usage": {"util_5h": bad}}}, now=NOW)
    assert short["used_percent"] is None and short["status"] == "unknown"


def test_scoped_account_model_uses_native_label_without_inventing_reset():
    rows = normalize_oauth_windows(
        {
            "A": {
                "fetched": NOW,
                "usage": {
                    "sonnet": {"util": 0.2, "reset": NOW + 10},
                    "scoped": {"model": "Source model", "kind": "weekly_scoped", "util": 0.3},
                },
            }
        },
        now=NOW,
    )
    assert [(r["scope"].get("model"), r["used_percent"], r["reset_at"]) for r in rows[2:]] == [
        ("Sonnet", "20", NOW + 10),
        ("Source model", "30", None),
    ]


def test_codex_nested_windows_preserve_role_duration_and_status_clock():
    raw = report(
        {
            "id": "codex:x",
            "kind": "codex",
            "status": "ok",
            "sampledAt": "2027-01-15T07:59:00Z",
            "meters": [
                {
                    "limitId": "codex",
                    "usedPercent": 75,
                    "windowMins": 10080,
                    "windows": {
                        "primary": {"usedPercent": 0.25, "windowMins": 300, "resetsAt": NOW + 60},
                        "secondary": {
                            "usedPercent": 75,
                            "windowMins": 10080,
                            "resetsAt": NOW + 3600,
                        },
                    },
                }
            ],
        }
    )
    original = deepcopy(raw)
    short, long = normalize_lane_windows(raw, now=NOW)
    assert raw == original
    assert short["scope"] == {
        "provider": "codex",
        "family": "openai",
        "lane": "codex:x",
        "meter": "codex",
        "window": "primary:300m",
    }
    assert long["scope"]["window"] == "secondary:10080m"
    assert [row["used_percent"] for row in (short, long)] == ["0.25", "75"]
    assert short["observed_at"] == NOW - 60 and short["reset_at"] == NOW + 60
    assert short["key"] != long["key"] and "account" not in short["scope"]
    assert short["used"] is short["limit"] is short["remaining"] is None


@pytest.mark.parametrize("sampled", [SAMPLED_AT, SAMPLED_AT.replace("+00:00", "Z")])
def test_fresh_codex_lane_accepts_fractional_seconds_and_utc_offsets(sampled):
    raw = {
        "schema": 1,
        "generatedAt": SAMPLED_AT,
        "intervalSeconds": 900,
        "lanes": [
            {
                "id": "codex:a",
                "kind": "codex",
                "status": "exhausted",
                "sampledAt": sampled,
                "meters": [{"limitId": "codex", "usedPercent": 100, "resetsAt": RESETS_AT}],
            }
        ],
    }
    (row,) = normalize_lane_windows(raw, now=SAMPLED_TS + 30)
    assert row["status"] == "measured" and row["reason"] is None
    assert row["used_percent"] == "100"
    assert row["observed_at"] == SAMPLED_TS
    assert row["reset_at"] == RESETS_AT


@pytest.mark.parametrize(
    "bad",
    ["2026-12-19T04:47:40", "2026-12-19T04:47:40.5", "", 1797655660, "not-a-date"],
)
def test_lane_sampled_at_rejects_naive_empty_and_non_string(bad):
    raw = report(
        {
            "id": "codex:a",
            "kind": "codex",
            "status": "ok",
            "sampledAt": bad,
            "meters": [{"limitId": "codex", "usedPercent": 50, "resetsAt": NOW + 600}],
        }
    )
    (row,) = normalize_lane_windows(raw, now=NOW)
    assert row["status"] == "unknown" and row["observed_at"] is None
    assert row["reason"] == "Observation time or sampling cadence is not certified."


def test_fresh_global_clock_does_not_make_a_retained_lane_fresh():
    old = {
        "id": "codex:x",
        "kind": "codex",
        "status": "ok",
        "sampledAt": "2027-01-15T07:00:00Z",
        "meters": [{"limitId": "m", "usedPercent": 27, "windowMins": 300}],
    }
    invalid = {**old, "id": "codex:y", "sampledAt": "2027-01-15T08:01:00Z"}
    missing = {"id": "codex:z", "kind": "codex", "status": "unknown", "meters": []}
    aged, rejected, absent = normalize_lane_windows(report(old, invalid, missing), now=NOW)
    assert (aged["status"], aged["used_percent"], aged["observed_at"]) == (
        "stale",
        "27",
        NOW - 3600,
    )
    assert (rejected["status"], rejected["used_percent"], rejected["observed_at"]) == (
        "unknown",
        None,
        None,
    )
    assert (
        absent["status"] == "unknown"
        and absent["used_percent"] is None
        and "meter" not in absent["scope"]
    )
    assert normalize_lane_windows(None, now=NOW) == []


def test_source_counts_and_zero_not_inferred_from_percent():
    raw = report(
        {
            "id": "zai:plan",
            "kind": "zai",
            "status": "ok",
            "meters": [
                {"limitId": "5h", "allowance": 12000, "current": 0, "remaining": 12000},
                {"limitId": "7d", "usedPercent": 7, "remaining": 93},
            ],
        },
        {"id": "deepseek:paygo", "kind": "deepseek", "balance": {"total": 42}},
    )
    counts, partial = normalize_lane_windows(raw, now=NOW)
    assert counts["unit"] == partial["unit"] == "credits"
    assert (
        counts["used"],
        counts["limit"],
        counts["remaining"],
        counts["used_percent"],
        counts["reset_at"],
    ) == (
        "0",
        "12000",
        "12000",
        "0",
        None,
    )
    assert partial["used"] is partial["limit"] is None and partial["remaining"] == "93"


def test_duplicate_lane_window_identity_fails_closed():
    meter = {"limitId": "m", "usedPercent": 31, "windowMins": 300}
    raw = report(
        {
            "id": "codex:x",
            "kind": "codex",
            "status": "ok",
            "meters": [meter, {**meter, "usedPercent": 44}],
        }
    )
    (row,) = normalize_lane_windows(raw, now=NOW)
    assert row["status"] == "error" and row["used_percent"] is None


def test_free_zero_is_observed_but_never_paid_headroom():
    raw = report(
        {
            "id": "codex:x",
            "kind": "codex",
            "status": "ok",
            "meters": [
                {"limitId": "m", "planType": "free", "usedPercent": 0, "resetsAt": NOW + 900},
            ],
        }
    )
    (row,) = normalize_lane_windows(raw, now=NOW)
    assert (row["used_percent"], row["status"], row["reset_at"]) == ("0", "measured", NOW + 900)
    assert row["eligibility"] == {"paid_routing": "excluded", "basis": "source_free_plan"}
    assert "not paid headroom" in row["reason"]


def test_copilot_null_false_flag_and_date_only_reset():
    raw = report(
        {
            "id": "copilot:personal",
            "kind": "copilot",
            "status": "ok",
            "quotaResetDate": "2027-02-01",
            "quotas": {
                "premium_interactions": {
                    "unlimited": None,
                    "entitlement": 300,
                    "percentRemaining": 93,
                },
                "chat": {"unlimited": True, "entitlement": 0, "percentRemaining": 100},
            },
        }
    )
    premium, chat = normalize_lane_windows(raw, now=NOW)
    assert (premium["limit"], premium["used_percent"], premium["reset_at"]) == ("300", "7", None)
    assert premium["used"] is premium["remaining"] is None
    assert chat["limit"] is chat["used_percent"] is None and chat["status"] == "unknown"


def test_missing_cadence_and_invalid_nested_data_never_use_mirror_or_flat_fallback():
    lane = {
        "id": "codex:x",
        "kind": "codex",
        "status": "ok",
        "meters": [
            {"limitId": "m", "usedPercent": 71, "windows": None},
        ],
    }
    (bad,) = normalize_lane_windows(report(lane), now=NOW)
    assert bad["used_percent"] is None and bad["status"] == "unknown"
    del lane["meters"][0]["windows"]
    raw = report(lane)
    del raw["intervalSeconds"]
    (unknown,) = normalize_lane_windows(raw, now=NOW)
    assert (
        unknown["used_percent"] is unknown["observed_at"] is None and unknown["status"] == "unknown"
    )
