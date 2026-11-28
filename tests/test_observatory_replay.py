from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

import pytest
from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

from anthropic_throttle_proxy.ui.observatory_evidence import (
    Coverage,
    Evidence,
    Generation,
    Scope,
    SourceRef,
    Window,
)
from anthropic_throttle_proxy.ui.observatory_replay import (
    ConsumerResult,
    PhysicalAttemptEvent,
    Reason,
    build_replay,
)

_START = datetime(2026, 1, 1, tzinfo=UTC)
_END = _START + timedelta(minutes=5)
_WINDOW = Window(_START, _END, half_open=True)
_SCOPE = Scope("synthetic-source-partition", (("provider", "synthetic"),), "synthetic-ns")
_GEN = Generation("fixture", "event-generation", "a" * 64)
_SOURCE = SourceRef("fixture_events", "b" * 64, _GEN)
_PROOF = SourceRef("fixture_coverage", "c" * 64, _GEN)
_GAP = Window(_START + timedelta(minutes=1), _START + timedelta(minutes=2), half_open=True)


@dataclass(frozen=True)
class Interval:
    """Structural stand-in for the pinned N17 supplied interval DTO."""

    key: str = "do-not-render-selection-token"
    window: Window = _WINDOW
    scope: Scope = _SCOPE
    kind: Literal["selected_interval"] = "selected_interval"


_SELECTION = Interval()


def _event(key: str, *, at: datetime = _START, tie: str | None = None) -> PhysicalAttemptEvent:
    return PhysicalAttemptEvent(
        kind="physical_attempt",
        event_id=f"fixture-event-{key}",
        at=at,
        tie_key=tie if tie is not None else key,
        logical_work_id="do-not-render-logical-work",
        gateway_request_id="do-not-render-gateway",
        attempt_id=("fixture-source", "physical_attempt", f"fixture-attempt-{key}"),
        retry_parent_id=None,
        outcome=None,
    )


def _evidence(coverage: Coverage | None = None) -> Evidence:
    return Evidence(
        _SOURCE,
        _WINDOW,
        _SCOPE,
        "physical_attempts",
        "attempts",
        coverage or Coverage("complete", refs=(_PROOF,)),
    )


def _observed(
    *events: PhysicalAttemptEvent, evidence: Evidence | None = None
) -> ConsumerResult[tuple[PhysicalAttemptEvent, ...]]:
    return ConsumerResult("observed", events, evidence or _evidence(), None)


def test_replay_orders_only_by_supplied_instant_and_tie_and_shows_declared_gap():
    first = replace(_event("a"), outcome="failed")
    same_time = replace(
        _event("b", at=_START.astimezone(timezone(timedelta(hours=-3)))),
        outcome="cancelled",
    )
    retry = replace(
        _event("c", at=_GAP.end + timedelta(microseconds=1)),
        retry_parent_id=first.attempt_id,
        outcome="succeeded",
    )
    evidence = _evidence(Coverage("sampled", ("sampled_at_source",), (_PROOF,), (_GAP,)))
    view = build_replay(_SELECTION, _observed(retry, same_time, first, evidence=evidence))
    assert view == build_replay(_SELECTION, _observed(first, retry, same_time, evidence=evidence))
    assert view.status == "observed"
    assert view.coverage == evidence.coverage
    assert [row.at for row in view.rows] == [_START, _START, _GAP.end + timedelta(microseconds=1)]
    assert [row.outcome for row in view.rows] == ["failed", "cancelled", "succeeded"]
    assert [row.retry for row in view.rows] == ["not_supplied", "not_supplied", "parent_supplied"]


def test_only_explicit_typed_parent_resolves_and_unknown_outcome_stays_unknown():
    candidate = _event("a")
    retry = replace(
        _event("b"), retry_parent_id=("fixture-source", "physical_attempt", candidate.event_id)
    )
    view = build_replay(_SELECTION, _observed(retry, candidate))
    assert view.status == "observed"
    assert [(row.retry, row.outcome) for row in view.rows] == [
        ("not_supplied", None),
        ("parent_unresolved", None),
    ]


@pytest.mark.parametrize(
    ("events", "code"),
    [
        ((_event("a"), _event("b", tie="a")), "event_order_collision"),
        (
            (_event("a"), replace(_event("b"), event_id="fixture-event-a")),
            "event_identity_collision",
        ),
        (
            (_event("a"), replace(_event("b"), attempt_id=_event("a").attempt_id)),
            "event_identity_collision",
        ),
        ((_event("a", at=_END),), "event_window_or_parent_scope_mismatch"),
        (
            (_event("a", at=_START - timedelta(microseconds=1)),),
            "event_window_or_parent_scope_mismatch",
        ),
        ((_event("a", at=_START.replace(tzinfo=None)),), "event_fields_invalid"),
        (
            (replace(_event("a"), retry_parent_id=("different-source", "physical_attempt", "a")),),
            "event_window_or_parent_scope_mismatch",
        ),
        (
            (replace(_event("a"), retry_parent_id=("fixture-source", "gateway_request", "a")),),
            "event_window_or_parent_scope_mismatch",
        ),
        (
            (replace(_event("a"), retry_parent_id=_event("a").attempt_id),),
            "event_window_or_parent_scope_mismatch",
        ),
        ((replace(_event("a"), outcome="success"),), "event_fields_invalid"),
        (
            ({"gateway_request_id": "fixture", "physical_attempt_count": 2},),
            "gateway_summary_not_event_input",
        ),
    ],
)
def test_refuses_entire_event_set_on_conflict(events, code):
    view = build_replay(_SELECTION, _observed(_event("ok", at=_GAP.end), *events))
    assert view.status == "rejected"
    assert not view.rows
    assert view.reason.code == code


def test_attested_gap_is_half_open_and_rejects_contradicting_event():
    evidence = _evidence(Coverage("partial", ("gap_attested",), (_PROOF,), (_GAP,)))
    outside = _observed(_event("a", at=_GAP.end), evidence=evidence)
    inside = _observed(_event("a", at=_GAP.start), evidence=evidence)
    assert build_replay(_SELECTION, outside).status == "observed"
    view = build_replay(_SELECTION, inside)
    assert not view.rows
    assert view.reason.code == "event_inside_gap"
    assert view.coverage == evidence.coverage
    assert "Independently evidenced gaps" in _render(view)


@pytest.mark.parametrize(
    ("selection", "code"),
    [
        (replace(_SELECTION, kind="w17_summary"), "event_selection_invalid"),
        (replace(_SELECTION, key=""), "event_selection_invalid"),
        (replace(_SELECTION, window=Window(_START, _END)), "event_selection_invalid"),
        (
            replace(_SELECTION, window=Window(_START, _END, grain_seconds=60, half_open=True)),
            "event_window_or_parent_scope_mismatch",
        ),
        (
            replace(_SELECTION, scope=Scope(_SCOPE.population, _SCOPE.filters, "other-namespace")),
            "event_window_or_parent_scope_mismatch",
        ),
        (
            replace(
                _SELECTION,
                scope=Scope(
                    _SCOPE.population, (("account", "other-account"),), _SCOPE.identity_namespace
                ),
            ),
            "event_window_or_parent_scope_mismatch",
        ),
    ],
)
def test_filters_use_exact_interval_window_and_scope_not_summary_or_global(selection, code):
    view = build_replay(selection, _observed(_event("a")))
    assert view.status == "rejected"
    assert not view.rows
    assert view.reason.code == code


@pytest.mark.parametrize(
    "overrides",
    [
        {"source": None},
        {"source": SourceRef("fixture_events", "b" * 64)},
        {"window": None},
        {"scope": None},
        {"measure": None},
        {"unit": None},
        {"scope": Scope("synthetic-source-partition", (("provider", "synthetic"),))},
    ],
)
def test_unbound_provenance_is_unknown_not_observed_empty(overrides):
    evidence = replace(_evidence(Coverage("partial", ("subset",))), **overrides)
    selection = replace(_SELECTION, scope=evidence.scope or _SCOPE)
    view = build_replay(selection, _observed(_event("a"), evidence=evidence))
    assert view.status == "unknown"
    assert not view.rows
    assert view.reason.code == "event_provenance_unbound"


@pytest.mark.parametrize(
    ("updates", "code"),
    [
        ({"attempt_id": None}, "required_attempt_identity_unavailable"),
        ({"event_id": ""}, "event_provenance_unbound"),
        ({"tie_key": ""}, "event_provenance_unbound"),
    ],
)
def test_unbound_required_identity_never_receives_fallback(updates, code):
    view = build_replay(_SELECTION, _observed(replace(_event("a"), **updates)))
    assert view.status == "unknown"
    assert not view.rows
    assert view.reason.code == code


@pytest.mark.parametrize("status", ["missing", "unknown", "rejected"])
def test_unavailable_contract_requires_reason_and_no_values(status):
    reason = Reason("not_available", "No qualifying evidence supplied.")
    evidence = _evidence(Coverage(status, ("not_available",)))
    good = ConsumerResult(status, None, evidence, reason)
    view = build_replay(_SELECTION, good)
    assert view.status == status
    assert view.reason == reason
    assert not view.rows
    for bad in (replace(good, value=(_event("a"),)), replace(good, reason=None)):
        assert build_replay(_SELECTION, bad).reason.code == "event_result_invalid"
    observed = _observed(_event("a"), evidence=evidence)
    assert build_replay(_SELECTION, observed).reason.code == "event_coverage_unavailable"


def test_refuses_raw_result_and_out_of_range_utc_conversion():
    assert build_replay(_SELECTION, {"status": "observed"}).reason.code == "event_result_invalid"
    before_utc_min = datetime.min.replace(tzinfo=timezone(timedelta(hours=1)))
    view = build_replay(_SELECTION, _observed(_event("a", at=before_utc_min)))
    assert view.status == "rejected"
    assert view.reason.code == "event_fields_invalid"


def _render(view) -> str:
    root = Path(__file__).resolve().parents[1] / "src/anthropic_throttle_proxy/ui/templates"
    environment = Environment(
        loader=FileSystemLoader(root), autoescape=select_autoescape(), undefined=StrictUndefined
    )
    return environment.get_template("partials/observatory_replay.html").render(replay=view)


def test_partial_renders_gaps_utc_and_retry_state_but_no_opaque_keys_or_controls():
    evidence = _evidence(Coverage("sampled", ("sampled_at_source",), (_PROOF,), (_GAP,)))
    retry = replace(_event("a"), retry_parent_id=("fixture-source", "physical_attempt", "absent"))
    html = _render(build_replay(_SELECTION, _observed(retry, evidence=evidence)))
    assert "Sampled coverage" in html
    assert "sampled_at_source" in html
    assert "Independently evidenced gaps" in html
    assert 'datetime="2026-01-01T00:01:00+00:00"' in html
    assert 'datetime="2026-01-01T00:02:00+00:00"' in html
    assert "Retry parent not in supplied events" in html
    assert "Outcome unknown" in html
    assert "<ol>" in html
    for marker in (
        "fixture-event",
        "fixture-attempt",
        "do-not-render",
        "<a ",
        "<script",
        "<button",
        "hx-",
    ):
        assert marker not in html


def test_partial_distinguishes_observed_empty_subset_and_unavailable():
    evidence = _evidence(Coverage("sampled", ("subset",)))
    empty = _render(build_replay(_SELECTION, _observed(evidence=evidence)))
    assert "No attempt events were supplied for this interval" in empty
    assert "does not establish continuous coverage" in empty
    assert "Sampled coverage" in empty
    unavailable = ConsumerResult("missing", None, evidence, Reason("no_events", "No <events>."))
    html = _render(build_replay(_SELECTION, unavailable))
    assert "Replay unavailable" in html
    assert "No &lt;events&gt;." in html
    assert "No attempt events were supplied for this interval" not in html
    assert "<ol>" not in html
    unavailable = replace(unavailable, evidence=_evidence())
    assert "Complete coverage" not in _render(build_replay(_SELECTION, unavailable))
