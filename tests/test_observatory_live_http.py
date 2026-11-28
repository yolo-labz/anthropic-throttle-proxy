"""Mounted live GET, auth/frozen gating, and exact retained report projection."""

import json
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from anthropic_throttle_proxy.ui import auth, routes, usage
from anthropic_throttle_proxy.ui import observatory_live as live

SUMMARY = (
    Path(__file__).resolve().parents[1] / "specs/380-usage-panel/usage-summary.v1.example.json"
)


@pytest.fixture
async def ui(tmp_path, monkeypatch):
    token = token_urlsafe()
    authfile = tmp_path / "token"
    authfile.write_text(token, encoding="utf-8")
    monkeypatch.setenv(auth.ENV, str(authfile))
    path = tmp_path / "summary.json"
    raw = SUMMARY.read_bytes()
    path.write_bytes(raw)
    monkeypatch.setenv(usage.ENV, str(path))
    monkeypatch.setattr(usage, "_cache", {"key": None, "result": (None, None)})
    app = web.Application()
    reads = []

    async def supplier():
        reads.append(True)
        return {
            "version": "observatory-live-v1",
            "observed_at": 1795895400.0,
            "source_key": "fixture",
            "generation": None,
            "gauges": [],
            "subscriptions": [
                {
                    "key": "c1",
                    "label": "Fixture window",
                    "scope": {"provider": "codex", "lane": "sample:a", "window": "primary"},
                    "unit": "percent",
                    "used": None,
                    "limit": None,
                    "remaining": None,
                    "used_percent": "93",
                    "reset_at": 1795896000,
                    "observed_at": 1795895340,
                    "source_key": "fixture",
                    "status": "measured",
                    "reason": None,
                }
            ],
            "cache": [],
            "rates": [],
            "latency": [],
            "health": [],
            "history": [],
            "freshness": {},
        }

    def validate_fixture(payload):
        assert payload["version"] == "observatory-live-v1" and payload["source_key"] == "fixture"
        return payload

    app[live.LIVE_INPUTS] = supplier
    app[live.LIVE_VALIDATOR] = validate_fixture
    routes.attach_ui(app)
    app.on_startup.clear()
    async with TestClient(TestServer(app), headers={"X-Forwarded-For": "203.0.113.9"}) as client:
        yield client, token, sha256(raw).hexdigest(), reads


async def test_denied_invalid_and_frozen_make_no_live_source_reads(ui):
    client, token, digest, reads = ui
    bad_query = f"?mode=frozen&as_of={digest}"
    for uri in (live.LIVE_PATH, "/ui/observatory", live.LIVE_PATH + bad_query):
        res = await client.get(uri, allow_redirects=False)
        assert (res.status, res.headers["Location"]) == (303, auth.LOGIN_PATH)
    assert not reads
    assert (
        await client.post("/ui/login", data={"token": token}, allow_redirects=False)
    ).status == 303
    for query in (bad_query, "?as_of=", "?provider=unbound"):
        rejected = await client.get(live.LIVE_PATH + query)
        assert rejected.status == 400 and "no-store" in rejected.headers["Cache-Control"]
    assert (await client.head(live.LIVE_PATH)).status == 405
    frozen = await client.get("/ui/observatory" + bad_query)
    html = await frozen.text()
    assert frozen.status == 200 and "no-store" in frozen.headers["Cache-Control"]
    assert (
        "observatory_live_dashboard.js" not in html and "data-observatory-live-endpoint" not in html
    )
    assert "ob-exact-data" in html and not reads


async def test_current_json_and_ssr_use_the_same_injected_panel_contract(ui):
    client, token, _, reads = ui
    assert (
        await client.post("/ui/login", data={"token": token}, allow_redirects=False)
    ).status == 303
    res = await client.get(live.LIVE_PATH)
    assert res.status == 200 and res.content_type == "application/json"
    assert res.headers["Cache-Control"] == "private, no-store"
    assert "Access-Control-Allow-Origin" not in res.headers
    result = await res.json()
    assert result["subscriptions"][0]["used_percent"] == "93" and len(reads) == 1
    page = await client.get("/ui/observatory")
    html = await page.text()
    assert page.status == 200 and len(reads) == 2
    assert html.count('data-observatory-live-endpoint="/ui/observatory/live"') == 1
    assert html.count("/ui/static/observatory_live_dashboard.js?v=") == 1
    assert html.index("Usage now") < html.index('class="ob-controls"')
    assert "Fixture window" in html
    assert 'data-observatory-live-field="used_percent">93</span>' in html


async def test_no_validator_refuses_before_entering_the_snapshot_supplier():
    app = web.Application()

    async def forbidden():
        pytest.fail("Unvalidated live source was accessed")

    app[live.LIVE_INPUTS] = forbidden
    routes.attach_ui(app)
    app.on_startup.clear()
    async with TestClient(TestServer(app)) as client:
        response = await client.get(live.LIVE_PATH)
        assert response.status == 503 and "no-store" in response.headers["Cache-Control"]
        assert await response.json() == {"error": "Live observations unavailable."}


async def test_report_replacement_does_not_reuse_previous_quota_as_a_new_observation(
    tmp_path, monkeypatch
):
    path = tmp_path / "report.json"
    clock = 1795896001.0
    report = {
        "schema": 1,
        "generatedAt": "2026-11-28T20:00:00Z",
        "intervalSeconds": 900,
        "lanes": [
            {
                "id": "codex:a",
                "kind": "codex",
                "status": "ok",
                "sampledAt": "2026-11-28T19:49:20Z",
                "meters": [
                    {
                        "limitId": "codex",
                        "planType": "pro",
                        "windows": {
                            "primary": {
                                "usedPercent": 93,
                                "windowMins": 10080,
                                "resetsAt": 1796427846,
                            }
                        },
                    }
                ],
            }
        ],
    }
    path.write_text(json.dumps(report), encoding="utf-8")
    monkeypatch.setenv("THROTTLE_LANES_FILE", str(path))
    monkeypatch.setattr(live, "_oauth_observations", lambda: {})
    monkeypatch.setattr(live.time, "time", lambda: clock)
    first = await live.collect_live_inputs()
    assert len(first["subscriptions"]) == 1
    reading = first["subscriptions"][0]
    assert (reading["used_percent"], reading["reset_at"]) == ("93", 1796427846)
    again = await live.collect_live_inputs()
    assert again["subscriptions"] == first["subscriptions"]
    path.write_text("malformed replacement", encoding="utf-8")
    assert not (await live.collect_live_inputs())["subscriptions"]
