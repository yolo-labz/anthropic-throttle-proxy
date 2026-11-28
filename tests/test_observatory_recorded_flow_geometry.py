"""Synthetic source selection, accounting, geometry and SSR contract tests."""

import re
from collections import defaultdict
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

from anthropic_throttle_proxy import usage_summary as us
from anthropic_throttle_proxy.ui.observatory import build_view
from anthropic_throttle_proxy.ui.observatory_recorded_flow_geometry import build_recorded_flow

START = datetime(2026, 1, 1, tzinfo=UTC)
END = START + timedelta(hours=1)
PIN = "a" * 64


def row(provider="alpha", model="same", role="turn", *, i=0, fields=(3, 2, 7, 13, 11)):
    return us.Row(
        provider, model, f"pane-{i % 14}", role, i, dict(zip(us.TOKEN_CLASSES, fields, strict=True))
    )


def summary(*rows, skipped=0, rejected=0):
    return us.Summary(END, START, END, 10, skipped, list(rows), rejected, PIN)


def selected(measure="tokens", **filters):
    return {"provider": "", "model": "", "role": "", "measure": measure} | filters


def test_pinned_91_row_representative_cardinality_draws_both_stages_and_retains_every_row():
    pairs = [(f"p{i % 6}", f"model{i % 12}") for i in range(12)] + [("p5", "model0")]
    rows = [row(*pairs[i % 13], us.ROLES[i % 2], i=i) for i in range(91)]
    source = summary(*rows)
    table = build_view(source, {}, now=END.timestamp())
    flow = build_recorded_flow(source, table["selected"])
    assert flow.digest == PIN and flow.window == (START, END)
    assert flow.total.amount == table["total"]["value"] == 91 * 25
    assert flow.total.unknown == 0 and len(flow.source_rows) == 91
    graph = flow.graph
    assert graph is not None
    assert [sum(n.stage == i for n in graph.nodes) for i in range(3)] == [6, 13, 2]
    assert len(flow.groups) == 26
    assert {n.label for n in graph.nodes if n.stage == 2} == {"Model turns", "Compaction"}
    assert len({n.id for n in graph.nodes}) == len(graph.nodes)
    same_name = [n for n in graph.nodes if n.stage == 1 and n.label == "model0"]
    assert len(same_name) == 2 and same_name[0].id != same_name[1].id
    assert sum(g.cell.amount for g in flow.groups) == flow.total.amount
    assert len({g.key for g in flow.groups}) == 26

    by_source = defaultdict(list)
    by_target = defaultdict(list)
    for link in graph.links:
        by_source[link.source].append(link)
        by_target[link.target].append(link)
        assert link.height > 0 and link.path
    for node in graph.nodes:
        for ends in (by_source[node.id], by_target[node.id]):
            if ends:
                assert sum(link.cell.amount for link in ends) == node.cell.amount
                assert sum(link.height for link in ends) == node.height
    for stage in (0, 1):
        links = [edge for edge in graph.links if edge.stage == stage]
        assert sum(edge.height for edge in links) == graph.scale_height
        assert sum(edge.cell.amount for edge in links) == flow.total.amount
        for edge in links:
            upper, lower = edge.path.split(" L ")
            top = list(map(Decimal, re.findall(r"[0-9.]+", upper)[1::2]))
            bottom = list(map(Decimal, re.findall(r"[0-9.]+", lower)[1::2]))[::-1]
            assert [b - a for a, b in zip(top, bottom, strict=True)] == [
                Decimal(edge.height) / 10000
            ] * 4
    markup = Markup(render(flow))
    assert len(markup.tags["path"]) == 39 and len(markup.tags["a"]) == 60
    assert "Inspect all 91 accepted source row(s)" in render(flow)


@pytest.mark.parametrize("measure", ["tokens", "requests", *us.TOKEN_CLASSES])
def test_filters_and_partial_totals_match_protected_w17_exact_metrics(measure):
    source = summary(
        row("alpha", "same", "turn", i=2),
        row("alpha", "same", "turn", i=0, fields=(None, 0, None, 0, None)),
        row("alpha", "same", "compaction", i=99),
        row("beta", "same", "turn", i=30),
        row("alpha", "other", "turn", i=52),
        skipped=2,
        rejected=1,
    )
    scope = selected(measure, provider="alpha", model="same", role="turn")
    table = build_view(source, scope, now=END.timestamp())
    flow = build_recorded_flow(source, table["selected"])
    assert (flow.total.amount, flow.total.unknown) == (
        table["total"]["value"],
        table["total"]["unknown"],
    )
    assert flow.selection == scope and len(flow.source_rows) == 2
    assert (flow.files_skipped, flow.rejected_rows) == (2, 1)
    assert flow.groups[0].cell == flow.total
    assert len(flow.graph.links) == 2
    assert len({n.id for n in flow.graph.nodes}) == 3
    if measure == "tokens":
        assert flow.total.amount == 25 and flow.total.unknown == 2
    assert flow.lower_bound


def test_huge_counts_quantize_conservatively_and_zero_unknown_never_draw_fake_width():
    huge = 10**350
    source = summary(
        row(model="a", fields=(huge, 0, 0, 0, 0)),
        row(model="b", fields=(2 * huge, 0, 0, 0, 0)),
        row(model="tiny", fields=(1, 0, 0, 0, 0)),
        row(model="zero", fields=(0, 0, 0, 0, 0)),
        row(model="unknown", fields=(None,) * 5),
    )
    flow = build_recorded_flow(source, selected("fresh_input"))
    assert flow.total.amount == 3 * huge + 1 and flow.total.unknown == 1
    links = [edge for edge in flow.graph.links if edge.stage == 1]
    assert [edge.cell.amount for edge in links] == [huge, 2 * huge, 1, None, 0]
    assert [edge.path is None for edge in links] == [False, False, True, True, True]
    assert sum(edge.height for edge in links) == flow.graph.scale_height
    ratio = Decimal(links[1].height) / Decimal(links[0].height)
    assert abs(ratio - 2) < Decimal("0.00001")
    assert flow.source_rows[3].cell.amount == 0
    assert flow.source_rows[4].cell.amount is None


@pytest.mark.parametrize(
    ("source", "scope", "reason"),
    [
        (replace(summary(row()), loaded_sha256=None), selected(), "unbound_source"),
        (None, selected(), "unbound_source"),
        (summary(row()), {"measure": "tokens"}, "unsupported_selection"),
        (summary(row()), selected() | {"account": "alias"}, "unsupported_selection"),
        (summary(row()), selected("capacity"), "unsupported_selection"),
        (summary(row()), selected(provider="beta"), "no_selected_rows"),
        (summary(row(fields=(0,) * 5)), selected(), "measured_zero"),
        (summary(row(fields=(None,) * 5)), selected(), "unknown_amounts"),
    ],
)
def test_honest_no_geometry_states(source, scope, reason):
    flow = build_recorded_flow(source, scope)
    assert flow.graph is None and flow.reason == reason


def test_dense_graph_does_not_drop_rows_or_fake_a_top_n_and_supports_narrower_scope():
    rows = [row(f"p{i % 6}", f"model{i}", i=i) for i in range(91)]
    flow = build_recorded_flow(summary(*rows), selected())
    assert flow.graph is None and flow.reason == "geometry_capacity"
    assert len(flow.source_rows) == len(flow.groups) == 91
    assert flow.total.amount == 91 * 25
    narrower = build_recorded_flow(summary(*rows), selected(provider="p0"))
    assert narrower.graph is not None and len(narrower.source_rows) == 16
    full = build_recorded_flow(summary(*([row()] * us.MAX_ROWS)), selected())
    assert len(full.source_rows) == us.MAX_ROWS and full.graph is not None
    assert full.total.amount == us.MAX_ROWS * 25
    refused = build_recorded_flow(summary(*([row()] * (us.MAX_ROWS + 1))), selected())
    assert refused.reason == "source_capacity" and not refused.source_rows


def test_inline_capacity_guard_does_not_approximate_unrenderable_exact_values():
    flow = build_recorded_flow(summary(row(fields=(10**6000, 0, 0, 0, 0))), selected())
    assert flow.reason == "amount_capacity" and flow.total.amount is None
    assert "inline renderer capacity" in render(flow)


class Markup(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.tags = defaultdict(list)
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.tags[tag].append(dict(attrs))


def render(flow):
    templates = Path(__file__).parents[1] / "src/anthropic_throttle_proxy/ui/templates"
    env = Environment(
        loader=FileSystemLoader(templates),
        autoescape=select_autoescape(),
        undefined=StrictUndefined,
    )
    return env.get_template("partials/observatory_recorded_flow.html").render(recorded_flow=flow)


def test_ssr_escapes_labels_and_all_keyboard_marks_resolve_to_exact_rows():
    source = summary(
        row(model='a"><b>x</b>'),
        row(model="zero", fields=(0,) * 5),
        row(model="unknown", fields=(None,) * 5),
        skipped=2,
    )
    flow = build_recorded_flow(source, selected())
    html = render(flow)
    doc = Markup(html)
    assert PIN in html and END.isoformat() in html and "recorded role" in html.lower()
    assert "&lt;b&gt;x&lt;/b&gt;" in html and not doc.tags["b"]
    assert "Measured zero" in html and "Unknown" in html and "≥ 25" in html
    assert "Source-wide omissions" in html and "complete history" in html
    assert len(doc.tags["svg"]) == 1 and doc.tags["svg"][0]["role"] == "group"
    assert len(doc.tags["table"]) >= 2
    ids = [a["id"] for tags in doc.tags.values() for a in tags if "id" in a]
    assert len(set(ids)) == len(ids)
    assert doc.tags["a"] and all(a["href"][1:] in ids for a in doc.tags["a"])
    assert all(a["tabindex"] == "0" and a.get("aria-label") for a in doc.tags["a"])
    assert not doc.tags["script"]
    assert "Accounted tokens" in html and "Recorded source attribution" in html
    assert "Geometry capacity" in render(
        build_recorded_flow(summary(*(row(model=f"w{i}") for i in range(91))), selected())
    )
