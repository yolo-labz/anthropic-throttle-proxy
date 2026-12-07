"""Coherent Observatory cut: authenticated SSR and native DOM contracts, not browser QA."""

import json
import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from html.parser import HTMLParser
from secrets import token_urlsafe
from unittest.mock import Mock
from urllib.parse import parse_qs, urljoin, urlsplit

import aiohttp_jinja2
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from test_observatory_auth_navigation import _SAMPLE

from anthropic_throttle_proxy.ui import (
    auth,
    observatory_compare,
    observatory_evidence,
    observatory_investigate,
    routes,
    usage,
)

_PATH = "/ui/observatory"
_LABELS = {
    "ob-workspace-flow": "Workspace flow",
    "ob-latency-heatmap": "Latency heatmap",
    "ob-period-compare": "Period comparison",
    "ob-investigate-timeline": "Investigate timeline",
}
_VOID = set("area base br col embed hr img input link meta param source track wbr".split())


@dataclass
class _Node:
    tag: str
    attrs: dict = field(default_factory=dict)
    contents: list = field(default_factory=list)

    def elements(self, tag=None):
        for item in self.contents:
            if isinstance(item, _Node):
                if tag is None or item.tag == tag:
                    yield item
                yield from item.elements(tag)

    def text(self):
        if "hidden" in self.attrs or self.attrs.get("aria-hidden") == "true":
            return ""
        return " ".join(
            "".join(i.text() if isinstance(i, _Node) else i for i in self.contents).split()
        )


class _DOM(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.root = _Node("")
        self.stack = [self.root]
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, dict(attrs))
        self.stack[-1].contents.append(node)
        if tag not in _VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        self.stack[-1].contents.append(data)


def _by_id(doc, id_):
    [node] = [node for node in doc.elements() if node.attrs.get("id") == id_]
    return node


def _nav(doc):
    [nav] = [n for n in doc.elements("nav") if n.attrs.get("aria-label") == "Observatory"]
    return list(nav.elements("a"))


def _href(doc, name):
    [link] = [a for a in doc.elements("a") if a.text() == name]
    return link.attrs["href"]


def _check_section_links(doc, uri):
    nav = _nav(doc)
    assert nav[0].attrs["href"] == "/ui"
    emitted = [n.attrs["id"] for n in doc.elements() if n.attrs.get("id") in _LABELS]
    assert set(emitted) == _LABELS.keys(), "supported sections missing from authenticated SSR"
    assert len(emitted) == len(_LABELS), "section wrapper id is duplicated"
    linked = []
    for link in nav:
        assert link.text() and link.attrs.get("tabindex", "0") == "0"
        assert not {"hidden", "aria-hidden", "role"}.intersection(link.attrs)
    for link in nav[1:]:
        href = link.attrs["href"]
        assert href.startswith("#"), "section links must be native fragments"
        target = urlsplit(urljoin(uri, href))
        assert (target.path, target.query) == (urlsplit(uri).path, urlsplit(uri).query)
        _by_id(doc, target.fragment)
        if target.fragment in _LABELS:
            linked.append(target.fragment)
            assert link.text() == _LABELS[target.fragment]
    assert linked == emitted, "navigation must link to each real section once in DOM order"


def _check_filter_controls(doc):
    [form] = [f for f in doc.elements("form") if f.attrs.get("action") == _PATH]
    assert form.attrs.get("method", "get").lower() == "get"
    wanted = {"provider": "Provider", "model": "Model", "role": "Call type", "measure": "Measure"}
    controls = [n for n in form.elements() if n.tag in {"select", "button", "a"}]
    assert [n.tag for n in controls] == ["select"] * 4 + ["button", "a"]
    assert [n.attrs["name"] for n in controls[:4]] == list(wanted)
    for control in controls:
        assert not {"disabled", "hidden", "aria-hidden"}.intersection(control.attrs)
        assert control.attrs.get("tabindex", "0") == "0"
    for control in controls[:4]:
        id_ = control.attrs["id"]
        assert _by_id(doc, id_) is control
        [label] = [n for n in form.elements("label") if n.attrs.get("for") == id_]
        assert label.text() == wanted[control.attrs["name"]]
    assert controls[4].attrs["type"] == "submit" and controls[4].text() == "Update view"
    assert controls[5].text() == "Clear filters" and controls[5].attrs.get("href")
    return form


def _check_exact_table(doc):
    drawer = _by_id(doc, "ob-exact-data")
    assert drawer.tag == "details"
    summary = next(i for i in drawer.contents if isinstance(i, _Node))
    assert summary.tag == "summary" and summary.text()
    assert summary.attrs.get("tabindex", "0") == "0"
    assert not {"hidden", "aria-hidden", "role"}.intersection(summary.attrs)
    [table] = list(drawer.elements("table"))
    [caption] = list(table.elements("caption"))
    assert caption.text()
    assert {"row", "col"} <= {n.attrs.get("scope") for n in table.elements("th")}
    [scroller] = [n for n in drawer.elements() if n.attrs.get("role") == "region"]
    assert scroller.attrs["tabindex"] == "0" and scroller.attrs["aria-label"] == "Exact usage table"
    assert table in list(scroller.elements("table"))


@pytest.fixture
def timeline_binding():
    return Mock(return_value=routes.ObservatoryInputs())


@pytest.fixture
async def cut(tmp_path, monkeypatch, request):
    path = tmp_path / "usage.json"
    token = token_urlsafe()
    authfile = tmp_path / "ui-token"
    authfile.write_text(token + "\n", encoding="utf-8")
    # Never inherit local producer or deployment paths into a synthetic route test.
    for key in tuple(os.environ):
        if key.startswith("THROTTLE_"):
            monkeypatch.delenv(key)
    for key, value in ((auth.ENV, authfile), (usage.ENV, path)):
        monkeypatch.setenv(key, str(value))
    # The test server may populate the existing cache; restore its original entries at teardown.
    monkeypatch.setitem(usage._cache, "key", None)
    monkeypatch.setitem(usage._cache, "result", (None, None))
    app = web.Application()
    if getattr(request, "param", None) == "bound-timeline":
        app[routes.OBSERVATORY_INPUTS] = request.getfixturevalue("timeline_binding")
    routes.attach_ui(app)
    app.on_startup.clear()  # existing loopback harness; no refresh or samplers
    rendered = []
    real_render = aiohttp_jinja2.render_template

    def observe(template_name, request, context, *args, **kwargs):
        if request.path == _PATH:
            rendered.append((template_name, context.copy()))
        return real_render(template_name, request, context, *args, **kwargs)

    monkeypatch.setattr(aiohttp_jinja2, "render_template", observe)

    def publish():
        row = {
            "provider": "fixture-zero",
            "model": "fixture-model",
            "role": "turn",
            "pane": None,
            "requests": 1,
            "fresh_input": 0,
            "cache_write": 0,
            "cache_read": 0,
            "output": 0,
            "reasoning": None,
        }
        # Reuse the harness's example envelope, not its rows or any published snapshot.
        document = json.loads(_SAMPLE.read_bytes())
        document["rows"] = [row, row | {"provider": "fixture-missing", "output": None}]
        document["coverage"].update(files_skipped=0, files_scanned=1)
        payload = json.dumps(document).encode()
        path.write_bytes(payload)
        return sha256(payload).hexdigest()

    async with TestClient(TestServer(app), headers={"X-Forwarded-For": "203.0.113.9"}) as client:
        yield client, token, publish, path, rendered


async def _signed_in(client, token):
    response = await client.post("/ui/login", data={"token": token}, allow_redirects=False)
    assert (response.status, response.headers.get("Location")) == (303, "/ui")


async def _get(client, uri):
    response = await client.get(uri, allow_redirects=False)
    assert response.status == 200 and response.headers.get("Cache-Control") == "no-store"
    return await response.text()


async def test_remote_auth_and_exact_frozen_selection_remain_intact(cut):
    client, token, publish, path, rendered = cut
    digest = publish()
    uri = _PATH + "?provider=fixture-zero&measure=output"
    for denied in (uri, uri + f"&mode=frozen&as_of={digest}"):
        response = await client.get(denied, allow_redirects=False)
        assert (response.status, response.headers.get("Location")) == (303, "/ui/login")
        assert digest not in await response.text()
    assert not rendered  # denied requests never enter the Observatory render
    await _signed_in(client, token)
    live = await _get(client, uri)
    assert "Measured zero" in live and token not in live
    assert "Unknown volume" in await _get(client, uri.replace("fixture-zero", "fixture-missing"))
    # Negative controls run on the actual route HTML, not toy DOM fixtures.
    _check_filter_controls(_DOM(live).root)
    for broken in (
        live.replace('for="ob-provider"', 'for="not-the-provider"', 1),
        live.replace('<select id="ob-provider"', '<select tabindex="-1" id="ob-provider"', 1),
    ):
        assert broken != live
        with pytest.raises((AssertionError, ValueError)):
            _check_filter_controls(_DOM(broken).root)
    doc = _DOM(live).root
    _check_exact_table(doc)
    freeze = _href(doc, "Freeze this summary")
    params = parse_qs(urlsplit(freeze).query)
    assert params == {
        "provider": ["fixture-zero"],
        "measure": ["output"],
        "mode": ["frozen"],
        "as_of": [digest],
    }
    frozen = _DOM(await _get(client, freeze)).root
    form = _check_filter_controls(frozen)
    assert {n.attrs["name"]: n.attrs["value"] for n in form.elements("input")} == {
        "mode": "frozen",
        "as_of": digest,
    }
    clear = _href(frozen, "Clear filters")
    assert parse_qs(urlsplit(clear).query) == {"mode": ["frozen"], "as_of": [digest]}
    current_url = _href(frozen, "Return to current")
    assert parse_qs(urlsplit(current_url).query) == {
        "provider": ["fixture-zero"],
        "measure": ["output"],
    }
    # Change only bytes; the meaning of the payload is unchanged. The pin this
    # process already read stays usable; a generation it never read does not.
    path.write_bytes(path.read_bytes() + b"\n")
    retained = await client.get(freeze, allow_redirects=False)
    assert retained.status == 200 and retained.headers.get("Cache-Control") == "no-store"
    retained_text = await retained.text()
    assert digest in retained_text and "Frozen snapshot" in retained_text
    for pin, status in (
        (freeze.replace(digest, "0" * 64), 404),
        (freeze.replace(digest, "bad-pin"), 400),
    ):
        response = await client.get(pin, allow_redirects=False)
        assert response.status == status and response.headers.get("Cache-Control") == "no-store"
        text = await response.text()
        assert "<nav" not in text and digest not in text
        assert response.content_type == "text/plain"


@pytest.mark.parametrize("state", ["current", "frozen", "missing"])
async def test_route_sections_match_native_nav_and_explain_unavailable_without_numbers(cut, state):
    client, token, publish, _, rendered = cut
    await _signed_in(client, token)
    uri = _PATH
    if state != "missing":
        digest = publish()
        uri += "?provider=fixture-zero&measure=output"
        if state == "frozen":
            uri += f"&mode=frozen&as_of={digest}"
    html = await _get(client, uri)
    doc = _DOM(html).root
    _check_section_links(doc, uri)
    [(template, context)] = rendered
    assert template == "observatory.html"
    emitted = tuple(n.attrs["id"] for n in doc.elements() if n.attrs.get("id") in _LABELS)
    assert context["coherent_section_ids"] == emitted
    if state == "current":
        broken = html.replace('href="#ob-workspace-flow"', 'href="#ghost-section"', 1)
        assert broken != html
        with pytest.raises((AssertionError, ValueError)):
            _check_section_links(_DOM(broken).root, uri)
    scripts = list(doc.elements("script"))
    if state == "frozen":
        assert not scripts
    else:
        assert len(scripts) == 2
        assert {
            (node.attrs.get("type"), node.attrs.get("src", "").split("?")[0]) for node in scripts
        } == {
            ("module", "/ui/static/observatory_live_dashboard.js"),
            ("application/json", ""),
        }
    assert not any(
        key.startswith(("hx-", "on")) or key == "autofocus"
        for n in doc.elements()
        for key in n.attrs
    )
    reason_pattern = re.compile(
        r"\b(unknown|unavailable|unsupported|not available|not admitted)\b", re.I
    )
    reasons = set()
    for id_, label in _LABELS.items():
        section = _by_id(doc, id_)
        text = section.text()
        # A heading and a bare "Unavailable" aren't a reason; require visible explanatory copy.
        assert reason_pattern.search(text), (label, text)
        reason = re.sub(re.escape(label), "", text, flags=re.I).strip()
        assert len(reason.split()) >= 5, (label, text)
        reasons.add(reason)
        assert not re.search(
            r"(?<![\d.])0(?:\.0+)?\s*(?:%|tokens?\b|requests?\b|samples?\b|events?\b)"
            r"|\b(?:unlimited|ETA\s*[:=]\s*\d)\b",
            text,
            re.I,
        )
        assert not any(n.tag in {"meter", "progress", "canvas"} for n in section.elements())
        amounts = [n.text() for n in section.elements("td")]
        if state == "current" and id_ == "ob-workspace-flow":
            workspace = context["components"]["flow"]
            assert (
                workspace.measured == workspace.unallocated == context["ob"]["total"]["value"] == 0
            )
            assert workspace.allocated is workspace.complete_total is None
            assert "0" in amounts  # An actual measured zero, not a placeholder for missing data.
        else:
            assert not any(re.fullmatch(r"0(?:\.0+)?", amount) for amount in amounts)
    assert len(reasons) == len(_LABELS), "availability reasons must be source-specific"
    if state == "missing":
        assert "/ui" in [n.attrs.get("href") for n in doc.elements("a")]
        assert _by_id(doc, "ob-source").text().startswith("Required source")
    else:
        _check_exact_table(doc)


@pytest.mark.parametrize("cut", ["bound-timeline"], indirect=True)
@pytest.mark.parametrize("wrong_scope", [False, True], ids=["ready", "wrong-scope"])
async def test_authenticated_current_uses_typed_timeline_but_frozen_never_calls_binding(
    cut, timeline_binding, wrong_scope
):
    client, token, publish, _, rendered = cut
    digest = publish()
    ev = observatory_evidence
    tl = observatory_investigate
    start = datetime(2026, 1, 2, 3, tzinfo=UTC)
    next_minute = start + timedelta(minutes=1)
    window = ev.Window(start, next_minute + timedelta(minutes=1), 60, half_open=True)
    scope = ev.Scope("fixture-requests", (("provider", "fixture-zero"),))
    selection = tl.IntervalSelectionRef("fixture-opaque-ref", window, scope)
    actual_scope = (
        ev.Scope(scope.population, (("provider", "fixture-other"),)) if wrong_scope else scope
    )
    generation = ev.Generation("timeline-fixture", "cut-g1", "a" * 64)
    proof = ev.Evidence(
        ev.SourceRef("fixture-timeline", "b" * 64, generation),
        window,
        actual_scope,
        "errors",
        "count",
        ev.Coverage("complete", refs=(ev.SourceRef("fixture-checkpoint", "c" * 64, generation),)),
    )
    mark = 27183
    measured = tl.MeasuredSeries(
        selection, (tl.MeasuredPoint(start, 0), tl.MeasuredPoint(next_minute, mark)), proof
    )
    timeline_binding.return_value = routes.ObservatoryInputs(
        timeline=tl.TimelineInput(
            selection, (tl.ConsumerResult("observed", measured, proof, None),)
        )
    )
    uri = _PATH + "?provider=fixture-zero&measure=output"
    denied = await client.get(uri, allow_redirects=False)
    assert denied.status == 303
    timeline_binding.assert_not_called()
    await _signed_in(client, token)

    doc = _DOM(await _get(client, uri)).root
    _check_section_links(doc, uri)
    timeline_binding.assert_called_once()
    (bound_selection,) = timeline_binding.call_args.args
    assert bound_selection["selected"]["provider"] == "fixture-zero"
    assert bound_selection["loaded_sha256"] == digest
    live = _by_id(doc, "ob-investigate-timeline")
    live_view = rendered[-1][1]["components"]["investigate"]
    assert live_view.selection_kind == "selected_interval" and live_view.window == window
    if wrong_scope:
        assert not list(live.elements("table")) and str(mark) not in live.text()
        assert "Series scope does not match" in live.text()
        assert not live_view.selected and live_view.unavailable[0].status == "rejected"
    else:
        [table] = list(live.elements("table"))
        assert next(table.elements("caption")).text() == "fixture-requests: errors (count)"
        assert [n.text() for n in table.elements("th") if n.attrs.get("scope") == "col"] == [
            "Observed at (UTC)",
            "Measured value",
        ]
        [body] = list(table.elements("tbody"))
        assert [
            (next(row.elements("time")).attrs["datetime"], list(row.elements("td"))[-1].text())
            for row in body.elements("tr")
        ] == [(start.isoformat(), "0"), (next_minute.isoformat(), str(mark))]
        assert live_view.selected[0].evidence == proof

    frozen_uri = _href(doc, "Freeze this summary")
    frozen = _DOM(await _get(client, frozen_uri)).root
    timeline_binding.assert_called_once()  # even though the same ready adapter is still bound
    assert rendered[-1][1]["components"]["investigate"].selection_kind == "w17_summary"
    frozen_timeline = _by_id(frozen, "ob-investigate-timeline")
    assert "Summary only" in frozen_timeline.text() and str(mark) not in frozen_timeline.text()
    assert not list(frozen_timeline.elements("table"))


async def test_navigation_default_and_style_contract(cut):
    client, token, publish, _, _ = cut
    await _signed_in(client, token)
    publish()
    doc = _DOM(await _get(client, _PATH)).root
    env = aiohttp_jinja2.get_env(client.server.app)
    partial = env.get_template("partials/observatory_navigation.html")
    legacy = _DOM(partial.render(ob={"state": "ok"})).root
    assert [a.attrs["href"] for a in _nav(legacy)] == [
        "/ui",
        "#ob-volume-title",
        "#ob-exact-data",
        "#ob-source",
    ]
    css = {}
    for link in doc.elements("link"):
        href = link.attrs.get("href", "")
        url = urlsplit(href)
        if url.path in {"/ui/static/observatory.css", "/ui/static/observatory-shell.css"}:
            assert parse_qs(url.query) == {"v": [routes._ASSET_V]}
            response = await client.get(href)
            assert (response.status, response.content_type) == (200, "text/css")
            css[url.path] = await response.text()
    base, shell = css.values()  # order matters: scoped shell rules override legacy rules
    assert "observatory-shell.css" in next(reversed(css))
    assert "prefers-reduced-motion: reduce" in base + shell
    assert re.search(r":focus-visible\s*\{[^}]*outline:\s*2px\s+solid\s+var\(--ctp-", base)
    assert "ob-shell-nav" in shell and ":focus-visible" in shell
    assert not re.search(r"(?:color|background|border)\s*:[^;}]*#[\da-f]{3,8}\b", shell, re.I)


@pytest.mark.parametrize("available", [True, False], ids=["measured-zero", "no-coverage-proof"])
async def test_comparison_partial_renders_real_typed_result_not_a_placeholder(cut, available):
    # Real N14 evidence + protected N20 builder/partial; no app adapter or source admission here.
    client, _, _, _, _ = cut
    ev = observatory_evidence
    generation = ev.Generation("fixture-owner", "fixture-generation", "a" * 64)
    source = ev.SourceRef("fixture-w07", "b" * 64, generation)
    checkpoint = ev.SourceRef("fixture-checkpoint", "c" * 64, generation)
    periods = []
    operands = []
    for start, observed, value in ((0, 2, 7), (3600, 3, 0)):
        end = start + 3600
        window = ev.Window(
            datetime.fromtimestamp(start, UTC),
            datetime.fromtimestamp(end, UTC),
            grain_seconds=3600,
            half_open=True,
        )
        operands.append(
            ev.Evidence(
                source,
                window,
                ev.Scope("gateway_requests_utc:all"),
                "output_tokens",
                "tokens",
                ev.Coverage("complete", refs=(checkpoint,)),
            )
        )
        periods.append(
            dict(
                start=start,
                end=end,
                observed_rows=observed,
                known_rows=observed,
                unknown_rows=0,
                observed_sum=value,
                complete_total=value,
            )
        )
    wire = dict(
        status="PASS_AGGREGATE_RECONCILIATION_ONLY",
        generation=generation.id,
        manifest_sha256=generation.manifest_sha256,
        source_age_seconds=1,
        unit="hour",
        intervals=periods,
        union=dict(observed_rows=5, known_rows=5, unknown_rows=0, observed_sum=7, complete_total=7),
    )
    comparison = observatory_compare.build_w07_comparison(
        wire,
        baseline=operands[0],
        current=operands[1],
        source_cutoff_epoch=7200,
        verified_cutoffs_epoch=(7200, 7200),
        aggregate_sha256=source.loaded_sha256,
        coverage_sha256=checkpoint.loaded_sha256 if available else None,
        member_sha256="d" * 64,
    )
    env = aiohttp_jinja2.get_env(client.server.app)
    html = env.get_template("partials/observatory_compare.html").render(comparison=comparison)
    doc = _DOM(html).root
    if available:
        assert comparison.status == "comparable" and comparison.delta == -7
        [table] = list(doc.elements("table"))
        assert [n.text() for n in table.elements("td")] == ["2", "2", "0", "7", "3", "3", "0", "0"]
        assert [(n.attrs["value"], n.attrs["max"]) for n in doc.elements("meter")] == [
            ("2", "2"),
            ("3", "3"),
        ]
        assert "-7 tokens" in doc.text()
        assert any(n.text() for n in doc.elements("summary"))
    else:
        assert comparison.status == "unavailable" and comparison.delta is None
        assert "Comparison unavailable" in doc.text()
        assert not list(doc.elements("meter")) and not list(doc.elements("table"))
