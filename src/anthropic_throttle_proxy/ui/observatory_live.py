"""Guarded transport and admitted cached inputs for the live Observatory panel."""

from __future__ import annotations

import asyncio
import json
import stat
import time
from collections.abc import Awaitable, Callable
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from typing import Any

from aiohttp import web

from .. import accounts, lanes
from . import auth, usage
from .observatory_live_access import allow_tailscale_serve_live_read
from .observatory_live_metrics import collect_process_inputs
from .observatory_live_projection import PROCESS_SOURCE, SubscriptionComparisons, assemble_live

LIVE_PATH = "/ui/observatory/live"
LIVE_VERSION = "observatory-live-v1"
_PROCESS = "gateway-process"
MAX_REPORT_BYTES = 256 * 1024
LIVE_INPUTS: web.AppKey[Callable[[], Awaitable[dict[str, Any]]]] = web.AppKey(
    "observatory_live_inputs", Callable
)
LIVE_VALIDATOR: web.AppKey[Callable[[dict[str, Any]], dict[str, Any]]] = web.AppKey(
    "observatory_live_validator", Callable
)
_SUMMARY_UNSET = object()
_MAX_WIRE_BYTES = 512 * 1024
_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


@lru_cache(maxsize=1)
def _decoded_lane_report(path: Path, revision: tuple[int, ...]) -> dict | None:
    # Per-file identity, never a provider refresh or a Prometheus mirror.
    with path.open("rb") as stream:
        body = stream.read(MAX_REPORT_BYTES + 1)
    if len(body) > MAX_REPORT_BYTES:
        return None
    report = json.loads(body)
    return report if isinstance(report, dict) and report.get("schema") == 1 else None


def _retained_lane_report() -> dict | None:
    if not (bound := lanes.report_path()):
        return None
    path = Path(bound)
    try:
        st = path.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_REPORT_BYTES:
            return None
        revision = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
        return _decoded_lane_report(path, revision)
    except (OSError, ValueError, RecursionError):
        return None  # An invalid or missing replacement is unavailable, not fresh older data.


def _oauth_observations() -> dict:
    # Only non-secret configured labels cross the adapter boundary; cached entry
    # clocks and parsed observations are reused without resolving credentials.
    return {
        label: accounts._endpoint_cache.get(path)
        for label, path in accounts.parse_spec(accounts.config.ACCOUNT_CRED_PATHS)
    }


def _retained_sources():
    path = usage.summary_path()
    summary = usage._read(path)[0] if path is not None else None
    return _retained_lane_report(), summary


def _publication(summary: Any) -> str | None:
    """Loaded-bytes identity of a usage summary; None for absence or an unloaded object."""
    return getattr(summary, "loaded_sha256", None)


class LiveCollector:
    """One bounded process-local capture shared by all authenticated UI readers."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.previous = None
        self.comparisons = SubscriptionComparisons()
        self.cached = None
        self.cached_summary: Any = None  # the usage publication the cached capture describes
        self.captured_monotonic = 0.0

    async def capture(self, summary: Any = _SUMMARY_UNSET) -> dict[str, Any]:
        if summary is _SUMMARY_UNSET:
            report, summary = await asyncio.to_thread(_retained_sources)
        else:
            report = await asyncio.to_thread(_retained_lane_report)
        process = collect_process_inputs(source_key=PROCESS_SOURCE, observed_at=time.time())
        comparisons = deepcopy(self.comparisons)
        result = assemble_live(
            process, report, _oauth_observations(), summary, self.previous, comparisons
        )
        self.cached = result
        self.cached_summary = summary
        self.previous = process.snapshot
        self.comparisons = comparisons
        self.captured_monotonic = time.monotonic()
        return result

    async def __call__(self, summary: Any = _SUMMARY_UNSET) -> dict[str, Any]:
        async with self.lock:
            # A page that bound another publication never reuses this capture: its live
            # freshness must describe the bytes that page serves. Polls keep the 10 s budget.
            other = summary is not _SUMMARY_UNSET and _publication(summary) != _publication(
                self.cached_summary
            )
            if self.cached is None or other or time.monotonic() - self.captured_monotonic >= 10:
                return await self.capture(summary)
            return self.cached


async def collect_live_inputs() -> dict[str, Any]:
    """One fresh source cut for offline adapters; mounted UI uses its own collector."""
    return await LiveCollector().capture()


async def _snapshot(request: web.Request, summary: Any = _SUMMARY_UNSET) -> dict[str, Any] | None:
    if (
        not auth.is_local(request)
        and not auth.current_gate().enabled
        and not allow_tailscale_serve_live_read(request)
    ):
        return None
    supplier = request.app.get(LIVE_INPUTS)
    validate = request.app.get(LIVE_VALIDATOR)
    if supplier is None or validate is None:
        return None
    try:
        # The page has already admitted one usage publication. Reuse that exact
        # object (including known absence) rather than racing a rotated pointer.
        payload = (
            await supplier(summary) if isinstance(supplier, LiveCollector) else await supplier()
        )
        return validate(payload)
    except ValueError:
        return None  # Never echo rejected values or surface a partially trusted payload.


async def live_json(request: web.Request) -> web.Response:
    if request.method != "GET":
        return web.json_response(
            {"error": "Live observations support GET only."},
            status=405,
            headers=_HEADERS | {"Allow": "GET"},
        )
    if request.query:
        return web.json_response(
            {"error": "Live observations do not accept query parameters."},
            status=400,
            headers=_HEADERS,
        )
    if (snapshot := await _snapshot(request)) is not None:
        body = json.dumps(snapshot, allow_nan=False, separators=(",", ":")).encode()
        if len(body) <= _MAX_WIRE_BYTES:
            return web.Response(body=body, content_type="application/json", headers=_HEADERS)
    return web.json_response(
        {"error": "Live observations unavailable."}, status=503, headers=_HEADERS
    )


def _subscription_cards(snapshot):
    from datetime import UTC, datetime

    from .observatory_live_subscription_view import subscription_cards

    detail_rows = snapshot.get("subscription_details", [])
    details = {(row["source_key"], row["key"]): row for row in detail_rows}
    cards = subscription_cards(
        snapshot["subscriptions"],
        now=snapshot["observed_at"],
        eligibility={key: row["presentation"] for key, row in details.items()},
        live_bindings=True,
    )
    for card, row in zip(cards, snapshot["subscriptions"], strict=True):
        card.update(key=row["key"], source_key=row["source_key"], burn_rate=None)
        detail = details.get((row["source_key"], row["key"]))
        if detail is None or detail["comparison"]["delta"]["status"] != "measured":
            continue
        delta = detail["comparison"]["delta"]
        before = detail["previous_observed_at"]
        if delta["burn_rate"] is not None:
            card["burn_rate"] = (
                delta["burn_rate"]
                + " "
                + delta["burn_rate_unit"].replace("_", " ")
                + (" (rounded)" if delta["burn_rate_rounded"] else "")
            )
        card["delta"] = {
            "value": ("" if delta["value"].startswith("-") else "+") + delta["value"],
            "unit": delta["unit"].replace("_", " "),
            "from": {"datetime": datetime.fromtimestamp(before, UTC).isoformat()}
            if before
            else None,
            "to": {"datetime": datetime.fromtimestamp(row["observed_at"], UTC).isoformat()},
        }
    return cards


async def live_panel_context(request: web.Request, summary: Any = _SUMMARY_UNSET) -> dict[str, Any]:
    if (snapshot := await _snapshot(request, summary)) is None:
        return {"live_panel": {"id": "ob-live", "available": False}}
    from .observatory_live_gauges import build_live_gauges
    from .observatory_live_latency import build_live_latency_view
    from .observatory_live_timeline import build_live_timeline
    from .observatory_live_view import build_live_panel

    panel = build_live_panel(snapshot, now=snapshot["observed_at"])
    labels = {
        f"{row['source_key']}:{row['key']}": row["label"] for row in snapshot["subscriptions"]
    }
    for entry in panel["freshness"]:
        entry["label"] = labels.get(entry["source"], entry["label"])
    return dict(
        live_panel=panel,
        live_endpoint=LIVE_PATH,
        live_snapshot=snapshot,
        subscription_cards=_subscription_cards(snapshot),
        live_gauges=build_live_gauges(snapshot | {"subscriptions": []}),
        live_latency=build_live_latency_view(snapshot["latency"], id_prefix="ob-live-latency"),
        live_timeline=build_live_timeline(snapshot["history"], instance_id="ob-live-timeline"),
    )
