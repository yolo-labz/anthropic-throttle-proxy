"""Amazon Bedrock FinOps UI routes and Jinja wiring (projection in ``bedrock_ledger``).

File I/O runs only inside ``asyncio.to_thread(view, ...)`` on these routes — never
on ``/__throttle/health`` or ``/metrics``. Wrapped in the shared ``ui.auth.guard``.
"""

from __future__ import annotations

import asyncio
import time
from typing import Final

import aiohttp_jinja2
from aiohttp import web

from . import auth as _auth
from . import navigation
from .bedrock_ledger import (
    DEFAULT_PATH,
    ENV,
    LANES_DIR_ENV,
    POLICY_ENV,
    STANDARD_RATES_PER_MTOK,
    WRITER_ENV,
    panel_enabled,
    policy_path_for,
    spend_path,
    view,
)

_TPL: Final[str] = "partials/bedrock_spend.html"


async def bedrock_spend_partial(request: web.Request) -> web.Response:
    """GET /ui/bedrock-spend — HTMX fragment (or full page outside HX-Request)."""
    ctx = await asyncio.to_thread(view, time.time())
    fragment = aiohttp_jinja2.get_env(request.app).get_template(_TPL).render(bedrock=ctx)
    if not request.headers.get("HX-Request"):
        from .routes import _ASSET_V

        fragment = _STANDALONE.format(asset_v=_ASSET_V, fragment=fragment)
    return web.Response(text=fragment, content_type="text/html", headers=navigation.HEADERS)


async def bedrock_spend_json(_request: web.Request) -> web.Response:
    """GET /__throttle/bedrock-spend — JSON projection of the same view."""
    doc = await asyncio.to_thread(view, time.time())
    return web.json_response(doc, headers={"Cache-Control": "private, no-store"})


_STANDALONE: Final[str] = (
    '<!doctype html><html lang="en"><head><meta charset="utf-8">'
    "<title>Bedrock spend · Throttler</title>"
    '<meta name="viewport" content="width=device-width,initial-scale=1">'
    '<link rel="stylesheet" href="/ui/static/style.css?v={asset_v}">'
    "</head><body><main>{fragment}</main></body></html>"
)


def attach_bedrock_spend(app: web.Application, *, attach_global: bool = True) -> None:
    """Mount JSON + HTML routes (guarded like every other /ui route)."""
    app.router.add_get("/__throttle/bedrock-spend", _auth.guard(bedrock_spend_json))
    app.router.add_get("/ui/bedrock-spend", _auth.guard(bedrock_spend_partial))
    if attach_global:
        attach_bedrock_spend_global(app)


def attach_bedrock_spend_global(app: web.Application) -> None:
    """Publish ``bedrock_spend_enabled`` for dashboard.html / tokens.html."""
    aiohttp_jinja2.get_env(app).globals["bedrock_spend_enabled"] = panel_enabled


__all__ = [
    "DEFAULT_PATH",
    "ENV",
    "LANES_DIR_ENV",
    "POLICY_ENV",
    "STANDARD_RATES_PER_MTOK",
    "WRITER_ENV",
    "attach_bedrock_spend",
    "attach_bedrock_spend_global",
    "panel_enabled",
    "policy_path_for",
    "spend_path",
    "view",
]
