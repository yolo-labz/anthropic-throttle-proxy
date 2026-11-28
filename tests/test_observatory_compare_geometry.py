"""Synthetic Comparison/Period fixtures; no production loader or source I/O."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import aiohttp_jinja2
import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape
from test_observatory_coherent_cut import _DOM, _by_id, _get, _signed_in
from test_observatory_coherent_cut import cut as _coherent_fixture

from anthropic_throttle_proxy.ui.observatory_compare import Comparison, Period, build_w07_comparison
from anthropic_throttle_proxy.ui.observatory_compare_geometry import build_comparison_geometry
from anthropic_throttle_proxy.ui.observatory_evidence import (
    Coverage,
    Evidence,
    Generation,
    Scope,
    SourceRef,
    Window,
)

coherent_app = _coherent_fixture

_START = datetime(2026, 11, 24, 9, tzinfo=UTC)
_HOUR = timedelta(hours=1)
_CUTOFF = _START + 2 * _HOUR


def _period(index, *, total=None, subtotal=None, rows=3, known=3):
    start = _START + index * _HOUR
    generation = Generation("fixture-authority", "fixture-gen", "a" * 64)
    source = SourceRef("fixture-marginals", "b" * 64, generation)
    coverage = Coverage("complete", refs=(SourceRef("fixture-independent", "c" * 64, generation),))
    evidence = Evidence(
        source,
        Window(start, start + _HOUR, 3600, True),
        Scope("gateway_requests_utc:all"),
        "output_tokens",
        "tokens",
        coverage,
    )
    return Period(
        evidence, _CUTOFF + index * _HOUR, rows, known, subtotal if total is None else total, total
    )


def _pair(baseline, current, *, status="comparable", delta=None, reason=""):
    return Comparison(
        status, reason, (baseline, current), delta, "hour", _CUTOFF, "c" * 64, "d" * 64
    )


def _render(view, *, include_geometry=True, **other):
    templates = Path(__file__).resolve().parents[1] / "src/anthropic_throttle_proxy/ui/templates"
    env = Environment(loader=FileSystemLoader(templates), autoescape=select_autoescape())
    geometry = build_comparison_geometry(view) if include_geometry else None
    html = env.get_template("partials/observatory_compare.html").render(
        comparison=view, components={"comparison_geometry": geometry}, **other
    )
    return html, next(_DOM(html).root.elements("section"))


def _first(node, tag):
    return next(node.elements(tag))


def test_shared_linear_geometry_and_keyboard_inspection_match_exact_periods():
    view = _pair(_period(0, total=125), _period(1, total=500), delta=375)
    html, root = _render(view)
    assert root.attrs["class"] == "ob-viz ob-viz--compare"
    figure = _first(root, "figure")
    assert "Shared scale: 0 to 500 tokens" in figure.text()
    tracks = list(figure.elements("svg"))
    assert tracks[0].attrs.get("viewbox") == tracks[1].attrs.get("viewbox")
    marks = [_first(track, "rect") for track in tracks]
    assert marks[0].attrs.get("x") == marks[1].attrs.get("x")
    assert Decimal(marks[0].attrs.get("width")) * 4 == Decimal(marks[1].attrs.get("width")) > 0
    assert [t.attrs.get("datetime") for t in figure.elements("time")] == [
        (_START + i * _HOUR).isoformat() for i in (0, 1, 1, 2)
    ]
    ids = [e.attrs["id"] for e in root.elements() if "id" in e.attrs]
    assert len(ids) == len(set(ids))
    for link, value in zip(list(figure.elements("a")), (125, 500), strict=True):
        assert link.attrs.get("href").startswith("#ob-compare-exact-")
        assert link.attrs.get("tabindex") is None
        row = _by_id(root, link.attrs["href"][1:])
        assert row.tag == "tr" and row.attrs.get("tabindex") == "-1"
        assert f"{value} tokens" in link.text()
        assert [cell.text() for cell in row.elements("td")] == ["3", "3", "0", str(value)]
    assert "Current minus baseline: +375 tokens" in root.text()
    assert html == _render(view)[0]


def test_partial_bar_uses_shared_scale_but_never_becomes_a_total_or_delta():
    view = _pair(
        _period(0, subtotal=50, known=1),
        _period(1, total=100),
        status="partial",
        delta=50,
        reason="Fixture partial measurement",
    )
    _, root = _render(view)
    [partial] = [
        n for n in root.elements("line") if "stroke-dasharray" in n.attrs and n.attrs["x2"] == "162"
    ]
    assert partial is not None and "ob-viz--partial" in partial.attrs.get("class")
    assert Decimal(_first(root, "rect").attrs["width"]) == 320
    assert "Known output sum: 50 tokens (partial)" in _first(root, "figure").text()
    assert "Current minus baseline" not in root.text()
    assert "Delta unavailable" in root.text()
    table_rows = list(_first(root, "tbody").elements("tr"))
    assert [int(cell.text()) for cell in list(table_rows[0].elements("td"))[:3]] == [3, 1, 2]
    assert "50 tokens (partial)" in table_rows[0].text()


@pytest.mark.parametrize("partial", [False, True])
def test_measured_zero_is_not_unknown(partial):
    zero = _period(0, subtotal=0, known=1) if partial else _period(0, total=0)
    _, root = _render(_pair(zero, _period(1, known=0), status="partial"))
    figure = _first(root, "figure")
    links = list(figure.elements("a"))
    [mark] = [
        n for n in links[0].elements("line") if n.attrs["x2"] == "2" and n.attrs["y2"] == "19"
    ]
    assert mark is not None and "ob-viz--zero" in mark.attrs.get("class")
    assert ("ob-viz--partial" in mark.attrs.get("class")) is partial
    assert "0 tokens" in links[0].text()
    assert not list(links[1].elements("svg")) and "Unknown" in links[1].text()
    assert "Shared scale: 0 tokens only" in figure.text()


def test_known_zero_delta_and_negative_delta_are_supplied_values():
    for delta in (0, -60, None):
        _, root = _render(
            _pair(_period(0, total=60), _period(1, total=60 + (delta or 0)), delta=delta)
        )
        text = root.text()
        if delta is None:
            assert "Delta unavailable" in text
        else:
            assert f"Current minus baseline: {delta:+d} tokens" in text


def test_independent_global_scope_evidence_and_autoescaped_fallback():
    original = _pair(_period(0, total=20), _period(1, total=40), delta=20)
    rendered = _render(original, ob={"loaded_sha256": "e" * 64, "provider": "fixture-a"})[0]
    assert rendered == _render(original, ob={"provider": "fixture-b", "loaded_sha256": "f" * 64})[0]
    _, root = _render(original)
    assert "All recorded gateway observations" in root.text()
    detail = _first(root, "details")
    assert detail.text().count("gateway_requests_utc:all") == 2
    assert detail.text().count("fixture-authority") == 2
    assert detail.text().count("fixture-gen") == 2
    assert detail.text().count("fixture-independent") == 2
    assert len(list(detail.elements("dl"))) == 3
    assert "2026-11-24T11:00:00+00:00" in detail.text()
    assert "2026-11-24T12:00:00+00:00" in detail.text()
    unavailable, blocked = _render(Comparison(reason='<img src=x onerror="x"/> & no trusted proof'))
    assert "&lt;img" in unavailable and "&amp;" in unavailable
    assert not list(blocked.elements("img")) and not list(blocked.elements("svg"))
    assert "no trusted proof" in blocked.text()


def test_absent_or_single_period_has_no_comparison_and_preserves_single_evidence():
    _, missing = _render(Comparison())
    assert not list(missing.elements("svg")) and not list(missing.elements("table"))
    _, one = _render(Comparison(status="partial", periods=(_period(1, total=8),), delta=8))
    assert not list(one.elements("svg")) and "Both UTC periods are required" in one.text()
    assert "Supplied UTC period" in _first(one, "tbody").text()
    assert list(_first(one, "tbody").elements("td"))[-1].text() == "8"
    assert "Current minus baseline" not in one.text()
    assert "fixture-gen" in _first(one, "details").text()


def test_huge_integers_and_sub_resolution_values_do_not_distort_scale():
    high = 10**400
    _, large = _render(_pair(_period(0, total=high // 2), _period(1, total=high), delta=high // 2))
    assert [Decimal(x.attrs["width"]) for x in large.elements("rect")] == [160, 320]
    _, tiny = _render(_pair(_period(0, total=1), _period(1, total=high), delta=high - 1))
    assert len(list(tiny.elements("rect"))) == 1
    assert "below the chart’s resolution" in _first(tiny, "figure").text()
    assert list(_first(_first(tiny, "tbody"), "tr").elements("td"))[-1].text() == "1"


def test_geometry_capacity_and_missing_renderer_have_explicit_exact_fallback():
    good = _pair(_period(0, total=2), _period(1, total=8), delta=6)
    _, fallback = _render(good, include_geometry=False)
    assert (
        not list(fallback.elements("svg"))
        and len(list(_first(fallback, "tbody").elements("tr"))) == 2
    )
    assert (
        "Chart unavailable" in fallback.text()
        and "Current minus baseline: +6 tokens" in fallback.text()
    )
    _, over = _render(replace(good, periods=good.periods * 512))
    assert not list(over.elements("figure")) and not list(over.elements("table"))
    assert "supports at most two" in over.text() and len(over.text()) < 1000


def test_covered_empty_or_unmeasured_periods_do_not_draw_zero_axes():
    view = _pair(_period(0, known=0), _period(1, rows=0, known=0), status="partial")
    _, root = _render(view)
    assert "no numeric scale" in _first(root, "figure").text()
    assert not list(root.elements("svg"))
    assert list(_first(_first(root, "tbody"), "tr").elements("td"))[-1].text() == "Unknown"
    assert "No recorded rows; no output-token total" in root.text()


def test_existing_comparison_builder_holds_gap_before_geometry():
    baseline = _period(0, total=20)
    current = _period(1, total=40)
    generation = baseline.evidence.source.generation
    cutoff = int(_CUTOFF.timestamp())
    intervals = [
        dict(
            start=int(p.evidence.window.start.timestamp()),
            end=int(p.evidence.window.end.timestamp()),
            observed_rows=3,
            known_rows=3,
            unknown_rows=0,
            observed_sum=p.total,
            complete_total=p.total,
        )
        for p in (baseline, current)
    ]
    result = dict(
        status="PASS_AGGREGATE_RECONCILIATION_ONLY",
        generation=generation.id,
        manifest_sha256=generation.manifest_sha256,
        source_age_seconds=1,
        unit="hour",
        intervals=intervals,
        union=dict(
            observed_rows=6, known_rows=6, unknown_rows=0, observed_sum=60, complete_total=60
        ),
    )
    args = dict(
        baseline=baseline.evidence,
        current=current.evidence,
        aggregate_sha256="b" * 64,
        source_cutoff_epoch=cutoff,
        verified_cutoffs_epoch=(cutoff, cutoff),
        coverage_sha256="c" * 64,
        member_sha256="d" * 64,
    )
    _, admitted = _render(build_w07_comparison(result, **args))
    assert "Current minus baseline: +20 tokens" in admitted.text()
    window = current.evidence.window
    gap = replace(window, end=window.start + timedelta(minutes=10), grain_seconds=None)
    args["current"] = replace(
        current.evidence,
        coverage=Coverage(
            "partial", ("fixture_gap",), refs=current.evidence.coverage.refs, gaps=(gap,)
        ),
    )
    tested = build_w07_comparison(result, **args)
    _, held = _render(tested)
    assert tested.status == "unavailable" and tested.delta is None
    assert "Comparison unavailable" in held.text() and not list(held.elements("svg"))
    assert not list(held.elements("table")) and "Current minus baseline" not in held.text()


async def test_exact_application_parent_accepts_only_geometry_for_its_comparison(coherent_app):
    client, token, publish, _, captured = coherent_app
    await _signed_in(client, token)
    publish()
    path = "/ui/observatory"
    for provider in ("fixture-zero", "fixture-missing"):
        await _get(client, f"{path}?provider={provider}&measure=output")
    env = aiohttp_jinja2.get_env(client.server.app)
    template = env.get_template("observatory.html")
    assert env.autoescape
    view = _pair(_period(0, total=8), _period(1, total=16), delta=8)
    for _, context in captured:
        other = replace(view, delta=None)  # Same values, but not the SSR context's DTO.
        for dto in (view, other):
            components = context["components"] | {
                "comparison": view,
                "comparison_geometry": build_comparison_geometry(dto),
            }
            doc = _DOM(template.render(**(context | {"components": components}))).root
            section = _by_id(doc, "ob-period-compare")
            assert [n.text() for n in section.elements("td")] == [
                "3",
                "3",
                "0",
                "8",
                "3",
                "3",
                "0",
                "16",
            ]
            assert bool(list(section.elements("svg"))) is (dto is view)
            for anchor in section.elements("a"):
                assert _by_id(doc, anchor.attrs["href"][1:]).tag == "tr"
