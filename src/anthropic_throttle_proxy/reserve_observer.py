"""Request-local, observe-only accounting for the weekly Claude reserve."""

import time
from collections import Counter
from collections.abc import Mapping

from aiohttp import web
from prometheus_client.core import CounterMetricFamily

from . import claude_reserve, config, project_share
from .metrics import REGISTRY
from .ratelimit import _bearer_id

_COUNTED = web.RequestKey("anthropic_throttle_proxy.claude_reserve_counted", bool)


class _ReserveMetrics:
    """Single event-loop writer. Build Prometheus samples only at scrape time.

    prometheus_client.Counter.labels() and .inc() both lock on the request path.
    """

    def __init__(self) -> None:
        self.requests: Counter[tuple[str, str, str]] = Counter()
        self.errors = 0

    def collect(self):
        family = CounterMetricFamily(
            "anthropic_claude_reserve_requests",
            "First dispatch per client request, once per shadow limit. Claims are unverified.",
            labels=["limit", "reason", "claimed_class"],
        )
        for labels, count in self.requests.items():
            family.add_metric(labels, count)
        yield family
        yield CounterMetricFamily(
            "anthropic_claude_reserve_errors",
            "Reserve measurement failures ignored by the gateway.",
            value=self.errors,
        )


_metrics = _ReserveMetrics()
REGISTRY.register(_metrics)


def _verdicts(bid: str, now: float) -> dict[str, claude_reserve.Verdict]:
    state = config.bearer_state.get(bid, {})
    reading = state.get("unified") or {}
    return {
        limit: claude_reserve.decide(
            reading.get("util_7d"),
            reading.get("reset_7d"),
            state.get("unified_at"),
            reading.get("status_7d") or reading.get("status"),
            now=now,
            limit=limit,
        )
        for limit in ("fixed", "line")
    }


def observe(request: web.Request, headers: Mapping[str, str]) -> None:
    """Called at both transport handoffs, after account selection and local gates."""
    if config.CLAUDE_RESERVE_MODE != "observe":
        return
    try:
        if request.method != "POST" or request.path != "/v1/messages" or request.get(_COUNTED):
            return
        # A retry (including a reroute or SSE hold) is still the same client request.
        request[_COUNTED] = True
        project = project_share.project_of(request.headers)
        if project == project_share.DIRECT:
            claim = "unlabelled"
        elif project in config.CLAUDE_RESERVE_PRIVATE_PROJECTS:
            claim = "claimed_private"
        else:
            claim = "other"
        verdicts = _verdicts(_bearer_id(headers), time.time())
        for limit, verdict in verdicts.items():
            _metrics.requests[limit, verdict.reason, claim] += 1
    except Exception:
        _metrics.errors += 1


def view(snapshot: list[dict[str, object]], bearers: dict[str, dict], now: float) -> dict:
    """Use the existing weekly account snapshot, or admission's IDs for unrouted traffic."""
    rows = []
    result = {"mode": config.CLAUDE_RESERVE_MODE, "enforced": False, "accounts": rows}
    if config.CLAUDE_RESERVE_MODE == "observe":
        try:
            accounts = [(str(a["bearer_id"]), a.get("label")) for a in snapshot]
            for bid, label in accounts or [(bid, bid) for bid in bearers]:
                verdicts = _verdicts(bid, now)
                rows.append(
                    {"label": label or bid, **{k: v._asdict() for k, v in verdicts.items()}}
                )
        except Exception:
            _metrics.errors += 1
    return result
