"""N04 review of N23 L5b 8067e4a7: the 510 px floor must not move plots that already passed.

Uses N23's own cascade helpers (tests/test_thrviz_037_live_root_fonts.py, c9c98474) and
compares every live plot's resolved minimum width with and without the L5b rule.
"""

from __future__ import annotations

import pytest
import test_thrviz_037_live_root_fonts as n23

L5B = (
    ".ob-live-panel [data-observatory-live-chart] .ob-viz__scroller "
    "svg.ob-viz__plot[data-observatory-chart-plot]"
)
FLOOR_PX = 510.0


def _minimum(svg, ancestors, root, rules):
    saved = n23.RULES
    n23.RULES = rules
    try:
        value = n23._winning(svg, ancestors, ("min-width", "min-inline-size"))
        return value and n23._length(value, svg, ancestors, root)
    finally:
        n23.RULES = saved


@pytest.fixture(scope="module")
def plots(tmp_path_factory):
    return n23._plots(tmp_path_factory.mktemp("n04-l5b"))


def test_the_l5b_rule_is_present_once():
    assert [s for s, *_ in n23.RULES].count(L5B) == 1


@pytest.mark.parametrize("root", n23.ROOTS)
def test_l5b_only_lifts_a_plot_to_the_floor(plots, root):
    # Intent (8067e4a7 message): "Live plots never shrink below 510px". So the new
    # minimum must be max(old minimum, 510 px); a plot already at or above the
    # floor must keep its old width.
    before_rules = [rule for rule in n23.RULES if rule[0] != L5B]
    moved = []
    for case, visual, svg, ancestors, _ in plots:
        before = _minimum(svg, ancestors, root, before_rules)
        after = _minimum(svg, ancestors, root, n23.RULES)
        if after != max(before or 0.0, FLOOR_PX):
            moved.append(f"{case} | {visual}: {before} -> {after} px")
    assert not moved, f"root {root}px:\n" + "\n".join(moved)


def test_every_live_plot_sits_in_a_scrolling_container(plots):
    # A plot wider than its container scrolls inside .ob-viz__scroller (overflow: auto)
    # instead of widening the page.
    scroller = [
        sel
        for sel, decls, _ in n23.RULES
        if sel == ".ob-viz .ob-viz__scroller" and "overflow" in decls
    ]
    assert scroller
    for case, visual, _svg, ancestors, _ in plots:
        classes = [a.attrs.get("class", "") for a in ancestors]
        assert any("ob-viz__scroller" in c.split() for c in classes), (case, visual)
        assert any("ob-viz" in c.split() for c in classes), (case, visual)
