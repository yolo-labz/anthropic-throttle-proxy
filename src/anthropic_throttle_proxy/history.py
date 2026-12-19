"""A 60-minute rolling history of the signals the dashboard has to plot.

The proxy knew every current value and none of its own past: `served 5,258`
answers *what*, never *is this a busy hour, a storm, or a dead one*. Every
question an operator actually arrives with — did the 429 storm end, is the
queue draining, did the AIMD cap recover after the last shrink — is a question
about the last half hour (`docs/DASHBOARD-DESIGN.md`, S4.1).

Shape: a 360-slot ring at 10 s resolution (~30 KB, process-local, lost on
restart — the same lifetime as every other counter here). Requests report
themselves through :func:`observe` as they finish; the gauges that only exist
as an instantaneous reading (queue depth, live cap) are sampled by the UI's
background loop through :func:`record`, which closes the current bucket.

No dependency on ``proxy`` — the sampler passes readings in, so this module
stays importable from the hot path without a cycle.
"""

from __future__ import annotations

import json
import math
import os
import time
from collections import deque
from pathlib import Path
from typing import NamedTuple

from .state_paths import env_state_path

__all__ = [
    "RESOLUTION_S",
    "WINDOW_S",
    "Point",
    "observe",
    "observe_tokens",
    "record",
    "series",
    "level_since",
    "persist",
    "restore",
    "restored_through",
    "state_path",
]

RESOLUTION_S = 10.0
WINDOW_S = 3600.0
POINTS = int(WINDOW_S / RESOLUTION_S)

# Statuses that mean "the upstream pushed back" — the errors signal. 529 is
# Anthropic's own overload rather than our usage, but from the operator's seat
# it is still a request that did not land, so it counts here (the Providers
# table is where the two are told apart).
_PUSHBACK = frozenset({408, 429, 500, 502, 503, 504, 529})


class Point(NamedTuple):
    """One closed 10-second bucket."""

    t: float
    served: int
    errors: int
    queued: int
    inflight: int
    cap: int
    p50: float | None
    p95: float | None
    # Output/input tokens whose usage block the proxy parsed in this bucket.
    # Arrive at request completion, not while streaming, so a bucket's count
    # says "tokens accounted here", which is what a tokens/s gauge over a
    # 60 s window actually needs. Defaults keep positional construction in
    # older callers and tests valid.
    tok_out: int = 0
    tok_in: int = 0
    # Fresh (uncached) subset of tok_in, measured locally alongside it. Keeps
    # the TOTAL tok_in meaning untouched; the gauge may show the fresh rate as
    # a second, separately-labelled figure (304 follow-up).
    tok_in_fresh: int = 0


_ring: deque[Point] = deque(maxlen=POINTS)
# Newest bucket loaded by restore() from a previous process generation; None
# until then (and after reset()). Buckets at or before this stamp are a
# restored prefix, not closes produced by this process's sampler.
_restored_through: float | None = None
# Open bucket — accumulates until the next `record()` closes it.
_served = 0
_errors = 0
_tok_out = 0
_tok_in = 0
_tok_in_fresh = 0
# Bounded on purpose: an unbounded list would grow without limit if the
# sampler task never starts (an app that attaches the routes but never runs
# on_startup) or dies, and `record()` sorts it on the event loop. 4096
# samples per 10 s bucket is far past this proxy's ceiling and sorts in well
# under a millisecond; past it the oldest sample in the bucket is dropped.
# ponytail: a drop biases the quantiles toward the tail of a huge bucket. The
# upgrade path is a fixed-bin histogram, which we do not need at this volume.
_DURATION_SAMPLES = 4096
_durations: deque[float] = deque(maxlen=_DURATION_SAMPLES)
# track → (level, the instant it was first observed), so the status strip can
# say "THROTTLED for 12m" instead of an undated verdict (S4.4). Keyed by track
# because two consumers read two different level vocabularies — see
# :func:`level_since`.
_level_at: dict[str, tuple[str, float]] = {}


def observe(status: int | None, duration: float) -> None:
    """Record one finished request into the open bucket.

    Called from the proxy's per-request bookkeeping, so it must stay O(1) and
    never raise: a dashboard nicety cannot be allowed to fail a request.
    """
    global _served, _errors
    _served += 1
    # Membership, not a cast: a non-int status is simply not pushback, and a
    # ValueError raised here would escape into request bookkeeping.
    if status in _PUSHBACK:
        _errors += 1
    _durations.append(duration)


def observe_tokens(out: int = 0, in_: int = 0, fresh: int = 0) -> None:
    """Account parsed usage tokens into the open bucket (O(1), never raises).

    Called from the request path's usage bookkeeping, so the same contract as
    :func:`observe`: a dashboard nicety must not be able to fail a request.
    ``in_`` stays the TOTAL accounted input side (fresh + cache reads + cache
    writes); ``fresh`` is its uncached subset when the caller knows it.
    """
    global _tok_out, _tok_in, _tok_in_fresh
    _tok_out += out
    _tok_in += in_
    _tok_in_fresh += fresh


def record(queued: int, inflight: int, cap: int, now: float | None = None) -> Point:
    """Close the open bucket with the current gauge readings and ring it."""
    global _served, _errors, _tok_out, _tok_in, _tok_in_fresh
    if now is None:
        now = time.time()
    ds = sorted(_durations)
    point = Point(
        t=now,
        served=_served,
        errors=_errors,
        queued=queued,
        inflight=inflight,
        cap=cap,
        p50=_quantile(ds, 0.50),
        p95=_quantile(ds, 0.95),
        tok_out=_tok_out,
        tok_in=_tok_in,
        tok_in_fresh=_tok_in_fresh,
    )
    _ring.append(point)
    _served = 0
    _errors = 0
    _tok_out = 0
    _tok_in = 0
    _tok_in_fresh = 0
    _durations.clear()
    return point


def _quantile(ordered: list[float], q: float) -> float | None:
    """Nearest-rank quantile of an already-sorted list (None when empty).

    Nearest rank is ``ceil(q × n)``. The rounded form this started as put p50
    of ``[0, 1]`` at ``1`` — wrong for every even sample count.
    """
    if not ordered:
        return None
    idx = min(len(ordered) - 1, max(0, math.ceil(q * len(ordered)) - 1))
    return ordered[idx]


def series() -> list[Point]:
    """Every closed bucket, oldest first."""
    return list(_ring)


STATE_ENV = "THROTTLE_HISTORY_STATE"


def state_path() -> Path | None:
    """``THROTTLE_HISTORY_STATE`` wins; ``off`` or empty disables retention."""
    return env_state_path(STATE_ENV, "history-ring.json")


def persist(path: Path | None = None) -> bool:
    """Write the closed ring atomically so the promised hour survives a restart.

    Called from the UI's sampler loop, never from the request path. Retention
    is best effort: a read-only or missing state directory leaves today's
    process-local behaviour in place.
    """
    target = state_path() if path is None else path
    if target is None:
        return False
    document = {"version": 1, "points": [list(point) for point in _ring]}
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(json.dumps(document), encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        return False
    return True


def _restored_point(row: object, floor: float, now: float) -> Point | None:
    """One retained row, or None when it is malformed or outside the window."""
    if not isinstance(row, list) or not 8 <= len(row) <= len(Point._fields):
        return None
    stamp = row[0]
    if type(stamp) not in (int, float) or not floor <= stamp <= now:
        return None
    if any(type(value) is not int or value < 0 for value in row[1:6]):
        return None
    quantiles = row[6:8]
    if any(
        value is not None and (type(value) not in (int, float) or value < 0) for value in quantiles
    ):
        return None
    if any(type(value) is not int or value < 0 for value in row[8:]):
        return None
    return Point(*row)


def restore(path: Path | None = None, now: float | None = None) -> int:
    """Load retained buckets inside the promised window; returns how many joined.

    Startup only: a process that already closed buckets owns its own ring, and
    merging a file into it could invent an order the sampler never produced.
    """
    global _restored_through
    target = state_path() if path is None else path
    if target is None or _ring:
        return 0
    try:
        document = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    rows = document.get("points") if isinstance(document, dict) else None
    if not isinstance(rows, list):
        return 0
    now = time.time() if now is None else now
    kept = [p for row in rows[-POINTS:] if (p := _restored_point(row, now - WINDOW_S, now))]
    kept.sort(key=lambda point: point.t)
    _ring.extend(kept)
    if kept:
        _restored_through = kept[-1].t
    return len(kept)


def restored_through() -> float | None:
    """Newest persisted bucket loaded at startup, or None when none was restored."""
    return _restored_through


def level_since(level: str, now: float | None = None, *, track: str = "fleet") -> float:
    """Seconds the caller has been at ``level``; 0 the first time it is seen.

    Idempotent per level: calling it every render keeps the timestamp of the
    TRANSITION, not of the last call.

    ``track`` names an independent vocabulary. The dashboard strip reads
    ``idle|healthy|pacing|throttled`` and the statusline endpoint reads
    ``down|exhausted|throttled|queued|warn|ok`` — two alphabets over one
    process. Sharing a single slot would make each statusline poll look like a
    transition to the strip and reset its ``THROTTLED for 12m`` duration at
    render cadence, which is exactly the signal that duration exists to carry.
    """
    if now is None:
        now = time.time()
    seen = _level_at.get(track)
    if seen is None or seen[0] != level:
        _level_at[track] = (level, now)
        return 0.0
    return max(0.0, now - seen[1])


def reset() -> None:
    """Drop all history — tests only."""
    global _served, _errors, _tok_out, _tok_in, _tok_in_fresh, _restored_through
    _ring.clear()
    _served = 0
    _errors = 0
    _tok_out = 0
    _tok_in = 0
    _tok_in_fresh = 0
    _restored_through = None
    _durations.clear()
    _level_at.clear()
