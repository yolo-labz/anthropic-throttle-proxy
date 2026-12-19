from datetime import UTC, datetime

import pytest

from anthropic_throttle_proxy import lanes, usage_summary
from anthropic_throttle_proxy.ui.observatory_live_freshness import (
    live_feed_freshness,
    prompt_cache_freshness,
    subscription_freshness,
    summary_freshness,
)

NOW = 100_000


def summary(written, end):
    generated_at, window_start, window_end = (
        datetime.fromtimestamp(value, UTC) for value in (written, end - 7_200, end)
    )
    return usage_summary.Summary(generated_at, window_start, window_end, 1, 0)


@pytest.mark.parametrize(
    ("age", "status", "level"),
    [
        (3899, "measured", "ok"),
        (3900, "stale", "warn"),
        (86399, "stale", "warn"),
        (86400, "stale", "crit"),
    ],
)
def test_summary_age_uses_the_older_clock(age, status, level):
    result = summary_freshness(summary(NOW, NOW - age), source_key="summary", now=NOW)
    assert (result["status"], result["level"], result["age_s"]) == (status, level, str(age))
    assert result["observed_at"] is None  # coverage clock is not an event watermark
    assert result["policy"] == {
        "basis": "summary_generation_and_window_end",
        "warn_s": "3900",
        "critical_s": "86400",
        "max_clock_skew_s": "60",
    }


def test_explicit_source_targets_and_unpolicied_prompt_cache():
    feed = live_feed_freshness(source_key="gateway-process", observed_at=NOW, now=NOW, max_age_s=30)
    assert feed["policy"]["max_age_s"] == "30"
    summary_result = summary_freshness(summary(NOW, NOW), source_key="usage-summary", now=NOW)
    assert summary_result["policy"]["warn_s"] == "3900"
    assert oauth(0)["policy"]["ttl_s"] == "90"
    lane = subscription_freshness(
        source_key="lane-window",
        observed_at=NOW,
        reset_at=None,
        now=NOW,
        cache_kind="lane_report",
        sample_interval_s=900,
    )
    assert lane["policy"]["ttl_s"] == str(int(900 * lanes._STALE_INTERVALS))
    assert prompt_cache_freshness(source_key="provider-prompt-cache-expiry")["policy"] is None


@pytest.mark.parametrize(
    ("written", "end", "status"),
    [
        (NOW - 60, NOW, "measured"),
        (NOW - 61, NOW, "error"),
        (NOW, NOW + 60, "measured"),
        (NOW, NOW + 61, "error"),
        (NOW + 61, NOW, "error"),
    ],
)
def test_summary_clock_skew_boundary(written, end, status):
    result = summary_freshness(summary(written, end), source_key="summary", now=NOW)
    assert result["status"] == status
    if status == "error":
        assert result["age_s"] is result["as_of"] is None


def test_reloading_summary_does_not_replace_its_clock():
    data = summary(NOW - 50, NOW - 50)
    result = summary_freshness(data, source_key="summary", now=NOW + 4_000)
    assert result["as_of"] == NOW - 50
    assert result["age_s"] == "4050"
    assert result["status"] == "stale"
    assert summary_freshness(None, source_key="summary", now=NOW)["status"] == "unavailable"


@pytest.mark.parametrize(
    ("observed_at", "max_age_s", "status", "age"),
    [
        (NOW, 20, "measured", 0),
        (NOW - 20, 20, "stale", 20),
        (None, 20, "unknown", None),
        (NOW + 1, 20, "unknown", None),
        (True, 20, "unknown", None),
        (float("nan"), 20, "unknown", None),
        (NOW, None, "unknown", 0),
        (NOW, False, "unknown", 0),
    ],
)
def test_live_feed_uses_its_own_observation_and_explicit_policy(
    observed_at, max_age_s, status, age
):
    result = live_feed_freshness(
        source_key="process", observed_at=observed_at, now=NOW, max_age_s=max_age_s
    )
    assert (result["kind"], result["status"], result["age_s"]) == (
        "live_feed",
        status,
        None if age is None else str(age),
    )


def oauth(age, *, reset=NOW + 200, source_status="measured"):
    return subscription_freshness(
        source_key="account-window",
        observed_at=NOW - age,
        reset_at=reset,
        now=NOW,
        cache_kind="oauth_endpoint",
        source_status=source_status,
    )


def test_oauth_cache_ttl_and_reset_are_separate():
    assert oauth(89)["status"] == "measured"
    stale = oauth(90)
    assert stale["status"] == "stale"
    assert stale["age_s"] == "90"
    assert stale["reset_remaining_s"] == "200"
    assert stale["policy"]["ttl_s"] == "90"
    assert stale["policy"]["retention_s"] == "1800"
    assert oauth(1801)["within_retention"] is False
    assert oauth(1800)["within_retention"] is True
    assert oauth(0, reset=None)["reset_remaining_s"] is None


def test_reset_passage_is_stale_not_a_zero_reading_or_refresh():
    observed, absolute_reset = NOW - 20, NOW + 1
    results = [
        subscription_freshness(
            source_key="account-window",
            observed_at=observed,
            reset_at=absolute_reset,
            now=evaluated,
            cache_kind="oauth_endpoint",
        )
        for evaluated in (NOW, NOW + 1, NOW + 4)
    ]
    assert [r["reset_remaining_s"] for r in results] == ["1", None, None]
    assert [r["status"] for r in results] == ["measured", "stale", "stale"]
    assert results[-1]["observed_at"] == observed and results[-1]["reset_at"] == absolute_reset
    assert results[-1]["age_s"] == "24"
    assert {"used", "used_percent", "value"}.isdisjoint(results[-1])


def test_summary_build_clock_is_not_subscription_observation():
    first = summary_freshness(summary(NOW - 10, NOW - 10), source_key="summary", now=NOW)
    second = summary_freshness(summary(NOW, NOW), source_key="summary", now=NOW)
    assert [first["age_s"], second["age_s"]] == ["10", "0"]
    assert first["observed_at"] is second["observed_at"] is None


def test_window_resets_are_independent():
    short = oauth(3, reset=NOW)
    long = oauth(3, reset=NOW + 700)
    assert (short["status"], short["reset_remaining_s"]) == ("stale", None)
    assert (long["status"], long["reset_remaining_s"]) == ("measured", "700")


def test_unbound_cache_type_cannot_inherit_another_policy():
    result = subscription_freshness(
        source_key="unbound-window", observed_at=NOW, reset_at=NOW + 60, now=NOW
    )
    assert (result["status"], result["reset_remaining_s"]) == ("unknown", None)
    assert result["policy"]["ttl_s"] is None


def test_new_observation_and_new_reset_are_current_not_local_rollover():
    assert oauth(0, reset=NOW - 1)["status"] == "stale"
    assert oauth(0, reset=NOW + 300)["status"] == "measured"


@pytest.mark.parametrize(
    ("age", "interval", "status"),
    [(60, 30, "measured"), (60.001, 30, "stale"), (5, None, "unknown"), (1, 0, "unknown")],
)
def test_lane_report_policy_uses_exact_observation_and_report_interval(age, interval, status):
    result = subscription_freshness(
        source_key="lane-window",
        observed_at=NOW - age,
        reset_at=None,
        now=NOW,
        cache_kind="lane_report",
        sample_interval_s=interval,
    )
    assert result["status"] == status


def test_mirrored_value_with_no_current_observation_cannot_become_fresh():
    result = subscription_freshness(
        source_key="lane-window",
        observed_at=None,
        reset_at=NOW + 60,
        now=NOW,
        cache_kind="lane_report",
        sample_interval_s=30,
    )
    assert (result["status"], result["age_s"], result["reset_remaining_s"]) == (
        "unknown",
        None,
        None,
    )


@pytest.mark.parametrize("status", ["held", "error", "unavailable", "unknown", "stale"])
def test_source_status_cannot_be_upgraded_by_a_recent_clock(status):
    assert oauth(0, source_status=status)["status"] == status
    result = live_feed_freshness(
        source_key="process", observed_at=NOW, now=NOW, max_age_s=20, source_status=status
    )
    assert result["status"] == status


def test_prompt_cache_accounting_does_not_establish_cache_expiry():
    result = prompt_cache_freshness(source_key="process-cache-accounting")
    assert result["kind"] == "prompt_cache_accounting"
    assert result["status"] == "unavailable"
    assert result["provider_cache_expires_at"] is None
    assert result["policy"] is None
