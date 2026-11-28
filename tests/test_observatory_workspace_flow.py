"""Workspace accounting on synthetic, already-normalized inputs only."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import pytest
from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

from anthropic_throttle_proxy import usage_summary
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
    MappingPin,
    build_workspace_flow,
)

START = datetime(2026, 1, 1, tzinfo=UTC)
MID = START + timedelta(hours=1)
END = MID + timedelta(hours=1)
WINDOW = Window(START, END, half_open=True)
OBS_GEN = Generation("usage", "observations", "a" * 64)
MAP_GEN = Generation("registry", "relations", "b" * 64)
SOURCE = SourceRef("usage_snapshot", "c" * 64, OBS_GEN)
PROOF = SourceRef("interval_coverage", "d" * 64, OBS_GEN)
COMPLETE = Coverage("complete", refs=(PROOF,))
SCOPE = Scope("recorded_calls", (("provider", "p"), ("account", "a")), "registry_accounts")
EVIDENCE = Evidence(SOURCE, WINDOW, SCOPE, "fresh_input", "tokens", COMPLETE)
PIN = MappingPin("registry_workspace", MAP_GEN)
SOURCE_KEY = ("observations_source", "session", "opaque-entity")


@dataclass(frozen=True)
class Resolution:
    """A fixture of the frozen DTO, independent of the allocation implementation."""

    namespace: str = "registry_accounts"
    source_key: tuple[str, str, str] = SOURCE_KEY
    provider: str = "p"
    account: str | None = "a"
    relation_namespace: str | None = "registry_workspace"
    relation: tuple[str | None, str | None, str | None] | None = ("p1", "w1", "pane1")
    mapping_generation: Generation | None = MAP_GEN
    effective_window: Window | None = WINDOW
    match: Literal["unique", "ambiguous", "unmatched"] = "unique"


UNIQUE = Resolution()


def observation(amount, identity=UNIQUE, *, key="one", at=None):
    return FlowObservation(key, amount, source_key=SOURCE_KEY, identity=identity, observed_at=at)


def test_unequal_classes_each_conserve_exact_amount_without_hierarchy_double_counting():
    amounts = (19, 4, 33, 7)
    measured = []
    for measure, amount in zip(usage_summary.ADDITIVE_CLASSES, amounts, strict=True):
        view = build_workspace_flow(
            replace(EVIDENCE, measure=measure),
            [
                observation(amount),
                observation(2, replace(UNIQUE, match="unmatched", relation=None), key="two"),
                observation(0, replace(UNIQUE, relation=(None, "w2", None)), key="three"),
            ],
            mapping=PIN,
        )
        assert view.complete_total == view.measured == amount + 2
        assert view.allocated == amount and view.unallocated == 2
        assert [(lane.workspace, lane.measured) for lane in view.lanes if lane.workspace] == [
            ("w1", amount),
            ("w2", 0),
        ]
        assert sum(lane.measured for lane in view.lanes) == view.measured
        measured.append(view.measured)
    assert measured == [21, 6, 35, 9]


@pytest.mark.parametrize(
    ("identity", "mapping", "reason"),
    [
        (None, PIN, "identity_unbound"),
        (replace(UNIQUE, match="ambiguous", relation=None), PIN, "ambiguous"),
        (replace(UNIQUE, match="unmatched", relation=None), PIN, "unmatched"),
        (replace(UNIQUE, match="ambiguous"), PIN, "contradictory_mapping_assertion"),
        (replace(UNIQUE, relation=("p1", None, "pane1")), PIN, "workspace_unbound"),
        (replace(UNIQUE, account=None), PIN, "account_scope_unbound"),
        (replace(UNIQUE, account="b"), PIN, "provider_account_scope_mismatch"),
        (replace(UNIQUE, provider="q"), PIN, "provider_account_scope_mismatch"),
        (replace(UNIQUE, namespace="another_registry"), PIN, "identity_scope_mismatch"),
        (
            replace(UNIQUE, source_key=("observations_source", "pane", "opaque-entity")),
            PIN,
            "identity_scope_mismatch",
        ),
        (
            replace(UNIQUE, source_key=("other_source", "session", "opaque-entity")),
            PIN,
            "identity_scope_mismatch",
        ),
        (replace(UNIQUE, mapping_generation=OBS_GEN), PIN, "mapping_generation_mismatch"),
        (replace(UNIQUE, relation_namespace="other_targets"), PIN, "relation_namespace_mismatch"),
        (replace(UNIQUE, mapping_generation=None), PIN, "mapping_coverage_unbound"),
        (UNIQUE, None, "mapping_coverage_unbound"),
        (
            replace(UNIQUE, effective_window=Window(START, MID, half_open=True)),
            PIN,
            "mapping_window_not_contained",
        ),
        (replace(UNIQUE, effective_window=Window(START, END)), PIN, "invalid_effective_window"),
    ],
)
def test_ineligible_relation_never_moves_the_measured_amount(identity, mapping, reason):
    view = build_workspace_flow(EVIDENCE, [observation(83, identity)], mapping=mapping)
    assert (view.measured, view.allocated, view.unallocated) == (83, None, 83)
    assert len(view.lanes) == 1
    assert view.lanes[0].workspace is None and view.lanes[0].reason == reason
    assert view.evidence is EVIDENCE


def test_point_uses_half_open_mapping_and_aggregate_can_end_at_mapping_end():
    first_half = replace(UNIQUE, effective_window=Window(START, MID, half_open=True))
    view = build_workspace_flow(
        EVIDENCE,
        [observation(5, first_half, at=START), observation(9, first_half, key="two", at=MID)],
        mapping=PIN,
    )
    assert (view.allocated, view.unallocated) == (5, 9)
    within = replace(EVIDENCE, window=Window(START, MID, half_open=True))
    assert build_workspace_flow(within, [observation(12, first_half)], mapping=PIN).allocated == 12
    with pytest.raises(ValueError, match="outside observation evidence"):
        build_workspace_flow(EVIDENCE, [observation(6, at=END)], mapping=PIN)


@pytest.mark.parametrize("state", ["partial", "sampled", "unknown"])
def test_incomplete_independent_coverage_keeps_only_measured_subset_and_unknowns(state):
    evidence = replace(EVIDENCE, coverage=Coverage(state, ("report_gap",)))
    view = build_workspace_flow(
        evidence, [observation(0), observation(None, None, key="two")], mapping=PIN
    )
    assert view.measured == view.allocated == 0
    assert view.unallocated is None and view.unknown_amounts == 1
    assert view.complete_total is None and view.evidence.coverage.state == state


def test_no_rows_or_null_amount_is_not_observed_zero_even_with_coverage_proof():
    for observations in (None, [], [observation(None)]):
        view = build_workspace_flow(EVIDENCE, observations, mapping=PIN)
        assert view.measured is None and view.complete_total is None
    zero = build_workspace_flow(EVIDENCE, [observation(0)], mapping=PIN)
    assert zero.measured == zero.complete_total == 0


@pytest.mark.parametrize(
    "change",
    [
        {"measure": "reasoning"},
        {"measure": "tokens"},
        {"unit": "seconds"},
        {"coverage": Coverage("missing", ("input_missing",))},
        {"coverage": Coverage("rejected", ("input_rejected",))},
        {"source": None, "coverage": Coverage("unknown", ("source_unbound",))},
        {"window": None, "coverage": Coverage("unknown", ("window_unbound",))},
        {"scope": None, "coverage": Coverage("unknown", ("scope_unbound",))},
    ],
)
def test_unsupported_measure_or_unbound_source_does_not_turn_supplied_number_into_usage(change):
    view = build_workspace_flow(replace(EVIDENCE, **change), [observation(13)], mapping=PIN)
    assert view.measured is None and not view.lanes and view.reason


def test_independent_global_has_no_claim_to_account_scope_or_workspace():
    evidence = replace(EVIDENCE, scope=Scope("recorded_calls"))
    view = build_workspace_flow(evidence, [observation(13)], requested_scope=SCOPE, mapping=PIN)
    assert view.selection is SelectionRelation.INDEPENDENT_GLOBAL
    assert (view.measured, view.allocated, view.unallocated) == (13, None, 13)
    other = Scope("recorded_calls", (("provider", "p"), ("account", "b")), "registry_accounts")
    refused = build_workspace_flow(EVIDENCE, [observation(37)], requested_scope=other, mapping=PIN)
    assert refused.selection is SelectionRelation.UNSUPPORTED and refused.measured is None


def test_legacy_window_does_not_prove_relation_or_require_dropping_actual_marginal():
    evidence = replace(
        EVIDENCE, window=Window(START, END), coverage=Coverage("unknown", ("legacy_edges",))
    )
    view = build_workspace_flow(evidence, [observation(2)], mapping=PIN)
    assert (view.measured, view.allocated, view.unallocated) == (2, None, 2)


def test_unbound_key_or_target_scope_cannot_reuse_a_workspace_mapping():
    no_key = replace(observation(10), source_key=None)
    unallocated = build_workspace_flow(EVIDENCE, [no_key], mapping=PIN)
    assert unallocated.unallocated == 10 and unallocated.lanes[0].reason == "source_key_unbound"

    # The account namespace does not prove that an equal workspace string
    # was issued under the independently pinned relation namespace.
    narrow = replace(SCOPE, filters=(*SCOPE.filters, ("workspace", "w1")))
    unallocated = build_workspace_flow(
        replace(EVIDENCE, scope=narrow), [observation(8)], mapping=PIN
    )
    assert unallocated.unallocated == 8
    assert unallocated.lanes[0].reason == "relation_scope_unbound"


def test_two_disjoint_observations_of_same_identity_sum_once_each_order_independently():
    rows = [observation(10**24), observation(1, key="two"), observation(None, key="three")]
    view = build_workspace_flow(EVIDENCE, rows, mapping=PIN)
    assert view == build_workspace_flow(EVIDENCE, rows[::-1], mapping=PIN)
    assert view.measured == view.allocated == 10**24 + 1 and view.unknown_amounts == 1
    assert view.complete_total is None


def test_duplicate_input_refused_rather_than_double_counted_or_chosen_by_order():
    with pytest.raises(ValueError, match="duplicate observation"):
        build_workspace_flow(EVIDENCE, [observation(18), observation(3)], mapping=PIN)


@pytest.mark.parametrize("amount", [-1, True, 1.5])
def test_invalid_amount_not_coerced_into_token_counts(amount):
    with pytest.raises(ValueError, match="nonnegative integer"):
        build_workspace_flow(EVIDENCE, [observation(amount)], mapping=PIN)


def test_partial_is_semantic_source_coverage_not_a_dashboard_or_identity_link():
    templates = Path(__file__).parents[1] / "src/anthropic_throttle_proxy/ui/templates"
    env = Environment(
        loader=FileSystemLoader(templates),
        autoescape=select_autoescape("html"),
        undefined=StrictUndefined,
    )
    template = env.get_template("partials/observatory_flow.html")
    global_evidence = replace(
        EVIDENCE, scope=Scope("recorded_calls"), coverage=Coverage("partial", ("report_gap",))
    )
    partial = build_workspace_flow(
        global_evidence, [observation(0)], requested_scope=SCOPE, mapping=PIN
    )
    html = template.render(workspace_flow=partial)
    assert 'aria-labelledby="ob-workspace-flow-source-title"' in html
    assert '<th scope="row">Unallocated</th>' in html and "<td>0</td>" in html
    assert "Independent of the requested selection" in html and "Measured source subtotal" in html
    assert "usage_snapshot" in html and "report_gap" in html and "2026-01-01T02:00:00+00:00" in html
    assert "opaque-entity" not in html and "<a " not in html and "<svg" not in html
    assert SOURCE.loaded_sha256 not in html
    unavailable = template.render(workspace_flow=build_workspace_flow(EVIDENCE, None))
    assert "Unavailable" in unavailable and "<td>0</td>" not in unavailable
