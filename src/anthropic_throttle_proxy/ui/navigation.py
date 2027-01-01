"""Request-local investigation links. Never carry the incoming query or a lane/account ID."""

from dataclasses import dataclass
from datetime import date
from typing import Any
from urllib.parse import urlencode

import aiohttp_jinja2
from aiohttp import web

from .. import fleet

# Public provider keys only, not a discovery list of running accounts. Match the
# summary's provider column literally: subscriptions and APIs are not aliases.
PROVIDERS = (
    "anthropic",
    "claude-lane",
    "codex",
    "codex-subscription",
    "copilot",
    "deepinfra",
    "deepseek",
    "google-vertex",
    "groq",
    "kimi",
    "mimo",
    "minimax",
    "openai-api",
    "openai-codex",
    "zai",
)
HEADERS = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"}


def _workload(name: str) -> bool:
    # Existing Gateway-only picker: public bookmarks or an explicitly configured
    # sibling name. Never extend the investigation list with these labels.
    if name in (*PROVIDERS, "local", "central", "self", "z.ai"):
        return True
    return any(name == key for key, _ in fleet.parse_spec(fleet.config.FLEET_HEALTH_URLS))


@dataclass(frozen=True)
class Focus:
    lane: str = ""
    start: date | None = None
    end: date | None = None

    def query(self, source: str | None = None) -> str:
        # The workload picker belongs to Gateway alone, never to a cross-page link.
        fields = {"source": source, "lane": self.lane, "from": self.start, "to": self.end}
        query = urlencode({key: value for key, value in fields.items() if value})
        return "?" + query if query else ""


DEFAULT_WORKLOAD = 200


def workload_percent(request: web.Request) -> int:
    """The what-if belongs only to the live overview, never to a usage selection."""
    query = request.query
    if request.path == "/ui/overview" and (
        len(set(query)) != len(query) or set(query) - {"rev", "workload_percent"}
    ):
        raise web.HTTPBadRequest(text="Invalid overview selection.", headers=HEADERS)
    raw = query.get("workload_percent")
    if raw is None:
        return DEFAULT_WORKLOAD
    if (
        len(raw) in (2, 3)
        and raw.isascii()
        and raw.isdecimal()
        and not raw.startswith("0")
        and 50 <= int(raw) <= 200
    ):
        return int(raw)
    raise web.HTTPBadRequest(text="Use a whole workload percent from 50 to 200.", headers=HEADERS)


def selection(request: web.Request) -> Focus:
    query = request.query
    keys = set(query)
    allowed = {"lane", "from", "to"}
    if request.path in ("/ui", "/ui/gateway"):
        allowed.add("source")  # also accept the original /ui?source=… bookmark
    if request.path == "/ui" and "source" not in keys:
        allowed.add("workload_percent")
    lane = query.get("lane", "")
    first, last = query.get("from", ""), query.get("to", "")
    try:
        if len(keys) != len(query) or not keys <= allowed or (lane and lane not in PROVIDERS):
            raise ValueError
        if "source" in keys and not _workload(query["source"]):
            raise ValueError
        if ("from" in keys) != ("to" in keys):
            raise ValueError
        if not first and not last:
            return Focus(lane)
        start, end = date.fromisoformat(first), date.fromisoformat(last)
        if first != start.isoformat() or last != end.isoformat() or start > end:
            raise ValueError
        return Focus(lane, start, end)
    except ValueError:
        path = "/ui/tokens" if request.path == "/ui/usage" else request.path
        raise web.HTTPBadRequest(
            content_type="text/html",
            headers=HEADERS,
            text=(
                '<!doctype html><html lang="en"><meta name="viewport" '
                'content="width=device-width,initial-scale=1"><title>Filters unavailable</title>'
                "<p>Filters unavailable. Choose a listed provider and use both dates in order "
                "(America/Recife), or leave both blank. Use only the supplied controls.</p>"
                f'<a href="{path}">Clear filters and try again</a></html>'
            ),
        ) from None


def render(
    template: str, request: web.Request, context: dict[str, Any], focus: Focus
) -> web.Response:
    response = aiohttp_jinja2.render_template(
        template,
        request,
        {
            **context,
            "focus": focus,
            "focus_query": focus.query(),
            "focus_path": request.path,
            "public_providers": PROVIDERS,
        },
    )
    response.headers.update(HEADERS)
    return response
