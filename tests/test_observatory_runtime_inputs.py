"""Bind flow to the same already-loaded W17 data the authorized table renders."""

import json
from datetime import UTC, datetime
from hashlib import sha256
from secrets import token_urlsafe
from urllib.parse import urlencode

import aiohttp_jinja2
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from test_observatory_coherent_cut import _signed_in as _sign_in

from anthropic_throttle_proxy import usage_summary
from anthropic_throttle_proxy.ui import auth, routes, usage
from anthropic_throttle_proxy.ui import observatory_runtime_inputs as runtime
from anthropic_throttle_proxy.ui.observatory_flow import build_workspace_flow

_URI = "/ui/observatory"


def _document():
    row = {
        "provider": "alpha",
        "model": "fixture-model",
        "role": "turn",
        "pane": "looks-like-a-workspace",
        "requests": 2,
        "fresh_input": 5,
        "cache_write": 11,
        "cache_read": 17,
        "output": 7,
        "reasoning": 3,
    }
    return {
        "schema": usage_summary.SCHEMA,
        "generated_at": "2026-11-28T09:50:12.156-03:00",
        "coverage": {
            "window_start": "2026-11-27T09:20:01.449-03:00",
            "window_end": "2026-11-28T14:40:08.813+02:00",
            "files_scanned": 8,
            "files_skipped": 2,
        },
        "rows": [
            row,
            row.copy(),  # Equal labels and counts do not deduplicate accepted source rows.
            row | {"pane": None, "output": None, "reasoning": None},
            row | {"pane": None, "output": 0, "reasoning": 0},
            row | {"provider": "beta", "output": 90},
            row | {"model": "other-model", "output": 80},
            row | {"role": "compaction", "output": 70},
            row | {"output": -1},  # Rejected upstream, still a source-wide omission.
        ],
    }


def _fail_io(*_args, **_kwargs):
    pytest.fail("default resolver must not touch a file, path, producer or clock")


@pytest.mark.parametrize(
    "measure, amounts",
    [
        ("fresh_input", (5, 5, 5, 5)),
        ("cache_write", (11, 11, 11, 11)),
        ("cache_read", (17, 17, 17, 17)),
        ("output", (7, 7, None, 0)),
    ],
)
def test_single_class_conserves_loaded_exact_values(tmp_path, monkeypatch, measure, amounts):
    source_path = tmp_path / "summary.json"
    payload = json.dumps(_document()).encode()
    source_path.write_bytes(payload)
    summary = usage_summary.load(source_path)
    source_path.unlink()
    rows = tuple(summary.rows[:4])
    unknown = amounts.count(None)
    selected = {"provider": "alpha", "model": "fixture-model", "role": "turn", "measure": measure}
    selection = runtime.SummarySelection(summary, selected, rows, unknown)
    resolve = runtime.make_summary_resolver()
    with monkeypatch.context() as no_io:
        no_io.setattr(usage, "summary_path", _fail_io)
        no_io.setattr(usage, "_read", _fail_io)
        no_io.setattr(usage_summary, "load", _fail_io)
        no_io.setattr(type(source_path), "open", _fail_io)
        batch = resolve(selection).workspace
    assert batch is not None
    evidence = batch.evidence
    assert evidence.source.loaded_sha256 == sha256(payload).hexdigest()
    assert evidence.window.start == datetime(2026, 11, 27, 12, 20, 1, 449000, tzinfo=UTC)
    assert evidence.window.end == datetime(2026, 11, 28, 12, 40, 8, 813000, tzinfo=UTC)
    assert not evidence.window.half_open
    assert dict(evidence.scope.filters) == {
        key: selected[key] for key in ("provider", "model", "role")
    }
    assert evidence.scope.identity_namespace is None and batch.mapping is None
    assert evidence.coverage.state == "partial"
    reasons = {"source_files_skipped", "source_rows_rejected", "independent_continuity_unverified"}
    assert set(evidence.coverage.reasons) == (
        reasons | {"selected_values_unknown"} if unknown else reasons
    )
    assert tuple(o.amount for o in batch.observations) == amounts
    assert len({o.observation_id for o in batch.observations}) == len(rows)
    assert all(o.identity is o.source_key is o.observed_at is None for o in batch.observations)
    flow = build_workspace_flow(evidence, batch.observations)
    assert flow.measured == flow.unallocated == sum(n for n in amounts if n is not None)
    assert flow.allocated is flow.complete_total is None
    assert flow.unknown_amounts == unknown and flow.lanes[0].reason == "identity_unbound"
    assert flow.lanes[0].workspace is None


def test_requires_typed_already_loaded_context(tmp_path):
    resolve = runtime.make_summary_resolver()
    assert resolve(None).workspace is None
    selected = {"provider": "", "model": "", "role": "", "measure": "output"}
    assert (
        resolve(
            runtime.SummarySelection(usage_summary.parse(_document()), selected, (), 0)
        ).workspace
        is None
    )
    path = tmp_path / "summary.json"
    path.write_text(json.dumps(_document()), encoding="utf-8")
    summary = usage_summary.load(path)
    requested = runtime.SummarySelection(summary, selected | {"provider": "alpha\n"}, (), 0)
    invalid = resolve(requested).workspace
    assert invalid.evidence.coverage.state == "rejected"
    assert invalid.evidence.coverage.reasons == ("summary_scope_unavailable",)
    assert invalid.observations == ()


@pytest.fixture
async def authorized_view(tmp_path, monkeypatch):
    path = tmp_path / "synthetic-summary.json"
    token = token_urlsafe()
    token_file = tmp_path / "synthetic-ui-token"
    token_file.write_text(token + "\n", encoding="utf-8")
    monkeypatch.setenv(auth.ENV, str(token_file))
    monkeypatch.setenv(usage.ENV, str(path))
    monkeypatch.setitem(usage._cache, "key", None)
    monkeypatch.setitem(usage._cache, "result", (None, None))
    reads, loads, resolutions, rendered = [], [], [], []
    real_read, real_load = usage._read, usage_summary.load
    real_factory, real_render = runtime.make_summary_resolver, aiohttp_jinja2.render_template

    def read(path):
        reads.append(path)
        return real_read(path)

    def load(path):
        summary = real_load(path)
        loads.append(summary)
        return summary

    def factory():
        resolve = real_factory()

        def observed(binding):
            resolutions.append(binding)
            return resolve(binding)

        return observed

    def render(template, request, context, *args, **kwargs):
        if template == "observatory.html":
            rendered.append(context)
        return real_render(template, request, context, *args, **kwargs)

    def publish(document):
        payload = json.dumps(document).encode()
        replacement = path.with_suffix(".new")
        replacement.write_bytes(payload)
        replacement.replace(path)
        return sha256(payload).hexdigest()

    monkeypatch.setattr(runtime, "make_summary_resolver", factory)
    monkeypatch.setattr(usage, "_read", read)
    monkeypatch.setattr(usage_summary, "load", load)
    monkeypatch.setattr(aiohttp_jinja2, "render_template", render)
    app = web.Application()
    routes.attach_ui(app)
    app.on_startup.clear()
    async with TestClient(TestServer(app), headers={"X-Forwarded-For": "203.0.113.18"}) as client:
        yield client, token, publish, reads, loads, resolutions, rendered, path


async def test_live_table_flow_keep_same_bytes_during_pointer_rotation(
    authorized_view, monkeypatch
):
    client, token, publish, reads, loads, resolutions, rendered, _ = authorized_view
    source = _document()
    sha = publish(source)
    original_read = usage._read
    rotated = source | {"rows": [source["rows"][0] | {"output": 3_000_000}]}

    def read_then_rotate(path):
        result = original_read(path)
        assert publish(rotated) != sha
        return result

    monkeypatch.setattr(usage, "_read", read_then_rotate)
    await _sign_in(client, token)
    query = urlencode(
        {"provider": "alpha", "model": "fixture-model", "role": "turn", "measure": "output"}
    )
    response = await client.get(f"{_URI}?{query}")
    assert response.status == 200
    html = await response.text()
    [context] = rendered
    ob, flow = context["ob"], context["components"]["flow"]
    [selection] = resolutions
    [summary] = loads
    assert len(reads) == 1
    assert selection.summary is summary
    assert selection.selected is ob["selected"]
    assert selection.rows[0] is summary.rows[2]  # Exact objects, in the table's order.
    assert len(selection.rows) == ob["matched_rows"] == 4
    assert ob["loaded_sha256"] == flow.evidence.source.loaded_sha256 == sha
    assert runtime.SUMMARY_SELECTION_KEY not in ob
    cells = [
        next(cell for cell in row["cells"] if cell["key"] == "output") for row in ob["table_rows"]
    ]
    assert [cell["value"] for cell in cells] == [None, 0, 7, 7]
    assert flow.measured == flow.unallocated == ob["total"]["value"] == 14
    assert flow.unknown_amounts == ob["total"]["unknown"] == 1
    assert flow.allocated is flow.complete_total is None
    assert "ob-exact-data" in html and "Unallocated" in html
    assert "3,000,000" not in html
    assert context["components"]["latency"] is None
    assert context["components"]["replay"] is None


@pytest.mark.parametrize("measure", ["tokens", "requests", "reasoning"])
async def test_table_measure_is_not_silently_substituted(authorized_view, measure):
    client, token, publish, _, _, _, rendered, _ = authorized_view
    sha = publish(_document())
    await _sign_in(client, token)
    response = await client.get(f"{_URI}?measure={measure}")
    assert response.status == 200
    context = rendered[-1]
    table, flow = context["ob"], context["components"]["flow"]
    assert table["total"]["value"] is not None
    assert flow.evidence.measure == measure
    assert flow.evidence.source.loaded_sha256 == sha
    assert flow.reason == "unsupported_measure_or_unit"
    assert not flow.lanes and flow.measured is None


@pytest.mark.parametrize("amount", [0, None])
async def test_live_flow_distinguishes_measured_zero_and_unknown(authorized_view, amount):
    client, token, publish, _, _, _, rendered, _ = authorized_view
    source = _document()
    source["rows"] = [source["rows"][0] | {"output": amount, "reasoning": None}]
    source["coverage"]["files_skipped"] = 0
    publish(source)
    await _sign_in(client, token)
    response = await client.get(f"{_URI}?measure=output")
    assert response.status == 200
    context = rendered[-1]
    flow = context["components"]["flow"]
    assert flow.measured == flow.unallocated == context["ob"]["total"]["value"] == amount
    assert flow.unknown_amounts == (amount is None)
    assert flow.complete_total is None
    assert flow.evidence.coverage.state == ("partial" if amount is None else "unknown")


def test_explicit_admitted_resolver_keeps_mapping_and_precedence(monkeypatch):
    resolved = []

    def override(ob):
        resolved.append(ob)
        return routes.ObservatoryInputs()

    monkeypatch.setattr(runtime, "make_summary_resolver", lambda: _fail_io)
    app = web.Application()
    app[routes.OBSERVATORY_INPUTS] = override
    routes.attach_ui(app)
    selected = {"provider": "", "model": "", "role": "", "measure": "output"}
    binding = runtime.SummarySelection(usage_summary.parse(_document()), selected, (), 0)
    ob = {"state": "ok", "selected": selected}
    app[routes._OBSERVATORY_RENDER](ob, binding)
    app[routes._OBSERVATORY_RENDER](ob | {"frozen": True}, None)
    assert len(resolved) == 1 and resolved[0] is ob


async def test_auth_frozen_missing_and_rejected_cannot_resolve(authorized_view, monkeypatch):
    client, token, publish, reads, _, resolutions, rendered, path = authorized_view
    sha = publish(_document())
    frozen = f"{_URI}?measure=output&mode=frozen&as_of={sha}"
    for uri in (f"{_URI}?measure=output", frozen):
        response = await client.get(uri, allow_redirects=False)
        assert (response.status, response.headers.get("Location")) == (303, "/ui/login")
    assert not reads and not resolutions and not rendered
    await _sign_in(client, token)
    response = await client.get(f"{_URI}?account=not-admitted")
    assert response.status == 400 and not reads and not resolutions
    response = await client.get(f"{_URI}?provider=not-a-provider")
    assert response.status == 400 and len(reads) == 1 and not resolutions
    response = await client.get(frozen)
    assert response.status == 200 and len(reads) == 2 and not resolutions
    flow = rendered[-1]["components"]["flow"]
    assert flow.evidence.source is None and flow.measured is None
    response = await client.get(frozen.replace(sha, "0" * 64))
    assert response.status == 404 and len(reads) == 3 and not resolutions
    path.write_bytes(b"not a usage summary")
    response = await client.get(f"{_URI}?measure=output")
    assert response.status == 200 and len(reads) == 4 and not resolutions
    assert rendered[-1]["ob"]["state"] == "error"
    monkeypatch.delenv(usage.ENV)
    response = await client.get(f"{_URI}?measure=output")
    assert response.status == 200 and len(reads) == 4 and not resolutions
    assert rendered[-1]["ob"]["state"] == "missing"
    assert rendered[-1]["components"]["flow"].measured is None
