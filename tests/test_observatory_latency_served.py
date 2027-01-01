"""THRVIZ-016: the served /ui/observatory page shows recorded latency windows."""

from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from anthropic_throttle_proxy import config, history
from anthropic_throttle_proxy import latency_windows as lw
from anthropic_throttle_proxy.ui import auth, routes, usage
from anthropic_throttle_proxy.ui import observatory_health_inputs as health
from anthropic_throttle_proxy.ui import observatory_latency_inputs as provider

T0 = 1_800_000_000  # a multiple of 900 s
G = lw.GRAIN_S
FIXTURE = (
    Path(__file__).resolve().parents[1] / "specs/380-usage-panel/usage-summary.v1.example.json"
)
UNAVAILABLE = "Unavailable: no admitted histogram selection."


def snap(index, *, count, total, segment="start-1"):
    """A reading whose observations all sit in the (0.1, 0.25] s bucket."""
    return lw.Snapshot(T0 + index * G, segment, 0.0, total, (0, *([count] * 12)))


@pytest.fixture(autouse=True)
def _page(monkeypatch):
    for module, name, value in (
        (usage, "_cache", {"key": None, "result": (None, None)}),
        (history, "series", lambda: []),
    ):
        monkeypatch.setattr(module, name, value)
    monkeypatch.delitem(config.state, "observatory_last_successful_inference", raising=False)
    monkeypatch.delenv(auth.ENV, raising=False)
    monkeypatch.setenv(usage.ENV, str(FIXTURE))


async def serve(snapshots=None, *, recorder=None, with_health=False):
    app = web.Application()
    if with_health:
        health.attach_process_health(app)
    if snapshots is not None or recorder is not None:
        recorder = recorder or lw.LatencyRecorder(None)
        recorder._snapshots.extend(snapshots or ())
        provider.attach_latency_windows(app, recorder=recorder)
        app.cleanup_ctx.clear()  # the boundary loop has its own tests
    routes.attach_ui(app)
    for hooks in (app.on_startup, app.on_cleanup):
        hooks.clear()
    async with TestServer(app) as server, TestClient(server) as client:
        reply = await client.get("/ui/observatory")
        return reply.status, await reply.text()


def counts(page):
    return page.count('<span class="latency-count">')


async def test_recorded_windows_replace_the_unavailable_notice():
    status, page = await serve([snap(0, count=2, total=1.0), snap(1, count=7, total=3.5)])
    assert status == 200 and UNAVAILABLE not in page
    assert "Latency distribution by UTC window" in page
    assert '<span class="latency-count">5</span>' in page  # 7 - 2, in one bucket
    assert '<time datetime="2027-01-15T08:00:00+00:00">' in page
    assert '<time datetime="2027-01-15T08:15:00+00:00">' in page
    assert counts(page) == 13  # one cell per duration bucket of the single window
    assert "latest recorded gateway process" not in page


async def test_one_boundary_explains_why_there_is_no_latency_window():
    status, page = await serve([snap(0, count=2, total=1.0)])
    assert status == 200 and counts(page) == 0
    assert f"two consecutive {G // 60}-minute readings" in page


async def test_restart_explains_missing_counts_until_the_next_boundary():
    snapshots = [
        snap(0, count=1, total=0.5),
        snap(1, count=3, total=1.5),
        snap(2, count=0, total=0, segment="start-2"),
    ]
    status, page = await serve(snapshots)
    assert status == 200 and counts(page) == 0
    assert page.count("latest recorded gateway process") == 1
    assert f"missed {G // 60}-minute reading" in page


async def test_a_restart_and_a_missed_boundary_stay_explicit_gaps():
    snapshots = [
        snap(0, count=2, total=1.0),
        snap(1, count=9, total=4.0),
        snap(2, count=1, total=0.2, segment="start-2"),  # the process restarted
        snap(4, count=4, total=0.9, segment="start-2"),  # boundary 3 was missed
        snap(5, count=6, total=1.3, segment="start-2"),
    ]
    status, page = await serve(snapshots)
    assert status == 200
    assert page.count("No histogram was supplied.") == 4  # 0-1, 1-2, 2-3, 3-4
    assert page.count("a gap, not a count of zero") == 1
    assert page.count('<span class="latency-count">2</span>') >= 1  # only 4-5 is a window
    assert "Cumulative buckets or independent totals are inconsistent." not in page


async def test_a_decreasing_counter_is_rejected_not_displayed():
    status, page = await serve([snap(0, count=9, total=4.0), snap(1, count=3, total=1.0)])
    assert status == 200 and UNAVAILABLE not in page
    assert "Cumulative buckets or independent totals are inconsistent." in page
    assert '<span class="latency-count">' not in page


async def test_a_corrupt_file_or_empty_ledger_leaves_the_section_unavailable(tmp_path):
    corrupt = tmp_path / "latency-windows.json"
    corrupt.write_text('{"version":1,"grain_s":900,"snapshots":[{"t":1}]}')
    recorder = lw.LatencyRecorder(corrupt)
    assert recorder.restore() == 0
    for subject in (recorder, lw.LatencyRecorder(None)):
        status, page = await serve(recorder=subject)
        assert status == 200 and UNAVAILABLE in page


async def test_switch_off_serves_exactly_todays_page(monkeypatch):
    monkeypatch.setenv(lw.ENV, "off")
    app = web.Application()
    assert provider.attach_latency_windows(app) is None
    status, page = await serve()
    assert status == 200 and UNAVAILABLE in page
    # The summary-backed workspace flow still renders: no resolver was installed.
    assert "Workspace attribution: source and coverage" in page
    assert '<span class="latency-count">' not in page


async def test_the_process_health_resolver_is_delegated_to_not_replaced(monkeypatch):
    monkeypatch.setitem(config.state, "upstream_egress_ok", True)
    snapshots = [snap(0, count=1, total=0.5), snap(1, count=4, total=1.5)]
    status, page = await serve(snapshots, with_health=True)
    assert status == 200 and UNAVAILABLE not in page
    assert "Evidence: process configuration: upstream=" in page
    assert '<span class="latency-count">3</span>' in page
