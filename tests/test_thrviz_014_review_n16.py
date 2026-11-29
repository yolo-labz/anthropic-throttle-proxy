"""N16 review of N09 THRVIZ-014 stack a (f434dd5b). Synthetic lane reports only."""

import asyncio
import copy

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from test_observatory_constraint_boundaries import NOW, _routing_report

from anthropic_throttle_proxy import accounts, config, lanes, proxy
from anthropic_throttle_proxy.ui import routes


def test_rendering_the_lane_view_leaves_the_shared_snapshot_and_routing_unchanged(
    tmp_path, monkeypatch
):
    """lanes.view() returns one cached snapshot to the UI and to routing. Building the
    display rows (including the post-reset caption) must not mutate it."""
    _routing_report(tmp_path, monkeypatch)
    monkeypatch.setattr(lanes, "_cache", None)
    lane_id = "codex:pre_reset_low"
    monkeypatch.setattr(config, "METER_BINDINGS", {"A": lane_id})
    monkeypatch.setattr(config, "METER_BINDINGS_VALID", True)
    monkeypatch.setattr(config, "METER_BINDING_REQUIRED", True)
    monkeypatch.setattr(accounts, "bearer_labels", lambda: {"bid-a": "A"})
    monkeypatch.setattr(lanes, "TTL_S", 1e9)  # keep one snapshot for the whole test
    view = lanes.view(NOW)
    before = copy.deepcopy(view)
    answers = (
        lanes.plan_meter_used_percent(lane_id, NOW),
        proxy._meter_binding_allows("bid-a", NOW),
    )
    rows = routes._build_subscriptions([], view, NOW)
    assert any(r.get("post_reset") for r in rows)  # the caption path really ran
    assert lanes.view(NOW) is view and view == before
    after = (lanes.plan_meter_used_percent(lane_id, NOW), proxy._meter_binding_allows("bid-a", NOW))
    assert answers == after == (10.0, True)


def _render_stats_at_fixture_time(tmp_path, monkeypatch, lane_id):
    """Serve /ui/stats with the route clock pinned to the fixture's NOW."""
    _routing_report(tmp_path, monkeypatch)
    monkeypatch.setattr(lanes, "_cache", None)
    monkeypatch.setattr(routes, "time", type("Clock", (), {"time": staticmethod(lambda: NOW)}))

    async def render():
        app = web.Application()
        routes.attach_ui(app)
        async with TestClient(TestServer(app)) as client:
            return await (await client.get("/ui/stats")).text()

    body = asyncio.run(render())
    at = body.index(f">{lane_id}<")
    return body[body.rfind("<tr", 0, at) : body.index("</tr>", at)]


def test_defect_post_reset_caption_claims_a_refusal_that_no_code_path_makes(tmp_path, monkeypatch):
    """Under stack a nothing is refused after a reset, and this codex lane is bound to no
    seat, so it would not be refused under stack b either. The caption must state
    what is true: the reading predates the reset and is still used as is."""
    row = _render_stats_at_fixture_time(tmp_path, monkeypatch, "codex:pre_reset_low")
    assert "usage unknown until a post-reset sample" in row
    assert "refused" not in row
