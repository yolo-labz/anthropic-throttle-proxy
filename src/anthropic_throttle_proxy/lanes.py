"""Subscription-lane report reader — every meter this host pays for, in one pane.

The proxy renders Anthropic live because it ROUTES Anthropic. Every other
subscription the fleet spends (ChatGPT/Codex accounts, GitHub Copilot, and any
future lane) is invisible to it, which on 03/08/2026 meant two Anthropic
bearers sat 7d-REJECTED while a ChatGPT account sat at 0% and nothing on the
dashboard could say so.

NixOS ``modules.home.throttleLanes`` (PR #1590) already probes those meters out
of process on a user timer and publishes ``$XDG_RUNTIME_DIR/throttle-lanes.json``
(0600). This module only READS that file: no credential, no outbound call, no
vendor SDK — the same reasons the probes were kept out of the proxy in the
first place.

UNKNOWN IS NOT HEALTHY. A lane whose probe failed reports ``unknown`` with a
reason, never an absent key a consumer could coerce to "fine". A stale file is
the same class of lie, so a report older than ``2x intervalSeconds`` degrades
every lane to ``stale`` instead of rendering decades-old percentages as truth.
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import accounts as _accounts
from . import lane_feed
from .api_credits import normalize as normalize_api_credits
from .usage_allocator import WeekSamples

# Re-read no more than this often. The writer's timer is 900 s by default, so
# even 5 s is wildly over-eager; it exists only so a 2 s dashboard poll does
# not stat+parse the file 30 times a minute.
TTL_S = 5.0

# A report older than this multiple of its own declared interval is stale.
# 2x tolerates one missed timer tick (a laptop suspend, a slow probe) before
# it starts lying.
_STALE_INTERVALS = 2.0

# Lane kind -> model family. The family-diversity invariant (a generator is
# never reviewed by its own family) is only enforceable if the dashboard and
# the orchestrator agree on who is whose sibling.
_FAMILY = {
    "anthropic": "anthropic",
    "codex": "openai",
    "copilot": "github",
    "groq": "openai",
    "deepinfra": "chinese-frontier",
    "kimi": "chinese-frontier",
    "minimax": "chinese-frontier",
    # Z.AI/GLM and DeepSeek are one review family with Kimi/Qwen: a
    # Chinese-frontier generator may not be reviewed by another one.
    "zai": "chinese-frontier",
    "deepseek": "chinese-frontier",
    "mimo": "chinese-frontier",
}

_PROVIDER = {
    "anthropic": ("✳️", "Anthropic"),
    "claude": ("✳️", "Claude"),
    "codex": ("🌀", "Codex"),
    "zai": ("✨", "Z.AI"),
    "deepseek": ("🐋", "DeepSeek"),
    "mimo": ("Ⓜ️", "MiMo"),
    "copilot": ("🐙", "Copilot"),
    "groq": ("🚀", "Groq"),
    "deepinfra": ("🌙", "DeepInfra"),
    "kimi": ("🌙", "Kimi"),
    "minimax": ("🌊", "MiniMax"),
}

_WINDOW_METERED = frozenset({"codex", "zai", "mimo", "kimi", "minimax"})

# Price suffix per billing cycle. An unknown cycle renders no suffix rather
# than guessing a cadence (python:S3358 keeps the nested ternary out of here).
_CYCLE_SUFFIX = {"monthly": "/mo", "annual": "/yr"}

# The MiMo plan row's lane id: it is both the id of the synthetic row we mint
# when the probe reports nothing, and the filter that keeps a stale copy out.
_MIMO_PLAN_LANE_ID = "mimo:plan"
# The team seat row's lane id (spec 281) — the individual plan's sibling, never
# merged with it and never additive with it: two independent allowances. A
# quota row is NOT proof of account authorization, and an unassigned purchased
# seat is not usable capacity; the probe fails both closed instead of minting
# counters.
_MIMO_TEAM_LANE_ID = "mimo:team-owner"
# The Team B seat's lane id (second Team seat, per-assigned-seat catalog): its
# own independent allowance, the same fail-closed rules, never summed with the
# owner seat or the individual plan row. Spelling follows spec 279 G2.
_MIMO_TEAM_B_LANE_ID = "mimo:team-b"

_SAMPLE_DISPLAY_FORMAT = "%d/%m/%Y %H:%M UTC"
_cache: tuple[float, dict[str, Any]] | None = None


def report_path() -> str:
    """Path of the lane report. ``THROTTLE_LANES_FILE`` overrides the default."""
    override = os.environ.get("THROTTLE_LANES_FILE", "").strip()
    if override:
        return override
    runtime = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    return f"{runtime}/throttle-lanes.json" if runtime else ""


def _pct(value: Any) -> float | None:
    """Coerce a percentage to float; anything non-numeric → None (unknown).

    ``math.isfinite`` raises ``OverflowError`` on an integer too large to
    convert to float — and this reads ARBITRARY JSON, so ``intervalSeconds:
    10**400`` in the report file crashed ``_read``, which crashed
    ``_collect_view``, which is to say a malformed number in a file written by
    another process took the dashboard down (cross-family review, 18/09/2026).
    A number the platform cannot represent is not a reading.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        if not math.isfinite(value):
            return None
        return float(value)
    except (OverflowError, ValueError):
        return None


def _epoch(value: Any) -> float | None:
    return _pct(value)


def _window_meters(lane: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize provider windows without inventing a common quota unit.

    Codex reports request percentages; Z.AI reports Coding Plan credits. Both
    publish the same decision fields (used %, reset epoch, window duration),
    while allowance/remaining stay additive details for the Z.AI row.
    """
    out = []
    for meter in lane.get("meters") or []:
        if not isinstance(meter, dict):
            continue
        out.append(
            {
                "label": str(meter.get("limitId") or "?"),
                "used_pct": _pct(meter.get("usedPercent")),
                "resets_at": _epoch(meter.get("resetsAt")),
                "window_mins": _pct(meter.get("windowMins")),
                "allowance": meter.get("allowance"),
                "current": meter.get("current"),
                "remaining": meter.get("remaining"),
            }
        )
    return out


def _billing(lane: dict[str, Any], *, stale: bool) -> dict[str, Any] | None:
    """Allowlist non-secret billing facts from the report.

    In particular, ``paymentType=WAIT_PAY`` is preserved but never interpreted
    as success. The Nix writer's measured current-plan predicate is the verdict.
    """
    raw = lane.get("billing")
    if not isinstance(raw, dict):
        return None
    amount = raw.get("renewalAmount")
    amount = (
        float(amount) if isinstance(amount, int | float) and not isinstance(amount, bool) else None
    )
    currency = str(raw.get("currency") or "USD").upper()
    cycle = str(raw.get("cycle") or "")
    date = str(raw.get("nextRenewDate") or "")
    try:
        date_display = datetime.strptime(date, "%Y-%m-%d").strftime("%d/%m")
    except ValueError:
        date_display = date
    symbol = "$" if currency == "USD" else f"{currency} "
    suffix = _CYCLE_SUFFIX.get(str(cycle), "")
    return {
        # Staleness makes current-plan state unknown, not delinquent and not
        # paid. Keep the last raw facts for diagnosis but remove the verdict.
        "current": None if stale else raw.get("current") is True,
        "stale": stale,
        "plan_status": str(raw.get("planStatus") or "unknown"),
        "auto_renew": raw.get("autoRenew") is True,
        "cycle": cycle,
        "renewal_amount": amount,
        "renewal_label": f"{symbol}{amount:.0f}{suffix}" if amount is not None else "",
        "currency": currency,
        "next_renew_date": date,
        "next_renew_display": date_display,
        "payment_type": str(raw.get("paymentType") or "unknown"),
    }


def _copilot_meters(lane: dict[str, Any]) -> list[dict[str, Any]]:
    """Copilot reports REMAINING percent per quota; invert to used for parity.

    An ``unlimited`` quota has no meaningful fill level — it renders as a named
    row with ``used_pct=None`` rather than a fake 0%, so "unlimited" and "no
    reading" stay distinguishable.
    """
    out = []
    quotas = lane.get("quotas")
    if not isinstance(quotas, dict):
        return out
    for name, quota in quotas.items():
        if not isinstance(quota, dict):
            continue
        remaining = _pct(quota.get("percentRemaining"))
        unlimited = bool(quota.get("unlimited"))
        spent = remaining is not None and not unlimited and remaining <= 0
        out.append(
            {
                "label": str(name),
                "used_pct": None if unlimited or remaining is None else 100.0 - remaining,
                "resets_at": None,
                "unlimited": unlimited,
                # A finite quota that is fully spent does not kill a lane that
                # also carries unlimited windows (Copilot premium_interactions
                # vs chat/completions). The meter row says "spent"; the lane
                # badge says "ok" — two different subjects, no contradiction.
                "exhausted_ok": spent,
                "entitlement": quota.get("entitlement"),
            }
        )
    return out


def _balance_meters(lane: dict[str, Any]) -> list[dict[str, Any]]:
    """Pay-go lanes meter in money, and money has no ceiling to be a % of.

    DeepSeek/DeepInfra/Groq publish a remaining balance, not a utilisation. A
    percentage would have to invent the denominator, so the amount renders as a
    note with ``used_pct=None`` — the same shape Copilot's ``unlimited`` rows
    already use, which is why the template needs no new branch.

    This matters as much as any window: on 07/08/2026 this lane fell to $0.15
    with two Anthropic accounts 7d-rejected, and the panel that is supposed to
    show every subscription's remaining budget had no row for it at all.
    """
    balance = lane.get("balance")
    if not isinstance(balance, dict):
        return []
    total = balance.get("total")
    if isinstance(total, str):
        try:
            total = float(total)
        except ValueError:
            total = None
    if not isinstance(total, int | float):
        return []
    currency = str(balance.get("currency") or "USD").upper()
    symbol = "$" if currency == "USD" else f"{currency} "
    return [
        {
            "label": "balance",
            "used_pct": None,
            "resets_at": None,
            "note": f"{symbol}{total:.2f}",
            "balance_total": float(total),
        }
    ]


def _reset_in(resets_at: float | None, now: float) -> str:
    """Humanized countdown to a meter's reset; empty when unknown or elapsed."""
    if resets_at is None or resets_at <= now:
        return ""
    return _accounts._fmt_duration(resets_at - now)


def _exhausted_reason(meters: list[dict[str, Any]]) -> str:
    """Name the full meter and when it reopens — measured numbers, no paraphrase.

    Not simply ``meters[0]``: the sort is fullest-first but stable, so when two
    meters are BOTH full it keeps whatever order the probe wrote, and naming the
    one that happens to reopen first would promise the lane back while the other
    is still walled. Pick the full meter that reopens LAST — the pessimistic one
    is the only honest one. A meter with no reset reading sorts last of all,
    since "unknown" cannot be claimed to reopen at any time.
    """
    full = [m for m in meters if (m.get("used_pct") or 0.0) >= 100.0]
    if not full:
        return ""
    binding = max(full, key=lambda m: (m.get("resets_at") is None, m.get("resets_at") or 0.0))
    label = str(binding.get("label") or "?")
    # Report the measured figure, not the threshold: a provider can publish
    # over-quota usage (130%), and rounding that down to "100%" would understate
    # the breach on the one screen meant to prevent exactly that.
    pct = binding.get("used_pct")
    pct_text = f"{pct:.0f}%" if isinstance(pct, int | float) else "100%"
    reset_in = str(binding.get("reset_in") or "")
    if reset_in:
        return f"{label} meter at {pct_text} — reopens in {reset_in}"
    return f"{label} meter at {pct_text}"


def _plan_text(lane: dict[str, Any]) -> str:
    """The plan sentence for a lane row: a meter's own ``planType`` wins."""
    for meter in lane.get("meters") or []:
        if isinstance(meter, dict) and meter.get("planType"):
            return str(meter["planType"])
    plan = lane.get("plan")
    return plan if isinstance(plan, str) else ""


def _binding_pct(meters: list[dict[str, Any]]) -> float | None:
    """The fullest READABLE meter — the number that decides this lane's next request."""
    filled = [m["used_pct"] for m in meters if m["used_pct"] is not None]
    return max(filled) if filled else None


def _capacity_verdict(
    status: str, meters: list[dict[str, Any]], binding_pct: float | None, reason: str
) -> tuple[str, str]:
    """Downgrade an ``ok`` verdict the METERS contradict. Returns (status, reason).

    Two independent walls, both invisible to a status that only repeats the
    probe's own words:

    A full meter REFUSES. Measured 07/08/2026: with the shared `codex` meter at
    100%, `codex exec` answers "You've hit your usage limit ... try again at Aug
    8th, 2026 12:48 PM" - yet the row still read `ok`, because the status came
    verbatim from the probe report and never looked at the meters. That is the
    one thing this table must never do: render a lane with no capacity as
    healthy. Guarded on `ok` so a worse verdict (refused/error/stale) still
    wins - a stale 100% is untrusted, not proven exhausted, and could already
    have reset. An `unlimited` meter is live capacity that no percentage can
    express, so a lane holding one is never exhausted: Copilot's premium bucket
    runs to 0 while chat and completions keep serving, and calling that lane
    dead would be the opposite lie.

    A drained wallet refuses exactly like a full window: DeepSeek answers 402 at
    zero. It cannot reach the branch above because money has no percentage, so
    it needs its own - otherwise the lane that actually died is the one row
    still reading `ok`.
    """
    if status != "ok":
        return status, reason
    has_unlimited = any(m.get("unlimited") for m in meters)
    if not has_unlimited and binding_pct is not None and binding_pct >= 100.0:
        # #189 derives this verdict from the meter, so the row arrived with an
        # empty tooltip: EXHAUSTED and nothing to say why or until when. State
        # what was measured - which meter is full and when it reopens - and
        # never paraphrase the provider; if the probe DID carry the upstream's
        # own words, those win, because they are first-hand.
        return "exhausted", (reason or _exhausted_reason(meters))
    drained = next(
        (
            m
            for m in meters
            if isinstance(m.get("balance_total"), float) and m["balance_total"] <= 0
        ),
        None,
    )
    if drained is not None:
        return "exhausted", (reason or f"balance {drained['note']} — the lane refuses at zero")
    return status, reason


def _lane_meters(lane: dict[str, Any], kind: str, now: float) -> list[dict[str, Any]]:
    """This lane's meters, fullest first, each carrying its own reset clock.

    Kind decides only which meters a lane *has*: window meters for the
    window-metered kinds, the copilot pair for copilot. Any lane may carry a
    balance, so that is the fallback and it is checked last — a window-metered
    lane keeps its windows.
    """
    meters = _window_meters(lane) if kind in _WINDOW_METERED else []
    if kind == "copilot":
        meters = _copilot_meters(lane)
    if not meters:
        meters = _balance_meters(lane)
    for meter in meters:
        meter["reset_in"] = _reset_in(meter.get("resets_at"), now)
    # Fullest first: the meter that decides whether this lane can take the next
    # request must be the one the eye lands on. Unreadable meters sort last.
    meters.sort(key=lambda m: (m["used_pct"] is None, -(m["used_pct"] or 0.0)))
    return meters


def _lane_identity(kind: str, lane_id: str, provider: str) -> str:
    """Provider label, qualified by the lane's own suffix when it has one.

    codex lanes are labelled by account letter (upper-cased) and copilot lanes
    by their raw suffix; anything else, or no suffix at all, stays the plain
    provider label.
    """
    if ":" not in lane_id:
        return provider
    suffix = lane_id.rsplit(":", 1)[1]
    if kind == "codex":
        return f"{provider} {suffix.upper()}"
    if kind == "copilot":
        return f"{provider} {suffix}"
    if kind == "mimo" and suffix == "desktop-subscription":
        return f"{provider} Desktop"
    if kind == "mimo" and suffix == "team-owner":
        # Distinct display identity (spec 281): the team seat row and the
        # individual plan row share a provider but not an allowance.
        return f"{provider} Team"
    if kind == "mimo" and suffix.startswith("team-"):
        # Same discipline for every further Team seat: mimo:team-b renders
        # "MiMo Team B", distinct from the owner row and never merged with it.
        return f"{provider} Team {suffix.removeprefix('team-').upper()}"
    return provider


def _normalize(
    lane: dict[str, Any],
    stale: bool,
    now: float,
    *,
    sample_age_s: float | None = None,
    sample_interval_s: float | None = None,
) -> dict[str, Any]:
    kind = str(lane.get("kind") or "?")
    lane_id = str(lane.get("id") or "?")
    status = str(lane.get("status") or "unknown")
    if stale and status in {"ok", "exhausted"}:
        status = "stale"
    meters = _lane_meters(lane, kind, now)
    plan = _plan_text(lane)
    binding_pct = _binding_pct(meters)
    # .strip() before the truthiness test below: a probe that writes "   "
    # would otherwise win the `or` and render a blank tooltip - the exact bug
    # this reason exists to close.
    reason = str(lane.get("reason") or "").strip()
    status, reason = _capacity_verdict(status, meters, binding_pct, reason)
    icon, provider = _PROVIDER.get(kind, ("🤖", kind or "provider"))
    return {
        "id": lane_id,
        "kind": kind,
        "provider": provider,
        "identity": _lane_identity(kind, lane_id, provider),
        "icon": icon,
        "family": _FAMILY.get(kind, kind),
        "status": status,
        "plan": plan,
        "billing": _billing(lane, stale=stale),
        "meters": meters,
        "binding_pct": binding_pct,
        "reason": reason,
        "sample_age_s": sample_age_s,
        "sample_observed_at": datetime.fromtimestamp(now - sample_age_s, UTC).strftime(
            _SAMPLE_DISPLAY_FORMAT
        )
        if sample_age_s is not None
        else None,
        "sample_interval_s": sample_interval_s,
    }


def _age_s(generated: Any, now: float) -> float | None:
    """Seconds since the report was written; None when unparseable.

    Accepts RFC 3339 timestamps with optional fractional seconds and ``Z`` or
    a numeric offset; a timestamp without a timezone is untrusted and rejected.
    """
    if not isinstance(generated, str):
        return None
    try:
        written = datetime.fromisoformat(generated)
    except ValueError:
        return None
    if written.tzinfo is None:
        return None
    return now - written.astimezone(UTC).timestamp()


EMPTY: dict[str, Any] = {
    "lanes": [],
    "registry": [],
    "api_credits": {"schema": 1, "accounts": []},
    "age_s": None,
    "stale": False,
    "interval_s": None,
    "observed_at": None,
    "next_sample_in_s": None,
    "error": "report missing, unreadable or malformed",
}


def _sample_clock(raw: dict[str, Any], now: float) -> tuple[float | None, float | None, str]:
    """The report's own cadence and age, plus why either is uncertified.

    Review B4: a MISSING cadence is not a 900-second cadence. Guessing one let
    the page certify staleness and project a next-sample time from an invented
    number; both stay uncertified until the report declares its own interval.

    A negative or non-finite age is the same class of lie in the other
    direction (a clock we cannot reason about), so it degrades to ``None`` with
    a reason attached rather than being rendered as fresh.
    """
    raw_interval = raw.get("intervalSeconds")
    interval = _pct(raw_interval)
    if interval is not None and interval <= 0:
        interval = None
    age = _age_s(raw.get("generatedAt"), now)
    error = ""
    if age is None or age < 0 or not math.isfinite(age):
        age = None
        error = "observation timestamp missing, invalid or in the future"
    if interval is None:
        detail = (
            "sampling interval missing" if raw_interval is None else "sampling interval invalid"
        )
        error = " · ".join(filter(None, [error, detail]))
    return interval, age, error


def _lane_rows(raw: dict[str, Any], *, stale: bool, error: str, now: float) -> list[dict[str, Any]]:
    """Normalize every lane in the report, degrading to ``unknown`` on error.

    UNKNOWN IS NOT HEALTHY: a lane the probe reported as ``ok`` cannot stay
    ``ok`` once the report's own clock is uncertified — it is re-labelled
    ``unknown`` and inherits the reason, so no consumer can read a stale reading
    as a live one.
    """
    lanes = []
    for source in raw["lanes"]:
        if not isinstance(source, dict):
            continue
        clock = raw
        if "sampledAt" in source:
            clock = {**raw, "generatedAt": source["sampledAt"]}
        interval, age, row_error = _sample_clock(clock, now)
        row_error = " · ".join(dict.fromkeys(filter(None, [error, row_error])))
        row_stale = age is not None and interval is not None and age > interval * _STALE_INTERVALS
        lane = _normalize(
            source,
            stale or row_stale or bool(row_error),
            now,
            sample_age_s=age,
            sample_interval_s=interval,
        )
        if row_error and source.get("status") in {"ok", "exhausted"}:
            lane["status"] = "unknown"
            lane["reason"] = " · ".join(filter(None, [lane.get("reason"), row_error]))
        lanes.append(lane)
    # Family first so the review-family grouping the dashboard relies on is a
    # property of the payload, not of the renderer.
    lanes.sort(key=lambda lane: (lane["family"], lane["id"]))
    return lanes


def _registry_rows(raw: dict[str, Any]) -> list[dict[str, str]]:
    """Provider rows for the fleet strip, straight from the report's id list."""
    providers = raw.get("registryProviders")
    if not isinstance(providers, list):
        return []
    rows = []
    for provider_id in providers:
        if not isinstance(provider_id, str):
            continue
        icon, provider = _PROVIDER.get(provider_id, ("\U0001f916", provider_id))
        rows.append({"id": provider_id, "icon": icon, "provider": provider})
    return rows


def _published_feed(raw: dict, now: float) -> dict[str, Any]:
    """Validate the v1 envelope before the evaluator (which expects builder output)."""
    value = raw["laneFeed"]
    if not isinstance(value, dict) or value.get("schema") != lane_feed.SCHEMA:
        raise ValueError("unsupported lane feed")
    interval = _pct(value.get("interval_seconds"))
    rows = value.get("lanes")
    if (
        value.get("error") != ""
        or not interval
        or interval < 0
        or interval != _pct(raw.get("intervalSeconds"))
        or _pct(value.get("generated_at")) is None
        or value["generated_at"] != lane_feed._ts(raw.get("generatedAt"))
        or _pct(value.get("max_age_seconds")) != interval * lane_feed.STALE_INTERVALS
        or _pct(value.get("quota_max_age_seconds")) != lane_feed.QUOTA_MAX_AGE_S
        or value.get("low_used_percent") != lane_feed.LOW_USED_PERCENT
        or not isinstance(rows, list)
        or not all(isinstance(row, dict) for row in rows)
        or "anthropic:proxy" not in {row["id"] for row in rows}
        or len({row["id"] for row in rows}) != len(rows)
    ):
        raise ValueError("malformed lane feed")
    # Evaluation refreshes derived fields, so check clocks before it can erase bad input.
    for row in rows:
        for limit in row["limits"]:
            at = limit["forecast_end"]["at"]
            if at is not None and _pct(at) is None:
                raise ValueError("invalid forecast")
    return lane_feed.evaluate_feed(value, now=now)


def _readings(raw: dict, samples: WeekSamples) -> dict[str, list[tuple[float, float, float]]]:
    """WeekSamples stores fractions. The feed takes percent points or absolute credits."""
    series = {}
    for row in raw["lanes"]:
        if not isinstance(row, dict) or not isinstance(row.get("meters"), list):
            continue
        for meter in row["meters"]:
            if not isinstance(meter, dict):
                continue
            key = f"{row.get('id')}:{meter.get('limitId')}"
            points = samples.samples(key)
            if points and points[-1][2] == _pct(meter.get("resetsAt")):
                allowance = _pct(meter.get("allowance"))
                scale = (
                    allowance
                    if allowance and allowance > 0 and _pct(meter.get("current")) is not None
                    else 100
                )
                series[key] = [(t, fraction * scale, reset) for t, fraction, reset in points]
    return series


def _check_limit(limit: dict, kind: str, item: dict, feed: dict, now: float) -> None:
    """The evaluator accepts builder output. Reject corrupt measurements, not just bad totals."""
    gateway = kind == "anthropic"
    if (
        not isinstance(limit["id"], str)
        or type(limit["unlimited"]) is not bool
        or (limit["unlimited"] and kind != "copilot")
        or limit["source"]["kind"] != ("gateway-admission" if gateway else "lane-report")
        or not isinstance(limit["rate"], dict)
        or not isinstance(limit["forecast_end"], dict)
        or limit["unit"] not in lane_feed._UNITS
    ):
        raise ValueError("invalid limit")
    reset = limit["reset"]
    if reset["kind"] == "exact":
        at = _pct(reset["at"])
        if at is None or at <= 0:
            raise ValueError("invalid reset")
        datetime.fromtimestamp(at, UTC)  # must be representable by the renderer
    elif reset["kind"] == "date only":
        if lane_feed._date_reset(reset.get("date")) != reset:
            raise ValueError("invalid reset date")
    elif reset["kind"] != "none":
        raise ValueError("invalid reset kind")
    if limit["window"] is not None and (_pct(limit["window"]["seconds"]) or 0) <= 0:
        raise ValueError("invalid window")
    if limit["balance"] is not None and (
        item["kind"] != "prepaid" or limit["unit"] != "money" or _pct(limit["balance"]) is None
    ):
        raise ValueError("invalid prepaid balance")
    if limit["used"] is not None or limit["used_percent"] is not None:
        used, total, pct = _pct(limit["used"]), _pct(limit["total"]), _pct(limit["used_percent"])
        if (
            used is None
            or used < 0
            or total is None
            or total <= 0
            or pct is None
            or pct < 0
            or pct > 100
            or not math.isclose(pct, min(used / total * 100, 100), abs_tol=0.5)
            or limit["unit"] not in {"percent", "credits", "requests"}
        ):
            raise ValueError("inconsistent usage")
    if (
        item["status"] != "Unknown"
        and (limit["used"] is not None or limit["balance"] is not None or limit["unlimited"])
        and not lane_feed._limit_clock_ok(
            limit,
            now=now,
            max_age_s=feed["max_age_seconds"],
            quota_max_age_s=feed["quota_max_age_seconds"],
        )
    ):
        raise ValueError("unverified limit clock")


def _check_evidence(item: dict, kind: str, feed: dict, now: float) -> None:
    gateway = kind == "anthropic"
    if (
        item["source"] != ("gateway-admission" if gateway else "throttle-lanes")
        or (type(item["gateway_up"]) is not bool if gateway else item["gateway_up"] is not None)
        or type(item["quota_stale"]) is not bool
        or (item["quota_stale"] and item["status"] != "Unknown")
        or not isinstance(item["source_status"], str)
        or (item["expires_at"] is not None and _pct(item["expires_at"]) is None)
        or not isinstance(item["limits"], list)
        or not item["limits"]
        or item["kind"] != lane_feed._LANE_KIND_BY_PROVIDER[kind]
    ):
        raise ValueError("invalid lane evidence")
    for limit in item["limits"]:
        _check_limit(limit, kind, item, feed, now)


def _raw_clocks_ok(row: dict) -> bool:
    # The builder treats unparseable clocks as omitted. Explicit invalid values
    # must not inherit report time or erase a reset.
    if any(k in row and lane_feed._ts(row[k]) is None for k in ("sampledAt", "expires_at")):
        return False
    for meter in row.get("meters") or []:
        if not isinstance(meter, dict):
            return False
        windows = meter.get("windows") or {}
        for window in (meter, *windows.values()):
            if isinstance(window, dict) and window.get("resetsAt") is not None:
                if (_pct(window["resetsAt"]) or 0) <= 0:
                    return False
    return True


def overview_rows(
    raw: dict,
    now: float,
    samples: WeekSamples,
    *,
    admission: dict | None = None,
    health: dict | None = None,
) -> list[dict[str, Any]]:
    """One snapshot, never a union of conflicting reads. Only absence enables v1 raw input."""
    if type(raw.get("schema")) is not int or raw["schema"] != 1:
        raise ValueError("unsupported report")
    if "laneFeed" in raw:
        feed = _published_feed(raw, now)
    else:
        rows = [
            row if _raw_clocks_ok(row) else {**row, "status": "unknown"}
            for row in raw["lanes"]
            if isinstance(row, dict)
        ]
        feed = lane_feed.build_lane_feed(
            {**raw, "lanes": rows},
            now=now,
            samples=_readings(raw, samples),
            admission=admission,
            health=health,
        )
    if feed["error"]:
        raise ValueError("uncertified sample clock")
    # Sanitizing a private alias into another identifier is not a safe join.
    ids = {x["id"] for x in raw["lanes"] if isinstance(x, dict) and isinstance(x.get("id"), str)}
    result = []
    for item in feed["lanes"]:
        # Reuse the report identity, not a published label, note or private account field.
        lane_id = item["id"]
        kind = lane_id.partition(":")[0]
        if lane_id != "anthropic:proxy" and (kind == "anthropic" or lane_id not in ids):
            continue
        if kind not in _FAMILY:
            continue
        icon, provider = _PROVIDER[kind]
        if (
            item["provider"] != provider
            or item["family"] != _FAMILY[kind]
            or lane_feed._safe_id(lane_id, "") != lane_id
            or lane_feed._safe_text(lane_id) != lane_id
        ):
            raise ValueError("lane identity mismatch")
        try:
            _check_evidence(item, kind, feed, now)
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            item = {
                "status": "Unknown",
                "source_status": "unknown",
                "reason": "Lane evidence unavailable",
                "limits": [],
            }
        result.append(
            {
                "id": lane_id,
                "kind": kind,
                "icon": icon,
                "provider": provider,
                "family": _FAMILY[kind],
                "identity": lane_feed._report_name(kind, lane_id),
                "plan": lane_feed._safe_text(item.get("plan"), 48),
                "status": item["source_status"],
                "feed": item,
            }
        )
    return result


_Overview = Callable[[dict], list[dict[str, Any]]]


def _read(
    now: float, path: str | None = None, *, overview: _Overview | None = None
) -> dict[str, Any]:
    path = report_path() if path is None else path
    if not path:
        return EMPTY
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # No report (timer not enabled on this host) or a half-written file the
        # writer's atomic mv should have prevented: hide the panel, never raise.
        return EMPTY
    if not isinstance(raw, dict) or not isinstance(raw.get("lanes"), list):
        return EMPTY
    try:
        interval, age, error = _sample_clock(raw, now)
        stale = age is not None and interval is not None and age > interval * _STALE_INTERVALS
        # Keep the original observations for gauges, never the display projection.
        lanes = _lane_rows(raw, stale=stale, error=error, now=now)
    except (AttributeError, TypeError, ValueError, OverflowError, OSError):
        if overview is None:
            raise
        return EMPTY
    snapshot = {
        "lanes": lanes,
        "registry": _registry_rows(raw),
        "api_credits": normalize_api_credits(
            raw.get("apiCredits"), now, report_stale=stale or bool(error)
        ),
        "age_s": age,
        "stale": stale,
        "interval_s": interval,
        "observed_at": datetime.fromtimestamp(now - age, UTC).strftime(_SAMPLE_DISPLAY_FORMAT)
        if age is not None
        else None,
        "next_sample_in_s": max(0, interval - age)
        if interval is not None and age is not None
        else None,
        "error": error,
    }
    if overview is not None:
        try:
            snapshot["overview"] = overview(raw)
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError, OSError):
            snapshot["overview"] = []
            snapshot["error"] = "Lane feed unavailable: invalid or unsupported report."
    return snapshot


def _desktop_row(path: str, now: float) -> dict[str, Any]:
    """Independent weekly-percent contract; never consume Token Plan credits."""
    unknown = {
        "id": "mimo:desktop-subscription",
        "kind": "mimo",
        "plan": "Desktop subscription · weekly quota",
        "status": "unknown",
        "reason": "Desktop weekly report missing, invalid or unavailable",
    }
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _normalize(unknown, False, now)
    if not isinstance(raw, dict) or type(raw.get("schema")) is not int or raw["schema"] != 1:
        return _normalize(unknown, False, now)
    interval, age, error = _sample_clock(raw, now)
    sources = raw.get("lanes")
    if (
        error
        or age is None
        or interval is None
        or not isinstance(sources, list)
        or len(sources) != 1
    ):
        return _normalize(unknown, False, now)
    source = sources[0]
    if (
        not isinstance(source, dict)
        or source.get("id") != unknown["id"]
        or source.get("kind") != "mimo"
        or source.get("status") not in ("ok", "exhausted")
    ):
        return _normalize(unknown, False, now)
    meters = source.get("meters")
    if not isinstance(meters, list) or len(meters) != 1 or not isinstance(meters[0], dict):
        return _normalize(unknown, False, now)
    meter = meters[0]
    remaining, used = _pct(meter.get("remainingPercent")), _pct(meter.get("usedPercent"))
    if (
        meter.get("limitId") != "weekly"
        or meter.get("unit") != "percent"
        or remaining is None
        or used is None
        or not 0 <= remaining <= 100
        or not math.isclose(used + remaining, 100.0, abs_tol=1e-6)
    ):
        return _normalize(unknown, False, now)
    # Only measured percent/reset leave this trust boundary. No allowance,
    # money, window duration or producer-provided arbitrary labels/notes.
    stale = age > interval * _STALE_INTERVALS
    observed = datetime.fromtimestamp(now - age, UTC).strftime(_SAMPLE_DISPLAY_FORMAT)
    status = "ok" if remaining > 0 else "exhausted"
    if stale:
        status = "stale"
    row = _normalize(
        {
            **unknown,
            "status": status,
            "reason": (
                f"{'last sample' if stale else 'sampled'} {observed} · not Token Plan credits"
            ),
            "meters": [
                {
                    "limitId": "weekly",
                    "usedPercent": used,
                    "resetsAt": _epoch(meter.get("resetsAt")),
                }
            ],
        },
        stale,
        now,
        sample_age_s=age,
        sample_interval_s=interval,
    )
    row["meters"][0]["note"] = f"{remaining:g}% weekly remaining"
    row["meters"][0]["remaining"] = f"{remaining:g}%"
    return row


def plan_meter_used_percent(lane_id: str, now: float) -> float | None:
    """Binding used-% of a plan lane's fullest meter, or None without fresh evidence.

    The caller is classifying an upstream response that carries no budget
    headers of its own (a MiMo Token Plan 429) and needs to know whether the
    plan is actually near its allowance. ``None`` is the fail-closed answer and
    it covers every way the evidence can be missing: no lane id, no report, a
    stale report, a lane the probe could not read, or meters without a readable
    percentage.
    """
    return meter_used_percent_in(view(now).get("lanes"), lane_id)


def cached_view() -> dict[str, Any] | None:
    """Last in-memory lane view already computed, or None. Never reads disk.

    Unlike ``view(now)`` this ignores TTL expiry and never triggers ``_read``;
    callers that cannot block on file I/O (e.g. ``health``) use this view.
    """
    return _cache[1] if _cache is not None else None


def cached_view_fresh(now: float) -> dict[str, Any] | None:
    """Cached ``view`` only when it is inside ``view(now)``'s TTL window, else None.

    Pure in-memory read. When non-None, ``view(now)`` returns this exact snapshot
    without touching disk, so meter lookups over it match ``plan_meter_used_percent``.
    """
    if _cache is None or not (0.0 <= now - _cache[0] < TTL_S):
        return None
    return _cache[1]


def meter_used_percent_in(rows: Any, lane_id: str) -> float | None:
    """Pure meter lookup over ``view`` rows (no I/O)."""
    if not lane_id:
        return None
    for lane in rows or []:
        if not isinstance(lane, dict) or str(lane.get("id") or "") != lane_id:
            continue
        if str(lane.get("status") or "unknown") != "ok":
            return None
        pcts = [
            float(meter["used_pct"])
            for meter in lane.get("meters") or []
            if isinstance(meter, dict) and isinstance(meter.get("used_pct"), int | float)
        ]
        # The fullest meter decides: a plan is spent when its tightest window is.
        return max(pcts) if pcts else None
    return None


def view(now: float, *, overview: _Overview | None = None) -> dict[str, Any]:
    """TTL-cached lane view, or one uncached observation plus its overview projection.

    The cache expires on a bounded window, not on ``elapsed < TTL``: with the
    unbounded form a clock that moves BACKWARD (NTP step, a VM restored from
    snapshot, a suspend/resume on a laptop) made ``now - cached`` negative, the
    test passed, and the previously fresh snapshot was served without ever
    re-reading the report — a stale reading that heals itself only once wall
    time catches back up (cross-family review, 18/09/2026). A negative age is
    not freshness; it is a clock we cannot reason about.
    """
    global _cache
    # Never cache a reader-time verdict or expose it to a routing/metrics reader.
    if overview is None and _cache is not None and 0.0 <= now - _cache[0] < TTL_S:
        return _cache[1]
    snapshot = _read(now, overview=overview)
    display = snapshot.get("overview", [])
    # MiMo is sampled by the authenticated browser host, independently of the
    # local lane timer. Reuse the same reader so its own timestamp/cadence,
    # not another provider's successful refresh, decides freshness.
    mimo_path = os.environ.get("THROTTLE_MIMO_REPORT", "").strip()
    if mimo_path:
        mimo = _read(now, mimo_path, overview=overview)
        plan_rows = [
            lane
            for lane in mimo["lanes"]
            if lane["id"] == _MIMO_PLAN_LANE_ID and lane["kind"] == "mimo"
        ]
        if len(plan_rows) != 1:
            plan_rows = [
                _normalize(
                    {
                        "id": _MIMO_PLAN_LANE_ID,
                        "kind": "mimo",
                        "status": "unknown",
                        "reason": "MiMo report missing, malformed or ambiguous",
                    },
                    False,
                    now,
                )
            ]
        # Team seat rows (spec 281), narrowly added beside the plan filter:
        # zero rows keeps legacy individual-only behaviour (a host without
        # Team configuration must not grow a phantom row); more than one is
        # ambiguous and fails closed. A Team failure arrives as the probe's own
        # fail-closed row, so a previously fresh healthy team meter is never
        # silently retained — and the local drop below keeps a stale copy of
        # either mimo row from surviving a report that no longer carries it.
        team_rows = [
            lane
            for lane in mimo["lanes"]
            if lane["id"] == _MIMO_TEAM_LANE_ID and lane["kind"] == "mimo"
        ]
        if len(team_rows) > 1:
            team_rows = [
                _normalize(
                    {
                        "id": _MIMO_TEAM_LANE_ID,
                        "kind": "mimo",
                        "status": "unknown",
                        "reason": "MiMo team report ambiguous",
                    },
                    False,
                    now,
                )
            ]
        # B seat rows (per-assigned-seat catalog) beside the owner row: zero
        # rows keeps the spec-281 shape, one renders its own independent
        # allowance, more than one is ambiguous and fails closed. Never summed
        # with any sibling row, and a failed B read replaces the healthy meter.
        team_b_rows = [
            lane
            for lane in mimo["lanes"]
            if lane["id"] == _MIMO_TEAM_B_LANE_ID and lane["kind"] == "mimo"
        ]
        if len(team_b_rows) > 1:
            team_b_rows = [
                _normalize(
                    {
                        "id": _MIMO_TEAM_B_LANE_ID,
                        "kind": "mimo",
                        "status": "unknown",
                        "reason": "MiMo team B report ambiguous",
                    },
                    False,
                    now,
                )
            ]
        ids = {_MIMO_PLAN_LANE_ID, _MIMO_TEAM_LANE_ID, _MIMO_TEAM_B_LANE_ID}
        selected = plan_rows + team_rows + team_b_rows
        snapshot = {
            **snapshot,
            "lanes": [x for x in snapshot["lanes"] if x["id"] not in ids] + selected,
        }
        if overview is not None:
            # A missing or ambiguous independent report must not reveal the main file's copy.
            by_id = {x["id"]: x for x in mimo.get("overview", [])}
            display = [x for x in display if x["id"] not in ids]
            for row in selected:
                if row["status"] == "unknown" and row["sample_age_s"] is None:
                    display.append(row)
                elif row["id"] in by_id:
                    display.append(by_id[row["id"]])
    desktop_path = os.environ.get("THROTTLE_MIMO_DESKTOP_REPORT", "").strip()
    if desktop_path:
        desktop = _desktop_row(desktop_path, now)
        snapshot = {
            **snapshot,
            "lanes": [
                lane for lane in snapshot["lanes"] if lane["id"] != "mimo:desktop-subscription"
            ]
            + [desktop],
        }
        display = [x for x in display if x["id"] != desktop["id"]] + [desktop]
    if overview is not None:
        return {**snapshot, "overview": display}
    _cache = (now, snapshot)
    return snapshot
