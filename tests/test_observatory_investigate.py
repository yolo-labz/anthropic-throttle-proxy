from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader, StrictUndefined

from anthropic_throttle_proxy.ui import observatory_investigate as investigate
from anthropic_throttle_proxy.ui.observatory_evidence import (
    Coverage,
    Evidence,
    Generation,
    Scope,
    SourceRef,
    Window,
)

START = datetime(2026, 11, 28, 12, tzinfo=UTC)
END = START + timedelta(minutes=3)
WINDOW = Window(START, END, 60, half_open=True)
SCOPE = Scope("gateway_requests", (("provider", "test"),), "test-namespace")
INTERVAL = investigate.IntervalSelectionRef("opaque-interval-key", WINDOW, SCOPE)
GEN = Generation("fixture-authority", "fixture-generation", "a" * 64)
SOURCE = SourceRef("fixture-measurements", "b" * 64, GEN)
PROOF = SourceRef("fixture-coverage", "c" * 64, GEN)
COMPLETE = Coverage("complete", refs=(PROOF,))


def evidence(*, scope=SCOPE, window=WINDOW, coverage=COMPLETE, measure="errors", unit="count"):
    return Evidence(SOURCE, window, scope, measure, unit, coverage)


def series(points, *, proof=None, selection=INTERVAL, outer=None):
    proof = proof or evidence()
    value = investigate.MeasuredSeries(selection, tuple(points), proof)
    return investigate.ConsumerResult("observed", value, outer or proof, None)


def render(view):
    templates = Path(investigate.__file__).parent / "templates"
    env = Environment(
        loader=FileSystemLoader(templates), autoescape=True, undefined=StrictUndefined
    )
    return env.get_template("partials/observatory_investigate.html").render(investigate=view)


def test_w17_digest_is_summary_only_even_with_supplied_interval_points():
    summary = investigate.SummarySelectionRef("9" * 64)
    source = series((investigate.MeasuredPoint(START, 42763),))
    view = investigate.build_investigate(investigate.TimelineInput(summary, (source,)))
    html = render(view)
    assert "Summary only" in html
    assert "42763" not in html and summary.loaded_sha256 not in html
    assert not view.selected and not view.independent and view.records is None


def test_supplied_utc_points_keep_zero_precision_and_gap_without_interpolation():
    gap = Window(START + timedelta(minutes=1), START + timedelta(minutes=2), half_open=True)
    proof = evidence(coverage=Coverage("partial", ("restart_gap",), (PROOF,), (gap,)))
    offset = timezone(timedelta(hours=-3))
    after = gap.end.astimezone(offset)
    source = series(
        (investigate.MeasuredPoint(after, 2**53 + 1), investigate.MeasuredPoint(START, 0)),
        proof=proof,
    )
    view = investigate.build_investigate(investigate.TimelineInput(INTERVAL, (source,)))
    (panel,) = view.selected
    assert [(row.observed_at, row.value) for row in panel.rows] == [
        (START, 0),
        (gap.end, 2**53 + 1),
    ]
    assert all(row.observed_at.tzinfo is UTC for row in panel.rows)
    html = render(view)
    assert "<td>0</td>" in html and "9007199254740993" in html
    assert "not a complete total" in html and "restart_gap" in html and "Known UTC gaps" in html
    assert html.count("<tr>") == 3


@pytest.mark.parametrize("value", [True, -1, float("nan"), float("inf"), "0"])
def test_point_rejects_invalid_measurements(value):
    with pytest.raises(ValueError):
        investigate.MeasuredPoint(START, value)


def test_instant_and_selection_require_explicit_utc_edge_semantics():
    with pytest.raises(ValueError, match="time zones"):
        investigate.MeasuredPoint(START.replace(tzinfo=None), 0)
    with pytest.raises(ValueError, match="half-open"):
        investigate.IntervalSelectionRef("opaque", Window(START, END), SCOPE)
    with pytest.raises(ValueError, match="exact W17"):
        investigate.SummarySelectionRef("A" * 64)


@pytest.mark.parametrize(
    "which", ["duplicate", "end", "before", "gap", "window", "grain", "key", "outer", "scope"]
)
def test_incompatible_series_is_refused_as_a_whole(which):
    gap = Window(START + timedelta(minutes=1), START + timedelta(minutes=2), half_open=True)
    proof = evidence(coverage=Coverage("partial", ("restart_gap",), (PROOF,), (gap,)))
    times = {
        "duplicate": START,
        "end": END,
        "before": START - timedelta(seconds=1),
        "gap": gap.start,
    }
    options = {}
    if which == "window":
        proof = evidence(window=Window(START, END - timedelta(minutes=1), 60, half_open=True))
    elif which == "grain":
        proof = evidence(window=Window(START, END, half_open=True))
    elif which == "key":
        options["selection"] = investigate.IntervalSelectionRef("other-key", WINDOW, SCOPE)
    elif which == "outer":
        options["outer"] = evidence(unit="seconds")
    elif which == "scope":
        proof = evidence(scope=Scope("gateway_requests", (("provider", "other"),)))
    points = (
        investigate.MeasuredPoint(START, 97019),
        investigate.MeasuredPoint(times.get(which, gap.end), 43042),
    )
    source = series(points, proof=proof, **options)
    view = investigate.build_investigate(investigate.TimelineInput(INTERVAL, (source,)))
    (panel,) = view.selected + view.unavailable
    assert panel.status == "rejected" and panel.rows is None
    html = render(view)
    assert "Unavailable (rejected)" in html and "97019" not in html and "43042" not in html


def test_independent_global_remains_separate_without_converting_measures():
    chosen = series((investigate.MeasuredPoint(START, 0),))
    latency = series(
        (investigate.MeasuredPoint(START, 0.5),), proof=evidence(measure="latency", unit="seconds")
    )
    global_series = series(
        (investigate.MeasuredPoint(START, 90871),), proof=evidence(scope=Scope("fleet_population"))
    )
    view = investigate.build_investigate(
        investigate.TimelineInput(INTERVAL, (global_series, chosen, latency))
    )
    assert len(view.selected) == 2 and len(view.independent) == 1
    html = render(view)
    selected, global_html = html.split('aria-label="Independent global observations"')
    assert "latency (seconds)" in selected and "errors (count)" in selected
    assert "90871" not in selected and "90871" in global_html
    assert "fleet_population" in global_html and "not filtered" in global_html


@pytest.mark.parametrize("status", ["missing", "unknown", "rejected"])
def test_unavailability_is_not_an_observed_empty_series(status):
    proof = evidence(coverage=Coverage(status, ("fixture_unavailable",)))
    reason = investigate.Reason("fixture_unavailable", "Fixture measured nothing <check>.")
    unavailable = investigate.ConsumerResult(status, None, proof, reason)
    observed_empty = series(())
    view = investigate.build_investigate(
        investigate.TimelineInput(INTERVAL, (unavailable, observed_empty))
    )
    assert {panel.status: panel.rows for panel in view.selected + view.unavailable} == {
        status: None,
        "observed": (),
    }
    html = render(view)
    assert f"Unavailable ({status})" in html and "This is not a zero" in html
    assert "&lt;check&gt;" in html and "<table>" not in html


def test_unresolved_or_contradictory_envelope_never_emits_values():
    points = (investigate.MeasuredPoint(START, 76391),)
    unresolved = series(points, proof=evidence(coverage=Coverage("unknown", ("missing_proof",))))
    malformed = investigate.ConsumerResult(
        "missing", series(points).value, evidence(), investigate.Reason("missing", "Unavailable.")
    )
    view = investigate.build_investigate(
        investigate.TimelineInput(INTERVAL, (unresolved, malformed))
    )
    assert {panel.status for panel in view.selected + view.unavailable} == {"unknown", "rejected"}
    assert "76391" not in render(view)


def record(at=START, *, source=SOURCE, namespace=SCOPE.identity_namespace, key="opaque-record-key"):
    return investigate.ExactRecord(
        investigate.ExactRecordRef(source, namespace, "fixture:record", key), at
    )


def exact(rows, *, proof=None, selection=INTERVAL):
    proof = proof or evidence(measure="record", unit="count")
    subset = investigate.ExactRecordSubset(selection, tuple(rows), proof)
    return investigate.ConsumerResult("observed", subset, proof, None)


def test_exact_record_projection_displays_only_time_and_kind():
    records = exact((record(),))
    view = investigate.build_investigate(investigate.TimelineInput(INTERVAL, exact_records=records))
    html = render(view)
    assert "fixture:record" in html and "2026-11-28T12:00:00+00:00" in html
    assert "opaque-record-key" not in html and "opaque-interval-key" not in html
    assert SCOPE.identity_namespace not in html and SOURCE.loaded_sha256 not in html
    assert "<a " not in html
    summary = investigate.SummarySelectionRef("8" * 64)
    assert "fixture:record" not in render(
        investigate.build_investigate(investigate.TimelineInput(summary, exact_records=records))
    )


@pytest.mark.parametrize("conflict", ["digest", "namespace", "end", "gap", "duplicate", "global"])
def test_incompatible_exact_record_subset_never_leaks_rows(conflict):
    proof = evidence(measure="record", unit="count")
    if conflict == "digest":
        bad = record(source=SourceRef(SOURCE.kind, "d" * 64, GEN), key="bad")
    elif conflict == "namespace":
        bad = record(namespace="different", key="bad")
    elif conflict == "end":
        bad = record(END, key="bad")
    elif conflict == "gap":
        gap = Window(START + timedelta(minutes=1), END, half_open=True)
        proof = evidence(coverage=Coverage("partial", ("restart_gap",), (PROOF,), (gap,)))
        bad = record(gap.start, key="bad")
    elif conflict == "global":
        proof = evidence(
            scope=Scope("fleet_population", identity_namespace=SCOPE.identity_namespace)
        )
        bad = record(key="different")
    else:
        bad = record(START + timedelta(seconds=1))
    view = investigate.build_investigate(
        investigate.TimelineInput(INTERVAL, exact_records=exact((record(), bad), proof=proof))
    )
    assert view.records.status == "rejected" and view.records.rows is None
    assert "fixture:record" not in render(view)


def test_absence_and_observed_empty_subset_have_different_language():
    no_records = investigate.build_investigate(investigate.TimelineInput(INTERVAL))
    empty_records = investigate.build_investigate(
        investigate.TimelineInput(INTERVAL, exact_records=exact(()))
    )
    assert "no subset was supplied" in render(no_records)
    assert "does not establish that no events occurred" in render(empty_records)


def test_multiple_series_with_the_same_source_measure_unit_and_scope_are_refused():
    first = series((investigate.MeasuredPoint(START, 64127),))
    second = series((investigate.MeasuredPoint(START + timedelta(seconds=1), 59243),))
    view = investigate.build_investigate(investigate.TimelineInput(INTERVAL, (first, second)))
    assert [panel.reason.code for panel in view.selected] == [
        "duplicate_series",
        "duplicate_series",
    ]
    assert all(panel.rows is None for panel in view.selected)
    html = render(view)
    assert "64127" not in html and "59243" not in html


def test_wrong_typed_payloads_do_not_promote_records_or_series():
    records = exact((record(),))
    points = series((investigate.MeasuredPoint(START, 98147),))
    view = investigate.build_investigate(investigate.TimelineInput(INTERVAL, (records,), points))
    assert view.records.reason.code == "invalid_records"
    assert view.selected[0].reason.code == "invalid_series"
    assert "fixture:record" not in render(view) and "98147" not in render(view)


def test_exact_record_kind_must_be_a_safe_code():
    with pytest.raises(ValueError, match="kind code"):
        investigate.ExactRecordRef(SOURCE, "fixture-namespace", "<unsafe kind>", "record-key")


def test_empty_subset_without_an_admitted_namespace_is_unresolved():
    scope = Scope("gateway_requests", (("provider", "test"),))
    interval = investigate.IntervalSelectionRef("other-interval", WINDOW, scope)
    subset = exact((), proof=evidence(scope=scope), selection=interval)
    view = investigate.build_investigate(investigate.TimelineInput(interval, exact_records=subset))
    assert view.records.status == "unknown" and view.records.rows is None
    assert "namespace is unresolved" in render(view)
