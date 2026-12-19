"""Durable UTC-boundary snapshots of this gateway's own request-latency histogram.

THRVIZ-016: the Observatory latency heatmap needs admitted per-window histograms,
and nothing published them. This module is the recorder half. Every ``GRAIN_S``
seconds, on an exact UTC boundary, a background task reads the in-process
``anthropic_request_duration_seconds`` histogram (all models summed) and keeps the
cumulative reading. The consumer half (``ui/observatory_latency_inputs.py``) turns
two consecutive readings from one reset segment into a window, so a count is
always a difference of two real readings and is never interpolated.

Contract:

* The hot path is untouched. The recorder only reads the registry.
* A reading is kept only when it is taken within ``MAX_SKEW_S`` after its
  boundary. A late wake-up becomes a gap, not a mislabelled window.
* The reset segment is the process start time, so a restart is never subtracted
  across.
* Memory and disk are bounded to ``RETENTION_S`` of readings (about 7 days).
* Every failure is contained: logged once per class, counted, and the loop
  carries on. A corrupt file restores nothing.
* ``THROTTLE_LATENCY_WINDOWS`` follows ``state_paths.env_state_path``; ``off``,
  ``0`` or empty disables the recorder and the provider together.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aiohttp import web

from .metrics import M_DURATION, M_START_TIME
from .state_paths import env_state_path

__all__ = [
    "ENV",
    "GRAIN_S",
    "MAX_SKEW_S",
    "RETENTION_S",
    "LatencyRecorder",
    "Snapshot",
    "read_histogram",
    "recorder_context",
    "state_path",
]

ENV = "THROTTLE_LATENCY_WINDOWS"
FILENAME = "latency-windows.json"
GRAIN_S = 900
RETENTION_S = 7 * 24 * 3600
MAX_SKEW_S = 5.0
# The bounds of M_DURATION plus the implicit +Inf bucket, which is read last.
_BOUNDS = (0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 25.0, 60.0, 120.0, 300.0, 600.0, math.inf)
_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")
_KEYS = frozenset({"t", "segment", "skew_s", "sum_s", "buckets"})

log = logging.getLogger("throttle.latency_windows")


def state_path() -> Path | None:
    """``THROTTLE_LATENCY_WINDOWS`` wins; ``off`` or empty disables the feature."""
    return env_state_path(ENV, FILENAME)


@dataclass(frozen=True)
class Snapshot:
    """One cumulative reading of the histogram, taken at UTC boundary ``t``."""

    t: int
    segment: str
    skew_s: float
    sum_s: float
    buckets: tuple[int, ...]  # cumulative, one per bound, +Inf last

    @property
    def count(self) -> int:
        return self.buckets[-1]

    def as_row(self) -> dict[str, Any]:
        return {
            "t": self.t,
            "segment": self.segment,
            "skew_s": self.skew_s,
            "sum_s": self.sum_s,
            "buckets": list(self.buckets),
        }


def read_histogram(collector: Any = M_DURATION) -> tuple[tuple[int, ...], float]:
    """Cumulative bucket counts (13, +Inf last) and the sum, over every label child.

    Raises ValueError on a shape the recorder does not understand, so a changed
    metric definition fails closed instead of recording a mislabelled bucket.
    """
    index = {bound: i for i, bound in enumerate(_BOUNDS)}
    buckets = [0] * len(_BOUNDS)
    total = 0.0
    count = 0
    for metric in collector.collect():
        for sample in metric.samples:
            if sample.name.endswith("_bucket"):
                slot = index.get(float(sample.labels["le"]))
                if slot is None:
                    raise ValueError("unexpected histogram bucket bound")
                buckets[slot] += int(sample.value)
            elif sample.name.endswith("_sum"):
                total += float(sample.value)
            elif sample.name.endswith("_count"):
                count += int(sample.value)
    if buckets != sorted(buckets):
        raise ValueError("histogram buckets are not cumulative")
    if buckets[-1] != count or not math.isfinite(total) or total < 0:
        raise ValueError("histogram count or sum is inconsistent")
    return tuple(buckets), total


def _process_segment() -> str:
    """Reset segment: the process start time. A new value means a restart."""
    started = M_START_TIME.collect()[0].samples[0].value
    return f"start-{int(started)}"


def _snapshot_from_row(row: object, *, floor: int, ceiling: float) -> Snapshot | None:
    """One retained row, or None when it is malformed or outside retention."""
    if not isinstance(row, dict) or set(row) != _KEYS:
        return None
    t, segment, skew = row["t"], row["segment"], row["skew_s"]
    total, buckets = row["sum_s"], row["buckets"]
    if type(t) is not int or t % GRAIN_S or not floor <= t <= ceiling:
        return None
    if not isinstance(segment, str) or not _SEGMENT.fullmatch(segment):
        return None
    if type(skew) not in (int, float) or not 0 <= skew <= MAX_SKEW_S:
        return None
    if type(total) not in (int, float) or not math.isfinite(total) or total < 0:
        return None
    if not isinstance(buckets, list) or len(buckets) != len(_BOUNDS):
        return None
    if any(type(n) is not int or n < 0 for n in buckets) or buckets != sorted(buckets):
        return None
    return Snapshot(t, segment, float(skew), float(total), tuple(buckets))


class LatencyRecorder:
    """Keeps boundary readings in memory and, when ``path`` is set, on disk."""

    def __init__(
        self,
        path: Path | None,
        *,
        collector: Any = M_DURATION,
        clock: Callable[[], float] = time.time,
        segment: Callable[[], str] = _process_segment,
    ) -> None:
        self.path = path
        self._collector = collector
        self._clock = clock
        self._segment = segment
        self._snapshots: deque[Snapshot] = deque()
        self._logged: set[str] = set()
        self.errors = 0
        self.missed = 0

    def snapshots(self) -> tuple[Snapshot, ...]:
        return tuple(self._snapshots)

    def contain(self, exc: Exception) -> None:
        """Count every failure; log only the first of each class."""
        self.errors += 1
        name = type(exc).__name__
        if name not in self._logged:
            self._logged.add(name)
            log.warning("latency window recorder: %s: %s (repeats are counted)", name, exc)

    def capture(self) -> Snapshot | None:
        """Read the histogram if this instant is within ``MAX_SKEW_S`` of a boundary.

        Returns the stored snapshot, or None for a late, repeated or backwards
        reading (counted in ``missed``). Raises only what the registry raises.
        """
        now = self._clock()
        boundary = int(now // GRAIN_S) * GRAIN_S
        skew = now - boundary
        newest = self._snapshots[-1].t if self._snapshots else None
        if skew > MAX_SKEW_S or (newest is not None and boundary <= newest):
            self.missed += 1
            return None
        buckets, total = read_histogram(self._collector)
        snapshot = Snapshot(boundary, self._segment(), skew, total, buckets)
        self._snapshots.append(snapshot)
        floor = boundary - RETENTION_S
        while self._snapshots[0].t < floor:
            self._snapshots.popleft()
        return snapshot

    def document(self) -> dict[str, Any]:
        return {
            "version": 1,
            "grain_s": GRAIN_S,
            "snapshots": [snapshot.as_row() for snapshot in self._snapshots],
        }

    def write(self, document: dict[str, Any]) -> bool:
        """Atomic replace (tmp + rename). False when the path is unusable."""
        if self.path is None:
            return False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(document, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            return False
        return True

    def restore(self) -> int:
        """Load retained readings at startup; any invalid row discards the file.

        A half-trusted ledger would let a corrupt row pair with a real one, so
        the file is accepted whole or not at all.
        """
        if self.path is None or self._snapshots:
            return 0
        try:
            document = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 0
        if (
            not isinstance(document, dict)
            or document.get("version") != 1
            or document.get("grain_s") != GRAIN_S
            or not isinstance(rows := document.get("snapshots"), list)
        ):
            return 0
        now = self._clock()
        floor = int(now // GRAIN_S) * GRAIN_S - RETENTION_S
        kept = [_snapshot_from_row(row, floor=floor, ceiling=now) for row in rows]
        valid = [snapshot for snapshot in kept if snapshot is not None]
        times = [snapshot.t for snapshot in valid]
        if len(valid) != len(kept) or times != sorted(set(times)):
            return 0
        self._snapshots.extend(valid)
        return len(valid)

    async def tick(self) -> Snapshot | None:
        """Capture once and persist off the event loop. Never raises."""
        try:
            snapshot = self.capture()
            if snapshot is not None and self.path is not None:
                document = self.document()
                if not await asyncio.to_thread(self.write, document):
                    self.contain(OSError("latency window file is not writable"))
            return snapshot
        except Exception as exc:  # measurement must never take the proxy down
            self.contain(exc)
            return None

    async def run(self, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        """Wake just after each UTC boundary, forever."""
        while True:
            target = (int(self._clock() // GRAIN_S) + 1) * GRAIN_S
            while (wait := target - self._clock()) > 0:
                await sleep(wait + 0.05)
            await self.tick()


def recorder_context(
    recorder: LatencyRecorder,
) -> Callable[[web.Application], AsyncIterator[None]]:
    """aiohttp cleanup context: restore before serving, then run the boundary loop."""

    async def context(_app: web.Application) -> AsyncIterator[None]:
        try:
            await asyncio.to_thread(recorder.restore)
        except Exception as exc:  # a bad file must not stop the gateway
            recorder.contain(exc)
        task = asyncio.create_task(recorder.run())
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    return context
