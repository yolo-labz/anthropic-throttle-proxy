from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from prometheus_client import CollectorRegistry, Gauge
from test_observatory_coherent_cut import _DOM

from anthropic_throttle_proxy import config, history, metrics
from anthropic_throttle_proxy.ui import observatory_live_metrics, observatory_live_timeline
from anthropic_throttle_proxy.ui.observatory_live_projection import (
    PROCESS_SOURCE,
    SubscriptionComparisons,
    assemble_live,
)
from anthropic_throttle_proxy.ui.observatory_live_timeline import build_live_timeline
from anthropic_throttle_proxy.ui.observatory_live_validation import validate_live_envelope

BASE = 1795910340  # 28/11/2026 23:59:00 UTC, fixture only


def point(seconds, value, status="measured", reason=None):
    return {"ts": BASE + seconds, "value": value, "status": status, "reason": reason}


def series(
    *points, key="queue", label="Queued", unit="requests", source="local-process", scope=None
):
    return {
        "key": key,
        "label": label,
        "unit": unit,
        "source_key": source,
        "scope": scope or {},
        "points": list(points),
    }


def test_actual_timestamp_spacing_on_a_shared_utc_axis_with_separate_units():
    timeline = build_live_timeline(
        (
            series(point(0, "0"), point(10, "20"), point(120, "60")),
            series(
                point(10, "0.25"),
                point(120, "0.50"),
                key="latency",
                label="Latency",
                unit="seconds",
            ),
        )
    )
    queue, latency = timeline.tracks
    assert timeline.start_label == "28/11/2026 23:59:00 UTC"
    assert timeline.end_label == "29/11/2026 00:01:00 UTC"
    assert [row.x for row in queue.rows] == [32, 82, 632]
    assert [row.x for row in latency.rows] == [82, 632]
    assert [row.y for row in queue.rows] == [108, 78, 18]
    assert [row.y for row in latency.rows] == [63, 18]
    assert queue.unit == "requests" and latency.unit == "seconds"
    assert latency.rows[1].value == "0.50"


def render(view):
    templates = Path(observatory_live_timeline.__file__).parent / "templates"
    env = Environment(
        loader=FileSystemLoader(templates), autoescape=True, undefined=StrictUndefined
    )
    return env.get_template("partials/observatory_live_timeline.html").render(live_timeline=view)


def by_class(root, name):
    return [n for n in root.elements() if name in n.attrs.get("class", "").split()]


def test_unknown_reset_and_stale_samples_are_boundaries_not_measured_points():
    view = build_live_timeline(
        (
            series(
                point(0, "0"),
                point(10, None, "unknown", "Process generation reset"),
                point(70, "98.0", "stale", "Last observed before source went stale"),
                point(100, "7"),
            ),
        )
    )
    rows = view.tracks[0].rows
    assert [r.x for r in rows] == [32, 92, 452, 632]
    assert [r.y for r in rows] == [108, None, None, 18]
    assert view.tracks[0].high == "7"
    html = render(view)
    doc = _DOM(html).root
    assert len(by_class(doc, "ob-viz__mark")) == 2
    gaps = by_class(doc, "ob-viz--gap")
    assert [float(n.attrs["x1"]) for n in gaps] == [92, 452]
    assert "Process generation reset" in doc.text() and "<td>98.0</td>" in html
    assert "blank time is not treated as zero" in doc.text()
    assert not list(doc.elements("polyline"))
    assert all(path.attrs.get("class") == "ob-viz__axis" for path in doc.elements("path"))


def test_ring_keeps_newest_360_and_refresh_does_not_append_an_old_generation():
    points = tuple(point(i * 10, str(i)) for i in range(365))
    view = build_live_timeline((series(*points),))
    track = view.tracks[0]
    assert track.dropped == 5 and len(track.rows) == 360
    assert (track.rows[0].value, track.rows[-1].value) == ("5", "364")
    assert "older observations are outside this retention limit" in render(view)
    fresh = build_live_timeline((series(point(5000, "0")),))
    assert len(fresh.tracks[0].rows) == 1
    assert fresh.start_label == fresh.end_label and fresh.tracks[0].rows[0].x == 332
    assert len(by_class(_DOM(render(fresh)).root, "ob-viz__mark")) == 1


def test_source_filter_exact_scope_and_no_initial_history():
    inputs = (
        series(point(10, "10"), source="process-1"),
        series(point(15, "17"), source="process-2", scope={"lane": "lane-X", "window": "7d"}),
    )
    view = build_live_timeline(inputs, source_key="process-2")
    assert len(view.tracks) == 1 and view.tracks[0].rows[0].value == "17"
    html = render(view)
    assert "process-1" not in html and "lane-X" in html and "7d" in html
    assert "account:" not in html
    for view in (
        build_live_timeline(inputs, source_key="missing"),
        build_live_timeline(()),
        build_live_timeline((series(),)),
    ):
        assert view.start_label is None
        assert "<svg" not in render(view) and "<tr" not in render(view)


def test_keyboard_labels_match_visible_caption_and_link_to_exact_rows():
    label = 'Queue "long" <label>-' + "W" * 700
    track = series(point(0, "-0.1250"), point(1.5, "9007199254740993"), label=label)
    view = build_live_timeline((track,), instance_id="test-live")
    track = view.tracks[0]
    assert (track.low, track.high) == ("-0.1250", "9007199254740993")
    assert [r.y for r in track.rows] == [108, 18]
    html = render(view)
    doc = _DOM(html).root
    assert "<label>" not in html and "font-size=" not in html and "style=" not in html
    assert label in next(doc.elements("figcaption")).text()
    assert len(by_class(doc, "ob-viz__scroller")) == 2
    anchors = by_class(doc, "ob-viz__inspect")
    assert len(anchors) == 2 and all(a.tag == "a" for a in anchors)
    ids = {n.attrs["id"]: n for n in doc.elements() if "id" in n.attrs}
    assert ids["test-live-exact"].attrs["tabindex"] == "-1"
    for i, (anchor, value) in enumerate(zip(anchors, ("-0.1250", "9007199254740993"), strict=True)):
        assert anchor.attrs["aria-label"].startswith(label + " (requests): " + value)
        assert anchor.attrs["href"] == f"#test-live-s0-p{i}"
        target = ids[anchor.attrs["href"][1:]]
        assert target.tag == "tr" and target.attrs["tabindex"] == "-1"
        assert list(target.elements("td"))[2].text() == value
    assert ids["test-live-s0-p1"].text().find("1795910341.5") >= 0
    assert render(view) == render(
        build_live_timeline(
            (series(point(0, "-0.1250"), point(1.5, "9007199254740993"), label=label),),
            instance_id="test-live",
        )
    )


def test_missing_numeric_scale_never_creates_a_mark_and_has_a_reason():
    scale_limited = build_live_timeline((series(point(0, "1e5000")),))
    html = render(scale_limited)
    assert "exceeds chart scale capacity" in html and "<td>1e5000</td>" in html
    assert not by_class(_DOM(html).root, "ob-viz__mark")
    too_many = build_live_timeline(tuple(series(point(0, "1"), key=f"k{i}") for i in range(13)))
    assert "capacity exceeded" in render(too_many) and "<svg" not in render(too_many)


@pytest.mark.parametrize(
    "bad",
    [
        point(0, "NaN"),
        point(0, 12.5),
        point(float("inf"), "1"),
        point(0, None),
        point(0, "1", "unknown", "Missing"),
        point(0, None, "rejected", "Rejected"),
    ],
)
def test_invalid_normalized_quantities_and_timestamps_are_not_rendered(bad):
    with pytest.raises(ValueError):
        build_live_timeline((series(bad),))


def test_restored_history_stays_visible_but_marks_the_restart_gap(monkeypatch, tmp_path):
    path = tmp_path / "history-ring.json"
    restart = BASE + 25
    prom = CollectorRegistry()
    Gauge("anthropic_proxy_start_time_seconds", "test", registry=prom).set(restart)
    monkeypatch.setattr(metrics, "REGISTRY", prom)
    monkeypatch.setattr(config, "state", {"inflight": 0, "queued": 0})
    monkeypatch.setattr(config, "QUEUE_MODE", "observe")
    history.reset()
    try:
        for index in range(3):
            history.observe(200, 0.5)
            history.record(queued=0, inflight=0, cap=1, now=BASE + index * 10)
        assert history.persist(path) is True
        history.reset()  # simulated process exit
        assert history.restore(path, now=restart) == 3
        # First closes after the restart: ten seconds after the restored tail,
        # so elapsed time alone would join them as one continuous series.
        for offset in (30, 40):
            history.observe(200, 0.5)
            history.record(queued=0, inflight=0, cap=1, now=BASE + offset)
        process = observatory_live_metrics.collect_process_inputs(
            source_key=PROCESS_SOURCE, observed_at=BASE + 45
        )
        envelope = validate_live_envelope(
            assemble_live(process, None, {}, None, None, SubscriptionComparisons())
        )
    finally:
        history.reset()
    finished = next(
        row for row in envelope["history"] if row["label"].startswith("Finalized requests")
    )
    points = finished["points"]
    assert [p["ts"] for p in points] == [BASE, BASE + 10, BASE + 20, BASE + 30, BASE + 40]
    assert [p["status"] for p in points] == [
        "unknown",
        "measured",
        "measured",
        "unknown",
        "measured",
    ]
    assert [p["value"] for p in points] == [None, "0.1", "0.1", None, "0.1"]
    assert "restart" in points[3]["reason"].lower()

    view = build_live_timeline([finished])
    assert [row.status for row in view.tracks[0].rows] == [
        "unknown",
        "measured",
        "measured",
        "unknown",
        "measured",
    ]
    doc = _DOM(render(view)).root
    gaps = by_class(doc, "ob-viz--gap")
    assert [float(gap.attrs["x1"]) for gap in gaps] == [
        view.tracks[0].rows[0].x,
        view.tracks[0].rows[3].x,
    ]
    assert "restart" in doc.text().lower()


def test_out_of_order_times_or_duplicate_identity_never_merge():
    with pytest.raises(ValueError, match="strictly in UTC"):
        build_live_timeline((series(point(20, "7"), point(10, "1")),))
    with pytest.raises(ValueError, match="duplicate live series"):
        build_live_timeline((series(point(0, "1")), series(point(0, "2"))))
    with pytest.raises(ValueError, match="safe static identifier"):
        build_live_timeline((), instance_id='x"onclick="y')
