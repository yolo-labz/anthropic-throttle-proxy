"""Regression for the visible SVG label omitted from inspection-link names."""

from test_observatory_coherent_cut import _DOM, _by_id
from test_observatory_flow_geometry import WorkspaceLane, _render, _view
from test_observatory_recorded_flow_geometry import render, row, selected, summary

from anthropic_throttle_proxy.ui.observatory_recorded_flow_geometry import build_recorded_flow


def inspect_visible_names(html):
    document = _DOM(html).root
    for svg in document.elements("svg"):
        for link in svg.elements("a"):
            for label in link.elements("text"):
                # aria-hidden glyphs are still visible. Speech users need the drawn text.
                visible = "".join(label.contents).strip()
                name = link.attrs["aria-label"]
                assert visible and visible in name
                target = _by_id(document, link.attrs["href"][1:])
                assert target.tag == "tr" and target.attrs["tabindex"] == "-1"
                yield visible, name, list(target.elements("td"))[0].text()


def test_workspace_ribbon_names_include_visible_number_and_exact_amount():
    flow = _view(WorkspaceLane("w1", None, 7, 0), WorkspaceLane(None, "identity_unbound", 3, 1))
    allocated, unallocated = list(inspect_visible_names(_render(flow)))
    assert allocated[0] == "1" and "workspace w1" in allocated[1].lower()
    assert allocated[2] == "7" and "7 tokens" in allocated[1]
    assert unallocated[0] == "2" and "unallocated" in unallocated[1].lower()
    assert unallocated[2] == "3" and "3 tokens" in unallocated[1]
    assert "subtotal" in unallocated[1] and "1 unknown" in unallocated[1]


def test_recorded_node_names_include_truncated_visible_label_and_exact_amount():
    detailed_model = "visible model label plus a retained full identity"
    flow = build_recorded_flow(summary(row(model=detailed_model)), selected())
    labels = list(inspect_visible_names(render(flow)))
    assert len(labels) == 3
    [(visible, name, amount)] = [label for label in labels if label[0].endswith("…")]
    assert visible in name and detailed_model in name
    assert amount == "25" and "25 tokens" in name
