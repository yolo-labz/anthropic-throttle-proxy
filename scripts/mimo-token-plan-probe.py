#!/usr/bin/env python3
"""Read MiMo's console using an existing supervised browser, never model calls.

Run on the browser host with web-automation's virtualenv and PYTHONPATH.
stdout is a credential-free lane report; failures leave the last sample to expire.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from datetime import UTC, datetime
from urllib.parse import urlsplit


def _profile_user_id(profile: object) -> str | None:
    """The profile's userId, or None when the payload lacks one (never a KeyError)."""
    data = profile.get("data") if isinstance(profile, dict) else None
    if isinstance(data, dict) and data.get("userId") is not None:
        return str(data["userId"])
    return None


def report(detail: dict, usage: dict, now: datetime) -> dict:
    """Allowlist measured fields; never forward cookies, API keys or raw responses."""
    if not isinstance(detail, dict) or not isinstance(usage, dict):
        raise ValueError("console response invalid")
    if detail.get("code") != 0 or usage.get("code") != 0:
        raise ValueError("console rejected the reading")
    plan = detail.get("data")
    if not isinstance(plan, dict):
        raise ValueError("plan detail has no data")
    month = (usage.get("data") or {}).get("monthUsage")
    items = month.get("items") if isinstance(month, dict) else None
    if items is None and plan.get("expired") is True:
        # Observed 09/11/2026: after the individual Max plan expired (period end
        # 23/10/2026 23:59:59) the console answers `monthUsage.items: null`.
        # Iterating that raised a bare TypeError, so the report was never
        # written and the Team rows went stale with it for 16 days. An expired
        # plan is a fact, not a failed reading: write it as exhausted, with no
        # meter, because there is no counter to report.
        return _expired_plan_report(plan, now)
    if not isinstance(items, list):
        raise ValueError("monthly counter missing or ambiguous")
    counters = [x for x in items if isinstance(x, dict) and x.get("name") == "month_total_token"]
    if len(counters) != 1:
        raise ValueError("monthly counter missing or ambiguous")
    used, limit = counters[0].get("used"), counters[0].get("limit")
    if any(type(x) not in (int, float) or not math.isfinite(x) for x in (used, limit)):
        raise ValueError("invalid credit counters")
    if used < 0 or limit <= 0:
        raise ValueError("invalid credit range")
    if type(plan.get("expired")) is not bool or not isinstance(plan.get("planName"), str):
        raise ValueError("plan state missing")
    if not isinstance(plan.get("currentPeriodEnd"), str):
        raise ValueError("plan period missing")
    reset = datetime.strptime(plan["currentPeriodEnd"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    # A fully-consumed meter REFUSES regardless of what the calendar says: the
    # observed individual plan reported usedPercent 100.04 with a future reset
    # and the row still read "ok" (receipt 02/10 23:44 BRT). Classify the
    # source truthfully so no consumer has to re-derive it; the team seat row
    # already applies the same used >= total rule.
    if reset <= now or plan["expired"] or used >= limit:
        status = "exhausted"
    else:
        status = "ok"
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "schema": 1,
        "generatedAt": stamp,
        "intervalSeconds": 900,
        "lanes": [
            {
                "id": "mimo:plan",
                "kind": "mimo",
                "status": status,
                "plan": f"{plan['planName']} · {limit / 1e9:g}B credits/month",
                "reason": (
                    "Public-class work only · console sample " + now.strftime("%d/%m/%Y %H:%M UTC")
                ),
                "meters": [
                    {
                        "limitId": "monthly",
                        "usedPercent": used / limit * 100,
                        "allowance": limit,
                        "current": used,
                        "remaining": max(0, limit - used),
                        "resetsAt": reset.timestamp(),
                        # No period-start observation: do not invent burn pace/window length.
                        "windowMins": None,
                    }
                ],
            }
        ],
    }


def _expired_plan_report(plan: dict, now: datetime) -> dict:
    """An expired individual plan with no monthly counter: closed, nothing measured."""
    if not isinstance(plan.get("planName"), str):
        raise ValueError("plan state missing")
    end = plan.get("currentPeriodEnd")
    ended = f" · plan expired {end[:10]}" if isinstance(end, str) else " · plan expired"
    return {
        "schema": 1,
        "generatedAt": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "intervalSeconds": 900,
        "lanes": [
            {
                "id": "mimo:plan",
                "kind": "mimo",
                "status": "exhausted",
                "plan": plan["planName"],
                "reason": "Public-class work only"
                + ended
                + " · no monthly counter · console sample "
                + now.strftime("%d/%m/%Y %H:%M UTC"),
            }
        ],
    }


# The team seat row's lane id: sibling of the individual plan row, never a
# replacement for it and never additive with it (two independent allowances).
# One spelling for the fail-closed reasons and the console endpoints: the same
# strings are asserted in the collector tests, so a typo must fail loudly.
_TEAM_INVALID = "Team seat reading invalid"
_USER_PROFILE_PATH = "/api/v1/userProfile"
_SIGN_IN_HOST = "account.xiaomi.com"
_TEAM_LANE_ID = "mimo:team-owner"
# The Team B seat's lane id (second Team seat, per-assigned-seat catalog): its
# own allowance, never summed with the owner seat or the individual plan row.
# Id spelling follows the wiring plan (spec 279 G2): `mimo:team-b`.
_TEAM_B_LANE_ID = "mimo:team-b"


def _parse_console_ts(raw: str) -> datetime:
    """Console timestamps arrive with a `T` separator (live check 30/09);
    accept the space spelling too. Everything else raises ValueError."""
    if not isinstance(raw, str):
        raise ValueError("non-string timestamp")
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    raise ValueError(f"unparseable console timestamp: {raw!r}")


def _failure_reason(exc: BaseException, identity: str) -> str:
    """A credential-free WHY for a sample that produced nothing.

    The dashboard could only ever say `TimeoutError` for 5.9 days (14-21/10/2026)
    while a wedged renderer on the browser identity refused every attach, because
    the probe printed the exception TYPE and nothing else. Browser-driver
    messages embed the websocket URL and the authenticated page URL, so they are
    never forwarded — but the proxy's own typed reason (`interactive.AttachWedged`)
    is written by us and names the identity and what was done about it.
    """
    typed = getattr(exc, "reason", "")
    if isinstance(typed, str) and typed:
        return typed
    if isinstance(exc, TimeoutError) or "imeout" in type(exc).__name__:
        return f"browser attach timed out on identity {identity}"
    if isinstance(exc, ValueError):
        # Every ValueError on this path is raised by THIS script (an identity
        # mismatch, a rejected reading) and carries no URL, token or cookie.
        # Driver/handler exceptions are the ones that embed authenticated URLs,
        # so their messages stay suppressed.
        return str(exc)[:120]
    return f"console sample failed ({type(exc).__name__})"


def _team_fail(reason: str) -> dict:
    """Fresh fail-closed team row: no meters, nothing measured implied.

    Team failures must never raise: a raise skips the report write, which
    silently retains the previously written HEALTHY team meter until the
    report goes stale. Every failure class instead rewrites the row as
    explicitly unusable (spec 281 falsifier).
    """
    return {"id": _TEAM_LANE_ID, "kind": "mimo", "status": "unknown", "reason": reason}


def _team_seat_shape(seat_response: object) -> tuple[str | None, dict, dict, float, float]:
    """Validate the team-seat envelope; return (failure reason or None, parts).

    Split out of `team_seat_lane` so the fail-closed ladder reads as one list of
    reasons instead of seven nested branches.
    """
    if not isinstance(seat_response, dict) or seat_response.get("code") != 0:
        return "Team seat reading unavailable", {}, {}, 0, 0
    data = seat_response.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("seat"), dict):
        return _TEAM_INVALID, {}, {}, 0, 0
    if type(data.get("expired")) is not bool or not isinstance(data.get("planName"), str):
        return _TEAM_INVALID, {}, {}, 0, 0
    seat = data["seat"]
    status_raw = seat.get("seatStatus")
    if not isinstance(status_raw, str):
        return _TEAM_INVALID, {}, {}, 0, 0
    if status_raw != "ASSIGNED":
        return "Team seat unassigned — not usable capacity", {}, {}, 0, 0
    total = seat.get("creditsTotal")
    used = seat.get("creditsUsed")
    try:
        valid = all(type(x) in (int, float) and math.isfinite(x) for x in (total, used))
    except OverflowError:
        valid = False
    # Historical/display counters are not prerequisites for current quota.
    if not valid or total <= 0 or used < 0:
        return "Team seat counters invalid", {}, {}, 0, 0
    return None, data, seat, total, used


def team_seat_lane(seat_response: object, now: datetime) -> dict:
    """The `mimo:team-owner` row from one team-seat console reading.

    Counters-only truth: `creditsTotal`/`creditsUsed` derive every number; the
    payload's `usedPercent`/`historyUsedPercent` are redundant display values
    and are never read. bool/NaN/negative/non-numeric/ambiguous values are
    rejected (fail closed, no meters). An unassigned seat is not usable
    capacity and its counters are never fabricated into one. Project, user and
    seat ids stay in the payload — the allowlisted output must not carry them.
    A quota row is not proof of account authorization.
    """
    shape_failure, data, seat, total, used = _team_seat_shape(seat_response)
    if shape_failure is not None:
        return _team_fail(shape_failure)
    try:
        # Coordinator fix (live protocol check 30/09): the console serialises
        # team period ends with a literal `T` separator. Accept both
        # spellings; anything else fails closed.
        period_end = _parse_console_ts(data["currentPeriodEnd"])
    except (KeyError, TypeError, ValueError):
        return _team_fail("Team seat period unparseable")
    reset_raw = seat.get("nextResetTime")
    if reset_raw is None:
        reset = period_end
    elif isinstance(reset_raw, str):
        try:
            reset = _parse_console_ts(reset_raw)
        except ValueError:
            return _team_fail("Team seat reset unparseable")
    else:
        return _team_fail("Team seat reset ambiguous")
    status = "exhausted" if data["expired"] or period_end <= now or used >= total else "ok"
    return {
        "id": _TEAM_LANE_ID,
        "kind": "mimo",
        "status": status,
        "plan": f"{data['planName']} · {total / 1e9:g}B seat credits",
        "reason": "Team seat · console sample " + now.strftime("%d/%m/%Y %H:%M UTC"),
        "meters": [
            {
                "limitId": "seat",
                "usedPercent": used / total * 100,
                "allowance": total,
                "current": used,
                "remaining": max(0, total - used),
                "resetsAt": reset.timestamp(),
                # Same discipline as the plan row: no period-start observation.
                "windowMins": None,
            }
        ],
    }


def team_seat_b_lane(seat_response: object, now: datetime) -> dict:
    """The `mimo:team-b` row — the second Team seat — from one seat reading.

    The B seat is a distinct account's assigned seat: same validation and
    fail-closed rules as `team_seat_lane`, its own allowance, never summed
    with the owner seat or the individual plan. Only the lane id differs, so
    validation lives in exactly one place and the two rows cannot diverge.
    """
    row = team_seat_lane(seat_response, now)
    row["id"] = _TEAM_B_LANE_ID
    return row


# Sentinel: the B seat is not configured at all. Distinct from None, which
# means the B seat WAS read and failed — that still rewrites a fresh
# fail-closed row so a previously healthy B meter is never silently retained.
_UNSET = object()


def team_report(
    detail: dict,
    usage: dict,
    seat_response: object,
    now: datetime,
    seat_b_response: object = _UNSET,
) -> dict:
    """`report(...)` plus one fresh row per configured Team seat, healthy or
    fail-closed (see `team_seat_lane`). `seat_b_response` absent keeps the
    spec-281 two-row shape exactly; anything else adds the B seat's own row.
    """
    result = report(detail, usage, now)
    result["lanes"].append(team_seat_lane(seat_response, now))
    if seat_b_response is not _UNSET:
        result["lanes"].append(team_seat_b_lane(seat_b_response, now))
    return result


# One bounded in-page fetch per seat read; shared by the owner and Team B
# explicit reads (spec 279 G2), so the two cannot drift apart.
_SEAT_FETCH_SCRIPT = """async ([path, timeoutMs]) => {
    const ctl = new AbortController();
    const t = setTimeout(() => ctl.abort(), timeoutMs);
    try {
        const r = await fetch(path, {
            signal: ctl.signal,
            credentials: "include",
        });
        return await r.json();
    } finally { clearTimeout(t); }
}"""


def read_team_b_seat(interactive, project: str, expected: str, deadline: float) -> object:
    """Read only the independently authenticated B profile; never borrow owner identity."""

    def remaining_ms(limit: int) -> int:
        remaining = int((deadline - time.monotonic()) * 1000)
        if remaining <= 0:
            raise TimeoutError("Team B sample budget exhausted")
        return min(limit, remaining)

    with interactive.attach(
        "xiaomi-mimo2", start_if_down=False, timeout_ms=remaining_ms(20000)
    ) as (
        _,
        _,
        _,
        page,
    ):
        page.goto(
            "https://platform.xiaomimimo.com/console/plan-manage",
            wait_until="domcontentloaded",
            timeout=remaining_ms(20000),
        )
        profile = page.evaluate(_SEAT_FETCH_SCRIPT, [_USER_PROFILE_PATH, remaining_ms(15000)])
        if profile.get("code") != 0 or _profile_user_id(profile) != expected:
            raise ValueError("Team B browser identity does not match the expected account")
        seat = page.evaluate(
            _SEAT_FETCH_SCRIPT,
            [f"/api/v1/project/{project}/teamTokenPlan/my/seat", remaining_ms(15000)],
        )
        verified = page.evaluate(_SEAT_FETCH_SCRIPT, [_USER_PROFILE_PATH, remaining_ms(15000)])
        if verified.get("code") != 0 or _profile_user_id(verified) != expected:
            raise ValueError("Team B browser identity changed during the reading")
        return seat


def _fail_closed_report(reason: str, now: datetime, *, team: bool, team_b: bool = False) -> dict:
    """A valid report with explicit unknown rows when console capture failed."""
    lanes = [{"id": "mimo:plan", "kind": "mimo", "status": "unknown", "reason": reason}]
    if team:
        lanes.append(_team_fail(reason))
        if team_b:
            row_b = _team_fail(reason)
            row_b["id"] = _TEAM_B_LANE_ID
            lanes.append(row_b)
    return {
        "schema": 1,
        "generatedAt": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "intervalSeconds": 900,
        "lanes": lanes,
    }


def main() -> int:
    from lib import interactive

    # Leave time for browser cleanup, SSH and the atomic writer within the
    # collector's existing 90s ceiling. B uses only the remaining sample budget.
    sample_deadline = time.monotonic() + 75
    observed = {}
    routes = {
        "/api/v1/tokenPlan/detail": "detail",
        "/api/v1/tokenPlan/usage": "usage",
        "/api/v1/userProfile": "profile",
    }
    # Team seat reading is opt-in via an explicit environment project id: no
    # real ids or credentials in source. Unset keeps legacy individual-only
    # behaviour exactly (spec 281).
    team_project = os.environ.get("MIMO_TEAM_PROJECT_ID", "").strip()
    if team_project and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", team_project):
        raise ValueError("invalid team project identifier")
    # Team B (spec 279 G2) is OFF unless explicitly configured; the same path
    # discipline applies before anything reaches the browser.
    team_b_project = os.environ.get("MIMO_TEAM_B_PROJECT_ID", "").strip()
    if team_b_project and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", team_b_project):
        raise ValueError("invalid team B project identifier")
    # A B seat is a Team seat: reject B-without-Team BEFORE the browser, the
    # same rule the wrapper enforces (spec 279 G1/G2) — never silently drop a
    # configured lane.
    if team_b_project and not team_project:
        raise ValueError("team B requires team configuration")
    if team_project:
        # Passive capture only (never fires on plan-manage navigation — live
        # check 30/09): the seat is read explicitly after identity check.
        routes[f"/api/v1/project/{team_project}/teamTokenPlan/my/seat"] = "seat"
    expected = os.environ.get("MIMO_EXPECTED_ACCOUNT_ID", "")
    if not expected:
        raise ValueError("expected account is required")
    expected_b = os.environ.get("MIMO_TEAM_B_EXPECTED_ACCOUNT_ID", "")
    if team_b_project and (not expected_b or expected_b == expected):
        raise ValueError("team B requires an independent expected account")
    with interactive.attach("xiaomi", start_if_down=False, timeout_ms=20000) as (_, _, _, page):

        def capture(response):
            url = urlsplit(response.url)
            key = routes.get(url.path)
            if (
                key
                and url.scheme == "https"
                and url.netloc == "platform.xiaomimimo.com"
                and response.status == 200
            ):
                try:
                    observed[key] = response.json()
                except ValueError:
                    # Keep a failure sentinel without exporting an authenticated response body.
                    observed[key] = {"code": "invalid_response"}

        page.on("response", capture)
        page.goto(
            "https://platform.xiaomimimo.com/console/plan-manage",
            wait_until="domcontentloaded",
            timeout=20000,
        )
        deadline = time.monotonic() + 20
        # Wait for the base plan readings only: the team seat never arrives
        # from this navigation and is fetched explicitly below.
        while not {"profile", "detail", "usage"} <= observed.keys() and time.monotonic() < deadline:
            page.wait_for_timeout(200)
        # The loop above also ends on its 20 s deadline: a slow or logged-out
        # console then leaves captures missing, and indexing them raised a bare
        # KeyError that _failure_reason can only report as "(KeyError)". Name
        # the missing routes (our own constants, never payload data) and let
        # the caller write a fail-closed report instead.
        missing = [k for k in ("profile", "detail", "usage") if k not in observed]
        # A signed-out profile ends on Xiaomi's sign-in host. Compare the host only:
        # the full URL can carry tokens and must never reach the report.
        signed_out = bool(missing) and urlsplit(page.url).hostname == _SIGN_IN_HOST
        profile = None
        if not missing:
            profile = observed["profile"]
            if profile.get("code") != 0 or _profile_user_id(profile) != expected:
                raise ValueError("browser identity does not match the expected account")
        # Coordinator fix (live protocol check 30/09): the initial plan-manage
        # navigation does NOT request Team My Seats — waiting for the passive
        # capture always timed out into a fail-closed row. After identity
        # verification, read the seat route explicitly with the page's own
        # session (bounded, same-origin, read-only). A fetch failure degrades
        # to a fail-closed team row, never to a skipped report write.
        seat = None
        if team_project and not missing:
            try:
                seat = page.evaluate(
                    _SEAT_FETCH_SCRIPT,
                    [f"/api/v1/project/{team_project}/teamTokenPlan/my/seat", 15000],
                )
            except Exception:
                seat = None
    now = datetime.now(UTC)
    if missing:
        reason = (
            "signed out: sign in again on browser identity xiaomi"
            if signed_out
            else "console capture missing: " + ",".join(missing)
        )
        result = _fail_closed_report(
            reason, now, team=bool(team_project), team_b=bool(team_b_project)
        )
    elif team_project:
        # A missing team response is itself a team failure: still write one
        # fresh fail-closed team row rather than retaining the old meter.
        # Prefer the explicit read; the passive capture is only a fallback.
        seat_reading = seat if seat is not None else observed.get("seat")
        # Team B (spec 279 G2): default OFF — the row exists only when the
        # env is configured. A configured-but-failed read still rewrites a
        # fresh fail-closed B row (team-line semantics), and seats are
        # never aggregated.
        seat_b = None
        seat_b_reason = ""
        if team_b_project:
            try:
                seat_b = read_team_b_seat(interactive, team_b_project, expected_b, sample_deadline)
            except Exception as exc:
                seat_b = None
                # A failed B read still rewrites its row, so carry WHY into it:
                # "Team seat reading unavailable" alone left the dashboard
                # unable to tell a wedged browser from a logged-out seat.
                seat_b_reason = _failure_reason(exc, "xiaomi-mimo2")
        if team_b_project:
            result = team_report(
                observed["detail"], observed["usage"], seat_reading, now, seat_b_response=seat_b
            )
            if seat_b is None and seat_b_reason:
                for lane in result["lanes"]:
                    if lane["id"] == _TEAM_B_LANE_ID:
                        lane["reason"] = seat_b_reason
        else:
            result = team_report(observed["detail"], observed["usage"], seat_reading, now)
    else:
        result = report(observed["detail"], observed["usage"], now)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        # Browser exceptions can contain account URLs; never log their messages —
        # `_failure_reason` forwards only our own typed reason, never str(exc).
        print(
            f"MiMo console reading unavailable: {_failure_reason(exc, 'xiaomi')}",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
