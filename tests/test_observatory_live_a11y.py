"""THRVIZ-037 live-cut accessibility fixes, proven with the real live modules (no browser)."""

from pathlib import Path

import pytest
from observatory_node_harness import run_observatory_node_case
from test_observatory_live_dashboard import HARNESS, MODULES

RUN = "await cases[process.env.DASHBOARD_CASE]();"
# Add the Pause control to the existing fixture DOM before the dashboard mounts.
SEAMS = (
    (
        "  root.append(resume);\n",
        "  root.append(resume);\n  const pause = doc.createElement('button');\n"
        "  pause.setAttribute('data-observatory-pause-live', ''); pause.hidden = true;\n"
        "  root.append(pause);\n",
    ),
    ("reply, status, resume};", "reply, status, resume, pause};"),
)

CASES = r"""
Object.assign(cases, {
  async resume_keeps_focus_on_the_control() {
    const f = await heldFragment(), {ac, exact} = f;
    f.resume.focus(); f.resume.dispatchEvent(new Event('click')); await tick();
    assert.equal(f.doc.activeElement, f.resume, 'focus must stay on Resume');
    assert.equal(cells(exact)[1], '93', 'a focused control does not hold the update');
    assert.equal(row(ac, 'used_percent'), exact);
    await nextPoll(f, payload({observed_at: t1 + 10, subscriptions: [subscription({
      used_percent: '95', observed_at: t1 + 10})]}));
    assert.equal(cells(exact)[1], '95', 'focus on Resume keeps live delivery running');
    assert.equal(f.doc.activeElement, f.resume);
    f.stop();
  },
  async explicit_pause_holds_values_and_announces_once() {
    const f = await seededSubscription(), {ac, exact} = f;
    assert.equal(f.pause.hidden, false);
    assert.equal(f.pause.getAttribute('aria-pressed'), 'false');
    assert.equal(f.status.textContent, 'Live feed connected.');
    const writes = countWrites(f.status);
    f.pause.focus(); f.pause.dispatchEvent(new Event('click')); await tick();
    assert.equal(f.pause.getAttribute('aria-pressed'), 'true');
    assert.match(f.status.textContent, /Live updates paused\. Select Resume live charts/);
    assert.equal(writes(), 1, 'pausing announces exactly once');
    await nextPoll(f, newerSubscription());
    await nextPoll(f, payload({observed_at: t1 + 10, subscriptions: [subscription({
      used_percent: '95', observed_at: t1 + 10})]}));
    assert.equal(cells(exact)[1], '90', 'explicit pause holds every shown value');
    assert.equal(writes(), 1, 'steady pause is not re-announced on each poll');
    f.resume.focus(); f.resume.dispatchEvent(new Event('click')); await tick();
    assert.equal(f.pause.getAttribute('aria-pressed'), 'false');
    assert.equal(cells(exact)[1], '95'); assert.equal(row(ac, 'used_percent'), exact);
    assert.equal(f.status.textContent, 'Live feed connected.');
    assert.equal(writes(), 2, 'resuming announces once');
    assert.equal(f.calls.length, 3, 'pausing never starts or stops a poller');
    f.stop();
  },
  async inspection_hold_is_announced_once() {
    const f = await seededSubscription(), {exact} = f;
    const writes = countWrites(f.status);
    f.doc.activeElement = exact;
    await nextPoll(f, newerSubscription());
    assert.match(f.status.textContent, /held while you inspect/);
    await nextPoll(f, newerSubscription());
    assert.equal(writes(), 1, 'implicit hold is announced once, not per poll');
    assert.equal(cells(exact)[1], '90');
    f.doc.activeElement = null; f.doc.dispatchEvent(new Event('focusout'));
    await f.advance(0);
    assert.equal(f.status.textContent, 'Live feed connected.');
    assert.equal(cells(exact)[1], '93'); assert.equal(writes(), 2);
    f.stop();
  },
  async chart_links_never_sit_inside_role_img() {
    const f = await setup(); await f.advance(0);
    const a = subscription();
    await f.reply(payload({subscriptions: [a], latency: [histogram()],
      history: [series([point(t0 - 10, '0'), point(t0, '2')])]}));
    const svgs = f.root.querySelectorAll('svg');
    assert.ok(svgs.length >= 3);
    for (const svg of svgs) {
      if (svg.querySelectorAll('a').length) assert.notEqual(svg.getAttribute('role'), 'img');
    }
    assert.equal(chart(f.root, a.key).querySelector('svg').getAttribute('role'), 'img');
    f.stop();
  },
  async latency_bars_have_a_focus_mark_and_full_column_hit_area() {
    const f = await setup(); await f.advance(0);
    await f.reply(payload({latency: [histogram({buckets: [
      {upper_bound_seconds: '0.1', cumulative_count: '2'},
      {upper_bound_seconds: '1', cumulative_count: '2'},
      {upper_bound_seconds: '+Inf', cumulative_count: '5'}]})]}));
    const lc = chart(f.root, 'duration-model-one');
    const links = lc.querySelector('[' + P + 'marks]').children;
    assert.equal(links.length, 3);
    for (const link of links) {
      const [bar, hit] = link.children;
      assert.equal(bar.getAttribute('class'), 'ob-viz__mark');
      assert.equal(hit.getAttribute('class'), 'ob-viz__hit');
      assert.equal(hit.getAttribute('y'), '18'); assert.equal(hit.getAttribute('height'), '90');
      assert.equal(hit.getAttribute('x'), bar.getAttribute('x'));
      assert.equal(hit.getAttribute('width'), bar.getAttribute('width'));
    }
    assert.equal(mark(lc, '1').children[0].getAttribute('height'), '0',
      'a zero-count bar still has a visible, full-height focus target');
    f.stop();
  },
  async dense_history_exposes_bins_not_overlapping_points() {
    const f = await setup(); await f.advance(0);
    const points = Array.from({length: 40}, (_, i) => point(t0 - 900 + i, String(i % 5)));
    points.push(point(t0, '9'));
    await f.reply(payload({history: [series(points)]}));
    const hc = chart(f.root, 'inflight-history');
    const marks = hc.querySelector('[' + P + 'marks]').children;
    assert.equal(marks.length, 41);
    for (const link of marks) {
      assert.equal(link.getAttribute('tabindex'), '-1');
      assert.match(link.getAttribute('class'), /ob-viz__inspect--passive/);
      assert.match(link.getAttribute('aria-label'), /^Inflight \(requests\): \d at /);
    }
    const bins = hc.querySelector('[' + P + 'bins]').children;
    assert.ok(bins.length >= 2 && bins.length <= 18, String(bins.length));
    let total = 0, previousEnd = -Infinity;
    for (const bin of bins) {
      assert.equal(bin.getAttribute('tabindex'), '0');
      const hit = bin.children[0], x = Number(hit.getAttribute('x'));
      const width = Number(hit.getAttribute('width')), height = Number(hit.getAttribute('height'));
      assert.ok(width * MIN_SCALE >= 24 && height * MIN_SCALE >= 24, width + 'x' + height);
      assert.ok(x >= previousEnd - 1e-9, 'aggregation bins never overlap'); previousEnd = x + width;
      total += Number(bin.getAttribute('aria-label').match(/: (\d+) observations? from/)[1]);
      const target = f.doc.getElementById(bin.getAttribute('href').slice(1));
      assert.ok(target, 'bin links to an exact row');
    }
    assert.equal(total, 41, 'every plotted observation belongs to exactly one bin');
    f.stop();
  },
  async sparse_history_points_have_24px_hit_squares() {
    const f = await setup(); await f.advance(0);
    await f.reply(payload({history: [series([point(t0 - 900, '1'), point(t0 - 450, '2'),
      point(t0, '3')])]}));
    const hc = chart(f.root, 'inflight-history');
    const marks = hc.querySelector('[' + P + 'marks]').children;
    assert.equal(marks.length, 3);
    for (const link of marks) {
      assert.equal(link.getAttribute('tabindex'), '0');
      const [circle, hit] = link.children;
      assert.equal(hit.getAttribute('class'), 'ob-viz__hit');
      assert.ok(Number(hit.getAttribute('width')) * MIN_SCALE >= 24);
      assert.equal(Number(hit.getAttribute('x')) + 16, Number(circle.getAttribute('cx')));
      assert.equal(Number(hit.getAttribute('y')) + 16, Number(circle.getAttribute('cy')));
    }
    assert.equal(hc.querySelector('[' + P + 'bins]').children.length, 0);
    f.stop();
  },
  async latency_targets_are_24px_and_disjoint() {
    const f = await setup(); await f.advance(0);
    const bounds = ['0.1', '0.25', '0.5', '1', '2.5', '5', '10', '25', '60', '120', '300', '600',
      '+Inf'];
    await f.reply(payload({latency: [histogram({count: '13', buckets: bounds.map((b, i) =>
      ({upper_bound_seconds: b, cumulative_count: String(i + 1)}))})]}));
    const links = chart(f.root, 'duration-model-one').querySelector('[' + P + 'marks]').children;
    assert.equal(links.length, 13);
    let previousEnd = -Infinity;
    for (const link of links) {
      const hit = link.children[1], x = Number(hit.getAttribute('x'));
      const width = Number(hit.getAttribute('width'));
      assert.ok(width * MIN_SCALE >= 24 && Number(hit.getAttribute('height')) * MIN_SCALE >= 24);
      assert.ok(x >= previousEnd); previousEnd = x + width;
    }
    f.stop();
  },
});
// Live history and latency plots: viewBox 664 wide, CSS min-width 510px.
const MIN_SCALE = 510 / 664;
function countWrites(node) {
  const proto = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(node), 'textContent');
  let count = 0;
  Object.defineProperty(node, 'textContent', {configurable: true,
    get() { return proto.get.call(this); },
    set(value) { count += 1; proto.set.call(this, value); }});
  return () => count;
}
"""


def ssr_pages():
    """Live latency and timeline partials as served, from their own owner fixtures."""
    from test_observatory_live_latency import _pair, normalize_live_latency
    from test_observatory_live_latency import _render as render_latency
    from test_observatory_live_timeline import point, series
    from test_observatory_live_timeline import render as render_timeline

    from anthropic_throttle_proxy.ui.observatory_live_timeline import build_live_timeline

    previous, now = _pair()
    timeline = build_live_timeline((series(point(0, "1"), point(60, "2")),), instance_id="t")
    return {
        "latency": render_latency(normalize_live_latency(now, previous=previous)),
        "timeline": render_timeline(timeline),
    }


def test_ssr_svgs_with_links_are_groups_not_images() -> None:
    from test_observatory_coherent_cut import _DOM

    for name, page in ssr_pages().items():
        svgs = [s for s in _DOM(page).root.elements("svg") if list(s.elements("a"))]
        assert svgs, name
        assert all(s.attrs.get("role") == "group" for s in svgs), name


CSS = (
    Path(__file__).resolve().parents[1]
    / "src/anthropic_throttle_proxy/ui/static/observatory-visuals.css"
).read_text()


def test_ssr_latency_bucket_links_have_a_mark_and_a_focus_ring_hit_area() -> None:
    from test_observatory_coherent_cut import _DOM

    focus = CSS.split(".ob-viz svg .ob-viz__inspect:is(:hover, :focus-visible) > .ob-viz__hit {")
    assert len(focus) == 2 and "stroke: var(--ctp-sky)" in focus[1].split("}")[0]
    assert ".ob-viz svg .ob-viz__hit { fill: transparent;" in CSS
    links = [
        a
        for a in _DOM(ssr_pages()["latency"]).root.elements("a")
        if "-bin-" in a.attrs.get("href", "")
    ]
    assert len(links) == 13
    for link in links:
        bar, hit = [n for n in link.contents if hasattr(n, "tag")]
        assert bar.attrs["class"] == "ob-viz__mark" and hit.attrs["class"] == "ob-viz__hit"
        assert (hit.attrs["y"], hit.attrs["height"]) == ("18", "90")
        assert hit.attrs["x"] == bar.attrs["x"] and hit.attrs["width"] == bar.attrs["width"]


MIN_SCALE = 510 / 664  # live plots: viewBox width 664, CSS min-width 510px


def test_ssr_live_targets_are_24px_or_aggregated() -> None:
    from test_observatory_coherent_cut import _DOM
    from test_observatory_live_timeline import point, render, series

    from anthropic_throttle_proxy.ui.observatory_live_timeline import build_live_timeline

    assert "min-width: 510px" in CSS
    assert ".ob-viz svg .ob-viz__inspect--passive > .ob-viz__hit { pointer-events: none; }" in CSS
    html_links = CSS.split(".ob-viz a.ob-viz__inspect:not(svg *):not(:has(svg)) {")[1].split("}")[0]
    assert "min-block-size: 24px" in html_links and "min-inline-size: 24px" in html_links

    sparse = _DOM(ssr_pages()["timeline"]).root
    for link in [a for a in sparse.elements("a") if a.attrs.get("tabindex") == "0"]:
        hit = [n for n in link.contents if hasattr(n, "tag")][-1]
        assert hit.attrs["class"] == "ob-viz__hit"
        assert float(hit.attrs["width"]) * MIN_SCALE >= 24

    points = [point(i, "1") for i in range(30)] + [point(3600, "2")]
    dense = _DOM(render(build_live_timeline((series(*points),), instance_id="d"))).root
    svg_links = [a for a in dense.elements("a") if "data-observatory-chart-id" in a.attrs]
    assert len(svg_links) == 31
    assert all(a.attrs["tabindex"] == "-1" for a in svg_links)
    assert all("ob-viz__inspect--passive" in a.attrs["class"] for a in svg_links)
    [aggregate] = [a for a in dense.elements("a") if a.attrs.get("href") == "#d-exact"]
    assert "31 plotted observations" in aggregate.text()

    latency = _DOM(ssr_pages()["latency"]).root
    hits = [r for r in latency.elements("rect") if r.attrs.get("class") == "ob-viz__hit"]
    assert len(hits) == 13
    spans = sorted((float(h.attrs["x"]), float(h.attrs["width"])) for h in hits)
    assert all(w * MIN_SCALE >= 24 and 90 * MIN_SCALE >= 24 for _, w in spans)
    assert all(a + w <= b for (a, w), (b, _) in zip(spans, spans[1:], strict=False))


def harness(extra: str = CASES) -> str:
    source = HARNESS
    for old, new in (*SEAMS, (RUN, extra + "\n" + RUN)):
        assert source.count(old) == 1, old
        source = source.replace(old, new)
    return source


@pytest.mark.parametrize(
    "case",
    [
        "resume_keeps_focus_on_the_control",
        "explicit_pause_holds_values_and_announces_once",
        "inspection_hold_is_announced_once",
        "chart_links_never_sit_inside_role_img",
        "latency_bars_have_a_focus_mark_and_full_column_hit_area",
        "dense_history_exposes_bins_not_overlapping_points",
        "sparse_history_points_have_24px_hit_squares",
        "latency_targets_are_24px_and_disjoint",
    ],
)
def test_live_dashboard_a11y(case: str, tmp_path: Path) -> None:
    run_observatory_node_case(
        tmp_path,
        harness(),
        case,
        modules=MODULES,
        entry_module="observatory_live_dashboard.js",
        environment_prefix="DASHBOARD",
    )
