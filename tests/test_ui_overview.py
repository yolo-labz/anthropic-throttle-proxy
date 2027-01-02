"""The front page says which lanes work, until when, and when the others come back.

Every case here is a way the old page misled its reader on 26/12/2026: a dead lane shown
beside live ones, a lane with no row, a verdict from a token that was no account, a run-out
nobody could see coming.
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from anthropic_throttle_proxy import lanes, usage_summary
from anthropic_throttle_proxy.ui import overview, routes, signals
from anthropic_throttle_proxy.ui.runway import _BRT
from anthropic_throttle_proxy.usage_allocator import WeekSamples

NOW = datetime(2026, 12, 26, 20, 0, tzinfo=_BRT).timestamp()
HOUR, DAY = 3600.0, 86400.0
_UI = Path(routes.__file__).parent
_CSS = (_UI / "static/overview.css").read_text(encoding="utf-8")


def _meter(pct, reset_h, *, label="7d", mins=10080, **extra):
    reset = None if reset_h is None else NOW + reset_h * HOUR
    return {"label": label, "pct": pct, "resets_at": reset, "window_mins": mins, **extra}


def _row(identity, *meters, status="ok", **extra):
    return {"id": identity, "identity": identity, "status": status, "meters": list(meters), **extra}


def _steady(per_hour, used_now, reset_h, hours=2.0):
    """Two readings that rise by ``per_hour`` points an hour up to ``used_now``."""
    first = (used_now - per_hour * hours) / 100
    reset = NOW + reset_h * HOUR
    return [(NOW - hours * HOUR, first, reset), (NOW, used_now / 100, reset)]


def _board(rows, samples=None, **view):
    by_id = samples or {}
    return overview.board(
        {"subscriptions": rows, **view}, lambda row, _m: by_id.get(row["id"], []), None, NOW
    )


def _bars(item):
    return [(b["kind"], round(b["x"]), round(b["w"])) for b in item["bars"]]


def test_front_page_never_shows_stale_traffic_under_now():
    sig = signals.Signal("rate", "requests / min", "—", "stale", "", signals.sparkline([]), True)
    board = _board([_row("GLM", _meter(20, 84))], signals=[sig])
    assert board["traffic"] == []


def test_a_burning_lane_shows_when_it_runs_out_and_when_it_returns():
    board = _board([_row("GLM", _meter(90, 84))], {"GLM": _steady(5, 90, 84)})
    (lane,) = board["lanes"]
    assert lane["left"] == 10 and lane["soon"]
    assert lane["when"] == "Runs out today at about 22:00"
    assert "5.0% per hour" in lane["detail"] and "resets Wed 30/12 at 08:00" in lane["detail"]
    assert _bars(lane) == [("open", 0, 1), ("closed", 1, 49), ("again", 50, 50)]
    assert board["title"] == "1 lane is open, it runs out within 12 hours"


def test_a_lane_that_outlives_its_window_is_not_a_warning():
    board = _board([_row("GLM", _meter(20, 84))], {"GLM": _steady(0.5, 20, 84)})
    (lane,) = board["lanes"]
    assert lane["when"] == "Lasts until its reset on Wed 30/12 at 08:00"
    assert not lane.get("soon") and lane["empty_at"] is None
    assert _bars(lane) == [("open", 0, 100)] and lane["mark"] == 50
    assert board["title"] == "1 lane is open"


def test_a_closed_lane_waits_for_the_last_wall():
    """Both windows are full: naming the 5-hour reset would promise the lane back too early."""
    row = _row("GLM", _meter(100, 2, label="5h", mins=300), _meter(100, 16))
    (lane,) = _board([row])["lanes"]
    assert lane["state"] == "closed" and lane["when"] == "Back tomorrow at 12:00"
    assert _bars(lane)[0] == ("closed", 0, 10)


def test_a_short_wall_closes_a_lane_whose_week_has_room():
    row = _row("GLM", _meter(100, 2, label="5h", mins=300), _meter(40, 84))
    (lane,) = _board([row])["lanes"]
    assert lane["state"] == "closed" and lane["left"] == 60
    assert lane["when"] == "Back today at 22:00" and "shorter limit" in lane["detail"]


def test_a_limiter_hold_closes_a_claude_account():
    row = _row(
        "gmail",
        _meter(67, 142, mins=None),
        family="anthropic",
        closed={"at": "27/12 03:00", "in": "7 h", "until": NOW + 7 * HOUR},
    )
    (lane,) = _board([row])["lanes"]
    assert (lane["name"], lane["state"], lane["when"]) == (
        "Claude",
        "closed",
        "Back tomorrow at 03:00",
    )


@pytest.mark.parametrize("status", ["unknown", "stale", "unseen"])
def test_no_reading_is_neither_open_nor_closed(status):
    board = _board([_row("MiMo", _meter(5, 84), status=status)])
    assert board["lanes"] == [] and [x["name"] for x in board["silent"]] == ["MiMo"]
    assert board["title"] == "No lane is open"


def test_a_refused_login_is_the_only_thing_that_asks_for_attention():
    rows = [
        _row("GLM", _meter(5, 84)),
        _row("Groq", status="refused", detail="login refused (401)"),
    ]
    board = _board(rows, lanes={"lanes": [{}], "stale": False, "error": ""})
    assert board["attention"] == ["Groq: login refused (401)"]
    stale = _board(rows[:1], lanes={"lanes": [{}], "stale": True, "error": ""})
    assert "not current" in stale["attention"][0]


def test_an_empty_prepaid_balance_is_closed_and_asks_for_nothing():
    """DeepSeek ran dry on the first live evening and filled the top of the page with a red box."""
    detail = "insufficient balance (is_available=false)"
    board = _board([_row("DeepSeek", status="refused", detail=detail), _row("GLM", _meter(5, 84))])
    assert board["attention"] == []
    empty = board["lanes"][-1]
    assert (empty["state"], empty["when"]) == ("closed", "Closed")
    assert empty["detail"] == "its prepaid balance is used up"


def test_lanes_are_ordered_by_what_happens_next():
    rows = [
        _row("Later", _meter(100, 100)),
        _row("Lasting", _meter(1, 160)),
        _row("Soon", _meter(90, 84)),
        _row("First back", _meter(100, 16)),
    ]
    board = _board(rows, {"Soon": _steady(5, 90, 84), "Lasting": _steady(0, 1, 160)})
    assert [x["name"] for x in board["lanes"]] == ["Soon", "Lasting", "First back", "Later"]


def test_the_tightest_stretch_ahead_is_named():
    """Three lanes work now; for ten hours tomorrow only one does. That is the news."""
    rows = [_row("A", _meter(90, 100)), _row("B", _meter(80, 100)), _row("C", _meter(100, 16))]
    rows.append(_row("D"))
    board = _board(rows, {"A": _steady(5, 90, 100), "B": _steady(5, 80, 100)})
    assert board["title"] == "3 lanes are open, 2 run out within 12 hours"
    assert board["facts"][-1] == ("From about midnight until tomorrow at 12:00, only D stays open.")


def test_a_stretch_inside_one_day_says_the_day_once():
    rows = [_row("A", _meter(40, 100)), _row("C", _meter(100, 16)), _row("D")]
    board = _board(rows, {"A": _steady(5, 40, 100)})
    assert board["facts"][-1] == "From tomorrow at about 08:00 until 12:00, only D stays open."


def test_a_calm_week_names_the_next_return_instead():
    rows = [_row("A", _meter(10, 160)), _row("C", _meter(100, 16))]
    board = _board(rows, {"A": _steady(0, 10, 160)})
    assert board["facts"][-1] == "C is the next one back, tomorrow at 12:00."


def test_nothing_open_says_so():
    board = _board([_row("C", _meter(100, 16))])
    assert board["title"] == "No lane is open"


@pytest.mark.parametrize(
    ("samples", "reset_h", "expected"),
    [
        (_steady(4, 50, 84), 84, (4.0, "")),
        (_steady(4, 50, 84, hours=0.5), 84, (4.0, " in the last 30 min")),
        ([], 84, (50 / 84, " on average")),  # 84 h of a 168 h week are gone
        ([(NOW, 0.5, NOW)], 167.9, None),  # a window 6 minutes old proves nothing
        (_steady(4, 50, None or 84)[1:], None, None),
    ],
)
def test_a_rate_always_carries_its_basis(samples, reset_h, expected):
    got = overview.rate(samples, _meter(50, reset_h), NOW)
    assert (got and (round(got["per_hour"], 3), got["basis"])) == (
        expected and (round(expected[0], 3), expected[1])
    )


def test_a_plan_without_a_reset_states_its_size():
    """Copilot's 200 requests a month looked like a full week-long lane."""
    row = _row("Copilot personal", _meter(0.5, None, label="premium", mins=None, entitlement=200))
    (lane,) = _board([row])["lanes"]
    assert (lane["name"], lane["when"], lane["detail"]) == (
        "Copilot",
        "Open",
        "200 requests a month",
    )


def test_a_model_scoped_window_never_closes_the_whole_account():
    row = _row("gmail", _meter(60, 84), _meter(100, 84, label="7d Fable"), family="anthropic")
    (lane,) = _board([row])["lanes"]
    assert lane["state"] == "open" and lane["left"] == 40


def test_readings_are_kept_at_their_own_time_and_only_while_measured():
    store = WeekSamples()
    item = {
        "id": "kimi:plan",
        "status": "ok",
        "meters": [{"label": "month", "used_pct": 20.0, "resets_at": NOW + DAY}],
    }
    overview.observe([{**item, "sample_age_s": 600.0}], NOW, store)
    overview.observe([{**item, "sample_age_s": 610.0}], NOW + 10, store)  # same reading again
    item["meters"][0]["used_pct"] = 25.0
    overview.observe([{**item, "sample_age_s": 0.0}], NOW, store)
    overview.observe([{**item, "sample_age_s": 0.0, "status": "stale"}], NOW + 900, store)
    assert store.samples("kimi:plan:month") == [
        (NOW - 600, 0.2, NOW + DAY),
        (NOW, 0.25, NOW + DAY),
    ]


def test_kimi_and_minimax_meters_reach_the_page(tmp_path, monkeypatch):
    """Both carried the fleet on 25/12 and had no row at all; the reader dropped their meters."""
    iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    meters = {"kimi": ("month", 27.3, 43200), "minimax": ("7d", 100, 10080)}
    report = tmp_path / "lanes.json"
    report.write_text(
        json.dumps(
            {
                "schema": 1,
                "generatedAt": iso,
                "intervalSeconds": 900,
                "lanes": [
                    {
                        "id": f"{kind}:plan",
                        "kind": kind,
                        "status": "ok",
                        "sampledAt": iso,
                        "meters": [
                            {
                                "limitId": label,
                                "usedPercent": used,
                                "resetsAt": time.time() + DAY,
                                "windowMins": mins,
                            }
                        ],
                    }
                    for kind, (label, used, mins) in meters.items()
                ],
            }
        )
    )
    monkeypatch.setenv("THROTTLE_LANES_FILE", str(report))
    lanes._cache = None
    now = time.time()
    rows = [routes._lane_subscription_row(x, now) for x in lanes.view(now)["lanes"]]
    lanes._cache = None
    got = {x["name"]: (x["state"], round(x["left"]), x["window"]) for x in _board_at(rows, now)}
    assert got == {"Kimi": ("open", 73, "month"), "MiniMax": ("closed", 0, "week")}


def _board_at(rows, now):
    return overview.board({"subscriptions": rows}, lambda *_: [], None, now)["lanes"]


def test_models_rank_known_output_only():
    def row(model, out, role="turn"):
        counts = dict.fromkeys(usage_summary.TOKEN_CLASSES)
        return usage_summary.Row("p", model, "eng", role, 1, {**counts, "output": out})

    class Summary:
        rows = [
            row("a", 30),
            row("b", 60),
            row("b", 10),
            row("c", None),
            row("a", 99, "compaction"),
        ]

    assert [(m["model"], m["n"], m["w"], m["share"]) for m in overview.models(Summary)] == [
        ("b", 70, 100.0, 70),
        ("a", 30, 42.9, 30),
    ]
    assert overview.models(None) == []


@pytest.fixture
async def page(monkeypatch):
    rows = [
        _row("GLM <b>", _meter(90, 84)),
        _row("Down", status="refused", detail="<script>x</script>"),
    ]
    shift = time.time() - NOW
    for row in rows:
        for meter in row["meters"]:
            meter["resets_at"] += shift

    async def view(**_kw):
        return {"subscriptions": rows, "upstream": "https://api.example.test", "signals": []}

    monkeypatch.setattr(routes, "_collect_view", view)
    monkeypatch.delenv("THROTTLE_USAGE_SUMMARY_PATH", raising=False)
    app = web.Application()
    routes.attach_ui(app)
    app.on_startup.clear()
    app.on_cleanup.clear()
    async with TestClient(TestServer(app)) as client:
        yield client


async def test_the_page_renders_escapes_and_polls_only_while_visible(page):
    html = await (await page.get("/ui")).text()
    assert "GLM &lt;b&gt;" in html and "&lt;script&gt;x&lt;/script&gt;" in html
    assert html.count("<script") == 1  # HTMX, and nothing else
    main = re.search(r"<main[^>]*>", html).group()
    assert 'hx-get="/ui/overview"' in main and "[!document.hidden]" in main
    body = html[html.index("<main") :]
    # A swap every 10 s must never take the keyboard focus away from a control.
    assert not re.search(r"<(a|button|input|select|summary)\b", body)
    # Words carry the state; colour only repeats it.
    assert ", open</span>" in body and ", closed</span>" in body


async def test_an_old_tab_is_told_to_reload_and_old_bookmarks_still_work(page):
    assert (await page.get("/ui/overview?rev=old")).headers.get("HX-Refresh") == "true"
    current = await page.get(f"/ui/overview?rev={routes._ASSET_V}")
    assert "HX-Refresh" not in current.headers
    moved = await page.get("/ui?source=zai", allow_redirects=False)
    assert (moved.status, moved.headers["Location"]) == (302, "/ui/gateway?source=zai")


def test_the_page_uses_one_scale_and_no_raw_colour():
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", _CSS), "raw hex: use the tokens of style.css"
    sizes = set(re.findall(r"font-size:\s*([^;]+);", _CSS))
    assert sizes == {f"var(--ov-{s})" for s in ("display", "figure", "lead", "body", "small")}
    assert "prefers-reduced-motion" in _CSS and "animation-duration: 35s !important" in _CSS


async def test_a_token_without_an_account_or_a_reply_does_not_raise_the_alarm(monkeypatch):
    """One refused test token held the page on CRIT for 54 hours beside a healthy account."""
    from anthropic_throttle_proxy import proxy

    healthy = {"served": 9, "inflight": 0, "queued": 0}
    refused = {"served": 0, "credential": {"ok": False, "status": 401, "reason": "refused"}}
    monkeypatch.setattr(proxy, "bearer_state", {"good": healthy, "test": refused})
    monkeypatch.setattr(routes._accounts, "bearer_labels", lambda: {"good": "main"})
    monkeypatch.setattr(
        proxy, "_bearer_credential", lambda bid: refused["credential"] if bid == "test" else {}
    )
    assert (await routes._collect_view())["status"]["level"] != "crit"
    monkeypatch.setattr(proxy, "bearer_state", {"test": refused})
    assert (await routes._collect_view())["status"]["level"] == "crit"


def test_every_page_has_ordered_headings_and_named_columns():
    """axe on the first build: a level skipped on /ui/tokens, an empty column on /ui/gateway."""
    templates = _UI / "templates"
    usage = (templates / "partials/usage.html").read_text(encoding="utf-8")
    assert "<h2" in usage and "<h3" not in usage  # the page above it has only an h1
    for page in templates.rglob("*.html"):
        assert not re.search(r"<th[^>]*>\s*</th>", page.read_text(encoding="utf-8")), page.name


def test_the_model_list_fits_a_320_px_screen():
    """Its columns need 22.6rem side by side; a small phone has 18rem."""
    narrow = _CSS[_CSS.index("@media (width < 30rem)") :]
    assert re.search(r"\.models li \{ grid-template-columns: minmax\(0, 1fr\)", narrow)
