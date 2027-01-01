"""Admit recorded latency readings as Observatory histogram windows (THRVIZ-016).

``latency_windows`` keeps cumulative readings taken on exact UTC boundaries. This
module owns admission for the projector in ``observatory_latency``: a window is
the difference of two *consecutive* readings of ONE reset segment. Anything else
is not interpolated:

* a missing boundary, or a boundary from an earlier reset segment, is a window
  with no histogram (rendered "missing");
* a cumulative count or sum that decreases inside one segment is "rejected".

Only the newest reset segment is selected as the track, and only the newest
``MAX_WINDOWS`` windows are offered (the geometry refuses more).
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from .. import config
from ..latency_windows import GRAIN_S, LatencyRecorder, Snapshot, recorder_context, state_path
from .observatory_evidence import Coverage, Evidence, Generation, Scope, SourceRef, Window
from .observatory_latency import (
    BOUNDS_SECONDS,
    COUNT_MEASURE,
    COUNT_UNIT,
    Bucket,
    HistogramResult,
    HistogramTrack,
    HistogramWindow,
    Reason,
    SeriesGeneration,
)
from .observatory_latency_geometry import MAX_WINDOWS

if TYPE_CHECKING:
    from .routes import ObservatoryInputs

__all__ = ["attach_latency_windows", "latency_inputs", "make_latency_resolver"]

log = logging.getLogger("throttle.latency_windows")

POPULATION = "gateway_requests_utc:all"
AUTHORITY = "throttler-gateway"
REPLICA = "local"
SCHEMA_REVISION = "classic-v1"
Selection = tuple[tuple[Window, HistogramResult | None], ...]


def _digest(value: object) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def _utc(epoch: int) -> datetime:
    return datetime.fromtimestamp(epoch, UTC)


def _track(segment: str, target: str) -> HistogramTrack:
    series = SeriesGeneration(
        collector_generation="in-process-registry",
        scrape_configuration=f"utc-boundary-{GRAIN_S}s",
        histogram_schema_revision=SCHEMA_REVISION,
        canonical_emitter=target,
        canonical_replica=REPLICA,
        exporter_reset_segment=segment,
    )
    scope = Scope(
        POPULATION,
        (("model", "all"), ("replica", REPLICA), ("target", target)),
        AUTHORITY,
    )
    manifest = _digest(
        {"metric": "anthropic_request_duration_seconds", "grain_s": GRAIN_S, "segment": segment}
    )
    generation = Generation(AUTHORITY, f"latency-windows-{segment}", manifest)
    return HistogramTrack(scope, target, series, generation)


def _window_result(
    window: Window, opening: Snapshot, closing: Snapshot, track: HistogramTrack
) -> HistogramResult:
    deltas = tuple(c - o for o, c in zip(opening.buckets, closing.buckets, strict=True))
    total = closing.sum_s - opening.sum_s
    if any(delta < 0 for delta in deltas) or total < 0:
        return HistogramResult(
            "rejected",
            None,
            Evidence(
                None,
                window,
                track.scope,
                COUNT_MEASURE,
                COUNT_UNIT,
                Coverage("rejected", ("cumulative_counter_decreased",)),
            ),
            Reason(
                "histogram_counter_invariant",
                "a cumulative count or sum decreased inside one reset segment",
            ),
        )
    readings = [opening.as_row(), closing.as_row()]
    boundaries = [[s.t, s.skew_s, s.segment] for s in (opening, closing)]
    source = SourceRef("histogram", _digest(readings), track.publication_generation)
    proof = SourceRef("scrape_boundaries", _digest(boundaries), track.publication_generation)
    value = HistogramWindow(
        track.source_target,
        track.series_generation,
        window,
        tuple(Bucket(bound, n) for bound, n in zip(BOUNDS_SECONDS, deltas, strict=True)),
        deltas[-1],
        total,
    )
    evidence = Evidence(
        source,
        window,
        track.scope,
        COUNT_MEASURE,
        COUNT_UNIT,
        Coverage("complete", refs=(proof,)),
    )
    return HistogramResult("observed", value, evidence)


def latency_inputs(
    snapshots: Sequence[Snapshot], *, target: str, limit: int = MAX_WINDOWS
) -> tuple[Selection, HistogramTrack] | None:
    """The newest closed windows plus their track, or None when no pair exists."""
    if len(snapshots) < 2:
        return None
    by_time = {snapshot.t: snapshot for snapshot in snapshots}
    newest = snapshots[-1]
    track = _track(newest.segment, target)
    first = max(newest.t - limit * GRAIN_S, snapshots[0].t)
    rows: list[tuple[Window, HistogramResult | None]] = []
    for start in range(first, newest.t, GRAIN_S):
        window = Window(_utc(start), _utc(start + GRAIN_S), GRAIN_S, True)
        opening, closing = by_time.get(start), by_time.get(start + GRAIN_S)
        usable = (
            opening is not None
            and closing is not None
            and opening.segment == closing.segment == newest.segment
        )
        rows.append((window, _window_result(window, opening, closing, track) if usable else None))
    return (tuple(rows), track) if rows else None


def make_latency_resolver(
    recorder: LatencyRecorder,
    *,
    target: str,
    base: Callable[[Mapping[str, Any]], ObservatoryInputs] | None = None,
) -> Callable[[Mapping[str, Any]], ObservatoryInputs]:
    """Delegate to ``base`` and add only the histogram fields; never raises."""
    from .routes import ObservatoryInputs, PlanAwareResolver, plan_source

    def resolve(selection: Mapping[str, Any]) -> ObservatoryInputs:
        supplied = base(selection) if base is not None else ObservatoryInputs()
        if supplied.histogram_track is not None:
            return supplied
        try:
            built = latency_inputs(recorder.snapshots(), target=target)
        except Exception as exc:  # an unreadable ledger leaves the section unavailable
            recorder.contain(exc)
            return supplied
        if built is None:
            return supplied
        windows, track = built
        return replace(supplied, histogram_windows=windows, histogram_track=track)

    return PlanAwareResolver(resolve, plan_source(base))


def attach_latency_windows(
    app: Any, *, recorder: LatencyRecorder | None = None, target: str | None = None
) -> LatencyRecorder | None:
    """Start the recorder and wrap ``OBSERVATORY_INPUTS``; None when switched off.

    ``attach_ui`` reads the key while it builds the renderer, so call this after
    ``attach_process_health`` and before ``attach_ui``.
    """
    from .routes import OBSERVATORY_INPUTS

    if recorder is None:
        path = state_path()
        if path is None:
            return None
        recorder = LatencyRecorder(path)
    app[OBSERVATORY_INPUTS] = make_latency_resolver(
        recorder,
        target=target or f"throttler-gateway:{config.LISTEN_PORT}",
        base=app.get(OBSERVATORY_INPUTS),
    )
    app.cleanup_ctx.append(recorder_context(recorder))
    return recorder
