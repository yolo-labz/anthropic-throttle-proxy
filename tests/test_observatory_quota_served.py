"""THRVIZ-033 input, served: /ui/observatory shows a specific forecast outcome.

Before this change nothing supplied ``quota_history``, so the page always said
"Unavailable: quota history not supplied". These tests drive the real aiohttp
app with a synthetic meter file and an injected clock.
"""

from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from quota_meter_fixture import now_after, rising, row, write

from anthropic_throttle_proxy import config, history
from anthropic_throttle_proxy.ui import auth, routes, usage
from anthropic_throttle_proxy.ui import observatory_health_inputs as health
from anthropic_throttle_proxy.ui import observatory_quota_inputs as quota

_FIXTURE = (
    Path(__file__).resolve().parents[1] / "specs/380-usage-panel/usage-summary.v1.example.json"
)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.delenv(auth.ENV, raising=False)
    monkeypatch.delenv(quota.ENV, raising=False)
    monkeypatch.setenv(usage.ENV, str(_FIXTURE))
    monkeypatch.setattr(usage, "_cache", {"key": None, "result": (None, None)})
    monkeypatch.setattr(health, "_samples", lambda now: [])
    monkeypatch.setattr(history, "series", lambda: [])
    monkeypatch.setattr(config, "bearer_limiters", {})


def stable(bearer):
    return {"kind": "stable", "namespace": "meter-accounts", "account_key": bearer}


async def served_forecast(path, *, now, account=quota.source_local_account):
    app = web.Application()
    health.attach_process_health(app, clock=lambda: now)
    quota.attach_quota_history(app, clock=lambda: now, path=path, account=account)
    routes.attach_ui(app)
    app.on_startup.clear()
    app.on_cleanup.clear()
    async with TestClient(TestServer(app)) as client:
        response = await client.get("/ui/observatory")
        assert response.status == 200
        page = await response.text()
    section = page.split("<h2>Quota exhaustion forecast</h2>", 1)[1]
    return section.split("</section>", 1)[0]


async def test_admitted_stable_series_shows_an_estimate(tmp_path):
    rows = rising(130, base=0.10)
    write(tmp_path / "m.jsonl", rows)
    section = await served_forecast(tmp_path / "m.jsonl", now=now_after(rows), account=stable)
    assert "Estimated seconds to exhaustion after observation:" in section
    assert "quota history not supplied" not in section
    assert "Observed reset:" in section


async def test_default_source_local_series_shows_the_specific_scope_reason(tmp_path):
    rows = rising(130)
    write(tmp_path / "m.jsonl", rows)
    section = await served_forecast(tmp_path / "m.jsonl", now=now_after(rows))
    assert "Unavailable: account scope unbound." in section
    assert "quota history not supplied" not in section


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda rows: rows[:40], "insufficient fit span"),
        (lambda rows: rows[:100] + rows[106:], "observation gap"),
        (
            lambda rows: (
                rows[:100] + [row(rows[99]["sampled_at"] + 1, 0.5, bearer="x")] + rows[100:]
            ),
            "multiple accounts",
        ),
        (lambda rows: rows[:100] + [r | {"reset_7d": 1.9e9} for r in rows[100:]], "window reset"),
    ],
    ids=["short", "gap", "two-accounts", "reset"],
)
async def test_doubtful_series_shows_its_specific_reason(tmp_path, mutate, expected):
    rows = mutate(rising(130, base=0.10))
    write(tmp_path / "m.jsonl", rows)
    section = await served_forecast(tmp_path / "m.jsonl", now=now_after(rows), account=stable)
    assert f"Unavailable: {expected}." in section
    assert "Estimated seconds" not in section


async def test_stale_meter_shows_stale_history(tmp_path):
    rows = rising(130, base=0.10)
    write(tmp_path / "m.jsonl", rows)
    section = await served_forecast(
        tmp_path / "m.jsonl", now=now_after(rows) + 1000, account=stable
    )
    assert "Unavailable: stale history." in section


async def test_missing_meter_log_shows_its_reason(tmp_path):
    section = await served_forecast(tmp_path / "absent.jsonl", now=1.0)
    assert "Unavailable: meter history absent." in section


@pytest.mark.parametrize("value", ["off", "0", ""])
async def test_switch_off_keeps_the_old_text(tmp_path, monkeypatch, value):
    monkeypatch.setenv(quota.ENV, value)
    rows = rising(130, base=0.10)
    write(tmp_path / "m.jsonl", rows)
    section = await served_forecast(tmp_path / "m.jsonl", now=now_after(rows), account=stable)
    assert "Unavailable: quota history not supplied." in section
