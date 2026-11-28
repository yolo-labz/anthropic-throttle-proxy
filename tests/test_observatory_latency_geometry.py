from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import aiohttp_jinja2
import pytest
from aiohttp import web
from jinja2 import FileSystemLoader, StrictUndefined
from test_observatory_coherent_cut import _DOM, _by_id
from test_observatory_latency_heatmap import TRACK, observed

from anthropic_throttle_proxy.ui.observatory_evidence import Coverage, Window
from anthropic_throttle_proxy.ui.observatory_latency import (
    HistogramResult,
    Reason,
    project_latency_heatmap,
)
from anthropic_throttle_proxy.ui.observatory_latency_geometry import (
    MAX_WINDOWS,
    build_latency_geometry,
)

_ORIGIN = datetime(2026, 1, 2, 3, 40, 8, 123456, tzinfo=UTC)
_TEMPLATE = Path(__file__).parents[1] / "src/anthropic_throttle_proxy/ui/templates"


def _window(start, end):
    return Window(
        _ORIGIN + timedelta(seconds=start), _ORIGIN + timedelta(seconds=end), half_open=True
    )


def _from_cells(window, counts):
    cumulative = tuple(sum(counts[:stop]) for stop in range(1, len(counts) + 1))
    return observed(
        window, counts=cumulative, count=cumulative[-1], sum_seconds=700.0 if any(counts) else 0.0
    )


def _project(windows):
    return project_latency_heatmap(windows, track=TRACK)


def _render(heatmap, **context):
    # Match the app’s environment defaults while catching missing partial context.
    env = aiohttp_jinja2.setup(
        web.Application(), loader=FileSystemLoader(_TEMPLATE), undefined=StrictUndefined
    )
    return env.get_template("partials/observatory_latency.html").render(
        latency_heatmap=heatmap, **context
    )


def _first_fixture():
    first, absent, last = _window(0, 10), _window(15, 25), _window(25, 40)
    west = timezone(timedelta(hours=-3))
    first = Window(first.start.astimezone(west), first.end.astimezone(west), half_open=True)
    return _project(
        (
            (first, _from_cells(first, (0, 3, 6, 9, 13, 0, 0, 0, 0, 0, 0, 0, 3))),
            (absent, None),
            (last, _from_cells(last, (0, 13, 3, 9, 1, 0, 0, 0, 0, 0, 0, 0, 0))),
        )
    )


def test_elapsed_column_extents_and_categorical_buckets_reconcile_with_count_scale():
    heatmap = _first_fixture()
    plot = build_latency_geometry(heatmap)
    first, gap, absent, last = plot.columns
    assert [(c.x - plot.plot_x, c.width) for c in plot.columns] == [
        (0, 180),
        (180, 90),
        (270, 180),
        (450, 270),
    ]
    assert plot.gaps == (gap,)
    assert gap.description == (
        "No supplied window for [2026-01-02T03:40:18.123456+00:00, "
        "2026-01-02T03:40:23.123456+00:00) UTC"
    )
    assert [cell.y for cell in first.cells] == list(
        range(plot.plot_y, plot.plot_bottom, plot.bin_height)
    )
    assert [key.label for key in plot.legend] == [
        "0 (measured zero)",
        "1–3",
        "4–6",
        "7–9",
        "10–13",
        "Missing",
        "Between supplied windows",
    ]
    assert [c.level for c in first.cells[:5]] == [0, 1, 2, 3, 4]
    for column, row in [(first, heatmap.rows[0]), (last, heatmap.rows[-1])]:
        for mark, count in zip(column.cells, row.counts, strict=True):
            assert mark.label.endswith(f"; {count} request observations")
            assert mark.fill == plot.legend[mark.level].fill
    assert first.cells[1].fill == last.cells[2].fill  # 3 is one color across windows.
    assert absent.band.label == "Missing" and not absent.cells
    assert len({absent.band.fill, gap.band.fill, first.cells[0].fill}) == 3
    assert "600 s (open-ended); 3 request observations" in first.cells[-1].label


def test_ssr_exact_keyboard_targets_overflow_and_query_preserving_fragments():
    heatmap = _first_fixture()
    plot = build_latency_geometry(heatmap)
    page = _render(heatmap, latency_geometry=plot)
    doc = _DOM(page).root
    [svg] = doc.elements("svg")
    assert not {"role", "aria-hidden", "tabindex"}.intersection(svg.attrs)
    [table] = doc.elements("table")
    assert all(node.attrs["scope"] in {"col", "row"} for node in table.elements("th"))
    assert "(open-ended)" in svg.text() and "(open-ended)" in table.text()
    assert "Count scale: request observations per cell" in doc.text()
    assert "2026-01-02T03:40:08.123456+00:00" in svg.text()
    assert "2026-01-02T03:40:48.123456+00:00" in svg.text()
    targets = [node.attrs["id"] for node in doc.elements() if "id" in node.attrs]
    assert len(targets) == len(set(targets))
    uri = "https://example.test/ui/observatory?model=test-model&range=short"
    assert len(list(svg.elements("a"))) == 2 * 13 + 2
    for link in doc.elements("a"):
        href = link.attrs["href"]
        assert href.startswith("#")
        resolved = urlsplit(urljoin(uri, href))
        assert resolved.query == urlsplit(uri).query
        target = _by_id(doc, resolved.fragment)
        assert target.attrs["tabindex"] == "-1"
        if "-bin-" in resolved.fragment:
            assert link.attrs["tabindex"] == "0"
            assert link.attrs["aria-label"].endswith(f"; {target.text()} request observations")
    assert "No histogram was supplied" in _by_id(doc, f"{plot.id_prefix}-row-1").text()
    assert "No supplied window" in _by_id(doc, f"{plot.id_prefix}-gap-1").text()


def test_huge_counts_and_autoescape_are_exact_without_numeric_color_approximation():
    window = _window(0, 10)
    huge = 10**75 + 1
    heatmap = _project(((window, _from_cells(window, (huge, 2, *((0,) * 11)))),))
    plot = build_latency_geometry(heatmap)
    assert plot.columns[0].cells[0].level == 4
    assert plot.columns[0].cells[1].level == 1
    assert plot.columns[0].cells[2].level == 0
    assert str(huge) in plot.legend[-1].label
    out = _render(heatmap, latency_geometry=plot)
    assert str(huge) in out
    bad_text = '<img src="test" onerror="test">'
    escaped = _render(heatmap, latency_geometry=replace(plot, columns=(), hold=bad_text))
    assert bad_text not in escaped and "&lt;img" in escaped
    with pytest.raises(ValueError, match="prefix"):
        build_latency_geometry(heatmap, id_prefix='bad" injected')
    other = build_latency_geometry(heatmap, id_prefix="another-instance")
    assert build_latency_geometry(heatmap) == plot
    assert other.columns[0].cells[0].target != plot.columns[0].cells[0].target


def test_measured_zero_unknown_and_rejected_remain_distinct_without_invented_counts():
    zero, unknown, rejected = _window(0, 10), _window(10, 20), _window(20, 30)
    reading = observed(unknown)
    gap = _window(12, 14)
    proof = reading.evidence.coverage.refs
    evidence = replace(reading.evidence, coverage=Coverage("partial", ("gap",), proof, (gap,)))
    unknown_result = HistogramResult(
        "unknown", None, evidence, Reason("unverified_scrape_coverage_or_series", "private")
    )
    bad = observed(rejected)
    rejected_result = replace(bad, value=replace(bad.value, count=999))
    heatmap = _project(
        (
            (zero, _from_cells(zero, (0,) * 13)),
            (unknown, unknown_result),
            (rejected, rejected_result),
        )
    )
    plot = build_latency_geometry(heatmap)
    assert [key.label for key in plot.legend] == ["0 (measured zero)", "Unknown", "Rejected"]
    assert not plot.gaps  # The reported subrange is evidence, not a synthetic whole column.
    text = _render(heatmap, latency_geometry=plot)
    assert "Reported coverage gaps" in text
    assert gap.start.isoformat() in text and gap.end.isoformat() in text
    assert "private" not in text
    assert text.count('class="latency-count">0</span>') == 13
    assert "Unavailable" in text
    only_unknown = _project(((unknown, unknown_result),))
    assert not any(
        "measured zero" in key.label for key in build_latency_geometry(only_unknown).legend
    )


@pytest.mark.parametrize("limit", ["windows", "extent", "gap", "digits"])
def test_capacity_reports_reason_and_keeps_every_exact_table_row(limit):
    if limit == "windows":
        windows = tuple((_window(i, i + 1), None) for i in range(MAX_WINDOWS + 1))
    elif limit == "extent":
        windows = ((_window(0, 0.000001), None), (_window(0.000001, 40), None))
    elif limit == "gap":
        windows = ((_window(0, 10), None), (_window(10.000001, 40), None))
    else:
        window = _window(0, 10)
        windows = ((window, _from_cells(window, (10**96, *((0,) * 12)))),)
    heatmap = _project(windows)
    plot = build_latency_geometry(heatmap)
    assert plot.hold and not plot.columns
    page = _render(heatmap, latency_geometry=plot)
    assert "Geometry capacity:" in page and "<svg" not in page
    [table] = _DOM(page).root.elements("table")
    assert len(list(table.elements("tr"))) == len(windows) + 1
    for window, _ in windows:
        assert window.start.isoformat() in page and window.end.isoformat() in page
    if limit == "digits":
        assert str(10**96) in table.text()


def test_over_capacity_gap_evidence_has_an_explicit_hold_without_dropping_the_window():
    window = _window(0, 20)
    reading = observed(window)
    gaps = tuple(_window(i, i + 1) for i in range(0, 18, 2))
    evidence = replace(
        reading.evidence,
        coverage=Coverage("partial", ("gap",), reading.evidence.coverage.refs, gaps),
    )
    unavailable = HistogramResult(
        "unknown", None, evidence, Reason("unverified_scrape_coverage_or_series", "gap")
    )
    heatmap = _project(((window, unavailable),))
    page = _render(heatmap, latency_geometry=build_latency_geometry(heatmap))
    assert "9 reported gaps; exact gap extents exceed the inline evidence capacity." in page
    assert (
        "Unavailable" in page
        and window.start.isoformat() in page
        and window.end.isoformat() in page
    )
    assert "latency-count" not in page


def test_unwired_or_mismatched_geometry_uses_exact_table_and_empty_has_no_svg():
    heatmap = _first_fixture()
    plot = build_latency_geometry(heatmap)
    for kwargs in ({}, {"latency_geometry": replace(plot, heatmap=replace(heatmap))}):
        page = _render(heatmap, **kwargs)
        assert "<table" in page and "<svg" not in page and "Unavailable" in page
    empty = _project(())
    page = _render(empty, latency_geometry=build_latency_geometry(empty))
    assert "No latency windows were selected" in page and "<svg" not in page
