"""Assemble bounded, source-scoped live data from existing retained observations."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from typing import Any

from .. import lanes
from .observatory_freshness import VIEW_MAX_AGE_S
from .observatory_live_cache import prompt_cache_measurements
from .observatory_live_freshness import (
    live_feed_freshness,
    prompt_cache_freshness,
    subscription_freshness,
    summary_freshness,
)
from .observatory_live_health import build_process_health
from .observatory_live_latency import normalize_live_latency
from .observatory_live_rates import counter_measurements, history_series
from .observatory_live_subscription_delta import (
    source_lane_subscription_details,
    subscription_details,
)
from .observatory_live_subscriptions import normalize_lane_windows, normalize_oauth_windows

PROCESS_SOURCE = "gateway-process"
LANE_SOURCE = "subscription-lanes"
OAUTH_SOURCE = "oauth-endpoint"
PROCESS_MAX_AGE_S = VIEW_MAX_AGE_S[PROCESS_SOURCE]
_MAX_LIVE_ENTITIES = 256


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() and len(value) <= 256 else None


def _date(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return value if date.fromisoformat(value).isoformat() == value else None
    except ValueError:
        return None


def _objects(value: object) -> list[Mapping]:
    return [item for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []


def _presentation(row: Mapping, report: Mapping | None) -> dict:
    detail = {"plan": None, "reset_date": None, "paid_routing": "unknown", "quota_state": "unknown"}
    scope = row["scope"]
    candidates = [
        lane
        for lane in _objects((report or {}).get("lanes"))
        if lane.get("id") == scope.get("lane") and lane.get("kind") == scope.get("provider")
    ]
    if len(candidates) == 1:
        lane = candidates[0]
        detail["plan"] = _text(lane.get("planType")) or _text(lane.get("plan"))
        detail["reset_date"] = _date(lane.get("quotaResetDate"))
        meters = [
            meter
            for meter in _objects(lane.get("meters"))
            if meter.get("limitId") == scope.get("meter")
        ]
        if len(meters) == 1:
            detail["plan"] = _text(meters[0].get("planType")) or detail["plan"]
        quotas = lane.get("quotas")
        quota = quotas.get(scope.get("meter")) if isinstance(quotas, Mapping) else None
        if isinstance(quota, Mapping) and quota.get("unlimited") is True:
            detail["quota_state"] = "unlimited"
    if row.get("eligibility", {}).get("paid_routing") == "excluded":
        detail["paid_routing"] = "excluded"
    return {"source_key": row["source_key"], "key": row["key"], "presentation": detail}


def _age_policy(row: Mapping, report: Mapping | None) -> float | None:
    if row["source_key"] == OAUTH_SOURCE:
        return VIEW_MAX_AGE_S[OAUTH_SOURCE]
    interval = (report or {}).get("intervalSeconds")
    if type(interval) in (int, float) and 0 < interval <= 86400:
        return interval * lanes._STALE_INTERVALS
    return None


class SubscriptionComparisons:
    """Retain two distinct observed cuts, never polling time as provider history."""

    def __init__(self) -> None:
        self.latest: dict[tuple, tuple[dict, dict]] = {}
        self.previous: dict[tuple, tuple[dict, dict]] = {}

    def project(self, rows: list[dict], report: Mapping | None, now: float) -> list[dict]:
        active = {(row["source_key"], row["key"]) for row in rows}
        self.latest = {key: value for key, value in self.latest.items() if key in active}
        self.previous = {key: value for key, value in self.previous.items() if key in active}
        result = []
        for row in rows:
            identity = (row["source_key"], row["key"])
            presentation = _presentation(row, report)
            last = self.latest.get(identity)
            if last is not None and row["observed_at"] != last[0]["observed_at"]:
                self.previous[identity] = last
            self.latest[identity] = (dict(row), presentation)
            earlier = self.previous.get(identity)
            before, metadata = earlier if earlier else (None, None)
            args = {"now": now, "max_age_s": _age_policy(row, report)}
            comparison = (
                source_lane_subscription_details(
                    before,
                    row,
                    older_presentation=metadata,
                    newer_presentation=presentation,
                    **args,
                )
                if row["source_key"] == LANE_SOURCE
                else subscription_details(before, row, **args)
            )
            result.append(
                presentation
                | {
                    "comparison": comparison,
                    "previous_observed_at": before["observed_at"] if before else None,
                }
            )
        return result


def _freshness(rows: list[dict], report: Mapping | None, summary: Any, now: float) -> dict:
    result = {
        PROCESS_SOURCE: live_feed_freshness(
            source_key=PROCESS_SOURCE,
            observed_at=now,
            now=now,
            max_age_s=PROCESS_MAX_AGE_S,
        ),
        "usage-summary": summary_freshness(summary, source_key="usage-summary", now=now),
        "provider-prompt-cache-expiry": prompt_cache_freshness(
            source_key="provider-prompt-cache-expiry"
        ),
    }
    for row in rows:
        # Per-window clocks must not be merged into one report-level freshness light.
        key = f"{row['source_key']}:{row['key']}"
        result[key] = subscription_freshness(
            source_key=key,
            observed_at=row["observed_at"],
            reset_at=row["reset_at"],
            now=now,
            cache_kind="lane_report" if row["source_key"] == LANE_SOURCE else "oauth_endpoint",
            sample_interval_s=(report or {}).get("intervalSeconds"),
            source_status=row["status"],
        )
    return result


def assemble_live(process, report, oauth, summary, previous, comparisons) -> dict:
    """No network, credential resolution, source joins, or synthetic history."""
    snapshot = process.snapshot
    now = snapshot["observed_at"]
    health = build_process_health(
        source_key=PROCESS_SOURCE,
        health=process.health,
        health_observed_at=now,
        snapshot=snapshot,
    )
    windows = normalize_lane_windows(report, now=now, source_key=LANE_SOURCE)
    windows.extend(normalize_oauth_windows(oauth, now=now, source_key=OAUTH_SOURCE))
    freshness = _freshness(windows, report, summary, now)
    for row in windows:
        source_state = freshness[f"{row['source_key']}:{row['key']}"]
        if row["status"] == "measured" and source_state["status"] == "stale":
            row["status"] = "stale"
            row["reason"] = "Retained observation exceeds this source's freshness policy."
    continuous = (
        previous
        if previous is not None and 0 < now - previous["observed_at"] < PROCESS_MAX_AGE_S
        else None
    )
    result = {
        "version": "observatory-live-v1",
        "observed_at": now,
        "source_key": PROCESS_SOURCE,
        "generation": snapshot["generation"],
        "gauges": [row for row in health if row["key"] in {"inflight", "queued"}],
        "subscriptions": [
            {key: value for key, value in row.items() if key != "eligibility"} for row in windows
        ],
        "subscription_details": comparisons.project(windows, report, now),
        "cache": prompt_cache_measurements(snapshot, previous=continuous, now_epoch=now),
        "rates": counter_measurements(previous, snapshot, max_gap_seconds=PROCESS_MAX_AGE_S),
        "latency": normalize_live_latency(snapshot, previous=continuous),
        "health": [row for row in health if row["key"] not in {"inflight", "queued"}],
        "history": history_series(
            process.history,
            source_key=PROCESS_SOURCE,
            generation=snapshot["generation"],
            restored_through=process.history_restored_through,
        ),
        "freshness": freshness,
    }
    # A counter contributes both a delta and a rate. Never present a partial set.
    fixed = ("gauges", "subscriptions", "cache", "latency", "health", "history", "freshness")
    remaining = _MAX_LIVE_ENTITIES - sum(len(result[name]) for name in fixed)
    if remaining < 1:
        raise ValueError("Live observations exceed the poll budget")
    if len(result["rates"]) > remaining:
        result["rates"] = [
            {
                "key": "counter-capacity",
                "label": "Counter changes and rates",
                "kind": "count",
                "unit": "series",
                "scope": {},
                "source_key": PROCESS_SOURCE,
                "observed_at": now,
                "status": "unavailable",
                "value": None,
                "reason": "Too many counters for the live panel; no subset is shown.",
            }
        ]
    return result
