"""Exact model balances and native SSR inspection of bounded workspace bands."""

import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

from anthropic_throttle_proxy.ui.observatory_evidence import (
    Coverage,
    Evidence,
    Generation,
    Scope,
    SelectionRelation,
    SourceRef,
    Window,
)
from anthropic_throttle_proxy.ui.observatory_flow import (
    FlowObservation,
    WorkspaceFlow,
    WorkspaceLane,
    build_workspace_flow,
)
from anthropic_throttle_proxy.ui.observatory_flow_geometry import (
    MAX_LANES,
    build_flow_geometry,
)

START = datetime(2026, 1, 1, tzinfo=UTC)
WINDOW = Window(START, START + timedelta(hours=1), half_open=True)
GENERATION = Generation("fixture", "report", "a" * 64)
EVIDENCE = Evidence(
    SourceRef("usage_snapshot", "b" * 64, GENERATION),
    WINDOW,
    Scope("recorded_calls"),
    "cache_read",
    "tokens",
    Coverage("complete", refs=(SourceRef("coverage", "c" * 64, GENERATION),)),
)


def _view(*lanes, evidence=EVIDENCE, selection=SelectionRelation.MATCHED):
    return WorkspaceFlow(evidence, selection, lanes)


def _svg_edges(path):
    """Read the endpoints and control points serialized for each ribbon."""
    vertices = list(map(Decimal, re.findall(r"[0-9.]+", path)))
    assert len(vertices) == 16
    return vertices[1:8:2], list(reversed(vertices[9:16:2]))


def test_positive_bands_partition_one_fixed_scale_at_source_and_destination():
    huge = 10**350
    flow = _view(
        WorkspaceLane("workspace-a", None, huge, 0),
        WorkspaceLane("workspace-b", None, 3 * huge, 0),
        WorkspaceLane(None, "ambiguous", 2 * huge, 0),
    )
    chart = build_flow_geometry(flow)
    bands = [_svg_edges(row.path) for row in chart.lanes]
    thicknesses = [lower[0] - upper[0] for upper, lower in bands]
    assert thicknesses == [16, 48, 32]
    assert sum(thicknesses) == chart.source_height == 96
    for (upper, lower), thickness in zip(bands, thicknesses, strict=True):
        assert [bottom - top for top, bottom in zip(upper, lower, strict=True)] == [thickness] * 4
    assert [lower[0] for _, lower in bands[:-1]] == [upper[0] for upper, _ in bands[1:]]
    assert bands[0][1][-1] < bands[1][0][-1]
    assert bands[1][1][-1] < bands[2][0][-1]
    measured = sum(row.lane.measured for row in chart.lanes)
    assert measured == flow.allocated + flow.unallocated == flow.measured == flow.complete_total
    assert chart.measure == "cache_read" and chart.reason is None


def test_nonintegral_band_shares_round_cumulative_edges_without_gaining_width():
    flow = _view(*(WorkspaceLane(f"w{i}", None, 1, 0) for i in range(7)))
    chart = build_flow_geometry(flow)
    bands = [_svg_edges(row.path) for row in chart.lanes]
    widths = [bottom[0] - top[0] for top, bottom in bands]
    assert sum(widths) == 96
    assert max(widths) - min(widths) <= Decimal("0.0001")
    assert [Decimal(row.destination_y) for row in chart.lanes] == sorted(
        Decimal(row.destination_y) for row in chart.lanes
    )


def test_disjoint_lanes_keep_exact_accounting_for_zero_unknown_and_subresolution_positive():
    flow = _view(
        WorkspaceLane("large", None, 10**450, 2),
        WorkspaceLane("tiny", None, 1, 0),
        WorkspaceLane("zero", None, 0, 0),
        WorkspaceLane(None, "identity_unbound", None, 3),
        WorkspaceLane(None, "unmatched", 11, 0),
    )
    chart = build_flow_geometry(flow)
    assert [row.state for row in chart.lanes] == [
        "drawn",
        "below_resolution",
        "zero",
        "unknown",
        "below_resolution",
    ]
    assert [row.path is None for row in chart.lanes] == [False, True, True, True, True]
    assert chart.lanes[1].lane.measured == 1 and chart.lanes[2].lane.measured == 0
    assert chart.lanes[3].lane.measured is None
    assert flow.complete_total is None and flow.measured == 10**450 + 12
    assert sum(row.lane.unknown_amounts for row in chart.lanes) == 5


@pytest.mark.parametrize(
    ("lanes", "code"),
    [
        ((), "no_lanes"),
        ((WorkspaceLane("w", None, 0, 0),), "all_measured_zero"),
        ((WorkspaceLane(None, "ambiguous", None, 2),), "unknown_amounts_only"),
    ],
)
def test_no_fabricated_width_or_source_bar_for_absent_zero_or_unknown(lanes, code):
    chart = build_flow_geometry(_view(*lanes))
    assert chart.reason == code and chart.source_height is None
    assert len(chart.lanes) == len(lanes)
    assert all(row.path is None for row in chart.lanes)


def test_source_lanes_without_admitted_scope_or_additive_measure_cannot_form_a_chart():
    for evidence in (
        replace(EVIDENCE, measure="reasoning"),
        replace(EVIDENCE, unit="seconds"),
        replace(EVIDENCE, source=None, coverage=Coverage("unknown", ("no_source",))),
    ):
        chart = build_flow_geometry(_view(WorkspaceLane("w", None, 8, 0), evidence=evidence))
        assert chart.reason == "incompatible_source" and not chart.lanes


@pytest.mark.parametrize(
    ("lanes", "code"),
    [
        (tuple(WorkspaceLane(f"w{i}", None, 3, 0) for i in range(MAX_LANES + 1)), "lane_capacity"),
        ((WorkspaceLane("w" * 257, None, 8, 0),), "label_capacity"),
        ((WorkspaceLane("w", None, -1, 0),), "invalid_lanes"),
        ((WorkspaceLane("w", None, 1, 0), WorkspaceLane("w", None, 2, 0)), "invalid_lanes"),
    ],
)
def test_chart_refuses_oversized_or_invalid_geometry_without_truncating_rows(lanes, code):
    chart = build_flow_geometry(_view(*lanes))
    assert chart.reason == code and chart.source_height is None and not chart.lanes


class _Markup(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.elements = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))

    def matching(self, wanted):
        return [attrs for tag, attrs in self.elements if tag == wanted]


def _render(flow, *, supplied=True):
    templates = Path(__file__).parents[1] / "src/anthropic_throttle_proxy/ui/templates"
    env = Environment(
        loader=FileSystemLoader(templates),
        autoescape=select_autoescape(),
        undefined=StrictUndefined,
    )
    context = {"workspace_flow": flow}
    if supplied:
        context["workspace_flow_geometry"] = build_flow_geometry(flow)
    return env.get_template("partials/observatory_flow.html").render(context)


def test_ssr_keyboard_links_to_exact_rows_escape_labels_and_preserve_evidence():
    raw = '"><b>example</b>'
    flow = _view(
        WorkspaceLane(raw, None, 9, 0),
        WorkspaceLane("zero", None, 0, 0),
        WorkspaceLane(None, "ambiguous", None, 2),
        evidence=replace(EVIDENCE, coverage=Coverage("partial", ("coverage_gap",))),
        selection=SelectionRelation.INDEPENDENT_GLOBAL,
    )
    html = _render(flow)
    doc = _Markup(html)
    chart = doc.matching("svg")
    assert len(chart) == 1 and chart[0]["role"] == "group"
    assert chart[0]["aria-labelledby"] and chart[0]["aria-describedby"]
    assert len(doc.matching("path")) == 1 and len(doc.matching("table")) == 2
    links = doc.matching("a")
    assert len(links) == 3 and all(
        link.get("href", "").startswith("#ob-flow-lane-") for link in links
    )
    rows = {row["id"] for row in doc.matching("tr") if row.get("tabindex") == "-1"}
    assert {link["href"][1:] for link in links} == rows
    assert all(re.fullmatch(r"ob-flow-lane-[0-9a-f]{64}", row) for row in rows)
    assert set(rows) == {
        row.id for row in build_flow_geometry(replace(flow, lanes=flow.lanes[::-1])).lanes
    }
    assert not doc.matching("b") and "&lt;b&gt;example&lt;/b&gt;" in html
    assert (
        "Workspace" in html
        and "Unallocated" in html
        and "Unknown" in html
        and "Measured zero" in html
    )
    assert "Independent of the requested selection" in html and "coverage_gap" in html
    assert "2026-01-01T01:00:00+00:00" in html and "Measured source subtotal" in html
    assert (
        "cache read" in html
        and "(tokens)" in html
        and "<td>9</td>" in html
        and "<td>0</td>" in html
    )


def test_actual_builder_unallocated_zero_stays_inspectable_without_a_band():
    flow = build_workspace_flow(EVIDENCE, [FlowObservation("zero", 0)])
    html = _render(flow)
    assert "All measured amounts are zero" in html
    assert "Unallocated" in html and "<td>0</td>" in html and "Complete source total" in html
    assert len(_Markup(html).matching("a")) == 1 and "<svg" not in html


def test_huge_exact_counts_render_to_capacity_then_fail_closed_before_decimal_conversion():
    within = _view(WorkspaceLane("w", None, 10**999, 0))
    assert f"<td>{10**999}</td>" in _render(within)
    beyond = _view(WorkspaceLane("w", None, 10**5000, 0))
    html = _render(beyond)
    assert "value capacity" in html and "<svg" not in html
    assert "Independent coverage" in html and len(html) < 2_000


def test_no_context_keeps_the_existing_summary_and_capacity_never_draws_a_subset():
    flow = _view(*(WorkspaceLane(f"w{i}", None, 3, 0) for i in range(MAX_LANES + 1)))
    for supplied in (True, False):
        html = _render(flow, supplied=supplied)
        assert "Complete source total" in html and f"<td>{3 * (MAX_LANES + 1)}</td>" in html
        assert "<svg" not in html and "<a " not in html
        assert ("lane capacity" in html) is supplied
        assert "<dt>Independent coverage</dt>" in html
