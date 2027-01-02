"""HTMX dashboard endpoints.

Routes:
    GET  /ui              — full page (Catppuccin Mocha, one HTMX script).
    GET  /ui/stats        — `<table>` partial; hx-trigger fires every 2 s.
    GET  /ui/config       — config-editor form partial (one row per editable knob).
    POST /ui/config       — set one knob's runtime override (validates + persists).
    POST /ui/config/reset — drop one knob's runtime override, restore env default.
    GET  /ui/static/...   — CSS + favicon.

The hot path proxy is NOT routed through this module. Failure to render the
UI must not break /v1/messages.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import ipaddress
import logging
import math
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, TypedDict, cast
from urllib.parse import urlparse

import aiohttp_jinja2
import jinja2
from aiohttp import web

from .. import accounts as _accounts
from .. import config as _config
from .. import consumers as _consumers
from .. import copilot as _copilot
from .. import fleet as _fleet
from .. import fleet_ui_config as _fleet_ui_config
from .. import history as _history
from .. import lanes as _lanes
from .. import metrics as _metrics
from .. import output_usage as _output_usage
from .. import project_share as _project_share

# Lazy import: keep the proxy hot path free of UI deps.
from .. import proxy as _proxy
from ..billing_reconciliation import BillingEstimate, BillingSettlement, reconcile_billing
from ..limiter import FairBearerLimiter
from ..minimax import retry_after as _header_delay
from . import accepted_outcomes, navigation, observatory_plan
from . import auth as _auth
from . import closure as _closure
from . import observatory_compare as comparison
from . import observatory_evidence as observation_evidence
from . import observatory_flow as flow
from . import observatory_forecast as forecast
from . import observatory_health as operational_health
from . import observatory_investigate as investigation
from . import observatory_latency as latency
from . import observatory_replay as replay
from . import observatory_runtime_inputs as runtime_inputs
from . import overview as _overview
from . import runway as _runway
from . import signals as _signals
from . import usage as _usage
from .observatory_compare_geometry import build_comparison_geometry
from .observatory_flow_geometry import build_flow_geometry
from .observatory_latency_geometry import build_latency_geometry
from .observatory_recorded_flow_geometry import build_recorded_flow
from .observatory_timeline_geometry import build_timeline_geometry
from .presentation import apply_display, apply_workload, attach_provider_capacity, capacity_summary

_HERE = Path(__file__).resolve().parent
_TEMPLATES = _HERE / "templates"
_STATIC = _HERE / "static"


class _BearerView(TypedDict, total=False):
    """The fields of one ``config.bearer_state`` row this module renders.
    ``bearer_state`` is typed ``dict[str, dict[str, object]]`` in config, so
    the render path narrows each row here instead of re-checking per read."""

    inflight: int
    queued: int
    served: int
    last_ratelimit: dict[str, Any] | None
    retry_after_observed_at: float
    unified: dict[str, Any] | None
    unified_at: float | None
    fable_bucket: dict[str, Any] | None


def _files(directory: Path, *, pattern: str = "*", recursive: bool = False) -> list[Path]:
    """Sorted files of ``directory``; a missing directory contributes nothing."""
    try:
        found = directory.rglob(pattern) if recursive else directory.glob(pattern)
        return sorted(p for p in found if p.is_file())
    except OSError:
        return []


def _absorb(h: Any, path: Path) -> None:
    """Add one file to the digest; one unreadable input must not drop the rest."""
    with contextlib.suppress(OSError):
        h.update(path.read_bytes())


def _asset_version(
    static: Path = _STATIC,
    templates: Path = _TEMPLATES,
    view: Path | None = None,
    package: Path | None = None,
) -> str:
    """Content hash of the rendered surface, used as a cache-busting URL suffix.

    Nix normalises every store file's mtime to epoch 1, so aiohttp serves the
    stylesheet with ``Last-Modified: 1970``. A browser with no explicit
    ``Cache-Control`` then applies heuristic freshness (10% of the resource's
    apparent age = decades) and never revalidates: after a rebuild Firefox
    rendered the NEW markup against the OLD CSS, which reads as a totally
    unstyled dashboard (03/08/2026). Hashing content into the URL gives each
    build its own cache entry.

    Review major: the revision must move when ANY rendering input changes —
    hashing only ``ui/static/`` missed template and view-code-only changes,
    so a rebuild could ship new behaviour under the old revision label.
    Naming a fixed list of render modules missed the same way: a geometry,
    evidence or live-view module could change while the label stood still
    (project audit, 05/12/2026), so the whole package is hashed.
    """
    h = hashlib.sha256()
    package = _HERE if package is None else package
    for path in _files(static):
        _absorb(h, path)
    for path in _files(templates, recursive=True):
        _absorb(h, path)
    # This module's own code re-renders the page without touching either
    # directory above — include it or the revision can miss the change.
    _absorb(h, view or Path(__file__))
    for path in _files(package, pattern="*.py"):
        _absorb(h, path)
    for module in ("output_usage.py", "fleet_ui_config.py"):
        _absorb(h, package.parent / module)
    return h.hexdigest()[:12]


_ASSET_V = _asset_version()

# One browser module's relative import of another. The page versions the ENTRY
# module's URL; a module's own relative specifiers do not inherit that query,
# so a browser could keep a previous build's child module under the new entry
# (project audit, 05/12/2026). Rewriting the specifier gives every module in
# the graph its own cache entry per build.
_MODULE_SPECIFIER = re.compile(
    r"""(?P<head>\bfrom\s*|\bimport\s*\(\s*|\bimport\s+)"""
    r"""(?P<quote>['"])(?P<spec>\.{1,2}/[^'"]+\.js)(?P=quote)"""
)
_MODULE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\.js")


async def static_module(request: web.Request) -> web.Response:
    """GET /ui/static/<name>.js — one module with its relative imports pinned."""
    name = request.match_info.get("name", "")
    if not _MODULE_NAME.fullmatch(name):
        raise web.HTTPNotFound()
    try:
        body = (_STATIC / name).read_text(encoding="utf-8")
    except OSError:
        raise web.HTTPNotFound() from None
    versioned = _MODULE_SPECIFIER.sub(
        lambda m: f"{m['head']}{m['quote']}{m['spec']}?v={_ASSET_V}{m['quote']}", body
    )
    # Only the version this build serves may be cached forever; an unversioned
    # fetch (a direct curl, an old page) must revalidate instead of pinning.
    pinned = request.query.get("v") == _ASSET_V
    return web.Response(
        text=versioned,
        content_type="text/javascript",
        headers={"Cache-Control": "public, max-age=31536000, immutable" if pinned else "no-cache"},
    )


# Utilization at/above this fraction of a unified window counts as "pacing"
# even before Anthropic flips the window to ``rejected``.
_PACING_UTIL = 0.80

# Partial-template paths, named once so SonarQube python:S1192 (duplicated
# literal) stays clean. f-strings keep the full literal out of the source.
_PARTIALS = "partials"
_TPL_CONFIG = f"{_PARTIALS}/config.html"


def _bearer_pacing_state(b: dict) -> tuple[str | None, float | None, object]:
    """Classify one bearer for the status strip.

    Returns ``(state, util_5h, retry_after)`` where state is ``"throttled"`` /
    ``"pacing"`` / ``None`` (clear). Worst-wins aggregation is the caller's job.
    """
    unified = b.get("unified") or {}
    util_5h = unified.get("util_5h")
    util_7d = unified.get("util_7d")
    status_5h = unified.get("status") or unified.get("status_5h")
    # The 7d window was not read here at all, so a bearer whose WEEKLY budget is
    # spent — the state two of three fleet accounts sit in mid-week — reported
    # "clear" while the binding line right beside it said 100% (05/08/2026). A
    # rejected window is a rejected window whichever cycle it belongs to.
    status_7d = unified.get("status_7d")
    retry_after = (b.get("last_ratelimit") or {}).get("retry-after")
    lim = b.get("limiter") or {}
    live, hard = lim.get("max_concurrent"), lim.get("hard_max")
    shrunk = live is not None and hard is not None and live < hard
    over_pacing = any(u is not None and u >= _PACING_UTIL for u in (util_5h, util_7d))
    if status_5h == "rejected" or status_7d == "rejected" or retry_after:
        return "throttled", util_5h, retry_after
    if shrunk or over_pacing or b.get("queued", 0) > 0:
        return "pacing", util_5h, retry_after
    return None, util_5h, retry_after


def _window_stale(unified: dict | None, rkey: str, now: float) -> bool:
    """True when a unified window's last reading predates its own reset epoch.

    A stale reading is effectively 0% — the window rolled over since the header
    was captured, so surfacing the frozen utilisation would misreport a cleared
    window as still-loaded (the account panel already treats this as "0% · reset").
    """
    reset = (unified or {}).get(rkey)
    return reset is not None and now >= reset


def _live_unified(unified: dict | None, now: float) -> dict:
    """Use the same reset boundary for both status and utilization as admission."""
    return _proxy._unified_live_view(unified or {}, now)


def _fleet_verdict(n: int, throttled: int, pacing: int) -> tuple[str, str, str]:
    """Worst-wins ``(level, verdict, detail-prefix)`` for ``n`` bearers."""
    plural = "s" if n != 1 else ""
    if throttled:
        return "throttled", "THROTTLED", f"{throttled} of {n} bearer{plural} throttled"
    if pacing:
        return "pacing", "PACING", f"{pacing} of {n} bearer{plural} pacing"
    return "healthy", "HEALTHY", f"all {n} bearer{plural} clear"


def _fmt_since(seconds: float) -> str:
    """Compact duration for the status strip: ``12m``, ``2h 05m``, ``just now``."""
    if seconds < 60:
        return "just now"
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes}m"
    return f"{minutes // 60}h {minutes % 60:02d}m"


def _credential_refusal(cred: object) -> str | None:
    """Refusal reason when a credential verdict PROVES refusal, else ``None``.

    Credential shape (as collected per bearer): ``{"ok": false, "status": 403,
    "reason": "refused", "detail": "..."}``. Only an explicit ``ok is False``
    counts; a missing or unknown credential proves nothing and must never be
    upgraded into a refusal — or into a cancellation/disabled claim.
    """
    if not isinstance(cred, dict) or cred.get("ok") is not False:
        return None
    return str(cred.get("reason") or cred.get("detail") or "refused")


def _capability_splits(
    bearers: list[dict],
    credential_verdicts: dict[str, dict | None] | None,
    admission: Mapping[str, object] | None,
) -> tuple[list[str], list[str]]:
    """Split bearers into ``(refused, unevidenced)`` capability buckets.

    ``refused``: explicit refusal evidence — a collected credential verdict
    with ``ok: false`` (from the caller-supplied ``credential_verdicts`` map,
    or ``b["credential"]`` on the bearer itself) or a supplied authoritative
    ``admission`` of ``False``. ``unevidenced``: no POSITIVE evidence — a
    credential that is missing, empty (``{}``), ``ok: None``, non-boolean or
    otherwise malformed proves nothing, and neither does a missing/unknown
    admission; capacity for those lanes stays unknown, never HEALTHY.
    ``admission`` is trusted only when the caller already holds it; nothing
    here fetches, fabricates or infers policy outcomes.
    """
    refused: list[str] = []
    unevidenced: list[str] = []
    for b in bearers:
        bid = str(b.get("bearer_id") or "?")
        cred = None
        if credential_verdicts is not None and bid in credential_verdicts:
            cred = credential_verdicts[bid]
        else:
            cred = b.get("credential")
        admitted = admission.get(bid) if admission is not None else None
        # An explicit False refusal keeps priority over every other reading.
        if _credential_refusal(cred) is not None or admitted is False:
            refused.append(bid)
        # Only an EXPLICIT True is capacity evidence. An empty dict, an
        # ok:None verdict, a truthy non-boolean, or a missing admission all
        # leave the lane unevidenced — manufacturing HEALTHY out of those was
        # exactly the failure mode under correction.
        elif (isinstance(cred, dict) and cred.get("ok") is True) or admitted is True:
            continue
        else:
            unevidenced.append(bid)
    return refused, unevidenced


def _local_admission_map(bearers: list[dict], now: float) -> dict[str, bool]:
    """The EXISTING local admission predicate, per visible bearer (305).

    Exactly the three factors ``admission()`` composes — nothing new is
    invented here: positive local admission keeps its existing local meaning,
    a real refusal still wins, and this map performs no network I/O (the
    render path never scans providers).
    """
    return {
        b["bearer_id"]: (
            _proxy._bearer_usable(b, now)
            and not _proxy._bearer_credential_dead(b["bearer_id"])
            and _proxy._meter_binding_allows(b["bearer_id"], now)
        )
        for b in bearers
    }


def _idle_status(now: float) -> dict[str, object]:
    """The no-bearers verdict: IDLE with the reason a client has not arrived."""
    return {
        "level": "idle",
        "verdict": "IDLE",
        "detail": "no bearers yet — point a client at this proxy to start.",
        "since": _fmt_since(_history.level_since("idle", now)),
    }


def _bucket_bearers(
    bearers: list[dict], now: float
) -> tuple[list[str], list[str], tuple[float, str, str, object, str] | None]:
    """Bucket bearers by pacing state and pick the binding candidate.

    Returns ``(throttled, pacing, binding)`` where ``binding`` is the strongest
    measured claim — ``(util, label, bearer_id, retry_after, evidence)``.

    Review B2: a binding claim is a measured statement — the same evidence the
    strip already trusts (throttled/pacing: upstream rejection, Retry-After,
    AIMD shrink, warn-line utilization or queued work). The highest
    utilization NUMBER alone is none of those: labelling a 30%
    allowed_warning meter "blocked" was the exact lie finding 8 banned.
    """
    throttled: list[str] = []
    pacing: list[str] = []
    # (util, label, bearer_id, retry_after, evidence)
    binding: tuple[float, str, str, object, str] | None = None
    for b in bearers:
        live = _live_unified(b.get("unified"), now)
        state, _util_5h, retry_after = _bearer_pacing_state({**b, "unified": live})
        if state == "throttled":
            throttled.append(b["bearer_id"])
        elif state == "pacing":
            pacing.append(b["bearer_id"])
        util = _proxy._binding_utilization(live)
        label = _proxy._binding_window(live)
        if (
            state is not None
            and util is not None
            and label is not None
            and (binding is None or util > binding[0])
        ):
            binding = (util, label, b["bearer_id"], retry_after, state)
    return throttled, pacing, binding


def _refusal_detail(
    bearers: list[dict], refused: list[str], throttled: list[str], pacing: list[str]
) -> tuple[str, str, str]:
    """Finding 1: a refusal (or a supplied disabled admission) is a
    capability failure, not a pacing state — it must never degrade into
    HEALTHY. Worst-wins: crit > throttled > pacing, with the remaining
    limit signals still named so the headline does not hide them."""
    plural = "s" if len(bearers) != 1 else ""
    detail = (
        f"{len(refused)} of {len(bearers)} bearer{plural} refused/disabled"
        " — inference unavailable on those lanes"
    )
    if throttled:
        detail += f"; {len(throttled)} throttled"
    if pacing:
        detail += f"; {len(pacing)} pacing"
    return "crit", "CRIT", detail


def _unknown_capacity_detail(bearers: list[dict], unevidenced: list[str]) -> tuple[str, str, str]:
    """Finding 11: missing credential/admission evidence is not health.

    The proxy cannot verify capacity it never saw — report unknown (idle),
    never "clear", and never invent a cancellation either.
    """
    plural = "s" if len(unevidenced) != 1 else ""
    detail = (
        "capacity unknown — no auth/permission evidence for "
        f"{len(unevidenced)} of {len(bearers)} bearer{plural}"
    )
    return "idle", "UNKNOWN", detail


def _binding_block(binding: tuple[float, str, str, object, str]) -> dict[str, object]:
    """The binding strip's data object for a measured binding candidate.

    The binding block below the strip renders the same fact with a name, a
    countdown and a way out. Repeating it here as prose gave the operator two
    renderings of one condition that can drift apart (cross-family review,
    round 2). The object is the single source. A prose fragment cannot be
    ranked, linked to its row, or read first, and "which subscription is
    blocked, until when, and what takes traffic next" is the question this page
    exists to answer mid-incident.
    """
    return {
        "bearer_id": binding[2],
        "window": binding[1],
        "pct": round(binding[0] * 100),
        "retry_after": binding[3],
        # Measured reason this is binding — never a bare utilization rank.
        "evidence": binding[4],
    }


def _compute_status(
    bearers: list[dict],
    queue_mode: str,
    now: float | None = None,
    *,
    credential_verdicts: dict[str, dict | None] | None = None,
    admission: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Derive one LOCAL verdict from the live snapshot (drives the status strip).

    Worst-wins across bearers: ``crit`` (refused/disabled) > ``throttled`` >
    ``pacing`` > ``healthy`` / ``idle`` (unknown). The ``binding`` line names
    the most-constrained bearer so the operator sees the single thing holding
    the fleet back without scanning the table. ``now`` (unix seconds) gates
    stale-window dropping; defaults to the current time.

    Additive keyword-only evidence (existing callers unchanged):
    ``credential_verdicts`` maps bearer id → collected credential state
    (``{"ok": false, ...}``); ``admission`` maps bearer id → an authoritative
    local admission verdict, trusted only when the caller already holds it.
    A refusal or a supplied ``False`` admission can no longer render HEALTHY
    (finding 1); with neither credential nor admission evidence the strip
    reports unknown (``idle``) instead of a cleared claim (finding 11). The
    headline is scoped to this proxy — it is not a fleet-wide or
    native-subscription statement.
    """
    if now is None:
        now = time.time()
    if not bearers:
        return _idle_status(now)

    throttled, pacing, binding = _bucket_bearers(bearers, now)
    refused, unevidenced = _capability_splits(bearers, credential_verdicts, admission)
    level, verdict, detail = _fleet_verdict(len(bearers), len(throttled), len(pacing))
    if refused:
        level, verdict, detail = _refusal_detail(bearers, refused, throttled, pacing)
    elif level == "healthy" and unevidenced:
        level, verdict, detail = _unknown_capacity_detail(bearers, unevidenced)
    bound = _binding_block(binding) if binding is not None else None
    if queue_mode == "off":
        detail += " · queue off (passthrough)"
    # Findings 7/8 (status half): this verdict is a LOCAL proxy observation
    # over local request counters — it says nothing about other machines or
    # native subscription usage.
    detail += " · local proxy view"
    # A verdict with no duration cannot separate a transient from an outage
    # (`docs/DASHBOARD-DESIGN.md` S4.4). The ring knows when the level last
    # changed; asking it once per render is idempotent for an unchanged level.
    return {
        "level": level,
        "verdict": verdict,
        "detail": detail,
        "binding": bound,
        "scope": "local",
        "refused": refused,
        "unevidenced": unevidenced,
        "since": _fmt_since(_history.level_since(level, now)),
    }


# account label -> last-published scoped model, so a Fable→Sonnet flip drops the
# stale per-model series instead of freezing it forever (Codex MEDIUM). Both this
# and the registry are process-local, so they stay in sync across a restart.
_scoped_model_seen: dict[str, str] = {}


def _publish_lane_gauges(lanes_view: dict[str, Any]) -> None:
    """Mirror the lane report into /metrics — including lanes this proxy never routes.

    A missing reading stays UNPUBLISHED rather than set to 0: an unprobed
    ChatGPT account reading as 0% is indistinguishable from a genuinely idle
    one, and that ambiguity is exactly what hid account B's spare capacity on
    03/08/2026.
    """
    age = lanes_view.get("age_s")
    if isinstance(age, (int, float)):
        _metrics.M_LANE_REPORT_AGE.set(float(age))
    for lane in lanes_view.get("lanes") or []:
        for meter in lane.get("meters") or []:
            if meter.get("used_pct") is None:
                continue
            _metrics.M_LANE_USED.labels(lane["id"], lane["family"], meter["label"]).set(
                meter["used_pct"]
            )


def _publish_account_window_gauges(label: str, usage: dict) -> None:
    """Publish one account's 5h/7d utilization and reset gauges."""
    for window, ukey, rkey in (("5h", "util_5h", "reset_5h"), ("7d", "util_7d", "reset_7d")):
        util, reset = usage.get(ukey), usage.get(rkey)
        if util is not None:
            _metrics.M_ACCOUNT_USAGE.labels(label, window).set(util)
        if reset is not None:
            _metrics.M_ACCOUNT_RESET.labels(label, window).set(reset)


def _publish_account_scoped_gauge(label: str, usage: dict) -> None:
    """Spec 2: weekly per-model (scoped) meter — labeled by the model it
    currently tracks so a Fable→Sonnet flip is visible per account."""
    scoped = usage.get("scoped")
    if not (isinstance(scoped, dict) and scoped.get("util") is not None and scoped.get("model")):
        return
    model = str(scoped["model"])
    prev = _scoped_model_seen.get(label)
    if prev is not None and prev != model:
        # Model flipped — drop the stale series (prev was published, so
        # the labelset exists; safe to remove without a guard).
        _metrics.M_ACCOUNT_SCOPED.remove(label, prev)
    _scoped_model_seen[label] = model
    _metrics.M_ACCOUNT_SCOPED.labels(label, model).set(scoped["util"])


def _publish_identity_gauges(identity: dict[str, Any]) -> None:
    """Publish the distinct-account verdict plus the FR-005 collision counters."""
    suspected = identity.get("suspected") or {}
    if identity["collapsed"]:
        _metrics.M_ACCOUNTS_DISTINCT.set(0)
    elif suspected:
        # Shared email pending live-token verification — unknown, not "distinct".
        _metrics.M_ACCOUNTS_DISTINCT.set(-1)
    elif int(identity["known"]) >= 2:
        _metrics.M_ACCOUNTS_DISTINCT.set(1)
    else:
        _metrics.M_ACCOUNTS_DISTINCT.set(-1)
    # FR-005: partial collisions (some-but-not-all stores share an account) that
    # the binary distinct gauge above reads as "distinct". duplicates from the
    # richer identity verdict → count of stores tied to a VERIFIED non-unique
    # account; suspected → stores pending live-probe verification.
    duplicates = identity.get("duplicates") or {}
    _metrics.M_ACCOUNT_COLLISIONS.set(sum(len(labels) for labels in duplicates.values()))
    _metrics.M_ACCOUNT_SUSPECTED.set(sum(len(labels) for labels in suspected.values()))


def _publish_account_gauges(
    endpoint: dict[str, dict[str, object]], identity: dict[str, Any]
) -> None:
    """Mirror endpoint truth into /metrics so Grafana sees what /ui sees.

    Per-account meters go through ``_publish_account_window_gauges`` and
    ``_publish_account_scoped_gauge``; the account-identity verdicts through
    ``_publish_identity_gauges``.
    """
    for label, path in _accounts.parse_spec(_config.ACCOUNT_CRED_PATHS):
        usage = (endpoint.get(path) or {}).get("usage")
        if not isinstance(usage, dict):
            continue
        _publish_account_window_gauges(label, usage)
        _publish_account_scoped_gauge(label, usage)
    _publish_identity_gauges(identity)


_PROVIDER_ICONS = {
    "anthropic": "✳️",
    "central": "🔀",
    "codex": "🌀",
    "openai": "🌀",
    "zai": "✨",
    "z.ai": "✨",
    "deepseek": "🐋",
    "copilot": "🐙",
    "groq": "🚀",
    "deepinfra": "🌙",
    "kimi": "🌙",
}
_STATUS_ICONS = {
    "ok": "✅",
    "healthy": "✅",
    "stale": "⚠️",
    "unknown": "❓",
    "exhausted": "⛔",
    "rejected": "⛔",
    "refused": "🚫",
    "error": "🚫",
    "locked": "⏸️",
    "unseen": "👀",
}
_METER_ICONS = {"5h": "⏱️", "7d": "📅"}


def _provider_icon(name: str) -> str:
    return _PROVIDER_ICONS.get(name.lower(), "🤖")


# Documented provider endpoints whose host collapses to a friendly root label.
# ONLY these collapse. Anything else — a custom hostname, an internal name, a
# bare IP — keeps its FULL identity: truncating ``sibling-lab.internal`` to
# ``sibling`` or ``192.168.7.20`` to ``192`` made distinct lanes render the
# same label and hid which lane was which (finding 3).
_PROVIDER_HOST_LABELS = {
    "api.anthropic.com": "anthropic",
    "api.openai.com": "openai",
    "api.moonshot.ai": "moonshot",
    "api.z.ai": "z.ai",
}


def _provider_label(upstream: str) -> str:
    """Friendly provider name from an upstream URL.

    Only the documented provider hosts above collapse (``api.anthropic.com``
    → ``anthropic``); a custom host or IP endpoint — IPv4 or bracketed IPv6 —
    keeps its FULL address/name, never a truncated fragment. Defensive: a
    malformed URL (an unclosed or non-IPv6 bracket raises ValueError out of
    urlparse; a hostless or empty string) falls back to the raw string so the
    row still renders — never raises into the render path.
    """
    try:
        host = urlparse(upstream).hostname
    except ValueError:  # e.g. "http://[::1" — invalid bracketed host
        host = None
    if not host:
        host = upstream.strip()
    if not host:
        return "upstream"
    known = _PROVIDER_HOST_LABELS.get(host.lower())
    if known is not None:
        return known
    with contextlib.suppress(ValueError):
        return str(ipaddress.ip_address(host))
    return host


def _sibling_provider_row(f: dict) -> dict:
    """One provider row for a configured sibling proxy's health probe."""
    ok = f.get("ok") is True
    # A sibling can be reachable, resolve DNS, and still be unable to serve
    # one request because its own key is dead — the Kimi lane rendered
    # "HEALTHY egress ok" for weeks that way (04/08/2026). Auth is the
    # verdict that decides whether traffic can land, so it wins.
    auth_dead = f.get("upstream_auth_ok") is False
    # Finding 2: keep the probe in DNS/reachability terms. Only an actual
    # bool is preserved; a truthy STRING ("up", "1", "yes") is not a probe
    # result and must stay unknown (None) — bool("up") manufactured a True
    # claim out of an unverifiable value.
    sibling_dns = f.get("upstream_egress_ok")
    sibling_dns = sibling_dns if isinstance(sibling_dns, bool) else None
    sibling_name = str(f.get("name") or "?")
    # A sibling probe is BINARY reachability, not the primary's 4-state
    # pacing. Map a failed probe to the neutral "idle" (grey dot) so a dead
    # lane is never pixel-identical to a rate-limited-but-serving primary
    # ("throttled", red dot).
    level = "idle"
    if ok and (auth_dead or sibling_dns is False):
        level = "crit"
    elif ok and sibling_dns is True and f.get("upstream_auth_ok") is True:
        level = "healthy"
    return {
        "name": sibling_name,
        "icon": _provider_icon(sibling_name),
        "kind": "sibling",
        "upstream": str(f.get("upstream") or ""),
        "ok": ok,
        "dns_ok": sibling_dns,
        "dns_note": "sibling probe — reachability, not auth/inference",
        "egress_ok": sibling_dns,  # compat alias; DNS/reachability semantics
        "inflight": _fleet.observed_count(f.get("inflight")),
        "queued": _fleet.observed_count(f.get("queued")),
        "served": _fleet.observed_count(f.get("served")),
        "max_concurrent": _fleet.observed_count(f.get("max_concurrent")),
        "level": level,
        "auth_dead": auth_dead,
        "err": str(f.get("err") or "")
        or (str(f.get("upstream_auth_error") or "") if auth_dead else ""),
    }


def _build_providers(
    *,
    upstream: str,
    central_url: str,
    central_status: str,
    level: str,
    inflight: int,
    queued: int,
    served: int,
    max_concurrent: int,
    fleet: list[dict],
    upstream_dns_ok: bool | None = None,
) -> list[dict]:
    """Unified provider rows: the primary upstream (always) + fleet siblings.

    "Integrate all providers by default" — the primary lane always renders as a
    provider row, synthesized from live proxy state, so the dashboard shows the
    routing destination with no env gate. Each configured sibling proxy
    (``THROTTLE_FLEET_HEALTH``) appends as another row, so every provider the
    proxy can reach lives in ONE table instead of a separate optional card strip.

    ``upstream_dns_ok`` is the ONLY admitted DNS source for the primary row: an
    explicitly supplied boolean from an actual observation. A central HTTP
    status is tier availability, not DNS evidence, and this UI process runs no
    resolver — so without the explicit boolean the primary's DNS verdict is
    None (unknown), in central AND direct mode.
    """
    is_central = central_url != "(direct)"
    primary_name = "central" if is_central else _provider_label(upstream)
    # Finding 2 (corrected): central_status answers "is the central tier's HTTP
    # endpoint up" — that is availability, NOT DNS resolution, NOT TCP
    # reachability of the upstream, NOT auth/inference. Only an explicitly
    # supplied real boolean counts as DNS evidence; truthy strings and other
    # non-bools stay None, never coerced into a claim.
    primary_dns: bool | None = upstream_dns_ok if isinstance(upstream_dns_ok, bool) else None
    dns_note = (
        "central tier HTTP status is availability, not DNS — DNS unverified"
        if is_central
        else "no probe in direct mode — DNS/auth/inference unverified"
    )
    providers: list[dict] = [
        {
            "name": primary_name,
            "icon": _provider_icon(primary_name),
            "kind": "primary",
            "upstream": central_url if is_central else upstream,
            # The proxy itself is up (it is rendering this page) — that is
            # availability, NOT DNS/egress evidence. Transport availability
            # stays distinct from DNS: dns/egress carry the explicit value or
            # None (unknown), never a hardcoded True and never a reading
            # synthesized from a status string or a sibling health endpoint.
            "ok": True,
            "dns_ok": primary_dns,
            "dns_note": dns_note,
            "egress_ok": primary_dns,  # compat alias for the template; same DNS signal
            "inflight": inflight,
            "queued": queued,
            "served": served,
            "max_concurrent": max_concurrent,
            "level": level,
            "err": "",
        }
    ]
    for f in fleet:
        providers.append(_sibling_provider_row(f))
    return providers


def _window_meter(label: str, window: dict | None) -> dict:
    """One unified window as a meter row; "no reading" (never 0 %) when unobserved."""
    if not window:
        return {"label": label, "pct": None, "reset_in": "", "note": "no reading"}
    if window.get("stale"):
        # The reading predates its own reset: no measurement exists. The 0 is a
        # projection, so it lives in ``projected_pct`` and ``pct`` stays None —
        # every consumer that ranks or gates on ``pct`` then treats it as unknown.
        return {
            "label": label,
            "pct": None,
            "projected": True,
            "projected_pct": 0.0,
            "reset_in": "",
            "note": "reset · projected 0%, not measured",
        }
    meter = {
        "label": label,
        "pct": window.get("pct"),
        "reset_in": window.get("reset_in") or "",
        "rejected": bool(window.get("rejected")),
        "resets_at": window.get("reset"),
    }
    if window.get("reset"):
        # Server-local wall clock, DD/MM HH:mm.
        meter["reset_at"] = datetime.fromtimestamp(window["reset"]).strftime("%d/%m %H:%M")
    return meter


def _account_status(account: dict) -> tuple[str, str]:
    """Worst-first verdict for an Anthropic account row: (status, detail)."""
    token = account.get("token") or {}
    # Detail accumulates: a rejected window and a usage lock are both true at
    # once, and dropping the lock hid WHEN the account comes back.
    notes = []
    if account.get("locked_in"):
        # Naming what it is NOT matters: a usage lock is a capacity cooldown,
        # not an authentication failure, and the two were confused before.
        notes.append(
            f"usage locked (capacity cooldown, not authentication) · resets {account['locked_in']}"
        )
    if account.get("endpoint_err"):
        notes.append(str(account["endpoint_err"]))
    detail = " · ".join(notes)
    credential = account.get("credential")
    if isinstance(credential, dict) and credential.get("ok") is False:
        reason = str(credential.get("detail") or credential.get("reason") or "refused upstream")
        return "refused", " · ".join([reason, *notes])
    if account.get("error"):
        return "error", " · ".join([str(account["error"]), *notes])
    if account.get("reading_stale"):
        return "stale", " · ".join(["quota observation aged; current capacity unverified", *notes])
    for window, name in ((account.get("win5"), "5h"), (account.get("win7"), "7d")):
        if window and window.get("rejected"):
            return "rejected", " · ".join([f"{name} window rejected", *notes])
    if account.get("locked_in"):
        return "locked", detail
    if token.get("state") == "expired":
        return "token expired", " · ".join(filter(None, [str(token.get("detail") or ""), detail]))
    if not account.get("seen"):
        return "unseen", " · ".join(
            filter(None, ["no request served with this account's current token yet", detail])
        )
    return "ok", detail


def _lane_pace_eta(lane: dict[str, Any], now: float) -> tuple[float | None, str | None]:
    """Burn pace + projected exhaustion for a report lane's binding meter.

    The Anthropic rows have carried these two columns since the account panel
    existed; the report lanes rendered them as em-dashes, so the table answered
    "how full is it" for a Codex subscription but never "will it last the
    week". `codex-usage` prints the same figure at the shell, so the gap was
    only that nothing carried it into the view: the meters already publish
    utilisation, reset instant, and window length.

    Measured worth: ChatGPT B went 0%→100% in a single day on 07/08 at pace
    1.67×. A blank column cannot say that; `1.67× · in 14h` can.

    Paced on the binding (fullest) meter, matching the status rules, and only
    when that meter carries a real reading — a balance has no window, so a
    pay-go lane keeps its em-dash rather than gaining an invented one.
    """
    for meter in lane.get("meters") or []:
        used_pct, resets_at = meter.get("used_pct"), meter.get("resets_at")
        window_mins = meter.get("window_mins")
        if used_pct is None or resets_at is None or not window_mins:
            continue
        return _accounts._pace_eta(
            used_pct / 100.0, int(resets_at), now, window_s=float(window_mins) * 60.0
        )
    return None, None


def _anthropic_meters(account: dict) -> list[dict]:
    """Window meters plus the pay-go credits row for one Anthropic account."""
    meters = [
        _window_meter("5h", account.get("win5")),
        _window_meter("7d", account.get("win7")),
        _window_meter("7d Fable", account.get("fable")),
        *(
            _window_meter(label, account[key])
            for label, key in (("7d sonnet", "sonnet"), ("7d opus", "opus"))
            if account.get(key)
        ),
    ]
    extra = account.get("extra") or {}
    if extra.get("used") is not None:
        meters.append(
            {
                "label": "credits",
                "pct": None,
                "reset_in": "",
                "note": f"{extra['used']:.2f} {extra.get('currency') or ''}".strip(),
            }
        )
    return meters


def _anthropic_subscription_row(account: dict) -> dict:
    """One Subscriptions row from a live Anthropic account observation."""
    status, detail = _account_status(account)
    # Whether this account may be NAMED as "what takes traffic next".
    # `_account_status` folds an endpoint failure into the row's detail as
    # a note while leaving the verdict at `ok`, so an account whose own
    # usage call came back "credential rejected (401)" still ranked as the
    # freest lane and got recommended — a routing suggestion built on a
    # meter we could not read (cross-family review, 18/09/2026). Every
    # signal that the reading is untrustworthy has to veto the
    # recommendation, and the absence of a signal is not a signal: the
    # default is False.
    credential = account.get("credential")
    routing_eligible = (
        status == "ok"
        and not account.get("endpoint_err")
        and not account.get("error")
        and not account.get("locked_in")
        and not (isinstance(credential, dict) and credential.get("ok") is False)
    )
    return {
        "id": account.get("label") or "?",
        "provider": "Anthropic",
        "icon": "✳️",
        # One identity scheme across every table. The file-label is a
        # letter (A/B/C) that collides across families — anthropic A is
        # pedrobalbino@proton.me while codex:a is phsb5321@gmail.com —
        # so the EMAIL is the identity and the letter is the tag.
        "identity": account.get("email") or account.get("label") or "?",
        "sub": account.get("email") or "",
        # Carried so the status strip can point at THIS row as the
        # binding constraint instead of naming a bare hash.
        "bearer_id": account.get("bearer_id") or "",
        "family": "anthropic",
        "plan": "",
        "src": account.get("src") or "",
        "sample_age_s": account.get("sample_age_s"),
        "sample_observed_at": account.get("sample_observed_at"),
        "sample_interval_s": None,
        "meters": _anthropic_meters(account),
        "pace": account.get("pace"),
        "pace_warn": bool(account.get("pace_warn")),
        "eta": account.get("eta") or "",
        # Recent-slope runway replaces the cycle-average ETA for this row: on
        # 11/11/2026 the average said "no exhaustion" while the meter rose 0.35/h.
        "runway": _runway.runway(
            _proxy._WEEK_SAMPLES.samples(account.get("bearer_id") or ""),
            time.time(),
            stale=bool(account.get("reading_stale")),
        ),
        "status": status,
        "status_icon": _STATUS_ICONS.get(status, "❔"),
        "detail": detail,
        "billing": None,
        "routing_eligible": routing_eligible,
    }


def _lane_meters(lane: dict[str, Any]) -> list[dict]:
    """Meter rows for one out-of-process lane report entry.

    ``remaining`` / ``allowance`` / ``balance_total`` ride through so the board
    can show used/remaining/reset per seat (spec 285 FR-3): the normalizer
    already reports them, and a meter that only renders its used % answers
    "how full" but never "how much is left".
    """
    return [
        {
            "label": m.get("label") or "?",
            "icon": _METER_ICONS.get(str(m.get("label") or "").lower(), "📊"),
            "pct": m.get("used_pct"),
            "reset_in": m.get("reset_in") or "",
            # A meter may carry its own note (a pay-go lane's remaining
            # balance); `unlimited` is just the oldest one.
            "note": m.get("note") or ("unlimited" if m.get("unlimited") else ""),
            "exhausted_ok": bool(m.get("exhausted_ok")),
            "window_mins": m.get("window_mins"),
            "resets_at": m.get("resets_at"),
            "unlimited": bool(m.get("unlimited")),
            "remaining": m.get("remaining"),
            "allowance": m.get("allowance"),
            "balance_total": m.get("balance_total"),
            "entitlement": m.get("entitlement"),
        }
        for m in lane.get("meters") or []
    ]


def _post_reset_reason(lane: dict[str, Any], now: float) -> str:
    """Display-only post-reset note (THRVIZ-014 option a); routing is untouched.

    A meter whose own reset has passed with no observation after it no longer
    proves its reading. This note says so beside the row; the row's status and
    meter still show the pre-reset reading, exactly as main computes them. Read
    only: the lane row is the shared lanes.view snapshot that routing also reads.
    Same rule as option b's awaiting-refresh: an unknown observation clock counts
    as pre-reset, and a still-open full meter proves exhaustion anyway, so it adds
    no note. Empty when nothing applies.
    """
    if lane.get("status") not in ("ok", "exhausted"):
        return ""
    age = lane.get("sample_age_s")
    observed = now - age if isinstance(age, int | float) else None
    meters = [m for m in lane.get("meters") or [] if isinstance(m, dict)]
    pending = [
        m
        for m in meters
        if isinstance(m.get("resets_at"), int | float)
        and m["resets_at"] <= now
        and (observed is None or observed < m["resets_at"])
    ]
    if not pending:
        return ""
    proven = any(
        m not in pending and not m.get("unlimited") and (m.get("used_pct") or 0.0) >= 100.0
        for m in meters
    )
    if proven:
        return ""
    # Each pending meter keeps its own reset time (N02 v16 F1), earliest first.
    resets = ", ".join(
        f"{m.get('label') or '?'} reset "
        + datetime.fromtimestamp(m["resets_at"], UTC).strftime("%d/%m/%Y %H:%M UTC")
        for m in sorted(pending, key=lambda m: m["resets_at"])
    )
    return f"{resets}; usage unknown until a post-reset sample"


def _lane_subscription_row(lane: dict[str, Any], now: float) -> dict:
    """One Subscriptions row from a lane report entry (burn pace included)."""
    pace, eta = _lane_pace_eta(lane, now)
    source = "Local meter report"
    if lane.get("id") == "mimo:desktop-subscription":
        source = "Desktop weekly report"
    elif lane.get("kind") == "mimo":
        source = "MiMo plan report"
    return {
        "id": lane.get("id") or "?",
        "identity": lane.get("identity") or lane.get("provider") or lane.get("id") or "?",
        "provider": lane.get("provider") or lane.get("kind") or "provider",
        "icon": lane.get("icon") or "🤖",
        "sub": "",
        "family": lane.get("family") or "",
        "plan": lane.get("plan") or "",
        "src": source,
        "sample_age_s": lane.get("sample_age_s"),
        "sample_observed_at": lane.get("sample_observed_at"),
        "sample_interval_s": lane.get("sample_interval_s"),
        "meters": _lane_meters(lane),
        "pace": pace,
        "pace_warn": pace is not None and pace >= _accounts.PACE_WARN,
        "eta": eta or "",
        "status": lane.get("status") or "unknown",
        "status_icon": _STATUS_ICONS.get(lane.get("status") or "unknown", "❔"),
        "detail": lane.get("reason") or "",
        "post_reset": _post_reset_reason(lane, now),
        "billing": lane.get("billing"),
    }


def _build_subscriptions(
    accounts: list[dict], lanes_view: dict[str, Any], now: float
) -> list[dict]:
    """One row per subscription, whatever measures it.

    The Accounts and Subscriptions tables answered the SAME question — how much
    budget is left on each subscription — and were split only by where the
    number came from: Anthropic through this proxy's own bearers, everything
    else through the out-of-process lane report. That split also forced a
    content-free `anthropic:proxy · delegated · "live at the throttle proxy"`
    row whose only job was to point at the other table (Pedro, 04/08/2026:
    "the accounts and subscriptions sections are redundant").

    Row shapes live in ``_anthropic_subscription_row`` / ``_lane_subscription_row``;
    grouping is ``_sort_subscription_rows``' job.
    """
    rows: list[dict] = []
    for account in accounts:
        rows.append(_anthropic_subscription_row(account))
    for lane in lanes_view.get("lanes") or []:
        # Anthropic is measured above, per account, from live bearer state. The
        # report's placeholder row for it carries no meter by construction.
        if lane.get("kind") == "anthropic" and "feed" not in lane:
            continue
        row = _lane_subscription_row(lane, now)
        if "feed" in lane:
            row["feed"] = lane["feed"]
        rows.append(row)

    # Pace answers "will this last the window". Once the window has already
    # refused, it did not, and the columns become noise: account B rendered
    # `1.08× · exhausts in <1m` next to a REJECTED badge, which reads like a
    # prediction about a thing that has already happened. The reopen time is
    # the live fact for those rows, and the binding strip already carries it.
    for row in rows:
        if row.get("status") in _CLOSED_STATUSES:
            row["pace"], row["pace_warn"], row["eta"] = None, False, ""
            row["runway"] = None

    _sort_subscription_rows(rows)
    return rows


def _row_binding_pct(row: dict) -> float:
    """The fullest meter reading on a row, or -1.0 when nothing was measured."""
    readings = [m["pct"] for m in row["meters"] if m.get("pct") is not None]
    return max(readings) if readings else -1.0


def _sort_subscription_rows(rows: list[dict]) -> None:
    """Grouped by family, fullest first WITHIN each group.

    A single global fullest-first sort interleaved the providers (`B · copilot ·
    A · codex:b · C · codex:a`), so the eye could not scan "how is Anthropic
    doing" without reading every row. Which family is most pressed still leads,
    because a group sorts by its own fullest member.
    """
    worst_in_family: dict[str, float] = {}
    for row in rows:
        family = row.get("family") or ""
        worst_in_family[family] = max(worst_in_family.get(family, -1.0), _row_binding_pct(row))
    rows.sort(
        key=lambda r: (
            r.get("family") != "anthropic",  # Claude is the lane with a limit: first
            -worst_in_family.get(r.get("family") or "", -1.0),
            r.get("family") or "",
            -_row_binding_pct(r),
            r.get("id") or "",
        )
    )


# Statuses where the subscription is already refusing, so a burn projection is
# a prediction about the past. `locked` is deliberately absent: a usage cooldown
# is temporary and the window itself still has budget.
_CLOSED_STATUSES = frozenset({"rejected", "exhausted", "refused", "error"})


def _live_ratelimit(bstate: _BearerView, now: float) -> dict | None:
    """Age the raw delay once for the strip, bearer and account views, not the receipt."""
    meta = bstate.get("last_ratelimit")
    observed = bstate.get("retry_after_observed_at")
    if not meta or "retry-after" not in meta or observed is None:
        return meta
    live = meta.copy()
    # Resolve either delta-seconds or an HTTP date at receipt time, then age once.
    remaining = (_header_delay(meta, observed) or 0) - max(0.0, now - observed)
    if remaining > 0:
        live["retry-after"] = str(math.ceil(remaining))
    else:
        del live["retry-after"]
    return live


def _retry_after_text(last_ratelimit: dict | None) -> str:
    """Humanize the honoured Retry-After; empty when there is none to show."""
    raw = (last_ratelimit or {}).get("retry-after")
    if raw is None or raw == "":
        return ""
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        return str(raw)
    return _accounts._fmt_duration(seconds) if seconds > 0 else "0s"


def _attach_binding(status: dict, subscriptions: list[dict]) -> None:
    """Turn the binding bearer hash into a named row plus a way out.

    "binding: 7d window 100% on b144f62f" tells the operator a hash. What they
    need mid-incident is which paid subscription is blocked, when its window
    reopens, and which subscription should take traffic meanwhile — so the
    binding row is resolved against the subscription table, and the freest
    serving sibling is named next to it.
    """
    bound = status.get("binding")
    if not isinstance(bound, dict):
        return
    _mark_binding_row(bound, subscriptions)
    _name_next_usable(bound, subscriptions)


def _mark_binding_row(bound: dict, subscriptions: list[dict]) -> None:
    """Point the binding block at its subscription row and that row's meter."""
    for row in subscriptions:
        if row.get("bearer_id") and row["bearer_id"] == bound["bearer_id"]:
            row["is_binding"] = True
            bound["closed"] = row.get("closed")
            bound["parked"] = row.get("parked")
            bound["subscription"] = row["id"]
            bound["sub"] = row.get("sub") or ""
            for meter in row.get("meters") or []:
                if meter.get("label") == bound["window"]:
                    bound["resets_in"] = meter.get("reset_in") or ""
            break


def _measured_headroom(row: dict) -> float | None:
    """The row's fullest meter reading, or None when it has no reading at all."""
    readings = [m["pct"] for m in row.get("meters") or [] if m.get("pct") is not None]
    return max(readings) if readings else None


def _name_next_usable(bound: dict, subscriptions: list[dict]) -> None:
    """Name the freest serving sibling — or say honestly that none is known.

    Next usable: an Anthropic sibling with MEASURED headroom AND trustworthy
    evidence for the reading. Two independent gates, because they fail
    differently:
      * `routing_eligible` — the account may be recommended at all. An
        endpoint error, a locked usage window or a refused credential means
        the meter beside it cannot be trusted, even though its percentage
        looks like every other percentage (cross-family review, 18/09/2026:
        a `credential rejected (401)` account was offered as the way out on
        the strength of a 12% number).
      * a real meter reading — an "unseen" account has no evidence of
        usability, and ranking missing meters as 0% manufactured a routing
        recommendation out of no data (review B2 / finding 8: "takes traffic
        next" must be earned).
    """
    siblings = [
        row
        for row in subscriptions
        if row.get("family") == "anthropic" and not row.get("is_binding")
    ]
    candidates = [
        row for row in siblings if row.get("routing_eligible") and row.get("status") == "ok"
    ]
    measured = [(row, pct) for row in candidates if (pct := _measured_headroom(row)) is not None]
    measured.sort(key=lambda item: item[1])
    if measured:
        bound["next_usable"] = measured[0][0]["id"]
        bound["next_usable_pct"] = round(measured[0][1])
    elif siblings and not all(row.get("status") in _CLOSED_STATUSES for row in siblings):
        # A sibling EXISTS that is not itself closed, but no reading of it
        # could be trusted. "Nothing — every sibling is blocked too" is a
        # different claim from "I cannot tell", and the template used to make
        # the stronger one for both (review finding 1). Reserved for the case
        # where every sibling really is in a closed state.
        bound["next_usable_unknown"] = True


def _cached_fleet(now: float) -> list[dict]:
    """Snapshot only; a cold/stale sibling is unknown, never local telemetry."""
    rows = []
    for name, url in _fleet.parse_spec(_config.FLEET_HEALTH_URLS):
        fetched, cached = _fleet._cache.get(url, (0.0, {}))
        fresh = 0 <= now - fetched <= 3 * _fleet.TTL_S
        row = {"name": name, "url": url, **cached, "age_s": max(0, now - fetched)}
        if not cached or not fresh:
            row.update(
                ok=False, err="sibling sample stale" if cached else "awaiting sibling sample"
            )
        rows.append(row)
    return rows


def _cached_copilot(now: float) -> list[dict]:
    rows: list[dict] = []
    if not _config.COPILOT_TOKEN:
        return rows
    for org in _copilot.parse_orgs(_config.COPILOT_ORGS):
        cached = _copilot._cache_hit(org, now)
        rows.append({"org": org, **(cached or {"ok": False, "err": "awaiting billing sample"})})
    return rows


def _display_config(source: str | None) -> dict:
    ui_cfg = _fleet_ui_config.load()
    if source is None:
        return ui_cfg
    # Per-tab display choice only; never publish shared settings or route inference.
    ui_cfg = {**ui_cfg, "defaults": {**ui_cfg.get("defaults", {}), "workload": source}}
    if source == "local":
        ui_cfg["defaults"].pop("workload", None)
        ui_cfg["defaults"]["show_primary"] = True
    return ui_cfg


def _account_pool_view(now: float) -> dict | None:
    from .. import account_pool

    snapshot = _accounts.routing_snapshot(now)
    if not snapshot:
        return None
    members = {
        str(acct["label"]): str(acct["bearer_id"]) for acct in snapshot if acct.get("bearer_id")
    }
    eligible = {
        str(acct["bearer_id"])
        for acct in _proxy._round_robin_candidates(
            snapshot, model="", max_tokens=None, now=now, allow_retry_probe=True
        )
    }
    rows = account_pool.BALANCER.rows(members)
    for row in rows:
        bid = row["bearer"]
        remaining = _proxy._bearer_retry_after_remaining(bid)
        row["eligible"] = bid in eligible
        windows = _proxy._unified_live_view(_proxy._statusline_unified(bid), now)
        for window in ("5h", "7d"):
            util = windows.get(f"util_{window}")
            row[f"quota_{window}"] = round(100 * util) if isinstance(util, (int, float)) else None
        row["reason"] = (
            "credential refused"
            if _proxy._bearer_credential_dead(bid)
            else "quota hold until "
            + datetime.fromtimestamp(now + remaining).strftime("%d/%m %H:%M")
            if remaining > 0
            else "eligible"
            if bid in eligible
            else "unavailable / awaiting recovery"
        )
    return {
        "mode": _config.ACCOUNT_ROUTING_MODE,
        "since": datetime.fromtimestamp(account_pool.BALANCER.started_at).strftime(
            "%d/%m/%Y %H:%M"
        ),
        "eligible": sum(row["eligible"] for row in rows),
        "rows": rows,
    }


def _overview_report(
    raw: dict, *, now: float, accounts: list[dict], bearers: list[dict]
) -> list[dict]:
    """Supply only the local gateway evidence already available to this render."""
    admission = health = None
    if "laneFeed" not in raw and accounts:
        # v1 defines ONE gateway sample. Never fan it out to individual accounts
        # or substitute another account when the first observation is unusable.
        first = accounts[0]
        bid = first.get("bearer_id")
        bearer = next((b for b in bearers if b["bearer_id"] == bid), None)
        if (
            bearer
            and first.get("proxy_identity") == "unique"
            and _account_status(first)[0] == "ok"
            and not first.get("endpoint_err")
            and _proxy.state["upstream_egress_ok"] is True
            and not _window_stale(bearer.get("unified"), "reset_7d", now)
        ):
            snapshot = [{"bearer_id": bid, "label": "Claude"}]
            states = _proxy._weekly_pacing_states(snapshot, now)
            _proxy._stamp_observation(states, snapshot, now)
            unified = bearer.get("unified") or {}
            for field in ("util_5h", "reset_5h"):
                states[0][field] = unified.get(field)
            admission = {"weekly_pacing": {"accounts": states, "mode": _config.WEEKLY_PACING_MODE}}
            health = {"upstream_egress_ok": _proxy.state["upstream_egress_ok"]}
    return _lanes.overview_rows(
        raw, now, _overview.LANE_SAMPLES, admission=admission, health=health
    )


async def _collect_view(
    *, project: bool = True, source: str | None = None, overview_at: float | None = None
) -> dict[str, object]:
    """Snapshot the proxy's globals into a JSON-safe view for the template.

    ``project=False`` returns the UNFILTERED view, before
    ``presentation.apply_display`` hides configured families/rows. Rendering
    handlers want the projection; the raw readers do not — they read the snapshot
    to reason about the fleet, and handing it a view whose bearer list had been
    emptied and whose verdict had been replaced by a display placeholder meant
    it diagnosed a page that does not exist (cross-family review, 18/09/2026:
    hiding the button never disabled the endpoint).
    """
    cs = cast(str, _proxy.state["central_status"])
    ui_cfg = _display_config(source if project else None)
    # Collection runs in the background regardless of display hiding. A GET
    # must never acquire a collector lock or wait on an upstream network call.
    labels = _accounts.bearer_labels()
    now = time.time() if overview_at is None else overview_at
    bearers: list[dict[str, Any]] = []
    # _anon is the unauthenticated bypass slot (health checks, /metrics). It
    # has no account, no budget window and no retry state — a row of dashes
    # that reads as plumbing. Keep it out of the operator's bearer table.
    anon_bid = "_anon"  # ratelimit._bearer_id's unauthenticated bypass slot
    for bid, raw_state in _proxy.bearer_state.items():
        if bid == anon_bid:
            continue
        bstate = cast(_BearerView, raw_state)
        lim = cast(FairBearerLimiter | None, _proxy.bearer_limiters.get(bid))
        unified = bstate.get("unified")
        lim_snap = lim.snapshot() if lim is not None else None
        ratelimit = _live_ratelimit(bstate, now)
        bearers.append(
            {
                "bearer_id": bid,
                "account": labels.get(bid),
                "inflight": bstate.get("inflight", 0),
                "queued": bstate.get("queued", 0),
                "served": bstate.get("served", 0),
                "last_ratelimit": ratelimit,
                # `148806` in a column headed "retry-after" is a number the
                # operator has to divide by 3600 mid-incident. It is 41h 20m.
                "retry_after_in": _retry_after_text(ratelimit),
                # The limiter's Retry-After window outlives the header that set it:
                # a 37 h-closed account read as "resets in 10h 56m" (13/11/2026).
                "closed": _closure.closed_until(lim_snap, unified, now),
                "unified": unified,
                "unified_at": bstate.get("unified_at"),
                "fable_bucket": bstate.get("fable_bucket"),
                # 5h reading frozen from before its own reset — render as
                # "0% · reset" so the bearer column matches the accounts panel.
                "unified_5h_stale": _window_stale(unified, "reset_5h", now),
                # A credential the upstream REFUSES (403 org-policy, revoked
                # token) is not a budget state: it has no window and no
                # Retry-After, so every "idlest account" ranking reads it as
                # the freest thing on the fleet. The proxy already quarantines
                # it (#168); the page has to say so.
                # `_bearer_credential`, not `bstate["credential"]`: a restart
                # restores the quarantine into `_restored_credentials` and
                # leaves bearer_state clean, so reading bstate alone showed a
                # 403-refused account as healthy until it happened to be
                # re-probed. /__throttle/health already reads it this way —
                # measured live 05/08/2026, the page offered the org-dead
                # account as "takes traffic next" right after a restart.
                "credential": _proxy._bearer_credential(bid) or None,
                "limiter": lim_snap,
            }
        )
    # Telemetry is collected regardless of display hiding (see above).
    endpoint = _accounts._endpoint_cache
    accounts_view = _accounts.account_view(bearers, now, endpoint)
    # Same identity scheme as the subscriptions table: email first.
    email_by_bid = {
        a["bearer_id"]: a["email"] for a in accounts_view if a.get("bearer_id") and a.get("email")
    }
    for b in bearers:
        b["identity"] = email_by_bid.get(b["bearer_id"]) or b.get("account")
    identity = _accounts.identity_state(accounts_view)
    pool_view = _account_pool_view(now)
    _publish_account_gauges(endpoint, identity)
    # Fleet + Copilot are concurrent with the account refresh — both are
    # failure-tolerant (a down sibling / 403 org renders as such, never raises).
    # return_exceptions: a future regression in one panel must never blank the
    # other panels or the bearer table — coerce any exception to an empty list
    # (panel hides) rather than a 500.
    fleet_view = _cached_fleet(now)
    copilot_view = _cached_copilot(now)
    # A token that belongs to no account and never completed a request is not a lane: one test
    # token kept this page on CRIT for 54 h (26/12/2026). Alone it still counts.
    lanes_seen = [b for b in bearers if b["account"] or b["served"]] or bearers
    status = _compute_status(
        lanes_seen,
        _proxy.QUEUE_MODE,
        now,
        credential_verdicts={b["bearer_id"]: b.get("credential") for b in bearers},
        # 305: the only new source — the EXISTING local admission predicate,
        # computed in-process at the real call site. No provider/HTTP scan on
        # the render path, and positive admission keeps its existing local
        # meaning (it is never converted into UNKNOWN or non-healthy).
        admission=_local_admission_map(bearers, now),
    )
    central_url = _proxy.CENTRAL_URL or "(direct)"
    providers = _build_providers(
        upstream=_proxy.UPSTREAM,
        central_url=central_url,
        central_status=cs,
        level=str(status.get("level", "idle")),
        inflight=_counter("inflight"),
        queued=_counter("queued"),
        served=_counter("served"),
        max_concurrent=_proxy.MAX_CONCURRENT,
        fleet=fleet_view,
    )
    if overview_at is None:
        lanes_view = _lanes.view(now)
    else:
        project_report = partial(_overview_report, now=now, accounts=accounts_view, bearers=bearers)
        lanes_view = _lanes.view(now, overview=project_report)
    _publish_lane_gauges(lanes_view)
    if overview_at is not None:
        # Per-account evidence remains on /ui/gateway, separate from the feed count.
        lanes_view = {**lanes_view, "lanes": lanes_view["overview"]}
    subscriptions = _build_subscriptions(
        [] if overview_at is not None else accounts_view, lanes_view, now
    )
    subscriptions = _fleet_ui_config.decorate(
        subscriptions, ui_cfg, native_meters=_fleet_ui_config.native_codex_meters()
    )["rows"]
    _closure.annotate_rows(subscriptions, bearers)
    _attach_binding(status, subscriptions)
    knobs = _config.knob_snapshot()
    view = {
        # Frozen-clock freshness: this panel is swapped every 2s, so a
        # stamp that stops moving IS the disconnect signal — visible
        # staleness without a single line of custom JavaScript (review
        # major: the old inline watchdog script broke the HTMX-only
        # load-bearing invariant).
        "as_of": datetime.fromtimestamp(now).strftime("%H:%M:%S"),
        "config_count": len(knobs),
        "override_count": sum(k.get("override") is True for k in knobs),
        "signals": _signals.collect(now=now),
        "tps": _signals.tps_gauge(now=now),
        "source_choice": source,
        "workload_choices": [row["name"] for row in fleet_view],
        "subscriptions": subscriptions,
        "fleet_ui_config_error": ui_cfg.get("config_error"),
        "identity": identity,
        "account_pool": pool_view,
        "providers": providers,
        "lanes": lanes_view,
        "copilot": copilot_view,
        "status": status,
        "inflight": _counter("inflight"),
        "queued": _counter("queued"),
        # Streams parked in an SSE keepalive-hold. Peer of inflight/queued, not
        # a total: a held request is already answered 200 and is counted by
        # neither, so without this row the operator's screen shows an idle proxy
        # while it is holding streams open (spec 092 T003).
        "holds": _counter("keepalive_holds_active"),
        "served": _counter("served"),
        "disconnects": _counter("client_disconnects"),
        "retries": _counter("upstream_retries"),
        "max_concurrent": _proxy.MAX_CONCURRENT,
        "queue_mode": _proxy.QUEUE_MODE,
        "min_dispatch_gap_ms": int(_proxy.MIN_DISPATCH_GAP_S * 1000),
        "upstream": _proxy.UPSTREAM,
        "central_url": central_url,
        "central_status": cs,
        "bearers": bearers,
    }
    # Display projection is a RENDERING concern: metrics and gauges were already
    # published above from the unfiltered snapshot. Capacity truth (the summary
    # and the routing rows' capacity chips, spec 285) joins the PROJECTED rows
    # the operator actually sees — hiding a family hides its seats from the
    # at-a-glance counts and from the join, or the board would count rows that
    # are not on it.
    if not project:
        return view
    projected = apply_display(view, ui_cfg)
    apply_workload(projected, ui_cfg, fleet_view)
    # One client journal includes direct and proxied Pi turns. Never add the
    # overlapping proxy counters or narrow this dial with the workload picker.
    projected["output_accounting"] = _output_usage.cached(now=now)
    projected["tps"] = projected["output_accounting"].gauge
    attach_provider_capacity(projected.get("providers") or [], projected.get("subscriptions") or [])
    projected["summary"] = capacity_summary(projected)
    return projected


def _lane_samples(row: Mapping[str, Any], meter: Mapping[str, Any]) -> list[_overview.Sample]:
    """The recorded readings behind one meter: Claude's own series, or the lane report's."""
    label = meter.get("label")
    if row.get("family") == "anthropic":
        bearer = row.get("bearer_id") or ""
        return _proxy._WEEK_SAMPLES.samples(bearer) if label == "7d" else []
    return _overview.LANE_SAMPLES.samples(f"{row.get('id')}:{label}")


def _overview_plan(
    resolver: Callable[[Mapping[str, Any]], ObservatoryInputs] | None, now: float, percent: int
) -> observatory_plan.WorkloadPlan:
    # This is a live, unfiltered read. Never send a usage pin, lane or date to the resolver.
    try:
        resolver = plan_source(resolver)
        supplied = resolver({"frozen": False}) if resolver is not None else ObservatoryInputs()
        return observatory_plan.overview_plan(
            supplied.quota_history,
            freshness=supplied.quota_freshness,
            policy=supplied.forecast_policy,
            workload_percent=percent,
            now=now,
        )
    except Exception:  # an optional source cannot blank the board or expose its payload
        return observatory_plan.unavailable(percent, "quota_provider_error")


async def _overview_context(request: web.Request | None = None) -> dict[str, Any]:
    percent = (
        navigation.workload_percent(request) if request is not None else navigation.DEFAULT_WORKLOAD
    )
    resolver = request.app.get(OBSERVATORY_INPUTS) if request is not None else None
    now = time.time()
    view = await _collect_view(overview_at=now)
    path = _usage.summary_path()
    summary = (await asyncio.to_thread(_usage._read, path))[0] if path else None
    board = _overview.board(view, _lane_samples, summary, now)
    for row in board["models"]:
        row["text"] = _usage.compact(row["n"])
    plan, outcomes = await asyncio.gather(
        asyncio.to_thread(_overview_plan, resolver, now, percent),
        asyncio.to_thread(accepted_outcomes.read_snapshot, now=datetime.fromtimestamp(now, UTC)),
    )
    return {
        "board": board,
        "asset_v": _ASSET_V,
        "page": "overview",
        "plan": plan,
        "outcomes": outcomes,
        "brt": _usage._brt,
    }


async def overview(request: web.Request) -> web.StreamResponse:
    """GET /ui — the front page: every lane on one 7-day axis."""
    focus = navigation.selection(request)
    if "source" in request.query:  # bookmarks of the old page's workload picker
        raise web.HTTPFound(
            "/ui/gateway" + focus.query(request.query["source"]), headers=navigation.HEADERS
        )
    return navigation.render("overview.html", request, await _overview_context(request), focus)


async def overview_partial(request: web.Request) -> web.Response:
    """GET /ui/overview — the polled body; a tab from an older build is told to reload."""
    response = aiohttp_jinja2.render_template(
        "partials/overview.html", request, await _overview_context(request)
    )
    response.headers.update(navigation.HEADERS)
    if request.query.get("rev", _ASSET_V) != _ASSET_V:
        response.headers["HX-Refresh"] = "true"
    return response


async def tokens(request: web.Request) -> web.Response:
    """GET /ui/tokens — the usage and cache tables, on their own page."""
    focus = navigation.selection(request)
    return navigation.render("tokens.html", request, {"asset_v": _ASSET_V, "page": "tokens"}, focus)


async def index(
    request: web.Request,
) -> web.Response:
    """GET /ui/gateway — the gateway's own traffic, routing and settings."""
    focus = navigation.selection(request)
    return navigation.render(
        "dashboard.html",
        request,
        {
            **await _collect_view(source=request.query.get("source")),
            "asset_v": _ASSET_V,
            # Spec 378: the consumer panel exists only when its routes do.
            "consumers_view": _consumers.enabled(),
        },
        focus,
    )


async def stats_partial(
    request: web.Request,
) -> web.Response:
    """GET /ui/stats — render the live stats ``<table>`` partial (hx-polled).

    A partial swap does not reload the page, so a tab opened before a deploy
    keeps the OLD stylesheet, header, settings panel and footer while receiving
    markup rendered by the new build — and toggling ``show_primary`` leaves the
    same tab with a projection whose surrounding page no longer matches it. The
    panel carries the revision, display mode and workload it was rendered with
    (``hx-vals`` on ``#stats``, set once per page load, so every tab answers
    with its OWN values), and when either stops matching the server asks htmx
    for a full reload. Without this the attributes were inert: they described
    the divergence and nothing acted on it (cross-family review, 18/09/2026).
    """
    view = await _collect_view(source=request.query.get("source"))
    response = aiohttp_jinja2.render_template(
        "partials/stats.html",
        request,
        {**view, "partial_response": True, "asset_v": _ASSET_V},
    )
    page_rev = request.query.get("rev")
    page_local = request.query.get("local")
    page_workload = request.query.get("workload")
    local_now = "true" if view.get("show_local", True) else "false"
    # An absent value is a client that never declared one (a direct GET of
    # /ui/stats, a curl probe) — it has nothing to be stale against, so it is
    # never told to reload.
    if (
        (page_rev is not None and page_rev != _ASSET_V)
        or (page_local is not None and page_local != local_now)
        or (page_workload is not None and page_workload != view.get("workload_label", ""))
    ):
        response.headers["HX-Refresh"] = "true"
    return response


async def config_form(
    request: web.Request,
) -> web.Response:
    """GET /ui/config — render the editable-knobs form partial."""
    return aiohttp_jinja2.render_template(
        _TPL_CONFIG,
        request,
        {"knobs": _config.knob_snapshot(), "message": None, "error": None},
    )


async def config_set(request: web.Request) -> web.Response:
    """POST /ui/config — apply one knob's runtime override (form data: ``key``, ``value``).

    Returns the re-rendered config partial with a status message. HTMX swaps
    the section in place; no page reload.
    """
    form = await request.post()
    key = str(form.get("key", "")).strip()
    raw_value = form.get("value", "")
    message: str | None = None
    error: str | None = None
    if not key:
        error = "missing 'key' field"
    else:
        try:
            value = _config.set_override(key, raw_value)
            message = f"{key} → {value}"
        except KeyError as exc:
            error = f"unknown knob: {exc!s}"
        except (ValueError, TypeError) as exc:
            error = f"invalid value: {exc!s}"
    # Non-HTMX callers get a real 400 on a refused value. HTMX keeps 200 so the
    # inline error still swaps in (it does not swap 4xx responses by default).
    status = 400 if error and not request.headers.get("HX-Request") else 200
    return aiohttp_jinja2.render_template(
        _TPL_CONFIG,
        request,
        {"knobs": _config.knob_snapshot(), "message": message, "error": error},
        status=status,
    )


_TPL_PROJECTS = f"{_PARTIALS}/projects.html"


def _projects_context(message: str | None = None, error: str | None = None) -> dict[str, Any]:
    """The 5 h project-share card: the decision, not a BI view (allocator §6).

    Every number comes from the live ledger; anything the gateway cannot
    know renders as an em dash in the template (``None`` here). Top 8 rows.
    """
    view = _project_share.SHARE.view()
    now = time.time()

    def _in(epoch: float | None) -> str | None:
        if epoch is None:
            return None
        secs = max(0, int(epoch - now))
        return f"{secs // 3600}h{(secs % 3600) // 60:02d}m"

    return {
        "view": view,
        "rows": view.rows[:8],
        "hidden_rows": max(0, len(view.rows) - 8),
        "reset_5h_in": _in(view.reset_5h),
        "reset_7d_in": _in(view.reset_7d),
        "weights": _project_share.SHARE.weights(),
        "weight_choices": _project_share.WEIGHTS,
        "ordering_on": _project_share.ordering_enabled(),
        "ordering_env": _project_share.ORDERING_ENV,
        "amber_at": _project_share.AMBER_AT,
        "red_at": _project_share.RED_AT,
        "message": message,
        "error": error,
    }


async def projects_partial(request: web.Request) -> web.Response:
    """GET /ui/projects — the per-project 5 h share card (hx-polled)."""
    return aiohttp_jinja2.render_template(_TPL_PROJECTS, request, _projects_context())


async def project_weight_set(request: web.Request) -> web.Response:
    """POST /ui/projects/weight — set one project's weight w_p in {1,2,3,4}.

    The ONLY admin knob. It changes queue order in AMBER/RED and nothing else:
    no budget, no quota, no refusal. Weight 1 (the default) removes the entry.
    """
    form = await request.post()
    project = str(form.get("project", "")).strip()
    message: str | None = None
    error: str | None = None
    try:
        weight = int(str(form.get("weight", "")))
        _project_share.SHARE.set_weight(project, weight)
        message = f"{_project_share.sanitize(project)} → weight {weight}"
    except (ValueError, TypeError) as exc:
        error = f"invalid: {exc!s}"
    except OSError as exc:
        error = f"could not persist weight: {exc!s}"
    return aiohttp_jinja2.render_template(
        _TPL_PROJECTS, request, _projects_context(message=message, error=error)
    )


async def config_reset(request: web.Request) -> web.Response:
    """POST /ui/config/reset — drop one knob's runtime override.

    Restores the env-default value for the named knob and removes the entry
    from the persisted overrides file. Returns the re-rendered partial.
    """
    form = await request.post()
    key = str(form.get("key", "")).strip()
    message: str | None = None
    error: str | None = None
    try:
        restored = _config.reset_override(key)
        message = f"{key} reset → {restored}"
    except KeyError as exc:
        error = f"unknown knob: {exc!s}"
    return aiohttp_jinja2.render_template(
        _TPL_CONFIG,
        request,
        {"knobs": _config.knob_snapshot(), "message": message, "error": error},
    )


# Background cadence for the account-endpoint refresher: keeps /metrics
# gauges + the email cache warm with NO dashboard viewer. 300s matches the
# polling guidance the usage endpoint tolerates comfortably. Rendering reads
# the endpoint cache only; it never changes this collection cadence.
_REFRESH_INTERVAL_S = 300.0


async def _account_refresh_loop() -> None:
    """Slow loop publishing account endpoint truth to /metrics."""
    log = logging.getLogger("throttle.ui.accounts")
    while True:
        try:
            # Display hiding must not stop collection/publication (see
            # _collect_view): a presentation choice that froze gauges left
            # stale series published indefinitely.
            now = time.time()
            endpoint = await _accounts.refresh_endpoint(now)
            view = _accounts.account_view([], now, endpoint)
            _publish_account_gauges(endpoint, _accounts.identity_state(view))
        except Exception as exc:  # noqa: BLE001 — a UI nicety must never crash the app
            log.debug("account endpoint refresh failed: %s", exc)
        await asyncio.sleep(_REFRESH_INTERVAL_S)


async def _panel_refresh_loop() -> None:
    """Bounded, TTL-gated collectors independent of GET /ui and /ui/stats."""
    while True:
        now = time.time()
        results = await asyncio.gather(
            _fleet.refresh(now),
            _copilot.refresh(now),
            _output_usage.refresh(),
            return_exceptions=True,
        )
        if any(isinstance(result, Exception) for result in results):
            logging.getLogger(__name__).warning(
                "dashboard collector failed; cached readings age out"
            )
        await asyncio.sleep(_fleet.TTL_S)


async def _start_account_refresher(
    app: web.Application,
) -> None:
    if _accounts.parse_spec(_config.ACCOUNT_CRED_PATHS):
        app["_account_refresher"] = asyncio.create_task(_account_refresh_loop())
    app["_panel_refresher"] = asyncio.create_task(_panel_refresh_loop())


async def _stop_account_refresher(app: web.Application) -> None:
    await _cancel(app.get("_account_refresher"))
    await _cancel(app.get("_panel_refresher"))


async def _cancel(task: asyncio.Task | None) -> None:
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def _live_cap() -> int:
    """Sum of every bearer's CURRENT AIMD ceiling — what can dispatch right now.

    Read without the limiter lock on purpose: this is a 10-second sample of a
    number that changes on pushback, and blocking the event loop for it would
    break the <50 ms health budget the same loop serves.
    """
    return sum(
        cast(FairBearerLimiter, lim).max_concurrent for lim in _proxy.bearer_limiters.values()
    )


def _counter(key: str) -> int:
    """Read one of ``proxy.state``'s integer counters. ``state`` is typed
    ``dict[str, object]`` because it also holds strings."""
    return cast(int, _proxy.state[key])


async def _history_sample_loop() -> None:
    """Close one history bucket per ``RESOLUTION_S`` so /ui has a time axis."""
    log = logging.getLogger("throttle.ui.history")
    while True:
        await asyncio.sleep(_history.RESOLUTION_S)
        try:
            _history.record(
                queued=_counter("queued"),
                inflight=_counter("inflight"),
                cap=_live_cap(),
            )
            now = time.time()
            _overview.observe(_lanes.view(now)["lanes"], now)
            # Off the event loop: the ring is small and the write is atomic.
            await asyncio.to_thread(_history.persist)
        # A sparkline must never take the proxy down, but the catch stays
        # narrow: these are the failures a shifting `state`/limiter shape can
        # actually produce, and anything else deserves to surface.
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            log.debug("history sample failed: %s", exc)


async def _start_history_sampler(app: web.Application) -> None:
    # Restore before the first bucket: the dashboard's promised hour must
    # survive a restart (project audit, 05/12/2026).
    await asyncio.to_thread(_history.restore)
    app["_history_sampler"] = asyncio.create_task(_history_sample_loop())


async def _stop_history_sampler(app: web.Application) -> None:
    await _cancel(app.get("_history_sampler"))


@dataclass(frozen=True)
class ObservatoryFlowInput:
    evidence: observation_evidence.Evidence
    observations: tuple[flow.FlowObservation, ...]
    requested_scope: observation_evidence.Scope | None = None
    mapping: flow.MappingPin | None = None


class ObservatoryComparisonInput(TypedDict):
    reconciliation: comparison.W07Reconciliation
    baseline: observation_evidence.Evidence
    current: observation_evidence.Evidence
    source_cutoff_epoch: int
    verified_cutoffs_epoch: tuple[int, int]
    aggregate_sha256: str
    coverage_sha256: str
    member_sha256: str


class ObservatoryHealthInput(TypedDict):
    scope: str
    now: float
    evidence: Mapping[operational_health.HealthSignal, operational_health.HealthEvidence]
    max_age_s: Mapping[operational_health.HealthSignal, float]


@dataclass(frozen=True)
class ObservatoryInputs:
    """Already-admitted inputs bound to the actual selection by the caller."""

    workspace: ObservatoryFlowInput | None = None
    histogram_windows: tuple[
        tuple[observation_evidence.Window, latency.HistogramResult | None], ...
    ] = ()
    histogram_track: latency.HistogramTrack | None = None
    periods: ObservatoryComparisonInput | None = None
    timeline: investigation.TimelineInput | None = None
    events: replay.ConsumerResult[tuple[replay.PhysicalAttemptEvent, ...]] | None = None
    health: ObservatoryHealthInput | None = None
    quota_history: forecast.QuotaHistoryResult | None = None
    quota_freshness: forecast.FreshnessInput | None = None
    forecast_policy: forecast.ForecastPolicy | None = None
    estimate: BillingEstimate | None = None
    settlement: BillingSettlement | None = None


@dataclass(frozen=True, slots=True)
class PlanAwareResolver:
    """Keep the full callable contract; only built-in layers opt into a narrower read."""

    full: Callable[..., ObservatoryInputs]
    plan: Callable[[Mapping[str, Any]], ObservatoryInputs] | None

    def __call__(self, *args: Any, **kwargs: Any) -> ObservatoryInputs:
        return self.full(*args, **kwargs)


def plan_source(
    resolver: Callable[[Mapping[str, Any]], ObservatoryInputs] | None,
) -> Callable[[Mapping[str, Any]], ObservatoryInputs] | None:
    # Even a proxy presenting the same __class__ may use the histogram to choose quota.
    return resolver.plan if type(resolver) is PlanAwareResolver else resolver


# Only a trusted in-process owner may bind this. It is not a reader, auth grant,
# or wire API. The live overview consumes only the admitted quota fields.
OBSERVATORY_INPUTS: web.AppKey[Callable[[Mapping[str, Any]], ObservatoryInputs]] = web.AppKey(
    "observatory_admitted_inputs", Callable
)
_OBSERVATORY_RENDER: web.AppKey[
    Callable[[Mapping[str, Any], runtime_inputs.SummarySelection | None], dict[str, Any]]
] = web.AppKey("observatory_render_components", Callable)
_OBSERVATORY_SECTION_IDS = (
    "ob-workspace-flow",
    "ob-latency-heatmap",
    "ob-period-compare",
    "ob-investigate-timeline",
)


def _observatory_sections(
    ob: Mapping[str, Any],
    binding: runtime_inputs.SummarySelection | None,
    *,
    resolver: Callable[[Mapping[str, Any]], ObservatoryInputs] | None,
    summary_resolver: Callable[[runtime_inputs.SummarySelection], ObservatoryInputs],
) -> dict[str, Any]:
    """Project typed data only after the existing guard and W17 selection succeed."""
    # A W17 pin identifies usage-summary bytes, not any of the other sources.
    # Do not attach live inputs to a pin or infer a temporal selection from it.
    supplied = ObservatoryInputs()
    if not ob.get("frozen"):
        if resolver is not None:
            supplied = resolver(ob)
        elif binding is not None:
            supplied = summary_resolver(binding)
    missing = observation_evidence.Evidence(
        None,
        None,
        None,
        None,
        None,
        observation_evidence.Coverage("missing", ("workspace_batch_not_admitted",)),
    )
    workspace = supplied.workspace
    timeline = supplied.timeline
    if timeline is None and (digest := ob.get("loaded_sha256")):
        timeline = investigation.TimelineInput(investigation.SummarySelectionRef(digest))
    selection = timeline.selection_ref if timeline is not None else None
    components = {
        "coherent_section_ids": _OBSERVATORY_SECTION_IDS,
        "flow": flow.build_workspace_flow(
            workspace.evidence if workspace is not None else missing,
            workspace.observations if workspace is not None else None,
            requested_scope=workspace.requested_scope if workspace is not None else None,
            mapping=workspace.mapping if workspace is not None else None,
        ),
        "latency": latency.project_latency_heatmap(
            supplied.histogram_windows, track=supplied.histogram_track
        )
        if supplied.histogram_track is not None
        else None,
        "comparison": comparison.build_w07_comparison(**supplied.periods)
        if supplied.periods is not None
        else comparison.build_w07_comparison(None),
        "investigate": investigation.build_investigate(timeline) if timeline is not None else None,
        "replay": replay.build_replay(selection, supplied.events)
        if isinstance(selection, investigation.IntervalSelectionRef) and supplied.events is not None
        else None,
        "health": operational_health.assess_operational_health(**supplied.health)
        if supplied.health is not None
        else None,
        "forecast": forecast.estimate_exhaustion(
            supplied.quota_history,
            freshness=supplied.quota_freshness,
            policy=supplied.forecast_policy,
        ),
        "billing": reconcile_billing(supplied.estimate, supplied.settlement),
    }
    components["workspace_flow_geometry"] = build_flow_geometry(components["flow"])
    components["comparison_geometry"] = build_comparison_geometry(components["comparison"])
    if (heatmap := components["latency"]) is not None:
        components["latency_geometry"] = build_latency_geometry(heatmap)
    if (timeline_view := components["investigate"]) is not None:
        components["timeline_geometry"] = build_timeline_geometry(timeline_view)
    if binding is not None and not ob.get("frozen"):
        components["recorded_flow"] = build_recorded_flow(binding.summary, binding.selected)
    return components


def attach_ui(app: web.Application) -> None:
    """Wire jinja2 + the /ui routes onto an existing aiohttp app."""
    aiohttp_jinja2.setup(app, loader=jinja2.FileSystemLoader(str(_TEMPLATES)))
    app[_OBSERVATORY_RENDER] = partial(
        _observatory_sections,
        resolver=app.get(OBSERVATORY_INPUTS),
        summary_resolver=runtime_inputs.make_summary_resolver(),
    )
    # Every dynamic /ui route goes through the opt-in gate (ui/auth.py); the
    # static assets stay open so the sign-in page can be styled.
    app.router.add_get("/ui", _auth.guard(overview))
    app.router.add_get("/ui/overview", _auth.guard(overview_partial))
    app.router.add_get("/ui/tokens", _auth.guard(tokens))
    app.router.add_get("/ui/gateway", _auth.guard(index))
    app.router.add_get("/ui/stats", _auth.guard(stats_partial))
    app.router.add_get("/ui/config", _auth.guard(config_form))
    app.router.add_post("/ui/config", _auth.guard(config_set))
    app.router.add_post("/ui/config/reset", _auth.guard(config_reset))
    app.router.add_get("/ui/projects", _auth.guard(projects_partial))
    app.router.add_post("/ui/projects/weight", _auth.guard(project_weight_set))
    _auth.attach_login(app)
    # Registered before the static prefix so module URLs take this handler.
    app.router.add_get(r"/ui/static/{name:[A-Za-z0-9_][A-Za-z0-9_.-]*\.js}", static_module)
    app.router.add_static("/ui/static/", _STATIC, follow_symlinks=False)
    from .observatory import attach_observatory

    attach_observatory(app)
    app.on_startup.append(_start_account_refresher)
    app.on_cleanup.append(_stop_account_refresher)
    app.on_startup.append(_start_history_sampler)
    app.on_cleanup.append(_stop_history_sampler)
