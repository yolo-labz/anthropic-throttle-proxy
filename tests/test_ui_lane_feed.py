"""Exercise the actual front page and its refresh, not another feed projection."""

import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from anthropic_throttle_proxy import lane_feed, lanes
from anthropic_throttle_proxy.ui import overview, routes
from anthropic_throttle_proxy.usage_allocator import WeekSamples

SNAPSHOT = Path(__file__).parent / "fixtures/lane_feed_snapshot"
NOW = 1_798_342_094.28919


def _iso(at):
    return datetime.fromtimestamp(at, UTC).isoformat()


def _report(used=25, **fields):
    return {
        "schema": 1,
        "generatedAt": _iso(NOW),
        "intervalSeconds": 900,
        "lanes": [
            {
                "id": "codex:a",
                "kind": "codex",
                "status": "ok",
                "meters": [{"limitId": "7d", "usedPercent": used, "windowMins": 10080}],
                **fields,
            }
        ],
    }


@pytest.fixture
def page(tmp_path, monkeypatch):
    path = tmp_path / "lanes.json"
    monkeypatch.setenv("THROTTLE_LANES_FILE", str(path))
    monkeypatch.delenv("THROTTLE_MIMO_REPORT", raising=False)
    monkeypatch.setattr(routes._accounts, "bearer_labels", dict)

    def no_lookup(*args, **kwargs):
        pytest.fail("overview must not fetch another account snapshot")

    monkeypatch.setattr(routes._proxy, "_weekly_accounts", no_lookup)
    monkeypatch.setattr(routes._accounts, "account_view", lambda *_: [])
    monkeypatch.setattr(routes, "_account_pool_view", lambda _: None)
    monkeypatch.setattr(routes._usage, "summary_path", lambda: None)
    monkeypatch.setattr(overview, "LANE_SAMPLES", WeekSamples())
    clock = Mock(wraps=time)
    monkeypatch.setattr(routes, "time", clock)
    app = web.Application()
    routes.attach_ui(app)

    async def render(report, url="/ui", now=NOW):
        if report is not None:
            path.write_text(json.dumps(report))
        clock.time.reset_mock()
        clock.time.return_value = now
        request = make_mocked_request("GET", url, app=app).clone(remote="127.0.0.1")
        match = await app.router.resolve(request)
        response = await match.handler(request)
        assert response.status == 200
        return response.text

    return render


@pytest.mark.parametrize("published", [False, True])
async def test_real_snapshot_and_healthy_parity(page, published):
    report, admission, health = [
        json.loads((SNAPSHOT / f"{name}.json").read_text())
        for name in ("lanes", "admission", "health")
    ]
    assert health["upstream_egress_last_check"] == NOW
    if published:
        report["laneFeed"] = lane_feed.build_lane_feed(
            report, now=NOW, admission=admission, health=health
        )
    html = await page(report)
    board = (await routes._overview_context())["board"]
    expected = lane_feed.build_lane_feed(
        report,
        now=NOW,
        admission=admission if published else None,
        health=health if published else None,
    )
    rows = {x["id"]: x for k in ("lanes", "low", "silent") for x in board[k]}
    assert {k for k, v in rows.items() if v["state"] == "open"} == set(
        lane_feed.open_lane_ids(expected)
    )
    assert {k: v["state"] for k, v in rows.items()} == {
        k: v.lower() for k, v in lane_feed.lane_status_map(expected).items()
    }
    assert "3 lanes are open" in html
    assert ("Low: Claude" in html) is published
    assert "No reading:" in html and "GPT · c" in html
    assert "live-observations" not in html
    assert rows["codex:c"]["left"] is None
    assert rows["deepseek:plan"]["left"] is None
    # Use the old reader independently on the same file. No feed in the shared cache.
    legacy = lanes.view(NOW)
    assert all("feed" not in x for x in legacy["lanes"])
    for row in routes._build_subscriptions([], legacy, NOW):
        old = overview.lane(row, lambda *_: [], NOW)
        new = rows[row["id"]]
        for key in ("state", "left", "window"):
            assert new[key] == old[key], (row["id"], key)


async def test_both_routes_evaluate_the_feed_at_one_reader_clock(page, monkeypatch):
    report = _report(0)
    value = lane_feed.build_lane_feed(_report(42, expires_at=NOW + 1), now=NOW)
    report["laneFeed"] = value
    value["summary"]["Open"] = 91
    value["lanes"][-1]["status"] = "Closed"
    evaluate = Mock(wraps=lane_feed.evaluate_feed)
    monkeypatch.setattr(lane_feed, "evaluate_feed", evaluate)
    body = await page(report, now=NOW + 1)
    assert "1 lane is open" in body and "<b>58%</b>" in body and "<b>100%</b>" not in body
    routes.time.time.assert_called_once_with()
    # Within lanes.view's 5 s TTL. A reader must still cross the exact expiry.
    body = await page(None, "/ui/overview", NOW + 2)
    assert "No reading:" in body and 'data-lane="codex:a"' not in body
    assert "<b>58%</b>" not in body and "has the most left" not in body
    routes.time.time.assert_called_once_with()
    assert [call.kwargs["now"] for call in evaluate.call_args_list] == [NOW + 1, NOW + 2]


@pytest.mark.parametrize("published", [False, True])
async def test_reset_crossing_and_observation_age_are_not_cached(page, published):
    report = _report(0)
    report["lanes"][0]["meters"][0]["resetsAt"] = NOW + 1
    if published:
        report["laneFeed"] = lane_feed.build_lane_feed(report, now=NOW)
    assert "<b>100%</b>" in await page(report)
    stale = await page(None, "/ui/overview", NOW + 1)
    assert "<b>100%</b>" not in stale and "No reading:" in stale
    report = _report(0, sampledAt=_iso(NOW - 1800))
    if published:
        report["laneFeed"] = lane_feed.build_lane_feed(report, now=NOW)
    assert "1 lane is open" in await page(report)
    assert 'data-lane="codex:a"' not in await page(None, now=NOW + 0.1)


@pytest.mark.parametrize(
    "bad",
    [None, False, [], {}, {"schema": "lane-feed/2"}, {"schema": "lane-feed/1", "lanes": [{}]}],
)
async def test_bad_publication_never_falls_back_to_healthy_raw(page, bad):
    html = await page({**_report(0), "laneFeed": bad})
    assert "lane is open" not in html and "<b>100%</b>" not in html
    assert "unavailable" in html.lower()


@pytest.mark.parametrize(
    "bad",
    [
        "clock",
        "expiry",
        "future",
        "stale",
        "schema",
        "cadence",
        "kind",
        "missing",
        "boolean",
        "negative",
    ],
)
async def test_uncertified_raw_is_not_spare_capacity(page, bad):
    report = _report(0)
    row = report["lanes"][0]
    if bad == "clock":
        row["sampledAt"] = "bad"
    elif bad == "expiry":
        row["expires_at"] = "bad"
    elif bad == "future":
        row["sampledAt"] = _iso(NOW + 1)
    elif bad == "stale":
        report["generatedAt"] = _iso(NOW - 1801)
    elif bad == "schema":
        report["schema"] = True
    elif bad == "cadence":
        del report["intervalSeconds"]
    elif bad == "kind":
        row["kind"] = "openai-api"
    elif bad == "missing":
        row.pop("meters")
    else:
        row["meters"][0]["usedPercent"] = False if bad == "boolean" else -1
    html = await page(report)
    assert 'data-lane="codex:a"' not in html
    assert "Paid per use" not in html and "has the most left" not in html


async def test_nested_limit_can_close_an_otherwise_healthy_account(page):
    report = _report(20)
    meter = report["lanes"][0]["meters"][0]
    meter["windows"] = {
        "primary": dict(meter),
        "secondary": {"usedPercent": 100, "windowMins": 300, "resetsAt": NOW + 3600},
    }
    html = await page(report)
    assert "No lane is open" in html and "held by a shorter limit" in html
    assert "<b>80%</b>" in html


async def test_low_is_neither_open_nor_closed_and_unknown_is_not_zero(page):
    html = await page(_report(90))
    assert "Low: GPT" in html and "90%" in html and "No lane is open" in html
    assert ", closed</span>" not in html and ", open</span>" not in html
    html = await page(_report(None))
    assert "No reading:" in html and "Paid per use" not in html
    assert "<b>100%</b>" in await page(_report(0))


async def test_unavailable_and_money_do_not_create_subscription_quota(page):
    html = await page(None)
    assert "No lane report" in html and "lane is open" not in html
    report = _report(None)
    report["apiCredits"] = {"schema": 1, "accounts": [{"provider": "openai-api", "balance": 42}]}
    report["lanes"].append(
        {"id": "openai-api:a", "kind": "openai-api", "status": "ok", "balance": {"total": 42}}
    )
    report["lanes"][0]["balance"] = {"total": 42}
    html = await page(report)
    assert "No lane is open" in html and "42.00" not in html
    report["lanes"] = [
        {"id": "deepinfra:plan", "kind": "deepinfra", "status": "ok", "balance": {"total": 0}}
    ]
    html = await page(report)
    assert ", closed</span>" in html and "<b>0%</b>" not in html
    report["lanes"][0]["balance"]["total"] = 2
    html = await page(report)
    assert "1 lane is open" in html and "<b>100%</b>" not in html


async def test_feed_respects_projection_and_enrollment(page, monkeypatch):
    report = _report(25)
    report["lanes"].append(
        {
            "id": "kimi:plan",
            "kind": "kimi",
            "status": "ok",
            "meters": [{"limitId": "month", "usedPercent": 20}],
        }
    )
    report["laneFeed"] = lane_feed.build_lane_feed(report, now=NOW)
    monkeypatch.setattr(routes._fleet_ui_config, "native_codex_meters", frozenset)
    monkeypatch.setattr(
        routes, "_display_config", lambda _: {"defaults": {"hidden_subscriptions": ["kimi:plan"]}}
    )
    html = await page(report)
    assert "Kimi" not in html and "No lane is open" in html
    assert "No reading:" in html and "<b>75%</b>" not in html


@pytest.mark.parametrize(
    "damage",
    [
        "age",
        "duplicate",
        "unknown_reset",
        "unknown_unit",
        "source",
        "shape",
        "malformed_expiry",
        "gateway",
        "future_limit",
        "missing_total",
        "money",
        "missing_rate",
    ],
)
async def test_damaged_publication_cannot_claim_capacity(page, damage):
    report = _report(0)
    feed = report["laneFeed"] = lane_feed.build_lane_feed(report, now=NOW)
    lane = feed["lanes"][-1]
    limit = lane["limits"][0]
    if damage == "age":
        feed["max_age_seconds"] *= 100
    elif damage == "duplicate":
        feed["lanes"].append(lane)
    elif damage == "unknown_reset":
        limit["reset"] = {"kind": "unrecognized"}
    elif damage == "unknown_unit":
        limit["unit"] = "other"
    elif damage == "source":
        lane["source"] = "openai-api"
    elif damage == "shape":
        lane["limits"] = ["not a limit"]
    elif damage == "malformed_expiry":
        lane["expires_at"] = "not a clock"
    elif damage == "gateway":
        lane["gateway_up"] = True
    elif damage == "future_limit":
        limit["observed_at"] = NOW + 300
    elif damage == "missing_total":
        limit["total"] = None
    elif damage == "money":
        limit["balance"] = 42
    elif damage == "missing_rate":
        del limit["rate"]
    html = await page(report)
    assert 'data-lane="codex:a"' not in html and "<b>100%</b>" not in html
    assert "1 lane is open" not in html


async def test_real_reader_slope_has_feed_units_and_does_not_survive_a_reset(page):
    # Fractional observations of 15% and 25% one hour apart: ten points/h, not 0.1.
    report = _report(25)
    meter = report["lanes"][0]["meters"][0]
    meter["resetsAt"] = reset = NOW + 86400
    for t, fraction in [(NOW - 3600, 0.15), (NOW, 0.25)]:
        overview.LANE_SAMPLES.observe("codex:a:7d", t, fraction, reset)
    body = await page(report)
    assert "Low: GPT" in body and "projected" in body
    assert "1 lane is open" not in body
    meter["resetsAt"] += 86400
    assert "1 lane is open" in await page(report, "/ui/overview")


async def test_old_envelope_and_expired_projection_cannot_be_resurrected(page):
    report = _report()
    feed = report["laneFeed"] = lane_feed.build_lane_feed(report, now=NOW)
    feed["generated_at"] = NOW - 1801
    report["generatedAt"] = _iso(NOW - 1801)
    html = await page(report)
    assert "No reading:" in html and "<b>75%</b>" not in html
    feed["generated_at"] = NOW
    report["generatedAt"] = _iso(NOW)
    feed["lanes"][-1]["limits"][0]["forecast_end"]["at"] = NOW
    html = await page(report)
    assert "No reading:" in html and "<b>75%</b>" not in html


async def test_gauges_still_use_raw_observations_and_feed_is_display_only(page, monkeypatch):
    seen = []
    monkeypatch.setattr(routes, "_publish_lane_gauges", seen.append)
    report = _report(12)
    report["laneFeed"] = lane_feed.build_lane_feed(_report(50), now=NOW)
    assert "<b>50%</b>" in await page(report)
    assert len(seen) == 1
    assert {x["id"]: x["meters"][0]["used_pct"] for x in seen[0]["lanes"] if x.get("meters")} == {
        "codex:a": 12
    }
    regular = await routes._collect_view(project=False)
    assert regular["subscriptions"][0]["meters"][0]["pct"] == 12
    assert "feed" not in regular["subscriptions"][0]


async def test_no_implicit_join_between_local_accounts_and_the_single_gateway_sample(
    page, monkeypatch
):
    report = _report()
    monkeypatch.setattr(
        routes._accounts,
        "account_view",
        lambda *_: [{"label": "A", "seen": True, "reading_stale": True}],
    )
    html = await page(report)
    # Each lane has one trigger; the same name also appears in the dialog and board.
    identities = re.findall(r'aria-label="Evidence for (Claude[^"]*)"', html)
    assert identities == ["Claude · anthropic:proxy"]
    assert html.count(">Claude</span>") == 1
    assert "1 lane is open" in html and "No reading:" in html
    routes.time.time.assert_called_once_with()


async def test_one_bad_lane_cannot_declare_other_subscriptions_unavailable(page):
    report = _report(20)
    report["lanes"].append(
        {
            "id": "zai:plan",
            "kind": "zai",
            "status": "ok",
            "meters": [{"limitId": "7d", "usedPercent": 0, "current": 100, "allowance": 100}],
        }
    )
    html = await page(report)
    assert "<b>80%</b>" in html and "<b>100%</b>" not in html
    assert "1 lane is open" in html


async def test_published_gateway_is_independent_of_report_age_and_local_accounts(page, monkeypatch):
    report = _report(0)
    report["generatedAt"] = _iso(NOW - 1801)
    first = {"util_7d": 0.31, "observed_at": NOW, "reset_7d": NOW + 86400}
    report["laneFeed"] = lane_feed.build_lane_feed(
        report,
        now=NOW,
        admission={"weekly_pacing": {"accounts": [first]}},
        health={"upstream_egress_ok": True},
    )
    monkeypatch.setattr(
        routes._accounts,
        "account_view",
        lambda *_: [{"label": "A", "seen": True}, {"label": "B", "seen": True}],
    )
    html = await page(report)
    assert "1 lane is open" in html and "<b>69%</b>" in html
    assert html.count('data-lane="anthropic:proxy"') == 1 and "100%" not in html
    assert "No reading:" in html and "GPT" in html
    assert "<b>69%</b>" in await page(None, "/ui/overview", NOW + 1800)
    old = await page(None, "/ui/overview", NOW + 1801)
    assert "data-lane=" not in old and "No reading:" in old


async def test_raw_gateway_uses_existing_local_observations_only(page, monkeypatch):
    account = {"label": "A", "seen": True, "bearer_id": "test-first", "proxy_identity": "unique"}
    monkeypatch.setattr(routes._accounts, "account_view", lambda *_: [account])
    monkeypatch.setitem(routes._proxy.state, "upstream_egress_ok", True)
    monkeypatch.setitem(
        routes._proxy.bearer_state,
        "test-first",
        {
            "unified_at": NOW,
            "unified": {"util_7d": 0.43, "reset_7d": NOW + 86400},
        },
    )
    html = await page(_report(100))
    assert "1 lane is open" in html and "<b>57%</b>" in html
    assert "test-first" not in html
    unified = routes._proxy.bearer_state["test-first"]["unified"]
    unified["reset_7d"] = NOW + 1
    assert 'data-lane="anthropic:proxy"' not in await page(None, "/ui/overview", NOW + 1)
    unified["reset_7d"] = NOW + 86400
    account["reading_stale"] = True
    html = await page(None, "/ui/overview")
    assert "<b>57%</b>" not in html and "No reading:" in html
    assert "No lane is open" in html


async def test_independent_report_does_not_revive_expired_or_ambiguous_mimo(
    page, tmp_path, monkeypatch
):
    path = tmp_path / "mimo.json"
    monkeypatch.setenv("THROTTLE_MIMO_REPORT", str(path))
    main = _report()
    main["lanes"].append(
        {
            "id": "mimo:plan",
            "kind": "mimo",
            "status": "ok",
            "meters": [{"limitId": "7d", "usedPercent": 0}],
        }
    )
    remote = _report(60, id="mimo:plan", kind="mimo", expires_at=NOW + 1)
    path.write_text(json.dumps(remote))
    html = await page(main)
    assert "<b>40%</b>" in html and "<b>100%</b>" not in html
    old = await page(None, "/ui/overview", NOW + 2)
    assert 'data-lane="mimo:plan"' not in old and "<b>100%</b>" not in old
    remote["lanes"] *= 2
    path.write_text(json.dumps(remote))
    assert 'data-lane="mimo:plan"' not in await page(None)


@pytest.mark.parametrize(
    "bad",
    [
        {"meters": True},
        {"status": []},
        {"meters": [{"usedPercent": 0, "resetsAt": "bad"}]},
        {"meters": [{"limitId": "7d", "usedPercent": 0, "resetsAt": 1e300}]},
    ],
)
async def test_malformed_reports_do_not_crash_or_fabricate(page, bad):
    html = await page(_report(**bad))
    assert 'data-lane="codex:a"' not in html and "<b>100%</b>" not in html


async def test_real_snapshot_aged_past_every_clock_has_no_measured_reserve(page):
    report, admission, health = [
        json.loads((SNAPSHOT / f"{name}.json").read_text())
        for name in ("lanes", "admission", "health")
    ]
    report["laneFeed"] = lane_feed.build_lane_feed(
        report, now=NOW, admission=admission, health=health
    )
    html = await page(report, now=NOW + 3600)
    assert "No lane is open" in html and "No reading:" in html
    assert "data-lane=" not in html and "has the most left" not in html
    assert len((await routes._overview_context())["board"]["silent"]) == 8


async def test_mixed_files_and_forecast_garbage_cannot_rejuvenate_a_publication(page):
    for field, value in (("generatedAt", _iso(NOW - 1801)), ("intervalSeconds", 1)):
        report = _report(0)
        report["laneFeed"] = lane_feed.build_lane_feed(report, now=NOW)
        report[field] = value
        assert 'data-lane="codex:a"' not in await page(report)
    report = _report(0)
    feed = report["laneFeed"] = lane_feed.build_lane_feed(report, now=NOW)
    feed["lanes"][-1]["limits"][0]["forecast_end"]["at"] = "invalid"
    assert 'data-lane="codex:a"' not in await page(report)


async def test_unknown_label_and_unsafe_raw_alias_cannot_reach_the_page(page):
    report = _report(0, id="codex:private@example.test")
    html = await page(report)
    assert "private" not in html.lower() and "1 lane is open" not in html
    report = _report(0)
    feed = report["laneFeed"] = lane_feed.build_lane_feed(report, now=NOW)
    feed["lanes"][-1].update(name="unsafe label", plan="private@example.test")
    html = await page(report)
    assert "unsafe label" not in html and "private@" not in html


async def test_credits_have_their_own_units_and_feed_forecast(page):
    report = _report(50, id="zai:plan", kind="zai")
    reset = NOW + 86400
    report["lanes"][0]["meters"][0].update(allowance=20000, current=10000, resetsAt=reset)
    for t, fraction in [(NOW - 3600, 0.4), (NOW, 0.5)]:
        overview.LANE_SAMPLES.observe("zai:plan:7d", t, fraction, reset)
    html = await page(report)
    assert "Low: Z.AI" in html and "projected" in html
    assert "1 lane is open" not in html
