"""Pure weekly Claude reserve measurements. Utilization is a fraction, times are epoch seconds."""

import math
from typing import Literal, NamedTuple

from .usage_allocator import WEEK_S, allowed_7d


class Verdict(NamedTuple):
    would_stop: bool
    reason: Literal["below", "reached", "stale", "invalid", "expired", "rejected"]


def decide(
    util_7d: float | None,
    reset_7d: float | None,
    observed_at: float | None,
    status: str | None,
    *,
    now: float,
    limit: Literal["fixed", "line"],
) -> Verdict:
    """Would a public dispatch stop? Never infer a new reading at reset."""
    for value in (util_7d, reset_7d, observed_at, now):
        if type(value) not in (int, float) or not math.isfinite(value):
            return Verdict(True, "invalid")
    if not (0 <= util_7d <= 1 and 0 < observed_at <= now and reset_7d <= now + WEEK_S):
        return Verdict(True, "invalid")
    if status not in ("allowed", "allowed_warning", "rejected") or limit not in ("fixed", "line"):
        return Verdict(True, "invalid")
    # 95% of the pacing line with a 55/95 burst = 95 - 40 * hours_left / 168 percent.
    line = allowed_7d(now, reset_7d, burst=55 / 95)
    if line is None:
        return Verdict(True, "expired")
    if now - observed_at > 300:
        return Verdict(True, "stale")
    if status == "rejected":
        return Verdict(True, "rejected")
    threshold = 0.55 if limit == "fixed" else 0.95 * line
    return Verdict(True, "reached") if util_7d >= threshold else Verdict(False, "below")
