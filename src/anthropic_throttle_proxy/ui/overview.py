"""The front page: which lanes can work, until when, and when the others come back.

The previous front page showed every current value and left the answer to the reader:
it was 9 707 px tall, called the fleet "CRIT" for 54 hours over one test token, and had
no row for two of the lanes the fleet ran on (26/12/2026). This page answers one question
on one screen, with one 7-day axis shared by every lane. The rest moved to ``/ui/tokens``
and ``/ui/gateway``.

This module only turns the already-collected view into display facts. It keeps the UI's
honesty rules: a lane without a reading is "no reading", never free and never empty, and a
run-out time exists only when the rate behind it was measured or averaged over a real part
of the window. The rate's basis is always shown next to it.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from itertools import pairwise
from typing import Any, Final
from urllib.parse import urlparse

from ..usage_allocator import WeekSamples
from .runway import _BRT, _hm

SPAN_S: Final = 7 * 86400.0  # the shared axis: every weekly window ends inside it
RATE_WINDOW_S: Final = 3 * 3600.0
RATE_MIN_SPAN_S: Final = 10 * 60.0
RATE_FIRM_S: Final = 3600.0  # a rate from less than this says how short its basis is
AVERAGE_MIN_S: Final = 3600.0  # a younger window has no average worth projecting
SOON_S: Final = 12 * 3600.0
TIGHT_PCT: Final = 80.0  # a short window this full is named beside the weekly one
GAP_MIN_X: Final = 0.3  # half an hour on the axis: shorter dips are noise

Sample = tuple[float, float, float]  # (epoch, used 0..1, reset epoch)
SamplesOf = Callable[[Mapping[str, Any], Mapping[str, Any]], Sequence[Sample]]

_CLOSED = frozenset({"rejected", "exhausted", "locked"})
_BROKEN = frozenset({"refused", "error", "token expired"})
_NO_BALANCE = "insufficient balance"  # how a prepaid lane reports an empty wallet (DeepSeek)
_WINDOW_MINS = {"5h": 300.0, "7d": 10080.0}
_WINDOW_NAMES = {300: "5 hours", 10080: "week", 43200: "month"}
_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

# ponytail: in memory only. After a restart a lane falls back to its window average until
# two 15-minute samples exist; persist it if gateway restarts ever become frequent.
LANE_SAMPLES = WeekSamples()


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


# ── time in words ────────────────────────────────────────────────────────────


def when(epoch: float, now: float, *, about: bool = False) -> str:
    """``tomorrow at 04:40`` · ``on Fri 01/01 at 18:00``, in the operator's zone.

    A projection is ``about`` a time: it is rounded, because its minutes mean nothing.
    """
    step = 60 if not about else 600 if epoch - now < 86400 else 3600
    at = datetime.fromtimestamp(round(epoch / step) * step, _BRT)
    days = (at.date() - datetime.fromtimestamp(now, _BRT).date()).days
    if about and days == 1 and f"{at:%H:%M}" == "00:00":
        return "at about midnight"
    day = {0: "today", 1: "tomorrow"}.get(days, f"on {_DAYS[at.weekday()]} {at:%d/%m}")
    return f"{day} at {'about ' if about else ''}{at:%H:%M}"


def span(seconds: float) -> str:
    """``25 min`` · ``16 h 33 min`` · ``4 days 17 h``."""
    if seconds < 48 * 3600:
        return _hm(seconds)
    days, hours = divmod(round(seconds / 3600), 24)
    return f"{days} days {hours} h" if hours else f"{days} days"


def ticks(now: float) -> list[dict[str, Any]]:
    """Every local midnight on the axis, as a percentage and a short day name."""
    first = datetime.fromtimestamp(now, _BRT).replace(hour=0, minute=0, second=0, microsecond=0)
    out = []
    for day in range(1, 8):
        at = first + timedelta(days=day)
        x = _x(at.timestamp(), now)
        if 0 < x < 100:
            out.append({"x": x, "day": _DAYS[at.weekday()], "date": f"{at:%d}"})
    return out


def _x(epoch: float, now: float) -> float:
    return round(min(max((epoch - now) / SPAN_S, 0.0), 1.0) * 100, 3)


# ── one lane ─────────────────────────────────────────────────────────────────


def _window_mins(meter: Mapping[str, Any]) -> float | None:
    return _number(meter.get("window_mins")) or _WINDOW_MINS.get(str(meter.get("label")))


def _measured(row: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Meters that limit the whole lane: measured, finite, not scoped to one model."""
    return [
        m
        for m in row.get("meters") or []
        if _number(m.get("pct")) is not None
        and not m.get("unlimited")
        and not str(m.get("label")).startswith("7d ")
    ]


def _main_meter(meters: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    """The longest window is the budget; a 5-hour window refills by itself."""
    if not meters:
        return None
    return max(meters, key=lambda m: (_window_mins(m) or 0.0, m["pct"]))


def _name(row: Mapping[str, Any]) -> tuple[str, str]:
    plan = str(row.get("plan") or "")
    plan = plan if any(c.isupper() for c in plan) else plan.capitalize()
    if row.get("family") == "anthropic":
        return "Claude", str(row.get("id") or "")
    identity = str(row.get("label") or row.get("identity") or row.get("id") or "?")
    if identity.startswith("Codex"):
        return "GPT" + identity[len("Codex") :], plan
    return ("Copilot" if identity == "Copilot personal" else identity), plan


def rate(samples: Sequence[Sample], meter: Mapping[str, Any], now: float) -> dict[str, Any] | None:
    """Points of quota per hour with its basis, or None when nothing supports a number."""
    recent = [s for s in samples if s[0] >= now - RATE_WINDOW_S]
    if len(recent) >= 2 and recent[-1][0] - recent[0][0] >= RATE_MIN_SPAN_S:
        hours = (recent[-1][0] - recent[0][0]) / 3600
        used = (recent[-1][1] - recent[0][1]) * 100
        basis = "" if hours * 3600 >= RATE_FIRM_S else f" in the last {_hm(hours * 3600)}"
        return {"per_hour": max(0.0, used / hours), "basis": basis}
    reset, mins = _number(meter.get("resets_at")), _window_mins(meter)
    if reset is None or mins is None:
        return None
    elapsed = now - (reset - mins * 60)
    if elapsed < AVERAGE_MIN_S or not meter["pct"]:
        return None
    return {"per_hour": meter["pct"] / (elapsed / 3600), "basis": " on average"}


def _closed_until(row: Mapping[str, Any], meters: Sequence[dict[str, Any]], now: float):
    """The LAST wall that has to fall, or None when no reopening time is known."""
    ends = [_number((row.get("closed") or {}).get("until"))]
    ends += [_number(m.get("resets_at")) for m in meters if m["pct"] >= 100 and not _spare(m)]
    known = [e for e in ends if e is not None and e > now]
    return max(known) if known else None


def _spare(meter: Mapping[str, Any]) -> bool:
    return bool(meter.get("exhausted_ok"))


def _empty_wallet(row: Mapping[str, Any]) -> bool:
    """A prepaid lane without money is closed: no fault, and no request to pay."""
    return row.get("status") == "refused" and _NO_BALANCE in str(row.get("detail") or "").lower()


def _state(row: Mapping[str, Any], meters: Sequence[dict[str, Any]]) -> str:
    status = row.get("status")
    if _empty_wallet(row):
        return "closed"
    if status in _BROKEN:
        return "broken"
    if status in _CLOSED or row.get("closed"):
        return "closed"
    if status == "ok":
        return "closed" if any(m["pct"] >= 100 and not _spare(m) for m in meters) else "open"
    return "unknown"


def _bars(now: float, empty: float | None, reset: float | None, *, closed: bool) -> list[dict]:
    """Segments on the shared axis: open now, closed, open again after the reset."""
    end = now + SPAN_S
    if closed:
        cuts = [("closed", now, reset or end), ("again", reset or end, end)]
    elif empty is not None:
        cuts = [("open", now, empty), ("closed", empty, reset or end), ("again", reset or end, end)]
    else:
        cuts = [("open", now, end)]
    out = []
    for kind, a, b in cuts:
        x = _x(a, now)
        width = round(_x(b, now) - x, 3)
        if width > 0:
            out.append({"kind": kind, "x": x, "w": width})
    return out


def _tight(meters: Sequence[dict[str, Any]], main: Mapping[str, Any] | None, now: float) -> str:
    for m in meters:
        if m is not main and TIGHT_PCT <= m["pct"] < 100:
            reset = _number(m.get("resets_at"))
            window = _WINDOW_NAMES.get(int(_window_mins(m) or 0), str(m.get("label")))
            until = f" until {when(reset, now)}" if reset and reset > now else ""
            return f"only {100 - m['pct']:.0f}% of its {window} left{until}"
    return ""


def _feed_meters(item: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Adapt measured shares only. A prepaid balance isn't a percent of an allowance."""
    meters = []
    for limit in item["limits"]:
        pct = limit.get("used_percent")
        if pct is None or limit["unlimited"] or limit["used"] is None:
            continue
        reset = limit["reset"]
        meters.append(
            {
                "label": limit["id"],
                "pct": pct,
                "resets_at": reset["at"] if reset["kind"] == "exact" else None,
                "window_mins": limit["window"]["seconds"] / 60 if limit.get("window") else None,
            }
        )
    return meters


def _describe_feed(out, meters, main, now: float) -> None:
    """Never turn a missing rate into 'not in use' or estimate past the feed's forecast."""
    out["when"], out["detail"] = "Open", out["why"]
    out["bars"] = _bars(now, None, None, closed=False)
    if not main:
        return
    reset = main["resets_at"]
    if reset and reset > now:
        out["when"] = f"Resets {when(reset, now)}"
        if reset < now + SPAN_S:
            out["mark"] = _x(reset, now)
    out["detail"] = " · ".join(filter(None, [_tight(meters, main, now), out["why"]]))


def lane(row: Mapping[str, Any], samples_of: SamplesOf, now: float) -> dict[str, Any]:
    """Everything the page says about one lane."""
    feed = row.get("feed")
    if feed is None:
        meters = _measured(row)
        state = _state(row, meters)
        why = str(row.get("detail") or "")
    else:
        state = feed["status"].lower()
        why = feed["reason"]
        if row.get("catalogue_only"):
            state, why = "unknown", row["catalogue_reason"]
        meters = [] if state == "unknown" else _feed_meters(feed)
    main = _main_meter(meters)
    name, sub = _name(row)
    out: dict[str, Any] = {
        "id": row.get("id"),
        "name": name,
        "sub": sub,
        "state": state,
        "left": None,
        "window": "",
        "bars": [],
        "mark": None,
        "when": "",
        "detail": "",
        "empty_at": None,
        "back_at": None,
        "why": why,
    }
    if feed is not None:
        out["source"] = feed.get("source")
        out["observed_at"] = feed.get("observed_at")
    if main is not None:
        out["left"] = max(0.0, 100.0 - main["pct"])
        out["window"] = _WINDOW_NAMES.get(int(_window_mins(main) or 0), "")
    if state == "open" and feed is not None:
        _describe_feed(out, meters, main, now)
    elif state == "open":
        _describe_open(out, meters, main, samples_of(row, main) if main else [], now)
    elif state in ("closed", "broken"):
        _describe_closed(out, row, meters, now)
    return out


def _describe_open(out, meters, main, samples: Sequence[Sample], now: float) -> None:
    out["bars"] = _bars(now, None, None, closed=False)
    if main is None:
        out["when"], out["detail"] = "Paid per use", out["why"]
        return
    reset = _number(main.get("resets_at"))
    reset = reset if reset is not None and reset > now else None
    pace = rate(samples, main, now)
    empty = None
    if pace and pace["per_hour"] > 0:
        at = now + out["left"] / pace["per_hour"] * 3600
        empty = at if reset is None or at < reset else None
    out["mark"] = _x(reset, now) if reset is not None and reset < now + SPAN_S else None
    resets = f"resets {when(reset, now).removeprefix('on ')}" if reset else ""
    speed = f"{pace['per_hour']:.1f}% per hour{pace['basis']}" if pace else ""
    if empty is not None and empty < now + 60 * 86400:
        out["empty_at"] = empty
        out["bars"] = _bars(now, empty, reset, closed=False)
        out["soon"] = empty - now < SOON_S
        out["when"] = f"Runs out {when(empty, now, about=True)}"
        out["detail"] = " · ".join(filter(None, [speed, resets]))
    elif reset:
        out["when"] = f"Lasts until its reset {when(reset, now)}"
        out["detail"] = speed if pace and pace["per_hour"] else "not in use now"
    else:
        out["when"] = "Open"
        size = _number(main.get("entitlement"))
        out["detail"] = (
            f"{size:.0f} requests a month" if size else speed or "no reset time reported"
        )
    out["detail"] = " · ".join(filter(None, [_tight(meters, main, now), out["detail"]]))


def _describe_closed(out, row, meters, now: float) -> None:
    until = _closed_until(row, meters, now)
    out["back_at"] = until
    out["bars"] = _bars(now, None, until, closed=True)
    if until is not None:
        out["when"] = f"Back {when(until, now)}"
        out["detail"] = f"in {span(until - now)}"
        if out["left"]:  # the week has room, but a shorter wall is holding the lane
            out["detail"] += " · held by a shorter limit"
    else:
        out["when"] = "Needs attention" if out["state"] == "broken" else "Closed"
        out["detail"] = out["why"] or "no reopening time reported"
        if _empty_wallet(row):
            out["detail"] = "its prepaid balance is used up"


# ── the page ─────────────────────────────────────────────────────────────────


def _order(item: dict[str, Any]) -> tuple:
    """By the next thing that happens: open lanes by who runs out, closed ones by who returns."""
    if item["state"] == "open":
        return (0, item["empty_at"] or math.inf, item["left"] is None, item["left"] or 0.0)
    return (1, item["back_at"] or math.inf, False, 0.0)


def _title(opened: Sequence[dict[str, Any]]) -> str:
    n, soon = len(opened), sum(bool(x.get("soon")) for x in opened)
    if not n:
        return "No lane is open"
    title = "1 lane is open" if n == 1 else f"{n} lanes are open"
    if not soon:
        return title
    who = "it runs" if n == 1 else f"{soon} run{'s' if soon == 1 else ''}"
    return f"{title}, {who} out within {SOON_S / 3600:.0f} hours"


def _gap(lanes: Sequence[dict[str, Any]], opened: int, now: float) -> str:
    """The first stretch with the fewest lanes open, when it is worse than now."""
    spans = [
        (b["x"], b["x"] + b["w"], x["name"])
        for x in lanes
        for b in x["bars"]
        if b["kind"] != "closed"
    ]
    edges = sorted({0.0, 100.0, *(e for a, b, _ in spans for e in (a, b))})
    worst: list[Any] | None = None
    for a, b in pairwise(edges):
        if b - a < GAP_MIN_X:
            continue
        names = [name for start, end, name in spans if start <= a + 0.01 and end >= b - 0.01]
        if worst and names == worst[2] and a - worst[1] < GAP_MIN_X:
            worst[1] = b
        elif worst is None or len(names) < len(worst[2]):
            worst = [a, b, names]
    if worst is None or len(worst[2]) >= opened:
        return ""
    at, end = (now + x / 100 * SPAN_S for x in worst[:2])
    start, stop = when(at, now, about=True), when(end, now)
    if stop.split(" at ")[0] == start.split(" at ")[0]:
        stop = stop.split(" at ")[1]  # the same day, said once
    until = f"until {stop}" if worst[1] < 99.9 else "for the rest of the week"
    names = worst[2]
    who = " and ".join(filter(None, [", ".join(names[:-1]), names[-1]])) if names else ""
    left = (
        f"only {who} {'stays' if len(names) == 1 else 'stay'} open" if names else "no lane is open"
    )
    return f"From {start.removeprefix('at ')} {until}, {left}."


def headline(lanes: Sequence[dict[str, Any]], now: float) -> tuple[str, list[str]]:
    """One sentence that answers "can the fleet work", then the facts that matter next."""
    if not lanes:
        return "No lane report on this host", ["This gateway shows only its own traffic."]
    opened = [x for x in lanes if x["state"] == "open"]
    facts = []
    measured = [x for x in opened if x["left"] is not None and x["window"]]
    if measured:
        best = max(measured, key=lambda x: (x["empty_at"] or math.inf, x["left"]))
        facts.append(
            f"{best['name']} has the most left: {best['left']:.0f}% of its {best['window']}."
        )
    ending = [x for x in opened if x["empty_at"] and x["empty_at"] < now + SPAN_S]
    if ending:
        first = min(ending, key=lambda x: x["empty_at"])
        facts.append(f"{first['name']} runs out first, {when(first['empty_at'], now, about=True)}.")
    gap = _gap(lanes, len(opened), now)
    returning = [x for x in lanes if x["state"] == "closed" and x["back_at"]]
    if gap:
        facts.append(gap)
    elif returning:
        back = min(returning, key=lambda x: x["back_at"])
        facts.append(f"{back['name']} is the next one back, {when(back['back_at'], now)}.")
    return _title(opened), facts


def _attention(view: Mapping[str, Any], lanes: Sequence[dict[str, Any]]) -> list[str]:
    """Only what somebody can act on. A refused token that belongs to no account is not here."""
    out = []
    if view.get("fleet_ui_config_error"):
        out.append(f"Fleet UI configuration error: {view['fleet_ui_config_error']}")
    report = view.get("lanes") or {}
    if report.get("error") and not report.get("lanes"):
        out.append(report["error"])
    elif report.get("lanes") and (report.get("stale") or report.get("error")):
        out.append(f"The meter report is not current: {report.get('error') or 'it is too old'}.")
    out += [f"{x['name']}: {x['why'] or x['when']}" for x in lanes if x["state"] == "broken"]
    return out


_TRAFFIC = {
    "rate": "Requests per minute",
    "errors": "Refused per minute",
    "latency": "Slowest 5% take",
    "saturation": "Slots in use",
}


def _traffic(view: Mapping[str, Any]) -> list[dict[str, Any]]:
    if not view.get("show_local", True):
        return []
    return [
        {
            "label": _TRAFFIC.get(s.key, s.label),
            "value": s.value,
            "level": s.level,
            "spark": s.spark,
        }
        for s in view.get("signals") or []
        if not getattr(s, "stale", False)
    ]


def models(summary: Any, limit: int = 6) -> list[dict[str, Any]]:
    """Output tokens by model over the summary's window; unknown counts are left out."""
    totals: dict[str, int] = {}
    for row in summary.rows if summary is not None else ():
        n = row.value("output")
        if row.role == "turn" and n:
            totals[row.model] = totals.get(row.model, 0) + n
    whole, top = sum(totals.values()), max(totals.values(), default=0)
    ranked = sorted(totals.items(), key=lambda kv: -kv[1])[:limit]
    return [
        {"model": m, "n": n, "w": round(100 * n / top, 1), "share": round(100 * n / whole)}
        for m, n in ranked
    ]


def observe(lanes: Sequence[Mapping[str, Any]], now: float, store: WeekSamples | None = None):
    """Keep one point per published reading, stamped with the reading's own time."""
    store = LANE_SAMPLES if store is None else store
    for item in lanes:
        age = _number(item.get("sample_age_s"))
        if item.get("status") not in ("ok", "exhausted") or age is None:
            continue
        for m in item.get("meters") or []:
            used = _number(m.get("used_pct"))
            if used is not None:
                key = f"{item.get('id')}:{m.get('label')}"
                store.observe(key, now - age, used / 100.0, m.get("resets_at"))


def board(
    view: Mapping[str, Any], samples_of: SamplesOf, summary: Any, now: float
) -> dict[str, Any]:
    """The template context of the front page."""
    every = [lane(row, samples_of, now) for row in view.get("subscriptions") or []]
    # The current table labels every non-open row "closed" for screen readers.
    # Keep Low explicit in the answer, not in that binary table or the open count.
    low = [x for x in every if x["state"] == "low"]
    shown = sorted((x for x in every if x["state"] not in {"unknown", "low"}), key=_order)
    title, facts = headline(shown or every, now)
    facts.extend(f"Low: {x['name']} · {x['why']}." for x in low)
    return {
        "title": title,
        "facts": facts,
        "attention": _attention(view, every),
        "lanes": shown,
        "low": low,
        "silent": [x for x in every if x["state"] == "unknown"],
        "ticks": ticks(now),
        "traffic": _traffic(view),
        "upstream": urlparse(str(view.get("upstream") or "")).hostname or "",
        "models": models(summary),
        "as_of": datetime.fromtimestamp(now, _BRT).strftime("%H:%M:%S"),
    }
