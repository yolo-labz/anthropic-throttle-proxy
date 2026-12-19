"""Regression: the history module globals do not leak between tests.

App startup (``history.restore``) in one test used to leave ``_restored_through``
set, so a later test kept older ring points as a "restored prefix"
(``test_collection_uses_local_authoritative_gauges_and_actual_closed_points``
failed only after ``test_observatory_constraint_boundaries``).

The two tests are a deliberate order pair in a file with no reset of its own: the
first dirties every history global and leaves them dirty; the second proves the
autouse ``_isolate_history_ring`` fixture in conftest.py handed it a clean module.
"""

from __future__ import annotations

from anthropic_throttle_proxy import history


def test_a_dirty_every_history_global_and_leave_it():
    history._restored_through = 123.0
    history.observe(200, 0.5)
    history.observe(500, 0.1)
    history.record(0, 0, 4, now=100.0)
    history.observe(200, 0.2)
    history._level_at["t"] = ("x", 1.0)
    assert history.restored_through() == 123.0


def test_b_next_test_sees_pristine_history():
    assert history.restored_through() is None
    assert not history.series()
    assert (history._served, history._errors, history._tok_out) == (0, 0, 0)
    assert (history._tok_in, history._tok_in_fresh) == (0, 0)
    assert not history._durations
    assert not history._level_at
