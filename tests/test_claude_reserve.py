"""Weekly utilization is a fraction, not percentage points."""

import math

import pytest

from anthropic_throttle_proxy.claude_reserve import decide
from anthropic_throttle_proxy.usage_allocator import WEEK_S

NOW = 1_800_000_000


def _measure(**changes):
    reading = dict(
        util_7d=0.5499,
        reset_7d=NOW + WEEK_S / 2,
        observed_at=NOW,
        status="allowed",
        now=NOW,
        limit="fixed",
    )
    return decide(**(reading | changes))


@pytest.mark.parametrize(
    ("remaining", "below", "reached"),
    [(WEEK_S, 0.5499, 0.55), (WEEK_S / 2, 0.7499, 0.75), (1, 0.9499, 0.95)],
)
def test_fixed_and_moving_boundaries(remaining, below, reached):
    reset = NOW + remaining
    assert _measure(reset_7d=reset) == (False, "below")
    assert _measure(reset_7d=reset, util_7d=0.55) == (True, "reached")
    assert _measure(reset_7d=reset, limit="line", util_7d=below) == (False, "below")
    assert _measure(reset_7d=reset, limit="line", util_7d=reached) == (True, "reached")


def test_observed_crossings_on_26_december():
    # Anonymized design trace: 16:36 and 18:20 BRT, reset six days later at 18:00.
    first = dict(util_7d=0.55, reset_7d=NOW + 6 * 86400 + 84 * 60)
    assert _measure(**first) == (True, "reached")
    assert _measure(**first, limit="line") == (False, "below")
    assert _measure(util_7d=0.61, reset_7d=NOW + 6 * 86400 - 20 * 60, limit="line") == (
        True,
        "reached",
    )


@pytest.mark.parametrize("limit", ["fixed", "line"])
@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"observed_at": NOW - 300, "status": "allowed_warning"}, "below"),
        ({"observed_at": NOW - 301}, "stale"),
        ({"observed_at": NOW + 1}, "invalid"),
        ({"observed_at": 0}, "invalid"),
        ({"reset_7d": NOW - 1}, "expired"),
        ({"reset_7d": NOW}, "expired"),
        ({"reset_7d": NOW + WEEK_S + 1}, "invalid"),
        ({"util_7d": -0.01}, "invalid"),
        ({"util_7d": 1.01}, "invalid"),
        ({"status": None}, "invalid"),
        ({"status": "unknown"}, "invalid"),
        ({"status": "rejected"}, "rejected"),
    ],
)
def test_only_valid_fresh_readings_can_pass(limit, changes, reason):
    assert _measure(**changes, limit=limit) == (reason != "below", reason)


@pytest.mark.parametrize("field", ["util_7d", "reset_7d", "observed_at", "now"])
@pytest.mark.parametrize("bad", [None, math.inf, -math.inf, math.nan, True, "0.5"])
def test_invalid_numbers(field, bad):
    assert _measure(**{field: bad}) == (True, "invalid")
