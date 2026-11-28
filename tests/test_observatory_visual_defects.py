"""Source-level regressions for the reported chart paint and gutter defects."""

from test_observatory_coherent_cut import _DOM
from test_observatory_latency_geometry import _first_fixture, _render
from test_observatory_timeline_geometry import START, render, series, view

from anthropic_throttle_proxy.ui.observatory_latency_geometry import build_latency_geometry
from anthropic_throttle_proxy.ui.observatory_timeline_geometry import build_timeline_geometry


def test_latency_cells_and_legend_share_paint_classes_and_glyph_names():
    heatmap = _first_fixture()
    html = _render(heatmap, latency_geometry=build_latency_geometry(heatmap))
    doc = _DOM(html).root
    svg = next(doc.elements("svg"))
    palette = {
        frozenset(span.attrs["class"].split()) - {"ob-viz__swatch"}
        for span in doc.elements("span")
        if "ob-viz__swatch" in span.attrs.get("class", "").split()
    }
    assert all(
        "background-color" not in span.attrs.get("style", "") for span in doc.elements("span")
    )
    states = set()
    for link in svg.elements("a"):
        rect = next(link.elements("rect"))
        classes = frozenset(rect.attrs["class"].split()) - {"ob-viz__mark"}
        assert classes in palette
        for label in link.elements("text"):
            assert "ob-viz__latency-glyph" in label.attrs["class"].split()
            assert classes.intersection(label.attrs["class"].split())
            assert "color" not in label.attrs and "fill" not in label.attrs
            visible = "".join(label.contents)
            assert visible in link.attrs["aria-label"]
            states.add(visible)
    assert states == {"0", "B", "M"}


def test_timeline_retains_exact_peak_with_room_for_the_scientific_label():
    value = 9_007_199_254_740_993
    timeline = view(series((START, value)))
    charts = build_timeline_geometry(timeline)
    doc = _DOM(render(timeline, charts)).root
    [svg] = doc.elements("svg")
    peak = charts.selected[0].peak_label
    [label] = [point for point in svg.elements("text") if point.text() == peak]
    left, _, width, _ = map(int, svg.attrs["viewbox"].split())
    # Nine SVG units per mono glyph, plus room for a little left padding.
    assert int(label.attrs["x"]) - left >= len(peak) * 9 + 5
    assert charts.axes.x1 - charts.axes.x0 == 600 and charts.axes.x1 < left + width
    [link] = svg.elements("a")
    assert str(value) in link.attrs["aria-label"]
    assert str(value) in doc.text()
