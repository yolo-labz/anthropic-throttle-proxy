"""Independent review of N23's THRVIZ-037 live-cut fixes L1-L5 (N03). Synthetic data only.

Reuses N23's harness: the real live modules in the deterministic Node fake DOM. The fake
DOM does not dispatch focus events by itself, so each case scripts the event order.
"""

from pathlib import Path

import pytest
from observatory_node_harness import run_observatory_node_case
from test_observatory_live_a11y import CASES, harness, ssr_pages
from test_observatory_live_dashboard import MODULES

REVIEW_CASES = r"""
Object.assign(cases, {
  async pause_toggle_releases_when_activated_again() {
    const f = await seededSubscription(), {exact} = f;
    f.pause.focus(); f.pause.dispatchEvent(new Event('click')); await tick();
    assert.equal(f.pause.getAttribute('aria-pressed'), 'true');
    // A toggle button (aria-pressed) must change state on each activation.
    f.pause.dispatchEvent(new Event('click')); await tick();
    assert.equal(f.pause.getAttribute('aria-pressed'), 'false', 'second press must release');
    assert.equal(f.root.getAttribute('data-observatory-chart-frozen'), null);
    await nextPoll(f, newerSubscription());
    assert.equal(cells(exact)[1], '93', 'released pause lets live values through');
    f.stop();
  },
  async focus_move_inside_panel_is_not_reannounced_browser_order() {
    // Chromium/Firefox order: during focusout activeElement is <body> (null here) and the
    // microtask queued by the focusout listener runs before focusin is dispatched.
    const f = await seededSubscription(), {exact} = f;
    const writes = countWrites(f.status);
    f.doc.activeElement = exact; f.doc.dispatchEvent(new Event('focusin')); await tick();
    assert.match(f.status.textContent, /held while you inspect/);
    assert.equal(writes(), 1);
    f.doc.activeElement = null; f.doc.dispatchEvent(new Event('focusout')); await tick();
    f.doc.activeElement = f.ac; f.doc.dispatchEvent(new Event('focusin')); await tick();
    assert.match(f.status.textContent, /held while you inspect/);
    assert.equal(writes(), 1, 'moving focus between two inspected elements must not re-announce');
    f.stop();
  },
  async focus_move_inside_panel_is_not_reannounced_settled_order() {
    // Control: the new element is already active when the focus events are handled.
    const f = await seededSubscription(), {exact} = f;
    const writes = countWrites(f.status);
    f.doc.activeElement = exact; f.doc.dispatchEvent(new Event('focusin')); await tick();
    f.doc.activeElement = f.ac;
    f.doc.dispatchEvent(new Event('focusout')); f.doc.dispatchEvent(new Event('focusin'));
    await tick();
    assert.equal(writes(), 1);
    f.stop();
  },
  async client_chart_groups_keep_an_accessible_name() {
    const f = await setup(); await f.advance(0);
    await f.reply(payload({subscriptions: [subscription()], latency: [histogram()],
      history: [series([point(t0 - 10, '0'), point(t0, '2')])]}));
    const groups = [...f.root.querySelectorAll('svg')]
      .filter(s => s.getAttribute('role') === 'group');
    assert.ok(groups.length >= 2, String(groups.length));
    for (const svg of groups) {
      assert.ok((svg.getAttribute('aria-label') || '').trim(), 'unnamed group');
    }
    f.stop();
  },
});
"""


def test_ssr_chart_groups_keep_an_accessible_name() -> None:
    from test_observatory_coherent_cut import _DOM

    for name, page in ssr_pages().items():
        root = _DOM(page).root
        texts = {n.attrs["id"]: n.text().strip() for n in root.elements() if "id" in n.attrs}
        groups = [s for s in root.elements("svg") if s.attrs.get("role") == "group"]
        assert groups, name
        for svg in groups:
            label = svg.attrs.get("aria-label", "").strip()
            by = [texts.get(i, "") for i in svg.attrs.get("aria-labelledby", "").split()]
            assert label or (by and all(by)), (name, svg.attrs)


@pytest.mark.parametrize(
    "case",
    [
        "pause_toggle_releases_when_activated_again",
        "focus_move_inside_panel_is_not_reannounced_browser_order",
        "focus_move_inside_panel_is_not_reannounced_settled_order",
        "client_chart_groups_keep_an_accessible_name",
    ],
)
def test_live_review(case: str, tmp_path: Path) -> None:
    run_observatory_node_case(
        tmp_path,
        harness(CASES + REVIEW_CASES),
        case,
        modules=MODULES,
        entry_module="observatory_live_dashboard.js",
        environment_prefix="DASHBOARD",
    )
