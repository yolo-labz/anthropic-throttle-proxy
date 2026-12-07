"""Browser modules are served with their relative imports pinned to this build.

The page versions the ENTRY module's URL. A module's own relative specifiers
do not inherit that query, so a browser could keep a previous build's child
module under the new entry (project audit, 05/12/2026).
"""

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

from anthropic_throttle_proxy.ui import auth, routes

ENTRY = "observatory_live_dashboard.js"
LEAF = "observatory_live.js"


def get(name: str, query: str = "") -> web.Request:
    return make_mocked_request("GET", f"/ui/static/{name}{query}", match_info={"name": name})


async def test_entry_module_pins_its_relative_imports():
    response = await routes.static_module(get(ENTRY))
    assert f"./observatory_live.js?v={routes._ASSET_V}" in response.text
    assert f"./observatory_live_charts.js?v={routes._ASSET_V}" in response.text
    assert response.content_type == "text/javascript"
    # An unversioned fetch must revalidate; only this build's query may pin.
    assert response.headers["Cache-Control"] == "no-cache"


async def test_versioned_request_is_immutable():
    response = await routes.static_module(get(ENTRY, f"?v={routes._ASSET_V}"))
    assert response.headers["Cache-Control"] == "public, max-age=31536000, immutable"
    assert f"?v={routes._ASSET_V}" in response.text


async def test_leaf_module_is_served_unchanged():
    response = await routes.static_module(get(LEAF))
    assert response.text == (routes._STATIC / LEAF).read_text(encoding="utf-8")


@pytest.mark.parametrize("name", ["../routes.py", "nope.js", ".hidden.js", "style.css"])
async def test_only_plain_module_names_are_served(name):
    with pytest.raises(web.HTTPNotFound):
        await routes.static_module(get(name))


async def test_the_module_route_wins_over_the_static_prefix(monkeypatch):
    # Route order is the risk: the static prefix would otherwise answer with the
    # unversioned file and the browser would keep the previous build's child.
    monkeypatch.delenv(auth.ENV, raising=False)
    app = web.Application()
    routes.attach_ui(app)
    app.on_startup.clear()
    async with TestClient(TestServer(app)) as client:
        response = await client.get(f"/ui/static/{ENTRY}?v={routes._ASSET_V}")
        body = await response.text()
        assert response.status == 200
        assert response.content_type == "text/javascript"
        assert response.headers["Cache-Control"] == "public, max-age=31536000, immutable"
        assert f"./observatory_live.js?v={routes._ASSET_V}" in body
        css = await client.get("/ui/static/style.css")
        assert css.status == 200 and "text/css" in css.content_type
