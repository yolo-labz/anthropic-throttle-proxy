"""Synthetic ``meter_recorder.v2`` rows for the quota-history producer tests."""

import json
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from anthropic_throttle_proxy import config, history, meter_recorder
from anthropic_throttle_proxy.ui import auth, routes, usage
from anthropic_throttle_proxy.ui import observatory_health_inputs as health
from anthropic_throttle_proxy.ui import observatory_quota_inputs as quota

T0 = 1_797_000_000.0
RESET = T0 + 5 * 86400


def row(t, util, *, bearer="b1", reset=RESET, **changes):
    return {
        "epoch": int(t) + 3,
        "bearer": bearer,
        "sampled_at": t,
        "sample_age_s": 3.0,
        "recorder_observed_at": t + 3,
        "proxy_header_observed_at": t,
        "clock_authority": meter_recorder.CLOCK_AUTHORITY,
        "clock_uncertainty": None,
        "producer_revision": meter_recorder.PRODUCER_REVISION,
        "duplicate_sample": False,
        "measured_or_projected": "measured",
        "util_5h": None,
        "util_7d": util,
        "reset_7d": reset,
        "status_7d": "allowed",
        "event_7d": "steady",
    } | changes


def rising(minutes, *, start=0, level_minutes=2, base=0.30, **changes):
    """One row a minute; utilization rises 0.01 every ``level_minutes`` minutes."""
    return [
        row(T0 + 60 * i, round(base + 0.01 * (i // level_minutes), 2), **changes)
        for i in range(start, start + minutes)
    ]


def write(path: Path, rows, *, tail=b""):
    path.write_bytes(
        b"".join(json.dumps(r, separators=(",", ":")).encode() + b"\n" for r in rows) + tail
    )


def now_after(rows):
    return rows[-1]["sampled_at"] + 10.0


_USAGE_FIXTURE = (
    Path(__file__).resolve().parents[1] / "specs/380-usage-panel/usage-summary.v1.example.json"
)


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.delenv(auth.ENV, raising=False)
    monkeypatch.delenv(quota.ENV, raising=False)
    monkeypatch.setenv(usage.ENV, str(_USAGE_FIXTURE))
    monkeypatch.setattr(usage, "_cache", {"key": None, "result": (None, None)})
    monkeypatch.delitem(config.state, "observatory_last_successful_inference", raising=False)
    monkeypatch.setattr(history, "series", lambda: [])
    monkeypatch.setattr(config, "bearer_limiters", {})


def stable(bearer):
    return {"kind": "stable", "namespace": "meter-accounts", "account_key": bearer}


async def served_page(path, *, now, account=quota.source_local_account):
    """The real /ui/observatory page; ``account=None`` uses the gateway registry."""
    app = web.Application()
    health.attach_process_health(app, clock=lambda: now)
    quota.attach_quota_history(app, clock=lambda: now, path=path, account=account)
    routes.attach_ui(app)
    app.on_startup.clear()
    app.on_cleanup.clear()
    async with TestClient(TestServer(app)) as client:
        response = await client.get("/ui/observatory")
        assert response.status == 200
        return await response.text()


async def served_forecast(path, *, now, account=quota.source_local_account):
    page = await served_page(path, now=now, account=account)
    section = page.split("<h2>Quota exhaustion forecast</h2>", 1)[1]
    return section.split("</section>", 1)[0]
