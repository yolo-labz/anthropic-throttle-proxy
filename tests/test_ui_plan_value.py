"""The two guarded overview routes must use the same real quota admission and reader clock."""

import json
import os
import re
import threading
from dataclasses import replace
from datetime import UTC, datetime
from html import unescape
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from quota_meter_fixture import T0, now_after, rising, row, stable, write
from test_accepted_outcomes import overview

from anthropic_throttle_proxy.ui import accepted_outcomes, auth, routes
from anthropic_throttle_proxy.ui import observatory_quota_inputs as quota
from anthropic_throttle_proxy.ui.observatory_evidence import Coverage

ROWS = rising(125, base=0.10, bearer="secret-account")
NOW = now_after(ROWS)


@pytest.fixture
async def dashboard(tmp_path, monkeypatch):
    path = tmp_path / "meter.jsonl"
    write(path, ROWS)
    monkeypatch.delenv(quota.ENV, raising=False)
    monkeypatch.setenv("THROTTLE_LANES_FILE", str(tmp_path / "absent.json"))
    monkeypatch.setattr(routes._usage, "summary_path", lambda: None)
    monkeypatch.setattr(routes._accounts, "bearer_labels", dict)
    monkeypatch.setattr(routes._accounts, "account_view", lambda *_: [])
    monkeypatch.setattr(routes, "_account_pool_view", lambda _: None)
    monkeypatch.setattr(auth, "current_gate", lambda: auth.Gate(enabled=True, token=None))
    clock = Mock(return_value=NOW)
    monkeypatch.setattr(routes, "time", SimpleNamespace(time=clock))
    app = web.Application()
    # A cached resolver clock may lag the reader. Never renew an expired projection.
    quota.attach_quota_history(app, clock=lambda: NOW, path=path, account=stable)
    source = app[routes.OBSERVATORY_INPUTS]
    provider = Mock(wraps=source)
    app[routes.OBSERVATORY_INPUTS] = provider
    routes.attach_ui(app)
    app.on_startup.clear()
    app.on_cleanup.clear()
    async with TestClient(TestServer(app)) as client:
        yield SimpleNamespace(
            client=client, clock=clock, path=path, provider=provider, source=source
        )


async def page(dashboard, url="/ui"):
    response = await dashboard.client.get(url)
    assert response.status == 200
    assert response.headers["Cache-Control"] == "private, no-store"
    html = await response.text()
    assert "secret-account" not in html and "meter-accounts" not in html
    return html


def plan(html):
    return html.split('<section id="plan"', 1)[1].split("</section>", 1)[0]


async def test_plan_survives_poll_without_swapping_controls_or_selecting_a_lane(dashboard):
    loop_thread = threading.get_ident()
    threads = []

    def resolve(selection):
        threads.append(threading.get_ident())
        return dashboard.source(selection)

    dashboard.provider.side_effect = resolve
    html = await page(dashboard, "/ui?lane=zai&from=2026-11-08&to=2026-11-09&workload_percent=200")
    shell, board = html.split("<main", 1)
    form = shell.split('action="/ui#plan"', 1)[1].split("</form>", 1)[0]
    assert 'for="workload-percent"' in form and 'id="workload-percent"' in form
    assert 'min="50" max="200" step="1"' in form and 'value="200"' in form
    assert 'name="lane" value="zai"' in form
    assert 'name="from" value="2026-11-08"' in form and 'name="to" value="2026-11-09"' in form
    assert 'name="workload_percent"' not in board
    values = json.loads(unescape(re.search(r"hx-vals='([^']+)'", board)[1]))
    assert values == {"rev": routes._ASSET_V, "workload_percent": 200}
    body = plan(html)
    assert "7-day subscription" in body and "one account" in body
    assert "28% left" in body and "61 observations" in body and "complete" in body
    assert "11/12/2026 11:45" in body and "11/12/2026 13:44" in body
    assert "16/12/2026 11:40" in body and "BRT" in body
    assert "3332 s" in body and "1680–3360 s" in body
    assert "200%" in body and "1671 s" in body and "845–1685 s" in body
    assert "10 s ago" in body
    assert "rate sensitivity" in body and "not a confidence interval" in body
    assert "zai" not in body
    assert dashboard.provider.call_count == dashboard.clock.call_count == 1
    assert dashboard.provider.call_args.args == ({"frozen": False},)
    poll = await page(dashboard, "/ui/overview?workload_percent=200")
    assert plan(poll) == body and 'name="workload_percent"' not in poll
    assert dashboard.provider.call_count == dashboard.clock.call_count == 2
    assert loop_thread not in threads


@pytest.mark.parametrize("percent", [50, 100, 137, 200])
async def test_exact_integer_workload_on_both_routes(dashboard, percent):
    for url in ("/ui", "/ui/overview"):
        body = plan(await page(dashboard, f"{url}?workload_percent={percent}"))
        assert f"{percent}%" in body and "3332 s" in body
        assert f"{10 + (3332 - 10) * 100 / percent:g} s" in body


@pytest.mark.parametrize(
    "query",
    [
        "workload_percent=",
        "workload_percent=49",
        "workload_percent=201",
        "workload_percent=50.5",
        "workload_percent=1e2",
        "workload_percent=１００",
        "workload_percent=100&workload_percent=150",
        "workload_percent=private",
        "mode=frozen&as_of=private",
        "snapshot=private",
    ],
)
async def test_bad_selection_never_reaches_inputs_or_reflects(dashboard, query):
    for url in ("/ui", "/ui/overview"):
        response = await dashboard.client.get(f"{url}?{query}")
        assert response.status == 400 and "private" not in await response.text()
    dashboard.provider.assert_not_called()


async def test_access_gate_still_precedes_inputs(dashboard, monkeypatch):
    read = Mock(wraps=accepted_outcomes.read_snapshot)
    monkeypatch.setattr(accepted_outcomes, "read_snapshot", read)
    for url in ("/ui", "/ui/overview"):
        response = await dashboard.client.get(
            url, headers={"X-Forwarded-For": "192.0.2.1", "HX-Request": "true"}
        )
        assert response.status == 401
    dashboard.provider.assert_not_called()
    read.assert_not_called()


async def test_reader_clock_expires_an_unchanged_history(dashboard):
    supplied = dashboard.source({})
    dashboard.provider.return_value = supplied
    assert "3332 s" in plan(await page(dashboard))
    dashboard.clock.return_value = ROWS[-1]["sampled_at"] + quota.MAX_AGE_S
    body = plan(await page(dashboard, "/ui/overview"))
    assert "stale" in body and "3332 s" not in body and "28% left" not in body
    assert supplied.quota_freshness["now"] == NOW


@pytest.mark.parametrize(
    "damage", ["partial", "unit", "meter", "limit", "population", "window", "scope"]
)
async def test_no_estimates_for_partial_or_otherwise_wrong_history(dashboard, damage):
    supplied = dashboard.source({})
    history = supplied.quota_history
    evidence = history["evidence"]
    samples = history["value"]
    if damage == "partial":
        evidence = replace(evidence, coverage=Coverage("partial", ("gap",)))
    elif damage == "unit":
        evidence = replace(evidence, unit="tokens")
        for sample in samples:
            sample["snapshot"]["unit"] = "tokens"
    elif damage == "meter":
        for sample in samples:
            sample["snapshot"]["native_meter_key"] = ("quota-meter", quota.MEASURE, "5h")
    elif damage == "limit":
        for sample in samples:
            sample["snapshot"]["limit"] = 200
    elif damage == "population":
        evidence = replace(evidence, scope=replace(evidence.scope, population="other"))
    elif damage == "window":
        evidence = replace(
            evidence, window=replace(evidence.window, start=evidence.window.start.replace(day=1))
        )
    elif damage == "scope":
        evidence = replace(
            evidence,
            scope=replace(evidence.scope, filters=(*evidence.scope.filters, ("provider", "other"))),
        )
    # Even internally consistent samples cannot stand for this meter outside its scope.
    history["evidence"] = evidence
    for sample in samples:
        sample["evidence"] = evidence
    dashboard.provider.return_value = supplied
    body = plan(await page(dashboard))
    assert "Unavailable" in body and "% left" not in body and "rate sensitivity" not in body
    if damage == "partial":
        assert "partial" in body


@pytest.mark.parametrize("edge", ["reset", "horizon"])
async def test_only_the_scenario_crosses_the_bound(dashboard, edge):
    if edge == "reset":
        write(dashboard.path, rising(125, base=0.10, reset=NOW - 10 + 6710))
    else:
        supplied = dashboard.source({})
        dashboard.provider.return_value = replace(
            supplied, forecast_policy=replace(supplied.forecast_policy, max_horizon_s=6709)
        )
    body = plan(await page(dashboard, "/ui?workload_percent=50"))
    assert "3332 s" in body and "6654 s" not in body
    assert "Unavailable" in body and edge in body


async def test_zero_flat_and_missing_have_no_eta(dashboard):
    write(dashboard.path, rising(125, base=0.38))
    exhausted = plan(await page(dashboard))
    assert "0% left" in exhausted and "exhausted" in exhausted
    write(dashboard.path, [row(T0 + 60 * i, 0.4) for i in range(125)])
    flat = plan(await page(dashboard))
    assert "60% left" in flat and "flat" in flat
    dashboard.path.unlink()
    missing = plan(await page(dashboard))
    assert "Unavailable" in missing and "% left" not in missing
    assert all("rate sensitivity" not in s for s in (flat, exhausted, missing))


@pytest.fixture
def witness(tmp_path, monkeypatch):
    snapshot = overview()
    snapshot["generation"] = snapshot["pointer"]["generation"] = "lake-01234567"
    snapshot["published_generation"] = snapshot["generation"]
    snapshot["published_at"] = datetime.fromtimestamp(NOW - 60, UTC).isoformat()
    snapshot["observed_through"] = datetime.fromtimestamp(NOW - 180, UTC).isoformat()
    snapshot["outcome_funnel"]["chains"]["served"] = 2  # two paths to one goal
    snapshot["delivery_chains"] = [{"id": "private-objective", "owner": "private@example.test"}]
    snapshot["published_age_minutes"] = 0  # stale at the next poll, regardless of this field
    path = tmp_path / "private-snapshot.json"
    monkeypatch.setenv("THROTTLE_VDO_SNAPSHOT_PATH", str(path))
    return path, snapshot


def value(html):
    assert "private" not in html and "example.test" not in html
    return html.split('<section id="value"', 1)[1].split("</section>", 1)[0]


async def test_vdo_top_level_verified_goals_at_reader_clock_and_expiry(
    dashboard, witness, monkeypatch
):
    path, snapshot = witness
    path.write_text(json.dumps(snapshot))
    stat = path.stat()
    loop_thread = threading.get_ident()
    calls = []
    project = accepted_outcomes.accepted_outcome_count

    def capture(doc, *, now):
        calls.append((threading.get_ident(), doc, now))
        return project(doc, now=now)

    monkeypatch.setattr(accepted_outcomes, "accepted_outcome_count", capture)
    body = value(await page(dashboard, "/ui?lane=zai"))
    assert "Accepted outcomes" in body and "1 verified objective" in body
    assert "lake-01234567" in body and "60 s" in body and "10800 s" in body
    assert "11/12/2026 13:41" in body and "11/12/2026 13:43" in body and "BRT" in body
    assert "zai" not in body and "tokens" not in body and "$" not in body
    assert len(calls) == 1 and calls[0][0] != loop_thread
    assert calls[0][1:] == (snapshot, datetime.fromtimestamp(NOW, UTC))
    dashboard.clock.return_value = NOW - 60 + 10800
    assert "1 verified objective" in value(await page(dashboard, "/ui/overview"))
    dashboard.clock.return_value += 1
    expired = value(await page(dashboard, "/ui/overview"))
    assert "Unavailable" in expired and "stale" in expired and "verified objective" not in expired
    assert "lake-01234567" in expired and "10801 s" in expired
    assert path.stat().st_mtime_ns == stat.st_mtime_ns


@pytest.mark.parametrize(
    ("field", "bad", "reason"),
    [
        ("pointer.generation", "private-generation", "generation mismatch"),
        ("published_generation", "private-generation", "generation mismatch"),
        ("accepted", False, "not accepted"),
        ("pointer.quality", "failed", "not accepted"),
        ("stale", True, "stale"),
        ("freshness.state", "unknown", "freshness"),
        ("published_at", "2026-12-11T20:00:00Z", "future"),
        ("published_at", "2026-12-11T13:43:10", "invalid"),
        ("observed_through", "2026-12-11T20:00:00Z", "observation"),
        ("observed_through", None, "observation time unavailable"),
        ("outcome_funnel.chains.rejected", 1, "rejected chains"),
        ("outcome_funnel.chains.verified", 0, "unverified"),
        ("outcome_funnel.levels.exact_keyed_production_chain", 2, "unverified"),
        ("outcome_funnel.invariants.ids_unique", False, "unverified"),
        ("outcome_funnel", None, "unverified"),
    ],
)
async def test_vdo_refusal_has_no_zero_or_residual_count(dashboard, witness, field, bad, reason):
    path, snapshot = witness
    *parents, key = field.split(".")
    obj = snapshot
    for parent in parents:
        obj = obj[parent]
    obj[key] = bad
    path.write_text(json.dumps(snapshot))
    body = value(await page(dashboard))
    assert "Unavailable" in body and reason in body and "verified objective" not in body
    if field.startswith("outcome_funnel"):
        assert "lake-01234567" in body and "60 s" in body


async def test_vdo_input_is_opt_in_bounded_and_never_reuses_previous_count(dashboard, witness):
    path, snapshot = witness
    assert "missing" in value(await page(dashboard))
    encoded = json.dumps(snapshot).encode()
    path.write_bytes(encoded.ljust(accepted_outcomes.MAX_BYTES))
    assert "1 verified objective" in value(await page(dashboard))
    for bad in (
        encoded.ljust(accepted_outcomes.MAX_BYTES + 1),
        b"not json",
        b"[]",
        b'{"overview":' + encoded + b"}",
        b'{"accepted":false,' + encoded[1:],
        b'{"other":NaN,' + encoded[1:],
        encoded.replace(b"lake-01234567", b"private@example.test"),
        encoded.replace(b"lake-01234567", b"private-objective"),
        b"[" * 2000 + b"]" * 2000,
    ):
        path.write_bytes(bad)
        body = value(await page(dashboard, "/ui/overview"))
        assert "Unavailable" in body and "verified objective" not in body
    path.unlink()
    os.mkfifo(path)
    assert "Unavailable" in value(await page(dashboard, "/ui/overview"))


async def test_vdo_unconfigured_does_not_infer_a_count_from_usage(dashboard):
    body = value(await page(dashboard))
    assert "not configured" in body and "verified objective" not in body
