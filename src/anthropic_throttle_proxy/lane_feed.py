"""One lane quota/status contract shared by the page and stdlib CLIs (`lane-health`).

Pure standard library only, with no relative imports and no file/network/clock I/O:
callers pass `now` (Unix epoch seconds) and any local gateway payloads. Loadable as
`anthropic_throttle_proxy.lane_feed` or by file path from a stdlib-only Python process
without `aiohttp` (NixOS `lane-health`).

Written into `$XDG_RUNTIME_DIR/throttle-lanes.json` under additive top-level key
`laneFeed` (`schema: "lane-feed/1"`), leaving outer `schema: 1` and legacy `lanes[]`
untouched for old readers.
"""

from __future__ import annotations

import copy
import math
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

SCHEMA = "lane-feed/1"
STATUS_WORDS = ("Open", "Low", "Closed", "Unknown")
STATUS_SHAPES = {"Open": "circle", "Low": "triangle", "Closed": "square", "Unknown": "diamond"}

# Display-only Low line; never an enforcement threshold.
LOW_USED_PERCENT = 90.0
# lanes.py _STALE_INTERVALS: one missed tick tolerated, strict `>` is stale.
STALE_INTERVALS = 2.0
# accounts.py ENDPOINT_STALE_MAX_S: gateway quota observation ceiling.
QUOTA_MAX_AGE_S = 1800.0
# presentation.py _REFUSING_STATUSES.
REFUSING_STATUSES = frozenset({"exhausted", "rejected", "refused", "locked", "token expired"})
# overview.py RATE_WINDOW_S / RATE_MIN_SPAN_S.
RATE_WINDOW_S = 3 * 3600.0
RATE_MIN_SPAN_S = 10 * 60.0
# usage_allocator.py DEFAULT_RATE_WINDOW_S / DEFAULT_RATE_MARGIN.
DEFAULT_RATE_WINDOW_S = 1800.0
RATE_MARGIN = 0.1

_FAMILIES = {
    "anthropic": "anthropic",
    "claude": "anthropic",
    "codex": "openai",
    "copilot": "github",
    "groq": "openai",
    "deepinfra": "chinese-frontier",
    "kimi": "chinese-frontier",
    "minimax": "chinese-frontier",
    "zai": "chinese-frontier",
    "deepseek": "chinese-frontier",
    "mimo": "chinese-frontier",
}
_PROVIDER_NAMES = {
    "anthropic": "Anthropic",
    "claude": "Anthropic",
    "codex": "Codex",
    "zai": "Z.AI",
    "deepseek": "DeepSeek",
    "mimo": "MiMo",
    "copilot": "Copilot",
    "groq": "Groq",
    "deepinfra": "DeepInfra",
    "kimi": "Kimi",
    "minimax": "MiniMax",
}
_LANE_KIND_BY_PROVIDER = {
    "anthropic": "subscription",
    "claude": "subscription",
    "codex": "subscription",
    "copilot": "subscription",
    "zai": "subscription",
    "kimi": "subscription",
    "minimax": "subscription",
    "mimo": "subscription",
    "deepseek": "prepaid",
    "deepinfra": "prepaid",
    "groq": "unmetered",
}
_LANE_KINDS = frozenset({"subscription", "credits", "prepaid", "unmetered"})
_UNITS = frozenset({"percent", "credits", "requests", "money", "boolean"})

# Fixed lane order (DIRECTION fixed order; now.json decision lane_order).
_FIXED_LANE_ORDER = (
    "anthropic:proxy",
    "codex:a",
    "codex:b",
    "codex:c",
    "copilot:personal",
    "deepseek:plan",
    "kimi:plan",
    "minimax:plan",
    "zai:plan",
)
_WINDOW_MINS = {"5h": 300.0, "7d": 10080.0}
_WINDOW_LABELS = {300: "5-hour", 10080: "7-day", 43200: "Month"}
_COPILOT_LABELS = {
    "premium_interactions": "Premium interactions",
    "chat": "Chat",
    "completions": "Completions",
}

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_HOME_RE = re.compile(r"/(?:home|Users)/[^/\s]+")
_NIXSTORE_RE = re.compile(r"/nix/store/[a-z0-9]+-[^\s/]+")
_SECRET_RE = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{6,}|Bearer\s+\S+)", re.IGNORECASE)
_HEX_RE = re.compile(r"\b[0-9a-fA-F]{8}\b|\b[0-9a-fA-F]{40,64}\b")


def _num(value: Any) -> float | None:
    """Finite float or None; bools and unrepresentable numbers are not readings."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except (OverflowError, ValueError):
        return None


def _clean(value: float | None) -> int | float | None:
    if value is None:
        return None
    return int(value) if value.is_integer() else round(value, 6)


def _ts(value: Any) -> float | None:
    """Epoch seconds from an epoch number or timezone-aware RFC 3339 string."""
    n = _num(value)
    if n is not None:
        return n if n > 0 else None
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    ts = dt.astimezone(UTC).timestamp()
    return ts if ts > 0 else None


def _safe_text(value: Any, limit: int = 200) -> str:
    """Single-line printable text with emails, tokens, store/home paths and hashes masked."""
    raw = str(value or "")
    for ch in ("\x00", "\r", "\n", "\t"):
        raw = raw.replace(ch, " ")
    raw = _EMAIL_RE.sub("[email]", raw)
    raw = _SECRET_RE.sub("[secret]", raw)
    raw = _NIXSTORE_RE.sub("[store-path]", raw)
    raw = _HOME_RE.sub("[home]", raw)
    raw = _HEX_RE.sub("[id]", raw)
    return " ".join(raw.split())[:limit]


def _safe_id(value: Any, fallback: str, limit: int = 80, *, colon: bool = True) -> str:
    base = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-"
    allowed = base + (":" if colon else "")
    raw = "".join(ch for ch in str(value or "") if ch in allowed)[:limit]
    return raw or fallback


def _lane_sort_key(lane_id: str) -> tuple[int, int, str]:
    if lane_id in _FIXED_LANE_ORDER:
        return (0, _FIXED_LANE_ORDER.index(lane_id), lane_id)
    return (1, 0, lane_id)


def _no_rate(reason: str) -> dict[str, Any]:
    return {"per_hour": None, "lookback_seconds": None, "basis": None, "reason": reason}


def _no_forecast(reason: str) -> dict[str, Any]:
    return {"at": None, "before_reset": False, "reason": reason}


def _rate(per_hour: float | None, lookback: float | None, basis: str | None, reason: str):
    if per_hour is None:
        return _no_rate(reason)
    return {
        "per_hour": _clean(per_hour),
        "lookback_seconds": _clean(lookback) if lookback is not None else None,
        "basis": basis,
        "reason": reason,
    }


def sample_rate(
    samples: Sequence[Sequence[float]],
    *,
    observed_at: float,
    window_s: float = RATE_WINDOW_S,
    min_span_s: float = RATE_MIN_SPAN_S,
) -> dict[str, Any]:
    """Measured burn slope in limit units/hour over `(t, used[, reset])` samples.

    Only samples with `t <= observed_at` inside `window_s` before `observed_at`, after
    the last decrease/reset change. Needs >= 2 points spanning >= `min_span_s`. A flat
    or falling series gives a real `0.0` per hour (`None` always means unmeasured).
    `lookback_seconds` is the exact span `t_last - t_first` of the points used.
    """
    pts: list[tuple[float, float, float | None]] = []
    for row in samples or ():
        if isinstance(row, str | bytes) or not isinstance(row, Sequence) or len(row) < 2:
            continue
        t, u = _num(row[0]), _num(row[1])
        if t is None or u is None or t > observed_at or t < observed_at - window_s:
            continue
        r = _num(row[2]) if len(row) >= 3 else None
        if not pts or t > pts[-1][0]:
            pts.append((t, u, r))
    start = 0
    for i in range(1, len(pts)):
        changed_reset = pts[i][2] is not None and pts[i][2] != pts[i - 1][2]
        if pts[i][1] < pts[i - 1][1] or changed_reset:
            start = i
    pts = pts[start:]
    if len(pts) < 2 or pts[-1][0] - pts[0][0] < min_span_s:
        return _no_rate("too few measured samples spanning the minimum look-back")
    (t0, u0, _), (t1, u1, _) = pts[0], pts[-1]
    span = t1 - t0
    per_hour = max(0.0, (u1 - u0) / (span / 3600.0))
    return _rate(per_hour, span, "observed", f"slope over {int(round(span))} s up to observed_at")


def _pace_ratio(
    used_pct: float | None, reset_at: float | None, window_s: float | None, obs: float | None
):
    if used_pct is None or reset_at is None or window_s is None or window_s <= 0 or obs is None:
        return None
    elapsed = 1.0 - (reset_at - obs) / window_s
    return round((used_pct / 100.0) / elapsed, 2) if 0 < elapsed <= 1 else None


def _window_meta(meter: Mapping[str, Any], limit_id: str) -> tuple[dict | None, str, float | None]:
    mins = _num(meter.get("windowMins"))
    if mins is None or mins <= 0:
        mins = _WINDOW_MINS.get(limit_id)
    if mins is None or mins <= 0:
        return None, limit_id, None
    secs = mins * 60.0
    return {"seconds": _clean(secs)}, _WINDOW_LABELS.get(int(round(mins)), limit_id), secs


def _reset_epoch(raw: Any, now: float) -> dict[str, Any]:
    at = _num(raw)
    if at is None or at <= 0:
        return {"kind": "none"}
    return {"kind": "exact", "at": _clean(at), "passed": at <= now}


def _date_reset(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, str):
        return {"kind": "none"}
    text = raw.strip()
    try:
        parsed = datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return {"kind": "none"}
    return (
        {"kind": "date only", "date": text}
        if parsed.strftime("%Y-%m-%d") == text
        else {"kind": "none"}
    )


def _lim(
    lid: str,
    label: str,
    *,
    kind: str = "window",
    unit: str = "percent",
    used: float | None = None,
    total: float | None = 100,
    used_pct: float | None = None,
    obs: float | None = None,
    src_kind: str = "lane-report",
    src_ref: str = "",
) -> dict[str, Any]:
    return {
        "id": lid,
        "label": _safe_text(label, 48),
        "kind": kind,
        "unit": unit if unit in _UNITS else "percent",
        "used": _clean(used),
        "total": _clean(total),
        "used_percent": _clean(used_pct),
        "balance": None,
        "window": None,
        "reset": {"kind": "none"},
        "rate": _no_rate("no measured burn rate for this limit"),
        "forecast_end": _no_forecast("burn rate not measured"),
        "observed_at": obs,
        "pace_ratio": None,
        "unlimited": False,
        "note": "",
        "source": {"kind": src_kind, "ref": src_ref},
    }


def _project(
    lim: dict[str, Any],
    rate: dict[str, Any],
    *,
    reset_at: float | None,
    window_s: float | None,
    fc_at: float | None = None,
) -> None:
    lim["rate"] = rate
    used, total = _num(lim.get("used")), _num(lim.get("total"))
    per_hour, obs = _num(rate.get("per_hour")), _num(lim.get("observed_at"))
    if fc_at is None and per_hour and per_hour > 0 and obs is not None and used is not None:
        if total is not None and used < total:
            fc_at = obs + ((total - used) / per_hour) * 3600.0
    if fc_at is not None and obs is not None:
        before = reset_at is not None and fc_at < reset_at
        lim["forecast_end"] = {
            "at": round(fc_at, 3),
            "before_reset": before,
            "reason": "projected run-out before reset" if before else "projected after reset",
        }
    else:
        why = (
            "already at full allowance; next return is reset"
            if used is not None and total is not None and used >= total
            else "no positive measured burn rate or observation clock"
        )
        lim["forecast_end"] = _no_forecast(why)
    lim["pace_ratio"] = _pace_ratio(lim.get("used_percent"), reset_at, window_s, obs)


def _meter_limit(
    meter: Mapping[str, Any],
    *,
    lid: str,
    lane_obs: float | None,
    now: float,
    ref: str,
    samples: Sequence[Sequence[float]] | None,
) -> dict[str, Any]:
    allowance = _num(meter.get("allowance"))
    current = _num(meter.get("current"))
    pct_raw = _num(meter.get("usedPercent"))
    window, label, window_s = _window_meta(meter, str(meter.get("limitId") or lid))
    reset = _reset_epoch(meter.get("resetsAt"), now)
    reset_at = _num(reset.get("at"))

    if allowance is not None and allowance > 0 and current is not None and current >= 0:
        unit, used, total = "credits", current, allowance
        pct_ratio = pct_raw if pct_raw is not None else (current / allowance) * 100.0
        note = f"allowance {allowance:g} credits, {current:g} credits used"
    else:
        unit, used, total = "percent", pct_raw, 100.0
        pct_ratio = pct_raw
        note = "" if pct_raw is not None else "usage percent not reported for this window"

    lim = _lim(
        lid, label, unit=unit, used=used, total=total, used_pct=pct_ratio, obs=lane_obs, src_ref=ref
    )
    lim["window"], lim["reset"], lim["note"] = window, reset, note
    if samples is not None and lane_obs is not None:
        rate = sample_rate(samples, observed_at=lane_obs)
    elif samples is not None:
        rate = _no_rate("observation clock missing; burn rate unmeasured")
    else:
        rate = _no_rate("no measured rate series supplied; window pace is not burn rate")
    _project(lim, rate, reset_at=reset_at, window_s=window_s)
    return lim


def _window_limits(
    lane: Mapping[str, Any],
    *,
    lane_obs: float | None,
    now: float,
    index: int,
    samples: Mapping[str, Sequence[Sequence[float]]] | None,
) -> list[dict[str, Any]]:
    meters = lane.get("meters")
    if not isinstance(meters, list):
        return []
    lane_id, out = str(lane.get("id") or ""), []
    for idx, meter in enumerate(meters):
        if not isinstance(meter, Mapping):
            continue
        base_id = _safe_id(meter.get("limitId"), "meter", 48, colon=False)
        ref = f"/lanes/{index}/meters/{idx}"
        key = f"{lane_id}:{base_id}"
        out.append(
            _meter_limit(
                meter,
                lid=base_id,
                lane_obs=lane_obs,
                now=now,
                ref=ref,
                samples=samples.get(key) if samples else None,
            )
        )
        # Surface a distinct nested window (e.g. secondary 5h beside primary 7d) not
        # already represented by the flat binding fields; never duplicate it.
        windows = meter.get("windows")
        if not isinstance(windows, Mapping):
            continue
        numeric_windows = [
            (k, v)
            for k, v in windows.items()
            if isinstance(v, Mapping) and _num(v.get("usedPercent")) is not None
        ]
        if len(numeric_windows) < 2:
            continue
        for wkey, wval in numeric_windows:
            if wval.get("usedPercent") == meter.get("usedPercent") and wval.get(
                "resetsAt"
            ) == meter.get("resetsAt"):
                continue
            sub_id = _safe_id(f"{base_id}:{wkey}", f"{base_id}-w", 64)
            sub_key = f"{lane_id}:{sub_id}"
            out.append(
                _meter_limit(
                    wval,
                    lid=sub_id,
                    lane_obs=lane_obs,
                    now=now,
                    ref=ref,
                    samples=samples.get(sub_key) if samples else None,
                )
            )
    return out


def _copilot_limits(
    lane: Mapping[str, Any], *, lane_obs: float | None, index: int
) -> list[dict[str, Any]]:
    quotas = lane.get("quotas")
    if not isinstance(quotas, Mapping):
        return []
    reset = _date_reset(lane.get("quotaResetDate"))
    out = []
    for qkey, quota in quotas.items():
        if not isinstance(quota, Mapping):
            continue
        qid = _safe_id(qkey, "quota", 48, colon=False)
        label = _COPILOT_LABELS.get(str(qkey), _safe_text(str(qkey).replace("_", " ").title(), 48))
        ref = f"/lanes/{index}/quotas/{qid}"
        if quota.get("unlimited") is True:
            lim = _lim(
                qid,
                label,
                kind="unlimited",
                used=None,
                total=None,
                used_pct=None,
                obs=lane_obs,
                src_ref=ref,
            )
            lim["unlimited"] = True
            lim["note"] = "Unlimited feature; no usage cap to fill"
            lim["rate"] = _no_rate("not applicable to an unlimited feature")
            lim["forecast_end"] = _no_forecast("not applicable to an unlimited feature")
            out.append(lim)
            continue
        remaining = _num(quota.get("percentRemaining"))
        used = round(100.0 - remaining, 4) if remaining is not None else None
        lim = _lim(
            qid,
            label,
            kind="quota",
            used=used,
            total=100.0,
            used_pct=used,
            obs=lane_obs,
            src_ref=ref,
        )
        lim["reset"] = reset
        entitlement = _num(quota.get("entitlement"))
        lim["note"] = f"entitlement {entitlement:g} per cycle" if entitlement else ""
        _project(
            lim, _no_rate("no measured rate series for this quota"), reset_at=None, window_s=None
        )
        out.append(lim)
    return out


def _balance_limit(lane: Mapping[str, Any], *, lane_obs: float | None) -> dict[str, Any] | None:
    raw = lane.get("balance")
    if not isinstance(raw, Mapping):
        return None
    total = raw.get("total")
    if isinstance(total, str):
        try:
            total = float(total)
        except ValueError:
            return None
    bal = _num(total)
    if bal is None:
        return None
    currency = _safe_text(str(raw.get("currency") or "USD").upper(), 8)
    lim = _lim(
        "balance",
        "Balance",
        kind="prepaid",
        unit="money",
        used=None,
        total=None,
        used_pct=None,
        obs=lane_obs,
        src_ref="/balance",
    )
    lim["balance"] = _clean(bal)
    lim["note"] = f"balance {currency} {bal:.2f}; usage share not metered"
    lim["rate"] = _no_rate("not applicable to prepaid balance without a window")
    lim["forecast_end"] = _no_forecast("no usage window or spend ceiling reported")
    return lim


def _placeholder_limit(lane_kind: str, *, lane_obs: float | None, ref: str) -> dict[str, Any]:
    if lane_kind == "prepaid":
        lim = _lim(
            "prepaid_balance",
            "Prepaid balance",
            kind="prepaid",
            unit="money",
            used=None,
            total=None,
            used_pct=None,
            obs=lane_obs,
            src_ref=ref,
        )
        lim["note"] = "prepaid balance not reported as a number"
        lim["rate"] = _no_rate("not applicable to prepaid balance")
        lim["forecast_end"] = _no_forecast("no prepaid usage window reported")
    else:
        lim = _lim(
            "unreported",
            "Quota limits",
            kind="unreported",
            used=None,
            total=100.0,
            used_pct=None,
            obs=lane_obs,
            src_ref=ref,
        )
        lim["note"] = "Usage share not reported for this account"
        lim["rate"] = _no_rate("no usage reading reported")
        lim["forecast_end"] = _no_forecast("no usage reading reported")
    return lim


def _law_ahead(util: float | None, burn: float | None, reset_at: float | None, now: float) -> bool:
    """usage_allocator remaining law: burn > sustainable remaining cap * (1 + margin)."""
    if util is None or burn is None or reset_at is None or reset_at <= now:
        return False
    cap = round(max(0.0, 1.0 - util) / ((reset_at - now) / 3600.0), 6)
    return round(burn - cap * (1.0 + RATE_MARGIN), 6) > 0


def _anthropic_lane(
    *, admission: Mapping[str, Any] | None, health: Mapping[str, Any] | None, now: float
) -> dict[str, Any]:
    """Hydrate `anthropic:proxy` from local gateway admission + health (in-memory reads).

    Uses the first `weekly_pacing.accounts[]` row, as `now.json` does; multi-account
    Anthropic ids are a later slice (never join on email or private label).
    """
    desktop_up = isinstance(health, Mapping) and isinstance(admission, Mapping)
    wp = admission.get("weekly_pacing") if isinstance(admission, Mapping) else None
    accounts = wp.get("accounts") if isinstance(wp, Mapping) else None
    acc = (
        accounts[0]
        if isinstance(accounts, list) and accounts and isinstance(accounts[0], Mapping)
        else {}
    )
    util_7d, burn = _num(acc.get("util_7d")), _num(acc.get("burn_per_h"))
    u_pct = round(util_7d * 100.0, 4) if util_7d is not None else None
    reset_7d, obs_7d = _num(acc.get("reset_7d")), _ts(acc.get("observed_at"))
    wait_s = _num(acc.get("wait_s"))
    lookback = wait_s if wait_s is not None and wait_s > 0 else DEFAULT_RATE_WINDOW_S
    reset_ok = reset_7d is not None and reset_7d > now

    lim7 = _lim(
        "7d",
        "7-day",
        used=u_pct,
        total=100.0,
        used_pct=u_pct,
        obs=obs_7d,
        src_kind="gateway-admission",
        src_ref="/weekly_pacing/accounts/0",
    )
    lim7["window"] = {"seconds": 7 * 86400}
    lim7["reset"] = _reset_epoch(reset_7d, now)
    rate7 = (
        _rate(
            burn * 100.0,
            lookback,
            "gateway-burn",
            "gateway burn_per_h x 100 (window-fraction/h to percentage points/h)",
        )
        if burn is not None and burn >= 0
        else _no_rate("gateway burn rate not measured")
    )
    fc7 = None
    if (
        obs_7d is not None
        and burn
        and burn > 0
        and util_7d is not None
        and u_pct < 100
        and reset_ok
    ):
        fc7 = obs_7d + (1.0 - util_7d) / burn * 3600.0
    _project(lim7, rate7, reset_at=reset_7d if reset_ok else None, window_s=7 * 86400.0, fc_at=fc7)
    mode = _safe_text((wp or {}).get("mode") or "unknown", 24)
    lim7["note"] = (
        "weekly pacing mode off; burn and cap are display values, not an enforced cap"
        if mode == "off"
        else f"weekly pacing mode: {mode}"
    )

    util_5h = _num(acc.get("util_5h"))
    if util_5h is None and isinstance(wp, Mapping):
        util_5h = _num(wp.get("util_5h"))
    if util_5h is not None:
        u5_pct, reset_5h = round(util_5h * 100.0, 4), _num(acc.get("reset_5h"))
        lim5 = _lim(
            "5h",
            "5-hour",
            used=u5_pct,
            total=100.0,
            used_pct=u5_pct,
            obs=_ts(acc.get("observed_5h_at")) or obs_7d,
            src_kind="gateway-admission",
            src_ref="/weekly_pacing/accounts/0",
        )
        lim5["window"] = {"seconds": 5 * 3600}
        lim5["reset"] = _reset_epoch(reset_5h, now)
        _project(
            lim5,
            _no_rate("5-hour burn rate not published in admission"),
            reset_at=reset_5h if reset_5h and reset_5h > now else None,
            window_s=5 * 3600.0,
        )
    else:
        lim5 = _lim(
            "5h",
            "5-hour",
            kind="unreported",
            used=None,
            total=100.0,
            used_pct=None,
            obs=None,
            src_kind="gateway-admission",
            src_ref="/weekly_pacing",
        )
        lim5["window"] = {"seconds": 5 * 3600}
        lim5["note"] = "5-hour usage not reported by the gateway"
        lim5["rate"] = _no_rate("no rate without a 5-hour usage reading")
        lim5["forecast_end"] = _no_forecast("no forecast: 5-hour usage reading is missing")

    has_7d = bool(acc) and util_7d is not None
    return {
        "id": "anthropic:proxy",
        "name": "Claude",
        "provider": "Anthropic",
        "family": "anthropic",
        "kind": "subscription",
        "plan": None,
        "status": "Unknown",
        "status_shape": "diamond",
        "reason": "",
        "source_note": "",
        "source_status": "ok" if has_7d else "unknown",
        "observed_at": obs_7d,
        "expires_at": None,
        "gateway_up": desktop_up,
        "quota_stale": bool(acc.get("stale")),
        "law": ({"util": util_7d, "burn_per_h": burn} if has_7d else None),
        "source": "gateway-admission",
        "limits": _sort_limits([lim7, lim5]),
    }


def _report_name(raw_kind: str, lane_id: str) -> str:
    if raw_kind in ("anthropic", "claude"):
        suffix = lane_id.rsplit(":", 1)[1] if ":" in lane_id else "proxy"
        tag = "".join(ch for ch in suffix.lower() if ch in "abcdefghijklmnopqrstuvwxyz0123456789")[
            :12
        ]
        return "Claude" if tag in ("proxy", "default") else f"Claude · {tag}"
    provider = _PROVIDER_NAMES.get(raw_kind, _safe_text(raw_kind.title() or "Provider", 32))
    suffix_raw = lane_id.rsplit(":", 1)[1] if ":" in lane_id else ""
    suffix = "".join(
        ch for ch in suffix_raw.lower() if ch in "abcdefghijklmnopqrstuvwxyz0123456789"
    )[:12]
    if raw_kind == "codex":
        return "GPT" if suffix in ("", "a") else f"GPT · {suffix}"
    if raw_kind == "copilot":
        return "Copilot" if suffix in ("", "personal") else f"Copilot · {suffix}"
    if raw_kind == "mimo":
        if suffix_raw == "desktop-subscription":
            return "MiMo Desktop"
        if suffix_raw == "team-owner":
            return "MiMo Team"
        if suffix_raw.startswith("team-"):
            tag = "".join(ch for ch in suffix_raw[5:].upper() if ch.isalnum())[:4]
            return f"MiMo Team {tag}" if tag else "MiMo Team"
        return "MiMo"
    return provider


def _sort_limits(limits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def key(lim: Mapping[str, Any]) -> tuple[bool, float, str]:
        pct = _num(lim.get("used_percent"))
        return (pct is None, -(pct or 0.0), str(lim.get("id") or ""))

    return sorted(limits, key=key)


def _plan_label(raw: Mapping[str, Any]) -> str | None:
    meters = raw.get("meters")
    if isinstance(meters, list):
        for m in meters:
            if (
                isinstance(m, Mapping)
                and isinstance(m.get("planType"), str)
                and m["planType"].strip()
            ):
                return _safe_text(m["planType"].strip(), 48)
    plan = raw.get("plan")
    return _safe_text(plan.strip(), 48) if isinstance(plan, str) and plan.strip() else None


def _report_lane(
    raw: Mapping[str, Any],
    *,
    index: int,
    report_obs: float | None,
    now: float,
    samples: Mapping[str, Sequence[Sequence[float]]] | None,
) -> dict[str, Any]:
    lane_id = _safe_id(raw.get("id"), f"lane-{index}")
    raw_kind = str(raw.get("kind") or "").strip().lower()
    source_status = str(raw.get("status") or "unknown").strip().lower() or "unknown"
    lane_obs = (_ts(raw.get("sampledAt")) if "sampledAt" in raw else None) or report_obs
    explicit_kind = raw.get("billing_kind")
    lane_kind = (
        str(explicit_kind)
        if explicit_kind in _LANE_KINDS
        else _LANE_KIND_BY_PROVIDER.get(raw_kind, "unmetered")
    )
    provider = _PROVIDER_NAMES.get(raw_kind, _safe_text(raw_kind.title() or "Provider", 32))

    limits = _window_limits(lane=raw, lane_obs=lane_obs, now=now, index=index, samples=samples)
    if not limits:
        limits = _copilot_limits(raw, lane_obs=lane_obs, index=index)
    if not limits:
        bal = _balance_limit(raw, lane_obs=lane_obs)
        if bal is not None:
            limits = [bal]
    if not limits:
        limits = [_placeholder_limit(lane_kind, lane_obs=lane_obs, ref=f"/lanes/{index}")]

    reason = _safe_text(raw.get("reason") or "")
    return {
        "id": lane_id,
        "name": _report_name(raw_kind, lane_id),
        "provider": provider,
        "family": _FAMILIES.get(raw_kind, _safe_text(raw_kind or "other", 32)),
        "kind": lane_kind,
        "plan": _plan_label(raw),
        "status": "Unknown",
        "status_shape": "diamond",
        "reason": reason,
        "source_note": reason,
        "source_status": source_status,
        "observed_at": lane_obs,
        "expires_at": _ts(raw.get("expires_at")),
        "gateway_up": None,
        "quota_stale": source_status == "stale",
        "law": None,
        "source": "throttle-lanes",
        "limits": _sort_limits(limits),
    }


def _limit_clock_ok(
    lim: Mapping[str, Any], *, now: float, max_age_s: float, quota_max_age_s: float
) -> bool:
    obs = _num(lim.get("observed_at"))
    if obs is None:
        return False
    src = lim.get("source") if isinstance(lim.get("source"), Mapping) else {}
    bound = quota_max_age_s if src.get("kind") == "gateway-admission" else max_age_s
    return 0 <= (now - obs) <= bound


def _evaluate_lane(
    lane: dict[str, Any],
    *,
    now: float,
    now_ok: bool,
    feed_fresh: bool,
    max_age_s: float | None,
    quota_max_age_s: float,
) -> None:
    src_status = str(lane.get("source_status") or "unknown").strip().lower()
    obs, expires_at = _num(lane.get("observed_at")), _num(lane.get("expires_at"))

    stale: list[str] = []
    is_gateway = lane.get("gateway_up") is not None
    age_bound = quota_max_age_s if is_gateway else max_age_s
    if not is_gateway and (not now_ok or max_age_s is None or not feed_fresh):
        stale.append("lane feed is older than its maximum age or has an invalid clock")
    if obs is None:
        stale.append("lane observation time is missing or invalid")
    elif not now_ok or age_bound is None or not (0 <= now - obs <= age_bound):
        stale.append("lane observation is older than its maximum age")
    if is_gateway:  # gateway-sourced lane (Claude) has its own live gateway clock, not the file's
        if lane.get("gateway_up") is not True:
            stale.append("local gateway health or admission is unreachable")
        if lane.get("quota_stale") is True:
            stale.append("gateway marks quota reading stale")
    if now_ok and expires_at is not None and now > expires_at:
        stale.append("lane observation has passed its expiry time")
    if src_status == "stale":
        stale.append("source marks the lane stale")

    # A sample taken before a reset that has already elapsed describes the previous window.
    for lim in lane["limits"]:
        reset, obs_lim = lim.get("reset") or {}, _num(lim.get("observed_at"))
        obs_clock = obs_lim if obs_lim is not None else obs
        if now_ok and reset.get("kind") == "exact":
            at = _num(reset.get("at"))
            if at is not None and at <= now:
                if obs_clock is None or obs_clock < at:
                    reset["passed"] = True
                    stale.append("window reset passed after the observation; new sample needed")
                else:
                    reset["passed"] = False

    lane_stale = bool(stale) or not now_ok
    projected_past = False
    for lim in lane["limits"]:
        ok = (
            not lane_stale
            and max_age_s is not None
            and _limit_clock_ok(lim, now=now, max_age_s=max_age_s, quota_max_age_s=quota_max_age_s)
        )
        reset, window = lim.get("reset") or {}, lim.get("window") or {}
        lim["pace_ratio"] = (
            _pace_ratio(
                _num(lim.get("used_percent")),
                _num(reset.get("at")),
                _num(window.get("seconds")),
                _num(lim.get("observed_at")),
            )
            if ok and not lim.get("unlimited")
            else None
        )
        fc = lim.get("forecast_end") or {}
        fc_at = _num(fc.get("at"))
        used, total = _num(lim.get("used")), _num(lim.get("total"))
        if not ok or lim.get("unlimited"):
            lim["forecast_end"] = _no_forecast("forecast suppressed: reading is stale or unclocked")
        elif fc_at is None or used is None or total is None or used >= total:
            lim["forecast_end"] = _no_forecast(str(fc.get("reason") or "no supported forecast"))
        elif fc_at <= now:
            projected_past = True
            lim["forecast_end"] = _no_forecast("projected run-out has passed; new reading needed")
        else:
            reset_at = _num(reset.get("at")) if reset.get("kind") == "exact" else None
            before = reset_at is not None and fc_at < reset_at
            lim["forecast_end"] = {
                "at": round(fc_at, 3),
                "before_reset": before,
                "reason": "projected run-out before reset" if before else "projected after reset",
            }

    word, reason = _decide_status(
        lane,
        lane_stale=lane_stale,
        stale_reason=stale[0] if stale else "",
        src_status=src_status,
        now=now if now_ok else 0.0,
        projected_past=projected_past,
    )
    lane["status"] = word
    lane["status_shape"] = STATUS_SHAPES[word]
    lane["reason"] = _safe_text(reason, 200)


def _decide_status(
    lane: Mapping[str, Any],
    *,
    lane_stale: bool,
    stale_reason: str,
    src_status: str,
    now: float,
    projected_past: bool,
) -> tuple[str, str]:
    """The ONE ordered status rule (first match wins). Shared by all readers."""
    note = str(lane.get("source_note") or "")
    if lane_stale or src_status == "stale":
        detail = stale_reason or "observation is stale or uncertified"
        return "Unknown", f"{detail} ({note})" if note else detail
    if projected_past:
        return "Unknown", "projected run-out precedes the current clock; needs a fresh reading"
    if src_status in REFUSING_STATUSES:
        return "Closed", note or f"source reports {src_status}"
    if src_status != "ok":
        return "Unknown", note or f"source status is {src_status}, not a reading"

    limits = [lim for lim in lane["limits"] if not lim.get("unlimited")]
    unlimited = [lim for lim in lane["limits"] if lim.get("unlimited")]
    if unlimited:
        names = ", ".join(str(lim.get("label") or lim.get("id")) for lim in unlimited)
        fullest = _fullest_text(limits)
        return "Open", f"{names} unlimited keep serving" + (f"; {fullest}" if fullest else "")
    if any(
        (_num(lim.get("balance")) or 0.0) <= 0 for lim in limits if lim.get("balance") is not None
    ):
        return "Closed", "prepaid balance is zero or below"

    full = [
        lim
        for lim in limits
        if _num(lim.get("used")) is not None
        and _num(lim.get("total")) is not None
        and (_num(lim.get("total")) or 0) > 0
        and (_num(lim.get("used")) or 0) >= (_num(lim.get("total")) or 1)
    ]
    if full:
        return "Closed", _full_reason(full, now)

    # Positive money balance is live headroom even without a usage percentage
    # (presentation._meter_has_headroom / lanes._capacity_verdict).
    positive_balance = next(
        (
            lim
            for lim in limits
            if _num(lim.get("balance")) is not None and (_num(lim.get("balance")) or 0) > 0
        ),
        None,
    )
    if positive_balance is not None:
        return "Open", str(positive_balance.get("note") or "positive prepaid balance")

    numeric = [lim for lim in limits if _num(lim.get("used")) is not None]
    if not numeric:
        if lane.get("kind") == "unmetered":
            return "Open", note or "unmetered lane reported open by source"
        return "Unknown", note or "no numeric usage meter reported"

    pcts = [p for lim in numeric if (p := _num(lim.get("used_percent"))) is not None]
    max_pct = max(pcts) if pcts else 0.0
    law = lane.get("law") if isinstance(lane.get("law"), Mapping) else None
    law_ahead = False
    if law:
        reset_7d = next(
            (
                _num((lim.get("reset") or {}).get("at"))
                for lim in limits
                if lim.get("id") == "7d" and (lim.get("reset") or {}).get("kind") == "exact"
            ),
            None,
        )
        law_ahead = _law_ahead(_num(law.get("util")), _num(law.get("burn_per_h")), reset_7d, now)
    early_fc = any(
        (lim.get("forecast_end") or {}).get("at") is not None
        and (lim.get("forecast_end") or {}).get("before_reset") is True
        for lim in limits
    )
    if max_pct >= LOW_USED_PERCENT or law_ahead or early_fc:
        why = []
        if max_pct >= LOW_USED_PERCENT:
            why.append(f"fullest limit {max_pct:g}% used (>= {LOW_USED_PERCENT:g}%)")
        if law_ahead:
            why.append("burn ahead of remaining-budget rate")
        if early_fc:
            why.append("projected to run out before reset")
        return "Low", "; ".join(why)
    return "Open", f"fullest reported limit is {max_pct:g}% used (below {LOW_USED_PERCENT:g}%)"


def _fullest_text(limits: Sequence[Mapping[str, Any]]) -> str:
    pcts = [
        (p, str(lim.get("label") or lim.get("id")))
        for lim in limits
        if (p := _num(lim.get("used_percent"))) is not None
    ]
    if not pcts:
        return ""
    pct, label = max(pcts, key=lambda row: row[0])
    return f"{label} is {pct:g}% used"


def _full_reason(full: Sequence[Mapping[str, Any]], now: float) -> str:
    """Pessimistic full limit: unknown reset last, else latest reset (lanes._exhausted_reason)."""

    def key(lim: Mapping[str, Any]) -> tuple[bool, float]:
        reset = lim.get("reset") or {}
        at = _num(reset.get("at")) if reset.get("kind") == "exact" else None
        return (at is None, at or 0.0)

    binding = max(full, key=key)
    label = str(binding.get("label") or binding.get("id"))
    pct = _num(binding.get("used_percent"))
    pct_text = f"{pct:.0f}%" if pct is not None else "full"
    reset = binding.get("reset") or {}
    at = _num(reset.get("at")) if reset.get("kind") == "exact" else None
    if at is not None and at > now:
        stamp = datetime.fromtimestamp(at, UTC).strftime("%d/%m/%Y %H:%M UTC")
        return f"{label} limit is {pct_text} used; scheduled reset {stamp}"
    return f"{label} limit is {pct_text} used"


def evaluate_feed(feed: Mapping[str, Any], *, now: float) -> dict[str, Any]:
    """Re-evaluate a stored `laneFeed` at reader clock `now` (pure, never mutates input).

    Readers MUST call this (or apply the identical clock checks) rather than trust
    `status`/`summary` baked in at write time. Returns fresh `status`, `status_shape`,
    `reason`, `forecast_end`, `pace_ratio` and `summary`.
    """
    out = copy.deepcopy(dict(feed))
    now_val = _num(now)
    now_ok = now_val is not None
    eff_now = now_val if now_val is not None else 0.0
    max_age = _num(out.get("max_age_seconds"))
    quota_max_age = _num(out.get("quota_max_age_seconds")) or QUOTA_MAX_AGE_S
    gen_at = _num(out.get("generated_at"))
    feed_age = (eff_now - gen_at) if gen_at is not None else None
    feed_fresh = (
        now_ok
        and max_age is not None
        and max_age > 0
        and feed_age is not None
        and 0 <= feed_age <= max_age
    )
    lanes = [lane for lane in (out.get("lanes") or []) if isinstance(lane, dict)]
    for lane in lanes:
        _evaluate_lane(
            lane,
            now=eff_now,
            now_ok=now_ok,
            feed_fresh=feed_fresh,
            max_age_s=max_age if (max_age and max_age > 0) else None,
            quota_max_age_s=quota_max_age,
        )
    out["lanes"] = lanes
    summary = dict.fromkeys(STATUS_WORDS, 0)
    for lane in lanes:
        summary[lane["status"]] += 1
    out["summary"] = {**summary, "total": len(lanes)}
    return out


def build_lane_feed(
    report: Mapping[str, Any] | None,
    *,
    now: float,
    admission: Mapping[str, Any] | None = None,
    health: Mapping[str, Any] | None = None,
    samples: Mapping[str, Sequence[Sequence[float]]] | None = None,
) -> dict[str, Any]:
    """Turn the raw lane report (+ optional local gateway admission/health) into `laneFeed`.

    Performs no I/O and contacts no provider. `anthropic:proxy` is always emitted once
    and hydrated from `admission`/`health`; report lanes keep stable `id` (deduplicated
    first-wins) in fixed order. `samples` maps `<lane_id>:<limit_id>` to observations
    `(epoch, used_in_unit[, reset_epoch])`. `now` is epoch seconds.
    """
    interval_s = _num(report.get("intervalSeconds")) if isinstance(report, Mapping) else None
    if interval_s is not None and interval_s <= 0:
        interval_s = None
    max_age_s = interval_s * STALE_INTERVALS if interval_s is not None else None
    generated_at = _ts(report.get("generatedAt")) if isinstance(report, Mapping) else None
    if generated_at is None:
        max_age_s = None
    error = ""
    lanes: list[dict[str, Any]] = []

    if not isinstance(report, Mapping) or not isinstance(report.get("lanes"), list):
        error = "lane report missing or malformed"
    else:
        if interval_s is None:
            error = "report sampling interval missing or invalid"
        if generated_at is None:
            error = (error + " · " if error else "") + "report generatedAt missing or invalid"
        by_id: dict[str, dict[str, Any]] = {}
        for idx, raw in enumerate(report["lanes"]):
            if not isinstance(raw, Mapping):
                continue
            raw_id = str(raw.get("id") or "").strip()
            lid = _safe_id(raw_id, "", 80)
            if not raw_id or not lid or lid == "anthropic:proxy":
                continue  # anthropic:proxy is hydrated below from local gateway payloads
            if lid not in by_id:
                by_id[lid] = _report_lane(
                    raw, index=idx, report_obs=generated_at, now=now, samples=samples
                )
        by_id["anthropic:proxy"] = _anthropic_lane(admission=admission, health=health, now=now)
        lanes = sorted(by_id.values(), key=lambda row: _lane_sort_key(str(row["id"])))

    feed = {
        "schema": SCHEMA,
        "generated_at": generated_at,
        "interval_seconds": _clean(interval_s) if interval_s is not None else None,
        "max_age_seconds": _clean(max_age_s) if max_age_s is not None else None,
        "quota_max_age_seconds": int(QUOTA_MAX_AGE_S),
        "low_used_percent": LOW_USED_PERCENT,
        "summary": {},
        "lanes": lanes,
        "error": error,
    }
    return evaluate_feed(feed, now=now)


def lane_status_map(feed: Mapping[str, Any]) -> dict[str, str]:
    """`{lane_id: status_word}` — one status per unique lane id."""
    lanes = feed.get("lanes") if isinstance(feed, Mapping) else []
    out: dict[str, str] = {}
    for lane in lanes or ():
        if isinstance(lane, Mapping):
            lid = str(lane.get("id") or "")
            if lid and lid not in out:
                out[lid] = str(lane.get("status") or "Unknown")
    return out


def open_lane_ids(feed: Mapping[str, Any]) -> list[str]:
    """Lane ids with status `Open` (never `Low`, `Closed` or `Unknown`), in feed order."""
    lanes = feed.get("lanes") if isinstance(feed, Mapping) else []
    seen: set[str] = set()
    out: list[str] = []
    for lane in lanes or ():
        if isinstance(lane, Mapping) and lane.get("status") == "Open":
            lid = str(lane.get("id") or "")
            if lid and lid not in seen:
                seen.add(lid)
                out.append(lid)
    return out


__all__ = [
    "DEFAULT_RATE_WINDOW_S",
    "LOW_USED_PERCENT",
    "QUOTA_MAX_AGE_S",
    "RATE_MARGIN",
    "RATE_MIN_SPAN_S",
    "RATE_WINDOW_S",
    "REFUSING_STATUSES",
    "SCHEMA",
    "STALE_INTERVALS",
    "STATUS_SHAPES",
    "STATUS_WORDS",
    "build_lane_feed",
    "evaluate_feed",
    "lane_status_map",
    "open_lane_ids",
    "sample_rate",
]
