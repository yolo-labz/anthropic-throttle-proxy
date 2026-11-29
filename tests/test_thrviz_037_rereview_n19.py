"""N19 re-review of N23 L2b (8d4d088d). Test-only; reuses N23's Node fake-DOM harness.

L2b moved the status announcement after focus settles, but the focusout listener
still flushes pending live values in a microtask. In browser order (activeElement is
<body> during focusout, and microtasks run before focusin) a focus move between two
inspected elements therefore releases the implicit hold and changes the values
under the user's focus.
"""

from pathlib import Path

import pytest
from observatory_node_harness import run_observatory_node_case
from test_observatory_live_a11y import CASES, harness
from test_observatory_live_dashboard import MODULES

REVIEW_CASES = r"""
Object.assign(cases, {
  async held_values_survive_a_focus_move_inside_the_panel_browser_order() {
    const f = await seededSubscription(), {exact} = f;
    f.doc.activeElement = exact; f.doc.dispatchEvent(new Event('focusin')); await tick();
    await nextPoll(f, newerSubscription());
    assert.equal(cells(exact)[1], '90', 'inspection holds the shown value');
    f.doc.activeElement = null; f.doc.dispatchEvent(new Event('focusout')); await tick();
    f.doc.activeElement = f.ac; f.doc.dispatchEvent(new Event('focusin')); await tick();
    await f.advance(0);
    assert.equal(cells(exact)[1], '90',
      'RED: focusout flush (observatory_live.js:272) released the hold on an inner move');
    f.stop();
  },
  async held_values_release_once_focus_really_leaves() {
    const f = await seededSubscription(), {exact} = f;
    f.doc.activeElement = exact; f.doc.dispatchEvent(new Event('focusin')); await tick();
    await nextPoll(f, newerSubscription());
    f.doc.activeElement = null; f.doc.dispatchEvent(new Event('focusout'));
    await f.advance(0);
    assert.equal(cells(exact)[1], '93', 'leaving the panel applies the newest values');
    f.stop();
  },
});
"""


@pytest.mark.parametrize(
    "case",
    [
        "held_values_survive_a_focus_move_inside_the_panel_browser_order",
        "held_values_release_once_focus_really_leaves",
    ],
)
def test_live_rereview(case: str, tmp_path: Path) -> None:
    run_observatory_node_case(
        tmp_path,
        harness(CASES + REVIEW_CASES),
        case,
        modules=MODULES,
        entry_module="observatory_live_dashboard.js",
        environment_prefix="DASHBOARD",
    )
