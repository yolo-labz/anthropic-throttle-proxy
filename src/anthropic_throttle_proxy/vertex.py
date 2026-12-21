"""Google Vertex AI lane: one fleet-wide bucket, model from the path, USD ceiling.

21/12/2026 17:11 BRT: 38 Pi seats reached Vertex directly inside one minute.
Google answered 123 requests with ``429 RESOURCE_EXHAUSTED``; 20 sessions stopped
on it (three straight 429s spend Pi's two retries), and two minutes later the
unmetered spend closed the billing account (403) for everyone.

The queue, AIMD, pushback retry and dispatch gap are the gateway's own. Only what
is different about Vertex lives here:

* Every Pi process mints its own access token from the same Google login, so a
  hash of ``Authorization`` gives each seat a private limiter and paces nothing.
  The whole lane is one bucket.
* The model is in the URL (``.../models/<id>:streamGenerateContent``).
* It is pay-as-you-go. ``THROTTLE_API_KEY_USD_CEILING`` bounds the lane's spend
  over the rolling window, and an unpriced model is refused, because spend that
  cannot be counted cannot be bounded.

Off unless ``THROTTLE_VERTEX_LANE=1``: no other lane changes behaviour.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping

from aiohttp import web

BEARER_ID = "vertex"

_GENERATE_RE = re.compile(r"/models/([^/:]+):(?:streamGenerateContent|generateContent)$")


def enabled() -> bool:
    return os.environ.get("THROTTLE_VERTEX_LANE") == "1"


def bearer_id(headers: Mapping[str, str]) -> str:
    authenticated = any(name.lower() in {"authorization", "x-goog-api-key"} for name in headers)
    return BEARER_ID if authenticated else "_anon"


def generation_model(path: str) -> str:
    """Model id of a generation request, or ``""`` (another route, another lane)."""
    match = _GENERATE_RE.search("/" + path.strip("/")) if enabled() else None
    return match[1] if match else ""


def budget_refusal(reason: str) -> web.Response:
    """Final for the client: Pi stops on "out of budget" instead of retrying."""
    return web.json_response(
        {
            "error": {
                "code": 402,
                "status": "RESOURCE_EXHAUSTED",
                "message": f"Vertex lane out of budget: {reason} (Throttler ceiling, not Google)",
            }
        },
        status=402,
    )
