from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import pytest
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from test_observatory_coherent_cut import _DOM

from anthropic_throttle_proxy.ui import observatory_investigate as investigate
from anthropic_throttle_proxy.ui import observatory_timeline_geometry as geometry
from anthropic_throttle_proxy.ui.observatory_evidence import (
    Coverage,
    Evidence,
    Generation,
    Scope,
    SourceRef,
    Window,
)

START = datetime(2026, 11, 28, 23, 58, tzinfo=UTC)
SPAN = timedelta(minutes=4)
WINDOW = Window(START, START + SPAN, 60, half_open=True)
SCOPE = Scope("test_population", (("provider", "test"),), "test-records")
SELECTION = investigate.IntervalSelectionRef("opaque-interval-key", WINDOW, SCOPE)
GEN = Generation("test-authority", "test-generation", "a" * 64)
SOURCE = SourceRef("test-source", "b" * 64, GEN)
PROOF = SourceRef("test-coverage", "c" * 64, GEN)
COMPLETE = Coverage("complete", refs=(PROOF,))


def evidence(scope=SCOPE, *, measure="errors", unit="count", coverage=COMPLETE):
    return Evidence(SOURCE, WINDOW, scope, measure, unit, coverage)


def series(*points, proof=None):
    proof = proof or evidence()
    result = investigate.MeasuredSeries(
        SELECTION, tuple(investigate.MeasuredPoint(at, value) for at, value in points), proof
    )
    return investigate.ConsumerResult("observed", result, proof, None)


def view(*results, records=None):
    return investigate.build_investigate(investigate.TimelineInput(SELECTION, results, records))


def test_utc_edges_align_across_axes_without_sharing_unlike_value_scales():
    offset = timezone(timedelta(hours=-3))
    quarter = (START + timedelta(minutes=1)).astimezone(offset)
    half = START + timedelta(minutes=2)
    first = series((START, 0), (quarter, 20), (half, 80))
    second = series((quarter, 0.25), (half, 0.5), proof=evidence(measure="latency", unit="seconds"))
    charts = geometry.build_timeline_geometry(view(first, second))
    left, right = charts.axes.x0, charts.axes.x1
    top, bottom = charts.axes.y0, charts.axes.y1
    counts, seconds = charts.selected
    assert charts.axes.start_label == "28/11/2026 23:58:00Z"
    assert charts.axes.end_label == "29/11/2026 00:02:00Z"
    assert [mark.x for mark in counts.marks] == [
        left,
        left + (right - left) / 4,
        (left + right) / 2,
    ]
    assert [mark.x for mark in seconds.marks] == [mark.x for mark in counts.marks[1:]]
    assert [mark.y for mark in counts.marks] == [bottom, bottom - (bottom - top) / 4, top]
    assert [mark.y for mark in seconds.marks] == [(top + bottom) / 2, top]
    assert (counts.peak, seconds.peak) == (80, 0.5)


def template(name):
    templates = Path(investigate.__file__).parent / "templates"
    env = Environment(
        loader=FileSystemLoader(templates), autoescape=True, undefined=StrictUndefined
    )
    return env.get_template(name)


def render(timeline, charts=None):
    context = {"investigate": timeline}
    if charts is not None:
        context["timeline_geometry"] = charts
    return template("partials/observatory_investigate.html").render(**context)


def with_class(root, name):
    return [node for node in root.elements() if name in node.attrs.get("class", "").split()]


def test_attested_gaps_are_per_track_and_no_point_is_interpolated():
    lower = START + timedelta(minutes=1)
    upper = START + timedelta(minutes=3)
    gap = Window(lower, upper, half_open=True)
    partial = evidence(coverage=Coverage("partial", ("restart_gap",), (PROOF,), (gap,)))
    measured = series((START, 1), (upper, 4), proof=partial)
    global_proof = evidence(Scope("fleet_population"))
    independent = series((lower, 71234), proof=global_proof)
    timeline = view(measured, independent)
    charts = geometry.build_timeline_geometry(timeline)
    html = render(timeline, charts)
    doc = _DOM(html).root
    outer = next(doc.elements("section"))
    selected, global_ = list(outer.elements("section"))[:2]
    assert selected.attrs["aria-label"] == "Selected scope"
    assert global_.attrs["aria-label"] == "Independent global observations"
    assert "71234" not in selected.text() and "71234" in global_.text()
    assert "fleet_population" in global_.text() and "not filtered" in global_.text()
    (band,) = [node for node in with_class(selected, "ob-viz--gap") if node.tag == "rect"]
    left, right = charts.axes.x0, charts.axes.x1
    assert float(band.attrs["x"]) == left + (right - left) / 4
    assert float(band.attrs["width"]) == (right - left) / 2
    assert not with_class(global_, "ob-viz--gap")
    assert "restart_gap" in selected.text() and "Gap:" in selected.text()
    circles = with_class(selected, "ob-viz__mark")
    assert [float(c.attrs["cx"]) for c in circles] == [left, left + 3 * (right - left) / 4]
    assert all("ob-viz--partial" in c.attrs["class"] for c in circles)
    assert not list(doc.elements("polyline"))
    assert all(path.attrs.get("class") == "ob-viz__axis" for path in doc.elements("path"))


def test_utc_end_is_excluded_and_zero_does_not_generate_a_positive_axis():
    zero = series((START, 0))
    bad = series((WINDOW.end, 1234), proof=evidence(measure="latency", unit="seconds"))
    timeline = view(zero, bad)
    charts = geometry.build_timeline_geometry(timeline)
    chart, rejected = charts.selected
    assert chart.peak == 0 and chart.marks[0].y == charts.axes.y1 and rejected is None
    doc = _DOM(render(timeline, charts)).root
    (mark,) = with_class(doc, "ob-viz__mark")
    assert "ob-viz--zero" in mark.attrs["class"]
    assert "All supplied values are zero count" in doc.text()
    assert "1234" not in doc.text() and "Unavailable (rejected)" in doc.text()


def test_exact_keyboard_targets_are_real_rows_and_keep_the_existing_query():
    at = START + timedelta(minutes=1)
    record_proof = evidence(measure="record", unit="count")
    rows = tuple(
        investigate.ExactRecord(
            investigate.ExactRecordRef(
                SOURCE, "test-records", f"test:{kind}", f"secret-key-{kind}"
            ),
            at,
        )
        for kind in ("alpha", "beta")
    )
    subset = investigate.ExactRecordSubset(SELECTION, rows, record_proof)
    supplied = investigate.ConsumerResult("observed", subset, record_proof, None)
    huge = 10**250 + 17
    timeline = view(series((START, 0), (at, huge)), records=supplied)
    charts = geometry.build_timeline_geometry(timeline)
    assert charts.records.marks[0].x == charts.records.marks[1].x == charts.selected[0].marks[1].x
    first = render(timeline, charts)
    assert first == render(timeline, geometry.build_timeline_geometry(timeline))
    assert str(huge) in first and "secret-key-" not in first and "opaque-interval-key" not in first
    assert SOURCE.loaded_sha256 not in first
    doc = _DOM(first).root
    ids = [node.attrs["id"] for node in doc.elements() if "id" in node.attrs]
    assert len(ids) == len(set(ids))
    links = with_class(doc, "ob-viz__inspect")
    assert len(links) == 4
    page = "https://fixture.invalid/ui/observatory?provider=test&mode=selected"
    for link in links:
        assert link.tag == "a" and link.attrs["tabindex"] == "0"
        href = link.attrs["href"]
        assert href.startswith("#ob-investigate-")
        target = urlsplit(urljoin(page, href))
        assert (target.path, target.query) == ("/ui/observatory", "provider=test&mode=selected")
        (row,) = [node for node in doc.elements("tr") if node.attrs.get("id") == target.fragment]
        assert row.attrs["tabindex"] == "-1"
        assert list(row.elements("td"))[1].text() in link.attrs["aria-label"]
    assert len(list(doc.elements("caption"))) == 2
    assert all(th.attrs["scope"] == "col" for th in doc.elements("th"))
    assert len(with_class(doc, "ob-viz--record")) == 3  # root and both actual record marks


def test_missing_geometry_is_table_only_and_missing_values_are_not_marks():
    missing_proof = evidence(coverage=Coverage("missing", ("not_supplied",)))
    missing = investigate.ConsumerResult(
        "missing",
        None,
        missing_proof,
        investigate.Reason("not_supplied", 'No points <unsafe attr="x">.'),
    )
    timeline = view(series((START, 7)), missing)
    fallback = render(timeline)
    assert "Timeline geometry unavailable" in fallback and "<svg" not in fallback
    assert "<td>7</td>" in fallback and "Unavailable (missing)" in fallback
    assert "<unsafe" not in fallback and "&lt;unsafe attr=" in fallback
    chart = render(timeline, geometry.build_timeline_geometry(timeline))
    doc = _DOM(chart).root
    assert len(with_class(doc, "ob-viz__mark")) == 1
    assert "not_supplied" in doc.text()
    summary = investigate.build_investigate(
        investigate.TimelineInput(investigate.SummarySelectionRef("8" * 64), (series((START, 7)),))
    )
    assert geometry.build_timeline_geometry(summary).axes is None
    assert "<svg" not in render(summary, geometry.build_timeline_geometry(timeline))


def test_svg_caps_are_explicit_and_preserve_every_exact_row():
    points = tuple(
        (START + timedelta(milliseconds=10 * index), index)
        for index in range(geometry.MAX_MARKS_AND_GAPS + 1)
    )
    timeline = view(series(*points))
    charts = geometry.build_timeline_geometry(timeline)
    assert charts.axes is None and "capacity exceeded" in charts.reason
    doc = _DOM(render(timeline, charts)).root
    assert not list(doc.elements("svg"))
    rows = list(doc.elements("tr"))
    assert len(rows) == len(points) + 1
    assert str(len(points) - 1) == list(rows[-1].elements("td"))[1].text()
    bounded = geometry.build_timeline_geometry(view(series(*points[:-1])))
    assert len(bounded.selected[0].marks) == geometry.MAX_MARKS_AND_GAPS


def test_huge_label_and_track_counts_hold_geometry_without_sampling():
    value = 1 << geometry.MAX_VALUE_BITS
    huge = view(series((START, value)))
    # No SVG duplication of the long exact label, but the original table retains it.
    charts = geometry.build_timeline_geometry(huge)
    assert charts.reason and str(value) in render(huge, charts)
    many = view(
        *(
            series((START, 1), proof=evidence(measure=f"metric-{i}"))
            for i in range(geometry.MAX_TRACKS + 1)
        )
    )
    held = geometry.build_timeline_geometry(many)
    assert held.reason and not held.selected
    assert len(list(_DOM(render(many, held)).root.elements("table"))) == geometry.MAX_TRACKS + 1


def test_coherent_parent_renders_geometry_through_explicit_ssr_context():
    for value in (0, 19):
        timeline = view(series((START, value)))
        context = {
            "asset_v": "fixture",
            "ob": {"state": "missing", "error": "Synthetic summary intentionally absent"},
            "coherent_section_ids": ("ob-investigate-timeline",),
            "investigate": timeline,
            "timeline_geometry": geometry.build_timeline_geometry(timeline),
        }
        doc = _DOM(template("observatory.html").render(**context)).root
        (section,) = [n for n in doc.elements() if n.attrs.get("id") == "ob-investigate-timeline"]
        assert with_class(section, "ob-viz--timeline")
        (link,) = with_class(section, "ob-viz__inspect")
        assert link.attrs["aria-label"].endswith(f": {value} count")
        assert f"<td>{value}</td>" in template("observatory.html").render(**context)


def test_instance_id_is_safe_and_can_namespace_a_second_copy():
    timeline = view(series((START, 0)))
    a = geometry.build_timeline_geometry(timeline, instance_id="timeline-A")
    b = geometry.build_timeline_geometry(timeline, instance_id="timeline-B")
    assert a.selected[0].marks[0].target != b.selected[0].marks[0].target
    with pytest.raises(ValueError, match="safe timeline instance ID"):
        geometry.build_timeline_geometry(timeline, instance_id='bad" onclick="x')
