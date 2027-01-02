"""History ring + the header signals derived from it."""

from __future__ import annotations

import json

import pytest

from anthropic_throttle_proxy import history
from anthropic_throttle_proxy.ui import routes, signals


@pytest.fixture(autouse=True)
def _clean_history():
    history.reset()
    yield
    history.reset()


def test_observe_splits_served_from_pushback():
    history.observe(200, 0.4)
    history.observe(429, 0.1)
    history.observe(529, 0.2)
    point = history.record(queued=3, inflight=2, cap=8, now=1000.0)
    assert (point.served, point.errors) == (3, 2)
    assert (point.queued, point.inflight, point.cap) == (3, 2, 8)


def test_record_closes_the_bucket():
    history.observe(200, 1.0)
    history.record(queued=0, inflight=0, cap=1, now=1000.0)
    second = history.record(queued=0, inflight=0, cap=1, now=1010.0)
    assert second.served == 0 and second.p95 is None
    assert [p.t for p in history.series()] == [1000.0, 1010.0]


def test_ring_drops_the_oldest_point_past_the_window():
    for i in range(history.POINTS + 5):
        history.record(queued=0, inflight=0, cap=1, now=float(i))
    series = history.series()
    assert len(series) == history.POINTS
    assert series[0].t == 5.0


def test_quantiles_track_the_slow_tail():
    for d in (0.1, 0.2, 0.3, 5.0):
        history.observe(200, d)
    point = history.record(queued=0, inflight=0, cap=1, now=1000.0)
    assert point.p50 == pytest.approx(0.2)
    assert point.p95 == pytest.approx(5.0)


def test_quantile_is_nearest_rank_on_even_counts():
    history.observe(200, 0.0)
    history.observe(200, 1.0)
    # ceil(0.5 × 2) = rank 1 = the LOWER of the pair. The rounded form this
    # started as answered 1.0, overstating p50 for every even sample count.
    assert history.record(queued=0, inflight=0, cap=1, now=1.0).p50 == 0.0


def test_open_bucket_cannot_grow_without_a_sampler():
    for _ in range(history._DURATION_SAMPLES + 500):
        history.observe(200, 0.1)
    assert len(history._durations) == history._DURATION_SAMPLES
    # served still counts every request — only the duration SAMPLES are capped.
    assert history.record(queued=0, inflight=0, cap=1, now=1.0).served == (
        history._DURATION_SAMPLES + 500
    )


def test_saturation_is_total_when_the_cap_is_zero_and_work_is_waiting():
    history.record(queued=3, inflight=0, cap=0, now=1000.0)
    assert signals._saturation_series(history.series()) == [100.0]
    history.reset()
    history.record(queued=0, inflight=0, cap=0, now=1000.0)
    assert signals._saturation_series(history.series()) == [0.0]


def test_level_since_holds_the_transition_instant():
    assert history.level_since("healthy", now=100.0) == 0.0
    # Same level, later render — the clock runs from the TRANSITION, not from
    # the last call, or the strip would read "just now" forever.
    assert history.level_since("healthy", now=160.0) == 60.0
    assert history.level_since("throttled", now=170.0) == 0.0


def test_sparkline_zero_baseline_and_peak():
    spark = signals.sparkline([0.0, 5.0, 10.0], width=100.0, height=20.0)
    assert spark.peak == 10.0
    # Zero sits on the baseline, the peak on the top edge — a flat-but-high
    # trace must read as high, which min-anchored scaling would hide.
    assert spark.points == "0.0,20.0 50.0,10.0 100.0,0.0"


def test_sparkline_survives_no_history():
    assert signals.sparkline([]).points == ""
    assert signals.sparkline([0.0, 0.0]).points == "0.0,20.0 96.0,20.0"


def test_persist_and_restore_keep_the_promised_hour(tmp_path):
    path = tmp_path / "state" / "history-ring.json"
    for i in range(6):
        for _ in range(3):
            history.observe(200, 0.5)
        history.record(queued=1, inflight=2, cap=8, now=1000.0 + i * 10)
    assert history.persist(path) is True

    history.reset()
    assert history.restore(path, now=1050.0) == 6
    restored = history.series()
    assert [p.t for p in restored] == [1000.0 + i * 10 for i in range(6)]
    assert restored[0].served == 3 and restored[0].p50 == pytest.approx(0.5)


def test_restore_drops_points_outside_the_window(tmp_path):
    path = tmp_path / "ring.json"
    history.record(queued=0, inflight=0, cap=1, now=1000.0)
    history.record(queued=0, inflight=0, cap=1, now=1010.0)
    history.persist(path)

    history.reset()
    assert history.restore(path, now=1010.0 + history.WINDOW_S + 1) == 0
    assert history.series() == []


def test_restore_ignores_a_missing_file_and_malformed_rows(tmp_path):
    path = tmp_path / "ring.json"
    assert history.restore(path, now=1000.0) == 0
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "points": [
                    ["x"],
                    [1000.0, -1, 0, 0, 0, 1, None, None],
                    "nope",
                    [1000.0, 1, 0, 0, 0, 1, None, None, 5, 6, 7],
                ],
            }
        )
    )
    assert history.restore(path, now=1000.0) == 1
    assert history.series()[0].tok_out == 5


def test_restore_marks_the_persisted_prefix_boundary(tmp_path):
    path = tmp_path / "ring.json"
    for i in range(3):
        history.record(queued=0, inflight=0, cap=1, now=1000.0 + i * 10)
    history.persist(path)
    assert history.restored_through() is None

    history.reset()
    assert history.restore(path, now=1035.0) == 3
    assert history.restored_through() == 1020.0
    history.record(queued=0, inflight=0, cap=1, now=1030.0)
    assert history.restored_through() == 1020.0
    history.reset()
    assert history.restored_through() is None


def test_restore_never_merges_into_a_live_ring(tmp_path):
    path = tmp_path / "ring.json"
    history.record(queued=0, inflight=0, cap=1, now=1000.0)
    history.persist(path)
    history.record(queued=0, inflight=0, cap=1, now=1010.0)

    assert history.restore(path, now=1020.0) == 0
    assert [p.t for p in history.series()] == [1000.0, 1010.0]


def test_state_path_env_wins_and_off_disables(monkeypatch, tmp_path):
    monkeypatch.setenv(history.STATE_ENV, str(tmp_path / "ring.json"))
    assert history.state_path() == tmp_path / "ring.json"
    monkeypatch.setenv(history.STATE_ENV, "off")
    assert history.state_path() is None
    assert history.persist() is False
    monkeypatch.delenv(history.STATE_ENV)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert history.state_path() == tmp_path / "anthropic-throttle-proxy" / "history-ring.json"


def test_signal_span_reports_real_time_and_gaps():
    for i in range(6):
        history.record(queued=0, inflight=0, cap=1, now=1000.0 + i * 10)
    for i in range(2):  # a restart leaves a hole the bucket count would hide
        history.record(queued=0, inflight=0, cap=1, now=1600.0 + i * 10)
    rate = next(signal for signal in signals.collect() if signal.key == "rate")
    assert rate.detail.endswith("· 10m · 1 gap")


def test_collect_reports_rate_errors_and_saturation():
    for _ in range(6):
        for _ in range(10):
            history.observe(200, 0.5)
        history.observe(429, 0.5)
        history.record(queued=4, inflight=4, cap=8, now=1000.0)
    by_key = {s.key: s for s in signals.collect()}
    assert set(by_key) == {"rate", "errors", "latency", "saturation"}
    assert by_key["rate"].value == "66"  # 11 per 10 s bucket → 66/min
    assert by_key["errors"].value == "6.0"
    assert by_key["errors"].level == "crit"
    assert by_key["saturation"].value == "100%"  # (4 + 4) of a cap of 8
    assert by_key["latency"].value == "500ms"


def test_stalled_sampler_does_not_render_stale_signals_as_current():
    for i in range(6):
        for _ in range(10):
            history.observe(200, 0.5)
        history.observe(429, 0.5)
        history.record(queued=4, inflight=4, cap=8, now=1000.0 + i * 10)

    # Sampler stopped after 1050.0; 90 s later the ring is unchanged.
    fresh = signals.collect(now=1055.0)
    assert all(not s.stale for s in fresh)
    assert next(s for s in fresh if s.key == "rate").value == "66"

    for now in (1050.0 + 31.0, 500.0):  # stale sample, then clock rollback
        stale = {s.key: s for s in signals.collect(now=now)}
        assert all(s.stale for s in stale.values())
        for s in stale.values():
            assert s.value == "—"
            assert s.level == ""
            assert "stale" in s.detail and "last sample" in s.detail
        assert stale["errors"].value == "—"
        assert stale["latency"].value == "—"
        assert stale["saturation"].value == "—"

    # Recovery re-arms the live values as soon as a new bucket closes.
    history.record(queued=0, inflight=0, cap=8, now=1100.0)
    recovered = signals.collect(now=1105.0)
    assert all(not s.stale for s in recovered)


def test_latency_detail_keeps_a_measured_zero_p50():
    history.observe(200, 0.0)
    history.observe(200, 1.0)
    history.record(queued=0, inflight=0, cap=1, now=1000.0)
    history.observe(200, 0.0)
    history.observe(200, 2.0)
    history.record(queued=0, inflight=0, cap=1, now=1010.0)
    latency = next(s for s in signals.collect(now=1015.0) if s.key == "latency")
    assert latency.detail == "p50 0ms"  # a real 0 ms p50, not the older 500 ms one


def test_status_carries_how_long_the_verdict_has_held():
    history.level_since("healthy", now=500.0)
    status = routes._compute_status(
        [{"bearer_id": "b1", "unified": None, "limiter": None, "queued": 0}],
        queue_mode="fair",
        now=1220.0,
        credential_verdicts={"b1": {"ok": True}},
    )
    assert status["verdict"] == "HEALTHY"
    assert status["since"] == "12m"


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(0, "just now"), (59, "just now"), (60, "1m"), (3599, "59m"), (7500, "2h 05m")],
)
def test_fmt_since(seconds, expected):
    assert routes._fmt_since(seconds) == expected
