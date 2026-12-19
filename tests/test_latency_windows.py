"""THRVIZ-016: durable UTC-boundary latency snapshots and the admitted-window provider."""

import asyncio
import json
import logging
import os

import pytest
from aiohttp import web
from prometheus_client import CollectorRegistry, Histogram

from anthropic_throttle_proxy import latency_windows as lw
from anthropic_throttle_proxy.ui import observatory_latency_inputs as provider
from anthropic_throttle_proxy.ui import routes
from anthropic_throttle_proxy.ui.observatory_latency import project_latency_heatmap

T0 = 1_800_000_000  # a multiple of 900 s
G = lw.GRAIN_S
TARGET = "throttler-gateway:8765"
BUCKETS = (0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 25.0, 60.0, 120.0, 300.0, 600.0)


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def histogram():
    registry = CollectorRegistry()
    return Histogram(
        "anthropic_request_duration_seconds",
        "fixture",
        ["model"],
        buckets=BUCKETS,
        registry=registry,
    )


@pytest.fixture
def clock():
    return Clock(T0 + 1.5)


@pytest.fixture
def segment():
    return ["start-1"]


@pytest.fixture
def recorder(tmp_path, histogram, clock, segment):
    return lw.LatencyRecorder(
        tmp_path / "windows.json",
        collector=histogram,
        clock=clock,
        segment=lambda: segment[0],
    )


def at(clock, boundary_index, skew=0.25):
    clock.now = T0 + boundary_index * G + skew


def snap(index, *, count=0, total=0.0, segment="start-1", first_bucket=None):
    """A hand-built reading: ``count`` observations all in the 0.25 s bucket."""
    buckets = [0, count] + [count] * 11
    if first_bucket is not None:
        buckets[0] = first_bucket
    return lw.Snapshot(T0 + index * G, segment, 0.0, total, tuple(buckets))


def test_capture_is_boundary_aligned_and_skew_bounded(recorder, clock):
    at(clock, 0, skew=3.2)
    first = recorder.capture()
    assert first is not None and first.t == T0 and first.skew_s == pytest.approx(3.2)
    at(clock, 0, skew=4.0)  # same boundary again is not a second reading
    assert recorder.capture() is None
    at(clock, 1, skew=lw.MAX_SKEW_S + 0.1)  # a late wake-up is a gap, not a window
    assert recorder.capture() is None
    clock.now = T0 - 10  # a clock step backwards never reorders the ledger
    assert recorder.capture() is None
    assert [s.t for s in recorder.snapshots()] == [T0]
    assert recorder.missed == 3
    at(clock, 2, skew=0.0)
    assert recorder.capture().t == T0 + 2 * G


def test_read_histogram_sums_every_model_and_fails_closed_on_a_changed_schema(histogram):
    histogram.labels(model="a").observe(0.2)
    histogram.labels(model="b").observe(700.0)
    buckets, total = lw.read_histogram(histogram)
    assert buckets == (0, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 2)
    assert total == pytest.approx(700.2)
    other = Histogram("x_seconds", "x", buckets=(1.0, 2.0), registry=CollectorRegistry())
    other.observe(1.5)
    with pytest.raises(ValueError, match="bucket bound"):
        lw.read_histogram(other)


def test_restart_starts_a_new_segment_and_nothing_is_subtracted_across_it(
    recorder, clock, segment, histogram
):
    for index in (0, 1):
        at(clock, index)
        recorder.capture()
        histogram.labels(model="m").observe(0.3)
    segment[0] = "start-2"  # the process restarted: its counters begin again
    for index in (2, 3, 4):
        at(clock, index)
        recorder.capture()
    selection, track = provider.latency_inputs(recorder.snapshots(), target=TARGET)
    assert track.series_generation.exporter_reset_segment == "start-2"
    statuses = [result.status if result else None for _window, result in selection]
    # Windows 0-1 and 1-2 touch the old segment; only 2-3 and 3-4 are admitted.
    assert statuses == [None, None, "observed", "observed"]
    rows = project_latency_heatmap(selection, track=track).rows
    assert [row.status for row in rows] == ["missing", "missing", "observed", "observed"]
    assert all(row.reason_code == "histogram_input_not_supplied" for row in rows[:2])


def test_decreasing_counter_rejects_that_window_only():
    snapshots = [
        snap(0, count=5, total=2.0),
        snap(1, count=3, total=1.0),
        snap(2, count=4, total=3),
    ]
    selection, track = provider.latency_inputs(snapshots, target=TARGET)
    first, second = project_latency_heatmap(selection, track=track).rows
    assert (first.status, first.reason_code) == ("rejected", "histogram_counter_invariant")
    assert first.counts is None and first.count is None
    assert (second.status, second.count) == ("observed", 1)
    # A sum that falls while the counts hold is the same invariant breach.
    flat = [snap(0, count=2, total=5.0), snap(1, count=2, total=4.0)]
    selection, track = provider.latency_inputs(flat, target=TARGET)
    assert project_latency_heatmap(selection, track=track).rows[0].status == "rejected"


def test_missed_boundary_is_a_missing_window_not_an_interpolation():
    snapshots = [snap(0, count=1), snap(2, count=4), snap(3, count=6)]
    selection, track = provider.latency_inputs(snapshots, target=TARGET)
    rows = project_latency_heatmap(selection, track=track).rows
    assert [row.status for row in rows] == ["missing", "missing", "observed"]
    assert rows[2].count == 2


def test_no_pair_means_no_selection():
    assert provider.latency_inputs([], target=TARGET) is None
    assert provider.latency_inputs([snap(0, count=1)], target=TARGET) is None


def test_only_the_newest_windows_are_offered_and_retention_is_bounded(recorder, clock):
    keep = lw.RETENTION_S // G
    for index in range(keep + 40):
        at(clock, index)
        assert recorder.capture() is not None
    held = recorder.snapshots()
    assert len(held) == keep + 1
    assert held[-1].t - held[0].t == lw.RETENTION_S
    selection, _track = provider.latency_inputs(held, target=TARGET)
    assert len(selection) == provider.MAX_WINDOWS
    assert selection[-1][0].end.timestamp() == held[-1].t


def test_provider_windows_reconcile_to_the_snapshot_deltas(recorder, clock, histogram):
    at(clock, 0)
    recorder.capture()
    for model, value in (("a", 0.2), ("a", 0.2), ("b", 3.0), ("b", 700.0)):
        histogram.labels(model=model).observe(value)
    at(clock, 1)
    recorder.capture()
    histogram.labels(model="a").observe(0.05)
    at(clock, 2)
    recorder.capture()
    opening, closing, last = recorder.snapshots()
    selection, track = provider.latency_inputs(recorder.snapshots(), target=TARGET)
    (first_window, first), (_second_window, second) = selection
    assert first.status == "observed"
    value = first.value
    assert value.count == value.buckets[-1].cumulative_count == closing.count - opening.count == 4
    assert value.sum_seconds == pytest.approx(closing.sum_s - opening.sum_s)
    assert value.sum_seconds == pytest.approx(703.4)
    assert [b.cumulative_count for b in value.buckets] == [
        c - o for o, c in zip(opening.buckets, closing.buckets, strict=True)
    ]
    assert second.value.count == last.count - closing.count == 1
    assert first_window.start.timestamp() == T0 and first_window.grain_seconds == G
    rows = project_latency_heatmap(selection, track=track).rows
    assert [row.status for row in rows] == ["observed", "observed"]
    assert sum(rows[0].counts) == rows[0].count == 4
    assert rows[0].counts[1] == 2 and rows[0].counts[-1] == 1


def test_persistence_is_atomic_and_restores_whole(recorder, clock, histogram, tmp_path):
    for index in range(3):
        at(clock, index)
        histogram.labels(model="m").observe(1.0)
        asyncio.run(recorder.tick())
    assert recorder.path.exists() and not recorder.path.with_name("windows.json.tmp").exists()
    document = json.loads(recorder.path.read_text())
    assert [row["t"] for row in document["snapshots"]] == [T0, T0 + G, T0 + 2 * G]
    fresh = lw.LatencyRecorder(recorder.path, clock=clock, segment=lambda: "start-9")
    assert fresh.restore() == 3
    assert fresh.snapshots() == recorder.snapshots()
    assert fresh.restore() == 0  # startup only: a populated ledger is never merged into


def test_failed_replace_keeps_the_previous_file_and_is_counted(
    recorder, clock, histogram, monkeypatch
):
    at(clock, 0)
    asyncio.run(recorder.tick())
    before = recorder.path.read_bytes()

    def broken(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", broken)
    at(clock, 1)
    assert asyncio.run(recorder.tick()) is not None  # still held in memory
    assert recorder.path.read_bytes() == before
    assert recorder.errors == 1


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(version=2),
        lambda d: d.update(grain_s=60),
        lambda d: d.update(snapshots="nope"),
        lambda d: d["snapshots"][1].update(t=T0 + 17),  # off the boundary
        lambda d: d["snapshots"][1].update(t=T0 - G),  # out of order
        lambda d: d["snapshots"][1].update(t=T0 + 99 * G),  # from the future
        lambda d: d["snapshots"][1].update(buckets=[5] + [1] * 12),  # not cumulative
        lambda d: d["snapshots"][1].update(buckets=[1] * 12),  # wrong width
        lambda d: d["snapshots"][1].update(buckets=[True] * 13),
        lambda d: d["snapshots"][1].update(sum_s=-1),
        lambda d: d["snapshots"][1].update(segment="bad segment!"),
        lambda d: d["snapshots"][1].update(skew_s=lw.MAX_SKEW_S + 1),
        lambda d: d["snapshots"][1].update(extra=1),
        lambda d: d["snapshots"][1].pop("segment"),
    ],
)
def test_any_invalid_row_discards_the_whole_file(recorder, clock, mutate):
    for index in range(3):
        at(clock, index)
        recorder.capture()
    document = recorder.document()
    mutate(document)
    recorder.path.write_text(json.dumps(document))
    clock.now = T0 + 3 * G + 1
    fresh = lw.LatencyRecorder(recorder.path, clock=clock)
    assert fresh.restore() == 0 and fresh.snapshots() == ()


@pytest.mark.parametrize("raw", ["", "{", "[]", "null", '{"version":1}', "\x00\xff"])
def test_corrupt_or_missing_file_fails_closed(recorder, clock, raw):
    recorder.path.write_text(raw, encoding="latin-1")
    assert recorder.restore() == 0
    recorder.path.unlink()
    assert recorder.restore() == 0
    assert provider.latency_inputs(recorder.snapshots(), target=TARGET) is None


def test_run_wakes_just_after_each_boundary(recorder, clock):
    recorder.path = None
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)
        clock.now += seconds
        if len(sleeps) == 3:
            raise asyncio.CancelledError

    clock.now = T0 + 10
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(recorder.run(sleep))
    assert [s.t for s in recorder.snapshots()] == [T0 + G, T0 + 2 * G]
    assert all(0 < s.skew_s < 0.1 for s in recorder.snapshots())


def test_a_failing_registry_is_contained_logged_once_and_counted(recorder, clock, caplog):
    class Broken:
        def collect(self):
            raise RuntimeError("registry exploded")

    recorder._collector = Broken()
    caplog.set_level(logging.WARNING, logger="throttle.latency_windows")
    for index in range(3):
        at(clock, index)
        assert asyncio.run(recorder.tick()) is None
    assert recorder.errors == 3
    assert len([r for r in caplog.records if "RuntimeError" in r.getMessage()]) == 1
    assert recorder.snapshots() == ()


def test_provider_failure_leaves_the_base_inputs_untouched(recorder):
    base = routes.ObservatoryInputs()
    resolve = provider.make_latency_resolver(recorder, target=TARGET, base=lambda _ob: base)
    recorder.snapshots = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    assert resolve({}) is base
    assert recorder.errors == 1


def test_resolver_delegates_and_only_adds_the_histogram_fields(recorder, clock):
    for index in range(3):
        at(clock, index)
        recorder.capture()
    marker = object()
    base = routes.ObservatoryInputs(health=marker)
    seen = []

    def delegate(ob):
        seen.append(ob)
        return base

    ob = {"x": 1}
    supplied = provider.make_latency_resolver(recorder, target=TARGET, base=delegate)(ob)
    assert seen == [ob] and supplied.health is marker
    assert supplied.histogram_track is not None and len(supplied.histogram_windows) == 2
    # An input that already carries a histogram track is never overridden.
    taken = provider.make_latency_resolver(recorder, target=TARGET, base=lambda _o: supplied)
    assert taken({}) is supplied


@pytest.mark.parametrize("raw", ["off", "0", "", "  "])
def test_switch_off_registers_nothing(monkeypatch, raw):
    monkeypatch.setenv(lw.ENV, raw)
    app = web.Application()

    def sentinel(_ob):
        return routes.ObservatoryInputs()

    app[routes.OBSERVATORY_INPUTS] = sentinel
    assert provider.attach_latency_windows(app) is None
    assert app[routes.OBSERVATORY_INPUTS] is sentinel and not app.cleanup_ctx
    bare = web.Application()
    assert provider.attach_latency_windows(bare) is None
    assert routes.OBSERVATORY_INPUTS not in bare


def test_switch_on_uses_the_env_path_and_wraps_the_existing_resolver(monkeypatch, tmp_path):
    target = tmp_path / "custom.json"
    monkeypatch.setenv(lw.ENV, str(target))
    app = web.Application()
    app[routes.OBSERVATORY_INPUTS] = lambda _ob: routes.ObservatoryInputs()
    recorder = provider.attach_latency_windows(app)
    assert recorder.path == target and len(app.cleanup_ctx) == 1
    assert app[routes.OBSERVATORY_INPUTS]({}).histogram_track is None  # no pair yet


def test_default_path_is_the_xdg_state_file(monkeypatch, tmp_path):
    monkeypatch.delenv(lw.ENV, raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert lw.state_path() == tmp_path / "anthropic-throttle-proxy" / "latency-windows.json"


def test_the_gateway_wires_the_provider_between_health_and_the_ui():
    import inspect

    from anthropic_throttle_proxy import proxy

    source = inspect.getsource(proxy.main)
    order = [
        source.index(name)
        for name in ("attach_process_health(app)", "attach_latency_windows(app)", "attach_ui(app)")
    ]
    assert order == sorted(order)
