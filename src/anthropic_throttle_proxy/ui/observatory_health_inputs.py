"""Bind this process's own live sources to the six operational health signals.

THRVIZ-019: the read model (``observatory_health``) already refuses to let one
signal prove another, but nothing in production ever filled it, so the page
rendered "unavailable" for all six. This module is the binder, and it is the
only place allowed to decide which in-process reading is evidence for which
signal.

Evidence rules, and why each one is honest:

- Every reading is a *live process read* evaluated at ``now``. That is the same
  clock the live telemetry collector uses for its own samples
  (``observatory_live_metrics.collect_process_inputs`` passes
  ``observed_at=now``); no retained source's timestamp is ever replaced by a
  page-load time.
- A signal whose source has no clock yet is **omitted**, never asserted false.
  Cold start (``last_check == 0``) therefore reads "unknown", which is the
  truth, and an OAuth lane with no auth probe never claims authentication.
- The age policy is each source's own cadence times three, the same rule the
  header signals already use for the history ring (``ui/signals.py``,
  ``age > 3 * RESOLUTION_S``). Nothing here invents a view-level freshness
  target; that stays open in THRVIZ-008.
- Only a normally settled inference from this process generation is evidence
  of success. A missing event leaves the signal unknown, not false.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from typing import Any

from .. import config, history
from . import observatory_live_metrics as live_metrics
from .observatory_health import HealthEvidence, HealthSignal

# One scope for one subject: this gateway process. No implicit rollup to the fleet.
SCOPE = "gateway:process"
SOURCE_KEY = "observatory-health"

# Source cadence x 3, mirroring the ring staleness rule in ui/signals.py.
_RING_MAX_AGE_S = 3 * history.RESOLUTION_S
_PROBE_MAX_AGE_S = 3 * max(1.0, config.UPSTREAM_HEALTH_INTERVAL)


def _clock(value: object) -> float | None:
    """A usable source clock, or None. Booleans and epoch zero are not clocks."""
    if type(value) not in (int, float):
        return None
    try:
        stamp = float(value)
    except OverflowError:
        return None
    return stamp if math.isfinite(stamp) and stamp > 0 else None


def _configuration(now: float) -> HealthEvidence | None:
    """Startup configuration is present and usable (checked, not remembered)."""
    upstream = config.UPSTREAM.strip()
    port_ok = 0 < config.LISTEN_PORT <= 65535
    if not upstream or not port_ok:
        return None
    return HealthEvidence(
        signal=HealthSignal.CONFIGURATION,
        value=True,
        source_ref=f"process configuration: upstream={upstream}",
        scope=SCOPE,
        observed_at=now,
        published_at=now,
    )


def _connectivity(now: float) -> HealthEvidence | None:
    """The background egress probe's cached verdict, at the probe's own time."""
    observed = _clock(config.state.get("upstream_egress_last_check"))
    verdict = config.state.get("upstream_egress_ok")
    if observed is None or observed > now or type(verdict) is not bool:
        return None
    return HealthEvidence(
        signal=HealthSignal.CONNECTIVITY,
        value=verdict,
        source_ref="upstream egress probe",
        scope=SCOPE,
        observed_at=observed,
        published_at=observed,
    )


def _authentication(now: float) -> HealthEvidence | None:
    """Only a lane that owns a key probes auth; elsewhere this stays unknown."""
    observed = _clock(config.state.get("upstream_auth_last_check"))
    verdict = config.state.get("upstream_auth_ok")
    if observed is None or observed > now or type(verdict) is not bool:
        return None
    return HealthEvidence(
        signal=HealthSignal.AUTHENTICATION,
        value=verdict,
        source_ref="upstream credential probe",
        scope=SCOPE,
        observed_at=observed,
        published_at=observed,
    )


def _activity(now: float, points: Sequence[history.Point]) -> HealthEvidence | None:
    """Requests finalized inside the newest freshness window are observed activity.

    The window walked is the newest run of buckets no older than that limit, so
    a busy hour cannot be reported as current activity at a two-minute-old
    timestamp, and a genuinely idle window reports ``False`` rather than
    unknown.
    """
    if not points:
        return None
    last = points[-1]
    if last.t > now:
        return None
    window = 0
    for point in reversed(points):
        if last.t - point.t > _RING_MAX_AGE_S:
            break
        window += point.served
    return HealthEvidence(
        signal=HealthSignal.ACTIVITY,
        value=window > 0,
        source_ref=f"history ring: newest {_RING_MAX_AGE_S:.0f}s window",
        scope=SCOPE,
        observed_at=last.t,
        published_at=last.t,
    )


def _routing_eligibility(now: float) -> HealthEvidence | None:
    """A bearer inside its Retry-After wall cannot route; all walled means none can.

    Uses the same public predicate the request path reads
    (``limiter.FairBearerLimiter.retry_after_remaining``); no bearer configured
    means there is nothing to judge, so the signal stays unknown.
    """
    remaining: list[float] = []
    for limiter in list(config.bearer_limiters.values()):
        read = getattr(limiter, "retry_after_remaining", None)
        if not callable(read):
            continue
        try:
            remaining.append(float(read()))
        except (TypeError, ValueError):
            return None
    if not remaining:
        return None
    return HealthEvidence(
        signal=HealthSignal.ROUTING_ELIGIBILITY,
        value=any(left <= 0 for left in remaining),
        source_ref=f"bearer wall state: {len(remaining)} bearer(s)",
        scope=SCOPE,
        observed_at=now,
        published_at=now,
    )


def _inference(now: float) -> HealthEvidence | None:
    """Keep the completion's own clocks so a later poll cannot renew it."""
    event = config.state.get("observatory_last_successful_inference")
    if not isinstance(event, Mapping) or isinstance(event, MutableMapping):
        return None
    if event.get("operation") != "inference" or event.get("settlement") != "normal":
        return None
    observed = _clock(event.get("observed_at"))
    published = _clock(event.get("published_at"))
    evaluated = _clock(now)
    if (
        observed is None
        or published is None
        or evaluated is None
        or not observed <= published <= evaluated
    ):
        return None

    # The live collector, not the retained event, identifies this process.
    try:
        process = live_metrics.collect_process_inputs(source_key=SOURCE_KEY, observed_at=now)
        generation = process.snapshot["generation"]
        if type(generation) is not str or event.get("generation") != generation:
            return None
        started = float(generation)
    except (AttributeError, KeyError, OSError, OverflowError, TypeError, ValueError):
        return None
    if not 0 < started <= observed:
        return None
    return HealthEvidence(
        signal=HealthSignal.SUCCESSFUL_INFERENCE,
        value=True,
        source_ref="qualified inference completion event",
        scope=SCOPE,
        observed_at=observed,
        published_at=published,
        generation=generation,
    )


def process_health_input(*, now: float) -> dict[str, Any] | None:
    """The six-signal input for ``assess_operational_health``, or None if unbound."""
    points = history.series()
    evidence = {
        signal: item
        for signal, item in (
            (HealthSignal.CONFIGURATION, _configuration(now)),
            (HealthSignal.CONNECTIVITY, _connectivity(now)),
            (HealthSignal.AUTHENTICATION, _authentication(now)),
            (HealthSignal.ACTIVITY, _activity(now, points)),
            (HealthSignal.ROUTING_ELIGIBILITY, _routing_eligibility(now)),
            (HealthSignal.SUCCESSFUL_INFERENCE, _inference(now)),
        )
        if item is not None
    }
    if not evidence:
        return None
    return {
        "scope": SCOPE,
        "now": now,
        "evidence": evidence,
        "max_age_s": {
            HealthSignal.CONFIGURATION: _RING_MAX_AGE_S,
            HealthSignal.CONNECTIVITY: _PROBE_MAX_AGE_S,
            HealthSignal.AUTHENTICATION: _PROBE_MAX_AGE_S,
            HealthSignal.ACTIVITY: _RING_MAX_AGE_S,
            HealthSignal.ROUTING_ELIGIBILITY: _RING_MAX_AGE_S,
            HealthSignal.SUCCESSFUL_INFERENCE: _RING_MAX_AGE_S,
        },
    }


def make_process_health_resolver(*, clock: Callable[[], float] = time.time) -> Callable[..., Any]:
    """A resolver for ``routes.OBSERVATORY_INPUTS``; never raises into a render."""
    from .routes import ObservatoryInputs

    def resolve(_selection: Mapping[str, Any] | None = None) -> ObservatoryInputs:
        bound = process_health_input(now=clock())
        if bound is None:
            return ObservatoryInputs()
        return ObservatoryInputs(health=bound)

    return resolve


def attach_process_health(app: Any, *, clock: Callable[[], float] = time.time) -> None:
    """Register the resolver on ``app`` before the UI is wired.

    ``attach_ui`` reads this key while it builds the renderer, so the order in
    ``proxy.main`` is load-bearing: set the key, then attach the UI.
    """
    from .routes import OBSERVATORY_INPUTS

    app[OBSERVATORY_INPUTS] = make_process_health_resolver(clock=clock)


__all__ = [
    "SCOPE",
    "SOURCE_KEY",
    "attach_process_health",
    "make_process_health_resolver",
    "process_health_input",
]
