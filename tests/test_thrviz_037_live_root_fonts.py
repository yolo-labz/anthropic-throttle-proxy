"""THRVIZ-037 SPACING-CONTRACT-v1 on the deployed live visuals, at root fonts 12-20 px.

R1: every live chart target is at least 24x24 CSS px at the smallest plot width the
stylesheet allows. R2: distinct targets never overlap. Plots are rendered as served:
inside the composed live panel (SSR, owner fixtures from the 16b tests) and by the live
client renderer (Node harness). The smallest plot width is resolved from
observatory-visuals.css with the cascade: min-width and min-inline-size are one logical
property group, so the most specific matching declaration wins.

Owners: live timeline SSR 2af9ace, live latency SSR aa1099b, gauges bdc95f9, panel
8e7ffe5, live client renderer bdaf57d; N23 live patches L4 d6c4873d, L5 d0734066.
"""

import json
import re
from functools import cache
from pathlib import Path

import pytest
from observatory_node_harness import run_observatory_node_case
from test_observatory_coherent_cut import _DOM
from test_observatory_live_dashboard import HARNESS, MODULES

from anthropic_throttle_proxy.ui import observatory_live_timeline

CSS_PATH = Path(observatory_live_timeline.__file__).parent / "static/observatory-visuals.css"
ROOTS = (12, 13, 14, 15, 15.6, 16, 17, 18, 19, 20)
OWNERS = {
    "live timeline": "SSR 2af9ace / client bdaf57d; 32-unit hit squares from L5 d0734066",
    "live latency": "SSR aa1099b / client bdaf57d; full-column hits from L4 d6c4873d",
}


def _split(text, sep):
    parts, depth, start = [], 0, 0
    for i, ch in enumerate(text):
        depth += ch in "([" and 1 or ch in ")]" and -1 or 0
        if depth == 0 and (ch == sep if sep != " " else ch.isspace()):
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return [p.strip() for p in parts if p.strip()]


def _rules():
    css = re.sub(r"/\*.*?\*/", "", CSS_PATH.read_text(), flags=re.S)
    rules, depth, start, order = [], 0, 0, 0
    for i, ch in enumerate(css):
        if ch == "{":
            if depth == 0:
                head, start = css[start:i].strip(), i + 1
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                if not head.startswith("@"):
                    decls = dict(
                        (k.strip(), v.strip())
                        for k, _, v in (d.partition(":") for d in css[start:i].split(";"))
                        if v.strip()
                    )
                    for selector in _split(head, ","):
                        rules.append((selector, decls, order))
                        order += 1
                start = i + 1
    return rules


RULES = _rules()
_SIMPLE = re.compile(r"([a-z]+)?((?:\.[\w-]+|\[[\w-]+(?:=\"[^\"]*\")?\])*)")


def _compound(compound, node):
    """(matches, specificity) for tag, .class, [attr], [attr="v"] and :is(...)."""
    if compound.startswith(":is(") and compound.endswith(")"):
        options = [_compound(part, node) for part in _split(compound[4:-1], ",")]
        best = max((spec for _, spec in options), default=(0, 0))
        return any(ok for ok, _ in options), best
    found = _SIMPLE.fullmatch(compound)
    if not found:
        return False, (0, 0)
    tag, rest = found.groups()
    classes = node.attrs.get("class", "").split()
    ok = tag is None or node.tag == tag
    count = 0
    for cls in re.findall(r"\.([\w-]+)", rest):
        ok, count = ok and cls in classes, count + 1
    for name, value in re.findall(r"\[([\w-]+)(?:=\"([^\"]*)\")?\]", rest):
        ok = ok and name in node.attrs and (not value or node.attrs[name] == value)
        count += 1
    return ok, (count, tag is not None)


def _match(selector, node, ancestors):
    *outer, last = _split(selector, " ")
    ok, spec = _compound(last, node)
    if not ok:
        return None
    total = list(spec)
    chain = list(ancestors)
    for compound in reversed(outer):
        while chain:
            hit, part = _compound(compound, chain.pop())
            if hit:
                total = [total[0] + part[0], total[1] + part[1]]
                break
        else:
            return None
    return tuple(total)


def _winning(node, ancestors, names):
    best = None
    for selector, decls, order in RULES:
        for name in names:
            if name in decls:
                spec = _match(selector, node, ancestors)
                if spec is not None and (best is None or (spec, order) >= best[0]):
                    best = ((spec, order), decls[name])
    return best and best[1]


def _length(value, node, ancestors, root):
    value = value.strip()
    if value.startswith("max(") and value.endswith(")"):
        return max(_length(part, node, ancestors, root) for part in _split(value[4:-1], ","))
    if value.startswith("var(") and value.endswith(")"):
        name, *fallback = _split(value[4:-1], ",")
        for element, above in [(node, ancestors)] + [
            (ancestors[i], ancestors[:i]) for i in reversed(range(len(ancestors)))
        ]:
            custom = _winning(element, above, (name,))
            if custom:
                return _length(custom, node, ancestors, root)
        return _length(fallback[0], node, ancestors, root)
    if value.endswith("rem"):
        return float(value[:-3]) * root
    if value.endswith("px"):
        return float(value[:-2])
    assert value == "0", value
    return 0.0


def _walk(node, ancestors=()):
    for child in node.contents:
        if hasattr(child, "tag"):
            yield child, ancestors
            yield from _walk(child, (*ancestors, child))


def _visual(ancestors):
    for node in reversed(ancestors):
        kind = node.attrs.get("data-observatory-live-chart") or node.attrs.get(
            "data-observatory-chart-container"
        )
        if kind in ("history", "latency"):
            return "live timeline" if kind == "history" else "live latency"
    return "other"


def _targets(svg):
    boxes = []
    for link, _ in _walk(svg):
        classes = link.attrs.get("class", "").split()
        if link.tag != "a" or "href" not in link.attrs or link.attrs.get("tabindex") == "-1":
            continue
        if "ob-viz__inspect--passive" in classes:
            continue
        shapes = []
        for shape, _ in _walk(link):
            if shape.tag in ("title", "desc") or shape.attrs.get("pointer-events") == "none":
                continue
            a = {k: float(v) for k, v in shape.attrs.items() if k in "x y width height cx cy r"}
            assert shape.tag in ("rect", "circle"), shape.tag
            if shape.tag == "rect":
                shapes.append((a["x"], a["y"], a["x"] + a["width"], a["y"] + a["height"]))
            else:
                shapes.append(
                    (a["cx"] - a["r"], a["cy"] - a["r"], a["cx"] + a["r"], a["cy"] + a["r"])
                )
        if shapes:
            boxes.append(tuple(f(s[i] for s in shapes) for i, f in enumerate((min, min, max, max))))
    return boxes


def _ssr_pages():
    import test_observatory_live_gauges as g
    import test_observatory_live_latency as lat
    import test_observatory_live_timeline as tl
    import test_observatory_live_view as view

    from anthropic_throttle_proxy.ui.observatory_live_gauges import build_live_gauges
    from anthropic_throttle_proxy.ui.observatory_live_latency import (
        build_live_latency_view,
        normalize_live_latency,
    )
    from anthropic_throttle_proxy.ui.observatory_live_timeline import build_live_timeline

    previous, now = lat._pair()
    gauges = g._envelope(gauges=[g._reading("In-flight requests", "3", "requests")])
    timelines = {
        "SSR owner fixture": (
            tl.series(tl.point(0, "0"), tl.point(10, "20"), tl.point(120, "60")),
            tl.series(tl.point(10, "0.25"), tl.point(120, "0.50"), key="b", label="Latency"),
        ),
        "SSR sparse 60 s": (tl.series(tl.point(0, "1"), tl.point(60, "2"), tl.point(120, "3")),),
    }
    for name, tracks in timelines.items():
        context = {
            "live_timeline": build_live_timeline(tracks),
            "live_latency": build_live_latency_view(normalize_live_latency(now, previous=previous)),
            "live_gauges": build_live_gauges(gauges),
        }
        envelope = view.envelope(gauges=[view.gauge()], subscriptions=[view.subscription()])
        yield name, view.render(envelope, context=context)


CLIENT = r"""
Object.assign(cases, {
  async dump() {
    const fs = await import('node:fs');
    const esc = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;');
    const ser = n => n.nodeType === 3 ? esc(n.textContent) : '<' + n.localName +
      Object.entries(n.attrs).map(([k, v]) => ' ' + k + '="' + esc(v) + '"').join('') + '>' +
      esc(n.raw || '') + n.childNodes.map(ser).join('') + '</' + n.localName + '>';
    const sets = {
      'client sparse': {history: [series([point(t0 - 900, '1'), point(t0 - 450, '2'),
        point(t0, '3')])], latency: [histogram()]},
      'client dense': {history: [series([...Array.from({length: 40},
        (_, i) => point(t0 - 900 + i, String(i % 5))), point(t0, '9')])], latency: [histogram()]},
    };
    const out = {};
    for (const [name, data] of Object.entries(sets)) {
      const f = await setup(); await f.advance(0); await f.reply(payload(data));
      const html = [['history', 'ob-viz ob-viz--timeline'], ['latency', 'ob-viz ob-viz--latency']]
        .map(([section, cls]) => {
          const node = f.root.querySelector('[data-observatory-chart-container="' + section + '"]');
          node.setAttribute('class', cls);  // the SSR container this section renders into
          return ser(node);
        });
      out[name] = '<section class="ob-viz ob-live-panel">' + html.join('') + '</section>';
      f.stop();
    }
    fs.writeFileSync('dump.json', JSON.stringify(out));
  },
});
"""


@cache
def _plots(tmp: Path):
    run = "await cases[process.env.DASHBOARD_CASE]();"
    run_observatory_node_case(
        tmp,
        HARNESS.replace(run, CLIENT + "\n" + run),
        "dump",
        modules=MODULES,
        entry_module="observatory_live_dashboard.js",
        environment_prefix="DASHBOARD",
    )
    pages = [*_ssr_pages(), *json.loads((tmp / "dump.json").read_text()).items()]
    plots = []
    for case, html in pages:
        for svg, ancestors in _walk(_DOM(html).root):
            if svg.tag == "svg" and _visual(ancestors) != "other":
                plots.append((case, _visual(ancestors), svg, ancestors, _targets(svg)))
    return plots


@pytest.mark.parametrize("root", ROOTS)
def test_live_chart_targets_hold_24px_without_overlap(root, tmp_path_factory):
    plots = _plots(tmp_path_factory.getbasetemp())
    assert {visual for _, visual, *_ in plots} == {"live timeline", "live latency"}
    problems = []
    for case, visual, svg, ancestors, boxes in plots:
        minimum = _winning(svg, ancestors, ("min-width", "min-inline-size"))
        plot_px = minimum and _length(minimum, svg, ancestors, root)
        scale = plot_px / float(svg.attrs["viewbox"].split()[2]) if plot_px else None
        where = f"{case} | {visual} ({OWNERS[visual]})"
        if boxes and scale is None:
            problems.append(f"{where}: no minimum plot width")
            continue
        small = [b for b in boxes if min(b[2] - b[0], b[3] - b[1]) * scale < 24 - 1e-9]
        if small:
            side = min(min(b[2] - b[0], b[3] - b[1]) for b in small) * scale
            problems.append(f"{where}: {len(small)}/{len(boxes)} targets < 24px (min {side:.3f})")
        overlaps = sum(
            1
            for i, a in enumerate(boxes)
            for b in boxes[i + 1 :]
            if min(a[2], b[2]) - max(a[0], b[0]) > 1e-9 and min(a[3], b[3]) - max(a[1], b[1]) > 1e-9
        )
        if overlaps:
            problems.append(f"{where}: {overlaps} overlapping target pairs")
    assert not problems, f"root {root}px:\n" + "\n".join(problems)
